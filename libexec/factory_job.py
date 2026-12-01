#!/usr/bin/env python3
"""factory_job.py — worker-side job record: contract, reconcile, sweep.

`bin/factory` owns environment entry and bootstrap (config load, doctor,
stage, run submission). This module owns the durable job record — receipt
writes, the lost-submit replay, run-status interpretation, the delivery-head
contract, and the post-review sweep — plus the machine contract both sides
share. stdlib only, same discipline as coordinator/coordinator.py.

    factory observe JOB_DIR          -> factory.job/v1 JSON on stdout
    factory status [JOB_DIR] [--json]  same reconcile, human render (default)
    factory stop  [JOB_DIR]
    factory done  JOB_DIR [--force] [--no-archive] [--keep-checkout] [--dry-run]
    factory receipt-init JOB KEY     (verb plumbing for bin/factory run)
    factory receipt-state JOB STATE [NOTE] [RUN_ID]
    factory record-delivery-head JOB [RUN_ID]
    factory delivery-head RUN_ID
    factory extract-run-id TEXT

factory.job/v1 — the versioned machine contract
-----------------------------------------------
`observe` performs the same receipt<->run reconcile `status` does (frozen
zeroshot.argv0 replay included), then emits:

  contract        "factory.job/v1"
  jobId           job directory name
  submissionKey   the actual key the executor dedups on (receipt truth —
                  never re-derived)
  jobDir          receipt directory on this machine
  workspace       checkout path frozen in meta.json
  repository      owner/repo
  issue           {number, url, title}
  attempt         attempt ordinal
  featureBranch   checked-out working branch
  baseBranch / baseSha
  createdAt / stopDeadlineMinutesFromSubmit
  deadline        createdAt + stopDeadlineMinutesFromSubmit (ISO Z), or null
  deliveryHead    resolved PR head for THIS attempt's delivery:
                  meta.deliveryHead first, else the executor-contract
                  fallback (zeroshot >=16: featureBranch; <=15:
                  zeroshot/v2-<sha256(runId)[:20]>)
  phase           receipt state: prepared | validated | submitting |
                  active | terminal | failed | aborted
  runId           bound run id, or null
  note            last receipt note
  terminal        normalized terminal result, or null:
                  {status, note, ok} — ok=false when the verdict text matches
                  fail|stop|cancel|abort|error
  run             last `zeroshot status` observation this call, or null:
                  {phase, terminal{status,reason}, urls[],
                   lineage{resumedFrom, successorRunId}}
  pr              exact PR receipt for THIS attempt, or null:
                  {url, number, state, headRefName, verified, source}
                  source "done"   — head-verified record kept by the sweep
                  source "status" — delivery URL observed in run status
                  (verified=false until a head check binds it)
  error           {kind, message} or null      ("job-failed")
  uncertainty     list of {kind, message}      ("submit-outcome-unknown",
                  "observation-failed", "meta-unreadable",
                  "receipt-inconsistent", "resume-lineage")
  observedAt      observation timestamp (ISO Z)

`observe` exits 0 whenever a contract was emitted — uncertainty travels
in-band. It exits nonzero only when no job can be observed at all (bad dir,
missing receipt), keeping transport/usage failures distinct from a job
whose truth is merely unclear. `status --json` is an alias.
"""
from __future__ import annotations

if __package__:
    from .factory_done import complete_job
    from .factory_observation import CONTRACT, build_observation as _build_observation
    from .factory_status import (_PR_URL_RE, delivery_head_branch, collect_urls, extract_phase, get_lineage,
                                 run_terminal, terminal_result, term_text)
    from .factory_resources import cmd_repo_resources
    from .factory_files import (_atomic_json, _json_file, _json_maybe,
                                _ledger_run_id, parse_iso, utcnow)
    from .factory_locks import _lock_holder, _pid_alive, lock_acquire, lock_held, lock_release
else:
    from factory_done import complete_job
    from factory_observation import CONTRACT, build_observation as _build_observation
    from factory_status import (_PR_URL_RE, delivery_head_branch, collect_urls, extract_phase, get_lineage,
                                run_terminal, terminal_result, term_text)
    from factory_resources import cmd_repo_resources
    from factory_files import (_atomic_json, _json_file, _json_maybe,
                               _ledger_run_id, parse_iso, utcnow)
    from factory_locks import _lock_holder, _pid_alive, lock_acquire, lock_held, lock_release

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NoReturn

MODULE_VERSION = "factory-job 1 (factory.job/v1)"

STATE_DIR = Path(os.environ.get(
    "FACTORY_STATE_DIR", str(Path.home() / ".local/state/factory")))
WORK_ROOT = Path(os.environ.get(
    "FACTORY_WORK_ROOT", str(Path.home() / "factory-work")))
TOKEN_FILE = STATE_DIR / "secrets" / "github-token"
LEGACY_MARKER = STATE_DIR / "active"   # pre-lock-era machine-wide marker
LOCKS_DIR = STATE_DIR / "locks"
JOBS_ROOT = STATE_DIR / "jobs"
GH_HOST = os.environ.get("GH_HOST", "")

# Receipt states that can hold (or be about to hold) a live run — the
# liveness half of job enumeration; a held run.lock is the other half.
LIVE_RECEIPT_STATES = frozenset({"active", "submitting", "validated", "prepared"})
JOB_LOCK_NAME = "run.lock"                          # per-job lock dir inside the job dir

