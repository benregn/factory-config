# Exported devenv module: defines `profiles.factory`, which stays inactive until
# selected with `devenv --profile factory ...`. Importing this file in a project
# never changes its plain `devenv shell`; inactive imports may still be fetched
# and evaluated, which is expected and harmless.
#
# The module carries every factory-specific package, env setting and hook. It
# does not launch agents, start services, or activate itself on any hostname.
{ pkgs, lib, config, ... }:

let
  factory = import ../../nix/packages.nix { inherit pkgs lib; };
in
{
  profiles.factory.module = {
    packages = [
      factory.zeroshot
      factory.pi
      factory.tools

      # Executor + wrapper requirements, pinned by the project's lock.
      pkgs.git
      pkgs.gh
      pkgs.jq
      pkgs.bash
      pkgs.coreutils
      pkgs.curl
      pkgs.gnugrep
      pkgs.findutils
      pkgs.gnused
    ];

    # NOTE: DEVENV_STATE cannot be relocated from here. devenv pins profile
    # state to <root>/.devenv/profiles/factory/state after module evaluation,
    # overriding both `devenv.state` and the environment. `factory run`
    # replaces that dir with an out-of-workspace symlink before submit so
    # zeroshot's checkpoints never sweep service sockets/data files.

    # Immutable resource bundle (runtime template, skills, extension, docs).
    env.FACTORY_HOME = "${factory.tools}/share/factory";
    # Pinned restic sidecar (the zeroshot wrapper also sets this for its own
    # process; exporting it keeps doctor/debugging honest about which restic
    # runs — never an ambient PATH restic).
    env.ZEROSHOT_RESTIC = "${factory.zeroshot}/libexec/restic";
  };
}
