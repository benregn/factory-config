#!/usr/bin/env python3
"""Turn-lifecycle tests: labels as the only control surface, the scoping/
planning state machine, dispatch/observe/apply, crash-safety and failure
counting — all against the stub worker running the real factory_turn.py."""
import json
import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from coordinator import State, iso, utcnow  # noqa: E402
from coordinator_test_support import CoordinatorHarness  # noqa: E402


class TurnIntakeTest(CoordinatorHarness):
    """Labels decide stage entry, parking, advancement and cancellation."""

    def test_scope_label_enters_scoping(self):
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        job = self.coord.db.conn.execute(
            "SELECT * FROM jobs WHERE issue_number = 7").fetchone()
        self.assertIsNotNone(job)
        self.assertEqual(job["state"], "scoping")

    def test_plan_label_enters_planning(self):
        self.set_issue_list([self.issue(7, labels=["factory:plan"])], label="plan")
        self.force_tick()
        job = self.coord.db.conn.execute(
            "SELECT * FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(job["state"], "planning")

    def test_stage_entry_queues_intro_comment(self):
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox").fetchone()
        self.assertIn("scoping", row["comment_body"])
        self.assertIn("Advance by swapping", row["comment_body"])

    def test_unlabeling_parks_the_job(self):
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        # The label goes away: the issue vanishes from every list, and the
        # probe finds it open but unlabeled.
        self.clear_issue_lists()
        self.set_issue_view(7, labels=[], state="OPEN")
        self.coord.poll_intake(force=True)
        row = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(self.coord.db.get(row["id"]).state, State.PARKED)

    def test_parked_job_runs_no_turns(self):
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        self.assertEqual(self.turn_dispatch_count(), 1)
        self.clear_issue_lists()
        self.set_issue_view(7, labels=[], state="OPEN")
        self.coord.poll_intake(force=True)
        # Parking stops the in-flight turn: parked means no compute.
        self.assertTrue(self.ssh_calls("turn-stop"))
        self.force_tick()
        self.force_tick()
        self.assertEqual(self.turn_dispatch_count(), 1)
        # And nothing observes the abandoned turn either.
        self.assertFalse(self.ssh_calls("turn-observe"))

    def test_relabeling_resumes_the_same_row(self):
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        job_id = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()["id"]
        self.clear_issue_lists()
        self.set_issue_view(7, labels=[], state="OPEN")
        self.coord.poll_intake(force=True)
        self.assertEqual(self.coord.db.get(job_id).state, State.PARKED)
        # The label returns — under plan this time: the row advances on the
        # same attempt, nothing starts over.
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, labels=["factory:plan"])], label="plan")
        self.coord.poll_intake(force=True)
        job = self.coord.db.get(job_id)
        self.assertEqual(job.state, State.PLANNING)
        self.assertEqual(job.attempt, 1)

    def test_closing_the_issue_cancels_and_stops_the_turn(self):
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()   # intake + first turn dispatch
        job = self.coord.db.get(self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()["id"])
        self.assertIsNotNone(job.turn_key)
        self.clear_issue_lists()
        self.set_issue_view(7, state="CLOSED", labels=[])
        self.coord.poll_intake(force=True)
        job = self.coord.db.get(job.id)
        self.assertEqual(job.state, State.CANCELLED)
        self.assertIsNone(job.turn_key)
        self.assertTrue(self.ssh_calls("turn-stop"))

    def test_ambiguous_labels_park_without_comment_inside_window(self):
        both = ["factory:scope", "factory:ready"]
        self.set_issue_list([self.issue(7, labels=both)], label="scope")
        self.set_issue_list([self.issue(7, labels=both)], label="ready")
        self.force_tick()
        job = self.coord.db.get(self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()["id"])
        self.assertEqual(job.state, State.PARKED)
        # The grace window must not produce conflict traffic for a manual
        # flip's momentary two-label state.
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM outbox WHERE comment_body LIKE '%several stage labels%'",
        ).fetchone()
        self.assertEqual(rows["c"], 0)
        self.assertIsNotNone(job.stage_conflict)

    def test_ambiguous_labels_comment_after_the_window(self):
        both = ["factory:scope", "factory:ready"]
        self.set_issue_list([self.issue(7, labels=both)], label="scope")
        self.set_issue_list([self.issue(7, labels=both)], label="ready")
        self.coord.cfg.stage_conflict_seconds = 0   # window already elapsed
        self.force_tick()
        self.force_tick()
        rows = self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox"
            " WHERE comment_body LIKE '%several stage labels%'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("factory:ready", rows[0]["comment_body"])
        # Unchanged set — never repeated.
        self.force_tick()
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM outbox"
            " WHERE comment_body LIKE '%several stage labels%'").fetchone()
        self.assertEqual(rows["c"], 1)

    def test_resolving_ambiguity_unparks(self):
        both = ["factory:scope", "factory:ready"]
        self.set_issue_list([self.issue(7, labels=both)], label="scope")
        self.set_issue_list([self.issue(7, labels=both)], label="ready")
        self.force_tick()
        job_id = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()["id"]
        self.assertEqual(self.coord.db.get(job_id).state, State.PARKED)
        # Resolve to exactly scope.
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.coord.poll_intake(force=True)
        job = self.coord.db.get(job_id)
        self.assertEqual(job.state, State.SCOPING)
        self.assertIsNone(job.stage_conflict)

    def test_advancement_scoping_to_queued(self):
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        job_id = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()["id"]
        # The person swaps scope for ready: the same row enters the
        # implementation pipeline.
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, labels=["factory:ready"])], label="ready")
        self.coord.poll_intake(force=True)
        job = self.coord.db.get(job_id)
        self.assertEqual(job.state, State.QUEUED)
        self.assertEqual(job.attempt, 1)

    def test_blocked_advancement_waits(self):
        self.set_issue_list([self.issue(7, labels=["factory:plan"])], label="plan")
        self.force_tick()
        job_id = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()["id"]
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, labels=["factory:ready"])], label="ready")
        self.set_blockers([self.issue_node(7, (3, "OPEN"))])
        self.coord.poll_intake(force=True)
        self.assertEqual(self.coord.db.get(job_id).state, State.PLANNING)

    def test_planning_stages_ignore_blockers(self):
        # The dependency gate belongs to implementation intake alone: cheap
        # conversation never waits on blockers.
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        job = self.coord.db.conn.execute(
            "SELECT state FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(job["state"], "scoping")

    def test_ready_on_empty_body_after_planning_is_needs_decision(self):
        self.set_issue_list([self.issue(7, labels=["factory:plan"])], label="plan")
        self.force_tick()
        job_id = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = 7").fetchone()["id"]
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, body="  ", labels=["factory:ready"])],
                            label="ready")
        self.coord.poll_intake(force=True)
        self.assertEqual(self.coord.db.get(job_id).state, State.NEEDS_DECISION)

    def test_skipping_stages_still_works(self):
        # An issue may start at factory:ready with no planning at all.
        self.set_issue_list([self.issue(9, labels=["factory:ready"])], label="ready")
        self.force_tick()
        job = self.coord.db.conn.execute(
            "SELECT state FROM jobs WHERE issue_number = 9").fetchone()
        self.assertIn(job["state"], ("queued", "claimed", "preparing", "running"))


