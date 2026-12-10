#!/usr/bin/env python3
"""Root unittest entrypoint delegating to skills/gemini-task-dispatch/scripts/test_gemini_dispatch_queue.py.

Includes regression coverage for:
  - ArgparsePy314HelpRegressionTests: walks build_parser() root + subparsers and validates formatter._expand_help(action)
  - DynamicRuntimeConfigTests: validates DEFAULT_MAX_OPEN=7, <state_dir>/queue-config.json max_open overrides, --ignore-runtime-config, and `config` subcommand
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "gemini-task-dispatch" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from test_gemini_dispatch_queue import (  # noqa: E402,F401
    ArgparsePy314HelpRegressionTests,
    DynamicRuntimeConfigTests,
    assert_all_parser_actions_expand_help,
)
from test_gemini_dispatch_queue import *  # noqa: E402,F401,F403

if __name__ == "__main__":
    unittest.main()
