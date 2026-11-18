#!/usr/bin/env python3
"""dashboard.py — factory ops dashboard (control VM).

One stdlib-only file, same discipline as coordinator/coordinator.py and
libexec/factory_job.py. Runs inside `devenv --profile control shell` on the
control VM, next to the coordinator:

    python3 dashboard/dashboard.py            # 127.0.0.1:8787
    ssh -L 8787:localhost:8787 <control-vm>   # reach it from a laptop

Reads
-----
- The coordinator's SQLite DB, opened READ-ONLY (mode=ro) — the `jobs` and
  `outbox` tables already carry every field the overview needs.
- The worker through coordinator.Runner's one-ssh-argv path: `factory
  observe JOB_DIR` for the live factory.job/v1 contract, and `zeroshot
  status|list|logs|checkpoints` for run detail. Observations are cached
  briefly so a page load never hammers ssh.
- Local health: the coordinator systemd unit and the worker ssh probe.

Actions
-------
Every mutation goes through the same audited verbs a human operator would
run — worker verbs over ssh (stop / done / rework / zeroshot resume), and
control verbs as subprocesses of the real coordinator.py (enqueue / tick /
poll / flush). The dashboard never writes coordinator.db and never puts
issue text on a command line. Actions are POST-only, carry a per-process
CSRF nonce, pass through a server-side confirm step that shows the exact
command, and run serialized on a single worker thread — at most one
mutation in flight, ever.

Manual resume caveat (also shown in the UI): `zeroshot resume` produces a
NEW run id and the coordinator does not follow lineage. The dashboard
surfaces the successor id and marks the job "rebind needed"; rebinding the
receipt + job row stays a deliberate manual step (docs/coordinator.md).

Environment: the same FACTORY_CONTROL_* keys the coordinator reads
(~/.config/factory-control/env fills unset vars), plus:

    FACTORY_DASHBOARD_HOST      bind address (127.0.0.1)
    FACTORY_DASHBOARD_PORT      bind port (8787)
    FACTORY_DASHBOARD_REFRESH   overview auto-refresh seconds (15)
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
from urllib.parse import parse_qs, urlparse

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
sys.path.insert(0, str(_REPO / "coordinator"))
sys.path.insert(0, str(_REPO / "libexec"))

import factory_job  # noqa: E402  extract_run_id, parse_iso, utcnow
from coordinator import (  # noqa: E402
    Config, FactoryError, Runner, TransientError, ISSUE_URL_RE)

CONTRACT = "factory.job/v1"
COORDINATOR_PY = Path(os.environ.get(
    "FACTORY_DASHBOARD_COORDINATOR",
    str(_REPO / "coordinator" / "coordinator.py")))

# States that hold (or are about to hold) a live run — mirrors the
# coordinator's in-flight set for admission, minus `claimed`.
IN_FLIGHT = {"preparing", "running", "stopping", "reworking"}
TERMINALISH = {"verified", "publishing", "awaiting-review", "failed",
               "needs-decision", "merged", "closed", "cancelled"}

OBSERVE_TTL = 20          # seconds an observe result is reused
PROBE_TTL = 30            # worker ssh probe cache
RUNS_TTL = 60             # `zeroshot list` cache for the orphan section
ACTION_LIMIT = 50         # action history kept in memory
LOG_TAIL = 200            # `zeroshot logs` lines shown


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

    def tool(self, cwd: str, tool: str, *args: str,
             timeout: int | None = None) -> str:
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
        self.command = command       # human-readable, shown on the page
        self.fn = fn                 # () -> str output
        self.status = "queued"       # queued|running|done|failed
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
        self.refresh_seconds = int(
            os.environ.get("FACTORY_DASHBOARD_REFRESH", "15"))

    # -- coordinator.db, read-only: WAL lets us read beside the live service.
    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            f"file:{self.cfg.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def jobs(self) -> list[dict]:
        try:
            with self.db() as c:
                return [dict(r) for r in c.execute(
                    "SELECT * FROM jobs ORDER BY id").fetchall()]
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
                r = c.execute("SELECT * FROM jobs WHERE id = ?",
                              (job_id,)).fetchone()
                return dict(r) if r else None
        except sqlite3.Error:
            return None

    # -- worker observation --------------------------------------------
    def observe(self, job_dir: str, fresh: bool = False) -> dict:
        key = f"obs:{job_dir}"
        if not fresh:
            hit = self.cache.get(key, OBSERVE_TTL)
            if hit is not None:
                return hit
        try:
            out = self.runner.factory(
                self.cfg.driver_dir, "observe", job_dir, timeout=60)
            obs = json.loads(out)
            if obs.get("contract") != CONTRACT:
                obs = {"_error": f"unexpected contract {obs.get('contract')!r}"}
        except (FactoryError, TransientError) as e:
            obs = {"_error": str(e)}
        except json.JSONDecodeError as e:
            obs = {"_error": f"observe unparsable: {e}"}
        self.cache.put(key, obs)
        return obs

    def ztool(self, *args: str, timeout: int = 30) -> str:
        return self.runner.tool(
            self.cfg.driver_dir, "zeroshot", *args, timeout=timeout)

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
                ["systemctl", "--user", "is-active",
                 "factory-coordinator.service"],
                capture_output=True, text=True, timeout=10)
            return p.stdout.strip() or f"rc={p.returncode}"
        except (OSError, subprocess.TimeoutExpired):
            return "n/a"

    # -- control-side verbs: the real coordinator.py, same as the CLI.
    def control_verb(self, verb: str, *args: str,
                     timeout: int = 300) -> str:
        p = subprocess.run(
            [sys.executable, str(COORDINATOR_PY), verb, *args],
            capture_output=True, text=True, timeout=timeout)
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
"""


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def badge(state: str) -> str:
    return f'<span class="badge st-{esc(state)}">{esc(state)}</span>'


