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
import sys
import tempfile
import unittest
from pathlib import Path

from test_support import *
from worker_test_stubs import FAKE_ZEROSHOT

from factory.control.coordinator import (
    delivery_head_branch,
)


class FactoryRunEnvTest(unittest.TestCase):
    """Real `bin/factory run` against stubbed gh/zeroshot/pi/devenv and a real
    git checkout. Asserts the App-mode admission authority contract from the
    pinned executor: ZEROSHOT_GITHUB_TOKEN_FILE reaches the zeroshot process
    (the delivery adapter re-opens it per issuance, so pushed token rotations
    land on a live run), while GH_TOKEN/GITHUB_TOKEN are scrubbed — a static
    value in the frozen env would shadow the file and freeze credentials.
    Also asserts the deliver node's `github` connection declaration is
    stripped, since any declared connection resolves to a static value."""

    def setUp(self) -> None:
        if not all(shutil.which(t) for t in ("jq", "bash", "git")):
            self.skipTest("jq/bash/git not on PATH")
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.zsdb = root / "zsdb"
        self.zsdb.mkdir()
        self.env_log = root / "zs.env"
        bins = root / "bin"
        bins.mkdir()
        write_exe(bins / "zeroshot", FAKE_ZEROSHOT)
        write_exe(bins / "gh", FAKE_GH_RUN)
        write_exe(bins / "pi", FAKE_VERSION)
        write_exe(bins / "devenv", FAKE_VERSION)
        (self.state / "secrets").mkdir(parents=True)
        (self.state / "secrets/github-token").write_text("fake-token")
        self.factory_home = root / "factory-home"
        (self.factory_home / "runtime").mkdir(parents=True)
        repo = Path(__file__).parent.parent
        shutil.copy(
            repo / "runtime" / "pi.json.in",
            self.factory_home / "runtime" / "pi.json.in",
        )
        # Real git checkout: upstream must resolve or `run` reconfigures it.
        self.root = root
        self.checkout = self._make_checkout("checkout")
        # GH_TOKEN/GITHUB_TOKEN are poisoned on purpose: they must NOT reach
        # the zeroshot process in App mode. FACTORY_CONFIG points at a
        # nonexistent file so a developer's real worker config can't leak in.
        self.env = {
            "PATH": f"{bins}:{os.environ['PATH']}",
            "PYTHONPATH": str(Path(__file__).parent.parent),
            "HOME": os.environ["HOME"],
            "FACTORY_STATE_DIR": str(self.state),
            "FACTORY_HOME": str(self.factory_home),
            "FACTORY_CONFIG": str(root / "no-config"),
            "ZS_DB": str(self.zsdb),
            "ZS_ENV_LOG": str(self.env_log),
            "FACTORY_ALLOWED_REPO": "o/r",
            "GH_TOKEN": "poisoned-ambient-token",
            "GITHUB_TOKEN": "poisoned-ambient-token-2",
        }
        self.factory = repo / "bin" / "factory"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_run_binds_file_authority_and_scrubs_static_tokens(self):
        p = subprocess.run(
            [
                "bash",
                str(self.factory),
                "run",
                "https://github.com/o/r/issues/5",
                "--attempt",
                "1",
            ],
            capture_output=True,
            text=True,
            env=self.env,
            cwd=str(self.checkout),
            check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        admitted_env = dict(
            line.split("=", 1)
            for line in self.env_log.read_text().splitlines()
            if "=" in line
        )
        self.assertEqual(
            admitted_env.get("ZEROSHOT_GITHUB_TOKEN_FILE"),
            str(self.state / "secrets" / "github-token"),
        )
        self.assertNotIn("GH_TOKEN", admitted_env)
        self.assertNotIn("GITHUB_TOKEN", admitted_env)
        # The submit went detached and the run id landed on the receipt.
        job = self.state / "jobs" / "o-r-issue-5-a1"
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "active")
        self.assertEqual(receipt["runId"], "run-o-r-issue-5-a1")
        # The deliver node declares no github connection: a declared
        # connection resolves to a static env value that shadows the file.
        runtime = json.loads((job / "runtime.json").read_text())
        self.assertNotIn("connections", runtime["nodes"]["deliver"])
        ext = str(self.factory_home / "resources/extensions/pi-devin/dist/index.js")
        worker_args = runtime["nodes"]["worker"]["harnessConfig"]["args"]
        self.assertEqual(worker_args.count(ext), 1)
        self.assertEqual(worker_args[worker_args.index(ext) - 1], "--extension")
        for node in ("acceptance", "code"):
            self.assertNotIn(ext, runtime["nodes"][node]["harnessConfig"]["args"])
        # No .factory/ in this checkout: nothing repo-supplied is injected
        # and the evidence slot records the empty resolution.
        for n in ("worker", "acceptance", "code"):
            self.assertFalse(
                any(
                    str(self.checkout) in a
                    for a in runtime["nodes"][n]["harnessConfig"]["args"]
                )
            )
        meta = json.loads((job / "meta.json").read_text())
        self.assertEqual(
            meta["runtime"]["repoResources"],
            {"worker": [], "acceptance": [], "code": [], "extensions": []},
        )

    def _make_checkout(self, name: str) -> Path:
        checkout = self.root / name
        checkout.mkdir()
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(checkout)]
        subprocess.run([*git, "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(
            [*git, "commit", "--allow-empty", "-m", "x"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [*git, "remote", "add", "origin", "https://github.com/o/r"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [*git, "update-ref", "refs/remotes/origin/main", "HEAD"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [*git, "switch", "-c", "factory/test", "--track", "origin/main"],
            check=True,
            capture_output=True,
        )
        return checkout

    def _run(
        self, attempt: int, env: dict, cwd: Path | None = None, issue: int = 5
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "bash",
                str(self.factory),
                "run",
                f"https://github.com/o/r/issues/{issue}",
                "--attempt",
                str(attempt),
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(cwd or self.checkout),
            check=False,
        )

    def test_bad_run_config_does_not_create_job(self):
        for key, value in (
            ("FACTORY_CHECKPOINTS", "oops"),
            ("FACTORY_DEADLINE_MINUTES", "0"),
            ("FACTORY_PI_NODE_CONNECTIONS", '{"github":null}'),
        ):
            with self.subTest(key=key):
                p = self._run(1, {**self.env, key: value})
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(key, p.stderr)
                self.assertFalse((self.state / "jobs").exists())

    def test_stage_rejects_non_issue_path_before_creating_state(self):
        p = subprocess.run(
            [
                "bash",
                str(self.factory),
                "stage",
                "https://github.com/o/r/issues/5/extra",
                "--attempt",
                "1",
            ],
            capture_output=True,
            text=True,
            env=self.env,
            cwd=self.checkout,
            check=False,
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("invalid issue URL", p.stderr)
        self.assertFalse((self.state / "locks").exists())

    def test_stage_respects_workspace_lock(self):
        env = {**self.env, "FACTORY_WORK_ROOT": str(self.root / "work")}
        checkout = self.root / "work" / "r-issue-5-a1"
        checkout.parent.mkdir()
        self.checkout.rename(checkout)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "factory.worker.job",
                "ws-lock",
                str(checkout),
                "acquire",
                "--verb=run",
                f"--pid={os.getpid()}",
            ],
            check=True,
            capture_output=True,
            env=env,
        )
        p = subprocess.run(
            [
                "bash",
                str(self.factory),
                "stage",
                "https://github.com/o/r/issues/5",
                "--attempt",
                "1",
                "--no-services",
                "--no-prepare",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=self.root,
            check=False,
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("locked by run", p.stderr)

    def test_second_job_admitted_while_first_active(self):
        # The contract this file exists to prove: a second DISTINCT job is
        # admitted while the first is still active — locking is job-scoped,
        # not machine-wide.
        p = self._run(1, self.env)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        p = self._run(1, self.env, cwd=self._make_checkout("checkout2"), issue=6)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        for name in ("o-r-issue-5-a1", "o-r-issue-6-a1"):
            receipt = json.loads(
                (self.state / "jobs" / name / "receipt.json").read_text()
            )
            self.assertEqual(receipt["state"], "active", name)
        # Both run locks released by the verb's exit trap.
        for name in ("o-r-issue-5-a1", "o-r-issue-6-a1"):
            self.assertFalse((self.state / "jobs" / name / "run.lock").exists(), name)

    def test_same_checkout_second_job_refused(self):
        # Job-scoped locking must not weaken the workspace rule: a second
        # job over the live job's checkout is refused before any spend.
        p = self._run(1, self.env)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        p = self._run(1, self.env, issue=6)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("shared with live job", p.stderr + p.stdout)
        self.assertIn("o-r-issue-5-a1", p.stderr + p.stdout)
        self.assertFalse((self.state / "jobs" / "o-r-issue-6-a1").exists())

    def test_injected_deadline_beats_worker_config(self):
        # A config-file entry must not override an explicitly injected env
        # value — the coordinator owns the deadline. The config still
        # applies when nothing is injected (worker-local tuning).
        cfg = self.state / "factory.conf"
        cfg.write_text("FACTORY_DEADLINE_MINUTES=45\n")
        env = {
            **self.env,
            "FACTORY_CONFIG": str(cfg),
            "FACTORY_DEADLINE_MINUTES": "240",
        }
        p = self._run(1, env)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        meta = json.loads((self.state / "jobs/o-r-issue-5-a1/meta.json").read_text())
        self.assertEqual(meta["stopDeadlineMinutesFromSubmit"], 240)
        # Same config, nothing injected: the worker-local value applies.
        # (`run` dirties a checkout — second run gets a fresh one; the
        # first job's still-active receipt no longer gates admission —
        # locking is job-scoped.)
        env2 = {**self.env, "FACTORY_CONFIG": str(cfg)}
        p = self._run(2, env2, cwd=self._make_checkout("checkout2"))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        meta = json.loads((self.state / "jobs/o-r-issue-5-a2/meta.json").read_text())
        self.assertEqual(meta["stopDeadlineMinutesFromSubmit"], 45)

    def test_v16_omits_size_and_records_working_branch_head(self):
        # zeroshot >=12: sizes are target-owned — emitting "medium" fails
        # local admission ("host" is the catalog's only entry). zeroshot
        # >=16: the pushed PR head is the checked-out branch, frozen into
        # meta.deliveryHead at submit so ownership checks never guess.
        env = {**self.env, "FAKE_ZS_VERSION": "16.0.0"}
        p = self._run(1, env)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        job = self.state / "jobs" / "o-r-issue-5-a1"
        runtime = json.loads((job / "runtime.json").read_text())
        self.assertNotIn("size", runtime)
        meta = json.loads((job / "meta.json").read_text())
        self.assertEqual(meta["deliveryHead"], meta["featureBranch"])
        self.assertIsNone(meta["runtime"]["size"])

    def test_v11_emits_size_and_records_managed_head(self):
        # The <=11 contract stays intact for the current pin: the required
        # enum size is emitted and the managed zeroshot/v2-<sha> head is
        # derived once the run id lands.
        p = self._run(1, self.env)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        job = self.state / "jobs" / "o-r-issue-5-a1"
        runtime = json.loads((job / "runtime.json").read_text())
        self.assertEqual(runtime["size"], "medium")
        meta = json.loads((job / "meta.json").read_text())
        self.assertEqual(
            meta["deliveryHead"], delivery_head_branch("run-o-r-issue-5-a1")
        )

    def test_explicit_run_size_warns_on_v16(self):
        env = {**self.env, "FAKE_ZS_VERSION": "16.0.0", "FACTORY_RUN_SIZE": "small"}
        p = self._run(1, env)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("FACTORY_RUN_SIZE ignored", p.stderr + p.stdout)
        runtime = json.loads(
            (self.state / "jobs/o-r-issue-5-a1/runtime.json").read_text()
        )
        self.assertNotIn("size", runtime)

    def _commit_factory_dir(self) -> None:
        ws = self.checkout
        (ws / ".agents/skills/bar").mkdir(parents=True)
        (ws / ".agents/skills/bar/SKILL.md").write_text(
            "---\nmetadata:\n  factory.nodes: reviewers\n---\n"
        )
        (ws / ".factory/skills/foo").mkdir(parents=True)
        (ws / ".factory/skills/foo/SKILL.md").write_text(
            "---\nmetadata:\n  factory.nodes: [worker, reviewers]\n---\n"
        )
        (ws / ".factory/extensions").mkdir(parents=True)
        (ws / ".factory/extensions/x.ts").write_text("// ext")
        (ws / ".factory/factory.json").write_text(
            json.dumps(
                {"skills": [{"path": ".agents/skills/bar", "nodes": ["worker"]}]}
            )
        )
        subprocess.run(
            ["git", "-C", str(ws), "add", "-A"], check=True, capture_output=True
        )
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=t@t",
                "-c",
                "user.name=t",
                "-C",
                str(ws),
                "commit",
                "-m",
                "factory resources",
            ],
            check=True,
            capture_output=True,
        )

    def test_repo_resources_merge_into_rendered_runtime(self):
        self._commit_factory_dir()
        p = self._run(1, self.env)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        job = self.state / "jobs" / "o-r-issue-5-a1"
        runtime = json.loads((job / "runtime.json").read_text())
        args = {
            n: runtime["nodes"][n]["harnessConfig"]["args"]
            for n in ("worker", "acceptance", "code")
        }
        bar = str((self.checkout / ".agents/skills/bar").resolve())
        foo = str((self.checkout / ".factory/skills/foo").resolve())
        ext = str((self.checkout / ".factory/extensions/x.ts").resolve())
        # The manifest pins bar to worker only (its own frontmatter's
        # `reviewers` loses); foo's [worker, reviewers] spans all three.
        self.assertIn(bar, args["worker"])
        self.assertNotIn(bar, args["acceptance"])
        self.assertNotIn(bar, args["code"])
        self.assertIn(foo, args["worker"])
        self.assertIn(foo, args["acceptance"])
        self.assertIn(foo, args["code"])
        self.assertIn(ext, args["worker"])
        self.assertIn(ext, args["acceptance"])
        self.assertIn(ext, args["code"])
        # Each lands as a --skill/--extension pair, not a bare token,
        # and every repo arg lands AFTER the template's own guardrail
        # flags (additive append, never a replacement).
        for node_args in args.values():
            self.assertEqual(node_args[0], "--no-skills", node_args)
        pairs = list(zip(args["worker"], args["worker"][1:], strict=False))
        self.assertIn(("--skill", bar), pairs)
        self.assertIn(("--extension", ext), pairs)
        self.assertIn("3 resource(s)", p.stdout + p.stderr)
        # Evidence: meta records the resolved sets verbatim.
        meta = json.loads((job / "meta.json").read_text())
        rr = meta["runtime"]["repoResources"]
        self.assertEqual(rr["worker"], [bar, foo])
        self.assertEqual(rr["extensions"], [ext])

    def test_malformed_repo_resources_fail_closed(self):
        (self.checkout / ".factory/skills").mkdir(parents=True)
        (self.checkout / ".factory/skills/loose.txt").write_text("x")
        subprocess.run(
            ["git", "-C", str(self.checkout), "add", "-A"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=t@t",
                "-c",
                "user.name=t",
                "-C",
                str(self.checkout),
                "commit",
                "-m",
                "bad",
            ],
            check=True,
            capture_output=True,
        )
        p = self._run(1, self.env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("loose.txt", p.stderr)
        job = self.state / "jobs" / "o-r-issue-5-a1"
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["state"], "failed")
        # The failure aborts before any spend: the run lock is released
        # by the verb's exit trap and the zeroshot stub was never invoked.
        self.assertFalse((job / "run.lock").exists())
        self.assertFalse(self.env_log.exists())
        self.assertFalse((job / "runtime.json").exists())
