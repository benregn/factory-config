# Wiring a project into the factory

Each project keeps its own devenv, language versions, services, and tests. It
adds exactly three things: the factory input, a conditional import, and two
project-owned tasks inside the optional profile.

## 1. `devenv.yaml` — add the input only

Merge into the existing file; keep every current input:

```yaml
inputs:
  nixpkgs:
    url: github:cachix/devenv-nixpkgs/rolling
  software-factory:
    url: git+ssh://git@github.com/benregn/factory-config
    flake: false
```

**Do not add the profile to yaml `imports:`.** Yaml imports resolve the input
path eagerly, so every consumer of the project's devenv — including CI, which
has no credentials for this private repo — would fail just to evaluate. The
import happens conditionally in `devenv.nix` (next step).

## 1b. `devenv.nix` — import the profile only where the factory is installed

```nix
{ pkgs, lib, config, ... }:

let
  factoryLocked =
    let lock = builtins.fromJSON (builtins.readFile ./devenv.lock);
    in lock.nodes.software-factory.locked or null;
  factorySrc =
    if factoryLocked != null
       && builtins.pathExists "${builtins.getEnv "HOME"}/.config/factory/config"
    then builtins.fetchTree {
      type = "git";
      inherit (factoryLocked) url rev narHash;
    }
    else null;
  factorySrcOk =
    factorySrc != null && (builtins.tryEval (builtins.deepSeq factorySrc.outPath true)).success;
in
{
  imports = lib.optional factorySrcOk (factorySrc + "/profiles/factory/devenv.nix");
  # ... rest of the project config
}
```

The marker is `~/.config/factory/config`, which `bootstrap-vm.sh` creates on
every machine it provisions — opting in is exactly "ran the bootstrap". With
no marker the fetch thunk is never forced: CI and other machines evaluate the
project without the private repo and without credentials. `tryEval` degrades
to "no profile" rather than a broken eval if the fetch still fails (e.g. no
SSH access on an opted-in machine). The lock stays the single source of truth
for the pinned revision — `devenv update software-factory` works unchanged.

Use a published, pushed factory revision — the project's `devenv.lock` pins it
for both local and VM execution. For local factory development, temporarily
replace the `builtins.fetchTree` in the project's `devenv.nix` with a path
literal (`factorySrc = if ... then ../factory-config else null;`) and never
commit it — the lock entry keeps honest provenance for everyone else.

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

### Canonical storage roots

Before submit, `factory run` replaces the profile state directory
(`<checkout>/.devenv/profiles/factory/state`) with a symlink into
`$FACTORY_STATE_DIR/devenv-state/<checkout-name>` so service state stays out
of the workspace checkpoint sweep. The resolved target is exported to the
profile as `env.FACTORY_EXTERNAL_STATE`. Projects that validate canonical
(symlink-free) storage paths must point those roots at the resolved location
rather than at `config.devenv.state`, which has a symlink ancestor once
relocated:

```nix
profiles.factory.module.env =
  let
    stateRoot =
      let override = builtins.getEnv "FACTORY_STATE_DIR";
      in if override != "" then override
         else "${builtins.getEnv "HOME"}/.local/state/factory";
    external = "${stateRoot}/devenv-state/${builtins.baseNameOf (toString config.devenv.root)}";
  in
  {
    SOUND_SHELF_DEV_STORAGE_ROOT = "${external}/media";
    SOUND_SHELF_DEV_UPLOAD_ROOT = "${external}/uploads";
  };
```

Use direct definitions, not `lib.mkDefault`: the base profile's own
`mkDefault` values for the same keys would collide at equal priority.

A profile module's own env cannot be read back via `config.env` at that
level, so the project mirrors the layout — the comment in
`profiles/factory/devenv.nix` documents the same computation.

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

Commit and push the input/import/lock change before any PR-delivery run: the
selected job base must contain it, and CI must still pass — it will, because
the profile import is gated on `~/.config/factory/config`, which exists only on
bootstrapped machines. `factory` commands exist only inside
`devenv --profile factory shell`; on a machine without the marker the profile
simply doesn't exist, which is the correct signal to run the bootstrap first.

## What stays out of the project

Tools (zeroshot/pi), the wrapper, the runtime template, skills, extensions,
credential handling, and state roots all live in `factory-config`. The project
must not gain factory packages in its plain shell, agent startup hooks, or
hostname-activated behavior.
