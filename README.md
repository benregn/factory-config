# factory-config

One reusable source input for the devenv software-factory MVP: pinned executor
tools, an opt-in `factory` devenv profile, the `factory` wrapper, the Pi
runtime template and audited agent resources, VM bootstrap, and this operations
guide. It contains **no secrets and nothing mutable**.

```
factory-config/
  devenv.nix / devenv.yaml / devenv.lock   # selects the factory or control environment
  profiles/factory/devenv.nix              # defines profiles.factory; importing does not activate it
  profiles/control/devenv.nix              # defines profiles.control (coordinator host: python314, gh, ssh, sqlite)
  coordinator/coordinator.py               # durable intake + reconciliation service (control VM)
  coordinator/test_*.py                    # stdlib unittest suites, stub worker/gh
  dashboard/dashboard.py                   # loopback web overview + guarded actions (control VM)
  nix/packages.nix                         # pinned zeroshot 17.5.0, pi 1.7.0, tools 0.1.0, devin 3000.15.14, devin-2api 0.18.0
  nix/pi-package-lock.json                 # vendored npm lock for the pi distribution
  bin/factory                              # environment entry + bootstrap: doctor / stage / run
  libexec/factory_job.py                   # job-record verbs: status / observe / stop / done
                                           # (+ the factory.job/v1 machine contract)
  libexec/factory_turn.py                  # planning-turn verbs: turn / turn-observe / turn-stop
                                           # (+ the factory.turn/v1 machine contract)
  runtime/factory-turn.graph.json          # the single-agent-node scoping/planning turn graph
  runtime/pi-turn.json.in                  # turn runtime plan template (no checkpoints, no delivery)
  resources/skills/factory-scoping/        # the scoping stage skill (owns the issue body)
  resources/skills/factory-planning/       # the planning stage skill (owns ## Implementation plan)
  bin/factory-git-credential               # git credential helper (plumbing, not a workflow command)
  runtime/pi.json.in                       # worker/acceptance/code/deliver runtime plan template
  resources/                               # audited shared extension + role skills
  bootstrap-vm.sh                          # thin, rerunnable worker-VM preparation
  bootstrap-control.sh                     # control-VM preparation (coordinator + dashboard units)
  update-vms.sh                            # deploy factory-config to both VMs, restart services
  contrib/mint-app-token.sh                # mint an App installation token on a trusted machine
  docs/devin-proxy-pilot.md                # isolated, opt-in Devin proxy experiment
  docs/credentials.md                      # GitHub App, token, branch protection runbook
  docs/project-integration.md              # how a project wires in
  docs/operations.md                       # worker-VM runbook
  docs/coordinator.md                      # control-VM runbook (service, intake, recovery)
  docs/dashboard.md                        # dashboard runbook (service, actions, env)
```

## Tests

Run each discovery root explicitly; root-level unittest discovery finds only
the dashboard suite:

```sh
python3 -m unittest discover -s tests -q
python3 -m unittest discover -s dashboard -q
python3 -m unittest discover -s coordinator -q
```

The worker's `FACTORY_JOB_IMPL` override points to an entry script. When
using an override from this version, deploy all accompanying `factory_*.py`
modules alongside it; a copy of only `factory_job.py` is no longer a
self-contained worker.

## Design invariants

- Plain `devenv shell` in the importing project stays clean: no factory
  packages, env, tasks, hooks, agents, or services. Everything factory-specific
  lives inside `profiles.factory.module`, activated explicitly with
  `devenv --profile factory`.
- Mutable roots stay disjoint and outside `/nix/store` and the source input:
  checkouts under `~/factory-work/`, job receipts under
  `~/.local/state/factory/`, Zeroshot state under `~/.local/state/zeroshot/`.
