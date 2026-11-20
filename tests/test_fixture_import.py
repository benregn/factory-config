"""Shared fixture loading must not claim the coordinator module name."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class FixtureImportTest(unittest.TestCase):
    def test_worker_fixtures_import_outside_repo_without_coordinator(self):
        fixture = Path(__file__).resolve().parent / "factory_job_test_support.py"
        code = (
            "import importlib.util, sys; "
            f"s = importlib.util.spec_from_file_location('fixture', {str(fixture)!r}); "
            "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "assert m.FAKE_ZEROSHOT and m.FAKE_GH_DONE; "
            "assert 'coordinator' not in sys.modules"
        )
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-c", code], cwd=tmp,
                                    env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
