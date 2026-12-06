import shutil
import subprocess

from coordinator_test_support import *

from factory.worker.files import parse_iso


class CoordinatorAdmissionTest(CoordinatorHarness):
    def test_tick_drives_stage_to_running(self):
        job = self.enqueue()
        self.coord.tick()
        job = self.coord.db.jobs_in_states(State.RUNNING)[0]
        self.assertEqual(job.run_id, "run-42")
        self.assertIsNotNone(job.deadline_at)
        self.assertEqual(job.base_sha, "deadbeef")
        self.assertTrue(self.ssh_calls("factory stage"))
        self.assertTrue(self.ssh_calls("factory run"))
        self.assertTrue(self.ssh_calls("github-token"))  # token pushed
        token_file = self.remote / "home/.local/state/factory/secrets/github-token"
        self.assertEqual(token_file.read_text().strip(), "fake-install-token")

    def test_cap_allows_same_repo_concurrency(self):
        # The cap bounds job COUNT, not repo: unrelated issues on one repo
        # run concurrently — the repo lease that serialized them is gone.
        # (Above the worker-safe default of 1 on purpose — see Admission.)
        self.coord.cfg.max_running = 2
        j1 = self.enqueue()
        self.set_issue()
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j1).state, State.RUNNING)
        self.assertEqual(self.refresh(j2).state, State.RUNNING)

    def test_cap_defers_over_limit_with_log(self):
        self.coord.cfg.max_running = 1
        j1 = self.enqueue()
        self.set_issue()
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j1).state, State.RUNNING)
        self.assertEqual(self.refresh(j2).state, State.QUEUED)
        claims = [m for m in self.logs if m.startswith("claim:")]
        self.assertEqual(len(claims), 1)
        self.assertIn("admitted 1 of 2", claims[0])
        self.assertIn("issue-6", claims[0])
        self.coord.tick()  # same blocked set -> no repeat log
        self.assertEqual(1, len([m for m in self.logs if m.startswith("claim:")]))
        # A changed waiting set logs again — nothing admitted, slots full.
        self.set_issue()
        self.enqueue(url="https://github.com/o/r/issues/7")
        self.coord.tick()
        claims = [m for m in self.logs if m.startswith("claim:")]
        self.assertEqual(len(claims), 2)
        self.assertIn("nothing admitted", claims[1])
        self.assertIn("issue-6", claims[1])
        self.assertIn("issue-7", claims[1])

    def test_default_cap_admits_three_jobs(self):
        # Worker locking is job-scoped, so the default admits genuinely
        # concurrent jobs: three distinct issues dispatch to RUNNING in
        # one tick while a fourth stays QUEUED on the cap.
        jobs = [self.enqueue()]
        self.set_issue()
        jobs.extend(
            self.enqueue(url=f"https://github.com/o/r/issues/{n}") for n in (6, 7, 8)
        )
        self.assertEqual(self.coord.cfg.max_running, 3)
        self.coord.tick()
        for j in jobs[:3]:
            self.assertEqual(self.refresh(j).state, State.RUNNING, j)
        self.assertEqual(self.refresh(jobs[3]).state, State.QUEUED)
        self.assertFalse(self.ssh_calls("issue-8"))

    def test_token_refresh_is_one_push_for_all_in_flight(self):
        # secrets/github-token is worker-global: two live jobs share it, so
        # refresh pushes once and stamps every covered row.
        self.coord.cfg.max_running = 2
        j1 = self.enqueue()
        self.set_issue()
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j1).state, State.RUNNING)
        self.assertEqual(self.refresh(j2).state, State.RUNNING)
        pushes = len(self.ssh_calls("github-token"))
        self.coord.db.conn.execute(
            "UPDATE jobs SET token_pushed_at = '2000-01-01T00:00:00Z'"
        )
        self.coord.db.conn.commit()
        self.coord.tick()
        self.assertEqual(len(self.ssh_calls("github-token")), pushes + 1)
        for j in (j1, j2):
            self.assertNotEqual(self.refresh(j).token_pushed_at, "2000-01-01T00:00:00Z")

    def test_overlap_note_names_shared_paths(self):
        # Two same-repo PRs touching the same file: the second discovery's
        # comment names the overlap — advisory, never blocking.
        os.environ["STUB_ZS_MAJOR"] = "16"
        _j1 = self.drive_to_review(pr_num=9, head="factory/issue-5-a1")
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j2).state, State.RUNNING)
        (self.remote_job(j2) / ".terminal").write_text("finished")
        self.set_pr_files(9, ["src/shared.py", "README.md"])
        self.set_pr_files(10, ["src/shared.py", "docs/x.md"])
        self.set_graphql(
            prs=[
                {
                    "number": 10,
                    "url": "https://github.com/o/r/pull/10",
                    "state": "OPEN",
                    "headRefName": "factory/issue-6-a1",
                }
            ]
        )
        self.coord.tick()
        self.assertEqual(self.refresh(j2).state, State.AWAITING_REVIEW)
        bodies = [
            r[0]
            for r in self.coord.db.conn.execute(
                "SELECT comment_body FROM outbox WHERE job_id = ? ORDER BY id", (j2.id,)
            ).fetchall()
        ]
        self.assertIn("overlaps #9", bodies[-1])
        self.assertIn("src/shared.py", bodies[-1])
        self.assertNotIn("docs/x.md", bodies[-1])

    def test_stage_failure_marks_failed(self):
        os.environ["STUB_FAIL"] = "stage"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("stage", job.fail_reason.lower())
        self.assertFalse(self.ssh_calls("factory run"))

    def test_lost_submit_reply_never_resubmits(self):
        # run writes the receipt then the reply dies: receipt exists -> RUNNING,
        # and `factory run` is never invoked a second time.
        os.environ["STUB_FAIL"] = "run-silent"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        self.assertEqual(job.run_id, "run-42")
        self.coord.tick()
        self.assertEqual(len(self.ssh_calls("factory run")), 1)

    def test_submitting_receipt_reconciles_without_resubmit(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / "receipt.json").write_text(
            '{"state":"submitting","submissionKey":"k"}'
        )
        self.coord.tick()
        # `factory status` replayed the frozen argv0; the executor dedup made
        # the receipt active — exactly one run, exactly one `run` invocation.
        self.assertEqual(self.refresh(job).state, State.RUNNING)
        self.assertEqual(self.remote_receipt(job)["state"], "active")
        self.assertEqual(self.remote_receipt(job)["runId"], "run-42")
        self.assertEqual(len(self.ssh_calls("factory run")), 1)

    def test_deadline_stop_marks_failed(self):
        job = self.enqueue()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET deadline_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (job.id,),
        )
        self.coord.db.conn.commit()
        self.coord.tick()
        job = self.refresh(job)
        # Stub stop wrote a terminal receipt -> STOPPING resolved to FAILED in
        # the same tick, deadline context preserved in the reason.
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("deadline", job.fail_reason)
        self.assertTrue(self.ssh_calls("factory stop"))
        bodies = [
            r[0]
            for r in self.coord.db.conn.execute(
                "SELECT comment_body FROM outbox"
            ).fetchall()
        ]
        self.assertTrue(any("deadline" in b for b in bodies))

    def test_stop_unconfirmed_keeps_ownership(self):
        # force-stop accepted but the run stays live (ZS_STOP_LANDS=0: the
        # stub controller never reports it stopped): park in STOPPING with
        # its slot held — never FAILED, never freed — until the executor is
        # positively terminal.
        os.environ["ZS_STOP_LANDS"] = "0"
        self.coord.cfg.max_running = 1
        job = self.enqueue()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET deadline_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (job.id,),
        )
        self.coord.db.conn.commit()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.STOPPING)
        self.assertIsNotNone(job.stop_requested_at)
        self.assertTrue(self.ssh_calls("factory stop"))
        self.coord.tick()  # still live -> still STOPPING (re-stop throttled)
        self.assertEqual(self.refresh(job).state, State.STOPPING)
        # The occupied slot is the ownership proof: a queued job cannot
        # claim while the stop is unconfirmed.
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j2).state, State.QUEUED)
        (self.remote_job(job) / ".terminal").write_text("stopped")
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("deadline", job.fail_reason)
        self.coord.tick()  # freed slot -> the queued job claims and runs
        self.assertEqual(self.refresh(j2).state, State.RUNNING)

    def test_ssh_transport_drop_is_transient_not_failed(self):
        # ssh exit 255 is a transport failure — the remote verb may have run;
        # it must retry, never permanently fail the job.
        os.environ["STUB_FAIL"] = "ssh-drop"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.CLAIMED)  # token push dropped; claim stands
        os.environ["STUB_FAIL"] = ""
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.RUNNING)

    def test_control_deadline_propagates_to_meta(self):
        # cfg.deadline_minutes rides `factory run`'s env and lands in the
        # frozen meta — the worker's own 45m default must not silently win.
        self.coord.cfg.deadline_minutes = 99
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        meta = json.loads((self.remote_job(job) / "meta.json").read_text())
        self.assertEqual(meta["stopDeadlineMinutesFromSubmit"], 99)
        created = parse_iso(meta["createdAt"])
        deadline = parse_iso(job.deadline_at)
        assert created is not None and deadline is not None
        self.assertAlmostEqual((deadline - created).total_seconds(), 99 * 60, delta=5)
        self.assertTrue(self.ssh_calls("FACTORY_DEADLINE_MINUTES=99"))

    def test_meta_unreadable_defers_advance(self):
        # A receipt exists but meta.json is unreadable: advance must defer the
        # RUNNING transition rather than invent workspace/deadline fallbacks.
        os.environ["STUB_FAIL"] = "run-silent"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        (self.remote_job(job) / "meta.json").unlink()
        self.coord.db.conn.execute(
            "UPDATE jobs SET state='preparing' WHERE id = ?", (job.id,)
        )
        self.coord.db.conn.commit()
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.PREPARING)

    def test_token_refresh_pushes_when_stale(self):
        job = self.enqueue()
        self.coord.tick()
        self.assertEqual(len(self.mint_log.read_text().splitlines()), 1)
        job = self.refresh(job)
        self.assertIsNotNone(job.token_pushed_at)
        # Simulate a run outliving the 40-minute refresh interval.
        self.coord.db.conn.execute(
            "UPDATE jobs SET token_pushed_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (job.id,),
        )
        self.coord.db.conn.commit()
        self.coord.tick()
        self.assertEqual(len(self.mint_log.read_text().splitlines()), 2)
        self.assertEqual(len(self.ssh_calls("github-token")), 2)

    def test_token_no_refresh_when_fresh(self):
        _job = self.enqueue()
        self.coord.tick()  # push #1 stamps token_pushed_at = now
        self.coord.tick()  # RUNNING but token is fresh: no re-mint, no re-push
        self.assertEqual(len(self.mint_log.read_text().splitlines()), 1)
        self.assertEqual(len(self.ssh_calls("github-token")), 1)

    def test_mint_request_body_role_scoped_permissions(self):
        """The emitted installation-token request must carry the permissions
        each role's callers actually use — a scoped token cannot be widened
        by the App grant, and issues:read would 403 both the delivery
        comment POST and the coordinator's status comments."""
        script = Path(__file__).parent.parent / "contrib/mint-app-token.sh"
        if not all(shutil.which(t) for t in ("openssl", "jq")):
            self.skipTest("openssl/jq not on PATH")
        key = self.fixtures / "app.private-key.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(key), "2048"],
            check=True,
            capture_output=True,
        )
        curl_log = self.fixtures / "curl-body.log"
        curl_dir = Path(self.tmp.name) / "curlbin"
        curl_dir.mkdir()
        write_exe(
            curl_dir / "curl",
            "#!/usr/bin/env bash\n"
            'while [ $# -gt 0 ]; do [ "$1" = "-d" ] && printf "%s\\n" "$2"'
            f' >> "{curl_log}"; shift; done\n'
            'echo \'{"token":"tok","expires_at":"x"}\'\n',
        )
        env = {**os.environ, "PATH": f"{curl_dir}:{os.environ['PATH']}"}
        expected = {
            "worker": {
                "contents": "write",
                "pull_requests": "write",
                "issues": "write",
                "checks": "read",
                "statuses": "read",
                "actions": "read",
                "administration": "read",
            },
            "control": {"issues": "write", "pull_requests": "read"},
        }
        for role, want in expected.items():
            curl_log.write_text("")
            out = subprocess.run(
                [
                    "bash",
                    str(script),
                    "--app-id",
                    "1",
                    "--installation-id",
                    "2",
                    "--key",
                    str(key),
                    "--repos",
                    "o/r",
                    "--role",
                    role,
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(out.returncode, 0, f"{role}: {out.stderr}")
            body = json.loads(curl_log.read_text().strip())
            self.assertEqual(body["permissions"], want, role)
            self.assertEqual(body["repositories"], ["r"], role)

    def test_failed_receipt_marks_failed(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("failed")
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.FAILED)

    def test_shared_status_fixture_drives_reconcile(self):
        # The exact tests/fixtures/status/terminal-stopped.json payload the
        # worker-side contract tests feed factory_job.py drives this
        # reconcile end-to-end — one status contract, both sides.
        job = self.enqueue()
        self.coord.tick()
        fixture = (
            Path(__file__).parent.parent
            / "tests"
            / "fixtures"
            / "status"
            / "terminal-stopped.json"
        )
        shutil.copy(fixture, self.remote_job(job) / ".status")
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("stopped", job.fail_reason)

    def test_malformed_status_is_inconclusive_not_live(self):
        # A zero-exit but unreadable status payload is observation-failed
        # uncertainty — the run may be terminal — never a confident "live".
        logs: list[str] = []
        job = self.enqueue()
        self.coord.tick()
        self.coord.log = logs.append  # ty: ignore[invalid-assignment] — deliberate capture
        fixture = (
            Path(__file__).parent.parent
            / "tests"
            / "fixtures"
            / "status"
            / "malformed.txt"
        )
        shutil.copy(fixture, self.remote_job(job) / ".status")
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        self.assertTrue(
            any("observation-failed" in line for line in logs),
            f"expected observation-failed in logs: {logs}",
        )

    def test_aborted_receipt_marks_cancelled(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / "receipt.json").write_text(
            '{"state":"aborted","note":"no run for key"}'
        )
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.CANCELLED)

    def test_restart_persists_state_no_duplicate_submit(self):
        job = self.enqueue()
        self.coord.tick()
        coord2 = Coordinator(self.coord.cfg, log=lambda *_: None)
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
        coord2.tick()
        job2 = coord2.db.jobs_in_states(State.MERGED)[0]
        self.assertEqual(job2.submission_key, job.submission_key)
        self.assertEqual(len(self.ssh_calls("factory run")), 1)


if __name__ == "__main__":
    raise SystemExit(
        "Run the full suite with: python3 -m unittest discover -s coordinator -q"
    )
