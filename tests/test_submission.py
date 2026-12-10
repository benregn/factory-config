"""Direct in-process tests for the worker submission chassis.

The chassis is a module boundary, so these tests drive it as one: no worker
verb, no ssh, no coordinator — a fake zeroshot executable on PATH and real
receipt directories in tmp. The wire suites keep end-to-end coverage; this
suite pins the primitives the two verbs now share."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.worker.submission import (
    extract_run_id,
    receipt_init,
    replay_bind,
    stop_confirm,
)

FAKE_ZEROSHOT = r"""#!/usr/bin/env bash
set -uo pipefail
key=""
prev=""
for a in "$@"; do
  if [ "$prev" = "--submission-key" ]; then key="$a"; fi
  prev="$a"
done
case "$1" in
  run)
    mkdir -p "$ZS_DB"
    case "${ZS_RUN_MODE:-}" in
      conflict)
        echo 'submission key already identifies a different admitted run (11111111-2222-3333-4444-555555555555)' >&2
        exit 1 ;;
      failjson)
        echo '{"runId":"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}' >&2
        exit 1 ;;
      fail)
        echo "${ZS_RUN_ERROR:-replay refused}" >&2
        exit 1 ;;
    esac
    if [ -f "$ZS_DB/$key" ]; then
      cat "$ZS_DB/$key"
    else
      printf '{"runId":"run-%s"}\n' "$key" | tee "$ZS_DB/$key"
    fi
    ;;
  status)
    echo "$2" >> "$ZS_STATUS_LOG"
    terminal=0
    [ "${ZS_STATUS:-live}" = "terminal" ] && terminal=1
    if [ -n "${ZS_TERMINAL_AFTER:-}" ]; then
      count_file="$ZS_DB/.status-count"
      n="$(cat "$count_file" 2>/dev/null || echo 0)"
      n=$((n + 1))
      echo "$n" > "$count_file"
      [ "$n" -ge "$ZS_TERMINAL_AFTER" ] && terminal=1
    fi
    if [ "$terminal" = 1 ]; then
      echo '{"status":{"phase":"finished","terminalResult":{"status":"stopped"}}}'
    else
      echo '{"status":{"phase":"running","activeExecutions":[]}}'
    fi
    ;;
  *) echo "unhandled $*" >&2; exit 2 ;;
