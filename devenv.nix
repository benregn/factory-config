# Use --profile factory to develop and smoke-test the exported worker shell,
# or --profile control to run the coordinator and dashboard without worker tools.
{ pkgs, ... }:

{
  imports = [
    ./profiles/control/devenv.nix
    ./profiles/factory/devenv.nix
  ];

  profiles.control.module.enterTest = ''
    set -euo pipefail
    for tool in factory factory-git-credential pi zeroshot devin; do
      test ! -e "$DEVENV_PROFILE/bin/$tool"
    done
    test "$DEVENV_PROFILE/bin/gh" -ef ${pkgs.gh}/bin/gh
    python3 -c 'import sqlite3, sys; assert sys.version_info[:2] == (3, 14)'
  '';

  profiles.factory.module = {
    # Only this repo's development shell needs Python on PATH. The packaged
    # factory command already uses its own interpreter by absolute path.
    packages = [
      pkgs.python314
      pkgs.shellcheck
    ];

    enterTest = ''
      set -euo pipefail
      test -x "$ZEROSHOT_RESTIC"
      "$DEVENV_PROFILE/bin/devin" --version
      factory doctor --tools-only
      # Load the same extension path used by the worker, without credentials,
      # user settings, or model calls. Verify it actually registers with Pi.
      tmp="$(mktemp -d)"
      trap 'rm -rf "$tmp"' EXIT
      mapfile -t worker_args < <(jq -r --arg home "$FACTORY_HOME" \
        '.nodes.worker.harnessConfig.args[] | gsub("__FACTORY_HOME__"; $home)' \
        "$FACTORY_HOME/runtime/pi.json.in")
      printf '%s\n' '{"id":"check","type":"get_commands"}' \
        | (cd "$tmp" && HOME="$tmp" PI_CODING_AGENT_DIR="$tmp/agent" PI_OFFLINE=1 \
          "$DEVENV_PROFILE/bin/pi" --mode rpc --no-session --no-extensions "''${worker_args[@]}") \
        | jq -e --arg path "$FACTORY_HOME/resources/extensions/pi-devin/dist/index.js" \
          'select(.id == "check" and .success == true) |
           any(.data.commands[]; .name == "devin" and .sourceInfo.path == $path)' >/dev/null
      # Exercise shim dispatch without making a network request.
      GH_HOST=factory-test.invalid gh api meta | jq -e '.installed_version' >/dev/null
      echo "factory environment OK"
    '';
  };
}
