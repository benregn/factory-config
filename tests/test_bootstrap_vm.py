"""Offline CLI tests. Requires Bash 4+, Git, jq and GNU coreutils."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "bootstrap-vm.sh"
GIT: str = shutil.which("git") or ""  # tests shell out to real git


class BootstrapVMTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.commands = self.home / "bin"
        self.commands.mkdir()
        self.config = self.home / ".config/factory/config"
        self.driver = self.home / "factory-work/_driver"
        self.log = self.home / "git.log"
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.commands}:{os.environ['PATH']}",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
            "REAL_GIT": GIT,
            "GIT_LOG": str(self.log),
            "NIX_VERSION": "2.35.4",
            "REFLECTION": json.dumps({"integrations": []}),
            "MODELS": '{"data":[]}',
        }
        # The script targets Linux VMs and uses GNU coreutils flags
        # (realpath -m, stat -c, timeout, chmod --); on macOS bridge the
        # brew coreutils g-prefixed binaries into the stub bin.
        for tool in ("realpath", "stat", "timeout", "chmod"):
            gnu = shutil.which(f"g{tool}")
            if gnu:
                (self.commands / tool).symlink_to(gnu)
        self.stub("uname", 'case "$1" in -s) echo Linux;; -m) echo x86_64;; esac')
        self.stub("id", 'case "$1" in -u) echo 1000;; -un) echo worker;; esac')
        self.stub(
            "devenv", 'echo "devenv ${TEST_DEVENV_VERSION:-2.4.0} (x86_64-linux)"'
        )
        self.stub("df", 'echo "test filesystem"')
        self.stub(
            "loginctl", '[[ "$*" = "show-user worker -p Linger --value" ]] && echo yes'
        )
        self.stub("gh", '[[ "$1" = api && "$GH_HOST" = *.int.exe.xyz ]]')
        self.stub("sudo", 'echo "unexpected sudo" >&2; exit 99')
        self.stub(
            "curl",
            """
case "${*: -1}" in
  https://reflection.int.exe.xyz/integrations) printf '%s' "$REFLECTION";;
  https://*.int.exe.xyz/v1/models) printf '%s' "$MODELS";;
  *) exit 1;;
esac
""",
        )
        self.stub(
            "nix",
            """
case "$*" in
  --version) echo "nix (Nix) $NIX_VERSION";;
  *'store info --json') printf '{"trusted":%s}\\n' "${TRUSTED:-true}";;
  *'config show --json')
    if [ "${NIX_USER_CONF_FILES:-}" = /dev/null ]; then
      printf '%s' "$SYSTEM_SETTINGS"
    else
      conf="${XDG_CONFIG_HOME:-$HOME/.config}/nix/nix.conf"
      features="${FEATURES:-nix-command flakes}"
      if [[ " $features " != *' nix-command '* && "$1" = config ]] &&
          ! grep -q nix-command "$conf" 2>/dev/null; then exit 1; fi
      for f in nix-command flakes; do
        if grep -qw "$f" "$conf" 2>/dev/null || [[ " $features " = *" $f "* ]]; then
          args+=("$f")
        fi
      done
      printf '%s\\n' "${args[@]}" | jq -Rn '{"experimental-features":{value:[inputs]}}'
    fi;;
  *) exit 1;;
esac
""",
        )
        self.stub(
            "git",
            """
printf '%s\\n' "$*" >> "$GIT_LOG"
if [[ " $* " = *' clone -- '* ]]; then
  if [[ "$*" = *github.com* ]]; then
    [[ -n "$FACTORY_BOOTSTRAP_TOKEN_FILE" && "$*" = *credential.helper=* ]] || exit 1
  fi
  "$REAL_GIT" init -q "${*: -1}"
  "$REAL_GIT" -C "${*: -1}" remote add origin "${@: -2:1}"
elif [[ " $* " != *' ls-remote '* || " $* " = *' ls-remote --get-url '* ]]; then
  exec "$REAL_GIT" "$@"
