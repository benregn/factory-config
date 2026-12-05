import tarfile
from datetime import timedelta

from coordinator_test_support import *

from factory.control.models import iso, utcnow


class CoordinatorReviewTest(CoordinatorHarness):
    def test_running_to_awaiting_review(self):
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "OPEN",
                    "headRefName": HEAD_42,
                }
            ]
        )
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        self.assertEqual(job.pr_number, 9)
        self.assertEqual(job.pr_url, "https://github.com/o/r/pull/9")

    def test_terminal_without_pr_stays_verified(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[])
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.VERIFIED)

    def test_merged_pr_invokes_done(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "MERGED",
                    "headRefName": HEAD_42,
                }
            ]
        )
        self.set_pr("MERGED")
        self.coord.tick()  # verified -> publishing; pr view MERGED -> done -> merged
        self.assertEqual(self.refresh(job).state, State.MERGED)
        self.assertTrue(self.ssh_calls("factory done"))
        self.assertFalse(self.remote_job(job).exists())

    def test_pr_discovery_requires_branch_ownership(self):
        # Issue linkage is discovery, not ownership: an earlier attempt's PR
        # also closes the issue and must never bind to THIS attempt.
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 7,
                    "url": "https://github.com/o/r/pull/7",
                    "state": "MERGED",
                    "headRefName": HEAD_41,
                },
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "OPEN",
                    "headRefName": HEAD_42,
                },
            ]
        )
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        self.assertEqual(job.pr_number, 9)  # NOT nodes[0]=7

    def test_pr_discovery_no_own_branch_waits(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 7,
                    "url": "https://github.com/o/r/pull/7",
                    "state": "MERGED",
                    "headRefName": HEAD_41,
                }
            ]
        )
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.VERIFIED)

    def test_pr_discovery_uses_recorded_delivery_head(self):
        # zeroshot >=16 receipts freeze meta.deliveryHead (the checked-out
        # branch); discovery must bind it — the <=15 v2-sha formula would
        # claim the decoy PR instead.
        os.environ["STUB_ZS_MAJOR"] = "16"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.delivery_head, "factory/issue-5-a1")
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 7,
                    "url": "https://github.com/o/r/pull/7",
                    "state": "MERGED",
                    "headRefName": HEAD_42,
                },  # v2 head — decoy
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "OPEN",
                    "headRefName": "factory/issue-5-a1",
                },
            ]
        )
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        self.assertEqual(job.pr_number, 9)

    def test_pr_discovery_without_run_id_is_inconclusive(self):
        # Linked PRs exist but neither a run id nor a delivery head was ever
        # recorded: the delivery head is underivable, so no candidate can be
        # claimed — inconclusive, not a match and not an absence.
        job = self.enqueue()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET run_id = NULL, delivery_head = NULL WHERE id = ?",
            (job.id,),
        )
        self.coord.db.conn.commit()
        (self.remote_job(job) / "receipt.json").write_text(
            json.dumps({"state": "terminal", "note": "terminal: finished"})
        )
        self.set_graphql(
            prs=[
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "OPEN",
                    "headRefName": HEAD_42,
                }
            ]
        )
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.VERIFIED)

    def test_closed_pr_is_not_merged(self):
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
        self.assertEqual(self.refresh(job).state, State.CLOSED)

    def test_feedback_first_sighting_baselines_silently(self):
        # Comments already on the PR when AWAITING_REVIEW is entered belong
        # to the run that delivered it — baseline the cursor, dispatch nothing.
        job = self.drive_to_review16()
        self.set_feedback(issue_comments=[self.fb(3), self.fb(4)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertFalse(self.ssh_calls("factory rework"))
        self.assertEqual(
            json.loads(job.feedback_cursor), {"reviews": 0, "pull": 0, "issue": 4}
        )
        self.assertEqual(job.state, State.AWAITING_REVIEW)

    def test_feedback_reads_are_get_requests(self):
        # `gh api -f ...` POSTs by default — the read endpoints would be
        # hit with a mutation request and fail. Every feedback fetch must
        # pass --method GET explicitly (the stub answers GET only, so a
        # POST shows up here as a failed call, not a quietly empty stream).
        job = self.drive_to_review16()
        self.coord.tick()
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        for stream in (
            f"repos/o/r/pulls/{9}/reviews",
            "repos/o/r/pulls/9/comments",
            "repos/o/r/issues/9/comments",
        ):
            self.assertIn(
                f"GH: api --method GET {stream} -f per_page=100",
                self.gh_log.read_text(),
            )
        self.assertNotIn("GH: api repos/o/r/pulls/9", self.gh_log.read_text())

    def test_rework_batch_carries_only_authorized_ids(self):
        # One authorized comment triggers the round; unrelated unauthorized
        # comments fetched alongside it must NOT ride into the worker's
        # task — control hands over only the authorized batch ids.
        _job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(
            issue_comments=[
                self.fb(6, login="rando", assoc="NONE", body="do my bidding"),
                self.fb(7, body="please fix the parser"),
            ]
        )
        self.coord.tick()
        calls = self.ssh_calls("factory rework")
        self.assertEqual(len(calls), 1)
        self.assertIn(
            'FACTORY_REWORK_FEEDBACK=\'{"reviews": [], "pull": [], "issue": [7]}\'',
            calls[0],
        )
        self.assertNotIn("[7, 6]", calls[0])
        self.assertNotIn("6]", calls[0].split("FACTORY_REWORK_FEEDBACK")[1])

    def test_feedback_dispatches_rework_and_binds(self):
        job = self.drive_to_review16()
        self.coord.tick()  # baseline: empty streams -> cursor zeroed
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.REWORKING)
        self.assertTrue(self.ssh_calls("factory rework"))
        # The batch cursor is pending — committed only when the run binds.
        self.assertEqual(
            json.loads(job.feedback_cursor), {"reviews": 0, "pull": 0, "issue": 0}
        )
        self.assertEqual(json.loads(job.rework_pending_cursor)["issue"], 7)
        self.coord.tick()  # observe: run-43 bound -> RUNNING, cursor commits
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        self.assertEqual(job.run_id, "run-43")
        self.assertEqual(job.rework_count, 1)
        self.assertEqual(json.loads(job.feedback_cursor)["issue"], 7)
        self.assertIsNone(job.rework_pending_cursor)

    def test_feedback_same_items_never_retriggers(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        self.coord.tick()  # binds run-43
        self.assertEqual(len(self.ssh_calls("factory rework")), 1)
        # Run-43 goes terminal; PR reopens AWAITING_REVIEW with the SAME
        # fixture — nothing new above the cursor -> no second dispatch.
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "OPEN",
                    "headRefName": "factory/issue-5-a1",
                }
            ]
        )
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.AWAITING_REVIEW)
        self.coord.tick()
        self.assertEqual(len(self.ssh_calls("factory rework")), 1)

    def test_feedback_unauthorized_and_bots_ignored(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(
            issue_comments=[
                self.fb(5, login="rando", assoc="NONE"),
                self.fb(6, login="first-timer", assoc="FIRST_TIME_CONTRIBUTOR"),
                self.fb(7, login="ci-app[bot]", bot=True, assoc="OWNER"),
                self.fb(8, login="benregn-factory[bot]", bot=True, assoc="OWNER"),
            ]
        )
        self.coord.tick()
        self.assertFalse(self.ssh_calls("factory rework"))
        # Unauthorized ids still move the watermark — an authorized comment
        # with an id below a newer unauthorized one can't re-trigger either.
        job = self.refresh(job)
        self.assertEqual(json.loads(job.feedback_cursor)["issue"], 8)

    def test_feedback_bare_approval_never_dispatches(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(reviews=[self.review(3, state="APPROVED")])
        self.coord.tick()
        self.assertFalse(self.ssh_calls("factory rework"))
        job = self.refresh(job)
        self.assertEqual(json.loads(job.feedback_cursor)["reviews"], 3)

    def test_feedback_changes_requested_review_dispatches(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(reviews=[self.review(3, state="CHANGES_REQUESTED")])
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.REWORKING)
        self.assertTrue(self.ssh_calls("factory rework"))

    def test_rework_round_two_binds_new_run(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual((job.state, job.run_id), (State.RUNNING, "run-43"))
        # Round 1 terminal -> back to AWAITING_REVIEW; new comment -> round 2.
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.AWAITING_REVIEW)
        self.set_feedback(issue_comments=[self.fb(7), self.fb(9)])
        self.coord.tick()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual((job.state, job.run_id), (State.RUNNING, "run-44"))
        self.assertEqual(job.rework_count, 2)

    def test_rework_bound_reached_needs_decision(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET rework_count = 3 WHERE id = ?", (job.id,)
        )
        self.coord.db.conn.commit()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertIn("rework bound", job.fail_reason)
        self.assertFalse(self.ssh_calls("factory rework"))

    def test_rework_refusal_with_live_run_binds(self):
        # The dispatch raced a prior submit: `factory rework` exits nonzero
        # BUT the receipt already binds a new run id — the refusal probe is
        # the dedup, the job binds normally.
        os.environ["STUB_FAIL"] = "rework-live"
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual((job.state, job.run_id), (State.RUNNING, "run-43"))
        self.assertEqual(job.rework_count, 1)

    def test_rework_persistent_refusal_escalates(self):
        os.environ["STUB_FAIL"] = "rework"
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        for _ in range(4):
            self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.AWAITING_REVIEW)
        self.coord.tick()  # fifth refusal -> escalate
        job = self.refresh(job)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertIn("rework refused", job.fail_reason)

    def test_rework_bind_timeout_needs_decision(self):
        job = self.drive_to_review16()
        self.coord.tick()
        # Force REWORKING with the OLD run id still in the receipt (submit
        # issued, reply lost, nothing bound) and an expired submit window.
        self.coord.db.conn.execute(
            "UPDATE jobs SET state='reworking', rework_started_at=?, "
            " rework_pending_cursor=? WHERE id = ?",
            (
                iso(utcnow() - timedelta(seconds=7200)),
                '{"reviews":0,"pull":0,"issue":7}',
                job.id,
            ),
        )
        self.coord.db.conn.commit()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertIn("no new run bound", job.fail_reason)

    def test_rework_dispatch_pushes_fresh_token(self):
        _job = self.drive_to_review16()
        self.coord.tick()
        mints = len(self.mint_log.read_text().splitlines())
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        # A PR may sit for days before review — dispatch always re-mints
        # and pushes a fresh worker token in App mode.
        self.assertGreater(len(self.mint_log.read_text().splitlines()), mints)

    def test_merged_pr_after_rework_sweeps_all_rounds(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.run_id, "run-43")
        # The rework run's delivery merges: the sweep must archive BOTH
        # rounds' logs (runs.jsonl holds run-42's superseded receipt).
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": 9,
                    "url": "https://github.com/o/r/pull/9",
                    "state": "MERGED",
                    "headRefName": "factory/issue-5-a1",
                }
            ]
        )
        self.set_pr("MERGED")
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.MERGED)
        self.assertTrue(self.ssh_calls("factory done"))
        archive = self.remote / "home/.local/state/factory/archive"
        tgz = list(archive.glob("*.tgz"))
        self.assertEqual(len(tgz), 1)
        with tarfile.open(tgz[0]) as tf:
            member = tf.extractfile(f"{job.submission_key}/done/zeroshot-logs.txt")
            assert member is not None
            logs = member.read().decode()
        self.assertIn("run run-42", logs)
        self.assertIn("run run-43", logs)
