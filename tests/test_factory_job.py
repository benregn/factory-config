import json
import subprocess
import sys
import tempfile
import unittest

from factory_job_test_support import *
from worker_test_stubs import FAKE_GH_DONE, FAKE_ZEROSHOT


class FactoryJobContractTest(unittest.TestCase):
    """`factory observe` / `status --json` emit factory.job/v1 on stdout."""

    def test_projection_compatibility_api(self):
        code = (
            "from pathlib import Path; "
            "from factory.worker.job import Ctx, build_observation; "
            "p = Path('/nonexistent'); "
            "print(build_observation(p, Ctx(p))['contract'])"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "factory.job/v1")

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
        write_exe(bins / "gh", FAKE_GH_DONE)
        (self.state / "secrets").mkdir()
        (self.state / "secrets" / "github-token").write_text("fake-token")
        self.env = {
            "PATH": f"{bins}:{os.environ['PATH']}",
            "PYTHONPATH": str(REPO),
            "HOME": str(root / "nohome"),
            "FACTORY_STATE_DIR": str(self.state),
            "FACTORY_WORK_ROOT": str(self.work),
            "ZS_DB": str(self.zsdb),
            "FAKE_ZS_VERSION": "11.1.0",
            "FACTORY_STOP_POLL_TRIES": "3",
            "FACTORY_STOP_POLL_SECONDS": "0.05",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ------------------------------------------------------------ helpers --
    def _job(
        self,
        name: str = "o-r-issue-5-a1",
        state: str = "active",
        run_id: str = "run-7",
        meta: dict | None = None,
        argv: bool = True,
    ) -> Path:
        job = self.state / "jobs" / name
        job.mkdir(parents=True)
        receipt = {"state": state, "submissionKey": name}
        if run_id:
            receipt["runId"] = run_id
        (job / "receipt.json").write_text(json.dumps(receipt))
        (job / "meta.json").write_text(
            json.dumps(
                meta
                or {
                    "repository": "o/r",
                    "issue": {
                        "number": 5,
                        "url": "https://github.com/o/r/issues/5",
                        "title": "t",
                    },
                    "attempt": 1,
                    "featureBranch": "factory/issue-5-a1",
                    "baseBranch": "main",
                    "baseSha": "deadbeef",
                    "workspace": str(self.work / "r-issue-5-a1"),
                    "submissionKey": name,
                    "createdAt": "2024-06-01T12:00:00Z",
                    "stopDeadlineMinutesFromSubmit": 45,
                }
            )
        )
        if argv:
            (job / "zeroshot.argv0").write_bytes(
                b"run\0--submission-key\0" + name.encode() + b"\0"
            )
        return job

    def _verb(
        self, verb: str, *args: str, **extra_env: str
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", IMPL, verb, *args],
            capture_output=True,
            text=True,
            env={**self.env, **extra_env},
            check=False,
        )

    def _observe(self, job: Path, **env) -> dict:
        p = self._verb("observe", str(job), **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)  # stdout is pure contract

    # ---------------------------------------------------------------- tests --
    def test_observe_stdout_is_pure_contract(self):
        job = self._job()
        obs = self._observe(job, ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertEqual(obs["contract"], "factory.job/v1")
        self.assertEqual(obs["jobId"], "o-r-issue-5-a1")
        self.assertEqual(obs["submissionKey"], "o-r-issue-5-a1")
        self.assertEqual(obs["phase"], "active")
        self.assertEqual(obs["runId"], "run-7")
        # Human-render lines must never reach stdout — PASS/note went to
        # stderr so the contract is the only stdout payload.
        self.assertTrue(obs["observedAt"].endswith("Z"))
        self.assertNotIn(
            "PASS",
            ((FIXTURES and obs) and obs.get("note")) or "",  # ty: ignore[invalid-argument-type]
        )

    def test_observe_active_run_contract_fields(self):
        job = self._job()
        obs = self._observe(job, ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertEqual(obs["workspace"], str(self.work / "r-issue-5-a1"))
        self.assertEqual(obs["repository"], "o/r")
        self.assertEqual(obs["featureBranch"], "factory/issue-5-a1")
        self.assertEqual(obs["baseSha"], "deadbeef")
        # createdAt + stopDeadlineMinutesFromSubmit, ISO Z.
        self.assertEqual(obs["deadline"], "2024-06-01T12:45:00Z")
        # zs 11: managed v2 delivery head derived from the bound run id.
        self.assertTrue(obs["deliveryHead"].startswith("zeroshot/v2-"))
        self.assertEqual(obs["run"]["phase"], "running")
        self.assertIsNone(obs["terminal"])
        self.assertIsNone(obs["error"])
        self.assertEqual(obs["uncertainty"], [])

    def test_observe_terminal_succeeded_is_ok_and_pr_reported(self):
        job = self._job()
        obs = self._observe(job, ZS_STATUS_FILE=str(fixture("terminal-succeeded.json")))
        self.assertEqual(obs["phase"], "terminal")
        self.assertEqual(obs["terminal"]["status"], "succeeded")
        self.assertTrue(obs["terminal"]["ok"])
        self.assertEqual(obs["pr"]["number"], 42)
        self.assertEqual(obs["pr"]["source"], "status")
        self.assertFalse(obs["pr"]["verified"])
        self.assertEqual(obs["run"]["phase"], "finished")
        # The positive terminal observation landed on the receipt.
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "terminal")

    def test_observe_terminal_stopped_is_not_ok(self):
        job = self._job()
        obs = self._observe(job, ZS_STATUS_FILE=str(fixture("terminal-stopped.json")))
        self.assertEqual(obs["phase"], "terminal")
        self.assertEqual(obs["terminal"]["status"], "stopped")
        self.assertFalse(obs["terminal"]["ok"])
        self.assertIn("force-stop", obs["terminal"]["note"])

    def test_observe_resume_lineage_is_uncertain(self):
        for i, (name, key) in enumerate(
            (("resumed-from.json", "orig-run-1"), ("has-successor.json", "run-child-1"))
        ):
            job = self._job(name=f"o-r-issue-9-a{i}", run_id="run-9")
            obs = self._observe(job, ZS_STATUS_FILE=str(fixture(name)))
            kinds = [u["kind"] for u in obs["uncertainty"]]
            self.assertIn("resume-lineage", kinds)
            self.assertIn(key, json.dumps(obs["uncertainty"]))
            self.assertTrue(obs["terminal"]["ok"])

    def test_observe_submitting_replays_frozen_submission(self):
        job = self._job(state="submitting", run_id="")
        obs = self._observe(job)
        # The replay ran the EXACT frozen argv0; the stub admitted a fresh
        # run under the key -> active with the bound run id.
        self.assertEqual(obs["phase"], "active")
        self.assertEqual(obs["runId"], "run-o-r-issue-5-a1")
        self.assertNotIn(
            "submit-outcome-unknown", [u["kind"] for u in obs["uncertainty"]]
        )

    def test_replay_scrubs_ambient_static_tokens(self):
        # A lost-submit replay binds ZEROSHOT_GITHUB_TOKEN_FILE and must not
        # inherit ambient GH_TOKEN/GITHUB_TOKEN — a static value would shadow
        # the renewable token file. The poisoned values here must be absent
        # from the replayed process's environment, not merely overlaid.
        job = self._job(state="submitting", run_id="")
        env_log = Path(self.tmp.name) / "replay.env"
        obs = self._observe(
            job,
            ZS_RUN_ENV_LOG=str(env_log),
            GH_TOKEN="poisoned-ambient",
            GITHUB_TOKEN="poisoned-ambient-2",
        )
        self.assertEqual(obs["runId"], "run-o-r-issue-5-a1")
        replay_env = dict(
            line.split("=", 1)
            for line in env_log.read_text().splitlines()
            if "=" in line
        )
        self.assertNotIn("GH_TOKEN", replay_env)
        self.assertNotIn("GITHUB_TOKEN", replay_env)
        self.assertEqual(
            replay_env.get("ZEROSHOT_GITHUB_TOKEN_FILE"),
            str(self.state / "secrets" / "github-token"),
        )

    def test_observe_submitting_without_argv0_stays_uncertain(self):
        job = self._job(state="submitting", run_id="", argv=False)
        obs = self._observe(job)
        self.assertEqual(obs["phase"], "submitting")
        self.assertIsNone(obs["runId"])
        kinds = [u["kind"] for u in obs["uncertainty"]]
        self.assertIn("submit-outcome-unknown", kinds)

    def test_observe_malformed_status_is_inconclusive(self):
        # A zero-exit status with an unreadable payload is observation-failed
        # — the run may be terminal — never a confident "live".
        job = self._job()
        obs = self._observe(job, ZS_STATUS_FILE=str(fixture("malformed.txt")))
        self.assertEqual(obs["phase"], "active")  # receipt untouched
        self.assertIsNone(obs["run"])
        kinds = [u["kind"] for u in obs["uncertainty"]]
        self.assertIn("observation-failed", kinds)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")
        # The human verb reports inconclusive (rc 2), not success.
        p = self._verb("status", str(job), ZS_STATUS_FILE=str(fixture("malformed.txt")))
        self.assertEqual(p.returncode, 2)

    def test_observe_meta_unreadable_is_uncertain_not_invented(self):
        job = self._job()
        (job / "meta.json").unlink()
        obs = self._observe(job)
        kinds = [u["kind"] for u in obs["uncertainty"]]
        self.assertIn("meta-unreadable", kinds)
        # No invented fallbacks: frozen fields are null, not guessed.
        self.assertIsNone(obs["workspace"])
        self.assertIsNone(obs["deadline"])

    def test_observe_v16_delivery_head_is_feature_branch(self):
        job = self._job()
        obs = self._observe(job, FAKE_ZS_VERSION="16.0.0")
        self.assertEqual(obs["deliveryHead"], "factory/issue-5-a1")

    def test_observe_recorded_delivery_head_wins(self):
        job = self._job(
            meta={
                "repository": "o/r",
                "featureBranch": "factory/other",
                "deliveryHead": "factory/issue-5-a1",
                "createdAt": "2024-06-01T12:00:00Z",
                "stopDeadlineMinutesFromSubmit": 45,
            }
        )
        obs = self._observe(job, FAKE_ZS_VERSION="11.1.0")
        self.assertEqual(obs["deliveryHead"], "factory/issue-5-a1")

    def test_observe_missing_job_exits_nonzero(self):
        p = self._verb("observe", str(self.state / "jobs" / "nope"))
        self.assertNotEqual(p.returncode, 0)
        self.assertRaises(json.JSONDecodeError, json.loads, p.stdout)

    def test_stop_expect_run_mismatch_refuses(self):
        # --expect-run binds the previewed run; a re-bound receipt
        # refuses before zeroshot is ever invoked.
        job = self._job(run_id="run-7")
        p = self._verb(
            "stop",
            str(job),
            "--expect-run=run-OTHER",
            ZS_STATUS_FILE=str(fixture("live.json")),
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("refusing", p.stderr)
        self.assertIn("run-7", p.stderr)
        self.assertNotIn("force-stopping", p.stderr)

    def test_stop_expect_run_match_proceeds(self):
        job = self._job(run_id="run-7")
        p = self._verb(
            "stop",
            str(job),
            "--expect-run=run-7",
            ZS_STATUS_FILE=str(fixture("live.json")),
        )
        self.assertNotIn("refusing", p.stderr)
        self.assertIn("force-stopping run run-7", p.stdout)

    def test_stop_expect_run_leaves_receipt_untouched(self):
        # Guarded stop must not reconcile the receipt — the coordinator
        # may have re-bound it; verdict comes from the run's own status.
        job = self._job(run_id="run-7")
        before = (job / "receipt.json").read_bytes()
        p = self._verb(
            "stop",
            str(job),
            "--expect-run=run-7",
            ZS_STATUS_FILE=str(fixture("live.json")),
        )
        self.assertEqual((job / "receipt.json").read_bytes(), before)
        self.assertIn("coordinator", p.stderr + p.stdout)

    def test_stop_expect_run_empty_refuses_before_reconcile(self):
        # --expect-run= on a submitting (unbound) receipt: an empty
        # expectation would match the empty runId and fall through to
        # reconcile(), replaying the frozen submission. Refuse first.
        job = self._job(state="submitting", run_id="")
        env_log = Path(self.tmp.name) / "run-env.log"
        before = (job / "receipt.json").read_bytes()
        p = self._verb("stop", str(job), "--expect-run=", ZS_RUN_ENV_LOG=str(env_log))
        self.assertEqual(p.returncode, 1)
        self.assertIn("non-empty", p.stderr)
        self.assertEqual((job / "receipt.json").read_bytes(), before)
        self.assertFalse(env_log.exists())  # no submission replay

    def test_stop_replays_unbound_submission_and_stops_bound_run(self):
        # Resolution 5: the replay itself may be what admits the run. Stop
        # must still bind that run id and force-stop it — the old flow could
        # exit 0 here with a fresh live run admitted and nothing stopped.
        key = "o-r-issue-5-a1"
        job = self._job(state="submitting", run_id="")

        p = self._verb("stop", str(job))

        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.zsdb / key).exists())  # the replay admitted
        self.assertEqual(
            (self.zsdb / ".stopped").read_text().splitlines(), [f"run-{key}"]
        )
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["runId"], f"run-{key}")

    def test_stop_blind_closes_unbound_submission_when_nothing_binds(self):
        # Resolution 5: when the replay binds nothing, stop closes the
        # receipt as failed rather than admitting a fresh run and exiting
        # successfully with nothing stopped.
        job = self._job(state="submitting", run_id="")

        p = self._verb("stop", str(job), ZS_RUN_MODE="conflict")

        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["note"], "stopped before a run id bound")
        self.assertNotIn("runId", receipt)
        self.assertFalse((self.zsdb / ".stopped").exists())

    def test_status_human_render_is_not_json(self):
        job = self._job()
        p = self._verb("status", str(job), ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRaises(json.JSONDecodeError, json.loads, p.stdout)
        self.assertIn("o-r-issue-5-a1", p.stdout)

    def test_status_json_is_observe_alias(self):
        job = self._job()
        p = self._verb(
            "status", str(job), "--json", ZS_STATUS_FILE=str(fixture("live.json"))
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        obs = json.loads(p.stdout)
        self.assertEqual(obs["contract"], "factory.job/v1")
        self.assertEqual(obs["runId"], "run-7")

    def test_done_receipt_appears_as_verified_pr(self):
        job = self._job(state="terminal")
        (job / "done").mkdir()
        (job / "done" / "pr.json").write_text(
            json.dumps(
                {
                    "number": 42,
                    "url": "https://github.com/o/r/pull/42",
                    "state": "MERGED",
                    "headRefName": "zeroshot/v2-abc",
                }
            )
        )
        obs = self._observe(job)
        self.assertEqual(obs["pr"]["source"], "done")
        self.assertTrue(obs["pr"]["verified"])
        self.assertEqual(obs["pr"]["state"], "MERGED")


if __name__ == "__main__":
    raise SystemExit(
        "Run the full suite with: python3 -m unittest discover -s tests -q"
    )
