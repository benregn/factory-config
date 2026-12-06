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

from .models import PRE_IMPLEMENTATION, Job
from .storage import Database


class TurnStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def turn_lifecycle_rows(self) -> list[Job]:
        """Rows the turn lifecycle touches: anything in a planning stage,
        plus strays whose in-flight turn outlived the stage (a promotion to
        queued clears no bookkeeping — the output still applies)."""
        rows = self.db.conn.execute(
            "SELECT * FROM jobs WHERE state IN (?, ?, ?)"
            "   OR turn_key IS NOT NULL ORDER BY id",
            [str(s) for s in PRE_IMPLEMENTATION],
        ).fetchall()
        return [Job.from_row(r) for r in rows]
