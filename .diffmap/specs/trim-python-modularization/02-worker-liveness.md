# ✅ Remove the liveness forwarding layer

This phase is independent of [the dashboard cleanup](01-dashboard-reads.md). The worker commands keep their arguments, output, exit codes, and safeguards; what changed is where the worker learns which jobs are still alive.

**Today**

The worker forwarded four calls to `factory_liveness.py`: the job list, the liveness basis of one job, the live jobs, and the workspace conflicts. Installing the packaged worker or copying it as an override meant shipping sibling modules beside it, and a reader had to leave the worker to learn what counted as live.

**Proposed**

The worker owns job enumeration and workspace-conflict policy directly. Its lower-level lock module and supported launch modes stay in place.

## What changed

**The liveness helpers live in the worker.** The enumeration, the live-state and held-lock check, and the workspace conflict check moved into the worker next to the lock code they read: [[f826276:libexec/factory_job.py#L435-L475]]. Sorted enumeration, receipt-or-lock liveness, workspace path resolution, self-exclusion, and the diagnostics in `ws-check` and `live-jobs` are unchanged — the helpers read the same `JOBS_ROOT` the worker already keeps, so the four forwarders became four functions.

**The two constants are defined here.** `LIVE_RECEIPT_STATES` and `JOB_LOCK_NAME` are literals in the worker rather than aliases to the deleted module: [[f826276:libexec/factory_job.py#L108-L113]]. `factory_locks.py` is untouched.

**The sibling module is gone.** `libexec/factory_liveness.py` was deleted, and both `_liveness` imports with it. The install check no longer asserts the file: [[f826276:nix/packages.nix#L155-L181]].

The worker's read of the job list, before and after:

```callstack
 live = live_jobs()
-└── return _liveness.live_jobs(JOBS_ROOT)
+├── jobs = _iter_jobs() # sorted job directories under JOBS_ROOT
+└── return [(job, basis) for job in jobs if (basis := _job_live_basis(job))]

 basis = _job_live_basis(job)
-└── return _liveness._job_live_basis(job)
+├── if lock_held(job / JOB_LOCK_NAME): return f"verb-locked ({state})"
+└── return state if state in LIVE_RECEIPT_STATES else ""
```

## Verify

`python3 -m unittest discover -s tests -p 'test_job_lock.py' -q` — 12 tests. [[f826276:tests/test_job_lock.py#L108-L167]] covers workspace conflicts, held-lock liveness, and live/stale enumeration.

The `factory-tools` install check builds the package and runs the three out-of-tree dispatch checks: the packaged worker, the copied sibling set, and a standalone sentinel override. All three pass with the deleted file gone.

```changes
f826276
libexec/factory_job.py
nix/packages.nix

ignore:
libexec/factory_liveness.py
```
