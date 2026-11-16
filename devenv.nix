# Development/testing shell for the factory itself. This is NOT the exported
# profile: importing projects get `profiles/factory/devenv.nix`. This shell
# builds the same pinned packages so a version bump or resource edit can be
# smoke-tested before any project consumes it.
{ pkgs, lib, config, ... }:

let
  factory = import ./nix/packages.nix { inherit pkgs lib; };
in
{
  # The control VM clones this repo and runs the coordinator inside
  # `devenv --profile control shell` — the same pinned-environment mechanism
  # the worker uses for `profiles.factory`.
  imports = [ ./profiles/control/devenv.nix ];

  packages = [
    factory.zeroshot
    factory.pi
    factory.tools

    pkgs.python314
    pkgs.git
    factory.ghShim
    pkgs.jq
    pkgs.bash
    pkgs.coreutils
    pkgs.curl
    pkgs.gnugrep
    pkgs.findutils
    pkgs.gnused
    pkgs.shellcheck
  ];

  env.FACTORY_HOME = "${factory.tools}/share/factory";
  env.ZEROSHOT_RESTIC = "${factory.zeroshot}/libexec/restic";
  env.FACTORY_EXTERNAL_STATE = "${builtins.getEnv "HOME"}/.local/state/factory/devenv-state/${builtins.baseNameOf (toString config.devenv.root)}";
  # Package-closure check: the real process paths, not just version strings.
  enterTest = ''
    set -euo pipefail
    zeroshot --version
    test -n "''${ZEROSHOT_RESTIC:-}" && test -x "$ZEROSHOT_RESTIC"
    pi --version
    factory doctor --tools-only
    ${pkgs.jq}/bin/jq -e . "$FACTORY_HOME/runtime/pi.json.in" >/dev/null
    test -f "$FACTORY_HOME/resources/extensions/common.ts"
    test -d "$FACTORY_HOME/resources/skills/factory-implementation"
    echo "factory environment OK"
  '';
}
