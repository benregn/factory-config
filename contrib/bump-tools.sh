#!/usr/bin/env bash
# bump-tools.sh — update pinned tool versions in nix/packages.nix and keep
# every mirror (bin/factory PIN_*, README comment, vendored lockfile, FOD
# hashes) in sync.
#
#   contrib/bump-tools.sh [--no-test] <tool[=VERSION]>...
#
#   contrib/bump-tools.sh pi              # bump pi to latest npm dist-tag
#   contrib/bump-tools.sh zeroshot=17.2.0 # bump zeroshot to an explicit tag
#   contrib/bump-tools.sh pi zeroshot     # both
#
# Requires: curl, python3, nix+devenv. pi additionally needs npm on PATH
# (for `npm install --package-lock-only` regenerating the vendored lock).
# After editing, runs `devenv --profile factory test` unless --no-test.
# The script edits files in place — review `git diff` before committing.
set -euo pipefail

cd "$(dirname "$0")/.."
say() { printf '%s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
note() { printf '%s\n' "$*" >&2; }

run_test=1
tools=()
for a in "$@"; do
  case "$a" in
    --no-test) run_test=0 ;;
    zeroshot|zeroshot=*|pi|pi=*) tools+=("$a") ;;
    all) tools+=(zeroshot pi) ;;
    *) fail "unknown arg $a (tools: zeroshot, pi, all)" ;;
  esac
done
[ ${#tools[@]} -gt 0 ] || fail "usage: contrib/bump-tools.sh [--no-test] <tool[=VERSION]>..."

command -v curl >/dev/null || fail 'need curl'
command -v python3 >/dev/null || fail 'need python3'

latest() { # latest TOOL — upstream newest version
  case "$1" in
    zeroshot) curl -fsSL --max-time 15 \
      https://api.github.com/repos/the-open-engine/zeroshot/releases/latest \
      | python3 -c "import json,sys; print(json.load(sys.stdin)['tag_name'].lstrip('v'))" ;;
    pi) curl -fsSL --max-time 15 \
      'https://registry.npmjs.org/@earendil-works%2Fpi-coding-agent' \
      | python3 -c "import json,sys; print(json.load(sys.stdin)['dist-tags']['latest'])" ;;
  esac
}

# Rebuild the README pin comment from the just-written packages.nix values.
readme_sync() {
  python3 - <<'EOF'
import re
pkgs = open('nix/packages.nix').read()
zs = re.search(r'zeroshot = "([0-9.]+)"', pkgs).group(1)
pi = re.search(r'pi = "([0-9.]+)"', pkgs).group(1)
tools = re.search(r'tools = "([0-9.]+)"', pkgs).group(1)
rd = open('README.md').read()
new, n = re.subn(r'pinned zeroshot [0-9.]+, pi [0-9.]+, tools [0-9.]+',
                 f'pinned zeroshot {zs}, pi {pi}, tools {tools}', rd)
assert n == 1, 'README pin comment not found'
open('README.md', 'w').write(new)
EOF
}

bump_zeroshot() {
  local ver="$1"
  [ -n "$ver" ] || ver="$(latest zeroshot)" || fail 'could not resolve latest zeroshot'
  [ -n "$ver" ] || fail 'could not resolve latest zeroshot'
  say "== zeroshot -> $ver"

  local sums
  sums="$(curl -fsSL --max-time 30 \
    "https://github.com/the-open-engine/zeroshot/releases/download/v${ver}/SHA256SUMS")" \
    || fail "no SHA256SUMS at v${ver}"
  SUMS="$sums" VER="$ver" python3 - <<'EOF'
import os, re, sys
sums = dict()
for line in os.environ['SUMS'].splitlines():
    parts = line.split()
    if len(parts) == 2 and parts[1].endswith('.tar.gz'):
        sums[parts[1]] = parts[0]
ver = os.environ['VER']
src = open('nix/packages.nix').read()
src, n = re.subn(r'zeroshot = "[0-9.]+"', f'zeroshot = "{ver}"', src, count=1)
assert n == 1, 'versions.zeroshot not found'
src, n = re.subn(r'(Release targets published by the-open-engine/zeroshot for v)[0-9]+\.[0-9]+\.[0-9]+',
                 rf'\g<1>{ver}', src, count=1)
assert n == 1, 'release comment not found'
def sha_for(target):
    name = f'zeroshot-v{ver}-{target}.tar.gz'
    assert name in sums, f'{name} absent from SHA256SUMS'
    return sums[name]
# Each zeroshotRelease block: `target = "<t>";\n      sha256 = "<hex>"`
src, n = re.subn(
    r'(target = "([a-z0-9_-]+)";\s*\n\s*sha256 = ")[0-9a-f]{64}"',
    lambda m: f'{m.group(1)}{sha_for(m.group(2))}"', src)
assert n >= 4, f'expected >=4 target blocks, rewrote {n}'
open('nix/packages.nix', 'w').write(src)
print(f'  rewrote {n} target hashes from upstream SHA256SUMS')
EOF
  python3 -c "
import re
s = open('bin/factory').read()
s, n = re.subn(r'PIN_ZEROSHOT=\"[0-9.]+\"', 'PIN_ZEROSHOT=\"$ver\"', s, count=1)
assert n == 1, 'PIN_ZEROSHOT not found'
open('bin/factory', 'w').write(s)"
  readme_sync
  say '  updated nix/packages.nix, bin/factory PIN_ZEROSHOT, README'
}

