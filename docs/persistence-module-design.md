# Design: persistence as a real module (architecture candidate #1)

Status: **design confirmed 2026-12-05, not yet implemented**. Produced by a
structured grilling of candidate #1 ("make persistence a real module") from
the 2026-12-04 architecture review of the dashboard/coordinator/worker
Python — the review itself is a scratch artifact, not committed; this
document is self-contained. Note the review predates the packaging refactor:
`coordinator/` is now `factory/control/`, `libexec/` is now
`factory/worker/`, `dashboard/` is now `factory/dashboard/`. Confirmed as a
flag-day single-PR refactor. This document is the implementation contract.

## Problem statement (verified against the code at design time)

- `factory/control/storage.py` exposed four thin methods (`get`, `jobs_in`,
  `update`, `transition`) plus a **public `.conn`** — and the coordinator
  executed raw SQL through that escape hatch at **20 `execute` calls across
  11 methods** (`log`, `_create_job`, `_job_for_issue`,
  `_pre_implementation_rows`, `_turn_rows`, `_queue_turn_comment`,
  `_overlap_note`, `queue_comment`, `flush_outbox` ×9, `list_jobs`).
- Schema bookkeeping was quadruple-to-quintuple entry: CREATE TABLE (missing
  all 12 turn/stage columns) + a 19-entry hand-maintained ALTER list
  (partially redundant with CREATE) + the 41-field dataclass + the
  hand-copied `from_row` + positional INSERTs in tests. It had already
  drifted: `tracker` and `successor_of` columns exist and are never read or
  written anywhere.
- The outbox — the most invariant-dense logic in the system (kind-scoped
  bookkeeping, turn-key dedupe, collapse-to-latest, per-job ordering,
  reconcile-before-post) — had no home and was testable only through full
  tick integration.
- `db.update()` mutated the passed `Job` in place as a hidden side effect;
  the test harness carried a `refresh()` helper solely for it.
- The dashboard was a second raw-SQL consumer with its own connection
  management, coupled to incidental schema shape (`SELECT *` row dicts).
- The duplicated `_turn_frozen_context` (one copy dead) survived the
  packaging refactor — proof the god class is edited blind.

## Decisions

