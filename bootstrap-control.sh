#!/usr/bin/env bash
# bootstrap-control.sh — thin, rerunnable preparation of one exe.dev Linux VM
# as the factory CONTROL host. The coordinator never runs a job itself: it
# drives the worker's `factory` verbs over SSH argv and talks to GitHub with a
# minted installation token. See docs/operations.md + the phase-4 spec.
#
#   ./bootstrap-control.sh --repo OWNER/REPO --worker HOST [options]
#
# Options:
#   --repo OWNER/REPO     allowlisted repo the coordinator may act on (required)
#   --worker HOST         ssh target/alias for the worker VM (required)
#   --worker-addr ADDR    resolved hostname for --worker; default
#                         <worker>.exe.xyz for bare names on exe.dev
#   --driver PATH         worker-side driver checkout (default ~/factory-work/_driver)
#   --app-id N            GitHub App id
#   --installation-id N   App installation id
#   --app-key PATH        App private key PEM; copied to ~/.config/factory-control/
#   --token-file PATH     installation token for the initial private clone;
#                         stored at ~/.local/state/factory-control/secrets/
#   --rev REV             factory-config revision to run (default: origin/main)
#   --install-nix         run the official Nix installer when nix is absent
#   --start               enablelinger + start the systemd user services now
#
# It never copies credentials other than --app-key/--token-file, never runs a
# job, never touches the worker beyond one read-only ssh probe. Re-runnable:
# every step is idempotent and existing env-file values are preserved.
set -euo pipefail

PIN_NIX_VERSION="2.35"
PIN_DEVENV_TAG="v2.4.0"
REPO_SLUG="benregn/factory-config"
CONTROL_ROOT="$HOME/factory-control"
CONFIG_DIR="$HOME/.config/factory-control"
STATE_DIR="$HOME/.local/state/factory-control"
ENV_FILE="$CONFIG_DIR/env"
UNIT="factory-coordinator.service"
DASH_UNIT="factory-dashboard.service"

# DRIVER is a WORKER-side path: the tilde must reach the remote shell for
# expansion there, so it is quoted literally on purpose (SC2088).
# shellcheck disable=SC2088
ALLOWED_REPO="" WORKER="" WORKER_ADDR="" DRIVER='~/factory-work/_driver'
APP_ID="" INSTALLATION_ID="" APP_KEY_SRC="" TOKEN_FILE=""
PIN_REV="origin/main" INSTALL_NIX=0 DO_START=0

say() { printf '%s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
ok() { printf 'PASS %s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) ALLOWED_REPO="$2"; shift 2 ;;
    --worker) WORKER="$2"; shift 2 ;;
    --worker-addr) WORKER_ADDR="$2"; shift 2 ;;
    --driver) DRIVER="$2"; shift 2 ;;
    --app-id) APP_ID="$2"; shift 2 ;;
    --installation-id) INSTALLATION_ID="$2"; shift 2 ;;
    --app-key) APP_KEY_SRC="$2"; shift 2 ;;
    --token-file) TOKEN_FILE="$2"; shift 2 ;;
    --rev) PIN_REV="$2"; shift 2 ;;
    --install-nix) INSTALL_NIX=1; shift ;;
    --start) DO_START=1; shift ;;
    *) fail "unknown arg $1" ;;
  esac
done

# Resolve the worker's ssh hostname and its exe.dev VM name once: ssh config
# HostName + known_hosts seeding need the resolved address (a bare alias does
# not resolve), and `ssh-key add --vm=` takes the bare exe.dev VM name.
if [ -n "$WORKER" ] && [ -z "$WORKER_ADDR" ]; then
  case "$WORKER" in
    *.*) WORKER_ADDR="$WORKER" ;;          # already a hostname or IP
    *)   WORKER_ADDR="$WORKER.exe.xyz" ;;  # exe.dev convention
  esac
fi
WORKER_VM="${WORKER%.exe.xyz}"

say "== factory control bootstrap =="
say "arch: $(uname -m)  os: $(uname -s)  user: $(id -un)  home: $HOME"
[ "$(uname -s)" = "Linux" ] || fail "this bootstrap targets Linux VMs (local macOS needs no bootstrap)"
command -v git >/dev/null 2>&1 || fail "git is required (clone + revision pin)"

