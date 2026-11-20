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
{ inputs, lib, ... }:

let
  home = builtins.getEnv "HOME";
  factoryEnabled = home != "" && builtins.pathExists "${home}/.config/factory/config";
in
{
  imports = lib.optional factoryEnabled (inputs.software-factory + "/profiles/factory/devenv.nix");
  # ... rest of the project config
}
```

The marker is `~/.config/factory/config`, which `bootstrap-vm.sh` creates on
every machine it provisions — opting in is exactly "ran the bootstrap". With
no marker the Nix import does not fetch the private repo. Commit an up-to-date
`devenv.lock`: creating or updating the lock may still require SSH access even
without the marker. With the marker present, a fetch failure is reported by
Devenv; fix SSH access or remove the marker to opt out.

Use `devenv update software-factory` to pin a published revision. To test an
unpublished change locally on an opted-in machine, override the input for
that invocation without changing the project's pin:

```sh
devenv --override-input software-factory path:../factory-config --profile factory shell factory doctor
```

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
relocated. If you need these variables, use the function form below instead
of the attribute-set definition in step 2:

```nix
profiles.factory.module = { config, ... }: {
  tasks = {
    "factory:prepare".exec = "project-setup";
    "factory:check".exec = "project-check";
  };
  env.SOUND_SHELF_DEV_STORAGE_ROOT = "${config.env.FACTORY_EXTERNAL_STATE}/media";
  env.SOUND_SHELF_DEV_UPLOAD_ROOT = "${config.env.FACTORY_EXTERNAL_STATE}/uploads";
};
```

Use direct definitions, not `lib.mkDefault`: the base profile's own
`mkDefault` values for the same keys would collide at equal priority.

Use the `config` argument on the profile function, not the one from the
outer `devenv.nix` module. Only the profile function sees the merged
`FACTORY_EXTERNAL_STATE` value.

## 3. Verify before the first run

```sh
devenv shell                        # unchanged: no factory packages/tasks
devenv --profile factory shell factory doctor
devenv --profile factory up -d      # services first — prepare may need them (e.g. Postgres)
devenv --profile factory tasks run factory:prepare
devenv --profile factory tasks run factory:check
devenv update software-factory      # refresh this input without bumping unrelated pins
git add devenv.yaml devenv.nix devenv.lock && git commit
```

Commit and push the input/import/lock change before any PR-delivery run: the
selected job base must contain it. CI should use the committed lock and
run without `~/.config/factory/config`. On a machine without the marker,
project-defined tasks may still define a profile named `factory`, but it
won't contain the factory tools. On an opted-in machine, run them with
`devenv --profile factory shell`.

## What stays out of the project

Tools (zeroshot/pi), the wrapper, the runtime template, skills, extensions,
credential handling, and state roots all live in `factory-config`. The project
must not gain factory packages in its plain shell, agent startup hooks, or
hostname-activated behavior.
