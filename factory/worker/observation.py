"""Project reconciled worker state into the factory.job/v1 contract."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

from .files import _json_file, parse_iso, utcnow
from .status import (
    _PR_URL_RE,
    collect_urls,
    delivery_head_branch,
    extract_phase,
    get_lineage,
    term_text,
    terminal_result,
)

CONTRACT = "factory.job/v1"
_TERM_BAD = re.compile(r"(?i)fail|stop|cancel|abort|error")


def build_observation(job: Path, ctx: Any, zs_major) -> dict[str, Any]:
    """Assemble factory.job/v1 from the post-reconcile receipt, meta, and
    this pass's run-status observation."""
    receipt = _json_file(job / "receipt.json")
    receipt = receipt if isinstance(receipt, dict) else {}
    meta = ctx.meta if ctx.meta_ok else {}
    run_id = receipt.get("runId") or None
    state = receipt.get("state")
    note = receipt.get("note") or ""

    uncertainty = list(ctx.uncertainty)
    if not ctx.meta_ok:
        uncertainty.append(
            {
                "kind": "meta-unreadable",
                "message": "meta.json is missing or unreadable; frozen fields "
                "(workspace, deadline, delivery head) cannot be served",
            }
        )
    delivery_head = meta.get("deliveryHead") or ""
    if not delivery_head:
        major = zs_major()
        if major is not None and major >= 16:
            delivery_head = meta.get("featureBranch") or ""
        elif run_id:
            delivery_head = delivery_head_branch(run_id)
    delivery_head = delivery_head or None

    # A rework round re-freezes the clock: the deadline measures from the
    # round's input freeze (meta.rework.frozenAt), not the original submit.
    created = parse_iso(
        (meta.get("rework") or {}).get("frozenAt") or meta.get("createdAt")
    )
    minutes = meta.get("stopDeadlineMinutesFromSubmit")
    deadline = None
    try:
        if created is not None and minutes is not None:
            deadline = (created + timedelta(minutes=float(minutes))).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
    except (
        TypeError,
        ValueError,
    ):
        deadline = None

    run: dict[str, Any] | None = None
    if ctx.run_status is not None:
        tr = terminal_result(ctx.run_status)
        run = {
            "phase": extract_phase(ctx.run_status) or None,
            "terminal": (
                {
                    "status": (tr.get("status") or "done")
                    if isinstance(tr, dict)
                    else str(tr),
                    "reason": tr.get("reason") if isinstance(tr, dict) else None,
                }
                if tr is not None
                else None
            ),
            "urls": collect_urls(ctx.run_status),
            "lineage": get_lineage(ctx.run_status),
        }
        lin = run["lineage"]
        if lin.get("resumedFrom") or lin.get("successorRunId"):
            uncertainty.append(
                {
                    "kind": "resume-lineage",
                    "message": f"resumedFrom={lin.get('resumedFrom')} "
                    f"successorRunId={lin.get('successorRunId')}",
                }
            )

    terminal = None
    if run and run["terminal"]:
        word = run["terminal"]["status"]
        tnote = note or f"terminal: {term_text(terminal_result(ctx.run_status))}"
        terminal = {
            "status": word,
            "note": tnote,
            "ok": not _TERM_BAD.search(f"{word} {tnote}"),
        }
    elif state == "terminal":
        word = note.removeprefix("terminal: ").strip() or None
        terminal = {"status": word, "note": note, "ok": not _TERM_BAD.search(note)}
    if state == "submitting" and not any(
        u["kind"] == "submit-outcome-unknown" for u in uncertainty
    ):
        uncertainty.append(
            {
                "kind": "submit-outcome-unknown",
                "message": "receipt is 'submitting'; the submission outcome is "
                "unconfirmed",
            }
        )

    pr = None
    done_pr = _json_file(job / "done" / "pr.json")
    if isinstance(done_pr, dict) and done_pr.get("number"):
        pr = {
            "url": done_pr.get("url"),
            "number": done_pr.get("number"),
            "state": done_pr.get("state"),
            "headRefName": done_pr.get("headRefName"),
            "verified": True,
            "source": "done",
        }
    elif run:
        pr_url = next((u for u in run["urls"] if _PR_URL_RE.search(u)), None)
        if pr_url:
            m = _PR_URL_RE.search(pr_url)
            assert m is not None  # pr_url passed the same pattern above
            pr = {
                "url": pr_url,
                "number": int(m.group(1)),
                "state": None,
                "headRefName": None,
                "verified": False,
                "source": "status",
            }

    error = None
    if state == "failed":
        error = {"kind": "job-failed", "message": note}

    return {
        "contract": CONTRACT,
        "jobId": job.name,
        "submissionKey": receipt.get("submissionKey"),
        "jobDir": str(job),
        "workspace": meta.get("workspace"),
        "repository": meta.get("repository"),
        "issue": meta.get("issue"),
        "attempt": meta.get("attempt"),
        "featureBranch": meta.get("featureBranch"),
        "baseBranch": meta.get("baseBranch"),
        "baseSha": meta.get("baseSha"),
        "createdAt": meta.get("createdAt"),
        "rework": meta.get("rework") or None,
        "stopDeadlineMinutesFromSubmit": minutes,
        "deadline": deadline,
        "deliveryHead": delivery_head,
        "phase": state,
        "runId": run_id,
        "note": note or None,
        "terminal": terminal,
        "run": run,
        "pr": pr,
        "error": error,
        "uncertainty": uncertainty,
        "observedAt": utcnow(),
    }
