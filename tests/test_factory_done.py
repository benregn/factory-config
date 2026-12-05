import json
import subprocess
import sys
import tempfile
import unittest

from factory_job_test_support import *
from factory_job_test_support import _run_entry
from worker_test_stubs import FAKE_GH_DONE, FAKE_ZEROSHOT


class FactoryJobDoneTest(unittest.TestCase):
    """`factory done` sweeps resumed jobs by proving the whole resume
    chain terminal — the receipt only tracks the bound run, but every
    run in the lineage shared the same checkout."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.work = root / "work"
        self.zsdb = root / "zsdb"
        for d in (self.state, self.work, self.zsdb):
            d.mkdir(parents=True)
        bins = root / "bin"
        bins.mkdir()
        write_exe(bins / "zeroshot", FAKE_ZEROSHOT)
        write_exe(bins / "gh", FAKE_GH_DONE)
        (self.state / "secrets").mkdir()
        (self.state / "secrets" / "github-token").write_text("fake-token")
        self.env = {
            "PATH": f"{bins}:{os.environ['PATH']}",
            "PYTHONPATH": str(REPO),
            "HOME": str(root / "nohome"),
            "FACTORY_STATE_DIR": str(self.state),
            "FACTORY_WORK_ROOT": str(self.work),
            "ZS_DB": str(self.zsdb),
            "FAKE_ZS_VERSION": "16.0.0",
            # PR #42 merged, head = the job's recorded delivery head.
            "GH_PR_STATE": "MERGED",
            "GH_PR_HEAD": "factory/issue-5-a1",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _job(self, name: str = "o-r-issue-5-a1") -> Path:
        job = self.state / "jobs" / name
        job.mkdir(parents=True)
        (job / "receipt.json").write_text(
            json.dumps(
                {
                    "state": "terminal",
                    "submissionKey": name,
                    "runId": "run-7",
                    "note": "terminal: succeeded",
                }
            )
        )
        ws = self.work / "r-issue-5-a1"
        ws.mkdir(parents=True)
        (job / "meta.json").write_text(
            json.dumps(
                {
                    "repository": "o/r",
                    "issue": {
                        "number": 5,
                        "url": "https://github.com/o/r/issues/5",
                        "title": "t",
                    },
                    "attempt": 1,
                    "featureBranch": "factory/issue-5-a1",
                    "deliveryHead": "factory/issue-5-a1",
                    "baseBranch": "main",
                    "baseSha": "deadbeef",
                    "workspace": str(ws),
                    "submissionKey": name,
                    "createdAt": "2024-06-01T12:00:00Z",
                    "stopDeadlineMinutesFromSubmit": 45,
                }
            )
        )
        return job

    def _done(
        self, job: Path, *args: str, **extra_env: str
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", IMPL, "done", str(job), *args],
            capture_output=True,
            text=True,
            env={**self.env, **extra_env},
            check=False,
        )

    def _done_args(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess:
        """`factory done` without a job dir — the CLI's own selection."""
        return subprocess.run(
            [sys.executable, "-m", IMPL, "done", *args],
            capture_output=True,
            text=True,
            env={**self.env, **extra_env},
            check=False,
        )

    def _list_file(self, *runs: dict) -> str:
        f = Path(self.tmp.name) / "zs-list.json"
        f.write_text(json.dumps({"runs": list(runs)}))
        return str(f)

    # ------------------------------------------------------------ tests --
    def test_done_sweeps_all_terminal_lineage(self):
        # Bound run resumed from a dead predecessor: chain [orig, run-7]
        # all terminal -> normal sweep, and the archive records it.
        job = self._job()
        ws = self.work / "r-issue-5-a1"
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1"),
            ),
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("resume lineage terminal", p.stdout + p.stderr)
        self.assertFalse(job.exists())
        self.assertFalse(ws.exists())
        archives = list((self.state / "archive").glob("*.tgz"))
        self.assertEqual(len(archives), 1)
        import tarfile

        with tarfile.open(archives[0]) as tf:
            names = tf.getnames()
            self.assertIn("o-r-issue-5-a1/done/lineage.json", names)
            member = tf.extractfile("o-r-issue-5-a1/done/zeroshot-logs.txt")
            assert member is not None
            logs = member.read().decode()
        self.assertIn("===== run orig-run-1 =====", logs)
        self.assertIn("===== run run-7 =====", logs)

    def test_done_expect_run_mismatch_refuses(self):
        job = self._job()
        p = self._done(
            job,
            "--expect-run=run-OTHER",
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("refusing", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_expect_run_match_sweeps(self):
        job = self._job()
        p = self._done(
            job,
            "--expect-run=run-7",
            "--dry-run",
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1"),
            ),
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertNotIn("refusing", p.stderr)
        self.assertTrue((job / "receipt.json").exists())  # dry-run

    def test_done_expect_run_empty_refuses(self):
        job = self._job()
        p = self._done(job, "--expect-run=")
        self.assertEqual(p.returncode, 1)
        self.assertIn("non-empty", p.stderr)

    def test_done_refuses_live_sibling(self):
        # The bound run's successor is still running in the shared
        # checkout — sweeping would rm -rf a live run's workspace.
        job = self._job()
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1"),
                _run_entry(
                    "run-child-1", phase="running", terminal=None, resumedFrom="run-7"
                ),
            ),
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("run-child-1", p.stderr)
        self.assertIn("non-terminal", p.stderr)
        self.assertTrue((job / "receipt.json").exists())
        self.assertTrue((self.work / "r-issue-5-a1").exists())

    def test_done_refuses_dangling_lineage_ref(self):
        # The bound run names a successor `zeroshot list` has no record
        # of — its liveness is unobservable, so fail closed.
        job = self._job()
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1")
            ),
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("run-child-1", p.stderr)
        self.assertIn("missing", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_refuses_unreadable_run_table(self):
        # `zeroshot list` produced garbage and the bound run has lineage:
        # the chain cannot be proven terminal -> refuse (not silent).
        job = self._job()
        bad = Path(self.tmp.name) / "bad-list.json"
        bad.write_text("{not json")
        p = self._done(
            job, ZS_STATUS_FILE=str(fixture("resumed-from.json")), ZS_LIST_FILE=str(bad)
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("unreadable", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_force_sweeps_live_sibling(self):
        job = self._job()
        p = self._done(
            job,
            "--force",
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1"),
                _run_entry(
                    "run-child-1", phase="running", terminal=None, resumedFrom="run-7"
                ),
            ),
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("--force proceeding", p.stderr)
        self.assertFalse(job.exists())

    def test_done_catches_branched_successor(self):
        # Two resumes of the same predecessor: successorRunId records
        # only the latest, but the sibling child names its predecessor —
        # the walk must still find (and refuse on) the live branch.
        job = self._job()
        p = self._done(
            job,
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1"),
                _run_entry(
                    "sib-run", phase="running", terminal=None, resumedFrom="orig-run-1"
                ),
            ),
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("sib-run", p.stderr)
        self.assertTrue((job / "receipt.json").exists())

    def test_done_no_lineage_behaves_as_before(self):
        # No lineage fields on the bound status: the run table is never
        # consulted and the plain sweep is unchanged.
        job = self._job()
        p = self._done(job, ZS_STATUS_FILE=str(fixture("terminal-succeeded.json")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertNotIn("resume lineage", p.stdout + p.stderr)
        self.assertFalse(job.exists())

    # ------------------------------------------- failed rework delivery --
    def _rework_failed_job(self) -> Path:
        """A rework round that died before it could bind a run: `failed`
        receipt with no runId, and the delivered round's receipt preserved
        in the runs ledger — the record `done` must consult."""
        job = self._job()
        meta = json.loads((job / "meta.json").read_text())
        (job / "receipt.json").write_text(
            json.dumps(
                {
                    "state": "failed",
                    "submissionKey": job.name + "-r1",
                    "note": "feedback fetch failed",
                }
            )
        )
        (job / "runs.jsonl").write_text(
            json.dumps(
                {
                    "supersededAt": "2024-06-02T00:00:00Z",
                    "receipt": {
                        "state": "terminal",
                        "submissionKey": job.name,
                        "runId": "run-7",
                    },
                    "meta": meta,
                }
            )
            + "\n"
        )
        return job

    def test_done_failed_rework_still_guards_open_pr(self):
        # The failed round's receipt names no run — but the ledger proves
        # the previous round delivered, and its PR is still open. A sweep
        # that only trusted the current receipt would remove the job while
        # the PR waits: refuse on the OPEN guard instead.
        job = self._rework_failed_job()
        p = self._done(job, "--dry-run", ZS_STATUS="terminal", GH_PR_STATE="OPEN")
        self.assertEqual(p.returncode, 1)
        self.assertIn("still open", p.stderr)
        self.assertIn("run-7", p.stdout + p.stderr)
        self.assertNotIn("never submitted", p.stdout + p.stderr)
        self.assertTrue(job.exists())

    def test_done_refuses_live_recovered_run(self):
        # A 'failed' superseded receipt does not prove its run died — when
        # the recovered run still reads live, the checkout may be owned.
        job = self._rework_failed_job()
        p = self._done(job, "--dry-run", ZS_STATUS="live")
        self.assertEqual(p.returncode, 1)
        self.assertIn("not terminal", p.stderr)
        self.assertTrue(job.exists())

    def test_done_failed_round_without_ledger_is_pr_free(self):
        # Control: the same failed receipt with NO ledger entry really did
        # never submit — the dry-run sweep plans removal as before.
        job = self._job()
        (job / "receipt.json").write_text(
            json.dumps({"state": "failed", "submissionKey": job.name + "-r1"})
        )
        p = self._done(job, "--dry-run", ZS_STATUS="terminal")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("never submitted", p.stdout + p.stderr)
        self.assertTrue(job.exists())

    # ------------------------------------------------------------- CLI ---
    def test_done_defaults_to_the_one_live_job(self):
        # No job dir given: the CLI picks the one live job itself and
        # says so — the completion module never sees the ambiguity.
        job = self._job()
        (job / "receipt.json").write_text(
            json.dumps({"state": "active", "submissionKey": job.name, "runId": "run-7"})
        )
        p = self._done_args(
            "--dry-run", ZS_STATUS_FILE=str(fixture("terminal-succeeded.json"))
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn(f"defaulting to the one live job: {job}", p.stdout)
        self.assertIn("dry-run: would rm -rf", p.stdout)

    def test_done_without_target_lists_known_jobs(self):
        # No live job: no target is a diagnostic with the known jobs
        # listed, not a refusal to sweep something.
        job = self._job()
        p = self._done_args()
        self.assertEqual(p.returncode, 1)
        self.assertIn("done: pass a job dir (0 live)", p.stderr)
        self.assertIn(str(job), p.stderr)
        self.assertTrue(job.exists())

    def test_done_help_lists_the_accepted_flags(self):
        p = self._done_args("--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("factory done JOB_DIR", p.stderr)
        for flag in (
            "--force",
            "--no-archive",
            "--keep-checkout",
            "--dry-run",
            "--expect-run",
        ):
            self.assertIn(flag, p.stderr)

    def test_done_rejects_a_directory_that_is_not_a_job(self):
        # An invalid target is refused before any lock or sweep.
        stray = Path(self.tmp.name) / "not-a-job"
        stray.mkdir()
        p = self._done_args(str(stray))
        self.assertEqual(p.returncode, 1)
        self.assertIn("is not a factory job directory", p.stderr)
        self.assertFalse((stray / "run.lock").exists())

    def test_done_refuses_a_job_outside_the_jobs_root(self):
        outside = Path(self.tmp.name) / "elsewhere"
        outside.mkdir()
        (outside / "receipt.json").write_text(
            json.dumps({"state": "terminal", "submissionKey": "x", "runId": "run-7"})
        )
        p = self._done_args(str(outside))
        self.assertEqual(p.returncode, 1)
        self.assertIn("refusing to sweep outside", p.stderr)
        self.assertTrue((outside / "receipt.json").exists())

    def test_done_rejects_unknown_flags_and_extra_arguments(self):
        job = self._job()
        p = self._done(job, "--nope")
        self.assertEqual(p.returncode, 1)
        self.assertIn("unknown flag --nope", p.stderr)
        p = self._done(job, str(job))
        self.assertEqual(p.returncode, 1)
        self.assertIn("unexpected argument", p.stderr)

    def test_done_dry_run_keeps_job_and_checkout(self):
        job = self._job()
        ws = self.work / "r-issue-5-a1"
        p = self._done(
            job, "--dry-run", ZS_STATUS_FILE=str(fixture("terminal-succeeded.json"))
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn(f"dry-run: would rm -rf {job}", p.stdout)
        self.assertTrue(job.exists())
        self.assertTrue(ws.exists())

    def test_done_releases_the_lock_on_failure(self):
        # A refusal inside the sweep must not leave the job locked —
        # the next `done` (or `stop`) has to be able to take it.
        job = self._job()
        p = self._done(
            job,
            "--expect-run=run-OTHER",
            ZS_STATUS_FILE=str(fixture("terminal-succeeded.json")),
        )
        self.assertEqual(p.returncode, 1)
        self.assertFalse((job / "run.lock").exists())
        self.assertTrue((job / "receipt.json").exists())

    def test_done_releases_the_lock_after_a_dry_run(self):
        job = self._job()
        p = self._done(
            job, "--dry-run", ZS_STATUS_FILE=str(fixture("terminal-succeeded.json"))
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertFalse((job / "run.lock").exists())

    # ----------------------------------------------------- lineage-check --
    def _lc(
        self, job: Path, *args: str, **extra_env: str
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", IMPL, "lineage-check", str(job), *args],
            capture_output=True,
            text=True,
            env={**self.env, **extra_env},
            check=False,
        )

    def test_lineage_check_refuses_live_successor(self):
        # The rework gate: the bound run is terminal but a resumed child
        # still owns the shared checkout — the same refusal `done` gives.
        job = self._job()
        p = self._lc(
            job,
            ZS_STATUS_FILE=str(fixture("has-successor.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("run-7", successorRunId="run-child-1"),
                _run_entry(
                    "run-child-1", phase="running", terminal=None, resumedFrom="run-7"
                ),
            ),
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("run-child-1", p.stderr)
        self.assertIn("non-terminal", p.stderr)

    def test_lineage_check_passes_terminal_chain(self):
        job = self._job()
        p = self._lc(
            job,
            ZS_STATUS_FILE=str(fixture("resumed-from.json")),
            ZS_LIST_FILE=self._list_file(
                _run_entry("orig-run-1", successorRunId="run-7"),
                _run_entry("run-7", resumedFrom="orig-run-1"),
            ),
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

    def test_lineage_check_passes_without_lineage(self):
        job = self._job()
        p = self._lc(job, ZS_STATUS_FILE=str(fixture("terminal-succeeded.json")))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

    def test_lineage_check_passes_unsubmitted(self):
        job = self._job()
        (job / "receipt.json").write_text(
            json.dumps({"state": "failed", "submissionKey": job.name})
        )
        p = self._lc(job)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
