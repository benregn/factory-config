# Factory coordinator operations (control VM)

Runbook for the small control VM that owns durable intake and
reconciliation. It claims stage-labeled issues, drives the worker VM
through the audited `factory` verbs over SSH, and keeps one updatable
status comment per job. The person is still the outer loop: label the
issue, answer the planning agent's questions in comments, review the PR,
merge by hand. The coordinator never invokes `zeroshot` directly and
never puts issue text into a command line.

Labels are the whole control surface, exactly one per issue:

| Label | Meaning |
| --- | --- |
| `factory:scope` | Comment-driven scoping turns refine the issue body (what/why/acceptance). |
| `factory:plan` | A first automatic planning turn drafts the implementation plan; comments revise it. The plan lives under the final `## Implementation plan` heading of the issue body. |
| `factory:ready` | The implementation pipeline, unchanged: implement → verify → PR → rework → merge. |

An issue may skip stages by starting at a later label. Only the person
advances stages — the agent may *advise* a swap in its comments but never
flips a label. No stage label parks the job (no turns, no compute); several
stage labels make the issue ambiguous — the job parks and, if the same set
persists a few minutes, earns exactly one conflict comment.

Prereqs: `bootstrap-control.sh` has run once (Nix, devenv, roots,
factory-config checkout, App key, env file, worker ssh key, linger,
systemd unit, `profiles.control` prebuild), and the worker VM is
bootstrapped per `docs/operations.md`.

## Bootstrap guide

**You supply**

| Item | Flag |
| --- | --- |
| Small Linux VM (~1 vCPU, ~10 GB disk), ssh access | — |
| Allowlisted repo `OWNER/REPO` | `--repo` (required) |
| Worker VM ssh target | `--worker` (required) |
| GitHub App id + installation id (from `docs/credentials.md`) | `--app-id`, `--installation-id` |
| App private key PEM | `--app-key` |
| Clone auth for the private repo: exe.dev github integration on the VM, **or** an installation token file | auto-detected, else `--token-file` |
| Optional: pinned rev, `--install-nix` if Nix absent, `--start` | `--rev`, `--install-nix`, `--start` |

**You run**

```sh
scp bootstrap-control.sh app.private-key.pem <control-vm>:~/
ssh <control-vm>    # Log in as the control service user; no agent forwarding
./bootstrap-control.sh --repo OWNER/REPO --worker factory-runner \
  --app-id N --installation-id M --app-key app.private-key.pem \
  [--token-file tok] [--install-nix] [--rev SHA]
```

`--app-key` is copied into `~/.config/factory-control/` and the env file
points there — you can remove the home-dir original afterward.

**Then**

1. Verify the worker host key via a trusted source and add it to the control
   user's `~/.ssh/known_hosts`. Bootstrap never seeds host keys from the network.
   From a machine with exe.dev account access, register the control VM's public
   key for just the worker VM:

   ```sh
   ssh <control-vm> 'cat ~/.ssh/factory-control.pub' |
     ssh exe.dev ssh-key add --vm=<worker-vm-name>
   ```

2. Review `~/.config/factory-control/env`. Bootstrap keeps existing settings;
   change them there as literal single-line `KEY=value` entries (no shell
   quoting or continuations). It leaves existing worker SSH aliases alone;
   edit `~/.ssh/config` if one needs a different host or identity.
3. Rerun with `--start` to enable linger and start both services after the
   profile build, service entrypoint syntax checks, worker SSH probe, and
   control-role GitHub App mint succeed.
   Without `--start`, the script writes the units but leaves activation and
   boot enablement unchanged. Watch `journalctl --user -fu factory-coordinator`.
   Reach the dashboard via `ssh -L 7878:localhost:7878 <control-vm>`
   (`docs/dashboard.md`).
4. Smoke: run `python3 -m factory.control.coordinator list` inside the control profile (see below).

Bootstrap does not grant Nix daemon trust or edit system SSH configuration.
If the control profile needs a binary cache, ask the VM administrator to
configure its substituter and signing key. `--install-nix` verifies the pinned
installer before running it.

