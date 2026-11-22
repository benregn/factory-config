#!/usr/bin/env bash
# Deploy factory-config to the control VM and refresh the worker's driver.
set -euo pipefail
unset CDPATH

CONTROL_HOST="${FACTORY_CONTROL_HOST:-}"
WORKER_HOST="${FACTORY_WORKER_HOST:-}"
CONTROL_REPO="${FACTORY_CONTROL_REPO:-~/factory-control/factory-config}"
WORKER_DRIVER="${FACTORY_WORKER_DRIVER:-~/factory-work/_driver}"
DEVENV_BIN="${FACTORY_DEVENV_BIN:-~/.nix-profile/bin/devenv}"
PUSH=0 BUMP_DIR="" REV="" DRY=0 SKIP_CONTROL=0 SKIP_WORKER=0

say() { printf '%s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
note() { printf '%s\n' "$*" >&2; }

usage() {
  printf '%s\n' 'Usage: update-vms.sh [options]
  --control HOST     Control SSH target (FACTORY_CONTROL_HOST)
  --worker HOST      Worker SSH target (FACTORY_WORKER_HOST)
  --control-dir DIR  Control checkout (FACTORY_CONTROL_REPO, default ~/factory-control/factory-config)
  --worker-dir DIR   Worker checkout (FACTORY_WORKER_DRIVER, default ~/factory-work/_driver)
  --skip-control     Do not update or restart control services
  --skip-worker      Do not update or evaluate the worker driver
  --rev REV          Deploy this control commit detached instead of origin/main
  --push             Publish local factory-config HEAD to origin/main if needed
  --bump DIR         Update software-factory in DIR and push its lockfile to the configured upstream
  --dry-run          Print the plan without contacting hosts or changing repositories
  -h, --help         Show this help

FACTORY_DEVENV_BIN sets the worker devenv path (default ~/.nix-profile/bin/devenv).
A leading ~/ in a remote path resolves against the remote account home.
A leading ~/ in --bump resolves against the local home; relative paths are
relative to the directory where you run this script.'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --control | --worker | --control-dir | --worker-dir | --rev | --bump)
      [ -n "${2:-}" ] && [[ "$2" != -* ]] || fail "$1 needs a value (try --help)"
      case "$1" in
        --control) CONTROL_HOST="$2" ;;
        --worker) WORKER_HOST="$2" ;;
        --control-dir) CONTROL_REPO="$2" ;;
        --worker-dir) WORKER_DRIVER="$2" ;;
        --rev) REV="$2" ;;
        --bump) BUMP_DIR="$2" ;;
      esac
      shift 2 ;;
    --push) PUSH=1; shift ;;
    --skip-control) SKIP_CONTROL=1; shift ;;
    --skip-worker) SKIP_WORKER=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h | --help) usage; exit 0 ;;
    *) fail "unknown arg $1 (try --help)" ;;
  esac
done

validate_host() {
  local pattern='^[][a-zA-Z0-9_.:@%+-]+$'
  [[ "$2" =~ $pattern && "$2" != -* ]] || fail "invalid or missing $1 host (pass --$1 HOST or see --help)"
}

# These functions also run under Bash on each VM. Keep their dependencies here
# so the hosts don't need to have the new script installed before deployment.
home_path() {
  # Match literal tilde; expand it against the home of the executing account.
  # shellcheck disable=SC2088
  case "$1" in
    '~') printf '%s' "$HOME" ;;
    '~/'*) printf '%s/%s' "$HOME" "${1:2}" ;;
    *) printf '%s' "$1" ;;
  esac
}

enter_repo() {
  cd -P -- "$1" || fail "cannot enter checkout: $1"
  local root
  root=$(git rev-parse --show-toplevel) || fail "not a Git checkout: $PWD"
  [ "$root" = "$PWD" ] || fail "not the root of a Git checkout: $PWD"
  git rev-parse --verify HEAD >/dev/null || fail "no commit checked out in $PWD"
  local state
  for state in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply sequencer; do
    [ ! -e "$(git rev-parse --git-path "$state")" ] || fail "finish the Git operation in $PWD ($state)"
  done
}

check_remote_tree() {
  local dirty
  dirty=$(git status --porcelain=v1 --untracked-files=all --ignore-submodules=none)
  case "$1:$dirty" in
    control: | worker:) ;;
    'worker: M devenv.lock' | 'worker:M  devenv.lock' | 'worker:MM devenv.lock') ;;
    *) fail "$1 checkout is dirty in $PWD; resolve these changes first:
