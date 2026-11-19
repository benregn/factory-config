#!/usr/bin/env python3
"""Stub-worker tests for coordinator.py — no real ssh/gh/GitHub/model calls.

The stubs emulate the worker contract: a fake remote FS under $REMOTE_ROOT/home,
receipt/meta files at the same paths bin/factory uses, and `factory` verbs that
write the same receipt states. $STUB_FAIL injects failures; $SSH_LOG/$GH_LOG
record every invocation argv for assertions.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from coordinator import (Config, Coordinator, State, iso, utcnow,  # noqa: E402
                         delivery_head_branch, parse_iso)

# The fake worker always admits run id "run-42"; its delivery head is the
# pinned native-v2 contract `zeroshot/v2-<sha256(run_id)[:20]>`.
HEAD_42 = delivery_head_branch("run-42")
HEAD_41 = delivery_head_branch("run-41")  # a previous attempt's run

FAKE_SSH = r"""#!/usr/bin/env bash
set -uo pipefail
remote="${!#}"
echo "SSH: $remote" >> "$SSH_LOG"
R="$REMOTE_ROOT"

rmap() {  # translate '"$HOME"/x', "'~'/x" or '~/x' -> $R/home/x, '/x' -> $R/abs/x
  local p="${1//[\'\"]/}"
  case "$p" in
    \$HOME/*|'~'/*) printf '%s\n' "$R/home/${p#*/}" ;;
    \$HOME|'~')     printf '%s\n' "$R/home" ;;
    /*)           printf '%s\n' "$R/abs$p" ;;
    *)            printf '%s\n' "$R/rel/$p" ;;
  esac
}
jobname() {  # owner-repo-issue-N-aM from the remote's URL + --attempt
  local url att
  url="$(printf '%s' "$remote" | grep -oE 'https://github\.com/[^ ]+/issues/[0-9]+' | tr -d "\"'")"
  att="$(printf '%s' "$remote" | grep -oE -- '--attempt [0-9]+' | awk '{print $2}')"
  local o r n; o="$(printf '%s' "$url" | cut -d/ -f4)"; r="$(printf '%s' "$url" | cut -d/ -f5)"; n="${url##*/}"
  printf '%s-%s-issue-%s-a%s\n' "$o" "$r" "$n" "$att"
}
jobdir() { printf '%s\n' "$R/home/.local/state/factory/jobs/$(jobname)"; }

case " ${STUB_FAIL:-} " in
  *" ssh-drop "*) echo "dropped" >&2; exit 255 ;;
esac

case "$remote" in
  *mktemp\ *github-token*)
    target="$(rmap "${remote##* }")"
    mkdir -p "$(dirname "$target")"; cat > "$target" ;;

  test\ -f\ *)
    [ -f "$(rmap "${remote#test -f }")" ] ;;

  cat\ *)
    rc=0
    for t in ${remote#cat }; do
      p="$(rmap "$t")"
      if [ -f "$p" ]; then cat "$p"; else echo "cat: $t: no such file" >&2; rc=1; fi
    done
    exit $rc ;;

  *factory\ stage*)
    case " ${STUB_FAIL:-} " in *" stage "*) echo "stage boom" >&2; exit 1 ;; esac
    jn="$(jobname)"; num="$(printf '%s' "$jn" | grep -oE 'issue-[0-9]+' | cut -d- -f2)"
    att="$(printf '%s' "$jn" | grep -oE 'a[0-9]+$' | tr -d a)"
    mkdir -p "$R/home/factory-work/$(printf '%s' "$jn" | cut -d- -f2- | sed "s/-issue-$num-a$att//")-issue-$num-a$att"
    cat <<EOF
PASS staged
  issue:    $(printf '%s' "$remote" | grep -oE 'https://github\.com/[^ ]+/issues/[0-9]+' | tr -d "\"'")
  checkout: ~/factory-work/x
