#!/usr/bin/env python3
"""Worker-side contract tests for libexec/factory_job.py.

The machine contract `factory observe` emits is factory.job/v1 — the same
reconcile `factory status` performs, rendered for machines. These tests run
the module as a subprocess against a stub `zeroshot`/`gh` and the shared
fixtures/status/*.json payloads — the same files the coordinator's stub
worker serves (FAKE_ZEROSHOT honors ZS_STATUS_FILE), so both sides of the
contract are exercised against one status corpus.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).parent.parent
IMPL = REPO / "libexec" / "factory_job.py"
FIXTURES = Path(__file__).parent / "fixtures" / "status"

sys.path.insert(0, str(REPO / "coordinator"))
from test_coordinator import FAKE_GH_DONE, FAKE_ZEROSHOT  # noqa: E402


def write_exe(path: Path, body: str) -> str:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def fixture(name: str) -> Path:
    return FIXTURES / name


class FactoryJobContractTest(unittest.TestCase):
    """`factory observe` / `status --json` emit factory.job/v1 on stdout."""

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
    def _job(self, name: str = "o-r-issue-5-a1", state: str = "active",
             run_id: str = "run-7", meta: dict | None = None,
             argv: bool = True) -> Path:
        job = self.state / "jobs" / name
        job.mkdir(parents=True)
        receipt = {"state": state, "submissionKey": name}
        if run_id:
            receipt["runId"] = run_id
        (job / "receipt.json").write_text(json.dumps(receipt))
        (job / "meta.json").write_text(json.dumps(meta or {
            "repository": "o/r",
            "issue": {"number": 5,
                      "url": "https://github.com/o/r/issues/5",
                      "title": "t"},
            "attempt": 1,
            "featureBranch": "factory/issue-5-a1",
            "baseBranch": "main",
            "baseSha": "deadbeef",
            "workspace": str(self.work / "r-issue-5-a1"),
            "submissionKey": name,
            "createdAt": "2024-06-01T12:00:00Z",
            "stopDeadlineMinutesFromSubmit": 45}))
        if argv:
            (job / "zeroshot.argv0").write_bytes(
                b"run\0--submission-key\0" + name.encode() + b"\0")
        return job

    def _verb(self, verb: str, *args: str,
              **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(IMPL), verb, *args],
            capture_output=True, text=True,
            env={**self.env, **extra_env})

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
        self.assertNotIn("PASS", (FIXTURES and obs) and obs.get("note") or "")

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
        obs = self._observe(
            job, ZS_STATUS_FILE=str(fixture("terminal-succeeded.json")))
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
        obs = self._observe(
            job, ZS_STATUS_FILE=str(fixture("terminal-stopped.json")))
        self.assertEqual(obs["phase"], "terminal")
        self.assertEqual(obs["terminal"]["status"], "stopped")
        self.assertFalse(obs["terminal"]["ok"])
        self.assertIn("force-stop", obs["terminal"]["note"])

    def test_observe_resume_lineage_is_uncertain(self):
        for i, (name, key) in enumerate(
                (("resumed-from.json", "orig-run-1"),
                 ("has-successor.json", "run-child-1"))):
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
        self.assertNotIn("submit-outcome-unknown",
                         [u["kind"] for u in obs["uncertainty"]])

    def test_replay_scrubs_ambient_static_tokens(self):
        # A lost-submit replay binds ZEROSHOT_GITHUB_TOKEN_FILE and must not
        # inherit ambient GH_TOKEN/GITHUB_TOKEN — a static value would shadow
        # the renewable token file. The poisoned values here must be absent
        # from the replayed process's environment, not merely overlaid.
        job = self._job(state="submitting", run_id="")
        env_log = Path(self.tmp.name) / "replay.env"
        obs = self._observe(
            job, ZS_RUN_ENV_LOG=str(env_log),
            GH_TOKEN="poisoned-ambient", GITHUB_TOKEN="poisoned-ambient-2")
        self.assertEqual(obs["runId"], "run-o-r-issue-5-a1")
        replay_env = dict(line.split("=", 1) for line in
                          env_log.read_text().splitlines() if "=" in line)
        self.assertNotIn("GH_TOKEN", replay_env)
        self.assertNotIn("GITHUB_TOKEN", replay_env)
        self.assertEqual(replay_env.get("ZEROSHOT_GITHUB_TOKEN_FILE"),
                         str(self.state / "secrets" / "github-token"))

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
        obs = self._observe(
            job, ZS_STATUS_FILE=str(fixture("malformed.txt")))
        self.assertEqual(obs["phase"], "active")   # receipt untouched
        self.assertIsNone(obs["run"])
        kinds = [u["kind"] for u in obs["uncertainty"]]
        self.assertIn("observation-failed", kinds)
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")
        # The human verb reports inconclusive (rc 2), not success.
        p = self._verb("status", str(job),
                       ZS_STATUS_FILE=str(fixture("malformed.txt")))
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
        job = self._job(meta={
            "repository": "o/r", "featureBranch": "factory/other",
            "deliveryHead": "factory/issue-5-a1",
            "createdAt": "2024-06-01T12:00:00Z",
            "stopDeadlineMinutesFromSubmit": 45})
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
        p = self._verb("stop", str(job), "--expect-run=run-OTHER",
                       ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertEqual(p.returncode, 1)
        self.assertIn("refusing", p.stderr)
        self.assertIn("run-7", p.stderr)
        self.assertNotIn("force-stopping", p.stderr)

    def test_stop_expect_run_match_proceeds(self):
        job = self._job(run_id="run-7")
        p = self._verb("stop", str(job), "--expect-run=run-7",
                       ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertNotIn("refusing", p.stderr)
        self.assertIn("force-stopping run run-7", p.stdout)

    def test_stop_expect_run_leaves_receipt_untouched(self):
        # Guarded stop must not reconcile the receipt — the coordinator
        # may have re-bound it; verdict comes from the run's own status.
        job = self._job(run_id="run-7")
        before = (job / "receipt.json").read_bytes()
        p = self._verb("stop", str(job), "--expect-run=run-7",
                       ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertEqual((job / "receipt.json").read_bytes(), before)
        self.assertIn("coordinator", p.stderr + p.stdout)

    def test_stop_expect_run_empty_refuses_before_reconcile(self):
        # --expect-run= on a submitting (unbound) receipt: an empty
        # expectation would match the empty runId and fall through to
        # reconcile(), replaying the frozen submission. Refuse first.
        job = self._job(state="submitting", run_id="")
        env_log = Path(self.tmp.name) / "run-env.log"
        before = (job / "receipt.json").read_bytes()
        p = self._verb("stop", str(job), "--expect-run=",
                       ZS_RUN_ENV_LOG=str(env_log))
        self.assertEqual(p.returncode, 1)
        self.assertIn("non-empty", p.stderr)
        self.assertEqual((job / "receipt.json").read_bytes(), before)
        self.assertFalse(env_log.exists())   # no submission replay

    def test_status_human_render_is_not_json(self):
        job = self._job()
        p = self._verb("status", str(job),
                       ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRaises(json.JSONDecodeError, json.loads, p.stdout)
        self.assertIn("o-r-issue-5-a1", p.stdout)

    def test_status_json_is_observe_alias(self):
        job = self._job()
        p = self._verb("status", str(job), "--json",
                       ZS_STATUS_FILE=str(fixture("live.json")))
        self.assertEqual(p.returncode, 0, p.stderr)
        obs = json.loads(p.stdout)
        self.assertEqual(obs["contract"], "factory.job/v1")
        self.assertEqual(obs["runId"], "run-7")

    def test_done_receipt_appears_as_verified_pr(self):
        job = self._job(state="terminal")
        (job / "done").mkdir()
        (job / "done" / "pr.json").write_text(json.dumps(
            {"number": 42, "url": "https://github.com/o/r/pull/42",
             "state": "MERGED", "headRefName": "zeroshot/v2-abc"}))
        obs = self._observe(job)
        self.assertEqual(obs["pr"]["source"], "done")
        self.assertTrue(obs["pr"]["verified"])
        self.assertEqual(obs["pr"]["state"], "MERGED")


def _run_entry(rid: str, phase: str = "finished",
               terminal: str | None = "succeeded", **lin: str) -> dict:
    """One `zeroshot list` record — same nesting a real run carries.
    terminal=None models a live run (no terminalResult yet)."""
    st = {"phase": phase}
    if terminal:
        st["terminalResult"] = {"status": terminal}
    rec = {"runId": rid, "status": st, "workspaceRecovery": {}}
    rec["workspaceRecovery"].update({k: v for k, v in lin.items() if v})
    return rec


class FactoryJobDoneTest(unittest.TestCase):
    """`factory done` sweeps resumed jobs by proving the whole resume
    chain terminal — the receipt only tracks the bound run, but every
    run in the lineage shared the same checkout."""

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
            "HOME": str(root / "nohome"),
            "FACTORY_STATE_DIR": str(self.state),
            "FACTORY_WORK_ROOT": str(self.work),
            "ZS_DB": str(self.zsdb),
            "FAKE_ZS_VERSION": "16.0.0",
            # PR #42 merged, head = the job's recorded delivery head.
            "GH_PR_STATE": "MERGED",
            "GH_PR_HEAD": "factory/issue-5-a1",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _job(self, name: str = "o-r-issue-5-a1") -> Path:
        job = self.state / "jobs" / name
        job.mkdir(parents=True)
        (job / "receipt.json").write_text(json.dumps(
            {"state": "terminal", "submissionKey": name,
             "runId": "run-7", "note": "terminal: succeeded"}))
        ws = self.work / "r-issue-5-a1"
        ws.mkdir(parents=True)
        (job / "meta.json").write_text(json.dumps({
            "repository": "o/r",
            "issue": {"number": 5,
                      "url": "https://github.com/o/r/issues/5",
                      "title": "t"},
            "attempt": 1,
            "featureBranch": "factory/issue-5-a1",
            "deliveryHead": "factory/issue-5-a1",
            "baseBranch": "main",
            "baseSha": "deadbeef",
            "workspace": str(ws),
            "submissionKey": name,
            "createdAt": "2024-06-01T12:00:00Z",
            "stopDeadlineMinutesFromSubmit": 45}))
        return job

    def _done(self, job: Path, *args: str,
              **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(IMPL), "done", str(job), *args],
            capture_output=True, text=True,
            env={**self.env, **extra_env})

    def _list_file(self, *runs: dict) -> str:
        f = Path(self.tmp.name) / "zs-list.json"
        f.write_text(json.dumps({"runs": list(runs)}))
        return str(f)

    # ------------------------------------------------------------ tests --
    def test_done_sweeps_all_terminal_lineage(self):
        # Bound run resumed from a dead predecessor: chain [orig, run-7]
        # all terminal -> normal sweep, and the archive records it.
        job = self._job()
        ws = self.work / "r-issue-5-a1"
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("resume lineage terminal", p.stdout + p.stderr)
        self.assertFalse(job.exists())
        self.assertFalse(ws.exists())
        archives = list((self.state / "archive").glob("*.tgz"))
        self.assertEqual(len(archives), 1)
        import tarfile
        names = tarfile.open(archives[0]).getnames()
        self.assertIn("o-r-issue-5-a1/done/lineage.json", names)
        logs = (tarfile.open(archives[0])
                .extractfile("o-r-issue-5-a1/done/zeroshot-logs.txt")
                .read().decode())
        self.assertIn("===== run orig-run-1 =====", logs)
        self.assertIn("===== run run-7 =====", logs)

    def test_done_expect_run_mismatch_refuses(self):
        job = self._job()
        p = self._done(job, "--expect-run=run-OTHER",
                       ZS_STATUS_FILE=str(fixture("resumed-from.json")))
        self.assertEqual(p.returncode, 1)
        self.assertIn("refusing", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_expect_run_match_sweeps(self):
        job = self._job()
        p = self._done(
            job, "--expect-run=run-7", "--dry-run",
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertNotIn("refusing", p.stderr)
        self.assertTrue((job / "receipt.json").exists())  # dry-run

    def test_done_expect_run_empty_refuses(self):
        job = self._job()
        p = self._done(job, "--expect-run=")
        self.assertEqual(p.returncode, 1)
        self.assertIn("non-empty", p.stderr)

    def test_done_refuses_live_sibling(self):
        # The bound run's successor is still running in the shared
        # checkout — sweeping would rm -rf a live run's workspace.
        job = self._job()
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1"),
                _run_entry("run-child-1", phase="running",
                           terminal=None, resumedFrom="run-7")))
        self.assertEqual(p.returncode, 1)
        self.assertIn("run-child-1", p.stderr)
        self.assertIn("non-terminal", p.stderr)
        self.assertTrue((job / "receipt.json").exists())
        self.assertTrue((self.work / "r-issue-5-a1").exists())

    def test_done_refuses_dangling_lineage_ref(self):
        # The bound run names a successor `zeroshot list` has no record
        # of — its liveness is unobservable, so fail closed.
        job = self._job()
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1")))
        self.assertEqual(p.returncode, 1)
        self.assertIn("run-child-1", p.stderr)
        self.assertIn("missing", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_refuses_unreadable_run_table(self):
        # `zeroshot list` produced garbage and the bound run has lineage:
        # the chain cannot be proven terminal -> refuse (not silent).
        job = self._job()
        bad = Path(self.tmp.name) / "bad-list.json"
        bad.write_text("{not json")
        p = self._done(job,
                       ZS_STATUS_FILE=str(fixture("resumed-from.json")),
                       ZS_LIST_FILE=str(bad))
        self.assertEqual(p.returncode, 1)
        self.assertIn("unreadable", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_force_sweeps_live_sibling(self):
        job = self._job()
        p = self._done(
            job, "--force",
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1"),
                _run_entry("run-child-1", phase="running",
                           terminal=None, resumedFrom="run-7")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("--force proceeding", p.stderr)
        self.assertFalse(job.exists())

    def test_done_catches_branched_successor(self):
        # Two resumes of the same predecessor: successorRunId records
        # only the latest, but the sibling child names its predecessor —
        # the walk must still find (and refuse on) the live branch.
        job = self._job()
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1"),
                _run_entry("sib-run", phase="running", terminal=None,
                           resumedFrom="orig-run-1")))
        self.assertEqual(p.returncode, 1)
        self.assertIn("sib-run", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_no_lineage_behaves_as_before(self):
        # No lineage fields on the bound status: the run table is never
        # consulted and the plain sweep is unchanged.
        job = self._job()
        p = self._done(
            job, ZS_STATUS_FILE=str(fixture("terminal-succeeded.json")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertNotIn("resume lineage", p.stdout + p.stderr)
        self.assertFalse(job.exists())

    # ------------------------------------------- failed rework delivery --
    def _rework_failed_job(self) -> Path:
        """A rework round that died before it could bind a run: `failed`
        receipt with no runId, and the delivered round's receipt preserved
        in the runs ledger — the record `done` must consult."""
        job = self._job()
        meta = json.loads((job / "meta.json").read_text())
        (job / "receipt.json").write_text(json.dumps(
            {"state": "failed", "submissionKey": job.name + "-r1",
             "note": "feedback fetch failed"}))
        (job / "runs.jsonl").write_text(json.dumps({
            "supersededAt": "2024-06-02T00:00:00Z",
            "receipt": {"state": "terminal", "submissionKey": job.name,
                        "runId": "run-7"},
            "meta": meta}) + "\n")
        return job

    def test_done_failed_rework_still_guards_open_pr(self):
        # The failed round's receipt names no run — but the ledger proves
        # the previous round delivered, and its PR is still open. A sweep
        # that only trusted the current receipt would remove the job while
        # the PR waits: refuse on the OPEN guard instead.
        job = self._rework_failed_job()
        p = self._done(job, "--dry-run",
                       ZS_STATUS="terminal", GH_PR_STATE="OPEN")
        self.assertEqual(p.returncode, 1)
        self.assertIn("still open", p.stderr)
        self.assertIn("run-7", p.stdout + p.stderr)
        self.assertNotIn("never submitted", p.stdout + p.stderr)
        self.assertTrue(job.exists())

    def test_done_refuses_live_recovered_run(self):
        # A 'failed' superseded receipt does not prove its run died — when
        # the recovered run still reads live, the checkout may be owned.
        job = self._rework_failed_job()
        p = self._done(job, "--dry-run", ZS_STATUS="live")
        self.assertEqual(p.returncode, 1)
        self.assertIn("not terminal", p.stderr)
        self.assertTrue(job.exists())

    def test_done_failed_round_without_ledger_is_pr_free(self):
        # Control: the same failed receipt with NO ledger entry really did
        # never submit — the dry-run sweep plans removal as before.
        job = self._job()
        (job / "receipt.json").write_text(json.dumps(
            {"state": "failed", "submissionKey": job.name + "-r1"}))
        p = self._done(job, "--dry-run", ZS_STATUS="terminal")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("never submitted", p.stdout + p.stderr)
        self.assertTrue(job.exists())

    # ----------------------------------------------------- lineage-check --
    def _lc(self, job: Path, *args: str,
            **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(IMPL), "lineage-check", str(job), *args],
            capture_output=True, text=True,
            env={**self.env, **extra_env})

    def test_lineage_check_refuses_live_successor(self):
        # The rework gate: the bound run is terminal but a resumed child
        # still owns the shared checkout — the same refusal `done` gives.
        job = self._job()
        p = self._lc(
            job,
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1"),
                _run_entry("run-child-1", phase="running",
                           terminal=None, resumedFrom="run-7")))
        self.assertEqual(p.returncode, 1)
        self.assertIn("run-child-1", p.stderr)
        self.assertIn("non-terminal", p.stderr)

    def test_lineage_check_passes_terminal_chain(self):
        job = self._job()
        p = self._lc(
            job,
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

    def test_lineage_check_passes_without_lineage(self):
        job = self._job()
        p = self._lc(job, ZS_STATUS_FILE=str(fixture("terminal-succeeded.json")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

    def test_lineage_check_passes_unsubmitted(self):
        job = self._job()
        (job / "receipt.json").write_text(json.dumps(
            {"state": "failed", "submissionKey": job.name}))
        p = self._lc(job)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)


class RepoResourcesTest(unittest.TestCase):
    """`fjob repo-resources` resolves .factory/ into per-node arg paths."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "ws"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _resolve(self):
        return subprocess.run(
            [sys.executable, str(IMPL), "repo-resources", str(self.ws)],
            capture_output=True, text=True)

    def _skill(self, rel: str, frontmatter: str = "") -> Path:
        d = self.ws / rel
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(frontmatter or "---\nname: x\n---\n")
        return d

    def _manifest(self, data: dict) -> None:
        (self.ws / ".factory").mkdir(exist_ok=True)
        (self.ws / ".factory" / "factory.json").write_text(
            json.dumps(data))

    def test_no_factory_dir_empty(self):
        p = self._resolve()
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out, {"worker": [], "acceptance": [],
                               "code": [], "extensions": []})

    def test_auto_skill_defaults_to_all(self):
        skill = self._skill(".factory/skills/foo")
        out = json.loads(self._resolve().stdout)
        for node in ("worker", "acceptance", "code"):
            self.assertEqual(out[node], [str(skill.resolve())])

    def test_frontmatter_flow_list_targets(self):
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes: [worker, reviewers]\n---\n")
        out = json.loads(self._resolve().stdout)
        s = str(skill.resolve())
        self.assertEqual(out["worker"], [s])
        self.assertEqual(out["acceptance"], [s])
        self.assertEqual(out["code"], [s])

    def test_frontmatter_csv_and_block_list(self):
        a = self._skill(
            ".factory/skills/a",
            "---\nmetadata:\n  factory.nodes: acceptance, code\n---\n")
        b = self._skill(
            ".factory/skills/b",
            "---\nmetadata:\n  factory.nodes:\n    - worker\n---\n")
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["acceptance"], [str(a.resolve())])
        self.assertEqual(out["code"], [str(a.resolve())])
        self.assertEqual(out["worker"], [str(b.resolve())])

    def test_manifest_targets_any_path_and_wins(self):
        # A skill under .agents/skills named by the manifest: no copy into
        # .factory/, no frontmatter edits (bar's own frontmatter says
        # reviewers but the manifest pins it to worker).
        skill = self._skill(
            ".agents/skills/bar",
            "---\nmetadata:\n  factory.nodes: reviewers\n---\n")
        self._manifest({"skills": [
            {"path": ".agents/skills/bar", "nodes": ["worker"]}]})
        out = json.loads(self._resolve().stdout)
        s = str(skill.resolve())
        self.assertEqual(out["worker"], [s])
        self.assertEqual(out["acceptance"], [])
        self.assertEqual(out["code"], [])

    def test_manifest_and_discovery_dedupe(self):
        skill = self._skill(".factory/skills/foo")
        self._manifest({"skills": [
            {"path": ".factory/skills/foo", "nodes": ["worker"]}]})
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])

    def test_manifest_extension_and_auto_extensions(self):
        ext = self.ws / "tools" / "x.ts"
        ext.parent.mkdir(parents=True)
        ext.write_text("// ext")
        auto = self.ws / ".factory" / "extensions"
        auto.mkdir(parents=True)
        (auto / "y.ts").write_text("// auto")
        self._manifest({"extensions": ["tools/x.ts"]})
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["extensions"],
                         sorted([str(ext.resolve()),
                                 str((auto / "y.ts").resolve())]))

    def test_unknown_target_fails_naming_path(self):
        self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes: [worker, bogus]\n---\n")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("bogus", p.stderr)
        self.assertIn("SKILL.md", p.stderr)

    def test_path_escape_fails(self):
        outside = self.ws.parent / "outside"
        outside.mkdir()
        (outside / "SKILL.md").write_text("---\nname: x\n---\n")
        self._manifest({"skills": [{"path": "../outside"}]})
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("escapes", p.stderr)

    def test_manifest_missing_path_fails(self):
        self._manifest({"skills": [{"path": ".agents/skills/ghost"}]})
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("SKILL.md", p.stderr)

    def test_stray_file_in_skills_fails(self):
        d = self.ws / ".factory" / "skills"
        d.mkdir(parents=True)
        (d / "loose.txt").write_text("x")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("loose.txt", p.stderr)

    def test_manifest_without_nodes_falls_to_frontmatter(self):
        # Middle precedence tier: a manifest entry naming the path but
        # omitting `nodes` must let the skill's own frontmatter decide.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes: [acceptance]\n---\n")
        self._manifest({"skills": [{"path": ".factory/skills/foo"}]})
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["acceptance"], [str(skill.resolve())])
        self.assertEqual(out["worker"], [])

    def test_manifest_null_nodes_falls_to_frontmatter(self):
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes: [code]\n---\n")
        self._manifest({"skills": [
            {"path": ".factory/skills/foo", "nodes": None}]})
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["code"], [str(skill.resolve())])
        self.assertEqual(out["worker"], [])

    def test_nested_metadata_factory_nodes_yaml(self):
        # The natural YAML spelling — nested maps, not a dotted literal.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nname: x\nmetadata:\n  factory:\n    nodes: [worker]\n---\n")
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])

    def test_block_scalar_text_cannot_self_declare(self):
        # A `factory.nodes:` example inside a literal block scalar is
        # documentation, not a declaration — the skill stays at `all`.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nname: x\ndescription: |\n  usage example:\n"
            "    factory.nodes: [worker]\n---\nbody\n")
        out = json.loads(self._resolve().stdout)
        for node in ("worker", "acceptance", "code"):
            self.assertEqual(out[node], [str(skill.resolve())])

    def test_same_indent_block_list_and_comment(self):
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:\n  factory.nodes:  # scoped\n"
            "  - worker  # why\n  - reviewers\n---\n")
        out = json.loads(self._resolve().stdout)
        s = str(skill.resolve())
        self.assertEqual([s], out["worker"])
        self.assertEqual([s], out["acceptance"])
        self.assertEqual([s], out["code"])

    def test_bom_and_trailing_comment_tolerated(self):
        skill = self._skill(
            ".factory/skills/foo",
            "﻿---\nmetadata:\n  factory.nodes: [worker] # note\n---\n")
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])

    def test_unterminated_frontmatter_fails(self):
        self._skill(".factory/skills/foo",
                    "---\nmetadata:\n  factory.nodes: [worker]\n")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("unterminated", p.stderr)

    def test_falsy_nonlist_manifest_keys_fail(self):
        for bad in ({"skills": False}, {"skills": 0}, {"skills": "x"},
                    {"extensions": True}, {"extensions": {}}, [1, 2]):
            self._manifest(bad)
            p = self._resolve()
            self.assertEqual(p.returncode, 1, bad)
            self.assertIn("factory.json", p.stderr, bad)
            self.assertNotIn("Traceback", p.stderr)
            (self.ws / ".factory" / "factory.json").unlink()

    def test_manifest_nodes_wrong_type_fails(self):
        self._skill(".factory/skills/foo")
        self._manifest({"skills": [
            {"path": ".factory/skills/foo", "nodes": 5}]})
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("nodes", p.stderr)
        self.assertIn("skills[0]", p.stderr)

    def test_absolute_in_tree_path_fails(self):
        self._skill(".factory/skills/foo")
        self._manifest({"skills": [{"path": str(
            (self.ws / ".factory/skills/foo").resolve())}]})
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("absolute path", p.stderr)

    def test_root_resolving_path_fails(self):
        (self.ws / "SKILL.md").write_text("---\nname: x\n---\n")
        for bad in (".", ""):
            self._manifest({"skills": [{"path": bad}]})
            p = self._resolve()
            self.assertEqual(p.returncode, 1, bad)
            self.assertIn("checkout root", p.stderr)

    def test_factory_dirs_as_files_fail(self):
        (self.ws / ".factory").mkdir()
        (self.ws / ".factory" / "skills").write_text("x")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("skills", p.stderr)

    def test_symlink_escape_fails(self):
        outside = self.ws.parent / "outside-skill"
        outside.mkdir()
        (outside / "SKILL.md").write_text("---\nname: x\n---\n")
        d = self.ws / ".factory" / "skills"
        d.mkdir(parents=True)
        (d / "evil").symlink_to(outside)
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("escapes", p.stderr)

    def test_missing_workspace_fails(self):
        p = subprocess.run(
            [sys.executable, str(IMPL), "repo-resources",
             str(self.ws / "gone")],
            capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("not a directory", p.stderr)

    def test_non_ts_extension_fails(self):
        d = self.ws / ".factory" / "extensions"
        d.mkdir(parents=True)
        (d / "x.js").write_text("// no")
        p = self._resolve()
        self.assertEqual(p.returncode, 1)
        self.assertIn("x.js", p.stderr)

    def test_commented_context_lines_still_scope(self):
        # A trailing `# comment` on a context line is legal YAML — the
        # nested declaration must still resolve, not widen to all nodes.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nmetadata:  # provenance\n  factory:  # audience\n"
            "    nodes: [worker]\n---\n")
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["worker"], [str(skill.resolve())])
        self.assertEqual(out["acceptance"], [])
        self.assertEqual(out["code"], [])

    def test_bare_factory_map_scopes(self):
        # `factory:` is the audience namespace wherever the map sits — a
        # nested nodes under it resolves like the metadata-wrapped shape.
        skill = self._skill(
            ".factory/skills/foo",
            "---\nfactory:\n  nodes: [acceptance]\n---\n")
        out = json.loads(self._resolve().stdout)
        self.assertEqual(out["acceptance"], [str(skill.resolve())])
        self.assertEqual(out["worker"], [])
        self.assertEqual(out["code"], [])

    def test_inline_flow_audience_fails_closed(self):
        # Flow maps are outside the small parser's grammar — a nodes-ish
        # key hidden inside an inline value must fail loudly, never widen.
        for body in ("metadata: {factory: {nodes: [worker]}}",
                     "factory: {nodes: [worker]}"):
            self._skill(".factory/skills/foo", f"---\n{body}\n---\n")
            p = self._resolve()
            self.assertEqual(p.returncode, 1, body)
            self.assertIn("factory.nodes", p.stderr)
            shutil.rmtree(self.ws / ".factory/skills/foo")

    def test_stray_nodes_key_fails_closed(self):
        # `nodes:` outside a `factory:` mapping looks like an audience
        # declaration the parser cannot attribute — reject, never widen.
        for body in ("nodes: [worker]",
                     "metadata:\n  nodes: [worker]"):
            self._skill(".factory/skills/foo", f"---\n{body}\n---\n")
            p = self._resolve()
            self.assertEqual(p.returncode, 1, body)
            self.assertIn("factory:", p.stderr)
            shutil.rmtree(self.ws / ".factory/skills/foo")


