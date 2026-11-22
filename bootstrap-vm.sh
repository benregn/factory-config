#!/usr/bin/env bash
# Standalone, rerunnable preparation of one exe.dev Linux worker. Run as the
# worker account. The project profile, not bootstrap, supplies Zeroshot/Pi.
set -euo pipefail

NIX_MIN=2.35
NIX_INSTALL=2.35.6
NIX_INSTALL_SHA256=6f7bf206efb54cd4941fb274930dbc74fdfc16fcb06757ef261c8d7d69cfd60e
DEVENV_VERSION=2.4.0
CACHE_NAMES=(devenv.cachix.org cachix.cachix.org)
CACHE_KEYS=(
  'devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw='
  'cachix.cachix.org-1:eWNHQldwUO7G2VkjpnjDbWwy4KQ/HNxht7H4SSoMckM='
)
# https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
GITHUB_SSH_KEY='github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl'
REPO_RE='[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+'
HOST_RE='[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.int\.exe\.xyz'

say() { printf '%s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
ok() { printf 'PASS %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }
usage() {
  say 'Usage: bootstrap-vm.sh [--install-nix] [--driver-repo OWNER/REPO]'
  say 'Prepares a Linux worker (writes user config and installs devenv if absent).'
  say '  --install-nix          Install Nix if missing using a verified official installer.'
  say '  --driver-repo OWNER/REPO  Clone the target repo or verify its existing _driver checkout.'
}

install_nix=0
requested_repo=''
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --install-nix) install_nix=1; shift ;;
    --driver-repo)
      [[ ${2:-} =~ ^${REPO_RE}$ && $2 != */. && $2 != */.. && $2 != *.git ]] \
        || fail '--driver-repo requires OWNER/REPO (without .git)'
      requested_repo="$2"; shift 2 ;;
    *) fail "unknown argument $1 (see --help)" ;;
  esac
done