- Native delivery is the only PR publisher: `--template software-change --pr`
  under a GitHub App identity, with PR feedback mode `consider` on every run.
  The person reviews and merges; no auto-merge, no personal-identity
  fallback. Worker locking is job-scoped — `$job/run.lock` serializes
  verbs per job and a per-checkout lock plus live-job check keeps one
  run per working tree — so distinct jobs run concurrently
  (`FACTORY_CONTROL_MAX_RUNNING` defaults to 3).
  Review feedback splits at the run
  boundary: inside a run, zeroshot delivery's `consider` loop routes
  authorized findings through worker+reviewers and posts/resolves threads
  itself; after handoff (essentially all human review — `--pr` ends the run
  at technical readiness), the coordinator detects new authorized feedback
  and dispatches `factory rework` — a fresh run on the same job, checkout,
  branch and PR, never a new attempt. `ci_failed`/`conflict` repair loops
  are the same machinery in both cases.
- Installation tokens are minted manually on a trusted machine
  (`docs/credentials.md`), file-fed to git transport and the delivery
  connection, and planned around a recorded stop deadline (≤45 min).

## Local operation (per issue)

Prereqs once: the project carries the factory input/import/tasks on its base
branch (`docs/project-integration.md`), `docs/credentials.md` satisfied
(App installed, token minted, main protected), `~/.config/factory/config` or
`FACTORY_ALLOWED_REPO=owner/repo` set.

```sh
# stage the job checkout — clone, feature branch, doctor, services,
# factory:prepare — inside ANY factory-profile shell. On the laptop use your
# project clone; on the VM keep a driver checkout (docs/operations.md).
devenv --profile factory shell factory stage \
  https://github.com/OWNER/REPO/issues/123 --attempt 1

cd ~/factory-work/REPO-issue-123-a1
devenv --profile factory shell factory run \
  https://github.com/OWNER/REPO/issues/123 --attempt 1
# prints the job dir, run id, observation commands

devenv --profile factory shell zeroshot status RUN_ID
devenv --profile factory shell zeroshot logs RUN_ID
devenv --profile factory shell factory status ~/.local/state/factory/jobs/REPO-issue-123-a1
# machine-facing: the same reconcile rendered as the versioned contract
devenv --profile factory shell factory observe ~/.local/state/factory/jobs/REPO-issue-123-a1
# (factory.job/v1 JSON: phase, submissionKey, runId, workspace, deliveryHead,
#  deadline, terminal{status,ok}, pr, error, uncertainty[])
# each agent node ends with a `Summary:` line in the recorded output; the final
# `{"response":...}` JSON that follows it is the machine contract, not the report

# when terminal: inspect evidence + the App-authored PR, review and merge by hand
devenv --profile factory shell factory done \
  ~/.local/state/factory/jobs/REPO-issue-123-a1         # archive + sweep after merge
devenv --profile factory down                          # stop services
```

`factory run` freezes the issue, base SHA, tool versions, factory input rev,
submission key and rendered runtime into the job receipt under
`~/.local/state/factory/jobs/`, validates with `--validate-only`, then submits
detached. Disconnecting the shell does not stop the run.

### Fast iteration while debugging

The initial workspace snapshot (restic, whole checkout incl. `deps/`/`_build/`)
can take several minutes before the first agent starts. Two shortcuts:

- `FACTORY_CHECKPOINTS=off` on the `factory run` command skips workspace
  snapshots entirely (`workspaceCheckpoints: false` in the runtime plan).
  Preparation becomes near-instant; the run **cannot be resumed** — use for
  repeated experiments only, not the real flow.
- A failed run with checkpoints can be continued without a fresh submission:
  `zeroshot checkpoints RUN_ID` lists saved graph boundaries, and
  `zeroshot resume RUN_ID --from-checkpoint ID --discard-workspace-changes`
  replays only the suffix (e.g. just `deliver`) in the resuming shell's
  captured environment.

## Model provider (pi lanes)

Worker/acceptance/code run on pi under a **private agent dir** — the
operator's own `~/.pi` credentials are invisible to them. The worker lane is
selected by config or env (`~/.config/factory/config`):