EOF
    ;;

  *factory\ run*)
    j="$(jobdir)"; jn="$(jobname)"
    case " ${STUB_FAIL:-} " in
      *" run "*) echo "run boom" >&2; exit 1 ;;
    esac
    mkdir -p "$j" "$R/zsdb"
    printf '{"state":"active","runId":"run-42","submissionKey":"%s"}\n' "$jn" > "$j/receipt.json"
    printf 'run\0--submission-key\0%s\0' "$jn" > "$j/zeroshot.argv0"
    # The executor's key-dedup ledger: a replayed submission under this key
    # returns the ORIGINAL run id.
    echo '{"runId":"run-42"}' > "$R/zsdb/$jn"
    fb="factory/$(printf '%s' "$jn" | sed 's/^[^-]*-[^-]*-//')"
    # Freeze the control-injected deadline (K=V prefix on `exec`), falling
    # back to the worker default when none was passed.
    dl="$(printf '%s' "$remote" | grep -oE 'FACTORY_DEADLINE_MINUTES=[0-9]+' | cut -d= -f2)"
    # bin/factory records meta.deliveryHead per executor contract: >=16
    # freezes the checked-out branch; <=15 freezes the managed v2 head.
    dh=""
    if [ "${STUB_ZS_MAJOR:-11}" -ge 16 ] 2>/dev/null; then dh=',"deliveryHead":"'"$fb"'"'; fi
    printf '{"repository":"o/r","workspace":"~/factory-work/r-x","featureBranch":"%s"%s,"baseSha":"deadbeef","createdAt":"%s","stopDeadlineMinutesFromSubmit":%s}\n' \
      "$fb" "$dh" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${dl:-45}" > "$j/meta.json"
    case " ${STUB_FAIL:-} " in
      *" run-silent "*) echo "reply lost" >&2; exit 1 ;;
    esac
    printf 'PASS submitted\n  job:            %s\n  run id:         run-42\n' "$j" ;;

  *factory\ rework*)
    # Emulates the real verb: guard against a live receipt, then append the
    # superseded record to runs.jsonl, re-key the receipt <key>-rN, and bind
    # a fresh run id (run-43 for round 1, run-44 for round 2, ...).
    case " ${STUB_FAIL:-} " in
      *" rework "*) echo "rework: guard refusal" >&2; exit 1 ;;
    esac
    j="$(rmap "${remote##* }")"
    st="$(grep -o '"state": *"[^"]*"' "$j/receipt.json" 2>/dev/null | cut -d'"' -f4)"
    case "$st" in
      active | submitting | validated | prepared)
        echo "rework: run still live ($st)" >&2; exit 1 ;;
    esac
    key="$(grep -o '"submissionKey": *"[^"]*"' "$j/receipt.json" 2>/dev/null | cut -d'"' -f4)"
    n="$(wc -l < "$j/runs.jsonl" 2>/dev/null | tr -d ' ')"; n="$((n + 1))"
    rid="run-4$((2 + n))"
    printf '{"supersededAt":"t","receipt":%s,"meta":%s}\n' \
      "$(cat "$j/receipt.json")" "$(cat "$j/meta.json")" >> "$j/runs.jsonl"
    printf '{"state":"active","runId":"%s","submissionKey":"%s-r%s"}\n' \
      "$rid" "$key" "$n" > "$j/receipt.json"
    mkdir -p "$R/zsdb"; echo "{\"runId\":\"$rid\"}" > "$R/zsdb/$key-r$n"
    case " ${STUB_FAIL:-} " in
      *" rework-live "*) echo "rework: raced refusal" >&2; exit 1 ;;
    esac
    printf 'PASS rework submitted\n  run id:         %s\n' "$rid" ;;

  *factory\ status*|*factory\ observe*|*factory\ stop*|*factory\ done*)
    # The job-record verbs run the REAL implementation module against the
    # fake remote FS — the same file bin/factory delegates to — with the
    # stub zeroshot/gh from $STUB_BIN on PATH.
    verb="$(printf '%s' "$remote" \
      | grep -oE 'factory (status|observe|stop|done)' | awk '{print $2}')"
    j="$(rmap "${remote##* }")"
    # `.terminal` is the tests' sentinel for the run's verdict; it maps onto
    # the executor's terminalResult.status via ZS_STATUS. `.status` instead
    # carries a raw status payload (a shared fixture file).
    zs_st="${ZS_STATUS:-live}"; zs_file="${ZS_STATUS_FILE:-}"
    [ -f "$j/.terminal" ] && zs_st="$(cat "$j/.terminal")"
    [ "$zs_st" = "finished" ] && zs_st="terminal"
    [ -f "$j/.status" ] && zs_file="$j/.status"
    zv="11.1.0"; [ "${STUB_ZS_MAJOR:-11}" -ge 16 ] 2>/dev/null && zv="16.0.0"
    # The delivered PR `done` must verify: the fake gh answers from
    # GH_PR_STATE/GH_PR_HEAD, defaulting to this job's own delivery head.
    rid="$(grep -o '"runId": *"[^"]*"' "$j/receipt.json" 2>/dev/null | cut -d'"' -f4)"
    dh="$(grep -o '"deliveryHead": *"[^"]*"' "$j/meta.json" 2>/dev/null | cut -d'"' -f4)"
    if [ -z "$dh" ] && [ -n "$rid" ]; then
      dh="$(python3 "@FACTORY_JOB@" delivery-head "$rid")"
    fi
    mkdir -p "$R/zsdb"
    env -i PATH="@STUB_BIN@:$PATH" \
      FACTORY_STATE_DIR="$R/home/.local/state/factory" \
      FACTORY_WORK_ROOT="$R/home/factory-work" \
      FACTORY_STOP_POLL_TRIES=3 FACTORY_STOP_POLL_SECONDS=0.05 \
      ZS_DB="$R/zsdb" ZS_STATUS="$zs_st" ZS_STATUS_FILE="$zs_file" \
      FAKE_ZS_VERSION="$zv" \
      ZS_STOP_LANDS="${ZS_STOP_LANDS:-1}" \
      GH_PR_STATE="${GH_PR_STATE:-MERGED}" GH_PR_HEAD="${GH_PR_HEAD:-$dh}" \
      GH_TOKEN="fake-token" \
      python3 "@FACTORY_JOB@" "$verb" "$j" ;;

  *) echo "fake-ssh: unhandled remote: $remote" >&2; exit 2 ;;
esac
"""

FAKE_GH = r"""#!/usr/bin/env bash
set -uo pipefail
echo "GH: $*" >> "$GH_LOG"
case " ${STUB_FAIL:-} " in
  *" issue-list "*) echo "list boom" >&2; exit 1 ;;
esac
case "$1" in
  issue)
    case "$2" in
      list) cat "$GH_FIXTURES/issue_list.json" ;;
      *)    cat "$GH_FIXTURES/issue.json" ;;
    esac ;;
  pr)
    # `pr view N` prefers a per-number fixture (overlap tests give each PR
    # its own file list); everything else falls back to pr.json.
    num="$(printf '%s' "$*" | grep -oE 'view [0-9]+' | awk '{print $2}')"
    f="$GH_FIXTURES/pr-$num.json"
    { [ -n "$num" ] && [ -f "$f" ]; } || f="$GH_FIXTURES/pr.json"
    cat "$f" ;;
  api)
    # Resolve the effective method like real gh: --method/-X wins; absent
    # that, any -f/-F field flips the default to POST. The read endpoints
    # below match GET only — a fielded call without --method POSTs here and
    # fails loudly, exactly what the coordinator must never do on a fetch.
    method="" fields=0 prev=""
    for a in "$@"; do
      case "$prev" in -X | --method) method="$a" ;; esac
      case "$a" in -f | -F | --field | --raw-field) fields=1 ;; esac
      prev="$a"
    done
    if [ -z "$method" ]; then
      [ "$fields" = 1 ] && method=POST || method=GET
    fi
    case "$method $*" in
      *graphql*)                  cat "$GH_FIXTURES/graphql.json" ;;
      "PATCH "*)                  echo '{}' ;;
      "POST "*issues/*/comments*) echo '{"id":555}' ;;
      "GET "*pulls/*/reviews*)    cat "$GH_FIXTURES/reviews.json" ;;
      "GET "*pulls/*/comments*)   cat "$GH_FIXTURES/pull_comments.json" ;;
      "GET "*issues/*/comments*)  cat "$GH_FIXTURES/issue_comments.json" ;;
      *) echo "fake-gh: unhandled $method api $*" >&2; exit 1 ;;
    esac ;;
  *) echo "fake-gh: unhandled $*" >&2; exit 1 ;;
