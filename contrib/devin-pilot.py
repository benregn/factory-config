#!/usr/bin/env python3
"""Install and probe an isolated, loopback-only Devin proxy pilot on a worker."""

import argparse
import hashlib
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path.home() / ".local/state/factory/devin-proxy-pilot"
UNIT = Path.home() / ".config/systemd/user/devin-proxy-pilot.service"
URL = "http://127.0.0.1:18991"


def init(devin, proxy):
    if ROOT.exists() or UNIT.exists():
        raise SystemExit(
            "Pilot directory or service already exists; refusing to overwrite it."
        )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 18991))
    os.umask(0o077)
    ROOT.mkdir(parents=True, mode=0o700)
    shutil.copytree(devin, ROOT / "devin")
    shutil.copy2(proxy, ROOT / "devin-2api")
    shutil.copy2(__file__, ROOT / "pilot.py")
    token = "pilot-" + secrets.token_hex(32)
    (ROOT / "api-key").write_text(token + "\n")
    password = secrets.token_hex(32)
    (ROOT / "config.yaml").write_text(f'''server:
  listen: "127.0.0.1:18991"
  max_concurrency: 2
debug:
  enabled: false
  quota_interval_minutes: 0
  pprof_listen: ""
devin:
  base_url: "https://server.codeium.com"
  model: "swe-2-max"
  warm_prefix_enabled: false
  accounts:
    - name: "pilot"
      credentials_file: "{ROOT}/xdg-data/devin/credentials.toml"
dashboard:
  password: "{password}"
''')
    (ROOT / "xdg-data").mkdir(mode=0o700)
    state = ROOT / "state"
    state.mkdir(mode=0o700)
    hashed = hashlib.sha256(token.encode()).hexdigest()
    seed = {
        "next_id": 2,
        "tokens": [
            {
                "id": 1,
                "token": hashed,
                "description": "factory pilot",
                "is_active": True,
                "max_concurrency": 2,
                "max_rpm": 10,
            }
        ],
    }
    (state / "auth_tokens.json").write_text(json.dumps(seed))
    UNIT.parent.mkdir(parents=True, exist_ok=True)
    UNIT.write_text("""[Unit]
Description=Isolated Devin proxy pilot
After=network-online.target
[Service]
Type=simple
UMask=0077
NoNewPrivileges=true
UnsetEnvironment=DEVIN2API_REUSEPORT DEVIN2API_HANDOFF DEVIN2API_MANAGED
ExecStart=/usr/bin/python3 %h/.local/state/factory/devin-proxy-pilot/pilot.py serve
Restart=on-failure
RestartSec=5
TimeoutStopSec=660
[Install]
WantedBy=default.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", UNIT.name], check=True)
    for _ in range(50):
        try:
            active = (
                subprocess.run(
                    ["systemctl", "--user", "is-active", "--quiet", UNIT.name],
                    check=False,
                ).returncode
                == 0
            )
            if (
                active
                and request()[0] == 401
                and request("invalid-pilot-key")[0] == 401
            ):
                print("Pilot installed and rejects unauthenticated requests.")
                return
        except (
            OSError,
            ValueError,
        ):
            pass
        time.sleep(0.2)
    raise SystemExit(
        "Pilot did not become ready; inspect the user service and pilot directory before retrying."
    )


def serve():
    token = (ROOT / "api-key").read_text().strip()
    expected = hashlib.sha256(token.encode()).hexdigest()
    state = ROOT / "state"
    db = state / "devin-2api.db"
    seed_path = state / "auth_tokens.json"
    if seed_path.exists():
        seed = json.loads(seed_path.read_text())
        tokens = seed["tokens"]
        if (
            len(tokens) != 1
            or tokens[0]["token"] != expected
            or not tokens[0]["is_active"]
        ):
            raise SystemExit("Invalid initial token seed; refusing to start.")
    if db.exists():
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
            rows = con.execute("SELECT token, is_active FROM auth_tokens").fetchall()
        if (hashlib.sha256(b"").hexdigest(), 1) in rows or (
            (expected, 1) not in rows and not (seed_path.exists() and not rows)
        ):
            raise SystemExit(
                "Pilot token missing/inactive or anonymous access enabled; refusing to start."
            )
    elif not seed_path.exists():
        raise SystemExit("Pilot token seed missing; refusing to start.")
    os.execv(
        str(ROOT / "devin-2api"),
        [
            str(ROOT / "devin-2api"),
            "-config",
            str(ROOT / "config.yaml"),
            "-state-dir",
            str(state),
        ],
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(key=None, data=None):
    headers = {}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    if data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(
        URL + ("/v1/models" if data is None else "/v1/chat/completions"), data, headers
    )
    try:
        with urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        ).open(req, timeout=180) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def smoke(model):
    key = (ROOT / "api-key").read_text().strip()
    # systemctl reports success before a Type=simple service has bound its port.
    for attempt in range(50):
        try:
            status, _ = request()
            break
        except urllib.error.URLError:
            if attempt == 49:
                raise SystemExit(
                    "Proxy did not become reachable; inspect its user service."
                ) from None
            time.sleep(0.2)
    for candidate in (None, "invalid-pilot-key"):
        if candidate is not None:
            status, _ = request(candidate)
        if status != 401:
            raise SystemExit(
                f"Auth check failed: expected 401, got {status}; stop the pilot."
            )
    print("Unauthenticated and invalid-key requests rejected (401).", flush=True)
    status, body = request(key)
    if status != 200:
        print(f"Authenticated /v1/models returned HTTP {status}: {json.dumps(body)}")
        raise SystemExit(1)
    ids = [item["id"] for item in body.get("data", [])]
    print("Authenticated models:", ", ".join(ids))
    if model:
        status, body = request(
            key,
            {
                "model": model,
                "messages": [
                    {"role": "user", "content": "Reply with exactly: proxy pilot ok"}
                ],
                "max_tokens": 40,
            },
        )
        if status != 200:
            print(f"Chat returned HTTP {status}: {json.dumps(body)}")
            raise SystemExit(1)
        print("Chat response:", body["choices"][0]["message"].get("content"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    install = sub.add_parser("init")
    install.add_argument("--devin-dir", type=Path, required=True)
    install.add_argument("--proxy", type=Path, required=True)
    sub.add_parser("serve")
    probe = sub.add_parser("smoke")
    probe.add_argument("--chat", metavar="MODEL", help="make one billable chat request")
    args = parser.parse_args()
    if args.command == "init":
        init(args.devin_dir, args.proxy)
    elif args.command == "serve":
        serve()
    else:
        smoke(args.chat)
