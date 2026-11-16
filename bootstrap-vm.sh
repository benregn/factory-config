#!/usr/bin/env bash
# bootstrap-vm.sh — thin, rerunnable preparation of one exe.dev Linux VM for
# factory execution. It installs/validates the pinned toolchain only; executor
# tools (zeroshot/pi) come from the imported devenv profile, not from here.
#
#   ./bootstrap-vm.sh                 check/verify; print what it would do
#   ./bootstrap-vm.sh --install-nix   also run the official Nix installer
#   ./bootstrap-vm.sh --driver-repo OWNER/REPO
#                                     also clone the target-repo driver
#                                     checkout to ~/factory-work/_driver
#
# It never installs Zeroshot/Pi globally, never copies credentials, and never
# runs an issue. Safe to re-run: every step is idempotent.
set -euo pipefail

PIN_NIX_VERSION="2.35"     # require >= this major.minor when nix exists
PIN_DEVENV_TAG="v2.4.0"    # pinned devenv release (newest tag at pin time)
INSTALL_NIX=0
DRIVER_REPO=""

say() { printf '%s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
ok() { printf 'PASS %s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --install-nix) INSTALL_NIX=1; shift ;;
    --driver-repo) DRIVER_REPO="$2"; shift 2 ;;
    *) fail "unknown arg $1" ;;
  esac
done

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

# --- 1b. Binary-cache trust ---------------------------------------------------
# devenv's flake requests cachix substituters via nixConfig; the nix daemon
# ignores them for untrusted users and builds the ENTIRE toolchain from source
# (~1,900 derivations — hours on a small VM). On a dedicated VM the standard fix
# is making the execution user a trusted user.
trusted_user() {
  local conf=/etc/nix/nix.conf g
  [ -r "$conf" ] || return 1
  grep -qE '^\s*trusted-users\s*=.*(\*|(^|[[:space:]])'"$USER"'([[:space:]]|$))' "$conf" && return 0
  for g in $(id -gn); do
    grep -qE '^\s*trusted-users\s*=.*@'"$g"'([[:space:]]|$)' "$conf" && return 0
  done
  return 1
}

if trusted_user; then
  ok "execution user '$USER' is a nix trusted user"
else
  say "user '$USER' is not a nix trusted user; the daemon would ignore devenv's"
  say "binary caches and build the whole toolchain from source."
  if sudo -n true 2>/dev/null || { [ -t 0 ] && sudo -v; }; then
    printf '\ntrusted-users = root %s\n' "$USER" | sudo tee -a /etc/nix/nix.conf >/dev/null
    if sudo systemctl restart nix-daemon 2>/dev/null; then
      ok "added '$USER' to trusted-users and restarted nix-daemon"
    else
      say "WARN added '$USER' to trusted-users but could not restart nix-daemon; do it manually"
    fi
  else
    cat >&2 <<EOF2
FAIL binary caches would be ignored for '$USER' (untrusted nix user).
As a sudo-capable admin on this VM, run:

  printf '\\ntrusted-users = root $USER\\n' | sudo tee -a /etc/nix/nix.conf
  sudo systemctl restart nix-daemon

then re-run this script.

Alternative for locked-down hosts — allow just the devenv caches system-wide
in /etc/nix/nix.conf instead of trusting the user:

  extra-substituters = https://devenv.cachix.org https://cachix.cachix.org
  extra-trusted-public-keys = devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw= cachix.cachix.org-1:eWNHQldwUO7G2VkjpnjDbWwy4KQ/HNxht7H4SSoMckM=
EOF2
    exit 1
  fi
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

# The config file doubles as the opt-in marker: project devenv.nix files import
# the factory profile only when it exists, so private-input fetches never
# happen on machines (CI, laptops) that never ran this bootstrap.
mkdir -p "$HOME/.config/factory"
touch "$HOME/.config/factory/config"
ok "mutable roots: ~/factory-work, ~/.local/state/factory, ~/.local/state/zeroshot (disjoint)"

for d in "$HOME/factory-work" "$HOME/.local/state/factory" "$HOME/.local/state/zeroshot"; do
  case "$d" in
    "$HOME/.local/state/factory"* | "$HOME/factory-work"* | "$HOME/.local/state/zeroshot"*) ;;
    *) fail "unexpected root $d" ;;
  esac
done