$dirty" ;;
  esac
}

# Resolve the configured upstream, not push.default or a guessed branch.
upstream() {
  local branch
  branch=$(git symbolic-ref --quiet --short HEAD) || fail "a branch with a configured upstream is required in $PWD"
  upstream_remote=$(git config --get "branch.$branch.remote") || fail "no upstream remote for $branch in $PWD"
  upstream_ref=$(git config --get-all "branch.$branch.merge") || fail "no upstream branch for $branch in $PWD"
  if [[ -z "$upstream_remote" || "$upstream_remote" = . || "$upstream_remote" = -* || "$upstream_ref" != refs/heads/* ]] ||
    ! git check-ref-format "$upstream_ref"; then
    fail "invalid upstream for $branch in $PWD"
  fi
  git remote get-url "$upstream_remote" >/dev/null || fail "unknown upstream remote: $upstream_remote"
}

lock_rev() {
  python3 -c 'import json, sys
lock = json.load(sys.stdin)
nodes = lock["nodes"]

# A root input names a node, which may be suffixed or reached via follows.
def resolve(node, name, seen):
    key = (node, name)
    if key in seen:
        raise ValueError("cycle in lockfile inputs")
    ref = nodes[node]["inputs"][name]
    if isinstance(ref, str):
        return ref
    if not isinstance(ref, list) or not ref:
        raise ValueError("invalid lockfile input reference")
    node = lock["root"]
    for part in ref:
        node = resolve(node, part, seen | {key})
    return node

node = resolve(lock["root"], "software-factory", set())
rev = nodes[node]["locked"]["rev"]
if not isinstance(rev, str) or not rev.strip() or len(rev.splitlines()) != 1:
    raise ValueError("missing software-factory revision")
print(rev)'
}

fetch_tip() {
  git fetch --quiet --no-tags -- "$1" "$2" >&2 && git rev-parse --verify 'FETCH_HEAD^{commit}'
}

require_ff() {
  git merge-base --is-ancestor HEAD "$1" || fail "$PWD is ahead of or diverged from $2; refusing to update"
}

unit_uses_checkout() {
  local dir
  dir=$(systemctl --user show --property=WorkingDirectory --value "$1") || return 1
  [[ "$dir" = /* ]] || return 1
  dir=$(cd -P -- "$dir" && pwd -P) || return 1
  [ "$dir" = "$PWD" ]
}

check_coordinator() {
  local unit=factory-coordinator.service load_state
  load_state=$(systemctl --user show --property=LoadState --value "$unit") || fail 'cannot query the coordinator user unit'
  [ "$load_state" = loaded ] || fail "$unit is not loaded (LoadState: $load_state); check bootstrap-control.sh"
  unit_uses_checkout "$unit" || fail "$unit WorkingDirectory does not match $PWD; check bootstrap-control.sh"
}

restart_worker_ui() {
  local ui=zeroshot-ui.service proxy=zeroshot-ui-proxy.service load_state
  if ! load_state=$(systemctl --user show --property=LoadState --value "$ui"); then
    note 'WARN could not determine zeroshot-ui unit status'
    return 0
  fi
  if [ "$load_state" = not-found ]; then
    note 'note: zeroshot-ui.service not installed; re-run bootstrap-vm.sh to add it'
    return 0
  fi
  if ! unit_uses_checkout "$ui"; then
    note "WARN $ui WorkingDirectory does not match $PWD; not restarting it"
    return 0
  fi
  if ! systemctl --user restart "$ui" || ! sleep 2 || ! systemctl --user is-active --quiet "$ui"; then
    journalctl --user -u "$ui" -n 15 --no-pager >&2 || true
    note "WARN $ui did not restart; check the user journal on the worker"
    return 0
  fi
  say 'zeroshot-ui-active'
  load_state=$(systemctl --user show --property=LoadState --value "$proxy" 2>/dev/null) || load_state=error
  if [ "$load_state" = loaded ]; then
    if systemctl --user restart "$proxy" && sleep 1 && systemctl --user is-active --quiet "$proxy"; then
      say 'zeroshot-ui-proxy-active'
    else
      note 'WARN zeroshot-ui-proxy not active; see journalctl --user -u zeroshot-ui-proxy.service'
    fi
  fi
}

restart_services() {
  local coordinator=factory-coordinator.service dashboard=factory-dashboard.service load_state
  if ! systemctl --user restart "$coordinator" || ! sleep 2 || ! systemctl --user is-active --quiet "$coordinator"; then
    journalctl --user -u "$coordinator" -n 20 --no-pager >&2 || true
    fail "$coordinator did not start; check the user journal on the control VM"
  fi
  say 'coordinator-active'
  journalctl --user -u "$coordinator" -n 5 --no-pager || note 'WARN could not read coordinator journal'
  if ! load_state=$(systemctl --user show --property=LoadState --value "$dashboard"); then
    note 'WARN could not determine dashboard unit status'
  elif [ "$load_state" = not-found ]; then
    note 'note: factory-dashboard.service not installed; re-run bootstrap-control.sh to add it'
  elif ! unit_uses_checkout "$dashboard"; then
    note "WARN $dashboard WorkingDirectory does not match $PWD; not restarting it"
  elif systemctl --user restart "$dashboard" && sleep 2 && systemctl --user is-active --quiet "$dashboard"; then
    say 'dashboard-active'
  else
    note 'WARN dashboard not active; see journalctl --user -u factory-dashboard.service'
  fi
}

remote_main() {
  local role="$1" phase="$2" repo="$3" value="$4" required="$5" tip old new pin bin branch
  enter_repo "$(home_path "$repo")"
  check_remote_tree "$role"
  if [ "$role" = worker ]; then
    bin=$(home_path "$value")
    if [[ "$bin" != */* ]]; then bin=$(command -v -- "$bin") || fail "devenv not found on PATH: $value"; fi
    [ -x "$bin" ] && [ ! -d "$bin" ] || fail "devenv is not executable: $bin"
    upstream
    tip=$(fetch_tip "$upstream_remote" "$upstream_ref") || fail 'could not fetch worker upstream'
    require_ff "$tip" "$upstream_remote/$upstream_ref"
    pin=$(git show "$tip:devenv.lock" | lock_rev) || fail 'could not read the fetched worker pin'
    # Refetch at deploy time to include a bump published after preflight.
    [ "$phase" = deploy ] || return 0
    if [ -n "$required" ] && [ "$pin" != "$required" ]; then
      fail "worker upstream has pin $pin, expected $required; check that --bump targets the driver's upstream"
    fi
    old=$(lock_rev 2>/dev/null < devenv.lock) || old=''
    check_remote_tree worker
    local dirty
    dirty=$(git status --porcelain=v1 -- devenv.lock)
    if [ -n "$dirty" ]; then
      say 'Discarding the worker-local devenv.lock change; the upstream lock is authoritative'
      git restore --source=HEAD --staged --worktree -- devenv.lock
    fi
    git merge --ff-only --no-overwrite-ignore "$tip"
    [ "$(git rev-parse HEAD)" = "$tip" ] || fail 'worker HEAD changed during the update'
    git log -1 --oneline
    "$bin" --profile factory shell factory help >/dev/null || fail 'worker checkout updated, but profile evaluation failed; control was not restarted'
    [ "$(git rev-parse HEAD)" = "$tip" ] || fail 'worker HEAD changed during profile evaluation'
    new=$(lock_rev < devenv.lock) || fail 'could not verify worker pin after evaluation'
    [ "$new" = "$pin" ] || fail "worker lockfile after evaluation has pin $new, expected $pin"
    say 'profile-eval-ok'
    if [ "$old" != "$new" ]; then say "software-factory pin: ${old:-unknown} -> $new"; else say "software-factory pin: $new (unchanged)"; fi
    restart_worker_ui
    return 0
  fi

  if [ -z "$value" ]; then
    branch=$(git symbolic-ref --quiet HEAD) || branch=''
    [[ -z "$branch" || "$branch" = refs/heads/main ]] || fail "control checkout is on $branch, not main"
  fi
  case "$phase" in
    preflight) check_coordinator ;;
    publish-preflight)
      # Before publishing, the VM may not have the proposed commit yet. It
      # must be able to fast-forward to the existing tip or the proposed one.
      tip=$(fetch_tip origin refs/heads/main) || fail 'could not fetch control origin/main'
      if ! git merge-base --is-ancestor HEAD "$required" 2>/dev/null; then
        require_ff "$tip" origin/main
      fi ;;
    plan)
      if [ -n "$value" ]; then
        git fetch --quiet --tags origin >&2
        git rev-parse --verify --end-of-options "$value^{commit}" || fail "cannot resolve control revision: $value"
      else
        tip=$(fetch_tip origin refs/heads/main) || fail 'could not fetch control origin/main'
        require_ff "$tip" origin/main
        git merge-base --is-ancestor "$required" "$tip" || fail 'control origin/main does not contain the requested local factory-config commit'
        say "$tip"
      fi ;;
    deploy)
      check_coordinator
      if [ -n "$value" ]; then
        git checkout --detach --no-overwrite-ignore "$required"
      else
        require_ff "$required" 'the planned control commit'
        git merge --ff-only --no-overwrite-ignore "$required"
      fi
      [ "$(git rev-parse HEAD)" = "$required" ] || fail 'control HEAD changed during the update'
      git log -1 --oneline
      restart_services ;;
  esac
}

