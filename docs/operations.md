# Factory VM operations (exe.dev)

Runbook for the one persistent VM that executes factory jobs over SSH. The
person is the outer loop: pick the issue, watch the deadline, review and merge
the PR. Nothing here polls, schedules, or merges on its own.

Prereqs: `bootstrap-vm.sh` has run once (Nix, devenv, roots, linger,
integrations), credentials chosen per `docs/credentials.md` §5/§6, and the
project is cloned at the factory revision its lock pins.

## Bootstrap a worker

Run `bootstrap-vm.sh` as the worker account, not with `sudo`. It writes
user configuration and installs devenv 2.4.0 if missing. It needs `curl`,
`jq`, and `git` (`sudo apt-get install curl jq git` on Ubuntu/Debian).
Pass `--install-nix` if Nix is absent; an existing Nix 2.35 or newer is
reused. If the Nix daemon reports that the worker is untrusted, have an
administrator add these signed caches to `/etc/nix/nix.conf` (merge with
any existing settings), then run `sudo systemctl restart nix-daemon`:

```ini
extra-substituters = https://devenv.cachix.org https://cachix.cachix.org
extra-trusted-public-keys = devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw= cachix.cachix.org-1:eWNHQldwUO7G2VkjpnjDbWwy4KQ/HNxht7H4SSoMckM=
```

Do not add the worker to `trusted-users` just to use a cache: Nix trust is
root-equivalent. On an existing worker, audit and remove grants left by earlier
bootstraps if the worker does not need them. The script does not change existing
trust policy or restart the daemon.

For an optional driver clone, pass `--driver-repo OWNER/REPO` after attaching
that repo's exe.dev integration or provisioning an App token. An explicit
`GH_HOST=` in `~/.config/factory/config` selects App mode even when reflection
finds a proxy. If the file has no `GH_HOST` assignment, invoking bootstrap
with `GH_HOST=` also selects and saves App mode. Bootstrap verifies an
existing `_driver` checkout's origin but
never updates it; check the project's factory lock pin separately. Run `devenv
--profile factory shell factory doctor` in the driver before staging a job.

If Nix's SSH client fails on distro `GSSAPI*` options, add
`IgnoreUnknown GSSAPI*` before any `Host` or `Include` lines in the worker's
`~/.ssh/config`. Do not edit system SSH configuration for this workaround.
If linger could not be verified, ask an administrator to run
`sudo loginctl enable-linger <worker-user>` and confirm detached jobs survive
logout before relying on them.

## Where things live

| Path | Contents |
| --- | --- |
| `~/factory-work/<checkout>` | One git checkout per issue/attempt. |
| `~/.local/state/factory/jobs/<job>/` | Receipt, meta, issue snapshot, rendered runtime, GC root. |
| `~/.local/state/factory/archive/` | `factory done` tarballs (receipt + logs + PR state). |
| `~/.local/state/factory/secrets/` | App token file (0700 dir, 0600 file). |
| `~/.local/state/factory/devenv-state/<checkout>` | Relocated service state (Postgres data, sockets) — see Services. |
| `~/.local/state/factory/jobs/<job>/run.lock` | Per-job lock dir (`holder` records verb + pid): held for a run/rework/done verb's whole duration. A dead holder pid makes it stale; the next acquire sweeps it. |
| `~/.local/state/factory/locks/` | Shared mutex dirs: `ws-<hash>` per checkout being mutated, `submit` for the connection/submission window. |
| `~/.local/state/zeroshot/` | Run ledger, checkpoints, workspace snapshots. Zeroshot owns retention. |
| `~/.config/factory/config` | Credential mode (`GH_HOST`), allowlist, model lane. |
| `/nix/store` | Immutable tool closures; job `gc-root` files pin them while jobs live. |

## SSH in

Interactive session (for `run`, `doctor`, `up`):

```sh
ssh <vm>
cd ~/factory-work/<checkout>
```

Non-interactive observation needs no TTY and no direnv, but `factory` exists
**only inside the factory profile** and `devenv` may not be on a bare SSH
PATH — address `devenv` by absolute path from the job checkout:

```sh
ssh <vm> 'cd ~/factory-work/<checkout> && \
  ~/.nix-profile/bin/devenv --profile factory shell factory status \
  ~/.local/state/factory/jobs/<job>'
