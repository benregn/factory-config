"""The one explicit schema-shape test: derived DDL pinned against
expectation (PRAGMA table_info), plus the ensure-columns path applied to
a pre-derivation-shaped DB.

Replaces the accidental positional-INSERT tripwire: the row dataclasses are
the schema truth, and any drift — a renamed column, a lost NOT NULL, a dead
column resurrected — fails here, not inside some unrelated test's insert.
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from factory.control.storage import SCHEMA, Database

# name -> (type, notnull, dflt_value, pk). The complete derived shape of a
# fresh DB — tracker/successor_of are dead columns and must stay absent.
EXPECTED_JOBS = {
    "id": ("INTEGER", 0, None, 1),
    "issue_node_id": ("TEXT", 0, None, 0),
    "repo": ("TEXT", 1, None, 0),
    "issue_number": ("INTEGER", 1, None, 0),
    "issue_url": ("TEXT", 1, None, 0),
    "content_digest": ("TEXT", 0, None, 0),
    "attempt": ("INTEGER", 1, None, 0),
    "submission_key": ("TEXT", 1, None, 0),
    "state": ("TEXT", 1, None, 0),
    "run_id": ("TEXT", 0, None, 0),
    "workspace": ("TEXT", 0, None, 0),
    "branch": ("TEXT", 0, None, 0),
    "delivery_head": ("TEXT", 0, None, 0),
    "base_sha": ("TEXT", 0, None, 0),
    "job_dir": ("TEXT", 0, None, 0),
    "pr_url": ("TEXT", 0, None, 0),
    "pr_number": ("INTEGER", 0, None, 0),
    "status_comment_id": ("INTEGER", 0, None, 0),
    "fail_reason": ("TEXT", 0, None, 0),
    "deadline_at": ("TEXT", 0, None, 0),
    "token_pushed_at": ("TEXT", 0, None, 0),
    "stop_requested_at": ("TEXT", 0, None, 0),
    "retry_count": ("INTEGER", 1, "0", 0),
    "feedback_cursor": ("TEXT", 0, None, 0),
    "rework_pending_cursor": ("TEXT", 0, None, 0),
    "rework_count": ("INTEGER", 1, "0", 0),
    "rework_started_at": ("TEXT", 0, None, 0),
    "created_at": ("TEXT", 1, None, 0),
    "updated_at": ("TEXT", 1, None, 0),
    "plan_cursor": ("INTEGER", 0, None, 0),
    "turn_key": ("TEXT", 0, None, 0),
    "turn_pending_cursor": ("INTEGER", 0, None, 0),
    "turn_input": ("TEXT", 0, None, 0),
    "turn_seq": ("INTEGER", 1, "0", 0),
    "turn_failures": ("INTEGER", 1, "0", 0),
    "turn_dispatched_at": ("TEXT", 0, None, 0),
    "stage_conflict": ("TEXT", 0, None, 0),
    "stage_conflict_at": ("TEXT", 0, None, 0),
    "stage_conflict_posted": ("INTEGER", 1, "0", 0),
    "turn_stages_done": ("TEXT", 1, "''", 0),
    "turn_stopping": ("INTEGER", 1, "0", 0),
}

EXPECTED_OUTBOX = {
    "id": ("INTEGER", 0, None, 1),
    "job_id": ("INTEGER", 1, None, 0),
    "comment_body": ("TEXT", 1, None, 0),
    "posted_at": ("TEXT", 0, None, 0),
    "attempts": ("INTEGER", 1, "0", 0),
    "kind": ("TEXT", 1, "'status'", 0),
    "turn_key": ("TEXT", 0, None, 0),
}

EXPECTED_EVENTS = {
    "id": ("INTEGER", 0, None, 1),
    "at": ("TEXT", 1, None, 0),
    "line": ("TEXT", 1, None, 0),
}

# The pre-derivation schema: the original CREATE (dead columns, missing the
# turn/stage columns) — what a production DB written before this refactor
# actually looks like.
LEGACY_SCHEMA = """\
CREATE TABLE jobs (
  id INTEGER PRIMARY KEY,
  tracker TEXT NOT NULL DEFAULT 'github',
  issue_node_id TEXT,
  repo TEXT NOT NULL,
  issue_number INTEGER NOT NULL,
  issue_url TEXT NOT NULL,
  content_digest TEXT,
  attempt INTEGER NOT NULL,
  submission_key TEXT NOT NULL,
  state TEXT NOT NULL,
  run_id TEXT,
  workspace TEXT,
  branch TEXT,
  delivery_head TEXT,
  base_sha TEXT,
  job_dir TEXT,
  pr_url TEXT,
  pr_number INTEGER,
  status_comment_id INTEGER,
  fail_reason TEXT,
  deadline_at TEXT,
  token_pushed_at TEXT,
  stop_requested_at TEXT,
  retry_count INTEGER NOT NULL DEFAULT 0,
  feedback_cursor TEXT,
  rework_pending_cursor TEXT,
  rework_count INTEGER NOT NULL DEFAULT 0,
  rework_started_at TEXT,
  successor_of INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (repo, issue_number, attempt)
);
CREATE TABLE outbox (
  id INTEGER PRIMARY KEY,
  job_id INTEGER NOT NULL REFERENCES jobs(id),
  comment_body TEXT NOT NULL,
  posted_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE events (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  line TEXT NOT NULL
);
"""


def _shape(conn, table):
    return {
        r["name"]: (r["type"], r["notnull"], r["dflt_value"], r["pk"])
        for r in conn.execute(f"PRAGMA table_info({table})")
    }


class SchemaShapeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_schema_matches_expectation(self):
        self.assertEqual(_shape(self.db._conn, "jobs"), EXPECTED_JOBS)
        self.assertEqual(_shape(self.db._conn, "outbox"), EXPECTED_OUTBOX)
        self.assertEqual(_shape(self.db._conn, "events"), EXPECTED_EVENTS)

    def test_dead_columns_stay_dead(self):
        for dead in ("tracker", "successor_of"):
            self.assertNotIn(dead, _shape(self.db._conn, "jobs"))
        self.assertNotIn("tracker", SCHEMA)
        self.assertNotIn("successor_of", SCHEMA)

    def test_legacy_db_gains_every_derived_column(self):
        """An existing (pre-derivation) DB keeps its dead columns inertly
        and gains every derived column at the same spec — no migration,
        no drift."""
        path = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(path)
        conn.executescript(LEGACY_SCHEMA)
        conn.commit()
        conn.close()

        db = Database(path)
        shape = _shape(db._conn, "jobs")
        for name, spec in EXPECTED_JOBS.items():
            self.assertEqual(shape[name], spec, f"jobs.{name} drifted on a legacy DB")
        # Dead columns were never dropped — they ride along inertly.
        self.assertIn("tracker", shape)
        self.assertIn("successor_of", shape)
        for tbl, expected in (("outbox", EXPECTED_OUTBOX), ("events", EXPECTED_EVENTS)):
            shape = _shape(db._conn, tbl)
            for name, spec in expected.items():
                self.assertEqual(shape[name], spec, f"{tbl}.{name} drifted")


if __name__ == "__main__":
    unittest.main()
