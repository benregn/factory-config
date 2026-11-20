# ✅ Narrow the completion interface

[The liveness cleanup](02-worker-liveness.md) put job selection helpers back in the worker. This phase lets completion use those helpers without passing them through a dependency bag.

**Today**

`factory done` wires thirteen fields — nine of them callbacks — into the completion module, and the completion module asks for them back through a dependency bag: the job list, the live jobs, the JSON parser, the runs-ledger reader, the ledger guard, the GitHub client, the credential host, the executor version. The flags and the target selection travel the same way. A reader of the sweep starts at the bag and works backwards to the worker, and the worker has to know what the completion module will call back into.

**Proposed**

The CLI owns the arguments and the target: it parses the flags, picks the one live job when no job dir is given, checks the target, and calls the completion function with the validated job and named options. Completion owns the job lock, the receipt-binding check, the run/lineage/delivery guards and the sweep. The shared helpers have one implementation each and both callers import them directly — the completion module never imports the CLI back.

## What changed

**The CLI parses the flags and picks the target.** `cmd_done` in the worker reads `--force`, `--no-archive`, `--keep-checkout`, `--dry-run` and `--expect-run=`, answers `--help`, refuses unknown flags and extra arguments, and — when no job dir is given — defaults to the one live job or prints the known jobs: [[206b877:libexec/factory_job.py#L900-L955]]. The help text, the diagnostics, the exit codes and the difference between no target (a diagnostic listing the known jobs) and an invalid target (a refusal) are the ones the command always gave. It uses the worker's own `live_jobs` and `_list_known_jobs` — the helpers phase 2 brought back — so the two verbs agree on what a live job is.

**Completion keeps the lock and the gates.** `complete_job` takes the validated job, the named options and the configuration it needs (lock name, state directory, work root), takes the job lock, and releases it in the same function: [[206b877:libexec/factory_done.py#L34-L61]]. The order is unchanged: select the target, take the lock, check the receipt binding, evaluate the run, lineage and delivery guards, and sweep only when they allow it. The external operations that cannot be imported — running the executor, querying GitHub, the credential host, the executor version and the shared lineage gate — arrive as named arguments; the lineage gate stays one implementation shared with `lineage-check`, rather than a copy made to drop a callback.

**The dependency bag is gone.** `DoneDependencies` and the thirteen fields went with it, and no service container replaced them: [[206b877:libexec/factory_done.py#L34-L61]]. The JSON parser and the runs-ledger reader moved next to the other worker file helpers, so the worker and the completion module read the ledger through one reader: [[206b877:libexec/factory_files.py#L20-L47]]. Each caller imports them directly; the completion module does not import the CLI.

The call, before and after:

```callstack
 done = cmd_done(args, out) [[206b877:libexec/factory_job.py#L900-L955]]
-├── deps = DoneDependencies(jobs_root, job_lock_name, state_dir, work_root,
-│                           live_jobs, list_known_jobs, json_maybe,
-│                           ledger_run_id, run, lineage_obstruction,
-│                           gh_authed, cred_host, zs_major)
-└── return cmd_done(args, out, deps) # the module parsed the flags, picked the job
+├── parse args: --force --no-archive --keep-checkout --dry-run --expect-run=
+├── if no job dir: live = live_jobs() # the one live job, else the known jobs listed
+├── check the target: a job dir under the jobs root, or a refusal
+└── return complete_job(job, expect=..., force=..., archive=..., keep_checkout=...,
+                        dry_run=..., out=out, lock_name=..., state_dir=...,
+                        work_root=..., run=..., lineage_obstruction=...,
+                        gh_authed=..., cred_host=..., zs_major=...)
                        [[206b877:libexec/factory_done.py#L34-L61]]
```

The sweep, before and after:

```callstack
 result = complete_job(job, ...) [[206b877:libexec/factory_done.py#L34-L61]]
 ├── lock = job / lock_name
 ├── lock_acquire(lock, verb="done", pid=os.getpid(), wait=0, out=out)
 ├── try:
 │   └── return _sweep(job, expect=..., force=..., archive=..., ...)
 └── finally: lock_release(lock, os.getpid())
```

## Verify

`python3 -m unittest discover -s tests -p 'test_factory_done.py' -q` — 26 tests. The sweep guards stay where they were: stale binding, live and unknown lineage, and prior-delivery protection: [[206b877:tests/test_factory_done.py#L83-L268]].

Nine tests cover the CLI, where the coverage was missing: the default selection of the one live job, the diagnostic that lists the known jobs when there is no target, the help text, a directory that is not a job, a job outside the jobs root, unknown flags and extra arguments, the dry run, and the lock released both after a refusal and after a dry run: [[206b877:tests/test_factory_done.py#L271-L357]].

The other discovery roots pass: `python3 -m unittest discover -s tests -q` (86 tests), `python3 -m unittest discover -s dashboard -q` (34 tests) and `python3 -m unittest discover -s coordinator -q` (91 tests). No sibling file was added or removed, so `nix/packages.nix` does not change.

```changes
206b877
libexec/factory_job.py
libexec/factory_done.py
libexec/factory_files.py
tests/test_factory_done.py
```