class TurnLifecycleTest(CoordinatorHarness):
    """Dispatch, observe, application and the failure paths."""

    def _scoping_job(self, number=7):
        self.set_issue_list([self.issue(number, labels=["factory:scope"])],
                            label="scope")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = ?", (number,)).fetchone()
        return self.coord.db.get(row["id"])

    def test_first_turn_dispatches_on_entry(self):
        job = self._scoping_job()
        self.assertIsNotNone(job.turn_key)
        self.assertTrue(job.turn_key.endswith("-t1"))
        turn = self.remote_turn(job, 1)
        self.assertTrue((turn / "receipt.json").is_file())
        self.assertTrue((turn / "input.json").is_file())
        self.assertTrue((turn / "runtime.json").is_file())
        # The freeze is the exact stdin payload — issue text never in argv.
        stdin1 = (self.remote / "turn-stdin.1").read_text()
        frozen = json.loads((turn / "input.json").read_text())
        self.assertEqual(json.loads(stdin1), frozen)
        self.assertEqual(frozen["stage"], "scoping")
        self.assertTrue(frozen["firstTurn"])
        for line in self.ssh_calls("factory turn"):
            self.assertNotIn("do it", line)   # the issue body never in argv

    def test_turn_dispatches_with_no_github_authority(self):
        self._scoping_job()
        # The worker-side submit env scrub is factory_turn.py's own; what the
        # coordinator must never do is ship tokens in the freeze or argv.
        stdin1 = (self.remote / "turn-stdin.1").read_text()
        self.assertNotIn("tok", stdin1)
        self.assertNotIn("GH_TOKEN", stdin1)

    def test_graph_input_carries_the_brief(self):
        job = self._scoping_job()
        turn = self.remote_turn(job, 1)
        gi = json.loads((turn / "graph-input.json").read_text())
        self.assertEqual(gi["stage"], "scoping")
        self.assertIn("Fix thing", gi["task"])
        self.assertIn("Stage: scoping", gi["task"])

    def test_terminal_output_applies_body_and_comment(self):
        job = self._scoping_job()
        self.turn_terminal(job, 1, body="revised body", comment="a question")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNone(job.turn_key)
        self.assertIsNotNone(job.plan_cursor)
        self.assertEqual(job.turn_failures, 0)
        gh = self.gh_log.read_text()
        self.assertIn("PATCH", gh)
        self.assertIn('{"body": "revised body"}', gh)   # the stdin payload log
        self.assertIn('{"body": "a question"}', gh)

    def test_turn_comment_posts_as_new_comment_not_status(self):
        job = self._scoping_job()
        self.turn_terminal(job, 1, body="", comment="turn comment one")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT kind, turn_key, posted_at FROM outbox"
            " WHERE comment_body = 'turn comment one'").fetchone()
        self.assertEqual(row["kind"], "turn")
        self.assertTrue(row["turn_key"].endswith("-t1"))
        self.assertIsNotNone(row["posted_at"])
        # And it never collapses: two turns produce two rows, both posted.
        self.set_issue_comments(7, [self.ic(101, body="answer")])
        job = self.coord.db.get(job.id)
        self.coord.db.update(job, plan_cursor=100)
        self.coord._turn_poll_due[job.id] = 0
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNotNone(job.turn_key)
        self.turn_terminal(job, 2, body="", comment="turn comment two")
        self.force_tick()
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM outbox WHERE kind = 'turn'"
            " AND posted_at IS NOT NULL").fetchone()
        self.assertEqual(rows["c"], 2)

    def test_noop_turn_commits_cursor_without_effects(self):
        job = self._scoping_job()
        self.turn_terminal(job, 1, body="", comment="")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNotNone(job.plan_cursor)
        gh = self.gh_log.read_text()
        self.assertNotIn("PATCH", gh)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM outbox WHERE kind = 'turn'").fetchone()
        self.assertEqual(rows["c"], 0)

    def test_authorized_comment_triggers_next_turn(self):
        job = self._scoping_job()
        self.turn_terminal(job, 1, body="", comment="q")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNone(job.turn_key)
        # An OWNER comment arrives after the committed cursor.
        self.set_issue_comments(7, [
            self.ic(100, body="earlier", created="2024-01-01T00:00:00Z"),
            self.ic(101, body="the answer", created="2024-01-02T00:00:00Z"),
        ])
        self.coord.db.update(job, plan_cursor=100)
        self.coord._turn_poll_due[job.id] = 0
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNotNone(job.turn_key)
        self.assertTrue(job.turn_key.endswith("-t2"))
        # The batch freeze marks exactly the new comment.
        frozen = json.loads(
            (self.remote_turn(job, 2) / "input.json").read_text())
        self.assertEqual(frozen["newCommentIds"], [101])
        self.assertFalse(frozen["firstTurn"])

    def test_unauthorized_comments_never_trigger(self):
        job = self._scoping_job()
        self.turn_terminal(job, 1, body="", comment="")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.coord.db.update(job, plan_cursor=100)
        self.set_issue_comments(7, [
            self.ic(101, login="random-user", assoc="NONE", body="drive-by"),
            self.ic(102, login="some-bot", assoc="NONE", body="bot noise", bot=True),
        ])
        self.coord._turn_poll_due[job.id] = 0
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNone(job.turn_key)

    def test_bot_comments_never_trigger_even_if_member(self):
        job = self._scoping_job()
        self.turn_terminal(job, 1, body="", comment="")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.coord.db.update(job, plan_cursor=100)
        self.set_issue_comments(7, [
            self.ic(101, login="org-bot", assoc="MEMBER", body="bot", bot=True),
        ])
        self.coord._turn_poll_due[job.id] = 0
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNone(job.turn_key)

    def test_repeated_failure_lands_in_needs_decision(self):
        self.coord.cfg.max_turn_failures = 3
        job = self._scoping_job()
        for seq in (1, 2, 3):
            self.turn_terminal(job, seq, status="failed")
            self.force_tick()
            job = self.coord.db.get(job.id)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertEqual(job.turn_failures, 3)
        rows = self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox"
            " WHERE comment_body LIKE '%needs-decision%turns failed%'").fetchall()
        self.assertEqual(len(rows), 1)

    def test_single_failure_redispatches_fresh(self):
        job = self._scoping_job()
        self.turn_terminal(job, 1, status="failed")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.turn_failures, 1)
        # The strike clears the pending record and the batch redetects at
        # once — the replacement turn is already in flight in the same pass.
        self.assertIsNotNone(job.turn_key)
        self.assertTrue(job.turn_key.endswith("-t2"))
        # Recovery clears the count.
        self.turn_terminal(job, 2, body="", comment="")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.turn_failures, 0)

    def test_lost_dispatch_redrives_byte_identical_input(self):
        job = self._scoping_job()
        first = (self.remote / "turn-stdin.1").read_text()
        # The dispatch never landed worker-side: no receipt at all.
        import shutil
        shutil.rmtree(self.remote_turn(job, 1))
        self.force_tick()
        count = int((self.remote / "turn-stdin.count").read_text())
        self.assertEqual(count, 2)
        second = (self.remote / "turn-stdin.2").read_text()
        self.assertEqual(first, second)   # the freeze never drifts
        job = self.coord.db.get(job.id)
        self.assertIsNotNone(job.turn_key)
        self.assertTrue(job.turn_key.endswith("-t1"))   # same turn, same key

    def test_deadline_stop_counts_a_failure(self):
        job = self._scoping_job()
        # The run stays live past the deadline.
        past = utcnow() - timedelta(minutes=self.coord.cfg.turn_deadline_minutes + 5)
        self.coord.db.update(job, turn_dispatched_at=iso(past))
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.turn_failures, 1)
        self.assertTrue(self.ssh_calls("turn-stop"))

    def test_needs_decision_recovery_on_edit(self):
        self.coord.cfg.max_turn_failures = 1   # one strike is enough here
        job = self._scoping_job()
        self.turn_terminal(job, 1, status="failed")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        # The person edits the issue — the digest changes and the stage resumes.
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, body="edited body",
                                        labels=["factory:scope"])], label="scope")
        self.coord.poll_intake(force=True)
        job = self.coord.db.get(job.id)
        self.assertEqual(job.state, State.SCOPING)

    def test_turn_admission_ahead_of_implementation(self):
        # One slot, one queued implementation job, one scoping issue: the
        # turn admits first.
        self.coord.cfg.max_running = 1
        impl = self.enqueue()   # issue 5, queued
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        job = self.coord.db.conn.execute(
            "SELECT * FROM jobs WHERE issue_number = 7").fetchone()
        impl = self.refresh(impl)
        self.assertIsNotNone(job["turn_key"])
        self.assertEqual(impl.state, State.QUEUED)   # still waiting for a slot

    def test_turn_waits_when_slots_full(self):
        self.coord.cfg.max_running = 1
        job = self.enqueue()   # claimed -> in-flight on the tick
        self.force_tick()
        assert self.refresh(job).state in (State.CLAIMED, State.PREPARING,
                                           State.RUNNING)
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT * FROM jobs WHERE issue_number = 7").fetchone()
        self.assertIsNone(row["turn_key"])

    def test_output_without_shape_is_a_failure(self):
        job = self._scoping_job()
        # Terminal success but no typed {body, comment} — unusable output.
        term = self.remote_turn(job, 1)
        term.mkdir(parents=True, exist_ok=True)
        (term / ".status").write_text(json.dumps(
            {"status": {"phase": "finished",
                        "terminalResult": {"status": "succeeded"}}}))
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.turn_failures, 1)


