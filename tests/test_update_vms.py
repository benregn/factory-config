import json
import shutil
import subprocess
import tempfile
import time
import unittest

from factory_job_test_support import *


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
        (self.bump / "devenv.lock").write_text(
            json.dumps(
                {
                    "root": "root",
                    "nodes": {
                        "root": {"inputs": {"software-factory": "software-factory"}},
                        "software-factory": {"locked": {"rev": "aaaaaaaabbbbbbbb"}},
                    },
                }
            )
        )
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
        write_exe(
            bins / "devenv",
            """#!/usr/bin/env bash
if [ "$1" = "update" ]; then
  python3 -c 'import json; p="devenv.lock"; d=json.load(open(p)); \\
  d["nodes"]["software-factory"]["locked"]["rev"]="ccccccccdddddddd"; \\
  open(p,"w").write(json.dumps(d, indent=2)+"\\n")'
fi
""",
        )
        self.env = {**os.environ, "PATH": f"{bins}:{os.environ['PATH']}"}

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
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
        )

    @staticmethod
    def _git_out(cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def _update(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "bash",
                str(self.home / "update-vms.sh"),
                "--skip-control",
                "--skip-worker",
                "--bump",
                str(self.bump),
                *args,
            ],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )

    def test_bump_refuses_unrelated_staged_changes(self):
        # An index carrying anything but devenv.lock must abort before the
        # update runs — never sweep a stranger's staged work into the push.
        (self.bump / "unrelated.txt").write_text("x")
        self._git(self.bump, "add", "unrelated.txt")
        p = self._update()
        self.assertEqual(p.returncode, 1)
        self.assertIn("needs a clean tracked checkout", p.stderr + p.stdout)
        self.assertEqual(
            self._git_out(self.bump, "rev-parse", "HEAD"),
            self._git_out(self.bump_origin, "rev-parse", "main"),
        )

    def test_bump_commit_is_scoped_to_the_lockfile(self):
        # A dirty-but-unstaged tree is fine — and the pathspec-scoped
        # commit carries the lockfile alone even if the index drifts.
        (self.bump / "unrelated.txt").write_text("x")
        p = self._update()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Published software-factory pin cccccccc", p.stderr)
        self.assertEqual(
            self._git_out(self.bump, "diff", "--name-only", "HEAD~1", "HEAD"),
            "devenv.lock",
        )
        pushed = self._git_out(self.bump_origin, "show", "main:devenv.lock")
        self.assertIn("cccccccc", pushed)
        p2 = subprocess.run(
            [
                "git",
                "-C",
                str(self.bump_origin),
                "cat-file",
                "-e",
                "main:unrelated.txt",
            ],
            capture_output=True,
            check=False,
        )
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
        self.control_repo = root / "control-repo"
        self._git(root, "clone", str(root / "home-origin.git"), str(self.control_repo))
        self.worker_driver = self._repo(root / "worker-driver", root)
        (self.worker_driver / "devenv.lock").write_text(
            json.dumps(
                {
                    "root": "root",
                    "nodes": {
                        "root": {"inputs": {"software-factory": "software-factory"}},
                        "software-factory": {"locked": {"rev": "aaaaaaaabbbbbbbb"}},
                    },
                }
            )
        )
        self._git(self.worker_driver, "add", "devenv.lock")
        self._git(self.worker_driver, "commit", "-m", "lock")
        self._git(self.worker_driver, "push", "-q", "-u", "origin", "main")
        # Stub bins: ssh executes the remote argv locally; systemctl /
        # journalctl / sleep / devenv emulate the remote services. The
        # dashboard unit "exists" while $DASH_PRESENT exists; restart and
        # is-active fail while $DASH_FAIL exists.
        self.bins = root / "bin"
        self.bins.mkdir()
        write_exe(
            self.bins / "ssh",
            """#!/usr/bin/env bash
remote="${!#}"
exec bash -c "$remote"
""",
        )
        write_exe(
            self.bins / "systemctl",
            """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$SYSTEMCTL_LOG"
[ "${1:-}" = "--user" ] || exit 0
verb="$2"; unit="${!#}"
case "$verb" in
  show)           if [ "$3" = --property=WorkingDirectory ]; then
                    printf '%s\\n' "$FACTORY_CONTROL_REPO"
                  elif [ "$unit" = factory-dashboard.service ] && [ ! -e "$DASH_PRESENT" ]; then
                    echo not-found
                  else
                    echo loaded
                  fi ;;
  restart|is-active)
                  [ "$unit" = factory-dashboard.service ] \\
                    && [ -e "$DASH_FAIL" ] && exit 1; exit 0 ;;
  *)              exit 0 ;;
esac
""",
        )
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
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
        )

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
        env = {
            **os.environ,
            "PATH": f"{self.bins}:{os.environ['PATH']}",
            "FACTORY_CONTROL_HOST": "ctl",
            "FACTORY_WORKER_HOST": "wkr",
            "FACTORY_CONTROL_REPO": str(self.control_repo),
            "FACTORY_WORKER_DRIVER": str(self.worker_driver),
            "FACTORY_DEVENV_BIN": "devenv",
            "SYSTEMCTL_LOG": str(self.syslog),
            "DASH_PRESENT": str(self.tmp / "dash-present"),
            "DASH_FAIL": str(self.tmp / "dash-fail"),
        }
        return subprocess.run(
            ["bash", str(self.home / "update-vms.sh")],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def _logged_systemctl(self) -> str:
        return self.syslog.read_text() if self.syslog.exists() else ""

    def test_installed_unit_is_restarted_and_reports_active(self):
        (self.tmp / "dash-present").touch()
        p = self._deploy()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("dashboard-active", p.stdout)
        self.assertIn("restart factory-dashboard.service", self._logged_systemctl())

    def test_missing_unit_warns_and_never_restarts(self):
        # A control VM bootstrapped before the dashboard has no unit: the
        # deploy must succeed with a pointer at bootstrap, not a restart.
        p = self._deploy()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("factory-dashboard.service not installed", p.stderr)
        self.assertNotIn("restart factory-dashboard.service", self._logged_systemctl())

    def test_restart_failure_warns_but_deploy_continues(self):
        (self.tmp / "dash-present").touch()
        (self.tmp / "dash-fail").touch()
        p = self._deploy()
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("WARN dashboard not active", p.stderr)
        self.assertIn("== done", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
