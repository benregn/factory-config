"""Read-only coordinator database queries for the dashboard."""
from __future__ import annotations

import sqlite3

def db(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn

def jobs(db) -> list[dict]:
    try:
        with db() as c:
            return [
                dict(r)
                for r in c.execute("SELECT * FROM jobs ORDER BY id").fetchall()
            ]
    except sqlite3.Error:
        return []

def outbox_pending(db) -> int:
    try:
        with db() as c:
            return c.execute(
                "SELECT COUNT(*) n FROM outbox WHERE posted_at IS NULL"
            ).fetchone()["n"]
    except sqlite3.Error:
        return 0

def job(db, job_id: int) -> dict | None:
    try:
        with db() as c:
            r = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(r) if r else None
    except sqlite3.Error:
        return None
