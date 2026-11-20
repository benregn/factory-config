"""Read-only worker snapshot and bounded log adapters."""
from __future__ import annotations

import json
import re

from coordinator.factory_transport import FactoryError, TransientError


def job_snapshot(runner, cache, ttl, job_dir: str, fresh: bool = False) -> dict:
    key = f"snap:{job_dir}"
    if not fresh:
        hit = cache.get(key, ttl)
        if hit is not None:
            return hit
    rp = runner._rp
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
        f"cd {runner._rp(cfg.driver_dir)} && "
        f"{{ timeout -k 2s {t}s "
        f"{runner._rp(cfg.devenv_bin)} --profile factory"
        f" shell zeroshot logs {runner._arg(run_id)}"
        f' 2>&1; echo "__FACTORY_RC__$?"; }}'
        f" | tail -n {lines + 1}"
    )
    p = runner._ssh_remote(remote, timeout=t + 25)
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
        raise FactoryError(
            f"zeroshot logs exited {rc}: {out[-300:] or '(no output)'}"
        )
    return out
