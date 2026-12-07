import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[1] / "contrib/devin-pilot.py"


class DevinPilotInitTests(unittest.TestCase):
    def test_new_pilot_has_no_per_token_limits(self):
        import importlib.util
        from unittest.mock import MagicMock, patch

        spec = importlib.util.spec_from_file_location("pilot_init", SCRIPT)
        assert spec is not None and spec.loader is not None
        pilot: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pilot)
        with tempfile.TemporaryDirectory() as home:
            base = Path(home)
            pilot.ROOT = base / "pilot"
            pilot.UNIT = base / "systemd" / "pilot.service"
            devin = base / "devin"
            devin.mkdir()
            proxy = base / "proxy"
            proxy.write_text("test")
            with (
                patch.object(pilot.os, "umask"),
                patch.object(pilot.socket, "socket"),
                patch.object(
                    pilot.subprocess, "run", return_value=MagicMock(returncode=0)
                ),
                patch.object(pilot, "request", return_value=(401, {})),
            ):
                pilot.init(devin, proxy)
            seed = json.loads((pilot.ROOT / "state/auth_tokens.json").read_text())
            self.assertEqual(seed["tokens"][0]["max_rpm"], 0)
            self.assertEqual(seed["tokens"][0]["max_concurrency"], 0)
            self.assertNotIn(
                "max_concurrency:", (pilot.ROOT / "config.yaml").read_text()
            )


class DevinPilotSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.root = self.home / ".local/state/factory/devin-proxy-pilot"
        self.state = self.root / "state"
        self.state.mkdir(parents=True)
        (self.root / "api-key").write_text("test-key\n")
        self.digest = hashlib.sha256(b"test-key").hexdigest()
        binary = self.root / "devin-2api"
        binary.write_text("#!/bin/sh\necho started\n")
        binary.chmod(0o755)

    def serve(self):
        return subprocess.run(
            ["python3", str(SCRIPT), "serve"],
            env={**os.environ, "HOME": str(self.home)},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_bootstrap_requires_matching_active_token(self):
        seed = self.state / "auth_tokens.json"
        seed.write_text(
            json.dumps({"tokens": [{"token": self.digest, "is_active": True}]})
        )
        self.assertIn("started", self.serve().stdout)
        seed.write_text(json.dumps({"tokens": [{"token": "wrong", "is_active": True}]}))
        self.assertNotEqual(self.serve().returncode, 0)
        seed.unlink()
        self.assertNotEqual(self.serve().returncode, 0)

    def test_interrupted_migration_can_resume_only_with_valid_seed(self):
        seed = self.state / "auth_tokens.json"
        seed.write_text(
            json.dumps({"tokens": [{"token": self.digest, "is_active": True}]})
        )
        with sqlite3.connect(self.state / "devin-2api.db") as db:
            db.execute("CREATE TABLE auth_tokens (token TEXT, is_active INTEGER)")
        self.assertIn("started", self.serve().stdout)
        seed.write_text(json.dumps({"tokens": [{"token": "wrong", "is_active": True}]}))
        self.assertNotEqual(self.serve().returncode, 0)

    def test_existing_db_requires_active_token_and_no_anonymous_access(self):
        with sqlite3.connect(self.state / "devin-2api.db") as db:
            db.execute("CREATE TABLE auth_tokens (token TEXT, is_active INTEGER)")
            db.execute("INSERT INTO auth_tokens VALUES (?, 1)", (self.digest,))
        self.assertIn("started", self.serve().stdout)
        with sqlite3.connect(self.state / "devin-2api.db") as db:
            db.execute(
                "INSERT INTO auth_tokens VALUES (?, 1)",
                (hashlib.sha256(b"").hexdigest(),),
            )
        self.assertNotEqual(self.serve().returncode, 0)
        with sqlite3.connect(self.state / "devin-2api.db") as db:
            db.execute("DELETE FROM auth_tokens")
        self.assertNotEqual(self.serve().returncode, 0)


class DevinPilotReadinessTests(unittest.TestCase):
    def test_smoke_retries_connection_refusal(self):
        import importlib.util
        import urllib.error
        from unittest.mock import patch

        spec = importlib.util.spec_from_file_location("pilot_readiness", SCRIPT)
        assert spec is not None and spec.loader is not None
        pilot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pilot)
        with tempfile.TemporaryDirectory() as home:
            pilot.ROOT = Path(home)  # ty: ignore[missing-attribute]
            (pilot.ROOT / "api-key").write_text("test-key")
            with (
                patch.object(
                    pilot,
                    "request",
                    side_effect=[
                        urllib.error.URLError("connection refused"),
                        (401, {}),
                        (401, {}),
                        (200, {"data": []}),
                    ],
                ) as request,
                patch.object(pilot.time, "sleep"),
            ):
                pilot.smoke(None)
            self.assertEqual(request.call_count, 4)


class DevinPilotHTTPTests(unittest.TestCase):
    def test_request_does_not_use_proxy_or_follow_redirects(self):
        import importlib.util
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest.mock import patch

        spec = importlib.util.spec_from_file_location("pilot", SCRIPT)
        assert spec is not None and spec.loader is not None
        pilot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pilot)
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(
                    (self.server.server_port, self.headers.get("Authorization"))  # ty: ignore[missing-attribute]
                )
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{sink.server_port}/stolen"
                )
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format, *args):
                pass

        servers = [ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        target, sink = servers
        for server in servers:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        pilot.URL = f"http://127.0.0.1:{target.server_port}"  # ty: ignore[missing-attribute]
        with patch.dict(
            os.environ,
            {"http_proxy": f"http://127.0.0.1:{sink.server_port}", "no_proxy": ""},
        ):
            status, _ = pilot.request("private-key")
        self.assertEqual(status, 302)
        self.assertEqual(seen, [(target.server_port, "Bearer private-key")])


if __name__ == "__main__":
    unittest.main()
