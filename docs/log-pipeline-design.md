# Design: give the log pipeline one locality and a testable home (architecture candidate #5)

Status: **design confirmed 2026-12-15; implemented with review amendments
2026-12-16**. Produced by a structured grilling of candidate #5 from the
2026-12-04 architecture review
(the review itself is a scratch artifact, not committed; this document is
self-contained). Confirmed direction: parse/reshape moves server-side into one
module emitting server-rendered rows; the browser shrinks to near-dumb plumbing.
This document is the implementation contract.

## Problem statement (verified against the code at design time)

"Render the run log" bounces across four locations in two languages:

1. `factory/dashboard/worker_reads.py:logs_tail` — the remote shell pipeline:
   `timeout`-bounded `zeroshot logs` with the producer's exit status riding
   inside the stream as a `__FACTORY_RC__` line, remote `tail -n lines+1`.
   (Transport is already `runner.probe()` — PR #18 — and is *not* part of this
   problem.)
2. `factory/dashboard/dashboard.py:_logtail` — the handler: fresh run-id
   revalidation, `\n`-only re-trim (a no-op in practice — see rulings), error
   text fallback.
3. `factory/dashboard/assets.py` — `LOG_JS`: 273 lines of browser JavaScript
   as a Python string literal doing the actual parsing: NDJSON, per-label chunk
   reassembly, balanced-bracket JSON span extraction, double-encoded payload
   unwrapping — none of it lintable or testable in this stdlib-only project.
4. `factory/dashboard/job_view.py` — the injection point.

The em-dash cutoff marker (`— stream cut off after {t}s (still live) —`) is
emitted into the text stream by `worker_reads` and byte-matched by the browser
JS with no shared definition anywhere. Nine bugfix commits cluster in this
pipeline; the eight that touched the JS string changed zero tests, while the
one Python-side fix (4c80ab4, the `\n`-only split) is the one that got tests.
The suite pins only presence (`assertIn("logRow", body)`); the stub worker's
carefully varied NDJSON fixture lines exercise no logic because the parse is
browser-side.

Facts established during grilling that shape the design:

- The Go rewrite is dead (commit 2703b7a, 2026-12-06): this is a Python-only
  future, so server-side logic carries no portability cost.
- `factory/worker/status.py` is the standing precedent: `zeroshot status` JSON
  is already decoded server-side and rendered server-side. The log panel was
  the dashboard's only browser-parsed artifact.
- Everything the log JS renders is static HTML (`<details>` trees, badges,
  fragments); only the level checkboxes and the raw toggle are interactive.
- `record.message` is a validate-gated bounded *string* in both zeroshot
  protocol generations (deployed producer: pinned v17.6.2). The JS branch
  handling object/array messages was speculative hardening (4c80ab4), never
  driven by an observed input.
- Chunking is real producer behavior but not contractual: large outputs split
  across records at ~1KB, each chunk re-carrying its `[label]` prefix as plain
  message text. Reassembly is inherently heuristic.

## Decisions

| # | Decision | Alternative rejected |
|---|---|---|
| 1 | **Server-side shaping** — parse/reshape (record splitting, chunk reassembly, payload extraction, row shaping) moves into one Python module emitting already-shaped rows; the browser shrinks to plumbing. | hybrid split (bugfix-dense logic still spread across two languages); JS test infrastructure (real new tooling in a deliberately stdlib-only project, logic still unlocalised); status quo |
| 2 | **Bug-for-bug minus the speculative branch** — port every confirmed behavior exactly: chunking, interleaving, double-encoding, spans-in-prose, fragments, redaction, CRLF, caps, ordering quirks. Drop the object/array `record.message` tree branch (proven unproducible by any deployed producer); a non-string message degrades to compact-JSON text (see rulings). | full inventory including the speculative branch; redesign-in-flight (the heuristics are scar tissue whose original failure captures are lost — re-deriving them without evidence re-litigates settled failures) |
| 3 | **Run-id → shaped rows, end to end** — the module owns the remote compound assembly, the `__FACTORY_RC__` protocol, cutoff classification, `\n`-only record splitting, NDJSON parsing, chunk reassembly, payload extraction, row shaping, and row HTML rendering. The handler becomes thin HTTP glue; `worker_reads` keeps only the unrelated snapshot/detail reads. | parse/reshape only (the cutoff marker survives as a byte-matched string crossing module boundaries; the `\n`-only rule lives in two places again) |
| 4 | **Home: `factory/dashboard/`** — the dashboard is the only consumer; half the pipeline (`worker_reads`) already lives there. `status.py`'s worker home does not transfer: the worker itself uses `status.py` (`job.py`, `observation.py`), while no worker-side code parses log streams. | `factory/worker/` |
| 5 | **Wire format: server-rendered HTML rows** — `/job/N/log` returns an HTML fragment: fully-shaped rows plus the verbatim raw tail in a hidden `<pre>`, one response. Residual browser JS is ~20 lines of plumbing: fetch-and-insert, level-checkbox show/hide, raw toggle. Escaping is the same `esc()` discipline the dashboard already applies to worker-controlled strings everywhere else. | shaped JSON rows + dumb DOM builder (retains ~100 lines of untestable browser rendering; splits render knowledge across the boundary again) |
| 6 | **Server-formatted UTC timestamps** — consistent with everything else in the dashboard (activity, db rows, deadlines all render UTC server-side). | browser-local (status quo; inconsistent with the rest of the page) |

