import fcntl
import hashlib
import json
import subprocess
import sys
import tempfile
import time
import unittest

from factory_job_test_support import *


class JobLockTest(unittest.TestCase):
    """Job-scoped locking: mkdir-atomic lock dirs, pid liveness, stale
    breaks, the workspace conflict guard, and the submit mutex."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.jobs = self.state / "jobs"
        self.job = self.jobs / "o-r-issue-5-a1"
        self.ws = root / "work" / "r-issue-5-a1"
        self.job.mkdir(parents=True)
        self.ws.mkdir(parents=True)
        self.env = {
            **os.environ,
            "FACTORY_STATE_DIR": str(self.state),
            "FACTORY_WORK_ROOT": str(root / "work"),
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _verb(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", IMPL, *args],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )

    def _job_lock(self, *args: str) -> subprocess.CompletedProcess:
        return self._verb("job-lock", str(self.job), *args)

    def _set_meta_ws(self, workspace: Path) -> None:
        (self.job / "meta.json").write_text(json.dumps({"workspace": str(workspace)}))

    def _set_receipt(self, state: str) -> None:
        (self.job / "receipt.json").write_text(
            json.dumps({"state": state, "submissionKey": self.job.name})
        )

    @staticmethod
    def _dead_pid() -> int:
        # wait() reaps the child — the pid is dead on return.
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def _plant_lock(self, pid: int, verb: str = "run") -> Path:
        lock = self.job / "run.lock"
        lock.mkdir()
        (lock / "holder").write_text(
            json.dumps(
                {
                    "pid": pid,
                    "verb": verb,
                    "startedAt": "2024-06-01T00:00:00Z",
                    "target": str(self.job),
                }
            )
        )
        return lock

    def test_workspace_lock_cannot_reclaim_holder_during_publication(self):
        locks = self.state / "locks"
        locks.mkdir()
        lock = locks / (
            "ws-" + hashlib.sha256(str(self.ws.resolve()).encode()).hexdigest()[:16]
        )
        with (locks / ".guard").open("ab") as guard:
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
            lock.mkdir()
            contender = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    IMPL,
                    "ws-lock",
                    str(self.ws),
                    "acquire",
                    "--verb=stage",
                    f"--pid={os.getpid()}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self.env,
            )
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    contender.communicate(timeout=0.5)
                (lock / "holder").write_text(
                    json.dumps({"pid": os.getpid(), "verb": "run"})
                )
            finally:
                fcntl.flock(guard.fileno(), fcntl.LOCK_UN)
                _, stderr = contender.communicate(timeout=5)
        self.assertNotEqual(contender.returncode, 0)
        self.assertIn("locked by run", stderr)

    def test_acquire_held_release_cycle(self):
        p = self._job_lock("acquire", "--verb=run", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        holder = json.loads((self.job / "run.lock/holder").read_text())
        self.assertEqual(holder["pid"], os.getpid())
        p = self._job_lock("held")
        self.assertEqual(p.returncode, 0)
        self.assertIn("held by run", p.stdout)
        p = self._job_lock("release", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0)
        self.assertFalse((self.job / "run.lock").exists())

    def test_live_holder_refuses_second_acquire(self):
        self._plant_lock(os.getpid(), verb="rework")
        p = self._job_lock("acquire", "--verb=rework", "--pid=12345")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("locked by rework", p.stderr)
        self.assertIn(str(os.getpid()), p.stderr)

    def test_dead_holder_is_broken_and_replaced(self):
        # A killed run verb leaves the lock — admission checks liveness,
        # not existence: the dead holder is swept and the new one lands.
        self._plant_lock(self._dead_pid())
        p = self._job_lock("acquire", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        holder = json.loads((self.job / "run.lock/holder").read_text())
        self.assertEqual(holder["pid"], os.getpid())

    def test_holderless_lock_dir_is_stale(self):
        # A crash between mkdir and the holder write leaves an empty dir —
        # it must not jam admission forever.
        (self.job / "run.lock").mkdir()
        p = self._job_lock("acquire", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_release_respects_ownership(self):
        self._plant_lock(os.getpid())
        p = self._job_lock("release", "--pid=999999")
        self.assertEqual(p.returncode, 1)
        self.assertTrue((self.job / "run.lock").exists())
        p = self._job_lock("release", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0)
        self.assertFalse((self.job / "run.lock").exists())

    def test_wait_expires_on_live_holder(self):
        self._plant_lock(os.getpid())
        started = time.monotonic()
        p = self._job_lock("acquire", "--pid=12345", "--wait=0.6")
        self.assertNotEqual(p.returncode, 0)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertIn("locked", p.stderr)

    def test_ws_check_refuses_shared_checkout(self):
        # Job A's live receipt names this workspace — a second job must
        # never submit over a live run's tree.
        self._set_receipt("active")
        self._set_meta_ws(self.ws)
        p = self._verb("ws-check", str(self.ws))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(self.job.name, p.stderr)
        self.assertIn("never two runs over one checkout", p.stderr)

    def test_ws_check_self_exclusion_and_free_paths(self):
        # The reworking job excludes itself; terminal jobs and unrelated
        # checkouts are free.
        self._set_receipt("active")
        self._set_meta_ws(self.ws)
        p = self._verb("ws-check", str(self.ws), f"--self={self.job}")
        self.assertEqual(p.returncode, 0, p.stderr)
        self._set_receipt("terminal")
        p = self._verb("ws-check", str(self.ws))
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self._verb("ws-check", str(self.ws.parent / "elsewhere"))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_locked_job_counts_as_live(self):
        # A verb in flight (lock held) is live even before its receipt
        # moves — enumeration must see it, not just live receipt states.
        self._set_receipt("failed")
        self._set_meta_ws(self.ws)
        self._plant_lock(os.getpid())
        p = self._verb("ws-check", str(self.ws))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("verb-locked", p.stderr)

    def test_live_jobs_lists_live_and_stale(self):
        self._set_receipt("active")
        stale = self.jobs / "o-r-issue-6-a1"
        stale.mkdir()
        (stale / "run.lock").mkdir()
        p = self._verb("live-jobs")
        self.assertEqual(p.returncode, 0)
        self.assertIn(f"live job: {self.job}", p.stdout)
        self.assertIn("stale run lock", p.stderr)

    def test_ws_lock_names_under_locks_dir(self):
        p = self._verb("ws-lock", str(self.ws), "acquire", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        locks = [p for p in (self.state / "locks").iterdir() if p.is_dir()]
        self.assertEqual(len(locks), 1)
        self.assertTrue(locks[0].name.startswith("ws-"))
        p = self._verb("ws-lock", str(self.ws), "held")
        self.assertEqual(p.returncode, 0)

    def test_submit_lock_serializes(self):
        p = self._verb("submit-lock", "acquire", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self._verb("submit-lock", "acquire", "--pid=12345")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("submit mutex", p.stderr)
        p = self._verb("submit-lock", "release", f"--pid={os.getpid()}")
        self.assertEqual(p.returncode, 0)
