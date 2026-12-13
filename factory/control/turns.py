"""turns.py — the turn lifecycle as an invariant-owning module.

A turn is one stateless batch conversation round inside a job's planning
stage: control freezes the issue and its comment thread, dispatches the
freeze to the worker over ssh stdin (never argv — issue text never enters
a command line), observes the run, and applies the typed output — a body
PATCH plus a durable outbox comment, control-side only, so a hallucinating
turn can at worst propose. The run environment holds no GitHub credentials
and the agent never writes. This module owns the whole lifecycle —
detection, dispatch, observation, application, retirement, the failure
budget — and is the ONLY writer of the jobs row's turn-bookkeeping
columns (turn_key, turn_pending_cursor, turn_input, turn_seq,
turn_failures, turn_dispatched_at, turn_stages_done, turn_stopping,
plan_cursor).

The invariants that live here — for the first time each has exactly one
home:

1. Exactly-once digest, crash-safe. The comment cursor commits exactly
   once per accepted output, inside the same row-write that clears the
   turn — never for a redispatch, a refusal, a crash, or a retirement.
   Comments arriving mid-turn belong to a later batch — never digested
   twice, never silently dropped.
2. Freeze integrity. Captured once at dispatch — issue view, the whole
   thread, the batch watermark — and persisted before the dispatch effect
   fires. Every redrive replays it byte-identical. Application
   re-validates the live stage and body against the frozen ones before
   mutating anything, because a stage swap or promotion can intervene
   between dispatch and application; a mismatch drops the output without
   penalty.
3. At most one live turn per job. A held key means exactly: a run may
   exist worker-side. No second dispatch while a key is held; the key
   clears only inside this module — never at intake, never anywhere else.
4. Retirement is conclusive and patient. It begins at intake
   (park/cancel/promote) or the deadline pass; a stop request is issued
   once and reissued until confirmation; the key — and the worker slot —
   release only on confirmed-terminal observation. Output finishing
   mid-retirement is dropped by design. Strikes never land on a retiring
   turn; hitting the failure bound declines the job into needs-decision,
   because the output can never apply and retries can never help.
5. Refusal is a crash, never a rejection. A refused or uncertain dispatch
   receipt is answered with a byte-identical redrive after the window
   expires — never a new freeze. The loss is one strike against the
   budget.
6. The failure budget is consecutive and reset by success or fresh human
   content. Every terminal failure shape — crashed, failed, unusable
   output, over-deadline, refused dispatch — is one strike. At the bound
   the job lands in needs-decision, and the status comment explaining the
   stall rides in the same flush batch as the terminal turn comment when
   both are pending — no unexplained silence.
7. Admission is one accounting with documented temporal priority. A
   worker slot is occupied by an implementation run or by any key-holding
   turn, retiring included. Total occupancy = implementation in-flight +
   key-holding rows; the composition lives once in the coordinator, and
   this module's own gate uses the same occupancy(). Within a tick turns
   admit before queued implementations because the turn pass runs first —
   deliberate policy, documented in code and doc, not emergent ordering;
   across ticks nothing is preempted. A turn is never claimed as
   implementation work.
8. Cadence follows conversation heat. Cold threads poll once a tick;
   comment activity opens a hot window in which the loop's fast passes
   poll every few seconds; the window slides with new activity.
9. Turn comments are durable, ordered, exactly one per turn. Marker-keyed,
   enqueued at apply time, never collapsed, deduped by key at enqueue;
   the cursor commit carries the comment's id and body inside the
   row-write that clears the turn.

Volatile state (poll dues, activity windows, the blocked-log latch) is
in-memory by design: hotness is per-row and derivable, so a restart
simply falls back to the slow cadence for one cycle.

Effects are constructor-injected at boot: the comment fetch stays at the
composition root (the coordinator's one disciplined implementation —
`--method GET`, page flattening, empty-means-inconclusive), the enqueues
are bound outbox methods (the facade tier forbids sibling imports), the
runner is the shared instance. Nothing turn-shaped crosses the boundary:
rows go in, effects come out.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from typing import Any

from .config import Config
from .models import (
    PLANNING_STAGES,
    PRE_IMPLEMENTATION,
    Job,
    State,
    authorized_feedback,
    content_digest,
    iso,
    parse_iso,
    utcnow,
)
from .storage import Database
from .transport import FactoryError, Runner, TransientError

# The pending-record clear — exactly once, here. Every verb that releases
# an in-flight turn (commit, strike-clear, bound decline, retirement
# release, defensive drop) clears the same triple.
_PENDING_CLEAR: dict[str, Any] = {
    "turn_key": None,
    "turn_input": None,
    "turn_pending_cursor": None,
}

# Distinct from every decoded JSON value — including None, which a corrupt
# "null" freeze decodes to. The pre-extraction inline parses treated
# 'absent or unparseable' differently from 'parsed but not a dict' (the
# latter raises out of application rather than degrading validation), and
# byte-identical behavior pins that difference exactly.
_UNREADABLE: Any = object()

TURN_CONTRACT = "factory.turn/v1"


def _parse_turn_observation(out: str) -> dict[str, Any]:
    """The one parse-and-validate funnel every turn-observe consumption
    passes through — the turn mirror of the job side's `_observe` contract
    check. A payload that fails to parse or carries the wrong contract key
    raises TransientError and the row defers: across a deploy window the
    worker may be any version, and deferral is the non-destructive answer
    to a payload whose vocabulary control cannot trust. The retirement's
    read of turn-STOP results is the one designed exception — lenient by
    contract, since anything unconfirmed simply rejoins the reissue loop
    (see _turn_stop_confirmed)."""
    try:
        obs = json.loads(out)
    except json.JSONDecodeError as e:
        raise TransientError(f"turn-observe unparsable: {e}") from e
    contract = obs.get("contract") if isinstance(obs, dict) else None
    if contract != TURN_CONTRACT:
        raise TransientError(f"turn-observe: unexpected contract {contract!r}")
    return obs


def _turn_stop_confirmed(out: str) -> bool:
    """Leniently read a turn-stop result payload's positive confirmation.
    The verb exits nonzero in the 'force-stop errored, run may already be
    terminal' edge while still printing its payload, so the caller reads
    stdout regardless of exit status — but anything missing, unparseable
    or off-contract is simply not a confirmation, and the reissue loop
    carries on exactly as before. `confirmed` must be the boolean true:
    the stop vocabulary pins it as a positive terminal witness, never a
    truthy string."""
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict) or payload.get("contract") != TURN_CONTRACT:
        return False
    return payload.get("confirmed") is True


def _stage_name(job: Job) -> str:
    """The row's planning stage as the turn contract names it."""
    return "scoping" if job.state == State.SCOPING else "planning"