# --- 1. Nix ------------------------------------------------------------------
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

or re-run this script as: ./bootstrap-control.sh ... --install-nix
EOF
  exit 1
fi
case "$(nix --version | grep -oE '[0-9]+\.[0-9]+' | head -1)" in
  "$PIN_NIX_VERSION"*) ;;
  *) say "WARN nix $(nix --version) differs from tested $PIN_NIX_VERSION.x; proceeding" ;;
esac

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
EOF2
    exit 1
  fi
fi

# --- 2. devenv (pinned tag) ----------------------------------------------------
if command -v devenv >/dev/null 2>&1; then
  ok "devenv present: $(devenv --version)"
else
  say "installing pinned devenv $PIN_DEVENV_TAG into the user profile..."
  nix --extra-experimental-features 'nix-command flakes' \
    profile add "github:cachix/devenv/$PIN_DEVENV_TAG" --accept-flake-config
  command -v devenv >/dev/null 2>&1 || fail "devenv not on PATH after install; open a fresh shell and re-run"
  ok "devenv installed: $(devenv --version)"
fi

# --- 3. Dedicated, disjoint mutable roots -------------------------------------
umask 077
mkdir -p "$CONTROL_ROOT" "$CONFIG_DIR" "$STATE_DIR/secrets" "$HOME/.ssh"
chmod 700 "$HOME/.ssh" "$STATE_DIR" "$STATE_DIR/secrets" "$CONFIG_DIR" 2>/dev/null || true
ok "control roots: $CONTROL_ROOT, $CONFIG_DIR, $STATE_DIR (private)"

# --- 3b. exe.dev GitHub integration (clone auth option) ------------------------
GITHUB_HOST=""
if command -v curl >/dev/null 2>&1; then
  INTEGRATIONS="$(curl -fsS --max-time 8 https://reflection.int.exe.xyz/integrations 2>/dev/null || true)"
  if printf '%s' "$INTEGRATIONS" | grep -q '"type"[[:space:]]*:[[:space:]]*"github"'; then
    GITHUB_HOST="$(printf '%s' "$INTEGRATIONS" \
      | grep -oE 'https://[^/"[:space:]]+' | grep -m1 github | sed 's#https://##')"
    GITHUB_HOST="${GITHUB_HOST:-github.int.exe.xyz}"
    ok "exe.dev github integration detected -> clone via https://$GITHUB_HOST"
  fi
fi

# --- 4. factory-config checkout at the pinned revision -------------------------
mkdir -p "$HOME/.ssh" && touch "$HOME/.ssh/known_hosts"
for kh in github.com ${GITHUB_HOST:+$GITHUB_HOST} ${WORKER_ADDR:+$WORKER_ADDR}; do
  ssh-keyscan -T 10 "$kh" >> "$HOME/.ssh/known_hosts" 2>/dev/null || true
done
sort -u "$HOME/.ssh/known_hosts" -o "$HOME/.ssh/known_hosts" 2>/dev/null || true
chmod 600 "$HOME/.ssh/known_hosts"
ok "ssh known_hosts seeded (github.com${GITHUB_HOST:+ $GITHUB_HOST}${WORKER_ADDR:+ $WORKER_ADDR})"

CHECKOUT="$CONTROL_ROOT/factory-config"
if [ -d "$CHECKOUT/.git" ]; then
  if [ -z "$(git -C "$CHECKOUT" status --porcelain 2>/dev/null)" ]; then
    git -C "$CHECKOUT" fetch --quiet origin 2>/dev/null || say "note: fetch failed (offline?); keeping existing checkout"
    git -C "$CHECKOUT" checkout --quiet "$PIN_REV" 2>/dev/null \
      && ok "factory-config at $PIN_REV" \
      || say "note: could not check out $PIN_REV; keeping current"
  else
    say "WARN $CHECKOUT has local changes; leaving it untouched"
  fi
elif [ -n "$GITHUB_HOST" ]; then
  git clone "https://$GITHUB_HOST/$REPO_SLUG.git" "$CHECKOUT" \
    || fail "clone via $GITHUB_HOST failed — check the integration's repo scope"
  git -C "$CHECKOUT" checkout --quiet "$PIN_REV"
  ok "factory-config cloned via $GITHUB_HOST at $PIN_REV"