class Out:
    """PASS/note go to stdout for operators, stderr in machine mode so the
    contract owns stdout alone. WARN/FAIL always stderr."""

    def __init__(self, machine: bool = False) -> None:
        self.machine = machine

    def _w(self):
        return sys.stderr if self.machine else sys.stdout

    def note(self, msg: str) -> None:
        print(f"     {msg}", file=self._w())

    def pass_(self, msg: str) -> None:
        print(f"PASS {msg}", file=self._w())

    def warn(self, msg: str) -> None:
        print(f"WARN {msg}", file=sys.stderr)

    def fail(self, msg: str) -> NoReturn:
        print(f"FAIL {msg}", file=sys.stderr)
        raise SystemExit(1)


def _run(argv: list[str], *, env: dict[str, str] | None = None,
         full_env: dict[str, str] | None = None, merged: bool = False,
         stdin: str | None = None,
         cwd: str | None = None) -> subprocess.CompletedProcess:
    """Bash $(cmd 2>&1) semantics when merged; missing binary -> rc 127.
    `env` is an overlay on os.environ (credential injection); `full_env`
    replaces the environment wholesale — the sanitized replay environment,
    where keys popped by submission_env() must stay absent. Overlaying a
    sanitized env would leak the ambient tokens it removed."""
    e = dict(full_env) if full_env is not None else dict(os.environ)
    if env:
        e.update(env)
    try:
        return subprocess.run(
            argv, input=stdin, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
            text=True, cwd=cwd, env=e)
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            argv, 127, "", f"{argv[0]}: command not found")
    except subprocess.TimeoutExpired as te:
        tout = te.stdout or ""
        if isinstance(tout, bytes):
            tout = tout.decode(errors="replace")
        return subprocess.CompletedProcess(argv, 124, tout, f"timeout: {te}")


def cred_host() -> str:
    return GH_HOST or "github.com"


def gh_authed(*args: str) -> subprocess.CompletedProcess:
    """gh for read/API use — ambient host creds under GH_HOST, else the App
    token file via GH_TOKEN (mirrors bin/factory's gh_authed)."""
    if GH_HOST:
        return _run(["gh", *args])
    if not os.access(TOKEN_FILE, os.R_OK):
        return subprocess.CompletedProcess(
            ["gh", *args], 1, "", f"token file {TOKEN_FILE} unreadable")
    return _run(["gh", *args],
                env={"GH_TOKEN": TOKEN_FILE.read_text().strip()})


def factory_token() -> str:
    """Delivery-side credential value: proxy mode resolves gh's credential
    (placeholder when unextractable — the proxy does the real auth); App
    mode reads the live token file."""
    if GH_HOST:
        tok = _run(["gh", "auth", "token", "--hostname", GH_HOST]).stdout.strip()
        return tok or "exe-ambient"
    if os.access(TOKEN_FILE, os.R_OK):
        return TOKEN_FILE.read_text().strip()
    return ""


def submission_env() -> dict[str, str]:
    """Env for replaying a frozen submission — mirrors bin/factory run's
    delivery-authority binding. GH_HOST mode: GH_ENTERPRISE_TOKEN carries the
    resolved gh credential. App mode: scrub static tokens (they would shadow
    the file) and bind ZEROSHOT_GITHUB_TOKEN_FILE, which the delivery adapter
    re-opens per issuance."""
    env = dict(os.environ)
    if GH_HOST:
        env["GH_ENTERPRISE_TOKEN"] = factory_token()
    else:
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        if os.access(TOKEN_FILE, os.R_OK):
            env["ZEROSHOT_GITHUB_TOKEN_FILE"] = str(TOKEN_FILE)
    return env


def zs_major() -> int | None:
    """Executor major version; None when the binary cannot report one —
    callers must treat that as "unknown, stay conservative"."""
    m = re.search(r"(\d+)\.\d+\.\d+",
                  _run(["zeroshot", "--version"]).stdout)
    return int(m.group(1)) if m else None


def record_delivery_head(job: Path, run_id: str = "") -> None:
    """Freeze the exact PR head this attempt's delivery produces into
    meta.deliveryHead, so `done` and the coordinator's PR discovery never
    have to guess which contract applies.
      zeroshot >=16: head is the checked-out branch — known at freeze time.
      zeroshot <=15: head is zeroshot/v2-<sha(run_id)> — only once the run id
      lands, so this is re-invoked after submit/replay binds one."""
    meta_p = job / "meta.json"
    if not meta_p.exists():
        return
    meta = _json_file(meta_p) or {}
    head = ""
    major = zs_major()
    if major is not None and major >= 16:
        head = meta.get("featureBranch") or ""
    elif run_id:
        head = delivery_head_branch(run_id)
    if not head:
        return
    meta["deliveryHead"] = head
    _atomic_json(meta_p, meta)


def receipt_state(job: Path, state: str, note: str = "",
                  run_id: str = "") -> None:
    r = job / "receipt.json"
    data = _json_file(r) or {}
    data["state"] = state
    data["updatedAt"] = utcnow()
    if note:
        data["note"] = note
    if run_id:
        data["runId"] = run_id
    _atomic_json(r, data)


