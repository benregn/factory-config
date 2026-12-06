"""SQLite persistence for coordinator jobs.

The schema-shape authority: CREATE TABLE, the ensure-columns ALTER pass,
and row↔dataclass mapping all derive from the row dataclasses (`Job` in
models.py, `OutboxRow`/`EventRow` here) — adding a column is adding a
dataclass field, nothing else. Dead columns die by omission: `tracker` and
`successor_of` are absent from the dataclass, so fresh DBs never have them
and existing DBs carry them inertly (no migration).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from .models import (
    PRE_IMPLEMENTATION,
    Job,
    State,
    col,
    columns_of,
    decode_row,
    encode_value,
    iso,
    utcnow,
)

EVENT_KEEP = 2000  # events rows retained; also the dashboard's read bound,
# so its collapse sees the whole retained history


@dataclass(kw_only=True)
class OutboxRow:
    """An outbox row: kind-scoped per-job comment bookkeeping.

    Turn comments are durable outbox rows too, but unlike the per-job
    status comment they never collapse: each is a distinct conversation
    entry posted once, deduped by the turn key for crash-safe
    re-application.
    """

    __table__: ClassVar = "outbox"

    id: int = col()
    job_id: int = col(ref="jobs(id)")
    comment_body: str = col()
    posted_at: str | None = col(None)
    attempts: int = col(0, sql_default=0)
    kind: str = col("status", sql_default="status")
    turn_key: str | None = col(None)

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> OutboxRow:
        return decode_row(cls, r)


@dataclass(kw_only=True)
class EventRow:
    """An events row: mirror of the journal line the dashboard reads ro."""

    __table__: ClassVar = "events"

    id: int = col()
    at: str = col()
    line: str = col()

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> EventRow:
        return decode_row(cls, r)


_ROW_TYPES = (Job, OutboxRow, EventRow)


def _create_ddl(cls: Any) -> str:
    cols = ",\n".join(f"  {c.ddl}" for c in columns_of(cls))
    extra = "".join(f",\n  {c}" for c in getattr(cls, "__constraints__", ()))
    return f"CREATE TABLE IF NOT EXISTS {cls.__table__} (\n{cols}{extra}\n);"


SCHEMA = "\n".join(
    [
        "PRAGMA journal_mode = WAL;",
        "PRAGMA foreign_keys = ON;",
        *(_create_ddl(cls) for cls in _ROW_TYPES),
    ]
)


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # Ensure-columns: CREATE is a no-op on existing DBs, so every
        # derived column a table lacks is ALTERed in with the same spec.
        for cls in _ROW_TYPES:
            have = {
                r["name"]
                for r in self.conn.execute(f"PRAGMA table_info({cls.__table__})")
            }
            for c in columns_of(cls):
                if c.name not in have:
                    self.conn.execute(f"ALTER TABLE {cls.__table__} ADD COLUMN {c.ddl}")
            self.conn.commit()

    # ------------------------------------------------------------- reads --
    # Parameterized reads — states and ids are domain terms; SQL never
    # crosses the boundary.

    def get(self, job_id: int) -> Job:
        return Job.from_row(
            self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        )

    def jobs_in_states(self, *states: State) -> list[Job]:
        marks = ",".join("?" * len(states))
        rows = self.conn.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY id",
            [str(s) for s in states],
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def job_for_issue(self, repo: str, issue_number: int) -> Job | None:
        """The issue's latest attempt, or None."""
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE repo = ? AND issue_number = ?"
            " ORDER BY attempt DESC LIMIT 1",
            (repo, issue_number),
        ).fetchone()
        return Job.from_row(row) if row else None

    def pre_implementation_rows(self, repo: str) -> list[Job]:
        """The repo's rows still owned by issue labels: scoping, planning,
        parked."""
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE repo = ? AND state IN (?, ?, ?) ORDER BY id",
            (repo, *[str(s) for s in PRE_IMPLEMENTATION]),
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def open_pr_siblings(self, job: Job) -> list[int]:
        """pr_numbers of the job's siblings whose PRs are open on the repo
        (publishing/awaiting-review) — the `_overlap_note` read."""
        rows = self.conn.execute(
            "SELECT pr_number FROM jobs"
            " WHERE repo = ? AND id != ? AND pr_number IS NOT NULL"
            "   AND state IN (?, ?)",
            (job.repo, job.id, str(State.PUBLISHING), str(State.AWAITING_REVIEW)),
        ).fetchall()
        return [r["pr_number"] for r in rows]

    def report_rows(self) -> list[dict]:
        """The `factory list` projection — a narrow read, dicts not Jobs."""
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT submission_key, state, run_id, pr_number, updated_at,"
                " fail_reason FROM jobs ORDER BY id"
            ).fetchall()
        ]

    # The dashboard's read-only surface: full rows as dicts.
    def all_jobs(self) -> list[dict]:
        return [
            dict(r)
            for r in self.conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()
        ]

    def pending_outbox_count(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) n FROM outbox WHERE posted_at IS NULL"
        ).fetchone()["n"]

    def recent_events(self, limit: int = EVENT_KEEP) -> list[dict]:
        """The journal mirror, newest first, bounded by retention."""
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT at, line FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]

    # ------------------------------------------------------------ events --

    def record_event(self, line: str) -> None:
        """Insert + retention trim, one commit."""
        self.conn.execute(
            "INSERT INTO events (at, line) VALUES (?,?)", (iso(utcnow()), line)
        )
        self.conn.execute(
            "DELETE FROM events WHERE id NOT IN"
            " (SELECT id FROM events ORDER BY id DESC LIMIT ?)",
            (EVENT_KEEP,),
        )
        self.conn.commit()

    def update(self, job: Job, **fields: Any) -> Job:
        """Write field values (encoded through the column codecs), stamp
        updated_at, and mutate the passed Job — the documented contract:
        callers keep using the same object, now carrying the new values."""
        fields["updated_at"] = iso(utcnow())
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE jobs SET {cols} WHERE id = ?",
            [encode_value(Job, k, v) for k, v in fields.items()] + [job.id],
        )
        self.conn.commit()
        for k, v in fields.items():
            setattr(job, k, v)
        return job

    def transition(self, job: Job, state: State, **fields: Any) -> Job:
        return self.update(job, state=state, **fields)