class TurnPollingTest(CoordinatorHarness):
    """The responsive comment cadence: hot conversations poll fast, quiet
    ones fall back to the tick."""

    def _applied_job(self, number=7):
        self.set_issue_list([self.issue(number, labels=["factory:scope"])],
                            label="scope")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = ?", (number,)).fetchone()
        job = self.coord.db.get(row["id"])
        self.turn_terminal(job, 1, body="", comment="")
        self.force_tick()
        return self.coord.db.get(row["id"])

    def test_cold_rows_skip_fast_passes(self):
        job = self._applied_job()
        self.coord.db.update(job, plan_cursor=100)
        self.coord._turn_poll_due[job.id] = 0
        # No recent comment activity — cold. A fast pass must not even poll.
        gh_before = self.gh_log.read_text().count("issues/7/comments")
        self.coord.advance_turns(fast=True)
        gh_after = self.gh_log.read_text().count("issues/7/comments")
        self.assertEqual(gh_before, gh_after)

    def test_hot_rows_poll_in_fast_passes(self):
        job = self._applied_job()
        self.coord.db.update(job, plan_cursor=100)
        import time
        self.coord._turn_activity[job.id] = time.time()   # conversation live
        self.coord._turn_poll_due[job.id] = 0
        self.set_issue_comments(7, [self.ic(101, body="answer")])
        gh_before = self.gh_log.read_text().count("issues/7/comments")
        self.coord.advance_turns(fast=True)
        gh_after = self.gh_log.read_text().count("issues/7/comments")
        self.assertGreater(gh_after, gh_before)
        # And the authorized comment dispatched a turn inside the fast pass.
        job = self.coord.db.get(job.id)
        self.assertIsNotNone(job.turn_key)

    def test_hot_window_keys_off_latest_comment_whoever_the_author(self):
        job = self._applied_job()
        import time
        now = time.time()
        recent = iso(__import__("datetime").datetime.fromtimestamp(
            now - 60, tz=__import__("datetime").UTC))
        self.set_issue_comments(7, [
            self.ic(101, login="factory-bot", bot=True, assoc="NONE",
                    body="the agent's own reply", created=recent)])
        self.coord._turn_poll_due[job.id] = 0
        job2 = self.coord.db.get(job.id)
        self.coord._turn_trigger(job2)
        # The bot comment never triggers — but it does keep the window hot.
        self.assertIn(job.id, self.coord._turn_activity)
        due = self.coord._turn_poll_due[job.id]
        self.assertLess(due - now, self.coord.cfg.tick_seconds + 1)


