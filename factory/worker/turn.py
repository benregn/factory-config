#!/usr/bin/env python3
"""factory_turn.py — worker-side planning-turn record: dispatch, reconcile, stop.

A *turn* is one bounded batch run for the scoping/planning stages: a custom
zeroshot graph (runtime/factory-turn.graph.json) whose single agent node
rewrites the issue body and/or produces a comment, with no services, no
workspace checkpoints, no delivery and no GitHub credentials in the run
environment. The coordinator drives everything over ssh:

    factory turn           (stdin: factory.turn-input/v1 JSON) — freeze + submit
    factory turn-observe TURN_DIR   -> factory.turn/v1 JSON on stdout
    factory turn-stop    TURN_DIR   -> force-stop the turn's run

The receipt discipline mirrors factory.worker.job in miniature: the
submission is frozen into zeroshot.argv0 BEFORE submit, a lost submit reply
leaves a 'submitting' receipt that observe reconciles by replaying the exact
frozen argv (the executor dedups by submission key, so at most one run ever
exists under it), and pre-submit failures leave NO receipt at all — an
'absent' observation, which the coordinator answers with a redispatch of the
byte-identical frozen input it keeps control-side.

stdlib only, same discipline as coordinator/coordinator.py.

factory.turn/v1 — the versioned machine contract
------------------------------------------------
Every payload this module prints — observations, dispatch results, stop
results — is assembled by the one builder (_emission) and shares one key
vocabulary. A key means one thing everywhere it appears:

  contract        always exactly "factory.turn/v1"
  phase           the lifecycle projection — exactly one of:
                    absent     no receipt exists worker-side
                    submitting pre-bind (receipt prepared/validated/submitting)
                    active     a run id is bound and the run is live
                    unknown    bound, but observation failed
                    terminal   the run finished with usable typed output
                    failed     everything else conclusive
                  The word "state" never appears in a payload; receipt
                  state-machine words project onto this vocabulary through
                  the one mapping (_phase_projection).
  runId           the bound run id, or null when nothing has bound —
                  receipt truth, present wherever a receipt exists
  output          {body, comment} — the turn's typed output; null when a
                  finished run yielded none usable. Only finish observations
                  carry the key at all: a live run has no output to ask after
  terminal        {status, ok} — the finished run's normalized terminal
                  result; ok is exactly status == "succeeded" with typed
                  output present. Finish observations only, same rule
  note            the emission's human-facing diagnostic: the receipt's
                  last note at emission time, except in bound-stop results,
                  which carry the stop's own diagnostic (the force-stop
                  output — the receipt is never written there). The blind
                  close needs no override: its diagnostic IS the receipt
                  write it just landed, so the two coincide in one wording.
                  Empty string is a definite answer. Diagnostic text,
                  never wire semantics
  uncertainty     list of {kind, message}, present only when non-empty;
                  kinds: submit-outcome-unknown, observation-failed,
                  output-unusable
  submissionKey / stage / turnDir
                  identity fields — the key the executor dedups on, the
                  planning stage, the receipt directory; populated from the
                  receipt where one exists (turnDir always — it is the
                  verb's own target)
  observedAt      ISO Z timestamp of the emission

Action fields — first-class members of the vocabulary, each present exactly
where its verb establishes it:

  redriven        true on the dispatch idempotent fast path (a redrive of
                  the byte-identical freeze answered without resubmitting)
  notes           the dispatch's operator-log lines (checkout, lane)
  stopped         stop results: the force-stop request was accepted
  confirmed       stop results: the run was positively terminal inside the
                  stop-confirm poll window — not merely that a stop was
                  requested

Sparse-by-absence: a key appears only where the emission truthfully answers
its question. The absent observation is minimal (contract, phase, turnDir,
observedAt). Stop results are action receipts, not observations — they
carry no phase, output or terminal keys; the observation channel owns
lifecycle truth. Dispatch results report the receipt's projection as known
at submit time, never a fresh observation, so they carry no output/terminal
either. A definite negative answer is truth, not absence: runId is null
when nothing bound, output null when a finished run yielded nothing usable.

Versioning: additive-only within v1; breaking changes mint v2.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, NoReturn

from .files import _atomic_json, _json_file, _json_maybe, utcnow
from .locks import lock_acquire, lock_release
from .status import run_terminal, term_text, terminal_result
from .submission import (
    extract_run_id,
    receipt_init,
    receipt_state,
    replay_bind,
    stop_confirm,
)
from .submission import (
    run as _run,
)

MODULE_VERSION = "factory-turn 1 (factory.turn/v1)"

STATE_DIR = Path(
    os.environ.get("FACTORY_STATE_DIR", str(Path.home() / ".local/state/factory"))
)
WORK_ROOT = Path(os.environ.get("FACTORY_WORK_ROOT", str(Path.home() / "factory-work")))
TOKEN_FILE = STATE_DIR / "secrets" / "github-token"
TURNS_ROOT = STATE_DIR / "turns"
LOCKS_DIR = STATE_DIR / "locks"
FACTORY_HOME = os.environ.get("FACTORY_HOME", "")
GH_HOST = os.environ.get("GH_HOST", "")

TURN_CONTRACT = "factory.turn/v1"
INPUT_CONTRACT = "factory.turn-input/v1"
STAGES = ("scoping", "planning")
KEY_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9.-]{0,120}\Z")
ISSUE_URL_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/issues/(\d+)$")


class _FailOut:
    """lock_acquire's out-parameter duck — failure is this module's fail()."""

    def fail(self, msg: str) -> NoReturn:
        fail(msg)


_FAIL_OUT = _FailOut()


def fail(msg: str) -> NoReturn:
    print(f"FAIL {msg}", file=sys.stderr)
    raise SystemExit(1)


# --------------------------------------------------------- contract -------


def _phase_projection(state: Any) -> str:
    """The lifecycle projection of one receipt state — the single mapping
    from the receipt machine's vocabulary onto the contract's. prepared/
    validated/submitting are pre-bind truth ('submitting'); a bound receipt
    is 'active'; conclusive receipts project to their own word. A state
    outside the machine — corruption, never a write path — is 'unknown',
    the least lie the vocabulary offers."""
    return {
        "prepared": "submitting",
        "validated": "submitting",
        "submitting": "submitting",
        "active": "active",
        "terminal": "terminal",
        "failed": "failed",
    }.get(state, "unknown")


def _emission(turn: Path, truth: dict[str, Any]) -> dict[str, Any]:
    """The one assembler for every factory.turn/v1 payload — the module
    docstring carries the field-level contract this enforces. Owns the
    spine (contract, turnDir, observedAt) and the receipt-truth block
    (submissionKey, stage, runId-or-null, note), which it reads off disk
    at emission time: the receipt is the durable truth, and reading it
    here — after the verb's own writes, never from a caller's hand-me-down
    copy — is what makes 'the receipt's last note at emission time' a
    property of the builder rather than a hope per call site. Callers pass
    exactly the truth their verb established, so no key is ever fabricated
    — a question the emission cannot answer leaves no key at all — and a
    verb-owned diagnostic (the force-stop output) overrides the receipt's.
    `uncertainty` is the one sparse list: empty is noise, never truth, so
    it surfaces only while non-empty."""
    payload: dict[str, Any] = {"contract": TURN_CONTRACT, "turnDir": str(turn)}
    receipt = _json_file(turn / "receipt.json")
    # The absent observation is minimal BY CONTRACT — never padded with a
    # receipt that appeared in the microseconds since the verb looked: the
    # emission answers 'nothing exists' as established, and identity keys
    # would contradict the phase rather than inform it. Every other family
    # is safe because receipt writes are append-only, so identity presence
    # can never become untrue between decision and emission.
    if isinstance(receipt, dict) and truth.get("phase") != "absent":
        if receipt.get("submissionKey"):
            payload["submissionKey"] = receipt["submissionKey"]
        if receipt.get("stage"):
            payload["stage"] = receipt["stage"]
        payload["runId"] = receipt.get("runId") or None
        payload["note"] = receipt.get("note") or ""
    payload.update(truth)
    if not payload.get("uncertainty"):
        payload.pop("uncertainty", None)
    payload["observedAt"] = utcnow()
    return payload


def cred_host() -> str:
    return GH_HOST or "github.com"


# ------------------------------------------------------------ input --------


def validate_input(data: Any) -> dict[str, Any]:
    """The control->worker freeze, factory.turn-input/v1. Fail-closed: a
    malformed freeze means a coordinator bug, not user error — refuse before
    any checkout mutation or spend."""
    if not isinstance(data, dict):
        fail("turn input is not a JSON object")
    if data.get("contract") != INPUT_CONTRACT:
        fail(f"turn input contract is {data.get('contract')!r}, want {INPUT_CONTRACT}")
    key = data.get("key")
    if not isinstance(key, str) or not KEY_RE.match(key):
        fail(f"turn input key {key!r} is not a safe submission key")
    if data.get("stage") not in STAGES:
        fail(f"turn input stage {data.get('stage')!r} not in {STAGES}")
    issue = data.get("issue")
    if not isinstance(issue, dict):
        fail("turn input lacks an issue object")
    if not isinstance(issue.get("number"), int) or issue["number"] < 1:
        fail("turn input issue.number must be a positive integer")
    for field in ("title", "url"):
        if not isinstance(issue.get(field), str):
            fail(f"turn input issue.{field} must be a string")
    if not ISSUE_URL_RE.match(issue["url"]):
        fail(f"turn input issue.url {issue['url']!r} is not a github.com issue URL")
    if not isinstance(issue.get("body"), str):
        fail("turn input issue.body must be a string")
    comments = data.get("comments")
    if not isinstance(comments, list):
        fail("turn input comments must be an array")
    for c in comments:
        if not isinstance(c, dict) or not isinstance(c.get("id"), int):
            fail("turn input comment entries need an integer id")
        for field in ("author", "createdAt", "body"):
            if not isinstance(c.get(field), str):
                fail(f"turn input comment {c.get('id')} lacks string {field}")
    new_ids = data.get("newCommentIds")
    if not isinstance(new_ids, list) or not all(isinstance(i, int) for i in new_ids):
        fail("turn input newCommentIds must be an array of integers")
    return data


# ------------------------------------------------------------ brief --------


def render_brief(data: dict[str, Any]) -> str:
    """The task string the agent reads. Everything the turn knows, frozen:
    the issue, its body, the whole comment thread with the triggering batch
    marked. Rendered worker-side so the brief format versions with the graph
    and the skills that interpret it."""
    issue = data["issue"]
    stage = data["stage"]
    frozen = utcnow()
    lines = [
        f"You are performing one {stage} turn for GitHub issue {issue['url']}.",
        "",
        f"Stage: {stage}",
        f"Repository: {_repo_slug(issue['url'])}",
        f"Issue #{issue['number']}: {issue['title']}",
        "",
        "A read-only copy of the repository at its default branch is your "
        "workspace. Read it to ground your judgment; never write to it.",
        "",
        f"--- Current issue body (verbatim, frozen at {frozen}) ---",
        # Verbatim — no strip: the planning stage must reproduce the scoped
        # part byte-for-byte, which is impossible if the bytes never reach
        # the agent.
        issue["body"] if issue["body"] else "(the issue body is empty)",
        "--- End issue body ---",
        "",
        f"--- Comment thread (oldest first, frozen at {frozen}) ---",
    ]
    new_ids = set(data.get("newCommentIds") or [])
    comments = data.get("comments") or []
    if not comments:
        lines.append("(no comments yet)")
    for c in comments:
        mark = " · NEW" if c["id"] in new_ids else ""
        lines.append(
            f"### comment · @{c['author']} · {c['createdAt']} · id {c['id']}{mark}"
        )
        # The whole comment, untruncated: the cursor commits the batch as
        # digested, so anything cut here would be silently lost feedback.
        lines.append(c["body"])
        lines.append("")
    lines += [
        "--- End comment thread ---",
        "",
    ]
    if data.get("firstTurn"):
        lines.append(
            "This is the first turn of the stage — digest the whole thread. "
            "Comments marked · NEW are the batch this turn digests."
        )
    else:
        lines.append(
            "Comments marked · NEW are the batch this turn digests; the rest "
            "of the thread is earlier context. You are stateless — read all of it."
        )
    return "\n".join(lines)


def _repo_slug(url: str) -> str:
    m = ISSUE_URL_RE.match(url)
    return f"{m.group(1)}/{m.group(2)}" if m else "?"


# ------------------------------------------------------- lane connections --


def _conn_registered(key: str) -> bool:
    p = _run(["zeroshot", "connection", "list"])
    data = _json_maybe(p.stdout)
    if not isinstance(data, dict):
        return False
    return any(
        isinstance(c, dict) and c.get("key") == key
        for c in data.get("connections") or []
    )


def _conn_set(key: str, obj: dict[str, str]) -> bool:
    p = _run(
        ["zeroshot", "connection", "set", key, "--json-stdin"], stdin=json.dumps(obj)
    )
    return p.returncode == 0


# Canonical connection key + env fields per provider — the small slice of
# bin/factory's lane machinery a turn needs (worker lane only, never a
# review lane, never the github delivery connection).
def _provider_conn_key(provider: str) -> str:
    return {"opencode": "opencode", "opencode-go": "opencode"}.get(provider, provider)


_PROVIDER_FIELDS = {
    "openai": ["OPENAI_API_KEY"],
    "anthropic": ["ANTHROPIC_API_KEY", "ANTHROPIC_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"],
    "openrouter": ["OPENROUTER_API_KEY"],
    "opencode": ["OPENCODE_API_KEY"],
    "opencode-go": ["OPENCODE_API_KEY"],
    "github": ["COPILOT_GITHUB_TOKEN"],
    "bedrock": [
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_REGION",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    ],
}


def _gw_resolve() -> tuple[str, str, str]:
    """base, key, api — mirroring bin/factory's gw_resolve: env first, then
    the exe.dev llm-integration autodetect, then the ambient placeholder."""
    base = (
        os.environ.get("FACTORY_GATEWAY_BASE_URL")
        or os.environ.get("GATEWAY_BASE_URL")
        or ""
    )
    key = (
        os.environ.get("FACTORY_GATEWAY_API_KEY")
        or os.environ.get("GATEWAY_API_KEY")
        or ""
    )
    api = (
        os.environ.get("FACTORY_GATEWAY_API")
        or os.environ.get("GATEWAY_API")
        or "openai-responses"
    )
    if not base:
        p = _run(
            [
                "curl",
                "-fsS",
                "--max-time",
                "3",
                "https://reflection.int.exe.xyz/integrations",
            ]
        )
        if '"type"' in p.stdout and "llm" in p.stdout:
            base = "https://llm.int.exe.xyz/v1"
    return base, key or "exe-ambient", api


def sync_lane_connection(provider: str) -> str:
    """Ensure the worker lane's zeroshot connection exists. Returns a note
    for the operator log; never fails — a connection registered later can
    still serve the run, and validation does not check availability."""
    if provider == "gateway":
        base, key, api = _gw_resolve()
        if not base:
            return "WARN provider 'gateway' needs FACTORY_GATEWAY_BASE_URL (or an exe.dev llm integration)"
        if _conn_set(
            "gateway",
            {"GATEWAY_BASE_URL": base, "GATEWAY_API_KEY": key, "GATEWAY_API": api},
        ):
            return f"zeroshot connection 'gateway' synced ({base}, api={api})"
        return "WARN could not register gateway connection"
    conn = _provider_conn_key(provider)
    if _conn_registered(conn):
        return f"zeroshot connection '{conn}' registered"
    obj = {
        f: os.environ[f]
        for f in _PROVIDER_FIELDS.get(provider, [])
        if os.environ.get(f)
    }
    if obj and _conn_set(conn, obj):
        return f"zeroshot connection '{conn}' synced from environment"
    return (
        f"WARN no credential for provider '{provider}' — the run may fail "
        f"for lack of a '{conn}' connection"
    )


# ---------------------------------------------------------- checkout --------
# The planning checkout is one shared, read-only clone per worker at
# $FACTORY_WORK_ROOT/_planning, fetched fresh per turn. Credentials never
# persist into its config: every git invocation carries the helper inline
# (-c), so the turn's disposable copy of the workspace — .git included —
# contains no credential path at all.


def _git_cred_args() -> list[str]:
    host = cred_host()
    return [
        "-c",
        "credential.helper=",
        "-c",
        f"credential.https://{host}.helper=!factory-git-credential",
    ]


def refresh_planning_checkout(repo: str, notes: list[str]) -> Path:
    """Clone or fetch+reset the shared planning checkout to the remote
    default branch. Failure exits nonzero BEFORE any receipt exists — the
    coordinator counts the dispatch refusal and redetects next tick."""
    host = cred_host()
    planning = WORK_ROOT / "_planning"
    url = f"https://{host}/{repo}.git"
    if not (planning / ".git").is_dir():
        if planning.exists() and any(planning.iterdir()):
            fail(
                f"planning checkout {planning} exists but is not a git clone — inspect it"
            )
        WORK_ROOT.mkdir(parents=True, exist_ok=True)
        p = _run(
            ["git", *_git_cred_args(), "clone", "--", url, str(planning)], merged=True
        )
        if p.returncode != 0:
            fail(f"planning clone failed: {p.stdout.strip()[:300]}")
        notes.append(f"planning checkout cloned ({repo})")
    else:
        _meta = _json_file(planning / ".git" / "factory-turn-origin.json") or {}
        p = _run(
            [
                "git",
                "-C",
                str(planning),
                *_git_cred_args(),
                "fetch",
                "--quiet",
                "origin",
            ],
            merged=True,
        )
        if p.returncode != 0:
            fail(f"planning fetch failed: {p.stdout.strip()[:300]}")
    # Default branch: the remote's HEAD, re-asserted every turn — the remote
    # can rename its default and the checkout must follow. This probe contacts
    # the remote, so it needs the same inline credentials as clone/fetch — on
    # an App-mode worker there are no ambient ones.
    p = _run(
        [
            "git",
            "-C",
            str(planning),
            *_git_cred_args(),
            "remote",
            "set-head",
            "origin",
            "--auto",
        ],
        merged=True,
    )
    if p.returncode != 0:
        fail(f"planning default-branch probe failed: {p.stdout.strip()[:200]}")
    p = _run(
        ["git", "-C", str(planning), "rev-parse", "--verify", "origin/HEAD"],
        merged=True,
    )
    if p.returncode != 0 or not p.stdout.strip():
        fail("planning checkout has no origin/HEAD")
    for argv in (["reset", "--quiet", "--hard", "origin/HEAD"], ["clean", "-fdqx"]):
        p = _run(["git", "-C", str(planning), *argv], merged=True)
        if p.returncode != 0:
            fail(f"planning reset failed: {p.stdout.strip()[:200]}")
    return planning


# ------------------------------------------------------------- dispatch -----


def cmd_turn(args: list[str]) -> int:
    """The dispatch verb. Reads factory.turn-input/v1 on stdin, freezes it,
    refreshes the planning checkout, renders graph input + runtime, and
    submits detached. Idempotent: a receipt-bearing turn dir answers with
    its current state instead of resubmitting (ssh-loss redrives)."""
    if args:
        fail("turn: no arguments — the freeze arrives on stdin")
    raw = sys.stdin.read()
    data = validate_input(_json_maybe(raw))
    key = data["key"]
    stage = data["stage"]
    turn = TURNS_ROOT / key
    notes: list[str] = []

    if (turn / "input.json").exists():
        # The key-for-input rule outranks the redrive fast path: compare the
        # freeze BEFORE anything else, so a reused key with different input
        # fails loudly even when a receipt already exists.
        prior = (turn / "input.json").read_text()
        if prior != raw and prior.strip():
            fail(
                f"turn dir {turn} already holds a DIFFERENT freeze — "
                "a submission key must never be reused across inputs"
            )
    existing = _json_file(turn / "receipt.json")
    if isinstance(existing, dict) and existing.get("submissionKey") == key:
        # Redrive after a lost ssh ack: the freeze is byte-identical by
        # contract (the coordinator persists it), so there is nothing to do
        # but report. Never resubmit — zeroshot dedups by key, and the
        # observe path owns reconciliation. The report is the receipt's
        # lifecycle projection as it stands — never receipt state-machine
        # words, never a fresh observation.
        print(
            json.dumps(
                _emission(
                    turn,
                    {
                        "phase": _phase_projection(existing.get("state")),
                        "redriven": True,
                    },
                )
            )
        )
        return 0
    turn.mkdir(parents=True, exist_ok=True)
    # Atomic write: a kill mid-write must never leave a truncated freeze the
    # byte-identical redrive then mismatches against, wedging the turn.
    tmp_in = turn / "input.json.tmp"
    tmp_in.write_text(raw)
    tmp_in.replace(turn / "input.json")

    repo = _repo_slug(data["issue"]["url"])

    # Graph input: the structured freeze rendered into the agent's brief.
    task = render_brief(data)
    graph_input = {"stage": stage, "task": task}
    _atomic_json(turn / "graph-input.json", graph_input)

    # Runtime plan: rendered from the same pi-turn.json.in template machinery
    # as implementation runs — plain string substitution, immutable paths.
    home = FACTORY_HOME
    if not home:
        fail("turn: FACTORY_HOME unset — the runtime template cannot be located")
    template_p = Path(home) / "runtime" / "pi-turn.json.in"
    graph_p = Path(home) / "runtime" / "factory-turn.graph.json"
    if not template_p.is_file() or not graph_p.is_file():
        fail(f"turn bundle incomplete: {template_p} / {graph_p}")
    provider = os.environ.get("PI_PROVIDER", "openai")
    model = os.environ.get("PI_MODEL", "openai-codex/gpt-6-luna")
    effort = os.environ.get("PI_EFFORT", "high")
    skill = f"factory-{stage}"
    rendered = template_p.read_text()
    for ph, val in (
        ("__FACTORY_HOME__", home),
        ("__PI_PROVIDER__", provider),
        ("__PI_MODEL__", model),
        ("__PI_EFFORT__", effort),
        ("__TURN_SKILL__", skill),
        ("__SIZE__", "medium"),
    ):
        rendered = rendered.replace(ph, val)
    runtime = _json_maybe(rendered)
    if not isinstance(runtime, dict):
        fail("turn: rendered runtime is not a JSON object")
    # Sizes are target-owned since zeroshot 12 — omit exactly like run does.
    runtime.pop("size", None)
    runtime["workspaceCheckpoints"] = False
    _atomic_json(turn / "runtime.json", runtime)

    _atomic_json(
        turn / "meta.json",
        {
            "submissionKey": key,
            "stage": stage,
            "issue": {
                "number": data["issue"]["number"],
                "url": data["issue"]["url"],
                "title": data["issue"]["title"],
            },
            "repository": repo,
            "planningCheckout": str(WORK_ROOT / "_planning"),
            "createdAt": utcnow(),
            "runtime": {"provider": provider, "model": model, "effort": effort},
        },
    )

    # The submit window mutates machine-shared connection config — serialize
    # with implementation submissions on the same mutex.
    lock_acquire(
        LOCKS_DIR / "submit",
        verb="turn",
        pid=os.getpid(),
        wait=120,
        out=_FAIL_OUT,
        label="turn",
        target=key,
    )
    try:
        # The planning checkout is machine-shared mutable state exactly like
        # the connection config: an orphaned concurrent verb must never
        # reset the tree out from under this submission's workspace copy.
        planning = refresh_planning_checkout(repo, notes)
        notes.append(sync_lane_connection(provider))

        zs_args = [
            "run",
            "--title",
            f"{stage.capitalize()} turn {repo} issue {data['issue']['number']}",
            "--graph",
            str(graph_p),
            "--input",
            str(turn / "graph-input.json"),
            "--runtime-config",
            str(turn / "runtime.json"),
            "--workspace",
            "--copy-workspace",
            "--cwd",
            str(planning),
            "--submission-key",
            key,
        ]
        # Validate first (no spend), then freeze the replay exactly like
        # `factory run` does: the argv without --detach.
        env = _submit_env()
        p = _run(["zeroshot", *zs_args, "--validate-only"], merged=True, full_env=env)
        (turn / "validate.out").write_text(p.stdout)
        if p.returncode != 0:
            fail(f"turn validation failed: {p.stdout.strip()[:300]}")
        (turn / "zeroshot.argv0").write_bytes("\0".join(zs_args).encode() + b"\0")
        receipt_init(turn, key, stage=stage, issueNumber=data["issue"]["number"])
        receipt_state(turn, "validated")
        # Submitting intent lands BEFORE the executor effect: a crash here
        # leaves a 'submitting' receipt the observe replay reconciles by key.
        receipt_state(turn, "submitting", "submission issued; awaiting run id")
        p = _run(["zeroshot", *zs_args, "--detach"], merged=True, full_env=env)
        (turn / "submit.out").write_text(p.stdout)
        if p.returncode != 0:
            receipt_state(
                turn,
                "submitting",
                f"submit command exited {p.returncode}; reconcile before retrying",
            )
            fail(f"turn submit returned an error; receipt kept as 'submitting': {turn}")
        # The fallback token layer is replay-only: an initial submit is not
        # key-scoped recovery truth, and a truncated fallback token must not
        # aim later status/stop calls at the wrong run.
        rid = extract_run_id(p.stdout, allow_fallback=False)
        if rid:
            # The empty note would leave 'awaiting run id' standing on a
            # bound receipt — now that emissions carry the receipt's note
            # as their diagnostic, the write has to be true.
            receipt_state(turn, "active", f"run bound: {rid}", rid)
        else:
            receipt_state(
                turn,
                "submitting",
                "no run id in submit output; reconcile via submission key",
            )
        truth: dict[str, Any] = {
            "phase": "active" if rid else "submitting",
            "notes": notes,
        }
        if not rid:
            # A clean submit reply with no extractable run id is the moment
            # the uncertainty originates — admission neither proven nor
            # disproven until the key-scoped replay reconciles it.
            truth["uncertainty"] = [
                {
                    "kind": "submit-outcome-unknown",
                    "message": "submit output carried no run id; "
                    "reconcile via submission key",
                }
            ]
        print(json.dumps(_emission(turn, truth)))
        return 0
    finally:
        lock_release(LOCKS_DIR / "submit", pid=os.getpid())


def _submit_env() -> dict[str, str]:
    """The turn run's submission environment: NO github authority of any
    kind — there is no delivery node, and a static token or token-file
    binding would be a credential the turn never needs. Model credentials
    arrive only through the executor's connection resolution."""
    env = dict(os.environ)
    for var in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "ZEROSHOT_GITHUB_TOKEN_FILE",
    ):
        env.pop(var, None)
    return env


