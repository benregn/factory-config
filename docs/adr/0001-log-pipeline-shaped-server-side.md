# Log pipeline shaped server-side, browser reduced to plumbing

The dashboard's run-log parsing (NDJSON splitting, chunk reassembly, JSON
payload extraction) moved out of 273 lines of untestable browser JavaScript
into one Python module (`factory/dashboard/logpipe.py`) that emits
server-rendered HTML rows; the browser keeps only ~20 lines of fetch/filter/
toggle plumbing. The wire format of `/job/N/log` changed from a verbatim text
tail to a shaped HTML fragment, and the byte-matched em-dash cutoff marker was
replaced by a structured row-kind classified server-side.

## Considered Options

- **Browser parsing + JS test infrastructure** — rejected: the project is
  deliberately stdlib-only; adding a JS runtime and test runner is real
  infrastructure for 273 lines of code, and the logic still has no single
  locality.
- **Hybrid split** (server normalizes the envelope, browser keeps payload
  presentation) — rejected: it splits the bugfix-dense logic across two
  languages again, which is the original defect.

One deliberate cost, accepted consciously: the browser inserts the fragment as
HTML, so the log panel is no longer injection-proof-by-construction
(`textContent`-only) — it now relies on the same server-side `esc()` discipline
the rest of the dashboard already applies to worker-controlled strings.
Escaping is pinned by test. Full behavior spec: `docs/log-pipeline-design.md`.