[ "$(uname -s)" = Linux ] || fail 'this bootstrap targets Linux VMs'
[ "$(id -u)" -ne 0 ] || fail 'run as the worker account, not root or sudo'
[[ ${HOME:-} = /* && -d $HOME ]] || fail 'HOME must be an existing absolute directory'
HOME="$(cd -- "$HOME" && pwd -P)"
export HOME
[ "$HOME" != / ] || fail 'HOME must not be /'
for cmd in curl jq git; do
  have "$cmd" || fail "$cmd is required (on Debian/Ubuntu: sudo apt-get install curl jq git)"
done
worker="$(id -un)"
say "== factory VM bootstrap: $worker on $(uname -m) =="
umask 077
export GIT_TERMINAL_PROMPT=0 GH_PROMPT_DISABLED=1

# Refuse aliasing of managed paths, including symlinked ancestors. Check before
# mkdir/chmod/write so a misconfigured home cannot redirect these operations.
real_path_required() {
  [[ ! -L $1 && $(realpath -m -- "$1") = "$1" ]] \
    || fail "managed path must not traverse symlinks: $1"
}
regular_or_missing() {
  real_path_required "$1"
  [[ ! -e $1 || ( -f $1 && -O $1 ) ]] || fail "expected a regular worker-owned file: $1"
}
append_line() { printf '\n%s\n' "$2" >> "$1"; }

# An SSH command or script rerun may not have loaded the Nix login profile yet.
load_nix() {
  local profile=/nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh
  if ! have nix && [ -r "$profile" ]; then
    # The upstream login snippet isn't required to support nounset.
    set +u
    # shellcheck disable=SC1090
    . "$profile"
    set -u
  fi
}
load_nix
if ! have nix; then
  [ "$install_nix" = 1 ] || fail 'Nix is missing; re-run with --install-nix'
  installer="$(mktemp)"
  trap 'rm -f -- "$installer"' EXIT
  curl -q -fsS --proto '=https' --max-time 60 \
    "https://releases.nixos.org/nix/nix-$NIX_INSTALL/install" -o "$installer" \
    || fail 'could not download the Nix installer'
  printf '%s  %s\n' "$NIX_INSTALL_SHA256" "$installer" | sha256sum --check --status \
    || fail 'Nix installer checksum did not match; nothing was executed'
  sh "$installer" --daemon --yes || fail 'the Nix installer failed'
  rm -f -- "$installer"
  trap - EXIT
  load_nix
  have nix || fail 'Nix not on PATH after install; open a new login session and retry'
fi
nix_version="$(nix --version)" || fail 'nix --version failed'
[[ $nix_version =~ [[:space:]]([0-9]+\.[0-9]+)(\.|[[:space:]]|$) ]] \
  || fail "cannot read Nix version: $nix_version"
[ "$(printf '%s\n' "$NIX_MIN" "${BASH_REMATCH[1]}" | sort -V | head -n 1)" = "$NIX_MIN" ] \
  || fail "Nix $NIX_MIN or newer is required (found $nix_version)"
ok "$nix_version"

nix_cli() { nix --extra-experimental-features 'nix-command flakes' "$@"; }
store="$(nix_cli store info --json)" || fail 'cannot connect to the configured Nix store'
jq -e 'type == "object" and (.trusted | type == "boolean")' <<< "$store" >/dev/null \
  || fail 'Nix store did not report whether the worker is trusted'
if ! jq -e '.trusted' <<< "$store" >/dev/null; then
  # Read root-managed settings, not user overrides that an untrusted daemon
  # client could set locally but the daemon wouldn't honor.
  [[ -z ${NIX_CONF_DIR:-} || $NIX_CONF_DIR = /etc/nix ]] \
    || fail 'unset NIX_CONF_DIR before checking system cache policy'
  system_settings="$(env -u NIX_CONFIG NIX_USER_CONF_FILES=/dev/null \
    nix --extra-experimental-features nix-command config show --json)" \
    || fail 'cannot read system Nix cache policy'
  for i in "${!CACHE_NAMES[@]}"; do
    if ! jq -e --arg url "https://${CACHE_NAMES[i]}" --arg key "${CACHE_KEYS[i]}" '
      ([.substituters.value[]?, .["trusted-substituters"].value[]?]
        | any(rtrimstr("/") == $url)) and
      (.["trusted-public-keys"].value | index($key) != null)
    ' <<< "$system_settings" >/dev/null; then
      warn 'Nix daemon cache policy needs administrator setup (docs/operations.md).'
      say "  extra-substituters = https://${CACHE_NAMES[0]} https://${CACHE_NAMES[1]}"
      say "  extra-trusted-public-keys = ${CACHE_KEYS[*]}"
      fail 'configure those caches in /etc/nix/nix.conf, restart nix-daemon, and rerun (do not grant Nix trust)'
    fi
  done
  ok 'system Nix policy lists the devenv caches and signing keys'
fi

# Add missing features without replacing other features or XDG configuration.
missing=()
if ! settings="$(nix config show --json 2>/dev/null)"; then
  missing+=(nix-command)
  settings="$(nix --extra-experimental-features nix-command config show --json)" \
    || fail 'cannot read effective Nix experimental features'
fi
jq -e '.["experimental-features"].value | index("flakes") != null' <<< "$settings" >/dev/null \
  || missing+=(flakes)
if [ "${#missing[@]}" -gt 0 ]; then
  [[ -z ${NIX_USER_CONF_FILES:-} ]] || fail 'enable nix-command and flakes in NIX_USER_CONF_FILES and rerun'
  nix_conf="${XDG_CONFIG_HOME:-$HOME/.config}/nix/nix.conf"
  regular_or_missing "$nix_conf"
  mkdir -p -- "${nix_conf%/*}"
  append_line "$nix_conf" "extra-experimental-features = ${missing[*]}"
fi
nix config show --json \
  | jq -e '.["experimental-features"].value | index("nix-command") != null and index("flakes") != null' >/dev/null \
  || fail 'enable both nix-command and flakes in effective Nix settings (check NIX_CONFIG)'

# Consider both supported default profile locations on non-login runs.
export PATH="$PATH:$HOME/.nix-profile/bin:${XDG_STATE_HOME:-$HOME/.local/state}/nix/profile/bin"
if ! have devenv; then
  nix profile add "github:cachix/devenv/v$DEVENV_VERSION" --accept-flake-config \
    || fail 'could not install devenv in the Nix user profile'
  have devenv || fail 'devenv not on PATH after install; open a new login session and retry'
fi
version="$(devenv --version)" || fail 'devenv --version failed'
[[ $version =~ ^devenv[[:space:]]"$DEVENV_VERSION"(\+[0-9A-Za-z]+)?([[:space:]]|$) ]] \
  || fail "expected devenv $DEVENV_VERSION on PATH (found $version); select the tested version and rerun"
ok "$version"

work="$HOME/factory-work"
state="$HOME/.local/state/factory"
zero="$HOME/.local/state/zeroshot"
config="$HOME/.config/factory/config"
known_hosts="$HOME/.ssh/known_hosts"
regular_or_missing "$config"
regular_or_missing "$known_hosts"
for dir in "$work" "$state/secrets" "$state/jobs" "$zero"; do
  real_path_required "$dir"
done
mkdir -p -- "$work" "$state/secrets" "$state/jobs" "$zero" "${config%/*}" "${known_hosts%/*}"
chmod 700 -- "$state/secrets" "${known_hosts%/*}"
if ! grep -qxF -- "$GITHUB_SSH_KEY" "$known_hosts" 2>/dev/null; then
  append_line "$known_hosts" "$GITHUB_SSH_KEY"
fi
chmod 600 -- "$known_hosts"
# Don't edit /etc/ssh/ssh_config: some Nix OpenSSH builds omit GSSAPI support.
if grep -iqE '^[[:space:]]*GSSAPI' /etc/ssh/ssh_config /etc/ssh/ssh_config.d/*.conf 2>/dev/null; then
  warn 'if Nix SSH reports unsupported GSSAPI options, see docs/operations.md for the per-user workaround'
fi

get_json() {
  curl -q -fsS --proto '=https' --connect-timeout 4 --max-time 8 --max-filesize 1048576 "$1"
}
# Use only structured type/help pairs, never URLs from comments or other
# integrations. The API does not provide separate host/repository fields.
github_candidates=()
llm_host=''
if integrations="$(get_json https://reflection.int.exe.xyz/integrations 2>/dev/null)" \
    && jq -e '.integrations | type == "array"' <<< "$integrations" >/dev/null 2>&1; then
  mapfile -t github_candidates < <(jq -r '
    .integrations[] | objects | select(.type == "github") | .help | strings
    | select(explode | all(. >= 32 and . != 127))
  ' <<< "$integrations")
  while IFS= read -r help; do
    if [[ $help =~ ^curl[[:blank:]]+https://(${HOST_RE})/v1/models$ ]]; then
      llm_host="${BASH_REMATCH[1]}"
      break
    fi
  done < <(jq -r '
    .integrations[] | objects | select(.type == "llm") | .help | strings
    | select(explode | all(. >= 32 and . != 127))
  ' <<< "$integrations")
else
  warn 'exe.dev integration discovery unavailable; no integration defaults inferred'
fi
proxy_host='' probe_repo=''
for help in "${github_candidates[@]}"; do
  if [[ $help =~ ^git[[:blank:]]+clone[[:blank:]]+https://(${HOST_RE})/(${REPO_RE})\.git$ ]]; then
    host="${BASH_REMATCH[1]}"
    repo="${help##*https://"$host"/}"
    repo="${repo%.git}"
    [[ $repo != */. && $repo != */.. ]] || continue
    if [[ -z $probe_repo || ${repo,,} = "${requested_repo,,}" ]]; then
      proxy_host="$host" probe_repo="$repo"
    fi
    [[ ${repo,,} != "${requested_repo,,}" ]] || break
  fi
