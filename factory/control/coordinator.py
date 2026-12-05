#!/usr/bin/env python3
"""coordinator.py — durable intake and reconciliation for the software factory.

One long-lived control-side service. It claims factory:ready work, drives the
worker's audited `factory` verbs over SSH argv (never a shell, never zeroshot,
never issue text on a command line), persists every transition in SQLite, and
reconciles job rows to worker truth after restarts.

Scope (devenv-factory-mvp 04): one worker, bounded in-flight concurrency
(max_running), no agent judgment. needs-decision is a comment for the
person, not LLM triage.

Worker contracts this file relies on (bin/factory + factory.worker.job):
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
import re
import sqlite3
import sys
import time
from datetime import timedelta
from typing import Any

from .config import Config
from .models import (
    IN_FLIGHT_STATES,
    JOB_CONTRACT,
    PLANNING_STAGES,
    PRE_IMPLEMENTATION,
    TERMINAL_STATES,
    Job,
    State,
    iso,
    parse_iso,
    utcnow,
)
from .storage import EVENT_KEEP, Database
from .transport import FactoryError, Runner, TransientError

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


def _parse_json_stream(text: str) -> list[Any]:
    """Flatten `gh api --paginate` output: page arrays concatenated back to
    back. Each parsed array extends the result; any other value appends."""
    dec = json.JSONDecoder()
    idx, out = 0, []
    n = len(text or "")
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        val, end = dec.raw_decode(text, idx)
        idx = end
        if isinstance(val, list):
            out.extend(val)
        else:
            out.append(val)
    return out


def delivery_head_branch(run_id: str) -> str:
    """Managed delivery head for zeroshot <=15 local runs:
    `zeroshot/v2-` + first 20 hex chars of sha256(run_id). Derived from the
    run id — the delivery branch, NOT the checkout/feature branch. zeroshot
    >=16 pushes the checked-out branch instead; those receipts carry
    meta.deliveryHead (frozen at submit) and callers must prefer it."""
    return "zeroshot/v2-" + hashlib.sha256(run_id.encode()).hexdigest()[:20]


def parse_issue_url(url: str) -> tuple[str, str, int]:
    m = ISSUE_URL_RE.match(url.strip())
    if not m:
        raise ValueError(
            f"unsupported issue URL (want https://github.com/OWNER/REPO/issues/N): {url}"
        )
    return m.group(1), m.group(2), int(m.group(3))


class Coordinator:
    def __init__(self, cfg: Config, log=print) -> None:
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.runner = Runner(cfg)
        self._sink = log
        self._last_poll = 0.0
        self._last_blocked: list[str] = []
        self._svc_assert: dict[str, float] = {}
        self._issue_blockers: dict[int, list[int]] = {}
        self._turn_poll_due: dict[int, float] = {}
        self._turn_activity: dict[int, float] = {}
        self._turn_blocked = ""

    def log(self, line: str) -> None:
        """Every line goes to the sink (the journal under systemd) and to
        the events table, which the dashboard reads read-only. Persistence
        is best-effort — a DB hiccup must never swallow the line itself."""
        self._sink(line)
        try:
            self.db.conn.execute(
                "INSERT INTO events (at, line) VALUES (?,?)", (iso(utcnow()), line)
            )
            self.db.conn.execute(
                "DELETE FROM events WHERE id NOT IN"
                " (SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                (EVENT_KEEP,),
            )
            self.db.conn.commit()
        except sqlite3.Error:
            self.db.conn.rollback()

    # ------------------------------------------------------------- intake --
    def enqueue(self, issue_url: str, attempt: int | None = None) -> Job:
        owner, repo_name, number = parse_issue_url(issue_url)
        repo = f"{owner}/{repo_name}"
        if self.cfg.allowed_repo and repo != self.cfg.allowed_repo:
            raise ValueError(f"repo {repo} not allowlisted ({self.cfg.allowed_repo})")
        info = json.loads(
            self.runner.gh("issue", "view", issue_url, "--json", "id,title,body")
        )
        job = self._create_job(
            owner=owner,
            repo_name=repo_name,
            number=number,
            url=issue_url,
            node_id=info.get("id"),
            title=info.get("title", ""),
            body=info.get("body") or "",
            attempt=attempt,
        )
        self.queue_comment(
            job.id,
            f"factory: queued — attempt {job.attempt} · key `{job.submission_key}`",
        )
        return job

    def _create_job(
        self,
        *,
        owner: str,
        repo_name: str,
        number: int,
        url: str,
        node_id: str | None,
        title: str,
        body: str,
        attempt: int | None = None,
        state: State = State.QUEUED,
    ) -> Job:
        repo = f"{owner}/{repo_name}"
        digest = hashlib.sha256(f"{title}\n{body}".encode()).hexdigest()
        if attempt is None:
            row = self.db.conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) + 1 AS a"
                " FROM jobs WHERE repo = ? AND issue_number = ?",
                (repo, number),
            ).fetchone()
            attempt = row["a"]
        job_name = f"{owner}-{repo_name}-issue-{number}-a{attempt}"
        now = iso(utcnow())
        cur = self.db.conn.execute(
            """INSERT INTO jobs (issue_node_id, repo, issue_number, issue_url,
               content_digest, attempt, submission_key, state, workspace,
               branch, job_dir, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                node_id,
                repo,
                number,
                url,
                digest,
                attempt,
                job_name,
                str(state),
                f"{self.cfg.work_root}/{repo_name}-issue-{number}-a{attempt}",
                f"factory/issue-{number}-a{attempt}",
                f"{self.cfg.worker_state}/jobs/{job_name}",
                now,
                now,
            ),
        )
        self.db.conn.commit()
        assert cur.lastrowid is not None  # sqlite always sets it after INSERT
        return self.db.get(cur.lastrowid)

    def _job_for_issue(self, repo: str, number: int) -> Job | None:
        row = self.db.conn.execute(
            "SELECT * FROM jobs WHERE repo = ? AND issue_number = ?"
            " ORDER BY attempt DESC LIMIT 1",
            (repo, number),
        ).fetchone()
        return Job.from_row(row) if row else None

    def poll_intake(self, force: bool = False) -> None:
        """Scan the ready label on the allowlisted repo. The label creates an
        issue's first job, and re-creates it as the next attempt when the
        previous attempt's PR was closed unmerged — the human "start over"
        signal. Other terminal states still need `enqueue --attempt N`; a
        needs-decision row re-evaluates when the issue content changes.
        Issues GitHub marks "blocked by" an open issue are held as `blocked`
        — they queue normally once every blocker closes. Each poll that runs
        logs one summary line."""
        if not self.cfg.allowed_repo:
            return
        if not force and time.time() - self._last_poll < self.cfg.poll_seconds:
            return
        self._last_poll = time.time()
        try:
            # Labels are the whole control surface: scan all three stage
            # labels and merge per issue. An entry's `labels` array names
            # every label it carries, so a multi-label (ambiguous) issue is
            # detected even though each list query is single-label.
            seen: dict[int, dict[str, Any]] = {}
            for label in self._stage_labels():
                issues = json.loads(
                    self.runner.gh(
                        "issue",
                        "list",
                        "--repo",
                        self.cfg.allowed_repo,
                        "--label",
                        label,
                        "--state",
                        "open",
                        "--json",
                        "number,id,title,body,url,labels",
                        "--limit",
                        "100",
                    )
                )
                for iss in issues:
                    entry = seen.setdefault(iss["number"], {"iss": iss, "sls": set()})
                    names = self._label_names(iss)
                    entry["sls"] |= {
                        line for line in names if line in self._stage_labels()
                    } or {label}
            # Tracked pre-implementation rows whose issue vanished from every
            # list: unlabeled (park) or closed (cancel) — one direct fetch
            # decides, and the fetched labels re-evaluate like a seen entry.
            for job in self._pre_implementation_rows():
                if job.issue_number in seen:
                    continue
                entry = self._vanished_entry(job)
                if entry is not None:
                    seen[job.issue_number] = entry
            ready_ids = [
                e["iss"]["id"]
                for e in seen.values()
                if e["sls"] == {self.cfg.ready_label} and e["iss"].get("id")
            ]
            open_deps = self._open_blockers(ready_ids)
        except (TransientError, json.JSONDecodeError) as e:
            self.log(f"intake poll deferred ({e})")
            return
        # Dependency transitions get one line each — entering or leaving the
        # blocked set is an event; staying blocked is steady-state.
        prev = self._issue_blockers
        labeled = {n for n, e in seen.items() if e["sls"] == {self.cfg.ready_label}}
        for n, deps in open_deps.items():
            if n not in prev:
                self.log(
                    f"intake: #{n} blocked by "
                    + ", ".join("#?" if d == -1 else f"#{d}" for d in deps)
                )
        for n in prev:
            if n not in open_deps and n in labeled:
                self.log(f"intake: #{n} unblocked")
        self._issue_blockers = open_deps
        outcomes: dict[str, int] = {}
        for number, entry in sorted(seen.items()):
            try:
                outcome = self._intake_entry(
                    number, entry["iss"], entry["sls"], open_deps.get(number, [])
                )
            except (FactoryError, TransientError, KeyError) as e:
                outcome = "deferred"
                self.log(f"intake #{number}: deferred ({e})")
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if not seen:
            self.log("intake: no labeled issues")
            return
        counts = ", ".join(
            f"{outcomes[k]} {k}"
            for k in (
                "queued",
                "scoping",
                "planning",
                "recovered",
                "needs-decision",
                "blocked",
                "conflict",
                "parked",
                "cancelled",
                "tracked",
                "deferred",
            )
            if outcomes.get(k)
        )
        self.log(f"intake: {len(seen)} labeled — {counts}")

    def _stage_labels(self) -> dict[str, str]:
        """label -> stage name for the whole control surface."""
        return {
            self.cfg.scope_label: "scoping",
            self.cfg.plan_label: "planning",
            self.cfg.ready_label: "ready",
        }

    @staticmethod
    def _label_names(iss: dict) -> set[str]:
        """Label names on a list/view record. gh renders label objects;
        tolerates plain-string entries (test fixtures)."""
        out = set()
        for line in iss.get("labels") or []:
            if isinstance(line, dict) and isinstance(line.get("name"), str):
                out.add(line["name"])
            elif isinstance(line, str):
                out.add(line)
        return out

    def _pre_implementation_rows(self) -> list[Job]:
        rows = self.db.conn.execute(
            "SELECT * FROM jobs WHERE repo = ? AND state IN (?, ?, ?) ORDER BY id",
            (
                self.cfg.allowed_repo,
                str(State.SCOPING),
                str(State.PLANNING),
                str(State.PARKED),
            ),
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def _vanished_entry(self, job: Job) -> dict[str, Any] | None:
        """A pre-implementation row whose issue vanished from every label
        list — unlabeled (park) or closed (cancel). One direct fetch decides;
        the fetched labels re-evaluate exactly like a list-seen entry."""
        try:
            v = json.loads(
                self.runner.gh(
                    "issue",
                    "view",
                    str(job.issue_number),
                    "--repo",
                    job.repo,
                    "--json",
                    "number,id,title,body,url,labels,state",
                )
            )
        except (TransientError, json.JSONDecodeError) as e:
            self.log(f"intake: #{job.issue_number} state probe deferred ({e})")
            return None
        state = str(v.get("state") or "").upper()
        if state != "OPEN":
            if state != "CLOSED":
                # Never cancel on absent/malformed data — only a positive
                # CLOSED verdict ends a job.
                self.log(
                    f"intake: #{job.issue_number} state probe inconclusive "
                    f"(state {state or 'missing'}) — deferring"
                )
                return None
            # Issue closed — the job cancels. An in-flight turn retires:
            # its bookkeeping stays on the cancelled row until the run is
            # confirmed terminal, so a still-admitting submission can never
            # finish behind the factory's back and leak its slot forever.
            if job.turn_key:
                self._retire_turn(job, "issue closed")
            self.db.transition(job, State.CANCELLED, fail_reason="issue closed")
            self.log(f"intake: #{job.issue_number} closed — {job.state} job cancelled")
            return None
        sls = {line for line in self._label_names(v) if line in self._stage_labels()}
        return {"iss": v, "sls": sls}

    def _intake_entry(
        self, number: int, iss: dict, sls: set[str], open_deps: list[int]
    ) -> str:
        """One labeled issue's intake decision. Labels are the only control
        surface and exactly one stage label is valid: zero parks, several
        park + conflict-track, one evaluates its stage."""
        owner, repo_name = self.cfg.allowed_repo.split("/", 1)
        body = iss.get("body") or ""
        digest = hashlib.sha256(f"{iss.get('title', '')}\n{body}".encode()).hexdigest()
        existing = self._job_for_issue(self.cfg.allowed_repo, number)

        if len(sls) != 1:
            if existing is not None and existing.state in PLANNING_STAGES:
                self._park_row(existing)
                self.log(
                    f"intake: #{number} parked — "
                    + (
                        "no stage label"
                        if not sls
                        else "ambiguous stage labels: " + ", ".join(sorted(sls))
                    )
                )
            if len(sls) > 1:
                # The conflict is a property of the issue, not of a stage —
                # track it on whatever row exists (implementation rows keep
                # running; the note is still owed). First sightings need a
                # row for the durable comment bookkeeping.
                if existing is None:
                    existing = self._create_job(
                        owner=owner,
                        repo_name=repo_name,
                        number=number,
                        url=iss["url"],
                        node_id=iss.get("id"),
                        title=iss.get("title", ""),
                        body=body,
                        state=State.PARKED,
                    )
                    self.log(
                        f"intake: #{number} parked on first sighting — "
                        "ambiguous stage labels"
                    )
                self._track_conflict(existing, sls)
                return "conflict"
            self._clear_conflict(existing)
            return "parked"

        self._clear_conflict(existing)
        stage = self._stage_labels()[next(iter(sls))]
        if stage == "ready":
            return self._intake_ready(iss, existing, open_deps, digest)
        return self._intake_stage(iss, existing, stage, digest)

    def _intake_stage(
        self, iss: dict, existing: Job | None, stage: str, digest: str
    ) -> str:
        """scoping/planning intake: cheap conversation, so the label is the
        whole truth — blockers never apply, empty bodies are fine (scoping
        exists to build one), and a terminal row behind a still-labeled
        issue simply starts a fresh attempt."""
        number = iss["number"]
        owner, repo_name = self.cfg.allowed_repo.split("/", 1)
        target = State.SCOPING if stage == "scoping" else State.PLANNING

        if existing is not None and existing.state == State.NEEDS_DECISION:
            # One re-evaluation per content change, same discipline as the
            # ready path: edit the issue and the stage resumes. The edit IS
            # the new input — reset the stage's first-turn marker and the
            # failure budget with it, or the recovered row would sit idle
            # waiting for comments nobody owes, one strike from the same
            # hole the person just dug it out of.
            if digest == existing.content_digest:
                return "tracked"
            done = [
                s
                for s in (existing.turn_stages_done or "").split(",")
                if s and s != stage
            ]
            self.db.transition(
                existing,
                target,
                content_digest=digest,
                issue_url=iss["url"],
                turn_stages_done=",".join(done),
                turn_failures=0,
            )
            self.queue_comment(
                existing.id,
                f"factory: {stage} — issue updated after needs-decision"
                f" · key `{existing.submission_key}`",
            )
            self.log(f"intake: #{number} recovered to {stage} after edit")
            return "recovered"

        if existing is not None and existing.state in TERMINAL_STATES:
            # A closed/cancelled/failed/merged row behind a still-labeled
            # issue: turns are cheap conversation, not implementation runs —
            # the label is an explicit ask, so a fresh attempt starts. The
            # stateless turn re-reads the world, so nothing is lost.
            existing = None

        if existing is None:
            job = self._create_job(
                owner=owner,
                repo_name=repo_name,
                number=number,
                url=iss["url"],
                node_id=iss.get("id"),
                title=iss.get("title", ""),
                body=iss.get("body") or "",
                state=target,
            )
            self.queue_comment(
                job.id,
                f"factory: {stage} — the {stage} agent works in turns here: "
                "answer its questions in comments. Advance by swapping this "
                "label for the next stage's when its comment says the stage "
                f"looks settled · key `{job.submission_key}`",
            )
            self.log(f"intake: {stage} {job.submission_key}")
            return stage

        if existing.state in PRE_IMPLEMENTATION:
            if existing.state != target:
                self.db.transition(existing, target)
                self.log(f"intake: #{number} {existing.state} -> {stage}")
            return "tracked"
        # queued or beyond: the implementation pipeline owns the row;
        # planning labels no longer move it.
        return "tracked"

    def _intake_ready(
        self, iss: dict, existing: Job | None, open_deps: list[int], digest: str
    ) -> str:
        """The factory:ready path — the pre-existing implementation intake,
        plus advancement: a row still in a planning stage transitions the
        same row to queued and the ladder runs untouched."""
        owner, repo_name = self.cfg.allowed_repo.split("/", 1)
        number, body = iss["number"], iss.get("body") or ""

        if open_deps and (
            existing is None
            or existing.state in (State.CLOSED, State.NEEDS_DECISION)
            or existing.state in PRE_IMPLEMENTATION
        ):
            # Open blockers hold NEW work only — first sightings, closed-PR
            # retries, needs-decision recoveries, and advancements out of
            # the planning stages all wait for their blockers. A live job
            # is never recalled for a dependency added after it started
            # (the label can't cancel either).
            return "blocked"

        if existing is not None and existing.state in PRE_IMPLEMENTATION:
            # Advancement — the person's hand moved the issue forward. The
            # same row enters the implementation pipeline. An in-flight turn
            # RETIRES here, conclusively: letting it finish would race the
            # implementation freeze (the turn's later PATCH rewrites the
            # body the run already froze), double-book the shared worker
            # slot, and — worst — a late turn failure could strike the
            # implementation row into needs-decision. The person promotes
            # because the body already says what they need; nothing they
            # reviewed is lost by dropping the unfinished turn's output.
            if existing.turn_key:
                self._retire_turn(existing, "advanced to implementation")
            if not body.strip():
                self.db.transition(
                    existing, State.NEEDS_DECISION, content_digest=digest
                )
                self.queue_comment(
                    existing.id,
                    "factory: needs-decision — the issue body is empty. "
                    "Add a task description; the label stays but nothing "
                    "runs until the issue describes the work.",
                )
                self.log(f"intake: needs-decision #{number} (empty body)")
                return "needs-decision"
            self.db.transition(
                existing, State.QUEUED, content_digest=digest, issue_url=iss["url"]
            )
            self.queue_comment(
                existing.id,
                f"factory: queued — advanced to implementation"
                f" · key `{existing.submission_key}`",
            )
            self.log(f"intake: #{number} advanced to queued")
            return "queued"

        if existing is not None and existing.state != State.CLOSED:
            if (
                existing.state != State.NEEDS_DECISION
                or digest == existing.content_digest
            ):
                return "tracked"  # handled, or declined for this exact content
            # A needs-decision issue whose content changed gets ONE re-evaluation:
            # now eligible -> queued (the single comment PATCHes in place); still
            # empty -> stay declined without new comment traffic.
            if body.strip():
                self.db.transition(
                    existing, State.QUEUED, content_digest=digest, issue_url=iss["url"]
                )
                self.queue_comment(
                    existing.id,
                    "factory: queued — issue updated after needs-decision"
                    f" · key `{existing.submission_key}`",
                )
                self.log(f"intake: #{number} recovered to queued after edit")
                return "recovered"
            return "tracked"

        # First sighting — or a retry: the previous attempt's PR was closed
        # unmerged, the human "start over" signal. The issue reached this
        # poll only because it is still open AND still labeled, so the work
        # is still wanted; freeze the current content into the next attempt
        # whether or not it changed. To decline retries, unlabel or close
        # the issue — intake never sees either. (Edits made after the retry
        # queues still reach the run: `factory run` re-fetches the issue at
        # submit, so the binding freeze is there, not here.)
        if existing is not None:
            # A retry spends a fresh run the moment it queues, and a queued
            # job can't be recalled. Hold one full poll cycle after the
            # close so an unlabel/close-issue "stop" can still land.
            closed_at = parse_iso(existing.updated_at)
            if closed_at and utcnow() - closed_at < timedelta(
                seconds=self.cfg.poll_seconds
            ):
                return "tracked"
        why = (
            f" · retry — PR #{existing.pr_number} closed without merge"
            if existing and existing.pr_number
            else ""
        )
        if body.strip():
            job = self._create_job(
                owner=owner,
                repo_name=repo_name,
                number=number,
                url=iss["url"],
                node_id=iss.get("id"),
                title=iss.get("title", ""),
                body=body,
            )
            self.queue_comment(
                job.id,
                f"factory: queued — attempt {job.attempt}"
                f" · key `{job.submission_key}`{why}",
            )
            self.log(f"intake: queued {job.submission_key}")
            return "queued"
        job = self._create_job(
            owner=owner,
            repo_name=repo_name,
            number=number,
            url=iss["url"],
            node_id=iss.get("id"),
            title=iss.get("title", ""),
            body=body,
            state=State.NEEDS_DECISION,
        )
        self.queue_comment(
            job.id,
            "factory: needs-decision — the issue body is empty. "
            "Add a task description; the label stays but nothing "
            "runs until the issue describes the work.",
        )
        self.log(f"intake: needs-decision #{number} (empty body)")
        return "needs-decision"

    def _park_row(self, job: Job) -> None:
        """Parked means no compute: an in-flight turn retires — no failure
        strike, since parking is the person's control, not the turn's fault.
        The turn's bookkeeping stays until the run is confirmed terminal;
        a resuming stage waits out the retirement rather than overlapping
        the abandoned run. Comments that arrive while parked digest on
        resume: the cursor never committed."""
        if job.turn_key:
            self._retire_turn(job, "parked")
        self.db.transition(job, State.PARKED)

    def _track_conflict(self, job: Job, sls: set[str]) -> None:
        """One conflict comment per distinct ambiguous label set, only after
        the set persists — a manual flip passes through a two-label state
        for seconds and must never produce one."""
        key = json.dumps(sorted(sls))
        if job.stage_conflict != key:
            self.db.update(
                job,
                stage_conflict=key,
                stage_conflict_at=iso(utcnow()),
                stage_conflict_posted=0,
            )
            return
        if job.stage_conflict_posted:
            return
        since = parse_iso(job.stage_conflict_at)
        if not since or utcnow() - since < timedelta(
            seconds=self.cfg.stage_conflict_seconds
        ):
            return
        labels = "`, `".join(sorted(sls))
        self.queue_comment(
            job.id,
            f"factory: parked — this issue carries several stage labels "
            f"(`{labels}`); exactly one of `{self.cfg.scope_label}`, "
            f"`{self.cfg.plan_label}`, `{self.cfg.ready_label}` may be "
            "present. Remove all but one and the job resumes; remove them "
            "all and it waits parked.",
        )
        self.db.update(job, stage_conflict_posted=1)
        self.log(f"intake: #{job.issue_number} ambiguous labels — conflict commented")

    def _clear_conflict(self, existing: Job | None) -> None:
        if existing is not None and existing.stage_conflict:
            self.db.update(
                existing,
                stage_conflict=None,
                stage_conflict_at=None,
                stage_conflict_posted=0,
            )

    def _open_blockers(self, issue_ids: list[str]) -> dict[int, list[int]]:
        """issue number -> [numbers of its OPEN blockers], in one batched
        call. The REST issue list cannot see the dependency graph;
        `nodes(ids:)` takes the global ids `issue list` already returned,
        so a single query covers the whole poll."""
        if not issue_ids:
            return {}
        ids = ",".join(f'"{i}"' for i in issue_ids)
        try:
            data = json.loads(
                self.runner.gh(
                    "api",
                    "graphql",
                    "-f",
                    "query={ nodes(ids: [" + ids + "]) { ... on Issue { number "
                    "blockedBy(first: 50) { nodes { number state } "
                    "pageInfo { hasNextPage } } } } }",
                )
            )
            nodes = data["data"]["nodes"]
            deps: dict[int, list[int]] = {}
            for node in nodes:
                if (
                    not isinstance(node, dict)
                    or "number" not in node
                    or not isinstance(node.get("blockedBy"), dict)
                ):
                    # A listed issue whose node is missing, null or shorn
                    # of its connection can't be cleared — the same class
                    # as a bad response, not an unblocked verdict.
                    raise TypeError(f"bad issue node: {node!r:.120}")
                conn = node["blockedBy"]
                blockers = [
                    b["number"]
                    for b in conn.get("nodes") or []
                    if b.get("state") == "OPEN"
                ]
                if (conn.get("pageInfo") or {}).get("hasNextPage"):
                    # GitHub caps dependencies below this page size, so a
                    # truncated page is future-proofing rather than a live
                    # case — but an unseen tail can hide OPEN blockers, so
                    # hold the issue (-1 logs as `#?`) instead of guessing.
                    blockers = blockers or [-1]
                if blockers:
                    deps[node["number"]] = blockers
            return deps
        except json.JSONDecodeError as e:
            raise TransientError(f"blockers fetch unparsable: {e}") from e
        except (KeyError, TypeError, AttributeError) as e:
            # GraphQL answers 200 for schema/permission errors — a missing
            # data.nodes path lands here. Defer the poll rather than treat
            # every issue as unblocked: silent unblocking defeats the gate.
            raise TransientError(f"blockers fetch malformed: {e}") from e

    # --------------------------------------------------------------- tick --
    def tick(self) -> None:
        self.poll_intake()
        self.advance_turns()  # turns admit ahead of queued implementation
        self.claim_queued()
        self.advance()
        self.refresh_worker_tokens()
        self.enforce_deadlines()
        self.reconcile()
        self.advance_reworks()
        self.review_prs()
        self.flush_outbox()

    def loop(self) -> None:
        self.log(
            f"coordinator: tick every {self.cfg.tick_seconds}s, db {self.cfg.db_path}"
        )
        last_tick = 0.0
        # Between full ticks the loop wakes on a short slice so hot planning
        # conversations get their 10s comment cadence; everything heavy stays
        # inside the tick. A tick bug must not kill the service; neither may
        # a fast-pass bug.
        slice_s = min(2.0, max(0.5, self.cfg.tick_seconds / 10))
        while True:
            now = time.time()
            if now - last_tick >= self.cfg.tick_seconds:
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001 — a tick bug must not kill the service
                    self.log(f"tick error: {e}")
                last_tick = time.time()
            else:
                try:
                    self.advance_turns(fast=True)
                except Exception as e:  # noqa: BLE001 — a fast-pass bug must not kill the service
                    self.log(f"turn fast pass error: {e}")
            time.sleep(slice_s)

    # --------------------------------------------------------------- turns --
    # Scoping/planning turns: short stateless batch runs on the worker, one
    # per feedback batch, driven entirely by issue labels and comments. The
    # coordinator owns detection, dispatch (frozen input over ssh stdin —
    # never argv), application (body PATCH + durable outbox comment) and the
    # cursor that makes every step crash-safe. The run environment holds no
    # GitHub credentials and the agent never writes: application is
    # control-side only, so a hallucinating turn can at worst propose.

    def _turn_rows(self) -> list[Job]:
        """Rows the turn lifecycle touches: anything in a planning stage,
        plus strays whose in-flight turn outlived the stage (a promotion to
        queued clears no bookkeeping — the output still applies)."""
        rows = self.db.conn.execute(
            "SELECT * FROM jobs WHERE state IN (?, ?, ?)"
            "   OR turn_key IS NOT NULL ORDER BY id",
            (str(State.SCOPING), str(State.PLANNING), str(State.PARKED)),
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def advance_turns(self, fast: bool = False) -> None:
        """The turn lifecycle pass. Full passes (per tick) observe in-flight
        turns and run every due trigger poll; fast passes (between ticks)
        only poll hot conversations — hotness is per-row and derivable, so
        a restart simply falls back to the slow cadence for one cycle."""
        for job in self._turn_rows():
            if fast and not self._turn_hot(job.id):
                continue
            try:
                self._advance_turn_one(job, fast=fast)
            except TransientError as e:
                self.log(f"job {job.submission_key}: turn deferred ({e})")
            except (FactoryError, ValueError, KeyError, json.JSONDecodeError) as e:
                self.log(f"job {job.submission_key}: turn error ({e})")

    def _turn_hot(self, job_id: int) -> bool:
        ts = self._turn_activity.get(job_id)
        return ts is not None and time.time() - ts < self.cfg.turn_hot_seconds

    def _advance_turn_one(self, job: Job, fast: bool = False) -> None:
        if job.turn_key and job.turn_stopping:
            # A retiring turn belongs to no stage anymore — the row may be
            # parked, queued or cancelled. Its key (and worker slot) clears
            # only when the run is CONFIRMED terminal; until then no new turn
            # dispatches on this row, so overlapping turns can never run.
            if not fast:
                self._observe_retirement(job)
            return
        if job.turn_key and not fast:
            self._observe_turn(job)
            job = self.db.get(job.id)  # observe may have transitioned it
        if job.turn_key or job.state not in PLANNING_STAGES:
            return
        trigger = self._turn_trigger(job)
        if not trigger:
            return
        # Admission: turns count toward MAX_RUNNING like other worker runs,
        # and this pass runs before claim_queued, so waiting turns admit
        # ahead of queued implementation jobs — a scoping conversation must
        # not starve behind implementations that take hours.
        if self._in_flight_count() >= self.cfg.max_running:
            if job.submission_key != self._turn_blocked:
                self.log(
                    f"job {job.submission_key}: turn waiting — "
                    f"{self._in_flight_count()}/{self.cfg.max_running} slots in use"
                )
                self._turn_blocked = job.submission_key
            return
        self._turn_blocked = ""
        self._dispatch_turn(job, trigger)

    def _turn_trigger(self, job: Job) -> str | None:
        """Why this row wants a turn now, or None. Entering a stage
        dispatches a first turn immediately — tracked PER STAGE, because the
        comment cursor is shared across stages: a row scoped then re-labeled
        to planning owes planning its initial turn even though scoping
        already committed the cursor. Afterwards only NEW authorized
        comments trigger, digesting the whole new batch. The poll is
        due-gated: hot conversations poll every turn_fast_seconds, quiet
        ones once a tick."""
        stage = "scoping" if job.state == State.SCOPING else "planning"
        if stage not in (job.turn_stages_done or "").split(","):
            return f"first {stage} turn"
        now = time.time()
        if now < self._turn_poll_due.get(job.id, 0):
            return None
        comments = self._issue_comments(job.repo, job.issue_number)
        self._note_comment_activity(job, comments)
        new = [c for c in comments if (c.get("id") or 0) > (job.plan_cursor or 0)]
        if any(self._authorized(c) for c in new):
            return f"{sum(1 for c in new if self._authorized(c))} authorized comment(s)"
        return None

    def _note_comment_activity(self, job: Job, comments: list[dict]) -> None:
        """The fast window keys off the latest comment timestamp whoever
        the author — the agent's own replies keep it open exactly while a
        conversation is live."""
        now = time.time()
        latest = 0.0
        for c in comments:
            dt = parse_iso(c.get("created_at"))
            if dt:
                latest = max(latest, dt.timestamp())
        if latest:
            self._turn_activity[job.id] = latest
        hot = bool(latest) and (now - latest) < self.cfg.turn_hot_seconds
        self._turn_poll_due[job.id] = now + (
            self.cfg.turn_fast_seconds if hot else self.cfg.tick_seconds
        )

    def _issue_comments(self, repo: str, number: int) -> list[dict]:
        """The issue's full comment thread, pages flattened. `--method GET`
        is load-bearing exactly as in the PR feedback fetch: a fielded call
        otherwise POSTs."""
        out = self.runner.gh(
            "api",
            "--method",
            "GET",
            f"repos/{repo}/issues/{number}/comments",
            "-f",
            "per_page=100",
            "--paginate",
        )
        try:
            items = _parse_json_stream(out)
        except json.JSONDecodeError as e:
            raise TransientError(f"issue comments unparsable: {e}") from e
        return [c for c in items if isinstance(c, dict) and c.get("id")]

    def _dispatch_turn(self, job: Job, trigger: str) -> None:
        """Freeze the input (issue + thread fresh at dispatch), persist the
        pending record BEFORE the worker effect, then hand the freeze to the
        worker over ssh stdin — issue text never enters a command line."""
        stage = "scoping" if job.state == State.SCOPING else "planning"
        issue = json.loads(
            self.runner.gh(
                "issue",
                "view",
                str(job.issue_number),
                "--repo",
                job.repo,
                "--json",
                "number,title,body,url",
            )
        )
        comments = self._issue_comments(job.repo, job.issue_number)
        self._note_comment_activity(job, comments)
        cursor = max([c.get("id") or 0 for c in comments] + [0])
        first = stage not in (job.turn_stages_done or "").split(",")
        seq = job.turn_seq + 1
        key = f"{job.submission_key}-t{seq}"
        payload = {
            "contract": "factory.turn-input/v1",
            "key": key,
            "stage": stage,
            "issue": {
                "number": job.issue_number,
                "title": issue.get("title") or "",
                "url": issue.get("url") or job.issue_url,
                "body": issue.get("body") or "",
            },
            "comments": [
                {
                    "id": c.get("id"),
                    "author": (c.get("user") or {}).get("login") or "?",
                    "authorAssociation": c.get("author_association") or "",
                    "createdAt": c.get("created_at") or "",
                    "body": c.get("body") or "",
                }
                for c in comments
            ],
            # The batch is always the cursor-based truth — comments newer
            # than the last commit. A stage's first turn after another stage
            # can therefore carry an empty batch: the digest target is the
            # whole thread in the NEW stage's light, which firstTurn frames.
            "newCommentIds": [
                c.get("id")
                for c in comments
                if (c.get("id") or 0) > (job.plan_cursor or 0)
            ],
            "firstTurn": first,
        }
        raw = json.dumps(payload)
        self.db.update(
            job,
            turn_key=key,
            turn_pending_cursor=cursor,
            turn_input=raw,
            turn_seq=seq,
            turn_dispatched_at=iso(utcnow()),
        )
        self._invoke_turn(job, raw)
        self.log(f"job {job.submission_key}: {stage} turn {seq} dispatched ({trigger})")

    def _invoke_turn(self, job: Job, raw: str) -> None:
        """One dispatch effect: fresh token (the checkout fetch needs it),
        then the verb. Transport loss leaves the pending record for the
        observe loop. A nonzero verb exit is NOT automatically a refusal:
        the worker keeps a 'submitting' receipt exactly because admission may
        already have happened when zeroshot errored — probe the receipt first
        and strike only a confirmed pre-submission refusal. Anything else
        stays pending for the observe loop's key-based reconciliation; the
        alternative is abandoning the receipt and admitting an overlapping
        turn under a fresh key."""
        try:
            if self.cfg.app_id:  # the checkout fetch may have sat idle for days
                self.runner.install_token(self.runner.mint())
            self.runner.factory(
                self.cfg.driver_dir, "turn", timeout=self.cfg.ssh_timeout, stdin=raw
            )
        except TransientError:
            raise  # outcome unknown — the observe loop owns it from here
        except FactoryError as e:
            if self._turn_receipt_confirms_refusal(job):
                self._turn_strike(job, f"dispatch refused: {e}")
            else:
                self.log(
                    f"job {job.submission_key}: dispatch exited nonzero "
                    "but the receipt does not confirm a pre-submission "
                    "refusal — leaving the pending record to the observe "
                    "loop's reconciliation"
                )

    def _turn_receipt_confirms_refusal(self, job: Job) -> bool:
        """Probe the worker receipt once after a nonzero dispatch. True only
        when NOTHING exists worker-side ('absent') or the receipt already
        settled failed pre-admission — a genuine refusal. Any other answer,
        including an unreadable probe, is not proof: admission uncertainty
        belongs to the observe loop, which reconciles by submission key."""
        turn_dir = f"{self.cfg.worker_state}/turns/{job.turn_key}"
        try:
            out = self.runner.factory(
                self.cfg.driver_dir,
                "turn-observe",
                turn_dir,
                timeout=self.cfg.api_timeout + 60,
            )
            obs = json.loads(out)
        except (FactoryError, TransientError, json.JSONDecodeError) as e:
            self.log(f"job {job.submission_key}: post-dispatch probe deferred ({e})")
            return False
        phase = obs.get("phase") or ""
        # "failed" with no runId is a validation-level failure — nothing admitted.
        return phase == "absent" or (phase == "failed" and not obs.get("runId"))

    def _observe_turn(self, job: Job) -> None:
        turn_dir = f"{self.cfg.worker_state}/turns/{job.turn_key}"
        try:
            out = self.runner.factory(
                self.cfg.driver_dir,
                "turn-observe",
                turn_dir,
                timeout=self.cfg.api_timeout + 60,
            )
        except FactoryError as e:
            # The observe verb itself failing is observation trouble, not a
            # turn failure — defer, never strike.
            self.log(f"job {job.submission_key}: turn-observe deferred ({e})")
            return
        try:
            obs = json.loads(out)
        except json.JSONDecodeError as e:
            raise TransientError(f"turn-observe unparsable: {e}") from e
        phase = obs.get("phase") or ""
        if phase == "absent":
            # Nothing exists worker-side — the dispatch never landed (or a
            # pre-submit refusal left no receipt). Redrive the byte-identical
            # stored freeze; the freeze must not drift newer comments into a
            # batch whose cursor was already fixed.
            self._redrive_turn(job)
            return
        if phase in ("submitting", "active", "unknown"):
            dispatched = parse_iso(job.turn_dispatched_at)
            if dispatched and utcnow() - dispatched > timedelta(
                minutes=self.cfg.turn_deadline_minutes
            ):
                # The deadline strike retires rather than forgets: the run
                # may still be live, and only a confirmed terminal frees the
                # slot and lets the batch redetect.
                self._turn_strike(
                    job,
                    f"turn exceeded the {self.cfg.turn_deadline_minutes}m deadline",
                    retire=True,
                )
            return
        if phase == "failed":
            term = (
                (obs.get("terminal") or {}).get("status")
                or obs.get("note")
                or "run failed"
            )
            self._turn_strike(job, f"turn run failed — {term}")
            return
        if phase == "terminal":
            output = obs.get("output")
            if not output:
                self._turn_strike(job, "turn succeeded without usable output")
                return
            self._apply_turn(job, output)
            return
        self.log(f"job {job.submission_key}: turn-observe phase {phase!r} — deferring")

    def _redrive_turn(self, job: Job) -> None:
        if not job.turn_input:
            # Defensive: the pending record always carries its freeze. Drop
            # the marker so the batch redetects and refreezes instead.
            self.db.update(job, turn_key=None, turn_pending_cursor=None)
            return
        self._invoke_turn(job, job.turn_input)
        job = self.db.get(job.id)
        if job.turn_key:  # still pending (no strike landed): note the retry clock
            self.db.update(job, turn_dispatched_at=iso(utcnow()))
        self.log(f"job {job.submission_key}: turn redispatched (lost dispatch)")

    def _retire_turn(self, job: Job, why: str) -> None:
        """Begin conclusively retiring the in-flight turn: the person or the
        clock ended its stage, so its output must never apply and its failure
        must never strike — but the worker slot stays owned until the run is
        CONFIRMED terminal. 'stop requested' is not 'stopped': an unbound
        submission can still admit after a transport loss, and force-stop is
        asynchronous. The durable stopping flag survives restarts; the
        observe loop reissues the stop until confirmation lands."""
        if not job.turn_key:
            return
        if not job.turn_stopping:
            self.db.update(job, turn_stopping=1)
            self.log(f"job {job.submission_key}: turn retiring ({why})")
        self._issue_turn_stop(job)

    def _issue_turn_stop(self, job: Job) -> None:
        turn_dir = f"{self.cfg.worker_state}/turns/{job.turn_key}"
        try:
            self.runner.factory(
                self.cfg.driver_dir,
                "turn-stop",
                turn_dir,
                timeout=self.cfg.api_timeout + 60,
            )
        except (FactoryError, TransientError) as e:
            self.log(f"job {job.submission_key}: turn-stop deferred ({e})")

    def _observe_retirement(self, job: Job) -> None:
        """Confirm a retiring turn dead, then release its bookkeeping and
        slot. terminal/failed/absent are all proof: the run ended, or never
        existed at all. Anything else reissues the stop — the first attempt
        may have hit a transport loss, and force-stop is asynchronous. The
        output of a turn that finishes while retiring is dropped BY DESIGN:
        the row already moved on, and the uncommitted cursor means nothing
        digested is lost — a later turn redigests the same thread."""
        turn_dir = f"{self.cfg.worker_state}/turns/{job.turn_key}"
        try:
            out = self.runner.factory(
                self.cfg.driver_dir,
                "turn-observe",
                turn_dir,
                timeout=self.cfg.api_timeout + 60,
            )
            obs = json.loads(out)
        except FactoryError as e:
            self.log(f"job {job.submission_key}: retirement observe deferred ({e})")
            return
        except json.JSONDecodeError as e:
            raise TransientError(f"retirement observe unparsable: {e}") from e
        phase = obs.get("phase") or ""
        if phase in ("terminal", "failed", "absent"):
            self.db.update(
                job,
                turn_key=None,
                turn_input=None,
                turn_pending_cursor=None,
                turn_stopping=0,
            )
            self.log(
                f"job {job.submission_key}: turn retirement confirmed "
                f"({phase}) — slot released"
            )
            return
        self._issue_turn_stop(job)

    def _turn_strike(
        self, job: Job, reason: str, clear: bool = True, retire: bool = False
    ) -> None:
        """One consecutive failure. Below the bound the pending record
        clears (or stays, for application retries) and the batch redetects
        next pass; at the bound the row lands in needs-decision with one
        comment — the exact shape other factory failures take. With
        retire=True the turn may still be LIVE worker-side (the deadline
        path): the key never clears early — the stopping bookkeeping owns
        the slot until the run is confirmed terminal."""
        n = job.turn_failures + 1
        if retire:
            self._retire_turn(job, reason)
        if n >= self.cfg.max_turn_failures:
            # needs-decision declines THE CONTENT THAT FAILED — the frozen
            # input's issue text, not the stale creation-time digest. Without
            # this a turn-evolved body would never match the stored digest
            # and the recovery path would re-enter the stage on its own,
            # looping failures forever with no human edit involved.
            digest = job.content_digest
            if job.turn_input:
                try:
                    frozen = json.loads(job.turn_input)
                    digest = hashlib.sha256(
                        f"{frozen['issue'].get('title', '')}\n"
                        f"{frozen['issue'].get('body', '')}".encode()
                    ).hexdigest()
                except (
                    json.JSONDecodeError,
                    KeyError,
                    TypeError,
                ):
                    pass
            nd_fields: dict[str, Any] = {
                "turn_failures": n,
                "content_digest": digest,
                "fail_reason": f"{n} consecutive turn failures — last: {reason}",
            }
            if not retire:
                # A retiring turn keeps its key/input until the run is
                # confirmed terminal — the observe loop's retirement path,
                # not this transition, releases them.
                nd_fields.update(
                    turn_key=None, turn_input=None, turn_pending_cursor=None
                )
            self.db.transition(job, State.NEEDS_DECISION, **nd_fields)
            self.queue_comment(
                job.id,
                f"factory: needs-decision — {n} consecutive turns failed "
                f"(last: {reason}); edit the issue to re-evaluate.",
            )
            self.log(
                f"job {job.submission_key}: {n} consecutive turn failures — needs-decision"
            )
            return
        fields: dict[str, Any] = {"turn_failures": n}
        if clear and not retire:
            fields.update(turn_key=None, turn_input=None, turn_pending_cursor=None)
        self.db.update(job, **fields)
        self.log(
            f"job {job.submission_key}: turn failure {n}/{self.cfg.max_turn_failures} — {reason}"
        )

    def _apply_turn(self, job: Job, output: dict[str, Any]) -> None:
        """Control-side application: validate against the frozen input, PATCH
        the issue body when non-empty, queue the comment through the durable
        outbox, and only then commit the cursor. Every application step is
        idempotent — the PATCH repeats byte-identical content and the outbox
        dedups by turn key — so a crash anywhere simply re-applies from the
        same frozen output next pass.
        shortcut: turn application is not atomic, upgrade to outbox-backed
        body edits if redundant revisions ever bite."""
        # The body applies VERBATIM — stripping it would recreate exactly
        # the byte-loss the prefix check exists to catch (a scoped body
        # starting with whitespace could never survive otherwise). Only the
        # emptiness test normalizes: whitespace-only means no revision.
        body = output.get("body") or ""
        comment = (output.get("comment") or "").strip()
        stage, frozen_body = self._turn_frozen_context(job)
        if body.strip() and body != frozen_body and stage == "planning" and frozen_body:
            # The planning contract is append-only over the scoped body the
            # person already reviewed: byte-for-byte frozen bytes, then
            # whitespace, then the plan section the turn actually owns.
            # `startswith` alone is too weak — 'scoped text, gently edited'
            # passes it while rewriting meaning the person signed off. A
            # violation is data loss on a reviewed artifact, not an
            # application hiccup — reject BEFORE any side effect and count
            # the turn failed so a fresh one redigests instead of retrying
            # the same bad output forever.
            rest = body[len(frozen_body) :] if body.startswith(frozen_body) else body
            if not (
                body.startswith(frozen_body)
                and re.match(r"^\s*## Implementation plan", rest)
            ):
                self._turn_strike(
                    job,
                    "planning output altered the scoped body — the part "
                    "above '## Implementation plan' must survive byte-for-byte",
                )
                return
        revise = bool(body.strip())
        try:
            if revise:
                self.runner.gh(
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{job.repo}/issues/{job.issue_number}",
                    "--input",
                    "-",
                    stdin=json.dumps({"body": body}),
                )
            if comment:
                self._queue_turn_comment(job, comment)
        except TransientError as e:
            # Keep the pending record: next pass re-observes the same frozen
            # output and re-applies. Strikes still count — a systematic
            # rejection must not retry forever.
            self._turn_strike(job, f"application failed: {e}", clear=False)
            return
        done = [s for s in (job.turn_stages_done or "").split(",") if s]
        if stage and stage not in done:
            done.append(stage)
        self.db.update(
            job,
            plan_cursor=job.turn_pending_cursor,
            turn_key=None,
            turn_pending_cursor=None,
            turn_input=None,
            turn_failures=0,
            turn_stages_done=",".join(done),
        )
        self.log(
            f"job {job.submission_key}: turn applied — "
            f"body {'revised' if revise else 'unchanged'}, "
            f"comment {'posted' if comment else 'none'}"
        )

    def _turn_frozen_context(self, job: Job) -> tuple[str, str]:
        """The turn's own truth from its frozen input — the stage it was
        dispatched as and the issue body it saw. The row's current state is
        the wrong source: the person may have swapped labels while the turn
        ran, and the output must validate against what the agent was asked."""
        try:
            frozen = json.loads(job.turn_input or "")
            return (
                frozen.get("stage") or "",
                (frozen.get("issue") or {}).get("body") or "",
            )
        except (
            json.JSONDecodeError,
            AttributeError,
        ):
            return "", ""

    def _turn_frozen_context(self, job: Job) -> tuple[str, str]:
        """The turn's own truth from the frozen input, not the row's current
        state: a stage swap or promotion can intervene between dispatch and
        application, and validation must answer for the stage the turn was
        dispatched as. Returns (stage, frozen issue body) — both empty when
        the freeze is unreadable, which skips prefix enforcement rather than
        inventing a constraint."""
        if not job.turn_input:
            return "", ""
        try:
            frozen = json.loads(job.turn_input)
            return (
                frozen.get("stage") or "",
                (frozen.get("issue") or {}).get("body") or "",
            )
        except (
            json.JSONDecodeError,
            TypeError,
        ):
            return "", ""

    def _queue_turn_comment(self, job: Job, body: str) -> None:
        """Dedupe by turn key: re-application after a crash must never
        double-post. Turn comments never collapse — each is a distinct
        conversation entry, posted as its own new issue comment. The hidden
        key marker is the flush loop's remote-reconciliation anchor: the POST
        and the posted_at commit are separate effects, so only a deterministic
        body marker can prove a remote copy is THIS turn's."""
        exists = self.db.conn.execute(
            "SELECT 1 FROM outbox WHERE job_id = ? AND turn_key = ?",
            (job.id, job.turn_key),
        ).fetchone()
        if exists:
            return
        marked = f"<!-- factory-turn:{job.turn_key} -->\n" + body
        self.db.conn.execute(
            "INSERT INTO outbox (job_id, comment_body, kind, turn_key)"
            " VALUES (?,?,?,?)",
            (job.id, marked, "turn", job.turn_key),
        )
        self.db.conn.commit()

    def _in_flight_count(self) -> int:
        """Worker slots in use: implementation in-flight states, plus every
        live-or-unconfirmed turn — INCLUDING one sharing the row with a
        claimed implementation. The overlap is real compute: a retiring turn
        keeps burning worker capacity until confirmed terminal, so the
        honest count never merges the two into one slot."""
        impl = self.db.jobs_in(*IN_FLIGHT_STATES)
        turns = sum(1 for j in self._turn_rows() if j.turn_key)
        return len(impl) + turns

    # --------------------------------------------------------------- claim --
    def claim_queued(self) -> None:
        """Admit queued jobs while in-flight slots remain. Claiming is FIFO
        by id; each pass over a non-empty queue logs one decision line —
        what was admitted, or why nothing could start. An unchanged waiting
        set at a full cap is steady-state, not a per-tick event."""
        queued = self.db.jobs_in(State.QUEUED)
        if not queued:
            self._last_blocked = []
            return
        in_flight = self._in_flight_count()
        free = max(self.cfg.max_running - in_flight, 0)
        # A row promoted out of the planning stages claims only after its
        # retired turn is confirmed terminal — the implementation must never
        # overlap the dying turn's worker compute or its in-flight effects.
        claimable = [j for j in queued if not j.turn_key]
        admitted = claimable[:free]
        for job in admitted:
            self.db.transition(job, State.CLAIMED)
            self.log(f"job {job.submission_key}: claimed")
        blocked = [j.submission_key for j in queued if j not in admitted]
        slots = f"{in_flight + len(admitted)}/{self.cfg.max_running}"
        if admitted:
            verdict = (
                f"admitted {len(admitted)} of {len(queued)} queued"
                if blocked
                else f"admitted all {len(admitted)} queued"
            )
            waiting = f"; waiting: {', '.join(blocked)}" if blocked else ""
            self.log(f"claim: {verdict} — {slots} slots in use{waiting}")
        elif blocked != self._last_blocked:
            self.log(
                f"claim: nothing admitted — {slots} slots in use"
                f"; waiting: {', '.join(blocked)}"
            )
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
                self.queue_comment(job.id, f"factory: failed during preparation — {e}")
                self.log(f"job {job.submission_key}: FAILED in advance: {e}")

    def _advance_one(self, job: Job) -> None:
        if job.state == State.CLAIMED:
            if self.cfg.app_id:  # App mode: control mints and pushes the token
                token = self.runner.mint()
                self.runner.install_token(token)
                self.db.update(job, token_pushed_at=iso(utcnow()))
                self.log(f"job {job.submission_key}: token pushed")
            self.runner.factory(
                self.cfg.driver_dir,
                "stage",
                job.issue_url,
                "--attempt",
                str(job.attempt),
                timeout=self.cfg.ssh_timeout,
            )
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
                    job.workspace or "",
                    "run",
                    job.issue_url,
                    "--attempt",
                    str(job.attempt),
                    timeout=self.cfg.ssh_timeout,
                    env={"FACTORY_DEADLINE_MINUTES": str(self.cfg.deadline_minutes)},
                )
            except (
                TransientError,
                FactoryError,
            ):
                if not self._receipt_exists(job):
                    raise  # genuinely never started; PREPARING retries submit
        obs = self._observe(job)
        if any(
            u.get("kind") == "meta-unreadable" for u in obs.get("uncertainty") or []
        ):
            # A receipt exists but meta.json is unreadable: defer the RUNNING
            # transition rather than invent workspace/deadline fallbacks.
            raise TransientError("meta unreadable on worker")
        run_id = obs.get("runId") or None
        deadline = obs.get("deadline") or iso(
            utcnow() + timedelta(minutes=self.cfg.deadline_minutes)
        )
        self.db.transition(
            job,
            State.RUNNING,
            run_id=run_id,
            workspace=obs.get("workspace") or job.workspace,
            branch=obs.get("featureBranch") or job.branch,
            delivery_head=obs.get("deliveryHead") or job.delivery_head,
            base_sha=obs.get("baseSha"),
            deadline_at=deadline,
        )
        self.queue_comment(
            job.id,
            f"factory: running — attempt {job.attempt} · run {run_id or 'reconciling'} "
            f"· deadline {deadline[:16]}Z",
        )
        self.log(f"job {job.submission_key}: submitted, run {run_id or '(submitting)'}")

    def _receipt_exists(self, job: Job) -> bool:
        """Remote probe: True if the job's receipt.json exists on the worker.
        Transport trouble raises TransientError — callers then change nothing."""
        if not job.job_dir:
            return False  # no job dir means no receipt
        p = self.runner._ssh_remote(
            f"test -f {Runner._rp(job.job_dir + '/receipt.json')}"
        )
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
                self.cfg.driver_dir,
                "observe",
                job.job_dir,
                timeout=self.cfg.api_timeout + 60,
            )
        except FactoryError as e:
            raise TransientError(f"observe failed: {e}") from e
        try:
            obs = json.loads(out)
        except json.JSONDecodeError as e:
            raise TransientError(f"observe unparsable: {e}") from e
        if obs.get("contract") != JOB_CONTRACT:
            raise TransientError(
                f"observe: unexpected contract {obs.get('contract')!r}"
            )
        return obs

    def _persist_obs(self, job: Job, obs: dict[str, Any]) -> None:
        """Worker truth lands on the row — fields the contract resolved
        (delivery head, deadline) win over anything derived control-side."""
        fields: dict[str, Any] = {}
        for col, key in (
            ("run_id", "runId"),
            ("delivery_head", "deliveryHead"),
            ("workspace", "workspace"),
            ("branch", "featureBranch"),
            ("base_sha", "baseSha"),
            ("deadline_at", "deadline"),
        ):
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
        stamps = [
            d
            for j in jobs
            if j.token_pushed_at and (d := parse_iso(j.token_pushed_at)) is not None
        ]
        if stamps and utcnow() - max(stamps) < timedelta(
            seconds=self.cfg.token_refresh_seconds
        ):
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
        for job in self.db.jobs_in(
            State.RUNNING, State.STOPPING, State.VERIFIED, State.PUBLISHING
        ):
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
        inconclusive = [
            u
            for u in (obs.get("uncertainty") or [])
            if u.get("kind") != "submit-outcome-unknown"
        ]
        if inconclusive:
            self.log(
                f"job {job.submission_key}: "
                + "; ".join(
                    f"{u.get('kind')}: {u.get('message')}" for u in inconclusive
                )
            )

        if phase == "submitting":
            # Submission outcome unknown: reconcile by key only. Never
            # resubmit — the RUNNING row still occupies its slot.
            self.log(
                f"job {job.submission_key}: receipt 'submitting' — waiting on key reconciliation"
            )
            return
        if phase == "aborted":
            self.db.transition(
                job, State.CANCELLED, fail_reason=note or "aborted by operator"
            )
            return
        if phase == "failed" or (
            phase == "terminal"
            and terminal is not None
            and not terminal.get("ok", True)
        ):
            reason = note or "run failed"
            if job.state == State.STOPPING and job.fail_reason:
                reason = f"{job.fail_reason} → {reason}"
            self.db.transition(job, State.FAILED, fail_reason=reason)
            self.queue_comment(
                job.id, f"factory: run failed — {note or 'see job receipt'}"
            )
            return
        if phase == "terminal":
            # Graph terminal-success. A successful graph is not a PR — even a
            # stopped job may have finished before the stop landed; its PR is
            # a real delivery.
            self.db.transition(job, State.VERIFIED)
            self._discover_pr(job)
            return
        # active/validated: still live. Executions cannot restart the
        # checkout's daemon-owned services themselves — anything they spawn
        # dies at their own teardown — so control re-asserts provisioning on
        # a throttle. A clean stop or an exhausted restart budget otherwise
        # reads identically to the dead-postgres loop: verifiers reject and
        # iterations burn. Best-effort: failure is logged, never a verdict.
        if job.state == State.RUNNING and job.workspace:
            last = self._svc_assert.get(job.submission_key, 0.0)
            if time.time() - last >= self.cfg.services_assert_seconds:
                self._svc_assert[job.submission_key] = time.time()
                try:
                    self.runner.factory(
                        self.cfg.driver_dir,
                        "ensure-services",
                        job.workspace,
                        timeout=self.cfg.ssh_timeout,
                    )
                except (FactoryError, TransientError) as e:
                    self.log(
                        f"job {job.submission_key}: service keepalive deferred ({e})"
                    )
        # A STOPPING job gets its stop re-issued on a throttle — force-stop
        # is asynchronous and the first request may not have landed; the
        # slot stays occupied either way.
        if job.state == State.STOPPING:
            requested = (
                parse_iso(job.stop_requested_at) if job.stop_requested_at else None
            )
            if not requested or utcnow() - requested > timedelta(
                seconds=self.cfg.stop_retry_seconds
            ):
                try:
                    self.runner.factory(
                        self.cfg.driver_dir,
                        "stop",
                        job.job_dir or "",
                        timeout=self.cfg.api_timeout,
                    )
                    self.db.update(job, stop_requested_at=iso(utcnow()))
                except (FactoryError, TransientError) as e:
                    self.log(f"job {job.submission_key}: stop re-issue deferred ({e})")

    def _discover_pr(self, job: Job) -> None:
        """Issue -> linked PR via GitHub's closing-references graph (same path
        `factory done` trusts), using control's in-memory token."""
        owner, name = job.repo.split("/", 1)
        try:
            out = self.runner.gh(
                "api",
                "graphql",
                "-f",
                f"query={GRAPHQL_LINKED_PRS}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={job.issue_number}",
            )
            nodes = json.loads(out)["data"]["repository"]["issue"][
                "closedByPullRequestsReferences"
            ]["nodes"]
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
            delivery_head_branch(job.run_id) if job.run_id else ""
        )
        if not expected:
            self.log(
                f"job {job.submission_key}: linked PRs exist but no delivery "
                "head recorded — cannot verify delivery ownership"
            )
            return
        node = next((n for n in nodes if n.get("headRefName") == expected), None)
        if node is None:
            self.log(
                f"job {job.submission_key}: linked PRs exist but none on "
                f"{expected}; waiting for this run's delivery"
            )
            return
        self.db.transition(
            job, State.PUBLISHING, pr_url=node["url"], pr_number=node["number"]
        )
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
                    self.cfg.driver_dir,
                    "stop",
                    job.job_dir or "",
                    timeout=self.cfg.api_timeout,
                )
            except TransientError as e:
                self.log(
                    f"job {job.submission_key}: stop unreachable ({e}); retry next tick"
                )
                continue
            except FactoryError as e:
                # The verb ran and reported unconfirmed/failed — that is
                # exactly what STOPPING exists to keep reconciling.
                self.log(f"job {job.submission_key}: stop unconfirmed ({e})")
            self.db.transition(
                job,
                State.STOPPING,
                stop_requested_at=iso(utcnow()),
                fail_reason=f"deadline exceeded ({job.deadline_at}); stop confirmation pending",
            )
            self.queue_comment(
                job.id,
                f"factory: deadline {(job.deadline_at or '')[:16]}Z exceeded — stop "
                "requested; awaiting terminal confirmation. The job's slot "
                "stays held; manual inspection needed before any new attempt.",
            )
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
            "pr", "view", str(job.pr_number), "--repo", job.repo, "--json", "state"
        )
        state = (json.loads(out).get("state") or "").upper()
        if state == "OPEN":
            if job.state != State.AWAITING_REVIEW:
                self.db.transition(job, State.AWAITING_REVIEW)
                self.queue_comment(
                    job.id,
                    f"factory: awaiting review — {job.pr_url}"
                    + self._overlap_note(job),
                )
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
                self.cfg.driver_dir,
                "done",
                job.job_dir or "",
                timeout=self.cfg.ssh_timeout,
            )
        except FactoryError as e:
            self.log(f"job {job.submission_key}: done deferred ({e})")
            return
        self.db.transition(job, State.MERGED if state == "MERGED" else State.CLOSED)
        self.queue_comment(
            job.id,
            f"factory: {'merged' if state == 'MERGED' else 'closed without merge'} — {job.pr_url}",
        )
        self.log(f"job {job.submission_key}: PR {state}, swept")

    def _pr_paths(self, repo: str, pr_number: int) -> set[str]:
        out = self.runner.gh(
            "pr", "view", str(pr_number), "--repo", repo, "--json", "files"
        )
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
                (job.repo, job.id, str(State.PUBLISHING), str(State.AWAITING_REVIEW)),
            ).fetchall()
            if not siblings or job.pr_number is None:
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
                f"#{n}: " + ", ".join(paths[:5]) + ("…" if len(paths) > 5 else "")
                for n, paths in hits
            )
            return f" — overlaps {parts}; merge order matters"
        except (
            TransientError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
        ):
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
            f"repos/{job.repo}/issues/{job.pr_number}/comments",
        ):
            try:
                # `--method GET` is load-bearing: `gh api` defaults to POST
                # whenever -f/-F fields are passed, so a bare `-f per_page`
                # would POST these read endpoints (a mutation attempt, not a
                # fetch) and the read would fail — or worse, create.
                payload = json.loads(
                    self.runner.gh(
                        "api", "--method", "GET", endpoint, "-f", "per_page=100"
                    )
                )
            except json.JSONDecodeError as e:
                raise TransientError(
                    f"feedback fetch unparsable ({endpoint}): {e}"
                ) from e
            if not isinstance(payload, list):
                raise TransientError(f"feedback fetch returned non-list ({endpoint})")
            out.append(payload)
        return out[0], out[1], out[2]

    @staticmethod
    def _authorized(item: dict) -> bool:
        u = item.get("user") or {}
        if (u.get("type") == "Bot") or str(u.get("login") or "").endswith("[bot]"):
            return False
        return (item.get("author_association") or "") in Coordinator._FEEDBACK_OK_ASSOC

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
                r["id"]
                for r in reviews
                if (r.get("id") or 0) > cur.get("reviews", 0)
                and r.get("submitted_at")  # submitted review, not a draft
                and r.get("state") in ("CHANGES_REQUESTED", "COMMENTED")
                and self._authorized(r)
            ],
            "pull": [
                c["id"]
                for c in inline
                if (c.get("id") or 0) > cur.get("pull", 0) and self._authorized(c)
            ],
            "issue": [
                c["id"]
                for c in convo
                if (c.get("id") or 0) > cur.get("issue", 0) and self._authorized(c)
            ],
        }
        new_cur = json.dumps(
            {
                "reviews": max(
                    [cur.get("reviews", 0)] + [r.get("id") or 0 for r in reviews]
                ),
                "pull": max([cur.get("pull", 0)] + [c.get("id") or 0 for c in inline]),
                "issue": max([cur.get("issue", 0)] + [c.get("id") or 0 for c in convo]),
            }
        )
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
                job,
                State.NEEDS_DECISION,
                fail_reason=f"authorized PR feedback but the {self.cfg.max_rework}-rework bound is reached — a human must resolve the review",
            )
            self.queue_comment(
                job.id,
                f"factory: needs-decision — new authorized feedback on {job.pr_url} but all {self.cfg.max_rework} rework rounds are used; a human must resolve the review.",
            )
            self.log(f"job {job.submission_key}: rework bound reached — needs-decision")
            return
        self._dispatch_rework(job, cursor, items, batch)

    def _dispatch_rework(
        self, job: Job, cursor: str, items: int, batch: dict[str, list[int]]
    ) -> None:
        # Persist the in-flight batch cursor BEFORE the remote call: a crash
        # between worker submit and this transition must not lose which batch
        # went out. It commits to feedback_cursor only when the new run id
        # is observed binding (advance_reworks / the refusal probe below).
        self.db.update(
            job, rework_pending_cursor=cursor, rework_started_at=iso(utcnow())
        )
        try:
            if self.cfg.app_id:  # the PR may have sat for days — fresh token
                self.runner.install_token(self.runner.mint())
            # The batch ids scope the rework task: the worker freezes the
            # full feedback fetch as evidence but digests only this
            # authorized set into the agent's instructions.
            self.runner.factory(
                self.cfg.driver_dir,
                "rework",
                job.job_dir or "",
                timeout=self.cfg.ssh_timeout,
                env={"FACTORY_REWORK_FEEDBACK": json.dumps(batch)},
            )
        except TransientError:
            raise  # outcome unknown — next tick re-detects the same batch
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
                    job,
                    State.NEEDS_DECISION,
                    fail_reason=f"rework refused {n} times — last: {e}",
                )
                self.queue_comment(
                    job.id,
                    f"factory: needs-decision — rework on {job.pr_url} keeps "
                    f"being refused ({e}); manual inspection needed on the "
                    "worker.",
                )
                self.log(
                    f"job {job.submission_key}: rework refused {n} times — needs-decision"
                )
            else:
                self.log(f"job {job.submission_key}: rework deferred ({e})")
            return
        self.db.transition(job, State.REWORKING)
        self.queue_comment(
            job.id,
            f"factory: authorized review feedback on {job.pr_url} — rework "
            f"round {job.rework_count + 1} submitted ({items} item(s))",
        )
        self.log(
            f"job {job.submission_key}: rework round {job.rework_count + 1} dispatched ({items} item(s))"
        )

    def _bind_rework(self, job: Job, obs: dict[str, Any]) -> None:
        """A NEW run id in the receipt = the rework round is live: commit the
        pending cursor, charge the round, and hand the job back to the normal
        running reconcile ladder (VERIFIED -> PUBLISHING -> AWAITING_REVIEW)."""
        new_rid = obs["runId"]
        deadline = obs.get("deadline") or iso(
            utcnow() + timedelta(minutes=self.cfg.deadline_minutes)
        )
        self.db.transition(
            job,
            State.RUNNING,
            run_id=new_rid,
            deadline_at=deadline,
            feedback_cursor=job.rework_pending_cursor or job.feedback_cursor,
            rework_pending_cursor=None,
            rework_count=job.rework_count + 1,
            retry_count=0,
        )
        self._persist_obs(job, obs)
        self.queue_comment(
            job.id,
            f"factory: rework round {job.rework_count} — run `{new_rid}` · "
            f"deadline {deadline[:16]}Z",
        )
        self.log(
            f"job {job.submission_key}: rework round {job.rework_count} running ({new_rid})"
        )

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
                seconds=self.cfg.rework_submit_seconds
            ):
                self.db.transition(
                    job,
                    State.NEEDS_DECISION,
                    fail_reason=f"rework submitted but no new run bound after {self.cfg.rework_submit_seconds}s — inspect the job on the worker",
                )
                self.queue_comment(
                    job.id,
                    f"factory: needs-decision — rework on {job.pr_url} never "
                    "bound a run id; manual inspection needed on the worker.",
                )
                self.log(
                    f"job {job.submission_key}: rework bind timeout — needs-decision"
                )

    # -------------------------------------------------------------- outbox --
    def queue_comment(self, job_id: int, body: str) -> None:
        self.db.conn.execute(
            "INSERT INTO outbox (job_id, comment_body) VALUES (?,?)", (job_id, body)
        )
        self.db.conn.commit()

    def flush_outbox(self) -> None:
        # Turn comments first: each is a distinct conversation entry posted
        # as its own NEW comment, in order — never collapsed, never patched.
        # A failed post holds back later rows for the same job this pass so
        # entries cannot reorder.
        blocked_jobs: set[int] = set()
        turn_rows = self.db.conn.execute(
            "SELECT id, job_id, comment_body, turn_key FROM outbox"
            " WHERE posted_at IS NULL AND kind = 'turn' ORDER BY id"
        ).fetchall()
        for row in turn_rows:
            if row["job_id"] in blocked_jobs:
                continue
            job = self.db.get(row["job_id"])
            try:
                # Reconcile BEFORE posting, every time: the POST and the
                # posted_at commit are separate effects, so a crash or a lost
                # response can leave a remote copy the bookkeeping never
                # recorded. The deterministic turn-key marker makes the
                # remote copy findable; without this pass the retry would
                # double-post the turn's conversation entry.
                if row["turn_key"] and self._turn_comment_posted_remote(
                    job, row["turn_key"]
                ):
                    self.db.conn.execute(
                        "UPDATE outbox SET posted_at = ? WHERE id = ?",
                        (iso(utcnow()), row["id"]),
                    )
                    self.db.conn.commit()
                    self.log(
                        f"turn comment for job {job.submission_key} already "
                        "remote — reconciled without reposting"
                    )
                    continue
                self.runner.gh(
                    "api",
                    "-X",
                    "POST",
                    f"repos/{job.repo}/issues/{job.issue_number}/comments",
                    "--input",
                    "-",
                    stdin=json.dumps({"body": row["comment_body"]}),
                )
            except (TransientError, FactoryError) as e:
                self.db.conn.execute(
                    "UPDATE outbox SET attempts = attempts + 1 WHERE id = ?",
                    (row["id"],),
                )
                self.db.conn.commit()
                blocked_jobs.add(row["job_id"])
                self.log(f"turn comment for job {job.submission_key} deferred ({e})")
                continue
            self.db.conn.execute(
                "UPDATE outbox SET posted_at = ? WHERE id = ?",
                (iso(utcnow()), row["id"]),
            )
            self.db.conn.commit()

        # One updatable comment per job: pending rows collapse to the LATEST
        # body, posted once against the stored comment id. Replays and multiple
        # transitions in one tick can therefore never duplicate comments.
        rows = self.db.conn.execute(
            "SELECT job_id, MAX(id) AS oid FROM outbox WHERE posted_at IS NULL"
            " AND kind = 'status' GROUP BY job_id ORDER BY oid"
        ).fetchall()
        for row in rows:
            job = self.db.get(
                row["job_id"]
            )  # fresh: comment id may have been set this pass
            body = self.db.conn.execute(
                "SELECT comment_body FROM outbox WHERE id = ?", (row["oid"],)
            ).fetchone()["comment_body"]
            try:
                self._post_comment(job, body)
            except (TransientError, FactoryError) as e:
                # kind-scoped like the success update below: a turn comment
                # row for the same job must never inherit status bookkeeping —
                # an undelivered turn entry would be silently discarded.
                self.db.conn.execute(
                    "UPDATE outbox SET attempts = attempts + 1"
                    " WHERE job_id = ? AND posted_at IS NULL AND kind = 'status'",
                    (job.id,),
                )
                self.db.conn.commit()
                self.log(f"comment for job {job.submission_key} deferred ({e})")
                continue
            self.db.conn.execute(
                "UPDATE outbox SET posted_at = ? WHERE job_id = ?"
                " AND posted_at IS NULL AND kind = 'status'",
                (iso(utcnow()), job.id),
            )
            self.db.conn.commit()

    def _turn_comment_posted_remote(self, job: Job, turn_key: str) -> bool:
        """True when the issue thread already carries this turn's comment —
        detected by the hidden deterministic marker `_queue_turn_comment`
        embeds. A read failure raises TransientError like any poll, so the
        poster defers instead of risking the double-post."""
        marker = f"<!-- factory-turn:{turn_key} -->"
        return any(
            marker in (c.get("body") or "")
            for c in self._issue_comments(job.repo, job.issue_number)
        )

    def _post_comment(self, job: Job, body: str) -> None:
        """Upsert the job's single status comment: PATCH by stored comment id,
        POST exactly once. Caller marks the outbox rows posted."""
        if job.status_comment_id:
            self.runner.gh(
                "api",
                "-X",
                "PATCH",
                f"repos/{job.repo}/issues/comments/{job.status_comment_id}",
                "-f",
                f"body={body}",
            )
        else:
            out = self.runner.gh(
                "api",
                "-X",
                "POST",
                f"repos/{job.repo}/issues/{job.issue_number}/comments",
                "-f",
                f"body={body}",
            )
            self.db.update(job, status_comment_id=json.loads(out)["id"])

    # -------------------------------------------------------------- report --
    def list_jobs(self) -> str:
        rows = self.db.conn.execute(
            "SELECT submission_key, state, run_id, pr_number, updated_at, fail_reason"
            " FROM jobs ORDER BY id"
        ).fetchall()
        if not rows:
            return "no jobs"
        lines = []
        for r in rows:
            extra = f" pr#{r['pr_number']}" if r["pr_number"] else ""
            fail = f" ({r['fail_reason'][:60]})" if r["fail_reason"] else ""
            lines.append(
                f"{r['submission_key']:<44} {r['state']:<16} "
                f"{r['run_id'] or '-':<10}{extra} {r['updated_at']}{fail}"
            )
        return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="coordinator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the state dir and schema")
    enq = sub.add_parser(
        "enqueue", help="freeze an issue into a queued job (manual intake)"
    )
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
