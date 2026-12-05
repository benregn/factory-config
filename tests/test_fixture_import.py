"""Shared fixture loading must not claim the coordinator module name."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class FixtureImportTest(unittest.TestCase):
    def test_worker_fixtures_import_without_control_plane(self):
        """Loading the worker test fixtures must not drag the control plane
        in: with only the tests dir importable (the factory package itself
        invisible), importing the support module succeeds and no
        factory.control module enters sys.modules."""
        tests_dir = Path(__file__).resolve().parent
        code = (
            "import sys; "
            "import factory_job_test_support as m; "
            "assert m.FAKE_ZEROSHOT and m.FAKE_GH_DONE; "
            "assert not any(mod == 'factory' or mod.startswith('factory.') for mod in sys.modules), "
            "[mod for mod in sys.modules if mod == 'factory' or mod.startswith('factory.')]"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(tests_dir)
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-c", code],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