Reruns refuse dirty checkouts and refuse to overwrite ignored files. A branch
or tag is fetched from `origin` for that run; a stale local ref is not a
fallback. Use `origin/<branch>` or `refs/tags/<tag>` to disambiguate names.
An already present full commit SHA can be used offline. On an active VM,
choose a maintenance window: a rerun can update the checkout without
restarting or stopping existing services. Use a fresh `--token-file` for
GitHub HTTPS fetches as needed, or configure durable access separately.

On VMs bootstrapped with the old script, verify previously seeded SSH host keys
before relying on them. Review any old `trusted-users` changes with the VM
administrator. Remove the old checkout-local `credential.https://github.com.helper`
and empty `credential.helper` settings if they point to the old bootstrap setup,
then delete its `~/.config/factory-control/clone-credential-helper` and expired
`~/.local/state/factory-control/secrets/github-token`.

## Topology

|             | control VM (`factory-control`)                | worker VM (`factory-runner`)            |
| ----------- | --------------------------------------------- | --------------------------------------- |
| Runs        | `python3 -m factory.control.coordinator loop` (systemd user service)  | `factory` verbs, only when ssh'd        |
| Holds       | coordinator DB, App **private key**, env file | minted hourly App tokens, job checkouts |
| Never holds | job checkouts, run state                      | the App private key                     |

## Where things live

| Path                                                 | Contents                                                   |
| ---------------------------------------------------- | ---------------------------------------------------------- |
| `~/factory-control/factory-config/`                  | Control's clone of this repo, pinned rev.                  |
| `~/.config/factory-control/env`                      | Coordinator configuration (`systemd EnvironmentFile`).     |
| `~/.config/factory-control/app.private-key.pem`      | GitHub App private key, 0600.                              |
| `~/.local/state/factory-control/coordinator.db`      | Jobs, comment outbox (SQLite WAL).                         |
| `~/.ssh/factory-control{,.pub}`                      | Dedicated worker keypair; `Host` block in `~/.ssh/config`. |
| `~/.config/systemd/user/factory-coordinator.service` | The coordinator unit.                                      |
| `~/.config/systemd/user/factory-dashboard.service`   | The dashboard unit (`docs/dashboard.md`).                  |

On the **worker** side (reached only over ssh): `~/factory-work/_driver`
is the long-lived staging checkout — never a job workspace, never swept.
Job checkouts `~/factory-work/<REPO>-issue-N-aM` and receipts
`~/.local/state/factory/jobs/<job>/receipt.json` are the worker's truth;
the coordinator reads them, never the reverse.

The read channel is the versioned machine contract: the coordinator calls
`factory observe <job-dir>` (implemented by `factory.worker.job`, the
same module `factory status|stop|done` delegate to — `bin/factory` keeps
environment entry and bootstrap). `observe` performs the exact reconcile
`status` does — a `submitting` receipt replays the frozen `zeroshot.argv0`,
deduplicated by submission key — then emits `factory.job/v1` JSON:
`phase`, the actual `submissionKey`, `runId`, `workspace`, `deliveryHead`
(the exact PR head, frozen or derived per the executor version),
`deadline`, `terminal{status,note,ok}`, the `pr` receipt, `error`, and a
structured `uncertainty[]` list (`submit-outcome-unknown`,
`meta-unreadable`, `observation-failed`, `receipt-inconsistent`,
`resume-lineage`). A nonzero exit means no job could be observed at all —
uncertainty otherwise travels in-band, and control persists the resolved
fields (`runId`, `deliveryHead`, `deadline`, …) onto its job row rather
than re-deriving them from executor output.

## Service lifecycle

```sh
systemctl --user start  factory-coordinator.service
systemctl --user status factory-coordinator.service
systemctl --user stop   factory-coordinator.service
journalctl  --user -fu  factory-coordinator.service
```

The unit runs
`devenv --profile control shell -- python3 -m factory.control.coordinator loop`
with `EnvironmentFile=~/.config/factory-control/env` and
`Restart=always`. Linger (`loginctl show-user "$USER" -p Linger` → `yes`)
keeps it alive across logout; bootstrap sets it.

Every log line is also mirrored into the `events` table in
`coordinator.db` (newest 2000 kept) — that's what the dashboard's
**activity** section renders, so the journal remains the authoritative
stream and the DB is a best-effort copy.

