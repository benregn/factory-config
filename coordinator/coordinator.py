#!/usr/bin/env python3
"""coordinator.py — durable intake and reconciliation for the software factory.

One long-lived control-side service. It claims factory:ready work, drives the
worker's audited `factory` verbs over SSH argv (never a shell, never zeroshot,
never issue text on a command line), persists every transition in SQLite, and
reconciles job rows to worker truth after restarts.

Scope (devenv-factory-mvp 04): one worker, bounded in-flight concurrency
(max_running), no agent judgment. needs-decision is a comment for the
person, not LLM triage.

Worker contracts this file relies on (bin/factory + libexec/factory_job.py):
  job name       OWNER-REPO-issue-N-aM       == submission key
  checkout       $FACTORY_WORK_ROOT/REPO-issue-N-aM
  receipt dir    $FACTORY_STATE_DIR/jobs/<job name>/
  `factory observe JOB_DIR` emits the versioned machine contract
  factory.job/v1 after performing the same receipt<->run reconcile `status`
  does (frozen-argv0 replay included): phase, the actual submissionKey,
  runId, workspace, deliveryHead, deadline, terminal{status,ok}, pr,
  error, uncertainty[] — see libexec/factory_job.py's docstring.
  `stage` prints a "PASS staged" block; `run` a "PASS submitted" block;
  `stop` is nonzero until terminal is confirmed; `done` is self-gating.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

ISSUE_URL_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/issues/(\d+)$")
GRAPHQL_LINKED_PRS = """\
query($owner:String!, $name:String!, $number:Int!) {
  repository(owner:$owner, name:$name) {
    issue(number:$number) {
      closedByPullRequestsReferences(first:25, includeClosedPrs:true) {
        nodes { number url state headRefName }
      }
    }
  }
}"""


def delivery_head_branch(run_id: str) -> str:
    """Managed delivery head for zeroshot <=15 local runs:
    `zeroshot/v2-` + first 20 hex chars of sha256(run_id). Derived from the
    run id — the delivery branch, NOT the checkout/feature branch. zeroshot
    >=16 pushes the checked-out branch instead; those receipts carry
    meta.deliveryHead (frozen at submit) and callers must prefer it."""
    return "zeroshot/v2-" + hashlib.sha256(run_id.encode()).hexdigest()[:20]


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class State(StrEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    PREPARING = "preparing"
    RUNNING = "running"
    STOPPING = "stopping"          # stop requested; terminal confirmation pending
    VERIFIED = "verified"          # graph terminal-success, PR not yet confirmed
    PUBLISHING = "publishing"      # PR discovered, state not yet read
    AWAITING_REVIEW = "awaiting-review"
    REWORKING = "reworking"        # rework submitted; new run id not yet bound
    MERGED = "merged"
    CLOSED = "closed"              # PR closed without merge — distinct from merged
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_DECISION = "needs-decision"


TERMINAL_STATES = frozenset(
    {State.MERGED, State.CLOSED, State.FAILED, State.CANCELLED, State.NEEDS_DECISION}
)

# States holding (or about to hold) a live run — claim_queued admits new
# work only while fewer than max_running jobs occupy these. STOPPING and
# REWORKING count: an unconfirmed stop may still be mutating the tree, and
# a dispatched rework is already a submitted run. The job's own state is
# the reservation — there is no separate lock row.
IN_FLIGHT_STATES = (State.CLAIMED, State.PREPARING, State.RUNNING,
                    State.STOPPING, State.REWORKING)

# The versioned worker observation contract `factory observe` emits.
JOB_CONTRACT = "factory.job/v1"

SCHEMA = """\
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS jobs (
  id                INTEGER PRIMARY KEY,
  tracker           TEXT NOT NULL DEFAULT 'github',
  issue_node_id     TEXT,
  repo              TEXT NOT NULL,           -- owner/repo
  issue_number      INTEGER NOT NULL,
  issue_url         TEXT NOT NULL,
  content_digest    TEXT,                    -- sha256(title+body) at freeze
  attempt           INTEGER NOT NULL,
  submission_key    TEXT NOT NULL,
  state             TEXT NOT NULL,
  run_id            TEXT,
  workspace         TEXT,
  branch            TEXT,
  delivery_head     TEXT,                    -- meta.deliveryHead at submit;
                                             -- v2-sha fallback when absent
  base_sha          TEXT,
  job_dir           TEXT,
  pr_url            TEXT,
  pr_number         INTEGER,
  status_comment_id INTEGER,
  fail_reason       TEXT,
  deadline_at       TEXT,
  token_pushed_at   TEXT,                    -- last worker secrets-file push
  stop_requested_at TEXT,                    -- last `factory stop` issue (STOPPING)
  retry_count       INTEGER NOT NULL DEFAULT 0,
  feedback_cursor   TEXT,                    -- JSON {reviews,pull,issue}: id
                                             -- watermark of feedback already
                                             -- acted on (committed at bind)
  rework_pending_cursor TEXT,                -- cursor of the in-flight rework
                                             -- batch (committed when its run
                                             -- binds, else re-detected)
  rework_count      INTEGER NOT NULL DEFAULT 0,
  rework_started_at TEXT,                    -- last `factory rework` dispatch
  successor_of      INTEGER,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  UNIQUE (repo, issue_number, attempt)
);
CREATE TABLE IF NOT EXISTS outbox (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER NOT NULL REFERENCES jobs(id),
  comment_body TEXT NOT NULL,
  posted_at    TEXT,
  attempts     INTEGER NOT NULL DEFAULT 0
);
"""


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
    max_running: int = 1                 # in-flight jobs admitted at once.
                                         # Keep at 1: the worker's
                                         # machine-wide `active` marker
                                         # refuses a second submission
                                         # (before any receipt exists, so a
                                         # refused job reads as FAILED, not
                                         # deferred) — raise this only once
                                         # worker locking is job-scoped.
                                         # States holding a live run count.
    tick_seconds: int = 30
    poll_seconds: int = 60
    ready_label: str = "factory:ready"
    token_refresh_seconds: int = 2400      # re-mint+push while RUNNING; App
                                           # tokens live 1h, 20min of slack
    stop_retry_seconds: int = 300          # re-issue `factory stop` on a
                                           # STOPPING job after this long
    ssh_timeout: int = 300
    api_timeout: int = 60
    pr_feedback: bool = True               # PR feedback -> rework dispatch;
                                           # 0/false kills the whole loop
    max_rework: int = 3                    # rework rounds per job, then
                                           # needs-decision
    rework_submit_seconds: int = 600       # REWORKING with no new run id after
                                           # this long -> needs-decision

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
            max_running=int(env.get("FACTORY_CONTROL_MAX_RUNNING", "1")),
            tick_seconds=int(env.get("FACTORY_CONTROL_TICK_SECONDS", "30")),
            poll_seconds=int(env.get("FACTORY_CONTROL_POLL_SECONDS", "60")),
            ready_label=env.get("FACTORY_CONTROL_READY_LABEL", "factory:ready"),
            token_refresh_seconds=int(
                env.get("FACTORY_CONTROL_TOKEN_REFRESH_SECONDS", "2400")),
            stop_retry_seconds=int(
                env.get("FACTORY_CONTROL_STOP_RETRY_SECONDS", "300")),
            pr_feedback=env.get("FACTORY_CONTROL_PR_FEEDBACK", "1")
            not in ("0", "false", "no"),
            max_rework=int(env.get("FACTORY_CONTROL_MAX_REWORK", "3")),
            rework_submit_seconds=int(
                env.get("FACTORY_CONTROL_REWORK_SUBMIT_SECONDS", "600")),
        )


@dataclass
class Job:
    id: int
    repo: str
    issue_number: int
    issue_url: str
    state: State
    attempt: int
    submission_key: str
    issue_node_id: str | None = None
    content_digest: str | None = None
    run_id: str | None = None
    workspace: str | None = None
    branch: str | None = None
    delivery_head: str | None = None
    base_sha: str | None = None
    job_dir: str | None = None
    pr_url: str | None = None
    pr_number: int | None = None
    status_comment_id: int | None = None
    fail_reason: str | None = None
    deadline_at: str | None = None
    token_pushed_at: str | None = None
    stop_requested_at: str | None = None
    feedback_cursor: str | None = None
    rework_pending_cursor: str | None = None
    rework_started_at: str | None = None
    rework_count: int = 0
    retry_count: int = 0
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Job:
        return cls(
            id=r["id"], repo=r["repo"], issue_number=r["issue_number"],
            issue_url=r["issue_url"], state=State(r["state"]),
            attempt=r["attempt"], submission_key=r["submission_key"],
            issue_node_id=r["issue_node_id"], content_digest=r["content_digest"],
            run_id=r["run_id"], workspace=r["workspace"], branch=r["branch"],
            delivery_head=r["delivery_head"],
            base_sha=r["base_sha"], job_dir=r["job_dir"], pr_url=r["pr_url"],
            pr_number=r["pr_number"], status_comment_id=r["status_comment_id"],
            fail_reason=r["fail_reason"], deadline_at=r["deadline_at"],
            token_pushed_at=r["token_pushed_at"],
            stop_requested_at=r["stop_requested_at"],
            feedback_cursor=r["feedback_cursor"],
            rework_pending_cursor=r["rework_pending_cursor"],
            rework_started_at=r["rework_started_at"],
            rework_count=r["rework_count"] or 0,
            retry_count=r["retry_count"] or 0,
            created_at=r["created_at"], updated_at=r["updated_at"],
        )


class FactoryError(Exception):
    """A worker verb or credential step failed; the job takes the failure."""


class TransientError(Exception):
    """Reconcile/observe path failed; retry next tick, job state unchanged."""


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        for col, typ in (("token_pushed_at", "TEXT"),
                         ("stop_requested_at", "TEXT"),
                         ("delivery_head", "TEXT"),
                         ("feedback_cursor", "TEXT"),
                         ("rework_pending_cursor", "TEXT"),
                         ("rework_started_at", "TEXT"),
                         ("rework_count", "INTEGER NOT NULL DEFAULT 0")):
            cols = {r["name"] for r in
                    self.conn.execute("PRAGMA table_info(jobs)")}
            if col not in cols:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
                self.conn.commit()

    def get(self, job_id: int) -> Job:
        return Job.from_row(self.conn.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def jobs_in(self, *states: State) -> list[Job]:
        marks = ",".join("?" * len(states))
        rows = self.conn.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY id",
            [str(s) for s in states],
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def update(self, job: Job, **fields: Any) -> None:
        if "state" in fields:
            fields["state"] = str(fields["state"])
        fields["updated_at"] = iso(utcnow())
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE jobs SET {cols} WHERE id = ?",
            [*fields.values(), job.id],
        )
        self.conn.commit()
        for k, v in fields.items():
            if k == "state":
                v = State(v)
            setattr(job, k, v)

    def transition(self, job: Job, state: State, **fields: Any) -> None:
        self.update(job, state=state, **fields)


class Runner:
    """Subprocess boundary. Every worker effect is one ssh argv call carrying a
    single fully-quoted remote command string; tokens travel only on stdin or
    in a child-only GH_TOKEN env."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._control_token: tuple[str, float] | None = (
            (cfg.gh_token, time.time() + 3000) if cfg.gh_token else None)

    @staticmethod
    def _q(*tokens: str) -> str:
        return " ".join(shlex.quote(t) for t in tokens)

    @staticmethod
    def _rp(path: str) -> str:
        """Remote path token: a quoted '~/...' would never tilde-expand on the
        remote shell, so ~/x travels as "$HOME"/x instead."""
        if path.startswith("~/"):
            return '"$HOME"' + shlex.quote(path[1:])
        if path == "~":
            return '"$HOME"'
        return shlex.quote(path)

    def _ssh_remote(self, remote: str, stdin: str | None = None,
                    timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.cfg.ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
             self.cfg.worker, remote],
            input=stdin, capture_output=True, text=True,
            timeout=timeout or self.cfg.ssh_timeout,
        )

    def ssh(self, remote: str, stdin: str | None = None,
            timeout: int | None = None) -> str:
        """ssh or raise TransientError (transport) / FactoryError (remote verb)."""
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
        if p.returncode != 0:
            # Nonzero ssh can be the local client (config, auth, connection)
            # OR the remote verb — the return code alone cannot tell which.
            raise FactoryError(f"ssh exited {p.returncode}: {p.stderr.strip()[:400]}")
        return p.stdout

    def factory(self, cwd: str, verb: str, *args: str,
                timeout: int | None = None,
                env: dict[str, str] | None = None) -> str:
        # `K=V exec cmd` makes the assignments part of the exec'd environment —
        # this is how control-owned settings (deadline) reach `factory run`
        # and get frozen into meta.json authoritatively.
        prefix = ""
        if env:
            prefix = " ".join(
                f"{k}={shlex.quote(v)}" for k, v in env.items()) + " "
        remote = (
            f"cd {self._rp(cwd)} && {prefix}exec "
            f"{self._rp(self.cfg.devenv_bin)} --profile factory shell"
            f" factory {verb} " + " ".join(self._arg(a) for a in args)
        )
        return self.ssh(remote, timeout=timeout)

    @staticmethod
    def _arg(token: str) -> str:
        """Verb arg rendering: path-looking tokens become remote paths
        (~/x -> "$HOME"/x so the remote shell expands it); everything else is
        plain quoted data. Without this a quoted '~/...' reaches `factory`
        as a literal tilde."""
        if token.startswith("~/") or token == "~":
            return Runner._rp(token)
        return shlex.quote(token)

    def cat(self, *paths: str) -> str:
        return self.ssh(" ".join(["cat", *(self._rp(p) for p in paths)]))

    def install_token(self, token: str) -> None:
        dest = f"{self.cfg.worker_state}/secrets/github-token"
        # exe.dev's ssh gateway denies re-opening /dev/stdin (EACCES), so
        # `install /dev/stdin` can't work there — read fd 0 into a mktemp
        # file (mode 0600) and rename it into place instead.
        self.ssh(
            f"t=$(mktemp {self._rp(dest + '.XXXXXX')})"
            f" && cat > \"$t\""
            f" && mv -f \"$t\" {self._rp(dest)}",
            stdin=token + "\n",
        )

    def mint(self, role: str = "worker") -> str:
        """Mint a repo-scoped installation token via contrib/mint-app-token.sh.
        The App private key never leaves control; the token rides argv only as
        the script's stdout. `worker` tokens carry the delivery permission set;
        `control` tokens are narrower — control's own gh calls only."""
        try:
            p = subprocess.run(
                [self.cfg.mint_bin, "--app-id", self.cfg.app_id,
                 "--installation-id", self.cfg.installation_id,
                 "--key", self.cfg.app_key,
                 "--repos", self.cfg.allowed_repo,
                 "--role", role],
                capture_output=True, text=True, timeout=self.cfg.api_timeout,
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

    def gh(self, *args: str, timeout: int | None = None) -> str:
        env_overrides = {"GH_TOKEN": self.control_token()}
        try:
            p = subprocess.run(
                [self.cfg.gh_bin, *args],
                capture_output=True, text=True,
                timeout=timeout or self.cfg.api_timeout,
                env={**os.environ, **env_overrides},
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            raise TransientError(f"gh: {e}") from e
        if p.returncode != 0:
            raise TransientError(f"gh {args[0]}: {p.stderr.strip()[:300]}")
        return p.stdout


def parse_issue_url(url: str) -> tuple[str, str, int]:
    m = ISSUE_URL_RE.match(url.strip())
    if not m:
        raise ValueError(f"unsupported issue URL (want https://github.com/OWNER/REPO/issues/N): {url}")
    return m.group(1), m.group(2), int(m.group(3))


class Coordinator:
    def __init__(self, cfg: Config, log=print) -> None:
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.runner = Runner(cfg)
        self.log = log
        self._last_poll = 0.0
        self._last_blocked: list[str] = []

    # ------------------------------------------------------------- intake --
    def enqueue(self, issue_url: str, attempt: int | None = None) -> Job:
        owner, repo_name, number = parse_issue_url(issue_url)
        repo = f"{owner}/{repo_name}"
        if self.cfg.allowed_repo and repo != self.cfg.allowed_repo:
            raise ValueError(f"repo {repo} not allowlisted ({self.cfg.allowed_repo})")
        info = json.loads(self.runner.gh(
            "issue", "view", issue_url, "--json", "id,title,body"))
        job = self._create_job(
            owner=owner, repo_name=repo_name, number=number, url=issue_url,
            node_id=info.get("id"), title=info.get("title", ""),
            body=info.get("body") or "", attempt=attempt)
        self.queue_comment(
            job.id,
            f"factory: queued — attempt {job.attempt} · key `{job.submission_key}`")
        return job

    def _create_job(self, *, owner: str, repo_name: str, number: int,
                    url: str, node_id: str | None, title: str, body: str,
                    attempt: int | None = None,
                    state: State = State.QUEUED) -> Job:
        repo = f"{owner}/{repo_name}"
        digest = hashlib.sha256(f"{title}\n{body}".encode()).hexdigest()
        if attempt is None:
            row = self.db.conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) + 1 AS a"
                " FROM jobs WHERE repo = ? AND issue_number = ?",
                (repo, number)).fetchone()
            attempt = row["a"]
        job_name = f"{owner}-{repo_name}-issue-{number}-a{attempt}"
        now = iso(utcnow())
        cur = self.db.conn.execute(
            """INSERT INTO jobs (issue_node_id, repo, issue_number, issue_url,
               content_digest, attempt, submission_key, state, workspace,
               branch, job_dir, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (node_id, repo, number, url, digest, attempt, job_name,
             str(state), f"{self.cfg.work_root}/{repo_name}-issue-{number}-a{attempt}",
             f"factory/issue-{number}-a{attempt}",
             f"{self.cfg.worker_state}/jobs/{job_name}", now, now),
        )
        self.db.conn.commit()
        return self.db.get(cur.lastrowid)

    def _job_for_issue(self, repo: str, number: int) -> Job | None:
        row = self.db.conn.execute(
            "SELECT * FROM jobs WHERE repo = ? AND issue_number = ?"
            " ORDER BY attempt DESC LIMIT 1", (repo, number)).fetchone()
        return Job.from_row(row) if row else None

    def poll_intake(self, force: bool = False) -> None:
        """Scan the ready label on the allowlisted repo. The label only ever
        creates an issue's FIRST job — retries are `enqueue --attempt N` — but
        a needs-decision row re-evaluates when the issue content changes."""
        if not self.cfg.allowed_repo:
            return
        if not force and time.time() - self._last_poll < self.cfg.poll_seconds:
            return
        self._last_poll = time.time()
        try:
            issues = json.loads(self.runner.gh(
                "issue", "list", "--repo", self.cfg.allowed_repo,
                "--label", self.cfg.ready_label, "--state", "open",
                "--json", "number,id,title,body,url", "--limit", "100"))
        except (TransientError, json.JSONDecodeError) as e:
            self.log(f"intake poll deferred ({e})")
            return
        owner, repo_name = self.cfg.allowed_repo.split("/", 1)
        for iss in issues:
            try:
                self._intake_one(iss, owner, repo_name)
            except (FactoryError, TransientError, KeyError) as e:
                self.log(f"intake #{iss.get('number', '?')}: deferred ({e})")

    def _intake_one(self, iss: dict, owner: str, repo_name: str) -> None:
        number, body = iss["number"], iss.get("body") or ""
        digest = hashlib.sha256(
            f"{iss.get('title', '')}\n{body}".encode()).hexdigest()
        existing = self._job_for_issue(self.cfg.allowed_repo, number)

        if existing is None:
            if body.strip():
                job = self._create_job(
                    owner=owner, repo_name=repo_name, number=number,
                    url=iss["url"], node_id=iss.get("id"),
                    title=iss.get("title", ""), body=body)
                self.queue_comment(
                    job.id,
                    f"factory: queued — attempt {job.attempt}"
                    f" · key `{job.submission_key}`")
                self.log(f"intake: queued {job.submission_key}")
            else:
                job = self._create_job(
                    owner=owner, repo_name=repo_name, number=number,
                    url=iss["url"], node_id=iss.get("id"),
                    title=iss.get("title", ""), body=body,
                    state=State.NEEDS_DECISION)
                self.queue_comment(
                    job.id,
                    "factory: needs-decision — the issue body is empty. "
                    "Add a task description; the label stays but nothing "
                    "runs until the issue describes the work.")
                self.log(f"intake: needs-decision #{number} (empty body)")
            return

        if existing.state != State.NEEDS_DECISION or digest == existing.content_digest:
            return  # handled, or declined already for this exact content
        # A needs-decision issue whose content changed gets ONE re-evaluation:
        # now eligible -> queued (the single comment PATCHes in place); still
        # empty -> stay declined without new comment traffic.
        if body.strip():
            self.db.transition(
                existing, State.QUEUED, content_digest=digest,
                issue_url=iss["url"])
            self.queue_comment(
                existing.id,
                "factory: queued — issue updated after needs-decision"
                f" · key `{existing.submission_key}`")
            self.log(f"intake: #{number} recovered to queued after edit")

    # --------------------------------------------------------------- tick --
    def tick(self) -> None:
        self.poll_intake()
        self.claim_queued()
        self.advance()
        self.refresh_worker_tokens()
        self.enforce_deadlines()
        self.reconcile()
        self.advance_reworks()
        self.review_prs()
        self.flush_outbox()

    def loop(self) -> None:
        self.log(f"coordinator: tick every {self.cfg.tick_seconds}s, db {self.cfg.db_path}")
        while True:
            try:
                self.tick()
            except Exception as e:  # top-level guard: a tick bug must not kill the service
                self.log(f"tick error: {e}")
            time.sleep(self.cfg.tick_seconds)

    # --------------------------------------------------------------- claim --
    def claim_queued(self) -> None:
        """Admit queued jobs while in-flight slots remain. Claiming is FIFO
        by id; blocked jobs log once per change of the blocked set — a full
        cap is steady-state, not a per-tick event."""
        queued = self.db.jobs_in(State.QUEUED)
        if not queued:
            self._last_blocked = []
            return
        in_flight = len(self.db.jobs_in(*IN_FLIGHT_STATES))
        free = max(self.cfg.max_running - in_flight, 0)
        for job in queued[:free]:
            self.db.transition(job, State.CLAIMED)
            self.log(f"job {job.submission_key}: claimed")
        blocked = [j.submission_key for j in queued[free:]]
        if blocked and blocked != self._last_blocked:
            self.log(
                f"claim deferred: {len(blocked)} job(s) — "
                f"{in_flight + min(len(queued), free)}/{self.cfg.max_running}"
                f" slots in use ({', '.join(blocked)})")
        self._last_blocked = blocked

    # ------------------------------------------------------------- advance --
    def advance(self) -> None:
        for job in self.db.jobs_in(State.CLAIMED, State.PREPARING):
            try:
                self._advance_one(job)
            except TransientError as e:
                self.log(f"job {job.submission_key}: transient ({e}); retry next tick")
            except (FactoryError, ValueError, KeyError, json.JSONDecodeError) as e:
                self.db.transition(job, State.FAILED, fail_reason=f"advance: {e}")
                self.queue_comment(
                    job.id, f"factory: failed during preparation — {e}")
                self.log(f"job {job.submission_key}: FAILED in advance: {e}")

    def _advance_one(self, job: Job) -> None:
        if job.state == State.CLAIMED:
            if self.cfg.app_id:  # App mode: control mints and pushes the token
                token = self.runner.mint()
                self.runner.install_token(token)
                self.db.update(job, token_pushed_at=iso(utcnow()))
                self.log(f"job {job.submission_key}: token pushed")
            self.runner.factory(
                self.cfg.driver_dir, "stage", job.issue_url,
                "--attempt", str(job.attempt),
                timeout=self.cfg.ssh_timeout)
            # stage is rerunnable; reaching PREPARING means it completed once.
            self.db.transition(job, State.PREPARING)
            self.log(f"job {job.submission_key}: staged at {job.workspace}")
        # PREPARING -> submit. `run` writes its receipt BEFORE contacting
        # zeroshot, so the rule is: invoke `run` only while the receipt is
        # provably absent. After any submit error, re-probe instead of
        # resubmitting — a receipt that exists (even 'submitting') means the
        # run verb already ran and reconcile owns it from RUNNING. `observe`
        # performs the same reconcile `status` does — a 'submitting' receipt
        # replays the frozen argv0 here rather than one reconcile pass later.
        if not self._receipt_exists(job):
            try:
                # Control owns the deadline: propagate it into `factory run`'s
                # env so the worker freezes THIS value into meta.json rather
                # than its own FACTORY_DEADLINE_MINUTES default.
                self.runner.factory(
                    job.workspace or "", "run", job.issue_url,
                    "--attempt", str(job.attempt),
                    timeout=self.cfg.ssh_timeout,
                    env={"FACTORY_DEADLINE_MINUTES":
                         str(self.cfg.deadline_minutes)})
            except (TransientError, FactoryError):
                if not self._receipt_exists(job):
                    raise  # genuinely never started; PREPARING retries submit
        obs = self._observe(job)
        if any(u.get("kind") == "meta-unreadable"
               for u in obs.get("uncertainty") or []):
            # A receipt exists but meta.json is unreadable: defer the RUNNING
            # transition rather than invent workspace/deadline fallbacks.
            raise TransientError("meta unreadable on worker")
        run_id = obs.get("runId") or None
        deadline = (obs.get("deadline")
                    or iso(utcnow()
                           + timedelta(minutes=self.cfg.deadline_minutes)))
        self.db.transition(
            job, State.RUNNING, run_id=run_id,
            workspace=obs.get("workspace") or job.workspace,
            branch=obs.get("featureBranch") or job.branch,
            delivery_head=obs.get("deliveryHead") or job.delivery_head,
            base_sha=obs.get("baseSha"),
            deadline_at=deadline)
        self.queue_comment(
            job.id,
            f"factory: running — attempt {job.attempt} · run {run_id or 'reconciling'} "
            f"· deadline {deadline[:16]}Z")
        self.log(f"job {job.submission_key}: submitted, run {run_id or '(submitting)'}")

    def _receipt_exists(self, job: Job) -> bool:
        """Remote probe: True if the job's receipt.json exists on the worker.
        Transport trouble raises TransientError — callers then change nothing."""
        p = self.runner._ssh_remote(
            f"test -f {Runner._rp(job.job_dir + '/receipt.json')}")
        if p.returncode == 0:
            return True
        if p.returncode == 1:
            return False
        raise TransientError(f"receipt probe: {p.stderr.strip()[:200]}")

    def _observe(self, job: Job) -> dict[str, Any]:
        """The worker's reconciled job contract — the only job-truth channel.
        `factory observe` performs the same receipt<->run reconcile `status`
        does (a 'submitting' receipt replays the frozen zeroshot.argv0 — the
        executor dedups by submission key, so at most one run ever exists
        under the key and observing is always safe), then emits
        factory.job/v1. A nonzero exit means no job could be observed at
        all — transport/usage failure, not ambiguity — so it defers the same
        way an unreadable record did."""
        if not job.job_dir:
            raise TransientError("no job dir recorded")
        try:
            out = self.runner.factory(
                self.cfg.driver_dir, "observe", job.job_dir,
                timeout=self.cfg.api_timeout + 60)
        except FactoryError as e:
            raise TransientError(f"observe failed: {e}") from e
        try:
            obs = json.loads(out)
        except json.JSONDecodeError as e:
            raise TransientError(f"observe unparsable: {e}") from e
        if obs.get("contract") != JOB_CONTRACT:
            raise TransientError(
                f"observe: unexpected contract {obs.get('contract')!r}")
        return obs

    def _persist_obs(self, job: Job, obs: dict[str, Any]) -> None:
        """Worker truth lands on the row — fields the contract resolved
        (delivery head, deadline) win over anything derived control-side."""
        fields: dict[str, Any] = {}
        for col, key in (("run_id", "runId"), ("delivery_head", "deliveryHead"),
                         ("workspace", "workspace"),
                         ("branch", "featureBranch"), ("base_sha", "baseSha"),
                         ("deadline_at", "deadline")):
            v = obs.get(key)
            if v and v != getattr(job, col):
                fields[col] = v
        if fields:
            self.db.update(job, **fields)

    # --------------------------------------------------- token refresh --
    def refresh_worker_tokens(self) -> None:
        """App installation tokens live one hour; a run may outlive one.
        Re-mint on control (the App key never leaves) and push the file to
        the worker — git transport picks it up on the next credential
        request, and the following `factory status` re-syncs the deliver
        node's connection binding. The pushed file is WORKER-GLOBAL: every
        live job shares it, so freshness is the newest stamp across
        in-flight jobs — push once when that goes stale and stamp them
        all. Per-job bookkeeping would just lie about a shared file.
        Proxy mode needs nothing: the worker's gh credential rotates on
        exe.dev's side."""
        if not self.cfg.app_id:
            return
        jobs = self.db.jobs_in(*IN_FLIGHT_STATES)
        if not jobs:
            return
        stamps = [parse_iso(j.token_pushed_at)
                  for j in jobs if j.token_pushed_at]
        if stamps and utcnow() - max(stamps) < timedelta(
                seconds=self.cfg.token_refresh_seconds):
            return
        try:
            self.runner.install_token(self.runner.mint())
        except TransientError:
            return  # worker unreachable — retry next tick
        now = iso(utcnow())
        for job in jobs:
            self.db.update(job, token_pushed_at=now)
        self.log(f"worker token refreshed ({len(jobs)} in-flight job(s))")

    # ----------------------------------------------------------- reconcile --
    def reconcile(self) -> None:
        for job in self.db.jobs_in(State.RUNNING, State.STOPPING,
                                   State.VERIFIED, State.PUBLISHING):
            try:
                self._reconcile_one(job)
            except TransientError as e:
                self.log(f"job {job.submission_key}: reconcile deferred ({e})")

    def _reconcile_one(self, job: Job) -> None:
        # `observe` reconciles receipt<->run on the worker and answers the
        # factory.job/v1 contract — phase, the bound runId, the normalized
        # terminal verdict, and structured uncertainty are worker-computed;
        # control never re-derives them from raw executor output.
        obs = self._observe(job)
        self._persist_obs(job, obs)
        phase = obs.get("phase") or ""
        note = obs.get("note") or ""
        terminal = obs.get("terminal")
        inconclusive = [u for u in (obs.get("uncertainty") or [])
                        if u.get("kind") != "submit-outcome-unknown"]
        if inconclusive:
            self.log(f"job {job.submission_key}: "
                     + "; ".join(f"{u.get('kind')}: {u.get('message')}"
                                 for u in inconclusive))

        if phase == "submitting":
            # Submission outcome unknown: reconcile by key only. Never
            # resubmit — the RUNNING row still occupies its slot.
            self.log(f"job {job.submission_key}: receipt 'submitting' — waiting on key reconciliation")
            return
        if phase == "aborted":
            self.db.transition(job, State.CANCELLED, fail_reason=note or "aborted by operator")
            return
        if phase == "failed" or (
                phase == "terminal" and terminal is not None
                and not terminal.get("ok", True)):
            reason = note or "run failed"
            if job.state == State.STOPPING and job.fail_reason:
                reason = f"{job.fail_reason} → {reason}"
            self.db.transition(job, State.FAILED, fail_reason=reason)
            self.queue_comment(job.id, f"factory: run failed — {note or 'see job receipt'}")
            return
        if phase == "terminal":
            # Graph terminal-success. A successful graph is not a PR — even a
            # stopped job may have finished before the stop landed; its PR is
            # a real delivery.
            self.db.transition(job, State.VERIFIED)
            self._discover_pr(job)
            return
        # active/validated: still live. A STOPPING job gets its stop re-issued
        # on a throttle — force-stop is asynchronous and the first request may
        # not have landed; the slot stays occupied either way.
        if job.state == State.STOPPING:
            requested = (parse_iso(job.stop_requested_at)
                         if job.stop_requested_at else None)
            if not requested or utcnow() - requested > timedelta(
                    seconds=self.cfg.stop_retry_seconds):
                try:
                    self.runner.factory(
                        self.cfg.driver_dir, "stop", job.job_dir or "",
                        timeout=self.cfg.api_timeout)
                    self.db.update(job, stop_requested_at=iso(utcnow()))
                except (FactoryError, TransientError) as e:
                    self.log(f"job {job.submission_key}: stop re-issue deferred ({e})")

    def _discover_pr(self, job: Job) -> None:
        """Issue -> linked PR via GitHub's closing-references graph (same path
        `factory done` trusts), using control's in-memory token."""
        owner, name = job.repo.split("/", 1)
        try:
            out = self.runner.gh(
                "api", "graphql", "-f", f"query={GRAPHQL_LINKED_PRS}",
                "-f", f"owner={owner}", "-f", f"name={name}",
                "-F", f"number={job.issue_number}")
            nodes = (json.loads(out)
                     ["data"]["repository"]["issue"]
                     ["closedByPullRequestsReferences"]["nodes"])
        except (TransientError, json.JSONDecodeError, KeyError, TypeError) as e:
            self.log(f"job {job.submission_key}: PR discovery deferred ({e})")
            return
        if not nodes:
            self.log(f"job {job.submission_key}: verified but no linked PR yet")
            return
        # Issue linkage is discovery, not ownership: earlier attempts' PRs
        # also close the issue. Ownership is the delivery head the receipt
        # froze at submit: zeroshot >=16 pushes the checked-out branch
        # (meta.deliveryHead), while <=15 receipts predate the field and fall
        # back to the managed `zeroshot/v2-<sha256(run_id)[:20]>` formula.
        # With neither there is no nameable delivery — absence proves nothing.
        expected = job.delivery_head or (
            delivery_head_branch(job.run_id) if job.run_id else "")
        if not expected:
            self.log(
                f"job {job.submission_key}: linked PRs exist but no delivery "
                "head recorded — cannot verify delivery ownership")
            return
        node = next(
            (n for n in nodes if n.get("headRefName") == expected), None)
        if node is None:
            self.log(
                f"job {job.submission_key}: linked PRs exist but none on "
                f"{expected}; waiting for this run's delivery")
            return
        self.db.transition(
            job, State.PUBLISHING, pr_url=node["url"], pr_number=node["number"])
        self.log(f"job {job.submission_key}: delivered {node['url']}")

    # ------------------------------------------------------------ deadline --
    def enforce_deadlines(self) -> None:
        # Deadline measures the live run only: VERIFIED/PUBLISHING rows are
        # already terminal — there is nothing left to stop. A stop request is
        # not a stop confirmation: reaching the worker at all moves the job to
        # STOPPING, where reconcile owns it until the executor is positively
        # terminal. The slot is NEVER freed on an unconfirmed stop.
        for job in self.db.jobs_in(State.RUNNING):
            deadline = parse_iso(job.deadline_at)
            if not deadline or utcnow() < deadline:
                continue
            try:
                self.runner.factory(
                    self.cfg.driver_dir, "stop", job.job_dir or "",
                    timeout=self.cfg.api_timeout)
            except TransientError as e:
                self.log(f"job {job.submission_key}: stop unreachable ({e}); retry next tick")
                continue
            except FactoryError as e:
                # The verb ran and reported unconfirmed/failed — that is
                # exactly what STOPPING exists to keep reconciling.
                self.log(f"job {job.submission_key}: stop unconfirmed ({e})")
            self.db.transition(
                job, State.STOPPING,
                stop_requested_at=iso(utcnow()),
                fail_reason=f"deadline exceeded ({job.deadline_at}); stop confirmation pending")
            self.queue_comment(
                job.id,
                f"factory: deadline {job.deadline_at[:16]}Z exceeded — stop "
                "requested; awaiting terminal confirmation. The job's slot "
                "stays held; manual inspection needed before any new attempt.")
            self.log(f"job {job.submission_key}: deadline exceeded, stop requested")

    # -------------------------------------------------------------- review --
    def review_prs(self) -> None:
        for job in self.db.jobs_in(State.PUBLISHING, State.AWAITING_REVIEW):
            try:
                self._review_one(job)
            except TransientError as e:
                self.log(f"job {job.submission_key}: pr check deferred ({e})")

    def _review_one(self, job: Job) -> None:
        if not job.pr_number:
            return
        out = self.runner.gh(
            "pr", "view", str(job.pr_number), "--repo", job.repo,
            "--json", "state")
        state = (json.loads(out).get("state") or "").upper()
        if state == "OPEN":
            if job.state != State.AWAITING_REVIEW:
                self.db.transition(job, State.AWAITING_REVIEW)
                self.queue_comment(
                    job.id,
                    f"factory: awaiting review — {job.pr_url}"
                    + self._overlap_note(job))
            else:
                self._maybe_rework(job)
            return
        if state not in ("MERGED", "CLOSED"):
            raise TransientError(f"unrecognized pr state {state!r}")
        # Self-gating: `done` re-verifies everything before sweeping — but it
        # calls gh on the worker, and a PR may have sat for days, so refresh
        # the pushed token first (App mode only; failure defers to next tick).
        try:
            if self.cfg.app_id:
                self.runner.install_token(self.runner.mint())
            self.runner.factory(
                self.cfg.driver_dir, "done", job.job_dir or "",
                timeout=self.cfg.ssh_timeout)
        except FactoryError as e:
            self.log(f"job {job.submission_key}: done deferred ({e})")
            return
        self.db.transition(job, State.MERGED if state == "MERGED" else State.CLOSED)
        self.queue_comment(
            job.id, f"factory: {'merged' if state == 'MERGED' else 'closed without merge'} — {job.pr_url}")
        self.log(f"job {job.submission_key}: PR {state}, swept")

    def _pr_paths(self, repo: str, pr_number: int) -> set[str]:
        out = self.runner.gh(
            "pr", "view", str(pr_number), "--repo", repo,
            "--json", "files")
        return {f["path"] for f in json.loads(out).get("files") or []}

    def _overlap_note(self, job: Job) -> str:
        """Advisory, once per PR discovery: other open factory PRs on the
        repo touching the same paths. Never blocks — merge order is the
        reviewer's call; the note just makes interference visible. Any
        failure downgrades to silence: the note must not gate the
        transition."""
        try:
            siblings = self.db.conn.execute(
                "SELECT pr_number FROM jobs"
                " WHERE repo = ? AND id != ? AND pr_number IS NOT NULL"
                "   AND state IN (?, ?)",
                (job.repo, job.id,
                 str(State.PUBLISHING), str(State.AWAITING_REVIEW)),
            ).fetchall()
            if not siblings:
                return ""
            mine = self._pr_paths(job.repo, job.pr_number)
            hits = []
            for s in siblings:
                common = sorted(mine & self._pr_paths(job.repo, s["pr_number"]))
                if common:
                    hits.append((s["pr_number"], common))
            if not hits:
                return ""
            parts = "; ".join(
                f"#{n}: " + ", ".join(paths[:5])
                + ("…" if len(paths) > 5 else "")
                for n, paths in hits)
            return f" — overlaps {parts}; merge order matters"
        except (TransientError, json.JSONDecodeError, KeyError, TypeError):
            return ""

    # -------------------------------------------------------------- rework --
    # The `--pr` run hands off at technical readiness, so essentially all
    # human review lands AFTER the run. The coordinator owns detection and
    # dispatch; inside the rework run, zeroshot delivery's `consider` loop
    # owns responding and thread resolution. Trigger = NEW authorized
    # activity: repo writers, never bots (the App's own replies must not
    # re-trigger us), never bare approvals (that is the merge signal).
    _FEEDBACK_OK_ASSOC = ("OWNER", "MEMBER", "COLLABORATOR")

    def _feedback_streams(self, job: Job) -> tuple[list, list, list]:
        """reviews, inline review comments, issue-level PR comments — the
        three places human feedback on a PR lives. 100/page: a factory PR
        exceeding one page of feedback is already beyond automatic rework."""
        out = []
        for endpoint in (
                f"repos/{job.repo}/pulls/{job.pr_number}/reviews",
                f"repos/{job.repo}/pulls/{job.pr_number}/comments",
                f"repos/{job.repo}/issues/{job.pr_number}/comments"):
            try:
                # `--method GET` is load-bearing: `gh api` defaults to POST
                # whenever -f/-F fields are passed, so a bare `-f per_page`
                # would POST these read endpoints (a mutation attempt, not a
                # fetch) and the read would fail — or worse, create.
                payload = json.loads(self.runner.gh(
                    "api", "--method", "GET", endpoint, "-f", "per_page=100"))
            except json.JSONDecodeError as e:
                raise TransientError(
                    f"feedback fetch unparsable ({endpoint}): {e}") from e
            if not isinstance(payload, list):
                raise TransientError(
                    f"feedback fetch returned non-list ({endpoint})")
            out.append(payload)
        return out[0], out[1], out[2]

    @staticmethod
    def _authorized(item: dict) -> bool:
        u = item.get("user") or {}
        if (u.get("type") == "Bot") or str(u.get("login") or "").endswith("[bot]"):
            return False
        return (item.get("author_association") or "") in \
            Coordinator._FEEDBACK_OK_ASSOC

    def _new_feedback(self, job: Job) -> tuple[str, dict[str, list[int]]]:
        """(cursor_json, batch): the committed watermark and, keyed by
        stream, the ids of the authorized non-bot items above it. The batch
        is the ONLY feedback a rework run may act on — the frozen fetch
        keeps every comment as evidence, but one authorized item must not
        turn unrelated, unauthorized comments into agent instructions. The
        first sighting baselines — everything already on the PR when
        AWAITING_REVIEW was entered belongs to the run that delivered it
        (its own in-window loop), not to us."""
        reviews, inline, convo = self._feedback_streams(job)
        cur = json.loads(job.feedback_cursor) if job.feedback_cursor else {}
        first = job.feedback_cursor is None
        batch = {
            "reviews": [
                r["id"] for r in reviews
                if (r.get("id") or 0) > cur.get("reviews", 0)
                and r.get("submitted_at")   # submitted review, not a draft
                and r.get("state") in ("CHANGES_REQUESTED", "COMMENTED")
                and self._authorized(r)],
            "pull": [
                c["id"] for c in inline
                if (c.get("id") or 0) > cur.get("pull", 0)
                and self._authorized(c)],
            "issue": [
                c["id"] for c in convo
                if (c.get("id") or 0) > cur.get("issue", 0)
                and self._authorized(c)],
        }
        new_cur = json.dumps({
            "reviews": max(
                [cur.get("reviews", 0)] + [r.get("id") or 0 for r in reviews]),
            "pull": max(
                [cur.get("pull", 0)] + [c.get("id") or 0 for c in inline]),
            "issue": max(
                [cur.get("issue", 0)] + [c.get("id") or 0 for c in convo]),
        })
        if first:
            batch = {"reviews": [], "pull": [], "issue": []}
        return new_cur, batch

    def _maybe_rework(self, job: Job) -> None:
        if not self.cfg.pr_feedback or not job.job_dir:
            return
        cursor, batch = self._new_feedback(job)
        items = sum(len(v) for v in batch.values())
        if not items:
            if cursor != job.feedback_cursor:
                self.db.update(job, feedback_cursor=cursor)
            return
        if job.rework_count >= self.cfg.max_rework:
            self.db.transition(
                job, State.NEEDS_DECISION,
                fail_reason=f"authorized PR feedback but the {self.cfg.max_rework}-rework bound is reached — a human must resolve the review")
            self.queue_comment(
                job.id,
                f"factory: needs-decision — new authorized feedback on {job.pr_url} but all {self.cfg.max_rework} rework rounds are used; a human must resolve the review.")
            self.log(f"job {job.submission_key}: rework bound reached — needs-decision")
            return
        self._dispatch_rework(job, cursor, items, batch)

    def _dispatch_rework(self, job: Job, cursor: str, items: int,
                         batch: dict[str, list[int]]) -> None:
        # Persist the in-flight batch cursor BEFORE the remote call: a crash
        # between worker submit and this transition must not lose which batch
        # went out. It commits to feedback_cursor only when the new run id
        # is observed binding (advance_reworks / the refusal probe below).
        self.db.update(job, rework_pending_cursor=cursor,
                       rework_started_at=iso(utcnow()))
        try:
            if self.cfg.app_id:  # the PR may have sat for days — fresh token
                self.runner.install_token(self.runner.mint())
            # The batch ids scope the rework task: the worker freezes the
            # full feedback fetch as evidence but digests only this
            # authorized set into the agent's instructions.
            self.runner.factory(
                self.cfg.driver_dir, "rework", job.job_dir or "",
                timeout=self.cfg.ssh_timeout,
                env={"FACTORY_REWORK_FEEDBACK": json.dumps(batch)})
        except TransientError:
            raise   # outcome unknown — next tick re-detects the same batch
        except FactoryError as e:
            # The verb refused. Two cases: a run already owns the job
            # (dispatch raced a prior submit — the refusal IS the dedup), or
            # a real guard tripped (dirty checkout, no open PR, divergence).
            # A NEW run id in the receipt tells them apart.
            obs = self._observe(job)
            if obs.get("runId") and obs["runId"] != job.run_id:
                self._bind_rework(job, obs)
                return
            n = job.retry_count + 1
            self.db.update(job, retry_count=n)
            if n >= 5:
                self.db.transition(
                    job, State.NEEDS_DECISION,
                    fail_reason=f"rework refused {n} times — last: {e}")
                self.queue_comment(
                    job.id,
                    f"factory: needs-decision — rework on {job.pr_url} keeps "
                    f"being refused ({e}); manual inspection needed on the "
                    "worker.")
                self.log(f"job {job.submission_key}: rework refused {n} times — needs-decision")
            else:
                self.log(f"job {job.submission_key}: rework deferred ({e})")
            return
        self.db.transition(job, State.REWORKING)
        self.queue_comment(
            job.id,
            f"factory: authorized review feedback on {job.pr_url} — rework "
            f"round {job.rework_count + 1} submitted ({items} item(s))")
        self.log(f"job {job.submission_key}: rework round {job.rework_count + 1} dispatched ({items} item(s))")

    def _bind_rework(self, job: Job, obs: dict[str, Any]) -> None:
        """A NEW run id in the receipt = the rework round is live: commit the
        pending cursor, charge the round, and hand the job back to the normal
        running reconcile ladder (VERIFIED -> PUBLISHING -> AWAITING_REVIEW)."""
        new_rid = obs["runId"]
        deadline = (obs.get("deadline")
                    or iso(utcnow() + timedelta(minutes=self.cfg.deadline_minutes)))
        self.db.transition(
            job, State.RUNNING, run_id=new_rid, deadline_at=deadline,
            feedback_cursor=job.rework_pending_cursor or job.feedback_cursor,
            rework_pending_cursor=None,
            rework_count=job.rework_count + 1,
            retry_count=0)
        self._persist_obs(job, obs)
        self.queue_comment(
            job.id,
            f"factory: rework round {job.rework_count} — run `{new_rid}` · "
            f"deadline {deadline[:16]}Z")
        self.log(f"job {job.submission_key}: rework round {job.rework_count} running ({new_rid})")

    def advance_reworks(self) -> None:
        """REWORKING = a rework submit was issued; the run binds when a NEW
        run id lands in the receipt. Comparing against jobs.run_id is the
        stale-receipt guard — the previous run's terminal receipt must never
        read as this round's submission."""
        for job in self.db.jobs_in(State.REWORKING):
            try:
                obs = self._observe(job)
            except TransientError as e:
                self.log(f"job {job.submission_key}: rework observe deferred ({e})")
                continue
            if obs.get("runId") and obs["runId"] != job.run_id:
                self._bind_rework(job, obs)
                continue
            started = parse_iso(job.rework_started_at)
            if started and utcnow() - started > timedelta(
                    seconds=self.cfg.rework_submit_seconds):
                self.db.transition(
                    job, State.NEEDS_DECISION,
                    fail_reason=f"rework submitted but no new run bound after {self.cfg.rework_submit_seconds}s — inspect the job on the worker")
                self.queue_comment(
                    job.id,
                    f"factory: needs-decision — rework on {job.pr_url} never "
                    "bound a run id; manual inspection needed on the worker.")
                self.log(f"job {job.submission_key}: rework bind timeout — needs-decision")

    # -------------------------------------------------------------- outbox --
    def queue_comment(self, job_id: int, body: str) -> None:
        self.db.conn.execute(
            "INSERT INTO outbox (job_id, comment_body) VALUES (?,?)",
            (job_id, body))
        self.db.conn.commit()

    def flush_outbox(self) -> None:
        # One updatable comment per job: pending rows collapse to the LATEST
        # body, posted once against the stored comment id. Replays and multiple
        # transitions in one tick can therefore never duplicate comments.
        rows = self.db.conn.execute(
            "SELECT job_id, MAX(id) AS oid FROM outbox WHERE posted_at IS NULL"
            " GROUP BY job_id ORDER BY oid").fetchall()
        for row in rows:
            job = self.db.get(row["job_id"])  # fresh: comment id may have been set this pass
            body = self.db.conn.execute(
                "SELECT comment_body FROM outbox WHERE id = ?",
                (row["oid"],)).fetchone()["comment_body"]
            try:
                self._post_comment(job, body)
            except (TransientError, FactoryError) as e:
                self.db.conn.execute(
                    "UPDATE outbox SET attempts = attempts + 1"
                    " WHERE job_id = ? AND posted_at IS NULL", (job.id,))
                self.db.conn.commit()
                self.log(f"comment for job {job.submission_key} deferred ({e})")
                continue
            self.db.conn.execute(
                "UPDATE outbox SET posted_at = ? WHERE job_id = ? AND posted_at IS NULL",
                (iso(utcnow()), job.id))
            self.db.conn.commit()

    def _post_comment(self, job: Job, body: str) -> None:
        """Upsert the job's single status comment: PATCH by stored comment id,
        POST exactly once. Caller marks the outbox rows posted."""
        if job.status_comment_id:
            self.runner.gh(
                "api", "-X", "PATCH",
                f"repos/{job.repo}/issues/comments/{job.status_comment_id}",
                "-f", f"body={body}")
        else:
            out = self.runner.gh(
                "api", "-X", "POST",
                f"repos/{job.repo}/issues/{job.issue_number}/comments",
                "-f", f"body={body}")
            self.db.update(job, status_comment_id=json.loads(out)["id"])

    # -------------------------------------------------------------- report --
    def list_jobs(self) -> str:
        rows = self.db.conn.execute(
            "SELECT submission_key, state, run_id, pr_number, updated_at, fail_reason"
            " FROM jobs ORDER BY id").fetchall()
        if not rows:
            return "no jobs"
        lines = []
        for r in rows:
            extra = f" pr#{r['pr_number']}" if r["pr_number"] else ""
            fail = f" ({r['fail_reason'][:60]})" if r["fail_reason"] else ""
            lines.append(f"{r['submission_key']:<44} {r['state']:<16} "
                         f"{r['run_id'] or '-':<10}{extra} {r['updated_at']}{fail}")
        return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="coordinator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the state dir and schema")
    enq = sub.add_parser("enqueue", help="freeze an issue into a queued job (manual intake)")
    enq.add_argument("issue_url")
    enq.add_argument("--attempt", type=int, default=None)
    sub.add_parser("tick", help="one reconciliation+advance pass")
    sub.add_parser("poll", help="one forced intake poll (ignores interval)")
    sub.add_parser("loop", help="tick forever")
    sub.add_parser("list", help="print job table")
    sub.add_parser("flush", help="post pending outbox comments")
    args = ap.parse_args(argv)

    cfg = Config.from_env()
    if args.cmd == "init":
        Database(cfg.db_path)
        print(f"initialized {cfg.db_path}")
        return 0

    coord = Coordinator(cfg)
    try:
        if args.cmd == "enqueue":
            job = coord.enqueue(args.issue_url, attempt=args.attempt)
            print(f"queued {job.submission_key} ({job.issue_url})")
        elif args.cmd == "tick":
            coord.tick()
        elif args.cmd == "poll":
            coord.poll_intake(force=True)
        elif args.cmd == "loop":
            coord.loop()
        elif args.cmd == "list":
            print(coord.list_jobs())
        elif args.cmd == "flush":
            coord.flush_outbox()
    except (FactoryError, TransientError, ValueError) as e:
        print(f"coordinator: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