# ------------------------------------------------------------- observe ------


def cmd_observe(args: list[str]) -> int:
    if len(args) != 1:
        fail("turn-observe: TURN_DIR required")
    turn = Path(args[0].rstrip("/")).expanduser()
    uncertainty: list[dict[str, str]] = []
    receipt = _json_file(turn / "receipt.json")
    if not isinstance(receipt, dict):
        print(json.dumps(_emission(turn, {"phase": "absent"})))
        return 0
    state = receipt.get("state")
    run_id = receipt.get("runId") or ""
    if state in ("submitting", "validated", "prepared") and not run_id:
        # 'prepared' is replayable too: the argv0 froze before the receipt
        # initialized, so the frozen submission always exists — and the
        # executor dedups by key even if the original verb is still alive.
        run_id = replay_bind(turn, env=_submit_env(), uncertainty=uncertainty)
        receipt = _json_file(turn / "receipt.json") or receipt
        state = receipt.get("state")
    # The receipt the emission reports is read inside the builder, after
    # the replay's own writes — so 'the receipt's last note at emission
    # time' holds across the re-read without any hand-copying here.
    if not run_id:
        # pre-submit truth: 'submitting' still awaiting a bind, or a
        # replay-exhausted validation-level failure.
        print(
            json.dumps(
                _emission(
                    turn,
                    {
                        "phase": _phase_projection(state),
                        "uncertainty": uncertainty,
                    },
                )
            )
        )
        return 0
    p = _run(["zeroshot", "status", run_id], merged=True)
    st = _json_maybe(p.stdout)
    if p.returncode != 0 or st is None:
        uncertainty.append(
            {
                "kind": "observation-failed",
                "message": f"zeroshot status unreadable: {p.stdout.strip()[:200]}",
            }
        )
        print(
            json.dumps(
                _emission(
                    turn,
                    {"phase": "unknown", "uncertainty": uncertainty},
                )
            )
        )
        return 0
    if not run_terminal(st):
        print(
            json.dumps(
                _emission(
                    turn,
                    {"phase": "active", "uncertainty": uncertainty},
                )
            )
        )
        return 0
    tr = terminal_result(st)
    status = term_text(tr)
    ok = isinstance(tr, dict) and tr.get("status") == "succeeded"
    output = None
    if ok:
        out = tr.get("output")
        if (
            isinstance(out, dict)
            and isinstance(out.get("body"), str)
            and isinstance(out.get("comment"), str)
        ):
            output = {"body": out["body"], "comment": out["comment"]}
        else:
            ok = False
            uncertainty.append(
                {
                    "kind": "output-unusable",
                    "message": "terminal success without the typed "
                    "{body, comment} output",
                }
            )
    if ok:
        receipt_state(turn, "terminal", f"terminal: {status}", run_id)
    else:
        receipt_state(turn, "failed", f"terminal: {status}", run_id)
    print(
        json.dumps(
            _emission(
                turn,
                {
                    "phase": "terminal" if ok else "failed",
                    # output is null — a definite negative answer — when the
                    # finished run yielded no usable typed output; a live
                    # run's emissions above carry no key at all. The note
                    # the builder reads is the terminal write just landed.
                    "output": output,
                    "terminal": {"status": status, "ok": ok},
                    "uncertainty": uncertainty,
                },
            )
        )
    )
    return 0