Start order matters on first boot: review the env file **before**
`start` — the service mints and pushes a token on its first job.

## Configuration (`~/.config/factory-control/env`)

Plain `KEY=value`, merge-preserved across bootstrap re-runs. Required:

| Key                                              | Meaning                                                             |
| ------------------------------------------------ | ------------------------------------------------------------------- |
| `FACTORY_ALLOWED_REPO`                           | `OWNER/REPO` — the only repository the poller and `enqueue` accept. |
| `FACTORY_CONTROL_WORKER`                         | ssh alias of the worker VM (see `~/.ssh/config`).                   |
| `FACTORY_APP_ID` / `FACTORY_APP_INSTALLATION_ID` | GitHub App identifiers for minting.                                 |
| `FACTORY_APP_KEY`                                | Path to the App private key (control-side only).                    |

Optional overrides (defaults in parentheses):

| Key                                 | Default                                                           |
| ----------------------------------- | ----------------------------------------------------------------- |
| `FACTORY_CONTROL_DRIVER`            | `~/factory-work/_driver` (worker-side staging checkout)           |
| `FACTORY_CONTROL_WORK_ROOT`         | `~/factory-work`                                                  |
| `FACTORY_CONTROL_WORKER_STATE`      | `~/.local/state/factory`                                          |
| `FACTORY_CONTROL_DB`                | `$FACTORY_CONTROL_STATE/coordinator.db`                           |
| `FACTORY_CONTROL_READY_LABEL`       | `factory:ready`                                                   |
| `FACTORY_CONTROL_POLL_SECONDS`      | `60`                                                              |
| `FACTORY_CONTROL_TICK_SECONDS`      | `30`                                                              |
| `FACTORY_CONTROL_DEADLINE_MINUTES`  | `240` — runaway guard only; tokens refresh mid-run, so the 1h token lifetime does not bound runs. Propagated into `factory run` (frozen into `meta.json`) — control is authoritative, the worker default never wins |
| `FACTORY_CONTROL_TOKEN_REFRESH_SECONDS` | `2400` — re-mint+push the worker token file while a job RUNNINGs |
| `FACTORY_CONTROL_STOP_RETRY_SECONDS` | `300` — re-issue `factory stop` on a STOPPING job after this long |
| `FACTORY_CONTROL_MAX_RUNNING`       | `3` — in-flight jobs admitted at once; worker locking is job-scoped (see Admission below) |
| `FACTORY_CONTROL_PR_FEEDBACK`       | `1` — `0`/`false` disables the feedback → rework loop entirely    |
| `FACTORY_CONTROL_MAX_REWORK`        | `3` — rework rounds per job, then `needs-decision`                |
| `FACTORY_CONTROL_REWORK_SUBMIT_SECONDS` | `600` — `reworking` with no new run id after this long → `needs-decision` |
| `FACTORY_CONTROL_GH_TOKEN`          | preseeded control-side token (proxy/dev mode; else minted lazily) |
| `FACTORY_CONTROL_{GH,SSH,DEVENV,MINT}_BIN` | `gh` / `ssh` / `~/.nix-profile/bin/devenv` / `contrib/mint-app-token.sh` |
| `FACTORY_CONTROL_SCOPE_LABEL`       | `factory:scope`                                                   |
| `FACTORY_CONTROL_PLAN_LABEL`        | `factory:plan`                                                    |
| `FACTORY_CONTROL_MAX_TURN_FAILURES` | `3` — consecutive turn failures before `needs-decision`           |
| `FACTORY_CONTROL_TURN_DEADLINE_MINUTES` | `60` — a turn exceeding this is stopped and counted a failure  |
| `FACTORY_CONTROL_TURN_FAST_SECONDS` | `10` — comment poll cadence inside a hot conversation window      |
| `FACTORY_CONTROL_TURN_HOT_SECONDS`  | `300` — how long after the latest comment the window stays hot    |
| `FACTORY_CONTROL_STAGE_CONFLICT_SECONDS` | `300` — an ambiguous label set must persist this long before its one conflict comment |

After editing the env file: `systemctl --user restart factory-coordinator
factory-dashboard` (the dashboard reads the same `EnvironmentFile`).

## Intake

