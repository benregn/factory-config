"""Coordinator states, timestamps and persisted row models.

The row dataclasses (`Job`, plus `OutboxRow`/`EventRow` in storage.py) are
the schema truth: `col()` marks each field with the column facts the type
alone cannot express (SQL-level defaults, REFERENCES), and the derivation
helpers below turn fields + type hints into column specs and row↔dataclass
codecs. storage.py renders CREATE/ALTER from the same spec — adding a
column is adding a dataclass field, nothing else.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import types
from collections.abc import Callable
from dataclasses import MISSING, dataclass, field, fields
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from typing import (
    Any,
    ClassVar,
    NamedTuple,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class State(StrEnum):
    SCOPING = "scoping"  # factory:scope — turn-driven scoping stage
    PLANNING = "planning"  # factory:plan — turn-driven planning stage
    PARKED = "parked"  # planning row whose stage labels are gone
    # or ambiguous — no turns, no compute,
    # resumes the moment exactly one returns
    QUEUED = "queued"
    CLAIMED = "claimed"
    PREPARING = "preparing"
    RUNNING = "running"
    STOPPING = "stopping"  # stop requested; terminal confirmation pending
    VERIFIED = "verified"  # graph terminal-success, PR not yet confirmed
    PUBLISHING = "publishing"  # PR discovered, state not yet read
    AWAITING_REVIEW = "awaiting-review"
    REWORKING = "reworking"  # rework submitted; new run id not yet bound
    MERGED = "merged"
    CLOSED = "closed"  # PR closed without merge — distinct from merged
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
IN_FLIGHT_STATES = (
    State.CLAIMED,
    State.PREPARING,
    State.RUNNING,
    State.STOPPING,
    State.REWORKING,
)

# The versioned worker observation contract `factory observe` emits.
JOB_CONTRACT = "factory.job/v1"


def content_digest(title: str, body: str) -> str:
    """The issue-content hash every `Job.content_digest` carries — one
    formula wherever the digest is minted (intake, recovery, turn bound)."""
    return hashlib.sha256(f"{title}\n{body}".encode()).hexdigest()


# The one authorization rule for human feedback, wherever it is judged —
# issue comments triggering turns, PR feedback triggering rework: repo
# writers only, never bots (the App's own replies must never re-trigger
# the factory).
FEEDBACK_OK_ASSOC = ("OWNER", "MEMBER", "COLLABORATOR")


def authorized_feedback(item: dict) -> bool:
    """True when the comment/review is authorized human feedback."""
    u = item.get("user") or {}
    if (u.get("type") == "Bot") or str(u.get("login") or "").endswith("[bot]"):
        return False
    return (item.get("author_association") or "") in FEEDBACK_OK_ASSOC


# ------------------------------------------------------- schema derivation --
# `col()` attaches the column facts a field's type cannot express:
#   default      — the Python-side constructor default (as in dataclasses)
#   sql_default  — the column's DEFAULT, as a Python value rendered to SQL.
#                  Absent means the column has no DEFAULT — independent of
#                  the Python default (`created_at` defaults "" in Python but
#                  is `TEXT NOT NULL` with no SQL default).
#   ref          — REFERENCES target ("jobs(id)")
# Nullability and affinity come from the type hint: `X | None` is nullable,
# `int` is INTEGER, everything else is TEXT. An `int` field named `id` is
# the INTEGER PRIMARY KEY.


def col(
    default: Any = MISSING,
    *,
    sql_default: Any = MISSING,
    ref: str | None = None,
) -> Any:
    """A dataclass field that is also a column spec."""
    md: dict[str, Any] = {}
    if sql_default is not MISSING:
        md["sql_default"] = sql_default
    if ref is not None:
        md["ref"] = ref
    kw: dict[str, Any] = {"metadata": md}
    if default is not MISSING:
        kw["default"] = default
    return field(**kw)


def _unwrap(tp: Any) -> tuple[Any, bool]:
    """(base type, nullable). `X | None` / Optional[X] unwrap to (X, True)."""
    if get_origin(tp) in (types.UnionType, Union):
        args = [a for a in get_args(tp) if a is not type(None)]
        if len(args) == 1:
            return args[0], True
    return tp, False


def _lit(v: Any) -> str:
    """A Python default rendered as a SQL literal."""
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return str(v)


def _codec_for(base: Any) -> tuple[Callable, Callable]:
    """(encode, decode) for a field's unwrapped type. Structural columns
    surface as Python types at the boundary — encode/decode lives only in
    this mapping layer. Opaque payloads stay strings."""
    if base is State:
        return str, State
    if base is bool:
        # flag column <-> bool; sqlite binds bools as INTEGER already.
        return int, bool
    origin = get_origin(base)
    if origin is tuple:
        # csv column <-> tuple[str, ...]; the NOT NULL '' column reads ().
        return (
            ",".join,
            lambda s: tuple(x for x in str(s).split(",") if x),
        )
    if origin is frozenset:
        # JSON sorted-set column <-> frozenset (canonical on-disk order).
        return (
            lambda v: json.dumps(sorted(v)),
            lambda s: frozenset(json.loads(s)),
        )
    if origin is dict or base is dict:
        return json.dumps, json.loads
    return lambda v: v, lambda v: v


class _Column(NamedTuple):
    name: str
    ddl: str  # the column's full spec inside CREATE/ALTER
    encode: Callable  # python value -> sql param
    decode: Callable  # sql value -> python value


@cache
def columns_of(cls: Any) -> list[_Column]:
    """A row dataclass's column specs, in declaration order. Cached —
    get_type_hints re-resolves 41 annotations per call otherwise; the
    returned list is shared, never mutate it."""
    hints: dict[str, Any] = get_type_hints(cls)
    out: list[_Column] = []
    for f in fields(cls):
        base, nullable = _unwrap(hints[f.name])
        enc, dec = _codec_for(base)
        if f.name == "id" and base is int:
            ddl = "id INTEGER PRIMARY KEY"
        else:
            parts = [f.name, "INTEGER" if base in (int, bool) else "TEXT"]
            if not nullable:
                parts.append("NOT NULL")
            if "sql_default" in f.metadata:
                parts.append(f"DEFAULT {_lit(f.metadata['sql_default'])}")
            if f.metadata.get("ref"):
                parts.append(f"REFERENCES {f.metadata['ref']}")
            ddl = " ".join(parts)
        out.append(_Column(f.name, ddl, enc, dec))
    return out


def decode_row(cls: Any, r: sqlite3.Row) -> Any:
    """Row -> dataclass: every column decoded through its codec. A NULL on
    a defaulted column yields the Python default; on a required one, None."""
    cols = {c.name: c for c in columns_of(cls)}
    out = {}
    for f in fields(cls):
        v = r[f.name]
        if v is None:
            out[f.name] = f.default if f.default is not MISSING else None
        else:
            out[f.name] = cols[f.name].decode(v)
    return cls(**out)


def encode_value(cls: Any, name: str, v: Any) -> Any:
    """Python value -> sql param for one named column (None passes through
    as NULL; codecs only see real values)."""
    for c in columns_of(cls):
        if c.name == name:
            return None if v is None else c.encode(v)
    raise KeyError(f"{cls.__name__} has no column {name!r}")


@dataclass(kw_only=True)
class Job:
    """The jobs row — and the object seam verbs mutate and return.

    kw_only: 41 fields have no honest positional order. Field declaration
    order is the column order a fresh CREATE produces — kept matching an
    upgraded production DB (CREATE order first, then ALTER-appended ones).
    """

    __table__: ClassVar = "jobs"
    __constraints__: ClassVar = ("UNIQUE (repo, issue_number, attempt)",)

    id: int = col()
    issue_node_id: str | None = col(None)
    repo: str = col()  # owner/repo
    issue_number: int = col()
    issue_url: str = col()
    content_digest: str | None = col(None)  # sha256(title+body) at freeze
    attempt: int = col()
    submission_key: str = col()
    state: State = col()
    run_id: str | None = col(None)
    workspace: str | None = col(None)
    branch: str | None = col(None)
    delivery_head: str | None = col(None)  # meta.deliveryHead at submit;
    # v2-sha fallback when absent
    base_sha: str | None = col(None)
    job_dir: str | None = col(None)
    pr_url: str | None = col(None)
    pr_number: int | None = col(None)
    status_comment_id: int | None = col(None)
    fail_reason: str | None = col(None)
    deadline_at: str | None = col(None)
    token_pushed_at: str | None = col(None)  # last worker secrets-file push
    stop_requested_at: str | None = col(None)  # last `factory stop` issue
    retry_count: int = col(0, sql_default=0)
    feedback_cursor: dict | None = col(None)  # JSON {reviews,pull,issue}: id
    # watermark of feedback already acted on (committed at bind)
    rework_pending_cursor: dict | None = col(None)  # cursor of the in-flight
    # rework batch (committed when its run binds, else re-detected)
    rework_count: int = col(0, sql_default=0)
    rework_started_at: str | None = col(None)  # last `factory rework` dispatch
    created_at: str = col("")
    updated_at: str = col("")
    # -- turn/stage bookkeeping (post-CREATE columns; appended by ALTER on
    # upgraded DBs, ordered here as they append)
    plan_cursor: int | None = col(None)  # committed issue-comment id watermark
    turn_key: str | None = col(None)  # in-flight turn's submission key
    turn_pending_cursor: int | None = col(None)  # batch watermark in-flight
    turn_input: str | None = col(None)  # frozen factory.turn-input/v1 JSON
    turn_seq: int = col(0, sql_default=0)  # turns ever dispatched for this row
    turn_failures: int = col(0, sql_default=0)  # consecutive failed/unusable
    turn_dispatched_at: str | None = col(None)
    stage_conflict: frozenset[str] | None = col(None)  # ambiguous label set
    stage_conflict_at: str | None = col(None)  # first sighting of that set
    stage_conflict_posted: bool = col(False, sql_default=0)  # the one conflict
    # comment went out
    turn_stages_done: tuple[str, ...] = col((), sql_default="")  # csv stages
    # whose first turn committed
    turn_stopping: bool = col(False, sql_default=0)  # turn retiring; key clears
    # only when the run is confirmed terminal

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Job:
        return decode_row(cls, r)


ISSUE_URL_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/issues/(\d+)$")


def parse_issue_url(url: str) -> tuple[str, str, int]:
    """Issue-URL vocabulary — shared by the coordinator's intake and the
    dashboard's enqueue action; implementation modules don't own it."""
    m = ISSUE_URL_RE.match(url.strip())
    if not m:
        raise ValueError(
            "unsupported issue URL (want https://github.com/OWNER/REPO/issues/N):"
            f" {url}"
        )
    return m.group(1), m.group(2), int(m.group(3))
