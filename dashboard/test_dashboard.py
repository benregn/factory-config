#!/usr/bin/env python3
"""Stub-worker tests for dashboard.py — no real ssh/coordinator/GitHub.

A stub `ssh` binary pattern-matches the single remote command string the
Runner builds and serves canned receipt/meta + zeroshot payloads; every
invocation is logged to $SSH_LOG for assertions. Control-side verbs are
stubbed by pointing dashboard.COORDINATOR_PY at a logging python script.
The coordinator.db fixture uses the real SCHEMA so column drift fails here.
"""
import importlib.util
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

# Load dashboard.py by path: `dashboard` is also the package this test lives
# in, so a plain `import dashboard` binds the package, not the module.
_spec = importlib.util.spec_from_file_location(
    "dashboard_app", Path(__file__).parent / "dashboard.py")
dashboard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dashboard)

sys.path.insert(0, str(Path(__file__).parent.parent / "coordinator"))
from coordinator import SCHEMA, Config  # noqa: E402

STUB_SSH = r"""#!/usr/bin/env bash
set -uo pipefail
remote="${!#}"
echo "$remote" >> "$SSH_LOG"
case "$remote" in
  true) exit 0 ;;
  *==META==*)
    case "$remote" in
      *fake/job6/*)
        # submitting receipt — a job dir with no runId bound anywhere
        printf '{"state":"submitting","submissionKey":"k6"}\n'
        printf '==META==\n'
        echo '{"featureBranch":"factory/issue-12-a1"}'
        ;;
      *)
        rid=run-42
        case "$remote" in
          *fake/job5/*) rid=run-bb ;;   # receipt vs db run-aa -> drift
          *fake/job2/*) rid=run-99 ;;
        esac
        printf '{"state":"active","runId":"%s","submissionKey":"k",
          "note":"receipt ok","updatedAt":"2999-01-01T00:00:00Z"}\n' "$rid"
        printf '==META==\n'
        echo '{"featureBranch":"factory/issue-7-a1",
          "workspace":"~/factory-work/r-issue-7-a1",
          "deliveryHead":"factory/issue-7-a1","baseSha":"deadbeef",
          "createdAt":"2999-01-01T00:00:00Z"}'
        ;;
    esac
    ;;
  *"factory observe"*)
    cat <<'JSON'
{"contract":"factory.job/v1","jobId":"o-r-issue-7-a1","phase":"active",
 "runId":"run-42","terminal":null,"error":null,"uncertainty":[]}
JSON
    ;;
  *"zeroshot status"*)
    cat <<'JSON'
{"status":{"phase":"running","terminalResult":null},
 "workspaceRecovery":{"resumedFrom":null,"successorRunId":null}}
JSON
    ;;
  *"zeroshot list"*) echo '{"runs":[{"runId":"run-42"},{"runId":"run-orphan"}]}' ;;
  *"zeroshot checkpoints"*)
    echo '{"checkpoints":[{"id":"cp-1"},{"id":"cp-2"}]}' ;;
  *run-fail*) printf 'boom: no such run\n__FACTORY_RC__1\n' ;;
  *run-hang*) printf 'tail kept\n__FACTORY_RC__137\n' ;;
  *"zeroshot logs"*)
    cat <<'LOGS'
{"runId":"run-42","cursor":"c1","timestamp":1736976000000,"record":{"level":"info","target":"worker-dispatch","message":"line one"}}
{"runId":"run-42","cursor":"c2","timestamp":1736976001000,"record":{"level":"warn","target":"worker-dispatch","message":"retrying after backoff"}}
{"runId":"run-42","cursor":"c3","timestamp":1736976002000,"execution":"exec-9","record":{"level":"error","target":"run-supervisor","message":"verdict {\"ok\":false,\"why\":\"tests failed\"} delivered"}}
{"runId":"run-42","cursor":"c4","timestamp":1736976003000,"record":{"level":"debug","target":"exec","message":"{\"whole\":\"json\"}"}}
{"runId":"run-42","cursor":"c5","timestamp":1736976004000,"record":{"level":"trace","target":"exec","message":"\"{\\\"quoted\\\":\\\"payload\\\"}\""}}
{"runId":"run-42","cursor":"c6","timestamp":1736976005000,"record":{"level":"error","target":"exec","message":"<redacted: message exceeded bounds>"}}
{"runId":"run-42","cursor":"c7","timestamp":1736976006000,"record":{"level":"info","target":"exec","message":"part one part two"}}
plain stderr noise
Summary: all good
__FACTORY_RC__0
LOGS
    ;;
  *"zeroshot resume"*) echo '{"runId":"run-43"}' ;;
  *"factory stop"*) echo "stop requested" ;;
  *"factory done"*) echo "swept" ;;
  *) echo "stub: unmatched remote" >&2; exit 1 ;;
esac
"""

STUB_COORD = """\
import os, sys
with open(os.environ["COORD_LOG"], "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
print("coordinator stub: " + " ".join(sys.argv[1:]))
"""


