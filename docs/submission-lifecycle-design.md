# Design: one submission-lifecycle chassis under jobs and turns, and a real factory.turn/v1 (architecture candidate #3)

Status: **design confirmed 2026-12-09; implemented in two PRs — PR-1 (chassis) merged, PR-2 (contract) carries this document's accuracy amendments**.
Produced by a structured grilling of candidate #3 from the 2026-12-04
architecture review (the review itself is a scratch artifact, not committed;
this document is self-contained). Confirmed as one design implemented in two
sequenced PRs: the worker-internal chassis first, then the factory.turn/v1
contract work that spans the ssh seam. This document is the implementation
contract. No separate ADRs — this document is the decision record, matching
repo practice (as the turn-lifecycle design ruled).

## Problem statement (verified against the code at design time)

Two worker verbs — `factory/worker/job.py` (the implementation-run
submission lifecycle) and `factory/worker/turn.py` (the planning-turn
submission lifecycle) — each implement the same machine: freeze a submission,
submit it idempotently under a submission key, reconcile outcomes through a
durable receipt, replay the frozen submission to bind the truth when the
ack is lost, and stop runs with confirmation. The machines were copied and
drifted. Verified line by line at design time:

- **`receipt_state` is verbatim-duplicated** — same atomic write, same key
  schema, byte for byte.
- **`extract_run_id` drifted**: the job copy carries a fallback regex
  (`run[_-][A-Za-z0-9]+`) and a docstring explaining the conservative-bind
  rule; the turn copy lost both. Real zeroshot run ids are UUIDs (both
  regexes match them); the fallback exists for non-pure-JSON replay output.
- **The replay budget diverged in evaluation timing only**: the job copy
  reads `FACTORY_REPLAY_BUDGET` inside the reconcile loop (call time); the
  turn copy reads it at module import. Production-invisible (every verb is a
  fresh short-lived process) but it makes the turn copy impossible to drive
  in-process.
- **The stop-confirm poll drifted three ways at once**: env var names differ
  (`FACTORY_STOP_POLL_*` jobs vs `FACTORY_TURN_STOP_*` turns), the default
  budgets differ (7×3s ≈ 21s jobs vs 4×3s ≈ 12s turns), and the loop order
  is inverted (jobs sleep-first, turns check-first — an already-terminal job
  run eats one pointless 3s nap).
- **`_run` itself drifted**: the turn copy grew a `timeout` parameter; the
  job copy's `except subprocess.TimeoutExpired` is dead code — it never
  passes one.
- **The `prepared` divergence is real and correct** — the one difference the
  review rightly guessed is semantic. Jobs: bash (`bin/factory`)
  receipt-inits *before* validation and republishes multi-file artifacts
  non-atomically on rework, argv0 moving last — a crash mid-publication
  leaves a `prepared` receipt next to a *stale previous-round argv0* whose
  frozen `--submission-key` belongs to the old round. Replaying it would
  dedup-bind the wrong run, so jobs abort `prepared` receipts for operator
  inspection. Turns: the argv0 lands before the receipt even exists, files
  are written once and atomically, one freeze per key-scoped directory —
  replay is always safe, so turns replay `prepared`.
- **Stop-on-unbound is a semantic bug in the job copy**, worse than drift:
  `factory stop` on an unbound receipt calls `reconcile()`, which for a
  submitting/validated receipt *replays the frozen submission — possibly
  admitting a brand-new run — and returns without force-stopping anything*.
  An operator stop can exit 0 having created fresh spend and stopped
  nothing. The turn copy reasons about this exact hazard explicitly:
  replay binds truth ("at the price of at most a few seconds of compute"),
  force-stops whatever bound, and blind-closes the receipt as `failed` only
  when nothing bound.