class JobLockTest(unittest.TestCase):
    """Job-scoped locking: mkdir-atomic lock dirs, pid liveness, stale
    breaks, the workspace conflict guard, and the submit mutex."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.jobs = self.state / "jobs"
        self.job = self.jobs / "o-r-issue-5-a1"
        self.ws = root / "work" / "r-issue-5-a1"
        self.job.mkdir(parents=True)
        self.ws.mkdir(parents=True)
        self.env = {**os.environ,
                    "FACTORY_STATE_DIR": str(self.state),
                    "FACTORY_WORK_ROOT": str(root / "work")}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _verb(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(IMPL), *args],
            capture_output=True, text=True, env=self.env)

    def _job_lock(self, *args: str) -> subprocess.CompletedProcess:
        return self._verb("job-lock", str(self.job), *args)

    def _set_meta_ws(self, workspace: Path) -> None:
        (self.job / "meta.json").write_text(
            json.dumps({"workspace": str(workspace)}))

    def _set_receipt(self, state: str) -> None:
        (self.job / "receipt.json").write_text(
            json.dumps({"state": state, "submissionKey": self.job.name}))

    @staticmethod
    def _dead_pid() -> int:
        # wait() reaps the child — the pid is dead on return.
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def _plant_lock(self, pid: int, verb: str = "run") -> Path:
        lock = self.job / "run.lock"
        lock.mkdir()
        (lock / "holder").write_text(
            json.dumps({"pid": pid, "verb": verb,
                        "startedAt": "2024-06-01T00:00:00Z",
                        "target": str(self.job)}))
        return lock

    def test_acquire_held_release_cycle(self):
        p = self._job_lock("acquire", "--verb=run", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        holder = json.loads((self.job / "run.lock/holder").read_text())
        self.assertEqual(holder["pid"], os.getpid())
        p = self._job_lock("held")
        self.assertEqual(p.returncode, 0)
        self.assertIn("held by run", p.stdout)
        p = self._job_lock("release", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0)
        self.assertFalse((self.job / "run.lock").exists())

    def test_live_holder_refuses_second_acquire(self):
        self._plant_lock(os.getpid(), verb="rework")
        p = self._job_lock("acquire", "--verb=rework", "--pid=12345")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("locked by rework", p.stderr)
        self.assertIn(str(os.getpid()), p.stderr)

    def test_dead_holder_is_broken_and_replaced(self):
        # A killed run verb leaves the lock — admission checks liveness,
        # not existence: the dead holder is swept and the new one lands.
        self._plant_lock(self._dead_pid())
        p = self._job_lock("acquire", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        holder = json.loads((self.job / "run.lock/holder").read_text())
        self.assertEqual(holder["pid"], os.getpid())

    def test_holderless_lock_dir_is_stale(self):
        # A crash between mkdir and the holder write leaves an empty dir —
        # it must not jam admission forever.
        (self.job / "run.lock").mkdir()
        p = self._job_lock("acquire", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_release_respects_ownership(self):
        self._plant_lock(os.getpid())
        p = self._job_lock("release", "--pid=999999")
        self.assertEqual(p.returncode, 1)
        self.assertTrue((self.job / "run.lock").exists())
        p = self._job_lock("release", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0)
        self.assertFalse((self.job / "run.lock").exists())

    def test_wait_expires_on_live_holder(self):
        self._plant_lock(os.getpid())
        started = time.monotonic()
        p = self._job_lock("acquire", "--pid=12345", "--wait=0.6")
        self.assertNotEqual(p.returncode, 0)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertIn("locked", p.stderr)

    def test_ws_check_refuses_shared_checkout(self):
        # Job A's live receipt names this workspace — a second job must
        # never submit over a live run's tree.
        self._set_receipt("active")
        self._set_meta_ws(self.ws)
        p = self._verb("ws-check", str(self.ws))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(self.job.name, p.stderr)
        self.assertIn("never two runs over one checkout", p.stderr)

    def test_ws_check_self_exclusion_and_free_paths(self):
        # The reworking job excludes itself; terminal jobs and unrelated
        # checkouts are free.
        self._set_receipt("active")
        self._set_meta_ws(self.ws)
        p = self._verb("ws-check", str(self.ws), f"--self={self.job}")
        self.assertEqual(p.returncode, 0, p.stderr)
        self._set_receipt("terminal")
        p = self._verb("ws-check", str(self.ws))
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self._verb("ws-check", str(self.ws.parent / "elsewhere"))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_locked_job_counts_as_live(self):
        # A verb in flight (lock held) is live even before its receipt
        # moves — enumeration must see it, not just live receipt states.
        self._set_receipt("failed")
        self._set_meta_ws(self.ws)
        self._plant_lock(os.getpid())
        p = self._verb("ws-check", str(self.ws))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("verb-locked", p.stderr)

    def test_live_jobs_lists_live_and_stale(self):
        self._set_receipt("active")
        stale = self.jobs / "o-r-issue-6-a1"
        stale.mkdir()
        (stale / "run.lock").mkdir()
        p = self._verb("live-jobs")
        self.assertEqual(p.returncode, 0)
        self.assertIn(f"live job: {self.job}", p.stdout)
        self.assertIn("stale run lock", p.stderr)

    def test_ws_lock_names_under_locks_dir(self):
        p = self._verb("ws-lock", str(self.ws), "acquire",
                       f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        locks = list((self.state / "locks").iterdir())
        self.assertEqual(len(locks), 1)
        self.assertTrue(locks[0].name.startswith("ws-"))
        p = self._verb("ws-lock", str(self.ws), "held")
        self.assertEqual(p.returncode, 0)

    def test_submit_lock_serializes(self):
        p = self._verb("submit-lock", "acquire", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self._verb("submit-lock", "acquire", "--pid=12345")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("submit mutex", p.stderr)
        p = self._verb("submit-lock", "release", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0)


class UpdateVmsBumpTest(unittest.TestCase):
    """`update-vms.sh --bump` must never push unrelated index content: it
    refuses a pre-staged index outright and pathspec-scopes the commit."""

    SCRIPT = REPO / "update-vms.sh"

    def setUp(self) -> None:
        if not all(shutil.which(t) for t in ("git", "python3", "bash")):
            self.skipTest("git/python3/bash required")
        self.tmp = Path(tempfile.mkdtemp())
        root = self.tmp
        # The script deploys its own repo first and refuses a non-dry run
        # when local HEAD is unpushed — run a copy parked in a scratch
        # clone whose origin is a synced bare repo.
        self.home = root / "deployrepo"
        self.home.mkdir()
        shutil.copy(self.SCRIPT, self.home / "update-vms.sh")
        self._git(self.home, "init", "-b", "main")
        self._git(self.home, "config", "gc.auto", "0")
        self._git(self.home, "add", "update-vms.sh")
        self._git(self.home, "commit", "-m", "x")
        self.home_origin = root / "home-origin.git"
        self._git(root, "init", "--bare", "-b", "main", str(self.home_origin))
        self._git(self.home_origin, "config", "gc.auto", "0")
        self._git(self.home, "remote", "add", "origin", str(self.home_origin))
        self._git(self.home, "push", "-q", "-u", "origin", "main")
        # The target checkout --bump operates on, also pushed to a bare.
        self.bump = root / "target"
        self.bump.mkdir()
        self._git(self.bump, "init", "-b", "main")
        self._git(self.bump, "config", "gc.auto", "0")
        (self.bump / "devenv.lock").write_text(json.dumps(
            {"nodes": {"software-factory":
                       {"locked": {"rev": "aaaaaaaabbbbbbbb"}}}}))
        self._git(self.bump, "add", "devenv.lock")
        self._git(self.bump, "commit", "-m", "base")
        self.bump_origin = root / "bump-origin.git"
        self._git(root, "init", "--bare", "-b", "main", str(self.bump_origin))
        self._git(self.bump_origin, "config", "gc.auto", "0")
        self._git(self.bump, "remote", "add", "origin", str(self.bump_origin))
        self._git(self.bump, "push", "-q", "-u", "origin", "main")
        # A stub devenv whose `update software-factory` rewrites the pin.
        bins = root / "bin"
        bins.mkdir()
        write_exe(bins / "devenv", """#!/usr/bin/env bash
