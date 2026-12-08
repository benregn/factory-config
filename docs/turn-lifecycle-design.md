# Design: extract the turn lifecycle as an invariant-owning module (architecture candidate #2)

Status: **design confirmed 2026-12-08, not yet implemented**. Produced by a
structured grilling of candidate #2 from the 2026-12-04 architecture review
(the review itself is a scratch artifact, not committed; this document is
self-contained). Confirmed as a single-PR refactor with byte-identical
behavior. This document is the implementation contract.

## Problem statement (verified against the code at design time)

The turn lifecycle — the state machine that runs the scoping/planning
conversations — lives as a ~510-line region of the 2103-line
`factory/control/coordinator.py` (:788–:1299), plus touchpoints in intake
(:392, :552, :662), the in-flight count (:1298), and the claim filter
(:1316). Candidate #1 (persistence) already centralized the *writes* to the
nine turn-bookkeeping columns behind TurnStore's intention-named verbs, so
the review's original "scattered columns" argument has changed shape. What
remains, verified line by line:

- **The turn never exists as an object.** Its key, directory, freeze, and
  stopping flag are separate row columns re-derived per use: `turn_dir` is
  stringly-rebuilt from the same f-string at exactly 4 sites (:1005, :1022,
  :1106, :1125); the freeze JSON is re-parsed at 3 sites (`_turn_frozen_context`,
  the strike's digest computation, `_redrive_turn`); the
  `"scoping" if state == SCOPING else "planning"` derivation is duplicated in
  trigger and dispatch.
- **Retirement semantics are re-explained across ~7 sites**: the three intake
  callers (each carrying its own `if job.turn_key` guard), `claim_queued`'s
  filter, `_in_flight_count`'s overlap comment, `_advance_turn_one`'s guard,
  `_observe_retirement`'s drop-by-design. The rule "a held key — including a
  retiring one — owns a worker slot until the run is proven terminal" is
  nowhere stated and everywhere re-implemented.
- **Reads of turn state cross every boundary**: `job.turn_key` truthiness is
  consulted at 5 sites outside the turn region; nothing protects the next
  site from appearing.
- **Admission control is smeared**: `_in_flight_count` counts implementation
  rows plus every key-holding row; the turn gate re-counts live per row
  inside the pass; `claim_queued` re-filters; and "turns admit first" exists
  only as the emergent fact that `tick()` calls `advance_turns()` before
  `claim_queued()` — load-bearing call order, undocumented as policy.
- **The machinery is reachable only through full-tick integration**: the 56
  turn tests are strong (wire-level ssh/gh argv, byte-compared stdin freezes,
  row assertions) but drive everything through the whole coordinator, and 14
  assertion sites reach into coordinator privates (`_turn_poll_due` ×9,
  `_turn_activity` ×3, `_turn_trigger` ×1, `advance_turns` ×2) — the test
  friction the review predicted is already the norm.

Two corrections to the review and the original brief, established during
grilling: the review's `_turn_frozen_context` duplication proof point was
already fixed in candidate #1's M3; and `_receipt_exists` is *implementation*
ladder machinery, not turn machinery — the turn lifecycle never touches
Runner privates, so the #2/#4 ordering interaction is near-zero (disjoint
regions, disjoint verbs; at worst textual merge conflicts). Ordering between
the candidates is free.

## Decisions

