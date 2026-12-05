"""Worker lock ownership and stale-holder filesystem primitives."""

from __future__ import annotations

import fcntl
import os
import shutil
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .files import _atomic_json, _json_file, utcnow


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


@contextmanager
def _lock_guard() -> Generator[None]:
    locks_dir = (
        Path(
            os.environ.get(
                "FACTORY_STATE_DIR", str(Path.home() / ".local/state/factory")
            )
        )
        / "locks"
    )
    # Serialize changes to the directory locks, not the verbs themselves.
    # The guard inode must never be unlinked: all contenders lock the same
    # file even when a stale lock directory is removed and recreated.
    locks_dir.mkdir(parents=True, exist_ok=True)
    with (locks_dir / ".guard").open("ab") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        yield


def _remove_lock(lock: Path) -> None:
    if lock.is_dir() and not lock.is_symlink():
        shutil.rmtree(lock)
    else:
        lock.unlink(missing_ok=True)


def lock_acquire(
    lock: Path,
    *,
    verb: str,
    pid: int,
    wait: float,
    out: Any,
    label: str,
    target: str = "",
) -> None:
    """Take `lock` or fail. Reclaim stale locks without racing another
    process between mkdir and publishing its holder."""
    deadline = time.monotonic() + max(wait, 0.0)
    while True:
        try:
            with _lock_guard():
                holder = _lock_holder(lock)
                hpid = holder.get("pid")
                if not _pid_alive(hpid):
                    _remove_lock(lock)
                    lock.mkdir(parents=True)
                    _atomic_json(
                        lock / "holder",
                        {
                            "pid": pid,
                            "verb": verb,
                            "startedAt": utcnow(),
                            "target": target,
                        },
                    )
                    return
        except OSError as e:
            out.fail(f"{label}: cannot take lock {lock}: {e}")
        if time.monotonic() >= deadline:
            out.fail(
                f"{label}: locked by {holder.get('verb', '?')} pid "
                f"{hpid} since {holder.get('startedAt', '?')}"
                f"{f' ({target})' if holder.get('target') else ''}"
                " — a live verb owns it"
            )
        time.sleep(0.5)


def lock_release(lock: Path, pid: int | None) -> bool:
    """Drop the lock. pid=None is the administrative form (reconcile/done
    sweeping residue): it removes only a lock whose holder is dead or
    absent, never a live verb's. With a pid, removes only that pid's own
    lock — or the holderless residue a killed writer left behind."""
    try:
        with _lock_guard():
            holder = _lock_holder(lock)
            if pid is not None and "pid" in holder and holder["pid"] != pid:
                return False
            if pid is None and _pid_alive(holder.get("pid")):
                return False
            _remove_lock(lock)
    except OSError:
        return False
    return True