**Stage labels** — the poller (every `POLL_SECONDS`) scans all three stage
labels and merges per issue; an issue's own label set — not the list it
surfaced in — decides. Zero stage labels park a tracked job (no turns, no
compute: an in-flight turn is stopped, and comments arriving while parked
digest on resume). Several stage labels park it too, tracked per distinct
set — one conflict comment if the same set persists beyond
`STAGE_CONFLICT_SECONDS`, never repeated while the set is unchanged, so a
manual flip's momentary two-label state never produces one. Exactly one
label evaluates its stage:

- `factory:scope` / `factory:plan` — the row enters `scoping`/`planning`
  (or stays — a label swap between the two moves it). Cheap conversation
  is the whole point, so the dependency gate never applies and an empty
  body is fine — scoping exists to build one. A terminal row behind a
  still-labeled issue simply starts a fresh attempt: turns are cheap
  conversation and the label is an explicit ask. An issue closed with the
  label still on cancels the row (and stops any in-flight turn), like any
  other job.
- `factory:ready` — the implementation path below. A row still in a
  planning stage *advances*: the same row transitions to `queued` (the
  empty-body and blocked-by gates apply exactly as for first sightings),
  an in-flight turn retires conclusively (see **Retirement** below — the
  implementation claims only once the turn is confirmed terminal), and
  the implementation ladder runs untouched.

**Label path** — apply `factory:ready` to an open issue in the
allowlisted repo. The poller (every `POLL_SECONDS`) claims it:

- Body present → queued job (first attempt), one status comment.
- Empty body → `needs-decision` row + one comment. Fill in the body and
  it re-queues on the next content change; nothing else retries it.
- Blocked issue → `blocked` outcome, no job. GitHub's native
  "blocked by" dependencies are fetched in one batched query per poll
  (page size 50 covers the platform's dependency cap; a truncated tail
  holds the issue as `#?` rather than guessing). Any OPEN blocker holds
  first sightings, closed-PR retries and needs-decision recoveries.
  Work in flight is never recalled for a dependency added after it
  started. When every blocker closes the issue queues on the next
  poll — each transition logs one line (`intake: #N blocked by #M` /
  `intake: #N unblocked`).
- Issue already tracked → skipped — except when the latest attempt ended
  `closed` (its PR was closed without merge). That is the "start over"
  signal: the still-open, still-labeled issue re-queues as the next
  attempt, edited body or not (`factory run` re-fetches the issue at
  submit, so edits made while the retry stages still reach the run). The
  retry holds one poll cycle after the close — unlabel or close the
  issue inside that window to decline it; once queued it can't be
  recalled. Other terminal states (`failed`, `cancelled`, `merged`)
  never auto-retry — a failure may be deterministic — use `enqueue`
  for those.

Each poll also logs one summary line — `intake: N labeled — M queued,
…` or `intake: no labeled issues` — so the journal always answers
"did it see pending work".

**Manual path** — inside the control profile:

```sh
cd ~/factory-control/factory-config
devenv --profile control shell -- \
  python3 -m factory.control.coordinator enqueue https://github.com/OWNER/REPO/issues/N
devenv --profile control shell -- \
  python3 -m factory.control.coordinator enqueue <url> --attempt 2   # explicit retry
```

## Operator commands

Run from `~/factory-control/factory-config` inside `devenv --profile
control shell --` (or without the wrapper if the tools are on PATH).
CLI verbs load `~/.config/factory-control/env` for unset variables, so
manual commands see the same configuration as the service (real env
wins; `FACTORY_CONTROL_ENV` overrides the file path):

All verbs run as `python3 -m factory.control.coordinator <verb>` from the checkout.

