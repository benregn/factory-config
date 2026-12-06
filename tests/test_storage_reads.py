"""Direct unit tests for the storage read surface and record_event — the
seam's contract tests. The coordinator's wire-level suites exercise these
through behavior; these pin the reads themselves in-process."""

import tempfile
import unittest
from pathlib import Path

from storage_test_support import insert_job, insert_outbox_row

from factory.control.models import State
from factory.control.storage import EVENT_KEEP, Database


class ReadsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_job_for_issue_returns_latest_attempt(self):
        insert_job(self.db, attempt=1, submission_key="k-a1")
        insert_job(self.db, attempt=2, submission_key="k-a2")
        insert_job(self.db, issue_number=2, attempt=1, submission_key="other")
        job = self.db.job_for_issue("o/r", 1)
        assert job is not None
        self.assertEqual(job.submission_key, "k-a2")
        self.assertEqual(job.attempt, 2)
        self.assertIsNone(self.db.job_for_issue("o/r", 99))
        self.assertIsNone(self.db.job_for_issue("other/r", 1))

    def test_pre_implementation_rows_filters_repo_and_stages(self):
        for i, state in enumerate(("scoping", "planning", "parked", "queued"), start=1):
            insert_job(self.db, issue_number=i, submission_key=f"k{i}", state=state)
        insert_job(
            self.db,
            issue_number=9,
            submission_key="k9",
            repo="o/other",
            state="scoping",
        )
        rows = self.db.pre_implementation_rows("o/r")
        self.assertEqual(
            [r.state for r in rows], [State.SCOPING, State.PLANNING, State.PARKED]
        )

    def test_open_pr_siblings(self):
        insert_job(self.db, submission_key="mine", state="publishing", pr_number=5)
        mine = self.db.jobs_in_states(State.PUBLISHING)[0]
        insert_job(
            self.db,
            issue_number=2,
            submission_key="sib1",
            state="awaiting-review",
            pr_number=6,
        )
        insert_job(
            self.db,
            issue_number=3,
            submission_key="sib2",
            state="publishing",
            pr_number=7,
        )
        insert_job(
            self.db,
            issue_number=4,
            submission_key="closed-sib",
            state="merged",
            pr_number=8,
        )
        insert_job(self.db, issue_number=5, submission_key="no-pr", state="running")
        self.assertEqual(sorted(self.db.open_pr_siblings(mine)), [6, 7])

    def test_report_and_dashboard_reads(self):
        insert_job(self.db, submission_key="k1")
        insert_job(self.db, issue_number=2, submission_key="k2")
        report = self.db.report_rows()
        self.assertEqual([r["submission_key"] for r in report], ["k1", "k2"])
        self.assertIn("state", report[0])
        all_jobs = self.db.all_jobs()
        self.assertEqual(len(all_jobs), 2)
        self.assertIn("turn_stages_done", all_jobs[0])  # full-row dicts

    def test_pending_outbox_count(self):
        self.assertEqual(self.db.pending_outbox_count(), 0)
        job = insert_job(self.db)
        insert_outbox_row(self.db, job, "x")
        insert_outbox_row(self.db, job, "y", posted_at="now")
        self.assertEqual(self.db.pending_outbox_count(), 1)

    def test_record_event_inserts_and_trims(self):
        for i in range(EVENT_KEEP + 10):
            self.db.record_event(f"line {i}")
        events = self.db.recent_events()
        self.assertEqual(len(events), EVENT_KEEP)
        # Newest first; the ten oldest lines were trimmed.
        self.assertEqual(events[0]["line"], f"line {EVENT_KEEP + 9}")
        self.assertEqual(events[-1]["line"], "line 10")
        self.assertIn("at", events[0])

    def test_recent_events_respects_limit(self):
        for i in range(5):
            self.db.record_event(f"e{i}")
        self.assertEqual([e["line"] for e in self.db.recent_events(2)], ["e4", "e3"])


if __name__ == "__main__":
    unittest.main()