ssh <vm> 'cd ~/factory-work/<checkout> && \
  ~/.nix-profile/bin/devenv --profile factory shell zeroshot logs <run-id>'
```

Optional UI: `ssh -L <port>:localhost:<port> <vm>` and browse the forwarded
port. Closing the tunnel or the UI never stops the run.

### Persistent zeroshot UI (worker)

`bootstrap-vm.sh` installs two user services when a `_driver` checkout exists:

| Unit | Role |
| ---- | ---- |
| `zeroshot-ui.service` | `devenv --profile factory shell -- zeroshot ui --listen 127.0.0.1:4173` in `~/factory-work/_driver`; `Restart=on-failure` |
| `zeroshot-ui-proxy.service` | `~/.config/zeroshot-ui/proxy.py` (stdlib-only python) listening on `127.0.0.1:8000`, forwarding to the UI; `BindsTo=` the UI unit |

`zeroshot ui` refuses non-loopback binds and only accepts requests whose `Host`
and `Origin` headers equal its own listen address — there is no public-origin
flag (checked through v17.1.1), so `--listen` alone can never serve the public
hostname. The proxy layer is therefore unavoidable, but it stays on loopback:
the exe.dev edge authenticates first (unauthenticated requests get 401) and
then connects to the VM's **loopback**, so nothing binds eth0 at all. The
forwarder rewrites `Host`/`Origin` to the UI's origin and streams responses so
the SSE history feed stays live.

Port 8000 is the VM's `default_port` from
`https://reflection.int.exe.xyz/default_port`, so the UI is reachable at
`https://factory-runner.exe.xyz/ui/` — Basic-token login, then normal HTTPS.

`update-vms.sh` restarts both units on each worker deploy (tolerates them being
absent). Manual: `journalctl --user -u zeroshot-ui -u zeroshot-ui-proxy`.

## Health checks

```sh
systemctl is-active nix-daemon          # active; else sudo systemctl start nix-daemon
nix --version                           # client talks to the daemon
loginctl show-user "$USER" -p Linger    # must print yes — bootstrap sets it
df -h /                                 # headroom before a run
```

Linger is the session-lifetime policy: without it systemd reaps user
processes at logout, which would kill the detached run controller and the
service supervisor. If it ever reads `no`: `loginctl enable-linger "$USER"`,
then verify a logout leaves `pgrep` targets alive (below).

## Per-issue checklist

```sh
# 0. No unknown prior job — several may legitimately be live at once;
#    each job dir should be swept or understood
ls ~/.local/state/factory/jobs/
find ~/.local/state/factory/jobs -name run.lock   # locks held only while a verb is in flight

# 1. Credentials (~1h token lifetime in App mode — mint right before run)
#    App mode: umask 077 && cat > ~/.local/state/factory/secrets/github-token
#      (paste token, ^D; /dev/stdin tricks fail — exe.dev's ssh gateway denies re-opening it)
#      The file IS the delivery authority: `factory run` binds
#      ZEROSHOT_GITHUB_TOKEN_FILE at submit (never a static GH_TOKEN), and
#      zeroshot re-reads the file per token issuance — so re-writing it
#      mid-run refreshes a live run's delivery credential.
#    Proxy mode: unsupported — GH_HOST other than github.com fails loudly
#    (the repo-scoped proxy cannot pass zeroshot's GHE version probe)

# 2. Stage the job checkout — clone at the locked revision, feature branch,
#    doctor, services, factory:prepare. `factory stage` must run inside a
#    factory-profile shell, which needs a checkout: keep a DRIVER checkout
#    (a long-lived clone of the project, e.g. ~/factory-work/_driver —
#    never a job workspace, never swept). First time also prebuilds the
#    environment — do it before spending model tokens so Linux packaging
#    failures cost nothing.
cd ~/factory-work/_driver
devenv --profile factory shell factory stage \
  https://github.com/OWNER/REPO/issues/N --attempt M
#    -> prints the new checkout path, e.g. ~/factory-work/REPO-issue-N-aM

# 3. Submit from inside the staged checkout
devenv --profile factory shell factory run \
  https://github.com/OWNER/REPO/issues/N --attempt M
#    -> note the printed JOB dir and run id. The run is detached;
#       disconnecting this shell does not stop it.

# 4. Observe from a second session (non-interactive form above)
#    zeroshot status / zeroshot logs / factory status JOB

# 5. Terminal -> inspect evidence, review + merge the App-authored PR by hand

# 6. Sweep + stop services
devenv --profile factory shell factory done ~/.local/state/factory/jobs/<job>
devenv --profile factory down
```

