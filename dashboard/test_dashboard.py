#!/usr/bin/env python3
"""Stub-worker tests for dashboard.py — no real ssh/coordinator/GitHub.

A stub `ssh` binary pattern-matches the single remote command string the
Runner builds and serves canned receipt/meta + zeroshot payloads; every
invocation is logged to $SSH_LOG for assertions. Control-side verbs are
stubbed by pointing dashboard.COORDINATOR_PY at a logging python script.
The coordinator.db fixture uses the real SCHEMA so column drift fails here.
"""
import importlib.util
import os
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
    rid=run-42
    case "$remote" in
      *fake/job5/*) rid=run-bb ;;   # receipt disagrees with db run-aa -> drift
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
  *"zeroshot logs"*) printf 'line one\nline two\nSummary: all good\n' ;;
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

    def confirm(self, action: str, **fields) -> dict:
        """A confirmed POST carrying the bound targets + a fresh issued —
        what a real confirm page's hidden fields would send back."""
        return {"action": action, "nonce": self.srv.dash.nonce,
                "confirmed": "1", "issued": dashboard.utcnow(), **fields}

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
        for path in ("/", "/job/1", "/job/1/log", "/job/2", "/job/5",
                     "/job/5/log", "/actions", "/enqueue"):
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
        code, body = self.srv.get("/job/1/log")
        self.assertEqual(code, 200)
        self.assertIn("Summary: all good", body)
        # `zeroshot logs` follows the live stream — the remote command
        # must be bounded by `timeout` so a live run still yields a tail.
        self.assertRegex(self.ssh_log(),
                         r"timeout -k 2s \d+s .*zeroshot logs run-42")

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

    def test_stop_flow_confirm_then_run(self):
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce})
        self.assertEqual(code, 200)                  # confirm page
        self.assertIn("factory stop", body)
        self.assertIn("~/fake/job", body)
        self.assertIn('name="job_dir"', body)        # bound target re-hidden
        self.assertIn('name="issued"', body)

        code, _ = self.srv.post(self.confirm(
            "stop", job_id="1", job_dir="~/fake/job"))
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        # Runner._rp renders ~/x as "$HOME"/x on the remote command line.
        self.assertIn("factory stop $HOME/fake/job",
                      self.ssh_log().replace("'", "").replace('"', ''))

    def test_stale_confirm_rejected(self):
        """The confirmed command must match what the preview showed."""
        code, body = self.srv.post(self.confirm(
            "stop", job_id="1", job_dir="~/SOMEWHERE/ELSE"))
        self.assertEqual(code, 400)
        self.assertIn("stale", body)

    def test_expired_confirm_rejected(self):
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "confirmed": "1",
             "nonce": self.srv.dash.nonce, "job_dir": "~/fake/job",
             "issued": "2020-01-01T00:00:00Z"})
        self.assertEqual(code, 400)
        self.assertIn("expired", body)

    def test_observe_is_explicit_action(self):
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "observe", "job_id": "1", "nonce": nonce})
        self.assertEqual(code, 200)
        self.assertIn("reconciles", body)            # confirm is honest
        self.srv.post(self.confirm(
            "observe", job_id="1", job_dir="~/fake/job"))
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        self.assertIn("factory observe $HOME/fake/job",
                      self.ssh_log().replace('"', ''))

    def test_resume_passes_checkpoint_and_flags_rebind(self):
        self.srv.post(self.confirm(
            "resume", job_id="1", job_dir="~/fake/job",
            run_id="run-42", checkpoint="cp-2"))
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        log = self.ssh_log()
        self.assertIn("zeroshot resume run-42", log)
        self.assertIn("--from-checkpoint cp-2", log)
        self.assertIn("--discard-workspace-changes", log)
        code, body = self.srv.get(f"/action/{a.seq}")
        self.assertIn("run-43", body)        # successor id surfaced
        self.assertIn("rebind", body)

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
        self.srv.post(self.confirm(
            "enqueue",
            issue_url="https://github.com/o/r/issues/11"))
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
            code, _ = self.srv.post(self.confirm(
                verb, job_id="1", job_dir="~/fake/job"))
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
