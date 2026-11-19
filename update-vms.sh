#!/usr/bin/env bash
# update-vms.sh — deploy factory-config to the control and worker VMs.
#
# What "update" means on each side:
#   control: git pull the coordinator clone + restart the systemd units
#            (coordinator and, when installed, the dashboard).
#   worker:  git pull the driver checkout — the worker's `factory` binary is
#            the `software-factory` input pinned in the driver's devenv.lock,
#            so this only picks up new factory code after the target repo's
#            pin was bumped (--bump does that for you).
#
# Hosts come from env or flags (flags win):
#   FACTORY_CONTROL_HOST   control VM ssh target      --control HOST
#   FACTORY_WORKER_HOST    worker VM ssh target       --worker HOST
#   FACTORY_CONTROL_REPO   remote control checkout    (default ~/factory-control/factory-config)
#   FACTORY_WORKER_DRIVER  remote driver checkout     (default ~/factory-work/_driver)
#   FACTORY_DEVENV_BIN     remote devenv binary       (default ~/.nix-profile/bin/devenv)
#
# Examples:
#   FACTORY_CONTROL_HOST=factory-operator.exe.xyz \
#   FACTORY_WORKER_HOST=factory-runner.exe.xyz ./update-vms.sh
#
#   ./update-vms.sh --control factory-operator.exe.xyz \
#                   --worker factory-runner.exe.xyz \
#                   --push --bump ~/projects/sound-shelf
#
#   ./update-vms.sh --skip-control --worker factory-runner.exe.xyz --dry-run
#
#   --rev REV       pin the control checkout to a revision (fetch + detached
#                   checkout) instead of pull --ff-only
#   --push          git push factory-config main first (required before the
#                   remotes can pull a local-only commit)
#   --bump DIR      run `devenv update software-factory` in the target-repo
#                   checkout, commit + push the devenv.lock bump
#   --dry-run       print the remote commands without executing anything
set -euo pipefail

CONTROL_HOST="${FACTORY_CONTROL_HOST:-}"
WORKER_HOST="${FACTORY_WORKER_HOST:-}"
CONTROL_REPO="${FACTORY_CONTROL_REPO:-~/factory-control/factory-config}"
WORKER_DRIVER="${FACTORY_WORKER_DRIVER:-~/factory-work/_driver}"
DEVENV_BIN="${FACTORY_DEVENV_BIN:-~/.nix-profile/bin/devenv}"

PUSH=0 BUMP_DIR="" REV="" DRY=0 SKIP_CONTROL=0 SKIP_WORKER=0

say() { printf '%s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }
note() { printf '  %s\n' "$*" >&2; }

usage() {
  sed -n '2,34p' "$0"
  exit "${1:-1}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --control) CONTROL_HOST="${2:?--control needs a host}"; shift 2 ;;
    --worker) WORKER_HOST="${2:?--worker needs a host}"; shift 2 ;;
    --control-dir) CONTROL_REPO="${2:?--control-dir needs a path}"; shift 2 ;;
    --worker-dir) WORKER_DRIVER="${2:?--worker-dir needs a path}"; shift 2 ;;
    --rev) REV="${2:?--rev needs a revision}"; shift 2 ;;
    --bump) BUMP_DIR="${2:?--bump needs the target checkout}"; shift 2 ;;
    --push) PUSH=1; shift ;;
    --skip-control) SKIP_CONTROL=1; shift ;;
    --skip-worker) SKIP_WORKER=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h | --help) usage 0 ;;
    *) fail "unknown arg $1 (try --help)" ;;
  esac
done

