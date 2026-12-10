"""Submission-lifecycle chassis shared by worker verbs.

Owns the durable primitives behind job and turn submissions: atomic receipt
writes, conservative run-id extraction, the bounded replay-and-bind recovery
machine, the stop-confirmation poll, and the subprocess runner. The verbs keep
their own dispatch orchestration, observe projections, terminal judgments and
human/machine surfaces.

Invariants:

- at most one run per submission key — recovery replays the exact frozen argv;
- a run id binds only from a clean (rc==0) submit/replay output;
- replay attempts persist in the receipt and the budget reads at call time;
- a stop request is not a stop confirmation — confirmation is a bounded poll
  of positive terminal status.

Blind-close callers must remember the irreducible zombie window: the final
replay may itself admit a run and lose the reply, leaving a run no receipt
binds. The executor exposes no submission-key listing that could close it.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from .files import _atomic_json, _json_file, _json_maybe, utcnow
from .status import run_terminal

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_FALLBACK_RUN_RE = re.compile(r"run[_-][A-Za-z0-9]+")


def receipt_state(dir: Path, state: str, note: str = "", run_id: str = "") -> None:
    r = dir / "receipt.json"
    data = _json_file(r) or {}
    data["state"] = state
    data["updatedAt"] = utcnow()
    if note:
        data["note"] = note
    if run_id:
        data["runId"] = run_id
    _atomic_json(r, data)


def receipt_init(dir: Path, key: str, **extra_fields: Any) -> None:
    """Initialize a prepared receipt: the base shape every submission carries,
    plus the caller's identity extras (turns pass stage/issueNumber)."""
    now = utcnow()
    _atomic_json(
        dir / "receipt.json",
        {
            "state": "prepared",
            "submissionKey": key,
            "createdAt": now,
            "updatedAt": now,
            **extra_fields,
        },
    )


def extract_run_id(out: str, *, allow_fallback: bool = True) -> str:
    """Parse the run id out of submit/replay output. `zeroshot list` exposes
    no submission-key projection, so there is no list-based lookup to fall
    back on; recovery replays zeroshot.argv0. The run[_-] fallback is for
    replay output, where the key-scoped executor already bounds what can be
    admitted; initial-submit callers can disallow it."""
    v = _json_maybe(out)
    if isinstance(v, dict):
        rid = v.get("runId") or v.get("id")
        if isinstance(rid, str) and rid:
            return rid
    m = _UUID_RE.search(out)
    if m:
        return m.group(0)
    if not allow_fallback:
        return ""
    m = _FALLBACK_RUN_RE.search(out)
    return m.group(0) if m else ""