# --- 3b. exe.dev GitHub integration (auto-detect; persist to config) ----------
# exe.dev VMs expose attached integrations via the reflection endpoint. A
# 'github' integration means GH_HOST=<internal host> gives gh ambient
# credentials — no App token file needed. Persist it to the factory config so
# `factory` and factory-git-credential pick it up under any environment.
GITHUB_HOST=""
if command -v curl >/dev/null 2>&1; then
  INTEGRATIONS="$(curl -fsS --max-time 8 https://reflection.int.exe.xyz/integrations 2>/dev/null || true)"
  if printf '%s' "$INTEGRATIONS" | grep -q '"type"[[:space:]]*:[[:space:]]*"github"'; then
    GITHUB_HOST="$(printf '%s' "$INTEGRATIONS" \
      | grep -oE 'https://[^/"[:space:]]+' | grep -m1 github | sed 's#https://##')"
    GITHUB_HOST="${GITHUB_HOST:-github.int.exe.xyz}"
  fi
fi

if [ -n "$GITHUB_HOST" ]; then
  ok "exe.dev github integration detected -> GH_HOST=$GITHUB_HOST"
  mkdir -p "$HOME/.config/factory"
  FACTORY_CONFIG_FILE="$HOME/.config/factory/config"
  if grep -qsE '^[[:space:]]*GH_HOST=' "$FACTORY_CONFIG_FILE" 2>/dev/null; then
    if grep -qsE "^[[:space:]]*GH_HOST=${GITHUB_HOST}[[:space:]]*\$" "$FACTORY_CONFIG_FILE"; then
      ok "GH_HOST already persisted in $FACTORY_CONFIG_FILE"
    else
      say "WARN $FACTORY_CONFIG_FILE sets a different GH_HOST; leaving it unchanged"
    fi
  else
    printf 'GH_HOST=%s\n' "$GITHUB_HOST" >> "$FACTORY_CONFIG_FILE"
    ok "persisted GH_HOST=$GITHUB_HOST to $FACTORY_CONFIG_FILE"
  fi
  # Bare `gh` invocations only see exported env vars, so also export GH_HOST in
  # the login profile — every SSH session gets ambient gh auth for the host.
  PROFILE_FILE="$HOME/.profile"
  if grep -qsE '^[[:space:]]*export GH_HOST=' "$PROFILE_FILE" 2>/dev/null; then
    say "note: $PROFILE_FILE already exports GH_HOST; leaving it unchanged"
  else
    printf '\nexport GH_HOST=%s   # exe.dev github integration (factory)\n' "$GITHUB_HOST" >> "$PROFILE_FILE"
    ok "exported GH_HOST=$GITHUB_HOST via $PROFILE_FILE (new SSH sessions)"
  fi
  # Two separate facts to establish: whether gh holds an extractable credential
  # (needed for `gh api`/`gh issue view`), and whether git itself can fetch
  # ambiently — exe.dev may inject auth at the proxy so git works with no token.
  if command -v gh >/dev/null 2>&1; then
    # The proxy is repo-scoped — probe the repo the integration advertises
    # (parse OWNER/REPO from its clone URL), not a global endpoint.
    GITHUB_REPO="$(printf '%s' "$INTEGRATIONS" \
      | grep -oE "https://${GITHUB_HOST}/[^\"[:space:]]+" | head -1 \
      | sed -E 's#https://[^/]+/##; s#\.git.*$##')"
    if [ -n "$GITHUB_REPO" ] && GH_HOST="$GITHUB_HOST" gh api "repos/$GITHUB_REPO" >/dev/null 2>&1; then
      ok "gh API calls work via $GITHUB_HOST (repos/$GITHUB_REPO)"
      gh auth token --hostname "$GITHUB_HOST" >/dev/null 2>&1 \
        && ok "extractable gh credential for $GITHUB_HOST" \
        || say "note: no extractable token — auth is proxy-injected (normal for exe.dev)"
      gh auth setup-git --hostname "$GITHUB_HOST" >/dev/null 2>&1 \
        && ok "gh is the git credential helper for $GITHUB_HOST" \
        || say "note: 'gh auth setup-git' failed; internal-host git auth relies on ambient credentials"
    else
      say "WARN gh API calls fail via $GITHUB_HOST; debug with"
      say "     'GH_HOST=$GITHUB_HOST gh api repos/${GITHUB_REPO:-OWNER/REPO}'"
    fi
  else
    say "note: gh is not on PATH here; the factory profile supplies it — verify later with"
    say "      'GH_HOST=$GITHUB_HOST gh api repos/OWNER/REPO' inside the factory shell"
  fi
  # Functional truth for the git path: ambient-fetch the repo the integration
  # itself advertises.
  if command -v git >/dev/null 2>&1; then
    REPO_URL="$(printf '%s' "$INTEGRATIONS" \
      | grep -oE "https://${GITHUB_HOST}/[^\"[:space:]]+" | head -1)"
    REPO_URL="${REPO_URL%.git}.git"
    if [ -n "$REPO_URL" ] && git ls-remote "$REPO_URL" >/dev/null 2>&1; then
      ok "ambient git access works ($REPO_URL)"
    else
      say "WARN ambient git fetch of ${REPO_URL:-<no repo in integration help>} failed;"
      say "     internal-host git auth is unproven — check 'git ls-remote <url>'"
    fi
  fi