| # | Decision | Alternative rejected |
|---|---|---|
| 1 | **Absorb — TurnStore lifts into the turn module wholesale** (persistence decision 12's literal reading). The module becomes the third seam collaborator beside `storage`/`outbox` — it uses the seam handles directly; turn columns are written in exactly one module with zero exceptions. `enqueue_turn_comment`/`enqueue_status` arrive as injected callables (the facade tier forbids sibling imports; the injection is precedented by Outbox's poster/probe/log). The deletion test is the review's own criterion: post-extraction TurnStore's only consumer would be the lifecycle module — a shallow module — while absorption makes everything a turn is (write shapes AND effect ordering) one module's knowledge for the first time. | composition tier (`turns` importing turn_store + outbox): leaves turn_store single-caller shallow and splits the invariants across two files |
| 2 | **Interface — the four verbs, module pulls its rows**: `advance(*, fast=False, impl_inflight)` · `retire(job, why)` · `occupancy()` · `holds_live_turn(job)` — plus `recover_stage` per decision 5. Row selection (`state IN pre-implementation OR turn_key IS NOT NULL`) is the module's own knowledge with no other consumer; nothing turn-shaped crosses the boundary. `retire` no-ops harmlessly when no turn is in flight, so intake's three guards drop. `occupancy()` counts every key-holding row, retiring included — key presence exactly means "a run may exist worker-side". | the review's literal `advance(rows)` sketch (duplicates the selection knowledge in caller and callee); richer surface |
| 3 | **Admission — temporal priority, deliberate and documented**: `tick()`'s ordering (turn pass before claim) stays the mechanism, now stated as policy in code and doc; the composition `impl + turns.occupancy()` lives once in the coordinator; zero behavior change. The deepening win lands regardless: slot accounting stops being smeared — the turn half gets one home in the module (its own gate uses the same `occupancy()`), the implementation half stays a states constant. | unified admission pass (a real semantic sharpening of same-tick slot reuse — but a behavior delta inside a pure refactor; rides its own commit if ever wanted); strict cross-tick priority (starvation-shaped in hot conversations) |
| 4 | **The disciplined issue-thread fetch stays at the composition root** — the coordinator keeps the one implementation (`--method GET`, page flattening, empty-means-inconclusive) and injects it into the module as `fetch_comments`; the outbox marker probe keeps using it directly. Module ownership would invert the dependency for a generic effect; copying it is the drift disease verbatim. | module owns the fetch; each side copies |
| 5 | **`recover_stage` migrates into the module** — intake composes `turns.recover_stage(job, stage, digest=…, issue_url=…)`. The write is atomic across state + digest + url + stages-done surgery + budget reset, and the reset exists only because of turn semantics (first-turn-per-stage, the failure budget) — the invariant is turn-shaped. Precedent already exists: `decline_failed_turn` writes across the same groups because its invariant spans them. Splitting into two writes is technically crash-safe in reset-then-transition order but demotes an invariant into a composition discipline a future caller can forget. | documented exception in storage (invites the next exception) |
| 6 | **Effects wiring, constructor-injected at boot**: `TurnLifecycle(cfg, db, runner, *, fetch_comments, enqueue_turn_comment, enqueue_status, log)` — `db` the Database handle (seam collaborator), `runner` the shared instance, the enqueues bound outbox methods. `impl_inflight` arrives as a per-call parameter on `advance`, not an injected callable — the data flow is visible in the signature and the value is constant within a pass. | narrow effect protocols per concern (boilerplate without payoff); importing runner directly (kills in-process driving) |
| 7 | **Naming**: file `factory/control/turns.py`; class `TurnLifecycle`; internal projection type `Turn`; coordinator attribute `self.turns` (unchanged — most call sites keep their shape). `TurnStore` disappears as a name. | class `Turns` (drops the lifecycle word the review and glossary lean on) |
| 8 | **Tests — wire suites preserved plus a small direct suite**: the 56-test wire suite passes unmodified except the 14 private touchpoints migrating mechanically to `coord.turns.*`; new small `tests/test_turn_lifecycle.py` drives the module in-process (fake runner, real sqlite) — the review's promised leverage ("trigger/apply/retire asserted without standing up intake labels") proven in the PR, minimal duplication. | wire suites only (drivability satisfied by construction but never proven) |
| 9 | **Rollout — one PR, sequenced commits**. The halfway state of a two-PR split (store relocated, logic still in the coordinator) has no independent value; review-ability is served by commit sequencing. Behavior is byte-identical throughout, so the wire-suite net protects every commit. | two PRs — relocation then machinery |

Rulings confirmed with the design (no objection raised during grilling):

