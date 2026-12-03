"""SQLite persistence for coordinator jobs."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

EVENT_KEEP = 2000  # events rows retained; also the dashboard's read bound,
                   # so its collapse sees the whole retained history

if __package__:
    from .factory_models import Job, State, iso, utcnow
else:
    from factory_models import Job, State, iso, utcnow

SCHEMA = """\
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS jobs (
  id                INTEGER PRIMARY KEY,
  tracker           TEXT NOT NULL DEFAULT 'github',
  issue_node_id     TEXT,
  repo              TEXT NOT NULL,           -- owner/repo
  issue_number      INTEGER NOT NULL,
  issue_url         TEXT NOT NULL,
  content_digest    TEXT,                    -- sha256(title+body) at freeze
  attempt           INTEGER NOT NULL,
  submission_key    TEXT NOT NULL,
  state             TEXT NOT NULL,
  run_id            TEXT,
  workspace         TEXT,
  branch            TEXT,
  delivery_head     TEXT,                    -- meta.deliveryHead at submit;
                                             -- v2-sha fallback when absent
  base_sha          TEXT,
  job_dir           TEXT,
  pr_url            TEXT,
  pr_number         INTEGER,
  status_comment_id INTEGER,
  fail_reason       TEXT,
  deadline_at       TEXT,
  token_pushed_at   TEXT,                    -- last worker secrets-file push
  stop_requested_at TEXT,                    -- last `factory stop` issue (STOPPING)
  retry_count       INTEGER NOT NULL DEFAULT 0,
  feedback_cursor   TEXT,                    -- JSON {reviews,pull,issue}: id
                                             -- watermark of feedback already
                                             -- acted on (committed at bind)
  rework_pending_cursor TEXT,                -- cursor of the in-flight rework
                                             -- batch (committed when its run
                                             -- binds, else re-detected)
  rework_count      INTEGER NOT NULL DEFAULT 0,
  rework_started_at TEXT,                    -- last `factory rework` dispatch
  successor_of      INTEGER,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  UNIQUE (repo, issue_number, attempt)
);
CREATE TABLE IF NOT EXISTS outbox (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER NOT NULL REFERENCES jobs(id),
  comment_body TEXT NOT NULL,
  posted_at    TEXT,
  attempts     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
  id           INTEGER PRIMARY KEY,
  at           TEXT NOT NULL,
  line         TEXT NOT NULL               -- mirror of the journal line;
                                           -- the dashboard reads this ro
);
"""


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        for col, typ in (("token_pushed_at", "TEXT"),
                         ("stop_requested_at", "TEXT"),
                         ("delivery_head", "TEXT"),
                         ("feedback_cursor", "TEXT"),
                         ("rework_pending_cursor", "TEXT"),
                         ("rework_started_at", "TEXT"),
                         ("rework_count", "INTEGER NOT NULL DEFAULT 0"),
                         ("plan_cursor", "INTEGER"),
                         ("turn_key", "TEXT"),
                         ("turn_pending_cursor", "INTEGER"),
                         ("turn_input", "TEXT"),
                         ("turn_seq", "INTEGER NOT NULL DEFAULT 0"),
                         ("turn_failures", "INTEGER NOT NULL DEFAULT 0"),
                         ("turn_dispatched_at", "TEXT"),
                         ("stage_conflict", "TEXT"),
                         ("stage_conflict_at", "TEXT"),
                         ("stage_conflict_posted", "INTEGER NOT NULL DEFAULT 0"),
                         ("turn_stages_done", "TEXT NOT NULL DEFAULT ''"),
                         ("turn_stopping", "INTEGER NOT NULL DEFAULT 0")):
            cols = {r["name"] for r in
                    self.conn.execute("PRAGMA table_info(jobs)")}
            if col not in cols:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
                self.conn.commit()
        # Turn comments are durable outbox rows too, but unlike the per-job
        # status comment they never collapse: each is a distinct conversation
        # entry posted once, deduped by the turn key for crash-safe
        # re-application.
        ocols = {r["name"] for r in
                 self.conn.execute("PRAGMA table_info(outbox)")}
        for col, typ in (("kind", "TEXT NOT NULL DEFAULT 'status'"),
                         ("turn_key", "TEXT")):
            if col not in ocols:
                self.conn.execute(f"ALTER TABLE outbox ADD COLUMN {col} {typ}")
                self.conn.commit()

    def get(self, job_id: int) -> Job:
        return Job.from_row(self.conn.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def jobs_in(self, *states: State) -> list[Job]:
        marks = ",".join("?" * len(states))
        rows = self.conn.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY id",
            [str(s) for s in states],
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def update(self, job: Job, **fields: Any) -> None:
        if "state" in fields:
            fields["state"] = str(fields["state"])
        fields["updated_at"] = iso(utcnow())
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE jobs SET {cols} WHERE id = ?",
            [*fields.values(), job.id],
        )
        self.conn.commit()
        for k, v in fields.items():
            if k == "state":
                v = State(v)
            setattr(job, k, v)

    def transition(self, job: Job, state: State, **fields: Any) -> None:
        self.update(job, state=state, **fields)
