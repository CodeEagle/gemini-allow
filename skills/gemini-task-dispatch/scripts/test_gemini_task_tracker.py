#!/usr/bin/env python3
"""Unit tests for gemini_task_tracker.py and its integration with gemini_dispatch_guard.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
TRACKER_PATH = SCRIPT_DIR / "gemini_task_tracker.py"
GUARD_PATH = SCRIPT_DIR / "gemini_dispatch_guard.py"


class GeminiTaskTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gemini-task-tracker-test-")
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.stop_file = self.root / "gemini-allow.STOP"
        self.log_file = self.root / "gemini-allow.log"
        self.env = os.environ.copy()
        self.env.update(
            {
                "GEMINI_DISPATCH_STATE_DIR": str(self.state_dir),
                "GEMINI_ALLOW_STOP_FILE": str(self.stop_file),
                "GEMINI_ALLOW_LOG_FILE": str(self.log_file),
                "GEMINI_ALLOW_CHECK_PROC": "0",
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_fixture(self, name: str, payload: dict) -> Path:
        path = self.root / f"{name}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def run_cli(self, script: Path, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, str(script), *args],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        data = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
        return proc.returncode, data

    def test_register_upsert_and_list(self) -> None:
        rc, reg1 = self.run_cli(
            TRACKER_PATH,
            "register",
            "--conversation-id",
            "c_abc123",
            "--title",
            "[进行中][Demo]首轮派发",
            "--owner",
            "owner-1",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(reg1["task"]["id"], "c_abc123")
        self.assertFalse(reg1["task"]["closed"])

        # Upsert with branch and updated title
        rc, reg2 = self.run_cli(
            TRACKER_PATH,
            "register",
            "--conversation-id",
            "c_abc123",
            "--title",
            "[进行中][Demo]补充分支",
            "--branch",
            "feat/test",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(reg2["task"]["branch"], "feat/test")

        rc, listed = self.run_cli(TRACKER_PATH, "list")
        self.assertEqual(rc, 0)
        self.assertEqual(listed["open_count"], 1)
        self.assertFalse(listed["all_terminal"])
        self.assertEqual(listed["tasks"][0]["title"], "[进行中][Demo]补充分支")

    def test_close_rejects_non_terminal_statuses(self) -> None:
        self.run_cli(
            TRACKER_PATH,
            "register",
            "--conversation-id",
            "c_nonterm",
            "--title",
            "[进行中][Demo]不能直接关闭",
        )
        for bad_status in ("待开始", "进行中", "未知"):
            rc, res = self.run_cli(TRACKER_PATH, "close", "--id", "c_nonterm", "--status", bad_status)
            self.assertEqual(rc, 2)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "non_terminal_status")

        rc, listed = self.run_cli(TRACKER_PATH, "list")
        self.assertEqual(rc, 0)
        self.assertEqual(listed["open_count"], 1)

    def test_close_verify_sidebar_gates_on_ui_and_terminal_title(self) -> None:
        self.run_cli(
            TRACKER_PATH,
            "register",
            "--conversation-id",
            "c_gate1",
            "--title",
            "[进行中][Demo]门禁校验",
        )

        # Case 1: still In progress in sidebar -> rejected
        f_running = self.write_fixture(
            "running",
            {
                "pid": 1,
                "window_id": 2,
                "tree_markdown": '      - [26] AXButton ([进行中][Demo]门禁校验, In progress) [id=sidebar.conversation.c_gate1 actions=[press]]',
            },
        )
        rc, res = self.run_cli(
            TRACKER_PATH,
            "close",
            "--id",
            "c_gate1",
            "--status",
            "已完成",
            "--verify-sidebar",
            "--fixture",
            str(f_running),
        )
        self.assertEqual(rc, 2)
        self.assertEqual(res["error"], "task_still_in_progress")

        # Case 2: finished turn, but title still [进行中] -> rejected
        f_not_renamed = self.write_fixture(
            "not_renamed",
            {
                "pid": 1,
                "window_id": 2,
                "tree_markdown": '      - [26] AXButton ([进行中][Demo]门禁校验, Ready) [id=sidebar.conversation.c_gate1 actions=[press]]',
            },
        )
        rc, res = self.run_cli(
            TRACKER_PATH,
            "close",
            "--id",
            "c_gate1",
            "--status",
            "已完成",
            "--verify-sidebar",
            "--fixture",
            str(f_not_renamed),
        )
        self.assertEqual(rc, 2)
        self.assertEqual(res["error"], "sidebar_title_not_terminal")

        # Case 3: each allowed terminal status succeeds when sidebar matches
        for idx, terminal in enumerate(("已完成", "已完结", "已废弃", "阻塞")):
            cid = f"c_term_{idx}"
            self.run_cli(TRACKER_PATH, "register", "--conversation-id", cid, "--title", f"[进行中][Demo]T{idx}")
            f_done = self.write_fixture(
                f"done_{idx}",
                {
                    "pid": 1,
                    "window_id": 2,
                    "tree_markdown": f'      - [26] AXButton ([{terminal}][Demo]T{idx}) [id=sidebar.conversation.{cid} actions=[press]]',
                },
            )
            rc, closed = self.run_cli(
                TRACKER_PATH,
                "close",
                "--id",
                cid,
                "--status",
                terminal,
                "--summary",
                f"done-{terminal}",
                "--verify-sidebar",
                "--fixture",
                str(f_done),
            )
            self.assertEqual(rc, 0, closed)
            self.assertTrue(closed["ok"])
            self.assertEqual(closed["status"], terminal)

    def test_patrol_classifications_and_screen_lock(self) -> None:
        self.run_cli(TRACKER_PATH, "register", "--conversation-id", "c_run", "--title", "[进行中][Demo]执行中")
        f_run = self.write_fixture(
            "patrol_run",
            {
                "pid": 1,
                "window_id": 2,
                "tree_markdown": "\n".join(
                    [
                        '      - [25] AXButton ([进行中][Demo]执行中，进行中) [id=sidebar.conversation.c_run actions=[press]]',
                        '      - [26] AXButton ([进行中][Other]未登记活跃任务, In progress) [id=sidebar.conversation.c_other actions=[press]]',
                    ]
                ),
            },
        )
        rc, patrol1 = self.run_cli(TRACKER_PATH, "patrol", "--fixture", str(f_run))
        self.assertEqual(rc, 10)
        self.assertEqual(patrol1["open_count"], 1)
        self.assertEqual(patrol1["actionable_count"], 0)
        self.assertEqual(patrol1["open_tasks"][0]["patrol_action"], "still_running")
        self.assertEqual(len(patrol1["untracked_active"]), 1)
        self.assertEqual(patrol1["untracked_active"][0]["conversation_id"], "c_other")

        # Turn finished -> actionable exit 20
        f_finished = self.write_fixture(
            "patrol_fin",
            {
                "pid": 1,
                "window_id": 2,
                "tree_markdown": '      - [25] AXButton ([进行中][Demo]执行中) [id=sidebar.conversation.c_run actions=[press]]',
            },
        )
        rc, patrol2 = self.run_cli(TRACKER_PATH, "patrol", "--fixture", str(f_finished))
        self.assertEqual(rc, 20)
        self.assertEqual(patrol2["actionable_tasks"][0]["patrol_action"], "turn_finished_needs_review")

        # Screen locked -> exit 30 without mutating/closing tasks
        f_locked = self.write_fixture(
            "patrol_locked",
            {
                "degraded": True,
                "degraded_reason": "screen_locked: display asleep",
            },
        )
        rc, patrol3 = self.run_cli(TRACKER_PATH, "patrol", "--fixture", str(f_locked))
        self.assertEqual(rc, 30)
        self.assertEqual(patrol3["state"], "screen_locked")
        self.assertEqual(patrol3["open_count"], 1)

        # Close and verify patrol returns exit 0 (all_terminal)
        rc, _ = self.run_cli(TRACKER_PATH, "close", "--id", "c_run", "--status", "已完结")
        self.assertEqual(rc, 0)
        rc, patrol4 = self.run_cli(TRACKER_PATH, "patrol", "--fixture", str(f_finished))
        self.assertEqual(rc, 0)
        self.assertTrue(patrol4["all_terminal"])
        self.assertEqual(patrol4["open_count"], 0)

    def test_dispatch_guard_end_registers_tracked_task_and_resumes_allow(self) -> None:
        _, begin = self.run_cli(
            GUARD_PATH,
            "begin",
            "--id",
            "dsp-1",
            "--title",
            "[进行中][TryFun]联调任务",
            "--owner",
            "conv-parent",
            "--wait-pause",
            "0",
        )
        self.assertTrue(begin["paused"])
        self.assertTrue(self.stop_file.exists())

        rc, end = self.run_cli(
            GUARD_PATH,
            "end",
            "--id",
            "dsp-1",
            "--conversation-id",
            "c_guard_track_1",
            "--worktree",
            str(self.root),
            "--branch",
            "codex/test-branch",
        )
        self.assertEqual(rc, 0)
        self.assertTrue(end["resumed"])
        self.assertFalse(self.stop_file.exists())
        self.assertEqual(end["tracked_task"]["conversation_id"], "c_guard_track_1")
        self.assertEqual(end["tracked_task"]["title"], "[进行中][TryFun]联调任务")
        self.assertEqual(end["tracked_task"]["owner"], "conv-parent")

        rc, tasks = self.run_cli(GUARD_PATH, "tasks")
        self.assertEqual(rc, 0)
        self.assertEqual(tasks["open_count"], 1)
        self.assertEqual(tasks["tasks"][0]["id"], "c_guard_track_1")

    def test_close_with_quota_summary_auto_blocks_subsequent_quota_check(self) -> None:
        self.run_cli(
            TRACKER_PATH,
            "register",
            "--conversation-id",
            "c_quota_1",
            "--title",
            "[进行中][Demo]额度测试",
        )
        rc, closed = self.run_cli(
            TRACKER_PATH,
            "close",
            "--id",
            "c_quota_1",
            "--status",
            "已废弃",
            "--summary",
            "Gemini.app 额度耗尽，切回 agy 本地执行",
        )
        self.assertEqual(rc, 0, closed)

        rc, qcheck = self.run_cli(GUARD_PATH, "quota-check")
        self.assertEqual(rc, 40)
        self.assertFalse(qcheck["available"])
        self.assertEqual(qcheck["source"], "quota_state")

        # After quota-clear, old ledger closure before cleared_at must not re-block
        rc, _ = self.run_cli(GUARD_PATH, "quota-clear")
        self.assertEqual(rc, 0)
        rc, qcheck2 = self.run_cli(GUARD_PATH, "quota-check")
        self.assertEqual(rc, 0)
        self.assertTrue(qcheck2["available"])

    def test_register_rejects_mgmt_title_and_patrol_excludes_mgmt(self) -> None:
        import argparse
        from unittest import mock

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        with mock.patch.dict(os.environ, self.env):
            with self.assertRaises(ValueError):
                tracker.register_task_entry(conversation_id="c_mgmt_1", title="[管理] Gemini Allow")

            probe = {
                "ok": True,
                "pid": 1234,
                "window_id": 1,
                "rows": {
                    "c_mgmt_1": {
                        "conversation_id": "c_mgmt_1",
                        "title": "[管理] Gemini Allow",
                        "title_status": None,
                        "ui_state": "in_progress",
                    },
                    "c_real_1": {
                        "conversation_id": "c_real_1",
                        "title": "[进行中][Demo]真实任务",
                        "title_status": "进行中",
                        "ui_state": "in_progress",
                    },
                },
            }
            with mock.patch.object(tracker, "probe_sidebar", return_value=probe):
                code, payload = tracker.cmd_patrol(argparse.Namespace(fixture=None))
            self.assertEqual(code, tracker.EXIT_ALL_TERMINAL)
            untracked_ids = [r["conversation_id"] for r in payload["untracked_active"]]
            self.assertNotIn("c_mgmt_1", untracked_ids)
            self.assertIn("c_real_1", untracked_ids)


if __name__ == "__main__":
    unittest.main()