fi
""",
        )

    def stub(self, name, body):
        path = self.commands / name
        path.write_text("#!/usr/bin/env bash\nset -e\n" + body + "\n")
        path.chmod(0o700)

    def run_bootstrap(self, *args, error=None):
        result = subprocess.run(
            ["bash", str(SCRIPT), *args],
            env=self.env,
            cwd=self.home,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        output = result.stdout + result.stderr
        if error is None:
            self.assertEqual(result.returncode, 0, output)
            self.assertNotIn("unexpected sudo", output)
        else:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(error, output)
            self.assertNotIn("Bootstrap complete", output)
        return output

    def reflection(self, *entries):
        self.env["REFLECTION"] = json.dumps({"integrations": entries})

    def test_usage_and_version_checks(self):
        self.assertIn("Usage", self.run_bootstrap("--help"))
        self.run_bootstrap("--driver-repo", error="requires OWNER/REPO")
        self.run_bootstrap(
            "--driver-repo", "https://github.com/acme/repo", error="requires OWNER/REPO"
        )
        self.env["NIX_VERSION"] = "2.34.9"
        self.run_bootstrap(error="Nix 2.35 or newer")
        self.env["NIX_VERSION"] = "2.36.0"
        self.env["TEST_DEVENV_VERSION"] = "2.4.1"
        self.run_bootstrap(error="expected devenv 2.4.0")
        self.assertFalse(self.config.exists())

    def test_untrusted_daemon_requires_signed_caches(self):
        self.env.update(TRUSTED="false", SYSTEM_SETTINGS="{}")
        self.run_bootstrap(error="configure those caches")
        self.assertFalse(self.config.exists())
        self.env["SYSTEM_SETTINGS"] = json.dumps(
            {
                "substituters": {
                    "value": ["https://devenv.cachix.org/", "https://cachix.cachix.org"]
                },
                "trusted-substituters": {"value": []},
                "trusted-public-keys": {
                    "value": [
                        "devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw=",
                        "cachix.cachix.org-1:eWNHQldwUO7G2VkjpnjDbWwy4KQ/HNxht7H4SSoMckM=",
                    ]
                },
            }
        )
        self.assertIn("system Nix policy lists", self.run_bootstrap())

    def test_xdg_features_and_rerun(self):
        xdg = self.home / "xdg"
        nix_conf = xdg / "nix/nix.conf"
        nix_conf.parent.mkdir(parents=True)
        nix_conf.write_text("experimental-features = fetch-tree")
        self.env.update(XDG_CONFIG_HOME=str(xdg), FEATURES="fetch-tree")
        self.run_bootstrap()
        before = nix_conf.read_text(), (self.home / ".ssh/known_hosts").read_text()
        self.assertIn("extra-experimental-features = nix-command flakes", before[0])
        self.assertIn("github.com ssh-ed25519", before[1])
        self.run_bootstrap()
        self.assertEqual(
            before, (nix_conf.read_text(), (self.home / ".ssh/known_hosts").read_text())
        )

    def test_proxy_and_model_are_scoped_and_rerunnable(self):
        self.reflection(
            {
                "type": "github",
                "help": "git clone https://github.int.exe.xyz/acme/other.git",
            },
            {
                "type": "github",
                "help": "git clone https://repos.int.exe.xyz/acme/driver.git",
                "comment": "https://unrelated.example",
            },
            {"type": "llm", "help": "curl https://models.int.exe.xyz/v1/models"},
        )
        self.env["MODELS"] = json.dumps(
            {"data": [{"id": "bad model"}, {"id": "vendor/model+v1"}]}
        )
        self.run_bootstrap("--driver-repo", "acme/driver")
        before = self.config.read_text(), (self.home / ".gitconfig").read_text()
        self.assertIn("GH_HOST=repos.int.exe.xyz", before[0])
        self.assertIn("FACTORY_PI_MODEL=vendor/model+v1", before[0])
        self.assertIn(
            "FACTORY_GATEWAY_BASE_URL=https://models.int.exe.xyz/v1", before[0]
        )
        self.assertIn(
            "clone -- https://repos.int.exe.xyz/acme/driver.git", self.log.read_text()
        )
        self.assertFalse((self.home / ".profile").exists())
        self.run_bootstrap("--driver-repo", "Acme/Driver")
        self.assertEqual(
            before, (self.config.read_text(), (self.home / ".gitconfig").read_text())
        )
        self.run_bootstrap(
            "--driver-repo",
            "acme/driver-x",
            error="existing _driver must be a checkout of",
        )

    def test_conflicting_ssh_rules_are_not_replaced(self):
        self.reflection(
            {
                "type": "github",
                "help": "git clone https://github.int.exe.xyz/acme/driver.git",
            }
        )
        git_config = self.home / ".gitconfig"
        for prefix in ("ssh://git@github.com/", "git@github.com:acme/"):
            with self.subTest(prefix=prefix):
                before = f'[url "https://old.int.exe.xyz/"]\n\tinsteadOf = {prefix}\n'
                git_config.write_text(before)
                self.run_bootstrap(
                    "--driver-repo",
                    "acme/driver",
                    error="conflicting Git insteadOf rule",
                )
                self.assertEqual(git_config.read_text(), before)
                self.assertFalse(self.driver.exists())
                self.assertFalse(self.config.exists())

    def test_https_rewrite_is_rejected_before_cloning(self):
        (self.home / ".gitconfig").write_text(
            '[url "https://mirror.example/"]\n\tinsteadOf = https://github.com/\n'
        )
        self.run_bootstrap(
            "--driver-repo", "acme/driver", error="conflicting Git insteadOf rule"
        )
        self.assertNotIn("clone --", self.log.read_text())
        self.assertFalse(self.config.exists())

    def test_existing_driver_with_multiple_origins_is_rejected(self):
        self.reflection(
            {
                "type": "github",
                "help": "git clone https://github.int.exe.xyz/acme/driver.git",
            }
        )
        self.driver.mkdir(parents=True)
        subprocess.run([GIT, "init", "-q", str(self.driver)], env=self.env, check=True)
        for url in (
            "https://github.int.exe.xyz/acme/other.git",
            "https://github.int.exe.xyz/acme/driver.git",
        ):
            subprocess.run(
                [
                    GIT,
                    "-C",
                    str(self.driver),
                    "config",
                    "--add",
                    "remote.origin.url",
                    url,
                ],
                env=self.env,
                check=True,
            )
        self.run_bootstrap(
            "--driver-repo", "acme/driver", error="exactly one origin URL"
        )
        self.assertFalse(self.config.exists())

    def test_failed_discovery_leaves_existing_mode_and_missing_driver_fails(self):
        self.env["REFLECTION"] = "invalid JSON"
        self.run_bootstrap(
            "--driver-repo",
            "acme/driver",
            error="requires an attached GitHub integration",
        )
        self.assertFalse(self.config.exists())
        self.config.write_text("GH_HOST=github.int.exe.xyz")
        self.run_bootstrap()
        self.assertEqual(self.config.read_text(), "GH_HOST=github.int.exe.xyz")

    def test_app_mode_and_private_token(self):
        self.reflection(
            {
                "type": "github",
                "help": "git clone https://github.int.exe.xyz/acme/driver.git",
            }
        )
        self.config.parent.mkdir(parents=True)
        self.config.write_text("GH_HOST=\n")
        token = self.home / ".local/state/factory/secrets/github-token"
        token.parent.mkdir(parents=True)
        token.write_text("fake-test-token")
        token.chmod(0o644)
        self.run_bootstrap("--driver-repo", "acme/driver", error="chmod 600")
        token.chmod(0o600)
        self.run_bootstrap("--driver-repo", "acme/driver")
        log = self.log.read_text()
        self.assertIn("clone -- https://github.com/acme/driver.git", log)
        self.assertNotIn("fake-test-token", log)
        self.assertFalse((self.home / ".gitconfig").exists())

    def test_empty_gh_host_environment_persists_app_mode(self):
        self.reflection(
            {
                "type": "github",
                "help": "git clone https://github.int.exe.xyz/acme/driver.git",
            }
        )
        self.env["GH_HOST"] = ""
        self.run_bootstrap()
        del self.env["GH_HOST"]
        self.run_bootstrap()
        self.assertEqual(self.config.read_text().strip(), "GH_HOST=")
        self.assertFalse((self.home / ".gitconfig").exists())

    def test_environment_only_model_does_not_switch_provider(self):
        self.reflection(
            {"type": "llm", "help": "curl https://llm.int.exe.xyz/v1/models"}
        )
        self.env["FACTORY_PI_MODEL"] = "session/model"
        self.assertIn("gateway defaults skipped", self.run_bootstrap())
        self.assertNotIn("FACTORY_PI_PROVIDER", self.config.read_text())

    def test_empty_model_and_custom_gateway_are_preserved(self):
        self.reflection(
            {"type": "llm", "help": "curl https://llm.int.exe.xyz/v1/models"}
        )
        self.env["MODELS"] = '{"data":[{"id":"discovered/model"}]}'
        self.config.parent.mkdir(parents=True)
        for before in (
            "FACTORY_PI_MODEL=\n",
            "FACTORY_GATEWAY_BASE_URL=https://other.example/v1\n",
        ):
            with self.subTest(config=before):
                self.config.write_text(before)
                self.run_bootstrap()
                self.assertEqual(self.config.read_text(), before)
        self.config.write_text(
            "export FACTORY_PI_MODEL=chosen/model # operator choice\n"
        )
        self.run_bootstrap()
        self.assertIn("FACTORY_PI_PROVIDER=gateway", self.config.read_text())
        self.assertNotIn("discovered/model", self.config.read_text())

    def test_missing_models_do_not_switch_provider(self):
        self.reflection(
            {"type": "llm", "help": "curl https://llm.int.exe.xyz/v1/models"}
        )
        self.env["MODELS"] = "unavailable"
        self.assertIn("no usable model", self.run_bootstrap())
        self.assertNotIn("FACTORY_PI_PROVIDER", self.config.read_text())

    def test_refuses_symlinked_state(self):
        target = self.home / "outside"
        target.mkdir()
        (self.home / "factory-work").symlink_to(target)
        self.run_bootstrap(error="managed path must not traverse symlinks")
        self.assertFalse(self.config.exists())


if __name__ == "__main__":
    unittest.main()