Consequences of decisions 3 + 5, explicitly confirmed:

- **The em-dash marker dies as a wire format.** rc 124/137 classification
  directly produces a cutoff row-kind; the string is never materialized into
  the stream, so nothing is byte-matched across any boundary. (The raw view
  still shows a cutoff annotation line — see rulings — defined once, in the
  module.)
- **`__FACTORY_RC__` and the `\n`-only record-boundary rule get their single
  home** in the module.
- **Injection discipline**: the browser inserts the fragment as HTML, so an
  `esc()` lapse becomes markup injection where today the log panel is
  injection-proof-by-construction (`textContent`). Accepted because the rest of
  the job page already renders the same class of worker-controlled strings
  (verdict diagnostics, failure text) server-side through `esc()` — the trust
  pattern is unchanged, only extended to one more panel. Tests pin the escaping
  (a `<script>`-carrying payload must survive escaped into the served rows).

## Behavior inventory — the port spec

This is the exact behavior the module reproduces. Item numbering is stable for
test references. "Row" below means a shaped output row in stream order.

### Envelope (shell protocol)

E1. Remote command, byte-identical to today:
`cd {driver_dir} && { timeout -k 2s {t}s {devenv_bin} --profile factory shell zeroshot logs {run_id} 2>&1; echo "__FACTORY_RC__$?"; } | tail -n {lines+1}`,
assembled with `runner.remote_path`/`remote_arg`; probe timeout `t + 25`.
E2. Probe transport failure (ssh 255/timeout/OSError) → TransientError, as
today via `runner.probe`.
E3. Probe rc ≠ 0 or no `__FACTORY_RC__(\d+)\s*$` match at end of stdout →
`FactoryError("logs rc=…")`, as today.
E4. Marker stripped; producer rc 124/137 → the collected tail is real data,
flagged as a **cutoff** (row-kind, replacing the em-dash wire string); other
nonzero rc → `FactoryError("zeroshot logs exited …")`, as today.
E5. Handler behavior unchanged: fresh uncached snapshot read, run-id mismatch →
drift text, no run id → "no run id", verb/transport errors → inline
`zeroshot logs: …` error row. The endpoint path, method, and run-id
revalidation contract are unchanged; content type becomes `text/html`.

### Record splitting and classification (the JS `assemble`, ported)

