import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from coordinator.coordinator_test_support import *  # noqa: F403, E402


class CoordinatorOutboxTest(CoordinatorHarness):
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
