#!/usr/bin/env python3
"""dashboard.py — factory ops dashboard (control VM).

One stdlib-only file, same discipline as coordinator/coordinator.py and
libexec/factory_job.py. Runs inside `devenv --profile control shell` on the
control VM, next to the coordinator:

    python3 dashboard/dashboard.py            # 127.0.0.1:7878
    ssh -L 7878:localhost:7878 <control-vm>   # reach it from a laptop

Reads
-----
- The coordinator's SQLite DB, opened READ-ONLY (mode=ro) — the `jobs` and
  `outbox` tables already carry every field the overview needs.
- The worker through coordinator.Runner's one-ssh-argv path: a read-only
  `cat` of receipt.json + meta.json for the worker snapshot, `zeroshot
  status|list|checkpoints` for run detail, and a `timeout`-bounded
  `zeroshot logs` tail (the verb follows the stream on zeroshot 16).
  GETs are strictly read-only: `factory observe` is never called from a
  page view because it reconciles receipts and can replay a frozen
  submission. Reads are cached briefly so a page load never hammers ssh.
- Local health: the coordinator systemd unit and the worker ssh probe.

Actions
-------
Every mutation goes through the same audited verbs a human operator would
run — worker verbs over ssh (stop / observe / zeroshot resume) and
the documented manual intake path (enqueue, a subprocess of the real
coordinator.py). The dashboard never writes coordinator.db and never puts
issue text on a command line. Coordinator-owned verbs (tick / poll /
flush / rework) are deliberately absent: the running coordinator
serializes those mutations — it owns outbox comments and the `reworking`
transition, and a second process issuing them could duplicate comments or
start runs the coordinator never tracked. Actions are POST-only, carry a
per-process CSRF nonce, pass through a server-side confirm step bound to
the resolved target (job_dir / run_id / checkpoint — stale or expired
confirmations are rejected), and run serialized on a single worker
thread — at most one mutation in flight, ever.

Manual resume caveat (also shown in the UI): `zeroshot resume` produces a
NEW run id and the coordinator does not follow lineage. The dashboard
surfaces the successor id and marks the job "rebind needed"; rebinding the
receipt + job row stays a deliberate manual step (docs/coordinator.md).

Environment: the same FACTORY_CONTROL_* keys the coordinator reads
(~/.config/factory-control/env fills unset vars), plus:

    FACTORY_DASHBOARD_HOST      bind address (127.0.0.1)
    FACTORY_DASHBOARD_PORT      bind port (7878)
    FACTORY_DASHBOARD_REFRESH   overview auto-refresh seconds (15)
    FACTORY_DASHBOARD_LOG_TIMEOUT  `zeroshot logs` window, seconds (10)
    FACTORY_DASHBOARD_COORDINATOR  coordinator.py path for `enqueue`
"""

from __future__ import annotations

import html
import json
import os
import queue
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
sys.path.insert(0, str(_REPO / "coordinator"))
sys.path.insert(0, str(_REPO / "libexec"))

import factory_job  # noqa: E402  extract_run_id, parse_iso, utcnow

from coordinator import ISSUE_URL_RE, Config, FactoryError, Runner, TransientError  # noqa: E402

COORDINATOR_PY = Path(
    os.environ.get(
        "FACTORY_DASHBOARD_COORDINATOR", str(_REPO / "coordinator" / "coordinator.py")
    )
)

# States that hold (or are about to hold) a live run — mirrors the
# coordinator's in-flight set for admission, minus `claimed`.
IN_FLIGHT = {"preparing", "running", "stopping", "reworking"}

OBSERVE_TTL = 20  # seconds an observe result is reused
PROBE_TTL = 30  # worker ssh probe cache
RUNS_TTL = 60  # `zeroshot list` cache for the orphan section
ACTION_LIMIT = 50  # action history kept in memory
LOG_TAIL = 200  # `zeroshot logs` lines shown
CONFIRM_SECONDS = 300  # a confirm page stays valid this long


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return factory_job.parse_iso(s)


def iso_z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(ts: str | None) -> str:
    """'1h23m ago' / '12m left' / 'YYYY-MM-DD' — compact table time."""
    dt = parse_iso(ts)
    if not dt:
        return ""
    delta = int((datetime.now(UTC) - dt).total_seconds())
    suffix = "ago"
    if delta < 0:
        delta, suffix = -delta, "left"
    if delta >= 90 * 86400:
        return dt.strftime("%Y-%m-%d")
    if delta >= 86400:
        return f"{delta // 86400}d{delta % 86400 // 3600}h {suffix}"
    if delta >= 3600:
        return f"{delta // 3600}h{delta % 3600 // 60}m {suffix}"
    if delta >= 60:
        return f"{delta // 60}m {suffix}"
    return f"{delta}s {suffix}"


def deadline_cell(ts: str | None) -> str:
    dt = parse_iso(ts)
    if not dt:
        return ""
    delta = int((dt - datetime.now(UTC)).total_seconds())
    h, m = abs(delta) // 3600, abs(delta) % 3600 // 60
    if delta <= 0:
        if -delta >= 90 * 86400:
            return f'<span class="bad">exceeded · {ago(ts)}</span>'
        return f'<span class="bad">exceeded {h}h{m:02d}m ago</span>'
    if delta >= 90 * 86400:
        return dt.strftime("%Y-%m-%d")
    cls = ' class="warn"' if delta < 1800 else ""
    return f"<span{cls}>{h}h{m:02d}m left</span>"


# --------------------------------------------------------------- plumbing --


class DashRunner(Runner):
    """coordinator.Runner plus a generic `tool` for non-factory binaries
    (zeroshot) inside the same remote devenv shell."""

    def tool(self, cwd: str, tool: str, *args: str, timeout: int | None = None) -> str:
        remote = (
            f"cd {self._rp(cwd)} && exec "
            f"{self._rp(self.cfg.devenv_bin)} --profile factory shell"
            f" {tool} " + " ".join(self._arg(a) for a in args)
        )
        return self.ssh(remote, timeout=timeout)


class Cache:
    def __init__(self) -> None:
        self._d: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def get(self, key: str, ttl: float):
        with self._lock:
            hit = self._d.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
        return None

    def put(self, key: str, val) -> None:
        with self._lock:
            self._d[key] = (time.time(), val)


class Action:
    _seq = 0

    def __init__(self, label: str, command: str, fn) -> None:
        Action._seq += 1
        self.seq = Action._seq
        self.label = label
        self.command = command  # human-readable, shown on the page
        self.fn = fn  # () -> str output
        self.status = "queued"  # queued|running|done|failed
        self.output = ""
        self.started = self.ended = ""


class ActionQueue:
    """One worker thread — every mutation serializes here, so two clicks can
    never run verbs concurrently (per-job and cross-job alike)."""

    def __init__(self) -> None:
        self.q: queue.Queue[Action] = queue.Queue()
        self.history: list[Action] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._work, daemon=True).start()

    def submit(self, a: Action) -> Action:
        with self._lock:
            self.history.insert(0, a)
            del self.history[ACTION_LIMIT:]
        self.q.put(a)
        return a

    def get(self, seq: int) -> Action | None:
        with self._lock:
            return next((a for a in self.history if a.seq == seq), None)

    def _work(self) -> None:
        while True:
            a = self.q.get()
            a.status, a.started = "running", utcnow()
            try:
                a.output = a.fn() or "(no output)"
                a.status = "done"
            except (FactoryError, TransientError, ValueError) as e:
                a.output = str(e)
                a.status = "failed"
            except Exception as e:  # a verb bug must not kill the thread
                a.output = f"unexpected: {e!r}"
                a.status = "failed"
            a.ended = utcnow()