esac
"""


def write_exe(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class SubmissionChassisTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = os.environ.copy()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.zsdb = root / "zsdb"
        self.zsdb.mkdir()
        self.status_log = root / "status.log"
        bins = root / "bin"
        bins.mkdir()
        write_exe(bins / "zeroshot", FAKE_ZEROSHOT)

        os.environ["PATH"] = f"{bins}:{self._saved_env['PATH']}"
        os.environ["ZS_DB"] = str(self.zsdb)
        os.environ["ZS_STATUS_LOG"] = str(self.status_log)
        os.environ.pop("ZS_STATUS", None)
        os.environ.pop("ZS_TERMINAL_AFTER", None)
        os.environ.pop("FACTORY_REPLAY_BUDGET", None)
        os.environ.pop("FACTORY_STOP_POLL_TRIES", None)
        os.environ.pop("FACTORY_STOP_POLL_SECONDS", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved_env)
        self.tmp.cleanup()

    def child_env(self, **overrides: str) -> dict[str, str]:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": self.tmp.name,
            "ZS_DB": str(self.zsdb),
            "ZS_STATUS_LOG": str(self.status_log),
        }
        env.update(overrides)
        return env

    def receipt_dir(
        self, key: str = "sub", state: str = "submitting", *, argv: bool = True
    ) -> Path:
        d = Path(self.tmp.name) / key
        d.mkdir()
        (d / "receipt.json").write_text(
            json.dumps({"state": state, "submissionKey": key})
        )
        if argv:
            (d / "zeroshot.argv0").write_bytes(
                b"run\0--submission-key\0" + key.encode() + b"\0"
            )
        return d

    @staticmethod
    def receipt(d: Path) -> dict:
        return json.loads((d / "receipt.json").read_text())

    # -------------------------------------------------------- extraction ---

    def test_extract_run_id_json_run_id_and_id_layers(self):
        self.assertEqual(extract_run_id('{"runId":"run-json-1"}'), "run-json-1")
        self.assertEqual(extract_run_id('{"id":"run-json-2"}'), "run-json-2")

    def test_extract_run_id_uuid_layer_from_noisy_output(self):
        rid = "123e4567-e89b-42d3-a456-426614174000"
        self.assertEqual(extract_run_id(f"submit admitted\nrun {rid}\n"), rid)

    def test_extract_run_id_fallback_layer_and_no_match(self):
        self.assertEqual(extract_run_id("admitted as run_ab12\n"), "run_ab12")
        self.assertEqual(extract_run_id("admitted as run-xy\n"), "run-xy")
        self.assertEqual(extract_run_id("no run identity here"), "")

    def test_extract_run_id_fallback_can_be_reserved_for_replay(self):
        self.assertEqual(
            extract_run_id("admitted as run-foo-bar\n", allow_fallback=False), ""
        )
        rid = "123e4567-e89b-42d3-a456-426614174000"
        self.assertEqual(extract_run_id(f"run {rid}\n", allow_fallback=False), rid)
        self.assertEqual(
            extract_run_id('{"runId":"run-json"}', allow_fallback=False), "run-json"
        )

    # ------------------------------------------------------- replay bind ---

    def test_replay_binds_original_run_id_by_submission_key_dedup(self):
        key = "dedup"
        d = self.receipt_dir(key)
        (self.zsdb / key).write_text('{"runId":"run-original-7"}\n')
        bound: list[str] = []
        uncertainty: list[dict[str, str]] = []

        rid = replay_bind(
            d,
            env=self.child_env(),
            uncertainty=uncertainty,
            on_bind=bound.append,
        )

        self.assertEqual(rid, "run-original-7")
        self.assertEqual(bound, [rid])
        self.assertEqual(uncertainty, [])
        receipt = self.receipt(d)
        self.assertEqual(receipt["state"], "active")
        self.assertEqual(receipt["runId"], rid)
        self.assertEqual(
            receipt["note"], "run reconciled by replaying frozen submission"
        )

    def test_replay_admits_when_original_submit_never_landed(self):
        key = "fresh"
        d = self.receipt_dir(key)
        uncertainty: list[dict[str, str]] = []

        rid = replay_bind(d, env=self.child_env(), uncertainty=uncertainty)

        self.assertEqual(rid, f"run-{key}")
        self.assertEqual(
            json.loads((self.zsdb / key).read_text()), {"runId": f"run-{key}"}
        )
        self.assertEqual(self.receipt(d)["runId"], rid)

    def test_failed_replay_never_binds_a_conflict_id_from_error_output(self):
        d = self.receipt_dir("conflict")
        uncertainty: list[dict[str, str]] = []

        rid = replay_bind(
            d,
            env=self.child_env(ZS_RUN_MODE="conflict"),
            uncertainty=uncertainty,
        )

        self.assertEqual(rid, "")
        receipt = self.receipt(d)
        self.assertEqual(receipt["state"], "submitting")
        self.assertEqual(receipt["replayAttempts"], 1)
        self.assertNotIn("runId", receipt)
        self.assertEqual(
            receipt["note"],
            "submit replay left no run id (rc=1); inspect replay.out (attempt 1/5)",
        )
        self.assertIn(
            "11111111-2222-3333-4444-555555555555",
            (d / "replay.out").read_text(),
        )
        self.assertEqual(
            uncertainty,
            [
                {
                    "kind": "submit-outcome-unknown",
                    "message": "submit replay left no run id (rc=1)",
                }
            ],
        )

    def test_failed_replay_never_binds_even_clean_shaped_json(self):
        d = self.receipt_dir("failjson")
        uncertainty: list[dict[str, str]] = []

        rid = replay_bind(
            d,
            env=self.child_env(ZS_RUN_MODE="failjson"),
            uncertainty=uncertainty,
        )

        self.assertEqual(rid, "")
        self.assertNotIn("runId", self.receipt(d))

    def test_replay_attempts_increment_from_the_durable_receipt(self):
        # Attempts survive the short-lived verb processes: a receipt that
        # already carries two failures lands its third on the next replay.
        d = self.receipt_dir("durable-attempts")
        receipt = self.receipt(d)
        receipt["replayAttempts"] = 2
        (d / "receipt.json").write_text(json.dumps(receipt))
        uncertainty: list[dict[str, str]] = []

        rid = replay_bind(
            d,
            env=self.child_env(ZS_RUN_MODE="fail"),
            uncertainty=uncertainty,
        )

        self.assertEqual(rid, "")
        self.assertEqual(self.receipt(d)["replayAttempts"], 3)

    def test_replay_budget_reads_at_call_time_and_exhaustion_lands_failed(self):
        d = self.receipt_dir("budget")
        uncertainty: list[dict[str, str]] = []
        env = self.child_env(
            ZS_RUN_MODE="fail", ZS_RUN_ERROR="replay refused deterministically"
        )

        rid = replay_bind(d, env=env, uncertainty=uncertainty)
        self.assertEqual(rid, "")
        self.assertEqual(self.receipt(d)["state"], "submitting")
        self.assertEqual(self.receipt(d)["replayAttempts"], 1)

        os.environ["FACTORY_REPLAY_BUDGET"] = "2"
        rid = replay_bind(d, env=env, uncertainty=uncertainty)

        self.assertEqual(rid, "")
        receipt = self.receipt(d)
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["replayAttempts"], 2)
        self.assertEqual(
            receipt["note"],
            "submit replay failed 2x, giving up: replay refused deterministically",
        )

    def test_missing_frozen_submission_is_uncertainty_not_an_attempt(self):
        d = self.receipt_dir("missing", argv=False)
        uncertainty: list[dict[str, str]] = []

        rid = replay_bind(d, env=self.child_env(), uncertainty=uncertainty)

        self.assertEqual(rid, "")
        receipt = self.receipt(d)
        self.assertEqual(receipt["state"], "submitting")
        self.assertNotIn("replayAttempts", receipt)
        self.assertFalse((d / "replay.out").exists())
        self.assertEqual(
            uncertainty,
            [
                {
                    "kind": "submit-outcome-unknown",
                    "message": "no frozen submission (zeroshot.argv0) to replay",
                }
            ],
        )

    # ------------------------------------------------------- stop confirm ---

    def test_stop_confirm_is_check_first_for_an_already_terminal_run(self):
        os.environ["FACTORY_STOP_POLL_TRIES"] = "1"
        os.environ["FACTORY_STOP_POLL_SECONDS"] = "5"
        os.environ["ZS_STATUS"] = "terminal"

        with patch(
            "factory.worker.submission.time.sleep",
            side_effect=AssertionError("slept before the terminal check"),
        ):
            confirmed = stop_confirm("run-7", default_tries=7, default_seconds=3)

        self.assertTrue(confirmed)
        self.assertEqual(self.status_log.read_text().splitlines(), ["run-7"])

    def test_stop_confirm_slow_death_confirms_when_terminal_arrives(self):
        os.environ["FACTORY_STOP_POLL_TRIES"] = "4"
        os.environ["FACTORY_STOP_POLL_SECONDS"] = "0.01"
        os.environ["ZS_TERMINAL_AFTER"] = "3"

        sleeps: list[float] = []
        with patch(
            "factory.worker.submission.time.sleep",
            side_effect=sleeps.append,
        ):
            confirmed = stop_confirm("run-slow", default_tries=7, default_seconds=3)

        self.assertTrue(confirmed)
        self.assertEqual(sleeps, [0.01, 0.01])
        self.assertEqual(
            self.status_log.read_text().splitlines(),
            ["run-slow", "run-slow", "run-slow"],
        )

    def test_stop_confirm_checks_once_more_on_the_window_boundary(self):
        os.environ["FACTORY_STOP_POLL_TRIES"] = "3"
        os.environ["FACTORY_STOP_POLL_SECONDS"] = "0.01"
        os.environ["ZS_TERMINAL_AFTER"] = "4"

        sleeps: list[float] = []
        with patch(
            "factory.worker.submission.time.sleep",
            side_effect=sleeps.append,
        ):
            confirmed = stop_confirm("run-edge", default_tries=7, default_seconds=3)

        self.assertTrue(confirmed)
        self.assertEqual(sleeps, [0.01, 0.01, 0.01])
        self.assertEqual(
            self.status_log.read_text().splitlines(),
            ["run-edge", "run-edge", "run-edge", "run-edge"],
        )

    def test_stop_confirm_reads_unified_env_and_bounds_a_live_run(self):
        os.environ["FACTORY_STOP_POLL_TRIES"] = "3"
        os.environ["FACTORY_STOP_POLL_SECONDS"] = "0.01"
        os.environ["ZS_STATUS"] = "live"

        sleeps: list[float] = []
        with patch(
            "factory.worker.submission.time.sleep",
            side_effect=sleeps.append,
        ):
            confirmed = stop_confirm("run-live", default_tries=7, default_seconds=3)

        self.assertFalse(confirmed)
        self.assertEqual(sleeps, [0.01, 0.01, 0.01])
        self.assertEqual(
            self.status_log.read_text().splitlines(),
            ["run-live", "run-live", "run-live", "run-live"],
        )

    # ------------------------------------------------------------ receipts ---

    def test_receipt_init_base_shape_and_caller_extras(self):
        d = Path(self.tmp.name) / "init"
        d.mkdir()

        receipt_init(d, "sub-key", stage="planning", issueNumber=7)

        receipt = self.receipt(d)
        self.assertEqual(receipt["state"], "prepared")
        self.assertEqual(receipt["submissionKey"], "sub-key")
        self.assertEqual(receipt["stage"], "planning")
        self.assertEqual(receipt["issueNumber"], 7)
        self.assertEqual(receipt["createdAt"], receipt["updatedAt"])
        self.assertTrue(receipt["createdAt"].endswith("Z"))


if __name__ == "__main__":
    unittest.main()
