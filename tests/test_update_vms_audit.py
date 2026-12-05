"""Exercise the deploy CLI with real Git repos and local stand-ins for the VMs."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "update-vms.sh"


def lockfile(rev):
    return json.dumps(
        {
            "root": "root",
            "nodes": {
                "root": {"inputs": {"software-factory": "software-factory"}},
                "software-factory": {"locked": {"rev": rev}},
            },
        }
    )


class UpdateVMsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "remote home"
        self.home.mkdir()
        self.bin = self.home / "mock bin"
        self.bin.mkdir()
        self.log = self.root / "calls"
        self.log.touch()
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            PATH=f"{self.bin}:{os.environ['PATH']}",
            CALL_LOG=str(self.log),
            CONTROL_CHECKOUT=str(self.home / "control's clone"),
            FACTORY_CONTROL_HOST="control",
            FACTORY_WORKER_HOST="worker",
            FACTORY_DEVENV_BIN="~/mock bin/devenv",
            FACTORY_CONTROL_REPO="~/control's clone",
            FACTORY_WORKER_DRIVER="~/worker clone",
        )
        self.mock(
            "ssh",
            """while [ "$1" != -- ]; do shift; done
shift
printf 'ssh %s\\n' "$1" >> "$CALL_LOG"
exec sh -c "$2"
""",
        )
        self.mock(
            "systemctl",
            """echo "systemctl $*" >> "$CALL_LOG"
case "$*" in
  *WorkingDirectory*coordinator*) printf '%s\\n' "${COORDINATOR_DIR:-$CONTROL_CHECKOUT}" ;;
  *WorkingDirectory*dashboard*) printf '%s\\n' "${DASHBOARD_DIR:-$CONTROL_CHECKOUT}" ;;
  *' show '*coordinator*) echo "${COORDINATOR_STATE:-loaded}" ;;
  *' show '*dashboard*) echo "${DASHBOARD_STATE:-loaded}" ;;
  *'is-active'*coordinator*) exit "${COORDINATOR_RESULT:-0}" ;;
  *'restart'*dashboard*) exit "${DASHBOARD_RESULT:-0}" ;;
esac
""",
        )
        self.mock(
            "journalctl",
            'echo "journalctl $*" >> "$CALL_LOG"\nexit "${JOURNAL_RESULT:-0}"\n',
        )
        self.mock("sleep", "exit 0\n")
        self.mock(
            "devenv",
            """echo "devenv $*" >> "$CALL_LOG"
write_lock() {
  printf '{"root":"root","nodes":{"root":{"inputs":{"software-factory":"software-factory"}},"software-factory":{"locked":{"rev":"%s"}}}}\\n' "$1" > devenv.lock
}
case "$*" in
  'update software-factory')
    [ "${BUMP_RESULT:-0}" = 0 ] || exit "$BUMP_RESULT"
    if [ -n "${NEXT_PIN:-}" ]; then
      write_lock "$NEXT_PIN"
    fi ;;
  '--profile factory shell factory help')
    if [ -n "${PROFILE_PIN:-}" ]; then write_lock "$PROFILE_PIN"; fi
    exit "${PROFILE_RESULT:-0}" ;;
  *) exit 99 ;;