run() {
  if [ "$DRY" = 1 ]; then note "+ $*"; else "$@"; fi
}
ssh_do() {
  local host="$1" remote="$2"
  if [ "$DRY" = 1 ]; then
    note "+ ssh $host '$remote'"
  else
    ssh -o BatchMode=yes -o ConnectTimeout=15 "$host" "$remote"
  fi
}
ssh_out() { # like ssh_do but returns the remote stdout
  if [ "$DRY" = 1 ]; then
    note "+ ssh $1 '$2'"
    return 0
  fi
  ssh -o BatchMode=yes -o ConnectTimeout=15 "$1" "$2"
}
remote_rev() { # prints `rev` inside a remote checkout's devenv.lock; best-effort
  [ "$DRY" = 1 ] && return 0
  ssh -o BatchMode=yes -o ConnectTimeout=15 "$1" \
    "python3 -c 'import json;print(json.load(open(\"$2/devenv.lock\"))[\"nodes\"][\"software-factory\"][\"locked\"][\"rev\"])' 2>/dev/null" \
    || true
}
remote_dirty() { # tracked paths differing from HEAD in the remote checkout
  ssh_out "$1" "cd $2 && git diff --name-only HEAD"
}

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --- 0. This repo must be pushed for the remotes to see it --------------------
cd "$HERE"
LOCAL_HEAD="$(git rev-parse HEAD)"
ORIGIN_HEAD="$(git rev-parse origin/main 2>/dev/null || true)"
if [ -n "$ORIGIN_HEAD" ]; then
  if ! git merge-base --is-ancestor "$LOCAL_HEAD" "$ORIGIN_HEAD"; then
    # HEAD has commits origin lacks — remotes would ship the old rev.
    if [ "$PUSH" = 1 ]; then
      say "== push: factory-config HEAD -> origin/main"
      run git push origin HEAD:main
    else
      say "WARN local HEAD $LOCAL_HEAD is not pushed (origin/main is $ORIGIN_HEAD)."
      say "     Remotes pull origin, so this deploy would ship the OLD rev."
      say "     Re-run with --push, or push yourself first."
      [ "$DRY" = 1 ] || fail "unpushed changes"
    fi
  elif ! git merge-base --is-ancestor "$ORIGIN_HEAD" "$LOCAL_HEAD"; then
    say "note: local checkout is behind origin/main — remotes will deploy"
    say "      NEWER code than this working tree. Pull locally to reconcile."
  fi
fi
if [ -n "$(git status --porcelain)" ]; then
  say "WARN working tree is dirty — remotes never see uncommitted work."
fi

# --- 1. Pin bump in the target repo (what the worker actually pulls) ----------
if [ -n "$BUMP_DIR" ]; then
  say "== bump: software-factory pin in $BUMP_DIR"
  [ -f "$BUMP_DIR/devenv.lock" ] || fail "--bump: $BUMP_DIR has no devenv.lock"
  if ! git -C "$BUMP_DIR" diff --quiet HEAD -- devenv.lock 2>/dev/null; then
    fail "--bump: $BUMP_DIR devenv.lock already modified; commit or revert it first"
  fi
  # The bump commit must carry the lockfile alone: a staged anything-else
  # would otherwise ride along into the pushed commit.
  staged="$(git -C "$BUMP_DIR" diff --cached --name-only)"
  [ -z "$staged" ] || fail "--bump: $BUMP_DIR has unrelated staged changes — commit or unstage them first"
  run bash -c "cd \"\$1\" && devenv update software-factory" _ "$BUMP_DIR"
  if git -C "$BUMP_DIR" diff --quiet -- devenv.lock; then
    say "    pin already current — nothing to commit"
  else
    NEW_REV="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["nodes"]["software-factory"]["locked"]["rev"])' "$BUMP_DIR/devenv.lock")"
    # Scoped pathspec: only the lockfile lands, whatever the index holds.
    run git -C "$BUMP_DIR" commit -m "Bump software-factory input to ${NEW_REV:0:7}" -- devenv.lock
    run git -C "$BUMP_DIR" push
    say "    bumped to $NEW_REV and pushed"
  fi
fi

