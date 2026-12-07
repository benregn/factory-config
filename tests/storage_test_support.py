"""Persistence fixtures for tests — decision 10's sanctioned backdoor.

Fixture functions compose domain verbs where a verb produces the needed
state (`insert_job` goes through `create_job`) and construct rows
directly where none does (`set_fields`, `unpost_outbox`, …). Every
direct-SQL shape lives here, named; test bodies never touch `db._conn`.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from factory.control.models import Job, State, encode_value
from factory.control.storage import Database

_CREATE_KEYS = (
    "issue_node_id",
    "repo",
    "issue_number",
    "issue_url",
    "content_digest",
    "attempt",
    "submission_key",
    "state",
    "workspace",
    "branch",
    "job_dir",
)


def insert_job(db: Database, **over) -> Job:
    """A jobs row via the `create_job` verb; `over` overrides any field.
    Columns the verb doesn't take (pr_number, run_id, …) land through the
    fixture backdoor after insert — compose the verb where it works,
    construct directly where it doesn't."""
    job = db.create_job(
        issue_node_id=over.get("issue_node_id"),
        repo=over.get("repo", "o/r"),
        issue_number=over.get("issue_number", 1),
        issue_url=over.get("issue_url", "https://github.com/o/r/issues/1"),
        content_digest=over.get("content_digest", "d1"),
        attempt=over.get("attempt", 1),
        submission_key=over.get("submission_key", "o-r-issue-1-a1"),
        state=State(over.get("state", State.QUEUED)),
        workspace=over.get("workspace", "~/factory-work/r-issue-1-a1"),
        branch=over.get("branch", "factory/issue-1-a1"),
        job_dir=over.get("job_dir", "~/factory-work/r-issue-1-a1"),
    )
    extra = {k: v for k, v in over.items() if k not in _CREATE_KEYS}
    if extra:
        set_fields(db, job, **extra)
    return job


def set_fields(db: Database, job: Job, **fields) -> Job:
    """Direct column writes for preconditions no verb produces (a stale
    deadline, a mid-conversation plan cursor, an arbitrary state). The
    column codec runs like a real write; `updated_at` is NOT stamped —
    fixtures that age a row control it themselves."""
    cols = ", ".join(f"{k} = ?" for k in fields)
    db._conn.execute(
        f"UPDATE jobs SET {cols} WHERE id = ?",
        [encode_value(Job, k, v) for k, v in fields.items()] + [job.id],
    )
    db._conn.commit()
    for k, v in fields.items():
        setattr(job, k, v)
    return job


def job_by_issue(db: Database, issue_number: int) -> Job:
    """The suite's jobs all live on the harness repo, o/r. Must exist —
    a missing row is a fixture bug, loud not Optional."""
    job = db.job_for_issue("o/r", issue_number)
    assert job is not None, f"no job row for o/r#{issue_number}"
    return job


def job_count(db: Database, *, issue_number: int | None = None) -> int:
    if issue_number is None:
        return db._conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"]
    return db._conn.execute(
        "SELECT COUNT(*) c FROM jobs WHERE issue_number = ?", (issue_number,)
    ).fetchone()["c"]


def outbox_rows(
    db: Database,
    *,
    kind: str | None = None,
    pending: bool | None = None,
    body_like: str | None = None,
) -> list[sqlite3.Row]:
    """Outbox rows, oldest first — optionally one kind, only the
    still-unposted (or only the posted), and/or a body substring."""
    q = "SELECT * FROM outbox WHERE 1=1"
    args: list = []
    if kind is not None:
        q += " AND kind = ?"
        args.append(kind)
    if pending is not None:
        q += f" AND posted_at IS {'NULL' if pending else 'NOT NULL'}"
    if body_like is not None:
        q += " AND comment_body LIKE ?"
        args.append(body_like)
    return db._conn.execute(q + " ORDER BY id", args).fetchall()


def outbox_bodies(db: Database, *, job_id: int | None = None) -> list[str]:
    q = "SELECT comment_body FROM outbox"
    args: list = []
    if job_id is not None:
        q += " WHERE job_id = ?"
        args.append(job_id)
    return [r["comment_body"] for r in db._conn.execute(q + " ORDER BY id", args)]


def outbox_count(
    db: Database,
    *,
    kind: str | None = None,
    pending: bool | None = None,
    body_like: str | None = None,
) -> int:
    return len(outbox_rows(db, kind=kind, pending=pending, body_like=body_like))


def outbox_row(db: Database, row_id: int) -> sqlite3.Row:
    """One outbox row; must exist — a missing row is a fixture bug."""
    r = db._conn.execute("SELECT * FROM outbox WHERE id = ?", (row_id,)).fetchone()
    assert r is not None, f"no outbox row {row_id}"
    return r


def unpost_outbox(db: Database, row_id: int | None = None) -> None:
    """Crash-sim: the POST landed remotely but the posted_at commit never
    did. One row by id, or every posted row when omitted."""
    if row_id is None:
        db._conn.execute("UPDATE outbox SET posted_at = NULL")
    else:
        db._conn.execute("UPDATE outbox SET posted_at = NULL WHERE id = ?", (row_id,))
    db._conn.commit()


@contextlib.contextmanager
def events_replaced(path: Path, rows: list[tuple[str, str]]):
    """Swap the events table for `rows` ((at, line) pairs) for the
    duration of the block; the seeded contents are restored on exit —
    the restore is the point: a failed assertion must not leak synthetic
    history into later tests."""
    db = Database(path)
    try:
        saved = db._conn.execute("SELECT at, line FROM events").fetchall()
        db._conn.execute("DELETE FROM events")
        db._conn.executemany("INSERT INTO events (at, line) VALUES (?,?)", rows)
        db._conn.commit()
        try:
            yield
        finally:
            db._conn.execute("DELETE FROM events")
            db._conn.executemany(
                "INSERT INTO events (at, line) VALUES (?,?)",
                [(r["at"], r["line"]) for r in saved],
            )
            db._conn.commit()
    finally:
        db.close()


def insert_event(db: Database, at: str, line: str) -> None:
    """An events row with an explicit timestamp — `record_event` stamps
    now; seeds own the clock too."""
    db._conn.execute("INSERT INTO events (at, line) VALUES (?,?)", (at, line))
    db._conn.commit()


def insert_outbox_row(
    db: Database, job: Job, body: str, *, posted_at: str | None = None
) -> None:
    """An outbox row exactly as given — pending by default, or already
    posted. Unmarked bodies model the pre-decision-15 row shape: flush
    must still make them findable."""
    db._conn.execute(
        "INSERT INTO outbox (job_id, comment_body, posted_at) VALUES (?,?,?)",
        (job.id, body, posted_at),
    )
    db._conn.commit()


def backdate_token_pushes(db: Database, stamp: str = "2000-01-01T00:00:00Z") -> None:
    """Every job's token went out long ago — unscoped, no Job to mutate."""
    db._conn.execute("UPDATE jobs SET token_pushed_at = ?", (stamp,))
    db._conn.commit()


def event_rows(db: Database) -> list[sqlite3.Row]:
    return db._conn.execute("SELECT at, line FROM events ORDER BY id").fetchall()
