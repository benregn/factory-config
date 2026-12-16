# Factory dashboard (control VM)

A simple web overview of the factory: what every job is doing, a
read-only worker snapshot plus zeroshot run detail behind it, and the
operator actions (`stop`, `done`, `observe`, `zeroshot resume`,
`enqueue`) as confirm-then-run buttons.

`factory/dashboard/` and its support modules use only the Python standard
library. It reads `coordinator.db` **read-only**,
reaches the worker through the same one-ssh-argv path the coordinator
uses, and never writes the DB, never puts issue text on a command line.

## Run

```sh
cd ~/factory-control/factory-config
devenv --profile control shell -- python3 -m factory.dashboard.dashboard
# factory dashboard on http://127.0.0.1:7878 (db ..., worker ...)

# from your laptop:
ssh -L 7878:localhost:7878 <control-vm>
# open http://localhost:7878
```

Loopback-only by default, so no auth layer: anyone who can `ssh -L` to the
control VM already has operator access. Do not bind `0.0.0.0` without
adding auth — the actions mutate real state.

## What it shows

- **Health strip** — coordinator unit state (`systemctl --user
  is-active`), worker ssh reachability, worker token freshness
  (`token_pushed_at` vs `TOKEN_REFRESH_SECONDS`), pending outbox comments.
- **Activity** — the coordinator's own log, mirrored line-for-line into
  an `events` table it appends to (bounded to the newest 2000): intake
  summaries, claim decisions, and job transitions, newest first, with
  runs of identical lines (idle polls) collapsed to ×N. The page reads
  the whole retained table before collapsing, so a long idle run can't
  hide earlier decisions. This is the same text
  `journalctl --user -u factory-coordinator` shows — durable and
  queryable instead of journal-scraped.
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

  The log tail is shaped server-side by `factory/dashboard/logpipe.py`
  and served as one HTML fragment: component rows — timestamp, level
  badge, target, message — plus the verbatim raw tail in a hidden
  `<pre>`. A `record.message` that holds JSON (whole-message,
  double-encoded quoted JSON, or a JSON span inside prose) collapses
  into a pretty-printed `<details>` block; noise lines (stderr noise,
  summary text) render as plain rows, and a cutoff renders as its own
  warning row. Checkboxes filter levels, and a raw toggle swaps back to
  the verbatim tail. The browser inserts the fragment as HTML, so the
  panel relies on the dashboard's server-side `esc()` discipline for
  worker-controlled strings rather than being injection-proof by
  `textContent` construction; that escaping is pinned by test.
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
itself: `stop` takes `--expect-run=RUN`, which compares the previewed
run id against the same receipt snapshot the verb then acts on — no
check-then-act gap. `resume` (no such zeroshot flag) keeps the closest
approximation, a shell guard re-reading `receipt.json` in the same ssh
call, plus a dequeue-time recheck of both bindings so a coordinator-row
drift after confirmation kills the queued action. The result page shows
the verb's stdout/stderr.

| Button   | Runs                                                                    |
| -------- | ----------------------------------------------------------------------- |
| Resume   | `zeroshot resume RUN --from-checkpoint CP --discard-workspace-changes`  |
| Stop     | `factory stop JOB_DIR --expect-run=RUN` (worker)                        |
| Observe  | `factory observe JOB_DIR` (worker — reconciles, may replay)             |
| Enqueue  | `python3 -m factory.control.coordinator enqueue ISSUE_URL` (allowlisted repo only) |

Guarded stop (`--expect-run`) also judges the result by the stopped run's
own `zeroshot status` and **skips the receipt reconcile** — a receipt the
coordinator may have re-bound mid-stop is left to the coordinator's
status passes, so a swapped binding can't produce a borrowed "success".

**Deliberately absent**: `tick`, `poll`, `flush`, `rework` — those
mutations belong to the running coordinator: it serializes them and owns
the outbox comments and the `reworking` transition. A second process
issuing them could duplicate comments or start a run the coordinator
never tracked. **`done` is absent for a different reason**: it's a
worker verb, but its sweep deletes the *shared* checkout and job dir
after its entry check, and nothing serializes that against coordinator
rework re-binding the same receipt and reusing the checkout mid-sweep.
Until sweep and rework share a per-job lock or run through the same
owner, `factory done` stays on the worker CLI.

**Resume caveat**: a manual resume forks lineage — the successor gets a
*new* run id and the coordinator does not follow it
(`docs/coordinator.md` § Failure & recovery). The result page surfaces
the successor id; rebinding the receipt + job row stays a deliberate
manual step.

## systemd unit

`bootstrap-control.sh` writes `~/.config/systemd/user/factory-dashboard.service`
next to the coordinator unit. Both are enabled and started only with `--start`,
after the bootstrap checks pass. The generated unit uses the detected devenv
path and the control profile. `update-vms.sh` restarts the dashboard on deploy
when its unit exists.

The dashboard reads the same env file as the coordinator, so after
editing `~/.config/factory-control/env` restart both units:
`systemctl --user restart factory-coordinator factory-dashboard`.

## Environment

Reads the same `FACTORY_CONTROL_*` keys as the coordinator (the env file
fills unset vars), plus:

| Key                          | Default     | Meaning                    |
| ---------------------------- | ----------- | -------------------------- |
| `FACTORY_DASHBOARD_HOST`     | `127.0.0.1` | bind address               |
| `FACTORY_DASHBOARD_PORT`     | `7878`      | bind port                  |
| `FACTORY_DASHBOARD_REFRESH`  | `15`        | overview auto-refresh (s)  |
| `FACTORY_DASHBOARD_LOG_TIMEOUT` | `10`     | `zeroshot logs` window (s) |
| `FACTORY_DASHBOARD_COORDINATOR` | unset — verbs run as `-m factory.control.coordinator` | script override run for `enqueue` |
