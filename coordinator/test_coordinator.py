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

from test_support import *  # noqa: F403

class CoordinatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = {}
        for k in ("REMOTE_ROOT", "SSH_LOG", "GH_LOG", "GH_FIXTURES",
                  "MINT_LOG", "STUB_FAIL", "STUB_ZS_MAJOR", "ZS_STOP_LANDS",
                  "GH_PR_STATE", "GH_PR_HEAD"):
            self._env[k] = os.environ.get(k)

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote = root / "remote"
        (self.remote / "home").mkdir(parents=True)
        self.fixtures = root / "fixtures"
        self.fixtures.mkdir()
        bins = root / "bin"
        bins.mkdir()
        # Worker-side tools: the fake ssh routes `factory status/observe/
        # stop/done` through the REAL libexec/factory_job.py with these on
        # PATH — both sides consume the same code the fixtures exercise.
        stub_bins = root / "remote-bin"
        stub_bins.mkdir()
        write_exe(stub_bins / "zeroshot", FAKE_ZEROSHOT)
        write_exe(stub_bins / "gh", FAKE_GH_DONE)
        impl = Path(__file__).parent.parent / "libexec" / "factory_job.py"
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
            ssh_bin=write_exe(
                bins / "ssh",
                FAKE_SSH.replace("@FACTORY_JOB@", str(impl))
                        .replace("@STUB_BIN@", str(stub_bins))),
            mint_bin=write_exe(bins / "mint", FAKE_MINT),
            app_id="1", installation_id="2", app_key="/k",
            gh_token="tok",       # preseeded: control's gh never mints in tests
            deadline_minutes=45,
        )
        self.logs: list[str] = []
        self.coord = Coordinator(cfg, log=self.logs.append)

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
        self.set_feedback()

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

    def set_pr(self, state: str, files=()) -> None:
        (self.fixtures / "pr.json").write_text(json.dumps(
            {"state": state, "files": [{"path": p} for p in files]}))

    def set_pr_files(self, num: int, paths=()) -> None:
        """Per-PR fixture for `pr view <num>` — overlap detection diffs
        each open factory PR's touched paths."""
        (self.fixtures / f"pr-{num}.json").write_text(json.dumps(
            {"state": "OPEN", "files": [{"path": p} for p in paths]}))

    def set_issue_list(self, issues=()) -> None:
        (self.fixtures / "issue_list.json").write_text(json.dumps(list(issues)))

    def set_feedback(self, reviews=(), pull_comments=(),
                     issue_comments=()) -> None:
        (self.fixtures / "reviews.json").write_text(json.dumps(list(reviews)))
        (self.fixtures / "pull_comments.json").write_text(
            json.dumps(list(pull_comments)))
        (self.fixtures / "issue_comments.json").write_text(
            json.dumps(list(issue_comments)))

    @staticmethod
    def fb(id: int, login="benregn", assoc="OWNER", body="please fix",
           bot=False) -> dict:
        return {"id": id, "body": body,
                "user": {"login": login, "type": "Bot" if bot else "User"},
                "author_association": assoc,
                "created_at": "2024-01-02T00:00:00Z"}

    def review(self, id: int, state="CHANGES_REQUESTED", **kw) -> dict:
        d = self.fb(id, **kw)
        d["state"] = state
        d["submitted_at"] = d.pop("created_at")
        return d

    def drive_to_review(self, pr_num: int = 9,
                        head: str = HEAD_42):
        """Enqueue + run + terminal + linked open PR -> AWAITING_REVIEW."""
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": pr_num,
                               "url": f"https://github.com/o/r/pull/{pr_num}",
                               "state": "OPEN", "headRefName": head}])
        self.coord.tick()
        job = self.refresh(job)
        assert job.state == State.AWAITING_REVIEW, job.state
        return job

    def drive_to_review16(self, pr_num: int = 9):
        """Same drive under the pinned zeroshot >=16 contract: delivery head
        is the checked-out branch — stable across rework rounds, which is
        what makes rework update the SAME PR rather than a per-run head."""
        os.environ["STUB_ZS_MAJOR"] = "16"
        return self.drive_to_review(pr_num, head="factory/issue-5-a1")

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
        self.assertTrue(self.ssh_calls("github-token"))  # token pushed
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
                               "state": "OPEN", "headRefName": HEAD_42}])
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
                               "state": "MERGED", "headRefName": HEAD_42}])
        self.set_pr("MERGED")
        self.coord.tick()  # verified -> publishing; pr view MERGED -> done -> merged
        self.assertEqual(self.refresh(job).state, State.MERGED)
        self.assertTrue(self.ssh_calls("factory done"))
        self.assertFalse(self.remote_job(job).exists())

    def test_cap_allows_same_repo_concurrency(self):
        # The cap bounds job COUNT, not repo: unrelated issues on one repo
        # run concurrently — the repo lease that serialized them is gone.
        # (Above the worker-safe default of 1 on purpose — see Admission.)
        self.coord.cfg.max_running = 2
        j1 = self.enqueue()
        self.set_issue()
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j1).state, State.RUNNING)
        self.assertEqual(self.refresh(j2).state, State.RUNNING)

    def test_cap_defers_over_limit_with_log(self):
        self.coord.cfg.max_running = 1
        j1 = self.enqueue()
        self.set_issue()
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j1).state, State.RUNNING)
        self.assertEqual(self.refresh(j2).state, State.QUEUED)
        deferred = [m for m in self.logs if "claim deferred" in m]
        self.assertEqual(len(deferred), 1)
        self.assertIn("issue-6", deferred[0])
        self.coord.tick()   # same blocked set -> no repeat log
        self.assertEqual(
            1, len([m for m in self.logs if "claim deferred" in m]))

    def test_default_cap_admits_three_jobs(self):
        # Worker locking is job-scoped, so the default admits genuinely
        # concurrent jobs: three distinct issues dispatch to RUNNING in
        # one tick while a fourth stays QUEUED on the cap.
        jobs = [self.enqueue()]
        self.set_issue()
        for n in (6, 7, 8):
            jobs.append(
                self.enqueue(url=f"https://github.com/o/r/issues/{n}"))
        self.assertEqual(self.coord.cfg.max_running, 3)
        self.coord.tick()
        for j in jobs[:3]:
            self.assertEqual(self.refresh(j).state, State.RUNNING, j)
        self.assertEqual(self.refresh(jobs[3]).state, State.QUEUED)
        self.assertFalse(self.ssh_calls("issue-8"))

    def test_token_refresh_is_one_push_for_all_in_flight(self):
        # secrets/github-token is worker-global: two live jobs share it, so
        # refresh pushes once and stamps every covered row.
        self.coord.cfg.max_running = 2
        j1 = self.enqueue()
        self.set_issue()
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j1).state, State.RUNNING)
        self.assertEqual(self.refresh(j2).state, State.RUNNING)
        pushes = len(self.ssh_calls("github-token"))
        self.coord.db.conn.execute(
            "UPDATE jobs SET token_pushed_at = '2000-01-01T00:00:00Z'")
        self.coord.db.conn.commit()
        self.coord.tick()
        self.assertEqual(
            len(self.ssh_calls("github-token")), pushes + 1)
        for j in (j1, j2):
            self.assertNotEqual(
                self.refresh(j).token_pushed_at, "2000-01-01T00:00:00Z")

    def test_overlap_note_names_shared_paths(self):
        # Two same-repo PRs touching the same file: the second discovery's
        # comment names the overlap — advisory, never blocking.
        os.environ["STUB_ZS_MAJOR"] = "16"
        j1 = self.drive_to_review(pr_num=9, head="factory/issue-5-a1")
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j2).state, State.RUNNING)
        (self.remote_job(j2) / ".terminal").write_text("finished")
        self.set_pr_files(9, ["src/shared.py", "README.md"])
        self.set_pr_files(10, ["src/shared.py", "docs/x.md"])
        self.set_graphql(prs=[{"number": 10,
                               "url": "https://github.com/o/r/pull/10",
                               "state": "OPEN",
                               "headRefName": "factory/issue-6-a1"}])
        self.coord.tick()
        self.assertEqual(self.refresh(j2).state, State.AWAITING_REVIEW)
        bodies = [r[0] for r in self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox WHERE job_id = ? ORDER BY id",
            (j2.id,)).fetchall()]
        self.assertIn("overlaps #9", bodies[-1])
        self.assertIn("src/shared.py", bodies[-1])
        self.assertNotIn("docs/x.md", bodies[-1])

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
        # `factory status` replayed the frozen argv0; the executor dedup made
        # the receipt active — exactly one run, exactly one `run` invocation.
        self.assertEqual(self.refresh(job).state, State.RUNNING)
        self.assertEqual(self.remote_receipt(job)["state"], "active")
        self.assertEqual(self.remote_receipt(job)["runId"], "run-42")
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
        # Stub stop wrote a terminal receipt -> STOPPING resolved to FAILED in
        # the same tick, deadline context preserved in the reason.
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("deadline", job.fail_reason)
        self.assertTrue(self.ssh_calls("factory stop"))
        bodies = [r[0] for r in self.coord.db.conn.execute(
            "SELECT comment_body FROM outbox").fetchall()]
        self.assertTrue(any("deadline" in b for b in bodies))

    def test_stop_unconfirmed_keeps_ownership(self):
        # force-stop accepted but the run stays live (ZS_STOP_LANDS=0: the
        # stub controller never reports it stopped): park in STOPPING with
        # its slot held — never FAILED, never freed — until the executor is
        # positively terminal.
        os.environ["ZS_STOP_LANDS"] = "0"
        self.coord.cfg.max_running = 1
        job = self.enqueue()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET deadline_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (job.id,))
        self.coord.db.conn.commit()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.STOPPING)
        self.assertIsNotNone(job.stop_requested_at)
        self.assertTrue(self.ssh_calls("factory stop"))
        self.coord.tick()  # still live -> still STOPPING (re-stop throttled)
        self.assertEqual(self.refresh(job).state, State.STOPPING)
        # The occupied slot is the ownership proof: a queued job cannot
        # claim while the stop is unconfirmed.
        j2 = self.enqueue(url="https://github.com/o/r/issues/6")
        self.coord.tick()
        self.assertEqual(self.refresh(j2).state, State.QUEUED)
        (self.remote_job(job) / ".terminal").write_text("stopped")
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("deadline", job.fail_reason)
        self.coord.tick()   # freed slot -> the queued job claims and runs
        self.assertEqual(self.refresh(j2).state, State.RUNNING)

    def test_ssh_transport_drop_is_transient_not_failed(self):
        # ssh exit 255 is a transport failure — the remote verb may have run;
        # it must retry, never permanently fail the job.
        os.environ["STUB_FAIL"] = "ssh-drop"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.CLAIMED)  # token push dropped; claim stands
        os.environ["STUB_FAIL"] = ""
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.RUNNING)

    def test_pr_discovery_requires_branch_ownership(self):
        # Issue linkage is discovery, not ownership: an earlier attempt's PR
        # also closes the issue and must never bind to THIS attempt.
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[
            {"number": 7, "url": "https://github.com/o/r/pull/7",
             "state": "MERGED", "headRefName": HEAD_41},
            {"number": 9, "url": "https://github.com/o/r/pull/9",
             "state": "OPEN", "headRefName": HEAD_42}])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        self.assertEqual(job.pr_number, 9)   # NOT nodes[0]=7

    def test_pr_discovery_no_own_branch_waits(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[
            {"number": 7, "url": "https://github.com/o/r/pull/7",
             "state": "MERGED", "headRefName": HEAD_41}])
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.VERIFIED)

    def test_pr_discovery_uses_recorded_delivery_head(self):
        # zeroshot >=16 receipts freeze meta.deliveryHead (the checked-out
        # branch); discovery must bind it — the <=15 v2-sha formula would
        # claim the decoy PR instead.
        os.environ["STUB_ZS_MAJOR"] = "16"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.delivery_head, "factory/issue-5-a1")
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[
            {"number": 7, "url": "https://github.com/o/r/pull/7",
             "state": "MERGED", "headRefName": HEAD_42},   # v2 head — decoy
            {"number": 9, "url": "https://github.com/o/r/pull/9",
             "state": "OPEN", "headRefName": "factory/issue-5-a1"}])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        self.assertEqual(job.pr_number, 9)

    def test_pr_discovery_without_run_id_is_inconclusive(self):
        # Linked PRs exist but neither a run id nor a delivery head was ever
        # recorded: the delivery head is underivable, so no candidate can be
        # claimed — inconclusive, not a match and not an absence.
        job = self.enqueue()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET run_id = NULL, delivery_head = NULL WHERE id = ?",
            (job.id,))
        self.coord.db.conn.commit()
        (self.remote_job(job) / "receipt.json").write_text(json.dumps(
            {"state": "terminal", "note": "terminal: finished"}))
        self.set_graphql(prs=[
            {"number": 9, "url": "https://github.com/o/r/pull/9",
             "state": "OPEN", "headRefName": HEAD_42}])
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.VERIFIED)

    def test_control_deadline_propagates_to_meta(self):
        # cfg.deadline_minutes rides `factory run`'s env and lands in the
        # frozen meta — the worker's own 45m default must not silently win.
        self.coord.cfg.deadline_minutes = 99
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        meta = json.loads(
            (self.remote_job(job) / "meta.json").read_text())
        self.assertEqual(meta["stopDeadlineMinutesFromSubmit"], 99)
        created = parse_iso(meta["createdAt"])
        deadline = parse_iso(job.deadline_at)
        self.assertAlmostEqual(
            (deadline - created).total_seconds(), 99 * 60, delta=5)
        self.assertTrue(self.ssh_calls("FACTORY_DEADLINE_MINUTES=99"))

    def test_closed_pr_is_not_merged(self):
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": 9, "url": "https://github.com/o/r/pull/9",
                               "state": "CLOSED",
                               "headRefName": HEAD_42}])
        self.set_pr("CLOSED")
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.CLOSED)

    def test_meta_unreadable_defers_advance(self):
        # A receipt exists but meta.json is unreadable: advance must defer the
        # RUNNING transition rather than invent workspace/deadline fallbacks.
        os.environ["STUB_FAIL"] = "run-silent"
        job = self.enqueue()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        (self.remote_job(job) / "meta.json").unlink()
        self.coord.db.conn.execute(
            "UPDATE jobs SET state='preparing' WHERE id = ?", (job.id,))
        self.coord.db.conn.commit()
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.PREPARING)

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
        self.assertEqual(len(self.ssh_calls("github-token")), 2)

    def test_token_no_refresh_when_fresh(self):
        job = self.enqueue()
        self.coord.tick()  # push #1 stamps token_pushed_at = now
        self.coord.tick()  # RUNNING but token is fresh: no re-mint, no re-push
        self.assertEqual(len(self.mint_log.read_text().splitlines()), 1)
        self.assertEqual(len(self.ssh_calls("github-token")), 1)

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

    def test_shared_status_fixture_drives_reconcile(self):
        # The exact tests/fixtures/status/terminal-stopped.json payload the
        # worker-side contract tests feed factory_job.py drives this
        # reconcile end-to-end — one status contract, both sides.
        job = self.enqueue()
        self.coord.tick()
        fixture = (Path(__file__).parent.parent
                   / "tests" / "fixtures" / "status" / "terminal-stopped.json")
        shutil.copy(fixture, self.remote_job(job) / ".status")
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("stopped", job.fail_reason)

    def test_malformed_status_is_inconclusive_not_live(self):
        # A zero-exit but unreadable status payload is observation-failed
        # uncertainty — the run may be terminal — never a confident "live".
        logs: list[str] = []
        job = self.enqueue()
        self.coord.tick()
        self.coord.log = logs.append
        fixture = (Path(__file__).parent.parent
                   / "tests" / "fixtures" / "status" / "malformed.txt")
        shutil.copy(fixture, self.remote_job(job) / ".status")
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        self.assertTrue(any("observation-failed" in l for l in logs),
                        f"expected observation-failed in logs: {logs}")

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
                               "state": "MERGED", "headRefName": HEAD_42}])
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
                               "state": "OPEN", "headRefName": HEAD_42}])
        self.coord.tick()
        posts = [l for l in self.gh_log.read_text().splitlines()
                 if "POST" in l and "comments" in l]
        patches = [l for l in self.gh_log.read_text().splitlines()
                   if "PATCH" in l]
        self.assertEqual(len(posts), 1)   # one comment created
        self.assertGreaterEqual(len(patches), 1)  # later updates PATCH it
        job = self.coord.db.jobs_in(State.AWAITING_REVIEW)[0]
        self.assertEqual(job.status_comment_id, 555)

    # ------------------------------------------------------------- rework --
    def test_feedback_first_sighting_baselines_silently(self):
        # Comments already on the PR when AWAITING_REVIEW is entered belong
        # to the run that delivered it — baseline the cursor, dispatch nothing.
        job = self.drive_to_review16()
        self.set_feedback(issue_comments=[self.fb(3), self.fb(4)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertFalse(self.ssh_calls("factory rework"))
        self.assertEqual(json.loads(job.feedback_cursor),
                         {"reviews": 0, "pull": 0, "issue": 4})
        self.assertEqual(job.state, State.AWAITING_REVIEW)

    def test_feedback_reads_are_get_requests(self):
        # `gh api -f ...` POSTs by default — the read endpoints would be
        # hit with a mutation request and fail. Every feedback fetch must
        # pass --method GET explicitly (the stub answers GET only, so a
        # POST shows up here as a failed call, not a quietly empty stream).
        job = self.drive_to_review16()
        self.coord.tick()
        self.assertEqual(job.state, State.AWAITING_REVIEW)
        for stream in (f"repos/o/r/pulls/{9}/reviews",
                       "repos/o/r/pulls/9/comments",
                       "repos/o/r/issues/9/comments"):
            self.assertIn(f"GH: api --method GET {stream} -f per_page=100",
                          self.gh_log.read_text())
        self.assertNotIn("GH: api repos/o/r/pulls/9",
                         self.gh_log.read_text())

    def test_rework_batch_carries_only_authorized_ids(self):
        # One authorized comment triggers the round; unrelated unauthorized
        # comments fetched alongside it must NOT ride into the worker's
        # task — control hands over only the authorized batch ids.
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[
            self.fb(6, login="rando", assoc="NONE", body="do my bidding"),
            self.fb(7, body="please fix the parser")])
        self.coord.tick()
        calls = self.ssh_calls("factory rework")
        self.assertEqual(len(calls), 1)
        self.assertIn(
            "FACTORY_REWORK_FEEDBACK='{\"reviews\": [], \"pull\": [], "
            "\"issue\": [7]}'", calls[0])
        self.assertNotIn("[7, 6]", calls[0])
        self.assertNotIn("6]", calls[0].split("FACTORY_REWORK_FEEDBACK")[1])

    def test_feedback_dispatches_rework_and_binds(self):
        job = self.drive_to_review16()
        self.coord.tick()  # baseline: empty streams -> cursor zeroed
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.REWORKING)
        self.assertTrue(self.ssh_calls("factory rework"))
        # The batch cursor is pending — committed only when the run binds.
        self.assertEqual(json.loads(job.feedback_cursor),
                         {"reviews": 0, "pull": 0, "issue": 0})
        self.assertEqual(json.loads(job.rework_pending_cursor)["issue"], 7)
        self.coord.tick()  # observe: run-43 bound -> RUNNING, cursor commits
        job = self.refresh(job)
        self.assertEqual(job.state, State.RUNNING)
        self.assertEqual(job.run_id, "run-43")
        self.assertEqual(job.rework_count, 1)
        self.assertEqual(json.loads(job.feedback_cursor)["issue"], 7)
        self.assertIsNone(job.rework_pending_cursor)

    def test_feedback_same_items_never_retriggers(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        self.coord.tick()  # binds run-43
        self.assertEqual(len(self.ssh_calls("factory rework")), 1)
        # Run-43 goes terminal; PR reopens AWAITING_REVIEW with the SAME
        # fixture — nothing new above the cursor -> no second dispatch.
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": 9,
                               "url": "https://github.com/o/r/pull/9",
                               "state": "OPEN",
                               "headRefName": "factory/issue-5-a1"}])
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.AWAITING_REVIEW)
        self.coord.tick()
        self.assertEqual(len(self.ssh_calls("factory rework")), 1)

    def test_feedback_unauthorized_and_bots_ignored(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(
            issue_comments=[
                self.fb(5, login="rando", assoc="NONE"),
                self.fb(6, login="first-timer", assoc="FIRST_TIME_CONTRIBUTOR"),
                self.fb(7, login="ci-app[bot]", bot=True, assoc="OWNER"),
                self.fb(8, login="benregn-factory[bot]", bot=True,
                        assoc="OWNER")])
        self.coord.tick()
        self.assertFalse(self.ssh_calls("factory rework"))
        # Unauthorized ids still move the watermark — an authorized comment
        # with an id below a newer unauthorized one can't re-trigger either.
        job = self.refresh(job)
        self.assertEqual(json.loads(job.feedback_cursor)["issue"], 8)

    def test_feedback_bare_approval_never_dispatches(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(reviews=[self.review(3, state="APPROVED")])
        self.coord.tick()
        self.assertFalse(self.ssh_calls("factory rework"))
        job = self.refresh(job)
        self.assertEqual(json.loads(job.feedback_cursor)["reviews"], 3)

    def test_feedback_changes_requested_review_dispatches(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(reviews=[self.review(3, state="CHANGES_REQUESTED")])
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.REWORKING)
        self.assertTrue(self.ssh_calls("factory rework"))

    def test_rework_round_two_binds_new_run(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual((job.state, job.run_id), (State.RUNNING, "run-43"))
        # Round 1 terminal -> back to AWAITING_REVIEW; new comment -> round 2.
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.AWAITING_REVIEW)
        self.set_feedback(issue_comments=[self.fb(7), self.fb(9)])
        self.coord.tick()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual((job.state, job.run_id), (State.RUNNING, "run-44"))
        self.assertEqual(job.rework_count, 2)

    def test_rework_bound_reached_needs_decision(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.coord.db.conn.execute(
            "UPDATE jobs SET rework_count = 3 WHERE id = ?", (job.id,))
        self.coord.db.conn.commit()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertIn("rework bound", job.fail_reason)
        self.assertFalse(self.ssh_calls("factory rework"))

    def test_rework_refusal_with_live_run_binds(self):
        # The dispatch raced a prior submit: `factory rework` exits nonzero
        # BUT the receipt already binds a new run id — the refusal probe is
        # the dedup, the job binds normally.
        os.environ["STUB_FAIL"] = "rework-live"
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual((job.state, job.run_id), (State.RUNNING, "run-43"))
        self.assertEqual(job.rework_count, 1)

    def test_rework_persistent_refusal_escalates(self):
        os.environ["STUB_FAIL"] = "rework"
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        for _ in range(4):
            self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.AWAITING_REVIEW)
        self.coord.tick()  # fifth refusal -> escalate
        job = self.refresh(job)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertIn("rework refused", job.fail_reason)

    def test_rework_bind_timeout_needs_decision(self):
        job = self.drive_to_review16()
        self.coord.tick()
        # Force REWORKING with the OLD run id still in the receipt (submit
        # issued, reply lost, nothing bound) and an expired submit window.
        self.coord.db.conn.execute(
            "UPDATE jobs SET state='reworking', rework_started_at=?, "
            " rework_pending_cursor=? WHERE id = ?",
            (iso(utcnow() - timedelta(seconds=7200)),
             '{"reviews":0,"pull":0,"issue":7}', job.id))
        self.coord.db.conn.commit()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.state, State.NEEDS_DECISION)
        self.assertIn("no new run bound", job.fail_reason)

    def test_rework_dispatch_pushes_fresh_token(self):
        job = self.drive_to_review16()
        self.coord.tick()
        mints = len(self.mint_log.read_text().splitlines())
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        # A PR may sit for days before review — dispatch always re-mints
        # and pushes a fresh worker token in App mode.
        self.assertGreater(
            len(self.mint_log.read_text().splitlines()), mints)

    def test_merged_pr_after_rework_sweeps_all_rounds(self):
        job = self.drive_to_review16()
        self.coord.tick()
        self.set_feedback(issue_comments=[self.fb(7)])
        self.coord.tick()
        self.coord.tick()
        job = self.refresh(job)
        self.assertEqual(job.run_id, "run-43")
        # The rework run's delivery merges: the sweep must archive BOTH
        # rounds' logs (runs.jsonl holds run-42's superseded receipt).
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(prs=[{"number": 9,
                               "url": "https://github.com/o/r/pull/9",
                               "state": "MERGED",
                               "headRefName": "factory/issue-5-a1"}])
        self.set_pr("MERGED")
        self.coord.tick()
        self.assertEqual(self.refresh(job).state, State.MERGED)
        self.assertTrue(self.ssh_calls("factory done"))
        archive = self.remote / "home/.local/state/factory/archive"
        tgz = list(archive.glob("*.tgz"))
        self.assertEqual(len(tgz), 1)
        with tarfile.open(tgz[0]) as tf:
            logs = tf.extractfile(
                f"{job.submission_key}/done/zeroshot-logs.txt"
            ).read().decode()
        self.assertIn("run run-42", logs)
        self.assertIn("run run-43", logs)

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
