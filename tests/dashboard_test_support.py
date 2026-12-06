#!/usr/bin/env python3
"""Stub-worker tests for dashboard.py — no real ssh/coordinator/GitHub.

A stub `ssh` binary pattern-matches the single remote command string the
Runner builds and serves canned receipt/meta + zeroshot payloads; every
invocation is logged to $SSH_LOG for assertions. Control-side verbs are
stubbed by pointing FACTORY_DASHBOARD_COORDINATOR at a logging python script.
The coordinator.db fixture uses the real SCHEMA so column drift fails here.
"""

import contextlib
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import factory.dashboard.dashboard as dashboard
from factory.control.config import Config
from factory.control.storage import SCHEMA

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
  *"zeroshot status run-99"*)
    cat <<'JSON'
{"runId":"run-99","title":"Implement o/r issue 8",
 "source":{"repository":"o/r","branch":"main",
   "revision":"0123456789abcdef0123456789abcdef01234567"},
 "status":{"phase":"finished","terminalResult":{"status":"failed",
   "reason":"review_failed","context":{"incomplete":false,
   "verifiers":[
    {"message":"{\"diagnostic\":{\"message\":\"The Connect response exposes OAuth attempt data and the signed browser session in telemetry. Keep the browser redirect and cookie intact, but omit the OAuth redirect URL, response body, and session headers from telemetry at the Phoenix and Bandit boundaries.\"},\"signals\":{\"verdict\":\"rejected\"}}",
     "execution":{"execution":"ex-1","node":"code"},"cursor":"v2:223"},
    {"message":"{\"diagnostic\":{\"message\":\"Verified against the base. The controlled loopback journey exercised the settings form, session cookie, callback, and clean connected view. All focused tests passed.\"},\"signals\":{\"verdict\":\"accepted\"}}",
     "execution":{"execution":"ex-2","node":"acceptance"},"cursor":"v2:271"},
    {"message":"plain text verdict, not json",
     "execution":{"node":"security"},"cursor":"v2:9"}],
   "recorded":[
    {"message":"Node code failed: crash after 519.2s: node execution failed: node `code` harness `pi`: Pi provider failure: This content was flagged for possible cybersecurity risk.",
     "execution":{"node":"code"},"cursor":"v2:252"},
    {"message":"Node code failed: crash after 326.8s: node `code` harness `pi`: Pi provider failure: zeroshot-gateway API error (429): {\"type\":\"usage_limit_reached\"}",
     "execution":{"node":"code"},"cursor":"v2:283"}]}}},
 "metadata":{"tokenUsage":{"inputTokens":1540587,"outputTokens":160392,
   "cacheReadInputTokens":32563712,"complete":true}},
 "workspaceRecovery":{"recoverable":true}}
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
        (
            1,
            "o/r",
            7,
            "https://github.com/o/r/issues/7",
            1,
            "o-r-issue-7-a1-k1",
            "running",
            "run-42",
            "~/fake/job",
            None,
            None,
            "2999-01-01T00:00:00Z",
            "2999-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
            "2026-01-01T01:00:00Z",
        ),
        (
            2,
            "o/r",
            8,
            "https://github.com/o/r/issues/8",
            1,
            "o-r-issue-8-a1-k2",
            "awaiting-review",
            "run-99",
            "~/fake/job2",
            "https://github.com/o/r/pull/13",
            13,
            None,
            None,
            "2026-01-01T00:00:00Z",
            "2026-01-01T01:00:00Z",
        ),
        (
            3,
            "o/r",
            9,
            "https://github.com/o/r/issues/9",
            2,
            "o-r-issue-9-a2-k3",
            "needs-decision",
            None,
            None,
            None,
            None,
            None,
            None,
            "2026-01-01T00:00:00Z",
            "2026-01-01T01:00:00Z",
        ),
        (
            4,
            "o/r",
            10,
            "https://github.com/o/r/issues/10",
            1,
            "o-r-issue-10-a1-k4",
            "merged",
            "run-77",
            "~/fake/job4",
            "https://github.com/o/r/pull/14",
            14,
            None,
            None,
            "2026-01-01T00:00:00Z",
            "2026-01-01T01:00:00Z",
        ),
        # job 5: db run-aa, stub receipt reports run-bb -> run id drift
        (
            5,
            "o/r",
            11,
            "https://github.com/o/r/issues/11",
            1,
            "o-r-issue-11-a1-k5",
            "running",
            "run-aa",
            "~/fake/job5",
            None,
            None,
            None,
            None,
            "2026-01-01T00:00:00Z",
            "2026-01-01T01:00:00Z",
        ),
        # job 6: a job dir but no run bound anywhere (submitting receipt)
        (
            6,
            "o/r",
            12,
            "https://github.com/o/r/issues/12",
            1,
            "o-r-issue-12-a1-k6",
            "preparing",
            None,
            "~/fake/job6",
            None,
            None,
            None,
            None,
            "2026-01-01T00:00:00Z",
            "2026-01-01T01:00:00Z",
        ),
    ]
    conn.executemany(
        """INSERT INTO jobs (id, repo, issue_number, issue_url, attempt,
           submission_key, state, run_id, job_dir, pr_url, pr_number,
           deadline_at, token_pushed_at, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    conn.execute("UPDATE jobs SET fail_reason='rework bound reached' WHERE id=3")
    conn.executemany(
        "INSERT INTO events (at, line) VALUES (?,?)",
        [
            ("2026-01-01T00:59:50Z", "intake: 2 labeled — 1 queued, 1 tracked"),
            (
                "2026-01-01T00:59:51Z",
                "claim: admitted 1 of 2 queued — 1/1 slots in use"
                "; waiting: o-r-issue-9-a2-k3",
            ),
            ("2026-01-01T00:59:52Z", "intake: no labeled issues"),
            ("2026-01-01T00:59:53Z", "intake: no labeled issues"),
        ],
    )
    conn.commit()
    conn.close()


def set_job_fields(path: Path, job_id: int, **fields) -> None:
    """Fixture surgery on the seeded DB (decision 10): drift a row's
    columns where no verb produces the precondition. The caller owns
    restoring what it changed (usually a second call in `finally`)."""
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", [*fields.values(), job_id])
        conn.commit()
    finally:
        conn.close()


@contextlib.contextmanager
def events_replaced(path: Path, rows: list[tuple[str, str]]):
    """Swap the seeded events table for `rows` ((at, line) pairs) for the
    duration of the block; the seeded contents are restored on exit —
    the restore is the point: a failed assertion must not leak synthetic
    history into later tests."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        saved = conn.execute("SELECT at, line FROM events").fetchall()
        conn.execute("DELETE FROM events")
        conn.executemany("INSERT INTO events (at, line) VALUES (?,?)", rows)
        conn.commit()
        try:
            yield
        finally:
            conn.execute("DELETE FROM events")
            conn.executemany(
                "INSERT INTO events (at, line) VALUES (?,?)",
                [(r["at"], r["line"]) for r in saved],
            )
            conn.commit()
    finally:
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
            "FACTORY_DASHBOARD_COORDINATOR": str(stub_coord),
        }
        self._saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.dash = dashboard.Dash(Config.from_env())
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        self.srv.dash = self.dash  # ty: ignore[missing-attribute]
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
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

    def wait_action(self, seq: int, timeout: float = 10) -> dashboard.Action | None:
        a = self.dash.actions.get(seq)
        deadline = time.time() + timeout
        while a and a.status in ("queued", "running") and time.time() < deadline:
            time.sleep(0.05)
        return a

    def close(self) -> None:
        self.srv.shutdown()
        if self.dash.db is not None:
            self.dash.db.close()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class DashboardHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = Path(tempfile.mkdtemp(prefix="dash-test-"))
        cls.srv = Server(cls._tmp)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def ssh_log(self) -> str:
        return self.srv.ssh_log.read_text() if self.srv.ssh_log.exists() else ""

    def confirm(self, action: str, **fields) -> tuple[int, str]:
        """The real two-step: POST for the preview, pull the server-issued
        confirm_id out of the page, POST it back confirmed."""
        nonce = self.srv.dash.nonce
        code, body = self.srv.post({"action": action, "nonce": nonce, **fields})
        m = re.search(r'name="confirm_id" value="([^"]+)"', body)
        if not m:
            return code, body  # preview was rejected
        return self.srv.post(
            {"nonce": nonce, "confirmed": "1", "confirm_id": m.group(1)}
        )

    def confirm_token(self, body: str) -> str:
        m = re.search(r'name="confirm_id" value="([^"]+)"', body)
        assert m is not None
        return m.group(1)

    # ------------------------------------------------------------- reads --
