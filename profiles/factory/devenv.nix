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
      factory.ghShim # `gh` that answers meta/graphql for repo-scoped proxies
      pkgs.jq
      # Job-record implementation module is stdlib Python (like the
      # coordinator); pinned explicitly rather than via `python3` so the
      # interpreter contract survives nixpkgs default bumps.
      pkgs.python314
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
    #
    # Projects that require canonical (symlink-free) storage paths must point
    # their roots at FACTORY_EXTERNAL_STATE — the resolved target of that
    # symlink — never at config.devenv.state, which has a symlink ancestor
    # once relocated. Matches the path bin/factory computes at run time;
    # FACTORY_STATE_DIR is honored when exported into the shell env.
    env.FACTORY_EXTERNAL_STATE =
      let
        override = builtins.getEnv "FACTORY_STATE_DIR";
        home = builtins.getEnv "HOME";
        root = if override != "" then override else "${home}/.local/state/factory";
      in
      "${root}/devenv-state/${builtins.baseNameOf (toString config.devenv.root)}";

    # Immutable resource bundle (runtime template, skills, extension, docs).
    env.FACTORY_HOME = "${factory.tools}/share/factory";
    # Pinned restic sidecar (the zeroshot wrapper also sets this for its own
    # process; exporting it keeps doctor/debugging honest about which restic
    # runs — never an ambient PATH restic).
    env.ZEROSHOT_RESTIC = "${factory.zeroshot}/libexec/restic";
  };
}
