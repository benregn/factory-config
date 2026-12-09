# Design: complete the Runner interface so privates can be private (architecture candidate #4)

Status: **design confirmed 2026-12-08, not yet implemented**. Produced by a
structured grilling of candidate #4 from the 2026-12-04 architecture review
(the review itself is a scratch artifact, not committed; this document is
self-contained). Confirmed as a single-PR refactor with byte-identical wire
format. This document is the implementation contract.

## Problem statement (verified against the code at design time)

`factory/control/transport.py`'s `Runner` is the subprocess boundary: every
worker effect is one ssh argv call carrying a single fully-quoted remote
command string. Its public interface couldn't express two legitimate consumer
needs, so five sites across two packages used its privates:

- **rc-as-data**: `coordinator.py:_receipt_exists` used `_ssh_remote` +
  `_rp` for the `test -f` receipt probe (rc 0/1 are data, not failure);
  `worker_reads.py:logs_tail` used `_ssh_remote` + `_rp` + `_arg` because a
  bounded log tail exits nonzero *by design* (rc 124/137 mean "live stream,
  partial tail").
- **non-`factory` binary in the same devenv shell**: `DashRunner.tool()`
  copy-pasted `factory()`'s body with the tool name swapped, dropping
  env/stdin support; `zeroshot` is the only consumer.
- **compound assembly**: `dashboard.py:guarded_remote`,
  `worker_reads.py:job_snapshot`, and `actions.py` used `_rp`/`_arg` to build
  compound remote strings (which then execute through the *public* `ssh()`).

Two latent defects pinned the need: `_q()` was dead even inside transport.py
(the review missed it; `cat()` dead too, zero callers), and both `_ssh_remote`
call sites let `subprocess.TimeoutExpired`/`OSError` escape raw — uncaught in
the dashboard's `_logtail` handler and in the coordinator's submit path.

## Decisions

| # | Decision | Alternative rejected |
|---|---|---|
| 1 | **`probe()` — transport failure raises, remote rc is data** — `probe(remote, *, timeout=None) -> CompletedProcess`; 255/timeout/OSError become TransientError in the one canonical place; every remote exit code returns as data for the caller to interpret per its verb's semantics. No stdin parameter — no consumer needs it; backward-compatible to add. | raw access renamed public (classification re-implemented per caller); domain primitives like `file_exists` (one method per need) |
| 2 | **`tool()` on Runner; `factory()` a delegating preset** — `tool(cwd, tool, *args, env=, stdin=, timeout=)`; `factory()` delegates as the factory preset; `DashRunner` deleted (its only use was the instantiation site; `ztool` needs zero changes). | sibling methods with no delegation; keep the subclass |
| 3 | **No compound absorption** — the dashboard's three compounds (snapshot cat+delimiter, the python-in-sh guard, the logs pipeline) stay caller-assembled. They encode the dashboard's *read protocol*, not transport capability; each is single-use; candidate #6 may delete the snapshot read and #5 owns the log pipeline's future. `install_token` is the standing precedent: transport absorbs compounds only when they are transport's own concern. | `read_compound()` primitive (the review's shape); bounded-run primitive; full absorption |
| 4 | **Quoting goes public** — `_rp`/`_arg` become documented staticmethods `remote_path`/`remote_arg` on Runner. The exotic compounds (the concurrency guard above all) are genuinely caller business; the escape hatch is honest and near-free. | private quoting (incoherent without full absorption); module-level functions; `quote_*` or short names |
| 5 | **Delete `cat()` and `_q()`** — both verified zero callers. | keep either |
| 6 | **Byte-identical wire format** — no reordering, requoting, or restructuring of any wire string, odd bits included (trailing-space shapes of zero-arg calls survive). Both fake-ssh suites must pass unmodified: they are the behavioral net, and their catch-alls fail loud on unmatched remotes. | reshape wire in the same refactor |
| 7 | **The one behavior delta: probe classification** — `logs_tail` and `_receipt_exists` migrate to `probe`; ssh-transport failure (255) and subprocess timeout/OSError reclassify to TransientError instead of FactoryError-or-raw-escape. Rendered errors keep surfacing inline in `_logtail` — it catches both types, so the sink and the `zeroshot logs: <error>` format are unchanged — but the 255 case's *text* is the reclassified one (`ssh transport exited 255: …`), not the old `logs rc=255: …` that mislabeled ssh's own transport failure as the verb's exit status. The uncaught-exception holes close. Everything else is behavior-preserving. | keep truly raw access (the private leak persists) |
| 8 | **Direct unit tests** — new small `tests/test_transport.py`: quoting table tests (tilde forms, spaces, quotes-in-paths, non-path args) + probe classification tests against a stubbed subprocess layer. The wire suites stay as they are. | wire suites suffice |

Rulings confirmed with the design (no objection raised during grilling):

- Tool names and verbs travel **unquoted** exactly as today — they are trusted
  literals (`factory`, `zeroshot`, verb names); validation would be theater at
  this boundary, and byte-identical wire forbids a format change regardless.
- `ssh()` is untouched: it remains the raising primitive for compound remotes,
  which is what `guarded_remote`, `job_snapshot`, and `worker_probe` correctly
  use. (`job_snapshot`'s trailing `; true` already keeps it from raising.)
- `probe` and `ssh` share the one transport-classification path internally;
  the 255-means-unknown knowledge lives exactly once.
- Rollout is one PR; no state migration of any kind.

## Interface inventory — before → after

| before | after |
|---|---|
| `ssh(remote, stdin, timeout) -> str` | unchanged |
| `_ssh_remote` (private, leaked) | truly private — the raw subprocess boundary |
| — | `probe(remote, *, timeout=None) -> CompletedProcess` |
| `factory(cwd, verb, *args, env, stdin, timeout)` | unchanged signature; one-line delegation to `tool` |
| — | `tool(cwd, tool, *args, env, stdin, timeout)` |
| `_rp` / `_arg` (private, leaked) | `remote_path` / `remote_arg` — public staticmethods |
| `gh` / `mint` / `control_token` / `install_token` | unchanged |
| `cat()`, `_q()` | deleted |
| `DashRunner` | deleted; `Dash.runner = Runner(cfg)` |

## Per-site migration mapping

1. `coordinator.py:_receipt_exists` — `_ssh_remote` → `probe`,
   `Runner._rp` → `Runner.remote_path`; rc 0/1/other interpretation unchanged.
2. `dashboard.py` — `DashRunner` deleted; instantiation becomes `Runner(cfg)`;
   `ztool` unchanged (already calls `runner.tool`).
3. `dashboard.py:guarded_remote` — `_rp`/`_arg` → public names; still executes
   through `ssh()`.
4. `worker_reads.py:job_snapshot` — `_rp` → `remote_path` only.
5. `worker_reads.py:logs_tail` — `_ssh_remote` → `probe` + public names; the
   decision-7 delta.
6. `actions.py` — `_arg` → `remote_arg`.
7. `transport.py` — internals reorganized per the inventory; deletions done.

## Test strategy

- The wire-level suites (coordinator + dashboard fake-ssh) pass **unmodified**
  — they pin the byte-identical constraint and fail loud on unmatched remotes.
- New `tests/test_transport.py`: pure quoting table tests and probe
  classification tests (255 → TransientError, timeout → TransientError, remote
  rc 1/2/124 returned as data without raising).
- **Import-linter**: verify the existing contracts still pass after the
  refactor and update the config if the changed import shape trips one
  (expected: no change needed — dashboard → transport is already blessed, and
  no import reverses direction). If the layering should newly pin transport's
  independence (it imports config only), that hardening is in scope here.

## Non-goals

- `update-vms.sh` / `bootstrap-*.sh` assemble their own devenv-shell-over-ssh
  in bash; they share the invocation shape but can't share Python code.
- No co-design with candidates #5 (log pipeline) or #6 (read-only observe) —
  this design is against today's code; interactions noted above.
- `install_token`'s internal compound stays as-is (already inside Runner).