elif [ -n "$TOKEN_FILE" ] && [ -r "$TOKEN_FILE" ]; then
  install -m 0600 "$TOKEN_FILE" "$STATE_DIR/secrets/github-token"
  # File-fed credential helper (persisted in repo config): the token value
  # never enters git argv or ps output — the helper cats the 0600 secrets
  # file only when git asks for credentials. Re-clones and later
  # `git fetch` reuse the same file.
  CRED_HELPER="$CONFIG_DIR/clone-credential-helper"
  cat > "$CRED_HELPER" <<EOS
#!/bin/sh
[ "\${1:-}" = "get" ] || exit 0
echo username=x-access-token
echo "password=\$(cat "$STATE_DIR/secrets/github-token" 2>/dev/null)"
EOS
  chmod 700 "$CRED_HELPER"
  git -c credential.helper='' \
    -c "credential.https://github.com.helper=$CRED_HELPER" \
    clone "https://github.com/$REPO_SLUG.git" "$CHECKOUT" \
    || fail "clone with --token-file failed (expired token?)"
  git -C "$CHECKOUT" config credential.helper ''
  git -C "$CHECKOUT" config "credential.https://github.com.helper" "$CRED_HELPER"
  git -C "$CHECKOUT" checkout --quiet "$PIN_REV"
  ok "factory-config cloned at $PIN_REV (helper persisted for re-clones)"
else
  cat >&2 <<EOF
FAIL cannot clone $REPO_SLUG (private repo, no auth available).
Either attach exe.dev's github integration to this VM and re-run, or mint an
installation token on a machine holding the App key and re-run with:

  ./bootstrap-control.sh ... --token-file /path/to/token
EOF
  exit 1
fi

# --- 5. App private key + coordinator env -------------------------------------
if [ -n "$APP_KEY_SRC" ]; then
  [ -r "$APP_KEY_SRC" ] || fail "cannot read --app-key $APP_KEY_SRC"
  install -m 0600 "$APP_KEY_SRC" "$CONFIG_DIR/app.private-key.pem"
  ok "App private key installed at $CONFIG_DIR/app.private-key.pem"
fi
[ -r "$CONFIG_DIR/app.private-key.pem" ] \
  || say "WARN no App private key at $CONFIG_DIR/app.private-key.pem yet (use --app-key)"

persist_env() {  # persist_env KEY VALUE — keep existing values on re-runs
  local key="$1" val="$2"
  [ -n "$val" ] || return 0
  if grep -qsE "^${key}=" "$ENV_FILE" 2>/dev/null; then
    return 0
  fi
  printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  say "env: $key=$val"
}
touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
persist_env FACTORY_ALLOWED_REPO "$ALLOWED_REPO"
persist_env FACTORY_CONTROL_WORKER "$WORKER"
persist_env FACTORY_CONTROL_DRIVER "$DRIVER"
persist_env FACTORY_APP_ID "$APP_ID"
persist_env FACTORY_APP_INSTALLATION_ID "$INSTALLATION_ID"
[ -r "$CONFIG_DIR/app.private-key.pem" ] \
  && persist_env FACTORY_APP_KEY "$CONFIG_DIR/app.private-key.pem"
persist_env FACTORY_CONTROL_DB "$STATE_DIR/coordinator.db"
ok "coordinator env at $ENV_FILE"

for req in FACTORY_ALLOWED_REPO FACTORY_CONTROL_WORKER FACTORY_APP_ID \
           FACTORY_APP_INSTALLATION_ID; do
  grep -qsE "^${req}=" "$ENV_FILE" \
    || say "WARN $req not set in $ENV_FILE — the coordinator needs it"
done

# --- 6. SSH to the worker ------------------------------------------------------
SSH_KEY="$HOME/.ssh/factory-control"
if [ ! -f "$SSH_KEY" ]; then
  ssh-keygen -t ed25519 -N "" -C "factory-control@$(hostname -s 2>/dev/null || echo vm)" \
    -f "$SSH_KEY" >/dev/null
  ok "generated worker key $SSH_KEY"
