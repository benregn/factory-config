# Evaluation: moving factory runtime code to Go

## Recommendation

A staged Go migration is technically sensible if factory is becoming a maintained service rather than a short-lived MVP. Do not do a wholesale Python-and-shell translation.

The strongest opportunity is replacing the worker's large Bash workflow and Python helpers with one typed executable. Move the coordinator and dashboard afterward if the pilot proves worthwhile. Keep small shell entrypoints for fresh-machine bootstrap. If the current stack is stable and feature iteration is the priority, retaining it is also reasonable: no measured performance or operating-cost problem currently justifies a rewrite by itself.

This is an evaluation, not authorization to implement a rewrite.

## Scope observed

Counts are physical lines in tracked files, including comments and blank lines; scratch/vendor content is excluded.

- Production Python: **20 files, 5,142 lines** across `libexec/`, `coordinator/`, and `dashboard/`.
- Python tests and helpers: **24 files, 5,529 lines**.
- Shell: **7 files, 3,028 lines**, including extensionless commands in `bin/`.
- The largest shell component is `bin/factory`: **1,559 lines**.
- Bootstrap/deployment scripts total **1,235 lines**: `bootstrap-vm.sh`, `bootstrap-control.sh`, and `update-vms.sh`.
- All observed production Python imports are standard-library or repository-local. There is no third-party Python dependency stack to eliminate.
- Existing Nix packaging pins Python 3.14 and the executor tools; these are not unmanaged interpreter installations.

### Current runtime boundaries

`bin/factory` owns doctor/stage/run/rework, sources trusted shell configuration, builds runtime JSON, manages credentials, and invokes external tools. Its job verbs delegate to `libexec/factory_job.py` and sibling modules.

The coordinator owns a SQLite jobs/outbox database, drives the worker over SSH, polls GitHub through `gh`, refreshes tokens, and enforces deadlines. Its transport and storage already have separate modules.

The dashboard serves HTTP locally, reads SQLite and worker artifacts, and offers confirmed mutations. It imports coordinator and worker Python code directly, so it is not independently replaceable merely by swapping an executable.

## Where Go helps

### 1. Worker workflow: highest value, high behavioral risk

`bin/factory` combines business rules, shell process management, and substantial `jq` construction. Go would provide typed plans/receipts, explicit error paths, one subprocess abstraction, and ordinary unit tests for configuration and publication rules.

Combining it with `libexec/` also removes an actual packaging failure mode: commit `c09373e` fixes shipping all split Python modules, and the README warns that copying only `factory_job.py` no longer works. One executable plus its resource bundle simplifies this boundary.

However, much of the complexity is deliberate safety behavior. For example, `bin/factory` persists submission intent before calling the executor and keeps uncertain submissions reconcilable. A literal translation can compile successfully while silently losing that guarantee.

### 2. Coordinator: good language fit, modest immediate payoff

Typed job states, explicit transport errors, cancellation, and shared observation types fit Go well. `coordinator/factory_transport.py` already provides a useful interface to reproduce.

The current coordinator tick is sequential and the default running-job cap is three. Go will not automatically make jobs complete faster: SSH, GitHub, Nix, and executor/agent work dominate the visible architecture. Introducing concurrent state transitions during the port would create extra risk. Preserve sequencing first; optimize only after measurement.

### 3. Dashboard: feasible, not the first migration target

Go's `net/http`, `html/template`, and embedded assets fit the existing server-rendered UI. No frontend framework is needed. Keep the dashboard as a separate process/service even if it shares a binary with the coordinator.

There is no demonstrated load problem with the current HTTP server. Its main migration benefit would be sharing typed state and transport code after the coordinator moves. Preserve escaping, loopback binding, POST guards, single-use confirmations, and fresh target checks rather than treating this as a visual redesign.

### 4. Token minting: small, useful secondary candidate

`contrib/mint-app-token.sh` can become a small Go command using standard-library RSA signing, PEM parsing, HTTP, and JSON. This can remove the `openssl`/`curl`/`jq` chain for this operation and keep authorization headers out of child-process arguments.