def page(title: str, body: str, refresh: int = 0) -> bytes:
    meta = (f'<meta http-equiv="refresh" content="{refresh}">'
            if refresh else "")
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{esc(title)} · factory</title>{meta}
<style>{CSS}</style></head><body><main>
<div class="hdr"><h1>factory</h1><nav>
<a href="/">overview</a><a href="/actions">actions</a>
<a href="/enqueue">enqueue</a></nav></div>
{body}</main></body></html>""".encode()


def confirm_page(action_label: str, command: str,
                 hidden: dict[str, str]) -> str:
    hiddens = "".join(
        f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
        for k, v in hidden.items())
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

    def _send(self, body: bytes, status: int = 200,
              ctype: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, title: str, body: str, status: int = 200,
              refresh: int = 0) -> None:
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
                self._job(int(m.group(1)),
                          fresh="refresh" in parse_qs(u.query))
            elif m := re.fullmatch(r"/job/(\d+)/log", u.path):
                self._logtail(int(m.group(1)))
            elif u.path == "/actions":
                self._actions()
            elif u.path == "/enqueue":
                self._enqueue_form()
            elif m := re.fullmatch(r"/action/(\d+)", u.path):
                self._action_status(int(m.group(1)))
            else:
                self._html("404", "<p>not found</p>", status=404)
        except Exception as e:
            self._html("error", f'<div class="err">{esc(e)!r}</div>',
                       status=500)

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
            token = (f'<span class="{"good" if ok else "bad"}">'
                     f'{"fresh" if ok else "STALE"} '
                     f'({ago(iso_z(max(pushed)))})</span>')
        health = (
            f"<div><b>coordinator</b> {esc(unit)}</div>"
            f"<div><b>worker</b> {esc(probe)}</div>"
            f"<div><b>worker token</b> {token}</div>"
            f"<div><b>outbox</b> {d.outbox_pending()} pending</div>")

        def row(j) -> str:
            issue = (f'<a href="{esc(j["issue_url"])}">'
                     f'#{j["issue_number"]}</a> a{j["attempt"]}')
            pr = (f'<a href="{esc(j["pr_url"])}">#{j["pr_number"]}</a>'
                  if j["pr_number"] else "")
            runid = (j["run_id"] or "")[:8]
            return (f"<tr><td><a href='/job/{j['id']}'>"
                    f"{esc(j['submission_key'])}</a></td>"
                    f"<td>{issue}</td><td>{badge(j['state'])}</td>"
                    f"<td class='mut'>{esc(runid)}</td><td>{pr}</td>"
                    f"<td>{deadline_cell(j['deadline_at'])}</td>"
                    f"<td class='mut small'>{esc(j['fail_reason'] or '')}</td>"
                    f"<td class='mut'>{ago(j['updated_at'])}</td></tr>")

        groups = [
            ("needs decision", lambda j: j["state"] == "needs-decision"),
            ("in flight", lambda j: j["state"] in IN_FLIGHT or
                j["state"] in ("claimed", "queued")),
            ("awaiting review", lambda j: j["state"] ==
                "awaiting-review"),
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
                + "".join(row(j) for j in rows) + "</table>")
        if not jobs:
            sections.append(
                '<div class="notice">no jobs — is '
                f'{esc(d.cfg.db_path)} the right coordinator.db? '
                "Enqueue one via <a href='/enqueue'>enqueue</a>.</div>")

        # Orphan zeroshot runs (no job row references them).
        orphan = ""
        table = d.run_table()
        if table is None:
            orphan = ('<h2>zeroshot runs</h2><div class="err">'
                      "zeroshot list unavailable (worker down?)</div>")
        else:
            known = {j["run_id"] for j in jobs if j["run_id"]}
            runs = [r for r in table.get("runs", [])
                    if isinstance(r, dict) and r.get("runId") not in known]
            if runs:
                lis = "".join(
                    f"<tr><td class='mut'>{esc(r.get('runId'))}</td>"
                    f"<td>{esc((r.get('status') or {}).get('phase') or r.get('phase') or '')}</td></tr>"
                    for r in runs[:20])
                orphan = (f"<h2>zeroshot runs not bound to a job "
                          f"({len(runs)})</h2><table>{lis}</table>")

        body = (f'<div class="health">{health}</div>'
                + "".join(sections) + orphan)
        self._html("overview", body, refresh=d.refresh_seconds)

    def _job(self, job_id: int, fresh: bool = False) -> None:
        d = self.d
        j = d.job(job_id)
        if not j:
            self._html("job", "<p>no such job</p>", status=404)
            return
        head = (f"<h2><a href='{esc(j['issue_url'])}'>"
                f"{esc(j['repo'])}#{j['issue_number']}</a> · "
                f"attempt {j['attempt']} · {badge(j['state'])}</h2>")

        obs_html = ""
        obs: dict = {}
        if j["job_dir"]:
            obs = d.observe(j["job_dir"], fresh=fresh)
            if "_error" in obs:
                obs_html = f'<div class="err">observe: {esc(obs["_error"])}</div>'
            else:
                rows = []
                for k in ("phase", "runId", "submissionKey", "deliveryHead",
                          "workspace", "deadline", "note"):
                    if obs.get(k):
                        rows.append((k, esc(obs[k])))
                if obs.get("terminal"):
                    t = obs["terminal"]
                    cls = "good" if t.get("ok") else "bad"
                    rows.append(("terminal",
                                 f'<span class="{cls}">{esc(t.get("status"))}'
                                 f'</span> {esc(t.get("note") or "")}'))
                if obs.get("pr") and obs["pr"].get("url"):
                    p = obs["pr"]
                    rows.append(("pr", f'<a href="{esc(p["url"])}">'
                                 f'{esc(p["url"])}</a> '
                                 f'{esc(p.get("state") or "")}'))
                if obs.get("error"):
                    rows.append(("error",
                                 f'<span class="bad">{esc(obs["error"].get("message"))}</span>'))
                obs_html = ("<dl class='kv'>"
                            + "".join(f"<dt>{k}</dt><dd>{v}</dd>"
                                      for k, v in rows) + "</dl>")
                for u in obs.get("uncertainty") or []:
                    obs_html += (f'<div class="notice">uncertainty: '
                                 f'{esc(u.get("kind"))} — '
                                 f'{esc(u.get("message"))}</div>')
            obs_html = (f"<h2>contract "
                        f"<a class='btn small' href='/job/{job_id}?refresh=1'>"
                        "refresh</a></h2>" + obs_html)
        else:
            obs_html = ('<div class="notice">no job_dir yet — '
                        "job has not staged on the worker</div>")

        # run detail
        run_html = ""
        run_id = obs.get("runId") or j["run_id"]
        if run_id:
            try:
                st = json.loads(d.ztool("status", run_id))
                phase = factory_job.extract_phase(st)
                term = factory_job.terminal_result(st)
                urls = factory_job.collect_urls(st)
                run_html += (f"<h2>run <span class='mut'>{esc(run_id)}</span>"
                             f"</h2><dl class='kv'>"
                             f"<dt>phase</dt><dd>{esc(phase or '?')}</dd>")
                if term is not None:
                    run_html += (f"<dt>terminal</dt><dd>"
                                 f"{esc(factory_job.term_text(term))}</dd>")
                lin = factory_job.get_lineage(st)
                if lin.get("resumedFrom") or lin.get("successorRunId"):
                    run_html += (f"<dt>lineage</dt><dd>"
                                 f"from {esc(lin.get('resumedFrom'))} → "
                                 f"{esc(lin.get('successorRunId'))}</dd>")
                for u in urls:
                    run_html += f"<dt>url</dt><dd><a href='{esc(u)}'>{esc(u)}</a></dd>"
                run_html += "</dl>"
            except (FactoryError, TransientError,
                    json.JSONDecodeError) as e:
                run_html += (f'<div class="err">zeroshot status: '
                             f'{esc(e)}</div>')

            # checkpoints for the resume form
            cps: list[str] = []
            try:
                data = json.loads(d.ztool("checkpoints", run_id))
                items = (data.get("checkpoints") if isinstance(data, dict)
                         else data)
                if isinstance(items, list):
                    cps = [str(c.get("id") or c.get("checkpointId") or c)
                           if isinstance(c, dict) else str(c)
                           for c in items]
            except (FactoryError, TransientError, json.JSONDecodeError):
                cps = []

            run_html += (f"<h2>logs</h2><pre id='log'>…</pre>"
                         f"<script>fetch('/job/{job_id}/log').then(r=>"
                         "r.text()).then(t=>{document.getElementById('log')"
                         ".textContent=t});</script>")

            # action forms
            run_html += "<h2>actions</h2>"
            if cps:
                opts = "".join(f"<option>{esc(c)}</option>" for c in cps)
                run_html += (
                    f"<form class='inline' method='post' action='/action'>"
                    f"{self._hidden(job_id=j['id'], action='resume')}"
                    f"<select name='checkpoint'>{opts}</select> "
                    f"<button type='submit'>Resume from checkpoint</button>"
                    f"</form>")
            else:
                run_html += (
                    f"<form class='inline' method='post' action='/action'>"
                    f"{self._hidden(job_id=j['id'], action='resume')}"
                    f"<input type='text' name='checkpoint' "
                    "placeholder='checkpoint id'> "
                    "<button type='submit'>Resume from checkpoint</button>"
                    "</form>")
            run_html += self._btn(j, "stop", danger=True)

        # job-level actions by state
        jb = ""
        if j["job_dir"] and j["state"] in TERMINALISH:
            jb += self._btn(j, "done")
        if j["job_dir"] and j["state"] == "awaiting-review":
            jb += self._btn(j, "rework")

        dbrows = "".join(
            f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>" for k, v in j.items()
            if v not in (None, ""))
        body = (f"<a href='/'>&larr; overview</a>{head}{obs_html}"
                f"{run_html}{jb}"
                f"<h2>db row</h2><dl class='kv'>{dbrows}</dl>")
        self._html(f"job {j['submission_key']}", body)

    def _logtail(self, job_id: int) -> None:
        j = self.d.job(job_id)
        run_id = (j or {}).get("run_id") or ""
        text = "no run id"
        if run_id:
            try:
                out = self.d.ztool("logs", run_id, timeout=60)
                text = "\n".join(out.splitlines()[-LOG_TAIL:]) or "(empty)"
            except (FactoryError, TransientError) as e:
                text = f"zeroshot logs: {e}"
        self._send(text.encode(), ctype="text/plain; charset=utf-8")

    def _actions(self) -> None:
        ops = "".join(
            f"<form class='inline' method='post' action='/action'>"
            f"{self._hidden(action=v)}"
            f"<button type='submit'>{v}</button></form>"
            for v in ("tick", "poll", "flush"))
        rows = "".join(
            f"<tr><td><a href='/action/{a.seq}'>#{a.seq}</a></td>"
            f"<td>{esc(a.label)}</td>"
            f"<td>{badge(a.status)}</td>"
            f"<td class='mut'>{esc(a.started)}</td></tr>"
            for a in self.d.actions.history)
        self._html("actions",
                   "<h2>coordinator ops</h2>" + ops +
                   "<p class='mut small'>one reconciliation pass / one "
                   "intake poll / post pending comments</p>"
                   "<h2>action history</h2><table>"
                   "<tr><th>#</th><th>action</th><th>status</th>"
                   "<th>started</th></tr>" + rows + "</table>")

    def _action_status(self, seq: int) -> None:
        a = self.d.actions.get(seq)
        if not a:
            self._html("action", "<p>no such action</p>", status=404)
            return
        body = (f"<h2>action #{a.seq} — {esc(a.label)} {badge(a.status)}</h2>"
                f"<pre>{esc(a.command)}</pre>"
                f"<pre>{esc(a.output)}</pre>"
                f"<p class='mut'>started {esc(a.started)} · "
                f"ended {esc(a.ended)}</p><a href='/'>overview</a>")
        if a.status in ("queued", "running"):
            self._html(f"action {seq}", body, refresh=3)
        else:
            # A manual resume forks lineage — say so on the result page.
            extra = ""
            if a.label.startswith("resume") and a.status == "done":
                rid = factory_job.extract_run_id(a.output)
                if rid:
                    extra = (f'<div class="notice">successor run id: '
                             f'<b>{esc(rid)}</b> — the coordinator does not '
                             "follow resume lineage; rebind the job "
                             "deliberately (docs/coordinator.md).</div>")
            self._html(f"action {seq}", extra + body)

    def _enqueue_form(self) -> None:
        body = f"""<h2>enqueue an issue</h2>