def run(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    full_env: dict[str, str] | None = None,
    merged: bool = False,
    stdin: str | None = None,
    timeout: float | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess:
    """Bash $(cmd 2>&1) semantics when merged; missing binary -> rc 127.
    `env` is an overlay on os.environ (credential injection); `full_env`
    replaces the environment wholesale — the sanitized replay environment,
    where keys popped by the caller's submission env must stay absent.
    Overlaying a sanitized env would leak the ambient tokens it removed."""
    e = dict(full_env) if full_env is not None else dict(os.environ)
    if env:
        e.update(env)
    try:
        return subprocess.run(
            argv,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
            text=True,
            cwd=cwd,
            env=e,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            argv, 127, "", f"{argv[0]}: command not found"
        )
    except subprocess.TimeoutExpired as te:
        tout = te.stdout or ""
        if isinstance(tout, bytes):
            tout = tout.decode(errors="replace")
        return subprocess.CompletedProcess(argv, 124, tout, f"timeout: {te}")


def replay_bind(
    dir: Path,
    *,
    env: dict[str, str],
    uncertainty: list[dict[str, str]],
    on_bind=None,
    out=None,
) -> str:
    """Bind a run id by replaying the exact frozen submission.

    The executor dedups by submission key: the replay either returns the run
    the original submit already admitted or starts the run it never did —
    never two runs. Returns the bound run id, or "" when no clean replay
    extracted one. Failed attempts persist in the receipt across processes;
    after FACTORY_REPLAY_BUDGET failures the receipt lands terminally failed.
    """
    argv0 = dir / "zeroshot.argv0"
    if not argv0.exists():
        if out is not None:
            out.warn(
                f"no frozen submission at {argv0} — cannot "
                "reconcile; inspect before retrying"
            )
        uncertainty.append(
            {
                "kind": "submit-outcome-unknown",
                "message": "no frozen submission (zeroshot.argv0) to replay",
            }
        )
        return ""

    receipt = _json_file(dir / "receipt.json") or {}
    state = receipt.get("state")
    if out is not None:
        out.note(
            f"receipt '{state}' with no run id — replaying frozen "
            "submission (idempotent by key)..."
        )
    zs_args = [a.decode() for a in argv0.read_bytes().split(b"\0") if a]
    p = run(
        ["zeroshot", *zs_args, "--detach"],
        full_env=env,
        merged=True,
    )
    (dir / "replay.out").write_text(p.stdout)

    # Authority comes only from a CLEAN replay: a nonzero exit may carry a
    # conflicting run id in its error text — binding that would point
    # stop/status at someone else's run.
    rid = extract_run_id(p.stdout) if p.returncode == 0 else ""
    if rid:
        if on_bind is not None:
            on_bind(rid)
        receipt_state(
            dir, "active", "run reconciled by replaying frozen submission", rid
        )
        if out is not None:
            out.pass_(f"reconciled run id: {rid}")
        return rid

    # A failed replay proves nothing transient or permanent by itself — but
    # it never disproves admission either, so the receipt can only replay.
    # Bounded: deterministic rejections otherwise loop on every observation
    # forever. After the budget the submission is declared dead: nothing
    # admitted (a landed run would have deduped back by key), nothing in
    # flight.
    data = _json_file(dir / "receipt.json") or {}
    attempts = int(data.get("replayAttempts") or 0) + 1
    data["replayAttempts"] = attempts
    _atomic_json(dir / "receipt.json", data)
    budget = int(os.environ.get("FACTORY_REPLAY_BUDGET", "5"))
    if attempts >= budget:
        first = next(
            (
                ln.strip()
                for ln in (dir / "replay.out").read_text(errors="replace").splitlines()
                if ln.strip()
            ),
            "",
        )
        detail = f": {first[:160]}" if first else ""
        receipt_state(
            dir,
            "failed",
            f"submit replay failed {attempts}x, giving up{detail}",
        )
        if out is not None:
            out.warn(
                f"submit replay failed {attempts}x — receipt "
                f"is terminally failed; the submission never "
                f"admitted a run. Fix the cause and re-enqueue."
            )
        return ""
    receipt_state(
        dir,
        "submitting",
        f"submit replay left no run id (rc={p.returncode}); "
        f"inspect replay.out (attempt {attempts}/{budget})",
    )
    if out is not None:
        out.warn(
            f"submit replay yielded no run id "
            f"(rc={p.returncode}) — see {dir}/replay.out; "
            "job stays 'submitting' "
            f"(attempt {attempts}/{budget})"
        )
    uncertainty.append(
        {
            "kind": "submit-outcome-unknown",
            "message": f"submit replay left no run id (rc={p.returncode})",
        }
    )
    return ""


def stop_confirm(
    run_id: str,
    *,
    default_tries: int,
    default_seconds: float,
    out=None,
) -> bool:
    """Poll until zeroshot positively reports run_id terminal.

    FACTORY_STOP_POLL_TRIES / FACTORY_STOP_POLL_SECONDS read at call time;
    the caller's defaults preserve its verb's confirmation window. The poll
    is check-first so an already-terminal run confirms without a pointless
    nap. The last check lands on the window boundary rather than the window
    ending in an unobserved trailing nap. True means positively terminal
    inside the window — never merely that a stop request was accepted.
    """
    del out  # the verbs own their human/machine render of the boolean
    tries = int(os.environ.get("FACTORY_STOP_POLL_TRIES", str(default_tries)))
    nap = float(os.environ.get("FACTORY_STOP_POLL_SECONDS", str(default_seconds)))
    if tries <= 0:
        return False
    for attempt in range(tries + 1):
        st = _json_maybe(run(["zeroshot", "status", run_id]).stdout)
        if st is not None and run_terminal(st):
            return True
        if attempt < tries:
            time.sleep(nap)
    return False
