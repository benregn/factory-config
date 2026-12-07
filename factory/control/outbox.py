"""Outbox — the durable comment queue and its invariants.

Every remote comment effect is mediated by two durable facts: the queue
row (what still needs posting) and, for the one updatable status comment
per job, the jobs row's status_comment_id. Between a POST landing
remotely and its local commit lies a crash window — the deterministic
hidden markers make the remote copy findable, and reconcile-before-post
runs every flush. Module invariant: **no visible duplication for
marker-bearing posts**. One cutover exception exists: a status comment
whose POST landed before this branch shipped carries no marker —
reconcile cannot find it and will post again once, per affected job.

- Turn comments: one row per conversation entry, posted as new comments
  in row order, never collapsed, deduped by turn key at enqueue.
- Status comments: collapse-to-latest per job, PATCH by stored comment
  id, POST exactly once — the ``<!-- factory-status:{submission_key} -->``
  marker plus reconcile adopts a remote copy whose id write-back never
  committed (the status-comment hole).

Posting and remote reads are injected; the module owns durable
bookkeeping only.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .models import Job, iso, utcnow
from .storage import Database
from .transport import FactoryError, TransientError


def status_marker(job: Job) -> str:
    """The status comment's hidden deterministic anchor: the submission
    key is already the per-attempt unique id, and several attempts share
    one issue thread."""
    return f"<!-- factory-status:{job.submission_key} -->"


def turn_marker(key: str) -> str:
    return f"<!-- factory-turn:{key} -->"


class Poster(Protocol):
    """Comment effects on the issue thread, injected by the caller."""

    def post_turn(self, job: Job, body: str) -> None: ...
    def post_status(self, job: Job, body: str) -> int: ...
    def patch_status(self, job: Job, comment_id: int, body: str) -> None: ...


class Outbox:
    def __init__(self, db: Database) -> None:
        self.db = db

    def enqueue_status(self, job: Job, body: str) -> None:
        """Every status body carries the deterministic marker so the remote
        copy stays findable when the id write-back never commits. Pending
        rows collapse to the latest at flush, so repeats are cheap."""
        marked = f"{status_marker(job)}\n{body}"
        self.db._conn.execute(
            "INSERT INTO outbox (job_id, comment_body) VALUES (?,?)",
            (job.id, marked),
        )
        self.db._conn.commit()

    def enqueue_turn_comment(self, job: Job, key: str, body: str) -> None:
        """Dedupe by turn key: re-application after a crash must never
        double-post. Turn comments never collapse — each is a distinct
        conversation entry, posted as its own new issue comment. The hidden
        key marker is the flush loop's remote-reconciliation anchor: the POST
        and the posted_at commit are separate effects, so only a
        deterministic body marker can prove a remote copy is THIS turn's."""
        exists = self.db._conn.execute(
            "SELECT 1 FROM outbox WHERE job_id = ? AND turn_key = ?",
            (job.id, key),
        ).fetchone()
        if exists:
            return
        self.db._conn.execute(
            "INSERT INTO outbox (job_id, comment_body, kind, turn_key)"
            " VALUES (?,?,?,?)",
            (job.id, f"{turn_marker(key)}\n{body}", "turn", key),
        )
        self.db._conn.commit()

    def _set_outbox(self, set_clause: str, where: str, args: tuple) -> None:
        """One outbox UPDATE + commit — the only write shape this table
        gets. `where` stays kind-scoped — a turn row must never inherit
        status bookkeeping."""
        self.db._conn.execute(f"UPDATE outbox SET {set_clause} WHERE {where}", args)
        self.db._conn.commit()

    def _bump_attempts(self, where: str, args: tuple) -> None:
        """A failed post: retry counter + one commit."""
        self._set_outbox("attempts = attempts + 1", where, args)

    def flush(
        self,
        poster: Poster,
        remote_probe: Callable[[Job, str], int | None],
        log: Callable[[str], None],
    ) -> None:
        """Drain the queue. remote_probe(job, marker) → the remote comment
        id carrying the marker, or None; its read failure raises
        TransientError like any poll so the flush defers instead of
        risking the double-post."""
        # Turn comments first: each is a distinct conversation entry posted
        # as its own NEW comment, in order — never collapsed, never patched.
        # A failed post holds back later rows for the same job this pass so
        # entries cannot reorder.
        blocked_jobs: set[int] = set()
        turn_rows = self.db._conn.execute(
            "SELECT id, job_id, comment_body, turn_key FROM outbox"
            " WHERE posted_at IS NULL AND kind = 'turn' ORDER BY id"
        ).fetchall()
        for row in turn_rows:
            if row["job_id"] in blocked_jobs:
                continue
            job = self.db.get(row["job_id"])
            try:
                # Reconcile BEFORE posting, every time: the POST and the
                # posted_at commit are separate effects, so a crash or a
                # lost response can leave a remote copy the bookkeeping
                # never recorded. The deterministic turn-key marker makes
                # the remote copy findable; without this pass the retry
                # would double-post the turn's conversation entry.
                if row["turn_key"] and (
                    remote_probe(job, turn_marker(row["turn_key"])) is not None
                ):
                    self._mark_posted(row["id"])
                    log(
                        f"turn comment for job {job.submission_key} already "
                        "remote — reconciled without reposting"
                    )
                    continue
                poster.post_turn(job, row["comment_body"])
            except (TransientError, FactoryError) as e:
                self._bump_attempts("id = ?", (row["id"],))
                blocked_jobs.add(row["job_id"])
                log(f"turn comment for job {job.submission_key} deferred ({e})")
                continue
            self._mark_posted(row["id"])

        # One updatable comment per job: pending rows collapse to the LATEST
        # body, posted once against the stored comment id. Replays and
        # multiple transitions in one tick can therefore never duplicate
        # comments. Reconcile-before-post runs only when the id is null —
        # the PATCH path is already idempotent, so the extra read costs
        # nothing in steady state.
        rows = self.db._conn.execute(
            "SELECT job_id, id AS oid, comment_body FROM outbox"
            " WHERE id IN (SELECT MAX(id) FROM outbox"
            " WHERE posted_at IS NULL AND kind = 'status' GROUP BY job_id)"
            " ORDER BY oid"
        ).fetchall()
        for row in rows:
            job = self.db.get(
                row["job_id"]
            )  # fresh: comment id may have been set this pass
            body = row["comment_body"]
            marker = status_marker(job)
            if not body.startswith(marker):
                # Rows enqueued before markers existed (pre-fix DB at
                # upgrade) get one so their remote copy stays findable.
                body = f"{marker}\n{body}"
            try:
                cid = job.status_comment_id
                adopted: int | None = None
                if not cid:
                    cid = remote_probe(job, marker)
                    adopted = cid
                if cid:
                    poster.patch_status(job, cid, body)
                    if adopted is not None:
                        # Bind only after the PATCH lands — a marker-topped
                        # comment we cannot PATCH (not ours) must never
                        # persist as ours or every pass retries a dead id.
                        self.db.bind_status_comment(job, adopted)
                        log(
                            f"status comment for job {job.submission_key} "
                            "already remote — adopted without reposting"
                        )
                else:
                    self.db.bind_status_comment(job, poster.post_status(job, body))
            except (TransientError, FactoryError) as e:
                # kind-scoped like the success update below: a turn comment
                # row for the same job must never inherit status
                # bookkeeping — an undelivered turn entry would be silently
                # discarded.
                self._bump_attempts(
                    "job_id = ? AND posted_at IS NULL AND kind = 'status'", (job.id,)
                )
                log(f"comment for job {job.submission_key} deferred ({e})")
                continue
            self._set_outbox(
                "posted_at = ?",
                "job_id = ? AND posted_at IS NULL AND kind = 'status'",
                (iso(utcnow()), job.id),
            )

    def _mark_posted(self, row_id: int) -> None:
        self._set_outbox("posted_at = ?", "id = ?", (iso(utcnow()), row_id))