class Turn:
    """The internal projection of a row's in-flight turn — what a turn IS,
    derived once instead of re-derived per use: its key, its worker-side
    receipt directory, its freeze. Never crosses the module boundary."""

    def __init__(self, job: Job, worker_state: str) -> None:
        self.key = job.turn_key
        self.dir = f"{worker_state}/turns/{job.turn_key}"
        self.freeze = job.turn_input or ""

    def frozen(self) -> Any:
        """The freeze decoded — the raw JSON value whatever its shape, or
        the _UNREADABLE sentinel when absent or unparseable. Shape judgment
        is the consumer's, exactly as the pre-extraction inline parses had
        it: a parsed-but-not-a-dict freeze raises out of application rather
        than skipping validation."""
        if not self.freeze:
            return _UNREADABLE
        try:
            return json.loads(self.freeze)
        except (
            json.JSONDecodeError,
            TypeError,
        ):
            return _UNREADABLE

    def frozen_context(self) -> tuple[str, str]:
        """The turn's own truth from the frozen input, not the row's current
        state: a stage swap or promotion can intervene between dispatch and
        application, and validation must answer for the stage the turn was
        dispatched as. Returns (stage, frozen issue body) — both empty when
        the freeze is unreadable, which skips prefix enforcement rather than
        inventing a constraint."""
        frozen = self.frozen()
        if frozen is _UNREADABLE:
            return "", ""
        return (
            frozen.get("stage") or "",
            (frozen.get("issue") or {}).get("body") or "",
        )


