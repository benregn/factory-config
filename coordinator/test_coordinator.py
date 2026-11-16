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
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from coordinator import Config, Coordinator, State  # noqa: E402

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
  install\ *)
    target="$(rmap "${remote##*/dev/stdin }")"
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
    mkdir -p "$j"
    printf '{"state":"active","runId":"run-42","submissionKey":"%s"}\n' "$jn" > "$j/receipt.json"
    printf '{"repository":"o/r","workspace":"~/factory-work/r-x","featureBranch":"factory/b","baseSha":"deadbeef","createdAt":"%s","stopDeadlineMinutesFromSubmit":45}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$j/meta.json"
    case " ${STUB_FAIL:-} " in
      *" run-silent "*) echo "reply lost" >&2; exit 1 ;;
    esac
    printf 'PASS submitted\n  job:            %s\n  run id:         run-42\n' "$j" ;;

  *factory\ status*)
    j="$(rmap "${remote##* }")"
    if [ -f "$j/.terminal" ]; then
      term="$(cat "$j/.terminal")"
      rid="$(grep -o '"runId": *"[^"]*"' "$j/receipt.json" | cut -d'"' -f4)"
      key="$(grep -o '"submissionKey": *"[^"]*"' "$j/receipt.json" | cut -d'"' -f4)"
      printf '{"state":"terminal","note":"terminal: %s","runId":"%s","submissionKey":"%s"}\n' \
        "$term" "$rid" "$key" > "$j/receipt.json"
    fi
    cat "$j/receipt.json" ;;

  *factory\ stop*)
    j="$(rmap "${remote##* }")"
    printf '{"state":"terminal","note":"terminal: stopped","runId":"run-42"}\n' > "$j/receipt.json"
    echo "stopped" ;;

  *factory\ done*)
    j="$(rmap "${remote##* }")"
    ws="$(grep -o '"workspace": *"[^"]*"' "$j/meta.json" 2>/dev/null | cut -d'"' -f4)"
    [ -n "$ws" ] && rm -rf "$(rmap "$ws")"
    rm -rf "$j"; echo "PASS done" ;;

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
  pr)    cat "$GH_FIXTURES/pr.json" ;;
  api)
    case "$*" in
      *graphql*)          cat "$GH_FIXTURES/graphql.json" ;;
      *PATCH*)            echo '{}' ;;
      *comments*)         echo '{"id":555}' ;;
      *) echo "fake-gh: unhandled api $*" >&2; exit 1 ;;
    esac ;;
  *) echo "fake-gh: unhandled $*" >&2; exit 1 ;;
