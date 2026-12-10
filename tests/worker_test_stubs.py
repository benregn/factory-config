"""Shared worker executable fixtures, independent of coordinator imports."""

FAKE_ZEROSHOT = r"""#!/usr/bin/env bash
# Emulates the real dedup contract: `run --submission-key K` returns the
# ORIGINAL reply for a repeated key (stored under $ZS_DB), a fresh one else.
key=""
prev=""; for a in "$@"; do [ "$prev" = "--submission-key" ] && key="$a"; prev="$a"; done
case "$1" in
  connection) exit 0 ;;
  force-stop)
    # The request lands asynchronously: $ZS_DB/.stopped records which run
    # ids the controller now reports stopped. ZS_STOP_LANDS=0 models a stop
    # that was accepted but has not taken effect.
    [ "${ZS_STOP_LANDS:-1}" = "1" ] && echo "$2" >> "$ZS_DB/.stopped"
    echo '{"stopping":true}'; exit 0 ;;
  logs) echo "fake logs for $2"; exit 0 ;;
  status)
    # A landed force-stop wins over ZS_STATUS: the run is positively stopped.
    if [ -f "$ZS_DB/.stopped" ] && grep -qxF "$2" "$ZS_DB/.stopped"; then
      echo '{"status":{"phase":"finished","terminalResult":{"status":"stopped"}}}'
      exit 0
    fi
    # ZS_STATUS_FILE serves a raw status payload — the shared
    # tests/fixtures/status/*.json both sides consume.
    if [ -n "${ZS_STATUS_FILE:-}" ] && [ -f "$ZS_STATUS_FILE" ]; then
      cat "$ZS_STATUS_FILE"
      exit 0
    fi
    # Real RunStatusResult nesting: verdict under .status.*, lineage top-level.
    case "${ZS_STATUS:-live}" in
      terminal) echo '{"status":{"phase":"finished","terminalResult":{"status":"succeeded"}}}' ;;
      stopped)  echo '{"status":{"phase":"finished","terminalResult":{"status":"stopped"}}}' ;;
      failed)   echo '{"status":{"phase":"finished","terminalResult":{"status":"failed"}}}' ;;
      resumed)  echo '{"status":{"phase":"finished","terminalResult":{"status":"succeeded"}},"workspaceRecovery":{"resumedFrom":"orig-run-1"}}' ;;
      succeeded) echo '{"status":{"phase":"finished","terminalResult":{"status":"succeeded"}},"workspaceRecovery":{"successorRunId":"run-child-1"}}' ;;
      fail)     echo "status boom" >&2; exit 1 ;;
      *)        echo '{"status":{"phase":"running","activeExecutions":[]}}' ;;
    esac
    exit 0 ;;
  list)
    # ZS_LIST_FILE serves a raw `zeroshot list` payload ({"runs":[...]}) —
    # the run table `done`'s resume-lineage walk enumerates.
    if [ -n "${ZS_LIST_FILE:-}" ] && [ -f "$ZS_LIST_FILE" ]; then
      cat "$ZS_LIST_FILE"
      exit 0
    fi
    echo '{"runs":[]}'; exit 0 ;;
  --version) echo "zeroshot ${FAKE_ZS_VERSION:-11.1.0}"; exit 0 ;;
  run)
    case " $* " in
      *" --validate-only "*)
        # Dump the admission env: the authority contract is proven by what
        # the zeroshot process actually inherits.
        env | sort > "${ZS_ENV_LOG:-/dev/null}"
        if [ "${ZS_VALIDATE_FAIL:-0}" = 1 ]; then
          echo 'validation refused' >&2; exit 1
        fi
        exit 0 ;;
    esac
    # Real submit/replay path: dump the inherited env separately so tests
    # prove the replay's credential contract too.
    env | sort > "${ZS_RUN_ENV_LOG:-/dev/null}"
    mkdir -p "$ZS_DB"
    case "${ZS_RUN_MODE:-}" in
      conflict)
        # SubmissionConflict: the diagnostic QUOTES the conflicting run id —
        # extracting it would bind this receipt to someone else's run.
        echo 'submission key already identifies a different admitted run (11111111-2222-3333-4444-555555555555)' >&2
        exit 1 ;;
      failuuid)
        echo 'transport exploded mid-submit runId=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee' >&2
        exit 1 ;;
      plainrun)
        # A successful non-JSON initial submit reply. The executor did
        # admit the full id under the key; the key-scoped replay returns
        # the recoverable original binding.
        if [ -f "$ZS_DB/$key" ]; then
          cat "$ZS_DB/$key"
        else
          printf '{"runId":"run-foo-bar"}\n' > "$ZS_DB/$key"
          echo 'admitted as run-foo-bar'
        fi
        exit 0 ;;
    esac
    if [ -f "$ZS_DB/$key" ]; then cat "$ZS_DB/$key"
    else echo "{\"runId\":\"run-$key\"}" | tee "$ZS_DB/$key"; fi ;;
  *) echo "unhandled $*" >&2; exit 2 ;;
esac
"""


FAKE_GH_DONE = r"""#!/usr/bin/env bash
# gh for `factory done`: repo ping, issue's linked-PR list, PR state/head.
# Honors --jq like real gh so the wrapper's filters actually run.
jq_expr=""; prev=""; for a in "$@"; do [ "$prev" = "--jq" ] && jq_expr="$a"; prev="$a"; done
emit() { if [ -n "$jq_expr" ]; then printf '%s' "$1" | jq -r "$jq_expr"; else printf '%s\n' "$1"; fi; }
case "$1" in
  api) emit '{}' ;;
  issue) emit '{"closedByPullRequestsReferences":[{"number":42}]}' ;;
  pr) emit '{"number":42,"state":"'"${GH_PR_STATE:-OPEN}"'","headRefName":"'"${GH_PR_HEAD:-factory/issue-7-a5}"'","mergedAt":null,"closedAt":null,"url":"https://github.com/o/r/pull/42"}' ;;
  *) echo "fake-gh-done: unhandled $*" >&2; exit 1 ;;
esac
"""
