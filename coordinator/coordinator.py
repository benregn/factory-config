#!/usr/bin/env python3
"""Pre-package-layout compatibility shim. systemd units rendered before the
factory-package refactor execute `python3 coordinator/coordinator.py ...`;
this re-execs the real module entry point so those units keep working across
the deploy. shortcut: delete once bootstrap-control.sh has re-rendered the
control VM's units (`-m factory.control.coordinator` is canonical)."""

import os
import sys
from pathlib import Path

os.execvpe(
    sys.executable,
    [sys.executable, "-u", "-m", "factory.control.coordinator", *sys.argv[1:]],
    {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
)