def extract_run_id(out: str) -> str:
    """Parse the run id out of submit/replay output. `zeroshot list` exposes
    no submission-key projection, so there is no list-based lookup to fall
    back on; recovery replays zeroshot.argv0."""
    v = _json_maybe(out)
    if isinstance(v, dict):
        rid = v.get("runId") or v.get("id")
        if isinstance(rid, str) and rid:
            return rid
    m = re.search(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out)
    if m:
        return m.group(0)
    m = re.search(r"run[_-][A-Za-z0-9]+", out)
    return m.group(0) if m else ""


# A resume chain longer than this means something is wrong with the local
# run table — `done` treats it as inconclusive rather than walking forever.
LINEAGE_MAX = 32


def _zeroshot_runs() -> dict[str, Any] | None:
    """The local controller's run table (`zeroshot list`), keyed by run id —
    one call carries every run's status and workspaceRecovery, which is all
    a lineage walk needs. None when the call or its payload is unreadable."""
    p = _run(["zeroshot", "list"])
    data = _json_maybe(p.stdout) if p.returncode == 0 else None
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return None
    return {r["runId"]: r for r in runs
            if isinstance(r, dict) and isinstance(r.get("runId"), str)}


def _resume_chain(run_id: str, runs: dict[str, Any]) -> list[str]:
    """Every run id in run_id's resume lineage, in `zeroshot list` order.
    Children always record workspaceRecovery.resumedFrom, so this closure
    reaches every descendant branch even though successorRunId holds only
    the latest successor. Ids named by lineage but absent from the run
    table stay in the result — callers must treat them as unaccounted."""
    members = {run_id}
    grew = True
    while grew and len(members) <= LINEAGE_MAX:
        grew = False
        for rid, rec in runs.items():
            lin = get_lineage(rec)
            refs = {r for r in (lin.get("resumedFrom"),
                                lin.get("successorRunId")) if r}
            if rid in members:
                if refs - members:
                    members |= refs
                    grew = True
            elif lin.get("resumedFrom") in members:
                members.add(rid)
                grew = True
    ordered = [rid for rid in runs if rid in members]
    return ordered + sorted(members - set(ordered))


def lineage_obstruction(out: Out, verb: str, run_id: str,
                        st: dict[str, Any], force: bool = False
                        ) -> tuple[list[str], dict[str, Any] | None]:
    """The resume-lineage liveness gate shared by `done` (before the sweep)
    and `lineage-check` (before a rework round takes the checkout).

    Every run in the bound run's chain shares the one checkout — the
    receipt tracks the bound run only, so a terminal bound run does not
    prove the workspace is free. Returns (chain, runs) for the caller's
    evidence record; exits via out.fail — or warns under --force — while
    any member beyond the bound run is live or unaccountable."""
    lin = get_lineage(st)
    if not (lin.get("resumedFrom") or lin.get("successorRunId")):
        return [], None
    runs = _zeroshot_runs()
    if runs is None:
        msg = (f"{verb}: run {run_id} has resume lineage "
               f"(resumedFrom={lin.get('resumedFrom')}, "
               f"successorRunId={lin.get('successorRunId')}) but "
               "`zeroshot list` is unreadable — the chain cannot be "
               "proven terminal; refusing")
        if force:
            out.warn(msg + " — --force proceeding anyway")
            return [], None
        out.fail(msg + (" (retry, or --force)" if verb == "done"
                        else " (retry)"))
    # The bound run's own links come from its (fresher) status observation
    # — inject it so a run absent from `zeroshot list` still expands the
    # chain.
    chain = _resume_chain(run_id, {**runs, run_id: st})
    live, dangling = [], []
    for rid in chain:
        if rid == run_id:
            continue  # the bound run's terminality is the caller's gate
        rec = runs.get(rid)
        if rec is None:
            dangling.append(rid)
        elif not run_terminal(rec):
            live.append(rid)
    if live or dangling:
        bits = []
        if live:
            bits.append("non-terminal runs: " + ", ".join(live))
        if dangling:
            bits.append("lineage runs missing from `zeroshot list`: "
                        + ", ".join(dangling))
        msg = (f"{verb}: run {run_id} has resume lineage; "
               + "; ".join(bits)
               + " — another run may still own this checkout; refusing")
        if force:
            out.warn(msg + " — --force proceeding anyway")
        else:
            out.fail(msg + (" (settle the chain, or --force)"
                            if verb == "done" else " (settle the chain)"))
    elif len(chain) > 1:
        out.note(f"resume lineage terminal "
                 f"({len(chain)} runs): {', '.join(chain)}")
    return chain, runs


# ------------------------------------------------------------- reconcile --

class Ctx:
    """Everything one status/observe pass learned — the human render and the
    contract build both consume it."""

    def __init__(self, job: Path) -> None:
        self.job = job
        self.meta: dict[str, Any] | None = None
        self.meta_ok = False
        self.run_status: Any = None
        self.run_status_raw = ""
        self.status_failed = ""
        self.replay_rc: int | None = None
        self.uncertainty: list[dict[str, str]] = []
        self.rc = 0


