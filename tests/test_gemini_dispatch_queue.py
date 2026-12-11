#!/usr/bin/env python3
"""Root unittest entrypoint delegating to skills/gemini-task-dispatch/scripts/test_gemini_dispatch_queue.py.

Includes regression coverage for:
  - ArgparsePy314HelpRegressionTests: walks build_parser() root + subparsers and validates formatter._expand_help(action)
  - DynamicRuntimeConfigTests: validates DEFAULT_MAX_OPEN=7, <state_dir>/queue-config.json max_open overrides, --ignore-runtime-config, and `config` subcommand
  - NSOpenPanelTruncationAndSecondaryWindowTests: validates shallow PathTextField/OKButton scans (no blind Return), layer-101 popup_win NSOpenPanel reopen, lingering layer=0 Open panel cleanup & popup filter, and GEMINI_QUEUE_TRY_NEW_WINDOW + automatic secondary-window escape on primary user draft
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "gemini-task-dispatch" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_SCRIPTS_TEST_PATH = SCRIPTS_DIR / "test_gemini_dispatch_queue.py"
_SPEC = importlib.util.spec_from_file_location("_scripts_test_gemini_dispatch_queue", _SCRIPTS_TEST_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise ImportError(f"Unable to load {_SCRIPTS_TEST_PATH}")
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MOD
_SPEC.loader.exec_module(_MOD)

ArgparsePy314HelpRegressionTests = _MOD.ArgparsePy314HelpRegressionTests
CuaDaemonAutowakeTests = _MOD.CuaDaemonAutowakeTests
DynamicRuntimeConfigTests = _MOD.DynamicRuntimeConfigTests
NSOpenPanelTruncationAndSecondaryWindowTests = _MOD.NSOpenPanelTruncationAndSecondaryWindowTests
ParseTests = _MOD.ParseTests
QueueTests = _MOD.QueueTests
assert_all_parser_actions_expand_help = _MOD.assert_all_parser_actions_expand_help

globals().update(
    {
        k: v
        for k, v in vars(_MOD).items()
        if isinstance(v, type) and issubclass(v, unittest.TestCase) and v is not unittest.TestCase
    }
)

if __name__ == "__main__":
    unittest.main()
