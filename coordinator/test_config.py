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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from coordinator.coordinator import (Config, Coordinator, State, iso, utcnow,  # noqa: E402
                         delivery_head_branch, parse_iso)

from coordinator.test_support import *  # noqa: F403

class ConfigEnvFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env_file = Path(self.tmp.name) / "env"
        self._saved = {k: os.environ.get(k) for k in
                       ("FACTORY_CONTROL_ENV", "FACTORY_APP_ID",
                        "FACTORY_CONTROL_TICK_SECONDS")}
        os.environ["FACTORY_CONTROL_ENV"] = str(self.env_file)

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_env_file_fills_gaps_and_real_env_wins(self):
        self.env_file.write_text(
            "# comment\nFACTORY_APP_ID=123\n"
            "export FACTORY_CONTROL_TICK_SECONDS='9'\n\n")
        os.environ.pop("FACTORY_APP_ID", None)
        os.environ.pop("FACTORY_CONTROL_TICK_SECONDS", None)
        cfg = Config.from_env()
        self.assertEqual(cfg.app_id, "123")
        self.assertEqual(cfg.tick_seconds, 9)
        os.environ["FACTORY_APP_ID"] = "override"
        cfg = Config.from_env()
        self.assertEqual(cfg.app_id, "override")

    def test_missing_env_file_is_not_an_error(self):
        os.environ.pop("FACTORY_APP_ID", None)
        cfg = Config.from_env()
        self.assertEqual(cfg.app_id, "")
