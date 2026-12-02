# Exported devenv module: factory packages and environment are only added
# when selected with `devenv --profile factory ...`.
{
  profiles.factory.module =
    { pkgs, config, ... }:
    let
      factory = pkgs.callPackage ../../nix/packages.nix { };
    in
    {
      packages = [
        factory.zeroshot
        factory.pi
        factory.devin
        factory.devin2api
        factory.tools
        factory.ghShim

        pkgs.git
        pkgs.jq
        pkgs.bash
        pkgs.coreutils
        pkgs.curl
        pkgs.gnugrep
        pkgs.findutils
        pkgs.gnused
      ];

      # Devenv owns the profile state path. `factory run` replaces it with
      # a symlink before submit so checkpoints don't sweep service data or
      # sockets. Projects that require a symlink-free path should use the
      # target below rather than config.devenv.state.
      env.FACTORY_EXTERNAL_STATE =
        let
          override = builtins.getEnv "FACTORY_STATE_DIR";
          root = if override != "" then override else "${builtins.getEnv "HOME"}/.local/state/factory";
        in
        "${root}/devenv-state/${builtins.baseNameOf config.devenv.root}";

      env.FACTORY_HOME = "${factory.tools}/share/factory";
      env.ZEROSHOT_RESTIC = "${factory.zeroshot}/libexec/restic";
    };
}
