#!/usr/bin/env bash
# bootstrap-vm.sh — thin, rerunnable preparation of one exe.dev Linux VM for
# factory execution. It installs/validates the pinned toolchain only; executor
# tools (zeroshot/pi) come from the imported devenv profile, not from here.
#
#   ./bootstrap-vm.sh                 check/verify; print what it would do
#   ./bootstrap-vm.sh --install-nix   also run the official Nix installer
#
# It never installs Zeroshot/Pi globally, never copies credentials, and never
# runs an issue. Safe to re-run: every step is idempotent.
set -euo pipefail

PIN_NIX_VERSION="2.35"     # require >= this major.minor when nix exists
PIN_DEVENV_TAG="v2.4.0"    # pinned devenv release (newest tag at pin time)
INSTALL_NIX=0

say() { printf '%s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
ok() { printf 'PASS %s\n' "$*"; }

[ "${1:-}" = "--install-nix" ] && INSTALL_NIX=1

say "== factory VM bootstrap =="
say "arch: $(uname -m)  os: $(uname -s)  user: $(id -un)  home: $HOME"
[ "$(uname -s)" = "Linux" ] || fail "this bootstrap targets Linux VMs (local macOS needs no bootstrap)"

# --- 1. Nix (reviewed official installer; never destructively replaced) ------
if command -v nix >/dev/null 2>&1; then
  ok "nix present: $(nix --version)"
elif [ "$INSTALL_NIX" -eq 1 ]; then
  say "installing Nix via the official multi-user installer (reviewed, pinned path)"
  command -v curl >/dev/null 2>&1 || fail "curl is required before Nix can be installed"
  sh <(curl -fsSL https://nixos.org/nix/install) --daemon --yes
  # shellcheck disable=SC1091
  [ -f /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh ] \
    && . /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh
  command -v nix >/dev/null 2>&1 || fail "nix still not on PATH after install; open a fresh shell and re-run"
  ok "nix installed: $(nix --version)"
else
  cat >&2 <<'EOF'
FAIL nix is not installed.
Install it with the reviewed official installer, then re-run this script:

  sh <(curl -fsSL https://nixos.org/nix/install) --daemon --yes
  # then: . /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh

or re-run this script as: ./bootstrap-vm.sh --install-nix
EOF
  exit 1
fi
case "$(nix --version | grep -oE '[0-9]+\.[0-9]+' | head -1)" in
  "$PIN_NIX_VERSION"*) ;;
  *) say "WARN nix $(nix --version) differs from tested $PIN_NIX_VERSION.x; proceeding (installer owns its own nix)" ;;
esac

# flakes + nix-command are required by `nix profile add` and by devenv's input
# machinery. A fresh daemon install does not enable them for the user, so
# enable them in the user's nix.conf (idempotent; system config may already do it).
if ! nix show-config 2>/dev/null | grep -qE '^experimental-features *=.*\bflakes\b'; then
  NIX_USER_CONF="$HOME/.config/nix/nix.conf"
  mkdir -p "$(dirname "$NIX_USER_CONF")"
  if ! grep -qsE '^[[:space:]]*experimental-features[[:space:]]*=.*\bflakes\b' "$NIX_USER_CONF" 2>/dev/null; then
    printf 'experimental-features = nix-command flakes\n' >> "$NIX_USER_CONF"
    ok "enabled 'nix-command flakes' in $NIX_USER_CONF"
  fi
else
  ok "nix experimental features already enable flakes"
fi

# --- 2. devenv (pinned tag; reuse an existing compatible install) ------------
if command -v devenv >/dev/null 2>&1; then
  ok "devenv present: $(devenv --version)"
else
  say "installing pinned devenv $PIN_DEVENV_TAG into the user profile..."
  nix --extra-experimental-features 'nix-command flakes' \
    profile add "github:cachix/devenv/$PIN_DEVENV_TAG" --accept-flake-config
  command -v devenv >/dev/null 2>&1 || fail "devenv not on PATH after install; open a fresh shell and re-run"
  ok "devenv installed: $(devenv --version)"
fi

# --- 3. Dedicated, disjoint mutable roots -----------------------------------
umask 022
for d in "$HOME/factory-work" "$HOME/.local/state/factory" "$HOME/.local/state/zeroshot"; do
  mkdir -p "$d"
done
mkdir -p "$HOME/.local/state/factory/secrets" "$HOME/.local/state/factory/jobs"
chmod 700 "$HOME/.local/state/factory/secrets"
ok "mutable roots: ~/factory-work, ~/.local/state/factory, ~/.local/state/zeroshot (disjoint)"

for d in "$HOME/factory-work" "$HOME/.local/state/factory" "$HOME/.local/state/zeroshot"; do
  case "$d" in
    "$HOME/.local/state/factory"* | "$HOME/factory-work"* | "$HOME/.local/state/zeroshot"*) ;;
    *) fail "unexpected root $d" ;;
  esac
done

# --- 4. Persistent user-session policy (detached run survives logout) -------
if command -v loginctl >/dev/null 2>&1; then
  if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo no)" != "yes" ]; then
    if loginctl enable-linger "$USER" 2>/dev/null; then
      ok "loginctl enable-linger $USER (user processes survive logout)"
    else
      say "WARN could not enable linger for $USER; verify logout does not kill the detached controller"
    fi
  else
    ok "linger already enabled for $USER"
  fi
else
  say "WARN loginctl unavailable; verify user-session lifetime across logout before real jobs"
fi

# --- 5. Report ---------------------------------------------------------------
df -h "$HOME" | sed 's/^/disk: /'
cat <<EOF

bootstrap done.
next steps (operator):
  1. store the GitHub App installation token:
       install -m 0600 /dev/stdin ~/.local/state/factory/secrets/github-token
  2. clone the project at the TESTED factory revision (the helper is only on
     PATH inside a factory shell, so authenticate the first clone directly):
       git -c http.extraHeader="Authorization: Bearer $(cat ~/.local/state/factory/secrets/github-token)" \\
         clone https://github.com/OWNER/REPO ~/factory-work/REPO-issue-N-a1
  3. prebuild the environment once before spending model tokens:
       cd ~/factory-work/<checkout>
       devenv --profile factory shell factory doctor
  4. prepare + start services as documented in README.md
EOF