done

config_has() { grep -qsE "^[[:blank:]]*(export[[:blank:]]+)?$1=" "$config"; }
config_assignment() { grep -E "^[[:blank:]]*(export[[:blank:]]+)?$1=" "$config" | tail -n 1; }
# A simple explicit GH_HOST assignment (including empty for App mode) wins.
# Do not source shell code during bootstrap. Reject ambiguous GH_HOST values
# rather than probing or rewriting against a different host than factory uses.
host_line_re='^[[:blank:]]*(export[[:blank:]]+)?GH_HOST=([A-Za-z0-9.-]*)([[:blank:]]+(#.*)?)?$'
if config_has GH_HOST; then
  host_line="$(config_assignment GH_HOST)"
  [[ $host_line =~ $host_line_re ]] || fail "use a literal GH_HOST=hostname (or GH_HOST=) in $config"
  github_host="${BASH_REMATCH[2]}"
else
  github_host="${GH_HOST-$proxy_host}"
fi
if [[ -n $github_host && ! $github_host =~ ^${HOST_RE}$ ]]; then
  fail 'proxy mode in this bootstrap requires an exe.dev .int.exe.xyz hostname; unset GH_HOST for App mode'
fi

# Resolve Git URL rewrites without making a network request. Do not print the
# resolved URL: an existing Git rule may include credentials.
resolve_git_url() {
  git -C "$1" ls-remote --get-url -- "$2" || fail 'could not resolve Git URL; check Git configuration'
}
require_git_url() {
  local resolved
  resolved="$(resolve_git_url "$1" "$2")" || exit 1
  [[ $resolved = "$3" ]] || fail 'conflicting Git insteadOf rule; inspect Git configuration and rerun'
}

