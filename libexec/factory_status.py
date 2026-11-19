"""Decode zeroshot status data without external reads or reconciliation."""
from __future__ import annotations

import hashlib
import re
from typing import Any

_PR_URL_RE = re.compile(r"/pull/(\d+)$")

_TERM_LIVE_OR_DONE = re.compile(
    r"(?i)finish|complet|fail|stop|cancel|termin|abort|succeed")

# ------------------------------------------------- run status decoding ----
# zeroshot nests the verdict under .status.* (e.g. .status.phase=finished,
# .status.terminalResult.status=failed); search recursively and tolerate the
# flatter shapes other builds emit — these mirror the jq queries bin/factory
# ran on `zeroshot status` output.

def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _phase_candidates(st: Any) -> list[str]:
    if not isinstance(st, dict):
        return []
    inner = st.get("status") if isinstance(st.get("status"), dict) else {}
    vals = [st.get("phase"), st.get("status"), st.get("state"),
            inner.get("phase"), inner.get("status"), inner.get("state")]
    return [v for v in vals if isinstance(v, str)]


def extract_phase(st: Any) -> str:
    c = _phase_candidates(st)
    return c[0] if c else ""


def terminal_result(st: Any) -> Any:
    for o in _walk(st):
        if isinstance(o, dict):
            tr = o.get("terminalResult", o.get("terminal_result"))
            if tr is not None:
                return tr
    return None


def term_text(tr: Any) -> str:
    """"succeeded" | "failed (reason)" — same text the receipt note carried."""
    if isinstance(tr, dict):
        s = tr.get("status") or "done"
        r = tr.get("reason")
        return f"{s} ({r})" if r else str(s)
    return str(tr)


def run_terminal(st: Any) -> bool:
    """True when the status reads as terminal."""
    if not isinstance(st, (dict, list)):
        return False
    if terminal_result(st) is not None:
        return True
    return bool(_TERM_LIVE_OR_DONE.search(" ".join(_phase_candidates(st))))


def collect_urls(st: Any) -> list[str]:
    return sorted({o["url"] for o in _walk(st)
                   if isinstance(o, dict) and isinstance(o.get("url"), str)})


def get_lineage(st: Any) -> dict[str, Any]:
    wr = st.get("workspaceRecovery") if isinstance(st, dict) else None
    if not isinstance(wr, dict):
        return {"resumedFrom": None, "successorRunId": None}
    return {"resumedFrom": wr.get("resumedFrom"),
            "successorRunId": wr.get("successorRunId")}


def delivery_head_branch(run_id: str) -> str:
    """Managed delivery head for zeroshot <=15 local runs:
    `zeroshot/v2-` + first 20 hex chars of sha256(run_id). Derived from the
    run id — the delivery branch, NOT the checkout/feature branch. zeroshot
    >=16 pushes the checked-out branch instead; those receipts carry
    meta.deliveryHead (frozen at submit) and callers must prefer it."""
    return "zeroshot/v2-" + hashlib.sha256(run_id.encode()).hexdigest()[:20]
