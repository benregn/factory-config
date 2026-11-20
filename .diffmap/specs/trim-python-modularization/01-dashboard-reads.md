# ✅ Put dashboard reads and rendering in the right places

The dashboard shows the same pages as before and offers the same actions. What changed is where the reads happen: `Dash` owns them, and the job page renders data it is handed.

**Today**

`Dash` forwarded four short database methods to a module with no other callers. The job-detail view fetched the worker snapshot, the run status and the checkpoints while it built HTML, so one function both read from the worker and decided what the page said.

**Proposed**

`Dash` owns the coordinator-database reads and reads a job page's worker data in one ordered pass. The view receives that data and renders it. The overview, the job page and the action forms behave as before.

The job page's read path, before and after:

```callstack
 body = Handler._job(job_id, fresh) [[b444ec1:dashboard/dashboard.py#L363-L371]]
-├── body = job_detail(job, job_id, fresh, snapshot, ztool, hidden, button) # the view read the worker while rendering
+├── detail = Dash.job_detail_reads(job, fresh) [[b444ec1:dashboard/dashboard.py#L208-L212]]
+│   ├── snapshot = job_snapshot(runner, cache, ttl, job_dir, fresh) [[b444ec1:dashboard/dashboard_worker_reads.py#L29-L53]]
+│   ├── run_id = receipt.runId or job.run_id # the receipt is the worker truth
+│   ├── drift = receipt.runId and job.run_id and they differ
+│   ├── if run_id: status = zeroshot status run_id
+│   └── if run_id: checkpoints = zeroshot checkpoints run_id
+└── body = job_detail(job, job_id, detail, nonce) [[b444ec1:dashboard/dashboard_job_view.py#L12-L177]]
```

## What changed

**The database reads sit with their caller.** The connection setup and the three queries moved into the `Dash` methods that use them — [[b444ec1:dashboard/dashboard.py#L164-L195]] — so the `mode=ro` URI, the row conversion, the query order and the SQLite fallbacks stay as they were. The module that held them is gone, and the import list with it: [[b444ec1:dashboard/dashboard.py#L76-L82]].

**One job page's worker reads happen in one ordered pass.** `Dash.job_detail_reads` returns a small typed value — the resolved run id, the drift flag, the snapshot, the status result or error, and the checkpoint ids: [[b444ec1:dashboard/dashboard_worker_reads.py#L13-L26]]. The order is the contract. The snapshot comes first because it decides the run id; the status and the checkpoints follow, and only for a run that exists. A status failure is recorded and does not skip the checkpoints, because the resume form needs them. `fresh` reaches the snapshot and nothing else, and the snapshot still comes from the same cached transport as the rest of the dashboard's worker reads: [[b444ec1:dashboard/dashboard_worker_reads.py#L56-L94]].

**The view renders, it does not read.** The `snapshot`, `ztool`, `hidden` and `button` callbacks are gone; the view takes the job row and the typed value and returns HTML: [[b444ec1:dashboard/dashboard_job_view.py#L12-L177]]. The log url, the escaping, which actions appear and the run-id drift safeguard are unchanged — a drifted job still shows both run ids and still refuses to offer resume. The shared hidden-field and button helpers moved next to the other HTML primitives, taking the nonce as data: [[b444ec1:dashboard/dashboard_render.py#L76-L94]].

## Verify

`python3 -m unittest discover -s dashboard -q` — 34 tests, including the action suite and the launch-from-another-directory test.

Three new tests pin the read behaviour: the worker calls happen in order for a bound run, neither status nor checkpoints is asked for without a run id, and the checkpoints are still read after the status fails — [[b444ec1:dashboard/test_dashboard.py#L72-L120]]. The drift test stays as it was: [[b444ec1:dashboard/test_dashboard.py#L207-L225]].

```changes
b444ec1
dashboard/dashboard.py
dashboard/dashboard_worker_reads.py
dashboard/dashboard_job_view.py
dashboard/dashboard_render.py
dashboard/test_dashboard.py

ignore:
dashboard/dashboard_queries.py
```
