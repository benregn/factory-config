from coordinator_test_support import *  # noqa: F403


class CoordinatorIntakeTest(CoordinatorHarness):
    def test_enqueue_creates_queued_job(self):
        job = self.enqueue()
        self.assertEqual(job.state, State.QUEUED)
        self.assertEqual(job.submission_key, "o-r-issue-5-a1")
        self.assertEqual(job.workspace, "~/factory-work/r-issue-5-a1")
        self.assertEqual(job.branch, "factory/issue-5-a1")
        self.assertEqual(len(job.content_digest), 64)
        rows = self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox").fetchall()
        self.assertEqual(len(rows), 1)

    def test_poll_enqueues_labeled_issue(self):
        self.set_issue_list([self.issue(7)])
        self.coord.tick()
        job = self.coord.db.jobs_in(State.RUNNING, State.CLAIMED,
                                    State.PREPARING, State.QUEUED)[0]
        self.assertEqual(job.issue_number, 7)
        self.assertEqual(job.submission_key, "o-r-issue-7-a1")
        self.assertTrue(self.ssh_calls("factory run"))  # same tick drove it

    def test_poll_is_idempotent(self):
        self.set_issue_list([self.issue(7)])
        self.coord.tick()
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(rows["c"], 1)

    def test_poll_empty_body_needs_decision_once(self):
        self.set_issue_list([self.issue(8, body="  ")])
        self.coord.tick()
        job = self.coord.db.jobs_in(State.NEEDS_DECISION)[0]
        self.assertEqual(job.issue_number, 8)
        self.assertFalse(self.ssh_calls("factory run"))
        # one needs-decision comment posted; repeat polls add nothing
        self.coord.poll_intake(force=True)
        self.coord.flush_outbox()
        posts = [l for l in self.gh_log.read_text().splitlines()
                 if "POST" in l and "comments" in l]
        self.assertEqual(len(posts), 1)

    def test_poll_needs_decision_recovers_on_fix(self):
        self.set_issue_list([self.issue(8, body="")])
        self.coord.tick()
        job = self.coord.db.jobs_in(State.NEEDS_DECISION)[0]
        self.set_issue_list([self.issue(8, body="now do the thing")])
        self.coord.poll_intake(force=True)
        self.assertEqual(self.refresh(job).state, State.QUEUED)

    def test_poll_logs_summary_line(self):
        self.set_issue_list([self.issue(7), self.issue(8, body="  ")])
        self.coord.poll_intake(force=True)
        self.assertIn(
            "intake: 2 labeled — 1 queued, 1 needs-decision", self.logs)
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
            "SELECT at, line FROM events ORDER BY id").fetchall()
        lines = [r["line"] for r in rows]
        self.assertIn("intake: 1 labeled — 1 queued", lines)
        self.assertIn("claim: admitted all 1 queued — 1/3 slots in use",
                      lines)
        self.assertTrue(all(r["at"] for r in rows))

    def test_poll_skips_tracked_issue(self):
        job = self.enqueue()  # manual job for issue 5
        self.set_issue_list([self.issue(5)])
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 5").fetchone()
        self.assertEqual(rows["c"], 1)

    def test_poll_interval_gates_repeat_calls(self):
        self.set_issue_list([self.issue(9)])
        self.coord.tick()
        first = len([l for l in self.gh_log.read_text().splitlines()
                     if "issue list" in l])
        self.coord.tick()  # inside poll_seconds -> no second list call
        second = len([l for l in self.gh_log.read_text().splitlines()
                      if "issue list" in l])
        self.assertEqual(first, 1)
        self.assertEqual(second, 1)

    def test_poll_gh_failure_defers_without_crash(self):
        os.environ["STUB_FAIL"] = "issue-list"
        self.coord.tick()  # must not raise; other phases still run
        self.assertEqual(
            self.coord.db.conn.execute("SELECT COUNT(*) c FROM jobs")
            .fetchone()["c"], 0)