else
  ok "worker key $SSH_KEY already exists"
fi
# Control drives nix-built ssh (control profile) to the worker; the distro
# image's GSSAPI* options in /etc/ssh/ssh_config are unparseable by it —
# a poisoned local config surfaces downstream as opaque remote failures.
SYS_SSH_CFG=/etc/ssh/ssh_config
if [ -f "$SYS_SSH_CFG" ] && grep -qE '^[[:space:]]*GSSAPI' "$SYS_SSH_CFG"; then
  if sudo -n sed -i 's/^\([[:space:]]*\)\(GSSAPI[A-Za-z]*\)/#\1\2/' "$SYS_SSH_CFG" 2>/dev/null; then
    ok "commented GSSAPI options in $SYS_SSH_CFG (nix ssh cannot parse them)"
  else
    say "WARN $SYS_SSH_CFG has GSSAPI options nix ssh cannot parse; fix with:"
    say "     sudo sed -i 's/^\\( *\\)\\(GSSAPI\\)/#\\1\\2/' $SYS_SSH_CFG"
  fi
fi

SSH_CONFIG="$HOME/.ssh/config"; touch "$SSH_CONFIG"; chmod 600 "$SSH_CONFIG"
if [ -n "$WORKER" ]; then
  if ! grep -qsE "^Host[[:space:]]+$WORKER([[:space:]]|$)" "$SSH_CONFIG"; then
    printf '\nHost %s\n  HostName %s\n  IdentityFile %s\n  IdentitiesOnly yes\n' \
      "$WORKER" "$WORKER_ADDR" "$SSH_KEY" >> "$SSH_CONFIG"
    ok "added Host $WORKER -> $WORKER_ADDR block to $SSH_CONFIG"
  elif ! awk -v w="$WORKER" \
      '/^Host[ \t]/{blk=($2==w)} blk && /^[ \t]*HostName[ \t]/{f=1} END{exit !f}' \
      "$SSH_CONFIG"; then
    sed -i "/^Host[[:space:]]*$WORKER\([[:space:]]\|$\)/a\\  HostName $WORKER_ADDR" "$SSH_CONFIG"
    ok "added HostName $WORKER_ADDR to existing Host $WORKER block"
  fi
fi
if [ -n "$WORKER" ]; then
  if ssh -o BatchMode=yes -o ConnectTimeout=8 "$WORKER" true 2>/dev/null; then
    ok "ssh $WORKER works"
  else
    # exe.dev authenticates at the gateway against keys registered to the
    # account, not the VM's authorized_keys. Register this key VM-scoped when
    # the gateway is reachable from here (e.g. bootstrap under `ssh -A`);
    # otherwise print the exact command to run where `ssh exe.dev` works.
    if ssh -o BatchMode=yes -o ConnectTimeout=8 exe.dev whoami >/dev/null 2>&1 \
        && ssh exe.dev ssh-key add --vm="$WORKER_VM" < "$SSH_KEY.pub" >/dev/null 2>&1; then
      ok "registered $SSH_KEY.pub with exe.dev (vm-scoped: $WORKER_VM)"
    fi
    if ssh -o BatchMode=yes -o ConnectTimeout=8 "$WORKER" true 2>/dev/null; then
      ok "ssh $WORKER works"
    else
      say "WARN ssh $WORKER not yet authorized — register this key with exe.dev from"
      say "     any machine with account ssh access, then re-run this script:"
      say "     ssh <control-vm>.exe.xyz 'cat $SSH_KEY.pub' | ssh exe.dev ssh-key add --vm=$WORKER_VM"
      sed 's/^/     /' "$SSH_KEY.pub"
    fi
  fi
else
  say "WARN --worker not given; ssh config skipped"
fi

# --- 7. systemd --user service + linger ----------------------------------------
if command -v loginctl >/dev/null 2>&1; then
  if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo no)" != "yes" ]; then
    loginctl enable-linger "$USER" 2>/dev/null \
      && ok "loginctl enable-linger $USER (service survives logout)" \
      || say "WARN could not enable linger for $USER"
  else
    ok "linger already enabled for $USER"
  fi
else
  say "WARN loginctl unavailable; verify user-session lifetime across logout"
