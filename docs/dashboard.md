# Factory dashboard (control VM)

A simple web overview of the factory: what every job is doing, the live
`factory.job/v1` contract and zeroshot run detail behind it, and the
operator actions (`stop`, `done`, `rework`, `zeroshot resume`,
`enqueue`, `tick`, `poll`, `flush`) as confirm-then-run buttons.

`dashboard/dashboard.py` is one stdlib-only file — same discipline as
`coordinator.py`/`factory_job.py`. It reads `coordinator.db` **read-only**,
reaches the worker through the same one-ssh-argv path the coordinator uses,
and never writes the DB, never puts issue text on a command line.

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
- **Job page** — the `factory observe` contract (phase, runId,
  deliveryHead, deadline, terminal verdict, PR, error, uncertainty[]),
  `zeroshot status` phase + lineage, a tail of `zeroshot logs`, the
  checkpoint list, and the raw DB row. Observe results cache ~20 s;
  `?refresh=1` forces a fresh reconcile.
- **Orphan runs** — `zeroshot list` entries no job row references
  (leftovers from manual experiments).

## Actions

Every mutation is a POST with a per-process nonce, a confirm page showing
the exact command, and a serialized single-worker action queue — at most
one verb in flight, ever. The result page shows the verb's stdout/stderr.

| Button      | Runs                                                        |
| ----------- | ----------------------------------------------------------- |
| Resume      | `zeroshot resume RUN --from-checkpoint CP --discard-workspace-changes` |
| Stop        | `factory stop JOB_DIR` (worker)                              |
| Done        | `factory done JOB_DIR` (worker; self-gating)                |
| Rework      | `factory rework JOB_DIR` (worker; awaiting-review only)     |
| Enqueue     | `coordinator.py enqueue ISSUE_URL` (allowlisted repo only)  |
| tick/poll/flush | `coordinator.py <verb>` on `/actions`                  |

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
| `FACTORY_DASHBOARD_COORDINATOR` | `coordinator/coordinator.py` beside `dashboard/` | script run for control verbs |