# ------------------------------------------------------------ job locks ----
# Locking is job-scoped, replacing the machine-wide `active` marker. A lock
# is a DIRECTORY taken with mkdir (atomic on POSIX); a `holder` JSON inside
# records {pid, verb, startedAt, target}. Liveness is the holder pid via
# kill(pid, 0): a killed run verb leaves a stale lock the next acquire
# breaks. Three lock scopes:
#   $job/run.lock         — the run/rework/done verb on this job
#   locks/ws-<sha(path)>  — the verb's mutations on one checkout
#   locks/submit          — connection-sync + submit, machine-wide mutex:
#                           `zeroshot connection` writes shared config, so
#                           concurrent submissions serialize on it briefly
# The lock covers the VERB only — a submitted run's liveness is the job's
# receipt, which is why `ws-check` (not the ws lock) guards a live run's
# checkout against a second job.

def _iter_jobs() -> list[Path]:
    """The job directories on this machine, in name order."""
    if not JOBS_ROOT.is_dir():
        return []
    return [j for j in sorted(JOBS_ROOT.iterdir()) if j.is_dir()]


def _job_live_basis(job: Path) -> str:
    """Why a job counts as live: its held lock, else its live receipt."""
    if lock_held(job / JOB_LOCK_NAME):
        st = (_json_file(job / "receipt.json") or {}).get("state") or "?"
        return f"verb-locked ({st})"
    st = (_json_file(job / "receipt.json") or {}).get("state") or ""
    return st if st in LIVE_RECEIPT_STATES else ""


def live_jobs() -> list[tuple[Path, str]]:
    """Jobs that can hold a live run — the index the machine-wide marker
    used to be, now computed by scanning receipts + lock holders."""
    return [(j, basis) for j in _iter_jobs()
            if (basis := _job_live_basis(j))]


def ws_conflicts(workspace: Path, exclude: Path | None) -> list[Path]:
    """Live jobs whose meta.workspace resolves to this checkout. A second
    job must never submit over a live run's working tree."""
    try:
        ws = str(workspace.resolve())
    except OSError:
        ws = str(workspace)
    out: list[Path] = []
    for j in _iter_jobs():
        if exclude is not None and j.resolve() == exclude.resolve():
            continue
        if not _job_live_basis(j):
            continue
        meta = _json_file(j / "meta.json") or {}
        jws = meta.get("workspace")
        if jws and str(Path(str(jws)).resolve()) == ws:
            out.append(j)
    return out


def _cmd_lock(lock: Path, args: list[str], out: Out, label: str,
              target: str = "") -> int:
    op = args[0] if args else ""
    verb, pid, wait = "run", os.getpid(), 0.0
    for a in args[1:]:
        if a.startswith("--verb="):
            verb = a.split("=", 1)[1]
        elif a.startswith("--pid="):
            try:
                pid = int(a.split("=", 1)[1])
            except ValueError:
                out.fail(f"{label}: --pid needs an integer")
        elif a.startswith("--wait="):
            try:
                wait = float(a.split("=", 1)[1])
            except ValueError:
                out.fail(f"{label}: --wait needs seconds")
        else:
            out.fail(f"{label}: unknown flag {a}")
    if op == "acquire":
        lock_acquire(lock, verb=verb, pid=pid, wait=wait,
                     out=out, label=label, target=target)
        return 0
    if op == "release":
        return 0 if lock_release(lock, pid) else 1
    if op == "held":
        holder = _lock_holder(lock)
        if _pid_alive(holder.get("pid")):
            print(f"held by {holder.get('verb', '?')} pid "
                  f"{holder['pid']} since {holder.get('startedAt', '?')}")
            return 0
        print("free")
        return 1
    out.fail(f"{label}: want acquire|release|held, got {op!r}")


def cmd_job_lock(args: list[str], out: Out) -> int:
    if not args:
        out.fail("job-lock: JOB_DIR acquire|release|held "
                 "[--verb=V] [--pid=N] [--wait=S]")
    job = Path(args[0])
    return _cmd_lock(job / JOB_LOCK_NAME, args[1:], out,
                     f"job {job.name}", target=str(job))


def cmd_ws_lock(args: list[str], out: Out) -> int:
    if not args:
        out.fail("ws-lock: WORKSPACE acquire|release|held "
                 "[--verb=V] [--pid=N] [--wait=S]")
    ws = str(Path(args[0]).resolve())
    digest = hashlib.sha256(ws.encode()).hexdigest()[:16]
    return _cmd_lock(LOCKS_DIR / f"ws-{digest}", args[1:], out,
                     f"workspace {ws}", target=ws)


def cmd_submit_lock(args: list[str], out: Out) -> int:
    return _cmd_lock(LOCKS_DIR / "submit", args, out, "submit mutex")


def cmd_ws_check(args: list[str], out: Out) -> int:
    ws_arg, exclude = None, None
    for a in args:
        if a.startswith("--self="):
            exclude = Path(a.split("=", 1)[1])
        elif a.startswith("-"):
            out.fail(f"ws-check: unknown flag {a}")
        elif ws_arg is None:
            ws_arg = a
        else:
            out.fail(f"ws-check: extra argument {a}")
    if ws_arg is None:
        out.fail("ws-check: WORKSPACE [--self=JOB_DIR]")
    conflicts = ws_conflicts(Path(ws_arg), exclude)
    if conflicts:
        out.fail("workspace is shared with live job(s): "
                 + ", ".join(f"{j} ({_job_live_basis(j)})"
                             for j in conflicts)
                 + " — never two runs over one checkout")
    return 0


