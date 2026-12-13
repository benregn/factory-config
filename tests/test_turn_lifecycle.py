"""In-process drivability tests for the turn lifecycle module — the
extraction's proof that `factory/control/turns.py` is drivable through its
own interface: a fake runner, a real sqlite, the real outbox, an injected
comment fetch. No ssh, no gh binary, no coordinator — rows go in, effects
come out. The wire-level suite (test_coordinator_turns.py) remains the
exhaustive behavioral net; this suite is small on purpose."""

import json
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from storage_test_support import insert_job, outbox_rows, set_fields

from factory.control.config import Config
from factory.control.models import State, content_digest, iso, utcnow
from factory.control.outbox import Outbox, turn_marker
from factory.control.storage import Database
from factory.control.transport import Runner, TransientError
from factory.control.turns import TurnLifecycle, _parse_turn_observation

ISSUE_BODY = "the body"


class FakeRunner(Runner):
    """The runner boundary, in-process: `gh` answers the issue view and
    records PATCHes; `factory` records turn dispatches byte-for-byte,
    answers turn-observe from the test's script (keyed by turn key), and
    records turn-stop. Anything unscripted is a fixture bug, loud."""

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.patches: list[str] = []  # PATCH stdin bodies
        self.dispatches: list[str] = []  # the stdin freeze bytes, verbatim
        self.stops: list[str] = []
        # turn key -> observation; a dict gets the contract key added, a
        # string goes on the wire verbatim (unparseable/off-contract bytes)
        self.observations: dict[str, dict | str] = {}
        # turn key -> raw turn-stop stdout the probe returns, or a
        # (rc, stdout, stderr) tuple for scripting a failed stop. Empty
        # means the payload never confirms — the reissue loop's default.
        self.stop_results: dict[str, str | tuple[int, str, str]] = {}

    def gh(self, *args: str, timeout=None, stdin=None) -> str:
        if args[:2] == ("issue", "view"):
            return json.dumps(
                {"number": 1, "title": "t", "body": ISSUE_BODY, "url": "u"}
            )
        if args[0] == "api" and "PATCH" in args:
            self.patches.append(stdin or "")
            return "{}"
        raise AssertionError(f"unexpected gh call: {args}")

    def factory(self, cwd, verb, *args, timeout=None, env=None, stdin=None) -> str:
        if verb == "turn":
            self.dispatches.append(stdin or "")
            return ""
        if verb == "turn-observe":
            key = args[0].rsplit("/", 1)[-1]
            obs = self.observations.get(key, {"phase": "active"})
            if isinstance(obs, str):
                return obs
            return json.dumps({"contract": "factory.turn/v1", **obs})
        raise AssertionError(f"unexpected factory verb: {verb}")

    def factory_probe(self, cwd, verb, *args, timeout=None):
        if verb == "turn-stop":
            self.stops.append(args[0])
            key = args[0].rsplit("/", 1)[-1]
            scripted = self.stop_results.get(key, "")
            rc, stdout, stderr = (
                scripted if isinstance(scripted, tuple) else (0, scripted, "")
            )
            return subprocess.CompletedProcess(
                args=["ssh"], returncode=rc, stdout=stdout, stderr=stderr
            )
        raise AssertionError(f"unexpected probe verb: {verb}")


class TurnLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(
            db_path=Path(self.tmp.name) / "t.db",
            worker="fake",
            driver_dir="~/driver",
            app_id="",  # token minting is not this boundary's business
        )
        self.db = Database(self.cfg.db_path)
        self.runner = FakeRunner(self.cfg)
        self.outbox = Outbox(self.db)
        self.comments: dict[int, list[dict]] = {}
        self.logs: list[str] = []
        self.turns = TurnLifecycle(
            self.cfg,
            self.db,
            self.runner,
            fetch_comments=lambda repo, number: self.comments.get(number, []),
            enqueue_turn_comment=self.outbox.enqueue_turn_comment,
            enqueue_status=self.outbox.enqueue_status,
            log=self.logs.append,
        )
        self.job = insert_job(self.db, state=State.SCOPING)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def advance(self, **kw) -> None:
        kw.setdefault("impl_inflight", 0)
        self.turns.advance(**kw)

    def refresh(self):
        return self.db.get(self.job.id)

    @staticmethod
    def ic(id: int, body="note") -> dict:
        return {
            "id": id,
            "body": body,
            "user": {"login": "benregn", "type": "User"},
            "author_association": "OWNER",
            "created_at": "2024-01-02T00:00:00Z",
        }

    def dispatch_first_turn(self):
        """One advance that must dispatch the stage's first turn; returns
        the fresh row."""
        self.advance()
        job = self.refresh()
        assert job.turn_key, "first turn did not dispatch"
        return job

    # ------------------------------------------------------------- trigger --

    def test_first_turn_freezes_thread_and_dispatches_verbatim(self):
        self.comments[1] = [self.ic(11), self.ic(12)]
        job = self.dispatch_first_turn()

        self.assertEqual(job.turn_key, "o-r-issue-1-a1-t1")
        self.assertEqual(job.turn_pending_cursor, 12)
        self.assertEqual(len(self.runner.dispatches), 1)
        # The freeze on stdin is byte-identical to the persisted pending
        # record — the replay source and the effect never diverge.
        self.assertEqual(self.runner.dispatches[0], job.turn_input)
        payload = json.loads(self.runner.dispatches[0])
        self.assertEqual(payload["contract"], "factory.turn-input/v1")
        self.assertEqual(payload["stage"], "scoping")
        self.assertEqual(payload["firstTurn"], True)
        self.assertEqual(payload["issue"]["body"], ISSUE_BODY)
        self.assertEqual([c["id"] for c in payload["comments"]], [11, 12])
        self.assertEqual(payload["newCommentIds"], [11, 12])
        # Slot accounting through the interface: a held key is occupancy.
        self.assertEqual(self.turns.occupancy(), 1)
        self.assertTrue(self.turns.holds_live_turn(job))

    def test_admission_gate_counts_implementation_inflight(self):
        self.advance(impl_inflight=self.cfg.max_running)
        self.assertEqual(self.runner.dispatches, [])
        self.assertTrue(any("slots in use" in line for line in self.logs))
        self.advance(impl_inflight=self.cfg.max_running - 1)
        self.assertEqual(len(self.runner.dispatches), 1)

    # --------------------------------------------------------------- apply --

    def test_terminal_output_patches_enqueues_and_commits_cursor(self):
        self.comments[1] = [self.ic(11)]
        job = self.dispatch_first_turn()
        key = job.turn_key
        self.runner.observations[key] = {
            "phase": "terminal",
            "output": {"body": "revised body", "comment": "turn says hi"},
        }
        self.advance()
        job = self.refresh()

        # The body PATCH carries the output verbatim; the comment rides the
        # durable outbox, marker-keyed by turn.
        self.assertEqual(len(self.runner.patches), 1)
        self.assertEqual(json.loads(self.runner.patches[0]), {"body": "revised body"})
        rows = outbox_rows(self.db, kind="turn")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["turn_key"], key)
        self.assertTrue(rows[0]["comment_body"].startswith(turn_marker(key)))
        self.assertIn("turn says hi", rows[0]["comment_body"])
        # The cursor commits exactly once, inside the same release: key
        # cleared, stage done, budget reset.
        self.assertIsNone(job.turn_key)
        self.assertEqual(job.plan_cursor, 11)
        self.assertIn("scoping", job.turn_stages_done)
        self.assertEqual(job.turn_failures, 0)
        self.assertEqual(self.turns.occupancy(), 0)

    # -------------------------------------------------------------- strike --

    def test_failed_run_strikes_without_committing_and_redetects(self):
        self.comments[1] = [self.ic(11)]
        job = self.dispatch_first_turn()
        self.runner.observations[job.turn_key] = {
            "phase": "failed",
            "terminal": {"status": "crashed"},
        }
        self.advance()
        job = self.refresh()

        self.assertEqual(job.turn_failures, 1)
        self.assertFalse(job.plan_cursor)  # the cursor never committed
        # The batch redetects: the stage is still not done, so the same
        # pass already dispatched the next turn under a fresh sequence.
        self.assertEqual(job.turn_key, "o-r-issue-1-a1-t2")
        self.assertEqual(len(self.runner.dispatches), 2)

    def test_strike_bound_lands_needs_decision_with_frozen_digest(self):
        self.dispatch_first_turn()
        for _ in range(self.cfg.max_turn_failures):
            job = self.refresh()
            self.runner.observations[job.turn_key] = {
                "phase": "failed",
                "terminal": {"status": "crashed"},
            }
            self.advance()
        job = self.refresh()

        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertIsNone(job.turn_key)
        self.assertIn("3 consecutive turn failures", job.fail_reason or "")
        # The declined content is what the turn froze, not the creation-time
        # digest — a human edit must be what re-enters the stage.
        self.assertEqual(job.content_digest, content_digest("t", ISSUE_BODY))
        rows = outbox_rows(self.db, kind="status")
        self.assertEqual(len(rows), 1)
        self.assertIn("needs-decision", rows[0]["comment_body"])
        # Terminal: no further turns dispatch for the row.
        self.advance()
        self.assertEqual(len(self.runner.dispatches), self.cfg.max_turn_failures)

    def test_deadline_strike_retires_holding_the_slot(self):
        job = self.dispatch_first_turn()
        set_fields(
            self.db,
            job,
            turn_dispatched_at=iso(
                utcnow() - timedelta(minutes=self.cfg.turn_deadline_minutes + 1)
            ),
        )
        self.advance()  # the fake answers "active" — over deadline
        job = self.refresh()

        # One strike, but the key HELD: the run may still be live
        # worker-side, so retirement — not the strike — owns the slot.
        self.assertEqual(job.turn_failures, 1)
        self.assertIsNotNone(job.turn_key)
        self.assertTrue(job.turn_stopping)
        self.assertEqual(len(self.runner.stops), 1)
        self.assertEqual(self.turns.occupancy(), 1)

    def test_lost_dispatch_redrives_byte_identical_freeze(self):
        self.comments[1] = [self.ic(11)]
        job = self.dispatch_first_turn()
        key = job.turn_key
        self.runner.observations[key] = {"phase": "absent"}
        self.advance()

        self.assertEqual(len(self.runner.dispatches), 2)
        self.assertEqual(self.runner.dispatches[1], self.runner.dispatches[0])
        # Same key — a refusal is answered with a redrive, never a new freeze.
        self.assertEqual(self.refresh().turn_key, key)

    def test_malformed_freeze_raises_without_mutating(self):
        """Byte-identity pins the pre-extraction edge exactly, corrupt input
        included: a parsed-but-not-a-dict freeze raises out of the pass and
        nothing mutates — no PATCH, no comment, no cursor commit, the key
        still held. Degrading validation instead would let an unrestricted
        body PATCH through."""
        job = self.dispatch_first_turn()
        set_fields(self.db, job, turn_input="[]")  # valid JSON, not a dict
        self.runner.observations[job.turn_key] = {
            "phase": "terminal",
            "output": {"body": "unrestricted", "comment": "y"},
        }
        with self.assertRaises(AttributeError):
            self.advance()
        job = self.refresh()
        self.assertEqual(self.runner.patches, [])
        self.assertEqual(outbox_rows(self.db, kind="turn"), [])
        self.assertIsNotNone(job.turn_key)
        self.assertFalse(job.plan_cursor)

    def test_empty_string_key_holds_no_slot(self):
        """Byte-identity in slot accounting is key TRUTHINESS, not NULL-ness
        — a corrupt empty-string key occupies nothing and holds nothing,
        exactly as the pre-extraction `if j.turn_key` count had it."""
        job = insert_job(
            self.db,
            state=State.SCOPING,
            issue_number=2,
            submission_key="o-r-issue-2-a1",
            turn_key="",
        )
        self.assertEqual(self.turns.occupancy(), 0)
        self.assertFalse(self.turns.holds_live_turn(job))

    # -------------------------------------------------------------- retire --

    def test_retire_drops_output_and_releases_on_terminal(self):
        job = self.dispatch_first_turn()
        key = job.turn_key
        self.turns.retire(job, "parked")
        job = self.refresh()

        self.assertTrue(job.turn_stopping)
        self.assertEqual(len(self.runner.stops), 1)
        self.assertEqual(self.turns.occupancy(), 1)  # the slot stays owned

        # The run finishes mid-retirement: output dropped BY DESIGN, the
        # cursor uncommitted — a later turn redigests the same thread.
        self.runner.observations[key] = {
            "phase": "terminal",
            "output": {"body": "late body", "comment": "late comment"},
        }
        self.advance()
        job = self.refresh()

        self.assertIsNone(job.turn_key)
        self.assertFalse(job.turn_stopping)
        self.assertEqual(self.runner.patches, [])
        self.assertEqual(outbox_rows(self.db, kind="turn"), [])
        self.assertFalse(job.plan_cursor)
        self.assertEqual(self.turns.occupancy(), 0)

    def test_retire_reissues_stop_until_confirmed(self):
        job = self.dispatch_first_turn()
        self.turns.retire(job, "parked")
        self.assertEqual(len(self.runner.stops), 1)
        # Still active worker-side: the stop reissues, nothing releases.
        self.advance()
        self.assertEqual(len(self.runner.stops), 2)
        self.assertTrue(self.refresh().turn_stopping)

    def test_retire_noops_on_a_keyless_row(self):
        self.turns.retire(self.job, "parked")
        self.assertEqual(self.runner.stops, [])
        self.assertFalse(self.refresh().turn_stopping)

    # -------------------------------------------------- contract funnel --

    def test_contract_mismatch_defers_without_striking(self):
        """The funnel mirrors the job side's _observe: a payload whose
        contract key is not factory.turn/v1 defers the row — no strike, no
        application, the key still held. Across a deploy window the worker
        may be any version, and deferral is the non-destructive answer."""
        job = self.dispatch_first_turn()
        # Without the funnel this payload would strike as a failed run.
        self.runner.observations[job.turn_key] = {
            "contract": "factory.turn/v2",
            "phase": "failed",
            "terminal": {"status": "crashed"},
        }
        self.advance()
        job = self.refresh()
        self.assertEqual(job.turn_failures, 0)
        self.assertIsNotNone(job.turn_key)
        self.assertTrue(any("turn deferred" in line for line in self.logs))

    def test_unparsable_observation_defers_without_striking(self):
        job = self.dispatch_first_turn()
        key = job.turn_key
        self.runner.observations[key] = "not json at all"
        self.advance()
        job = self.refresh()
        self.assertEqual(job.turn_failures, 0)
        self.assertEqual(job.turn_key, key)
        self.assertTrue(any("turn deferred" in line for line in self.logs))

    def test_funnel_unit_table(self):
        obs = _parse_turn_observation('{"contract":"factory.turn/v1","phase":"active"}')
        self.assertEqual(obs["phase"], "active")
        for bad in (
            "not json",
            "[1, 2]",  # valid JSON, never a contract payload
            '{"contract":"factory.turn/v2"}',
            '{"phase":"active"}',  # no contract key at all
        ):
            with self.assertRaises(TransientError, msg=f"{bad} passed the funnel"):
                _parse_turn_observation(bad)

    # ------------------------------------------- confirmed retirement read --

    def test_confirmed_stop_releases_retirement_in_the_same_pass(self):
        """The retirement fast path: the turn-stop result payload positively
        confirms the run terminal, so the key — and the worker slot — release
        in the reissuing pass itself instead of waiting out another observe
        cycle. The pin that this is the confirmation read, not the observe
        path: the observation keeps answering 'active' throughout."""
        job = self.dispatch_first_turn()
        key = job.turn_key
        self.turns.retire(job, "parked")
        self.assertEqual(len(self.runner.stops), 1)
        self.runner.stop_results[key] = json.dumps(
            {"contract": "factory.turn/v1", "stopped": True, "confirmed": True}
        )
        self.advance()  # observation still 'active' — only the stop confirms
        job = self.refresh()
        self.assertIsNone(job.turn_key)
        self.assertFalse(job.turn_stopping)
        self.assertEqual(self.turns.occupancy(), 0)
        self.assertEqual(len(self.runner.stops), 2)  # retire + one reissue
        self.assertTrue(any("stop confirmed" in line for line in self.logs))

    def test_unconfirmed_stop_keeps_the_reissue_loop(self):
        """The fallback is exactly today's behavior: anything missing,
        unparseable or untrue in the stop payload means the retirement waits
        for terminal proof and the stop reissues."""
        job = self.dispatch_first_turn()
        key = job.turn_key
        self.turns.retire(job, "parked")
        for stdout in (
            "",
            "not json",
            json.dumps(
                {"contract": "factory.turn/v1", "confirmed": "true"}
            ),  # a string is not a witness
            json.dumps({"contract": "factory.turn/v1", "confirmed": False}),
            json.dumps({"contract": "factory.turn/v2", "confirmed": True}),
        ):
            self.runner.stop_results[key] = stdout
            self.advance()
            self.assertIsNotNone(
                self.refresh().turn_key, f"{stdout!r} must not confirm"
            )
        # And positive confirmation still releases, ending the loop.
        self.runner.stop_results[key] = json.dumps(
            {"contract": "factory.turn/v1", "stopped": True, "confirmed": True}
        )
        self.advance()
        self.assertIsNone(self.refresh().turn_key)

    def test_failed_stop_logs_its_reason_and_reissues(self):
        """A nonzero stop that never prints a payload is a FAILED stop:
        pre-probe it surfaced through FactoryError's log line, and the
        probe seam must not swallow the reason — stderr is the only place
        it survives. The reissue loop itself is unchanged."""
        job = self.dispatch_first_turn()
        key = job.turn_key
        self.turns.retire(job, "parked")
        self.runner.stop_results[key] = (1, "", "turn-stop: /x is not a turn directory")
        self.advance()
        job = self.refresh()
        self.assertIsNotNone(job.turn_key)  # nothing confirmed — still held
        self.assertTrue(
            any(
                "turn-stop exited 1" in line and "not a turn directory" in line
                for line in self.logs
            ),
            f"the stop's failure reason must reach the operator log: {self.logs}",
        )
        # And the loop reissues regardless — the fallback is exactly as before.
        self.assertGreaterEqual(len(self.runner.stops), 2)

    # ------------------------------------------------------------- recover --

    def test_recover_stage_reenters_with_fresh_budget(self):
        job = insert_job(
            self.db,
            state=State.NEEDS_DECISION,
            issue_number=2,
            submission_key="o-r-issue-2-a1",
            turn_stages_done=("scoping",),
            turn_failures=2,
        )
        job = self.turns.recover_stage(job, State.SCOPING, digest="d2", issue_url="u2")

        self.assertEqual(job.state, State.SCOPING)
        self.assertEqual(job.turn_stages_done, ())  # the stage re-enters
        self.assertEqual(job.turn_failures, 0)
        self.assertEqual(job.content_digest, "d2")
        self.assertEqual(job.issue_url, "u2")
        persisted = self.db.get(job.id)
        self.assertEqual(persisted.state, State.SCOPING)
        self.assertEqual(persisted.turn_stages_done, ())


if __name__ == "__main__":
    unittest.main()