class TurnLifecycle:
    """The turn lifecycle — see the module docstring for the invariant
    contract this class owns. The interface is five verbs: `advance` (the
    lifecycle pass), `retire` (begin conclusively ending an in-flight
    turn), `occupancy` / `holds_live_turn` (slot accounting — the only
    reads of turn state the rest of the system needs), and
    `recover_stage`."""

    def __init__(
        self,
        cfg: Config,
        db: Database,
        runner: Runner,
        *,
        fetch_comments: Callable[[str, int], list[dict]],
        enqueue_turn_comment: Callable[..., None],
        enqueue_status: Callable[..., None],
        log: Callable[[str], None],
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.runner = runner
        self._fetch_comments = fetch_comments
        self._enqueue_turn_comment = enqueue_turn_comment
        self._enqueue_status = enqueue_status
        self.log = log
        self._turn_poll_due: dict[int, float] = {}
        self._turn_activity: dict[int, float] = {}
        self._turn_blocked = ""

    # ----------------------------------------------------------- interface --

    def advance(self, *, fast: bool = False, impl_inflight: int) -> None:
        """The turn lifecycle pass. Full passes (per tick) observe in-flight
        turns and run every due trigger poll; fast passes (between ticks)
        only poll hot conversations — hotness is per-row and derivable, so
        a restart simply falls back to the slow cadence for one cycle.

        `impl_inflight` is the implementation half of admission, counted by
        the caller — constant within a pass because nothing in the turn
        lifecycle ever transitions an implementation state."""
        for job in self._lifecycle_rows():
            if fast and not self._turn_hot(job.id):
                continue
            try:
                self._advance_turn_one(job, fast=fast, impl_inflight=impl_inflight)
            except TransientError as e:
                self.log(f"job {job.submission_key}: turn deferred ({e})")
            except (FactoryError, ValueError, KeyError, json.JSONDecodeError) as e:
                self.log(f"job {job.submission_key}: turn error ({e})")

    def retire(self, job: Job, why: str) -> None:
        """Begin conclusively retiring the in-flight turn: the person or the
        clock ended its stage, so its output must never apply and its failure
        must never strike — but the worker slot stays owned until the run is
        CONFIRMED terminal. 'stop requested' is not 'stopped': an unbound
        submission can still admit after a transport loss, and force-stop is
        asynchronous. The durable stopping flag survives restarts; the
        observe loop reissues the stop until confirmation lands. No-ops
        harmlessly when nothing is in flight, so intake callers need no
        guard."""
        if not job.turn_key:
            return
        if not job.turn_stopping:
            job = self._begin_turn_retirement(job)
            self.log(f"job {job.submission_key}: turn retiring ({why})")
        self._issue_turn_stop(job)

    def occupancy(self) -> int:
        """Worker slots held by turns: every key-holding row, retiring
        included — key presence exactly means 'a run may exist worker-side',
        and a retiring turn keeps burning worker capacity until confirmed
        terminal."""
        row = self.db._conn.execute(
            # Key truthiness, byte-identical to the pre-extraction
            # Python-side count: a corrupt empty-string key holds no slot,
            # exactly as `if j.turn_key` had it.
            "SELECT COUNT(*) AS n FROM jobs"
            " WHERE turn_key IS NOT NULL AND turn_key != ''"
        ).fetchone()
        return row["n"]

    def holds_live_turn(self, job: Job) -> bool:
        """True while the row holds a turn key — retiring included. A held
        key means exactly 'a run may exist worker-side'; the implementation
        claim filter asks nothing else of the turn lifecycle."""
        return bool(job.turn_key)

    def recover_stage(
        self, job: Job, stage: State, *, digest: str, issue_url: str
    ) -> Job:
        """Needs-decision recovery into a planning stage: owns the
        stages-done surgery (the stage re-enters, so its done mark and the
        failure budget reset with the new content). The write is atomic
        across state + digest + url + stages-done + budget because the
        reset exists only because of turn semantics — first-turn-per-stage
        and the failure budget are this module's invariants."""
        done = tuple(s for s in job.turn_stages_done if s != str(stage))
        return self.db._update(
            job,
            state=stage,
            content_digest=digest,
            issue_url=issue_url,
            turn_stages_done=done,
            turn_failures=0,
        )

    # ----------------------------------------------------------- machinery --

    def _turn_hot(self, job_id: int) -> bool:
        ts = self._turn_activity.get(job_id)
        return ts is not None and time.time() - ts < self.cfg.turn_hot_seconds

    def _advance_turn_one(self, job: Job, *, fast: bool, impl_inflight: int) -> None:
        if job.turn_key and job.turn_stopping:
            # A retiring turn belongs to no stage anymore — the row may be
            # parked, queued or cancelled. Its key (and worker slot) clears
            # only when the run is CONFIRMED terminal; until then no new turn
            # dispatches on this row, so overlapping turns can never run.
            if not fast:
                self._observe_retirement(job)
            return
        if job.turn_key and not fast:
            self._observe_turn(job)
            job = self.db.get(job.id)  # observe may have transitioned it
        if job.turn_key or job.state not in PLANNING_STAGES:
            return
        trigger = self._turn_trigger(job)
        if not trigger:
            return
        # Admission: turns count toward MAX_RUNNING like other worker runs,
        # and this pass runs before claim_queued, so waiting turns admit
        # ahead of queued implementation jobs — a scoping conversation must
        # not starve behind implementations that take hours.
        in_flight = impl_inflight + self.occupancy()
        if in_flight >= self.cfg.max_running:
            if job.submission_key != self._turn_blocked:
                self.log(
                    f"job {job.submission_key}: turn waiting — "
                    f"{in_flight}/{self.cfg.max_running} slots in use"
                )
                self._turn_blocked = job.submission_key
            return
        self._turn_blocked = ""
        self._dispatch_turn(job, trigger)

    def _turn_trigger(self, job: Job) -> str | None:
        """Why this row wants a turn now, or None. Entering a stage
        dispatches a first turn immediately — tracked PER STAGE, because the
        comment cursor is shared across stages: a row scoped then re-labeled
        to planning owes planning its initial turn even though scoping
        already committed the cursor. Afterwards only NEW authorized
        comments trigger, digesting the whole new batch. The poll is
        due-gated: hot conversations poll every turn_fast_seconds, quiet
        ones once a tick."""
        stage = _stage_name(job)
        if stage not in job.turn_stages_done:
            return f"first {stage} turn"
        now = time.time()
        if now < self._turn_poll_due.get(job.id, 0):
            return None
        comments = self._fetch_comments(job.repo, job.issue_number)
        self._note_comment_activity(job, comments)
        new = [c for c in comments if (c.get("id") or 0) > (job.plan_cursor or 0)]
        if any(authorized_feedback(c) for c in new):
            return (
                f"{sum(1 for c in new if authorized_feedback(c))} authorized comment(s)"
            )
        return None

    def _note_comment_activity(self, job: Job, comments: list[dict]) -> None:
        """The fast window keys off the latest comment timestamp whoever
        the author — the agent's own replies keep it open exactly while a
        conversation is live."""
        now = time.time()
        latest = 0.0
        for c in comments:
            dt = parse_iso(c.get("created_at"))
            if dt:
                latest = max(latest, dt.timestamp())
        if latest:
            self._turn_activity[job.id] = latest
        hot = bool(latest) and (now - latest) < self.cfg.turn_hot_seconds
        self._turn_poll_due[job.id] = now + (
            self.cfg.turn_fast_seconds if hot else self.cfg.tick_seconds
        )

    def _dispatch_turn(self, job: Job, trigger: str) -> None:
        """Freeze the input (issue + thread fresh at dispatch), persist the
        pending record BEFORE the worker effect, then hand the freeze to the
        worker over ssh stdin — issue text never enters a command line."""
        stage = _stage_name(job)
        issue = json.loads(
            self.runner.gh(
                "issue",
                "view",
                str(job.issue_number),
                "--repo",
                job.repo,
                "--json",
                "number,title,body,url",
            )
        )
        comments = self._fetch_comments(job.repo, job.issue_number)
        self._note_comment_activity(job, comments)
        cursor = max([c.get("id") or 0 for c in comments] + [0])
        first = stage not in job.turn_stages_done
        seq = job.turn_seq + 1
        key = f"{job.submission_key}-t{seq}"
        payload = {
            "contract": "factory.turn-input/v1",
            "key": key,
            "stage": stage,
            "issue": {
                "number": job.issue_number,
                "title": issue.get("title") or "",
                "url": issue.get("url") or job.issue_url,
                "body": issue.get("body") or "",
            },
            "comments": [
                {
                    "id": c.get("id"),
                    "author": (c.get("user") or {}).get("login") or "?",
                    "authorAssociation": c.get("author_association") or "",
                    "createdAt": c.get("created_at") or "",
                    "body": c.get("body") or "",
                }
                for c in comments
            ],
            # The batch is always the cursor-based truth — comments newer
            # than the last commit. A stage's first turn after another stage
            # can therefore carry an empty batch: the digest target is the
            # whole thread in the NEW stage's light, which firstTurn frames.
            "newCommentIds": [
                c.get("id")
                for c in comments
                if (c.get("id") or 0) > (job.plan_cursor or 0)
            ],
            "firstTurn": first,
        }
        raw = json.dumps(payload)
        job = self._begin_turn(job, key=key, cursor=cursor, frozen_input=raw, seq=seq)
        self._invoke_turn(job, raw)
        self.log(f"job {job.submission_key}: {stage} turn {seq} dispatched ({trigger})")

    def _invoke_turn(self, job: Job, raw: str) -> None:
        """One dispatch effect: fresh token (the checkout fetch needs it),
        then the verb. Transport loss leaves the pending record for the
        observe loop. A nonzero verb exit is NOT automatically a refusal:
        the worker keeps a 'submitting' receipt exactly because admission may
        already have happened when zeroshot errored — probe the receipt first
        and strike only a confirmed pre-submission refusal. Anything else
        stays pending for the observe loop's key-based reconciliation; the
        alternative is abandoning the receipt and admitting an overlapping
        turn under a fresh key."""
        try:
            if self.cfg.app_id:  # the checkout fetch may have sat idle for days
                self.runner.install_token(self.runner.mint())
            self.runner.factory(
                self.cfg.driver_dir, "turn", timeout=self.cfg.ssh_timeout, stdin=raw
            )
        except TransientError:
            raise  # outcome unknown — the observe loop owns it from here
        except FactoryError as e:
            if self._turn_receipt_confirms_refusal(job):
                self._turn_strike(job, f"dispatch refused: {e}")
            else:
                self.log(
                    f"job {job.submission_key}: dispatch exited nonzero "
                    "but the receipt does not confirm a pre-submission "
                    "refusal — leaving the pending record to the observe "
                    "loop's reconciliation"
                )

    def _turn_receipt_confirms_refusal(self, job: Job) -> bool:
        """Probe the worker receipt once after a nonzero dispatch. True only
        when NOTHING exists worker-side ('absent') or the receipt already
        settled failed pre-admission — a genuine refusal. Any other answer,
        including an unreadable probe, is not proof: admission uncertainty
        belongs to the observe loop, which reconciles by submission key."""
        turn = Turn(job, self.cfg.worker_state)
        try:
            out = self.runner.factory(
                self.cfg.driver_dir,
                "turn-observe",
                turn.dir,
                timeout=self.cfg.api_timeout + 60,
            )
            obs = _parse_turn_observation(out)
        except (FactoryError, TransientError) as e:
            self.log(f"job {job.submission_key}: post-dispatch probe deferred ({e})")
            return False
        phase = obs.get("phase") or ""
        # "failed" with no runId is a validation-level failure — nothing admitted.
        return phase == "absent" or (phase == "failed" and not obs.get("runId"))

    def _observe_turn(self, job: Job) -> None:
        turn = Turn(job, self.cfg.worker_state)
        try:
            out = self.runner.factory(
                self.cfg.driver_dir,
                "turn-observe",
                turn.dir,
                timeout=self.cfg.api_timeout + 60,
            )
        except FactoryError as e:
            # The observe verb itself failing is observation trouble, not a
            # turn failure — defer, never strike.
            self.log(f"job {job.submission_key}: turn-observe deferred ({e})")
            return
        obs = _parse_turn_observation(out)
        phase = obs.get("phase") or ""
        if phase == "absent":
            # Nothing exists worker-side — the dispatch never landed (or a
            # pre-submit refusal left no receipt). Redrive the byte-identical
            # stored freeze; the freeze must not drift newer comments into a
            # batch whose cursor was already fixed.
            self._redrive_turn(job)
            return
        if phase in ("submitting", "active", "unknown"):
            dispatched = parse_iso(job.turn_dispatched_at)
            if dispatched and utcnow() - dispatched > timedelta(
                minutes=self.cfg.turn_deadline_minutes
            ):
                # The deadline strike retires rather than forgets: the run
                # may still be live, and only a confirmed terminal frees the
                # slot and lets the batch redetect.
                self._turn_strike(
                    job,
                    f"turn exceeded the {self.cfg.turn_deadline_minutes}m deadline",
                    retire=True,
                )
            return
        if phase == "failed":
            term = (
                (obs.get("terminal") or {}).get("status")
                or obs.get("note")
                or "run failed"
            )
            self._turn_strike(job, f"turn run failed — {term}")
            return
        if phase == "terminal":
            output = obs.get("output")
            if not output:
                self._turn_strike(job, "turn succeeded without usable output")
                return
            self._apply_turn(job, output)
            return
        self.log(f"job {job.submission_key}: turn-observe phase {phase!r} — deferring")

    def _redrive_turn(self, job: Job) -> None:
        turn = Turn(job, self.cfg.worker_state)
        if not turn.freeze:
            # Defensive: the pending record always carries its freeze. Drop
            # the marker so the batch redetects and refreezes instead.
            job = self._clear_pending_turn(job)
            return
        self._invoke_turn(job, turn.freeze)
        job = self.db.get(job.id)
        if job.turn_key:  # still pending (no strike landed): note the retry clock
            job = self._note_turn_redispatched(job)
        self.log(f"job {job.submission_key}: turn redispatched (lost dispatch)")

    def _issue_turn_stop(self, job: Job) -> bool:
        """Issue (or reissue) the stop; True only when the worker's result
        payload positively confirms the run terminal inside its poll window.
        The probe seam — not factory() — because turn-stop exits nonzero in
        the 'force-stop errored, run may already be terminal' edge while
        still printing its payload, and that edge is exactly the
        confirmation this read exists for. Anything missing or unparseable
        is not a confirmation: the reissue loop carries on as before."""
        turn = Turn(job, self.cfg.worker_state)
        try:
            p = self.runner.factory_probe(
                self.cfg.driver_dir,
                "turn-stop",
                turn.dir,
                timeout=self.cfg.api_timeout + 60,
            )
        except TransientError as e:
            self.log(f"job {job.submission_key}: turn-stop deferred ({e})")
            return False
        if _turn_stop_confirmed(p.stdout):
            return True
        if p.returncode != 0:
            # A nonzero stop that did not confirm is a FAILED stop, and its
            # stderr is the only place the reason survives — before the
            # probe seam the same case surfaced through FactoryError's log.
            # The reissue loop carries on exactly as before either way.
            detail = p.stderr.strip()[:160] or "no stderr"
            self.log(
                f"job {job.submission_key}: turn-stop exited {p.returncode} "
                f"({detail}) — will reissue"
            )
        return False

    def _observe_retirement(self, job: Job) -> None:
        """Confirm a retiring turn dead, then release its bookkeeping and
        slot. terminal/failed/absent are all proof: the run ended, or never
        existed at all. Anything else reissues the stop — the first attempt
        may have hit a transport loss, and force-stop is asynchronous. The
        output of a turn that finishes while retiring is dropped BY DESIGN:
        the row already moved on, and the uncommitted cursor means nothing
        digested is lost — a later turn redigests the same thread."""
        turn = Turn(job, self.cfg.worker_state)
        try:
            out = self.runner.factory(
                self.cfg.driver_dir,
                "turn-observe",
                turn.dir,
                timeout=self.cfg.api_timeout + 60,
            )
            obs = _parse_turn_observation(out)
        except FactoryError as e:
            self.log(f"job {job.submission_key}: retirement observe deferred ({e})")
            return
        phase = obs.get("phase") or ""
        if phase in ("terminal", "failed", "absent"):
            job = self._release_retired_turn(job)
            self.log(
                f"job {job.submission_key}: turn retirement confirmed "
                f"({phase}) — slot released"
            )
            return
        if self._issue_turn_stop(job):
            # The stop's own payload positively confirmed the run terminal:
            # the retirement releases in this pass instead of waiting out
            # another observe cycle with the slot still owned.
            job = self._release_retired_turn(job)
            self.log(
                f"job {job.submission_key}: turn retirement confirmed "
                "(stop confirmed) — slot released"
            )

    def _turn_strike(
        self, job: Job, reason: str, clear: bool = True, retire: bool = False
    ) -> None:
        """One consecutive failure. Below the bound the pending record
        clears (or stays, for application retries) and the batch redetects
        next pass; at the bound the row lands in needs-decision with one
        comment — the exact shape other factory failures take. With
        retire=True the turn may still be LIVE worker-side (the deadline
        path): the key never clears early — the stopping bookkeeping owns
        the slot until the run is confirmed terminal."""
        n = job.turn_failures + 1
        if retire:
            self.retire(job, reason)
        if n >= self.cfg.max_turn_failures:
            # needs-decision declines THE CONTENT THAT FAILED — the frozen
            # input's issue text, not the stale creation-time digest. Without
            # this a turn-evolved body would never match the stored digest
            # and the recovery path would re-enter the stage on its own,
            # looping failures forever with no human edit involved.
            digest = job.content_digest
            frozen = Turn(job, self.cfg.worker_state).frozen()
            if frozen is not _UNREADABLE:
                with suppress(KeyError, TypeError):
                    digest = content_digest(
                        frozen["issue"].get("title", ""),
                        frozen["issue"].get("body", ""),
                    )
            # A retiring turn keeps its key/input until the run is
            # confirmed terminal — the observe loop's retirement path,
            # not this landing, releases them.
            job = self._decline_failed_turn(
                job,
                digest=digest,
                reason=f"{n} consecutive turn failures — last: {reason}",
                clear_pending=not retire,
            )
            self._enqueue_status(
                job,
                f"factory: needs-decision — {n} consecutive turns failed "
                f"(last: {reason}); edit the issue to re-evaluate.",
            )
            self.log(
                f"job {job.submission_key}: {n} consecutive turn failures — needs-decision"
            )
            return
        job = self._record_turn_failure(job, clear_pending=clear and not retire)
        self.log(
            f"job {job.submission_key}: turn failure {n}/{self.cfg.max_turn_failures} — {reason}"
        )

    def _apply_turn(self, job: Job, output: dict[str, Any]) -> None:
        """Control-side application: validate against the frozen input, PATCH
        the issue body when non-empty, queue the comment through the durable
        outbox, and only then commit the cursor. Every application step is
        idempotent — the PATCH repeats byte-identical content and the outbox
        dedups by turn key — so a crash anywhere simply re-applies from the
        same frozen output next pass.
        shortcut: turn application is not atomic, upgrade to outbox-backed
        body edits if redundant revisions ever bite."""
        # The body applies VERBATIM — stripping it would recreate exactly
        # the byte-loss the prefix check exists to catch (a scoped body
        # starting with whitespace could never survive otherwise). Only the
        # emptiness test normalizes: whitespace-only means no revision.
        body = output.get("body") or ""
        comment = (output.get("comment") or "").strip()
        turn = Turn(job, self.cfg.worker_state)
        stage, frozen_body = turn.frozen_context()
        if body.strip() and body != frozen_body and stage == "planning" and frozen_body:
            # The planning contract is append-only over the scoped body the
            # person already reviewed: byte-for-byte frozen bytes, then
            # whitespace, then the plan section the turn actually owns.
            # `startswith` alone is too weak — 'scoped text, gently edited'
            # passes it while rewriting meaning the person signed off. A
            # violation is data loss on a reviewed artifact, not an
            # application hiccup — reject BEFORE any side effect and count
            # the turn failed so a fresh one redigests instead of retrying
            # the same bad output forever.
            rest = body[len(frozen_body) :] if body.startswith(frozen_body) else body
            if not (
                body.startswith(frozen_body)
                and re.match(r"^\s*## Implementation plan", rest)
            ):
                self._turn_strike(
                    job,
                    "planning output altered the scoped body — the part "
                    "above '## Implementation plan' must survive byte-for-byte",
                )
                return
        revise = bool(body.strip())
        try:
            if revise:
                self.runner.gh(
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{job.repo}/issues/{job.issue_number}",
                    "--input",
                    "-",
                    stdin=json.dumps({"body": body}),
                )
            if comment:
                assert turn.key  # apply only runs under a pending turn
                self._enqueue_turn_comment(job, key=turn.key, body=comment)
        except TransientError as e:
            # Keep the pending record: next pass re-observes the same frozen
            # output and re-applies. Strikes still count — a systematic
            # rejection must not retry forever.
            self._turn_strike(job, f"application failed: {e}", clear=False)
            return
        job = self._commit_turn(job, stage)
        self.log(
            f"job {job.submission_key}: turn applied — "
            f"body {'revised' if revise else 'unchanged'}, "
            f"comment {'posted' if comment else 'none'}"
        )

    # -------------------------------------------- persistence verbs --
    # The grouped write shapes over the row's turn-bookkeeping columns,
    # absorbed from candidate #1's TurnStore: `_commit_turn` is the only
    # cursor commit, the clear-triple exists exactly once (above), retirement
    # owns its slot-release write. Underscore-pinned: the interface is the
    # five verbs, these are the module's own plumbing.

    def _begin_turn(
        self,
        job: Job,
        *,
        key: str,
        cursor: int,
        frozen_input: str,
        seq: int,
    ) -> Job:
        """Persist the pending record BEFORE the worker effect: key,
        batch cursor, frozen input, sequence, dispatch stamp — one
        row-write."""
        return self.db._update(
            job,
            turn_key=key,
            turn_pending_cursor=cursor,
            turn_input=frozen_input,
            turn_seq=seq,
            turn_dispatched_at=iso(utcnow()),
        )

    def _note_turn_redispatched(self, job: Job) -> Job:
        """A redrive of the byte-identical freeze re-stamps the clock —
        the deadline budget restarts with each dispatch attempt."""
        return self.db._update(job, turn_dispatched_at=iso(utcnow()))

    def _commit_turn(self, job: Job, stage: str) -> Job:
        """The only cursor commit: pending cursor → plan_cursor, the
        dispatched stage appended to typed stages-done, the triple
        cleared, the failure budget reset — one row-write."""
        done = job.turn_stages_done
        if stage and stage not in done:
            done += (stage,)
        return self.db._update(
            job,
            plan_cursor=job.turn_pending_cursor,
            turn_failures=0,
            turn_stages_done=done,
            **_PENDING_CLEAR,
        )

    def _clear_pending_turn(self, job: Job) -> Job:
        """The column triple alone — the defensive drop when the freeze is
        unreadable, so the batch redetects and refreezes."""
        return self.db._update(job, **_PENDING_CLEAR)

    def _strike_fields(self, job: Job, clear_pending: bool, **extra) -> dict:
        """The shared failure-write shape: one consecutive strike, the
        pending record cleared only when the caller's policy says so."""
        fields = {"turn_failures": job.turn_failures + 1, **extra}
        if clear_pending:
            fields.update(_PENDING_CLEAR)
        return fields

    def _record_turn_failure(self, job: Job, *, clear_pending: bool) -> Job:
        """One consecutive-failure strike, sub-bound. clear_pending drops
        the pending record so the batch redetects; application retries
        keep it (a crash between apply steps must re-observe the same
        frozen output)."""
        return self.db._update(job, **self._strike_fields(job, clear_pending))

    def _decline_failed_turn(
        self,
        job: Job,
        *,
        digest: str | None,
        reason: str,
        clear_pending: bool,
    ) -> Job:
        """The failure-bound landing: decline the content that failed into
        needs-decision with the frozen input's digest. A retiring turn
        keeps its key/input until the run is confirmed terminal: the
        stopping bookkeeping owns the slot, not this write."""
        return self.db._update(
            job,
            state=State.NEEDS_DECISION,
            **self._strike_fields(
                job,
                clear_pending,
                content_digest=digest,
                fail_reason=reason,
            ),
        )

    def _begin_turn_retirement(self, job: Job) -> Job:
        """The durable stopping flag: survives restarts, keeps the worker
        slot owned until the observe loop confirms the run terminal."""
        return self.db._update(job, turn_stopping=True)

    def _release_retired_turn(self, job: Job) -> Job:
        """Confirmed-terminal release: bookkeeping and the slot go
        together — the triple plus the stopping flag, one row-write."""
        return self.db._update(job, turn_stopping=False, **_PENDING_CLEAR)

    def _lifecycle_rows(self) -> list[Job]:
        """Rows the turn lifecycle touches: anything in a planning stage,
        plus strays whose in-flight turn outlived the stage (a promotion to
        queued clears no bookkeeping — the output still applies). The
        selection is this module's own knowledge — no other consumer."""
        rows = self.db._conn.execute(
            "SELECT * FROM jobs WHERE state IN (?, ?, ?)"
            "   OR turn_key IS NOT NULL ORDER BY id",
            [str(s) for s in PRE_IMPLEMENTATION],
        ).fetchall()
        return [Job.from_row(r) for r in rows]
