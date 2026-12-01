#!/usr/bin/env bash
# check-tools.sh — compare pinned tool versions against upstream releases.
#
#   contrib/check-tools.sh [--quiet]
#
# Prints one line per pin: name, pinned value, latest upstream, status
# (ok | DRIFT | MISMATCH | unknown). Exit 0 when everything is current,
# 1 on any drift, 2 on usage/infra errors. Requires: curl, python3.
# Network-free usage is not supported — every check is a read-only GET.
set -euo pipefail

cd "$(dirname "$0")/.."
REPO_ROOT="$PWD"
quiet=0
[ "${1:-}" = "--quiet" ] && quiet=1
[ "${1:-}" = "" ] || [ "$quiet" = 1 ] || { echo "usage: contrib/check-tools.sh [--quiet]" >&2; exit 2; }

command -v curl >/dev/null || { echo "need curl" >&2; exit 2; }
command -v python3 >/dev/null || { echo "need python3" >&2; exit 2; }

drift=0
lookup_failed=0

jget() { # jget URL python-expr — GET json, print expr(d). Exit 3 on failure;
         # callers run it inside $(), so failure must surface via exit code,
         # not a flag assignment (which would stay in the subshell).
  local body auth=()
  # api.github.com allows 60 unauthenticated req/h per IP — shared CI egress
  # IPs are pre-exhausted. Scoped to GitHub so the token never leaks elsewhere.
  if [ -n "${GITHUB_TOKEN:-}" ]; then
    case "$1" in
      https://api.github.com/*) auth=(-H "Authorization: Bearer $GITHUB_TOKEN") ;;
    esac
  fi
  body="$(curl -fsSL --max-time 15 ${auth[@]+"${auth[@]}"} "$1" 2>/dev/null)" || return 3
  printf '%s' "$body" | python3 -c "$2" 2>/dev/null
}

pinned() { # pinned FILE REGEX — first capture group of first match.
  python3 -c "
import re, sys
m = re.search(sys.argv[2], open(sys.argv[1]).read())
print(m.group(1) if m else '')" "$1" "$2"
}

report() { # report NAME PINNED LATEST [advisory]
  local name="$1" pin="${2:-?}" latest="${3:-}"
  local status
  if [ -z "$latest" ]; then status=unknown
  elif [ "$pin" = "$latest" ]; then status=ok
  elif [ "${4:-}" = advisory ]; then status=behind
  else status=DRIFT; drift=1; fi
  printf '%-14s %-12s %-14s %s\n' "$name" "$pin" "${latest:-n/a}" "$status"
}

gh_latest() { # gh_latest OWNER/REPO — latest release tag minus leading v
  jget "https://api.github.com/repos/$1/releases/latest" \
    "import json,sys; print(json.load(sys.stdin)['tag_name'].lstrip('v'))"
}

gh_rev() { # gh_rev OWNER/REPO REF — head sha of a branch/tag
  jget "https://api.github.com/repos/$1/commits/$2" \
    "import json,sys; print(json.load(sys.stdin)['sha'])"
}

# --- zeroshot: GitHub release tarball pin (nix/packages.nix + bin/factory) --
zs_pin="$(pinned nix/packages.nix 'zeroshot = "([0-9.]+)"')"
zs_pin_mirror="$(pinned bin/factory 'PIN_ZEROSHOT="([0-9.]+)"')"
if [ "$zs_pin" != "$zs_pin_mirror" ]; then
  printf '%-14s %-12s %-14s %s\n' zeroshot "$zs_pin" "bin/factory=$zs_pin_mirror" MISMATCH
  drift=1
else
  zs_latest="$(gh_latest the-open-engine/zeroshot)" || lookup_failed=1
  report zeroshot "$zs_pin" "$zs_latest"
fi