Preserve repository scoping, different worker/control permission grants, key locality, token-only stdout, and diagnostics on stderr. Do not bundle a broader GitHub client rewrite into this change.

### 5. Bootstrap and deploy: selective migration only

Keep a thin shell bootstrap capable of installing/loading Nix and obtaining a pinned tool on a machine where factory is not installed. Requiring Go or an already-installed factory binary to install factory is a circular dependency unless a prebuilt artifact path is introduced.

`update-vms.sh` is a reasonable later Go candidate because it contains substantial preflight, revision, and deployment logic. Still preserve its remote execution model: today it sends shell code to the host. A Go replacement must deliberately arrange a compatible remote binary or retain a narrow remote shell adapter.

`bin/factory-git-credential` is only 51 lines. It can eventually dispatch to the common binary, but rewriting it alone is low value. Treat `bin/gh-repo-proxy-shim` separately: it needs to work with externally supplied `gh` and preserve transparent argv/stdin/exit handling.

## What Go does not remove

- Nix/devenv, git, SSH, Zeroshot, Pi, and their resource/runtime contracts.
- Deployment ordering, crash recovery, GitHub permissions, and human review policy.
- Unix-specific process and filesystem behavior. Current locking uses `fcntl`, PID liveness, lock directories, and a persistent guard inode. Go does not make this automatically portable to Windows.
- The need for packaging tests. Runtime templates, skills, and extensions still need to be embedded or shipped alongside the executable.
- Remote shell quoting: local `exec.Command` is argv-safe, but OpenSSH still receives a remote command string unless the protocol changes.

## Design decisions and compatibility hazards

1. **SQLite driver:** Go's standard library has `database/sql` but no SQLite driver. Choose either a pure-Go driver (larger dependency/build footprint) or a C-backed driver (CGO/cross-build implications). Nix can package either; do not promise a universally static, dependency-free binary before choosing. Preserve WAL, foreign-key settings, schema evolution, and transaction semantics explicitly; configure pragmas per connection where required.
2. **Configuration:** `bin/factory:load_config` executes trusted operator shell code, not dotenv. A Go key/value parser would change semantics. Initially use a small trusted Bash compatibility adapter that returns an explicit configuration allowlist through a safe channel, or version the configuration format and provide migration. Preserve the coordinator-injected deadline's precedence over worker config.
3. **State compatibility:** preserve existing SQLite data, receipt/meta files, `runs.jsonl`, NUL-separated replay argv, submission keys, delivery-head derivation, and the `factory.job/v1` contract. Do not normalize hashes, missing/null values, identifiers, or timestamps without comparison tests.
4. **Unknown outcomes:** SSH timeout/exit 255 can mean an effect already happened. Keep transport uncertainty distinct from confirmed failure. Never turn ambiguous submit/stop/rework outcomes into blind retries or terminal failure.
5. **Locks and process lifetime:** goroutine mutexes are not replacements for cross-process job/workspace locks. Preserve compatibility while Python and Go coexist, including stale holder recovery, lock owner PID lifetime, and signal cleanup.
6. **Mutating reads:** `factory observe` reconciles and may replay submission. It is not safe to shadow against live jobs or call from an ordinary dashboard GET. Pure parsing can be compared offline; mutating behavior must use isolated fixtures/stubs.
7. **Safety checks:** preserve checkout/repository allowlists, resource path containment, one active job per checkout, stale run refusal, and archive/sweep refusal rules. Avoid changing symlink or path-resolution semantics accidentally.
8. **Credentials:** tokens stay file-fed/stdin-fed or child-environment-only as appropriate. Preserve refresh behavior and avoid leaking secrets in logging, errors, recorded plans, or command lines.
9. **Entrypoints:** tests, systemd units, dashboard subprocess calls, Nix substitutions/checks, and `FACTORY_JOB_IMPL` currently assume Python or script paths. Provide compatibility wrappers/overrides during rollout; account for the dashboard's inline remote `python3` receipt check before claiming Python is gone.

## Suggested migration sequence