repo_to_probe="$requested_repo"
if [[ -z $repo_to_probe && $proxy_host = "$github_host" ]]; then repo_to_probe="$probe_repo"; fi
if [ -n "$github_host" ]; then
  # Check both prefixes before writing either rule. Equal-length old rules
  # can win, and a longer repo-specific rule can also override these aliases.
  rewrite="url.https://$github_host/.insteadOf"
  for old in 'git@github.com:' 'ssh://git@github.com/'; do
    resolved="$(resolve_git_url "$work" "$old")" || exit 1
    [[ $resolved = "$old" || $resolved = "https://$github_host/" ]] \
      || fail 'conflicting Git insteadOf rule for GitHub SSH; inspect Git configuration and rerun'
    if [ -n "$repo_to_probe" ]; then
      resolved="$(resolve_git_url "$work" "$old$repo_to_probe.git")" || exit 1
      [[ $resolved = "$old$repo_to_probe.git" || $resolved = "https://$github_host/$repo_to_probe.git" ]] \
        || fail 'conflicting Git insteadOf rule for the requested GitHub repository; inspect Git configuration and rerun'
    fi
  done
fi

# Verify the actual driver root, its sole origin and the effective clone/fetch
# URL. Never update or clobber an existing directory.
if [ -n "$requested_repo" ]; then
  driver="$work/_driver"
  expected_host="${github_host:-github.com}"
  driver_url="https://$expected_host/$requested_repo.git"
  real_path_required "$driver"
  if [ -e "$driver" ]; then
    top="$(git -C "$driver" rev-parse --show-toplevel)" || fail '_driver is not a checkout'
    origin="$(git -C "$driver" config --local --get-all remote.origin.url)" \
      || fail 'existing _driver has no Git origin; inspect it manually'
    origin_lower="${origin,,}"
    [[ $top = "$driver" && ${origin_lower%.git} = "https://$expected_host/${requested_repo,,}" ]] \
      || fail "existing _driver must be a checkout of https://$expected_host/$requested_repo with exactly one origin URL"
    require_git_url "$driver" origin "$origin"
    ok "driver checkout present: $driver"
  elif [ -n "$github_host" ]; then
    require_git_url "$work" "$driver_url" "$driver_url"
    git -C "$work" -c http.followRedirects=false -c http.lowSpeedLimit=1 -c http.lowSpeedTime=30 \
      clone -- "$driver_url" "$driver" \
      || fail 'driver clone failed; check that the requested repository is attached to the GitHub integration'
  else
    require_git_url "$work" "$driver_url" "$driver_url"
    token_file="$state/secrets/github-token"
    regular_or_missing "$token_file"
    [ -s "$token_file" ] || fail "--driver-repo requires an attached GitHub integration or an App token in $token_file"
    token_mode="$(stat -c '%a' -- "$token_file")"
    (( (8#$token_mode & 077) == 0 )) || fail "chmod 600 $token_file before using the App token"
    # Reset ambient helpers for this invocation. The token is read only on
    # 'get' for HTTPS github.com and never sent to a credential store or argv.
    # shellcheck disable=SC2016
    FACTORY_BOOTSTRAP_TOKEN_FILE="$token_file" git -C "$work" -c credential.helper= \
      -c http.followRedirects=false -c http.lowSpeedLimit=1 -c http.lowSpeedTime=30 \
      -c 'credential.https://github.com.helper=!f() {
        [ "$1" = get ] || return 0
        printf "username=x-access-token\npassword=%s\n" "$(cat "$FACTORY_BOOTSTRAP_TOKEN_FILE")"
      }; f' clone -- "$driver_url" "$driver" \
      || fail 'driver clone failed; check the App token permissions and expiry'
  fi
fi

if [ -n "$github_host" ]; then
  # Needed by other checkouts and the Nix fetcher of the locked git+ssh input.
  for old in 'git@github.com:' 'ssh://git@github.com/'; do
    if ! git config --global --get-all "$rewrite" | grep -xF -- "$old" >/dev/null; then
      git config --global --add "$rewrite" "$old"
    fi
    require_git_url "$work" "$old" "https://$github_host/"
  done
  if [ -n "$repo_to_probe" ]; then
    probe_url="https://$github_host/$repo_to_probe.git"
    require_git_url "$work" "$probe_url" "$probe_url"
    if timeout 15s git -C "$work" -c http.followRedirects=false ls-remote "$probe_url" >/dev/null 2>&1; then
      ok "git access via $github_host ($repo_to_probe)"
    else
      warn "git access via $github_host ($repo_to_probe) was not verified"
    fi
    if have gh; then
      if GH_HOST="$github_host" timeout 15s gh api "repos/$repo_to_probe" >/dev/null 2>&1; then
        ok "gh API access via $github_host ($repo_to_probe)"
      else
        warn "gh API access via $github_host ($repo_to_probe) was not verified; run factory doctor"
      fi
    fi
  fi
  say "For bare gh commands: export GH_HOST=$github_host"
fi

# Only configure an unconfigured gateway. Do not pair discovered defaults
# with another endpoint's settings or rely on a model set only for this run.
model='' save_model=0
if [[ -n $llm_host && -z ${FACTORY_PI_PROVIDER:-} ]]; then
  auto_gateway=1
  for key in FACTORY_PI_PROVIDER FACTORY_GATEWAY_BASE_URL FACTORY_GATEWAY_API_KEY FACTORY_GATEWAY_API; do
    if config_has "$key" || [[ -n ${!key:-} ]]; then auto_gateway=0; fi
  done
  if [ "$auto_gateway" = 1 ]; then
    llm_base="https://$llm_host/v1"
    if config_has FACTORY_PI_MODEL; then
      model_line="$(config_assignment FACTORY_PI_MODEL)"
      model_re='^[[:blank:]]*(export[[:blank:]]+)?FACTORY_PI_MODEL=([A-Za-z0-9][A-Za-z0-9._:/@+-]*)([[:blank:]]+(#.*)?)?$'
      if [[ $model_line =~ $model_re ]]; then model="${BASH_REMATCH[2]}"; fi
      [ -n "$model" ] || warn 'gateway defaults skipped; set a literal FACTORY_PI_MODEL or configure the gateway manually'
    elif [ -n "${FACTORY_PI_MODEL:-}" ]; then
      warn 'gateway defaults skipped; persist FACTORY_PI_MODEL in the worker config or unset it and rerun'
    else
      model="$(get_json "$llm_base/models" 2>/dev/null | jq -r '[.data[]? | objects | .id | strings
        | select(test("^[A-Za-z0-9][A-Za-z0-9._:/@+-]*\\z"))][0] // empty' 2>/dev/null)" || model=''
      [ -n "$model" ] || warn "no usable model returned by $llm_base/models; configure FACTORY_PI_MODEL manually"
      save_model=1
    fi
  fi
fi

if have loginctl && loginctl show-user "$worker" -p Linger --value 2>/dev/null | grep -x yes >/dev/null; then
  ok "linger enabled for $worker"
elif have loginctl && loginctl --no-ask-password enable-linger "$worker" \
    && loginctl show-user "$worker" -p Linger --value | grep -x yes >/dev/null; then
  ok "linger enabled for $worker"
else
  warn "linger not verified for $worker; check detached jobs survive logout before running them"
fi

# Creating the config opts the project into private factory inputs. Do it
# after required preparation succeeds and never overwrite existing settings.
if [ ! -e "$config" ]; then touch -- "$config"; fi
if ! config_has GH_HOST && [[ -n $github_host || ${GH_HOST+x} ]]; then
  append_line "$config" "GH_HOST=$github_host"
fi
if [ -n "$model" ]; then
  {
    printf '\nFACTORY_GATEWAY_BASE_URL=%s\n' "$llm_base"
    printf 'FACTORY_GATEWAY_API_KEY=exe-ambient\nFACTORY_GATEWAY_API=openai-responses\n'
    if [ "$save_model" = 1 ]; then printf 'FACTORY_PI_MODEL=%s\n' "$model"; fi
    printf 'FACTORY_PI_PROVIDER=gateway\n'
  } >> "$config"
  ok "gateway lane defaults available in $config"
fi

# Persistent zeroshot UI on the exe.dev ingress port. The exe.dev edge proxy
# authenticates and then connects to the VM's loopback, so nothing here needs
# a non-loopback bind. `zeroshot ui` itself only binds loopback and only
# accepts Host and Origin headers equal to its own listen address, so a small
# forwarder rewrites those two headers and streams responses (the history feed
# is SSE and must not be buffered). Both are user services — linger above
# keeps them running across logout and reboots.
write_unit() {
  local dest=$1 tmp
  regular_or_missing "$dest"
  tmp="$dest.tmp.$$"
  cat > "$tmp"
  mv -f -- "$tmp" "$dest"
}
ui_unit=zeroshot-ui.service
ui_proxy=zeroshot-ui-proxy.service
ui_listen=127.0.0.1:4173
ui_port=8000
ui_checkout="$work/_driver"
unit_dir="$HOME/.config/systemd/user"
if [ -d "$ui_checkout" ]; then
  real_path_required "$unit_dir"
  mkdir -p -- "$unit_dir"
  devenv_bin="$(type -P devenv)"
  nix_bin="$(type -P nix)"
  service_path="${devenv_bin%/*}:${nix_bin%/*}:/usr/local/bin:/usr/bin:/bin"
  write_unit "$unit_dir/$ui_unit" <<EOF
[Unit]
Description=zeroshot UI (local run history and profile editor)

[Service]
Type=exec
Environment="NIX_CONFIG=extra-experimental-features = nix-command flakes"
Environment="PATH=$service_path"
WorkingDirectory=$ui_checkout
ExecStart=$devenv_bin --profile factory shell -- zeroshot ui --listen $ui_listen
Restart=on-failure
RestartSec=15
TimeoutStartSec=600

[Install]
WantedBy=default.target
EOF
  if python_bin="$(type -P python3)"; then
    ui_conf_dir="$HOME/.config/zeroshot-ui"
    real_path_required "$ui_conf_dir"
    mkdir -p -- "$ui_conf_dir"
    write_unit "$ui_conf_dir/proxy.py" <<EOF
#!/usr/bin/env python3
"""Publish the loopback zeroshot UI on the exe.dev ingress port.

The UI only accepts requests whose Host and Origin headers match its own
listen address (a DNS-rebinding/CSRF guard). This forwarder rewrites those
two headers to the upstream origin and streams responses so the SSE history
feed stays live."""
import http.client
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = ("127.0.0.1", $ui_port)
UPSTREAM = ("${ui_listen%:*}", ${ui_listen##*:})
UPSTREAM_AUTHORITY = "$ui_listen"
UPSTREAM_ORIGIN = "http://$ui_listen"

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "expect",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {
            k: v for k, v in self.headers.items()
            if k.lower() not in HOP_BY_HOP and k.lower() != "host"
        }
        headers["Host"] = UPSTREAM_AUTHORITY
        if "Origin" in self.headers:
            headers["Origin"] = UPSTREAM_ORIGIN
        upstream = http.client.HTTPConnection(*UPSTREAM, timeout=None)
        try:
            upstream.request(self.command, self.path, body=body, headers=headers)
            resp = upstream.getresponse()
        except OSError:
            upstream.close()
            self.send_error(502, "zeroshot ui unreachable")
            return
        self.send_response(resp.status, resp.reason)
        has_length = False
        for key, value in resp.getheaders():
            if key.lower() in HOP_BY_HOP:
                continue
            if key.lower() == "content-length":
                has_length = True
            self.send_header(key, value)
        if not has_length:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        try:
            read1 = getattr(resp, "read1", resp.read)
            while True:
                chunk = read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            upstream.close()

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_PATCH = _forward
    do_DELETE = _forward
    do_HEAD = _forward
    do_OPTIONS = _forward

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    ThreadingHTTPServer(LISTEN, Handler).serve_forever()
EOF
    write_unit "$unit_dir/$ui_proxy" <<EOF
[Unit]
Description=Publish zeroshot UI on the exe.dev ingress port $ui_port
BindsTo=$ui_unit
After=$ui_unit

[Service]
Type=exec
ExecStart=$python_bin $ui_conf_dir/proxy.py
Restart=on-failure
RestartSec=15

[Install]
WantedBy=default.target
EOF
  else
    warn "python3 not found; $ui_proxy not installed — install python3 and rerun for external UI access"
  fi
  if have systemctl && systemctl --user show-environment >/dev/null 2>&1; then
    systemctl --user daemon-reload || warn 'systemd --user reload failed'
    if systemctl --user enable "$ui_unit" >/dev/null 2>&1 &&
       systemctl --user restart "$ui_unit" && sleep 2 && systemctl --user is-active --quiet "$ui_unit"; then
      ok "$ui_unit active on $ui_listen"
    else
      warn "$ui_unit not active; see journalctl --user -u $ui_unit"
    fi
    if [ -f "$unit_dir/$ui_proxy" ]; then
      if systemctl --user enable "$ui_proxy" >/dev/null 2>&1 &&
         systemctl --user restart "$ui_proxy" && sleep 1 && systemctl --user is-active --quiet "$ui_proxy"; then
        ok "$ui_proxy active on 127.0.0.1:$ui_port"
      else
        warn "$ui_proxy not active; see journalctl --user -u $ui_proxy"
      fi
    fi
  else
    warn 'systemd --user unavailable; UI unit files were written but not enabled'
  fi
else
  say 'note: no driver checkout; zeroshot UI units not installed (rerun with --driver-repo)'
fi

df -h "$HOME" | sed 's/^/disk: /' || warn 'could not report free disk space'
say 'Bootstrap complete. See docs/credentials.md for credential setup.'
say 'In the driver checkout, verify its factory lock pin and run: devenv --profile factory shell factory doctor'
