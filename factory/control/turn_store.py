"""Turn persistence facade — grouped turn lifecycle over the jobs row's
turn-bookkeeping columns (turn_key, turn_pending_cursor, turn_input,
turn_seq, turn_failures, turn_dispatched_at, turn_stages_done,
turn_stopping, plan_cursor).

The invariants that live here: `commit_turn` is the only cursor commit,
the clear-triple exists exactly once, retirement owns its slot-release
write. The coordinator composes dispatch/apply around the verbs; this
facade owns durable turn state only — hotness and poll dues stay in-memory
there.
"""

from __future__ import annotations

from typing import Any

from .models import PRE_IMPLEMENTATION, Job, State, iso, utcnow
from .storage import Database

# The pending-record clear — exactly once, here. Every verb that releases
# an in-flight turn (commit, strike-clear, bound decline, retirement
# release, defensive drop) clears the same triple.
_PENDING_CLEAR: dict[str, Any] = {
    "turn_key": None,
    "turn_input": None,
    "turn_pending_cursor": None,
}


class TurnStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # --------------------------------------------------------------- verbs --

    def begin_turn(
        self,
        job: Job,
        *,
        key: str,
        cursor: int,
        frozen_input: str,
        seq: int,
    ) -> Job:
        """Persist the pending record BEFORE the worker effect: key,
        batch cursor, frozen input, sequence, dispatch stamp — one
        row-write."""
        return self.db._update(
            job,
            turn_key=key,
            turn_pending_cursor=cursor,
            turn_input=frozen_input,
            turn_seq=seq,
            turn_dispatched_at=iso(utcnow()),
        )

    def note_turn_redispatched(self, job: Job) -> Job:
        """A redrive of the byte-identical freeze re-stamps the clock —
        the deadline budget restarts with each dispatch attempt."""
        return self.db._update(job, turn_dispatched_at=iso(utcnow()))

    def commit_turn(self, job: Job, stage: str) -> Job:
        """The only cursor commit: pending cursor → plan_cursor, the
        dispatched stage appended to typed stages-done, the triple
        cleared, the failure budget reset — one row-write."""
        done = job.turn_stages_done
        if stage and stage not in done:
            done += (stage,)
        return self.db._update(
            job,
            plan_cursor=job.turn_pending_cursor,
            turn_failures=0,
            turn_stages_done=done,
            **_PENDING_CLEAR,
        )

    def clear_pending_turn(self, job: Job) -> Job:
        """The column triple alone — the defensive drop when the freeze is
        unreadable, so the batch redetects and refreezes."""
        return self.db._update(job, **_PENDING_CLEAR)

    def _strike_fields(self, job: Job, clear_pending: bool, **extra) -> dict:
        """The shared failure-write shape: one consecutive strike, the
        pending record cleared only when the caller's policy says so."""
        fields = {"turn_failures": job.turn_failures + 1, **extra}
        if clear_pending:
            fields.update(_PENDING_CLEAR)
        return fields

    def record_turn_failure(self, job: Job, *, clear_pending: bool) -> Job:
        """One consecutive-failure strike, sub-bound. clear_pending drops
        the pending record so the batch redetects; application retries
        keep it (a crash between apply steps must re-observe the same
        frozen output)."""
        return self.db._update(job, **self._strike_fields(job, clear_pending))

    def decline_failed_turn(
        self,
        job: Job,
        *,
        digest: str | None,
        reason: str,
        clear_pending: bool,
    ) -> Job:
        """The failure-bound landing: decline the content that failed into
        needs-decision with the frozen input's digest (computed
        caller-side — the freeze is the coordinator's to read). A
        retiring turn keeps its key/input until the run is confirmed
        terminal: the stopping bookkeeping owns the slot, not this
        write."""
        return self.db._update(
            job,
            state=State.NEEDS_DECISION,
            **self._strike_fields(
                job,
                clear_pending,
                content_digest=digest,
                fail_reason=reason,
            ),
        )

    def begin_turn_retirement(self, job: Job) -> Job:
        """The durable stopping flag: survives restarts, keeps the worker
        slot owned until the observe loop confirms the run terminal."""
        return self.db._update(job, turn_stopping=True)

    def release_retired_turn(self, job: Job) -> Job:
        """Confirmed-terminal release: bookkeeping and the slot go
        together — the triple plus the stopping flag, one row-write."""
        return self.db._update(job, turn_stopping=False, **_PENDING_CLEAR)

    def turn_lifecycle_rows(self) -> list[Job]:
        """Rows the turn lifecycle touches: anything in a planning stage,
        plus strays whose in-flight turn outlived the stage (a promotion to
        queued clears no bookkeeping — the output still applies)."""
        rows = self.db._conn.execute(
            "SELECT * FROM jobs WHERE state IN (?, ?, ?)"
            "   OR turn_key IS NOT NULL ORDER BY id",
            [str(s) for s in PRE_IMPLEMENTATION],
        ).fetchall()
        return [Job.from_row(r) for r in rows]
