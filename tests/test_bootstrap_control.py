"""Offline bootstrap tests; run as a non-root user with Bash >= 4 and Git."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "bootstrap-control.sh"
BASH: str = shutil.which("bash") or ""
GIT: str = shutil.which("git") or ""  # tests shell out to real git


@unittest.skipIf(os.geteuid() == 0, "bootstrap must run as a non-root user")
class ControlBootstrapTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home = root / "control % home"
        self.home.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        self.repo = root / "fixture"
        self.repo.mkdir()
        self.log = root / "log"
        self.log.touch()
        self.app = root / "app.pem"
        self.app.write_text("test key\n")
        self.token = root / "token with spaces"
        self.token.write_text("ghs_fixture\n")
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "LOG": str(self.log),
            "FIXTURE": str(self.repo),
            "REAL_GIT": GIT,
            "REAL_PYTHON": sys.executable,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "README").write_text("fixture\n")
        (self.repo / ".gitignore").write_text("local-cache\n")
        for entrypoint in (
            "factory/control/coordinator.py",
            "factory/dashboard/dashboard.py",
        ):
            path = self.repo / entrypoint
            path.parent.mkdir(parents=True)
            path.write_text("pass\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "fixture")
        self.stub("uname", "echo Linux")
        if not shutil.which("flock"):
            self.stub("flock", "exit 0")
        # The script targets a GNU userland (mv -T, cat/chmod --); on macOS
        # bridge brew coreutils' g-prefixed binaries into the stub bin.
        for tool in ("mv", "cat", "chmod"):
            gnu = shutil.which(f"g{tool}")
            if gnu:
                (self.bin / tool).symlink_to(gnu)
        self.stub(
            "ssh-keygen",
            """
for arg; do last=$arg; done
if [ "$1" = -y ]; then echo 'fixture.public'; else
  printf 'private\\n' > "$last"; printf 'fixture.public\\n' > "$last.pub"
fi
""",
        )
        self.stub(
            "curl",
            """
case "$*" in */integrations) echo '{"type":"github"}';; *) exit 99;; esac
""",
        )
        self.stub(
            "git",
            """
args=()
while (( $# )) && [[ $1 != fetch ]]; do args+=("$1"); shift; done
if [[ ${1:-} == fetch ]]; then
    echo fetch >> "$LOG"
    if [ -n "${FACTORY_BOOTSTRAP_TOKEN_FILE:-}" ]; then
      # Exercise Git's real credential protocol offline with the supplied flags.
      creds=$(printf 'protocol=https\\nhost=github.com\\npath=benregn/factory-config.git\\n\\n' |
        "$REAL_GIT" "${args[@]}" credential fill) || exit 90
      [[ "$creds" == *$'\\npassword=ghs_fixture' ]] || exit 91
      wrong=$(printf 'protocol=https\\nhost=github.com\\npath=unrelated/repo.git\\n\\n' |
        "$REAL_GIT" "${args[@]}" credential fill 2>/dev/null) && exit 92
      [[ "$wrong" != *ghs_fixture* ]] || exit 93
      echo token-scoped >> "$LOG"
    fi
    if [[ ${FAIL_FETCH:-0} != 0 ]]; then exit "$FAIL_FETCH"; fi
    exec "$REAL_GIT" \
      -c "url.$FIXTURE.insteadOf=https://github.com/benregn/factory-config.git" \
      -c "url.$FIXTURE.insteadOf=https://github.int.exe.xyz/benregn/factory-config.git" \
      "${args[@]}" "$@"
fi
exec "$REAL_GIT" "${args[@]}"
""",
        )
        self.stub("nix", "echo 'nix (Nix) 2.35.6'")
        self.stub(
            "devenv",
            """
case "$*" in
  --version) echo 'devenv 2.4.0';;
  '--profile control shell -- python3 -c '*)
    echo build >> "$LOG"
    [[ ${FAIL_BUILD:-0} == 0 ]] || exit "$FAIL_BUILD"
    shift 5
    exec "$REAL_PYTHON" "$@";;
  '--profile control shell -- contrib/mint-app-token.sh '*|\
  '--profile control shell -- ./custom-mint '*)
    [[ "$*" == *'--repos owner/repo --role control' ]] || exit 94
    echo "mint $5" >> "$LOG"; echo ghs_discard; exit "${FAIL_MINT:-0}";;
  *) exit 94;;
