#!/usr/bin/env python3
"""factory_job.py — worker-side job record: contract, reconcile, sweep.

`bin/factory` owns environment entry and bootstrap (config load, doctor,
stage, run submission). This module owns the durable job record — receipt
writes, the lost-submit replay, run-status interpretation, the delivery-head
contract, and the post-review sweep — plus the machine contract both sides
share. stdlib only, same discipline as coordinator/coordinator.py.

    factory observe JOB_DIR          -> factory.job/v1 JSON on stdout
    factory status [JOB_DIR] [--json]  same reconcile, human render (default)
    factory stop  [JOB_DIR]
    factory done  JOB_DIR [--force] [--no-archive] [--keep-checkout] [--dry-run]
    factory receipt-init JOB KEY     (verb plumbing for bin/factory run)
    factory receipt-state JOB STATE [NOTE] [RUN_ID]
    factory record-delivery-head JOB [RUN_ID]
    factory delivery-head RUN_ID
    factory extract-run-id TEXT

factory.job/v1 — the versioned machine contract
-----------------------------------------------
`observe` performs the same receipt<->run reconcile `status` does (frozen
zeroshot.argv0 replay included), then emits:

  contract        "factory.job/v1"
  jobId           job directory name
  submissionKey   the actual key the executor dedups on (receipt truth —
                  never re-derived)
  jobDir          receipt directory on this machine
  workspace       checkout path frozen in meta.json
  repository      owner/repo
  issue           {number, url, title}
  attempt         attempt ordinal
  featureBranch   checked-out working branch
  baseBranch / baseSha
  createdAt / stopDeadlineMinutesFromSubmit
  deadline        createdAt + stopDeadlineMinutesFromSubmit (ISO Z), or null
  deliveryHead    resolved PR head for THIS attempt's delivery:
                  meta.deliveryHead first, else the executor-contract
                  fallback (zeroshot >=16: featureBranch; <=15:
                  zeroshot/v2-<sha256(runId)[:20]>)
  phase           receipt state: prepared | validated | submitting |
                  active | terminal | failed | aborted
  runId           bound run id, or null
  note            last receipt note
  terminal        normalized terminal result, or null:
                  {status, note, ok} — ok=false when the verdict text matches
                  fail|stop|cancel|abort|error
  run             last `zeroshot status` observation this call, or null:
                  {phase, terminal{status,reason}, urls[],
                   lineage{resumedFrom, successorRunId}}
  pr              exact PR receipt for THIS attempt, or null:
                  {url, number, state, headRefName, verified, source}
                  source "done"   — head-verified record kept by the sweep
                  source "status" — delivery URL observed in run status
                  (verified=false until a head check binds it)
  error           {kind, message} or null      ("job-failed")
  uncertainty     list of {kind, message}      ("submit-outcome-unknown",
                  "observation-failed", "meta-unreadable",
                  "receipt-inconsistent", "resume-lineage")
  observedAt      observation timestamp (ISO Z)

`observe` exits 0 whenever a contract was emitted — uncertainty travels
in-band. It exits nonzero only when no job can be observed at all (bad dir,
missing receipt), keeping transport/usage failures distinct from a job
whose truth is merely unclear. `status --json` is an alias.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

CONTRACT = "factory.job/v1"
MODULE_VERSION = "factory-job 1 (factory.job/v1)"

STATE_DIR = Path(os.environ.get(
    "FACTORY_STATE_DIR", str(Path.home() / ".local/state/factory")))
WORK_ROOT = Path(os.environ.get(
    "FACTORY_WORK_ROOT", str(Path.home() / "factory-work")))
TOKEN_FILE = STATE_DIR / "secrets" / "github-token"
LEGACY_MARKER = STATE_DIR / "active"   # pre-lock-era machine-wide marker
LOCKS_DIR = STATE_DIR / "locks"
JOBS_ROOT = STATE_DIR / "jobs"
GH_HOST = os.environ.get("GH_HOST", "")

# Receipt states that can hold (or be about to hold) a live run — the
# liveness half of job enumeration; a held run.lock is the other half.
LIVE_RECEIPT_STATES = frozenset(
    {"active", "submitting", "validated", "prepared"})
JOB_LOCK_NAME = "run.lock"             # per-job lock dir inside the job dir

# Receipt note is "terminal: <terminalResult.status>" — the success/failure
# split shared with the coordinator: a verdict matching _TERM_BAD is not a
# successful delivery even though the run is finished.
_TERM_BAD = re.compile(r"(?i)fail|stop|cancel|abort|error")
_TERM_LIVE_OR_DONE = re.compile(
    r"(?i)finish|complet|fail|stop|cancel|termin|abort|succeed")
_PR_URL_RE = re.compile(r"/pull/(\d+)$")


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


class Out:
    """PASS/note go to stdout for operators, stderr in machine mode so the
    contract owns stdout alone. WARN/FAIL always stderr."""

    def __init__(self, machine: bool = False) -> None:
        self.machine = machine

    def _w(self):
        return sys.stderr if self.machine else sys.stdout

    def note(self, msg: str) -> None:
        print(f"     {msg}", file=self._w())

    def pass_(self, msg: str) -> None:
        print(f"PASS {msg}", file=self._w())

    def warn(self, msg: str) -> None:
        print(f"WARN {msg}", file=sys.stderr)

    def fail(self, msg: str) -> NoReturn:
        print(f"FAIL {msg}", file=sys.stderr)
        raise SystemExit(1)


def _run(argv: list[str], *, env: dict[str, str] | None = None,
         full_env: dict[str, str] | None = None, merged: bool = False,
         stdin: str | None = None,
         cwd: str | None = None) -> subprocess.CompletedProcess:
    """Bash $(cmd 2>&1) semantics when merged; missing binary -> rc 127.
    `env` is an overlay on os.environ (credential injection); `full_env`
    replaces the environment wholesale — the sanitized replay environment,
    where keys popped by submission_env() must stay absent. Overlaying a
    sanitized env would leak the ambient tokens it removed."""
    e = dict(full_env) if full_env is not None else dict(os.environ)
    if env:
        e.update(env)
    try:
        return subprocess.run(
            argv, input=stdin, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
            text=True, cwd=cwd, env=e)
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            argv, 127, "", f"{argv[0]}: command not found")
    except subprocess.TimeoutExpired as te:
        tout = te.stdout or ""
        if isinstance(tout, bytes):
            tout = tout.decode(errors="replace")
        return subprocess.CompletedProcess(argv, 124, tout, f"timeout: {te}")


def _json_file(p: Path) -> Any:
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _json_maybe(s: str) -> Any:
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return None


def _atomic_json(p: Path, data: Any) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data) + "\n")
    tmp.replace(p)


def cred_host() -> str:
    return GH_HOST or "github.com"


def gh_authed(*args: str) -> subprocess.CompletedProcess:
    """gh for read/API use — ambient host creds under GH_HOST, else the App
    token file via GH_TOKEN (mirrors bin/factory's gh_authed)."""
    if GH_HOST:
        return _run(["gh", *args])
    if not os.access(TOKEN_FILE, os.R_OK):
        return subprocess.CompletedProcess(
            ["gh", *args], 1, "", f"token file {TOKEN_FILE} unreadable")
    return _run(["gh", *args],
                env={"GH_TOKEN": TOKEN_FILE.read_text().strip()})


def factory_token() -> str:
    """Delivery-side credential value: proxy mode resolves gh's credential
    (placeholder when unextractable — the proxy does the real auth); App
    mode reads the live token file."""
    if GH_HOST:
        tok = _run(["gh", "auth", "token", "--hostname", GH_HOST]).stdout.strip()
        return tok or "exe-ambient"
    if os.access(TOKEN_FILE, os.R_OK):
        return TOKEN_FILE.read_text().strip()
    return ""


def submission_env() -> dict[str, str]:
    """Env for replaying a frozen submission — mirrors bin/factory run's
    delivery-authority binding. GH_HOST mode: GH_ENTERPRISE_TOKEN carries the
    resolved gh credential. App mode: scrub static tokens (they would shadow
    the file) and bind ZEROSHOT_GITHUB_TOKEN_FILE, which the delivery adapter
    re-opens per issuance."""
    env = dict(os.environ)
    if GH_HOST:
        env["GH_ENTERPRISE_TOKEN"] = factory_token()
    else:
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        if os.access(TOKEN_FILE, os.R_OK):
            env["ZEROSHOT_GITHUB_TOKEN_FILE"] = str(TOKEN_FILE)
    return env


def zs_major() -> int | None:
    """Executor major version; None when the binary cannot report one —
    callers must treat that as "unknown, stay conservative"."""
    m = re.search(r"(\d+)\.\d+\.\d+",
                  _run(["zeroshot", "--version"]).stdout)
    return int(m.group(1)) if m else None


def delivery_head_branch(run_id: str) -> str:
    """Managed delivery head for zeroshot <=15 local runs:
    `zeroshot/v2-` + first 20 hex chars of sha256(run_id). Derived from the
    run id — the delivery branch, NOT the checkout/feature branch. zeroshot
    >=16 pushes the checked-out branch instead; those receipts carry
    meta.deliveryHead (frozen at submit) and callers must prefer it."""
    return "zeroshot/v2-" + hashlib.sha256(run_id.encode()).hexdigest()[:20]


def record_delivery_head(job: Path, run_id: str = "") -> None:
    """Freeze the exact PR head this attempt's delivery produces into
    meta.deliveryHead, so `done` and the coordinator's PR discovery never
    have to guess which contract applies.
      zeroshot >=16: head is the checked-out branch — known at freeze time.
      zeroshot <=15: head is zeroshot/v2-<sha(run_id)> — only once the run id
      lands, so this is re-invoked after submit/replay binds one."""
    meta_p = job / "meta.json"
    if not meta_p.exists():
        return
    meta = _json_file(meta_p) or {}
    head = ""
    major = zs_major()
    if major is not None and major >= 16:
        head = meta.get("featureBranch") or ""
    elif run_id:
        head = delivery_head_branch(run_id)
    if not head:
        return
    meta["deliveryHead"] = head
    _atomic_json(meta_p, meta)


def receipt_state(job: Path, state: str, note: str = "",
                  run_id: str = "") -> None:
    r = job / "receipt.json"
    data = _json_file(r) or {}
    data["state"] = state
    data["updatedAt"] = utcnow()
    if note:
        data["note"] = note
    if run_id:
        data["runId"] = run_id
    _atomic_json(r, data)


def extract_run_id(out: str) -> str:
    """Parse the run id out of submit/replay output. `zeroshot list` exposes
    no submission-key projection, so there is no list-based lookup to fall
    back on; recovery replays zeroshot.argv0."""
    v = _json_maybe(out)
    if isinstance(v, dict):
        rid = v.get("runId") or v.get("id")
        if isinstance(rid, str) and rid:
            return rid
    m = re.search(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out)
    if m:
        return m.group(0)
    m = re.search(r"run[_-][A-Za-z0-9]+", out)
    return m.group(0) if m else ""


# ------------------------------------------------- run status decoding ----
# zeroshot nests the verdict under .status.* (e.g. .status.phase=finished,
# .status.terminalResult.status=failed); search recursively and tolerate the
# flatter shapes other builds emit — these mirror the jq queries bin/factory
# ran on `zeroshot status` output.

def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _phase_candidates(st: Any) -> list[str]:
    if not isinstance(st, dict):
        return []
    inner = st.get("status") if isinstance(st.get("status"), dict) else {}
    vals = [st.get("phase"), st.get("status"), st.get("state"),
            inner.get("phase"), inner.get("status"), inner.get("state")]
    return [v for v in vals if isinstance(v, str)]


def extract_phase(st: Any) -> str:
    c = _phase_candidates(st)
    return c[0] if c else ""


def terminal_result(st: Any) -> Any:
    for o in _walk(st):
        if isinstance(o, dict):
            tr = o.get("terminalResult", o.get("terminal_result"))
            if tr is not None:
                return tr
    return None


def term_text(tr: Any) -> str:
    """"succeeded" | "failed (reason)" — same text the receipt note carried."""
    if isinstance(tr, dict):
        s = tr.get("status") or "done"
        r = tr.get("reason")
        return f"{s} ({r})" if r else str(s)
    return str(tr)


def run_terminal(st: Any) -> bool:
    """True when the status reads as terminal."""
    if not isinstance(st, (dict, list)):
        return False
    if terminal_result(st) is not None:
        return True
    return bool(_TERM_LIVE_OR_DONE.search(" ".join(_phase_candidates(st))))


def collect_urls(st: Any) -> list[str]:
    return sorted({o["url"] for o in _walk(st)
                   if isinstance(o, dict) and isinstance(o.get("url"), str)})


def get_lineage(st: Any) -> dict[str, Any]:
    wr = st.get("workspaceRecovery") if isinstance(st, dict) else None
    if not isinstance(wr, dict):
        return {"resumedFrom": None, "successorRunId": None}
    return {"resumedFrom": wr.get("resumedFrom"),
            "successorRunId": wr.get("successorRunId")}


# A resume chain longer than this means something is wrong with the local
# run table — `done` treats it as inconclusive rather than walking forever.
LINEAGE_MAX = 32


def _zeroshot_runs() -> dict[str, Any] | None:
    """The local controller's run table (`zeroshot list`), keyed by run id —
    one call carries every run's status and workspaceRecovery, which is all
    a lineage walk needs. None when the call or its payload is unreadable."""
    p = _run(["zeroshot", "list"])
    data = _json_maybe(p.stdout) if p.returncode == 0 else None
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return None
    return {r["runId"]: r for r in runs
            if isinstance(r, dict) and isinstance(r.get("runId"), str)}


def _resume_chain(run_id: str, runs: dict[str, Any]) -> list[str]:
    """Every run id in run_id's resume lineage, in `zeroshot list` order.
    Children always record workspaceRecovery.resumedFrom, so this closure
    reaches every descendant branch even though successorRunId holds only
    the latest successor. Ids named by lineage but absent from the run
    table stay in the result — callers must treat them as unaccounted."""
    members = {run_id}
    grew = True
    while grew and len(members) <= LINEAGE_MAX:
        grew = False
        for rid, rec in runs.items():
            lin = get_lineage(rec)
            refs = {r for r in (lin.get("resumedFrom"),
                                lin.get("successorRunId")) if r}
            if rid in members:
                if refs - members:
                    members |= refs
                    grew = True
            elif lin.get("resumedFrom") in members:
                members.add(rid)
                grew = True
    ordered = [rid for rid in runs if rid in members]
    return ordered + sorted(members - set(ordered))


def lineage_obstruction(out: Out, verb: str, run_id: str,
                        st: dict[str, Any], force: bool = False
                        ) -> tuple[list[str], dict[str, Any] | None]:
    """The resume-lineage liveness gate shared by `done` (before the sweep)
    and `lineage-check` (before a rework round takes the checkout).

    Every run in the bound run's chain shares the one checkout — the
    receipt tracks the bound run only, so a terminal bound run does not
    prove the workspace is free. Returns (chain, runs) for the caller's
    evidence record; exits via out.fail — or warns under --force — while
    any member beyond the bound run is live or unaccountable."""
    lin = get_lineage(st)
    if not (lin.get("resumedFrom") or lin.get("successorRunId")):
        return [], None
    runs = _zeroshot_runs()
    if runs is None:
        msg = (f"{verb}: run {run_id} has resume lineage "
               f"(resumedFrom={lin.get('resumedFrom')}, "
               f"successorRunId={lin.get('successorRunId')}) but "
               "`zeroshot list` is unreadable — the chain cannot be "
               "proven terminal; refusing")
        if force:
            out.warn(msg + " — --force proceeding anyway")
            return [], None
        out.fail(msg + (" (retry, or --force)" if verb == "done"
                        else " (retry)"))
    # The bound run's own links come from its (fresher) status observation
    # — inject it so a run absent from `zeroshot list` still expands the
    # chain.
    chain = _resume_chain(run_id, {**runs, run_id: st})
    live, dangling = [], []
    for rid in chain:
        if rid == run_id:
            continue  # the bound run's terminality is the caller's gate
        rec = runs.get(rid)
        if rec is None:
            dangling.append(rid)
        elif not run_terminal(rec):
            live.append(rid)
    if live or dangling:
        bits = []
        if live:
            bits.append("non-terminal runs: " + ", ".join(live))
        if dangling:
            bits.append("lineage runs missing from `zeroshot list`: "
                        + ", ".join(dangling))
        msg = (f"{verb}: run {run_id} has resume lineage; "
               + "; ".join(bits)
               + " — another run may still own this checkout; refusing")
        if force:
            out.warn(msg + " — --force proceeding anyway")
        else:
            out.fail(msg + (" (settle the chain, or --force)"
                            if verb == "done" else " (settle the chain)"))
    elif len(chain) > 1:
        out.note(f"resume lineage terminal "
                 f"({len(chain)} runs): {', '.join(chain)}")
    return chain, runs


def _ledger_run_id(job: Path) -> str:
    """The newest runId in the job's runs ledger — the delivery identity
    of the last round that actually bound a run. Receipts are per-round:
    a rework round that dies before submitting leaves a receipt with no
    runId, and must not erase the evidence that an earlier round
    delivered."""
    try:
        lines = (job / "runs.jsonl").read_text().splitlines()
    except OSError:
        return ""
    run_id = ""
    for line in lines:
        rec = _json_maybe(line)
        rid = ((rec.get("receipt") or {}).get("runId")
               if isinstance(rec, dict) else None)
        if rid:
            run_id = rid
    return run_id


# ------------------------------------------------------------- reconcile --

class Ctx:
    """Everything one status/observe pass learned — the human render and the
    contract build both consume it."""

    def __init__(self, job: Path) -> None:
        self.job = job
        self.meta: dict[str, Any] | None = None
        self.meta_ok = False
        self.run_status: Any = None
        self.run_status_raw = ""
        self.status_failed = ""
        self.replay_rc: int | None = None
        self.uncertainty: list[dict[str, str]] = []
        self.rc = 0


# ------------------------------------------------------------ job locks ----
# Locking is job-scoped, replacing the machine-wide `active` marker. A lock
# is a DIRECTORY taken with mkdir (atomic on POSIX); a `holder` JSON inside
# records {pid, verb, startedAt, target}. Liveness is the holder pid via
# kill(pid, 0): a killed run verb leaves a stale lock the next acquire
# breaks. Three lock scopes:
#   $job/run.lock         — the run/rework/done verb on this job
#   locks/ws-<sha(path)>  — the verb's mutations on one checkout
#   locks/submit          — connection-sync + submit, machine-wide mutex:
#                           `zeroshot connection` writes shared config, so
#                           concurrent submissions serialize on it briefly
# The lock covers the VERB only — a submitted run's liveness is the job's
# receipt, which is why `ws-check` (not the ws lock) guards a live run's
# checkout against a second job.

def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _lock_holder(lock: Path) -> dict[str, Any]:
    h = _json_file(lock / "holder")
    return h if isinstance(h, dict) else {}


def lock_held(lock: Path) -> bool:
    """A lock counts only while its holder pid is alive."""
    return lock.exists() and _pid_alive(_lock_holder(lock).get("pid"))


def lock_acquire(lock: Path, *, verb: str, pid: int, wait: float,
                 out: Out, label: str, target: str = "") -> None:
    """Take `lock` or fail. A live holder refuses (or is waited out under
    --wait); a dead or holderless lock is stale and gets broken. The
    break-then-mkdir loop re-checks on every pass, so two contenders that
    both see stale still resolve to exactly one winner."""
    deadline = time.monotonic() + max(wait, 0.0)
    while True:
        try:
            lock.mkdir(parents=True)
        except FileExistsError:
            holder = _lock_holder(lock)
            hpid = holder.get("pid")
            if _pid_alive(hpid):
                if time.monotonic() < deadline:
                    time.sleep(0.5)
                    continue
                out.fail(
                    f"{label}: locked by {holder.get('verb', '?')} pid "
                    f"{hpid} since {holder.get('startedAt', '?')}"
                    f"{f' ({target})' if holder.get('target') else ''}"
                    " — a live verb owns it")
            # Stale: holder pid dead, or a crash between mkdir and the
            # holder write left the dir empty.
            if lock.is_dir():
                shutil.rmtree(lock, ignore_errors=True)
            else:
                lock.unlink(missing_ok=True)
            continue
        except OSError as e:
            out.fail(f"{label}: cannot take lock {lock}: {e}")
        _atomic_json(lock / "holder", {
            "pid": pid, "verb": verb, "startedAt": utcnow(),
            "target": target})
        return


def lock_release(lock: Path, pid: int | None) -> bool:
    """Drop the lock. pid=None is the administrative form (reconcile/done
    sweeping residue): it removes only a lock whose holder is dead or
    absent, never a live verb's. With a pid, removes only that pid's own
    lock — or the holderless residue a killed writer left behind."""
    holder = _lock_holder(lock)
    if pid is not None and "pid" in holder and holder["pid"] != pid:
        return False
    if pid is None and _pid_alive(holder.get("pid")):
        return False
    if lock.is_dir():
        shutil.rmtree(lock, ignore_errors=True)
    else:
        lock.unlink(missing_ok=True)
    return not lock.exists()


def _iter_jobs() -> list[Path]:
    if not JOBS_ROOT.is_dir():
        return []
    return [j for j in sorted(JOBS_ROOT.iterdir()) if j.is_dir()]


def _job_live_basis(job: Path) -> str:
    """Why a job counts as live: its held lock, else its live receipt."""
    if lock_held(job / JOB_LOCK_NAME):
        st = (_json_file(job / "receipt.json") or {}).get("state") or "?"
        return f"verb-locked ({st})"
    st = (_json_file(job / "receipt.json") or {}).get("state") or ""
    return st if st in LIVE_RECEIPT_STATES else ""


def live_jobs() -> list[tuple[Path, str]]:
    """Jobs that can hold a live run — the index the machine-wide marker
    used to be, now computed by scanning receipts + lock holders."""
    return [(j, basis) for j in _iter_jobs()
            if (basis := _job_live_basis(j))]


def ws_conflicts(workspace: Path, exclude: Path | None) -> list[Path]:
    """Live jobs whose meta.workspace resolves to this checkout. A second
    job must never submit over a live run's working tree."""
    try:
        ws = str(workspace.resolve())
    except OSError:
        ws = str(workspace)
    out: list[Path] = []
    for j in _iter_jobs():
        if exclude is not None and j.resolve() == exclude.resolve():
            continue
        if not _job_live_basis(j):
            continue
        meta = _json_file(j / "meta.json") or {}
        jws = meta.get("workspace")
        if jws and str(Path(str(jws)).resolve()) == ws:
            out.append(j)
    return out


def _cmd_lock(lock: Path, args: list[str], out: Out, label: str,
              target: str = "") -> int:
    op = args[0] if args else ""
    verb, pid, wait = "run", os.getpid(), 0.0
    for a in args[1:]:
        if a.startswith("--verb="):
            verb = a.split("=", 1)[1]
        elif a.startswith("--pid="):
            try:
                pid = int(a.split("=", 1)[1])
            except ValueError:
                out.fail(f"{label}: --pid needs an integer")
        elif a.startswith("--wait="):
            try:
                wait = float(a.split("=", 1)[1])
            except ValueError:
                out.fail(f"{label}: --wait needs seconds")
        else:
            out.fail(f"{label}: unknown flag {a}")
    if op == "acquire":
        lock_acquire(lock, verb=verb, pid=pid, wait=wait,
                     out=out, label=label, target=target)
        return 0
    if op == "release":
        return 0 if lock_release(lock, pid) else 1
    if op == "held":
        holder = _lock_holder(lock)
        if _pid_alive(holder.get("pid")):
            print(f"held by {holder.get('verb', '?')} pid "
                  f"{holder['pid']} since {holder.get('startedAt', '?')}")
            return 0
        print("free")
        return 1
    out.fail(f"{label}: want acquire|release|held, got {op!r}")


def cmd_job_lock(args: list[str], out: Out) -> int:
    if not args:
        out.fail("job-lock: JOB_DIR acquire|release|held "
                 "[--verb=V] [--pid=N] [--wait=S]")
    job = Path(args[0])
    return _cmd_lock(job / JOB_LOCK_NAME, args[1:], out,
                     f"job {job.name}", target=str(job))


def cmd_ws_lock(args: list[str], out: Out) -> int:
    if not args:
        out.fail("ws-lock: WORKSPACE acquire|release|held "
                 "[--verb=V] [--pid=N] [--wait=S]")
    ws = str(Path(args[0]).resolve())
    digest = hashlib.sha256(ws.encode()).hexdigest()[:16]
    return _cmd_lock(LOCKS_DIR / f"ws-{digest}", args[1:], out,
                     f"workspace {ws}", target=ws)


def cmd_submit_lock(args: list[str], out: Out) -> int:
    return _cmd_lock(LOCKS_DIR / "submit", args, out, "submit mutex")


def cmd_ws_check(args: list[str], out: Out) -> int:
    ws_arg, exclude = None, None
    for a in args:
        if a.startswith("--self="):
            exclude = Path(a.split("=", 1)[1])
        elif a.startswith("-"):
            out.fail(f"ws-check: unknown flag {a}")
        elif ws_arg is None:
            ws_arg = a
        else:
            out.fail(f"ws-check: extra argument {a}")
    if ws_arg is None:
        out.fail("ws-check: WORKSPACE [--self=JOB_DIR]")
    conflicts = ws_conflicts(Path(ws_arg), exclude)
    if conflicts:
        out.fail("workspace is shared with live job(s): "
                 + ", ".join(f"{j} ({_job_live_basis(j)})"
                             for j in conflicts)
                 + " — never two runs over one checkout")
    return 0


def cmd_live_jobs(args: list[str], out: Out) -> int:
    """Advisory enumeration for `factory doctor` — live jobs plus stale
    residue (dead-holder locks, the pre-lock-era machine marker)."""
    live = live_jobs()
    if live:
        for j, basis in live:
            out.note(f"live job: {j} ({basis})")
    else:
        out.note("no live jobs")
    for j in _iter_jobs():
        lock = j / JOB_LOCK_NAME
        if lock.exists() and not lock_held(lock):
            out.warn(f"stale run lock on {j.name} — "
                     "broken automatically on next acquire")
    if LOCKS_DIR.is_dir():
        for lock in sorted(LOCKS_DIR.iterdir()):
            if lock.exists() and not lock_held(lock):
                out.warn(f"stale lock {lock.name} under {LOCKS_DIR} — "
                         "broken automatically on next acquire")
    if LEGACY_MARKER.exists():
        out.warn(f"legacy machine-wide marker at {LEGACY_MARKER} — "
                 "superseded by per-job locks; safe to remove")
    return 0


def reconcile(job: Path, out: Out, verb: str = "status") -> Ctx:
    """The status-verb pipeline: bind a run id (replaying the frozen
    submission when the submit outcome is unknown), observe run status, and
    land a positive terminal observation on the receipt. ctx.rc carries the
    human `status` exit code (2 = inconclusive); `observe` ignores it and
    reports the same truth in-band."""
    ctx = Ctx(job)
    receipt = _json_file(job / "receipt.json")
    if not isinstance(receipt, dict):
        out.fail(f"{verb}: {job} is not a factory job directory")
    state = receipt.get("state")
    run_id = receipt.get("runId") or ""
    key = receipt.get("submissionKey")
    out.pass_(f"job {job}")
    out.note(f"state: {state}   submission key: {key}")
    meta = _json_file(job / "meta.json")
    ctx.meta = meta if isinstance(meta, dict) else None
    ctx.meta_ok = ctx.meta is not None
    issue_url = ((ctx.meta or {}).get("issue") or {}).get("url") or "?"
    base_sha = str((ctx.meta or {}).get("baseSha") or "?")[:10]
    branch = (ctx.meta or {}).get("featureBranch") or "?"
    out.note(f"issue: {issue_url}")
    out.note(f"base:  {base_sha}  branch: {branch}")

    if not run_id:
        if state in ("submitting", "validated"):
            # Supported recovery for a lost/uncertain submit reply: replay
            # the EXACT frozen invocation. Zeroshot dedups by submission key
            # — an existing submission returns its run id, none starts the
            # run we thought was lost, and a *different* submission under the
            # key fails closed. `zeroshot list` exposes no submission-key
            # projection, so replaying zeroshot.argv0 is the only truthful
            # reconcile.
            argv0 = job / "zeroshot.argv0"
            if not argv0.exists():
                out.warn(f"no frozen submission at {argv0} — cannot "
                         "reconcile; inspect before retrying")
                ctx.rc = 2
                ctx.uncertainty.append({
                    "kind": "submit-outcome-unknown",
                    "message": "no frozen submission (zeroshot.argv0) to replay"})
                return ctx
            out.note(f"receipt '{state}' with no run id — replaying frozen "
                     "submission (idempotent by key)...")
            zs_args = [a.decode() for a in argv0.read_bytes().split(b"\0") if a]
            p = _run(["zeroshot", *zs_args, "--detach"],
                     full_env=submission_env(), merged=True)
            (job / "replay.out").write_text(p.stdout)
            ctx.replay_rc = p.returncode
            # Authority comes only from a CLEAN replay: a nonzero exit may
            # carry a conflicting run id in its error text (e.g. "submission
            # key already identifies a different admitted run (<id>)") —
            # binding that would point stop/status at someone else's run.
            rid = extract_run_id(p.stdout) if p.returncode == 0 else ""
            if rid:
                record_delivery_head(job, rid)
                receipt_state(job, "active",
                              "run reconciled by replaying frozen submission",
                              rid)
                out.pass_(f"reconciled run id: {rid}")
                state, run_id = "active", rid
            else:
                receipt_state(
                    job, "submitting",
                    f"submit replay left no run id (rc={p.returncode}); "
                    "inspect replay.out")
                out.warn(f"submit replay yielded no run id "
                         f"(rc={p.returncode}) — see {job}/replay.out; "
                         "job stays 'submitting'")
                ctx.rc = 2
                ctx.uncertainty.append({
                    "kind": "submit-outcome-unknown",
                    "message": f"submit replay left no run id (rc={p.returncode})"})
                return ctx
        elif state in ("prepared", "failed"):
            # Provably pre-submit (validate or earlier): nothing was admitted
            # under this key. `factory status` is the explicit reconcile —
            # abort.
            lock_release(job / JOB_LOCK_NAME, pid=None)
            receipt_state(
                job, "aborted",
                "no submission was made; cleared by operator inspection")
            out.pass_("job aborted safely")
            return ctx
        else:
            out.warn(f"no run id on a '{state}' receipt — inspect before retrying")
            ctx.rc = 2
            ctx.uncertainty.append({
                "kind": "receipt-inconsistent",
                "message": f"'{state}' receipt has no run id"})
            return ctx

    # Delivery authority is a submit-time binding: proxy mode resolved gh's
    # credential into the run env; App mode bound ZEROSHOT_GITHUB_TOKEN_FILE,
    # which the delivery adapter re-opens per issuance — control's re-mint
    # pushes land without any action here. `zeroshot connection set` after
    # submission does NOT reach a running controller, so there is no refresh
    # step at this boundary.
    p = _run(["zeroshot", "status", run_id], merged=True)
    if p.returncode != 0:
        out.warn(f"zeroshot status failed for {run_id} — observation "
                 "inconclusive; receipt untouched (retry later)")
        ctx.rc = 2
        ctx.status_failed = p.stdout.strip()[:400]
        ctx.uncertainty.append({
            "kind": "observation-failed",
            "message": f"zeroshot status exited {p.returncode}: "
                       f"{p.stdout.strip()[:200]}"})
        return ctx
    ctx.run_status_raw = p.stdout
    ctx.run_status = _json_maybe(p.stdout)
    if ctx.run_status is None:
        # A zero-exit status whose payload cannot be read (warning noise in
        # the merged stream, or an unknown shape) is an inconclusive
        # observation — the run may be terminal — never a confident "live".
        for line in p.stdout.splitlines()[:40]:
            out.note(line)
        out.warn(f"zeroshot status for {run_id} was not parseable — "
                 "observation inconclusive; receipt untouched (retry later)")
        ctx.rc = 2
        ctx.status_failed = p.stdout.strip()[:400]
        ctx.uncertainty.append({
            "kind": "observation-failed",
            "message": "zeroshot status output was not parseable: "
                       f"{p.stdout.strip()[:200]}"})
        return ctx
    for line in json.dumps(ctx.run_status, indent=2).splitlines()[:60]:
        out.note(line)

    phase = extract_phase(ctx.run_status)
    tr = terminal_result(ctx.run_status)
    term = term_text(tr) if tr is not None else ""
    urls = collect_urls(ctx.run_status)
    if urls:
        out.note("delivery links:")
        for u in urls:
            out.note(u)

    if run_terminal(ctx.run_status):
        # A positively observed terminal result belongs on the receipt
        # regardless of lock state — the lock only gates clearing ITSELF
        # (pid=None sweeps residue a killed verb left, never a live one).
        had_lock = (job / JOB_LOCK_NAME).exists()
        receipt_state(job, "terminal", f"terminal: {term or phase}", run_id)
        if had_lock and lock_release(job / JOB_LOCK_NAME, pid=None):
            out.pass_(f"terminal state confirmed ({term or phase}); "
                      "stale run lock cleared")
        else:
            out.pass_(f"terminal state confirmed ({term or phase})")
        out.note("keep the checkout, job receipt and logs until the PR is "
                 "reviewed and merged")
        out.note("then sweep it with: devenv --profile factory shell "
                 f"factory done {job}")
    else:
        out.note(f"run is live ({phase or 'unknown'}); disconnecting the "
                 "observer does not stop it")
    return ctx


# ------------------------------------------------------------ contract ----

def build_observation(job: Path, ctx: Ctx) -> dict[str, Any]:
    """Assemble factory.job/v1 from the post-reconcile receipt, meta, and
    this pass's run-status observation."""
    receipt = _json_file(job / "receipt.json")
    receipt = receipt if isinstance(receipt, dict) else {}
    meta = ctx.meta if ctx.meta_ok else {}
    run_id = receipt.get("runId") or None
    state = receipt.get("state")
    note = receipt.get("note") or ""

    uncertainty = list(ctx.uncertainty)
    if not ctx.meta_ok:
        uncertainty.append({
            "kind": "meta-unreadable",
            "message": "meta.json is missing or unreadable; frozen fields "
                       "(workspace, deadline, delivery head) cannot be served"})
    delivery_head = meta.get("deliveryHead") or ""
    if not delivery_head:
        major = zs_major()
        if major is not None and major >= 16:
            delivery_head = meta.get("featureBranch") or ""
        elif run_id:
            delivery_head = delivery_head_branch(run_id)
    delivery_head = delivery_head or None

    # A rework round re-freezes the clock: the deadline measures from the
    # round's input freeze (meta.rework.frozenAt), not the original submit.
    created = parse_iso((meta.get("rework") or {}).get("frozenAt")
                        or meta.get("createdAt"))
    minutes = meta.get("stopDeadlineMinutesFromSubmit")
    deadline = None
    try:
        if created is not None and minutes is not None:
            deadline = (created + timedelta(minutes=float(minutes))).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        deadline = None

    run = None
    if ctx.run_status is not None:
        tr = terminal_result(ctx.run_status)
        run = {
            "phase": extract_phase(ctx.run_status) or None,
            "terminal": ({
                "status": (tr.get("status") or "done")
                          if isinstance(tr, dict) else str(tr),
                "reason": tr.get("reason") if isinstance(tr, dict) else None,
            } if tr is not None else None),
            "urls": collect_urls(ctx.run_status),
            "lineage": get_lineage(ctx.run_status),
        }
        lin = run["lineage"]
        if lin.get("resumedFrom") or lin.get("successorRunId"):
            uncertainty.append({
                "kind": "resume-lineage",
                "message": f"resumedFrom={lin.get('resumedFrom')} "
                           f"successorRunId={lin.get('successorRunId')}"})

    terminal = None
    if run and run["terminal"]:
        word = run["terminal"]["status"]
        tnote = note or f"terminal: {term_text(terminal_result(ctx.run_status))}"
        terminal = {"status": word, "note": tnote,
                    "ok": not _TERM_BAD.search(f"{word} {tnote}")}
    elif state == "terminal":
        word = note.removeprefix("terminal: ").strip() or None
        terminal = {"status": word, "note": note,
                    "ok": not _TERM_BAD.search(note)}
    if state == "submitting" and not any(
            u["kind"] == "submit-outcome-unknown" for u in uncertainty):
        uncertainty.append({
            "kind": "submit-outcome-unknown",
            "message": "receipt is 'submitting'; the submission outcome is "
                       "unconfirmed"})

    pr = None
    done_pr = _json_file(job / "done" / "pr.json")
    if isinstance(done_pr, dict) and done_pr.get("number"):
        pr = {"url": done_pr.get("url"), "number": done_pr.get("number"),
              "state": done_pr.get("state"),
              "headRefName": done_pr.get("headRefName"),
              "verified": True, "source": "done"}
    elif run:
        pr_url = next((u for u in run["urls"] if _PR_URL_RE.search(u)), None)
        if pr_url:
            pr = {"url": pr_url,
                  "number": int(_PR_URL_RE.search(pr_url).group(1)),
                  "state": None, "headRefName": None,
                  "verified": False, "source": "status"}

    error = None
    if state == "failed":
        error = {"kind": "job-failed", "message": note}

    return {
        "contract": CONTRACT,
        "jobId": job.name,
        "submissionKey": receipt.get("submissionKey"),
        "jobDir": str(job),
        "workspace": meta.get("workspace"),
        "repository": meta.get("repository"),
        "issue": meta.get("issue"),
        "attempt": meta.get("attempt"),
        "featureBranch": meta.get("featureBranch"),
        "baseBranch": meta.get("baseBranch"),
        "baseSha": meta.get("baseSha"),
        "createdAt": meta.get("createdAt"),
        "rework": meta.get("rework") or None,
        "stopDeadlineMinutesFromSubmit": minutes,
        "deadline": deadline,
        "deliveryHead": delivery_head,
        "phase": state,
        "runId": run_id,
        "note": note or None,
        "terminal": terminal,
        "run": run,
        "pr": pr,
        "error": error,
        "uncertainty": uncertainty,
        "observedAt": utcnow(),
    }


# ----------------------------------------------------------------- verbs --

def _list_known_jobs(print_fn=print) -> None:
    for j in _iter_jobs():
        st = (_json_file(j / "receipt.json") or {}).get("state", "?")
        suffix = " [locked]" if lock_held(j / JOB_LOCK_NAME) else ""
        print_fn(f"  {j}  {st}{suffix}")


def _resolve_job(arg: str | None, out: Out, verb: str,
                 list_jobs: bool) -> Path | None:
    if not arg:
        live = live_jobs()
        if len(live) == 1:
            arg = str(live[0][0])
            out.note(f"defaulting to the one live job: {arg}")
        elif list_jobs:
            print(f"no single live job ({len(live)} live); known jobs:")
            _list_known_jobs()
            return None
        else:
            out.fail(f"{verb}: no JOB_DIR and {len(live)} live jobs — "
                     "name the job dir")
    return Path(os.path.expanduser(arg.rstrip("/")))


def cmd_status(args: list[str], out: Out) -> int:
    json_mode = "--json" in args
    if json_mode:
        out.machine = True   # alias of `observe`: contract owns stdout
    arg = None
    for a in args:
        if a == "--json":
            continue
        elif a.startswith("-"):
            out.fail(f"status: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"status: extra argument {a}")
    job = _resolve_job(arg, out, "status", list_jobs=True)
    if job is None:
        return 0
    ctx = reconcile(job, out)
    if json_mode:
        print(json.dumps(build_observation(job, ctx), indent=2))
        return 0
    return ctx.rc


def cmd_observe(args: list[str], out: Out) -> int:
    arg = None
    for a in args:
        if a.startswith("-"):
            out.fail(f"observe: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"observe: extra argument {a}")
    job = _resolve_job(arg, out, "observe", list_jobs=False)
    if job is None:
        return 1
    ctx = reconcile(job, out)
    print(json.dumps(build_observation(job, ctx), indent=2))
    return 0


def cmd_stop(args: list[str], out: Out) -> int:
    expect: str | None = None
    arg = None
    for a in args:
        if a.startswith("--expect-run="):
            expect = a.split("=", 1)[1]
            # An empty expectation would match an unbound receipt's
            # empty runId and fall through to reconcile() — which can
            # replay a frozen submission. There is no confirmed run to
            # guard, so refuse outright.
            if not expect:
                out.fail("stop: --expect-run requires a non-empty "
                         "run id")
        elif a.startswith("-"):
            out.fail(f"stop: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"stop: extra argument {a}")
    job = _resolve_job(arg, out, "stop", list_jobs=False)
    if job is None:
        return 1
    if not (job / "receipt.json").exists():
        out.fail(f"stop: {job} is not a factory job directory")

    receipt = _json_file(job / "receipt.json") or {}
    run_id = receipt.get("runId") or ""
    # --expect-run=N: the caller previewed run N; if the receipt was
    # re-bound since, refuse rather than stop a run nobody confirmed.
    if expect is not None and run_id != expect:
        out.fail(f"stop: receipt binds run {run_id or 'none'}, expected "
                 f"{expect or 'none'} — refusing")
    if not run_id:
        out.note("no run id recorded; nothing to force-stop — reconciling instead")
        return reconcile(job, out).rc

    out.note(f"force-stopping run {run_id} ...")
    p = _run(["zeroshot", "force-stop", run_id], merged=True)
    if p.returncode == 0:
        parsed = _json_maybe(p.stdout)
        if parsed is not None:
            for line in json.dumps(parsed, indent=2).splitlines()[:20]:
                out.note(line)
        else:
            for line in p.stdout.splitlines()[:20]:
                out.note(line)
    else:
        out.warn(f"force-stop returned an error (run may already be "
                 f"terminal): {p.stdout.strip()}")
    # force-stop is asynchronous — poll until the controller reports terminal.
    tries = int(os.environ.get("FACTORY_STOP_POLL_TRIES", "7"))
    nap = float(os.environ.get("FACTORY_STOP_POLL_SECONDS", "3"))
    for _ in range(tries):
        time.sleep(nap)
        if run_terminal(_json_maybe(
                _run(["zeroshot", "status", run_id]).stdout)):
            break
    if expect is not None:
        # Guarded callers (the dashboard) bound run_id on the same receipt
        # snapshot checked at entry — but the coordinator may re-bind that
        # receipt while we work. Don't reconcile (a receipt write against a
        # binding we no longer own) and don't take the verdict from the
        # receipt: judge by the run's own status and leave reconciliation
        # to the coordinator's status passes.
        if run_terminal(_json_maybe(
                _run(["zeroshot", "status", run_id]).stdout)):
            out.note(f"run {run_id} confirmed terminal — receipt "
                     "reconciliation is left to the coordinator")
            return 0
        out.warn(f"stop unconfirmed: run {run_id} is not known-terminal — "
                 "ownership stays with the caller; the coordinator's "
                 "status pass reconciles")
        return 2
    # A stop request is not a stop confirmation: refresh the receipt, then
    # only exit 0 when the run is positively terminal. Callers that treat a 0
    # as "stopped" would otherwise release ownership of a still-spending run.
    reconcile(job, out)
    rstate = (_json_file(job / "receipt.json") or {}).get("state")
    if rstate == "terminal" or run_terminal(_json_maybe(
            _run(["zeroshot", "status", run_id]).stdout)):
        return 0
    out.warn(f"stop unconfirmed: run {run_id} is not known-terminal — "
             "ownership stays with the caller; reconcile via "
             f"'factory status {job}'")
    return 2


def cmd_lineage_check(args: list[str], out: Out) -> int:
    """`lineage-check JOB_DIR` — nonzero while the bound run's resume chain
    has a live or unaccountable member. `run --rework` gates on it: a
    terminal receipt proves only that the bound run finished, not that a
    resumed successor released the shared checkout."""
    arg = args[0] if args else None
    job = _resolve_job(arg, out, "lineage-check", list_jobs=False)
    if job is None:
        return 1
    if not (job / "receipt.json").exists():
        out.fail(f"lineage-check: {job} is not a factory job directory")
    receipt = _json_file(job / "receipt.json") or {}
    run_id = receipt.get("runId") or ""
    if not run_id:
        return 0   # never submitted — no run can hold the checkout
    st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
    if st is not None:
        lineage_obstruction(out, "lineage-check", run_id, st)
    return 0


def cmd_done(args: list[str], out: Out) -> int:
    force = 0
    archive = 1
    keep_checkout = dry_run = False
    expect: str | None = None
    arg = None
    for a in args:
        if a == "--force":
            force = 1
        elif a == "--no-archive":
            archive = 0
        elif a == "--keep-checkout":
            keep_checkout = True
        elif a == "--dry-run":
            dry_run = True
        elif a.startswith("--expect-run="):
            expect = a.split("=", 1)[1]
            if not expect:
                out.fail("done: --expect-run requires a non-empty "
                         "run id")
        elif a in ("-h", "--help"):
            print("factory done JOB_DIR [--force] [--no-archive] "
                  "[--keep-checkout] [--dry-run] [--expect-run=RUN]",
                  file=sys.stderr)
            return 0
        elif a.startswith("-"):
            out.fail(f"done: unknown flag {a}")
        elif arg is None:
            arg = a
        else:
            out.fail(f"done: unexpected argument {a}")
    if not arg:
        live = live_jobs()
        if len(live) == 1:
            arg = str(live[0][0])
            out.note(f"defaulting to the one live job: {arg}")
        else:
            print(f"done: pass a job dir ({len(live)} live); known jobs:",
                  file=sys.stderr)
            _list_known_jobs(lambda m: print(m, file=sys.stderr))
            return 1
    job = Path(os.path.expanduser(arg.rstrip("/")))
    if not (job / "receipt.json").exists():
        out.fail(f"done: {job} is not a factory job directory")
    if not str(job).startswith(str(JOBS_ROOT) + os.sep):
        out.fail(f"done: refusing to sweep outside {JOBS_ROOT}")

    # Hold the job lock through evaluate-then-sweep: a live run/rework
    # verb refuses the sweep outright, and no new round can bind the
    # receipt while `done` checks and deletes.
    lock = job / JOB_LOCK_NAME
    lock_acquire(lock, verb="done", pid=os.getpid(), wait=0,
                 out=out, label=f"done {job.name}", target=str(job))
    try:
        return _do_done(job, expect=expect, force=bool(force),
                        archive=bool(archive), keep_checkout=keep_checkout,
                        dry_run=dry_run, out=out)
    finally:
        lock_release(lock, os.getpid())


def _do_done(job: Path, *, expect: str | None, force: bool, archive: bool,
             keep_checkout: bool, dry_run: bool, out: Out) -> int:
    receipt = _json_file(job / "receipt.json")
    receipt = receipt if isinstance(receipt, dict) else {}
    meta = _json_file(job / "meta.json")
    meta = meta if isinstance(meta, dict) else {}
    state = receipt.get("state", "?")
    run_id = receipt.get("runId") or ""
    # --expect-run=N: same snapshot guard as stop — refuse a swept job
    # whose binding moved since the caller's preview.
    if expect is not None and run_id != expect:
        out.fail(f"done: receipt binds run {run_id or 'none'}, expected "
                 f"{expect or 'none'} — refusing")
    repo = meta.get("repository") or ""
    issue_num = (meta.get("issue") or {}).get("number")
    workspace = meta.get("workspace") or ""
    out.note(f"job {job} (state={state})")

    # Gate 1: the run must be terminal. Receipts marked failed/aborted never
    # submitted a live run; anything else needs a confirmed terminal status.
    terminal = state in ("terminal", "failed", "aborted")
    st = None
    if not terminal and run_id:
        st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
        terminal = run_terminal(st)
    if not terminal:
        if not force:
            out.fail(f"done: run not confirmed terminal (state={state}); "
                     f"reconcile with 'factory status {job}' first")
        out.warn(f"forcing sweep of non-terminal job (state={state})")

    # Gate 2: a delivered PR must be merged or closed — verified, never
    # assumed. Fail-closed: expired credentials, API errors, or an unreadable
    # PR state all abort the sweep. Only a job that never reached zeroshot
    # (no run id) is provably PR-free; 'submitting' stays ambiguous and is
    # checked anyway.
    pr_url = pr_num = pr_state = pr_head = ""
    pr_json: dict[str, Any] | None = None
    runs: dict[str, Any] | None = None
    chain: list[str] = []
    if not run_id and state != "submitting":
        # The receipt records the CURRENT round only — a rework round that
        # failed before binding a run leaves no runId even though the round
        # it superseded did deliver. Recover that delivery identity from
        # the runs ledger so the open-PR guard cannot be bypassed.
        run_id = _ledger_run_id(job)
        if run_id:
            st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
            if st is not None and not run_terminal(st):
                msg = (f"done: prior round's run {run_id} (recovered from "
                       "the runs ledger) is not terminal — it may still own "
                       "the checkout; refusing to sweep")
                if force:
                    out.warn(msg + " — --force proceeding anyway")
                else:
                    out.fail(msg + " (settle it, or --force)")
            out.note(f"current round bound no run — recovered prior "
                     f"delivered run {run_id} from the runs ledger")
    if not run_id and state != "submitting":
        out.note("job never submitted (no run id) — no delivered PR possible")
    else:
        if st is None and run_id:
            st = _json_maybe(_run(["zeroshot", "status", run_id]).stdout)
        if st is not None:
            # Resume lineage: every run in the chain shares this checkout,
            # so the sweep must account for all of them — the receipt only
            # tracks the bound one. `zeroshot list` gives the whole local
            # run table in one call; the closure over resumedFrom /
            # successorRunId reaches every descendant branch. Runs that
            # cannot be accounted for keep the sweep fail-closed.
            chain, runs = lineage_obstruction(
                out, "done", run_id, st, force=bool(force))
            pr_url = next(
                (u for u in collect_urls(st) if _PR_URL_RE.search(u)), "")
            if pr_url:
                pr_num = _PR_URL_RE.search(pr_url).group(1)
            if not repo and pr_url:
                m = re.search(r"https?://[^/]+/([^/]+/[^/]+)/pull/\d+$", pr_url)
                if m:
                    repo = m.group(1)
        if not repo:
            out.fail("done: no repository recorded and no delivery link "
                     "found — cannot verify PR state; refusing to sweep")
        # Auth first: an expired App token must not masquerade as "no PR".
        if gh_authed("api", f"repos/{repo}").returncode != 0:
            out.fail(f"done: cannot reach {repo} via {cred_host()} (expired "
                     "App token or broken gh auth) — refresh credentials "
                     "(contrib/mint-app-token.sh) and retry; refusing to "
                     "sweep blind")
        # Ownership is the executor's delivery head recorded at submit:
        # meta.deliveryHead. zeroshot >=16 local delivery pushes the
        # checked-out branch itself; <=15 pushes the managed
        # zeroshot/v2-<sha(run_id)> head. Receipts predating the field fall
        # back per the executor that owns this workspace — a linked PR is
        # unverifiable only when no head can be named at all, and blocks the
        # sweep.
        delivery_head = meta.get("deliveryHead") or ""
        if not delivery_head:
            major = zs_major()
            if major is not None and major >= 16:
                delivery_head = meta.get("featureBranch") or ""
            elif run_id:
                delivery_head = delivery_head_branch(run_id)
        if state == "submitting" and not run_id:
            out.fail(f"done: receipt is 'submitting' with no run id — a run "
                     "may exist under an unknown id; reconcile with "
                     f"'factory status {job.name}' first")
        if not pr_num and issue_num is not None:
            p = gh_authed("issue", "view", str(issue_num), "--repo", repo,
                          "--json", "closedByPullRequestsReferences")
            if p.returncode != 0:
                out.fail(f"done: could not query issue #{issue_num} for "
                         "linked PRs — refusing to sweep blind")
            refs = (_json_maybe(p.stdout) or {}).get(
                "closedByPullRequestsReferences") or []
            candidates = [r["number"] for r in refs
                          if isinstance(r, dict) and r.get("number")]
            if candidates and not delivery_head:
                out.fail(f"done: issue #{issue_num} has linked PRs but no "
                         "run id is recorded — cannot verify delivery "
                         "ownership; refusing to sweep")
            # Issue linkage is discovery, not ownership: a previous attempt
            # may have closed the same issue. Only a PR whose head is THIS
            # run's delivery branch counts — anything else must not
            # authorize a sweep. A failed head read is a failed observation,
            # not a non-match.
            for cand in candidates:
                h = gh_authed("pr", "view", str(cand), "--repo", repo,
                              "--json", "headRefName")
                if h.returncode != 0:
                    out.fail(f"done: could not read head of linked PR "
                             f"#{cand} — refusing to sweep blind")
                cand_head = ((_json_maybe(h.stdout) or {})
                             .get("headRefName") or "")
                if delivery_head and cand_head == delivery_head:
                    pr_num = str(cand)
                    break
            if not pr_num:
                out.note("issue-linked PRs (if any) belong to other "
                         "deliveries — none is this run's")
        if pr_num:
            p = gh_authed("pr", "view", str(pr_num), "--repo", repo,
                          "--json",
                          "number,state,headRefName,mergedAt,closedAt,url")
            if p.returncode != 0:
                out.fail(f"done: could not read state of PR #{pr_num} — "
                         "refusing to sweep blind")
            pr_json = _json_maybe(p.stdout) or {}
            pr_state = pr_json.get("state") or ""
            pr_head = pr_json.get("headRefName") or ""
            if not pr_state:
                out.fail(f"done: PR #{pr_num} returned no state — refusing "
                         "to sweep blind")
            if delivery_head and pr_head != delivery_head:
                out.fail(f"done: PR #{pr_num} head '{pr_head}' is not this "
                         f"run's delivery head '{delivery_head}' — refusing "
                         "to sweep on another delivery's PR")
        if pr_state in ("MERGED", "CLOSED"):
            out.note(f"PR #{pr_num} is {pr_state}")
        elif pr_state == "OPEN":
            out.fail(f"done: PR #{pr_num} is still open — review/merge or "
                     "close it first; open PRs are never swept")
        elif not pr_state:
            out.note("no delivered PR found for this run — sweeping local state")
        else:
            out.fail(f"done: PR #{pr_num} has unrecognized state "
                     f"'{pr_state}' — refusing to sweep")

    # Archive receipt + evidence unless asked not to: the checkout and
    # receipt disappear after this, so the tarball is the last durable copy
    # besides the zeroshot run ledger itself.
    if archive:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive_file = STATE_DIR / "archive" / f"{job.name}-{stamp}.tgz"
        if dry_run:
            out.note(f"dry-run: would archive job dir + zeroshot logs -> "
                     f"{archive_file}")
        else:
            (STATE_DIR / "archive").mkdir(parents=True, exist_ok=True)
            (job / "done").mkdir(exist_ok=True)
            (job / "done" / "pr.json").write_text(
                json.dumps(pr_json or {}) + "\n")
            if len(chain) > 1:
                # Durable record of why the sweep was allowed: the whole
                # resume chain, each run's observed terminal status, and
                # its lineage links as `zeroshot list` reported them.
                rr = runs or {}
                (job / "done" / "lineage.json").write_text(json.dumps({
                    "runId": run_id,
                    "sweptAt": utcnow(),
                    "chain": [{
                        "runId": rid,
                        "phase": extract_phase(rr.get(rid)) or None,
                        "terminal": run_terminal(rr.get(rid)),
                        **get_lineage(rr.get(rid) or {}),
                    } for rid in chain],
                }, indent=2) + "\n")
            # Logs for EVERY round the job ran — runs.jsonl holds the
            # superseded receipts verbatim; the live receipt covers the
            # last; the resume chain covers rebids the ledger never saw.
            log_ids: list[str] = []
            ledger = job / "runs.jsonl"
            if ledger.exists():
                for line in ledger.read_text().splitlines():
                    try:
                        rid = (json.loads(line).get("receipt") or {}).get("runId")
                    except json.JSONDecodeError:
                        rid = None
                    if rid and rid not in log_ids:
                        log_ids.append(rid)
            if run_id and run_id not in log_ids:
                log_ids.append(run_id)
            for rid in chain:
                if rid not in log_ids:
                    log_ids.append(rid)
            if log_ids:
                (job / "done" / "zeroshot-logs.txt").write_text(
                    "\n\n".join(
                        f"===== run {rid} =====\n"
                        + _run(["zeroshot", "logs", rid]).stdout
                        for rid in log_ids))
            try:
                with tarfile.open(archive_file, "w:gz") as tf:
                    tf.add(job, arcname=job.name)
            except OSError as e:
                out.fail(f"done: archive failed ({e}) — refusing to delete "
                         "evidence it was meant to preserve "
                         "(--no-archive to skip)")
            out.pass_(f"archived {archive_file}")

    # Delete the delivered remote branch once its PR is terminal.
    # refs/pull/N/head keeps the commits fetchable regardless.
    if pr_head and pr_state in ("MERGED", "CLOSED"):
        ref = f"repos/{repo}/git/refs/heads/{pr_head}"
        if gh_authed("api", ref).returncode == 0:
            if dry_run:
                out.note(f"dry-run: would delete remote branch {pr_head} "
                         f"(PR #{pr_num} {pr_state})")
            else:
                if gh_authed("api", ref, "-X", "DELETE").returncode == 0:
                    out.pass_(f"deleted remote branch {pr_head}")
                else:
                    out.warn(f"could not delete remote branch {pr_head}; "
                             "delete it from the PR page")

    # Remove the job checkout (guarded to FACTORY_WORK_ROOT) and the receipt
    # dir. GC root disappears with the receipt; run history stays in zeroshot
    # state.
    if keep_checkout or not workspace or not Path(workspace).is_dir():
        workspace = ""
    elif not str(Path(workspace)).startswith(str(WORK_ROOT) + os.sep):
        out.warn(f"checkout outside {WORK_ROOT}; leaving it in place")
        workspace = ""
    if workspace:
        dirt = _run(["git", "-C", workspace, "status", "--porcelain"]).stdout
        if dirt.strip() and not force:
            out.warn("checkout has uncommitted changes or untracked files; "
                     "keeping it (inspect, or --force)")
            workspace = ""
    if dry_run:
        if workspace:
            out.note(f"dry-run: would rm -rf {workspace}")
        out.note(f"dry-run: would rm -rf {job} (+ gc-root, run lock)")
        return 0
    if workspace:
        shutil.rmtree(workspace)
        out.note(f"removed checkout {workspace}")
    (job / "gc-root").unlink(missing_ok=True)
    shutil.rmtree(job)   # run.lock travels with the job dir
    out.pass_(f"swept {job.name}; zeroshot run history retained under "
              "${ZEROSHOT_STATE_DIR:-~/.local/state/zeroshot}")
    return 0


# ------------------------------------------------------ repo resources --
#
# `.factory/` in a target repo supplies pi `--skill`/`--extension` paths
# merged into the rendered runtime plan (devenv-factory-mvp phase 7).
# Audiences are graph node names — exact (worker/acceptance/code) or
# alias (reviewers -> acceptance+code, all -> all agent nodes) — declared
# by `.factory/factory.json` manifest entries or a skill's own
# `metadata.factory.nodes` frontmatter. Resolution: manifest > frontmatter
# > all. `.agents/skills/` is never bulk-loaded; the manifest names what
# the factory takes (audited-bundle rule, same as resources/).

AGENT_NODES = ("worker", "acceptance", "code")
NODE_ALIASES = {"reviewers": ("acceptance", "code"), "all": AGENT_NODES}


class RepoResourceError(Exception):
    pass


def _node_set(value: Any, where: str) -> tuple[str, ...]:
    """Expand a nodes declaration (list or CSV) to exact node names."""
    names = ([str(v).strip() for v in value] if isinstance(value, list)
             else [v.strip() for v in str(value).split(",")])
    out: list[str] = []
    for name in names:
        name = name.strip().strip("'\"")
        if not name:
            continue
        for node in NODE_ALIASES.get(name, (name,)):
            if node not in AGENT_NODES:
                raise RepoResourceError(
                    f"{where}: unknown node target {name!r} — want "
                    f"{', '.join((*AGENT_NODES, *NODE_ALIASES))}")
            if node not in out:
                out.append(node)
    if not out:
        raise RepoResourceError(f"{where}: nodes resolves to no nodes")
    return tuple(out)


_FM_KEY = re.compile(r"^\s*factory\.nodes\s*:\s*(?P<val>.*)$")
# A context line ends after the colon — a trailing `# comment` is valid
# YAML and must still open the nested mapping.
_FM_CTX = re.compile(r"^(metadata|factory)\s*:\s*(?:#.*)?$")
# The same keys carrying an inline value: a flow map the small parser
# cannot see into.
_FM_CTX_INLINE = re.compile(r"^(metadata|factory)\s*:\s*(?P<val>\S.*)$")
# A nested key inside an inline value — the value may hide an audience.
_FM_NESTED = re.compile(r"\b(?:nodes|factory)\s*:")
_FM_NODES = re.compile(r"^nodes\s*:\s*(?P<val>.*)$")
_FM_SCALAR = re.compile(r":\s*[|>][-+0-9]*\s*(?:#.*)?$")
_FM_DELIM = re.compile(r"^---\s*$")


def _skill_frontmatter_nodes(skill_md: Path) -> tuple[str, ...] | None:
    """`metadata.factory.nodes` from a SKILL.md's frontmatter, or None.

    Deliberately small parser covering the shapes a repo can write: a
    literal `factory.nodes:` key at any depth, and `nodes:` nested under
    a `factory:` mapping wherever that mapping sits (the documented
    `metadata:` -> `factory:` -> `nodes:` shape, or a bare/deeper
    `factory:` map — `factory` is the audience namespace). The value may
    be a flow list `[a, b]`, a CSV scalar, or a `- item` block list, and
    context lines tolerate trailing `# comments`. Lines inside
    `key: |`/`>` block scalars (docs, examples) are skipped so example
    text cannot self-declare an audience. Anything that LOOKS like an
    audience declaration the parser cannot see into — a `nodes:` key
    outside a `factory:` mapping, or `nodes:`/`factory:` hidden inside an
    inline `metadata:`/`factory:` value — is rejected, never silently
    defaulted to all nodes.
    """
    try:
        lines = skill_md.read_text(errors="replace").splitlines()
    except OSError as e:
        raise RepoResourceError(f"{skill_md}: {e}")
    if not lines or not _FM_DELIM.match(lines[0].lstrip("\ufeff")):
        return None
    end = next((i for i, line in enumerate(lines[1:], 1)
                if _FM_DELIM.match(line)), None)
    if end is None:
        raise RepoResourceError(f"{skill_md}: unterminated frontmatter")
    fm = lines[1:end]

    def parse_value(val: str, i: int) -> tuple[str, ...]:
        val = re.sub(r"(^|\s)#.*$", "", val).strip()
        if val.startswith("["):
            if not val.endswith("]"):
                raise RepoResourceError(
                    f"{skill_md}: malformed factory.nodes {val!r}")
            return _node_set(val[1:-1].split(","), str(skill_md))
        if val:
            return _node_set(val, str(skill_md))
        items: list[str] = []
        indent = len(fm[i]) - len(fm[i].lstrip())
        for nxt in fm[i + 1:]:
            stripped = nxt.lstrip()
            nindent = len(nxt) - len(stripped)
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("- ") and nindent >= indent:
                items.append(
                    re.sub(r"(^|\s)#.*$", "", stripped[2:]).strip())
            else:
                break
        return _node_set(items, str(skill_md))

    factory_indent: int | None = None
    scalar_indent: int | None = None
    for i, line in enumerate(fm):
        stripped = line.lstrip()
        nindent = len(line) - len(stripped)
        if scalar_indent is not None:
            if not stripped or nindent > scalar_indent:
                continue
            scalar_indent = None
        if not stripped or stripped.startswith("#"):
            continue
        if factory_indent is not None and nindent <= factory_indent:
            factory_indent = None
        m = _FM_KEY.match(line)
        if m is not None:
            return parse_value(m.group("val"), i)
        nm = _FM_NODES.match(stripped)
        if nm is not None:
            if factory_indent is None:
                raise RepoResourceError(
                    f"{skill_md}: `nodes:` outside a `factory:` mapping — "
                    "cannot tell whether it declares an audience; write "
                    "`metadata.factory.nodes` or a literal `factory.nodes:` "
                    "key")
            return parse_value(nm.group("val"), i)
        if _FM_SCALAR.search(stripped):
            scalar_indent = nindent
            continue
        cm = _FM_CTX.match(stripped)
        if cm is not None:
            # `factory:` opens the audience mapping at any depth;
            # `metadata:` needs no tracking — its nested `factory:` is
            # found on the way down.
            if cm.group(1) == "factory":
                factory_indent = nindent
            continue
        im = _FM_CTX_INLINE.match(stripped)
        if im is not None and _FM_NESTED.search(im.group("val")):
            raise RepoResourceError(
                f"{skill_md}: `{stripped.strip()}` hides a nested "
                "nodes/factory key in an inline value the small parser "
                "cannot read — write nested maps or a literal "
                "`factory.nodes:` key")
    return None


def repo_resources(workspace: Path) -> dict[str, list[str]]:
    """Resolve a checkout's `.factory/` into per-node resource paths.

    Returns {"worker", "acceptance", "code": [skill dirs],
    "extensions": [.ts files]} — absolute, sorted, deduplicated. Raises
    RepoResourceError on anything malformed; callers fail closed.
    """
    if not workspace.is_dir():
        raise RepoResourceError(f"{workspace}: not a directory")
    ws = workspace.resolve()
    out: dict[str, list[str]] = {n: [] for n in AGENT_NODES}
    out["extensions"] = []
    fd = ws / ".factory"
    if not fd.is_dir():
        return out

    def _inside(resolved: Path, where: str) -> Path:
        if resolved != ws and ws not in resolved.parents:
            raise RepoResourceError(f"{where}: {resolved} escapes the checkout")
        return resolved

    def _rel(path: Path, where: str) -> Path:
        if path.is_absolute():
            raise RepoResourceError(
                f"{where}: absolute path {path} — use a repo-relative path")
        resolved = _inside((ws / path).resolve(), where)
        if resolved == ws:
            raise RepoResourceError(
                f"{where}: {path!r} resolves to the checkout root")
        return resolved

    def add_skill(resolved: Path, nodes: tuple[str, ...] | None,
                  where: str) -> None:
        md = resolved / "SKILL.md"
        if not resolved.is_dir() or not md.is_file():
            raise RepoResourceError(f"{where}: no SKILL.md at {resolved}")
        for node in (nodes if nodes is not None
                     else _skill_frontmatter_nodes(md) or AGENT_NODES):
            entry = str(resolved)
            if entry not in out[node]:
                out[node].append(entry)

    def add_extension(path: Path, where: str, resolved: Path) -> None:
        if path.suffix != ".ts" or not resolved.is_file():
            raise RepoResourceError(f"{where}: expected a .ts file at {path}")
        entry = str(resolved)
        if entry not in out["extensions"]:
            out["extensions"].append(entry)

    manifest_named: set[Path] = set()
    manifest = fd / "factory.json"
    if manifest.exists() and not manifest.is_file():
        raise RepoResourceError(f"{manifest}: expected a JSON file, "
                                "not a directory")
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise RepoResourceError(f"{manifest}: {e}")
        if not isinstance(data, dict):
            raise RepoResourceError(f"{manifest}: expected a JSON object")
        for key in ("skills", "extensions"):
            if data.get(key) is not None and not isinstance(
                    data[key], list):
                raise RepoResourceError(
                    f"{manifest}: {key!r} must be a list")
        for i, entry in enumerate(data.get("skills") or []):
            where = f"{manifest.name} skills[{i}]"
            if not isinstance(entry, dict) or not isinstance(
                    entry.get("path"), str):
                raise RepoResourceError(
                    f"{where}: expected an object with a \"path\" string")
            nodes = entry.get("nodes")
            if nodes is not None and not isinstance(nodes, (list, str)):
                raise RepoResourceError(
                    f"{where}: \"nodes\" must be a list or CSV string")
            resolved = _rel(Path(entry["path"]), where)
            add_skill(resolved,
                      _node_set(nodes, where) if nodes is not None else None,
                      where)
            manifest_named.add(resolved)
        for i, ext in enumerate(data.get("extensions") or []):
            where = f"{manifest.name} extensions[{i}]"
            if not isinstance(ext, str):
                raise RepoResourceError(f"{where}: expected a path string")
            add_extension(Path(ext), where, _rel(Path(ext), where))

    skills_dir = fd / "skills"
    if skills_dir.exists() and not skills_dir.is_dir():
        raise RepoResourceError(
            f"{skills_dir}: expected a directory of <name>/SKILL.md skills")
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir()):
            if child.resolve() in manifest_named:
                continue
            if not child.is_dir():
                raise RepoResourceError(
                    f"{child}: stray file under skills/ — "
                    "only <name>/SKILL.md directories")
            add_skill(_inside(child.resolve(), str(child)),
                      None, str(child))
    ext_dir = fd / "extensions"
    if ext_dir.exists() and not ext_dir.is_dir():
        raise RepoResourceError(
            f"{ext_dir}: expected a directory of .ts extensions")
    if ext_dir.is_dir():
        for child in sorted(ext_dir.iterdir()):
            add_extension(child, str(child), _inside(child.resolve(),
                                                   str(child)))

    for key in out:
        out[key].sort()
    return out


def cmd_repo_resources(args: list[str]) -> int:
    if len(args) != 1:
        print("repo-resources: workspace path required", file=sys.stderr)
        return 2
    try:
        print(json.dumps(repo_resources(Path(args[0])), indent=2))
    except RepoResourceError as e:
        print(f"repo-resources: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # OSError/TypeError — still fail closed, not a traceback
        print(f"repo-resources: {e!r}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    verb = argv[0] if argv else ""
    args = argv[1:]
    if verb in ("-V", "--version", "version"):
        print(MODULE_VERSION)
        return 0
    if verb == "observe":
        return cmd_observe(args, Out(machine=True))
    if verb == "status":
        return cmd_status(args, Out())
    if verb == "stop":
        return cmd_stop(args, Out())
    if verb == "lineage-check":
        return cmd_lineage_check(args, Out())
    if verb == "done":
        return cmd_done(args, Out())
    # Contract plumbing for bin/factory's run verb — the module owns every
    # receipt/meta write so the record keeps one writer.
    if verb == "receipt-init":
        job, key = Path(args[0]), args[1]
        _atomic_json(job / "receipt.json",
                     {"state": "prepared", "submissionKey": key})
        return 0
    if verb == "receipt-state":
        receipt_state(Path(args[0]), args[1],
                      args[2] if len(args) > 2 else "",
                      args[3] if len(args) > 3 else "")
        return 0
    if verb == "record-delivery-head":
        record_delivery_head(Path(args[0]), args[1] if len(args) > 1 else "")
        return 0
    if verb == "delivery-head":
        print(delivery_head_branch(args[0]))
        return 0
    if verb == "extract-run-id":
        print(extract_run_id(args[0] if args else ""))
        return 0
    if verb == "repo-resources":
        return cmd_repo_resources(args)
    # Lock plumbing for bin/factory's run verb — job-scoped locking plus the
    # checkout guard and the short submit mutex (see "job locks" above).
    if verb == "job-lock":
        return cmd_job_lock(args, Out())
    if verb == "ws-lock":
        return cmd_ws_lock(args, Out())
    if verb == "submit-lock":
        return cmd_submit_lock(args, Out())
    if verb == "ws-check":
        return cmd_ws_check(args, Out())
    if verb == "live-jobs":
        return cmd_live_jobs(args, Out())
    print(f"factory_job: unknown verb {verb!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
