# Narrow the completion interface

[The liveness cleanup](02-worker-liveness.md) put job selection helpers back in the worker. This phase lets completion use those helpers without passing them through a dependency bag.

**Today:** `cmd_done` wires 13 fields, including nine callbacks, in [[libexec/factory_job.py#L900-L908]]. Completion receives job discovery, JSON parsing, and ledger reading through that interface alongside external operations.

**Proposed:** The CLI owns arguments and target selection. Completion owns the job lock, safety checks, and sweep. Shared helpers have one implementation and ordinary imports.

1. Move the argument parsing, default-job selection, and target checks from [[libexec/factory_done.py#L45-L93]] to `cmd_done` in [[libexec/factory_job.py#L900-L908]]. Use the worker’s own live-job and listing functions. Keep the existing help, diagnostics, exit codes, accepted flags, and distinction between no target and an invalid target. Then call the completion function with the validated job and named options. Keep lock use and release together in completion at [[libexec/factory_done.py#L94-L106]].
2. Put `_json_maybe` from [[libexec/factory_job.py#L168-L172]] in `factory_files.py`. Use a single shared ledger reader for [[libexec/factory_job.py#L384-L401]] and completion; keep it next to the worker file helpers rather than adding a one-function module. Import both helpers directly in each caller; do not import the CLI from `factory_done.py`. Pass the lock name, state directory, and work root as configuration. Remove `DoneDependencies` at [[libexec/factory_done.py#L27-L42]]; use named, typed arguments for any remaining external-operation seams needed by [[libexec/factory_done.py#L108-L152]]. In particular, keep the existing shared lineage-check behavior rather than duplicating it to remove a callback. Do not create a generic service container.
3. Preserve the sequence: select target, acquire lock, check receipt binding, evaluate run/lineage/delivery guards, then sweep only when allowed. Keep dry-run, force, archive, and checkout behavior. Keep module and script launch working; if any sibling file is added or removed, update [[nix/packages.nix#L156-L182]] in the same change.

**Verify:** Run `python3 -m unittest discover -s tests -p 'test_factory_done.py' -q` and `python3 -m unittest discover -s tests -q`. Use [[tests/test_factory_done.py#L75-L305]] to check stale binding, live or unknown lineage, and prior-delivery protection. Add CLI tests for default selection, help, invalid target, dry-run, and lock release on failure where current coverage is missing. Finish with the three discovery roots and the package check listed in [the cover](README.md).

```changes
```