<form method="post" action="/action">
<input type="hidden" name="nonce" value="{self.d.nonce}">
<input type="hidden" name="action" value="enqueue">
<input type="text" name="issue_url" size="60"
 placeholder="https://github.com/{esc(self.d.cfg.allowed_repo or 'OWNER/REPO')}/issues/N">
<button type="submit">Enqueue</button></form>
<p class="mut small">The coordinator will claim it on its next tick
(equivalent to the factory:ready label).</p>"""
        self._html("enqueue", body)

    # -------------------------------------------------------------- POST --
    def _hidden(self, **fields) -> str:
        fields["nonce"] = self.d.nonce
        return "".join(
            f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
            for k, v in fields.items())

    def _btn(self, j, action: str, danger: bool = False,
             **fields) -> str:
        cls = ' class="danger"' if danger else ""
        return (f"<form class='inline' method='post' action='/action'>"
                f"{self._hidden(job_id=j['id'], action=action, **fields)}"
                f"<button type='submit'{cls}>{action}</button></form>")

    def do_POST(self) -> None:
        u = urlparse(self.path)
        if u.path != "/action":
            self._html("404", "<p>not found</p>", status=404)
            return
        length = min(int(self.headers.get("Content-Length") or 0), 1 << 20)
        form = {k: v[0] for k, v in
                parse_qs(self.rfile.read(length).decode()).items()}
        if form.get("nonce") != self.d.nonce:
            self._html("forbidden",
                       "<div class='err'>bad nonce</div>", status=403)
            return
        try:
            label, command, fn, hidden = self._build_action(form)
        except (ValueError, FactoryError) as e:
            self._html("rejected", f'<div class="err">{esc(e)}</div>',
                       status=400)
            return
        if not form.get("confirmed"):
            hidden["nonce"] = self.d.nonce
            self._html("confirm",
                       confirm_page(label, command, hidden))
            return
        a = self.d.actions.submit(Action(label, command, fn))
        self._redirect(f"/action/{a.seq}")

    def _build_action(self, form) -> tuple[str, str, object, dict]:
        """(label, shown command, thunk, fields to re-hide on confirm)."""
        d = self.d
        action = form.get("action") or ""
        job_id = int(form.get("job_id") or 0)
        j = d.job(job_id) if job_id else None
        hidden = {"action": action}
        if job_id:
            hidden["job_id"] = str(job_id)

        if action in ("stop", "done", "rework"):
            if not j or not j["job_dir"]:
                raise ValueError(f"{action}: no such job or no job_dir")
            jd = j["job_dir"]
            cmd = f"factory {action} {jd}"
            hidden["job_id"] = str(job_id)
            return (f"{action} {j['submission_key']}", cmd,
                    lambda: d.runner.factory(
                        d.cfg.driver_dir, action, jd, timeout=300),
                    hidden)

        if action == "resume":
            cp = (form.get("checkpoint") or "").strip()
            rid = (j or {}).get("run_id") or ""
            if not j or not rid:
                raise ValueError("resume: job has no run id")
            if not re.fullmatch(r"[A-Za-z0-9_.:-]+", cp):
                raise ValueError("resume: checkpoint id required")
            hidden["checkpoint"] = cp
            cmd = (f"zeroshot resume {rid} --from-checkpoint {cp} "
                   "--discard-workspace-changes")
            return (f"resume {j['submission_key']}", cmd,
                    lambda: d.ztool("resume", rid,
                                    "--from-checkpoint", cp,
                                    "--discard-workspace-changes",
                                    timeout=300),
                    hidden)

        if action == "enqueue":
            url = (form.get("issue_url") or "").strip()
            m = ISSUE_URL_RE.match(url)
            if not m:
                raise ValueError(
                    "issue URL must be https://github.com/OWNER/REPO/issues/N")
            if d.cfg.allowed_repo and f"{m.group(1)}/{m.group(2)}" != \
                    d.cfg.allowed_repo:
                raise ValueError(
                    f"repo {m.group(1)}/{m.group(2)} is not the allowlisted "
                    f"{d.cfg.allowed_repo}")
            hidden["issue_url"] = url
            return ("enqueue " + url,
                    f"coordinator.py enqueue {url}",
                    lambda: d.control_verb("enqueue", url),
                    hidden)

        if action in ("tick", "poll", "flush"):
            return (action, f"coordinator.py {action}",
                    lambda: d.control_verb(action), hidden)

        raise ValueError(f"unknown action {action!r}")


# -------------------------------------------------------------------- main --

def main() -> int:
    cfg = Config.from_env()
    env = os.environ
    host = env.get("FACTORY_DASHBOARD_HOST", "127.0.0.1")
    port = int(env.get("FACTORY_DASHBOARD_PORT", "8787"))

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.dash = Dash(cfg)  # type: ignore[attr-defined]
    print(f"factory dashboard on http://{host}:{port}  "
          f"(db {cfg.db_path}, worker {cfg.worker})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
