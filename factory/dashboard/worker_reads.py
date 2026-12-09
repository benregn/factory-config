"""Read-only worker snapshot, run detail and bounded log adapters."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from factory.control.transport import FactoryError, TransientError


@dataclass
class JobDetail:
    """What one job page needs from the worker, read once.

    `run_id` is the run the page is about — the worker receipt wins, the
    coordinator row is the fallback. `drift` says the two disagree, and
    the page then refuses to offer resume.
    """

    run_id: str = ""
    drift: bool = False
    snapshot: dict = field(default_factory=dict)
    status: Any = None
    status_error: str = ""
    checkpoints: list[str] = field(default_factory=list)


def job_snapshot(runner, cache, ttl, job_dir: str, fresh: bool = False) -> dict:
    key = f"snap:{job_dir}"
    if not fresh:
        hit = cache.get(key, ttl)
        if hit is not None:
            return hit
    rp = runner.remote_path
    remote = (
        f"cat {rp(job_dir + '/receipt.json')} 2>/dev/null; "
        f"printf '\\n==META==\\n'; "
        f"cat {rp(job_dir + '/meta.json')} 2>/dev/null; true"
    )
    try:
        out = runner.ssh(remote, timeout=30)
        rec, _, meta = out.partition("\n==META==\n")
        snap = {
            "receipt": json.loads(rec) if rec.strip() else None,
            "meta": json.loads(meta) if meta.strip() else None,
        }
    except (FactoryError, TransientError) as e:
        snap = {"_error": str(e)}
    except json.JSONDecodeError as e:
        snap = {"_error": f"snapshot unparsable: {e}"}
    cache.put(key, snap)
    return snap


def job_detail(runner, cache, ttl, ztool, job: dict, fresh: bool = False) -> JobDetail:
    """Read the worker side of one job page: the snapshot first, then the
    run it binds.

    The order is the contract. The snapshot decides the run id, so it is
    read first; status and checkpoints follow, and only for a run that
    exists. A status failure must not swallow the checkpoints — the
    resume form needs them.
    """
    detail = JobDetail()
    if job.get("job_dir"):
        detail.snapshot = job_snapshot(runner, cache, ttl, job["job_dir"], fresh=fresh)
    snap = detail.snapshot
    receipt = {} if "_error" in snap else (snap.get("receipt") or {})
    rec_run = receipt.get("runId") or ""
    db_run = job.get("run_id") or ""
    detail.drift = bool(rec_run and db_run and rec_run != db_run)
    detail.run_id = rec_run or db_run
    if not detail.run_id:
        return detail
    try:
        detail.status = json.loads(ztool("status", detail.run_id))
    except (FactoryError, TransientError, json.JSONDecodeError) as e:
        detail.status_error = str(e)
    try:
        data = json.loads(ztool("checkpoints", detail.run_id))
    except (
        FactoryError,
        TransientError,
        json.JSONDecodeError,
    ):
        data = None
    items = data.get("checkpoints") if isinstance(data, dict) else data
    if isinstance(items, list):
        detail.checkpoints = [
            str(c.get("id") or c.get("checkpointId") or c)
            if isinstance(c, dict)
            else str(c)
            for c in items
        ]
    return detail


def logs_tail(runner, cfg, log_timeout, run_id: str, lines: int) -> str:
    """Bounded tail of `zeroshot logs`. On zeroshot 16 the verb follows
    the live stream, so the remote `timeout` bounds it and `tail`
    selects the tail — a run still streaming returns its partial tail
    (rc 124) instead of nothing.

    The producer's exit status rides inside the stream as a
    __FACTORY_RC__ line: a plain `cmd | tail` would report tail's
    success and silently drop a producer failure."""
    t = log_timeout
    remote = (
        f"cd {runner.remote_path(cfg.driver_dir)} && "
        f"{{ timeout -k 2s {t}s "
        f"{runner.remote_path(cfg.devenv_bin)} --profile factory"
        f" shell zeroshot logs {runner.remote_arg(run_id)}"
        f' 2>&1; echo "__FACTORY_RC__$?"; }}'
        f" | tail -n {lines + 1}"
    )
    p = runner.probe(remote, timeout=t + 25)
    out = p.stdout
    m = re.search(r"__FACTORY_RC__(\d+)\s*$", out)
    if p.returncode != 0 or not m:
        raise FactoryError(f"logs rc={p.returncode}: {p.stderr.strip()[:300]}")
    rc = int(m.group(1))
    out = out[: m.start()].rstrip("\n")
    if rc in (124, 137):
        # timeout's own verdicts: TERM cutoff, or KILL at the -k
        # deadline for a producer ignoring TERM — either way the
        # collected tail is real data, labeled as truncated.
        out += f"\n— stream cut off after {t}s (still live) —"
    elif rc != 0:
        raise FactoryError(f"zeroshot logs exited {rc}: {out[-300:] or '(no output)'}")
    return out
