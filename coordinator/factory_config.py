"""Coordinator configuration and environment loading."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

@dataclass
class Config:
    """Everything the coordinator needs; tests inject stub bin paths."""
    db_path: Path
    worker: str                       # ssh target, e.g. factory-runner
    driver_dir: str                   # remote factory-profile driver checkout
    work_root: str = "~/factory-work"
    worker_state: str = "~/.local/state/factory"
    allowed_repo: str = ""
    gh_bin: str = "gh"
    ssh_bin: str = "ssh"
    devenv_bin: str = "~/.nix-profile/bin/devenv"   # worker-side devenv; non-
                                                    # interactive ssh skips
                                                    # ~/.profile, so PATH
                                                    # alone can't find it
    mint_bin: str = "contrib/mint-app-token.sh"
    app_id: str = ""
    installation_id: str = ""
    app_key: str = ""
    gh_token: str = ""                # preseeded control token (proxy/dev mode)
    deadline_minutes: int = 240            # pure runaway guard — mid-run
                                           # token refresh removes the 1h
                                           # installation-token ceiling
    max_running: int = 3                 # in-flight jobs admitted at once.
                                         # Worker locking is job-scoped
                                         # ($job/run.lock + ws/submit
                                         # locks), so distinct jobs run
                                         # concurrently. States holding a
                                         # live run count.
    tick_seconds: int = 30
    poll_seconds: int = 60
    ready_label: str = "factory:ready"
    token_refresh_seconds: int = 2400      # re-mint+push while RUNNING; App
                                           # tokens live 1h, 20min of slack
    stop_retry_seconds: int = 300          # re-issue `factory stop` on a
                                           # STOPPING job after this long
    services_assert_seconds: int = 120     # re-assert `ensure-services` on a
                                           # RUNNING job after this long —
                                           # the mid-run service keepalive
    ssh_timeout: int = 300
    api_timeout: int = 60
    pr_feedback: bool = True               # PR feedback -> rework dispatch;
                                           # 0/false kills the whole loop
    max_rework: int = 3                    # rework rounds per job, then
                                           # needs-decision
    rework_submit_seconds: int = 600       # REWORKING with no new run id after
                                           # this long -> needs-decision
    scope_label: str = "factory:scope"
    plan_label: str = "factory:plan"
    max_turn_failures: int = 3             # consecutive failed/unusable turns
                                           # before needs-decision
    turn_deadline_minutes: int = 60        # a turn run exceeding this is
                                           # force-stopped and counts failed
    turn_fast_seconds: int = 10            # comment poll cadence while a
                                           # conversation is hot
    turn_hot_seconds: int = 300            # latest comment younger than this
                                           # keeps the fast window open
    stage_conflict_seconds: int = 300      # an ambiguous stage-label set must
                                           # persist this long before the one
                                           # conflict comment

    @staticmethod
    def _load_env_file() -> None:
        """Fill env gaps from the control env file so interactive CLI verbs
        see the same configuration the systemd unit gets via EnvironmentFile.
        Real environment values always win."""
        path = Path(os.environ.get(
            "FACTORY_CONTROL_ENV",
            str(Path.home() / ".config/factory-control/env")))
        try:
            lines = path.read_text().splitlines()
        except OSError:
            return
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            key, _, val = line.partition("=")
            key = key.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)

    @classmethod
    def from_env(cls) -> Config:
        cls._load_env_file()
        env = os.environ
        return cls(
            db_path=Path(env.get(
                "FACTORY_CONTROL_DB",
                f"{env.get('FACTORY_CONTROL_STATE', str(Path.home() / '.local/state/factory-control'))}/coordinator.db")),
            worker=env.get("FACTORY_CONTROL_WORKER", "factory-runner"),
            driver_dir=env.get("FACTORY_CONTROL_DRIVER", "~/factory-work/_driver"),
            work_root=env.get("FACTORY_CONTROL_WORK_ROOT", "~/factory-work"),
            worker_state=env.get("FACTORY_CONTROL_WORKER_STATE", "~/.local/state/factory"),
            allowed_repo=env.get("FACTORY_ALLOWED_REPO", ""),
            gh_bin=env.get("FACTORY_CONTROL_GH_BIN", "gh"),
            ssh_bin=env.get("FACTORY_CONTROL_SSH_BIN", "ssh"),
            devenv_bin=env.get("FACTORY_CONTROL_DEVENV_BIN",
                               "~/.nix-profile/bin/devenv"),
            mint_bin=env.get("FACTORY_CONTROL_MINT_BIN", "contrib/mint-app-token.sh"),
            app_id=env.get("FACTORY_APP_ID", ""),
            installation_id=env.get("FACTORY_APP_INSTALLATION_ID", ""),
            app_key=env.get("FACTORY_APP_KEY", ""),
            gh_token=env.get("FACTORY_CONTROL_GH_TOKEN", ""),
            deadline_minutes=int(env.get("FACTORY_CONTROL_DEADLINE_MINUTES", "240")),
            max_running=int(env.get("FACTORY_CONTROL_MAX_RUNNING", "3")),
            tick_seconds=int(env.get("FACTORY_CONTROL_TICK_SECONDS", "30")),
            poll_seconds=int(env.get("FACTORY_CONTROL_POLL_SECONDS", "60")),
            ready_label=env.get("FACTORY_CONTROL_READY_LABEL", "factory:ready"),
            token_refresh_seconds=int(
                env.get("FACTORY_CONTROL_TOKEN_REFRESH_SECONDS", "2400")),
            stop_retry_seconds=int(
                env.get("FACTORY_CONTROL_STOP_RETRY_SECONDS", "300")),
            services_assert_seconds=int(
                env.get("FACTORY_CONTROL_SERVICES_ASSERT_SECONDS", "120")),
            pr_feedback=env.get("FACTORY_CONTROL_PR_FEEDBACK", "1")
            not in ("0", "false", "no"),
            max_rework=int(env.get("FACTORY_CONTROL_MAX_REWORK", "3")),
            rework_submit_seconds=int(
                env.get("FACTORY_CONTROL_REWORK_SUBMIT_SECONDS", "600")),
            scope_label=env.get("FACTORY_CONTROL_SCOPE_LABEL", "factory:scope"),
            plan_label=env.get("FACTORY_CONTROL_PLAN_LABEL", "factory:plan"),
            max_turn_failures=int(
                env.get("FACTORY_CONTROL_MAX_TURN_FAILURES", "3")),
            turn_deadline_minutes=int(
                env.get("FACTORY_CONTROL_TURN_DEADLINE_MINUTES", "60")),
            turn_fast_seconds=int(
                env.get("FACTORY_CONTROL_TURN_FAST_SECONDS", "10")),
            turn_hot_seconds=int(
                env.get("FACTORY_CONTROL_TURN_HOT_SECONDS", "300")),
            stage_conflict_seconds=int(
                env.get("FACTORY_CONTROL_STAGE_CONFLICT_SECONDS", "300")),
        )