# SSH passes one command string through the login shell. Encode each argument
# as a POSIX shell word; the program itself is sent separately on stdin.
ssh_vm() {
  local host="$1" arg cmd='bash -s --'
  shift
  for arg; do cmd+=" '${arg//\'/\'\\\'\'}'"; done
  {
    printf '%s\n' 'set -euo pipefail' 'unset CDPATH' 'export GIT_TERMINAL_PROMPT=0'
    declare -f say fail note home_path enter_repo check_remote_tree upstream lock_rev fetch_tip require_ff unit_uses_checkout check_coordinator restart_services restart_worker_ui remote_main
    printf '%s\n' 'remote_main "$@" </dev/null'
  } | ssh -T -o BatchMode=yes -o ConnectTimeout=15 -- "$host" "$cmd" || fail "$1 $2 failed on $host"
}

bump_preflight() (
  enter_repo "$BUMP_DIR"
  command -v devenv >/dev/null || fail '--bump needs devenv on the local PATH'
  command -v python3 >/dev/null || fail '--bump needs python3 on the local PATH'
  git ls-files --error-unmatch -- devenv.lock >/dev/null || fail '--bump requires a tracked devenv.lock'
  [ -f devenv.lock ] && [ ! -L devenv.lock ] || fail '--bump requires a regular devenv.lock file'
  dirty=$(git status --porcelain=v1 --untracked-files=no)
  [ -z "$dirty" ] || fail '--bump needs a clean tracked checkout'
  upstream
  upstream_tip=$(fetch_tip "$upstream_remote" "$upstream_ref") || fail 'could not fetch bump upstream'
  [ "$(git rev-parse HEAD)" = "$upstream_tip" ] || fail '--bump checkout is not at its upstream tip; sync it before bumping (or publish a previous bump)'
)