if [ "$1" = "update" ]; then
  python3 -c 'import json; p="devenv.lock"; d=json.load(open(p)); \\
  d["nodes"]["software-factory"]["locked"]["rev"]="ccccccccdddddddd"; \\
  open(p,"w").write(json.dumps(d, indent=2)+"\\n")'
fi
""")
        self.env = {**os.environ,
                    "PATH": f"{bins}:{os.environ['PATH']}"}

    def tearDown(self) -> None:
        # A just-exited `git push`/`commit` can leave a detached gc or
        # fsmonitor child still writing into .git for a beat — retry the
        # sweep instead of dying on a transient "directory not empty".
        for _ in range(20):
            try:
                shutil.rmtree(self.tmp)
                return
            except OSError:
                time.sleep(0.15)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _git(cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t",
             "-C", str(cwd), *args], check=True, capture_output=True)

    @staticmethod
    def _git_out(cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True, capture_output=True, text=True).stdout.strip()

    def _update(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.home / "update-vms.sh"),
             "--skip-control", "--skip-worker",
             "--bump", str(self.bump), *args],
            capture_output=True, text=True, env=self.env)

    def test_bump_refuses_unrelated_staged_changes(self):
        # An index carrying anything but devenv.lock must abort before the
        # update runs — never sweep a stranger's staged work into the push.
        (self.bump / "unrelated.txt").write_text("x")
        self._git(self.bump, "add", "unrelated.txt")
        p = self._update()
        self.assertEqual(p.returncode, 1)
        self.assertIn("unrelated staged", p.stderr + p.stdout)
        self.assertEqual(self._git_out(self.bump, "rev-parse", "HEAD"),
                         self._git_out(self.bump_origin, "rev-parse", "main"))

    def test_bump_commit_is_scoped_to_the_lockfile(self):
        # A dirty-but-unstaged tree is fine — and the pathspec-scoped
        # commit carries the lockfile alone even if the index drifts.
        (self.bump / "unrelated.txt").write_text("x")
        p = self._update()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("bumped to cccccccc", p.stdout)
        self.assertEqual(
            self._git_out(self.bump, "diff", "--name-only", "HEAD~1", "HEAD"),
            "devenv.lock")
        pushed = self._git_out(self.bump_origin, "show", "main:devenv.lock")
        self.assertIn("cccccccc", pushed)
        p2 = subprocess.run(
            ["git", "-C", str(self.bump_origin), "cat-file", "-e",
             "main:unrelated.txt"], capture_output=True)
        self.assertNotEqual(p2.returncode, 0)


class UpdateVmsDashboardTest(unittest.TestCase):
    """The control deploy restarts factory-dashboard.service only when the
    unit exists: a VM bootstrapped before the dashboard gets a note, and
    dashboard restart trouble warns — neither fails the deploy."""

    SCRIPT = REPO / "update-vms.sh"

    def setUp(self) -> None:
        if not all(shutil.which(t) for t in ("git", "python3", "bash")):
            self.skipTest("git/python3/bash required")
        self.tmp = Path(tempfile.mkdtemp())
        root = self.tmp
        # Same deployrepo pattern as UpdateVmsBumpTest: the script deploys
        # its own repo first, so run a copy parked in a synced clone.
        self.home = root / "deployrepo"
        self.home.mkdir()
        shutil.copy(self.SCRIPT, self.home / "update-vms.sh")
        self._git(self.home, "init", "-b", "main")
        self._git(self.home, "config", "gc.auto", "0")
        self._git(self.home, "add", "update-vms.sh")
        self._git(self.home, "commit", "-m", "x")
        self._git_origin(self.home, root, "home-origin.git")
        # The "remote" checkouts the ssh stub's commands really run in:
        # each needs an origin+upstream for the deploy's fetch/pull/merge.
        self.control_repo = self._repo(root / "control-repo", root)
        self.worker_driver = self._repo(root / "worker-driver", root)
        (self.worker_driver / "devenv.lock").write_text(json.dumps(
            {"nodes": {"software-factory":
                       {"locked": {"rev": "aaaaaaaabbbbbbbb"}}}}))
        self._git(self.worker_driver, "add", "devenv.lock")
        self._git(self.worker_driver, "commit", "-m", "lock")
        self._git(self.worker_driver, "push", "-q", "-u", "origin", "main")
        # Stub bins: ssh executes the remote argv locally; systemctl /
        # journalctl / sleep / devenv emulate the remote services. The
        # dashboard unit "exists" while $DASH_PRESENT exists; restart and
        # is-active fail while $DASH_FAIL exists.
        self.bins = root / "bin"
        self.bins.mkdir()
        write_exe(self.bins / "ssh", """#!/usr/bin/env bash
