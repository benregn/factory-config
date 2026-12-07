#!/usr/bin/env python3
"""dashboard.py — factory ops dashboard (control VM).

Stdlib-only modules, same discipline as factory.control.coordinator and
factory.worker.job. Runs inside `devenv --profile control shell` on the
control VM, next to the coordinator:

    python3 -m factory.dashboard.dashboard    # 127.0.0.1:7878
    ssh -L 7878:localhost:7878 <control-vm>   # reach it from a laptop

Reads
-----
- The coordinator's SQLite DB, opened READ-ONLY (mode=ro) — the `jobs` and
  `outbox` tables carry the job state, `events` mirrors the coordinator's
  log for the activity section.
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

import contextlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from factory.control.config import Config
from factory.control.models import IN_FLIGHT_STATES
from factory.control.storage import EVENT_KEEP, Database
from factory.control.transport import FactoryError, Runner, TransientError
from factory.worker.job import extract_run_id

from . import worker_reads
from .actions import (
    Action,
    ActionQueue,
    ConfirmationStore,
    build_action,
)
from .job_view import job_detail
from .render import (
    badge,
    confirm_page,
    esc,
    page,
)

# Re-exported for tests and console users of the dashboard module.
from .render import link as link
from .render import utcnow as utcnow
from .views import overview

# Directory containing the factory package — put on the control-verb
# subprocess's PYTHONPATH so `-m factory.control.coordinator` imports no
# matter the caller's cwd.
_PACKAGE_PARENT = Path(__file__).resolve().parents[2]

# States that hold (or are about to hold) a live run — the coordinator's
# own in-flight set, including `claimed`: the worker token is pushed during
# claim, so a job parked in CLAIMED still carries a token_pushed_at stamp.
IN_FLIGHT = {s.value for s in IN_FLIGHT_STATES}

OBSERVE_TTL = 20  # seconds an observe result is reused
PROBE_TTL = 30  # worker ssh probe cache
RUNS_TTL = 60  # `zeroshot list` cache for the orphan section
LOG_TAIL = 200  # `zeroshot logs` lines shown
CONFIRM_SECONDS = 300  # a confirm page stays valid this long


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


# ------------------------------------------------------------------ model --


class Dash:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        # The storage read surface, mode=ro — WAL lets us read beside the
        # live writer. A missing/unopenable DB degrades to empty reads,
        # not a dead dashboard.
        try:
            self.db: Database | None = Database(cfg.db_path, readonly=True)
        except sqlite3.Error:
            self.db = None
        self.runner = DashRunner(cfg)
        self.cache = Cache()
        self.actions = ActionQueue()
        self.nonce = secrets.token_hex(16)
        self.refresh_seconds = int(os.environ.get("FACTORY_DASHBOARD_REFRESH", "15"))
        self.log_timeout = int(os.environ.get("FACTORY_DASHBOARD_LOG_TIMEOUT", "10"))
        # Server-issued confirmations: an opaque token maps to the fields
        # and resolved targets captured at preview time. Single-use —
        # confirm_take pops it whether or not the action proceeds.
        self._confirmations = ConfirmationStore(CONFIRM_SECONDS)

    def confirm_issue(self, pending: dict) -> str:
        return self._confirmations.issue(pending)

    def confirm_take(self, token: str) -> dict | None:
        return self._confirmations.take(token)

    # -- coordinator.db via the storage read surface (full rows as
    # dicts, mode=ro): WAL lets us read beside the live service.
    def _read(self, read, default):
        """One read or the empty default — a missing DB (None) or a
        transient read error degrades a page, it never kills it. A failed
        startup open retries here so a DB that appears later still serves."""
        if self.db is None:
            try:
                self.db = Database(self.cfg.db_path, readonly=True)
            except sqlite3.Error:
                return default
        try:
            return read(self.db)
        except sqlite3.Error:
            # The handle is suspect — drop it so the next read re-opens
            # (baseline reopened per call; a stale handle must not serve
            # defaults forever).
            self.db.close()
            self.db = None
            return default

    def jobs(self) -> list[dict]:
        return self._read(lambda db: db.all_jobs(), [])

    def outbox_pending(self) -> int:
        return self._read(lambda db: db.pending_outbox_count(), 0)

    def events(self, limit: int = EVENT_KEEP) -> list[dict]:
        """The coordinator's own log mirror, newest first. The bound is
        the table's retention: the view collapses AFTER this read, so a
        shorter window would hide earlier decisions behind idle repeats.
        The table is absent on a DB that predates it — empty, not an error."""
        return self._read(lambda db: db.recent_events(limit), [])

    def job(self, job_id: int) -> dict | None:
        return self._read(lambda db: db.job_row(job_id), None)

    # -- worker snapshot: READ-ONLY `cat` of the job's receipt + meta.
    # `factory observe` is deliberately NOT called on GETs — it reconciles
    # receipts and can replay a frozen submission; a page view must never
    # mutate. observe() below stays an explicit action.
    def job_snapshot(self, job_dir: str, fresh: bool = False) -> dict:
        return worker_reads.job_snapshot(
            self.runner, self.cache, OBSERVE_TTL, job_dir, fresh
        )

    # -- one job page's worth of worker reads: the snapshot first, then
    # the run it binds (status, then checkpoints). The page renders what
    # comes back; it never reads on its own.
    def job_detail_reads(self, j: dict, fresh: bool = False) -> worker_reads.JobDetail:
        return worker_reads.job_detail(
            self.runner, self.cache, OBSERVE_TTL, self.ztool, j, fresh
        )

    def observe(self, job_dir: str) -> str:
        return self.runner.factory(self.cfg.driver_dir, "observe", job_dir, timeout=60)

    def logs_tail(self, run_id: str, lines: int = LOG_TAIL) -> str:
        return worker_reads.logs_tail(
            self.runner, self.cfg, self.log_timeout, run_id, lines
        )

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
        except (
            FactoryError,
            TransientError,
            json.JSONDecodeError,
        ):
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
                check=False,
            )
            return p.stdout.strip() or f"rc={p.returncode}"
        except (
            OSError,
            subprocess.TimeoutExpired,
        ):
            return "n/a"

    # -- control-side verbs: the real coordinator.py, same as the CLI.
    def control_verb(self, verb: str, *args: str, timeout: int = 300) -> str:
        override = os.environ.get("FACTORY_DASHBOARD_COORDINATOR")
        env = None
        if override:
            cmd = [sys.executable, override, verb, *args]
        else:
            cmd = [sys.executable, "-m", "factory.control.coordinator", verb, *args]
            env = dict(os.environ)
            env["PYTHONPATH"] = str(_PACKAGE_PARENT) + (
                os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
            )
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        out = (p.stdout + p.stderr).strip()
        if p.returncode != 0:
            raise FactoryError(f"{verb} exited {p.returncode}: {out[:400]}")
        return out


# -------------------------------------------------------------- rendering --


# ------------------------------------------------------------------- app --


class Handler(BaseHTTPRequestHandler):
    server_version = "factory-dashboard/1"
    dash: Dash  # set on the server instance before serve

    def log_message(self, format, *args):  # keep stderr tidy like coordinator
        sys.stderr.write(f"dash {self.address_string()} {format % args}\n")

    # ----------------------------------------------------------- helpers --
    @property
    def d(self) -> Dash:
        return self.server.dash  # ty: ignore[missing-attribute]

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
        except Exception as e:  # noqa: BLE001 — handler boundary: report, don't die
            self._html("error", f'<div class="err">{esc(e)!r}</div>', status=500)

    def _overview(self) -> None:
        d = self.d
        body = overview(
            d.jobs(),
            d.coordinator_unit(),
            d.worker_probe(),
            d.outbox_pending,
            d.run_table,
            d.cfg.db_path,
            d.cfg.token_refresh_seconds,
            IN_FLIGHT,
            d.events,
        )
        self._html("overview", body, refresh=d.refresh_seconds)

    def _job(self, job_id: int, fresh: bool = False) -> None:
        d = self.d
        j = d.job(job_id)
        if not j:
            self._html("job", "<p>no such job</p>", status=404)
            return
        detail = d.job_detail_reads(j, fresh=fresh)
        body = job_detail(j, job_id, detail, d.nonce)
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
                rid = extract_run_id(a.output)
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


# -------------------------------------------------------------------- main --


def main() -> int:
    cfg = Config.from_env()
    env = os.environ
    host = env.get("FACTORY_DASHBOARD_HOST", "127.0.0.1")
    port = int(env.get("FACTORY_DASHBOARD_PORT", "7878"))

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.dash = Dash(cfg)  # ty: ignore[missing-attribute]
    print(
        f"factory dashboard on http://{host}:{port}  "
        f"(db {cfg.db_path}, worker {cfg.worker})",
        flush=True,
    )
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