| Command                | Does                                                                                |
| ---------------------- | ----------------------------------------------------------------------------------- |
| `list`  | Job table: state, attempt, key, PR.                                                 |
| `tick`  | One full reconciliation pass (poll→claim→advance→reconcile→deadlines→review→flush). |
| `poll`  | One intake poll, ignoring the interval.                                             |
| `flush`  | Post pending outbox comments now.                                                   |
| `loop`  | Tick forever — what the unit runs.                                                  |
| `init`  | Create DB/schema (bootstrap's smoke does this implicitly).                          |

Direct DB inspection: `sqlite3 ~/.local/state/factory-control/coordinator.db
'select * from jobs;'` — the `sqlite3` CLI is in the control profile.

## Job states

`queued → claimed → preparing → running → verified → publishing →
awaiting-review → merged`. Planning states: `scoping`, `planning` (the
turn lifecycle below), `parked` (no stage label, or several — resumes
when exactly one returns). Side states: `reworking` (rework submitted,
new run id not yet bound), `stopping` (stop requested, confirmation
pending — slot held), `closed` (PR closed without merge — re-queues as
the next attempt while the issue stays open and labeled), `failed`,
`cancelled`, and `needs-decision` (one comment, never retried).

**Admission** — `claimed` is the only reservation: there is no lock row.
`claim_queued` admits queued jobs FIFO while fewer than `MAX_RUNNING`
jobs sit in *in-flight* states (`claimed`, `preparing`, `running`,
`stopping`, `reworking` — anything that holds or is about to hold a
live run) plus rows holding a live planning turn. Turns admit *ahead* of
queued implementation — a scoping conversation must not starve behind
implementation runs that take hours. Worker locking is job-scoped, so distinct jobs genuinely run
concurrently: `$job/run.lock` serializes run/rework/done verbs per job,
a `ws-<hash>` lock plus the live-job workspace check keeps two runs off
one checkout, and a short `submit` mutex serializes the shared zeroshot
connection/submission window. Locks are mkdir-atomic dirs keyed by
holder pid — a killed verb's lock reads dead on the next acquire and
gets swept, never jamming admission. Every non-empty queue logs one
decision line — `claim: admitted all N queued — X/Y slots in use`,
`claim: admitted N of Q queued — …; waiting: …`, or `claim: nothing
admitted — X/Y slots in use; waiting: …` — except that an unchanged
waiting set at a full cap stays quiet (steady-state, not per-tick). Rework
dispatches are not admission-gated — a rework continues an
already-open PR — so a burst can briefly exceed `MAX_RUNNING`.

Awaiting-review watches the PR *and* its feedback: `MERGED`/`CLOSED` →
`factory done`; `OPEN` with new authorized review activity →
`factory rework` (below); `OPEN` otherwise → holds. `reworking` returns
to `running` the moment a new run id binds in the receipt, and the job
re-climbs the normal ladder back to `awaiting-review`.

When a PR is first discovered `OPEN`, the comment also notes any other
open factory PR on the repo sharing a touched path
(`overlaps #N: path, …; merge order matters`) — advisory only; it never
blocks, and a failed lookup quietly produces the plain comment.

## Planning turns (scoping / planning)

The planning stages are *conversations*, not runs: short stateless batch
turns on the worker, one per feedback batch, driven entirely by labels and
comments. A turn is a custom single-node zeroshot graph
(`runtime/factory-turn.graph.json` + the stage skill) whose agent reads the
frozen issue body, the frozen comment thread and a read-only copy of the
repository, and returns a typed `{body, comment}` output.

**Read-only is enforced, not instructed.** The runtime restricts pi to
`--tools read,grep,find,ls` — bash, edit and write are never even declared
to the model — and loads `resources/extensions/turn-guard.ts`, which
independently blocks any write-capable tool call and confines every
read-family path to the workspace copy (realpath-checked, symlink escapes
included), so worker credential files stay unreachable even though pi's
read tool itself is not path-confined. The workspace copy carries no
`.git` credentials (the checkout sync uses inline credential config only),
the submission environment strips every GitHub authority variable, and
application is control-side only — a hallucinating or injected turn can at
worst propose. The residual channel is the agent's own typed output: it is
the designed egress, reviewed by the person on the issue — there is nothing
sensitive within read reach to leak through it. (Verified live against pi:
write tools blocked with and without the `--tools` selection, workspace-
external reads blocked, in-workspace reads working. Zeroshot injects its
typed-output tool at session level, which the CLI tool selection does not
filter — the typed contract is unaffected.)

**Triggers.** Entering a stage dispatches its first turn immediately —
tracked per stage (`turn_stages_done` on the row), because the comment
cursor is shared across stages: a row re-labeled from scoping to planning
owes planning its initial turn even though scoping already committed the
cursor. Re-entering a stage the row already completed does not re-fire —
nothing new exists to digest; any fresh authorized comment still triggers.

Afterwards exactly one thing dispatches a turn: a NEW comment from an
authorized human author (`OWNER`/`MEMBER`/`COLLABORATOR`, never a bot) —
the agent's own replies and drive-by comments never do. One turn is in
flight per issue at a time; comments arriving mid-turn batch into the next
dispatch, oldest first. Comment polling is responsive: while the latest
comment (whoever the author) is younger than `TURN_HOT_SECONDS`, the poll
runs every `TURN_FAST_SECONDS`, otherwise once a tick — worst-case latency
is one tick, hot conversations turn around in seconds. Turns admit ahead of
queued implementation within the same `MAX_RUNNING` bound.

**Freeze discipline.** At dispatch the coordinator re-fetches the issue and
the thread, freezes everything into a `factory.turn-input/v1` document
(issue, thread, the batch's comment ids), persists it on the job row
*before* the worker effect, and hands it over ssh **stdin** — issue text
never enters a command line anywhere. The worker refreshes the shared
read-only planning checkout (`$FACTORY_WORK_ROOT/_planning`, reset to the
remote default branch, credentials inline and never persisted), renders the
brief worker-side, and submits detached with the same receipt discipline as
implementation runs: frozen `zeroshot.argv0` before submit, a lost reply
reconciled by replay (the executor dedups by submission key), a lost
dispatch redriven control-side with the byte-identical stored freeze.

**Application.** When the turn ends terminal-success with a usable typed
output, the coordinator — never the agent — applies it. Validation answers
for the turn's *frozen* stage, not the row's current one (a label swap
mid-turn must not impose the new stage's contract on the old stage's
output). A planning-stage body revision is enforced append-only: the
frozen scoped bytes byte-for-byte, then whitespace, then the
`## Implementation plan` section — anything else is rejected before any
side effect and counted a turn failure, because silently rewriting the
reviewed scope is data loss. A non-empty `body` then PATCHes the issue
body **verbatim** (byte-preservation is the point of the prefix contract);
a non-empty `comment` posts as its own new issue comment through the
durable outbox (kind `turn`, deduped by turn key — each is a distinct
conversation entry and never collapses into the status comment). Empty
fields are no-ops, and both empty is a valid quiet turn. Only then does
the durable cursor commit: the batch is digested exactly once.

Turn comments carry a hidden deterministic marker
(`<!-- factory-turn:<key> -->`). The POST and the local `posted_at` commit
are separate effects, so before posting, the flush reconciles the remote
thread for the marker: finding it proves the comment already landed (a
crash or lost response mid-commit) and suppresses the duplicate — the
local dedup alone cannot see remote effects. Application is still not
atomic, but every step converges without duplicating visible output.

**Retirement.** Parking, cancellation, promotion and the deadline all end
a turn the same way — conclusively. `turn_stopping` marks the row durably,
the worker verb first reconciles uncertain submissions by key (an unbound
run id is not proof nothing admitted) and force-stops whatever exists, and
the observe loop re-confirms every pass: only a terminal/failed/absent
verdict releases the submission key, the freeze and — with them — the
worker slot. Output finishing mid-retirement is dropped by design (the row
already moved on; the uncommitted cursor means nothing is lost). Failure
strikes never land on retiring turns, so a dying planning turn cannot
drag an implementation row into `needs-decision`. A resuming stage or a
promoted implementation waits out the confirmation rather than overlapping
the abandoned run — `claim_queued` skips rows still holding a turn key, and
the key counts against `MAX_RUNNING` on every row, including its own.

**Failures.** A crashed/failed/stopped turn, a terminal success without
usable output, an over-deadline turn, and a dispatch refusal each count one
consecutive failure; success resets the count. Below
`MAX_TURN_FAILURES` the batch redetects and redispatches fresh; at the
bound the job lands in `needs-decision` with one comment — the exact shape
other factory failures take — and the content digest freezes at what
failed, so only a human edit re-enters the stage (never a self-loop).

**Advisory, never authority.** Turn agents may say a stage looks settled
and advise the label swap in their comment — text only. Labels move when
the person moves them.

## Review feedback → rework

`--pr` ends the run at technical readiness, so human review essentially
always lands after handoff. Each tick, an `awaiting-review` job fetches
the PR's reviews, inline review comments, and issue comments
(100/page each), and counts items newer than the committed cursor that
are **authorized** (`author_association` ∈ OWNER/MEMBER/COLLABORATOR,
excluding bots — the App's own replies must not self-trigger) and
**actionable** (bare APPROVED reviews don't count — approval is the
human's merge signal, not work). The first sighting baselines silently:
everything already on the PR belongs to the run that delivered it.

Authorized new items dispatch `factory rework JOB_DIR` on the worker —
a fresh run on the same checkout, branch, and PR (delivery rediscovers
the open PR; nothing new is created). The dispatch hands the worker the
authorized batch ids (`FACTORY_REWORK_FEEDBACK`): the worker freezes
the full feedback fetch as evidence but digests only the batch into the
run's task, so one authorized comment cannot turn unrelated,
unauthorized comments into agent instructions (a manual rework with no
batch applies the same authorization rule). The worker verb refuses
when the prior receipt isn't provably terminal, the bound run's resume
lineage has a live or unaccounted-for member (the same chain walk
`done` applies — a resumed successor may still own the checkout), the
checkout is dirty or diverged from `origin/<branch>`, or no single open
PR exists on the delivery branch. Inside the rework run, zeroshot
delivery's `consider` loop owns dispositions, replies ("addressed in
<sha>"), and thread resolution — the worker model is explicitly told
not to touch conversations.

Dedup is cursor-based: `feedback_cursor` commits only when the new run
id binds (`reworking` → `running`), so a crash or lost ssh ack between
dispatch and bind re-detects and re-dispatches the same batch — and the
worker's live-receipt refusal resolves the race anyway (the refusal
probe binds whatever actually landed). `MAX_REWORK` rounds per job,
then `needs-decision`.

## Failure & recovery semantics

| Situation                                 | Behavior                                                                                                                    |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Service restart / `kill -9`               | Reconciles from DB + worker receipts; no job is resubmitted. `run` is only invoked while `receipt.json` is provably absent. |
| Lost submit reply (ssh died during `run`) | Receipt reads `submitting`; the `observe`/`status` reconcile replays the frozen `zeroshot.argv0` — zeroshot dedups by submission key, so at most one run exists. Never a second `run` invocation. |
| Deadline exceeded (RUNNING)               | `factory stop` → `stopping` + one escalation comment, slot held. Reconcile owns it: terminal receipt → `failed` (deadline context kept); still live → `factory stop` re-issued every `STOP_RETRY_SECONDS`. A stop request is never treated as a stop confirmation. |
| Worker unreachable                        | `TransientError` → job stays put, retried next tick. ssh exit 255 (transport failure) counts as unreachable — the remote verb may have run. |
| Token expiry mid-run                      | Re-mint on control + push `secrets/github-token` every `TOKEN_REFRESH_SECONDS`. App-mode submits bind `ZEROSHOT_GITHUB_TOKEN_FILE` (no static `GH_TOKEN`, no `github` connection): the delivery adapter re-opens the file per issuance, so pushes land on a live run. Runs may exceed one hour. |
| Merged/closed PR                          | `factory done` (self-gating — open PRs are never swept) → `merged` or `closed`. |
| Linked PR from another attempt            | PR ownership is the `deliveryHead` the observation contract serves — `meta.deliveryHead` frozen at submit (zeroshot ≥16: the checked-out branch), else the managed `zeroshot/v2-<sha256(run_id)[:20]>` fallback (≤15). Discovery binds only that head; `factory done` verifies the same before sweeping, and refuses when no head can be named. |
| Manually resumed run (`zeroshot resume`)  | The successor gets a new run id and shares the workspace; rebind the receipt/coordinator row to it deliberately (the coordinator doesn't follow lineage on its own). At sweep time `done` walks the whole chain via `zeroshot list` (`resumedFrom`/`successorRunId` closure — every descendant names its predecessor) and proceeds only when all lineage runs are terminal; a live or unaccounted-for member refuses (`--force` overrides). Under zeroshot ≥16 the delivery head is the checked-out branch, so PR ownership verifies exactly like a normal job. |
| Rework dispatch lost (ssh died mid-verb)  | `TransientError` → the batch cursor stays uncommitted; next tick re-detects and re-dispatches. If the first call did land a run, the retry hits the worker's live-receipt refusal — the refusal probe observes the new run id and binds it. Never two runs over one checkout. |
| `rework` refuses (guard tripped)          | Not a failure — the refusal is the dedup/guard. Deferred and retried; 5 persistent refusals → `needs-decision` + comment. |
| `reworking` but no run binds              | `REWORK_SUBMIT_SECONDS` with no new run id → `needs-decision` + comment; inspect the job dir on the worker. |
| Rework round dies before binding a run    | The new round's receipt has no runId, but `done` recovers the previous delivery identity from the runs ledger — the open-PR guard still verifies the delivered PR and refuses while it is open. |
| Rework round bound (`MAX_REWORK`)         | `needs-decision` + comment — a human resolves the review. |
| meta.json unreadable at submit            | `TransientError` → advance defers; the RUNNING transition never invents workspace/deadline fallbacks. |
| Ineligible labeled issue                  | one `needs-decision` comment; never retried.                                                                                |

Every worker effect is one ssh argv carrying a quoted remote command;
tokens travel only on ssh stdin. No secret reaches the DB, logs,
comments, or argv.

## Updating

`./update-vms.sh` deploys in the right order — worker first (new worker
verbs are backward-compatible for an old coordinator, not the reverse),
then control:

```sh
# full deploy: push factory-config, bump the target repo's
# software-factory pin, pull the worker driver, restart the coordinator
./update-vms.sh --control factory-operator.exe.xyz \
                --worker factory-runner.exe.xyz \
                --push --bump ~/projects/sound-shelf

# or hosts via env: FACTORY_CONTROL_HOST / FACTORY_WORKER_HOST
# --dry-run prints the plan without contacting Git remotes or VMs
# --rev pins the control checkout to a detached commit
```

Before publishing, the script checks that the worker can fast-forward
`_driver` to its configured upstream. The worker updates and evaluates its
factory profile before control restarts. It checks that `devenv.lock` still
has the fetched `software-factory` revision after evaluation. Updating the
driver alone will not pick up new factory code unless that upstream pin
changed.
`--bump` requires a clean tracked target checkout at its upstream tip. It
runs `devenv update software-factory`, commits only `devenv.lock`, and pushes
to that upstream. When updating the worker, the script checks that the
fetched driver contains the resulting pin before changing the checkout.

The control clone normally fast-forwards to the fetched `origin/main` commit
and restarts the coordinator and, if installed, the dashboard. The coordinator
unit must use the selected checkout as its `WorkingDirectory`. A dashboard
that points elsewhere is left running as-is, with a warning. The script
refuses dirty VM checkouts, except for ordinary modifications to the worker
lockfile, which it discards after a successful fetch and fast-forward check.
Use `--skip-control` or `--skip-worker` to deploy only one VM. `--push`
explicitly permits publishing local factory-config HEAD to `origin/main`;
without it, a normal control deployment requires HEAD to be published already.

Run only one deployment at a time. A later failure does not roll back commits,
pushes, or checkout updates that succeeded earlier. If worker profile evaluation
fails, fix it before retrying; the coordinator has not restarted. If the
coordinator fails to start, the script prints its recent journal. Dashboard
failures are warnings. Run `./update-vms.sh --help` for all overrides.

## Smoke checks

```sh
# service up, ticking
journalctl --user -u factory-coordinator.service -n 20   # "coordinator: tick every 30s …"

# ssh path to worker
ssh -o BatchMode=yes <worker> 'cd ~/factory-work/_driver && \
  ~/.nix-profile/bin/devenv --profile factory shell factory doctor'

# intake without a label (dry): manual enqueue of a closed issue, then
devenv --profile control shell -- python3 -m factory.control.coordinator list
```

## Deliberately absent (phase fence)

No webhooks, no orchestrator/LLM triage, no multi-worker scheduling, no
auto-merge, no dashboard, no budgets, no VM provisioning. One control
service, one worker, bounded concurrency. See spec `04-coordinator.md`
§7.
