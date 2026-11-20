#!/usr/bin/env python3
"""Worker-side contract tests for libexec/factory_job.py.

The machine contract `factory observe` emits is factory.job/v1 — the same
reconcile `factory status` performs, rendered for machines. These tests run
the module as a subprocess against a stub `zeroshot`/`gh` and the shared
fixtures/status/*.json payloads — the same files the coordinator's stub
worker serves (FAKE_ZEROSHOT honors ZS_STATUS_FILE), so both sides of the
contract are exercised against one status corpus.
"""
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).parent.parent
IMPL = REPO / "libexec" / "factory_job.py"
FIXTURES = Path(__file__).parent / "fixtures" / "status"

_stub_spec = importlib.util.spec_from_file_location(
    "worker_test_stubs", REPO / "coordinator" / "worker_test_stubs.py")
_stubs = importlib.util.module_from_spec(_stub_spec)
_stub_spec.loader.exec_module(_stubs)
FAKE_GH_DONE, FAKE_ZEROSHOT = _stubs.FAKE_GH_DONE, _stubs.FAKE_ZEROSHOT


def write_exe(path: Path, body: str) -> str:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def fixture(name: str) -> Path:
    return FIXTURES / name


def _run_entry(rid: str, phase: str = "finished",
               terminal: str | None = "succeeded", **lin: str) -> dict:
    """One `zeroshot list` record — same nesting a real run carries.
    terminal=None models a live run (no terminalResult yet)."""
    st = {"phase": phase}
    if terminal:
        st["terminalResult"] = {"status": terminal}
    rec = {"runId": rid, "status": st, "workspaceRecovery": {}}
    rec["workspaceRecovery"].update({k: v for k, v in lin.items() if v})
    return rec
