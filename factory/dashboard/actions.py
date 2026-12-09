"""Serialized dashboard actions and fresh target revalidation."""

from __future__ import annotations

import queue
import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from factory.control.models import ISSUE_URL_RE
from factory.control.transport import FactoryError, TransientError

from .render import utcnow

ACTION_LIMIT = 50


class ConfirmationStore:
    """Single-use, time-limited server-side action confirmations."""

    def __init__(self, ttl: int, clock: Callable[[], float] = time.time) -> None:
        self.ttl = ttl
        self.clock = clock
        self.items: dict[str, tuple[float, dict]] = {}
        self.lock = threading.Lock()

    def issue(self, pending: dict) -> str:
        token = secrets.token_hex(8)
        with self.lock:
            self.items[token] = (self.clock(), pending)
            for k, (ts, _) in list(self.items.items()):
                if self.clock() - ts > self.ttl:
                    del self.items[k]
        return token

    def take(self, token: str) -> dict | None:
        with self.lock:
            hit = self.items.pop(token, None)
        if not hit or self.clock() - hit[0] > self.ttl:
            return None
        return hit[1]


class Action:
    _seq = 0

    def __init__(self, label: str, command: str, fn) -> None:
        Action._seq += 1
        self.seq = Action._seq
        self.label = label
        self.command = command  # human-readable, shown on the page
        self.fn = fn  # () -> str output
        self.status = "queued"  # queued|running|done|failed
        self.output = ""
        self.started = self.ended = ""


class ActionQueue:
    """One worker thread — every mutation serializes here, so two clicks can
    never run verbs concurrently (per-job and cross-job alike)."""

    def __init__(self) -> None:
        self.q: queue.Queue[Action] = queue.Queue()
        self.history: list[Action] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._work, daemon=True).start()

    def submit(self, a: Action) -> Action:
        with self._lock:
            self.history.insert(0, a)
            del self.history[ACTION_LIMIT:]
        self.q.put(a)
        return a

    def get(self, seq: int) -> Action | None:
        with self._lock:
            return next((a for a in self.history if a.seq == seq), None)

    def _work(self) -> None:
        while True:
            a = self.q.get()
            a.status, a.started = "running", utcnow()
            try:
                a.output = a.fn() or "(no output)"
                a.status = "done"
            except (FactoryError, TransientError, ValueError) as e:
                a.output = str(e)
                a.status = "failed"
            except Exception as e:  # noqa: BLE001 — a verb bug must not kill the thread
                a.output = f"unexpected: {e!r}"
                a.status = "failed"
            a.ended = utcnow()


def _receipt_run_id(d: Any, j: dict, fresh: bool = False) -> str:
    """The worker's bound run id — receipt runId from the job dir, or ""."""
    if not j.get("job_dir"):
        return ""
    snap = d.job_snapshot(j["job_dir"], fresh=fresh)
    return (snap.get("receipt") or {}).get("runId") or ""


def peek_run_id(d: Any, j: dict, fresh: bool = False) -> str:
    """Receipt runId if bound, else the coordinator row, else "" — no
    drift check; used where "" is a valid expectation."""
    return _receipt_run_id(d, j, fresh) or j.get("run_id") or ""


def resolved_run_id(d: Any, j: dict, fresh: bool = False) -> str:
    """Same rule as the job page: receipt runId is worker truth, the
    coordinator row is the fallback, disagreement is drift and blocks."""
    rrid = _receipt_run_id(d, j, fresh)
    drid = j.get("run_id") or ""
    if rrid and drid and rrid != drid:
        raise ValueError(
            f"run id drift: worker receipt {rrid} vs coordinator "
            f"{drid} — resolve the drift first"
        )
    rid = rrid or drid
    if not rid:
        raise ValueError("job has no run id")
    return rid


