#!/usr/bin/env python3
"""Root unittest entrypoint delegating to skills/gemini-task-dispatch/scripts/test_gemini_dispatch_queue.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "gemini-task-dispatch" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from test_gemini_dispatch_queue import *  # noqa: E402,F401,F403

if __name__ == "__main__":
    unittest.main()
