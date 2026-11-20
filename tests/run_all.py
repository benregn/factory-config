#!/usr/bin/env python3
"""Run every unittest discovery root in isolation, from any working directory."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    failed = []
    for suite in ("tests", "dashboard", "coordinator"):
        print(f"\n=== {suite} ===", flush=True)
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", suite, "-q"],
            cwd=ROOT,
        )
        if result.returncode:
            failed.append(suite)
    if failed:
        print(f"Failed suites: {', '.join(failed)}", file=sys.stderr)
        return 1
    print("All suites passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