def build_action(
    d: Any, fields: dict, stored: dict | None
) -> tuple[str, str, object, dict]:
    """(label, shown command, thunk, resolved targets).

    Preview (stored=None) resolves job_dir/run_id/checkpoint into
    `resolved`, which confirm_issue stores server-side. A confirmed call
    replays with the stored fields and re-resolves each target FRESH
    (uncached); a mismatch means the state moved underneath the preview
    and the action is rejected as stale. Mutation checks never use the
    20s snapshot cache.
    """
    action = fields.get("action") or ""
    job_id = int(fields.get("job_id") or 0)
    j = d.job(job_id) if job_id else None
    resolved: dict[str, str] = {}

    def bind(name: str, val: str) -> str:
        if stored is not None and stored.get(name) != val:
            raise ValueError(
                f"stale: {name} changed ({stored.get(name)!r} → "
                f"{val!r}) — confirm again"
            )
        resolved[name] = val
        return val

    if action in ("stop", "observe"):
        if not j or not j["job_dir"]:
            raise ValueError(f"{action}: no such job or no job_dir")
        jd = bind("job_dir", j["job_dir"])
        key = j["submission_key"]
        if action == "observe":
            cmd = f"factory observe {jd}  # reconciles; may replay a frozen submission"

            def run() -> str:
                fj = d.job(job_id) or {}
                if fj.get("job_dir") != jd:
                    raise FactoryError(
                        f"stale: job_dir changed ({jd} → {fj.get('job_dir')})"
                    )
                return d.runner.factory(d.cfg.driver_dir, "observe", jd, timeout=300)

            return (f"observe {key}", cmd, run, resolved)
        # stop resolves its run from the receipt INSIDE the verb —
        # --expect-run makes that same receipt snapshot the guard, so a
        # re-bound receipt refuses rather than hitting the wrong run.
        expected = bind("run_id", peek_run_id(d, j, fresh=stored is not None))
        if not expected:
            raise ValueError(
                f"{action}: job has no confirmed run id — nothing to "
                "guard; refusing to send an empty --expect-run"
            )
        cmd = f"factory {action} {jd} --expect-run={expected}"

        def run() -> str:
            fj = d.job(job_id) or {}
            if fj.get("job_dir") != jd:
                raise FactoryError(
                    f"stale: job_dir changed ({jd} → {fj.get('job_dir')})"
                )
            return d.runner.factory(
                d.cfg.driver_dir, action, jd, f"--expect-run={expected}", timeout=300
            )

        return (f"{action} {key}", cmd, run, resolved)

    if action == "resume":
        if not j or not j["job_dir"]:
            raise ValueError("resume: no such job or no job_dir")
        cp = (fields.get("checkpoint") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", cp):
            raise ValueError("resume: checkpoint id required")
        rid = bind("run_id", resolved_run_id(d, j, fresh=stored is not None))
        bind("job_dir", j["job_dir"])
        bind("checkpoint", cp)
        arg = d.runner.remote_arg
        cmd = (
            f"zeroshot resume {rid} --from-checkpoint {cp} --discard-workspace-changes"
        )

        def run() -> str:
            fj = d.job(job_id) or {}
            if fj.get("job_dir") != j["job_dir"]:
                raise FactoryError("stale: job_dir changed")
            # Both bindings, fresh: the coordinator row can drift after
            # confirmation while the receipt stays put — the documented
            # drift rule refuses either way.
            if resolved_run_id(d, fj, fresh=True) != rid:
                raise FactoryError(f"stale: run id changed from {rid}")
            return d.runner.ssh(
                d.guarded_remote(
                    j["job_dir"],
                    rid,
                    f"exec zeroshot resume {arg(rid)} "
                    f"--from-checkpoint {arg(cp)} "
                    "--discard-workspace-changes",
                ),
                timeout=300,
            )

        return (f"resume {j['submission_key']}", cmd, run, resolved)

    if action == "enqueue":
        url = (fields.get("issue_url") or "").strip()
        m = ISSUE_URL_RE.match(url)
        if not m:
            raise ValueError("issue URL must be https://github.com/OWNER/REPO/issues/N")
        if d.cfg.allowed_repo and f"{m.group(1)}/{m.group(2)}" != d.cfg.allowed_repo:
            raise ValueError(
                f"repo {m.group(1)}/{m.group(2)} is not the allowlisted "
                f"{d.cfg.allowed_repo}"
            )
        return (
            "enqueue " + url,
            f"coordinator.py enqueue {url}",
            lambda: d.control_verb("enqueue", url),
            resolved,
        )

    raise ValueError(
        f"unknown action {action!r} — not offered by the "
        "dashboard (tick/poll/flush/rework belong to the "
        "coordinator; done stays on the worker CLI)"
    )
