# Factory dashboard (control VM)

A simple web overview of the factory: what every job is doing, a
read-only worker snapshot plus zeroshot run detail behind it, and the
operator actions (`stop`, `done`, `observe`, `zeroshot resume`,
`enqueue`) as confirm-then-run buttons.

`dashboard/dashboard.py` is one stdlib-only file — same discipline as
`coordinator.py`/`factory_job.py`. It reads `coordinator.db` **read-only**,
reaches the worker through the same one-ssh-argv path the coordinator
uses, and never writes the DB, never puts issue text on a command line.

## Run

```sh
cd ~/factory-control/factory-config
devenv --profile control shell -- python3 dashboard/dashboard.py
# factory dashboard on http://127.0.0.1:8787 (db ..., worker ...)

# from your laptop:
ssh -L 8787:localhost:8787 <control-vm>
# open http://localhost:8787
```

Loopback-only by default, so no auth layer: anyone who can `ssh -L` to the
control VM already has operator access. Do not bind `0.0.0.0` without
adding auth — the actions mutate real state.

## What it shows

- **Health strip** — coordinator unit state (`systemctl --user
  is-active`), worker ssh reachability, worker token freshness
  (`token_pushed_at` vs `TOKEN_REFRESH_SECONDS`), pending outbox comments.
- **Job table** — grouped `needs decision / in flight / awaiting review /
  finished`: state badge, issue + PR links, run id, deadline countdown,
  fail reason, last update.
- **Job page** — a *read-only* worker snapshot (`cat` of `receipt.json` +
  `meta.json`: receipt state/runId/submissionKey, featureBranch,
  deliveryHead, workspace), `zeroshot status` phase + lineage, a
  timeout-bounded tail of `zeroshot logs` (the verb follows the live
  stream on zeroshot 16, so the remote command is wrapped in
  `timeout -k` — a still-running run yields its partial tail labeled
  "cut off … (still live)" instead of nothing, including when the
  producer ignores TERM and is KILLed at the grace deadline), the
  checkpoint list, and the raw DB row. Snapshots cache ~20 s;
  `?refresh=1` forces a fresh read.
- **Orphan runs** — `zeroshot list` entries no job row references
  (leftovers from manual experiments).

**GETs are strictly read-only.** `factory observe` reconciles receipts and
can replay a frozen submission — a page refresh must never start work, so
observe is only reachable as an explicit action (below), and reconciliation
stays the coordinator's job.

**Run id selection** — one resolved run id drives the whole job page
(status, logs, checkpoints, resume): the worker receipt's `runId` is the
truth for a bound run, the coordinator row's `run_id` the fallback. If
both exist and disagree — e.g. mid-rework — the page shows the drift and
**disables resume** rather than letting you act on a run you aren't
looking at. The log fetch carries the page's resolved id and refuses a
mismatch (fresh, uncached check), so a re-bound receipt can't put another
run's logs under the status you're reading.

**Link safety** — only `http(s)` URLs from worker output or the DB are
rendered as links; any other scheme (e.g. `javascript:`) renders as plain
text, so a hostile worker value can't execute script in the dashboard
origin.

## Actions

Every mutation is a POST with a per-process nonce, a confirm page showing
the exact command **bound to the resolved target** (`job_dir` / `run_id` /
`checkpoint`), and a serialized single-worker action queue — at most one
verb in flight, ever. The confirm token is **server-issued, opaque and
single-use** — it expires after 5 minutes, and a confirmed POST carries
nothing else: targets come from the stored preview, re-resolved uncached
and rejected as stale on any drift, so client-supplied fields can never
steer the action. Worker verbs carry the expectation *into* the verb
itself: `stop`/`done` take `--expect-run=RUN`, which compares the
previewed run id against the same receipt snapshot the verb then acts
on — no check-then-act gap. `resume` (no such zeroshot flag) keeps the
closest approximation, a shell guard re-reading `receipt.json` in the
same ssh call, plus a dequeue-time recheck of both bindings so a
coordinator-row drift after confirmation kills the queued action. The
result page shows the verb's stdout/stderr.

| Button   | Runs                                                                    |
| -------- | ----------------------------------------------------------------------- |
| Resume   | `zeroshot resume RUN --from-checkpoint CP --discard-workspace-changes`  |
| Stop     | `factory stop JOB_DIR --expect-run=RUN` (worker)                        |
| Done     | `factory done JOB_DIR --expect-run=RUN` (worker; self-gating)           |
| Observe  | `factory observe JOB_DIR` (worker — reconciles, may replay)             |
| Enqueue  | `coordinator.py enqueue ISSUE_URL` (allowlisted repo only)              |

**Deliberately absent**: `tick`, `poll`, `flush`, `rework`. Those mutations
belong to the running coordinator — it serializes them and owns the
outbox comments and the `reworking` transition. A second process issuing
them could duplicate comments or start a run the coordinator never
tracked, so the dashboard leaves them to `systemctl`/the CLI.

**Resume caveat**: a manual resume forks lineage — the successor gets a
*new* run id and the coordinator does not follow it
(`docs/coordinator.md` § Failure & recovery). The result page surfaces
the successor id; rebinding the receipt + job row stays a deliberate
manual step.

## systemd unit

```ini
# ~/.config/systemd/user/factory-dashboard.service
[Unit]
Description=factory dashboard

[Service]
EnvironmentFile=%h/.config/factory-control/env
WorkingDirectory=%h/factory-control/factory-config
ExecStart=%h/.nix-profile/bin/devenv --profile control shell -- python3 dashboard/dashboard.py
Restart=always

[Install]
WantedBy=default.target
```

## Environment

Reads the same `FACTORY_CONTROL_*` keys as the coordinator (the env file
fills unset vars), plus:

| Key                          | Default     | Meaning                    |
| ---------------------------- | ----------- | -------------------------- |
| `FACTORY_DASHBOARD_HOST`     | `127.0.0.1` | bind address               |
| `FACTORY_DASHBOARD_PORT`     | `8787`      | bind port                  |
| `FACTORY_DASHBOARD_REFRESH`  | `15`        | overview auto-refresh (s)  |
| `FACTORY_DASHBOARD_LOG_TIMEOUT` | `10`     | `zeroshot logs` window (s) |
| `FACTORY_DASHBOARD_COORDINATOR` | `coordinator/coordinator.py` beside `dashboard/` | script run for `enqueue` |
