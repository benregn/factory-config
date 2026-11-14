# Wiring a project into the factory

Each project keeps its own devenv, language versions, services, and tests. It
adds exactly three things: the factory input, the import, and two project-owned
tasks inside the optional profile.

## 1. `devenv.yaml` — add the input and import

Merge into the existing file; keep every current input and import:

```yaml
inputs:
  nixpkgs:
    url: github:cachix/devenv-nixpkgs/rolling
  software-factory:
    url: github:benregn/factory-config
    flake: false
imports:
  - software-factory/profiles/factory
```

Use a published, pushed factory revision — the project's `devenv.lock` pins it
for both local and VM execution. For local module development, use devenv's
input override (`devenv --override-input software-factory path:../factory-config`)
and never commit a lock that points at a local filesystem.

If a `git+file:` (or `path:`) input is used temporarily instead, note that its
lock entry carries no rev, so the devenv eval cache cannot tell when the
factory source changed — run factory shells with `--no-eval-cache` after each
factory commit, or prefer `--override-input` per invocation. This wrinkle goes
away with the locked `github:` input, which pins rev + narHash.

## 2. `devenv.nix` — define the two tasks inside `profiles.factory.module`

```nix
profiles.factory.module.tasks = {
  "factory:prepare" = {
    description = "Install app dependencies and prepare disposable test data (idempotent, no secrets).";
    exec = "project-setup"; # reuse the existing setup script
  };
  "factory:check" = {
    description = "Run the real project checks expected before a PR.";
    exec = "project-check";
  };
};
```

Rules the tasks must satisfy:

- Idempotent, noninteractive, no secrets, no production data operations.
- Run in the **job checkout** — devenv resolves `devenv.*` from the cwd, so
  nothing needs to point at the base clone.
- Reuse existing setup/check scripts. Do not duplicate application setup in
  factory code, and do not hide service startup inside these tasks: required
  services stay under the project's `processes.*`/`services.*` and are started
  explicitly (`devenv --profile factory up -d`).
- If setup unexpectedly dirties tracked files, fix the setup — do not stash or
  publish those changes.

## 3. Verify before the first run

```sh
devenv shell                        # unchanged: no factory packages/tasks
devenv --profile factory shell factory doctor
devenv --profile factory up -d      # services first — prepare may need them (e.g. Postgres)
devenv --profile factory tasks run factory:prepare
devenv --profile factory tasks run factory:check
devenv update                       # or enter any shell to refresh devenv.lock
git add devenv.yaml devenv.nix devenv.lock && git commit
```

Commit and push the import/task/lock change before any PR-delivery run: the
selected job base must contain it, and CI must still pass (the factory input is
public, so fetching it needs no credentials).

## What stays out of the project

Tools (zeroshot/pi), the wrapper, the runtime template, skills, extensions,
credential handling, and state roots all live in `factory-config`. The project
must not gain factory packages in its plain shell, agent startup hooks, or
hostname-activated behavior.