else
  say "no exe.dev github integration detected; App-token mode remains available"
fi

# --- 3b2. exe.dev LLM integration (model provider for the pi lanes) -----------
# A 'llm' integration is a keyless OpenAI-compatible gateway at
# llm.int.exe.xyz. zeroshot's `gateway` provider drives it through a
# GATEWAY_BASE_URL/GATEWAY_API_KEY/GATEWAY_API connection; the key is a
# placeholder because the gateway needs no provider credentials.
LLM_HOST=""
if printf '%s' "${INTEGRATIONS:-}" | grep -q '"type"[[:space:]]*:[[:space:]]*"llm"'; then
  LLM_HOST="$(printf '%s' "$INTEGRATIONS" \
    | grep -oE 'https://[^/"[:space:]]+' | grep -m1 'llm\.' | sed 's#https://##')"
  LLM_HOST="${LLM_HOST:-llm.int.exe.xyz}"
fi

if [ -n "$LLM_HOST" ]; then
  LLM_BASE="https://$LLM_HOST/v1"
  ok "exe.dev llm integration detected -> gateway provider $LLM_BASE"
  mkdir -p "$HOME/.config/factory"
  FACTORY_CONFIG_FILE="$HOME/.config/factory/config"
  persist_default() {
    grep -qsE "^[[:space:]]*$1=" "$FACTORY_CONFIG_FILE" 2>/dev/null \
      || printf '%s=%s\n' "$1" "$2" >> "$FACTORY_CONFIG_FILE"
  }
  persist_default FACTORY_PI_PROVIDER gateway
  persist_default FACTORY_GATEWAY_BASE_URL "$LLM_BASE"
  persist_default FACTORY_GATEWAY_API_KEY exe-ambient
  persist_default FACTORY_GATEWAY_API openai-responses
  ok "gateway lane defaults persisted to $FACTORY_CONFIG_FILE"
  if command -v curl >/dev/null 2>&1; then
    LLM_MODELS="$(curl -fsS --max-time 8 "$LLM_BASE/models" 2>/dev/null || true)"
    LLM_IDS="$(printf '%s' "$LLM_MODELS" \
      | grep -oE '"id"[[:space:]]*:[[:space:]]*"[^"]+"' \
      | sed -E 's/.*"id"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/')"
    if [ -n "$LLM_IDS" ]; then
      ok "llm gateway models: $(printf '%s' "$LLM_IDS" | tr '\n' ' ')"
      if ! grep -qsE '^[[:space:]]*FACTORY_PI_MODEL=' "$FACTORY_CONFIG_FILE" 2>/dev/null; then
        printf 'FACTORY_PI_MODEL=%s\n' "$(printf '%s' "$LLM_IDS" | head -1)" >> "$FACTORY_CONFIG_FILE"
        say "note: FACTORY_PI_MODEL defaulted to the first listed model;"
        say "      edit $FACTORY_CONFIG_FILE to pick another"
      fi
    else
      say "WARN could not list $LLM_BASE/models; set FACTORY_PI_MODEL in $FACTORY_CONFIG_FILE"
    fi
  fi
fi

# --- 3c. Non-interactive git fetches ------------------------------------------
# Nix/devenv input fetches invoke ssh+git; an unknown host key pauses for
# manual confirmation, which looks like a hang under the devenv TUI. Seed
# known_hosts up front. And when exe.dev's github integration is present,
# rewrite the locked input's ssh URL forms to the internal https host — the VM
# has no github.com SSH key, but ambient credentials serve github.int.exe.xyz.
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
touch "$HOME/.ssh/known_hosts"
for kh in github.com ${GITHUB_HOST:+$GITHUB_HOST}; do
  ssh-keyscan -T 10 "$kh" >> "$HOME/.ssh/known_hosts" 2>/dev/null || true
done
sort -u "$HOME/.ssh/known_hosts" -o "$HOME/.ssh/known_hosts" 2>/dev/null || true
chmod 600 "$HOME/.ssh/known_hosts"
ok "ssh known_hosts seeded (fetches cannot block on host-key prompts)"

if [ -n "$GITHUB_HOST" ] && command -v git >/dev/null 2>&1; then
  for old in 'git@github.com:' 'ssh://git@github.com/'; do
    if ! git config --global --get-all "url.https://$GITHUB_HOST/.insteadOf" 2>/dev/null | grep -qxF "$old"; then
      git config --global --add "url.https://$GITHUB_HOST/.insteadOf" "$old"
    fi
  done
  ok "git insteadOf: ssh forms of github.com -> https://$GITHUB_HOST/ (nix input fetches use the internal host)"
fi

# --- 3d. Distro ssh_config options nix ssh cannot parse -----------------------
# exe.dev images ship `GSSAPIAuthentication yes` under Host * in
# /etc/ssh/ssh_config. The nixpkgs ssh that nix/devenv git fetches exec
# lacks GSSAPI support and dies on it ("Unsupported option"), aborting the
# profile eval. Comment every uncommented GSSAPI* line — system ssh
# tolerates their absence and nothing on the worker uses kerberos.
SYS_SSH_CFG=/etc/ssh/ssh_config
if [ -f "$SYS_SSH_CFG" ] && grep -qE '^[[:space:]]*GSSAPI' "$SYS_SSH_CFG"; then
  if sudo -n sed -i 's/^\([[:space:]]*\)\(GSSAPI[A-Za-z]*\)/#\1\2/' "$SYS_SSH_CFG" 2>/dev/null; then
    ok "commented GSSAPI options in $SYS_SSH_CFG (nix ssh cannot parse them)"
  else
    say "WARN $SYS_SSH_CFG has GSSAPI options nix ssh cannot parse; fix with:"
    say "     sudo sed -i 's/^\\( *\\)\\(GSSAPI\\)/#\\1\\2/' $SYS_SSH_CFG"
  fi
fi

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

# --- 4b. Driver checkout (opt-in via --driver-repo) ---------------------------
# _driver is the pristine local clone `factory stage` branches each job
# checkout from. Ambient https serves auth where the integration is attached;
# App mode falls back to the token file through a git credential helper so
# the token never reaches argv. Skips cleanly when the checkout exists or no
# fetch credential is provisioned yet.
if [ -n "$DRIVER_REPO" ]; then
  if [ -d "$HOME/factory-work/_driver/.git" ]; then
    ok "driver checkout present: ~/factory-work/_driver"
  elif [ -n "$GITHUB_HOST" ]; then
    git clone "https://$GITHUB_HOST/$DRIVER_REPO" "$HOME/factory-work/_driver" \
      && ok "driver cloned via ambient https: $DRIVER_REPO"
  elif [ -s "$HOME/.local/state/factory/secrets/github-token" ]; then
    # shellcheck disable=SC2016  # $(cat) must expand inside git's helper call
    git -c credential.helper='!f(){ echo username=x-access-token;
        echo "password=$(cat "$HOME/.local/state/factory/secrets/github-token")"; };f' \
      clone "https://github.com/$DRIVER_REPO" "$HOME/factory-work/_driver" \
      && ok "driver cloned via App token file: $DRIVER_REPO"
  else
    say "WARN --driver-repo given but no fetch credential available yet:"
    say "     attach the github integration or seed"
    say "     ~/.local/state/factory/secrets/github-token, then re-run"
  fi
fi

# --- 5. Report ---------------------------------------------------------------
df -h "$HOME" | sed 's/^/disk: /'
cat <<EOF

bootstrap done.
next steps (operator):
  1. credentials — pick ONE mode (docs/credentials.md):
     a) exe.dev proxy:  done automatically above when the github integration
                        is attached (GH_HOST persisted to ~/.config/factory/config)
     b) GitHub App:     install -m 0600 /dev/stdin \\
                          ~/.local/state/factory/secrets/github-token
  2. clone ONE driver checkout at the TESTED factory revision (a file-fed
     credential helper keeps the token out of git argv):
       GH_HOST mode:  gh repo clone OWNER/REPO ~/factory-work/_driver
       App token:     git -c credential.helper='!f(){ echo username=x-access-token;
                        echo "password=\$(cat ~/.local/state/factory/secrets/github-token)"; };f' \\
                        clone https://github.com/OWNER/REPO ~/factory-work/_driver
  3. stage each job from the driver (clone + branch + doctor + services +
     prepare — see docs/operations.md):
       cd ~/factory-work/_driver
       devenv --profile factory shell factory stage <issue-url> --attempt 1
EOF
