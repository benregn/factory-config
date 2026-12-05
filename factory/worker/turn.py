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

plus verb plumbing for bin/factory and tests:

    turn-render-input INPUT_JSON        -> graph input {stage, task} on stdout

The receipt discipline mirrors factory.worker.job in miniature: the
submission is frozen into zeroshot.argv0 BEFORE submit, a lost submit reply
leaves a 'submitting' receipt that observe reconciles by replaying the exact
frozen argv (the executor dedups by submission key, so at most one run ever
exists under it), and pre-submit failures leave NO receipt at all — an
'absent' observation, which the coordinator answers with a redispatch of the
byte-identical frozen input it keeps control-side.

stdlib only, same discipline as coordinator/coordinator.py.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NoReturn

from .files import _atomic_json, _json_file, _json_maybe, utcnow
from .locks import lock_acquire, lock_release
from .status import run_terminal, term_text, terminal_result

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

# Replay budget mirroring factory_job.py: a deterministic submit rejection
# must not re-fail forever on every observation.
REPLAY_BUDGET = int(os.environ.get("FACTORY_REPLAY_BUDGET", "5"))


class _FailOut:
    """lock_acquire's out-parameter duck — failure is this module's fail()."""

    def fail(self, msg: str) -> NoReturn:
        fail(msg)


_FAIL_OUT = _FailOut()


def fail(msg: str) -> NoReturn:
    print(f"FAIL {msg}", file=sys.stderr)
    raise SystemExit(1)


def _run(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    full_env: dict[str, str] | None = None,
    merged: bool = False,
    stdin: str | None = None,
    timeout: int | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess:
    e = dict(full_env) if full_env is not None else dict(os.environ)
    if env:
        e.update(env)
    try:
        return subprocess.run(
            argv,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
            text=True,
            cwd=cwd,
            env=e,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            argv, 127, "", f"{argv[0]}: command not found"
        )
    except subprocess.TimeoutExpired as te:
        tout = te.stdout or ""
        if isinstance(tout, bytes):
            tout = tout.decode(errors="replace")
        return subprocess.CompletedProcess(argv, 124, tout, f"timeout: {te}")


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


def cmd_render_input(args: list[str]) -> int:
    if len(args) != 1:
        fail("turn-render-input: INPUT_JSON required")
    data = validate_input(_json_file(Path(args[0])))
    task = render_brief(data)
    print(json.dumps({"stage": data["stage"], "task": task}))
    return 0


# ------------------------------------------------------------ receipt ------


def receipt_state(turn: Path, state: str, note: str = "", run_id: str = "") -> None:
    r = turn / "receipt.json"
    data = _json_file(r) or {}
    data["state"] = state
    data["updatedAt"] = utcnow()
    if note:
        data["note"] = note
    if run_id:
        data["runId"] = run_id
    _atomic_json(r, data)


def extract_run_id(out: str) -> str:
    v = _json_maybe(out)
    if isinstance(v, dict):
        rid = v.get("runId") or v.get("id")
        if isinstance(rid, str) and rid:
            return rid
    m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out)
    return m.group(0) if m else ""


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
        # observe path owns reconciliation.
        out = {
            "contract": TURN_CONTRACT,
            "submissionKey": key,
            "turnDir": str(turn),
            "state": existing.get("state"),
            "runId": existing.get("runId"),
            "redriven": True,
        }
        print(json.dumps(out))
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
        receipt_init(turn, key, stage, data["issue"]["number"])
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
        rid = extract_run_id(p.stdout)
        if rid:
            receipt_state(turn, "active", "", rid)
        else:
            receipt_state(
                turn,
                "submitting",
                "no run id in submit output; reconcile via submission key",
            )
        out = {
            "contract": TURN_CONTRACT,
            "submissionKey": key,
            "turnDir": str(turn),
            "state": "active" if rid else "submitting",
            "runId": rid or None,
            "notes": notes,
        }
        print(json.dumps(out))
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


def receipt_init(turn: Path, key: str, stage: str, number: int) -> None:
    _atomic_json(
        turn / "receipt.json",
        {
            "state": "prepared",
            "submissionKey": key,
            "stage": stage,
            "issueNumber": number,
            "createdAt": utcnow(),
            "updatedAt": utcnow(),
        },
    )


# ------------------------------------------------------------- observe ------