esac
""",
        )
        self.stub(
            "ssh",
            """
case "$*" in *'StrictHostKeyChecking=yes'*'UpdateHostKeys=no'*'ControlPath=none'*'IdentityAgent=none'*'-- worker true') ;;
  *) exit 95;; esac
echo ssh >> "$LOG"
exit "${FAIL_SSH:-0}"
""",
        )
        self.stub(
            "systemctl",
            """
echo "$*" >> "$LOG"
case "$*" in
  *show-environment*) exit "${FAIL_MANAGER:-0}";;
  *restart*) exit "${FAIL_RESTART:-0}";;
esac
""",
        )
        self.stub(
            "loginctl",
            """
echo "loginctl $*" >> "$LOG"
case "$1" in show-user) echo no;; esac
""",
        )
        self.checkout = self.home / "factory-control/factory-config"
        self.config = self.home / ".config/factory-control"
        self.units = self.home / ".config/systemd/user"
        self.flags = (
            "--repo",
            "owner/repo",
            "--worker",
            "worker",
            "--app-id",
            "123",
            "--installation-id",
            "456",
            "--app-key",
            str(self.app),
        )

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{BASH}\n{body}\n")
        path.chmod(0o755)

    def git(self, path, *args):
        return subprocess.check_output(
            [GIT, "-C", path, *args], env=self.env, text=True
        ).strip()

    def run_bootstrap(self, *args, success=True, **overrides):
        result = subprocess.run(
            [BASH, SCRIPT, *args],
            env=self.env | overrides,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_prepare_and_rerun(self):
        self.run_bootstrap(*self.flags)
        env = self.config / "env"
        before = env.read_bytes()
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE((self.config / "app.private-key.pem").stat().st_mode), 0o600
        )
        self.assertNotIn("loginctl", self.log.read_text())
        self.assertNotIn("--user enable", self.log.read_text())
        self.assertNotIn("--user restart", self.log.read_text())
        self.assertFalse((self.home / ".ssh/known_hosts").exists())
        unit = (self.units / "factory-coordinator.service").read_text()
        self.assertIn("WorkingDirectory=" + str(self.checkout).replace("%", "%%"), unit)
        self.assertIn(f'ExecStart=":{self.bin}/devenv"', unit)
        self.assertIn("NIX_CONFIG=extra-experimental-features", unit)
        ssh_config = self.home / ".ssh/config"
        original = ssh_config.read_bytes()
        self.assertIn(b"StrictHostKeyChecking yes", original)
        (self.home / ".ssh/factory-control.pub").unlink()
        self.run_bootstrap("--repo", "other/repo", "--worker", "different")
        self.assertEqual(env.read_bytes(), before)
        self.assertEqual(ssh_config.read_bytes(), original)
        self.assertTrue((self.home / ".ssh/factory-control.pub").is_file())

    def test_start_follows_build_mint_and_ssh(self):
        output = self.run_bootstrap(*self.flags, "--start")
        actions = self.log.read_text().splitlines()
        for required in ("ssh", "build", "mint contrib/mint-app-token.sh"):
            self.assertLess(
                actions.index(required), actions.index("--user daemon-reload")
            )
        self.assertIn("PASS active and enabled", output)
        self.assertNotIn("ghs_discard", output)

    def test_start_rejects_unready_setup(self):
        for failure in ("FAIL_BUILD", "FAIL_MINT", "FAIL_SSH"):
            with self.subTest(failure=failure):
                self.run_bootstrap(
                    *self.flags, "--start", success=False, **{failure: "1"}
                )
                self.assertFalse(self.units.exists())
                self.assertNotIn("--user", self.log.read_text())

    def test_start_propagates_restart_failure_without_enabling(self):
        output = self.run_bootstrap(
            *self.flags, "--start", success=False, FAIL_RESTART="1"
        )
        self.assertIn("start failed", output)
        self.assertNotIn("--user enable", self.log.read_text())

    def test_invalid_or_dirty_checkout_never_reaches_services(self):
        self.run_bootstrap(*self.flags, "--rev", "does-not-exist", success=False)
        self.assertFalse(self.checkout.exists())
        self.run_bootstrap(*self.flags)
        self.log.write_text("")
        self.run_bootstrap(success=False, FAIL_FETCH="1")
        self.assertNotIn("build", self.log.read_text())
        (self.checkout / "README").write_text("local change\n")
        output = self.run_bootstrap(success=False)
        self.assertIn("local changes", output)
        self.assertEqual((self.checkout / "README").read_text(), "local change\n")

    def test_start_with_unavailable_manager_leaves_existing_units_alone(self):
        self.run_bootstrap(*self.flags)
        unit = self.units / "factory-coordinator.service"
        unit.write_text("existing unit\n")
        self.log.write_text("")
        output = self.run_bootstrap("--start", success=False, FAIL_MANAGER="1")
        self.assertIn("accessible systemd user manager", output)
        self.assertEqual(unit.read_text(), "existing unit\n")
        self.assertNotIn("--user daemon-reload", self.log.read_text())

    def test_start_checks_effective_mint_command(self):
        self.run_bootstrap(*self.flags)
        env = self.config / "env"
        with env.open("a") as f:
            f.write("FACTORY_CONTROL_MINT_BIN=./custom-mint\n")
        self.log.write_text("")
        self.run_bootstrap("--start")
        self.assertIn("mint ./custom-mint", self.log.read_text())

    def test_start_rejects_broken_service_entrypoint(self):
        (self.repo / "factory/dashboard/dashboard.py").write_text("syntax error!\n")
        self.git(self.repo, "commit", "-am", "break dashboard")
        output = self.run_bootstrap(*self.flags, "--start", success=False)
        self.assertIn("service entrypoint check failed", output)
        self.assertFalse(self.units.exists())

    def test_moving_tag_uses_remote_commit_and_deleted_tag_fails(self):
        self.git(self.repo, "tag", "deploy")
        self.run_bootstrap(*self.flags, "--rev", "refs/tags/deploy")
        old = self.git(self.checkout, "rev-parse", "HEAD")
        self.git(self.checkout, "tag", "deploy", old)
        self.git(self.repo, "commit", "--allow-empty", "-m", "new release")
        new = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "tag", "-f", "deploy", new)
        self.run_bootstrap("--rev", "refs/tags/deploy")
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), new)
        self.assertEqual(self.git(self.checkout, "rev-parse", "refs/tags/deploy"), old)
        self.git(self.repo, "tag", "-d", "deploy")
        self.run_bootstrap("--rev", "refs/tags/deploy", success=False)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), new)

    def test_full_sha_can_be_reused_offline(self):
        sha = self.git(self.repo, "rev-parse", "HEAD")
        self.run_bootstrap(*self.flags, "--rev", sha)
        self.log.write_text("")
        self.run_bootstrap("--rev", sha.upper(), FAIL_FETCH="1")
        self.assertNotIn("fetch", self.log.read_text())
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), sha)

    def test_checkout_preserves_ignored_files(self):
        self.run_bootstrap(*self.flags)
        head = self.git(self.checkout, "rev-parse", "HEAD")
        local_cache = self.checkout / "local-cache"
        local_cache.write_text("operator data\n")
        (self.repo / "local-cache").write_text("now tracked upstream\n")
        self.git(self.repo, "add", "-f", "local-cache")
        self.git(self.repo, "commit", "-m", "track previously ignored path")
        self.run_bootstrap(success=False)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
        self.assertEqual(local_cache.read_text(), "operator data\n")

    def test_clone_token_is_not_persisted(self):
        output = self.run_bootstrap(*self.flags, "--token-file", str(self.token))
        self.assertIn("token-scoped", self.log.read_text())
        self.assertNotIn("ghs_fixture", output)
        self.assertNotIn("credential", (self.checkout / ".git/config").read_text())
        self.assertFalse((self.home / ".local/state/factory-control/secrets").exists())

    def test_invalid_args_and_linked_secret_target(self):
        self.assertIn(
            "requires a value", self.run_bootstrap("--worker", "--start", success=False)
        )
        self.assertIn("first run", self.run_bootstrap(success=False))
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "app.private-key.pem").symlink_to(self.token)
        self.assertIn(
            "expected an owned regular file",
            self.run_bootstrap(*self.flags, success=False),
        )
        self.assertEqual(self.token.read_text(), "ghs_fixture\n")


if __name__ == "__main__":
    unittest.main()