esac
""",
        )
        self.local, self.control_origin = self.repo("factory-config", "main")
        self.script = self.local / SCRIPT.name
        shutil.copyfile(SCRIPT, self.script)
        self.git(self.local, "add", SCRIPT.name)
        self.git(self.local, "commit", "-qm", "add deployment script")
        self.git(self.local, "push", "-q")
        self.control = self.home / "control's clone"
        self.git(self.root, "clone", "-q", str(self.control_origin), str(self.control))
        self.bump, self.worker_origin = self.repo("target repo", "release")
        self.worker = self.home / "worker clone"
        self.git(
            self.root,
            "clone",
            "-q",
            "-o",
            "drivers",
            str(self.worker_origin),
            str(self.worker),
        )

    def mock(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    def git(self, cwd, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=cwd,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def repo(self, name, branch):
        source, origin = self.root / name, self.root / f"{name}.git"
        self.git(self.root, "init", "-q", "-b", branch, "--bare", str(origin))
        self.git(self.root, "clone", "-q", str(origin), str(source))
        self.git(source, "config", "user.name", "Test")
        self.git(source, "config", "user.email", "test@example.org")
        self.change_pin(source, "old-pin")
        self.git(source, "push", "-qu", "origin", branch)
        return source, origin

    def change_pin(self, repo, rev):
        (repo / "devenv.lock").write_text(lockfile(rev))
        self.git(repo, "add", "devenv.lock")
        self.git(repo, "commit", "-qm", f"pin {rev}")

    def deploy(self, *args, error=None):
        run = subprocess.run(
            ["bash", str(self.script), *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        output = run.stdout + run.stderr
        if error is None:
            self.assertEqual(run.returncode, 0, output)
        else:
            self.assertNotEqual(run.returncode, 0, output)
            self.assertIn(error, output)
            self.assertNotIn("== done", output)
        return output

    def test_dry_run_does_not_contact_hosts_or_update_git(self):
        self.change_pin(self.local, "unpublished")
        output = self.deploy("--push", "--bump", "target repo", "--dry-run")
        self.assertIn("dry run", output)
        self.assertIn("bump software-factory", output)
        self.assertEqual(self.log.read_text(), "")
        self.assertNotEqual(
            self.git(self.local, "rev-parse", "HEAD"),
            self.git(self.control_origin, "rev-parse", "HEAD"),
        )

    def test_missing_control_host_fails_before_work(self):
        self.env["FACTORY_CONTROL_HOST"] = ""
        self.deploy(
            "--push", "--bump", "target repo", error="invalid or missing control host"
        )
        self.assertEqual(self.log.read_text(), "")

    def test_missing_value_does_not_consume_next_flag(self):
        self.deploy("--worker", "--dry-run", error="--worker needs a value")
        self.assertEqual(self.log.read_text(), "")

    def test_explicitly_skipping_all_work_fails(self):
        self.deploy("--skip-worker", "--skip-control", error="nothing to do")

    def test_bump_relative_path_pushes_to_upstream_and_worker_runs_first(self):
        self.env["NEXT_PIN"] = "new-pin"
        self.git(self.bump, "config", "push.default", "nothing")
        output = self.deploy("--bump", "target repo")
        self.assertIn("old-pin -> new-pin", output)
        self.assertEqual(
            self.git(self.bump, "rev-parse", "HEAD"),
            self.git(self.worker, "rev-parse", "HEAD"),
        )
        self.assertEqual(
            self.git(
                self.bump, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"
            ),
            "devenv.lock",
        )
        log = self.log.read_text()
        self.assertLess(
            log.index("factory help"), log.index("restart factory-coordinator.service")
        )
        self.assertIn("dashboard-active", output)

    def test_noop_bump_checks_pin_without_committing(self):
        before = self.git(self.bump, "rev-parse", "HEAD")
        self.assertIn("Pin already current", self.deploy("--bump", "target repo"))
        self.assertEqual(self.git(self.bump, "rev-parse", "HEAD"), before)

    def test_failed_bump_does_not_deploy(self):
        self.env["BUMP_RESULT"] = "42"
        before = self.git(self.bump, "rev-parse", "HEAD")
        self.deploy("--bump", "target repo", error="devenv update failed")
        self.assertEqual(self.git(self.bump, "rev-parse", "HEAD"), before)
        self.assertNotIn("factory help", self.log.read_text())

    def test_bump_refuses_to_publish_unrelated_local_commits(self):
        self.change_pin(self.bump, "local-only")
        self.deploy("--bump", "target repo", error="not at its upstream tip")
        self.assertNotIn("devenv", self.log.read_text())

    def test_bump_does_not_publish_if_hook_changes_committed_pin(self):
        self.env["NEXT_PIN"] = "new-pin"
        hook = self.bump / ".git" / "hooks" / "pre-commit"
        hook.write_text(
            f"#!/bin/sh\ncat > devenv.lock <<'EOF'\n{lockfile('hook-pin')}\nEOF\ngit add devenv.lock\n"
        )
        hook.chmod(0o755)
        before = self.git(self.worker_origin, "rev-parse", "HEAD")
        self.deploy("--bump", "target repo", error="commit changed the expected pin")
        self.assertEqual(self.git(self.worker_origin, "rev-parse", "HEAD"), before)

    def test_bump_refuses_worker_upstream_with_different_pin(self):
        # Give the alternate upstream the same initial history, but not the bump.
        alt = self.root / "alternate.git"
        self.git(self.root, "clone", "-q", "--bare", str(self.worker_origin), str(alt))
        self.git(self.worker, "remote", "set-url", "drivers", str(alt))
        self.env["NEXT_PIN"] = "new-pin"
        self.deploy(
            "--bump",
            "target repo",
            error="worker upstream has pin old-pin, expected new-pin",
        )
        self.assertNotIn("factory help", self.log.read_text())

    def test_control_dirty_checkout_stops_before_worker_or_push(self):
        (self.control / "local notes").touch()
        self.change_pin(self.local, "unpublished")
        self.deploy("--push", error="control checkout is dirty")
        self.assertEqual(self.log.read_text(), "ssh control\n")
        self.assertNotEqual(
            self.git(self.local, "rev-parse", "HEAD"),
            self.git(self.control_origin, "rev-parse", "HEAD"),
        )

    def test_missing_coordinator_stops_before_worker(self):
        self.env["COORDINATOR_STATE"] = "not-found"
        self.deploy(error="factory-coordinator.service is not loaded")
        self.assertEqual(self.log.read_text().count("ssh "), 1)

    def test_coordinator_in_another_checkout_stops_before_worker_or_push(self):
        self.env["COORDINATOR_DIR"] = str(self.local)
        self.change_pin(self.local, "unpublished")
        before = self.git(self.control_origin, "rev-parse", "HEAD")
        self.deploy(
            "--push", error="coordinator.service WorkingDirectory does not match"
        )
        self.assertNotIn("ssh worker", self.log.read_text())
        self.assertEqual(self.git(self.control_origin, "rev-parse", "HEAD"), before)

    def test_worker_only_does_not_require_published_factory_config(self):
        self.change_pin(self.local, "unpublished")
        self.deploy("--skip-control")
        self.assertNotIn("ssh control", self.log.read_text())

    def test_worker_discards_only_its_modified_lock_on_successful_fetch(self):
        (self.worker / "devenv.lock").write_text("dirty lock")
        self.git(self.worker, "add", "devenv.lock")
        self.change_pin(self.bump, "new-pin")
        self.git(self.bump, "push", "-q")
        self.assertIn("Discarding", self.deploy("--skip-control"))
        self.assertEqual(self.git(self.worker, "status", "--porcelain"), "")
        self.assertIn("new-pin", (self.worker / "devenv.lock").read_text())

    def test_worker_rejects_other_untracked_changes(self):
        (self.worker / "notes:").touch()
        self.deploy("--skip-control", error="worker checkout is dirty")
        self.assertNotIn("factory help", self.log.read_text())

    def test_worker_cleans_lock_when_only_index_differs_from_head(self):
        lock = self.worker / "devenv.lock"
        original = lock.read_bytes()
        lock.write_text("staged change")
        self.git(self.worker, "add", "devenv.lock")
        lock.write_bytes(original)
        self.deploy("--skip-control")
        self.assertEqual(self.git(self.worker, "status", "--porcelain"), "")

    def test_worker_keeps_dirty_lock_on_fetch_failure(self):
        (self.worker / "devenv.lock").write_text("dirty lock")
        self.git(
            self.worker, "remote", "set-url", "drivers", str(self.root / "absent.git")
        )
        self.deploy("--skip-control", error="could not fetch worker upstream")
        self.assertEqual((self.worker / "devenv.lock").read_text(), "dirty lock")

    def test_broken_worker_upstream_stops_before_either_push(self):
        self.change_pin(self.local, "unpublished")
        self.git(
            self.worker, "remote", "set-url", "drivers", str(self.root / "absent.git")
        )
        control_tip = self.git(self.control_origin, "rev-parse", "HEAD")
        bump_tip = self.git(self.worker_origin, "rev-parse", "HEAD")
        self.env["NEXT_PIN"] = "bumped"
        self.deploy(
            "--push", "--bump", "target repo", error="could not fetch worker upstream"
        )
        self.assertEqual(
            self.git(self.control_origin, "rev-parse", "HEAD"), control_tip
        )
        self.assertEqual(self.git(self.worker_origin, "rev-parse", "HEAD"), bump_tip)

    def test_worker_resolves_root_input_instead_of_assuming_a_node_name(self):
        lock = json.loads(lockfile("wrong-node"))
        lock["nodes"]["root"]["inputs"].update(
            {"software-factory": ["alias"], "alias": "software-factory_2"}
        )
        lock["nodes"]["software-factory_2"] = {"locked": {"rev": "resolved-pin"}}
        (self.bump / "devenv.lock").write_text(json.dumps(lock))
        self.git(self.bump, "commit", "-qam", "use a differently named node")
        self.git(self.bump, "push", "-q")
        self.assertIn("old-pin -> resolved-pin", self.deploy("--skip-control"))

    def test_worker_pin_drift_without_bump_never_restarts_control(self):
        self.env["PROFILE_PIN"] = "substituted-pin"
        self.deploy(error="after evaluation has pin substituted-pin, expected old-pin")
        self.assertNotIn("systemctl --user restart", self.log.read_text())

    def test_worker_profile_failure_never_restarts_control(self):
        self.env["PROFILE_RESULT"] = "1"
        self.deploy(error="profile evaluation failed")
        self.assertNotIn("systemctl --user restart", self.log.read_text())

    def test_control_can_pin_then_fast_forward_detached(self):
        previous = self.git(self.control, "rev-parse", "HEAD^")
        self.change_pin(self.local, "unpublished")
        self.deploy("--skip-worker", "--rev", previous)
        self.assertEqual(self.git(self.control, "rev-parse", "HEAD"), previous)
        self.deploy("--skip-worker", "--push")
        self.assertEqual(
            self.git(self.control, "rev-parse", "HEAD"),
            self.git(self.local, "rev-parse", "HEAD"),
        )
        self.assertEqual(self.git(self.control, "branch", "--show-current"), "")

    def test_invalid_control_revision_stops_before_worker(self):
        self.deploy("--rev", "not-a-revision", error="cannot resolve control revision")
        self.assertNotIn("factory help", self.log.read_text())

    def test_control_ahead_of_origin_is_not_reported_as_deployed(self):
        self.change_pin(self.control, "local-only")
        self.deploy(error="ahead of or diverged from origin/main")
        self.assertNotIn("factory help", self.log.read_text())

    def test_diverged_control_stops_before_publishing(self):
        self.change_pin(self.control, "vm-only")
        self.change_pin(self.local, "unpublished")
        before = self.git(self.control_origin, "rev-parse", "HEAD")
        self.deploy("--push", error="ahead of or diverged from origin/main")
        self.assertEqual(self.git(self.control_origin, "rev-parse", "HEAD"), before)
        self.assertNotIn("factory help", self.log.read_text())

    def test_control_reports_coordinator_failure_and_prints_journal(self):
        self.env["COORDINATOR_RESULT"] = "1"
        self.deploy("--skip-worker", error="coordinator.service did not start")
        self.assertIn(
            "journalctl --user -u factory-coordinator.service -n 20",
            self.log.read_text(),
        )
        self.assertNotIn("restart factory-dashboard.service", self.log.read_text())

    def test_dashboard_in_another_checkout_warns_and_is_not_restarted(self):
        self.env["DASHBOARD_DIR"] = str(self.local)
        output = self.deploy("--skip-worker")
        self.assertIn("dashboard.service WorkingDirectory does not match", output)
        self.assertIn("coordinator-active", output)
        self.assertNotIn("restart factory-dashboard.service", self.log.read_text())

    def test_optional_dashboard_and_journal_failures_are_warnings(self):
        self.env.update(JOURNAL_RESULT="1", DASHBOARD_RESULT="1")
        output = self.deploy("--skip-worker")
        self.assertIn("could not read coordinator journal", output)
        self.assertIn("dashboard not active", output)
        self.env["DASHBOARD_STATE"] = "not-found"
        self.assertIn("dashboard.service not installed", self.deploy("--skip-worker"))


if __name__ == "__main__":
    unittest.main()