# ---------------------------------------------------------------- stop ------


def cmd_stop(args: list[str]) -> int:
    if len(args) != 1:
        fail("turn-stop: TURN_DIR required")
    turn = Path(args[0].rstrip("/")).expanduser()
    receipt = _json_file(turn / "receipt.json")
    if not isinstance(receipt, dict):
        fail(f"turn-stop: {turn} is not a turn directory")
    run_id = receipt.get("runId") or ""
    state = receipt.get("state")
    uncertainty: list[dict[str, str]] = []
    if not run_id and state in ("submitting", "validated", "prepared"):
        # 'No run id yet' is not 'nothing admitted': the original submission
        # may have landed while its ack was lost. Reconcile by key first —
        # the replay binds the truth (the executor dedups), at the price of
        # at most a few seconds of compute when admission genuinely never
        # happened: the replayed submission is then stopped immediately
        # below. Closing the receipt blind would abandon a possible live
        # run behind the coordinator's back.
        run_id = replay_bind(turn, env=_submit_env(), uncertainty=uncertainty)
        receipt = _json_file(turn / "receipt.json") or receipt
        state = receipt.get("state")
    if not run_id:
        # Confirmed pre-admission (or replay-exhausted): force the receipt
        # closed so nothing binds later behind the coordinator's back. No
        # note override here — unlike the force-stop path below, this
        # path's whole diagnostic IS the receipt write it just landed, so
        # the builder's receipt-truth note already says exactly what the
        # stop did, in one wording.
        receipt_state(turn, "failed", "stopped before a run id bound")
        print(
            json.dumps(
                _emission(
                    turn,
                    {
                        "stopped": False,
                        "confirmed": True,
                        "uncertainty": uncertainty,
                    },
                )
            )
        )
        return 0
    # Already terminal? force-stop is then a harmless no-op — issuing it
    # unconditionally keeps the verb simple and idempotent for the
    # coordinator's reissuing retirement loop.
    p = _run(["zeroshot", "force-stop", run_id], merged=True)
    note = p.stdout.strip()[:200]
    # force-stop is asynchronous: confirm with the chassis's bounded
    # check-first poll so callers learn the difference between 'stop
    # requested' and 'stop confirmed'.
    confirmed = stop_confirm(run_id, default_tries=4, default_seconds=3)
    print(
        json.dumps(
            _emission(
                turn,
                {
                    "stopped": p.returncode == 0,
                    "confirmed": confirmed,
                    "note": note,
                    "uncertainty": uncertainty,
                },
            )
        )
    )
    return 0 if p.returncode == 0 else 1


# ------------------------------------------------------------------ main ----


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = args[0], args[1:]
    if cmd == "--version":
        print(MODULE_VERSION)
        return 0
    if cmd == "turn":
        return cmd_turn(rest)
    if cmd == "turn-observe":
        return cmd_observe(rest)
    if cmd == "turn-stop":
        return cmd_stop(rest)
    print(f"unknown command {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