bump_pin() (
  # Bash normally clears errexit in the enclosing command substitution.
  set -e
  enter_repo "$BUMP_DIR"
  upstream
  local_tip=$(git rev-parse HEAD)
  upstream_tip=$(fetch_tip "$upstream_remote" "$upstream_ref") || fail 'could not fetch bump upstream'
  [ "$local_tip" = "$upstream_tip" ] || fail '--bump checkout is not at its upstream tip; sync it before bumping (or publish a previous bump)'
  devenv update software-factory >&2 || fail 'devenv update failed; inspect the target checkout before retrying'
  new=$(lock_rev < devenv.lock) || fail '--bump produced an unreadable software-factory pin'
  if git diff --quiet HEAD -- devenv.lock; then
    note "Pin already current: $new"
  else
    git commit -m "Bump software-factory input to ${new:0:7}" -- devenv.lock >&2
    commit=$(git rev-parse --verify HEAD)
    [ "$(git rev-list --parents -n 1 "$commit")" = "$commit $local_tip" ] &&
      [ "$(git diff-tree --no-commit-id --name-only -r "$local_tip" "$commit")" = devenv.lock ] ||
      fail '--bump did not create exactly one lockfile-only commit; inspect it before pushing'
    committed_pin=$(git show "$commit:devenv.lock" | lock_rev) || fail 'could not read the committed bump pin'
    [ "$committed_pin" = "$new" ] || fail '--bump commit changed the expected pin; inspect it before pushing'
    git push --no-follow-tags --recurse-submodules=no -- "$upstream_remote" "$commit:$upstream_ref" >&2
    note "Published software-factory pin $new"
  fi
  say "$new"
)

# Validate intent and both checkout locations before pushing or updating either VM.
[ "$SKIP_CONTROL" = 0 ] || [ -z "$REV" ] || fail '--rev requires a control deployment'
if [ "$SKIP_CONTROL" = 0 ]; then validate_host control "$CONTROL_HOST"; fi
if [ "$SKIP_WORKER" = 0 ]; then validate_host worker "$WORKER_HOST"; fi
if [ "$SKIP_CONTROL$SKIP_WORKER$PUSH" = 110 ] && [ -z "$BUMP_DIR" ]; then fail 'nothing to do: both VMs skipped'; fi
BUMP_DIR=$(home_path "$BUMP_DIR")