| Key | Default | Meaning |
| --- | --- | --- |
| `FACTORY_PI_PROVIDER` | `openai` | zeroshot provider id for the worker lane: `openai`, `anthropic`, `gateway`, `openrouter`, `github`, `bedrock` |
| `FACTORY_PI_MODEL` | `openai-codex/gpt-6-luna` | model id as the provider knows it |
| `FACTORY_PI_EFFORT` | `high` | pi thinking level |

`factory run` syncs a zeroshot connection for the lane before submit:

- `gateway` → `gateway` connection from `FACTORY_GATEWAY_BASE_URL` +
  `FACTORY_GATEWAY_API_KEY` + `FACTORY_GATEWAY_API` (`openai-responses` |
  `openai-completions` | `anthropic-messages`; default `openai-responses`).
  This is the exe.dev path: the `llm` integration at `llm.int.exe.xyz` is a
  keyless OpenAI-compatible endpoint — bootstrap persists
  `FACTORY_GATEWAY_BASE_URL=https://llm.int.exe.xyz/v1`, a `exe-ambient`
  placeholder key, and a `FACTORY_PI_MODEL` picked from `/v1/models` (adjust
  it in the config).
- Other providers → the canonical connection key (`openai`, `anthropic`, …)
  synced from the matching env var (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
  `OPENROUTER_API_KEY`, `COPILOT_GITHUB_TOKEN`, …) when present, or left to a
  connection you registered yourself (`zeroshot connection set <key>`).

### Review lane (cross-vendor review)

The `acceptance` and `code` verifiers inherit the worker lane by default. Set
a different provider to put reviewers outside the implementer model family's
blind spots — zeroshot per-node lanes carry the reviewer nodes on their own
`pi/<provider>` lane while the worker stays on `FACTORY_PI_*`:

| Key | Default | Meaning |
| --- | --- | --- |
| `FACTORY_REVIEW_PROVIDER` | `FACTORY_PI_PROVIDER` | reviewer provider id (same pi-supported set) |
| `FACTORY_REVIEW_MODEL` | `FACTORY_PI_MODEL` | reviewer model id — **required** when the provider differs |
| `FACTORY_REVIEW_EFFORT` | `FACTORY_PI_EFFORT` | reviewer pi thinking level |
| `FACTORY_REVIEW_GATEWAY_{BASE_URL,API_KEY,API}` | worker's gateway settings | reviewer gateway endpoint — registered as the `review-gateway` connection declared on the reviewer nodes |

Example — worker on the exe.dev gateway, reviewers on Anthropic:

```sh
FACTORY_PI_PROVIDER=gateway
FACTORY_PI_MODEL=openai-codex/gpt-6-luna
FACTORY_REVIEW_PROVIDER=anthropic
FACTORY_REVIEW_MODEL=claude-sonnet-4-5
# ANTHROPIC_API_KEY exported (or `zeroshot connection set anthropic` once)
```

Same provider with a different model needs only `FACTORY_REVIEW_MODEL` — no
`lane` is emitted and the shared connection serves both. A review `gateway`
lane always gets its own `review-gateway` connection so its endpoint/protocol
can differ from the worker's. `meta.json` records the effective lanes under
`runtime.review`.

## Repo-supplied resources (.factory/)

The target repository can add pi skills/extensions to the agent nodes without
touching the graph. At submit time `factory run`/`rework` resolves
`.factory/` in the job checkout and appends `--skill`/`--extension` paths to
the runtime plan:

```text
.factory/
  factory.json              # optional manifest: path -> audience
  skills/<name>/SKILL.md    # factory-owned skills, auto-discovered
  extensions/<name>.ts      # auto-discovered, all agent nodes
```

Audiences are assigned in `factory.json` — it can point at skills anywhere in
the repo (including `.agents/skills/` and vendored trees), so nothing is
copied and third-party skills need no edits:

```json
{
  "skills": [
    {"path": ".agents/skills/extraction-rules", "nodes": ["worker", "reviewers"]},
    {"path": "vendor/upstream-skill", "nodes": ["acceptance"]}
  ],
  "extensions": ["tools/factory/checks-helper.ts"]
}
```

Valid targets are the exact node names `worker`, `acceptance`, `code`, plus
the aliases `reviewers` (both verifiers) and `all`. Manifest entries override
a skill's own frontmatter — either a literal `factory.nodes:` key or nested
`metadata:` -> `factory:` -> `nodes:` — which remains the self-declaration
for repo-owned skills; neither present means `all`.
`.agents/skills/` is only used when the manifest names it — nothing is
bulk-loaded. All extension paths must end in `.ts` and every path must stay
inside the checkout; `../` escapes, absolute paths, missing `SKILL.md`, and
unknown targets fail the run before any spend. `factory doctor` validates
`.factory/` the same way inside a checkout.

Rework resolves from the delivery-branch checkout, so a PR can update its own
skills for the next round. The resolved set is recorded per run in
`meta.json` under `runtime.repoResources`.

## VM operation (exe.dev)

```sh
ssh exe.dev new --name=factory-runner --cpu=4 --memory=8GB   # if capacity allows

# fetch the script at the same tested rev the project's lock pins — the repo is
# private, so fetch via gh (authenticated on this machine) and copy it over:
REV=$(jq -r '.nodes."software-factory".locked.rev' ~/projects/sound-shelf/devenv.lock)
gh api "repos/benregn/factory-config/contents/bootstrap-vm.sh?ref=$REV" \
  -H "Accept: application/vnd.github.raw" > bootstrap-vm.sh
scp bootstrap-vm.sh <vm>:
ssh <vm> 'chmod +x bootstrap-vm.sh && ./bootstrap-vm.sh'
```