def _observe_replay(
    turn: Path, receipt: dict[str, Any], uncertainty: list[dict[str, str]]
) -> str:
    """Bind a run id for a 'submitting'/'validated' receipt by replaying the
    frozen argv0 — the executor dedups by submission key. Returns the bound
    run id or ''. Bounded by REPLAY_BUDGET against deterministic rejection."""
    argv0 = turn / "zeroshot.argv0"
    if not argv0.exists():
        uncertainty.append(
            {
                "kind": "submit-outcome-unknown",
                "message": "no frozen submission to replay",
            }
        )
        return ""
    zs_args = [a.decode() for a in argv0.read_bytes().split(b"\0") if a]
    p = _run(["zeroshot", *zs_args, "--detach"], merged=True, full_env=_submit_env())
    (turn / "replay.out").write_text(p.stdout)
    rid = extract_run_id(p.stdout) if p.returncode == 0 else ""
    if rid:
        receipt_state(
            turn, "active", "run reconciled by replaying frozen submission", rid
        )
        return rid
    attempts = int(receipt.get("replayAttempts") or 0) + 1
    data = _json_file(turn / "receipt.json") or {}
    data["replayAttempts"] = attempts
    _atomic_json(turn / "receipt.json", data)
    if attempts >= REPLAY_BUDGET:
        first = next(
            (
                ln.strip()
                for ln in (turn / "replay.out").read_text(errors="replace").splitlines()
                if ln.strip()
            ),
            "",
        )
        receipt_state(
            turn,
            "failed",
            f"submit replay failed {attempts}x, giving up"
            + (f": {first[:160]}" if first else ""),
        )
        return ""
    receipt_state(
        turn,
        "submitting",
        f"submit replay left no run id (rc={p.returncode}) "
        f"(attempt {attempts}/{REPLAY_BUDGET})",
    )
    uncertainty.append(
        {
            "kind": "submit-outcome-unknown",
            "message": f"submit replay left no run id (rc={p.returncode})",
        }
    )
    return ""


def cmd_observe(args: list[str]) -> int:
    if len(args) != 1:
        fail("turn-observe: TURN_DIR required")
    turn = Path(args[0].rstrip("/")).expanduser()
    uncertainty: list[dict[str, str]] = []
    base: dict[str, Any] = {"contract": TURN_CONTRACT, "turnDir": str(turn)}
    receipt = _json_file(turn / "receipt.json")
    if not isinstance(receipt, dict):
        print(json.dumps({**base, "phase": "absent"}))
        return 0
    key = receipt.get("submissionKey")
    state = receipt.get("state")
    run_id = receipt.get("runId") or ""
    base.update(
        {
            "submissionKey": key,
            "stage": receipt.get("stage"),
            "note": receipt.get("note") or "",
        }
    )
    if state in ("submitting", "validated", "prepared") and not run_id:
        # 'prepared' is replayable too: the argv0 froze before the receipt
        # initialized, so the frozen submission always exists — and the
        # executor dedups by key even if the original verb is still alive.
        run_id = _observe_replay(turn, receipt, uncertainty)
        receipt = _json_file(turn / "receipt.json") or receipt
        state = receipt.get("state")
    if not run_id:
        # pre-submit truth: 'submitting' still awaiting a bind, or a
        # replay-exhausted validation-level failure.
        phase = {
            "submitting": "submitting",
            "validated": "submitting",
            "prepared": "submitting",
            "failed": "failed",
        }.get(state, state or "unknown")
        print(
            json.dumps(
                {
                    **base,
                    "phase": phase,
                    "runId": None,
                    "output": None,
                    "terminal": None,
                    "uncertainty": uncertainty,
                }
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
                {
                    **base,
                    "phase": "unknown",
                    "runId": run_id,
                    "output": None,
                    "terminal": None,
                    "uncertainty": uncertainty,
                }
            )
        )
        return 0
    if not run_terminal(st):
        print(
            json.dumps(
                {
                    **base,
                    "phase": "active",
                    "runId": run_id,
                    "output": None,
                    "terminal": None,
                    "uncertainty": uncertainty,
                }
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
            {
                **base,
                "phase": "terminal" if ok else "failed",
                "runId": run_id,
                "output": output,
                "terminal": {"status": status, "ok": ok},
                "uncertainty": uncertainty,
            }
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
        run_id = _observe_replay(turn, receipt, uncertainty)
        receipt = _json_file(turn / "receipt.json") or receipt
        state = receipt.get("state")
    if not run_id:
        # Confirmed pre-admission (or replay-exhausted): force the receipt
        # closed so nothing binds later behind the coordinator's back.
        receipt_state(turn, "failed", "stopped before a run id bound")
        print(
            json.dumps(
                {
                    "contract": TURN_CONTRACT,
                    "stopped": False,
                    "confirmed": True,
                    "note": "no run id bound; receipt closed",
                    "uncertainty": uncertainty,
                }
            )
        )
        return 0
    # Already terminal? force-stop is then a harmless no-op — issuing it
    # unconditionally keeps the verb simple and idempotent for the
    # coordinator's reissuing retirement loop.
    p = _run(["zeroshot", "force-stop", run_id], merged=True)
    note = p.stdout.strip()[:200]
    # force-stop is asynchronous: confirm with a bounded poll so callers
    # learn the difference between 'stop requested' and 'stop confirmed'.
    confirmed = False
    tries = int(os.environ.get("FACTORY_TURN_STOP_TRIES", "4"))
    nap = float(os.environ.get("FACTORY_TURN_STOP_SECONDS", "3"))
    for _ in range(tries):
        st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
        if st is not None and run_terminal(st):
            confirmed = True
            break
        time.sleep(nap)
    out = {
        "contract": TURN_CONTRACT,
        "stopped": p.returncode == 0,
        "runId": run_id,
        "confirmed": confirmed,
        "note": note,
        "uncertainty": uncertainty,
    }
    print(json.dumps(out))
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
    if cmd == "turn-render-input":
        return cmd_render_input(rest)
    print(f"unknown command {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
