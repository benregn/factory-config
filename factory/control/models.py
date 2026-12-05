"""Coordinator states, timestamps and persisted job model."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class State(StrEnum):
    SCOPING = "scoping"            # factory:scope — turn-driven scoping stage
    PLANNING = "planning"          # factory:plan — turn-driven planning stage
    PARKED = "parked"              # planning row whose stage labels are gone
                                   # or ambiguous — no turns, no compute,
                                   # resumes the moment exactly one returns
    QUEUED = "queued"
    CLAIMED = "claimed"
    PREPARING = "preparing"
    RUNNING = "running"
    STOPPING = "stopping"          # stop requested; terminal confirmation pending
    VERIFIED = "verified"          # graph terminal-success, PR not yet confirmed
    PUBLISHING = "publishing"      # PR discovered, state not yet read
    AWAITING_REVIEW = "awaiting-review"
    REWORKING = "reworking"        # rework submitted; new run id not yet bound
    MERGED = "merged"
    CLOSED = "closed"              # PR closed without merge — distinct from merged
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_DECISION = "needs-decision"


# The pre-implementation planning stages: labels own these rows, and exactly
# one stage label at a time. Once the row reaches queued the implementation
# pipeline owns it and stage labels no longer move it.
PLANNING_STAGES = (State.SCOPING, State.PLANNING)
PRE_IMPLEMENTATION = (State.SCOPING, State.PLANNING, State.PARKED)


TERMINAL_STATES = frozenset(
    {State.MERGED, State.CLOSED, State.FAILED, State.CANCELLED, State.NEEDS_DECISION}
)

# States holding (or about to hold) a live run — claim_queued admits new
# work only while fewer than max_running jobs occupy these. STOPPING and
# REWORKING count: an unconfirmed stop may still be mutating the tree, and
# a dispatched rework is already a submitted run. The job's own state is
# the reservation — there is no separate lock row.
IN_FLIGHT_STATES = (State.CLAIMED, State.PREPARING, State.RUNNING,
                    State.STOPPING, State.REWORKING)

# The versioned worker observation contract `factory observe` emits.
JOB_CONTRACT = "factory.job/v1"

@dataclass
class Job:
    id: int
    repo: str
    issue_number: int
    issue_url: str
    state: State
    attempt: int
    submission_key: str
    issue_node_id: str | None = None
    content_digest: str | None = None
    run_id: str | None = None
    workspace: str | None = None
    branch: str | None = None
    delivery_head: str | None = None
    base_sha: str | None = None
    job_dir: str | None = None
    pr_url: str | None = None
    pr_number: int | None = None
    status_comment_id: int | None = None
    fail_reason: str | None = None
    deadline_at: str | None = None
    token_pushed_at: str | None = None
    stop_requested_at: str | None = None
    feedback_cursor: str | None = None
    rework_pending_cursor: str | None = None
    rework_started_at: str | None = None
    rework_count: int = 0
    retry_count: int = 0
    plan_cursor: int | None = None        # committed issue-comment id watermark
    turn_key: str | None = None           # in-flight turn's submission key
    turn_pending_cursor: int | None = None  # batch watermark of the in-flight turn
    turn_input: str | None = None         # frozen factory.turn-input/v1 JSON
    turn_seq: int = 0                     # turns ever dispatched for this row
    turn_failures: int = 0                # consecutive failed/unusable turns
    turn_dispatched_at: str | None = None
    stage_conflict: str | None = None     # JSON sorted ambiguous label set
    stage_conflict_at: str | None = None  # first sighting of that set
    stage_conflict_posted: int = 0        # the one conflict comment went out
    turn_stages_done: str = ""            # csv stages whose first turn committed
    turn_stopping: int = 0                # turn retiring; key clears only when
                                          # the run is confirmed terminal
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Job:
        return cls(
            id=r["id"], repo=r["repo"], issue_number=r["issue_number"],
            issue_url=r["issue_url"], state=State(r["state"]),
            attempt=r["attempt"], submission_key=r["submission_key"],
            issue_node_id=r["issue_node_id"], content_digest=r["content_digest"],
            run_id=r["run_id"], workspace=r["workspace"], branch=r["branch"],
            delivery_head=r["delivery_head"],
            base_sha=r["base_sha"], job_dir=r["job_dir"], pr_url=r["pr_url"],
            pr_number=r["pr_number"], status_comment_id=r["status_comment_id"],
            fail_reason=r["fail_reason"], deadline_at=r["deadline_at"],
            token_pushed_at=r["token_pushed_at"],
            stop_requested_at=r["stop_requested_at"],
            feedback_cursor=r["feedback_cursor"],
            rework_pending_cursor=r["rework_pending_cursor"],
            rework_started_at=r["rework_started_at"],
            rework_count=r["rework_count"] or 0,
            retry_count=r["retry_count"] or 0,
            plan_cursor=r["plan_cursor"],
            turn_key=r["turn_key"],
            turn_pending_cursor=r["turn_pending_cursor"],
            turn_input=r["turn_input"],
            turn_seq=r["turn_seq"] or 0,
            turn_failures=r["turn_failures"] or 0,
            turn_dispatched_at=r["turn_dispatched_at"],
            stage_conflict=r["stage_conflict"],
            stage_conflict_at=r["stage_conflict_at"],
            stage_conflict_posted=r["stage_conflict_posted"] or 0,
            turn_stages_done=r["turn_stages_done"] or "",
            turn_stopping=r["turn_stopping"] or 0,
            created_at=r["created_at"], updated_at=r["updated_at"],
        )
