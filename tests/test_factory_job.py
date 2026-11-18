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


if __name__ == "__main__":
    unittest.main(verbosity=2)