- **Byte-identical behavior**: same ssh argv, same stdin freeze bytes, same
  gh argv, same DB writes, same log lines. The extraction is a refactor;
  improvements ride separate commits if ever. This includes NOT adding the
  missing turn-contract validation (`factory.turn/v1` is emitted worker-side
  but unchecked control-side — that asymmetry is candidate #3's scope) and
  preserving the `shortcut:` non-atomic application as-is.
- The `Job` row still physically carries the turn columns — the shared
  blackboard; unsharing it is schema surgery, out of scope. The discipline is
  that no code outside the module *reads* them for decisions — enforced by
  the small surface and review, not by types.
- Volatile state (`_turn_poll_due`, `_turn_activity`, `_turn_blocked`) moves
  with the machinery — correctly in-memory, per the persistence design's
  durability ruling; the hot-window cadence and fast-pass semantics
  (no observation in fast passes) are preserved exactly.
- The per-row error envelope lives inside `advance`; the coordinator's tick
  and fast-pass composition (including the fast-pass exception envelope in
  `loop()`) is unchanged.
- No separate ADRs — this document is the decision record, matching repo
  practice.

## The invariant inventory — the contract `TurnLifecycle` owns

Each invariant is verified current behavior; the design change is that for
the first time each has exactly one home.

1. **Exactly-once digest, crash-safe.** The comment cursor commits exactly
   once per accepted output, inside the same row-write that clears the turn.
   Never for a redispatch, a refusal, a crash, or a retirement. Comments
   arriving mid-turn belong to a later batch — never digested twice, never
   silently dropped.
2. **Freeze integrity.** Captured once at dispatch — issue view, the whole
   thread, the batch watermark — and persisted before the dispatch effect
   fires. Every redrive replays it byte-identical. Application re-validates
   the live stage and body against the frozen ones before mutating anything,
   because a stage swap or promotion can intervene between dispatch and
   application; a mismatch drops the output without penalty.
3. **At most one live turn per job.** A held key means exactly: a run may
   exist worker-side. No second dispatch while a key is held; the key clears
   only inside the module — never at intake, never anywhere else.
4. **Retirement is conclusive and patient.** It begins at intake
   (park/cancel/promote) or the deadline pass; a stop request is issued once;
   the key — and the worker slot — release only on confirmed-terminal
   observation or a confirmed stop. Output finishing mid-retirement is
   dropped by design. Strikes never land on a retiring turn; hitting the
   failure bound declines the job into needs-decision, because the output
   can never apply and retries can never help.
5. **Refusal is a crash, never a rejection.** A refused or uncertain dispatch
   receipt is answered with a byte-identical redrive after the window
   expires — never a new freeze. The loss is one strike against the budget.
6. **The failure budget is consecutive and reset by success or fresh human
   content.** Every terminal failure shape — crashed, failed, unusable
   output, over-deadline, refused dispatch — is one strike. At the bound the
   job lands in needs-decision, and the status comment explaining the stall
   rides in the same flush batch as the terminal turn comment when both are
   pending — no unexplained silence.
7. **Admission is one accounting with documented temporal priority.** A
   worker slot is occupied by an implementation run or by any key-holding
   turn, retiring included. Total occupancy = implementation in-flight +
   key-holding rows. Within a tick turns admit before queued implementations
   because the turn pass runs first — deliberate policy, documented in code
   and doc, not emergent ordering; across ticks nothing is preempted. A turn
   is never claimed as implementation work.
8. **Cadence follows conversation heat.** Cold threads poll once a tick;
   comment activity opens a hot window (~60 s) in which the loop's fast
   passes poll every few seconds; the window slides with new activity.
9. **Turn comments are durable, ordered, exactly one per turn.**
   Marker-keyed, enqueued at apply time, never collapsed, deduped by key at
   enqueue; the cursor commit carries the comment's id and body inside the
   row-write that clears the turn.

## Interface inventory — before → after

| before | after |
|---|---|
| `TurnStore` (seam facade, 9 verbs + `turn_lifecycle_rows`) | absorbed into `TurnLifecycle`; the file deleted |
| `Coordinator.advance_turns(fast)` | `turns.advance(*, fast=False, impl_inflight)` — pulls its own rows |
| `Coordinator._retire_turn(job, why)` + intake's `if job.turn_key` guards | `turns.retire(job, why)` — no-op when nothing in flight; guards drop |
| `job.turn_key` reads at :392/:552/:662/:1298/:1316 | `turns.holds_live_turn(job)` / `turns.occupancy()` / internalized |
| `Coordinator._in_flight_count` | stays — becomes `len(impl rows) + turns.occupancy()` |
| `storage.recover_stage` | `turns.recover_stage(job, stage, *, digest, issue_url)` |
| `_turn_poll_due` / `_turn_activity` / `_turn_blocked` dicts | move with the machinery |
| `Coordinator._issue_comments` | stays at the composition root; injected as `fetch_comments` |
| `enqueue_turn_comment` / `enqueue_status` (outbox) | unchanged — injected into the module as bound methods |
| turn_dir built at 4 sites, freeze parsed at 3 sites | internal `Turn` projection — each exists once |

The constructor: `TurnLifecycle(cfg, db, runner, *, fetch_comments,
enqueue_turn_comment, enqueue_status, log)`.

## Import-linter

`factory.control.turns` replaces `factory.control.turn_store` in the facade
tier of the layers contract (sibling of `outbox`, sibling imports still
forbidden — hence the injected enqueues) and in the dashboard forbidden
contract. No other contract changes.

## Test strategy

- The wire-level suites pass **unmodified** except the 14 private touchpoints
  in `tests/test_coordinator_turns.py`, which migrate mechanically to
  `coord.turns.*`. They are the behavioral net: exact ssh argv, byte-compared
  stdin freezes, gh argv, row-column assertions, real `factory/worker/turn.py`
  on the fake worker.
- New small `tests/test_turn_lifecycle.py`: drives the module in-process with
  a fake runner over a real sqlite — trigger/apply/retire/strike through the
  module interface, proving the drivability the extraction exists for.
- The fixture layer (`tests/storage_test_support.py`) is untouched — it seeds
  rows raw by design, seam-free, as the persistence design ruled.

## Non-goals

- The missing control-side validation of `factory.turn/v1` (candidate #3's
  scope — the asymmetry is documented, not fixed, here).
- The `shortcut:` non-atomic application — recorded, unchanged.
- Unified admission-pass restructuring or any scheduling semantic change.
- Unsharing the `Job` row / schema surgery of any kind.
- Worker-side changes of any kind — `factory/worker/turn.py` is untouched.
- Any coupling to candidate #4 (Runner interface) beyond textual merge
  adjacency — the regions and verbs are disjoint, ordering is free.