Two rules that prevent every historical mistake:

- **Never resubmit on ambiguity.** A `submitting` receipt means the submit may
  have landed; `factory status` replays the frozen submission, which zeroshot
  dedups by submission key — at most one run exists per key.
- **Match the attempt to the issue.** New issue → new `--attempt N` on a fresh
  branch. Same issue again → fresh branch *and* attempt, so the run's
  delivery can't collide with a closed PR's history. **Review feedback is
  not an attempt** — `factory rework JOB_DIR` re-runs on the same job,
  checkout, branch and PR; attempts are only for re-doing the issue itself.

## During a run

- The run is **detached**: zeroshot's controller owns it, not your shell.
  Closing the SSH window, the tmux-less terminal, or the UI changes nothing.
- **Deadline**: `meta.json` records `stopDeadlineMinutesFromSubmit` (default
  45). The operator watches the clock — there is no watchdog. An overlong
  run is stopped deliberately:
  `devenv --profile factory shell factory stop <job>` (async force-stop,
  then reconciles; the receipt stays for inspection). Stop exits nonzero
  until the run is positively terminal — a stop request is not a stop
  confirmation, and exit 2 means "unconfirmed, keep reconciling".
- **Disconnect/reconnect check** (once per VM setup, or on suspicion): exit
  the session mid-run, SSH back, `factory status` must show the *same* run id
  still progressing, and `pgrep -af 'postgres|process-compose'` must still
  list the services. A duplicated run or dead services means linger (above)
  is off.
- Re-enter observation shells in the *same* pinned profile; don't update
  packages or the factory input while a job is active.

## Services

`devenv --profile factory up -d` runs the project's service supervisor
(process-compose: Postgres, app) detached — it survives shell exit and, with
linger, logout. Stop services only after the run is terminal:
`devenv --profile factory down`.

**Why ownership matters:** zeroshot executions reap every process they spawn
at execution teardown — a Postgres started inside a worker/verifier session
dies with it (SIGKILL, no shutdown record), and the next execution sees
connection-refused. Only services owned by the detached devenv manager —
created by a real-session `devenv up -d`, parented to init, outside every
execution tree — survive a run. `factory stage`, `factory run`, and
`factory ensure-services` therefore pin `XDG_RUNTIME_DIR` to the persistent
user runtime before touching the manager (contained execs point it at
`/tmp`, which would resolve an execution-local manager that dies with the
execution) and gate on the manager's own readiness — `up -d` returning
proves processes started, not that they stayed up.

The coordinator re-asserts `ensure-services` on RUNNING jobs every
`FACTORY_CONTROL_SERVICES_ASSERT_SECONDS` (120s): the mid-run keepalive for
clean stops and restart-budget exhaustion the submit-time gate cannot see.
Manual equivalent:
`devenv --profile factory shell factory ensure-services <checkout>`.

Corollary: executions cannot self-repair a dead service. Their own
`devenv up` either lands in the execution-local manager (dies with them)
or, if it reaches the persistent daemon, is at best redundant — so service
provisioning and repair are exclusively control-side responsibilities.

Service state is **not** inside the checkout: `factory run` relocates it to
`~/.local/state/factory/devenv-state/<checkout>` so zeroshot's workspace
checkpoints never sweep live sockets or the Postgres data dir. `factory done`
does not remove that directory; once services are down and the checkout is
swept, its orphaned `devenv-state/<checkout>` is safe to `rm -rf` (check with
`pgrep` first — deleting it under a running Postgres corrupts the data dir).

## After merge: sweep

