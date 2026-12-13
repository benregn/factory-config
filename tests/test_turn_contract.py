#!/usr/bin/env python3
"""Worker-side contract tests for factory.worker.turn — the first direct
pinning of the factory.turn/v1 vocabulary.

The module docstring of factory/worker/turn.py carries the field-level
contract; these tests drive the real verbs as subprocesses against a stub
zeroshot/git and pin what the wire actually carries: the exact keysets per
emission family (sparse-by-absence — a key appears only where the emission
truthfully answers its question), the phase vocabulary (the word "state"
never appears), the lifecycle projection of receipt states, and the
validate_input failure modes at the control->worker trust boundary."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_support import FAKE_GIT, write_exe
from worker_test_stubs import FAKE_ZEROSHOT

from factory.worker.turn import _emission, _phase_projection, validate_input

REPO = Path(__file__).parent.parent
IMPL = "factory.worker.turn"

# `-m` invocation in the test subprocesses must import the package no matter
# what cwd a test hands the child.
os.environ["PYTHONPATH"] = str(REPO) + os.pathsep + os.environ.get("PYTHONPATH", "")

KEY = "o-r-issue-7-a1-t1"


def freeze(key: str = KEY, stage: str = "scoping") -> str:
    return json.dumps(
        {
            "contract": "factory.turn-input/v1",
            "key": key,
            "stage": stage,
            "issue": {
                "number": 7,
                "title": "t",
                "url": "https://github.com/o/r/issues/7",
                "body": "do it",
            },
            "comments": [],
            "newCommentIds": [],
            "firstTurn": True,
        }
    )


class TurnContractHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.work = root / "work"
        self.zsdb = root / "zsdb"
        for d in (self.state, self.work, self.zsdb):
            d.mkdir(parents=True)
        bins = root / "bin"
        bins.mkdir()
        write_exe(bins / "zeroshot", FAKE_ZEROSHOT)
        write_exe(bins / "git", FAKE_GIT)
        self.env = {
            "PATH": f"{bins}:{os.environ['PATH']}",
            "PYTHONPATH": str(REPO),
            "HOME": str(root / "nohome"),
            "FACTORY_STATE_DIR": str(self.state),
            "FACTORY_WORK_ROOT": str(self.work),
            # The real runtime templates — the dispatch verb renders them.
            "FACTORY_HOME": str(REPO),
            "ZS_DB": str(self.zsdb),
            "FACTORY_REPLAY_BUDGET": "3",
            "FACTORY_STOP_POLL_TRIES": "2",
            "FACTORY_STOP_POLL_SECONDS": "0.01",
            "PI_PROVIDER": "openai",
            "PI_MODEL": "test-model",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ------------------------------------------------------------ helpers --

    def _turn(
        self,
        key: str = KEY,
        state: str = "active",
        run_id: str | None = "run-7",
        stage: str = "scoping",
        note: str = "",
        argv: bool = True,
    ) -> Path:
        turn = self.state / "turns" / key
        turn.mkdir(parents=True)
        receipt = {"state": state, "submissionKey": key, "stage": stage}
        if run_id:
            receipt["runId"] = run_id
        if note:
            receipt["note"] = note
        (turn / "receipt.json").write_text(json.dumps(receipt))
        if argv:
            (turn / "zeroshot.argv0").write_bytes(
                b"run\0--submission-key\0" + key.encode() + b"\0"
            )
        return turn

    def _verb(
        self, verb: str, *args: str, stdin: str | None = None, **extra_env: str
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", IMPL, verb, *args],
            input=stdin,
            capture_output=True,
            text=True,
            env={**self.env, **extra_env},
            check=False,
        )

    def _observe(self, turn: Path, **env) -> dict:
        p = self._verb("turn-observe", str(turn), **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)  # stdout is pure contract

    def _status_file(self, terminal: dict) -> str:
        f = Path(self.tmp.name) / "status.json"
        f.write_text(
            json.dumps({"status": {"phase": "finished", "terminalResult": terminal}})
        )
        return str(f)


class TurnObserveShapeTest(TurnContractHarness):
    """The observation family: keysets, phase vocabulary, sparse absence."""

    def test_absent_observation_is_minimal(self):
        turn = self.state / "turns" / KEY  # never created — no receipt
        obs = self._observe(turn)
        self.assertEqual(
            set(obs),
            {"contract", "phase", "turnDir", "observedAt"},
            f"the absent observation must be minimal: {sorted(obs)}",
        )
        self.assertEqual(obs["phase"], "absent")
        self.assertEqual(obs["contract"], "factory.turn/v1")
        self.assertTrue(obs["observedAt"].endswith("Z"))

    def test_active_observation_is_sparse(self):
        turn = self._turn(note="submission issued; awaiting run id")
        obs = self._observe(turn, ZS_STATUS="live")
        self.assertEqual(obs["phase"], "active")
        self.assertEqual(obs["runId"], "run-7")
        self.assertEqual(obs["submissionKey"], KEY)
        self.assertEqual(obs["stage"], "scoping")
        self.assertEqual(obs["note"], "submission issued; awaiting run id")
        # Sparse-by-absence: a live run has no output/terminal truth to ask
        # after, and no uncertainty arose — the keys are absent, never null.
        for absent in ("output", "terminal", "uncertainty"):
            self.assertNotIn(absent, obs, f"{absent} must be absent, not null")
        self.assertNotIn("state", obs)
        self.assertTrue(obs["observedAt"].endswith("Z"))

    def test_terminal_success_carries_output_and_terminal(self):
        turn = self._turn()
        sf = self._status_file(
            {
                "status": "succeeded",
                "output": {"body": "revised", "comment": "a question"},
            }
        )
        obs = self._observe(turn, ZS_STATUS_FILE=sf)
        self.assertEqual(obs["phase"], "terminal")
        self.assertEqual(obs["output"], {"body": "revised", "comment": "a question"})
        self.assertEqual(obs["terminal"], {"status": "succeeded", "ok": True})
        # The receipt's last note at emission time is the terminal write.
        self.assertEqual(obs["note"], "terminal: succeeded")
        self.assertNotIn("uncertainty", obs)

    def test_terminal_failure_output_is_null_not_absent(self):
        turn = self._turn()
        sf = self._status_file({"status": "crashed"})
        obs = self._observe(turn, ZS_STATUS_FILE=sf)
        self.assertEqual(obs["phase"], "failed")
        self.assertEqual(obs["terminal"], {"status": "crashed", "ok": False})
        # The run finished — the output question is meaningful and its
        # definite answer is negative: null, never a missing key.
        self.assertIn("output", obs)
        self.assertIsNone(obs["output"])

    def test_unusable_output_flags_uncertainty(self):
        turn = self._turn()
        sf = self._status_file({"status": "succeeded"})  # no typed output
        obs = self._observe(turn, ZS_STATUS_FILE=sf)
        self.assertEqual(obs["phase"], "failed")
        self.assertEqual(obs["terminal"], {"status": "succeeded", "ok": False})
        self.assertIsNone(obs["output"])
        kinds = [u["kind"] for u in obs["uncertainty"]]
        self.assertEqual(kinds, ["output-unusable"])

    def test_observation_failure_is_unknown_with_uncertainty(self):
        turn = self._turn()
        obs = self._observe(turn, ZS_STATUS="fail")
        self.assertEqual(obs["phase"], "unknown")
        self.assertEqual(obs["runId"], "run-7")
        kinds = [u["kind"] for u in obs["uncertainty"]]
        self.assertEqual(kinds, ["observation-failed"])
        for absent in ("output", "terminal"):
            self.assertNotIn(absent, obs)

    def test_prebind_without_frozen_submission(self):
        turn = self._turn(state="validated", run_id=None, argv=False)
        obs = self._observe(turn)
        self.assertEqual(obs["phase"], "submitting")
        # Nothing bound: runId is present as null — a definite negative.
        self.assertIn("runId", obs)
        self.assertIsNone(obs["runId"])
        kinds = [u["kind"] for u in obs["uncertainty"]]
        self.assertEqual(kinds, ["submit-outcome-unknown"])
        self.assertNotIn("state", obs)

    def test_failed_receipt_projects_failed(self):
        turn = self._turn(state="failed", run_id=None)
        obs = self._observe(turn)
        self.assertEqual(obs["phase"], "failed")
        # A pre-bind receipt failure never saw a run finish — the terminal
        # question is meaningless, so both keys stay absent.
        for absent in ("output", "terminal"):
            self.assertNotIn(absent, obs)


class TurnDispatchShapeTest(TurnContractHarness):
    """Dispatch results: the renamed lifecycle field, the projection, and
    the action fields redriven/notes."""

    def _dispatch(self, key: str = KEY, **env) -> dict:
        p = self._verb("turn", stdin=freeze(key), **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_fresh_dispatch_shape(self):
        out = self._dispatch()
        self.assertEqual(out["contract"], "factory.turn/v1")
        self.assertEqual(out["submissionKey"], KEY)
        self.assertEqual(out["stage"], "scoping")
        self.assertEqual(out["phase"], "active")  # bound honestly at submit time
        self.assertEqual(out["runId"], f"run-{KEY}")
        self.assertIsInstance(out["notes"], list)
        # note is present in every non-absent emission — here the receipt's
        # last note as the submit flow left it; the value is diagnostic
        # text, the presence is the contract.
        self.assertIsInstance(out["note"], str)
        self.assertTrue(out["observedAt"].endswith("Z"))
        # The lifecycle field is phase — the receipt-machine word "state"
        # never appears; a first dispatch is no redrive and no observation.
        for absent in ("state", "redriven", "output", "terminal", "uncertainty"):
            self.assertNotIn(absent, out)

    def test_submitting_dispatch_reports_uncertainty(self):
        # A clean (rc==0) but non-JSON submit reply binds nothing — the
        # fallback token layer is replay-only. That moment IS the origin of
        # submit-outcome-unknown, and the dispatch result says so.
        out = self._dispatch(ZS_RUN_MODE="plainrun")
        self.assertEqual(out["phase"], "submitting")
        self.assertIsNone(out["runId"])
        kinds = [u["kind"] for u in out["uncertainty"]]
        self.assertEqual(kinds, ["submit-outcome-unknown"])

    def test_redrive_shape_and_projection(self):
        self._dispatch()
        out = self._dispatch()  # byte-identical second dispatch: the fast path
        self.assertEqual(out["redriven"], True)
        self.assertEqual(out["phase"], "active")  # the receipt's projection
        # In a redrive the receipt's note is the honest answer — present.
        self.assertIn("note", out)
        self.assertNotIn("state", out)
        self.assertNotIn("notes", out)  # a redrive produces no operator log
        self.assertNotIn("output", out)
        self.assertNotIn("terminal", out)

    def test_redrive_projects_prebind_receipt_as_submitting(self):
        # A hand-crafted pre-bind receipt: the projection maps every
        # pre-bind receipt state onto 'submitting' — never the receipt
        # machine's own words.
        turn = self.state / "turns" / KEY
        turn.mkdir(parents=True)
        (turn / "input.json").write_text(freeze())
        (turn / "receipt.json").write_text(
            json.dumps({"state": "validated", "submissionKey": KEY, "stage": "scoping"})
        )
        out = self._dispatch()
        self.assertEqual(out["redriven"], True)
        self.assertEqual(out["phase"], "submitting")
        self.assertIsNone(out["runId"])
        self.assertNotIn("state", out)


class TurnStopShapeTest(TurnContractHarness):
    """Stop results are action receipts: stopped/confirmed and identity,
    never lifecycle keys."""

    def test_stop_bound_run_shape(self):
        turn = self._turn()
        p = self._verb("turn-stop", str(turn))
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out["contract"], "factory.turn/v1")
        self.assertEqual(out["stopped"], True)
        # The stub's force-stop lands: the poll positively confirms.
        self.assertEqual(out["confirmed"], True)
        self.assertEqual(out["runId"], "run-7")
        self.assertEqual(out["submissionKey"], KEY)
        self.assertEqual(out["stage"], "scoping")
        self.assertTrue(out["observedAt"].endswith("Z"))
        # An action receipt, not an observation: no lifecycle keys at all.
        for absent in ("phase", "output", "terminal", "state", "uncertainty"):
            self.assertNotIn(absent, out)

    def test_blind_close_shape(self):
        turn = self._turn(state="validated", run_id=None, argv=False)
        p = self._verb("turn-stop", str(turn))
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out["stopped"], False)
        self.assertEqual(out["confirmed"], True)
        # No override here: this path's whole diagnostic IS the receipt
        # write it just landed — one wording, no contradiction.
        self.assertIn("stopped before a run id bound", out["note"])
        self.assertIsNone(out["runId"])
        kinds = [u["kind"] for u in out["uncertainty"]]
        self.assertEqual(kinds, ["submit-outcome-unknown"])
        for absent in ("phase", "output", "terminal", "state"):
            self.assertNotIn(absent, out)


class ValidateInputTest(unittest.TestCase):
    """The control->worker trust boundary, fail-closed: a malformed freeze
    is a coordinator bug and must be refused before any mutation or spend.
    All 56 pre-existing wire tests fed valid freezes; these are the first
    failure-mode pins."""

    def _valid(self) -> dict:
        return json.loads(freeze())

    def test_valid_freeze_passes(self):
        self.assertEqual(validate_input(self._valid())["key"], KEY)

    def test_bad_contract_key_refused(self):
        data = self._valid()
        data["contract"] = "factory.turn-input/v0"
        with self.assertRaises(SystemExit):
            validate_input(data)

    def test_unsafe_key_refused(self):
        for bad in ("../etc", "key with space", "", "x" * 122):
            data = self._valid()
            data["key"] = bad
            with self.assertRaises(SystemExit, msg=f"key {bad!r} accepted"):
                validate_input(data)

    def test_wrong_stage_refused(self):
        data = self._valid()
        data["stage"] = "implementation"
        with self.assertRaises(SystemExit):
            validate_input(data)

    def test_malformed_comments_refused(self):
        for bad in (
            "not-a-list",
            [{"id": "not-an-int", "author": "a", "createdAt": "t", "body": "b"}],
            [{"id": 1, "author": "a", "createdAt": "t"}],  # body missing
        ):
            data = self._valid()
            data["comments"] = bad
            with self.assertRaises(SystemExit, msg=f"comments {bad!r} accepted"):
                validate_input(data)


class BuilderMechanicsTest(unittest.TestCase):
    """The projection mapping and the builder's sparse rules, pinned
    directly — the vocabulary single-points every emission flows through."""

    def test_phase_projection_table(self):
        for pre_bind in ("prepared", "validated", "submitting"):
            self.assertEqual(_phase_projection(pre_bind), "submitting")
        self.assertEqual(_phase_projection("active"), "active")
        self.assertEqual(_phase_projection("terminal"), "terminal")
        self.assertEqual(_phase_projection("failed"), "failed")
        # A state outside the machine — corruption, never a write path —
        # projects to 'unknown', never its own word.
        self.assertEqual(_phase_projection("garbage"), "unknown")
        self.assertEqual(_phase_projection(None), "unknown")

    def test_builder_sparse_rules(self):
        with tempfile.TemporaryDirectory() as td:
            turn = Path(td)
            (turn / "receipt.json").write_text(
                json.dumps({"submissionKey": "k", "stage": "scoping", "note": "n1"})
            )
            out = _emission(turn, {"uncertainty": []})
            # Empty uncertainty is noise, never truth — dropped, not nulled.
            self.assertNotIn("uncertainty", out)
            # runId is receipt truth, present as null when unbound; the note
            # is the receipt's last note at emission time.
            self.assertIsNone(out["runId"])
            self.assertEqual(out["note"], "n1")
            self.assertEqual(out["submissionKey"], "k")
            self.assertEqual(
                {
                    "contract",
                    "turnDir",
                    "submissionKey",
                    "stage",
                    "runId",
                    "note",
                    "observedAt",
                },
                set(out),
            )
            # A verb-owned diagnostic overrides the receipt's note.
            self.assertEqual(_emission(turn, {"note": "stop"})["note"], "stop")
        # No receipt: no identity block at all — the sparse minimum.
        bare = _emission(Path("/nonexistent-turn"), {"phase": "absent"})
        self.assertNotIn("runId", bare)
        self.assertNotIn("submissionKey", bare)
        self.assertNotIn("note", bare)

    def test_absent_emission_is_minimal_even_with_a_receipt(self):
        # The minimality is the contract's, not a consequence of the
        # receipt being missing: even if a dispatch lands its receipt in
        # the microseconds after the verb established absence, the absent
        # observation never contradicts itself with identity keys.
        with tempfile.TemporaryDirectory() as td:
            turn = Path(td)
            (turn / "receipt.json").write_text(
                json.dumps({"submissionKey": "k", "stage": "scoping", "runId": "r"})
            )
            out = _emission(turn, {"phase": "absent"})
        self.assertEqual(set(out), {"contract", "turnDir", "phase", "observedAt"})
        # Non-empty uncertainty surfaces.
        u = [{"kind": "k", "message": "m"}]
        self.assertEqual(
            _emission(Path("/nonexistent-turn"), {"uncertainty": u})["uncertainty"], u
        )


if __name__ == "__main__":
    unittest.main()
