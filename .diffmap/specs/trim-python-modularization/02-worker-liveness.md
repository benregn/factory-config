# Remove the liveness forwarding layer

This phase is independent of [the dashboard cleanup](01-dashboard-reads.md).

**Today:** The worker has four forwarders into `factory_liveness.py`. Installing the packaged worker or copying the worker as an override requires shipping sibling modules.

**Proposed:** The worker owns job enumeration and workspace-conflict policy directly. Its lower-level lock module and supported launch modes stay in place.

1. Move enumeration, live-state and held-lock checks, and workspace conflict checks from [[libexec/factory_liveness.py#L13-L56]] into the worker block at [[libexec/factory_job.py#L437-L450]]. Use the existing `JOBS_ROOT` there. Define `LIVE_RECEIPT_STATES` and `JOB_LOCK_NAME` in the worker instead of aliasing them in [[libexec/factory_job.py#L105-L115]]. Remove both `_liveness` imports in [[libexec/factory_job.py#L71-L91]] and delete `factory_liveness.py`. Keep sorted enumeration, receipt-or-lock liveness, workspace path handling, self-exclusion, and diagnostics. Leave `factory_locks.py` alone.
2. Update the install check at [[nix/packages.nix#L156-L182]]: drop the deleted file assertion and retain all three out-of-tree checks (packaged worker, copied sibling set, standalone sentinel override). Keep dispatch in [[bin/factory#L224-L230]] unchanged. Keep the guidance in [[README.md#L46-L49]]: copy the matched sibling set, not a lone project entry script. Do not fall back to imports from a different installed version.

**Verify:** Run `python3 -m unittest discover -s tests -p 'test_job_lock.py' -q`; [[tests/test_job_lock.py#L108-L167]] covers workspace conflicts, held-lock liveness, and live/stale enumeration. Run the `factory-tools` install check to validate both packaged and override dispatch.

```changes
```