- **The factory.turn/v1 contract is write-only and self-contradictory.**
  Control reads exactly five fields (`phase`, `runId`,
  `output.{body,comment}`, `terminal.status`, `note`) across three
  hand-parsed sites in `factory/control/turns.py` — with no validation of
  the contract key anywhere, unlike the job side where
  `coordinator.py:_observe` funnels and validates. `stopped`, `confirmed`,
  `redriven`, `notes` are read by nothing — not control, not tests, not the
  dashboard. The dispatch payload calls its lifecycle field `state` while
  observations call it `phase`, and the redriven payload echoes *receipt*
  state-machine words where the fresh-dispatch payload uses observation-ish
  ones. Nine ad-hoc emission sites, no builder, no field-level doc.
- **`validate_input` — the trust boundary for everything control ships
  worker-side — is asserted nowhere**: all 56 turn wire tests feed valid
  freezes. `turn-render-input` is dead plumbing: exposed in bin/factory's
  dispatch table (:1734), no caller, no test.

Corrections to the review established during grilling:

- The Go migration that motivated parts of the review is **off** (commit
  2703b7a deleted the evaluation: "focus is on improving the Python
  codebase"). The contract work stands on its own: the ssh seam is a
  version-skew boundary regardless — `update-vms.sh` deploys worker-first by
  contract, so worker and control run different versions during every
  deploy window.
- The review's four divergences understate it: `_run`, the poll order, the
  stop defaults, the receipt-init shapes, and the terminal-ok judgments
  drifted too.
- Two of the "real divergences" dissolve on inspection rather than becoming
  chassis parameters: the terminal judgment lives in the per-verb observe
  projections (outside the chassis entirely), and the `prepared` disposition
  is expressed naturally in the per-verb observe pipelines (jobs abort,
  turns replay) — the chassis primitive is caller-agnostic. The chassis is
  *simpler* than the review framed it, not more parameterized.

## Decisions

| # | Decision | Alternative rejected |
|---|---|---|
| 1 | **One design, two PRs — chassis first, then contract.** The chassis PR touches only worker internals (`factory/worker/`); the contract PR reshapes turn.py's emission sites and adds control-side validation. Sequencing avoids both PRs fighting over the same file. | one PR both layers (harder review); contract first (smaller, but the chassis is the foundation the contract documentation describes) |
| 2 | **Chassis scope: the submission-lifecycle primitives, nothing else** — receipt writes, run-id extraction, replay-and-bind with budget, the stop-confirm poll, the subprocess runner — in a new flat module `factory/worker/submission.py`, importable in-process for direct tests. Out, staying per-verb: observe projections, dispatch orchestration (freeze/validate/publish ordering), human render, lane connections, planning checkout, done/sweep/lineage, `validate_input`. | wider (unify the observe pipeline skeleton — projections genuinely differ, the skeleton shared would be a shallow abstraction); narrower (only the byte-identical pieces — leaves the replay machine, the heart of the drift, copied) |
| 3 | **Accidental divergences resolve to one behavior now, each a named deliberate one-sided change; real divergences stay per-verb and become explicit.** The four accident fixes and the one bug fix are enumerated in the named-resolutions section below. | byte-identical-even-for-accidents (preserves drift the design exists to kill); further unification of the real differences (terminal judgment is a contract-level difference, not sloppiness) |
| 4 | **factory.turn/v1 is one documented key vocabulary, sparse-by-absence.** Keys mean one thing everywhere they appear (`phase` is the lifecycle projection; the word `state` never appears in a payload); keys appear only where truthfully established — dispatch populates `phase` honestly at submit time, stop emits no `output`/`terminal` keys at all rather than fabricating nulls. The observation family is the full committed shape; action fields (`stopped`/`confirmed`/`redriven`/`notes`) are first-class documented members. | literal union-keyset-everywhere (in dict-land absent≈null for every consumer — the union keyset buys nothing but payload noise and documentation that must explain the nulls); documenting the chaos as-is |
| 5 | **Control funnels all three turn-observe consumption sites through one parse-and-validate** that checks the contract key, mirroring `coordinator.py:_observe` — a mismatch raises TransientError, deferring the row, same semantics as the job side. **And control reads `confirmed` from turn-stop results**: a confirmed stop releases the retirement in the same pass instead of waiting for the next observe cycle. | inline key checks at three sites (scatters the validation knowledge); not reading `confirmed` (leaves the retirement loop reissuing blindly when positive confirmation already arrived) |
| 6 | **Small sweeps ride the contract PR**: `validate_input` failure-mode tests (bad contract key, unsafe key, wrong stage, malformed comments) and deletion of the dead `turn-render-input` plumbing. | separate PRs (both are small enough to ride along); keeping turn-render-input (zero callers, zero tests — deletion beats preservation) |
| 7 | **Stop-on-unbound unifies on the turn flow for both verbs** — replay-bind first, force-stop whatever binds, blind-close the receipt as `failed` with the note "stopped before a run id bound" when nothing binds. The job-side change is a named bug fix. `aborted` stays reserved for "no submission was made" — the blind-close truth is weaker (a submission WAS made; the zombie window is irreducible), so `failed` is the honest word. | never blind-closing jobs (the receipt then lingers submitting until replay-budget exhaustion — strictly worse operator truth); per-verb stop semantics forever (the job behavior is a bug, not a policy) |
| 8 | **Chassis interface: flat functions with explicit parameters**, repo-native style. See the interface inventory below. | policy dataclass per verb (more structure, more indirection, no payoff at this size); a class with hook methods (foreign to the flat stdlib style; done.py's injected-callable pain shows where that leads) |
| 9 | **Test strategy: a new direct in-process chassis suite** (mirroring the test_turn_lifecycle.py pattern: fake zeroshot executables on PATH, real receipt dirs in tmp) asserting replay-bind dedup/conflict/budget/exhaustion, stop-confirm timing, and extraction layers; the wire suites pass unmodified except the harness env rename and new job-side assertions for the stop fix. | wire-only (drivability never proven — the exact friction the chassis exists to remove); backfilling job-side observe wire tests beyond the named resolutions (scope creep — the wire net is already strong there) |

Rulings confirmed with the design (no objection raised during grilling):

- **Additive-only evolution within factory.turn/v1**; breaking changes go to
  v2. Derived from the deploy ordering: `update-vms.sh` deploys worker-first
  because "new worker verbs are backward-compatible for an old coordinator,
  not the reverse". The control-side key validation is safe to land at any
  time because workers already emit the key today.
- **The zombie window is documented, not tightened.** After a blind close, a
  run may exist that no receipt binds (the replay itself admitted and lost
  its own reply — doubly unlucky). Closing it would need a submission-key
  projection in `zeroshot list` that does not exist — executor-side work,
  out of scope. Documented as the known-limit it is.
- **`--expect-run` semantics are untouched** — the operator/dashboard guard
  refuses before any of the unbound machinery is reached; the dashboard's
  consumption is preserved exactly.
- **Human rendering stays entirely in job.py** — the `Out` notes/warns, the
  rc vocabulary, and the operator-facing text are job-verb surface, not
  chassis. The chassis primitives accept an optional `out` for the job
  copy's render and emit nothing human-facing otherwise.
- **Job-side control never parses stop output** and this design keeps it
  that way: control treats rc as unconfirmed/confirmed-ish and lets the
  receipt reconcile own truth — the contract observe is the truth channel
  for jobs. The turn side differs deliberately (decision 5) because the
  turn-stop payload carries machine-readable confirmation by design.
- **Note strings are diagnostics, not wire contract** — tests assert
  substrings; the chassis owns canonical wording; minor convergence is free.

## The five named resolutions (the behavior deltas, exhaustively)

Unlike candidates #1/#2 this design is deliberately **not** byte-identical.
Every behavior change is named here; nothing else changes.

1. **Turn replay budget reads at call time** (was: module import).
   Production-invisible — every verb invocation is a fresh process — but the
   chassis suite drives it in-process. Zero production delta.
2. **Turn extraction gains the fallback regex** (the job copy's superset).
   Fires only on rc==0 replays whose output is not pure JSON — real zeroshot
   ids are UUIDs the first regex already catches, so the practical value is
   one implementation, not new production behavior.
3. **Stop-poll env vars unify to `FACTORY_STOP_POLL_TRIES` /
   `FACTORY_STOP_POLL_SECONDS`**, read at call time inside the chassis, with
   per-verb default tries preserved (7 jobs / 4 turns). The
   `FACTORY_TURN_STOP_*` names die; the test harness renames. Production
   uses defaults throughout — zero production delta.
4. **Job stop-confirm poll becomes check-first.** An already-terminal run
   stop-confirm saves one 3-second nap per stop. Tiny, one-directional. The
   unified implementation treats the budget as a time window: after the
   initial check it sleeps between checks and makes the last check exactly
   on the window boundary instead of sleeping past it. Thus the job's final
   observation still lands at 21s (not 18s), while neither verb's
   wall-clock window lengthens.
5. **Job stop-on-unbound adopts the turn flow** (decision 7). The
   admit-and-exit-0 hole closes: stop now force-stops what the replay binds
   and blind-closes hopeless receipts as `failed`. This is the only
   resolution an operator could observe as changed behavior — previously
   `factory stop` on an unbound submitting receipt could exit 0 with a fresh
   run admitted and nothing stopped.

## The chassis invariants — what `factory/worker/submission.py` owns

1. **At most one run per submission key.** The executor dedups by key; the
   chassis never constructs a new submission for an existing key — recovery
   is always the replay of the exact frozen argv.
2. **Binding is conservative.** A run id binds only from a clean (rc==0)
   submission or replay extraction. Error output can quote someone else's
   run; nothing is ever harvested from failure.
3. **Replay is bounded and the bound is durable.** Attempts persist in the
   receipt across processes; exhaustion lands the receipt `failed` with the
   detail in the note; the budget reads at call time.
4. **A stop request is not a stop confirmation.** Confirmation is a bounded
   poll of positive terminal status, reported honestly; unconfirmed is
   always visible to the caller, never smoothed over.
5. **Stop-on-unbound binds truth before closing.** Replay first, stop what
   binds, blind-close only when nothing binds — closing first would abandon
   a possibly-live run behind control's back. The residual zombie window
   (the replay admits and loses its own reply) is irreducible with the
   current executor and documented.
6. **The receipt is the durable truth, written atomically.** Observation —
   never the submit reply — is what control trusts; every transition lands
   through the one atomic writer.

## Interface inventory — before → after

`factory/worker/submission.py` (new):

```
receipt_state(dir, state, note="", run_id="")
    # byte-identical to today's copies, one home
receipt_init(dir, key, **extra_fields)
    # base shape + per-verb extras (turns pass stage/issueNumber)
extract_run_id(out, *, allow_fallback=True)
    # the job copy's superset — UUID-layer + run[_-] fallback;
    # initial-submit callers that must not bind fallback tokens pass False
run(argv, *, env=None, full_env=None, merged=False, stdin=None,
    timeout=None, cwd=None)
    # the merged _run; timeout now available to both verbs

replay_bind(dir, *, env, uncertainty, on_bind=None, out=None) -> str
    # the whole replay machine: read argv0, re-execute --detach with the
    # caller's submission env, write replay.out, extract on rc==0 only,
    # on_bind(run_id) hook on success (jobs: record delivery head),
    # attempts increment + durable budget landing on failure,
    # uncertainty entries appended to the caller's list.
    # Returns the bound run id or "".

stop_confirm(run_id, *, default_tries, default_seconds, out=None) -> bool
    # the confirm poll: unified FACTORY_STOP_POLL_* env, per-verb defaults,
    # check-first order, final check on the window boundary.
    # True = positively terminal within the window.
```

| before | after |
|---|---|
| `receipt_state` copied in job.py + turn.py | `submission.receipt_state`, one home |
| `extract_run_id` copied and drifted | `submission.extract_run_id`, the superset |
| `_run` copied and drifted (timeout/dead handler) | `submission.run`, timeout for both |
| replay machine inline in job's `reconcile` and turn's `_observe_replay` | `submission.replay_bind` — job passes `on_bind` for the delivery head + `out` for human render; turn passes neither |
| stop-confirm polls copied with inverted order and renamed env | `submission.stop_confirm` — unified env names, per-verb default tries |
| `zeroshot` argv + mutex (`submit` lock) plumbing | unchanged — already shared (`files.py`, `locks.py`) |
| `receipt-init` shape divergence (jobs bare; turns +stage/issueNumber/createdAt) | `submission.receipt_init(dir, key, **extra)` — base shape converges, extras stay per-verb |

The per-verb modules keep: observe projections and their terminal-ok
judgments, the `prepared` disposition in their observe pipelines (jobs
abort, turns replay), dispatch orchestration, validate/render verbs, and
every human-facing surface.

## The factory.turn/v1 vocabulary (the contract PR pins this field by field)

One builder inside `factory/worker/turn.py` assembles every emission; the
module docstring carries the field-level contract. Committed keys:

- `contract` — always exactly `factory.turn/v1`.
- `phase` — the lifecycle projection: `absent` (no receipt), `submitting`
  (pre-bind, covering receipt states prepared/validated/submitting),
  `active` (bound, run live), `unknown` (bound, observation failed),
  `terminal` (run finished with usable typed output), `failed` (everything
  else conclusive). The word `state` never appears in a payload.
- `runId` — the bound run id or null; binds conservatively per invariant 2.
- `output` — `{body, comment}` or null. Only finish observations carry
  the key at all — a live run has no output to ask after — and within them
  null is the definite negative answer: the run finished, but yielded no
  usable typed output (a failed run, or a terminal success whose output was
  unusable — the `output-unusable` uncertainty kind).
- `terminal` — `{status, ok}`; `ok` is exactly `status ==
  "succeeded"` with typed output present. Finish observations only, same
  rule — the key is absent everywhere else, never null.
- `note` — the emission's human-facing diagnostic: the receipt's last note
  at emission time, except in bound-stop results, which carry the stop's
  own diagnostic (the force-stop output). The blind close needs no
  override — its diagnostic IS the receipt write it just landed, so the
  two coincide in one wording. Diagnostic text, never wire semantics.
  (Since the note became wire-visible here, the binding write lands
  `run bound: <id>` as the receipt note — a bound receipt no longer claims
  to be `awaiting run id`.)
- `uncertainty` — list of `{kind, message}`; kinds:
  `submit-outcome-unknown`, `observation-failed`, `output-unusable`.
- `submissionKey`, `stage`, `turnDir` — identity fields, populated from the
  receipt where one exists.
- `observedAt` — ISO Z timestamp of the emission (parity with
  factory.job/v1; additive, enables staleness judgment).
- Action fields: dispatch results carry `redriven` (true on the idempotent
  fast path) and `notes`; stop results carry `stopped` (force-stop accepted)
  and `confirmed` — positively terminal within the poll window for a bound
  run, trivially positive for a blind close (nothing admitted, and the
  closed receipt means nothing can ever bind behind it).

Sparse-by-absence: keys appear only where the emitting verb truthfully
establishes them — the `absent` observation is minimal; stop results carry
no `output`/`terminal`; dispatch results carry `phase` as known at submit
time. The receipt-populated keys (`runId`, `note`, the identity pair) are
present wherever a receipt exists — `runId` null when nothing has bound,
`note` possibly the empty string — because there the questions are
meaningful and a definite answer exists, even a negative one. Versioning:
additive-only within v1; breaking changes mint v2.

## Control-side consumption changes (contract PR)

- `factory/control/turns.py` gains one parse-and-validate funnel used by
  `_turn_receipt_confirms_refusal`, `_observe_turn`, and
  `_observe_retirement`. Contract-key mismatch raises TransientError — the
  row defers, exactly the job side's `_observe` semantics.
- `_observe_retirement` reads `confirmed` from the turn-stop result: on
  positive confirmation the retirement releases in the same pass (key
  cleared, slot freed) instead of waiting for the next observe cycle.
  Implementation note: `runner.factory()` raises FactoryError carrying only
  stderr on nonzero exits, but turn-stop exits 1 in the "force-stop errored,
  run may already be terminal" edge while still printing its payload — and
  confirmed-in-spite-of-rc1 is exactly the edge where fast release matters
  most. The call therefore uses `Runner.factory_probe()`, the rc-as-data
  probe counterpart of `factory()` this PR adds on the candidate-#4 seam,
  sharing the one remote-string construction (`tool_remote`) so no wire
  byte differs; reading the payload only on rc==0 would discard that edge.
  Missing/unparseable `confirmed` always falls back to today's reissue
  loop — but a nonzero stop that fails to confirm is a failed stop, and
  its stderr/rc surfaces in the operator log exactly as the pre-probe
  FactoryError path used to log it. The release scoping to
  `_observe_retirement` is deliberate: `retire()` itself stays
  fire-and-forget — the two-phase bookkeeping ('stop requested' is not
  'stopped') is a designed, test-pinned property, and a confirming
  reissue releases within one observe pass anyway.
- Dispatch payloads stay unparsed — control's redrive flow already treats
  dispatch as fire-and-reconcile, unchanged.
- No other consumption widening: staleness (`observedAt`) and uncertainty
  surfacing are available to future consumers but nothing new reads them in
  this PR.

## Import-linter

No contract changes. The four pyproject contracts layer `factory.worker`
as one package-level sibling — a new module inside it is invisible to
every contract — and the control-side funnel is internal to the existing
`factory.control.turns` tier.

## Test strategy

- New `tests/test_submission.py` — the direct in-process chassis suite:
  fake zeroshot executables on PATH, real receipt dirs in tmp. Replay-bind:
  dedup-hit binding, conflict-rc never binds, budget increment across
  processes, exhaustion landing, call-time budget env. Stop-confirm:
  already-terminal fast path, slow-death poll, timeout unconfirmed.
  Extraction: both regex layers, rc!=0 never extracts.
- Wire suites (`test_factory_status_replay`, `test_factory_job`,
  `test_coordinator_turns`) pass unmodified except: the harness env rename
  (`FACTORY_TURN_STOP_*` → `FACTORY_STOP_POLL_*` in test_support.py) and new
  job-side assertions for resolution 5 (stop binds-and-stops; blind close).
- Contract PR adds: builder shape assertions (the factory.turn/v1 vocabulary
  pinned directly for the first time — keys, phase vocabulary, sparse
  absence), `validate_input` failure modes, control funnel validation
  behavior, the confirmed-read release fast path.

## Rollout

Two PRs in sequence. **PR-1 (chassis)**: `factory/worker/submission.py` +
migration of both verbs + the five named resolutions + `test_submission.py`
+ harness rename. Worker-internal only — no control change, no contract
shape change; deploy-ordering irrelevant because nothing crosses the seam.
**PR-2 (contract)**: the turn.py builder + vocabulary normalization +
control funnel + confirmed read + small sweeps. Spans the seam but is safe
under worker-first ordering: every worker-side addition is additive for old
control (it reads the same five fields), and new control tolerates old
workers because the funnel falls back exactly as today when fields are
absent.

## Non-goals

- The factory.job/v1 contract shape — unchanged; only its chassis
  primitives move house.
- The observe/projection model itself (candidate #6's scope — rich
  observations, staleness consumption, projected-phase redesign).
- The `prepared` publication choreography in bin/factory — the atomicity
  hazard is documented and its policy consequence preserved, not fixed;
  shrinking bash further is the review's broader arc, not this candidate.
- Executor-side work of any kind (the submission-key projection in
  `zeroshot list` that could close the zombie window).
- Unified admission, scheduling, or any control-plane semantic beyond the
  funnel and the confirmed read.
- Migration of `validate_input` into the chassis — it is turn-dispatch
  orchestration, out of chassis scope; it only gains tests.
