"""Guarded completion, evidence archiving and cleanup for a worker job.

The CLI owns the arguments and the target (factory.worker.job's
`cmd_done`); this module owns the sweep itself: the job lock, the receipt
binding check, the run/lineage/delivery gates, and the archive + cleanup.
The external operations it needs (running the executor, querying GitHub,
reading the executor version, the shared lineage gate) arrive as named
arguments — this module never imports the CLI back.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tarfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .files import _json_file, _json_maybe, _ledger_run_id, utcnow
from .locks import lock_acquire, lock_release
from .status import (
    _PR_URL_RE,
    collect_urls,
    delivery_head_branch,
    extract_phase,
    get_lineage,
    run_terminal,
)


def complete_job(
    job: Path,
    *,
    expect: str | None,
    force: bool,
    archive: bool,
    keep_checkout: bool,
    dry_run: bool,
    out: Any,
    lock_name: str,
    state_dir: Path,
    work_root: Path,
    run: Callable[..., Any],
    lineage_obstruction: Callable[..., tuple[list[str], Any]],
    gh_authed: Callable[..., Any],
    cred_host: Callable[[], str],
    zs_major: Callable[[], int | None],
) -> int:
    """Sweep one validated job directory.

    `job` is already chosen and checked by the caller. The job lock is
    taken here and released here: a live run/rework verb refuses the
    sweep outright, and no new round can bind the receipt while the
    sweep checks and deletes.
    """
    # Hold the job lock through evaluate-then-sweep.
    lock = job / lock_name
    lock_acquire(
        lock,
        verb="done",
        pid=os.getpid(),
        wait=0,
        out=out,
        label=f"done {job.name}",
        target=str(job),
    )
    try:
        return _sweep(
            job,
            expect=expect,
            force=force,
            archive=archive,
            keep_checkout=keep_checkout,
            dry_run=dry_run,
            out=out,
            state_dir=state_dir,
            work_root=work_root,
            run=run,
            lineage_obstruction=lineage_obstruction,
            gh_authed=gh_authed,
            cred_host=cred_host,
            zs_major=zs_major,
        )
    finally:
        lock_release(lock, os.getpid())


def _sweep(
    job: Path,
    *,
    expect: str | None,
    force: bool,
    archive: bool,
    keep_checkout: bool,
    dry_run: bool,
    out: Any,
    state_dir: Path,
    work_root: Path,
    run: Callable[..., Any],
    lineage_obstruction: Callable[..., tuple[list[str], Any]],
    gh_authed: Callable[..., Any],
    cred_host: Callable[[], str],
    zs_major: Callable[[], int | None],
) -> int:
    STATE_DIR, WORK_ROOT = state_dir, work_root
    _run = run
    receipt = _json_file(job / "receipt.json")
    receipt = receipt if isinstance(receipt, dict) else {}
    meta = _json_file(job / "meta.json")
    meta = meta if isinstance(meta, dict) else {}
    state = receipt.get("state", "?")
    run_id = receipt.get("runId") or ""
    # --expect-run=N: same snapshot guard as stop — refuse a swept job
    # whose binding moved since the caller's preview.
    if expect is not None and run_id != expect:
        out.fail(
            f"done: receipt binds run {run_id or 'none'}, expected "
            f"{expect or 'none'} — refusing"
        )
    repo = meta.get("repository") or ""
    issue_num = (meta.get("issue") or {}).get("number")
    workspace = meta.get("workspace") or ""
    out.note(f"job {job} (state={state})")

    # Gate 1: the run must be terminal. Receipts marked failed/aborted never
    # submitted a live run; anything else needs a confirmed terminal status.
    terminal = state in ("terminal", "failed", "aborted")
    st = None
    if not terminal and run_id:
        st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
        terminal = run_terminal(st)
    if not terminal:
        if not force:
            out.fail(
                f"done: run not confirmed terminal (state={state}); "
                f"reconcile with 'factory status {job}' first"
            )
        out.warn(f"forcing sweep of non-terminal job (state={state})")

    # Gate 2: a delivered PR must be merged or closed — verified, never
    # assumed. Fail-closed: expired credentials, API errors, or an unreadable
    # PR state all abort the sweep. Only a job that never reached zeroshot
    # (no run id) is provably PR-free; 'submitting' stays ambiguous and is
    # checked anyway.
    pr_url = pr_num = pr_state = pr_head = ""
    pr_json: dict[str, Any] | None = None
    runs: dict[str, Any] | None = None
    chain: list[str] = []
    if not run_id and state != "submitting":
        # The receipt records the CURRENT round only — a rework round that
        # failed before binding a run leaves no runId even though the round
        # it superseded did deliver. Recover that delivery identity from
        # the runs ledger so the open-PR guard cannot be bypassed.
        run_id = _ledger_run_id(job)
        if run_id:
            st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
            if st is not None and not run_terminal(st):
                msg = (
                    f"done: prior round's run {run_id} (recovered from "
                    "the runs ledger) is not terminal — it may still own "
                    "the checkout; refusing to sweep"
                )
                if force:
                    out.warn(msg + " — --force proceeding anyway")
                else:
                    out.fail(msg + " (settle it, or --force)")
            out.note(
                f"current round bound no run — recovered prior "
                f"delivered run {run_id} from the runs ledger"
            )
    if not run_id and state != "submitting":
        out.note("job never submitted (no run id) — no delivered PR possible")
    else:
        if st is None and run_id:
            st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
        if st is not None:
            # Resume lineage: every run in the chain shares this checkout,
            # so the sweep must account for all of them — the receipt only
            # tracks the bound one. `zeroshot list` gives the whole local
            # run table in one call; the closure over resumedFrom /
            # successorRunId reaches every descendant branch. Runs that
            # cannot be accounted for keep the sweep fail-closed.
            chain, runs = lineage_obstruction(
                out, "done", run_id, st, force=bool(force)
            )
            pr_url = next((u for u in collect_urls(st) if _PR_URL_RE.search(u)), "")
            if pr_url:
                m = _PR_URL_RE.search(pr_url)
                assert m is not None  # pr_url came from the same pattern
                pr_num = m.group(1)
            if not repo and pr_url:
                m = re.search(r"https?://[^/]+/([^/]+/[^/]+)/pull/\d+$", pr_url)
                if m:
                    repo = m.group(1)
        if not repo:
            out.fail(
                "done: no repository recorded and no delivery link "
                "found — cannot verify PR state; refusing to sweep"
            )
        # Auth first: an expired App token must not masquerade as "no PR".
        if gh_authed("api", f"repos/{repo}").returncode != 0:
            out.fail(
                f"done: cannot reach {repo} via {cred_host()} (expired "
                "App token or broken gh auth) — refresh credentials "
                "(contrib/mint-app-token.sh) and retry; refusing to "
                "sweep blind"
            )
        # Ownership is the executor's delivery head recorded at submit:
        # meta.deliveryHead. zeroshot >=16 local delivery pushes the
        # checked-out branch itself; <=15 pushes the managed
        # zeroshot/v2-<sha(run_id)> head. Receipts predating the field fall
        # back per the executor that owns this workspace — a linked PR is
        # unverifiable only when no head can be named at all, and blocks the
        # sweep.
        delivery_head = meta.get("deliveryHead") or ""
        if not delivery_head:
            major = zs_major()
            if major is not None and major >= 16:
                delivery_head = meta.get("featureBranch") or ""
            elif run_id:
                delivery_head = delivery_head_branch(run_id)
        if state == "submitting" and not run_id:
            out.fail(
                f"done: receipt is 'submitting' with no run id — a run "
                "may exist under an unknown id; reconcile with "
                f"'factory status {job.name}' first"
            )
        if not pr_num and issue_num is not None:
            p = gh_authed(
                "issue",
                "view",
                str(issue_num),
                "--repo",
                repo,
                "--json",
                "closedByPullRequestsReferences",
            )
            if p.returncode != 0:
                out.fail(
                    f"done: could not query issue #{issue_num} for "
                    "linked PRs — refusing to sweep blind"
                )
            refs = (_json_maybe(p.stdout) or {}).get(
                "closedByPullRequestsReferences"
            ) or []
            candidates = [
                r["number"] for r in refs if isinstance(r, dict) and r.get("number")
            ]
            if candidates and not delivery_head:
                out.fail(
                    f"done: issue #{issue_num} has linked PRs but no "
                    "run id is recorded — cannot verify delivery "
                    "ownership; refusing to sweep"
                )
            # Issue linkage is discovery, not ownership: a previous attempt
            # may have closed the same issue. Only a PR whose head is THIS
            # run's delivery branch counts — anything else must not
            # authorize a sweep. A failed head read is a failed observation,
            # not a non-match.
            for cand in candidates:
                h = gh_authed(
                    "pr", "view", str(cand), "--repo", repo, "--json", "headRefName"
                )
                if h.returncode != 0:
                    out.fail(
                        f"done: could not read head of linked PR "
                        f"#{cand} — refusing to sweep blind"
                    )
                cand_head = (_json_maybe(h.stdout) or {}).get("headRefName") or ""
                if delivery_head and cand_head == delivery_head:
                    pr_num = str(cand)
                    break
            if not pr_num:
                out.note(
                    "issue-linked PRs (if any) belong to other "
                    "deliveries — none is this run's"
                )
        if pr_num:
            p = gh_authed(
                "pr",
                "view",
                str(pr_num),
                "--repo",
                repo,
                "--json",
                "number,state,headRefName,mergedAt,closedAt,url",
            )
            if p.returncode != 0:
                out.fail(
                    f"done: could not read state of PR #{pr_num} — "
                    "refusing to sweep blind"
                )
            pr_json = _json_maybe(p.stdout) or {}
            pr_state = pr_json.get("state") or ""
            pr_head = pr_json.get("headRefName") or ""
            if not pr_state:
                out.fail(
                    f"done: PR #{pr_num} returned no state — refusing to sweep blind"
                )
            if delivery_head and pr_head != delivery_head:
                out.fail(
                    f"done: PR #{pr_num} head '{pr_head}' is not this "
                    f"run's delivery head '{delivery_head}' — refusing "
                    "to sweep on another delivery's PR"
                )
        if pr_state in ("MERGED", "CLOSED"):
            out.note(f"PR #{pr_num} is {pr_state}")
        elif pr_state == "OPEN":
            out.fail(
                f"done: PR #{pr_num} is still open — review/merge or "
                "close it first; open PRs are never swept"
            )
        elif not pr_state:
            out.note("no delivered PR found for this run — sweeping local state")
        else:
            out.fail(
                f"done: PR #{pr_num} has unrecognized state "
                f"'{pr_state}' — refusing to sweep"
            )

    # Archive receipt + evidence unless asked not to: the checkout and
    # receipt disappear after this, so the tarball is the last durable copy
    # besides the zeroshot run ledger itself.
    if archive:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive_file = STATE_DIR / "archive" / f"{job.name}-{stamp}.tgz"
        if dry_run:
            out.note(
                f"dry-run: would archive job dir + zeroshot logs -> {archive_file}"
            )
        else:
            (STATE_DIR / "archive").mkdir(parents=True, exist_ok=True)
            (job / "done").mkdir(exist_ok=True)
            (job / "done" / "pr.json").write_text(json.dumps(pr_json or {}) + "\n")
            if len(chain) > 1:
                # Durable record of why the sweep was allowed: the whole
                # resume chain, each run's observed terminal status, and
                # its lineage links as `zeroshot list` reported them.
                rr = runs or {}
                (job / "done" / "lineage.json").write_text(
                    json.dumps(
                        {
                            "runId": run_id,
                            "sweptAt": utcnow(),
                            "chain": [
                                {
                                    "runId": rid,
                                    "phase": extract_phase(rr.get(rid)) or None,
                                    "terminal": run_terminal(rr.get(rid)),
                                    **get_lineage(rr.get(rid) or {}),
                                }
                                for rid in chain
                            ],
                        },
                        indent=2,
                    )
                    + "\n"
                )
            # Logs for EVERY round the job ran — runs.jsonl holds the
            # superseded receipts verbatim; the live receipt covers the
            # last; the resume chain covers rebids the ledger never saw.
            log_ids: list[str] = []
            ledger = job / "runs.jsonl"
            if ledger.exists():
                for line in ledger.read_text().splitlines():
                    try:
                        rid = (json.loads(line).get("receipt") or {}).get("runId")
                    except json.JSONDecodeError:
                        rid = None
                    if rid and rid not in log_ids:
                        log_ids.append(rid)
            if run_id and run_id not in log_ids:
                log_ids.append(run_id)
            for rid in chain:
                if rid not in log_ids:
                    log_ids.append(rid)
            if log_ids:
                (job / "done" / "zeroshot-logs.txt").write_text(
                    "\n\n".join(
                        f"===== run {rid} =====\n"
                        + _run(["zeroshot", "logs", rid]).stdout
                        for rid in log_ids
                    )
                )
            try:
                with tarfile.open(archive_file, "w:gz") as tf:
                    tf.add(job, arcname=job.name)
            except OSError as e:
                out.fail(
                    f"done: archive failed ({e}) — refusing to delete "
                    "evidence it was meant to preserve "
                    "(--no-archive to skip)"
                )
            out.pass_(f"archived {archive_file}")

    # Delete the delivered remote branch once its PR is terminal.
    # refs/pull/N/head keeps the commits fetchable regardless.
    if pr_head and pr_state in ("MERGED", "CLOSED"):
        ref = f"repos/{repo}/git/refs/heads/{pr_head}"
        if gh_authed("api", ref).returncode == 0:
            if dry_run:
                out.note(
                    f"dry-run: would delete remote branch {pr_head} "
                    f"(PR #{pr_num} {pr_state})"
                )
            else:
                if gh_authed("api", ref, "-X", "DELETE").returncode == 0:
                    out.pass_(f"deleted remote branch {pr_head}")
                else:
                    out.warn(
                        f"could not delete remote branch {pr_head}; "
                        "delete it from the PR page"
                    )

    # Remove the job checkout (guarded to the work root) and the receipt
    # dir. GC root disappears with the receipt; run history stays in zeroshot
    # state.
    if keep_checkout or not workspace or not Path(workspace).is_dir():
        workspace = ""
    elif not str(Path(workspace)).startswith(str(WORK_ROOT) + os.sep):
        out.warn(f"checkout outside {WORK_ROOT}; leaving it in place")
        workspace = ""
    if workspace:
        dirt = _run(["git", "-C", workspace, "status", "--porcelain"]).stdout
        if dirt.strip() and not force:
            out.warn(
                "checkout has uncommitted changes or untracked files; "
                "keeping it (inspect, or --force)"
            )
            workspace = ""
    if dry_run:
        if workspace:
            out.note(f"dry-run: would rm -rf {workspace}")
        out.note(f"dry-run: would rm -rf {job} (+ gc-root, run lock)")
        return 0
    if workspace:
        shutil.rmtree(workspace)
        out.note(f"removed checkout {workspace}")
    (job / "gc-root").unlink(missing_ok=True)
    shutil.rmtree(job)  # run.lock travels with the job dir
    out.pass_(
        f"swept {job.name}; zeroshot run history retained under "
        "${ZEROSHOT_STATE_DIR:-~/.local/state/zeroshot}"
    )
    return 0
