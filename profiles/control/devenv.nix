# Exported devenv module: defines `profiles.control`, the pinned environment the
# factory coordinator runs under on the control VM. Inactive until selected with
# `devenv --profile control ...`; importing it never changes a plain shell.
#
# Control needs no executor packages (zeroshot/pi/tools) — it never runs a job
# itself. It drives the worker's `factory` verbs over SSH argv and talks to
# GitHub through `gh` with an in-memory minted installation token.
{ pkgs, lib, ... }:

{
  profiles.control.module = {
    packages = [
      # Latest Python in the pinned nixpkgs: the coordinator is stdlib-only,
      # pinned here explicitly rather than via `python3` so the interpreter
      # contract survives future nixpkgs default bumps.
      pkgs.python314

      # Plain upstream gh — control calls api.github.com directly with
      # GH_TOKEN. It must NOT use factory.ghShim, which exists only to serve
      # repo-scoped internal proxies on the worker.
      pkgs.gh

      pkgs.openssh # ssh client: the entire worker command surface
      pkgs.sqlite # ad-hoc queries over coordinator.db (ops dashboard)

      # contrib/mint-app-token.sh requirements
      pkgs.openssl
      pkgs.curl
      pkgs.jq

      pkgs.bash
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.findutils
    ];

    # Coordinator state root; the service resolves the DB inside it.
    env.FACTORY_CONTROL_STATE = lib.mkDefault (
      let
        override = builtins.getEnv "FACTORY_CONTROL_STATE";
      in
      if override != "" then override else "${builtins.getEnv "HOME"}/.local/state/factory-control"
    );
  };
}