esac
"""

FAKE_MINT = r"""#!/usr/bin/env bash
echo "MINT: $*" >> "$MINT_LOG"
echo "fake-install-token"
"""

ISSUE_URL = "https://github.com/o/r/issues/5"


def write_exe(path: Path, body: str) -> str:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


class CoordinatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = {}
        for k in ("REMOTE_ROOT", "SSH_LOG", "GH_LOG", "GH_FIXTURES",
                  "MINT_LOG", "STUB_FAIL"):
            self._env[k] = os.environ.get(k)

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote = root / "remote"
        (self.remote / "home").mkdir(parents=True)
        self.fixtures = root / "fixtures"
        self.fixtures.mkdir()
        bins = root / "bin"
        bins.mkdir()
        self.ssh_log = root / "ssh.log"
        self.gh_log = root / "gh.log"
        self.mint_log = root / "mint.log"

        cfg = Config(
            db_path=root / "coordinator.db",
            worker="fake-worker",
            driver_dir="~/factory-work/_driver",
            work_root="~/factory-work",
            worker_state="~/.local/state/factory",
            allowed_repo="o/r",
            gh_bin=write_exe(bins / "gh", FAKE_GH),
            ssh_bin=write_exe(bins / "ssh", FAKE_SSH),
            mint_bin=write_exe(bins / "mint", FAKE_MINT),
            app_id="1", installation_id="2", app_key="/k",
            gh_token="tok",       # preseeded: control's gh never mints in tests
            deadline_minutes=45,
        )
        self.coord = Coordinator(cfg, log=lambda *_: None)

        os.environ["REMOTE_ROOT"] = str(self.remote)
        os.environ["SSH_LOG"] = str(self.ssh_log)
        os.environ["GH_LOG"] = str(self.gh_log)
        os.environ["GH_FIXTURES"] = str(self.fixtures)
        os.environ["MINT_LOG"] = str(self.mint_log)
        os.environ["STUB_FAIL"] = ""

        self.set_issue()
        self.set_graphql()
        self.set_pr("OPEN")
        self.set_issue_list()

    def tearDown(self) -> None:
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    # ------------------------------------------------------------ helpers --
    def set_issue(self, title="Fix thing", body="do it") -> None:
        (self.fixtures / "issue.json").write_text(
            json.dumps({"id": "I_5", "title": title, "body": body}))

    def set_graphql(self, prs=()) -> None:
        (self.fixtures / "graphql.json").write_text(json.dumps(
            {"data": {"repository": {"issue": {
                "closedByPullRequestsReferences": {"nodes": list(prs)}}}}}))

    def set_pr(self, state: str) -> None:
        (self.fixtures / "pr.json").write_text(json.dumps({"state": state}))

    def set_issue_list(self, issues=()) -> None:
        (self.fixtures / "issue_list.json").write_text(json.dumps(list(issues)))

    def ssh_calls(self, needle: str = "") -> list[str]:
        if not self.ssh_log.exists():
            return []
        lines = self.ssh_log.read_text().splitlines()
        return [l for l in lines if needle in l]

    def remote_job(self, job) -> Path:
        name = job.submission_key
        return self.remote / "home/.local/state/factory/jobs" / name

    def remote_receipt(self, job) -> dict:
        return json.loads((self.remote_job(job) / "receipt.json").read_text())

    def enqueue(self, url: str = ISSUE_URL):
        return self.coord.enqueue(url)

    def refresh(self, job):
        """Re-read the row: transitions happen on fetched instances, so a held
        reference is stale after any tick."""
        return self.coord.db.get(job.id)

    # ---------------------------------------------------------------- tests --
    def test_enqueue_creates_queued_job(self):
        job = self.enqueue()
        self.assertEqual(job.state, State.QUEUED)
        self.assertEqual(job.submission_key, "o-r-issue-5-a1")
        self.assertEqual(job.workspace, "~/factory-work/r-issue-5-a1")
        self.assertEqual(job.branch, "factory/issue-5-a1")
        self.assertEqual(len(job.content_digest), 64)
        rows = self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox").fetchall()
        self.assertEqual(len(rows), 1)

    def test_tick_drives_stage_to_running(self):
        job = self.enqueue()
        self.coord.tick()
        job = self.coord.db.jobs_in(State.RUNNING)[0]
        self.assertEqual(job.run_id, "run-42")
        self.assertIsNotNone(job.deadline_at)
        self.assertEqual(job.base_sha, "deadbeef")
        self.assertTrue(self.ssh_calls("factory stage"))
        self.assertTrue(self.ssh_calls("factory run"))
        self.assertTrue(self.ssh_calls("/dev/stdin"))  # token pushed
        token_file = (self.remote /
                      "home/.local/state/factory/secrets/github-token")
        self.assertEqual(token_file.read_text().strip(), "fake-install-token")

    def test_running_to_awaiting_review(self):
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": 9,
                               "url": "https://github.com/o/r/pull/9",
                               "state": "OPEN", "headRefName": "zeroshot/v2-x"}])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        self.assertEqual(job.pr_number, 9)
        self.assertEqual(job.pr_url, "https://github.com/o/r/pull/9")

    def test_terminal_without_pr_stays_verified(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[])
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.VERIFIED)

    def test_merged_pr_invokes_done(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": 9, "url": "https://github.com/o/r/pull/9",
                               "state": "MERGED", "headRefName": "b"}])
        self.set_pr("MERGED")
        self.coord.tick()  # verified -> publishing; pr view MERGED -> done -> merged
        self.assertEqual(self.refresh(job).state, State.MERGED)
        self.assertTrue(self.ssh_calls("factory done"))
        self.assertFalse(self.remote_job(job).exists())

    def test_lease_blocks_second_job_same_repo(self):
        j1 = self.enqueue()
        self.set_issue()
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j1).state, State.RUNNING)
        self.assertEqual(self.refresh(j2).state, State.QUEUED)

    def test_stage_failure_marks_failed(self):
        os.environ["STUB_FAIL"] = "stage"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("stage", job.fail_reason.lower())
        self.assertFalse(self.ssh_calls("factory run"))

    def test_lost_submit_reply_never_resubmits(self):
        # run writes the receipt then the reply dies: receipt exists -> RUNNING,
        # and `factory run` is never invoked a second time.
        os.environ["STUB_FAIL"] = "run-silent"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        self.assertEqual(job.run_id, "run-42")
        self.coord.tick()
        self.assertEqual(len(self.ssh_calls("factory run")), 1)

    def test_submitting_receipt_reconciles_without_resubmit(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / "receipt.json").write_text(
            '{"state":"submitting","submissionKey":"k"}')
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.RUNNING)
        self.assertEqual(len(self.ssh_calls("factory run")), 1)

    def test_deadline_stop_marks_failed(self):
        job = self.enqueue()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET deadline_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (job.id,))
        self.coord.db.conn.commit()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("deadline", job.fail_reason)
        self.assertTrue(self.ssh_calls("factory stop"))
        bodies = [r[0] for r in self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox").fetchall()]
        self.assertTrue(any("deadline" in b for b in bodies))

    def test_token_refresh_pushes_when_stale(self):
        job = self.enqueue()
        self.coord.tick()
        self.assertEqual(len(self.mint_log.read_text().splitlines()), 1)
        job = self.refresh(job)
        self.assertIsNotNone(job.token_pushed_at)
        # Simulate a run outliving the 40-minute refresh interval.
        self.coord.db.conn.execute(
            "UPDATE jobs SET token_pushed_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (job.id,))
        self.coord.db.conn.commit()
        self.coord.tick()
        self.assertEqual(len(self.mint_log.read_text().splitlines()), 2)
        self.assertEqual(len(self.ssh_calls("/dev/stdin")), 2)

    def test_token_no_refresh_when_fresh(self):
        job = self.enqueue()
        self.coord.tick()  # push #1 stamps token_pushed_at = now
        self.coord.tick()  # RUNNING but token is fresh: no re-mint, no re-push
        self.assertEqual(len(self.mint_log.read_text().splitlines()), 1)
        self.assertEqual(len(self.ssh_calls("/dev/stdin")), 1)

    def test_mint_request_body_role_scoped_permissions(self):
        """The emitted installation-token request must carry the permissions
        each role's callers actually use — a scoped token cannot be widened
        by the App grant, and issues:read would 403 both the delivery
        comment POST and the coordinator's status comments."""
        script = Path(__file__).parent.parent / "contrib/mint-app-token.sh"
        if not all(shutil.which(t) for t in ("openssl", "jq")):
            self.skipTest("openssl/jq not on PATH")
        key = self.fixtures / "app.private-key.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"],
                       check=True, capture_output=True)
        curl_log = self.fixtures / "curl-body.log"
        curl_dir = Path(self.tmp.name) / "curlbin"
        curl_dir.mkdir()
        write_exe(
            curl_dir / "curl",
            '#!/usr/bin/env bash\n'
            'while [ $# -gt 0 ]; do [ "$1" = "-d" ] && printf "%s\\n" "$2"'
            f' >> "{curl_log}"; shift; done\n'
            'echo \'{"token":"tok","expires_at":"x"}\'\n')
        env = {**os.environ,
               "PATH": f"{curl_dir}:{os.environ['PATH']}"}
        expected = {
            "worker": {"contents": "write", "pull_requests": "write",
                       "issues": "write", "checks": "read", "statuses": "read",
                       "actions": "read", "administration": "read"},
            "control": {"issues": "write", "pull_requests": "read"},
        }
        for role, want in expected.items():
            curl_log.write_text("")
            out = subprocess.run(
                ["bash", str(script), "--app-id", "1", "--installation-id", "2",
                 "--key", str(key), "--repos", "o/r", "--role", role],
                capture_output=True, text=True, env=env)
            self.assertEqual(out.returncode, 0, f"{role}: {out.stderr}")
            body = json.loads(curl_log.read_text().strip())
            self.assertEqual(body["permissions"], want, role)
            self.assertEqual(body["repositories"], ["r"], role)

    def test_failed_receipt_marks_failed(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("failed")
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.FAILED)

    def test_aborted_receipt_marks_cancelled(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / "receipt.json").write_text(
            '{"state":"aborted","note":"no run for key"}')
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.CANCELLED)

    def test_restart_persists_state_no_duplicate_submit(self):
        job = self.enqueue()
        self.coord.tick()
        coord2 = Coordinator(self.coord.cfg, log=lambda *_: None)
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": 9, "url": "https://github.com/o/r/pull/9",
                               "state": "MERGED", "headRefName": "b"}])
        self.set_pr("MERGED")
        coord2.tick()
        job2 = coord2.db.jobs_in(State.MERGED)[0]
        self.assertEqual(job2.submission_key, job.submission_key)
        self.assertEqual(len(self.ssh_calls("factory run")), 1)

    def test_comment_upserted_not_duplicated(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": 9, "url": "https://github.com/o/r/pull/9",
                               "state": "OPEN", "headRefName": "b"}])
        self.coord.tick()
        posts = [l for l in self.gh_log.read_text().splitlines()
                 if "POST" in l and "comments" in l]
        patches = [l for l in self.gh_log.read_text().splitlines()
                   if "PATCH" in l]
        self.assertEqual(len(posts), 1)   # one comment created
        self.assertGreaterEqual(len(patches), 1)  # later updates PATCH it
        job = self.coord.db.jobs_in(State.AWAITING_REVIEW)[0]
        self.assertEqual(job.status_comment_id, 555)

    # ------------------------------------------------------------ poller --
    def issue(self, number, title="t", body="b"):
        return {"number": number, "id": f"I_{number}", "title": title,
                "body": body, "url": f"https://github.com/o/r/issues/{number}"}

    def test_poll_enqueues_labeled_issue(self):
        self.set_issue_list([self.issue(7)])
        self.coord.tick()
        job = self.coord.db.jobs_in(State.RUNNING, State.CLAIMED,
                                    State.PREPARING, State.QUEUED)[0]
        self.assertEqual(job.issue_number, 7)
        self.assertEqual(job.submission_key, "o-r-issue-7-a1")
        self.assertTrue(self.ssh_calls("factory run"))  # same tick drove it

    def test_poll_is_idempotent(self):
        self.set_issue_list([self.issue(7)])
        self.coord.tick()
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 7").fetchone()
        self.assertEqual(rows["c"], 1)

    def test_poll_empty_body_needs_decision_once(self):
        self.set_issue_list([self.issue(8, body="  ")])
        self.coord.tick()
        job = self.coord.db.jobs_in(State.NEEDS_DECISION)[0]
        self.assertEqual(job.issue_number, 8)
        self.assertFalse(self.ssh_calls("factory run"))
        # one needs-decision comment posted; repeat polls add nothing
        self.coord.poll_intake(force=True)
        self.coord.flush_outbox()
        posts = [l for l in self.gh_log.read_text().splitlines()
                 if "POST" in l and "comments" in l]
        self.assertEqual(len(posts), 1)

    def test_poll_needs_decision_recovers_on_fix(self):
        self.set_issue_list([self.issue(8, body="")])
        self.coord.tick()
        job = self.coord.db.jobs_in(State.NEEDS_DECISION)[0]
        self.set_issue_list([self.issue(8, body="now do the thing")])
        self.coord.poll_intake(force=True)
        self.assertEqual(self.refresh(job).state, State.QUEUED)

    def test_poll_skips_tracked_issue(self):
        job = self.enqueue()  # manual job for issue 5
        self.set_issue_list([self.issue(5)])
        self.coord.poll_intake(force=True)
        rows = self.coord.db.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE issue_number = 5").fetchone()
        self.assertEqual(rows["c"], 1)

    def test_poll_interval_gates_repeat_calls(self):
        self.set_issue_list([self.issue(9)])
        self.coord.tick()
        first = len([l for l in self.gh_log.read_text().splitlines()
                     if "issue list" in l])
        self.coord.tick()  # inside poll_seconds -> no second list call
        second = len([l for l in self.gh_log.read_text().splitlines()
                      if "issue list" in l])
        self.assertEqual(first, 1)
        self.assertEqual(second, 1)

    def test_poll_gh_failure_defers_without_crash(self):
        os.environ["STUB_FAIL"] = "issue-list"
        self.coord.tick()  # must not raise; other phases still run
        self.assertEqual(
            self.coord.db.conn.execute("SELECT COUNT(*) c FROM jobs")
            .fetchone()["c"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