fi

if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  cat > "$HOME/.config/systemd/user/$UNIT" <<EOF
[Unit]
Description=Factory coordinator (durable intake + reconciliation)
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=$ENV_FILE
WorkingDirectory=$CHECKOUT
ExecStart=$HOME/.nix-profile/bin/devenv --profile control shell -- python3 -u coordinator/coordinator.py loop
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
EOF
  cat > "$HOME/.config/systemd/user/$DASH_UNIT" <<EOF
[Unit]
Description=factory dashboard (loopback-only web overview)
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=$ENV_FILE
WorkingDirectory=$CHECKOUT
ExecStart=$HOME/.nix-profile/bin/devenv --profile control shell -- python3 -u dashboard/dashboard.py
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT" "$DASH_UNIT" >/dev/null 2>&1
  ok "systemd user units $UNIT + $DASH_UNIT installed and enabled"
  if [ "$DO_START" -eq 1 ]; then
    for u in "$UNIT" "$DASH_UNIT"; do
      if systemctl --user restart "$u"; then
        ok "$u started"
        systemctl --user --no-pager --lines=5 status "$u" | sed 's/^/     /' || true
      else
        say "WARN start failed; inspect: journalctl --user -u $u"
      fi
    done
  else
    say "units enabled but not started — review $ENV_FILE first, then:"
    say "  systemctl --user start $UNIT $DASH_UNIT"
  fi
else
  say "WARN systemd --user unavailable; run both under tmux/nohup instead:"
  say "  cd $CHECKOUT && devenv --profile control shell -- python3 coordinator/coordinator.py loop"
  say "  cd $CHECKOUT && devenv --profile control shell -- python3 dashboard/dashboard.py"
fi

# --- 8. Prebuild the pinned control profile -------------------------------------
say "prebuilding profiles.control (one-time; populates the binary cache)..."
if ! (cd "$CHECKOUT" && devenv --profile control shell -- python3 --version >/dev/null 2>&1); then
  (cd "$CHECKOUT" && devenv --profile control shell -- python3 --version) \
    || fail "control profile failed to build; check cachix/trusted-users above"
fi
ok "profiles.control prebuilt (pinned python314)"

# Verify the mint path end-to-end when App creds are complete (token discarded).
if grep -qsE '^FACTORY_APP_ID=.' "$ENV_FILE" \
   && grep -qsE '^FACTORY_APP_INSTALLATION_ID=.' "$ENV_FILE" \
   && grep -qsE '^FACTORY_APP_KEY=.' "$ENV_FILE" \
   && grep -qsE '^FACTORY_ALLOWED_REPO=.' "$ENV_FILE"; then
  # shellcheck disable=SC1090  # env file written by this script above
  if ( . "$ENV_FILE"
       cd "$CHECKOUT" && devenv --profile control shell -- \
         contrib/mint-app-token.sh --app-id "$FACTORY_APP_ID" \
         --installation-id "$FACTORY_APP_INSTALLATION_ID" \
         --key "$FACTORY_APP_KEY" --repos "$FACTORY_ALLOWED_REPO" >/dev/null ); then
    ok "App token mint works end-to-end inside the pinned profile"
  else
    say "WARN mint verification failed inside the profile; check app key + ids in $ENV_FILE"
  fi
fi

# --- 9. Report -----------------------------------------------------------------
df -h "$HOME" | sed 's/^/disk: /'
REPO_HINT="${ALLOWED_REPO:-OWNER/REPO}"
cat <<EOF

bootstrap done.
next steps (operator):
  1. review $ENV_FILE (repo, worker, app ids)
  2. authorize the worker key if warned above (pubkey printed inline)
  3. start the services:
       systemctl --user start $UNIT $DASH_UNIT
       journalctl --user -fu $UNIT
     dashboard: ssh -L 7878:localhost:7878 to this VM, then
       http://localhost:7878 (docs/dashboard.md)
  4. smoke without the label (manual intake):
       cd $CHECKOUT && devenv --profile control shell -- \
         python3 coordinator/coordinator.py list
  5. first real issue: apply the 'factory:ready' label in $REPO_HINT;
     the poller claims it within ~60s
EOF