See [worker setup](docs/operations.md#bootstrap-a-worker) for prerequisites,
`--install-nix`, and signed Nix cache setup. The normal invocation writes user
configuration; it is not a dry run. `gh` is optional on the VM.

Day-2 operation on the VM — SSH observation, services, disk, sweep, and the
acceptance checks — lives in `docs/operations.md`.

then the same flow as local — clone at the **same tested factory revision**
(the project's lock pins it), doctor, prepare, services, `factory run`. Keep
the SSH observation session disposable; a second terminal watches status.

On exe.dev, keep `GH_HOST` **unset** → the App installation token file,
exactly as on the laptop. (The proxy mode formerly here —
`GH_HOST=github.int.exe.xyz` — is unsupported: zeroshot >=16 cannot submit
through exe.dev's repo-scoped proxy and the factory now refuses the
configuration loudly. See `docs/credentials.md` §5.)

## Recovery (all manual in v1)

| Situation | Response |
| --- | --- |
| Lost shell/SSH | Reconnect, `factory status $JOB`; never resubmit. |
| Lost submission reply | Job stays `submitting`; `factory status` replays the frozen `zeroshot.argv0` — zeroshot dedups by submission key, so at most one run exists. |
| Failed setup/auth | Fix env/credential; `factory status` reconciles pre-submit jobs safely; choose resume or a new attempt deliberately. |
| Expired App token | Mint a fresh one into the secrets file; resume deliberately or new attempt. |
| VM reboot/crash | Inspect zeroshot state + job receipt; services restart separately (`devenv --profile factory up -d`). |
| Stopped/exhausted run | Read reviewer diagnostics in `zeroshot logs`; clarify scope or authorize a new `--attempt`. |
| Stop returned nonzero | The run is NOT confirmed stopped — `factory status` reconciles; retry `factory stop` after it reports terminal. A stop request is not a stop confirmation. |
| PR delivery failure | Preserve the checkout; identify whether a PR exists before retrying; never push main or use personal creds. |
| PR got review comments | Runs end at "ready" (`--no-pr-feedback`); comments never reach a finished run. Fold the feedback into the issue/a new attempt on a fresh branch — a new PR is delivered, not edits to the old one. |

## Post-merge cleanup

Nothing watches the merge — review and merge on GitHub by hand (with
`issueNumber` wired, merging also closes the issue), then sweep the job:

```sh
devenv --profile factory shell factory done ~/.local/state/factory/jobs/JOB
```

`factory done` verifies the run is terminal and the delivered PR is merged or
closed, then archives the receipt + meta + `zeroshot logs` + PR state into
`~/.local/state/factory/archive/`, deletes the delivered `zeroshot/v2-…`
remote branch, and removes the job checkout and receipt with its GC root.
Zeroshot run history stays for postmortem/memory.

The PR check is fail-closed: an expired App token, any API failure, a failed
archive, or a linked PR whose head is not this attempt's feature branch
(another attempt's delivery never authorizes this sweep) aborts the sweep —
re-mint via `contrib/mint-app-token.sh` (or fix `gh` auth) and
retry. An open PR is never swept; `--force` only bypasses the non-terminal-run
and dirty-checkout gates. A job that never submitted (no run id) has no PR to
check and sweeps directly. Other flags: `--dry-run`, `--keep-checkout`,
`--no-archive`.

## Upgrade procedure

Only while idle: `contrib/check-tools.sh` reports pinned-vs-latest for
the dependencies it tracks (exit 1 on drift); `contrib/bump-tools.sh <zeroshot|pi>`
does the mechanical bump — zeroshot SHA256SUMS + target hashes, pi tarball
integrity + regenerated `nix/pi-package-lock.json` + `npmDepsHash`, plus the
`PIN_*` mirrors in `bin/factory` and this file's layout comment — then runs
`devenv --profile factory test`. `lock:*` rows and the devenv CLI pin are
advisory: `devenv update` refreshes them and needs a full retest, not a
scripted bump. Update Devin's version and platform hashes in `nix/packages.nix`
from its official release manifest, then retest; the bump scripts do not yet
track Devin. Never run an unpinned updater (`pi update`, `zeroshot
self-update`, `devin update`) against the store packages. Keep the previous closure's GC root
until its jobs are swept (`factory done` releases job roots).

## Developing this repository

Use `devenv --profile factory shell` for the worker tools, and
`devenv --profile control shell` for the coordinator and dashboard. A plain
shell here does not load either set of tools. `devenv --profile factory test`
and `devenv --profile control test` smoke-test the two environments.

The factory shell includes the pinned Devin CLI for interactive use. Run
`devin auth login` to authenticate separately; credentials remain in your
user configuration, not this repository or the Nix store. This does not
change factory jobs, which continue to use the Pi/Zeroshot runtime.

Factory worker Pi sessions also explicitly load the pinned
`@buyong/pi-devin` extension (currently 0.1.17); review nodes do not.
It is an unofficial provider using private Devin APIs, not a Cognition
product, and its use may carry account or terms-of-service risks. Loading it
does not change the configured model or enable Devin as a factory provider:
the current factory/Zeroshot lane and credential handling do not support a
Devin worker provider. The extension pin is updated separately from the
Pi and Zeroshot bump scripts. Before rolling this out, remove any existing
user-wide installation on the worker with `pi remove npm:@buyong/pi-devin`,
and remove any separate copy from `.factory/` resources or Pi settings.
Duplicate copies can prevent Pi from starting when they register the same
tool.

This repository's nixpkgs pin supports Linux and Apple Silicon macOS, not
Intel macOS (`x86_64-darwin`). The Zeroshot package still has an Intel release
entry for consumers on a compatible nixpkgs pin.

## devenv version

The bootstrap scripts pin **2.4.0**. On that version, YAML `imports:`
resolves private input paths eagerly. Use the conditional
`inputs.software-factory` import in `devenv.nix` so CI with an up-to-date
lockfile can evaluate without credentials for the factory repo.
