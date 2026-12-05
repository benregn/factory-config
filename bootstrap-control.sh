#!/usr/bin/env bash
# Standalone, rerunnable preparation of an exe.dev Linux control VM.
# See docs/coordinator.md for host trust, credentials, and activation.
set -euo pipefail
# Do not trace credential-handling commands, even if invoked with bash -x.
set +x
umask 077

NIX_VERSION=2.35.6
NIX_INSTALL_SHA256=6f7bf206efb54cd4941fb274930dbc74fdfc16fcb06757ef261c8d7d69cfd60e
DEVENV_TAG=v2.4.0
REPO_SLUG=benregn/factory-config
GITHUB_URL="https://github.com/$REPO_SLUG.git"
EXE_URL="https://github.int.exe.xyz/$REPO_SLUG.git"
CONTROL_ROOT="$HOME/factory-control"
CONFIG_DIR="$HOME/.config/factory-control"
STATE_DIR="$HOME/.local/state/factory-control"
ENV_FILE="$CONFIG_DIR/env"
CHECKOUT="$CONTROL_ROOT/factory-config"
SSH_CONFIG="$HOME/.ssh/config"
SSH_KEY="$HOME/.ssh/factory-control"
UNIT=factory-coordinator.service
DASH_UNIT=factory-dashboard.service
ALLOWED_REPO='' WORKER='' WORKER_ADDR='' APP_ID='' INSTALLATION_ID='' APP_KEY_SRC='' TOKEN_FILE=''
# shellcheck disable=SC2088 # This tilde belongs to the worker.
DRIVER='~/factory-work/_driver'
PIN_REV=origin/main INSTALL_NIX=0 DO_START=0

usage() {
  cat <<'EOF'
Usage: bootstrap-control.sh --repo OWNER/REPO --worker HOST [options]
       Reruns may omit --repo and --worker if already configured.

  --worker-addr ADDR    SSH hostname/IP (defaults to HOST.exe.xyz for bare names)
  --driver PATH        Worker checkout (default ~/factory-work/_driver)
  --app-id N           GitHub App ID
  --installation-id N  GitHub App installation ID
  --app-key PATH       Copy an App private key to the control configuration
  --token-file PATH    Use a short-lived token for this run's GitHub clone/fetch
  --rev REV            Full commit SHA or remote branch/tag (default origin/main)
  --install-nix        Install the pinned multi-user Nix release if absent
  --start              After verification, enable linger and enable/start both units
  -h, --help           Show this help
EOF
}

say() { printf '%s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*" >&2; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }

while (( $# )); do
  case $1 in
    -h|--help) usage; exit 0 ;;
    --install-nix) INSTALL_NIX=1; shift; continue ;;
    --start) DO_START=1; shift; continue ;;
    --repo|--worker|--worker-addr|--driver|--app-id|--installation-id|--app-key|--token-file|--rev)
      [[ -n ${2:-} && $2 != -* ]] || fail "$1 requires a value"
      case $1 in
        --repo) ALLOWED_REPO=$2 ;;
        --worker) WORKER=$2 ;;
        --worker-addr) WORKER_ADDR=$2 ;;
        --driver) DRIVER=$2 ;;
        --app-id) APP_ID=$2 ;;
        --installation-id) INSTALLATION_ID=$2 ;;
        --app-key) APP_KEY_SRC=$2 ;;
        --token-file) TOKEN_FILE=$2 ;;
        --rev) PIN_REV=$2 ;;
      esac
      shift 2 ;;
    *) fail "unknown argument: $1 (see --help)" ;;
  esac
done

