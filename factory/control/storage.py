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
    """The single writer's handle. `readonly` is the dashboard's mode=ro
    consumer: no schema pass (derivation is the writer's job), and the
    connect raises sqlite3.Error on a missing file — the caller decides
    whether that is fatal.

    `_conn`/`_update` are seam-internal, not private-to-this-file:
    turn_store.py and outbox.py are the seam's other two modules and
    share them. Nothing outside the three may touch them."""

    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        if readonly:
            # check_same_thread=False: the dashboard's handler threads share
            # this reader conn — WAL reads on a writeless handle are safe.
            self._conn = sqlite3.connect(
                f"file:{path}?mode=ro", uri=True, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        # Ensure-columns: CREATE is a no-op on existing DBs, so every
        # derived column a table lacks is ALTERed in with the same spec.
        for cls in _ROW_TYPES:
            have = {
                r["name"]
                for r in self._conn.execute(f"PRAGMA table_info({cls.__table__})")
            }
            for c in columns_of(cls):
                if c.name not in have:
                    self._conn.execute(
                        f"ALTER TABLE {cls.__table__} ADD COLUMN {c.ddl}"
                    )
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def rollback(self) -> None:
        """Clear a failed statement's pending transaction — the caller-side
        best-effort swallow's only cleanup."""
        self._conn.rollback()

    # ------------------------------------------------------------- reads --
    # Parameterized reads — states and ids are domain terms; SQL never
    # crosses the boundary.

    def get(self, job_id: int) -> Job:
        return Job.from_row(
            self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        )

    def jobs_in_states(self, *states: State) -> list[Job]:
        marks = ",".join("?" * len(states))
        rows = self._conn.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY id",
            [str(s) for s in states],
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def job_for_issue(self, repo: str, issue_number: int) -> Job | None:
        """The issue's latest attempt, or None."""
        row = self._conn.execute(
            "SELECT * FROM jobs WHERE repo = ? AND issue_number = ?"
            " ORDER BY attempt DESC LIMIT 1",
            (repo, issue_number),
        ).fetchone()
        return Job.from_row(row) if row else None

    def pre_implementation_rows(self, repo: str) -> list[Job]:
        """The repo's rows still owned by issue labels: scoping, planning,
        parked."""
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE repo = ? AND state IN (?, ?, ?) ORDER BY id",
            (repo, *[str(s) for s in PRE_IMPLEMENTATION]),
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def open_pr_siblings(self, job: Job) -> list[int]:
        """pr_numbers of the job's siblings whose PRs are open on the repo
        (publishing/awaiting-review) — the `_overlap_note` read."""
        rows = self._conn.execute(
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
            for r in self._conn.execute(
                "SELECT submission_key, state, run_id, pr_number, updated_at,"
                " fail_reason FROM jobs ORDER BY id"
            ).fetchall()
        ]

    # The dashboard's read-only surface: full rows as dicts.
    def job_row(self, job_id: int) -> dict | None:
        r = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(r) if r else None

    def all_jobs(self) -> list[dict]:
        return [
            dict(r)
            for r in self._conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()
        ]

    def pending_outbox_count(self) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) n FROM outbox WHERE posted_at IS NULL"
        ).fetchone()["n"]

    def recent_events(self, limit: int = EVENT_KEEP) -> list[dict]:
        """The journal mirror, newest first, bounded by retention."""
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT at, line FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]

    # ------------------------------------------------------ job creation --

    def next_attempt(self, repo: str, issue_number: int) -> int:
        """Allocate the issue's next attempt number."""
        return self._conn.execute(
            "SELECT COALESCE(MAX(attempt), 0) + 1 AS a"
            " FROM jobs WHERE repo = ? AND issue_number = ?",
            (repo, issue_number),
        ).fetchone()["a"]

    def create_job(
        self,
        *,
        issue_node_id: str | None,
        repo: str,
        issue_number: int,
        issue_url: str,
        content_digest: str,
        attempt: int,
        submission_key: str,
        state: State,
        workspace: str,
        branch: str,
        job_dir: str,
    ) -> Job:
        """Insert the row; attempt-dependent naming (submission_key,
        workspace, branch, job_dir) is the caller's vocabulary."""
        now = iso(utcnow())
        cur = self._conn.execute(
            """INSERT INTO jobs (issue_node_id, repo, issue_number, issue_url,
               content_digest, attempt, submission_key, state, workspace,
               branch, job_dir, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                issue_node_id,
                repo,
                issue_number,
                issue_url,
                content_digest,
                attempt,
                submission_key,
                str(state),
                workspace,
                branch,
                job_dir,
                now,
                now,
            ),
        )
        self._conn.commit()
        assert cur.lastrowid is not None  # sqlite always sets it after INSERT
        return self.get(cur.lastrowid)

    # ------------------------------------------------------------ events --

    def record_event(self, line: str) -> None:
        """Insert + retention trim, one commit."""
        self._conn.execute(
            "INSERT INTO events (at, line) VALUES (?,?)", (iso(utcnow()), line)
        )
        self._conn.execute(
            "DELETE FROM events WHERE id NOT IN"
            " (SELECT id FROM events ORDER BY id DESC LIMIT ?)",
            (EVENT_KEEP,),
        )
        self._conn.commit()

    def _update(self, job: Job, **fields: Any) -> Job:
        """Write field values (encoded through the column codecs), stamp
        updated_at, and mutate the passed Job — the documented contract:
        callers keep using the same object, now carrying the new values."""
        fields["updated_at"] = iso(utcnow())
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._conn.execute(
            f"UPDATE jobs SET {cols} WHERE id = ?",
            [encode_value(Job, k, v) for k, v in fields.items()] + [job.id],
        )
        self._conn.commit()
        for k, v in fields.items():
            setattr(job, k, v)
        return job

    # ------------------------------------------------------------- verbs --
    # Full domain vocabulary: every mutation is intention-named; column
    # names never cross the boundary. Verbs mutate the passed Job and
    # return it (decision 6). The seam owns now-stamps for its own
    # bookkeeping columns; externally meaningful times arrive as values.

    # -- intake / planning stages --

    def enter_stage(self, job: Job, stage: State) -> Job:
        return self._update(job, state=stage)

    def recover_stage(
        self, job: Job, stage: State, *, digest: str, issue_url: str
    ) -> Job:
        """Needs-decision recovery into a planning stage: owns the
        stages-done surgery (the stage re-enters, so its done mark and the
        failure budget reset with the new content)."""
        done = tuple(s for s in job.turn_stages_done if s != str(stage))
        return self._update(
            job,
            state=stage,
            content_digest=digest,
            issue_url=issue_url,
            turn_stages_done=done,
            turn_failures=0,
        )

    def promote_to_queue(self, job: Job, *, digest: str, issue_url: str) -> Job:
        return self._update(
            job, state=State.QUEUED, content_digest=digest, issue_url=issue_url
        )

    def decline_empty_body(self, job: Job, *, digest: str) -> Job:
        return self._update(job, state=State.NEEDS_DECISION, content_digest=digest)

    def park(self, job: Job) -> Job:
        return self._update(job, state=State.PARKED)

    def cancel(self, job: Job, reason: str) -> Job:
        return self._update(job, state=State.CANCELLED, fail_reason=reason)

    # -- stage-label conflict tracking --

    def track_conflict(self, job: Job, labels: set[str]) -> Job:
        """Record a new ambiguous-label sighting; the post clock starts."""
        return self._update(
            job,
            stage_conflict=frozenset(labels),
            stage_conflict_at=iso(utcnow()),
            stage_conflict_posted=False,
        )

    def mark_conflict_posted(self, job: Job) -> Job:
        return self._update(job, stage_conflict_posted=True)

    def clear_conflict(self, job: Job) -> Job:
        return self._update(
            job,
            stage_conflict=None,
            stage_conflict_at=None,
            stage_conflict_posted=False,
        )

    # -- implementation ladder --

    def mark_claimed(self, job: Job) -> Job:
        return self._update(job, state=State.CLAIMED)

    def mark_staged(self, job: Job) -> Job:
        """`factory stage` ran to completion once (it is rerunnable)."""
        return self._update(job, state=State.PREPARING)

    def mark_token_pushed(self, job: Job) -> Job:
        return self._update(job, token_pushed_at=iso(utcnow()))

    def bind_run(
        self,
        job: Job,
        *,
        run_id: str | None,
        workspace: str | None,
        branch: str | None,
        delivery_head: str | None,
        base_sha: str | None,
        deadline_at: str,
    ) -> Job:
        """The RUNNING bind: the submission's first observation fields land
        verbatim — a missing run_id means 'reconciling', not absent."""
        return self._update(
            job,
            state=State.RUNNING,
            run_id=run_id,
            workspace=workspace,
            branch=branch,
            delivery_head=delivery_head,
            base_sha=base_sha,
            deadline_at=deadline_at,
        )

    def refresh_run_facts(
        self,
        job: Job,
        *,
        run_id: str | None = None,
        delivery_head: str | None = None,
        workspace: str | None = None,
        branch: str | None = None,
        base_sha: str | None = None,
        deadline_at: str | None = None,
    ) -> Job:
        """Reconcile-time refresh: writes only differing non-empty values —
        observation truth wins over anything derived control-side. The fact
        vocabulary is the named params, not an open **kwargs bag."""
        facts = {
            "run_id": run_id,
            "delivery_head": delivery_head,
            "workspace": workspace,
            "branch": branch,
            "base_sha": base_sha,
            "deadline_at": deadline_at,
        }
        fields = {k: v for k, v in facts.items() if v and v != getattr(job, k)}
        if fields:
            self._update(job, **fields)
        return job

    def mark_verified(self, job: Job) -> Job:
        return self._update(job, state=State.VERIFIED)

    def mark_publishing(self, job: Job, *, pr_url: str, pr_number: int) -> Job:
        return self._update(
            job, state=State.PUBLISHING, pr_url=pr_url, pr_number=pr_number
        )

    def mark_awaiting_review(self, job: Job) -> Job:
        return self._update(job, state=State.AWAITING_REVIEW)

    def mark_pr_merged(self, job: Job) -> Job:
        return self._update(job, state=State.MERGED)

    def mark_pr_closed(self, job: Job) -> Job:
        return self._update(job, state=State.CLOSED)

    def mark_stopping(self, job: Job, reason: str) -> Job:
        """A stop request reached the worker — NOT a stop confirmation.
        The slot stays held until reconcile proves terminal."""
        return self._update(
            job,
            state=State.STOPPING,
            stop_requested_at=iso(utcnow()),
            fail_reason=reason,
        )

    def note_stop_reissued(self, job: Job) -> Job:
        """Force-stop is asynchronous: each re-issue re-stamps the request."""
        return self._update(job, stop_requested_at=iso(utcnow()))

    def mark_failed(self, job: Job, reason: str) -> Job:
        return self._update(job, state=State.FAILED, fail_reason=reason)

    def mark_needs_decision(
        self, job: Job, reason: str | None = None, digest: str | None = None
    ) -> Job:
        fields: dict[str, Any] = {}
        if reason is not None:
            fields["fail_reason"] = reason
        if digest is not None:
            fields["content_digest"] = digest
        return self._update(job, state=State.NEEDS_DECISION, **fields)

    def bind_status_comment(self, job: Job, comment_id: int) -> Job:
        """The outbox's write-back: the remote status comment's id lands on
        the row so later flushes PATCH instead of posting anew."""
        return self._update(job, status_comment_id=comment_id)

    # -- rework --

    def commit_feedback_cursor(self, job: Job, cursor: dict) -> Job:
        return self._update(job, feedback_cursor=cursor)

    def begin_rework(self, job: Job, cursor: dict) -> Job:
        """Persist the in-flight batch cursor BEFORE the remote call — a
        crash between submit and the RUNNING bind must not lose which
        batch went out. It commits to feedback_cursor on bind."""
        return self._update(
            job, rework_pending_cursor=cursor, rework_started_at=iso(utcnow())
        )

    def record_rework_refusal(self, job: Job) -> Job:
        """One dispatch refusal strike; the caller owns the bound."""
        return self._update(job, retry_count=job.retry_count + 1)

    def mark_reworking(self, job: Job) -> Job:
        """The rework submit landed; the run binds when a new run id is
        observed."""
        return self._update(job, state=State.REWORKING)

    def bind_rework(self, job: Job, *, run_id: str, deadline_at: str) -> Job:
        """A NEW run id in the receipt = the round is live: cursor commit,
        round increment, retry reset — one write."""
        return self._update(
            job,
            state=State.RUNNING,
            run_id=run_id,
            deadline_at=deadline_at,
            feedback_cursor=job.rework_pending_cursor or job.feedback_cursor,
            rework_pending_cursor=None,
            rework_count=job.rework_count + 1,
            retry_count=0,
        )
