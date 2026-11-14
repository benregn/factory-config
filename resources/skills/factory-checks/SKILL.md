---
name: factory-checks
description: How to run the project's preparation and check tasks inside a factory job checkout.
---

The project defines two devenv tasks inside its `factory` profile. Run them through the registered tools (preferred), or directly when a shell is available:

- `factory_prepare` → `devenv --profile factory tasks run factory:prepare` — idempotently installs app dependencies and prepares disposable test data in this checkout.
- `factory_check` → `devenv --profile factory tasks run factory:check` — the real project checks expected before a PR.

Notes:

- Both tools run inside this job checkout. They do not need an interactive shell or global developer tools.
- Project services (for example Postgres) are configured by the project's own devenv process settings and are started/stopped by the operator for the job's duration. If a check fails because a required service is down, report that as the cause — do not claim the check passed.
- A noninteractive agent may also run the devenv command directly when the tool result suggests PATH/environment drift; report which path you used.
- Check output is evidence. Quote the failing lines verbatim in your report rather than summarizing them away.