S1. Split the tail on `\n` only — `\x85`, `\x0b`–`\x0c`, `\x1c`–`\x1e`,
`\u2028`–`\u2029` are valid unescaped inside JSON strings and must never break
a record.
S2. Whitespace-only lines are dropped entirely (not even noise rows).
S3. Per line: strip one trailing `\r` for the parse attempt only; if the line
fails to parse as JSON, or parses to a non-object / an object without an object
`record`, it is a **noise row** carrying the original unstripped line.
S4. Label extraction: `^\s*\[([^\]]{1,60})\]\s*`, rejected as a label if the
captured text contains any of `[{}",]`. Labels are case-sensitive reassembly
keys; the unlabeled stream is its own key.
S5. Chunk reassembly per key: chunks concatenate with **no separator**; when
the joined text parses as a JSON object/array, emit one payload row keyed to
the **first chunk's** record (timestamp/level/target/execution of chunk one).
S6. Continuation heuristic: with a pending chunk, if the new chunk's post-label
text starts with an uppercase letter, `{`, or `[` (`^\s*[A-Z{[]`), it is a
fresh message start — the old pending flushes as a fragment and the new line is
evaluated fresh. Otherwise it is appended as a continuation.
S7. Reassembly caps: flush as fragment after 16 chunks or 65536 joined chars.
S8. End of stream: incomplete pendings flush as fragments **after all complete
rows, in key-iteration order** — a positional quirk of the current behavior,
ported deliberately.
S9. Fresh-line evaluation: post-label text that whole-parses as a JSON
object/array → payload row; text starting with `{`/`[` that doesn't → new
pending; anything else → plain record row.
S10. `record.message` absent/null → empty string; non-string scalars/objects →
compact `json.dumps` text (**deviation from JS `String()` coercion**, which
yielded the useless `[object Object]`; the object-tree branch itself is dropped
per decision 2).

### Message-cell rendering (the JS `msgNode`/`jsonSpans`/tree, ported)

R1. Plain-record messages over 8192 UTF-16 code units are clipped to 8192
units in message-cell rendering, before that cell's parse attempts; clipped
plain text gets a muted ` …truncated` suffix. Chunk assembly and
payload/fragment text are never clipped.
R2. Whole-message JSON object/array → collapsible property tree.
R3. Double-encoding: trimmed message starting with `"` that parses as a JSON
*string* → unwrap; if the inner text parses as object/array → tree; otherwise
the message continues downstream **unquoted**.
R4. Label+opener path (reached chiefly by post-unquoting text): leading
`[label]` followed by `{`/`[` → payload portion parses whole → tree, else
fragment box.
R5. Spans-in-prose: `{`/`[` openers not hugged by a preceding `{`, `[`, `:`,
`,`, `"`, `'`; balanced-bracket matching with string/escape awareness; closer
not followed by `}`, `]`, `,`, `:`, `"`, `'`; span must parse to object/array.
At most 10 boundary-valid openers examined, at most 8 spans collected. Spans
render as trees interleaved with the surrounding prose.
R6. Fragment box: verbatim unparsable payload text in a collapsed amber
`<details>` (`JSON fragment …`).
R7. `<redacted:`-prefixed messages render muted.
R8. Property trees: objects/arrays as `key {n}` / `key [n]` collapsible
branches, first level auto-expanded; strings quoted, scalars distinguished;
the raw-text summary shows the first 90 chars.
R9. Rows: timestamp HH:MM:SS **UTC** (decision 6); uppercase level badge;
target column carries target, ` · exec-id` truncated to 14 chars with full id
on hover, and `[i,j]` map indices; `data-lv` drives filtering.
R10. Presentation cosmetics (CSS clamp, row grid, filter checkbox set
error/warn/info/debug/trace, unknown levels never hidden) unchanged.

### Raw view

W1. The hidden `<pre>` carries the verbatim tail post-rc-strip (what the wire
carried), preserving copy-paste-into-bug-report semantics.
W2. On a cutoff, one annotation line — `— stream cut off after {t}s (still
live) —` — is appended to the raw text and rendered as the cutoff row in the
structured view. The string is defined once, in the module, and never leaves
the server.

## Confirmed deviations from the current browser behavior

Three deliberate, small deviations beyond the object-branch drop — all
cosmetic or dead-code-level, each testable in the new world:

D1. Non-string `record.message` coerces to compact JSON text instead of
`String()`'s `[object Object]` / unwrapping branches (S10).
D2. Labels render uniformly as `[label] ` — the current JS inconsistently
renders `[label` (no closing bracket, no trailing space) on the post-unquoting
path only.
D3. A noise line that happens to start with `— stream cut off` no longer
inherits warn styling — the cutoff is a row-kind now, not a string match, and
the false positive was never intended behavior.

## Rulings confirmed with the design

- `/job/N/log` stays a separate fetch: its fresh uncached run-id revalidation
  on every fetch is a deliberate safety property (never another run's logs
  under stale status). Raised in round 1, uncontested.
- The remote command byte shape is unchanged (E1) — correct, already pinned by
  the fake-ssh harness, and internal restructuring downstream of `probe()`
  needs no wire change.