esac
"""

FAKE_MINT = r"""#!/usr/bin/env bash
echo "MINT: $*" >> "$MINT_LOG"
echo "fake-install-token"
"""

ISSUE_URL = "https://github.com/o/r/issues/5"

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
    esac
    if [ -f "$ZS_DB/$key" ]; then cat "$ZS_DB/$key"
    else echo "{\"runId\":\"run-$key\"}" | tee "$ZS_DB/$key"; fi ;;
  *) echo "unhandled $*" >&2; exit 2 ;;
esac
"""


FAKE_GH_RUN = r"""#!/usr/bin/env bash
# Minimal gh for `factory run`/`rework`: repo API ping, issue fetch, the
# open-PR lookup, and the three feedback endpoints (GH_PR_LIST / GH_FEEDBACK_*
# env tune what the fixtures answer).
case "$1" in
  api)
    # "feedback" makes every read endpoint fail — the freeze step's fetch.
    case " ${STUB_FAIL:-} " in
      *" feedback "*) echo "feedback boom" >&2; exit 1 ;;
    esac
    case "$*" in
      *pulls/*/reviews*)   printf '%s' "${GH_FEEDBACK_REVIEWS:-[]}" ;;
      *pulls/*/comments*)  printf '%s' "${GH_FEEDBACK_INLINE:-[]}" ;;
      *issues/*/comments*) printf '%s' "${GH_FEEDBACK_COMMENTS:-[]}" ;;
      *) exit 0 ;;
    esac ;;
  issue)
    echo '{"number":5,"title":"Fix thing","body":"do it","url":"https://github.com/o/r/issues/5","author":{"login":"t"},"labels":[],"state":"OPEN","createdAt":"2024-01-01T00:00:00Z","updatedAt":"2024-01-01T00:00:00Z"}' ;;
  pr)
    case "$2" in
      list) printf '%s' "${GH_PR_LIST:-[]}" ;;
      *) echo "fake-gh: unhandled pr $*" >&2; exit 2 ;;
    esac ;;
  *) echo "fake-gh: unhandled $*" >&2; exit 2 ;;
esac
"""

FAKE_VERSION = '#!/usr/bin/env bash\necho "$0 1.0.0"\n'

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


def write_exe(path: Path, body: str) -> str:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)
