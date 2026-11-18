#!/usr/bin/env python3
"""Stub-worker tests for dashboard.py — no real ssh/coordinator/GitHub.

A stub `ssh` binary pattern-matches the single remote command string the
Runner builds and serves canned factory.job/v1 + zeroshot payloads; every
invocation is logged to $SSH_LOG for assertions. Control-side verbs are
stubbed by pointing dashboard.COORDINATOR_PY at a logging python script.
The coordinator.db fixture uses the real SCHEMA so column drift fails here.
"""
import importlib.util
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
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
  *"factory observe"*)
    cat <<'JSON'
{"contract":"factory.job/v1","jobId":"o-r-issue-7-a1","submissionKey":"k1",
 "jobDir":"~/fake/job","workspace":"~/factory-work/r-issue-7-a1",
 "repository":"o/r","attempt":1,"featureBranch":"factory/issue-7-a1",
 "baseSha":"deadbeef","phase":"active","runId":"run-42",
 "deliveryHead":"factory/issue-7-a1",
 "deadline":"2999-01-01T00:00:00Z","note":"run reconciled",
 "terminal":null,
 "pr":{"url":"https://github.com/o/r/pull/12","number":12,"state":"OPEN",
       "headRefName":"factory/issue-7-a1","verified":true,"source":"done"},
 "error":null,"uncertainty":[],"observedAt":"2999-01-01T00:00:00Z"}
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
  *"factory rework"*) echo "rework dispatched" ;;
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

    def test_job_detail_contract_and_run(self):
        code, body = self.srv.get("/job/1")
        self.assertEqual(code, 200)
        self.assertIn("factory/issue-7-a1", body)   # contract deliveryHead
        self.assertIn("run-42", body)
        self.assertIn("running", body)              # zeroshot status phase
        self.assertIn("pull/12", body)              # contract pr
        self.assertIn("cp-1", body)                 # checkpoint select
        self.assertIn("cp-2", body)
        self.assertIn("Resume from checkpoint", body)

    def test_job_log_tail(self):
        code, body = self.srv.get("/job/1/log")
        self.assertEqual(code, 200)
        self.assertIn("Summary: all good", body)

    # ------------------------------------------------------------ actions --
    def test_post_requires_nonce(self):
        code, _ = self.srv.post({"action": "tick"})
        self.assertEqual(code, 403)

    def test_stop_flow_confirm_then_run(self):
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce})
        self.assertEqual(code, 200)                  # confirm page
        self.assertIn("factory stop", body)
        self.assertIn("~/fake/job", body)

        code, body = self.srv.post(
            {"action": "stop", "job_id": "1", "nonce": nonce,
             "confirmed": "1"})
        # 303 -> action status page
        self.assertEqual(code, 200)
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        # Runner._rp renders ~/x as "$HOME"/x on the remote command line.
        self.assertIn("factory stop $HOME/fake/job",
                      self.ssh_log().replace("'", "").replace('"', ''))

    def test_resume_passes_checkpoint_and_flags_rebind(self):
        nonce = self.srv.dash.nonce
        self.srv.post({"action": "resume", "job_id": "1", "nonce": nonce,
                       "checkpoint": "cp-2", "confirmed": "1"})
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
        nonce = self.srv.dash.nonce
        code, body = self.srv.post(
            {"action": "resume", "job_id": "1", "nonce": nonce,
             "checkpoint": ""})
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
        nonce = self.srv.dash.nonce
        self.srv.post(
            {"action": "enqueue", "nonce": nonce, "confirmed": "1",
             "issue_url": "https://github.com/o/r/issues/11"})
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        self.assertIn("enqueue https://github.com/o/r/issues/11",
                      self.srv.coord_log.read_text())

    def test_tick_runs_coordinator_verb(self):
        nonce = self.srv.dash.nonce
        self.srv.post({"action": "tick", "nonce": nonce, "confirmed": "1"})
        a = self.srv.dash.actions.history[0]
        self.srv.wait_action(a.seq)
        self.assertEqual(a.status, "done")
        self.assertIn("tick", self.srv.coord_log.read_text())

    def test_unknown_action_rejected(self):
        code, _ = self.srv.post({"action": "rm -rf /",
                                 "nonce": self.srv.dash.nonce})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
