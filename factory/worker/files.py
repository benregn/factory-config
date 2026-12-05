"""Worker receipt and timestamp filesystem primitives."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_file(p: Path) -> Any:
    try:
        return json.loads(p.read_text())
    except (
        OSError,
        json.JSONDecodeError,
    ):
        return None


def _json_maybe(s: str) -> Any:
    """Parse JSON, or None when the payload is not JSON — the caller's
    observation is inconclusive, never an exception."""
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return None


def _ledger_run_id(job: Path) -> str:
    """The newest runId in the job's runs ledger — the delivery identity
    of the last round that actually bound a run. Receipts are per-round:
    a rework round that dies before submitting leaves a receipt with no
    runId, and must not erase the evidence that an earlier round
    delivered. The worker's `done` and the completion sweep read the same
    ledger through this one reader."""
    try:
        lines = (job / "runs.jsonl").read_text().splitlines()
    except OSError:
        return ""
    run_id = ""
    for line in lines:
        rec = _json_maybe(line)
        rid = (rec.get("receipt") or {}).get("runId") if isinstance(rec, dict) else None
        if rid:
            run_id = rid
    return run_id


def _atomic_json(p: Path, data: Any) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data) + "\n")
    tmp.replace(p)


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