# ------------------------------------------------------------------ model --


class Dash:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.runner = DashRunner(cfg)
        self.cache = Cache()
        self.actions = ActionQueue()
        self.nonce = secrets.token_hex(16)
        self.refresh_seconds = int(os.environ.get("FACTORY_DASHBOARD_REFRESH", "15"))
        self.log_timeout = int(os.environ.get("FACTORY_DASHBOARD_LOG_TIMEOUT", "10"))
        # Server-issued confirmations: an opaque token maps to the fields
        # and resolved targets captured at preview time. Single-use —
        # confirm_take pops it whether or not the action proceeds.
        self._confirms: dict[str, tuple[float, dict]] = {}
        self._confirms_lock = threading.Lock()

    def confirm_issue(self, pending: dict) -> str:
        token = secrets.token_hex(8)
        with self._confirms_lock:
            self._confirms[token] = (time.time(), pending)
            for k, (ts, _) in list(self._confirms.items()):
                if time.time() - ts > CONFIRM_SECONDS:
                    del self._confirms[k]
        return token

    def confirm_take(self, token: str) -> dict | None:
        with self._confirms_lock:
            hit = self._confirms.pop(token, None)
        if not hit or time.time() - hit[0] > CONFIRM_SECONDS:
            return None
        return hit[1]

    # -- coordinator.db, read-only: WAL lets us read beside the live service.
    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.cfg.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def jobs(self) -> list[dict]:
        try:
            with self.db() as c:
                return [
                    dict(r)
                    for r in c.execute("SELECT * FROM jobs ORDER BY id").fetchall()
                ]
        except sqlite3.Error:
            return []

    def outbox_pending(self) -> int:
        try:
            with self.db() as c:
                return c.execute(
                    "SELECT COUNT(*) n FROM outbox WHERE posted_at IS NULL"
                ).fetchone()["n"]
        except sqlite3.Error:
            return 0

    def job(self, job_id: int) -> dict | None:
        try:
            with self.db() as c:
                r = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                return dict(r) if r else None
        except sqlite3.Error:
            return None

    # -- worker snapshot: READ-ONLY `cat` of the job's receipt + meta.
    # `factory observe` is deliberately NOT called on GETs — it reconciles
    # receipts and can replay a frozen submission; a page view must never
    # mutate. observe() below stays an explicit action.
    def job_snapshot(self, job_dir: str, fresh: bool = False) -> dict:
        key = f"snap:{job_dir}"
        if not fresh:
            hit = self.cache.get(key, OBSERVE_TTL)
            if hit is not None:
                return hit
        rp = self.runner._rp
        remote = (
            f"cat {rp(job_dir + '/receipt.json')} 2>/dev/null; "
            f"printf '\\n==META==\\n'; "
            f"cat {rp(job_dir + '/meta.json')} 2>/dev/null; true"
        )
        try:
            out = self.runner.ssh(remote, timeout=30)
            rec, _, meta = out.partition("\n==META==\n")
            snap = {
                "receipt": json.loads(rec) if rec.strip() else None,
                "meta": json.loads(meta) if meta.strip() else None,
            }
        except (FactoryError, TransientError) as e:
            snap = {"_error": str(e)}
        except json.JSONDecodeError as e:
            snap = {"_error": f"snapshot unparsable: {e}"}
        self.cache.put(key, snap)
        return snap

    def observe(self, job_dir: str) -> str:
        return self.runner.factory(self.cfg.driver_dir, "observe", job_dir, timeout=60)

    def logs_tail(self, run_id: str, lines: int = LOG_TAIL) -> str:
        """Bounded tail of `zeroshot logs`. On zeroshot 16 the verb follows
        the live stream, so the remote `timeout` bounds it and `tail`
        selects the tail — a run still streaming returns its partial tail
        (rc 124) instead of nothing.

        The producer's exit status rides inside the stream as a
        __FACTORY_RC__ line: a plain `cmd | tail` would report tail's
        success and silently drop a producer failure."""
        t = self.log_timeout
        remote = (
            f"cd {self.runner._rp(self.cfg.driver_dir)} && "
            f"{{ timeout -k 2s {t}s "
            f"{self.runner._rp(self.cfg.devenv_bin)} --profile factory"
            f" shell zeroshot logs {self.runner._arg(run_id)}"
            f' 2>&1; echo "__FACTORY_RC__$?"; }}'
            f" | tail -n {lines + 1}"
        )
        p = self.runner._ssh_remote(remote, timeout=t + 25)
        out = p.stdout
        m = re.search(r"__FACTORY_RC__(\d+)\s*$", out)
        if p.returncode != 0 or not m:
            raise FactoryError(f"logs rc={p.returncode}: {p.stderr.strip()[:300]}")
        rc = int(m.group(1))
        out = out[: m.start()].rstrip("\n")
        if rc in (124, 137):
            # timeout's own verdicts: TERM cutoff, or KILL at the -k
            # deadline for a producer ignoring TERM — either way the
            # collected tail is real data, labeled as truncated.
            out += f"\n— stream cut off after {t}s (still live) —"
        elif rc != 0:
            raise FactoryError(
                f"zeroshot logs exited {rc}: {out[-300:] or '(no output)'}"
            )
        return out

    def guarded_remote(self, job_dir: str, expected_run: str, exec_cmd: str) -> str:
        """One ssh round trip: refuse unless the worker receipt still
        binds `expected_run`, then exec the verb. For verbs without an
        in-verb expectation check (zeroshot resume) this shell guard is
        the closest available approximation — stop uses --expect-run
        instead, where the verb itself acts on the same receipt
        snapshot it checked."""
        rp, arg = self.runner._rp, self.runner._arg
        jd = rp(job_dir)
        script = (
            'cur=$(python3 -c "import json,sys;print('
            "json.load(open(sys.argv[1])).get(sys.argv[2])"
            ' or sys.argv[3])"'
            f' {jd}/receipt.json runId "" 2>/dev/null || true); '
            f'if [ "$cur" != {arg(expected_run or "")} ]; then '
            'echo "stale: receipt binds a different run ($cur)" >&2; '
            "exit 3; fi; " + exec_cmd
        )
        return (
            f"cd {rp(self.cfg.driver_dir)} && exec "
            f"{rp(self.cfg.devenv_bin)} --profile factory shell"
            f" sh -c {arg(script)}"
        )

    def ztool(self, *args: str, timeout: int = 30) -> str:
        return self.runner.tool(self.cfg.driver_dir, "zeroshot", *args, timeout=timeout)

    def run_table(self) -> dict | None:
        hit = self.cache.get("zs:list", RUNS_TTL)
        if hit is not None:
            return hit  # type: ignore[return-value]
        try:
            data = json.loads(self.ztool("list"))
            table = data if isinstance(data, dict) else None
        except (FactoryError, TransientError, json.JSONDecodeError):
            table = None
        self.cache.put("zs:list", table)
        return table

    def worker_probe(self) -> str:
        hit = self.cache.get("probe", PROBE_TTL)
        if hit is not None:
            return hit  # type: ignore[return-value]
        try:
            self.runner.ssh("true", timeout=10)
            res = "reachable"
        except TransientError as e:
            res = f"unreachable ({e})"
        except FactoryError as e:
            res = f"probe failed ({e})"
        self.cache.put("probe", res)
        return res

    def coordinator_unit(self) -> str:
        try:
            p = subprocess.run(
                ["systemctl", "--user", "is-active", "factory-coordinator.service"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return p.stdout.strip() or f"rc={p.returncode}"
        except (OSError, subprocess.TimeoutExpired):
            return "n/a"

    # -- control-side verbs: the real coordinator.py, same as the CLI.
    def control_verb(self, verb: str, *args: str, timeout: int = 300) -> str:
        p = subprocess.run(
            [sys.executable, str(COORDINATOR_PY), verb, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = (p.stdout + p.stderr).strip()
        if p.returncode != 0:
            raise FactoryError(f"{verb} exited {p.returncode}: {out[:400]}")
        return out


# -------------------------------------------------------------- rendering --

CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { font: 14px/1.45 -apple-system, "SF Mono", Menlo, monospace;
       background: #0d1117; color: #c9d1d9; margin: 0; }
a { color: #58a6ff; text-decoration: none; }
a:hover { text-decoration: underline; }
main { max-width: 1180px; margin: 0 auto; padding: 16px 20px 60px; }
h1 { font-size: 18px; } h2 { font-size: 14px; color: #8b949e;
     text-transform: uppercase; letter-spacing: .08em; margin: 28px 0 8px; }
.health { display: flex; gap: 18px; flex-wrap: wrap; padding: 10px 14px;
     background: #161b22; border: 1px solid #30363d; border-radius: 8px;
     font-size: 12px; color: #8b949e; }
.health b { color: #c9d1d9; font-weight: 600; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th { text-align: left; color: #8b949e; font-weight: 500;
     padding: 6px 10px 6px 0; border-bottom: 1px solid #30363d; }
td { padding: 7px 10px 7px 0; border-bottom: 1px solid #21262d;
     vertical-align: top; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 10px;
     font-size: 11px; font-weight: 600; white-space: nowrap; }
.st-running,.st-preparing,.st-claimed,.st-reworking,.st-verified,
.st-publishing { background:#1f6feb33; color:#58a6ff; }
.st-awaiting-review { background:#bb800926; color:#d29922; }
.st-merged { background:#23882336; color:#3fb950; }
.st-failed,.st-needs-decision { background:#f851492a; color:#f85149; }
.st-stopping,.st-closed,.st-cancelled { background:#8b949e22; color:#8b949e; }
.st-queued { background:#8b949e18; color:#c9d1d9; }
.good { color:#3fb950; } .warn { color:#d29922; } .bad { color:#f85149; }
.mut { color:#8b949e; } .small { font-size:12px; }
pre { background:#161b22; border:1px solid #30363d; border-radius:8px;
     padding:12px; overflow-x:auto; font-size:12px; }
button, .btn { background:#21262d; color:#c9d1d9; border:1px solid #30363d;
     border-radius:6px; padding:4px 12px; font:inherit; font-size:12px;
     cursor:pointer; }
button:hover, .btn:hover { background:#30363d; text-decoration:none; }
button.danger { border-color:#f8514966; color:#f85149; }
form.inline { display:inline-block; margin:2px 4px 2px 0; }
input[type=text], select { background:#0d1117; color:#c9d1d9;
     border:1px solid #30363d; border-radius:6px; padding:5px 8px;
     font:inherit; font-size:13px; }
.kv { display:grid; grid-template-columns: 170px 1fr; gap:3px 14px;
     font-size:13px; }
.kv dt { color:#8b949e; } .kv dd { margin:0; }
.notice { background:#bb80091f; border:1px solid #bb800966; color:#d29922;
     border-radius:8px; padding:10px 14px; margin:12px 0; font-size:13px; }
.err { background:#f851491a; border:1px solid #f8514966; color:#f85149;
     border-radius:8px; padding:10px 14px; margin:12px 0; font-size:13px; }
.hdr { display:flex; align-items:baseline; gap:16px; flex-wrap:wrap; }
.hdr nav { font-size:12px; color:#8b949e; }
.hdr nav a { color:#8b949e; margin-right:12px; }
.log { font-size:12px; }
.logrow { display:grid; grid-template-columns:64px 60px minmax(80px,220px) 1fr;
     gap:10px; padding:3px 6px; border-bottom:1px solid #21262d;
     align-items:start; }
.logrow > * { min-width:0; }
.logrow:hover { background:#161b22; }
.lt { color:#8b949e; font-size:11px; padding-top:2px; }
.logrow .badge { background:#8b949e18; color:#8b949e; justify-self:start; }
.logrow .badge.lv-error { background:#f851492a; color:#f85149; }
.logrow .badge.lv-warn { background:#bb800926; color:#d29922; }
.logrow .badge.lv-info { background:#1f6feb33; color:#58a6ff; }
.tgt { color:#8b949e; font-size:11px; padding-top:2px; word-break:break-all; }
.lmsg { white-space:pre-wrap; word-break:break-word;
     overflow-wrap:anywhere; max-height:9.6em; overflow-y:auto;
     padding-right:6px; }
.lmsg:has(details[open]) { max-height:none; }
.ljson summary { cursor:pointer; color:#58a6ff; font-size:11px; }
.lfrag summary { color:#d29922; }
.ljson pre { margin:4px 0 4px 10px; font-size:11px;
     white-space:pre-wrap; overflow-wrap:anywhere; overflow-x:hidden; }
.jkv { list-style:none; margin:2px 0 2px 12px; padding-left:10px;
     border-left:1px solid #21262d; white-space:normal; }
.jkv li { margin:1px 0; }
.jk { color:#79c0ff; }
.jv { white-space:pre-wrap; overflow-wrap:anywhere; }
.jv.js { color:#a5d6ff; }
.jv.jn { color:#d2a8ff; }
.lograwline { grid-column:1/-1; white-space:pre-wrap; word-break:break-word;
     color:#8b949e; }
#lograw { white-space:pre-wrap; overflow-wrap:anywhere; overflow-x:hidden; }
#logfilters { display:block; margin:4px 0 8px; }
#logfilters label { margin-right:10px; white-space:nowrap; }
"""


# Job-page log panel renderer. Parses the NDJSON tail of `zeroshot logs`
# — each line is a RunLogEventNotification {runId, cursor, timestamp,
# execution?, mapIndices, record:{level,target,message}} — into component
# rows. `record.message` is a bounded string that can itself hold JSON
# (whole-message, double-encoded "quoted JSON", or a JSON span inside
# prose): parsed payloads render as a collapsed, pretty-printed block.
# Non-JSON lines (stderr interleave, the cutoff marker, error text)
# render as plain rows. Everything is built with createElement +
# textContent — never innerHTML — so worker-controlled strings can't
# inject markup; the same discipline as link().
LOG_JS = r"""
(function () {
var box = document.getElementById('log'),
    raw = document.getElementById('lograw'),
    tog = document.getElementById('logtoggle'),
    fil = document.getElementById('logfilters');
function el(tag, cls, txt) {
  var e = document.createElement(tag);
  if (cls) e.className = cls;
  e.textContent = txt == null ? '' : txt;
  return e;
}
function tryJson(s) { try { return JSON.parse(s); } catch (e) { return; } }
function matchJson(s, i) {
  var st = [s.charAt(i) === '{' ? '}' : ']'], ins = false, esc = false, j;
  for (j = i + 1; j < s.length && st.length; j++) {
    var c = s.charAt(j);
    if (ins) {
      if (esc) esc = false;
      else if (c === '\\') esc = true;
      else if (c === '"') ins = false;
      continue;
    }
    if (c === '"') { ins = true; continue; }
    if (c === '{') st.push('}');
    else if (c === '[') st.push(']');
    else if (c === '}' || c === ']') {
      if (c !== st[st.length - 1]) return -1;
      st.pop();
    }
  }
  return st.length ? -1 : j;
}
function jsonSpans(s) {
  var out = [];
  for (var i = 0, t = 0; i < s.length && t < 10 && out.length < 8; i++) {
    var c = s.charAt(i);
    if (c !== '{' && c !== '[') continue;
    // Only spans at prose boundaries are embedded payloads — an opener
    // hugged by : [ { , or a quote is a slice of a bigger structure,
    // and carving it out leaks the rest of that structure as text.
    if (i && '{[:,"\''.indexOf(s.charAt(i - 1)) >= 0) continue;
    t++;
    var e = matchJson(s, i);
    if (e < 0) continue;
    if (e < s.length && '}],:,"\''.indexOf(s.charAt(e)) >= 0) continue;
    var v = tryJson(s.slice(i, e));
    if (v && typeof v === 'object') { out.push([i, e, v]); i = e - 1; }
  }
  return out;
}
function jnodes(v, ul, depth) {
  var arr = Array.isArray(v);
  var ks = arr ? v.map(function (_, i) { return i; }) : Object.keys(v);
  ks.forEach(function (k) {
    var val = v[k], li = document.createElement('li');
    var kk = arr ? '[' + k + ']' : String(k);
    if (val && typeof val === 'object') {
      var d = document.createElement('details');
      d.open = depth < 1;
      var n = Array.isArray(val) ? val.length : Object.keys(val).length;
      d.appendChild(el('summary', 'jk', kk + ' ' +
        (Array.isArray(val) ? '[' + n + ']' : '{' + n + '}')));
      var sub = el('ul', 'jkv');
      jnodes(val, sub, depth + 1);
      d.appendChild(sub);
      li.appendChild(d);
    } else {
      li.appendChild(el('span', 'jk', kk));
      var cls = 'jv jn', txt = String(val);
      if (val === null) txt = 'null';
      else if (typeof val === 'string') {
        cls = 'jv js'; txt = '"' + val + '"';
      }
      li.appendChild(document.createTextNode(' '));
      li.appendChild(el('span', cls, txt));
    }
    ul.appendChild(li);
  });
}
function jdet(rawText, v) {
  var d = document.createElement('details');
  d.className = 'ljson';
  d.appendChild(el('summary', '', 'JSON ' +
    (rawText.length > 90 ? rawText.slice(0, 90) + '…' : rawText)));
  var ul = el('ul', 'jkv jtop');
  try { jnodes(v, ul, 0); }
  catch (e) { ul.appendChild(el('li', 'jv', rawText)); }
  d.appendChild(ul);
  return d;
}
function msgNode(m) {
  var w = el('div', 'lmsg'), clip = false;
  if (m && typeof m === 'object') {   // structured message payload
    w.appendChild(jdet(JSON.stringify(m), m));
    return w;
  }
  m = String(m == null ? '' : m);
  if (m.length > 8192) { m = m.slice(0, 8192); clip = true; }
  var v = tryJson(m);
  if (v && typeof v === 'object') { w.appendChild(jdet(m, v)); return w; }
  var t = m.trim(), inner;
  if (t.length > 1 && t.charAt(0) === '"' &&
      typeof (inner = tryJson(t)) === 'string') {
    var v2 = tryJson(inner);
    if (v2 && typeof v2 === 'object') {
      w.appendChild(jdet(inner, v2));
      return w;
    }
    m = inner;  // quoted plain text — show it unquoted
  }
  // A payload truncated at the record's chunk bound won't parse whole:
  // "[label] {json…" or "{json…" — show it as a collapsed fragment
  // box (verbatim text) rather than dumping it as prose. The label
  // only counts when an opener follows it: "[label] prose" and
  // "[label] …mid-structure continuations are plain text, not JSON.
  var lab = m.match(/^\s*(\[[^\]]{1,60})\]\s*/);
  var off = lab ? lab[0].length : (m.match(/^\s*/) || [''])[0].length;
  var ch = m.charAt(off);
  if (ch === '{' || ch === '[') {
    var rest = m.slice(off);
    if (lab && lab[1]) w.appendChild(el('span', '', lab[1]));
    var fv = tryJson(rest);
    w.appendChild(fv && typeof fv === 'object' ? jdet(rest, fv)
                                             : fragBox(rest));
    return w;
  }
  var sps = jsonSpans(m), pos = 0;
  if (sps.length) {
    sps.forEach(function (sp) {
      if (sp[0] > pos) w.appendChild(el('span', '', m.slice(pos, sp[0]) + ' '));
      w.appendChild(jdet(m.slice(sp[0], sp[1]), sp[2]));
      pos = sp[1];
    });
    if (pos < m.length) w.appendChild(el('span', '', ' ' + m.slice(pos)));
    return w;
  }
  w.appendChild(el('span', /^<redacted:/.test(m) ? 'mut' : '', m));
  if (clip) w.appendChild(el('span', 'mut', ' …truncated'));
  return w;
}
function fragBox(text) {
  var fd = document.createElement('details');
  fd.className = 'ljson lfrag';
  fd.appendChild(el('summary', '', 'JSON fragment ' +
    (text.length > 60 ? text.slice(0, 60) + '…' : text)));
  var fp = document.createElement('pre');
  fp.textContent = text;
  fd.appendChild(fp);
  return fd;
}
function rawRow(line) {
  var r = el('div', 'logrow');
  r.appendChild(el('span',
    'lograwline' + (line.indexOf('— stream cut off') === 0 ? ' warn' : ''),
    line));
  return r;
}
// One logical write can be split across several records at the ~1KB
// chunk bound, each chunk re-carrying its "[label]" prefix — and
// streams from different labels interleave. Reassemble per label:
// accumulate a key's payload chunks until the joined text parses, a
// clearly-new message starts, or the stream ends. Items: {raw},
// {rec} (ordinary record), {rec,label,json}, {rec,label,frag}.
function assemble(text) {
  var items = [], pend = Object.create(null);
  function flush(key) {
    var p = pend[key];
    if (p) { items.push({ rec: p.rec, label: p.label, frag: p.text });
             delete pend[key]; }
  }
  text.split('\n').forEach(function (line) {
    if (!line.trim()) return;
    var rec;
    try { rec = JSON.parse(line.replace(/\r$/, '')); }
    catch (e) { items.push({ raw: line }); return; }
    if (!rec || typeof rec !== 'object' ||
        !rec.record || typeof rec.record !== 'object') {
      items.push({ raw: line }); return;
    }
    var msg = rec.record.message;
    if (msg && typeof msg === 'object') { items.push({ rec: rec }); return; }
    var m = String(msg == null ? '' : msg), lab = '', rest = m;
    var lm = m.match(/^\s*\[([^\]]{1,60})\]\s*/);
    // a "[...]"-led JSON array isn't a label — reject captured text that
    // carries structure characters
    if (lm && !/[{}",]/.test(lm[1])) { lab = lm[1]; rest = m.slice(lm[0].length); }
    var key = '\x00' + lab, p = pend[key];
    if (p) {
      var cand = p.text + rest;
      var cv = tryJson(cand);
      if (cv && typeof cv === 'object') {
        items.push({ rec: p.rec, label: p.label, json: cand });
        delete pend[key];
        return;
      }
      if (!/^\s*[A-Z{[]/.test(rest)) {
        p.text = cand; p.n++;
        if (p.n > 16 || p.text.length > 65536) flush(key);
        return;
      }
      flush(key);  // fresh message start; old pending stays incomplete
    }
    var v = tryJson(rest);
    if (v && typeof v === 'object') {
      items.push({ rec: rec, label: lab, json: rest });
    } else if (/^\s*[{[]/.test(rest)) {
      pend[key] = { rec: rec, label: lab, text: rest, n: 1 };
    } else {
      items.push({ rec: rec });
    }
  });
  Object.keys(pend).forEach(flush);
  return items;
}
function logRow(it) {
  if (it.raw != null) return rawRow(it.raw);
  var rec = it.rec;
  var r = rec.record, lv = String(r.level || '').toLowerCase();
  var row = el('div', 'logrow');
  row.dataset.lv = lv;
  var tm = el('span', 'lt');
  if (rec.timestamp != null) {
    var d = new Date(Number(rec.timestamp));
    if (!isNaN(d)) tm.textContent = d.toTimeString().slice(0, 8);
  }
  row.appendChild(tm);
  row.appendChild(el('span', 'badge lv-' + lv, lv ? lv.toUpperCase() : '?'));
  var tg = String(r.target == null ? '' : r.target), exid = '';
  if (rec.execution != null) {
    exid = String(rec.execution);
    tg += ' · ' + (exid.length > 14 ? exid.slice(0, 14) + '…' : exid);
  }
  if (rec.mapIndices && rec.mapIndices.length)
    tg += ' [' + rec.mapIndices.join(',') + ']';
  var tgs = el('span', 'tgt', tg);
  if (exid.length > 14) tgs.title = 'exec ' + exid;
  row.appendChild(tgs);
  if (it.json != null || it.frag != null) {
    var cell = el('div', 'lmsg');
    if (it.label) cell.appendChild(el('span', '', '[' + it.label + '] '));
    cell.appendChild(it.json != null ? jdet(it.json, tryJson(it.json))
                                     : fragBox(it.frag));
    row.appendChild(cell);
  } else {
    row.appendChild(msgNode(r.message));
  }
  return row;
}
fil.addEventListener('change', function () {
  var off = {};
  fil.querySelectorAll('input').forEach(function (c) {
    if (!c.checked) off[c.dataset.lv] = 1;
  });
  box.querySelectorAll('.logrow').forEach(function (r) {
    r.style.display = (r.dataset.lv && off[r.dataset.lv]) ? 'none' : '';
  });
});
tog.addEventListener('click', function (e) {
  e.preventDefault();
  var showRaw = raw.style.display === 'none';
  raw.style.display = showRaw ? '' : 'none';
  box.style.display = showRaw ? 'none' : '';
  fil.style.display = showRaw ? 'none' : '';
  tog.textContent = showRaw ? 'structured' : 'raw';
});
fetch(__LOGURL__).then(function (r) { return r.text(); }).then(function (text) {
  raw.textContent = text;
  assemble(text).forEach(function (it) { box.appendChild(logRow(it)); });
}).catch(function (e) {
  box.appendChild(rawRow('log fetch failed: ' + e));
});
})();
"""


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


_WEB_URL = re.compile(r"https?://", re.I)


def link(url, label=None) -> str:
    """An <a> only for http(s) URLs. Worker-supplied values are untrusted:
    a `javascript:` href would execute in the dashboard origin when
    clicked, so every other scheme renders as plain escaped text."""
    url = url or ""
    if _WEB_URL.match(url):
        return f'<a href="{esc(url)}">{esc(label or url)}</a>'
    return esc(label or url)


def badge(state: str) -> str:
    return f'<span class="badge st-{esc(state)}">{esc(state)}</span>'


def page(title: str, body: str, refresh: int = 0) -> bytes:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{esc(title)} · factory</title>{meta}
<style>{CSS}</style></head><body><main>
<div class="hdr"><h1>factory</h1><nav>
<a href="/">overview</a><a href="/actions">actions</a>
<a href="/enqueue">enqueue</a></nav></div>
{body}</main></body></html>""".encode()


def confirm_page(action_label: str, command: str, hidden: dict[str, str]) -> str:
    hiddens = "".join(
        f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
        for k, v in hidden.items()
    )
    return f"""
<h2>Confirm: {esc(action_label)}</h2>
<div class="notice">This runs, serialized with every other action:</div>
<pre>{esc(command)}</pre>
<form method="post" action="/action">{hiddens}
<input type="hidden" name="confirmed" value="1">
<button class="danger" type="submit">Run it</button>
<a class="btn" href="/">Cancel</a></form>"""


# ------------------------------------------------------------------- app --


class Handler(BaseHTTPRequestHandler):
    server_version = "factory-dashboard/1"
    dash: Dash  # set on the server instance before serve

    def log_message(self, fmt, *args):  # keep stderr tidy like coordinator
        sys.stderr.write(f"dash {self.address_string()} {fmt % args}\n")

    # ----------------------------------------------------------- helpers --
    @property
    def d(self) -> Dash:
        return self.server.dash  # type: ignore[attr-defined]

    def _send(
        self, body: bytes, status: int = 200, ctype: str = "text/html; charset=utf-8"
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, title: str, body: str, status: int = 200, refresh: int = 0) -> None:
        self._send(page(title, body, refresh), status)

    def _redirect(self, to: str) -> None:
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    # -------------------------------------------------------------- GET ---
    def do_GET(self) -> None:
        u = urlparse(self.path)
        try:
            if u.path == "/":
                self._overview()
            elif m := re.fullmatch(r"/job/(\d+)", u.path):
                self._job(int(m.group(1)), fresh="refresh" in parse_qs(u.query))
            elif m := re.fullmatch(r"/job/(\d+)/log", u.path):
                self._logtail(int(m.group(1)), parse_qs(u.query).get("run", [""])[0])
            elif u.path == "/actions":
                self._actions()
            elif u.path == "/enqueue":
                self._enqueue_form()
            elif m := re.fullmatch(r"/action/(\d+)", u.path):
                self._action_status(int(m.group(1)))
            else:
                self._html("404", "<p>not found</p>", status=404)
        except Exception as e:
            self._html("error", f'<div class="err">{esc(e)!r}</div>', status=500)

    def _overview(self) -> None:
        d = self.d
        jobs = d.jobs()
        unit = d.coordinator_unit()
        probe = d.worker_probe()
        token = "n/a"
        running = [j for j in jobs if j["state"] in IN_FLIGHT]
        pushed = [parse_iso(j["token_pushed_at"]) for j in running]
        pushed = [p for p in pushed if p]
        if pushed:
            age = (datetime.now(UTC) - max(pushed)).total_seconds()
            ok = age < d.cfg.token_refresh_seconds * 1.5
            token = (
                f'<span class="{"good" if ok else "bad"}">'
                f"{'fresh' if ok else 'STALE'} "
                f"({ago(iso_z(max(pushed)))})</span>"
            )
        health = (
            f"<div><b>coordinator</b> {esc(unit)}</div>"
            f"<div><b>worker</b> {esc(probe)}</div>"
            f"<div><b>worker token</b> {token}</div>"
            f"<div><b>outbox</b> {d.outbox_pending()} pending</div>"
        )

        def row(j) -> str:
            issue = link(j["issue_url"], f"#{j['issue_number']}") + f" a{j['attempt']}"
            pr = link(j["pr_url"], f"#{j['pr_number']}") if j["pr_number"] else ""
            runid = (j["run_id"] or "")[:8]
            return (
                f"<tr><td><a href='/job/{j['id']}'>"
                f"{esc(j['submission_key'])}</a></td>"
                f"<td>{issue}</td><td>{badge(j['state'])}</td>"
                f"<td class='mut'>{esc(runid)}</td><td>{pr}</td>"
                f"<td>{deadline_cell(j['deadline_at'])}</td>"
                f"<td class='mut small'>{esc(j['fail_reason'] or '')}</td>"
                f"<td class='mut'>{ago(j['updated_at'])}</td></tr>"
            )

        groups = [
            ("needs decision", lambda j: j["state"] == "needs-decision"),
            (
                "in flight",
                lambda j: (
                    j["state"] in IN_FLIGHT or j["state"] in ("claimed", "queued")
                ),
            ),
            ("awaiting review", lambda j: j["state"] == "awaiting-review"),
            ("finished", lambda j: True),
        ]
        seen: set[int] = set()
        sections = []
        for title, pred in groups:
            rows = [j for j in jobs if j["id"] not in seen and pred(j)]
            seen.update(j["id"] for j in rows)
            if not rows:
                continue
            sections.append(
                f"<h2>{title} ({len(rows)})</h2><table>"
                "<tr><th>job</th><th>issue</th><th>state</th><th>run</th>"
                "<th>pr</th><th>deadline</th><th>note</th><th>upd</th></tr>"
                + "".join(row(j) for j in rows)
                + "</table>"
            )
        if not jobs:
            sections.append(
                '<div class="notice">no jobs — is '
                f"{esc(d.cfg.db_path)} the right coordinator.db? "
                "Enqueue one via <a href='/enqueue'>enqueue</a>.</div>"
            )

        # Orphan zeroshot runs (no job row references them).
        orphan = ""
        table = d.run_table()
        if table is None:
            orphan = (
                '<h2>zeroshot runs</h2><div class="err">'
                "zeroshot list unavailable (worker down?)</div>"
            )
        else:
            known = {j["run_id"] for j in jobs if j["run_id"]}
            runs = [
                r
                for r in table.get("runs", [])
                if isinstance(r, dict) and r.get("runId") not in known
            ]
            if runs:
                lis = "".join(
                    f"<tr><td class='mut'>{esc(r.get('runId'))}</td>"
                    f"<td>{esc((r.get('status') or {}).get('phase') or r.get('phase') or '')}</td></tr>"
                    for r in runs[:20]
                )
                orphan = (
                    f"<h2>zeroshot runs not bound to a job "
                    f"({len(runs)})</h2><table>{lis}</table>"
                )

        body = f'<div class="health">{health}</div>' + "".join(sections) + orphan
        self._html("overview", body, refresh=d.refresh_seconds)

    def _job(self, job_id: int, fresh: bool = False) -> None:
        d = self.d
        j = d.job(job_id)
        if not j:
            self._html("job", "<p>no such job</p>", status=404)
            return
        head = (
            f"<h2>{link(j['issue_url'], f'{j["repo"]}#{j["issue_number"]}')}"
            f" · attempt {j['attempt']} · {badge(j['state'])}</h2>"
        )

        snap_html = ""
        receipt: dict = {}
        meta: dict = {}
        if j["job_dir"]:
            snap = d.job_snapshot(j["job_dir"], fresh=fresh)
            if "_error" in snap:
                snap_html = (
                    f'<div class="err">worker snapshot: {esc(snap["_error"])}</div>'
                )
            else:
                receipt = snap.get("receipt") or {}
                meta = snap.get("meta") or {}
                rows = []
                for k in ("state", "runId", "submissionKey", "note", "updatedAt"):
                    if receipt.get(k):
                        rows.append((f"receipt.{k}", esc(receipt[k])))
                for k in (
                    "featureBranch",
                    "deliveryHead",
                    "workspace",
                    "baseSha",
                    "createdAt",
                ):
                    if meta.get(k):
                        rows.append((k, esc(meta[k])))
                if not rows:
                    rows.append(("files", "no receipt/meta yet"))
                snap_html = (
                    "<dl class='kv'>"
                    + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
                    + "</dl>"
                )
            snap_html = (
                f"<h2>worker snapshot "
                f"<a class='btn small' "
                f"href='/job/{job_id}?refresh=1'>refresh</a></h2>" + snap_html
            )
        else:
            snap_html = (
                '<div class="notice">no job_dir yet — '
                "job has not staged on the worker</div>"
            )

        # One run id for the whole page: the worker receipt is the truth
        # for a bound run, the coordinator row is the fallback. If both
        # exist and disagree the operator sees the drift and resume is
        # disabled rather than acting on one run while viewing another.
        rec_run = receipt.get("runId") or ""
        db_run = j["run_id"] or ""
        drift = bool(rec_run and db_run and rec_run != db_run)
        run_id = rec_run or db_run
        if drift:
            snap_html += (
                '<div class="err">run id drift: worker receipt has '
                f"<b>{esc(rec_run)}</b> but the coordinator row has "
                f"<b>{esc(db_run)}</b> — verify before acting; "
                "resume is disabled.</div>"
            )

        # run detail
        run_html = ""
        if run_id:
            try:
                st = json.loads(d.ztool("status", run_id))
                phase = factory_job.extract_phase(st)
                term = factory_job.terminal_result(st)
                urls = factory_job.collect_urls(st)
                run_html += (
                    f"<h2>run <span class='mut'>{esc(run_id)}</span>"
                    f"</h2><dl class='kv'>"
                    f"<dt>phase</dt><dd>{esc(phase or '?')}</dd>"
                )
                if term is not None:
                    run_html += (
                        f"<dt>terminal</dt><dd>{esc(factory_job.term_text(term))}</dd>"
                    )
                lin = factory_job.get_lineage(st)
                if lin.get("resumedFrom") or lin.get("successorRunId"):
                    run_html += (
                        f"<dt>lineage</dt><dd>"
                        f"from {esc(lin.get('resumedFrom'))} → "
                        f"{esc(lin.get('successorRunId'))}</dd>"
                    )
                for u in urls:
                    run_html += f"<dt>url</dt><dd>{link(u)}</dd>"
                run_html += "</dl>"
            except (FactoryError, TransientError, json.JSONDecodeError) as e:
                run_html += f'<div class="err">zeroshot status: {esc(e)}</div>'

            # checkpoints for the resume form
            cps: list[str] = []
            try:
                data = json.loads(d.ztool("checkpoints", run_id))
                items = data.get("checkpoints") if isinstance(data, dict) else data
                if isinstance(items, list):
                    cps = [
                        str(c.get("id") or c.get("checkpointId") or c)
                        if isinstance(c, dict)
                        else str(c)
                        for c in items
                    ]
            except (FactoryError, TransientError, json.JSONDecodeError):
                cps = []

            log_url = f"/job/{job_id}/log?run={quote(run_id)}"
            run_html += (
                "<h2>logs <a class='btn small' id='logtoggle' "
                "href='#'>raw</a></h2>"
                "<div id='logfilters' class='mut small'>"
                + "".join(
                    f"<label><input type='checkbox' data-lv='{lv}' "
                    f"checked>{lv}</label> "
                    for lv in ("error", "warn", "info", "debug", "trace")
                )
                + "</div>"
                "<div id='log' class='log'></div>"
                "<pre id='lograw' style='display:none'></pre>"
                f"<script>{LOG_JS.replace('__LOGURL__', json.dumps(log_url))}</script>"
            )

            # action forms — resume is disabled on drift so the operator
            # can never act on a run other than the one being shown.
            run_html += "<h2>actions</h2>"
            if drift:
                run_html += (
                    '<p class="mut small">resume disabled — '
                    "run id drift (see above)</p>"
                )
            else:
                if cps:
                    opts = "".join(f"<option>{esc(c)}</option>" for c in cps)
                    cp_field = f"<select name='checkpoint'>{opts}</select> "
                else:
                    cp_field = (
                        "<input type='text' name='checkpoint' "
                        "placeholder='checkpoint id'> "
                    )
                run_html += (
                    f"<form class='inline' method='post' action='/action'>"
                    f"{self._hidden(job_id=j['id'], action='resume')}"
                    f"{cp_field}"
                    f"<button type='submit'>Resume from checkpoint</button>"
                    f"</form>"
                )
            run_html += self._btn(j, "stop", danger=True)

        # job-level actions by state
        jb = ""
        if j["job_dir"]:
            jb += self._btn(j, "observe")
            jb += (
                '<p class="mut small">observe reconciles the receipt — '
                "it can replay a frozen submission; it is an explicit "
                "action, never part of a page view. <code>factory "
                "done</code> stays on the worker CLI: its checkout/"
                "receipt deletion is not serialized against "
                "coordinator rework.</p>"
            )

        dbrows = "".join(
            f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>"
            for k, v in j.items()
            if v not in (None, "")
        )
        body = (
            f"<a href='/'>&larr; overview</a>{head}{snap_html}"
            f"{run_html}{jb}"
            f"<h2>db row</h2><dl class='kv'>{dbrows}</dl>"
        )
        self._html(f"job {j['submission_key']}", body)

    def _logtail(self, job_id: int, shown_run: str) -> None:
        j = self.d.job(job_id)
        rid = ""
        if j and j["job_dir"]:
            # Fresh read, not the cached snapshot: the log must be the
            # run the page just showed, or nothing — never another run's.
            snap = self.d.job_snapshot(j["job_dir"], fresh=True)
            rid = (snap.get("receipt") or {}).get("runId") or j["run_id"] or ""
        if shown_run and shown_run != rid:
            text = f"run id changed ({shown_run} → {rid or 'none'}) — reload the page"
        elif not rid:
            text = "no run id"
        else:
            try:
                out = self.d.logs_tail(rid)
                # Split on \n only — splitlines() also breaks on \x85,
                # \x0b-\x0c, \x1c-\x1e and \u2028-\u2029, which are valid
                # unescaped characters inside a JSON string and would
                # chop one NDJSON record into fragment rows.
                text = "\n".join(out.split("\n")[-LOG_TAIL:]) or "(empty)"
            except (FactoryError, TransientError) as e:
                text = f"zeroshot logs: {e}"
        self._send(text.encode(), ctype="text/plain; charset=utf-8")

    def _actions(self) -> None:
        rows = "".join(
            f"<tr><td><a href='/action/{a.seq}'>#{a.seq}</a></td>"
            f"<td>{esc(a.label)}</td>"
            f"<td>{badge(a.status)}</td>"
            f"<td class='mut'>{esc(a.started)}</td></tr>"
            for a in self.d.actions.history
        )
        self._html(
            "actions",
            "<h2>action history</h2><table>"
            "<tr><th>#</th><th>action</th><th>status</th>"
            "<th>started</th></tr>" + rows + "</table>"
            "<p class='mut small'>coordinator-owned verbs (tick, "
            "poll, flush, rework) are deliberately not offered — "
            "the running coordinator serializes those mutations "
            "and owns outbox comments and job transitions.</p>",
        )

    def _action_status(self, seq: int) -> None:
        a = self.d.actions.get(seq)
        if not a:
            self._html("action", "<p>no such action</p>", status=404)
            return
        body = (
            f"<h2>action #{a.seq} — {esc(a.label)} {badge(a.status)}</h2>"
            f"<pre>{esc(a.command)}</pre>"
            f"<pre>{esc(a.output)}</pre>"
            f"<p class='mut'>started {esc(a.started)} · "
            f"ended {esc(a.ended)}</p><a href='/'>overview</a>"
        )
        if a.status in ("queued", "running"):
            self._html(f"action {seq}", body, refresh=3)
        else:
            # A manual resume forks lineage — say so on the result page.
            extra = ""
            if a.label.startswith("resume") and a.status == "done":
                rid = factory_job.extract_run_id(a.output)
                if rid:
                    extra = (
                        f'<div class="notice">successor run id: '
                        f"<b>{esc(rid)}</b> — the coordinator does not "
                        "follow resume lineage; rebind the job "
                        "deliberately (docs/coordinator.md).</div>"
                    )
            self._html(f"action {seq}", extra + body)

    def _enqueue_form(self) -> None:
        body = f"""<h2>enqueue an issue</h2>
<form method="post" action="/action">
<input type="hidden" name="nonce" value="{self.d.nonce}">
<input type="hidden" name="action" value="enqueue">
<input type="text" name="issue_url" size="60"
 placeholder="https://github.com/{esc(self.d.cfg.allowed_repo or "OWNER/REPO")}/issues/N">
<button type="submit">Enqueue</button></form>
<p class="mut small">The coordinator will claim it on its next tick
(equivalent to the factory:ready label).</p>"""
        self._html("enqueue", body)

    # -------------------------------------------------------------- POST --
    def _hidden(self, **fields) -> str:
        fields["nonce"] = self.d.nonce
        return "".join(
            f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
            for k, v in fields.items()
        )

    def _btn(self, j, action: str, danger: bool = False, **fields) -> str:
        cls = ' class="danger"' if danger else ""
        return (
            f"<form class='inline' method='post' action='/action'>"
            f"{self._hidden(job_id=j['id'], action=action, **fields)}"
            f"<button type='submit'{cls}>{action}</button></form>"
        )

    def do_POST(self) -> None:
        u = urlparse(self.path)
        if u.path != "/action":
            self._html("404", "<p>not found</p>", status=404)
            return
        length = min(int(self.headers.get("Content-Length") or 0), 1 << 20)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        if form.get("nonce") != self.d.nonce:
            self._html("forbidden", "<div class='err'>bad nonce</div>", status=403)
            return
        try:
            if form.get("confirmed"):
                pending = self.d.confirm_take(form.get("confirm_id") or "")
                if pending is None:
                    raise ValueError(
                        "confirmation expired or already used — confirm again"
                    )
                # Targets come from the stored preview, never from the
                # client's POST — confirm_id is the only thing it sends.
                label, command, fn, _ = build_action(
                    self.d, pending["fields"], pending["resolved"]
                )
                a = self.d.actions.submit(Action(label, command, fn))
                self._redirect(f"/action/{a.seq}")
                return
            fields = {
                k: form[k]
                for k in ("action", "job_id", "checkpoint", "issue_url")
                if k in form
            }
            label, command, fn, resolved = build_action(self.d, fields, None)
            token = self.d.confirm_issue({"fields": fields, "resolved": resolved})
            self._html(
                "confirm",
                confirm_page(
                    label, command, {"confirm_id": token, "nonce": self.d.nonce}
                ),
            )
        except (ValueError, FactoryError) as e:
            self._html("rejected", f'<div class="err">{esc(e)}</div>', status=400)


def peek_run_id(d: Dash, j: dict, fresh: bool = False) -> str:
    """Receipt runId if bound, else the coordinator row, else "" — no
    drift check; used where "" is a valid expectation."""
    rrid = ""
    if j.get("job_dir"):
        snap = d.job_snapshot(j["job_dir"], fresh=fresh)
        rrid = (snap.get("receipt") or {}).get("runId") or ""
    return rrid or j.get("run_id") or ""


def resolved_run_id(d: Dash, j: dict, fresh: bool = False) -> str:
    """Same rule as the job page: receipt runId is worker truth, the
    coordinator row is the fallback, disagreement is drift and blocks."""
    rrid = ""
    if j.get("job_dir"):
        snap = d.job_snapshot(j["job_dir"], fresh=fresh)
        rrid = (snap.get("receipt") or {}).get("runId") or ""
    drid = j.get("run_id") or ""
    if rrid and drid and rrid != drid:
        raise ValueError(
            f"run id drift: worker receipt {rrid} vs coordinator "
            f"{drid} — resolve the drift first"
        )
    rid = rrid or drid
    if not rid:
        raise ValueError("job has no run id")
    return rid


def build_action(
    d: Dash, fields: dict, stored: dict | None
) -> tuple[str, str, object, dict]:
    """(label, shown command, thunk, resolved targets).

    Preview (stored=None) resolves job_dir/run_id/checkpoint into
    `resolved`, which confirm_issue stores server-side. A confirmed call
    replays with the stored fields and re-resolves each target FRESH
    (uncached); a mismatch means the state moved underneath the preview
    and the action is rejected as stale. Mutation checks never use the
    20s snapshot cache.
    """
    action = fields.get("action") or ""
    job_id = int(fields.get("job_id") or 0)
    j = d.job(job_id) if job_id else None
    resolved: dict[str, str] = {}

    def bind(name: str, val: str) -> str:
        if stored is not None and stored.get(name) != val:
            raise ValueError(
                f"stale: {name} changed ({stored.get(name)!r} → "
                f"{val!r}) — confirm again"
            )
        resolved[name] = val
        return val

    if action in ("stop", "observe"):
        if not j or not j["job_dir"]:
            raise ValueError(f"{action}: no such job or no job_dir")
        jd = bind("job_dir", j["job_dir"])
        key = j["submission_key"]
        if action == "observe":
            cmd = f"factory observe {jd}  # reconciles; may replay a frozen submission"

            def run() -> str:
                fj = d.job(job_id) or {}
                if fj.get("job_dir") != jd:
                    raise FactoryError(
                        f"stale: job_dir changed ({jd} → {fj.get('job_dir')})"
                    )
                return d.runner.factory(d.cfg.driver_dir, "observe", jd, timeout=300)

            return (f"observe {key}", cmd, run, resolved)
        # stop resolves its run from the receipt INSIDE the verb —
        # --expect-run makes that same receipt snapshot the guard, so a
        # re-bound receipt refuses rather than hitting the wrong run.
        expected = bind("run_id", peek_run_id(d, j, fresh=stored is not None))
        if not expected:
            raise ValueError(
                f"{action}: job has no confirmed run id — nothing to "
                "guard; refusing to send an empty --expect-run"
            )
        cmd = f"factory {action} {jd} --expect-run={expected}"

        def run() -> str:
            fj = d.job(job_id) or {}
            if fj.get("job_dir") != jd:
                raise FactoryError(
                    f"stale: job_dir changed ({jd} → {fj.get('job_dir')})"
                )
            return d.runner.factory(
                d.cfg.driver_dir, action, jd, f"--expect-run={expected}", timeout=300
            )

        return (f"{action} {key}", cmd, run, resolved)

    if action == "resume":
        if not j or not j["job_dir"]:
            raise ValueError("resume: no such job or no job_dir")
        cp = (fields.get("checkpoint") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", cp):
            raise ValueError("resume: checkpoint id required")
        rid = bind("run_id", resolved_run_id(d, j, fresh=stored is not None))
        bind("job_dir", j["job_dir"])
        bind("checkpoint", cp)
        arg = d.runner._arg
        cmd = (
            f"zeroshot resume {rid} --from-checkpoint {cp} --discard-workspace-changes"
        )

        def run() -> str:
            fj = d.job(job_id) or {}
            if fj.get("job_dir") != j["job_dir"]:
                raise FactoryError("stale: job_dir changed")
            # Both bindings, fresh: the coordinator row can drift after
            # confirmation while the receipt stays put — the documented
            # drift rule refuses either way.
            if resolved_run_id(d, fj, fresh=True) != rid:
                raise FactoryError(f"stale: run id changed from {rid}")
            return d.runner.ssh(
                d.guarded_remote(
                    j["job_dir"],
                    rid,
                    f"exec zeroshot resume {arg(rid)} "
                    f"--from-checkpoint {arg(cp)} "
                    "--discard-workspace-changes",
                ),
                timeout=300,
            )

        return (f"resume {j['submission_key']}", cmd, run, resolved)

    if action == "enqueue":
        url = (fields.get("issue_url") or "").strip()
        m = ISSUE_URL_RE.match(url)
        if not m:
            raise ValueError("issue URL must be https://github.com/OWNER/REPO/issues/N")
        if d.cfg.allowed_repo and f"{m.group(1)}/{m.group(2)}" != d.cfg.allowed_repo:
            raise ValueError(
                f"repo {m.group(1)}/{m.group(2)} is not the allowlisted "
                f"{d.cfg.allowed_repo}"
            )
        return (
            "enqueue " + url,
            f"coordinator.py enqueue {url}",
            lambda: d.control_verb("enqueue", url),
            resolved,
        )

    raise ValueError(
        f"unknown action {action!r} — not offered by the "
        "dashboard (tick/poll/flush/rework belong to the "
        "coordinator; done stays on the worker CLI)"
    )


# -------------------------------------------------------------------- main --


def main() -> int:
    cfg = Config.from_env()
    env = os.environ
    host = env.get("FACTORY_DASHBOARD_HOST", "127.0.0.1")
    port = int(env.get("FACTORY_DASHBOARD_PORT", "7878"))

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.dash = Dash(cfg)  # type: ignore[attr-defined]
    print(
        f"factory dashboard on http://{host}:{port}  "
        f"(db {cfg.db_path}, worker {cfg.worker})",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