# Managed values are literal, single-line systemd EnvironmentFile assignments.
# Reject characters whose interpretation would differ across consumers.
literal() {
  [[ $1 != *[[:cntrl:]]* && $1 != *[\"\'\\]* && $1 != ' '* && $1 != *' ' ]]
}
validate() {
  local label=$1 pattern=$2 value=$3
  [[ -z $value || $value =~ $pattern ]] || fail "invalid $label"
}
validate --repo '^[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+$' "$ALLOWED_REPO"
validate --worker '^[a-zA-Z0-9][a-zA-Z0-9_.-]*$' "$WORKER"
validate --worker-addr '^[a-zA-Z0-9:][a-zA-Z0-9_.:-]*$' "$WORKER_ADDR"
validate --app-id '^[1-9][0-9]*$' "$APP_ID"
validate --installation-id '^[1-9][0-9]*$' "$INSTALLATION_ID"
for value in "$DRIVER" "$HOME" "$PIN_REV"; do
  literal "$value" || fail 'driver, HOME and revision must be single-line literal values'
done
[[ $HOME == /* && $HOME != / ]] || fail 'HOME must be an absolute, non-root directory'
[[ $(uname -s) == Linux ]] || fail 'this bootstrap targets Linux VMs'
[[ $EUID != 0 ]] || fail 'run as the control service user, not root'
for tool in git flock install mktemp ssh ssh-keygen; do
  command -v "$tool" >/dev/null || fail "$tool is required"
done
SSH_BIN=$(type -P ssh)
case $PIN_REV in
  origin/*) remote_ref="refs/heads/${PIN_REV#origin/}" ;;
  *) remote_ref=$PIN_REV ;;
esac
# Validate even short names as ref components, not refspecs or Git expressions.
if [[ $PIN_REV =~ ^[a-fA-F0-9]{40}$ ]]; then
  remote_ref=${PIN_REV,,}
elif [[ $remote_ref == +* ]] || ! git check-ref-format "refs/bootstrap/$remote_ref" >/dev/null 2>&1; then
  fail '--rev must be a full commit SHA or remote branch/tag name'
fi
for file in "$APP_KEY_SRC" "$TOKEN_FILE"; do
  [[ -z $file || ( -f $file && -r $file && -s $file ) ]] || fail 'credential input must be a readable, nonempty regular file'
done
if [[ -n $TOKEN_FILE && $TOKEN_FILE != /* ]]; then TOKEN_FILE="$PWD/$TOKEN_FILE"; fi

private_dir() {
  [[ ! -L $1 ]] || fail "refusing symlink at $1"
  mkdir -p -- "$1"
  [[ -O $1 ]] || fail "directory not owned by current user: $1"
  chmod 700 -- "$1"
}
owned_file() {
  [[ ! -L $1 && ( ! -e $1 || ( -f $1 && -O $1 ) ) ]] || fail "expected an owned regular file: $1"
}

private_dir "$CONTROL_ROOT"
# Lock the directory inode; no stale lockfile after a failed run.
exec 9<"$CONTROL_ROOT"
flock -n 9 || fail 'another control bootstrap is running'
WORK=$(mktemp -d "$CONTROL_ROOT/.bootstrap.XXXXXXXX")
TEMP_FILE=''
cleanup() {
  if [[ -n $TEMP_FILE ]]; then rm -f -- "$TEMP_FILE"; fi
  rm -rf -- "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Publish files from a temporary sibling (also works across mounts).
write_file() {
  local dest=$1 mode=$2
  owned_file "$dest"
  TEMP_FILE=$(mktemp "${dest}.tmp.XXXXXXXX")
  cat > "$TEMP_FILE"
  chmod "$mode" "$TEMP_FILE"
  mv -fT -- "$TEMP_FILE" "$dest"
  TEMP_FILE=''
}

private_dir "$CONFIG_DIR"
private_dir "$STATE_DIR"
owned_file "$ENV_FILE"
declare -A config=()
managed='^(FACTORY_ALLOWED_REPO|FACTORY_CONTROL_(WORKER|DRIVER|DB|SSH_BIN|MINT_BIN)|FACTORY_APP_(ID|INSTALLATION_ID|KEY))$'
if [[ -f $ENV_FILE ]]; then
  chmod 600 "$ENV_FILE"
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line =~ ^[[:blank:]]*([#\;].*)?$ ]] && continue
    [[ $line =~ ^[[:blank:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || fail "expected one assignment per line in $ENV_FILE"
    key=${BASH_REMATCH[1]} value=${BASH_REMATCH[2]}
    # Disallow multiline/continued values, including in operator-owned settings.
    literal "$value" || fail "use a literal single-line assignment for $key in $ENV_FILE"
    if [[ $key =~ $managed ]]; then
      [[ ! ${config[$key]+present} ]] || fail "duplicate $key in $ENV_FILE"
      config[$key]=$value
    fi
  done < "$ENV_FILE"
fi

set_default() {
  local key=$1 value=$2 current=${config[$1]-}
  [[ -n $value ]] || return 0
  if [[ ${config[$key]+present} ]]; then
    if [[ $3 == operator && $current != "$value" ]]; then
      warn "keeping $key from $ENV_FILE; edit that file to change it"
    fi
  else
    config[$key]=$value
    printf '%s=%s\n' "$key" "$value" >> "$WORK/env.add"
  fi
}
: > "$WORK/env.add"
set_default FACTORY_ALLOWED_REPO "$ALLOWED_REPO" operator
set_default FACTORY_CONTROL_WORKER "$WORKER" operator
ALLOWED_REPO=${config[FACTORY_ALLOWED_REPO]-}
effective_worker=${config[FACTORY_CONTROL_WORKER]-}
[[ -n $ALLOWED_REPO && -n $effective_worker ]] || fail 'set --repo and --worker on first run'
validate FACTORY_ALLOWED_REPO '^[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+$' "$ALLOWED_REPO"
validate FACTORY_CONTROL_WORKER '^[a-zA-Z0-9][a-zA-Z0-9_.-]*$' "$effective_worker"
if [[ -n $WORKER_ADDR && -n $WORKER && $WORKER != "$effective_worker" ]]; then
  fail '--worker-addr cannot be used with a --worker that conflicts with the saved worker'
fi
WORKER=$effective_worker
if [[ -z $WORKER_ADDR ]]; then
  case $WORKER in *.*) WORKER_ADDR=$WORKER ;; *) WORKER_ADDR="$WORKER.exe.xyz" ;; esac
fi
set_default FACTORY_CONTROL_DRIVER "$DRIVER" default
set_default FACTORY_APP_ID "$APP_ID" operator
set_default FACTORY_APP_INSTALLATION_ID "$INSTALLATION_ID" operator
set_default FACTORY_CONTROL_DB "$STATE_DIR/coordinator.db" default
# Use the same host SSH client for the probe and the service, outside devenv.
for value in "$SSH_BIN" "${config[FACTORY_CONTROL_SSH_BIN]-}"; do
  literal "$value" || fail 'SSH binary path must be a literal value'
done
set_default FACTORY_CONTROL_SSH_BIN "$SSH_BIN" default
SSH_BIN=${config[FACTORY_CONTROL_SSH_BIN]}
[[ $SSH_BIN == /* && -x $SSH_BIN && ! -d $SSH_BIN ]] || fail 'FACTORY_CONTROL_SSH_BIN must be an absolute executable path'
validate FACTORY_APP_ID '^[1-9][0-9]*$' "${config[FACTORY_APP_ID]-}"
validate FACTORY_APP_INSTALLATION_ID '^[1-9][0-9]*$' "${config[FACTORY_APP_INSTALLATION_ID]-}"
APP_KEY_DEST="$CONFIG_DIR/app.private-key.pem"
if [[ -n $APP_KEY_SRC || -f $APP_KEY_DEST ]]; then
  set_default FACTORY_APP_KEY "$APP_KEY_DEST" default
fi
if [[ -n $APP_KEY_SRC && ${config[FACTORY_APP_KEY]} != "$APP_KEY_DEST" ]]; then
  fail "--app-key would not replace the effective FACTORY_APP_KEY in $ENV_FILE"
fi

# Nix and devenv: do not grant daemon trust or edit system configuration.
DAEMON_PROFILE=/nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh
load_nix_profile() {
  # The upstream profile is not written for nounset.
  if [[ -r $DAEMON_PROFILE ]]; then
    set +u
    # shellcheck disable=SC1090
    . "$DAEMON_PROFILE"
    set -u
  fi
}
if ! command -v nix >/dev/null; then load_nix_profile; fi
if ! command -v nix >/dev/null; then
  (( INSTALL_NIX )) || fail 'Nix is missing; install it or rerun with --install-nix'
  if ! command -v curl >/dev/null || ! command -v sha256sum >/dev/null; then
    fail 'curl and sha256sum are required for --install-nix'
  fi
  curl -q --proto '=https' --proto-redir '=https' -fsSL --max-time 90 \
    "https://releases.nixos.org/nix/nix-$NIX_VERSION/install" -o "$WORK/nix-install" \
    || fail 'could not download the pinned Nix installer'
  printf '%s  %s\n' "$NIX_INSTALL_SHA256" "$WORK/nix-install" | sha256sum --check --status \
    || fail 'Nix installer checksum mismatch'
  sh "$WORK/nix-install" --daemon --yes 9<&-
  load_nix_profile
fi
NIX_BIN=$(type -P nix) || fail 'nix is not on PATH; open a fresh shell and rerun'
nix_version=$("$NIX_BIN" --version) || fail 'nix could not run'
[[ $nix_version == *' 2.35.'* ]] || warn "$nix_version differs from tested Nix 2.35.x"
# Also set this in the generated units, which do not source interactive profiles.
NIX_FEATURES='extra-experimental-features = nix-command flakes'
export NIX_CONFIG="${NIX_CONFIG:+$NIX_CONFIG$'\n'}$NIX_FEATURES"
if ! command -v devenv >/dev/null; then
  say "Installing devenv $DEVENV_TAG into the user profile"
  "$NIX_BIN" profile add "github:cachix/devenv/$DEVENV_TAG" --accept-flake-config 9<&-
  export PATH="${XDG_STATE_HOME:-$HOME/.local/state}/nix/profile/bin:$HOME/.nix-profile/bin:$PATH"
fi
DEVENV_BIN=$(type -P devenv) || fail 'devenv is not on PATH; open a fresh shell and rerun'
devenv_version=$("$DEVENV_BIN" --version) || fail 'devenv could not run'
[[ $devenv_version == "devenv ${DEVENV_TAG#v}"* ]] || warn "expected $DEVENV_TAG, found $devenv_version"

# Scope the per-invocation token to this repository, never git config on disk.
# Empty helper clears ambient helpers; redirects and interactive prompts are disabled.
git_token() {
  # shellcheck disable=SC2016 # Expanded by Git's helper shell, not Bash here.
  FACTORY_BOOTSTRAP_TOKEN_FILE=$TOKEN_FILE GIT_TERMINAL_PROMPT=0 git \
    -c credential.helper= -c credential.useHttpPath=true -c http.followRedirects=false \
    -c 'credential.helper=!f() {
      [ "$1" = get ] || return 0
      protocol= host= path=
      while IFS="=" read -r k v && [ -n "$k" ]; do
        case "$k" in protocol) protocol=$v ;; host) host=$v ;; path) path=$v ;; esac
      done
      [ "$protocol/$host/$path" = https/github.com/benregn/factory-config.git ] || return 0
      token=$(cat -- "$FACTORY_BOOTSTRAP_TOKEN_FILE") || return 1
      [ -n "$token" ] || return 1
      case "$token" in *[!a-zA-Z0-9_]*) return 1 ;; esac
      printf "username=x-access-token\npassword=%s\n" "$token"
    }; f' "$@"
}
repo_git() {
  if [[ -n $TOKEN_FILE && $origin == "$GITHUB_URL" ]]; then
    git_token "$@"
  else
    GIT_TERMINAL_PROMPT=0 git "$@"
  fi
}
resolve_commit() {
  git -C "$target" rev-parse --verify --end-of-options "$1^{commit}"
}

if [[ -e $CHECKOUT || -L $CHECKOUT ]]; then
  [[ ! -L $CHECKOUT && -d $CHECKOUT/.git && ! -L $CHECKOUT/.git ]] || fail "not a standalone checkout: $CHECKOUT"
  dirty=$(git -C "$CHECKOUT" status --porcelain) || fail 'could not inspect existing checkout'
  [[ -z $dirty ]] || fail "checkout has local changes: $CHECKOUT (left untouched)"
  origin=$(git -C "$CHECKOUT" remote get-url origin) || fail 'checkout has no origin'
  case $origin in
    "$GITHUB_URL"|"$EXE_URL"|"git@github.com:$REPO_SLUG.git") ;;
    *) fail "unexpected origin in $CHECKOUT; expected $REPO_SLUG" ;;
  esac
  target=$CHECKOUT
else
  if [[ -n $TOKEN_FILE ]]; then
    origin=$GITHUB_URL
  elif command -v curl >/dev/null && integrations=$(curl -q -fsS --max-time 8 https://reflection.int.exe.xyz/integrations) \
       && [[ $integrations =~ \"type\"[[:space:]]*:[[:space:]]*\"github\" ]]; then
    origin=$EXE_URL
  else
    fail 'attach the exe.dev GitHub integration or supply --token-file to clone the private repo'
  fi
  target=$WORK/checkout
  git init --quiet -- "$target"
  git -C "$target" remote add origin "$origin"
fi

# Fetch exactly the requested ref and check out what Git actually received.
# An already present full commit ID can be used offline, but moving refs cannot.
commit=''
if [[ $PIN_REV =~ ^[a-fA-F0-9]{40}$ ]]; then
  commit=$(resolve_commit "$remote_ref" 2>/dev/null) || commit=''
  [[ $commit == "$remote_ref" ]] || commit=''
fi
if [[ -z $commit ]]; then
  repo_git -C "$target" fetch --no-tags --no-recurse-submodules origin "$remote_ref" \
    || fail "fetch failed for $PIN_REV; check the revision, repository access, and token expiry"
  commit=$(resolve_commit FETCH_HEAD) || fail "revision is not a commit: $PIN_REV"
  if [[ $PIN_REV =~ ^[a-fA-F0-9]{40}$ && $commit != "$remote_ref" ]]; then
    fail "fetch did not return the requested commit: $PIN_REV"
  fi
fi
git -C "$target" checkout --quiet --no-overwrite-ignore --no-recurse-submodules --detach "$commit" \
  || fail "could not check out $PIN_REV"
if [[ $target != "$CHECKOUT" ]]; then mv -T -- "$target" "$CHECKOUT"; fi
say "PASS factory-config at $commit ($PIN_REV)"

if [[ -n $APP_KEY_SRC ]]; then
  write_file "$APP_KEY_DEST" 600 < "$APP_KEY_SRC"
fi
if [[ -s $WORK/env.add ]]; then
  {
    if [[ -s $ENV_FILE ]]; then cat -- "$ENV_FILE"; printf '\n'; fi
    cat -- "$WORK/env.add"
  } > "$WORK/env"
  write_file "$ENV_FILE" 600 < "$WORK/env"
fi

private_dir "$HOME/.ssh"
owned_file "$SSH_KEY"
owned_file "$SSH_KEY.pub"
if [[ ! -f $SSH_KEY ]]; then
  [[ ! -e $SSH_KEY.pub ]] || fail "only the public key exists: recover $SSH_KEY before retrying"
  ssh-keygen -q -t ed25519 -N '' -C "factory-control@$(hostname -s)" -f "$SSH_KEY"
fi
chmod 600 "$SSH_KEY"
if [[ ! -s $SSH_KEY.pub ]]; then
  ssh-keygen -y -P '' -f "$SSH_KEY" > "$WORK/ssh.pub"
  write_file "$SSH_KEY.pub" 600 < "$WORK/ssh.pub"
fi
owned_file "$SSH_CONFIG"
if [[ -f $SSH_CONFIG ]]; then chmod 600 "$SSH_CONFIG"; fi
# Respect an explicit alias anywhere in a Host list; aliases are case-insensitive.
if ! awk -v w="$WORKER" 'tolower($1)=="host" {
  for(i=2;i<=NF && $i !~ /^#/;i++) if (tolower($i)==tolower(w)) found=1
} END {exit !found}' "$SSH_CONFIG" 2>/dev/null; then
  {
    printf 'Host %s\n  HostName %s\n  IdentityFile ~/.ssh/factory-control\n  IdentitiesOnly yes\n  StrictHostKeyChecking yes\n\n' "$WORKER" "$WORKER_ADDR"
    if [[ -s $SSH_CONFIG ]]; then printf 'Host *\n'; cat -- "$SSH_CONFIG"; fi
  } > "$WORK/ssh.config"
  write_file "$SSH_CONFIG" 600 < "$WORK/ssh.config"
fi

# Only probe the configured worker, without accepting new host keys or using a forwarded agent.
worker_ready=0
if "$SSH_BIN" -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o UpdateHostKeys=no -o ControlPath=none -o ConnectTimeout=8 \
    -o IdentityAgent=none -o ForwardAgent=no -- "$WORKER" true 9<&-; then
  worker_ready=1
  say "PASS SSH to $WORKER"
else
  warn "SSH to $WORKER failed; verify the host key and authorize $SSH_KEY.pub (see docs/coordinator.md)"
fi

# Verify the runtime and credentials before even installing or reloading units.
run_control() { (cd "$CHECKOUT" && "$DEVENV_BIN" --profile control shell -- "$@" 9<&-); }
run_control python3 -c 'import sys
for path in sys.argv[1:]:
    with open(path, "rb") as source:
        compile(source.read(), path, "exec")
' factory/control/coordinator.py factory/dashboard/dashboard.py \
  || fail 'control profile or service entrypoint check failed; check the revision, Nix, and cache configuration'
app_ready=0
if [[ -n ${config[FACTORY_APP_ID]-} && -n ${config[FACTORY_APP_INSTALLATION_ID]-} && -r ${config[FACTORY_APP_KEY]:-} ]]; then
  if [[ -n ${config[FACTORY_CONTROL_MINT_BIN]-contrib/mint-app-token.sh} ]] &&
      run_control "${config[FACTORY_CONTROL_MINT_BIN]-contrib/mint-app-token.sh}" --app-id "${config[FACTORY_APP_ID]}" \
      --installation-id "${config[FACTORY_APP_INSTALLATION_ID]}" \
      --key "${config[FACTORY_APP_KEY]}" --repos "$ALLOWED_REPO" --role control >/dev/null; then
    app_ready=1
    say 'PASS GitHub App token mint (token discarded)'
  else
    warn "App token mint failed; check $ENV_FILE and the App installation's permissions"
  fi
else
  warn "App credentials incomplete; review $ENV_FILE"
fi
if (( DO_START && (!worker_ready || !app_ready) )); then
  fail '--start requires passing worker SSH and GitHub App checks; no service changes made'
fi

# systemd expands % specifiers even in quoted arguments. WorkingDirectory and
# EnvironmentFile accept a whole literal path (including interior spaces).
unit_literal() { printf '%s' "${1//%/%%}"; }
SERVICE_PATH="${DEVENV_BIN%/*}:${NIX_BIN%/*}:/usr/local/bin:/usr/bin:/bin"
for value in "$DEVENV_BIN" "$SERVICE_PATH"; do
  literal "$value" || fail 'tool paths cannot be represented safely in a unit'
done
render_unit() {
  local description=$1 entrypoint=$2
  shift 2
  cat <<EOF
[Unit]
Description=$description

[Service]
Type=exec
EnvironmentFile=$(unit_literal "$ENV_FILE")
Environment="NIX_CONFIG=$NIX_FEATURES"
Environment="PATH=$(unit_literal "$SERVICE_PATH")"
WorkingDirectory=$(unit_literal "$CHECKOUT")
ExecStart=":$(unit_literal "$DEVENV_BIN")" --profile control shell -- python3 -u $entrypoint${1:+ $1}
Restart=on-failure
RestartSec=15

[Install]
WantedBy=default.target
EOF
}
# Check activation prerequisites before replacing any service files.
manager_ready=0
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  manager_ready=1
fi
if (( DO_START )); then
  (( manager_ready )) || fail '--start needs an accessible systemd user manager'
  command -v loginctl >/dev/null || fail '--start needs loginctl'
fi
UNIT_DIR="$HOME/.config/systemd/user"
[[ ! -L $UNIT_DIR ]] || fail "refusing symlink at $UNIT_DIR"
mkdir -p -- "$UNIT_DIR"
owned_file "$UNIT_DIR/$UNIT"
owned_file "$UNIT_DIR/$DASH_UNIT"
render_unit 'Factory coordinator (durable intake + reconciliation)' '-m factory.control.coordinator' loop > "$WORK/$UNIT"
render_unit 'Factory dashboard (loopback web overview)' '-m factory.dashboard.dashboard' > "$WORK/$DASH_UNIT"
write_file "$UNIT_DIR/$UNIT" 644 < "$WORK/$UNIT"
write_file "$UNIT_DIR/$DASH_UNIT" 644 < "$WORK/$DASH_UNIT"

if (( manager_ready )); then
  systemctl --user daemon-reload || fail 'could not reload the systemd user manager'
else
  warn 'systemd --user unavailable; unit files were written but not loaded'
fi
if (( DO_START )); then
  run_user=$(id -un)
  if [[ $(loginctl show-user "$run_user" -p Linger --value 2>/dev/null) != yes ]]; then
    loginctl enable-linger "$run_user" || fail "could not enable linger for $run_user"
  fi
  systemctl --user restart "$UNIT" "$DASH_UNIT" || fail 'start failed; see journalctl --user -u factory-coordinator -u factory-dashboard'
  if ! systemctl --user is-active --quiet "$UNIT" || ! systemctl --user is-active --quiet "$DASH_UNIT"; then
    fail 'one or more services are not active; inspect the user journal'
  fi
  systemctl --user enable "$UNIT" "$DASH_UNIT" || fail 'services started, but enabling them for boot failed'
  say "PASS active and enabled: $UNIT, $DASH_UNIT"
else
  say "Prepared $UNIT and $DASH_UNIT without changing enablement or starting services."
  say "Review $ENV_FILE, resolve any warnings, then rerun with --start."
fi
