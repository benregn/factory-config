import hashlib
from datetime import timedelta

from coordinator_test_support import *

from factory.control.models import iso, utcnow


class CoordinatorIntakeTest(CoordinatorHarness):
    def test_enqueue_creates_queued_job(self):
        job = self.enqueue()
        self.assertEqual(job.state, State.QUEUED)
        self.assertEqual(job.submission_key, "o-r-issue-5-a1")
        self.assertEqual(job.workspace, "~/factory-work/r-issue-5-a1")
        self.assertEqual(job.branch, "factory/issue-5-a1")
        self.assertEqual(len(job.content_digest), 64)
        rows = self.coord.db.conn.execute("SELECT comment_body FROM outbox").fetchall()
        self.assertEqual(len(rows), 1)

    def test_poll_enqueues_labeled_issue(self):
        self.set_issue_list([self.issue(7)])
        self.coord.tick()
        job = self.coord.db.jobs_in_states(
            State.RUNNING, State.CLAIMED, State.PREPARING, State.QUEUED
        )[0]
        self.assertEqual(job.issue_number, 7)
        self.assertEqual(job.submission_key, "o-r-issue-7-a1")
        self.assertTrue(self.ssh_calls("factory run"))  # same tick drove it

    def test_poll_is_idempotent(self):
        self.set_issue_list([self.issue(7)])
        self.coord.tick()
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 7"
        ).fetchone()
        self.assertEqual(rows["c"], 1)

    def test_poll_empty_body_needs_decision_once(self):
        self.set_issue_list([self.issue(8, body="  ")])
        self.coord.tick()
        job = self.coord.db.jobs_in_states(State.NEEDS_DECISION)[0]
        self.assertEqual(job.issue_number, 8)
        self.assertFalse(self.ssh_calls("factory run"))
        # one needs-decision comment posted; repeat polls add nothing
        self.coord.poll_intake(force=True)
        self.coord.flush_outbox()
        posts = [
            line
            for line in self.gh_log.read_text().splitlines()
            if "POST" in line and "comments" in line
        ]
        self.assertEqual(len(posts), 1)

    def test_poll_needs_decision_recovers_on_fix(self):
        self.set_issue_list([self.issue(8, body="")])
        self.coord.tick()
        job = self.coord.db.jobs_in_states(State.NEEDS_DECISION)[0]
        self.set_issue_list([self.issue(8, body="now do the thing")])
        self.coord.poll_intake(force=True)
        self.assertEqual(self.refresh(job).state, State.QUEUED)

    def test_poll_logs_summary_line(self):
        self.set_issue_list([self.issue(7), self.issue(8, body="  ")])
        self.coord.poll_intake(force=True)
        self.assertIn("intake: 2 labeled — 1 queued, 1 needs-decision", self.logs)
        self.coord.poll_intake(force=True)
        self.assertIn("intake: 2 labeled — 2 tracked", self.logs)
        self.set_issue_list()
        self.coord.poll_intake(force=True)
        self.assertIn("intake: no labeled issues", self.logs)

    def test_log_lines_mirrored_to_events_table(self):
        """Every self.log line also lands in the events table — the
        dashboard reads it read-only; the sink still gets every line."""
        self.set_issue_list([self.issue(7)])
        self.coord.tick()
        rows = self.coord.db.conn.execute(
            "SELECT at, line FROM events ORDER BY id"
        ).fetchall()
        lines = [r["line"] for r in rows]
        self.assertIn("intake: 1 labeled — 1 queued", lines)
        self.assertIn("claim: admitted all 1 queued — 1/3 slots in use", lines)
        self.assertTrue(all(r["at"] for r in rows))

    def test_poll_skips_tracked_issue(self):
        _job = self.enqueue()  # manual job for issue 5
        self.set_issue_list([self.issue(5)])
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 5"
        ).fetchone()
        self.assertEqual(rows["c"], 1)

    def _drive_to_closed(self):
        """enqueue -> run -> terminal -> delivered PR closed unmerged."""
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "CLOSED",
                    "headRefName": HEAD_42,
                }
            ]
        )
        self.set_pr("CLOSED")
        self.coord.tick()
        job = self.refresh(job)
        assert job.state == State.CLOSED, job.state
        return job

    def _age_closed(self, job):
        """Move the closed transition past the intake grace window."""
        self.coord.db.conn.execute(
            "UPDATE jobs SET updated_at = ? WHERE id = ?",
            (iso(utcnow() - timedelta(seconds=120)), job.id),
        )
        self.coord.db.conn.commit()

    def test_poll_requeues_after_closed_pr(self):
        # Closing the delivered PR unmerged is the human "start over"
        # signal: the still-open, still-labeled issue re-queues as the
        # next attempt — no digest-change required.
        job = self._drive_to_closed()
        self.set_issue_list([self.issue(5)])
        # Grace window: a fresh close is still "tracked" — one poll cycle
        # for an unlabel/close-issue "stop" to land before the retry spends.
        self.coord.poll_intake(force=True)
        self.assertFalse(self.coord.db.jobs_in_states(State.QUEUED))
        self._age_closed(job)
        self.coord.poll_intake(force=True)
        queued = self.coord.db.jobs_in_states(State.QUEUED)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].submission_key, "o-r-issue-5-a2")
        bodies = [
            r["comment_body"]
            for r in self.coord.db.conn.execute("SELECT comment_body FROM outbox")
        ]
        self.assertTrue(any("retry — PR #9 closed without merge" in b for b in bodies))
        # The queued retry is itself tracked — no a3 while it is in flight.
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 5"
        ).fetchone()
        self.assertEqual(rows["c"], 2)

    def test_poll_closed_retry_picks_up_edited_body(self):
        job = self._drive_to_closed()
        self._age_closed(job)
        self.set_issue_list([self.issue(5, body="changed spec")])
        self.coord.poll_intake(force=True)
        job = self.coord.db.jobs_in_states(State.QUEUED)[0]
        digest = hashlib.sha256(b"t\nchanged spec").hexdigest()
        self.assertEqual(job.content_digest, digest)

    def test_poll_closed_retry_empty_body_needs_decision(self):
        job = self._drive_to_closed()
        self._age_closed(job)
        self.set_issue_list([self.issue(5, body="  ")])
        self.coord.poll_intake(force=True)
        job = self.coord.db.jobs_in_states(State.NEEDS_DECISION)[0]
        self.assertEqual(job.submission_key, "o-r-issue-5-a2")

    def test_poll_holds_blocked_issue(self):
        self.set_issue_list([self.issue(7)])
        self.set_blockers([self.issue_node(7, (3, "OPEN"))])
        self.coord.poll_intake(force=True)
        self.assertEqual(
            self.coord.db.conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"], 0
        )
        self.assertIn("intake: #7 blocked by #3", self.logs)
        self.assertIn("intake: 1 labeled — 1 blocked", self.logs)
        # Steady state: staying blocked is not a per-poll event.
        self.coord.poll_intake(force=True)
        self.assertEqual(self.logs.count("intake: #7 blocked by #3"), 1)

    def test_poll_unblocks_when_blocker_closes(self):
        self.set_issue_list([self.issue(7)])
        self.set_blockers([self.issue_node(7, (3, "OPEN"))])
        self.coord.poll_intake(force=True)
        self.set_blockers([self.issue_node(7, (3, "CLOSED"))])
        self.coord.poll_intake(force=True)
        self.assertIn("intake: #7 unblocked", self.logs)
        job = self.coord.db.jobs_in_states(State.QUEUED)[0]
        self.assertEqual(job.submission_key, "o-r-issue-7-a1")

    def test_poll_blocked_retry_waits(self):
        # A closed-PR retry is NEW work: open blockers hold it too.
        job = self._drive_to_closed()
        self._age_closed(job)
        self.set_issue_list([self.issue(5)])
        self.set_blockers([self.issue_node(5, (3, "OPEN"))])
        self.coord.poll_intake(force=True)
        self.assertFalse(self.coord.db.jobs_in_states(State.QUEUED))
        self.set_blockers([self.issue_node(5)])
        self.coord.poll_intake(force=True)
        self.assertEqual(
            self.coord.db.jobs_in_states(State.QUEUED)[0].submission_key,
            "o-r-issue-5-a2",
        )

    def test_poll_in_flight_job_ignores_new_blocker(self):
        # Blocking gates only new work — a job already queued is never
        # recalled for a dependency added after it started.
        self.enqueue()
        self.set_issue_list([self.issue(5)])
        self.set_blockers([self.issue_node(5, (3, "OPEN"))])
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 5"
        ).fetchone()
        self.assertEqual(rows["c"], 1)
        self.assertTrue(any("1 tracked" in line for line in self.logs))

    def test_poll_needs_decision_stays_held_while_blocked(self):
        self.set_issue_list([self.issue(8, body="")])
        self.coord.poll_intake(force=True)
        job = self.coord.db.jobs_in_states(State.NEEDS_DECISION)[0]
        # Body filled while blocked: the recovery holds like a first
        # sighting — otherwise "blocked" is only one edit away from moot.
        self.set_issue_list([self.issue(8, body="now do the thing")])
        self.set_blockers([self.issue_node(8, (3, "OPEN"))])
        self.coord.poll_intake(force=True)
        self.assertEqual(self.refresh(job).state, State.NEEDS_DECISION)
        self.set_blockers([self.issue_node(8)])
        self.coord.poll_intake(force=True)
        self.assertEqual(self.refresh(job).state, State.QUEUED)

    def test_poll_holds_on_truncated_blocker_page(self):
        # A relationship larger than one fetched page can't prove
        # all-closed from the visible prefix — the unseen tail may hold
        # open blockers. Hold the issue rather than guess.
        self.set_issue_list([self.issue(7)])
        self.set_blockers(
            [
                self.issue_node(
                    7, *[(30 + i, "CLOSED") for i in range(50)], has_next=True
                )
            ]
        )
        self.coord.poll_intake(force=True)
        self.assertEqual(
            self.coord.db.conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"], 0
        )
        self.assertIn("intake: #7 blocked by #?", self.logs)

    def test_poll_defers_on_malformed_blocker_response(self):
        # A successful response that can't vouch for a listed issue's
        # dependency state defers the poll — never silently "unblocked".
        self.set_issue_list([self.issue(7)])
        for fixture in (
            {"data": {"nodes": [None]}},
            {"data": {"nodes": [{"number": 7, "blockedBy": None}]}},
            {"data": None},
        ):
            (self.fixtures / "blockers.json").write_text(json.dumps(fixture))
            self.coord.poll_intake(force=True)
            self.assertFalse(self.coord.db.jobs_in_states(State.QUEUED), fixture)
            self.assertTrue(
                any("intake poll deferred" in line for line in self.logs), fixture
            )
            self.logs.clear()

    def test_poll_failed_and_merged_stay_tracked(self):
        # Only a closed-without-merge PR means "start over". Failed and
        # merged jobs keep retries manual — a failure may be deterministic
        # and a merge means done.
        for state, num in ((State.FAILED, 6), (State.MERGED, 7)):
            job = self.enqueue(f"https://github.com/o/r/issues/{num}")
            self.coord.db.transition(job, state)
            self.set_issue_list([self.issue(num)])
            self.coord.poll_intake(force=True)
            rows = self.coord.db.conn.execute(
                "SELECT COUNT(*) c FROM jobs WHERE issue_number = ?", (num,)
            ).fetchone()
            self.assertEqual(rows["c"], 1, state)

    def test_poll_interval_gates_repeat_calls(self):
        self.set_issue_list([self.issue(9)])
        self.coord.tick()
        first = len(
            [
                line
                for line in self.gh_log.read_text().splitlines()
                if "issue list" in line
            ]
        )
        self.coord.tick()  # inside poll_seconds -> no second list call
        second = len(
            [
                line
                for line in self.gh_log.read_text().splitlines()
                if "issue list" in line
            ]
        )
        # One list call per stage label per poll — scope, plan, ready.
        self.assertEqual(first, 3)
        self.assertEqual(second, 3)

    def test_poll_gh_failure_defers_without_crash(self):
        os.environ["STUB_FAIL"] = "issue-list"
        self.coord.tick()  # must not raise; other phases still run
        self.assertEqual(
            self.coord.db.conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"], 0
        )