def cmd_live_jobs(args: list[str], out: Out) -> int:
    """Advisory enumeration for `factory doctor` — live jobs plus stale
    residue (dead-holder locks, the pre-lock-era machine marker)."""
    live = live_jobs()
    if live:
        for j, basis in live:
            out.note(f"live job: {j} ({basis})")
    else:
        out.note("no live jobs")
    for j in _iter_jobs():
        lock = j / JOB_LOCK_NAME
        if lock.exists() and not lock_held(lock):
            out.warn(f"stale run lock on {j.name} — "
                     "broken automatically on next acquire")
    if LOCKS_DIR.is_dir():
        for lock in sorted(LOCKS_DIR.iterdir()):
            if lock.name == ".guard":
                continue
            if lock.exists() and not lock_held(lock):
                out.warn(f"stale lock {lock.name} under {LOCKS_DIR} — "
                         "broken automatically on next acquire")
    if LEGACY_MARKER.exists():
        out.warn(f"legacy machine-wide marker at {LEGACY_MARKER} — "
                 "superseded by per-job locks; safe to remove")
    return 0


def reconcile(job: Path, out: Out, verb: str = "status") -> Ctx:
    """The status-verb pipeline: bind a run id (replaying the frozen
    submission when the submit outcome is unknown), observe run status, and
    land a positive terminal observation on the receipt. ctx.rc carries the
    human `status` exit code (2 = inconclusive); `observe` ignores it and
    reports the same truth in-band."""
    ctx = Ctx(job)
    receipt = _json_file(job / "receipt.json")
    if not isinstance(receipt, dict):
        out.fail(f"{verb}: {job} is not a factory job directory")
    state = receipt.get("state")
    run_id = receipt.get("runId") or ""
    key = receipt.get("submissionKey")
    out.pass_(f"job {job}")
    out.note(f"state: {state}   submission key: {key}")
    meta = _json_file(job / "meta.json")
    ctx.meta = meta if isinstance(meta, dict) else None
    ctx.meta_ok = ctx.meta is not None
    issue_url = ((ctx.meta or {}).get("issue") or {}).get("url") or "?"
    base_sha = str((ctx.meta or {}).get("baseSha") or "?")[:10]
    branch = (ctx.meta or {}).get("featureBranch") or "?"
    out.note(f"issue: {issue_url}")
    out.note(f"base:  {base_sha}  branch: {branch}")

    if not run_id:
        if state in ("submitting", "validated"):
            # Supported recovery for a lost/uncertain submit reply: replay
            # the EXACT frozen invocation. Zeroshot dedups by submission key
            # — an existing submission returns its run id, none starts the
            # run we thought was lost, and a *different* submission under the
            # key fails closed. `zeroshot list` exposes no submission-key
            # projection, so replaying zeroshot.argv0 is the only truthful
            # reconcile.
            argv0 = job / "zeroshot.argv0"
            if not argv0.exists():
                out.warn(f"no frozen submission at {argv0} — cannot "
                         "reconcile; inspect before retrying")
                ctx.rc = 2
                ctx.uncertainty.append({
                    "kind": "submit-outcome-unknown",
                    "message": "no frozen submission (zeroshot.argv0) to replay"})
                return ctx
            out.note(f"receipt '{state}' with no run id — replaying frozen "
                     "submission (idempotent by key)...")
            zs_args = [a.decode() for a in argv0.read_bytes().split(b"\0") if a]
            p = _run(["zeroshot", *zs_args, "--detach"],
                     full_env=submission_env(), merged=True)
            (job / "replay.out").write_text(p.stdout)
            ctx.replay_rc = p.returncode
            # Authority comes only from a CLEAN replay: a nonzero exit may
            # carry a conflicting run id in its error text (e.g. "submission
            # key already identifies a different admitted run (<id>)") —
            # binding that would point stop/status at someone else's run.
            rid = extract_run_id(p.stdout) if p.returncode == 0 else ""
            if rid:
                record_delivery_head(job, rid)
                receipt_state(job, "active",
                              "run reconciled by replaying frozen submission",
                              rid)
                out.pass_(f"reconciled run id: {rid}")
                state, run_id = "active", rid
            else:
                # A failed replay proves nothing transient or permanent by
                # itself — but it never disproves admission either, so the
                # receipt can only retry. Bounded: deterministic rejections
                # (bad credentials, a forge the executor refuses, a frozen
                # argument the environment no longer satisfies) otherwise
                # loop here forever — every observation re-failing the same
                # way until the stop deadline measures a phantom. After
                # FACTORY_REPLAY_BUDGET failed replays the submission is
                # declared dead: nothing admitted (a landed run would have
                # deduped back by key), nothing in flight.
                data = _json_file(job / "receipt.json") or {}
                attempts = int(data.get("replayAttempts") or 0) + 1
                data["replayAttempts"] = attempts
                _atomic_json(job / "receipt.json", data)
                budget = int(os.environ.get("FACTORY_REPLAY_BUDGET", "5"))
                if attempts >= budget:
                    first = next(
                        (ln.strip() for ln in
                         (job / "replay.out").read_text(
                             errors="replace").splitlines() if ln.strip()),
                        "")
                    detail = f": {first[:160]}" if first else ""
                    receipt_state(
                        job, "failed",
                        f"submit replay failed {attempts}x, giving up"
                        f"{detail}")
                    out.warn(f"submit replay failed {attempts}x — receipt "
                             f"is terminally failed; the submission never "
                             f"admitted a run. Fix the cause and re-enqueue.")
                    return ctx
                receipt_state(
                    job, "submitting",
                    f"submit replay left no run id (rc={p.returncode}); "
                    "inspect replay.out")
                out.warn(f"submit replay yielded no run id "
                         f"(rc={p.returncode}) — see {job}/replay.out; "
                         "job stays 'submitting' "
                         f"(attempt {attempts}/{budget})")
                ctx.rc = 2
                ctx.uncertainty.append({
                    "kind": "submit-outcome-unknown",
                    "message": f"submit replay left no run id (rc={p.returncode})"})
                return ctx
        elif state == "prepared":
            # Provably pre-submit (validate or earlier): nothing was admitted
            # under this key. `factory status` is the explicit reconcile —
            # abort.
            lock_release(job / JOB_LOCK_NAME, pid=None)
            receipt_state(
                job, "aborted",
                "no submission was made; cleared by operator inspection")
            out.pass_("job aborted safely")
            return ctx
        elif state == "failed":
            # A no-run-id failure is already terminal truth: the run verb
            # finalized it pre-submit, or the replay budget above declared
            # the submission dead. Nothing was admitted, nothing is in
            # flight — leave the recorded error exactly where it landed
            # rather than rewriting it into a silent abort.
            return ctx
        else:
            out.warn(f"no run id on a '{state}' receipt — inspect before retrying")
            ctx.rc = 2
            ctx.uncertainty.append({
                "kind": "receipt-inconsistent",
                "message": f"'{state}' receipt has no run id"})
            return ctx

    # Delivery authority is a submit-time binding: proxy mode resolved gh's
    # credential into the run env; App mode bound ZEROSHOT_GITHUB_TOKEN_FILE,
    # which the delivery adapter re-opens per issuance — control's re-mint
    # pushes land without any action here. `zeroshot connection set` after
    # submission does NOT reach a running controller, so there is no refresh
    # step at this boundary.
    p = _run(["zeroshot", "status", run_id], merged=True)
    if p.returncode != 0:
        out.warn(f"zeroshot status failed for {run_id} — observation "
                 "inconclusive; receipt untouched (retry later)")
        ctx.rc = 2
        ctx.status_failed = p.stdout.strip()[:400]
        ctx.uncertainty.append({
            "kind": "observation-failed",
            "message": f"zeroshot status exited {p.returncode}: "
                       f"{p.stdout.strip()[:200]}"})
        return ctx
    ctx.run_status_raw = p.stdout
    ctx.run_status = _json_maybe(p.stdout)
    if ctx.run_status is None:
        # A zero-exit status whose payload cannot be read (warning noise in
        # the merged stream, or an unknown shape) is an inconclusive
        # observation — the run may be terminal — never a confident "live".
        for line in p.stdout.splitlines()[:40]:
            out.note(line)
        out.warn(f"zeroshot status for {run_id} was not parseable — "
                 "observation inconclusive; receipt untouched (retry later)")
        ctx.rc = 2
        ctx.status_failed = p.stdout.strip()[:400]
        ctx.uncertainty.append({
            "kind": "observation-failed",
            "message": "zeroshot status output was not parseable: "
                       f"{p.stdout.strip()[:200]}"})
        return ctx
    for line in json.dumps(ctx.run_status, indent=2).splitlines()[:60]:
        out.note(line)

    phase = extract_phase(ctx.run_status)
    tr = terminal_result(ctx.run_status)
    term = term_text(tr) if tr is not None else ""
    urls = collect_urls(ctx.run_status)
    if urls:
        out.note("delivery links:")
        for u in urls:
            out.note(u)

    if run_terminal(ctx.run_status):
        # A positively observed terminal result belongs on the receipt
        # regardless of lock state — the lock only gates clearing ITSELF
        # (pid=None sweeps residue a killed verb left, never a live one).
        had_lock = (job / JOB_LOCK_NAME).exists()
        receipt_state(job, "terminal", f"terminal: {term or phase}", run_id)
        if had_lock and lock_release(job / JOB_LOCK_NAME, pid=None):
            out.pass_(f"terminal state confirmed ({term or phase}); "
                      "stale run lock cleared")
        else:
            out.pass_(f"terminal state confirmed ({term or phase})")
        out.note("keep the checkout, job receipt and logs until the PR is "
                 "reviewed and merged")
        out.note("then sweep it with: devenv --profile factory shell "
                 f"factory done {job}")
    else:
        out.note(f"run is live ({phase or 'unknown'}); disconnecting the "
                 "observer does not stop it")
    return ctx