`factory done <job>` verifies the run is terminal and the delivered PR is
authoritatively `MERGED` or `CLOSED` — it **fails closed**: expired App token,
any `gh` error, an unreadable PR state, or a linked PR whose head is not this
run's delivery branch `zeroshot/v2-<sha256(run_id)[:20]>` (another delivery
must never authorize this sweep — ownership is the executor's delivery head,
never the checkout branch) all abort with nothing deleted; an open PR is
never swept
(`--force` only bypasses the non-terminal-run and dirty-checkout gates, and
the dirtiness check counts untracked files too). On success it archives
receipt + meta + `zeroshot
logs` + PR JSON to `~/.local/state/factory/archive/` (a failed archive also
aborts the sweep — evidence is never deleted past a failed backup), deletes
the delivered
`zeroshot/v2-…` branch, removes the checkout and receipt (releasing the job
GC root). Zeroshot run history stays — it's the memory substrate, and
zeroshot owns its retention. A run that never submitted has no PR to check
and sweeps directly.

**Resumed runs sweep like normal jobs — once the whole chain is
terminal.** `factory` never resumes; if you run `zeroshot resume`
yourself, the successor shares the original checkout and gets a new run
id (under zeroshot ≥16 the delivery head is still the checked-out
branch, so PR ownership is unaffected). When the bound run's status
shows `workspaceRecovery.resumedFrom`/`successorRunId`, `done` walks the
entire resume chain via `zeroshot list` — children always name their
predecessor, so every descendant branch is reached even though
`successorRunId` records only the latest. The sweep proceeds only when
every run in the chain is positively terminal: a live sibling would lose
its checkout to `rm -rf`, and a lineage ref missing from the run table
is unaccounted-for liveness — both refuse (`--force` overrides, same as
the non-terminal gate). The archive records the verdict in
`done/lineage.json` and pulls `zeroshot logs` for every run in the
chain. One blind spot is accepted: a run sharing the workspace with NO
resume linkage (a manual `zeroshot run --cwd`) isn't observable as
kinship — don't do that on a factory VM.

## Disk tracking

```sh
df -h /
du -sh ~/.local/state/zeroshot    # run ledger + restic checkpoint/snapshot repos — grows per run
du -sh ~/.local/state/factory     # receipts, archives, devenv-state, secrets
du -sh ~/factory-work/*           # per-checkout footprint
du -sh /nix/store                 # whole store (slow on a big store)
```

Reclaim: sweep jobs with `factory done` (releases their GC roots), remove
orphaned `devenv-state`, then `nix-collect-garbage` reclaims closures nothing
roots — **only while no job is active**. Never GC mid-job, and never run an
unpinned updater (`pi update`, `zeroshot self-update`) against the store
packages. Zeroshot-side space is bounded by run count; preserve run history
for postmortem/memory rather than pruning it manually.

## Recovery

The full table lives in README §Recovery — the one rule behind every row:
preserve receipts and checkouts, reconcile what exists (`factory status`
replays the frozen submission for `submitting`/`validated` receipts and the
executor dedups by key), then deliberately choose resume or a new
attempt. Common cases: lost SSH → reconnect and `factory status` (never
resubmit); expired token → re-mint, then `factory status` or resume
(re-resolves credentials); delivery failure → find out whether a PR exists
before any retry; VM reboot → receipts + zeroshot state survive, services
restart with `devenv --profile factory up -d`.

## Phase-3 acceptance checklist

Cheap checks (any time, no model tokens):

- [ ] Non-interactive status: the `ssh <vm> 'cd … && ~/.nix-profile/bin/devenv …'` form above returns job state with no prompt.
- [ ] `loginctl show-user $USER -p Linger` → `yes`.
- [ ] Services survive disconnect: with `devenv --profile factory up -d` running, log out, SSH back, `pgrep -af 'postgres|process-compose'` non-empty.
- [ ] Ordinary dev unaffected: plain `devenv shell` in the checkout gives the normal project environment (factory profile is opt-in only).
- [ ] `factory doctor` all pass in the factory shell.

Folded into the next real run (costs a run, so piggyback on a real issue):

- [ ] Disconnect mid-run → reconnect → same run id still active, no duplicate.
- [ ] `factory stop` on a deliberately-started run → controller goes terminal, receipt reconciles, checkout preserved.
- [ ] `factory done` on its delivered PR after merge → archives + sweeps + deletes remote branch.
