#!/usr/bin/env python3
"""Stub-worker tests for coordinator.py — no real ssh/gh/GitHub/model calls.

The stubs emulate the worker contract: a fake remote FS under $REMOTE_ROOT/home,
receipt/meta files at the same paths bin/factory uses, and `factory` verbs that
write the same receipt states. $STUB_FAIL injects failures; $SSH_LOG/$GH_LOG
record every invocation argv for assertions.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_support import *
from worker_test_stubs import FAKE_GH_DONE, FAKE_ZEROSHOT


class FactoryStatusReplayTest(unittest.TestCase):
    """bin/factory status against a real script + dedup-emulating stub
    zeroshot: the supported lost-submit recovery replays the frozen
    zeroshot.argv0 — an admitted run returns its ORIGINAL run id, an
    unadmitted one starts now, and exactly one run exists per key."""

    def setUp(self) -> None:
        if not all(shutil.which(t) for t in ("jq", "bash")):
            self.skipTest("jq/bash not on PATH")
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.zsdb = root / "zsdb"
        self.zsdb.mkdir()
        bins = root / "bin"
        bins.mkdir()
        self.zs = write_exe(bins / "zeroshot", FAKE_ZEROSHOT)
        write_exe(bins / "gh", FAKE_GH_DONE)
        (self.state / "secrets").mkdir(parents=True)
        (self.state / "secrets/github-token").write_text("fake-token")
        self.env = {
            "PATH": f"{bins}:{os.environ['PATH']}",
            "PYTHONPATH": str(Path(__file__).parent.parent),
            "HOME": os.environ["HOME"],
            "FACTORY_STATE_DIR": str(self.state),
            "FACTORY_HOME": str(root / "home"),
            "ZS_DB": str(self.zsdb),
        }
        self.factory = Path(__file__).parent.parent / "bin" / "factory"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _job(self, name: str, state: str, *, argv: bool = True) -> Path:
        j = self.state / "jobs" / name
        j.mkdir(parents=True)
        (j / "receipt.json").write_text(
            json.dumps({"state": state, "submissionKey": name})
        )
        (j / "meta.json").write_text(
            json.dumps({"issue": {"url": "u"}, "baseSha": "abc", "featureBranch": "b"})
        )
        if argv:
            (j / "zeroshot.argv0").write_bytes(
                b"run\0--title\0x\0--submission-key\0" + name.encode() + b"\0"
            )
        return j

    def _status(self, job_dir: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.factory), "status", str(job_dir)],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )

    def test_replay_starts_run_when_submit_never_landed(self):
        job = self._job("o-r-issue-5-a1", "submitting")
        p = self._status(job)
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")
        self.assertEqual(receipt["runId"], "run-o-r-issue-5-a1")

    def test_replay_recovers_original_run_id_via_dedup(self):
        job = self._job("o-r-issue-9-a2", "submitting")
        # The original submit DID land; the reply was lost. The replay hits
        # zeroshot's key dedup and must return the ORIGINAL id — no new run.
        (self.zsdb / "o-r-issue-9-a2").write_text('{"runId":"ORIGINAL-777"}')
        p = self._status(job)
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")
        self.assertEqual(receipt["runId"], "ORIGINAL-777")

    def test_replay_conflict_with_run_id_stays_submitting(self):
        # The executor's SubmissionConflict diagnostic QUOTES the existing
        # run id — a nonzero replay must never hand that id to the receipt,
        # or status/stop would aim at someone else's run.
        job = self._job("o-r-issue-5-a2", "submitting")
        p = self._verb("status", job, ZS_RUN_MODE="conflict")
        self.assertEqual(p.returncode, 2)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "submitting")
        self.assertNotIn("11111111-2222-3333-4444-555555555555", json.dumps(receipt))

    def test_replay_failure_with_uuid_does_not_bind(self):
        # Any failed replay leaves the receipt untouched — no run id may be
        # harvested out of error text.
        job = self._job("o-r-issue-6-a2", "submitting")
        p = self._verb("status", job, ZS_RUN_MODE="failuuid")
        self.assertEqual(p.returncode, 2)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "submitting")
        self.assertNotIn("runId", receipt)

    def test_prepared_receipt_aborts_safely(self):
        job = self._job("o-r-issue-3-a1", "prepared", argv=False)
        p = self._status(job)
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "aborted")

    def test_failed_receipt_is_left_terminal(self):
        # Regression: a no-run-id 'failed' receipt used to be rewritten into
        # a silent 'aborted' on the next observation, eating the recorded
        # error. It is terminal truth — nothing admitted, nothing in flight
        # — and must survive observation exactly as recorded.
        job = self._job("o-r-issue-2-a1", "failed", argv=False)
        receipt = json.loads((job / "receipt.json").read_text())
        receipt["note"] = "validate-only failed"
        (job / "receipt.json").write_text(json.dumps(receipt))
        p = self._status(job)
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt.get("note"), "validate-only failed")

    def test_replay_budget_exhaustion_fails_terminally(self):
        # A deterministically failing replay (the executor refuses the
        # frozen submission every time — bad forge, dead credential) must
        # not loop until the stop deadline: after the budget the receipt is
        # terminally failed, the note carries the executor's own error, and
        # later observations never rewrite the verdict.
        job = self._job("o-r-issue-5-a9", "submitting")
        for _ in range(4):
            p = self._verb("status", job, ZS_RUN_MODE="failuuid")
            self.assertEqual(p.returncode, 2)
            receipt = json.loads((job / "receipt.json").read_text())
            self.assertEqual(receipt["state"], "submitting")
        p = self._verb("status", job, ZS_RUN_MODE="failuuid")
        self.assertEqual(p.returncode, 0, p.stderr)  # conclusive terminal
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt.get("replayAttempts"), 5)
        self.assertIn("giving up", receipt.get("note", ""))
        self.assertIn("transport exploded", receipt.get("note", ""))
        # Once failed, further observation leaves the verdict untouched.
        p = self._verb("status", job, ZS_RUN_MODE="failuuid")
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "failed")

    def test_replay_budget_env_override(self):
        job = self._job("o-r-issue-5-a8", "submitting")
        for expected in ("submitting", "failed"):
            _p = self._verb(
                "status", job, ZS_RUN_MODE="failuuid", FACTORY_REPLAY_BUDGET="2"
            )
            receipt = json.loads((job / "receipt.json").read_text())
            self.assertEqual(receipt["state"], expected)

    def test_replay_budget_resets_on_success(self):
        # Failing replays count up — but a replay that finally lands the
        # run ends the machine regardless of how close the budget was.
        job = self._job("o-r-issue-5-a7", "submitting")
        for _ in range(4):
            self._verb("status", job, ZS_RUN_MODE="failuuid")
        p = self._verb("status", job)  # clean run: the stub admits it
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")
        self.assertEqual(receipt["runId"], "run-o-r-issue-5-a7")

    def test_non_github_host_fails_loudly(self):
        # GH_HOST=<proxy> was the sound-shelf#169 wedge: the frozen submit
        # targeted a repo-scoped forge zeroshot's GHE version probe cannot
        # interrogate, so every replay failed before admission — forever.
        # load_config must now refuse the configuration before any verb runs.
        job = self._job("o-r-issue-5-a6", "submitting")
        p = self._verb(
            "status",
            job,
            GH_HOST="github.int.example.com",
            FACTORY_CONFIG=str(Path(self.tmp.name) / "no-config"),
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("unsupported", p.stderr)
        self.assertIn("github.int.example.com", p.stderr)
        # The receipt was never touched — the refusal precedes all work.
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "submitting")
        self.assertNotIn("replayAttempts", receipt)

    def test_submitting_without_argv0_stays_put(self):
        job = self._job("o-r-issue-4-a1", "submitting", argv=False)
        p = self._status(job)
        self.assertEqual(p.returncode, 2)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "submitting")

    def _active_job(self, name: str, run_id: str) -> Path:
        job = self._job(name, "active")
        (job / "receipt.json").write_text(
            json.dumps({"state": "active", "runId": run_id, "submissionKey": name})
        )
        return job

    def _verb(self, verb: str, job_dir: Path, *flags: str, **extra_env: str):
        env = {**self.env, **extra_env}
        return subprocess.run(
            ["bash", str(self.factory), verb, str(job_dir), *flags],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_terminal_persists_without_lock(self):
        # A positively observed terminal run lands on the receipt even when
        # no run lock exists — the lock only gates clearing itself.
        job = self._active_job("o-r-issue-6-a1", "run-6")
        p = self._verb("status", job, ZS_STATUS="terminal")
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "terminal")

    def test_status_observation_failure_preserves_uncertainty(self):
        # A failed status call must not write anything: the job stays 'active'
        # and the caller gets an honest nonzero result, not a bogus report.
        job = self._active_job("o-r-issue-7-a1", "run-7")
        p = self._verb("status", job, ZS_STATUS="fail")
        self.assertEqual(p.returncode, 2)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")

    def test_stop_unconfirmed_returns_nonzero(self):
        # force-stop accepted, run still live (the stub controller never
        # reports it stopped): stop must NOT return 0 — a caller treating 0
        # as "stopped" would release a still-spending run.
        job = self._active_job("o-r-issue-8-a1", "run-8")
        p = self._verb(
            "stop",
            job,
            ZS_STATUS="live",
            ZS_STOP_LANDS="0",
            FACTORY_STOP_POLL_TRIES="2",
            FACTORY_STOP_POLL_SECONDS="0.1",
        )
        self.assertEqual(p.returncode, 2)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")

    def test_done_refuses_resume_successor(self):
        # status.workspaceRecovery.resumedFrom means the recorded run is a
        # successor: the sweep must prove the WHOLE chain terminal. With an
        # empty `zeroshot list` the predecessor is unaccounted for, so
        # `done` fails closed instead of sweeping blind.
        job = self._active_job("o-r-issue-7-a3", "run-7")
        p = self._verb("done", job, ZS_STATUS="resumed")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("orig-run-1", p.stderr)
        self.assertTrue((job / "receipt.json").exists())  # nothing swept

    def test_done_refuses_parent_with_successor(self):
        # workspaceRecovery.successorRunId means a child run was admitted
        # against this workspace. The parent being terminal proves nothing
        # about the child — absent from `zeroshot list`, the child is
        # unaccounted for and `done` must refuse on this direction too.
        job = self._active_job("o-r-issue-7-a4", "run-parent")
        p = self._verb("done", job, ZS_STATUS="succeeded")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("run-child-1", p.stderr)
        self.assertTrue((job / "receipt.json").exists())  # nothing swept

    def _done_job(self, name: str, run_id: str, branch: str) -> Path:
        job = self._active_job(name, run_id)
        (job / "receipt.json").write_text(
            json.dumps({"state": "terminal", "runId": run_id, "submissionKey": name})
        )
        # No deliveryHead: exercises the executor-version fallback exactly as
        # a receipt written before the field existed would.
        (job / "meta.json").write_text(
            json.dumps(
                {
                    "repository": "o/r",
                    "issue": {"number": 7, "url": "u"},
                    "featureBranch": branch,
                }
            )
        )
        return job

    def test_done_v16_binds_working_branch_head(self):
        # zeroshot >=16 local delivery pushes the CHECKED-OUT branch, so the
        # attempt's PR head is featureBranch. `done` must see the linked PR
        # on that head as ours — proving the binding by hitting the OPEN-PR
        # refusal (a non-match would read as "no delivered PR" and sweep).
        job = self._done_job("o-r-issue-7-a5", "run-x", "factory/issue-7-a5")
        p = self._verb(
            "done",
            job,
            "--dry-run",
            "--no-archive",
            ZS_STATUS="terminal",
            FAKE_ZS_VERSION="16.0.0",
            GH_PR_HEAD="factory/issue-7-a5",
            GH_PR_STATE="OPEN",
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("still open", p.stderr + p.stdout)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_v11_does_not_bind_working_branch(self):
        # Under <=15 the delivery head is zeroshot/v2-<sha(run_id)>: a PR on
        # the working branch is not this run's delivery and must neither
        # authorize nor block the sweep.
        job = self._done_job("o-r-issue-7-a5", "run-x", "factory/issue-7-a5")
        p = self._verb(
            "done",
            job,
            "--dry-run",
            "--no-archive",
            ZS_STATUS="terminal",
            FAKE_ZS_VERSION="11.1.0",
            GH_PR_HEAD="factory/issue-7-a5",
            GH_PR_STATE="OPEN",
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("none is this run's", p.stderr + p.stdout)

    def test_done_v16_prefers_recorded_delivery_head(self):
        # When meta.deliveryHead IS present it wins outright — the v2-sha
        # fallback must not override the frozen contract.
        job = self._done_job("o-r-issue-7-a5", "run-x", "factory/other-branch")
        meta = json.loads((job / "meta.json").read_text())
        meta["deliveryHead"] = "factory/issue-7-a5"
        (job / "meta.json").write_text(json.dumps(meta))
        p = self._verb(
            "done",
            job,
            "--dry-run",
            "--no-archive",
            ZS_STATUS="terminal",
            FAKE_ZS_VERSION="11.1.0",
            GH_PR_HEAD="factory/issue-7-a5",
            GH_PR_STATE="OPEN",
        )
        # Even under an 11.x binary the recorded head binds: OPEN -> refuse.
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("still open", p.stderr + p.stdout)

    def test_stop_confirmed_terminal_returns_zero(self):
        job = self._active_job("o-r-issue-9-a1", "run-9")
        p = self._verb(
            "stop",
            job,
            ZS_STATUS="terminal",
            FACTORY_STOP_POLL_TRIES="2",
            FACTORY_STOP_POLL_SECONDS="0.1",
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "terminal")
