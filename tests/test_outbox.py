"""In-process crash-matrix unit tests for the outbox module — the first
time ordering, collapse, dedupe and reconcile-before-post are directly
testable. Poster and remote probe are stubbed; the Database is real."""

import tempfile
import unittest
from pathlib import Path

from factory.control.models import Job
from factory.control.outbox import Outbox, status_marker, turn_marker
from factory.control.storage import Database
from factory.control.transport import TransientError


def _insert_job(db, **over):
    vals = {
        "repo": "o/r",
        "issue_number": 1,
        "issue_url": "https://github.com/o/r/issues/1",
        "attempt": 1,
        "submission_key": "o-r-issue-1-a1",
        "state": "queued",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    } | over
    cols = ", ".join(vals)
    return db.conn.execute(
        f"INSERT INTO jobs ({cols}) VALUES ({','.join('?' * len(vals))})",
        list(vals.values()),
    ).lastrowid


class _StubPoster:
    """Every call is recorded BEFORE it can fail — an attempted-but-failed
    post is distinguishable from one the ordering gate never reached."""

    def __init__(self):
        self.remote: list[tuple[int, str]] = []  # the "issue thread": (id, body)
        self.calls: list[tuple] = []
        self.fail_on = lambda job: False
        self._next = 100

    def _post(self, job, body, tag):
        self.calls.append((tag, job.id))
        if self.fail_on(job):
            raise TransientError("boom")
        cid = self._next
        self._next += 1
        self.remote.append((cid, body))
        return cid

    def post_turn(self, job: Job, body: str) -> int:
        return self._post(job, body, "post_turn")

    def post_status(self, job: Job, body: str) -> int:
        return self._post(job, body, "post_status")

    def patch_status(self, job: Job, comment_id: int, body: str) -> None:
        self.calls.append(("patch_status", job.id, comment_id))
        if self.fail_on(job):
            raise TransientError("boom")
        self.remote.append((comment_id, body))

    def probe(self, job: Job, marker: str) -> int | None:
        return next((cid for cid, b in self.remote if marker in b), None)


class OutboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.outbox = Outbox(self.db)
        self.poster = _StubPoster()
        self.logs: list[str] = []
        self.job = self.db.get(_insert_job(self.db))
        self.probes: list[str] = []

    def tearDown(self):
        self.tmp.cleanup()

    def _probe(self, job: Job, marker: str) -> int | None:
        self.probes.append(marker)
        return self.poster.probe(job, marker)

    def _flush(self):
        self.outbox.flush(self.poster, self._probe, self.logs.append)

    def _pending(self, kind=None):
        q = "SELECT * FROM outbox WHERE posted_at IS NULL"
        args = []
        if kind:
            q += " AND kind = ?"
            args.append(kind)
        return self.db.conn.execute(q, args).fetchall()

    # ---------------------------------------------------------------- enqueue
    def test_enqueue_status_embeds_the_marker(self):
        self.outbox.enqueue_status(self.job, "factory: queued")
        body = self.db.conn.execute("SELECT comment_body FROM outbox").fetchone()[
            "comment_body"
        ]
        self.assertTrue(
            body.startswith(f"<!-- factory-status:{self.job.submission_key} -->")
        )
        self.assertIn("factory: queued", body)

    def test_enqueue_turn_comment_dedupes_by_key(self):
        self.outbox.enqueue_turn_comment(self.job, "k-t1", "first")
        self.outbox.enqueue_turn_comment(self.job, "k-t1", "reapplied")
        rows = self._pending("turn")
        self.assertEqual(len(rows), 1)
        self.assertIn("first", rows[0]["comment_body"])  # the reapply never landed

    # ---------------------------------------------------------------- turns --
    def test_turn_posts_and_marks_posted(self):
        self.outbox.enqueue_turn_comment(self.job, "k-t1", "the answer")
        self._flush()
        self.assertEqual(self.poster.calls, [("post_turn", self.job.id)])
        self.assertFalse(self._pending("turn"))
        # And the remote copy carries the marker (enqueue embedded it).
        self.assertIn(turn_marker("k-t1"), self.poster.remote[0][1])

    def test_turn_reconcile_suppresses_repost(self):
        """Crash after the POST landed but before posted_at committed: the
        marker makes the remote copy findable, the retry does not
        double-post."""
        self.outbox.enqueue_turn_comment(self.job, "k-t1", "the answer")
        self._flush()  # remote copy exists; now lose the local commit
        self.db.conn.execute("UPDATE outbox SET posted_at = NULL")
        self.db.conn.commit()
        self.poster.calls.clear()
        self._flush()
        self.assertEqual(self.poster.calls, [])  # nothing re-posted
        self.assertFalse(self._pending("turn"))
        self.assertIn("reconciled", self.logs[-1])

    def test_failed_turn_post_blocks_later_rows_same_job(self):
        other = self.db.get(
            _insert_job(self.db, issue_number=2, submission_key="o-r-issue-2-a1")
        )
        self.outbox.enqueue_turn_comment(self.job, "k-t1", "first")
        self.outbox.enqueue_turn_comment(self.job, "k-t2", "second")
        self.outbox.enqueue_turn_comment(other, "k-t3", "other job")
        self.poster.fail_on = lambda job: job.id == self.job.id
        self._flush()
        # job1's second entry never reached the poster — entries cannot
        # reorder; job2's post went through unaffected.
        self.assertEqual(
            self.poster.calls,
            [("post_turn", self.job.id), ("post_turn", other.id)],
        )
        self.assertEqual(len(self._pending("turn")), 2)

    def test_turn_probe_failure_defers(self):
        """A lost read is not proof of absence — defer, don't risk the
        double-post."""
        self.outbox.enqueue_turn_comment(self.job, "k-t1", "the answer")

        def boom(job, marker):
            raise TransientError("read lost")

        self.outbox.flush(self.poster, boom, self.logs.append)
        row = self._pending("turn")[0]
        self.assertGreaterEqual(row["attempts"], 1)
        self.assertEqual(self.poster.calls, [])

    # ---------------------------------------------------------------- status -
    def test_status_collapses_to_latest(self):
        self.outbox.enqueue_status(self.job, "first")
        self.outbox.enqueue_status(self.job, "second")
        self.outbox.enqueue_status(self.job, "third")
        self._flush()
        self.assertEqual(self.poster.calls, [("post_status", self.job.id)])
        self.assertIn("third", self.poster.remote[0][1])
        self.assertFalse(self._pending("status"))

    def test_status_post_binds_comment_id(self):
        self.outbox.enqueue_status(self.job, "factory: queued")
        self._flush()
        job = self.db.get(self.job.id)
        self.assertEqual(job.status_comment_id, 100)

    def test_stored_id_patches_without_probing(self):
        """Steady state: a stored comment id PATCHes — reconcile's extra
        read is skipped."""
        self.db.bind_status_comment(self.job, 42)
        self.outbox.enqueue_status(self.job, "updated")
        self._flush()
        self.assertEqual(self.poster.calls, [("patch_status", self.job.id, 42)])
        self.assertEqual(self.probes, [])

    def test_status_reconcile_adopts_remote(self):
        """The crash hole: POST landed, the id write-back never committed.
        The marker finds the remote copy, its id is adopted, and the
        latest body lands by PATCH — no second status comment, ever."""
        self.outbox.enqueue_status(self.job, "original")
        self._flush()  # remote copy exists with the marker…
        self.db.conn.execute(
            "UPDATE jobs SET status_comment_id = NULL WHERE id = ?", (self.job.id,)
        )
        self.db.conn.commit()  # …but the local bookkeeping lost it
        self.outbox.enqueue_status(self.job, "latest")
        self.poster.calls.clear()
        self._flush()
        self.assertEqual(
            self.poster.calls, [("patch_status", self.job.id, 100)]
        )  # adopted + patched, never re-posted
        job = self.db.get(self.job.id)
        self.assertEqual(job.status_comment_id, 100)
        self.assertIn("adopted", self.logs[-1])

    def test_legacy_unmarked_row_posts_marked(self):
        """A pre-fix DB's pending status row has no marker — flush adds
        one so the remote copy stays findable from then on."""
        self.db.conn.execute(
            "INSERT INTO outbox (job_id, comment_body) VALUES (?,?)",
            (self.job.id, "factory: plain old row"),
        )
        self.db.conn.commit()
        self._flush()
        self.assertTrue(self.poster.remote[0][1].startswith(status_marker(self.job)))

    def test_status_failure_defers_kind_scoped(self):
        """A failed status post bumps only status rows — an undelivered
        turn entry for the same job must not be discarded."""
        self.outbox.enqueue_status(self.job, "status")
        self.outbox.enqueue_turn_comment(self.job, "k-t1", "turn entry")
        self.poster.fail_on = lambda job: True
        self._flush()
        turn_rows = self._pending("turn")
        status_rows = self._pending("status")
        self.assertEqual(len(turn_rows), 1)
        self.assertEqual(len(status_rows), 1)
        self.assertGreaterEqual(status_rows[0]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