if [ "$DRY" = 1 ]; then
  say '== dry run (no network or changes; remote state not checked)'
  if [ "$PUSH" = 1 ]; then say '  publish factory-config HEAD to origin/main if needed'; fi
  if [ -n "$BUMP_DIR" ]; then printf '  bump software-factory in %q and push the lockfile to its upstream\n' "$BUMP_DIR"; fi
  if [ "$SKIP_WORKER" = 0 ]; then printf '  worker %q: update %q from its upstream and evaluate the factory profile with %q\n' "$WORKER_HOST" "$WORKER_DRIVER" "$DEVENV_BIN"; fi
  if [ "$SKIP_CONTROL" = 0 ]; then printf '  control %q: deploy %q in %q and restart the control services\n' "$CONTROL_HOST" "${REV:-origin/main}" "$CONTROL_REPO"; fi
  exit 0
fi

export GIT_TERMINAL_PROMPT=0
if [ -n "$BUMP_DIR" ]; then bump_preflight; fi
if [ "$SKIP_CONTROL" = 0 ]; then ssh_vm "$CONTROL_HOST" control preflight "$CONTROL_REPO" "$REV" ''; fi
if [ "$SKIP_WORKER" = 0 ]; then ssh_vm "$WORKER_HOST" worker preflight "$WORKER_DRIVER" "$DEVENV_BIN" ''; fi

LOCAL_HEAD=''
if [ "$PUSH" = 1 ] || { [ "$SKIP_CONTROL" = 0 ] && [ -z "$REV" ]; }; then
  HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
  LOCAL_HEAD=$(git -C "$HERE" rev-parse --verify HEAD)
  ORIGIN_HEAD=$(cd -- "$HERE" && fetch_tip origin refs/heads/main) || fail 'could not fetch factory-config origin/main'
  if ! git -C "$HERE" merge-base --is-ancestor "$LOCAL_HEAD" "$ORIGIN_HEAD"; then
    [ "$PUSH" = 1 ] || fail 'factory-config HEAD is not published on origin/main; sync your branch or use --push'
    git -C "$HERE" merge-base --is-ancestor "$ORIGIN_HEAD" "$LOCAL_HEAD" || fail 'factory-config HEAD has diverged from origin/main; reconcile before pushing'
    if [ "$SKIP_CONTROL" = 0 ] && [ -z "$REV" ]; then
      ssh_vm "$CONTROL_HOST" control publish-preflight "$CONTROL_REPO" '' "$LOCAL_HEAD"
    fi
    say '== push: factory-config HEAD -> origin/main'
    git -C "$HERE" push --no-follow-tags --recurse-submodules=no origin "$LOCAL_HEAD:refs/heads/main"
  fi
  LOCAL_DIRTY=$(git -C "$HERE" status --porcelain)
  if [ -n "$LOCAL_DIRTY" ]; then note 'WARN uncommitted factory-config changes will not be deployed'; fi
fi

CONTROL_COMMIT=''
if [ "$SKIP_CONTROL" = 0 ]; then
  CONTROL_COMMIT=$(ssh_vm "$CONTROL_HOST" control plan "$CONTROL_REPO" "$REV" "$LOCAL_HEAD")
  [[ "$CONTROL_COMMIT" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]] || fail 'control plan did not return a single commit ID'
fi

BUMP_REV=''
if [ -n "$BUMP_DIR" ]; then
  say "== bump: software-factory in $BUMP_DIR"
  BUMP_REV=$(bump_pin)
fi

# Update and evaluate the worker before restarting the coordinator, which
# may require new worker verbs. A failed profile evaluation stops deployment.
if [ "$SKIP_WORKER" = 0 ]; then
  say "== worker: $WORKER_HOST ($WORKER_DRIVER)"
  ssh_vm "$WORKER_HOST" worker deploy "$WORKER_DRIVER" "$DEVENV_BIN" "$BUMP_REV"
fi
if [ "$SKIP_CONTROL" = 0 ]; then
  say "== control: $CONTROL_HOST ($CONTROL_REPO)"
  ssh_vm "$CONTROL_HOST" control deploy "$CONTROL_REPO" "$REV" "$CONTROL_COMMIT"
fi

say '== done'
if [ "$SKIP_WORKER" = 0 ] && [ -z "$BUMP_DIR" ]; then
  note 'note: the worker only picks up new factory code when its upstream software-factory pin changes'
fi
