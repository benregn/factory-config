import subprocess
import sys
import urllib.request

from dashboard_test_support import *
from storage_test_support import events_replaced


class DashboardReadViewsTest(DashboardHarness):
    def test_dashboard_modules_import_from_repo_root(self):
        modules = (
            "actions",
            "assets",
            "job_view",
            "logpipe",
            "render",
            "views",
            "worker_reads",
            "dashboard",
        )
        code = (
            "import sys; before = list(sys.path); "
            + "; ".join(f"import factory.dashboard.{name}" for name in modules)
            + "; assert sys.path == before, (before, sys.path)"
        )
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parent.parent,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_module_starts_from_another_directory(self):
        """The service entry point is `-m factory.dashboard.dashboard`: cwd-
        independent as long as the package is importable (PYTHONPATH here;
        the systemd unit's WorkingDirectory provides it in deployment)."""
        package_parent = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(package_parent)
            env.update(
                FACTORY_DASHBOARD_HOST="127.0.0.1",
                FACTORY_DASHBOARD_PORT="0",
                FACTORY_CONTROL_ENV=str(Path(tmp) / "no-env"),
            )
            with self.assertRaises(subprocess.TimeoutExpired) as stopped:
                subprocess.run(
                    [sys.executable, "-u", "-m", "factory.dashboard.dashboard"],
                    cwd=tmp,
                    env=env,
                    capture_output=True,
                    timeout=2,
                    check=False,
                )
            self.assertIn(
                b"factory dashboard on http://127.0.0.1:0",
                stopped.exception.stdout or b"",
            )

    def test_overview_does_not_read_worker_after_invalid_token_timestamp(self):
        calls = []
        jobs = [{"state": "running", "token_pushed_at": "2026-01-01T00:00:00"}]
        with self.assertRaises(TypeError):
            dashboard.overview(
                jobs,
                "unit",
                "probe",
                lambda: calls.append("outbox"),
                lambda: calls.append("runs"),
                "db",
                2400,
                {"running"},
                lambda: [],
            )
        self.assertEqual(calls, [])

    def test_overview_token_indicator_counts_claimed_jobs(self):
        """CLAIMED is in-flight: the token is pushed during claim, so a job
        parked there still yields a fresh stamp — not `n/a`."""
        now = dashboard.utcnow()
        jobs = [
            {
                "id": 1,
                "state": "claimed",
                "token_pushed_at": now,
                "submission_key": "k",
                "issue_url": "https://x/1",
                "issue_number": 1,
                "attempt": 1,
                "pr_url": "",
                "pr_number": None,
                "run_id": None,
                "deadline_at": None,
                "fail_reason": None,
                "updated_at": now,
            }
        ]
        body = dashboard.overview(
            jobs,
            "unit",
            "probe",
            lambda: 0,
            lambda: {"runs": []},
            "db",
            2400,
            dashboard.IN_FLIGHT,
            lambda: [],
        )
        self.assertIn("fresh", body)
        self.assertNotIn("worker token</b> n/a", body)

    def test_overview_lists_jobs_by_group(self):
        code, body = self.srv.get("/")
        self.assertEqual(code, 200)
        self.assertIn("o-r-issue-7-a1-k1", body)
        self.assertIn("o-r-issue-9-a2-k3", body)
        self.assertIn("needs decision", body)
        self.assertIn("awaiting review", body)
        self.assertIn("st-running", body)
        self.assertIn("st-needs-decision", body)
        self.assertIn("#7", body)
        # orphan section: run-orphan is in `zeroshot list` but no job row
        self.assertIn("run-orphan", body)
        self.assertNotIn("run-42</td>", body.split("zeroshot runs")[1])

    def test_overview_activity_reads_full_retained_history(self):
        """Regression: the events read must span the table's retention —
        grouping happens after it, so a shorter window lets a long idle
        run hide earlier decisions still kept in the table."""
        rows = [
            (
                "2026-01-01T00:00:00Z",
                "claim: nothing admitted — 3/3 slots in use; waiting: k1",
            )
        ] + [("2026-01-01T00:01:00Z", "intake: no labeled issues")] * 250
        with events_replaced(self.srv.tmp / "coordinator.db", rows):
            code, body = self.srv.get("/")
            self.assertEqual(code, 200)
            self.assertIn("nothing admitted", body)
            self.assertIn("×250", body)  # noqa: RUF001 — asserts the intentional UI glyph

    def test_overview_shows_coordinator_activity(self):
        """The events table mirrors the coordinator's log: newest first,
        consecutive identical lines collapsed with a ×N count."""  # noqa: RUF002
        code, body = self.srv.get("/")
        self.assertEqual(code, 200)
        self.assertIn("activity", body)
        self.assertIn("admitted 1 of 2 queued", body)
        self.assertIn("intake: 2 labeled", body)
        self.assertIn("intake: no labeled issues", body)
        self.assertIn("×2", body)  # noqa: RUF001 — asserts the intentional UI glyph

    def test_job_detail_snapshot_and_run(self):
        code, body = self.srv.get("/job/1")
        self.assertEqual(code, 200)
        self.assertIn("worker snapshot", body)
        self.assertIn("receipt.runId", body)
        self.assertIn("factory/issue-7-a1", body)  # meta featureBranch
        self.assertIn("run-42", body)
        self.assertIn("running", body)  # zeroshot status phase
        self.assertIn("cp-1", body)  # checkpoint select
        self.assertIn("cp-2", body)
        self.assertIn("Resume from checkpoint", body)
        code, body = self.srv.get("/job/2")
        self.assertIn("pull/13", body)  # pr link from db row

    def test_job_detail_reads_worker_calls_in_order(self):
        """The page reads the snapshot first — it decides the run id —
        then the run's status, then its checkpoints."""
        before = self.ssh_log()
        code, _ = self.srv.get("/job/1?refresh=1")  # fresh: read the snapshot
        self.assertEqual(code, 200)
        lines = self.ssh_log()[len(before) :].splitlines()
        snap = next(i for i, line in enumerate(lines) if "receipt.json" in line)
        status = next(
            i for i, line in enumerate(lines) if "zeroshot status run-42" in line
        )
        cps = next(
            i for i, line in enumerate(lines) if "zeroshot checkpoints run-42" in line
        )
        self.assertLess(snap, status)
        self.assertLess(status, cps)

    def test_job_detail_reads_nothing_without_a_run(self):
        """No run id means no run to read: neither status nor checkpoints
        are asked for. Job 6 has a job dir but no bound run."""
        for job_id in (3, 6):
            before = self.ssh_log()
            code, body = self.srv.get(f"/job/{job_id}")
            self.assertEqual(code, 200)
            new = self.ssh_log()[len(before) :]
            self.assertNotIn("zeroshot status", new)
            self.assertNotIn("zeroshot checkpoints", new)
            self.assertNotIn("run <span", body)

    def test_job_detail_reads_checkpoints_after_status_error(self):
        """A status failure must not swallow the checkpoints — the resume
        form needs them, and the page says the status read failed."""
        calls = []

        def ztool(*args, **_kwargs):
            calls.append(args[0])
            if args[0] == "status":
                raise dashboard.FactoryError("boom")
            return '{"checkpoints":[{"id":"cp-1"}]}'

        dash = self.srv.dash
        saved = dash.ztool
        dash.ztool = ztool
        try:
            code, body = self.srv.get("/job/1")
        finally:
            dash.ztool = saved
        self.assertEqual(code, 200)
        self.assertEqual(calls, ["status", "checkpoints"])
        self.assertIn("zeroshot status: boom", body)
        self.assertIn("cp-1", body)

    def test_job_detail_run_outcome(self):
        """A terminal status decomposes on the page: per-verifier verdicts
        with diagnostics, recorded node failures with a failure-class
        hint, token usage and the recoverable caveat — all read from the
        status payload the page already fetches (job 2 / run-99)."""
        code, body = self.srv.get("/job/2")
        self.assertEqual(code, 200)
        self.assertIn("run outcome", body)
        # verifier rows: node, verdict badge, diagnostic text
        self.assertIn("<td>code</td>", body)
        self.assertIn("acceptance", body)
        self.assertIn("st-rejected", body)
        self.assertIn("st-accepted", body)
        self.assertIn("OAuth attempt data", body)
        # a non-JSON verifier message renders verbatim
        self.assertIn("plain text verdict, not json", body)
        # recorded node failures get a classification hint
        self.assertIn("provider content filter", body)
        self.assertIn("provider quota", body)
        self.assertIn("crash after 519.2s", body)
        # meta strip: token usage, short revision, recoverable
        self.assertIn("1.5M in / 160k out / 32.6M cache-read", body)
        self.assertIn("0123456789ab", body)
        self.assertIn("workspace recoverable", body)
        self.assertIn("frozen at submit", body)

    def test_job_detail_no_outcome_while_running(self):
        """A non-terminal status carries no context — no outcome block."""
        code, body = self.srv.get("/job/1")
        self.assertEqual(code, 200)
        self.assertIn("running", body)
        self.assertNotIn("run outcome", body)

    def test_gets_are_read_only(self):
        """A page view must never mutate — the regression guard for
        `factory observe` (a reconcile that can replay submissions)
        having been removed from GET paths."""
        before = self.ssh_log()
        for path in (
            "/",
            "/job/1",
            "/job/1/log?run=run-42",
            "/job/2",
            "/job/5",
            "/job/5/log?run=run-bb",
            "/job/5/log?run=run-aa",
            "/actions",
            "/enqueue",
        ):
            code, _ = self.srv.get(path)
            self.assertEqual(code, 200, path)
        new = self.ssh_log()[len(before) :]
        self.assertNotRegex(new, r"factory (observe|stop|done|run|rework|stage|doctor)")
        self.assertNotIn("resume", new)

    def test_refresh_busts_snapshot_cache(self):
        self.srv.get("/job/1")  # warm the cache
        before = self.ssh_log()
        self.srv.get("/job/1")  # cached — no new read
        self.assertNotIn("receipt.json", self.ssh_log()[len(before) :])
        self.srv.get("/job/1?refresh=1")  # forced re-read
        self.assertIn("receipt.json", self.ssh_log()[len(before) :])

    def test_job_log_tail_is_a_server_rendered_fragment(self):
        with urllib.request.urlopen(self.srv.url("/job/1/log?run=run-42")) as r:
            body = r.read().decode()
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get_content_type(), "text/html")
        self.assertTrue(body.startswith('<div id="log" class="log">'))
        self.assertIn('<pre id="lograw" style="display:none">', body)
        # c1/c2: ordinary records become rows with filter levels.
        self.assertIn('data-lv="info"', body)
        self.assertIn('<span class="badge lv-info">INFO</span>', body)
        self.assertIn(
            'worker-dispatch</span><div class="lmsg"><span>line one</span>', body
        )
        self.assertIn('data-lv="warn"', body)
        self.assertIn("retrying after backoff", body)
        # c3: the payload span inside prose becomes a collapsed JSON tree.
        self.assertIn('verdict  </span><details class="ljson">', body)
        self.assertIn(
            "&quot;ok&quot;:false,&quot;why&quot;:&quot;tests failed&quot;", body
        )
        # c4/c5: whole-message and double-encoded payloads become trees.
        self.assertIn(
            '<span class="jk">whole</span> <span class="jv js">&quot;json&quot;</span>',
            body,
        )
        self.assertIn(
            '<span class="jk">quoted</span> <span class="jv js">&quot;payload&quot;</span>',
            body,
        )
        # c6: redacted text is muted; c7: the U+2028 stays inside one record row.
        self.assertIn(
            '<span class="mut">&lt;redacted: message exceeded bounds&gt;</span>', body
        )
        self.assertIn("<span>part one\u2028part two</span>", body)
        # Non-NDJSON lines are noise rows, not parsed records.
        self.assertIn('<span class="lograwline">plain stderr noise</span>', body)
        self.assertIn('<span class="lograwline">Summary: all good</span>', body)
        # The hidden raw pre carries the verbatim tail, escaped, without the rc marker.
        self.assertIn(
            "{&quot;runId&quot;:&quot;run-42&quot;,&quot;cursor&quot;:&quot;c1&quot;",
            body,
        )
        self.assertNotIn("__FACTORY_RC__", body)
        # `zeroshot logs` follows the live stream — the remote command
        # must be bounded by `timeout` so a live run still yields a tail.
        self.assertRegex(self.ssh_log(), r"timeout -k 2s \d+s .*zeroshot logs run-42")

    def test_log_tail_preserves_unicode_separators(self):
        """A \\u2028 inside a JSON string is valid unescaped NDJSON;
        splitlines() would chop the record there into leak rows."""
        code, body = self.srv.get("/job/1/log?run=run-42")
        self.assertEqual(code, 200)
        self.assertIn("<span>part one\u2028part two</span>", body)
        self.assertNotIn('<span class="lograwline">part two', body)

    def test_job_log_panel_is_structured(self):
        """The job page keeps only plumbing: a neutral insertion panel,
        filter bar, raw toggle, and fetch — shaping lives server-side."""
        code, body = self.srv.get("/job/1")
        self.assertEqual(code, 200)
        self.assertIn("<div id='logpanel'></div>", body)
        self.assertIn("id='logtoggle'", body)
        self.assertIn("id='logfilters'", body)
        for lv in ("error", "warn", "info", "debug", "trace"):
            self.assertIn(f"data-lv='{lv}'", body)
        self.assertIn("fetch(", body)
        self.assertIn("/job/1/log?run=run-42", body)
        self.assertNotIn("function assemble", body)  # the inline renderer is gone
        self.assertNotIn("logRow", body)
        self.assertNotIn("<div id='log' class='log'></div>", body)
        self.assertNotIn("<pre id='lograw' style='display:none'></pre>", body)

    def test_log_request_rejects_run_mismatch(self):
        """The log fetch carries the page's resolved run; if the binding
        changed since the page rendered, show the drift — never another
        run's logs under stale status."""
        code, body = self.srv.get("/job/5/log?run=run-aa")
        self.assertEqual(code, 200)
        self.assertIn("run id changed", body)
        self.assertIn("run-bb", body)
        # and the matching case still works
        code, body = self.srv.get("/job/5/log?run=run-bb")
        self.assertIn("Summary: all good", body)

    def test_logs_producer_failure_surfaces(self):
        """A producer failure inside the bounded pipe is an error, not an
        empty tail — the rc marker survives `tail`."""
        with self.assertRaises(dashboard.FactoryError) as ctx:
            self.srv.dash.log_fragment("run-fail")
        self.assertIn("exited 1", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    def test_logs_forced_cutoff_keeps_tail(self):
        """A producer SIGKILL'd at the -k deadline (rc 137) is a forced
        cutoff, not a failure — the collected tail is returned, labeled."""
        out = self.srv.dash.log_fragment("run-hang")
        self.assertIn("tail kept", out)
        self.assertIn('<span class="lograwline warn">— stream cut off', out)

    def test_run_id_drift_disables_resume(self):
        code, body = self.srv.get("/job/5")
        self.assertEqual(code, 200)
        self.assertIn("run id drift", body)
        self.assertIn("run-bb", body)  # receipt run wins the page
        self.assertIn("run-aa", body)  # coordinator value shown too
        self.assertIn("resume disabled", body)
        # every worker call used the SAME resolved id (the receipt's)
        log = self.ssh_log()
        self.assertIn("zeroshot status run-bb", log)
        self.assertNotIn("zeroshot status run-aa", log)
        code, _ = self.srv.get("/job/5/log")
        self.assertIn("zeroshot logs run-bb", self.ssh_log())
        # and resume is refused server-side, not just hidden in the UI
        code, body = self.srv.post(
            {
                "action": "resume",
                "job_id": "5",
                "checkpoint": "cp-1",
                "nonce": self.srv.dash.nonce,
            }
        )
        self.assertEqual(code, 400)
        self.assertIn("drift", body)

    def test_javascript_url_is_not_linked(self):
        # link(): only http(s) earns an href; anything else is plain text.
        out = dashboard.link("javascript:alert(1)")
        self.assertNotIn("<a", out)
        self.assertIn("javascript:alert(1)", out)  # escaped, visible
        self.assertIn(
            'href="https://github.com/x"', dashboard.link("https://github.com/x")
        )


class DashboardLogTransportFailureTest(DashboardHarness):
    """Dedicated harness: the inserted job must not leak into the shared
    seed state of the read-view tests."""

    def test_transport_failure_renders_inline(self):
        """ssh's own 255 — the worker unreachable — is a transport failure,
        never the logs verb's exit status: probe() classifies it
        TransientError and the log view renders it inline in the same
        `zeroshot logs:` sink instead of crashing the handler (pre-refactor
        a timeout/OSError escaped uncaught here)."""
        db = Database(self.srv.tmp / "coordinator.db")
        try:
            job = insert_job(
                db,
                issue_number=55,
                issue_url="https://github.com/o/r/issues/55",
                attempt=1,
                submission_key="o-r-issue-55-a1-k9",
                state="running",
                job_dir="~/fake/job255",
                run_id="run-down",
            )
        finally:
            db.close()
        code, body = self.srv.get(f"/job/{job.id}/log?run=run-down")
        self.assertEqual(code, 200)
        self.assertIn("zeroshot logs: ssh transport exited 255:", body)
        self.assertIn("Connection refused", body)
        self.assertNotIn("logs rc=255", body)  # the misclassification is gone


if __name__ == "__main__":
    raise SystemExit(
        "Run the full suite with: python3 -m unittest discover -s dashboard -q"
    )