def seed_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    rows = [
        (1, "o/r", 7, "https://github.com/o/r/issues/7", 1,
         "o-r-issue-7-a1-k1", "running", "run-42",
         "~/fake/job", None, None,
         "2999-01-01T00:00:00Z", "2999-01-01T00:00:00Z",
         "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
        (2, "o/r", 8, "https://github.com/o/r/issues/8", 1,
         "o-r-issue-8-a1-k2", "awaiting-review", "run-99",
         "~/fake/job2", "https://github.com/o/r/pull/13", 13,
         None, None, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
        (3, "o/r", 9, "https://github.com/o/r/issues/9", 2,
         "o-r-issue-9-a2-k3", "needs-decision", None, None, None, None,
         None, None, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
        (4, "o/r", 10, "https://github.com/o/r/issues/10", 1,
         "o-r-issue-10-a1-k4", "merged", "run-77",
         "~/fake/job4", "https://github.com/o/r/pull/14", 14,
         None, None, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
        # job 5: db run-aa, stub receipt reports run-bb -> run id drift
        (5, "o/r", 11, "https://github.com/o/r/issues/11", 1,
         "o-r-issue-11-a1-k5", "running", "run-aa",
         "~/fake/job5", None, None,
         None, None, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
        # job 6: a job dir but no run bound anywhere (submitting receipt)
        (6, "o/r", 12, "https://github.com/o/r/issues/12", 1,
         "o-r-issue-12-a1-k6", "preparing", None,
         "~/fake/job6", None, None,
         None, None, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
    ]
    conn.executemany(
        """INSERT INTO jobs (id, repo, issue_number, issue_url, attempt,
           submission_key, state, run_id, job_dir, pr_url, pr_number,
           deadline_at, token_pushed_at, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows)
    conn.execute(
        "UPDATE jobs SET fail_reason='rework bound reached' WHERE id=3")
    conn.commit()
    conn.close()


class Server:
    """Real ThreadingHTTPServer on an ephemeral port, Dash + stub runner."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        ssh = tmp / "ssh"
        ssh.write_text(STUB_SSH)
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
        self.ssh_log = tmp / "ssh.log"
        self.coord_log = tmp / "coord.log"
        stub_coord = tmp / "coordinator.py"
        stub_coord.write_text(STUB_COORD)
        self._old_coord_py = dashboard.COORDINATOR_PY
        dashboard.COORDINATOR_PY = stub_coord
        seed_db(tmp / "coordinator.db")
        (tmp / "empty-env").write_text("")

        env = {
            "FACTORY_CONTROL_ENV": str(tmp / "empty-env"),
            "FACTORY_CONTROL_DB": str(tmp / "coordinator.db"),
            "FACTORY_CONTROL_WORKER": "stub-worker",
            "FACTORY_CONTROL_DRIVER": "~/factory-work/_driver",
            "FACTORY_CONTROL_SSH_BIN": str(ssh),
            "FACTORY_ALLOWED_REPO": "o/r",
            "SSH_LOG": str(self.ssh_log),
            "COORD_LOG": str(self.coord_log),
        }
        self._saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.dash = dashboard.Dash(Config.from_env())
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        self.srv.dash = self.dash
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever,
                                       daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(self.url(path)) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def post(self, fields: dict) -> tuple[int, str]:
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(self.url("/action"), data=data)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def wait_action(self, seq: int, timeout: float = 10) -> dashboard.Action:
        a = self.dash.actions.get(seq)
        deadline = time.time() + timeout
        while a and a.status in ("queued", "running") \
                and time.time() < deadline:
            time.sleep(0.05)
        return a

    def close(self) -> None:
        dashboard.COORDINATOR_PY = self._old_coord_py
        self.srv.shutdown()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class DashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = Path(tempfile.mkdtemp(prefix="dash-test-"))
        cls.srv = Server(cls._tmp)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def ssh_log(self) -> str:
        return self.srv.ssh_log.read_text() \
            if self.srv.ssh_log.exists() else ""

    def confirm(self, action: str, **fields) -> tuple[int, str]:
        """The real two-step: POST for the preview, pull the server-issued
        confirm_id out of the page, POST it back confirmed."""
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": action, "nonce": nonce, **fields})
        m = re.search(r'name="confirm_id" value="([^"]+)"', body)
        if not m:
            return code, body            # preview was rejected
        return self.srv.post({"nonce": nonce, "confirmed": "1",
                              "confirm_id": m.group(1)})

    def confirm_token(self, body: str) -> str:
        return re.search(r'name="confirm_id" value="([^"]+)"',
                         body).group(1)

    # ------------------------------------------------------------- reads --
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

    def test_job_detail_snapshot_and_run(self):
        code, body = self.srv.get("/job/1")
        self.assertEqual(code, 200)
        self.assertIn("worker snapshot", body)
        self.assertIn("receipt.runId", body)
        self.assertIn("factory/issue-7-a1", body)   # meta featureBranch
        self.assertIn("run-42", body)
        self.assertIn("running", body)              # zeroshot status phase
        self.assertIn("cp-1", body)                 # checkpoint select
        self.assertIn("cp-2", body)
        self.assertIn("Resume from checkpoint", body)
        code, body = self.srv.get("/job/2")
        self.assertIn("pull/13", body)              # pr link from db row

    def test_gets_are_read_only(self):
        """A page view must never mutate — the regression guard for
        `factory observe` (a reconcile that can replay submissions)
        having been removed from GET paths."""
        before = self.ssh_log()
        for path in ("/", "/job/1", "/job/1/log?run=run-42", "/job/2",
                     "/job/5", "/job/5/log?run=run-bb",
                     "/job/5/log?run=run-aa", "/actions", "/enqueue"):
            code, _ = self.srv.get(path)
            self.assertEqual(code, 200, path)
        new = self.ssh_log()[len(before):]
        self.assertNotRegex(
            new, r"factory (observe|stop|done|run|rework|stage|doctor)")
        self.assertNotIn("resume", new)

    def test_refresh_busts_snapshot_cache(self):
        self.srv.get("/job/1")                     # warm the cache
        before = self.ssh_log()
        self.srv.get("/job/1")                     # cached — no new read
        self.assertNotIn("receipt.json", self.ssh_log()[len(before):])
        self.srv.get("/job/1?refresh=1")           # forced re-read
        self.assertIn("receipt.json", self.ssh_log()[len(before):])

    def test_job_log_tail(self):
        code, body = self.srv.get("/job/1/log?run=run-42")
        self.assertEqual(code, 200)
        self.assertIn("Summary: all good", body)
        # `zeroshot logs` follows the live stream — the remote command
        # must be bounded by `timeout` so a live run still yields a tail.
        self.assertRegex(self.ssh_log(),
                         r"timeout -k 2s \d+s .*zeroshot logs run-42")

    def test_log_tail_preserves_unicode_separators(self):
        """A \\u2028 inside a JSON string is valid unescaped NDJSON;
        splitlines() would chop the record there into leak rows."""
        code, body = self.srv.get("/job/1/log?run=run-42")
        self.assertEqual(code, 200)
        self.assertIn("part one part two", body)
        # every served line is one complete JSON record or noise text
        for line in body.split("\n"):
            if line.startswith("{"):
                json.loads(line)

    def test_job_log_panel_is_structured(self):
        """The job page renders logs as components: a filter bar, a raw
        toggle, and the NDJSON renderer — not a plain <pre> dump."""
        code, body = self.srv.get("/job/1")
        self.assertEqual(code, 200)
        self.assertIn("id='log'", body)
        self.assertIn("id='lograw'", body)
        self.assertIn("id='logtoggle'", body)
        self.assertIn("id='logfilters'", body)
        for lv in ("error", "warn", "info", "debug", "trace"):
            self.assertIn(f"data-lv='{lv}'", body)
        self.assertIn("logRow", body)            # inline NDJSON renderer
        self.assertIn("/job/1/log?run=run-42", body)
        self.assertNotIn(".textContent=t", body)  # old <pre> fill is gone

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
            self.srv.dash.logs_tail("run-fail")
        self.assertIn("exited 1", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    def test_logs_forced_cutoff_keeps_tail(self):
        """A producer SIGKILL'd at the -k deadline (rc 137) is a forced
        cutoff, not a failure — the collected tail is returned, labeled."""
        out = self.srv.dash.logs_tail("run-hang")
        self.assertIn("tail kept", out)
        self.assertIn("cut off", out)

    def test_run_id_drift_disables_resume(self):
        code, body = self.srv.get("/job/5")
        self.assertEqual(code, 200)
        self.assertIn("run id drift", body)
        self.assertIn("run-bb", body)          # receipt run wins the page
        self.assertIn("run-aa", body)          # coordinator value shown too
        self.assertIn("resume disabled", body)
        # every worker call used the SAME resolved id (the receipt's)
        log = self.ssh_log()
        self.assertIn("zeroshot status run-bb", log)
        self.assertNotIn("zeroshot status run-aa", log)
        code, _ = self.srv.get("/job/5/log")
        self.assertIn("zeroshot logs run-bb", self.ssh_log())
        # and resume is refused server-side, not just hidden in the UI
        code, body = self.srv.post(
            {"action": "resume", "job_id": "5", "checkpoint": "cp-1",
             "nonce": self.srv.dash.nonce})
        self.assertEqual(code, 400)
        self.assertIn("drift", body)

    def test_javascript_url_is_not_linked(self):
        # link(): only http(s) earns an href; anything else is plain text.
        out = dashboard.link("javascript:alert(1)")
        self.assertNotIn("<a", out)
        self.assertIn("javascript:alert(1)", out)      # escaped, visible
        self.assertIn('href="https://github.com/x"',
                      dashboard.link("https://github.com/x"))

    # ------------------------------------------------------------ actions --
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
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce})
        token = self.confirm_token(body)
        ts, fields = self.srv.dash._confirms[token]
        self.srv.dash._confirms[token] = (ts - 9999, fields)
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


if __name__ == "__main__":
    unittest.main()
