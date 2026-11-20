# Trim the Python modularization

This plan follows up on `python-modularization` at `2429e2a`. The dashboard should show the same pages and offer the same actions. Worker commands should keep their arguments, output, exit codes, and safeguards. The change is to make those paths easier to follow in the source.

1. [Put dashboard reads and rendering in the right places](01-dashboard-reads.md) — landed in `b444ec1`.
2. [Remove the liveness forwarding layer and verify worker deployment](02-worker-liveness.md) — landed in `f826276`.
3. [Narrow the completion interface](03-worker-completion.md) — landed in `206b877`.

Keep the coordinator storage and transport split, dashboard action policy, worker locks and status decoding, and test suites organized by workflow. Do not change the job contract, add a framework, or restore single-file worker distribution as part of this cleanup. Preserve standalone override scripts and the documented same-version sibling layout for overrides copied from the project.

Phase 1's page points at its own commit, `b444ec1`, and Phase 2's at `f826276`; the source ranges in the phase still to come refer to the code as it stands after Phase 2. Each phase should land separately and pass its focused tests. After all three, run the three discovery commands in [[README.md#L35-L49]] and the `factory-tools` Nix install check on a supported host. The first pass is a plan only; no application code changes are included.
