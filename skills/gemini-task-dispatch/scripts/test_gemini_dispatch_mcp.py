#!/usr/bin/env python3
"""Offline unit tests for gemini_dispatch_mcp.py (Python 3.9+ compatible)."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import gemini_dispatch_mcp as mcp  # noqa: E402


class GeminiDispatchMCPTests(unittest.TestCase):
    def test_initialize_notification_ping_and_tools_list(self) -> None:
        init_resp = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIsNotNone(init_resp)
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "gemini-dispatch")

        self.assertIsNone(mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        ping_resp = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": 2, "result": {}})

        tools_resp = mcp.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tools_by_name = {t["name"]: t for t in tools_resp["result"]["tools"]}
        self.assertEqual(
            set(tools_by_name.keys()),
            {"dispatch", "review_task", "status", "patrol", "rename", "delete", "resolve_mount", "mgmt_relay"},
        )
        disp_props = tools_by_name["dispatch"]["inputSchema"]["properties"]
        self.assertIn("model", disp_props)
        self.assertIn("review_model", disp_props)
        self.assertIn("max_review_rounds", disp_props)
        self.assertIn("keep_review_history", disp_props)

    def test_tools_call_dispatch_review_status_patrol_rename_delete_resolve_mount(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, capture_output=True, text=True, env=None, timeout=60):
            calls.append(list(cmd))
            if "patrol" in cmd:
                return mock.Mock(returncode=10, stdout='{"status":"still_running"}', stderr="")
            if "status" in cmd and "review" not in cmd:
                return mock.Mock(returncode=0, stdout='{"ok":true,"action":"status"}', stderr="")
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout='{"ok":true,"jobs":[]}', stderr="")
            if "review" in cmd:
                return mock.Mock(returncode=0, stdout='{"ok":true,"action":"review","status":"reviewing"}', stderr="")
            return mock.Mock(returncode=0, stdout='{"ok":true}', stderr="")

        with mock.patch.object(mcp.subprocess, "run", side_effect=fake_run):
            r_disp = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "dispatch",
                    "arguments": {
                        "dir": "/tmp/repo",
                        "title": "[进行中][Demo]测试",
                        "prompt": "hello world",
                        "model": "neon",
                        "review_model": "carbon",
                        "max_review_rounds": 3,
                        "keep_review_history": 1,
                        "urgent": True,
                        "require_authorized": True,
                    },
                },
            })
            self.assertFalse(r_disp["result"].get("isError", False))
            disp_cmd = calls[0]
            self.assertIn("--prompt-b64", disp_cmd)
            b64_val = disp_cmd[disp_cmd.index("--prompt-b64") + 1]
            self.assertEqual(base64.b64decode(b64_val).decode("utf-8"), "hello world")
            self.assertEqual(disp_cmd[disp_cmd.index("--model") + 1], "neon")
            self.assertEqual(disp_cmd[disp_cmd.index("--review-model") + 1], "carbon")
            self.assertEqual(disp_cmd[disp_cmd.index("--max-review-rounds") + 1], "3")
            self.assertEqual(disp_cmd[disp_cmd.index("--keep-review-history") + 1], "1")
            self.assertIn("--urgent", disp_cmd)
            self.assertIn("--require-authorized", disp_cmd)

            # Alias dispatch_task also works
            r_disp_alias = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {
                    "name": "dispatch_task",
                    "arguments": {
                        "dir": "/tmp/repo",
                        "title": "[进行中][Demo]别名派发",
                        "prompt": "alias prompt",
                        "model": "carbon",
                    },
                },
            })
            self.assertFalse(r_disp_alias["result"].get("isError", False))
            self.assertEqual(calls[1][calls[1].index("--model") + 1], "carbon")

            # review_task: list, status, submit, rework
            r_rev_list = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 102,
                "method": "tools/call",
                "params": {"name": "review_task", "arguments": {"list_chains": True}},
            })
            self.assertFalse(r_rev_list["result"].get("isError", False))
            self.assertIn("--list", calls[2])

            r_rev_rework = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 103,
                "method": "tools/call",
                "params": {
                    "name": "review_task",
                    "arguments": {
                        "chain_id": "rc_123",
                        "phase": "rework",
                        "current_match_title": "[进行中][Review][Demo]测试 (R1)",
                        "feedback": "Fix null check on line 42",
                        "summary": "null check missing",
                        "delay_sec": 5.0,
                    },
                },
            })
            self.assertFalse(r_rev_rework["result"].get("isError", False))
            rev_cmd = calls[3]
            self.assertEqual(rev_cmd[rev_cmd.index("--chain-id") + 1], "rc_123")
            self.assertEqual(rev_cmd[rev_cmd.index("--phase") + 1], "rework")
            self.assertEqual(rev_cmd[rev_cmd.index("--feedback") + 1], "Fix null check on line 42")

            r_status = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "status", "arguments": {"include_jobs": True, "all_jobs": True}},
            })
            self.assertFalse(r_status["result"].get("isError", False))
            self.assertIn('"status"', r_status["result"]["content"][0]["text"])

            r_patrol = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "patrol", "arguments": {"no_ui": True}},
            })
            self.assertFalse(r_patrol["result"].get("isError", False))
            self.assertIn("still_running", r_patrol["result"]["content"][0]["text"])

            r_rename = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "rename", "arguments": {"conversation_id": "c_1", "title": "[已完成][Demo]测试", "close_tracker": True}},
            })
            self.assertFalse(r_rename["result"].get("isError", False))

            r_del = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {"name": "delete", "arguments": {"prefixes": ["[已完成][Demo]"]}},
            })
            self.assertFalse(r_del["result"].get("isError", False))

            r_rm = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {"name": "resolve_mount", "arguments": {"dir": "/tmp/repo"}},
            })
            self.assertFalse(r_rm["result"].get("isError", False))

            r_mr_list = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 16,
                "method": "tools/call",
                "params": {"name": "mgmt_relay", "arguments": {"action": "list", "no_ui": True}},
            })
            self.assertFalse(r_mr_list["result"].get("isError", False))
            self.assertIn("mgmt-relay", calls[-1])
            self.assertIn("--no-ui", calls[-1])

            r_mr_trig = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 17,
                "method": "tools/call",
                "params": {"name": "mgmt_relay", "arguments": {"action": "trigger", "conv_id": "c_mgmt1", "title": "[管理] BitDance"}},
            })
            self.assertFalse(r_mr_trig["result"].get("isError", False))
            self.assertEqual(calls[-1][calls[-1].index("--conv-id") + 1], "c_mgmt1")
            self.assertEqual(calls[-1][calls[-1].index("--source") + 1], "mcp")

            r_mr_commit = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 18,
                "method": "tools/call",
                "params": {
                    "name": "mgmt_relay",
                    "arguments": {
                        "action": "commit",
                        "slug": "bitdance",
                        "conv_id": "c_mgmt1",
                        "title": "[管理] BitDance",
                        "allow_missing_schedules": True,
                    },
                },
            })
            self.assertFalse(r_mr_commit["result"].get("isError", False))
            self.assertIn("commit", calls[-1])
            self.assertIn("--allow-missing-schedules", calls[-1])

            r_mr_mark = mcp.handle_request({
                "jsonrpc": "2.0",
                "id": 19,
                "method": "tools/call",
                "params": {
                    "name": "mgmt_relay",
                    "arguments": {
                        "action": "mark-schedules-migrated",
                        "slug": "bitdance",
                        "generation": 2,
                        "mappings": ["s_old=s_new"],
                    },
                },
            })
            self.assertFalse(r_mr_mark["result"].get("isError", False))
            self.assertIn("mark-schedules-migrated", calls[-1])
            self.assertEqual(calls[-1][calls[-1].index("--generation") + 1], "2")
            self.assertEqual(calls[-1][calls[-1].index("--mapping") + 1], "s_old=s_new")

    def test_unknown_tool_missing_arg_and_subprocess_env(self) -> None:
        unk = mcp.handle_request({"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "nope", "arguments": {}}})
        self.assertEqual(unk["error"]["code"], -32601)

        miss = mcp.handle_request({"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": "/tmp"}}})
        self.assertTrue(miss["result"]["isError"])

        miss_rev = mcp.handle_request({"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {"name": "review_task", "arguments": {"phase": "status"}}})
        self.assertTrue(miss_rev["result"]["isError"])

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            env = mcp._subprocess_env()
            self.assertIn("/opt/homebrew/bin", env["PATH"].split(":"))
            self.assertIn(str(Path.home() / ".local" / "bin"), env["PATH"].split(":"))

    def test_main_handles_invalid_json_and_stdio_stream(self) -> None:
        stdin_data = "\n{bad json\n" + json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}) + "\n"
        out_buf = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_data)), mock.patch.object(sys, "stdout", out_buf):
            rc = mcp.main()
        self.assertEqual(rc, 0)
        lines = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 99, "result": {}})

    def test_live_stdio_handshake_subprocess(self) -> None:
        reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "gemini_dispatch_mcp.py")],
            input=reqs,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        resps = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(resps), 2)
        self.assertEqual(resps[0]["result"]["serverInfo"]["name"], "gemini-dispatch")
        self.assertEqual(len(resps[1]["result"]["tools"]), 8)


if __name__ == "__main__":
    unittest.main()