- The handler's `\n`-only re-trim dies: it is a no-op in the success path
  (remote `tail -n lines+1` already bounds content to `lines` once the marker
  line is stripped) and its discipline is subsumed by the module's own
  splitting.
- The pure parse/shape core and the IO edge live in one module with internal
  sections (codebase convention: `status.py`, `worker_reads.py`), pure
  functions testable without the ssh seam.
- Fixture hygiene: tests synthesize minimal reproductions of the bugfix inputs;
  real production log captures are never committed (worker logs can carry
  sensitive payloads — the redaction bound exists for a reason).
- Length limits ported from the browser follow JavaScript string semantics:
  UTF-16 code units, not Python Unicode code points. Slicing never emits half
  a surrogate pair into the response.
- R1 was corrected during implementation review: the old browser clipped only
  in `msgNode`, not in `assemble`; the first draft's claim that a valid 10KB
  JSON payload never whole-parses was therefore false. Chunk assembly must see
  the full producer text, or a completed payload would silently lose content.
- Non-string `record.message` values are coerced to compact JSON text and then
  flow through the ordinary string pipeline. The dropped branch is the
  object-specific direct tree branch; if the resulting text whole-parses under
  S9/R2, that is the normal text path, not a retained object branch.
- An empty successful tail keeps the legacy `(empty)` placeholder row in the
  structured view, but the raw `<pre>` stays verbatim/empty. W1 wins over the
  old handler's synthetic `(empty)` response body; the operator-facing row is
  preserved without fabricating wire bytes.
- The residual browser JS is a small fetch/insert/filter/toggle plumbing
  script and stays untested, as is fitting for trivial DOM wiring; everything
  it wires is server-rendered and server-tested.
- Fetch failure in the browser still renders a plain error row.

## Test strategy

New `tests/test_logpipe.py`:

- **Table-driven shaping tests** over the pure core — the bugfix cluster as
  direct assertions: payloads chunked across two/three records; interleaved
  labels; `\u2028` inside a JSON string; truncated fragments (clean-start
  chunk, mid-structure continuation); double-encoded payload; double-encoded
  plain prose; spans-in-prose (multiple spans, boundary rejections);
  redacted-message muting; CRLF; noise lines; whitespace-only lines; the 16/64KB
  caps; fresh-message-start flush; end-of-stream fragment positioning; label
  rejection on structure characters; the 8192 clip; exec-id truncation;
  escaping (`<script>` in a payload must be escaped in served rows).
- **Protocol tests**: the remote command byte shape; rc classification table
  (0 / nonzero / 124 / 137 / missing marker / probe failure).
- The existing fake-ssh dashboard suite keeps pinning transport, drift refusal,
  and the timeout-wrapped wire string; its c1–c7 fixture lines now assert
  shaped output end-to-end for the first time. `assertIn("logRow", body)` and
  the other pins of the inline-JS era are replaced by pins of the server-rendered
  fragment contract.

## Interface sketch (implementation contract, not literal code)

```
factory/dashboard/logpipe.py
  — constants: rc-marker protocol, cutoff annotation, caps, regexes
  — build_remote(cfg, runner, t, run_id, lines) -> str        (pure)
  — classify(stdout, probe_rc) -> tail text + cutoff flag     (pure; raises per E3/E4)
  — assemble(text) -> items                                   (pure; S1–S10)
  — shape/render items + cutoff -> HTML fragment rows         (pure; R1–R10, W2)
  — render_raw(tail_text, cutoff) -> escaped <pre> body       (pure; W1–W2)
  — log_fragment(runner, cfg, log_timeout, run_id, lines) -> html   (the IO edge)
```

`dashboard.py:_logtail` keeps run-id resolution/revalidation and delegates;
`job_view.py` embeds the containers and the residual plumbing script;
`worker_reads.py` loses `logs_tail` and shrinks to snapshot/detail reads.

## Non-goals

- No change to transport (`probe` is settled) or to `zeroshot` itself.
- No auto-refresh or live-following of logs — fetch-on-load semantics unchanged.
- No redesign of the heuristics (decision 2); simplification is a later,
  separately-testable change if ever wanted.
- No co-design with candidate #6 (machine-contract reads) beyond noting the
  precedent this sets for server-side shaping.
- No JS test infrastructure: the residual JS is deliberately trivial.
