#!/usr/bin/env python3
"""Stub-worker tests for coordinator.py — no real ssh/gh/GitHub/model calls.

The stubs emulate the worker contract: a fake remote FS under $REMOTE_ROOT/home,
receipt/meta files at the same paths bin/factory uses, and `factory` verbs that
write the same receipt states. $STUB_FAIL injects failures; $SSH_LOG/$GH_LOG
record every invocation argv for assertions.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

from test_support import *
from worker_test_stubs import FAKE_GH_DONE, FAKE_ZEROSHOT

from factory.control.coordinator import (
    Config,
    Coordinator,
    State,
)


class CoordinatorHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._env = {}
        for k in (
            "REMOTE_ROOT",
            "SSH_LOG",
            "GH_LOG",
            "GH_FIXTURES",
            "MINT_LOG",
            "STUB_FAIL",
            "STUB_ZS_MAJOR",
            "ZS_STOP_LANDS",
            "GH_PR_STATE",
            "GH_PR_HEAD",
            "GIT_LOG",
            "ZS_STATUS",
            "ZS_RUN_MODE",
        ):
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
        # stop/done` through the REAL factory.worker.job with these on
        # PATH — both sides consume the same code the fixtures exercise.
        stub_bins = root / "remote-bin"
        stub_bins.mkdir()
        write_exe(stub_bins / "zeroshot", FAKE_ZEROSHOT)
        write_exe(stub_bins / "gh", FAKE_GH_DONE)
        write_exe(stub_bins / "git", FAKE_GIT)
        factory_home = Path(__file__).parent.parent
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
                FAKE_SSH.replace("@FACTORY_HOME@", str(factory_home)).replace(
                    "@STUB_BIN@", str(stub_bins)
                ),
            ),
            mint_bin=write_exe(bins / "mint", FAKE_MINT),
            app_id="1",
            installation_id="2",
            app_key="/k",
            gh_token="tok",  # preseeded: control's gh never mints in tests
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
        self.set_blockers()
        self.set_pr("OPEN")
        self.set_issue_list()
        self.set_feedback()

    def tearDown(self) -> None:
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def set_issue(self, title="Fix thing", body="do it") -> None:
        (self.fixtures / "issue.json").write_text(
            json.dumps({"id": "I_5", "title": title, "body": body})
        )

    def set_graphql(self, prs=()) -> None:
        (self.fixtures / "graphql.json").write_text(
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "issue": {
                                "closedByPullRequestsReferences": {"nodes": list(prs)}
                            }
                        }
                    }
                }
            )
        )

    def set_blockers(self, nodes=()) -> None:
        """`nodes(ids:)` dependency response — one entry per listed issue."""
        (self.fixtures / "blockers.json").write_text(
            json.dumps({"data": {"nodes": list(nodes)}})
        )

    @staticmethod
    def issue_node(number: int, *deps, has_next: bool = False) -> dict:
        """GraphQL issue node: deps as (blocker_number, state) pairs —
        e.g. issue_node(7, (3, "OPEN"), (4, "CLOSED")). `has_next` models
        a relationship larger than one fetched page."""
        return {
            "number": number,
            "blockedBy": {
                "nodes": [{"number": n, "state": s} for n, s in deps],
                "pageInfo": {"hasNextPage": has_next},
            },
        }

    def set_pr(self, state: str, files=()) -> None:
        (self.fixtures / "pr.json").write_text(
            json.dumps({"state": state, "files": [{"path": p} for p in files]})
        )

    def set_pr_files(self, num: int, paths=()) -> None:
        """Per-PR fixture for `pr view <num>` — overlap detection diffs
        each open factory PR's touched paths."""
        (self.fixtures / f"pr-{num}.json").write_text(
            json.dumps({"state": "OPEN", "files": [{"path": p} for p in paths]})
        )

    # Stage labels as the fake gh names its per-label list fixtures:
    # non-alphanumerics stripped (`factory:ready` -> `factoryready`).
    STAGE_FILES: ClassVar[dict[str, str]] = {
        "ready": "factoryready",
        "scope": "factoryscope",
        "plan": "factoryplan",
    }

    def set_issue_list(self, issues=(), label: str = "ready") -> None:
        """Populate one stage label's list. The ready list is what the
        pre-planning tests mean by 'the labeled issues'; scope/plan lists
        default to empty unless a test fills them."""
        safe = self.STAGE_FILES[label]
        (self.fixtures / f"issue_list_{safe}.json").write_text(json.dumps(list(issues)))

    def clear_issue_lists(self) -> None:
        for safe in self.STAGE_FILES.values():
            (self.fixtures / f"issue_list_{safe}.json").write_text("[]")

    def set_feedback(self, reviews=(), pull_comments=(), issue_comments=()) -> None:
        (self.fixtures / "reviews.json").write_text(json.dumps(list(reviews)))
        (self.fixtures / "pull_comments.json").write_text(
            json.dumps(list(pull_comments))
        )
        (self.fixtures / "issue_comments.json").write_text(
            json.dumps(list(issue_comments))
        )

    @staticmethod
    def fb(
        id: int, login="benregn", assoc="OWNER", body="please fix", bot=False
    ) -> dict:
        return {
            "id": id,
            "body": body,
            "user": {"login": login, "type": "Bot" if bot else "User"},
            "author_association": assoc,
            "created_at": "2024-01-02T00:00:00Z",
        }

    def review(self, id: int, state="CHANGES_REQUESTED", **kw) -> dict:
        d = self.fb(id, **kw)
        d["state"] = state
        d["submitted_at"] = d.pop("created_at")
        return d

    def drive_to_review(self, pr_num: int = 9, head: str = HEAD_42):
        """Enqueue + run + terminal + linked open PR -> AWAITING_REVIEW."""
        job = self.enqueue()
        self.coord.tick()
        (self.remote_job(job) / ".terminal").write_text("finished")
        self.set_graphql(
            prs=[
                {
                    "number": pr_num,
                    "url": f"https://github.com/o/r/pull/{pr_num}",
                    "state": "OPEN",
                    "headRefName": head,
                }
            ]
        )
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

    def force_tick(self) -> None:
        """tick() with the intake poll forced — tests never wait out
        poll_seconds between steps."""
        self.coord._last_poll = 0
        self.coord.tick()

    def turn_dispatch_count(self) -> int:
        """How many `factory turn` dispatches crossed the wire — the stdin
        capture files are numbered per dispatch."""
        count = self.remote / "turn-stdin.count"
        return int(count.read_text()) if count.exists() else 0

    def ssh_calls(self, needle: str = "") -> list[str]:
        if not self.ssh_log.exists():
            return []
        lines = self.ssh_log.read_text().splitlines()
        return [line for line in lines if needle in line]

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

    def issue(self, number, title="t", body="b", labels=("factory:ready",)):
        return {
            "number": number,
            "id": f"I_{number}",
            "title": title,
            "body": body,
            "url": f"https://github.com/o/r/issues/{number}",
            "labels": [{"name": line} for line in labels],
        }

    def set_issue_view(
        self, number: int, title="t", body="b", labels=("factory:ready",), state="OPEN"
    ) -> None:
        """Per-number `issue view` fixture — the vanish probe and the turn
        dispatch freeze read these."""
        (self.fixtures / f"issue-{number}.json").write_text(
            json.dumps(
                {
                    "number": number,
                    "id": f"I_{number}",
                    "title": title,
                    "body": body,
                    "state": state,
                    "url": f"https://github.com/o/r/issues/{number}",
                    "labels": [{"name": line} for line in labels],
                }
            )
        )

    def set_issue_comments(self, number: int, comments=()) -> None:
        (self.fixtures / f"issue_comments_{number}.json").write_text(
            json.dumps(list(comments))
        )

    def ic(
        self,
        id: int,
        login="benregn",
        assoc="OWNER",
        body="note",
        bot=False,
        created="2024-01-02T00:00:00Z",
    ) -> dict:
        """An issue-thread comment in REST shape."""
        return {
            "id": id,
            "body": body,
            "user": {"login": login, "type": "Bot" if bot else "User"},
            "author_association": assoc,
            "created_at": created,
        }

    def remote_turn(self, job, seq: int) -> Path:
        key = f"{job.submission_key}-t{seq}"
        return self.remote / "home/.local/state/factory/turns" / key

    def turn_terminal(
        self, job, seq: int, body="", comment="", status="succeeded"
    ) -> None:
        """Bind the fake executor verdict for a turn: terminal success with
        the typed output, or another terminal status."""
        term: dict = {"status": status}
        if status == "succeeded":
            term["output"] = {"body": body, "comment": comment}
        d = self.remote_turn(job, seq)
        d.mkdir(parents=True, exist_ok=True)
        (d / ".status").write_text(
            json.dumps({"status": {"phase": "finished", "terminalResult": term}})
        )