bump_pi() {
  local ver="$1"
  [ -n "$ver" ] || ver="$(latest pi)" || fail 'could not resolve latest pi'
  [ -n "$ver" ] || fail 'could not resolve latest pi'
  say "== pi -> $ver"
  command -v npm >/dev/null || fail 'pi bump needs npm on PATH (lockfile regen)'

  local meta integrity
  meta="$(curl -fsSL --max-time 15 \
    'https://registry.npmjs.org/@earendil-works%2Fpi-coding-agent')" \
    || fail 'npm registry unreachable'
  integrity="$(printf '%s' "$meta" | python3 -c "
import json, sys
d = json.load(sys.stdin)
print(d['versions']['$ver']['dist']['integrity'])")" \
    || fail "no dist.integrity for pi $ver"
  say "  tarball integrity $integrity"

  local tmp; tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' RETURN
  # Snapshot originals BEFORE any mutation — the fallback path's rollback
  # must restore the pre-bump pair, not the half-written one.
  cp nix/packages.nix "$tmp/packages.nix.orig"
  cp nix/pi-package-lock.json "$tmp/pi-package-lock.json.orig"
  curl -fsSL --max-time 60 \
    "https://registry.npmjs.org/@earendil-works/pi-coding-agent/-/pi-coding-agent-${ver}.tgz" \
    -o "$tmp/pi.tgz" || fail 'tarball download failed'
  tar -xzf "$tmp/pi.tgz" -C "$tmp" package/package.json
  (cd "$tmp/package" \
    && npm install --package-lock-only --ignore-scripts --no-audit --no-fund \
       --registry=https://registry.npmjs.org >/dev/null) \
    || fail 'npm lockfile generation failed'
  cp "$tmp/package/package-lock.json" nix/pi-package-lock.json
  say '  regenerated nix/pi-package-lock.json'

  # npmDepsHash: prefer prefetch-npm-deps (no broken intermediate state);
  # fall back to the fakeHash build-error dance when flakes/prefetch unavailable.
  local dephash=""
  if command -v nix >/dev/null && nix flake metadata nixpkgs >/dev/null 2>&1; then
    dephash="$(nix run nixpkgs#prefetch-npm-deps -- nix/pi-package-lock.json 2>/dev/null | tail -1 || true)"
  fi
  if [ -z "$dephash" ]; then
    note '  prefetch-npm-deps unavailable — resolving npmDepsHash via fakeHash build'
    python3 -c "
import re
s = open('nix/packages.nix').read()
s, n = re.subn(r'npmDepsHash = \"[^\"]+\"', 'npmDepsHash = lib.fakeHash', s, count=1)
assert n == 1, 'npmDepsHash not found'
open('nix/packages.nix', 'w').write(s)"
    local out rc
    set +e
    # `devenv build` realizes no attribute on the pinned CLI (returns {}); the
    # test task builds the real shell env, so the FOD mismatch surfaces here.
    out="$(devenv --profile factory test 2>&1)"
    rc=$?
    set -e
    # Prefer the mismatch on the npm-deps FOD itself; other fixed-output
    # failures (e.g. a re-tagged tarball) must not leak into npmDepsHash.
    # `|| true` inside $(): an empty grep is nonzero and pipefail+set -e
    # would abort before the second extraction or the rollback below.
    dephash="$(printf '%s\n' "$out" | grep -A2 'npm-deps\.drv' \
      | grep -oE 'got:[[:space:]]+sha256-[A-Za-z0-9+/=]+' | head -1 | sed 's/got:[[:space:]]*//' || true)"
    [ -n "$dephash" ] || dephash="$(printf '%s\n' "$out" \
      | grep -oE 'got:[[:space:]]+sha256-[A-Za-z0-9+/=]+' | head -1 | sed 's/got:[[:space:]]*//' || true)"
    if [ "$rc" = 0 ] || [ -z "$dephash" ]; then
      cp "$tmp/packages.nix.orig" nix/packages.nix
      cp "$tmp/pi-package-lock.json.orig" nix/pi-package-lock.json
      printf '%s\n' "$out" | tail -15 >&2
      fail 'fakeHash build produced no got-hash — packages.nix and lockfile restored'
    fi
  fi
  say "  npmDepsHash $dephash"

  INTEGRITY="$integrity" DEPHASH="$dephash" VER="$ver" python3 - <<'EOF'
import os, re
src = open('nix/packages.nix').read()
src, n = re.subn(r'pi = "[0-9.]+"', f'pi = "{os.environ["VER"]}"', src, count=1)
assert n == 1, 'versions.pi not found'
src, n = re.subn(r'(piTarball = pkgs\.fetchurl \{.*?hash = ")[^"]+',
                 rf'\g<1>{os.environ["INTEGRITY"]}', src, count=1, flags=re.S)
assert n == 1, 'piTarball hash not found'
src, n = re.subn(r'npmDepsHash = "[^"]+"|npmDepsHash = lib\.fakeHash',
                 f'npmDepsHash = "{os.environ["DEPHASH"]}"', src, count=1)
assert n == 1, 'npmDepsHash not found'
open('nix/packages.nix', 'w').write(src)
EOF
  python3 -c "
import re
s = open('bin/factory').read()
s, n = re.subn(r'PIN_PI=\"[0-9.]+\"', 'PIN_PI=\"$ver\"', s, count=1)
assert n == 1, 'PIN_PI not found'
open('bin/factory', 'w').write(s)"
  readme_sync
  say '  updated nix/packages.nix, nix/pi-package-lock.json, bin/factory PIN_PI, README'
}

for t in "${tools[@]}"; do
  name="${t%%=*}"; ver=""
  [ "$t" != "$name" ] && ver="${t#*=}"
  case "$name" in
    zeroshot) bump_zeroshot "$ver" ;;
    pi) bump_pi "$ver" ;;
  esac
done

if [ "$run_test" = 1 ]; then
  say '== devenv --profile factory test'
  devenv --profile factory test
fi
say '== done — review `git diff` before committing'
