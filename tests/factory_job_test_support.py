#!/usr/bin/env python3
"""Worker-side contract tests for factory.worker.job.

The machine contract `factory observe` emits is factory.job/v1 — the same
reconcile `factory status` performs, rendered for machines. These tests run
the module as a subprocess against a stub `zeroshot`/`gh` and the shared
fixtures/status/*.json payloads — the same files the coordinator's stub
worker serves (FAKE_ZEROSHOT honors ZS_STATUS_FILE), so both sides of the
contract are exercised against one status corpus.
"""

import os
import stat
from pathlib import Path

# Re-exported: `from factory_job_test_support import *` must surface the stub
# binaries too (test_fixture_import asserts this, control-plane-free).
from worker_test_stubs import FAKE_GH_DONE as FAKE_GH_DONE
from worker_test_stubs import FAKE_ZEROSHOT as FAKE_ZEROSHOT

REPO = Path(__file__).parent.parent
IMPL = "factory.worker.job"
FIXTURES = Path(__file__).parent / "fixtures" / "status"

# `-m` invocation in the test subprocesses must import the package no matter
# what cwd a test hands the child.
os.environ["PYTHONPATH"] = str(REPO) + os.pathsep + os.environ.get("PYTHONPATH", "")


def write_exe(path: Path, body: str) -> str:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def fixture(name: str) -> Path:
    return FIXTURES / name


def _run_entry(
    rid: str, phase: str = "finished", terminal: str | None = "succeeded", **lin: str
) -> dict:
    """One `zeroshot list` record — same nesting a real run carries.
    terminal=None models a live run (no terminalResult yet)."""
    st = {"phase": phase}
    if terminal:
        st["terminalResult"] = {"status": terminal}
    rec = {"runId": rid, "status": st, "workspaceRecovery": {}}
    rec["workspaceRecovery"].update({k: v for k, v in lin.items() if v})
    return rec
