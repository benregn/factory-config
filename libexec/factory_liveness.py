"""Read-only liveness and workspace conflict checks for worker jobs."""
from __future__ import annotations

from pathlib import Path

if __package__:
    from .factory_files import _json_file
    from .factory_locks import lock_held
else:
    from factory_files import _json_file
    from factory_locks import lock_held

LIVE_RECEIPT_STATES = frozenset({"active", "submitting", "validated", "prepared"})
JOB_LOCK_NAME = "run.lock"


def _iter_jobs(jobs_root: Path) -> list[Path]:
    if not jobs_root.is_dir():
        return []
    return [j for j in sorted(jobs_root.iterdir()) if j.is_dir()]


def _job_live_basis(job: Path) -> str:
    """Why a job counts as live: its held lock, else its live receipt."""
    if lock_held(job / JOB_LOCK_NAME):
        st = (_json_file(job / "receipt.json") or {}).get("state") or "?"
        return f"verb-locked ({st})"
    st = (_json_file(job / "receipt.json") or {}).get("state") or ""
    return st if st in LIVE_RECEIPT_STATES else ""


def live_jobs(jobs_root: Path) -> list[tuple[Path, str]]:
    """Jobs that can hold a live run — the index the machine-wide marker
    used to be, now computed by scanning receipts + lock holders."""
    return [(j, basis) for j in _iter_jobs(jobs_root)
            if (basis := _job_live_basis(j))]


def ws_conflicts(jobs_root: Path, workspace: Path, exclude: Path | None) -> list[Path]:
    """Live jobs whose meta.workspace resolves to this checkout. A second
    job must never submit over a live run's working tree."""
    try:
        ws = str(workspace.resolve())
    except OSError:
        ws = str(workspace)
    out: list[Path] = []
    for j in _iter_jobs(jobs_root):
        if exclude is not None and j.resolve() == exclude.resolve():
            continue
        if not _job_live_basis(j):
            continue
        meta = _json_file(j / "meta.json") or {}
        jws = meta.get("workspace")
        if jws and str(Path(str(jws)).resolve()) == ws:
            out.append(j)
    return out