# --- pi: npm tarball pin (nix/packages.nix + vendored lockfile + bin/factory)
pi_pin="$(pinned nix/packages.nix 'pi = "([0-9.]+)"')"
pi_lock="$(python3 -c "import json; print(json.load(open('nix/pi-package-lock.json'))['version'])" 2>/dev/null || echo '?')"
pi_pin_mirror="$(pinned bin/factory 'PIN_PI="([0-9.]+)"')"
if [ "$pi_pin" != "$pi_pin_mirror" ] || [ "$pi_pin" != "$pi_lock" ]; then
  printf '%-14s %-12s %-14s %s\n' pi "$pi_pin" "pin=$pi_pin_mirror,lock=$pi_lock" MISMATCH
  drift=1
else
  pi_latest="$(jget 'https://registry.npmjs.org/@earendil-works%2Fpi-coding-agent' \
    "import json,sys; print(json.load(sys.stdin)['dist-tags']['latest'])")" || lookup_failed=1
  report pi "$pi_pin" "$pi_latest"
fi

# --- devenv CLI: bootstrap version pins (advisory — tested-version only) ----
dv_vm="$(pinned bootstrap-vm.sh 'DEVENV_VERSION=([0-9.]+)')"
dv_ctl="$(pinned bootstrap-control.sh 'DEVENV_TAG=v([0-9.]+)')"
if [ "$dv_vm" != "$dv_ctl" ]; then
  printf '%-14s %-12s %-14s %s\n' devenv "$dv_vm" "control=$dv_ctl" MISMATCH
  drift=1
else
  dv_latest="$(gh_latest cachix/devenv)" || lookup_failed=1
  # Advisory like the lock rows: the CLI pin is a tested-version choice, a
  # newer upstream release alone should not fail the monitor.
  report devenv "$dv_vm" "$dv_latest" advisory
fi

# --- devenv.lock inputs: locked rev vs branch head --------------------------
python3 - <<'EOF' > /tmp/.check-tools-lock.$$
import json
for name, n in json.load(open('devenv.lock'))['nodes'].items():
    if name == 'root':
        continue
    lk, og = n.get('locked', {}), n.get('original', {})
    if lk.get('type') == 'github':
        print(f"{name} {lk['owner']}/{lk['repo']} {lk['rev']} {og.get('ref', '-')}")
EOF
while read -r name repo rev oref; do
  # original.ref names the exact tracked branch; infer only when absent
  # (the implicit `devenv` input records no ref and tracks main).
  ref="$oref"
  if [ "$ref" = "-" ]; then
    case "$repo" in
      cachix/devenv) ref=main ;;
      *) ref= ;;
    esac
  fi
  head=""
  if [ -n "$ref" ]; then
    head="$(gh_rev "$repo" "$ref")" || lookup_failed=1
  fi
  # Advisory only: rolling inputs are behind by construction; `devenv update`
  # refreshes them and needs a full retest, so they never fail the check.
  report "lock:$name" "${rev:0:10}" "${head:+${head:0:10}}" advisory
done < /tmp/.check-tools-lock.$$
rm -f /tmp/.check-tools-lock.$$

# --- internal consistency: README comment line ------------------------------
readme_pin="$(python3 -c "
import re
m = re.search(r'pinned zeroshot ([0-9.]+), pi ([0-9.]+)', open('README.md').read())
print(f'{m.group(1)},{m.group(2)}' if m else '')" 2>/dev/null)"
if [ -n "$readme_pin" ] && [ "$readme_pin" != "$zs_pin,$pi_pin" ]; then
  printf '%-14s %-12s %-14s %s\n' readme "$readme_pin" "$zs_pin,$pi_pin" MISMATCH
  drift=1
fi

# Infra failures outrank drift: 'unknown' rows mean the verdicts above are
# unreliable, so a registry outage can never masquerade as "all current".
if [ "$lookup_failed" = 1 ]; then
  [ "$quiet" = 0 ] && printf '\nupstream lookup(s) failed — results above are unreliable; rerun after the outage\n' >&2
  exit 2
fi
if [ "$drift" = 1 ]; then
  [ "$quiet" = 0 ] && printf '\nbehind — run contrib/bump-tools.sh <zeroshot|pi> [version]; devenv/lock rows are advisory (devenv update + retest)\n' >&2
  exit 1
fi
[ "$quiet" = 0 ] && echo 'all pins current'
exit 0