| # | Decision | Alternative rejected |
|---|---|---|
| 1 | **Full domain vocabulary** — every mutation intention-named; column names never cross the boundary. Parameterized reads survive (`jobs_in_states(*states)` — states are domain terms). | hybrid (generic typed `update` survives); minimal seam |
| 2 | **Outbox module** — the flush loop itself, with its ordering/collapse/dedupe/reconcile invariants, moves behind the boundary; posting is injected. | SQL-only seam, loop stays in coordinator |
| 3 | **Dashboard inside the seam**, read-only, full rows as dicts | separate raw SQL; narrow projections (scope creep) |
| 4 | **Row dataclasses are the schema truth, uniformly** — `Job`, `OutboxRow`, `EventRow`. DDL and the ensure-columns ALTER list derive from all three; the typed row↔dataclass decode runs for `Job` only (outbox/events rows are read through the dict surface). | hand-written bookkeeping; separate column-spec artifact |
| 5 | **Dead columns die by omission** — `tracker`/`successor_of` absent from derived DDL; fresh DBs never have them, existing DBs carry them inertly, no migration. | keep; DROP COLUMN migration |
| 6 | **Mutation documented + returned** — write verbs mutate the passed object as documented interface contract *and* return it; new code writes `job = store.verb(job, …)`. | hidden mutation; killed mutation (fresh objects) |
| 7 | **Tests behind the seam** — setup and assertions move off raw SQL; exactly one explicit schema-shape test (PRAGMA vs expectation) replaces the accidental positional-INSERT tripwire. The wire-level ssh/gh argv suites are untouched either way — they are the real independent channel. | keep raw SQL; split |
| 8 | **Go gets no say** — best-Python design, unconstrained by the possible port. (The Go evaluation's step 5 keeps the SQLite schema either way; the port re-implements semantics, not syntax.) | documented-spec restraint; full restraint |
| 9 | **Separate single-purpose verbs** — the coordinator composes transition + notification; no unit-of-work machinery. Idempotency (collapse-to-latest, key dedupe, cursor-after-proof) already covers the crash windows. | bundled verbs; unit-of-work |
| 10 | **Fixture functions in test-support** — compose domain verbs where a verb produces the needed state, construct rows directly where none does, fixtures earn their own small unit tests when load-bearing. No generic row writer in the storage interface. | storage-level escape hatch; no backdoor |
| 11 | **Typed boundary** — structural columns surface as Python types: `turn_stages_done` tuple, `stage_conflict` frozenset, `feedback_cursor` dict; flag columns (`turn_stopping`, `stage_conflict_posted`) surface as bool over INTEGER. Encode/decode lives only in the mapping layer. Opaque payloads (`turn_input`, comment bodies) stay strings. Timestamps stay ISO strings (scalar values, canonical format). | storage strings at the boundary |
| 12 | **TurnStore grouped facade** — turn persistence is a distinct facade within the storage layer now; candidate #2 (turn-lifecycle extraction) lifts it wholesale. | flat methods; co-designing #2 now |
| 13 | **Flag-day rollout** — one PR. Design completeness (this document) substitutes for incremental validation. | incremental region-by-region |
| 14 | **Dumb seam** — no transition-legality enforcement in persistence; that is #2/#3's job. The machine is genuinely subtle (legality depends on turn bookkeeping, not just the state column). | validated seam |
| 15 | **Close the status-comment crash hole** — see below. | accept and document the window |

Rulings confirmed with the design (no objection raised during grilling):

- Verbs take `Job` objects and return them.
- The seam owns now-stamps for its own bookkeeping columns
  (`turn_dispatched_at`, `stop_requested_at`, `token_pushed_at`); externally
  meaningful times (deadlines) still arrive as values.
- Facades own **invariants**, not columns: when one row-update spans column
  groups (intake's recovery touching turn bookkeeping), the verb lives where
  the invariant lives — no artificial decomposition into two writes.
- Contract-key translation stays in the coordinator: `factory.job/v1` keys
  (`runId`, `deliveryHead`…) are worker-contract vocabulary; the coordinator
  maps them to domain facts before calling seam verbs. The seam never sees
  the contract.
- Volatile orchestration state stays in-memory where its machinery lives,
  never persisted: turn hotness and poll dues moved into `turns.py` with
  the turn lifecycle extraction (correctly in-memory, per this ruling);
  service-assert stamps and the blocked-set memory remain in the
  coordinator. The seam owns **durable** state only.

## Module shape

```
factory/control/
  storage.py    — schema derivation, connection, row mapping, jobs/events
                  reads + verbs, record_event; the schema-shape authority
  turn_store.py — lifted out in #2: the TurnStore verbs absorbed into
                  turns.py, the file deleted
  outbox.py     — outbox module: enqueue_status, enqueue_turn_comment,
                  flush(poster, remote_probe)
```

The dashboard consumes `storage` read-only (`mode=ro`), full rows as dicts.
The import direction flips: it no longer imports the coordinator
implementation module for `EVENT_KEEP` or schema adjacency.

## Interface inventory

**Reads** (parameterized): `get` · `jobs_in_states` · `job_for_issue` (latest
attempt) · `pre_implementation_rows(repo)` · `open_pr_siblings` ·
`report_rows` · dashboard-facing `all_jobs` / `pending_outbox_count` /
`recent_events` / `job_row` (the detail page's single-row dict)

**Events**: `record_event(line)` — insert + retention trim in one commit;
the best-effort swallow lives inside (`sqlite3.Error` → rollback), so the
coordinator holds no sqlite3 reference at all.

**Job lifecycle**: `next_attempt(repo, issue_number)` (the allocation read)
+ `create_job(…, attempt, submission_key, workspace, branch, job_dir)` —
concrete values in; attempt-derived naming stays coordinator vocabulary
and `UNIQUE(repo, issue_number, attempt)` is the backstop · `enter_stage` ·
`recover_stage` (the needs-decision recovery; owns the stages-done
surgery) · `promote_to_queue` · `decline_empty_body` · `park` · `cancel` ·
`track_conflict` / `mark_conflict_posted` / `clear_conflict`

**Implementation ladder**: `mark_claimed` · `mark_staged` ·
`mark_token_pushed` · `bind_run` (RUNNING + observation fields) ·
`refresh_run_facts` (reconcile-time; writes only differing non-empty
values — an empty-string "fact" would corrupt a row, not refresh it) ·
`mark_verified` · `mark_publishing` · `mark_awaiting_review` ·
`mark_pr_merged` / `mark_pr_closed` · `mark_stopping` · `note_stop_reissued`
· `mark_failed` · `mark_needs_decision(reason)` (the transition only —
landing digests belong to `decline_failed_turn`, which owns the at-bound
landing)

**Rework**: `commit_feedback_cursor` · `begin_rework` (pending cursor +
started stamp) · `record_rework_refusal` · `mark_reworking` (the REWORKING
transition itself — needed to keep decision 1) · `bind_rework` (cursor
commit, round increment, retry reset inside)

**TurnStore**: `turn_lifecycle_rows` (the `OR turn_key IS NOT NULL` read) ·
`begin_turn` (key + cursor + freeze + seq + dispatch stamp, one row-write) ·
`note_turn_redispatched` · `commit_turn` (pending cursor → committed, stage
appended to typed stages-done, triple cleared, failures reset — one
row-write) · `clear_pending_turn` (the column triple, exactly once, here —
today it is re-implemented at four call sites) · `record_turn_failure(job,
clear_pending)` (one strike counter; whether the pending row clears is the
retire policy's knob, not a second verb) · `decline_failed_turn` (the
at-bound needs-decision landing — frozen-content digest, clear-triple
per policy) · `begin_turn_retirement` · `release_retired_turn`

**Outbox**: `enqueue_status(job, body)` (status marker embedded at
enqueue — see decision 15) · `enqueue_turn_comment(job, key, body)`
(key dedupe + hidden marker inside) · `flush(poster, remote_probe, log)`
— owns per-job ordering (`blocked_jobs`), collapse-to-latest, turn-key
dedupe, reconcile-before-post for **both** kinds (`log` is injected —
deferral/reconcile lines must reach the sink+events contract); the
`remote_probe` returns `int | None` — the status reconcile needs the
remote id to bind + PATCH. Internally writes back new status comment ids
through the jobs store (`bind_status_comment`).

**Seam-internal surface**: `_conn` / `_update` are shared by the three
modules (storage, turn_store, outbox) — they are the seam's collaborators,
and nothing outside them may touch the raw handles (the one sanctioned
exception is the decision-10 fixture layer in `tests/storage_test_support.py`,
which reaches `_conn` directly by design). Of the old public helpers
only `_update` survives, private: verbs encode through `encode_value`,
stamp `updated_at`, mutate the passed Job, return it.
`record_event` swallows its own `sqlite3.Error` + rolls back internally —
the best-effort journal policy lives in the seam, which also keeps
`import sqlite3` out of the coordinator (import-linter forbids it).

## Invariants that gain a home

- **Turn bookkeeping**: the clear-triple exists exactly once; `commit_turn`
  is the only cursor commit; retirement owns its slot-release write.
- **Outbox**: per-job ordering, collapse-to-latest, turn-key dedupe,
  reconcile-before-post — directly unit-testable in-process for the first
  time, poster/probe stubbed.
- **Schema**: one derivation — adding a column becomes: add the dataclass
  field. Nothing else.
- **Effect-ordering stays visible**: verbs document their commit semantics;
  persist-intent-before-effect and commit-cursor-after-proof remain
  coordinator-composed, unchanged from today.

## The status-comment hole (decision 15 — also a live production bug)

Turn comments carry a hidden deterministic marker
(`<!-- factory-turn:{key} -->`) and reconcile-before-post, so a crash
between POST and commit never double-posts. **Status comments have no
marker and no reconcile** — verified in current code: the sequence is POST →
write `status_comment_id` → mark outbox posted, three separate commits. A
crash after the POST lands but before the id write-back commits leaves the
remote comment existing but unknown; the next flush re-POSTs a **second**
status comment, and the first is orphaned forever, never patched again.

The fix, part of this refactor: embed
`<!-- factory-status:{submission_key} -->` (the key is already the
per-attempt unique id — several attempts share one issue thread) and
reconcile-before-post exactly like turns, but only when
`status_comment_id` is null — the PATCH path is already idempotent, so the
extra GET costs nothing in steady state. New module invariant: **no visible
duplication, ever**. Until the flag-day PR lands, the hole is open in
production.

## Test strategy

- The wire-level suites (ssh/gh argv pinning) are the behavioral backbone
  and survive unchanged.
- Outbox module invariants get direct in-process unit tests: the crash
  matrix (crash between POST and commit, duplicate suppression,
  reconcile-hit, ordering) driven with a stubbed poster/probe.
- One explicit schema-shape test pins derived DDL vs expectation; validate
  once against a copy of the production DB before deploy.
- Test fixtures move behind the seam per decision 10; raw-SQL setup and
  assertion sites (~30+) migrate to seam verbs and fixture functions.

## Rollout

One flag-day PR: schema derivation + mapping, the three modules, all ~40+
call sites, the test migration. Deploy is control-plane only, so the
worker-first ordering in `update-vms.sh` is untaxed.

## Non-goals / boundaries

No transition-legality validation (#2/#3's job); no narrowing of dashboard
reads; no worker-side changes; no jobs-table retention; no unit-of-work
machinery; no Go-shaped restraint; the single-writer operational model
(coordinator process + occasional CLI verbs) unchanged. `successor_of` dies
by omission — if it was planted intent for resume-lineage tracking, keeping
it is a one-line change to the dataclass, structurally irrelevant either
way.