class TurnEdgeTest(CoordinatorHarness):
    """Corner semantics: self-loop prevention, promotion mid-turn, and what
    does not count as ambiguous."""

    def _scoping_job(self, number=7):
        self.set_issue_list([self.issue(number, labels=["factory:scope"])],
                            label="scope")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT id FROM jobs WHERE issue_number = ?", (number,)).fetchone()
        return self.coord.db.get(row["id"])

    def test_needs_decision_never_self_loops(self):
        # A turn revises the body, then failures exhaust the strikes. The
        # stored digest freezes at the FAILED content — the evolved body —
        # so the next poll must not 'recover' on its own.
        self.coord.cfg.max_turn_failures = 1
        job = self._scoping_job()
        self.turn_terminal(job, 1, body="agent-evolved body", comment="")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNotNone(job.plan_cursor)
        # GitHub now serves the evolved body — the fake gh is static, so
        # the fixtures must follow the PATCH the coordinator just made.
        self.set_issue_view(7, body="agent-evolved body", labels=["factory:scope"])
        # Turn 2: dispatch it by hand (comment trigger), then fail it out.
        self.set_issue_comments(7, [self.ic(101, body="go on")])
        self.coord._turn_poll_due[job.id] = 0
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNotNone(job.turn_key)
        self.turn_terminal(job, 2, status="failed")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        # The issue still carries the scope label and the evolved body —
        # several quiet polls must leave the row declined.
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, body="agent-evolved body",
                                        labels=["factory:scope"])], label="scope")
        self.force_tick()
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        # A human edit — the only recovery signal — re-enters the stage.
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, body="human revised",
                                        labels=["factory:scope"])], label="scope")
        self.coord.poll_intake(force=True)
        self.assertEqual(self.coord.db.get(job.id).state, State.SCOPING)

    def test_in_flight_turn_survives_promotion_and_applies(self):
        # The person swaps scope for ready while a turn is in flight: the
        # row enters the implementation pipeline AND the turn still
        # completes — its output applies.
        job = self._scoping_job()
        self.assertIsNotNone(job.turn_key)
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, labels=["factory:ready"])], label="ready")
        self.coord.poll_intake(force=True)
        job = self.coord.db.get(job.id)
        self.assertIn(job.state, (State.QUEUED, State.CLAIMED, State.PREPARING,
                                  State.RUNNING))
        key = job.turn_key
        self.assertIsNotNone(key)
        # The turn finishes: observe still processes it despite the row no
        # longer being in a planning stage.
        self.turn_terminal(job, 1, body="final scoped body",
                           comment="last question answered")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertIsNone(job.turn_key)
        self.assertIsNotNone(job.plan_cursor)
        gh = self.gh_log.read_text()
        self.assertIn('{"body": "final scoped body"}', gh)
        # No new turn dispatches — the row is in implementation now.
        self.assertEqual(self.turn_dispatch_count(), 1)

    def test_non_stage_labels_never_create_ambiguity(self):
        # Random other labels on the issue are irrelevant — only the stage
        # label set counts.
        self.set_issue_list(
            [self.issue(7, labels=["factory:scope", "bug", "help wanted"])],
            label="scope")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT state FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(row["state"], "scoping")

    def test_two_planning_labels_are_ambiguous(self):
        both = ["factory:scope", "factory:plan"]
        self.set_issue_list([self.issue(7, labels=both)], label="scope")
        self.set_issue_list([self.issue(7, labels=both)], label="plan")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT state FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(row["state"], "parked")

    def test_stage_swap_moves_scoping_to_planning_same_row(self):
        job = self._scoping_job()
        self.clear_issue_lists()
        self.set_issue_list([self.issue(7, labels=["factory:plan"])], label="plan")
        self.coord.poll_intake(force=True)
        job = self.coord.db.get(job.id)
        self.assertEqual(job.state, State.PLANNING)
        self.assertEqual(job.attempt, 1)

    def test_dispatch_refusal_counts_a_strike(self):
        # The worker verb refuses pre-submit (here: git trouble) — one
        # strike, and the batch redispatches next pass.
        self.set_issue_list([self.issue(7, labels=["factory:scope"])], label="scope")
        os.environ["STUB_FAIL"] = "git"
        self.coord.cfg.max_turn_failures = 3
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT * FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(row["turn_failures"], 1)
        os.environ["STUB_FAIL"] = ""
        # Recovery: the redispatch succeeds and applies.
        self.force_tick()
        job = self.coord.db.get(row["id"])
        self.assertIsNotNone(job.turn_key)
        self.turn_terminal(job, 2, body="", comment="")
        self.force_tick()
        job = self.coord.db.get(job.id)
        self.assertEqual(job.turn_failures, 0)

    def test_planning_first_turn_input_marks_first(self):
        # The planning stage's first turn freeze marks firstTurn and carries
        # the stage name.
        self.set_issue_list([self.issue(9, labels=["factory:plan"])], label="plan")
        self.force_tick()
        row = self.coord.db.conn.execute(
            "SELECT * FROM jobs WHERE issue_number = 9").fetchone()
        self.assertEqual(row["state"], "planning")
        frozen = json.loads(
            (self.remote / "turn-stdin.1").read_text())
        self.assertEqual(frozen["stage"], "planning")
        self.assertTrue(frozen["firstTurn"])


if __name__ == "__main__":
    unittest.main()