remote="${!#}"
exec bash -c "$remote"
""")
        write_exe(self.bins / "systemctl", """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$SYSTEMCTL_LOG"
[ "${1:-}" = "--user" ] || exit 0
verb="$2"; unit="${!#}"
case "$verb" in
  cat)            [ "$unit" = factory-dashboard.service ] \\
                    && [ ! -e "$DASH_PRESENT" ] && exit 1; exit 0 ;;
  restart|is-active)
                  [ "$unit" = factory-dashboard.service ] \\
                    && [ -e "$DASH_FAIL" ] && exit 1; exit 0 ;;
  *)              exit 0 ;;
esac
""")
        for name in ("journalctl", "sleep", "devenv"):
            write_exe(self.bins / name, "#!/usr/bin/env bash\nexit 0\n")
        self.syslog = root / "systemctl.log"

    def tearDown(self) -> None:
        for _ in range(20):
            try:
                shutil.rmtree(self.tmp)
                return
            except OSError:
                time.sleep(0.15)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _git(cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t",
             "-C", str(cwd), *args], check=True, capture_output=True)

    @classmethod
    def _git_origin(cls, repo: Path, root: Path, name: str) -> None:
        bare = root / name
        cls._git(root, "init", "--bare", "-b", "main", str(bare))
        cls._git(bare, "config", "gc.auto", "0")
        cls._git(repo, "remote", "add", "origin", str(bare))
        cls._git(repo, "push", "-q", "-u", "origin", "main")

    @classmethod
    def _repo(cls, path: Path, root: Path) -> Path:
        path.mkdir()
        cls._git(path, "init", "-b", "main")
        cls._git(path, "config", "gc.auto", "0")
        (path / "f").write_text("x")
        cls._git(path, "add", "f")
        cls._git(path, "commit", "-m", "base")
        cls._git_origin(path, root, f"{path.name}-origin.git")
        return path

    def _deploy(self) -> subprocess.CompletedProcess:
        env = {**os.environ,
               "PATH": f"{self.bins}:{os.environ['PATH']}",
               "FACTORY_CONTROL_HOST": "ctl",
               "FACTORY_WORKER_HOST": "wkr",
               "FACTORY_CONTROL_REPO": str(self.control_repo),
               "FACTORY_WORKER_DRIVER": str(self.worker_driver),
               "FACTORY_DEVENV_BIN": "devenv",
               "SYSTEMCTL_LOG": str(self.syslog),
               "DASH_PRESENT": str(self.tmp / "dash-present"),
               "DASH_FAIL": str(self.tmp / "dash-fail")}
        return subprocess.run(
            ["bash", str(self.home / "update-vms.sh")],
            capture_output=True, text=True, env=env)

    def _logged_systemctl(self) -> str:
        return self.syslog.read_text() if self.syslog.exists() else ""

    def test_installed_unit_is_restarted_and_reports_active(self):
        (self.tmp / "dash-present").touch()
        p = self._deploy()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("dashboard-active", p.stdout)
        self.assertIn("restart factory-dashboard.service",
                      self._logged_systemctl())

    def test_missing_unit_warns_and_never_restarts(self):
        # A control VM bootstrapped before the dashboard has no unit: the
        # deploy must succeed with a pointer at bootstrap, not a restart.
        p = self._deploy()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("factory-dashboard.service not installed", p.stdout)
        self.assertNotIn("restart factory-dashboard.service",
                         self._logged_systemctl())

    def test_restart_failure_warns_but_deploy_continues(self):
        (self.tmp / "dash-present").touch()
        (self.tmp / "dash-fail").touch()
        p = self._deploy()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("WARN dashboard not active", p.stdout)
        self.assertIn("== done", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
