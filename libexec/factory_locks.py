"""Worker lock ownership and stale-holder filesystem primitives."""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

if __package__:
    from .factory_files import _atomic_json, _json_file, utcnow
else:
    from factory_files import _atomic_json, _json_file, utcnow

def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _lock_holder(lock: Path) -> dict[str, Any]:
    h = _json_file(lock / "holder")
    return h if isinstance(h, dict) else {}


def lock_held(lock: Path) -> bool:
    """A lock counts only while its holder pid is alive."""
    return lock.exists() and _pid_alive(_lock_holder(lock).get("pid"))


def lock_acquire(lock: Path, *, verb: str, pid: int, wait: float,
                 out: Any, label: str, target: str = "") -> None:
    """Take `lock` or fail. A live holder refuses (or is waited out under
    --wait); a dead or holderless lock is stale and gets broken. The
    break-then-mkdir loop re-checks on every pass, so two contenders that
    both see stale still resolve to exactly one winner."""
    deadline = time.monotonic() + max(wait, 0.0)
    while True:
        try:
            lock.mkdir(parents=True)
        except FileExistsError:
            holder = _lock_holder(lock)
            hpid = holder.get("pid")
            if _pid_alive(hpid):
                if time.monotonic() < deadline:
                    time.sleep(0.5)
                    continue
                out.fail(
                    f"{label}: locked by {holder.get('verb', '?')} pid "
                    f"{hpid} since {holder.get('startedAt', '?')}"
                    f"{f' ({target})' if holder.get('target') else ''}"
                    " — a live verb owns it")
            # Stale: holder pid dead, or a crash between mkdir and the
            # holder write left the dir empty.
            if lock.is_dir():
                shutil.rmtree(lock, ignore_errors=True)
            else:
                lock.unlink(missing_ok=True)
            continue
        except OSError as e:
            out.fail(f"{label}: cannot take lock {lock}: {e}")
        _atomic_json(lock / "holder", {
            "pid": pid, "verb": verb, "startedAt": utcnow(),
            "target": target})
        return


def lock_release(lock: Path, pid: int | None) -> bool:
    """Drop the lock. pid=None is the administrative form (reconcile/done
    sweeping residue): it removes only a lock whose holder is dead or
    absent, never a live verb's. With a pid, removes only that pid's own
    lock — or the holderless residue a killed writer left behind."""
    holder = _lock_holder(lock)
    if pid is not None and "pid" in holder and holder["pid"] != pid:
        return False
    if pid is None and _pid_alive(holder.get("pid")):
        return False
    if lock.is_dir():
        shutil.rmtree(lock, ignore_errors=True)
    else:
        lock.unlink(missing_ok=True)
    return not lock.exists()
