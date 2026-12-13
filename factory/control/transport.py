"""External I/O boundary for coordinator operations."""

from __future__ import annotations

import os
import shlex
import subprocess
import time

from .config import Config


class FactoryError(Exception):
    """A worker verb or credential step failed; the job takes the failure."""


class TransientError(Exception):
    """Reconcile/observe path failed; retry next tick, job state unchanged."""


class Runner:
    """Subprocess boundary. Every worker effect is one ssh argv call carrying a
    single fully-quoted remote command string; tokens travel only on stdin or
    in a child-only GH_TOKEN env."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._control_token: tuple[str, float] | None = (
            (cfg.gh_token, time.time() + 3000) if cfg.gh_token else None
        )

    @staticmethod
    def remote_path(path: str) -> str:
        """Remote path token: a quoted '~/...' would never tilde-expand on the
        remote shell, so ~/x travels as "$HOME"/x instead. Public as the
        documented escape hatch for caller-assembled compound remotes."""
        if path.startswith("~/"):
            return '"$HOME"' + shlex.quote(path[1:])
        if path == "~":
            return '"$HOME"'
        return shlex.quote(path)

    def _ssh_remote(
        self, remote: str, stdin: str | None = None, timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                self.cfg.ssh_bin,
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=15",
                self.cfg.worker,
                remote,
            ],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout or self.cfg.ssh_timeout,
            check=False,
        )

    def _ssh_classified(
        self, remote: str, stdin: str | None = None, timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The one transport-classification path ssh() and probe() share:
        timeout/OSError and ssh's own 255 raise TransientError; every remote
        exit status — zero or not — returns as data."""
        try:
            p = self._ssh_remote(remote, stdin, timeout)
        except (subprocess.TimeoutExpired, OSError) as e:
            raise TransientError(f"ssh transport: {e}") from e
        if p.returncode == 255:
            # ssh reserves 255 for its own transport failures: connect,
            # auth, or a dropped link — the remote verb may have started or
            # even completed. That is an UNKNOWN outcome, not a failed one.
            # (A remote command exiting exactly 255 is misclassified, but
            # every retried verb here is idempotent, so that is the safe side.)
            raise TransientError(f"ssh transport exited 255: {p.stderr.strip()[:300]}")
        return p

    def ssh(
        self, remote: str, stdin: str | None = None, timeout: int | None = None
    ) -> str:
        """ssh or raise TransientError (transport) / FactoryError (remote verb)."""
        p = self._ssh_classified(remote, stdin, timeout)
        if p.returncode != 0:
            # Nonzero ssh can be the local client (config, auth, connection)
            # OR the remote verb — the return code alone cannot tell which.
            raise FactoryError(f"ssh exited {p.returncode}: {p.stderr.strip()[:400]}")
        return p.stdout

    def probe(
        self, remote: str, *, timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run a remote command whose exit status is data, not failure.
        Transport failure — ssh's own 255, a subprocess timeout, a local
        OSError — raises TransientError through the one classification path;
        every remote exit status returns for the caller to interpret per its
        verb's semantics."""
        return self._ssh_classified(remote, timeout=timeout)

    def factory(
        self,
        cwd: str,
        verb: str,
        *args: str,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> str:
        # The factory preset of tool(): the verb rides inside the tool token
        # so it travels unquoted — tool names and verbs are trusted literals,
        # never data, and the wire shape (trailing space on zero-arg calls)
        # is the one the shell has always seen.
        return self.tool(
            cwd, f"factory {verb}", *args, env=env, stdin=stdin, timeout=timeout
        )

    def tool_remote(
        self, cwd: str, tool: str, *args: str, env: dict[str, str] | None = None
    ) -> str:
        """The remote command string one tool() call assembles — exposed so
        probe callers (verbs whose exit status is data) run the exact wire
        shape tool() would, through the one construction.

        `K=V exec cmd` makes the assignments part of the exec'd environment —
        this is how control-owned settings (deadline) reach `factory run`
        and get frozen into meta.json authoritatively."""
        prefix = ""
        if env:
            prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items()) + " "
        return (
            f"cd {self.remote_path(cwd)} && {prefix}exec "
            f"{self.remote_path(self.cfg.devenv_bin)} --profile factory shell"
            f" {tool} " + " ".join(self.remote_arg(a) for a in args)
        )

    def factory_probe(
        self, cwd: str, verb: str, *args: str, timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The probe counterpart of factory(): the verb's exit status returns
        as data. For verbs whose nonzero edges still print their payload —
        turn-stop exits 1 when force-stop errors while the run may already
        be terminal, and its confirmation truth is on stdout either way."""
        return self.probe(
            self.tool_remote(cwd, f"factory {verb}", *args), timeout=timeout
        )

    def tool(
        self,
        cwd: str,
        tool: str,
        *args: str,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
        timeout: int | None = None,
    ) -> str:
        """Run a binary inside the remote devenv shell (`zeroshot`, or the
        `factory` preset above). The tool token travels unquoted — a trusted
        literal; args are data and each is quoted. `stdin` is the file
        channel for payloads that must never appear in a command line — the
        standing invariant for issue text (turn freezes travel here)."""
        return self.ssh(
            self.tool_remote(cwd, tool, *args, env=env), stdin=stdin, timeout=timeout
        )

    @staticmethod
    def remote_arg(token: str) -> str:
        """Verb arg rendering: path-looking tokens become remote paths
        (~/x -> "$HOME"/x so the remote shell expands it); everything else is
        plain quoted data. Without this a quoted '~/...' reaches `factory`
        as a literal tilde."""
        if token.startswith("~/") or token == "~":
            return Runner.remote_path(token)
        return shlex.quote(token)

    def install_token(self, token: str) -> None:
        dest = f"{self.cfg.worker_state}/secrets/github-token"
        # exe.dev's ssh gateway denies re-opening /dev/stdin (EACCES), so
        # `install /dev/stdin` can't work there — read fd 0 into a mktemp
        # file (mode 0600) and rename it into place instead.
        self.ssh(
            f"t=$(mktemp {self.remote_path(dest + '.XXXXXX')})"
            f' && cat > "$t"'
            f' && mv -f "$t" {self.remote_path(dest)}',
            stdin=token + "\n",
        )

    def mint(self, role: str = "worker") -> str:
        """Mint a repo-scoped installation token via contrib/mint-app-token.sh.
        The App private key never leaves control; the token rides argv only as
        the script's stdout. `worker` tokens carry the delivery permission set;
        `control` tokens are narrower — control's own gh calls only."""
        try:
            p = subprocess.run(
                [
                    self.cfg.mint_bin,
                    "--app-id",
                    self.cfg.app_id,
                    "--installation-id",
                    self.cfg.installation_id,
                    "--key",
                    self.cfg.app_key,
                    "--repos",
                    self.cfg.allowed_repo,
                    "--role",
                    role,
                ],
                capture_output=True,
                text=True,
                timeout=self.cfg.api_timeout,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            raise TransientError(f"mint: {e}") from e
        if p.returncode != 0 or not p.stdout.strip():
            raise FactoryError(f"mint failed: {p.stderr.strip()[:300]}")
        return p.stdout.strip()

    def control_token(self) -> str:
        """Lazily minted installation token for control's own gh calls;
        held in process memory only."""
        if self._control_token is None or time.time() > self._control_token[1] - 300:
            token = self.mint("control")
            self._control_token = (token, time.time() + 3300)
        return self._control_token[0]

    def gh(
        self, *args: str, timeout: int | None = None, stdin: str | None = None
    ) -> str:
        """Bodies and issue text go on stdin (`--input -`), never argv."""
        env_overrides = {"GH_TOKEN": self.control_token()}
        try:
            p = subprocess.run(
                [self.cfg.gh_bin, *args],
                capture_output=True,
                text=True,
                input=stdin,
                timeout=timeout or self.cfg.api_timeout,
                env={**os.environ, **env_overrides},
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            raise TransientError(f"gh: {e}") from e
        if p.returncode != 0:
            raise TransientError(f"gh {args[0]}: {p.stderr.strip()[:300]}")
        return p.stdout
