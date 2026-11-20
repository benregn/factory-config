if __package__:
    from .dashboard_test_support import *  # noqa: F403
else:
    from dashboard_test_support import *  # noqa: F403

class DashboardActionsTest(DashboardHarness):
    def test_post_requires_nonce(self):
        code, _ = self.srv.post({"action": "stop", "job_id": "1"})
        self.assertEqual(code, 403)

    def test_stop_without_run_id_rejected(self):
        """Job 6 has a dir but no bound run — preview must refuse rather
        than mint --expect-run=, which matches an unbound receipt's empty
        runId and would fall through to reconcile (submission replay)."""
        n = len(self.srv.dash.actions.history)
        code, body = self.srv.post(
            {"action": "stop", "job_id": "6",
             "nonce": self.srv.dash.nonce})
        self.assertEqual(code, 400)
        self.assertIn("no confirmed run", body)
        self.assertEqual(len(self.srv.dash.actions.history), n)

    def test_done_is_not_offered(self):
        """done sweeps the shared checkout/receipt — unsynchronized
        against coordinator rework, so it stays on the worker CLI."""
        n = len(self.srv.dash.actions.history)
        code, body = self.srv.post(
            {"action": "done", "job_id": "1",
             "nonce": self.srv.dash.nonce})
        self.assertEqual(code, 400)
        self.assertIn("worker CLI", body)
        self.assertEqual(len(self.srv.dash.actions.history), n)

    def test_stop_flow_confirm_then_run(self):
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce})
        self.assertEqual(code, 200)                  # confirm page
        self.assertIn("factory stop", body)
        self.assertIn("~/fake/job", body)
        self.assertIn("--expect-run=", body)         # bound expected run
        self.assertIn("run-42", body)
        self.assertIn('name="confirm_id"', body)     # server-issued token

        code, _ = self.confirm("stop", job_id="1")
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        log = self.ssh_log().replace("'", "").replace('"', '')
        # in-verb guard: the verb checks the previewed run id on the same
        # receipt snapshot it acts on.
        self.assertIn("factory stop $HOME/fake/job --expect-run=run-42",
                      log)

    def test_confirm_single_use(self):
        """A confirm token executes once — replaying it is refused."""
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce})
        token = self.confirm_token(body)
        code, _ = self.srv.post(
            {"nonce": nonce, "confirmed": "1", "confirm_id": token})
        self.assertEqual(code, 200)
        self.srv.wait_action(self.srv.dash.actions.history[0].seq)
        code, body = self.srv.post(
            {"nonce": nonce, "confirmed": "1", "confirm_id": token})
        self.assertEqual(code, 400)
        self.assertIn("already used", body)

    def test_confirm_expires(self):
        nonce = self.srv.dash.nonce
        self.srv.dash._confirmations.clock = lambda: 0
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce})
        token = self.confirm_token(body)
        self.srv.dash._confirmations.clock = lambda: 9999
        code, body = self.srv.post(
            {"nonce": nonce, "confirmed": "1", "confirm_id": token})
        self.assertEqual(code, 400)
        self.assertIn("expired", body)

    def test_confirm_ignores_client_targets(self):
        """Fields on the confirmed POST are inert — the stored preview
        decides what runs, so a tampered job_id/checkpoint changes
        nothing."""
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "resume", "job_id": "1", "nonce": nonce,
             "checkpoint": "cp-2"})
        token = self.confirm_token(body)
        code, _ = self.srv.post(
            {"nonce": nonce, "confirmed": "1", "confirm_id": token,
             "job_id": "5", "checkpoint": "evil"})
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertIn("cp-2", a.command)
        self.assertNotIn("evil", a.command)
        self.assertNotIn("job5", self.ssh_log())

    def test_stale_confirm_rejected(self):
        """If the target moved underneath the preview, the stored
        confirmation is stale — the fresh resolution must disagree."""
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce})
        token = self.confirm_token(body)
        conn = sqlite3.connect(self.srv.tmp / "coordinator.db")
        try:
            conn.execute("UPDATE jobs SET job_dir='~/MOVED' WHERE id=1")
            conn.commit()
            code, body = self.srv.post(
                {"nonce": nonce, "confirmed": "1", "confirm_id": token})
            self.assertEqual(code, 400)
            self.assertIn("stale", body)
        finally:
            conn.execute("UPDATE jobs SET job_dir='~/fake/job' WHERE id=1")
            conn.commit()
            conn.close()

    def test_observe_is_explicit_action(self):
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "observe", "job_id": "1", "nonce": nonce})
        self.assertEqual(code, 200)
        self.assertIn("reconciles", body)            # confirm is honest
        self.confirm("observe", job_id="1")
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        self.assertIn("factory observe $HOME/fake/job",
                      self.ssh_log().replace('"', ''))

    def test_resume_passes_checkpoint_and_flags_rebind(self):
        self.confirm("resume", job_id="1", checkpoint="cp-2")
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        log = self.ssh_log()
        self.assertIn("zeroshot resume run-42", log)
        self.assertIn("--from-checkpoint cp-2", log)
        self.assertIn("--discard-workspace-changes", log)
        # resume has no in-verb expect flag, so the shell guard carries
        # the expected-run check in the same ssh call.
        self.assertIn("receipt.json runId", log)
        code, body = self.srv.get(f"/action/{a.seq}")
        self.assertIn("run-43", body)        # successor id surfaced
        self.assertIn("rebind", body)

    def test_resume_refuses_db_drift_at_dequeue(self):
        """The thunk rechecks BOTH bindings fresh: a coordinator-row run
        id that drifts after confirmation must kill the queued resume —
        the remote receipt guard alone can't see it."""
        fields = {"action": "resume", "job_id": "1", "checkpoint": "cp-2"}
        _, _, fn, _ = dashboard.build_action(self.srv.dash, fields, None)
        conn = sqlite3.connect(self.srv.tmp / "coordinator.db")
        try:
            conn.execute("UPDATE jobs SET run_id='run-zz' WHERE id=1")
            conn.commit()
            with self.assertRaises(ValueError) as ctx:
                fn()
            self.assertIn("drift", str(ctx.exception))
        finally:
            conn.execute("UPDATE jobs SET run_id='run-42' WHERE id=1")
            conn.commit()
            conn.close()

    def test_resume_requires_checkpoint(self):
        code, _ = self.srv.post(
            {"action": "resume", "job_id": "1",
             "nonce": self.srv.dash.nonce, "checkpoint": ""})
        self.assertEqual(code, 400)

    def test_enqueue_validates_url(self):
        nonce = self.srv.dash.nonce
        code, _ = self.srv.post({"action": "enqueue", "nonce": nonce,
                                 "issue_url": "not a url"})
        self.assertEqual(code, 400)
        code, _ = self.srv.post(
            {"action": "enqueue", "nonce": nonce,
             "issue_url": "https://github.com/other/repo/issues/1"})
        self.assertEqual(code, 400)          # not the allowlisted repo

    def test_enqueue_runs_coordinator_verb(self):
        self.confirm("enqueue",
                     issue_url="https://github.com/o/r/issues/11")
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        self.assertIn("enqueue https://github.com/o/r/issues/11",
                      self.srv.coord_log.read_text())

    def test_coordinator_verbs_not_offered(self):
        """tick/poll/flush/rework belong to the running coordinator — the
        dashboard must reject them rather than race its mutations."""
        before = self.srv.coord_log.read_text() \
            if self.srv.coord_log.exists() else ""
        for verb in ("tick", "poll", "flush", "rework"):
            code, _ = self.confirm(verb, job_id="1")
            self.assertEqual(code, 400, verb)
        after = self.srv.coord_log.read_text() \
            if self.srv.coord_log.exists() else ""
        self.assertEqual(before, after)      # coordinator never invoked

    def test_unknown_action_rejected(self):
        code, _ = self.srv.post({"action": "rm -rf /",
                                 "nonce": self.srv.dash.nonce})
        self.assertEqual(code, 400)