# ------------------------------------------------------------ contract ----

def build_observation(job: Path, ctx: Ctx) -> dict[str, Any]:
    """Project reconciled state using the worker's lazy version probe."""
    return _build_observation(job, ctx, zs_major)


# ----------------------------------------------------------------- verbs --

def _list_known_jobs(print_fn=print) -> None:
    for j in _iter_jobs():
        st = (_json_file(j / "receipt.json") or {}).get("state", "?")
        suffix = " [locked]" if lock_held(j / JOB_LOCK_NAME) else ""
        print_fn(f"  {j}  {st}{suffix}")


def _resolve_job(arg: str | None, out: Out, verb: str,
                 list_jobs: bool) -> Path | None:
    if not arg:
        live = live_jobs()
        if len(live) == 1:
            arg = str(live[0][0])
            out.note(f"defaulting to the one live job: {arg}")
        elif list_jobs:
            print(f"no single live job ({len(live)} live); known jobs:")
            _list_known_jobs()
            return None
        else:
            out.fail(f"{verb}: no JOB_DIR and {len(live)} live jobs — "
                     "name the job dir")
    return Path(os.path.expanduser(arg.rstrip("/")))


def cmd_status(args: list[str], out: Out) -> int:
    json_mode = "--json" in args
    if json_mode:
        out.machine = True   # alias of `observe`: contract owns stdout
    arg = None
    for a in args:
        if a == "--json":
            continue
        elif a.startswith("-"):
            out.fail(f"status: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"status: extra argument {a}")
    job = _resolve_job(arg, out, "status", list_jobs=True)
    if job is None:
        return 0
    ctx = reconcile(job, out)
    if json_mode:
        print(json.dumps(build_observation(job, ctx), indent=2))
        return 0
    return ctx.rc


def cmd_observe(args: list[str], out: Out) -> int:
    arg = None
    for a in args:
        if a.startswith("-"):
            out.fail(f"observe: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"observe: extra argument {a}")
    job = _resolve_job(arg, out, "observe", list_jobs=False)
    if job is None:
        return 1
    ctx = reconcile(job, out)
    print(json.dumps(build_observation(job, ctx), indent=2))
    return 0


def cmd_stop(args: list[str], out: Out) -> int:
    expect: str | None = None
    arg = None
    for a in args:
        if a.startswith("--expect-run="):
            expect = a.split("=", 1)[1]
            # An empty expectation would match an unbound receipt's
            # empty runId and fall through to reconcile() — which can
            # replay a frozen submission. There is no confirmed run to
            # guard, so refuse outright.
            if not expect:
                out.fail("stop: --expect-run requires a non-empty "
                         "run id")
        elif a.startswith("-"):
            out.fail(f"stop: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"stop: extra argument {a}")
    job = _resolve_job(arg, out, "stop", list_jobs=False)
    if job is None:
        return 1
    if not (job / "receipt.json").exists():
        out.fail(f"stop: {job} is not a factory job directory")

    receipt = _json_file(job / "receipt.json") or {}
    run_id = receipt.get("runId") or ""
    # --expect-run=N: the caller previewed run N; if the receipt was
    # re-bound since, refuse rather than stop a run nobody confirmed.
    if expect is not None and run_id != expect:
        out.fail(f"stop: receipt binds run {run_id or 'none'}, expected "
                 f"{expect or 'none'} — refusing")
    if not run_id:
        out.note("no run id recorded; nothing to force-stop — reconciling instead")
        return reconcile(job, out).rc

    out.note(f"force-stopping run {run_id} ...")
    p = _run(["zeroshot", "force-stop", run_id], merged=True)
    if p.returncode == 0:
        parsed = _json_maybe(p.stdout)
        if parsed is not None:
            for line in json.dumps(parsed, indent=2).splitlines()[:20]:
                out.note(line)
        else:
            for line in p.stdout.splitlines()[:20]:
                out.note(line)
    else:
        out.warn(f"force-stop returned an error (run may already be "
                 f"terminal): {p.stdout.strip()}")
    # force-stop is asynchronous — poll until the controller reports terminal.
    tries = int(os.environ.get("FACTORY_STOP_POLL_TRIES", "7"))
    nap = float(os.environ.get("FACTORY_STOP_POLL_SECONDS", "3"))
    for _ in range(tries):
        time.sleep(nap)
        if run_terminal(_json_maybe(
                _run(["zeroshot", "status", run_id]).stdout)):
            break
    if expect is not None:
        # Guarded callers (the dashboard) bound run_id on the same receipt
        # snapshot checked at entry — but the coordinator may re-bind that
        # receipt while we work. Don't reconcile (a receipt write against a
        # binding we no longer own) and don't take the verdict from the
        # receipt: judge by the run's own status and leave reconciliation
        # to the coordinator's status passes.
        if run_terminal(_json_maybe(
                _run(["zeroshot", "status", run_id]).stdout)):
            out.note(f"run {run_id} confirmed terminal — receipt "
                     "reconciliation is left to the coordinator")
            return 0
        out.warn(f"stop unconfirmed: run {run_id} is not known-terminal — "
                 "ownership stays with the caller; the coordinator's "
                 "status pass reconciles")
        return 2
    # A stop request is not a stop confirmation: refresh the receipt, then
    # only exit 0 when the run is positively terminal. Callers that treat a 0
    # as "stopped" would otherwise release ownership of a still-spending run.
    reconcile(job, out)
    rstate = (_json_file(job / "receipt.json") or {}).get("state")
    if rstate == "terminal" or run_terminal(_json_maybe(
            _run(["zeroshot", "status", run_id]).stdout)):
        return 0
    out.warn(f"stop unconfirmed: run {run_id} is not known-terminal — "
             "ownership stays with the caller; reconcile via "
             f"'factory status {job}'")
    return 2


def cmd_lineage_check(args: list[str], out: Out) -> int:
    """`lineage-check JOB_DIR` — nonzero while the bound run's resume chain
    has a live or unaccountable member. `run --rework` gates on it: a
    terminal receipt proves only that the bound run finished, not that a
    resumed successor released the shared checkout."""
    arg = args[0] if args else None
    job = _resolve_job(arg, out, "lineage-check", list_jobs=False)
    if job is None:
        return 1
    if not (job / "receipt.json").exists():
        out.fail(f"lineage-check: {job} is not a factory job directory")
    receipt = _json_file(job / "receipt.json") or {}
    run_id = receipt.get("runId") or ""
    if not run_id:
        return 0   # never submitted — no run can hold the checkout
    st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
    if st is not None:
        lineage_obstruction(out, "lineage-check", run_id, st)
    return 0


def cmd_done(args: list[str], out: Out) -> int:
    """`factory done [JOB_DIR] [--force] [--no-archive] [--keep-checkout]
    [--dry-run] [--expect-run=RUN]` — the CLI owns the arguments and the
    target; the completion module owns the lock, the gates and the sweep."""
    force = 0
    archive = 1
    keep_checkout = dry_run = False
    expect: str | None = None
    arg = None
    for a in args:
        if a == "--force":
            force = 1
        elif a == "--no-archive":
            archive = 0
        elif a == "--keep-checkout":
            keep_checkout = True
        elif a == "--dry-run":
            dry_run = True
        elif a.startswith("--expect-run="):
            expect = a.split("=", 1)[1]
            if not expect:
                out.fail("done: --expect-run requires a non-empty "
                         "run id")
        elif a in ("-h", "--help"):
            print("factory done JOB_DIR [--force] [--no-archive] "
                  "[--keep-checkout] [--dry-run] [--expect-run=RUN]",
                  file=sys.stderr)
            return 0
        elif a.startswith("-"):
            out.fail(f"done: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"done: unexpected argument {a}")
    if not arg:
        live = live_jobs()
        if len(live) == 1:
            arg = str(live[0][0])
            out.note(f"defaulting to the one live job: {arg}")
        else:
            print(f"done: pass a job dir ({len(live)} live); known jobs:",
                  file=sys.stderr)
            _list_known_jobs(lambda m: print(m, file=sys.stderr))
            return 1
    job = Path(os.path.expanduser(arg.rstrip("/")))
    if not (job / "receipt.json").exists():
        out.fail(f"done: {job} is not a factory job directory")
    if not str(job).startswith(str(JOBS_ROOT) + os.sep):
        out.fail(f"done: refusing to sweep outside {JOBS_ROOT}")
    return complete_job(job, expect=expect, force=bool(force),
                        archive=bool(archive), keep_checkout=keep_checkout,
                        dry_run=dry_run, out=out, lock_name=JOB_LOCK_NAME,
                        state_dir=STATE_DIR, work_root=WORK_ROOT, run=_run,
                        lineage_obstruction=lineage_obstruction,
                        gh_authed=gh_authed, cred_host=cred_host,
                        zs_major=zs_major)


def main(argv: list[str]) -> int:
    verb = argv[0] if argv else ""
    args = argv[1:]
    if verb in ("-V", "--version", "version"):
        print(MODULE_VERSION)
        return 0
    if verb == "observe":
        return cmd_observe(args, Out(machine=True))
    if verb == "status":
        return cmd_status(args, Out())
    if verb == "stop":
        return cmd_stop(args, Out())
    if verb == "lineage-check":
        return cmd_lineage_check(args, Out())
    if verb == "done":
        return cmd_done(args, Out())
    # Contract plumbing for bin/factory's run verb — the module owns every
    # receipt/meta write so the record keeps one writer.
    if verb == "receipt-init":
        job, key = Path(args[0]), args[1]
        _atomic_json(job / "receipt.json",
                     {"state": "prepared", "submissionKey": key})
        return 0
    if verb == "receipt-state":
        receipt_state(Path(args[0]), args[1],
                      args[2] if len(args) > 2 else "",
                      args[3] if len(args) > 3 else "")
        return 0
    if verb == "record-delivery-head":
        record_delivery_head(Path(args[0]), args[1] if len(args) > 1 else "")
        return 0
    if verb == "delivery-head":
        print(delivery_head_branch(args[0]))
        return 0
    if verb == "extract-run-id":
        print(extract_run_id(args[0] if args else ""))
        return 0
    if verb == "repo-resources":
        return cmd_repo_resources(args)
    # Lock plumbing for bin/factory's run verb — job-scoped locking plus the
    # checkout guard and the short submit mutex (see "job locks" above).
    if verb == "job-lock":
        return cmd_job_lock(args, Out())
    if verb == "ws-lock":
        return cmd_ws_lock(args, Out())
    if verb == "submit-lock":
        return cmd_submit_lock(args, Out())
    if verb == "ws-check":
        return cmd_ws_check(args, Out())
    if verb == "live-jobs":
        return cmd_live_jobs(args, Out())
    print(f"factory_job: unknown verb {verb!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