# --- 2. Worker: pull the driver checkout, realise the new pin -----------------
# Order matters: new worker verbs are backward-compatible for an old
# coordinator, but a new coordinator against an old worker defers every call.
if [ "$SKIP_WORKER" = 0 ]; then
  [ -n "$WORKER_HOST" ] || fail "worker host unset — pass --worker HOST or export FACTORY_WORKER_HOST"
  say "== worker: $WORKER_HOST ($WORKER_DRIVER)"
  DIRTY="$(remote_dirty "$WORKER_HOST" "$WORKER_DRIVER")"
  if [ -n "$DIRTY" ]; then
    if [ "$DIRTY" = "devenv.lock" ]; then
      # The mechanically-generated lock is the one file whose local mod is
      # always superseded by design: _driver tracks the pushed repo, and pin
      # bumps belong in the target repo (--bump), never on the worker.
      say "    _driver has a local devenv.lock change — discarding it"
      say "    (the pushed lock is authoritative; bump pins via --bump, not on the worker)"
      ssh_do "$WORKER_HOST" "cd $WORKER_DRIVER && git diff -- devenv.lock | grep -E 'rev|narHash' || true; git checkout HEAD -- devenv.lock"
    else
      say "FAIL _driver is dirty beyond devenv.lock — resolve on the worker first:"
      printf '%s\n' "$DIRTY" >&2
      exit 1
    fi
  fi
  OLD="$(remote_rev "$WORKER_HOST" "$WORKER_DRIVER")"
  ssh_do "$WORKER_HOST" "cd $WORKER_DRIVER && git pull --ff-only && git log -1 --oneline"
  # Force profile evaluation so the fetch/realise of the new pin happens now,
  # under watch, not inside the coordinator's next ssh call.
  ssh_do "$WORKER_HOST" "cd $WORKER_DRIVER && $DEVENV_BIN --profile factory shell factory help >/dev/null && echo profile-eval-ok"
  NEW="$(remote_rev "$WORKER_HOST" "$WORKER_DRIVER")"
  if [ -n "$OLD" ] && [ -n "$NEW" ] && [ "$OLD" != "$NEW" ]; then
    say "    software-factory pin: ${OLD:0:8} -> ${NEW:0:8}"
  elif [ -n "$NEW" ]; then
    say "    software-factory pin: ${NEW:0:8} (unchanged)"
  fi
else
  say "== worker: skipped"
fi

# --- 3. Control: pull the clone, restart the units, verify --------------------
if [ "$SKIP_CONTROL" = 0 ]; then
  [ -n "$CONTROL_HOST" ] || fail "control host unset — pass --control HOST or export FACTORY_CONTROL_HOST"
  say "== control: $CONTROL_HOST ($CONTROL_REPO)"
  DIRTY="$(remote_dirty "$CONTROL_HOST" "$CONTROL_REPO")"
  if [ -n "$DIRTY" ]; then
    say "FAIL control checkout is dirty — resolve on the control VM first:"
    printf '%s\n' "$DIRTY" >&2
    exit 1
  fi
  if [ -n "$REV" ]; then
    ssh_do "$CONTROL_HOST" "cd $CONTROL_REPO && git fetch --quiet origin && git checkout --detach $REV && git log -1 --oneline"
  else
    # fetch+merge (not pull --ff-only): works on a branch and on a detached
    # --rev pin alike — ff is refused either way when the pin diverges.
    ssh_do "$CONTROL_HOST" "cd $CONTROL_REPO && git fetch --quiet origin && git merge --ff-only origin/main && git log -1 --oneline"
  fi
  ssh_do "$CONTROL_HOST" "systemctl --user restart factory-coordinator.service"
  ssh_do "$CONTROL_HOST" "sleep 2 && systemctl --user is-active --quiet factory-coordinator.service && echo service-active"
  ssh_do "$CONTROL_HOST" "journalctl --user -u factory-coordinator.service -n 5 --no-pager"
  # The dashboard is ancillary and newer than the coordinator: a control VM
  # bootstrapped before it existed has no unit yet, so absence and restart
  # trouble warn rather than fail the deploy.
  ssh_do "$CONTROL_HOST" "if systemctl --user cat factory-dashboard.service >/dev/null 2>&1; then
      if systemctl --user restart factory-dashboard.service && sleep 2 \
         && systemctl --user is-active --quiet factory-dashboard.service; then
        echo dashboard-active
      else
        echo 'WARN dashboard not active — see journalctl --user -u factory-dashboard.service'
      fi
    else
      echo 'note: factory-dashboard.service not installed — re-run bootstrap-control.sh to add it'
    fi"
else
  say "== control: skipped"
fi

say "== done"
if [ "$SKIP_WORKER" = 0 ] && [ -z "$BUMP_DIR" ]; then
  note "note: the worker pull only carries new factory code if the target repo's"
  note "software-factory pin was bumped — re-run with --bump <target-checkout>"
  note "if _driver's devenv.lock is still on the old rev."
fi