1. **Establish a reliable baseline and language-neutral contracts.** Extract JSON/SQLite/filesystem/subprocess expectations from current tests into reusable fixtures. Separate behavioral tests from Python import/patch tests. Record timings before claiming performance improvement.
2. **Build a bounded Go pilot.** Port pure status/observation interpretation and resource resolution first, exercised against recorded data. Then implement one complete worker path using stub executors, including recovery and locking. Keep the public CLI stable.
3. **Complete the worker CLI incrementally.** Move job verbs and then stage/run/rework into the shared executable; keep `bin/factory` as a temporary compatibility dispatcher. Do not let both implementations mutate the same job concurrently.
4. **Canary the worker through the existing Python coordinator.** Its versioned worker observation contract is the cleanest cross-language seam. Validate existing-job readability, controlled restart, and rollback before broader deployment.
5. **Port coordinator storage/state transitions, then dashboard.** Keep process separation and the existing SQLite schema. Reuse tested internal packages, without introducing a new RPC service, database, or frontend stack.
6. **Decide separately on deployment tooling.** Move complex update logic only if it reduces maintenance; retain minimal shell bootstrap. Remove Python runtime dependencies only after auditing every entrypoint and remote command.

A plausible layout is `cmd/factory` plus internal packages for worker, coordinator, transport, storage, resources, authentication, and dashboard. Preserve current executable names through wrappers initially; avoid turning the port into a platform redesign.

## Acceptance gates

- Existing job directories and database copies load without conversion or lost fields.
- Repeated submissions converge on one run; interruption after external admission never produces duplicate work.
- Rework preserves the previous round until validated publication; interrupted publication never replays a partial round.
- Deadlines, transport uncertainty, authorized feedback cursors, outbox retries, and terminal-state interpretation match fixtures.
- Parallel same-job/same-checkout admission is rejected; distinct jobs remain allowed; stale lock recovery is race-tested across processes.
- Dashboard GETs remain read-only; stale, replayed, or cross-run action confirmations fail closed.
- Token grants, refresh, credential isolation, resource containment, archive/sweep safeguards, and human-only merge policy survive unchanged.
- Nix packages work from outside the source checkout, include all resources, and run on supported Linux/Darwin targets.
- Run `go test -race` plus black-box subprocess/HTTP tests; passing Go unit tests alone is insufficient.
- Rollback is tested against state written by the new implementation. Do not migrate both VMs and schema incompatibly in one step.

## Rough effort and return

Planning estimates for one engineer familiar with the code, not measured delivery forecasts:

- Contract extraction and a bounded Go pilot: **1–2 engineer-weeks**.
- Production worker replacement with recovery/concurrency parity: **another 2–4 weeks**.
- Coordinator, dashboard, Nix/systemd integration, and canary/rollback: **another 2–4 weeks**.
- Broader deploy/bootstrap replacement, if pursued: **another 1–2 weeks** and a new artifact-distribution obligation.

Expect roughly **5–10 engineer-weeks** for a staged runtime migration, with substantial uncertainty from undocumented compatibility behavior. A quick syntactic translation would be cheaper but would not establish safe equivalence. If a pilot shows little reduction in maintenance or operational friction, stop rather than porting the rest for consistency.

## Validation performed for this evaluation

Reviewed tracked runtime code, imports, packaging, configuration, representative tests, and recent history. No live VM operations, external API calls, or runtime rewrites were performed.

- Dashboard suite: **34 tests passed** in approximately 4.6 seconds.
- `tests/` discovery and coordinator discovery each exceeded a 120-second command limit; neither yielded a complete suite result. Coordinator output included unclosed SQLite connection warnings. These runs are **inconclusive**, not a green baseline or proof of a product defect.
- No benchmarks or Go proof of concept were implemented. Performance and effort claims above are architectural judgments/estimates, not experimental results.

**Bottom line:** Go is a credible long-term runtime choice here. Prefer a contract-preserving worker-first migration, retain thin shell bootstrap, and require a pilot to justify the remaining rewrite investment.
