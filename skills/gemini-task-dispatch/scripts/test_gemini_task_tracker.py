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

    def test_patrol_no_ui_sqlite_and_diag_log_probe(self) -> None:
        import argparse
        import sqlite3
        from unittest import mock

        cache_base = self.root / "GeminiCache"
        user0 = cache_base / "user0"
        logs_dir = self.root / "GeminiLogs"
        user0.mkdir(parents=True)
        logs_dir.mkdir(parents=True)

        db_path = user0 / "ChatInfo2.store"
        now_ts = 1_800_000_500.0
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL)"
        )
        conn.execute(
            "CREATE TABLE ZCHATMESSAGESTOREDMODEL (ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER, ZHASTASKARTIFACTS INTEGER)"
        )
        # Task 1: user turn latest -> still_running
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-run', 'c_db_run', ?)", (now_ts - 5.0,))
        conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('u-run', 3, 1, ?, 120, 0)", (now_ts - 5.0,))
        # Task 2: assistant turn finished > 60s ago -> turn_finished_needs_review
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-fin', 'c_db_fin', ?)", (now_ts - 180.0,))
        conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('u-fin', 6, 0, ?, 940, 1)", (now_ts - 180.0,))
        # Task 3: diagnostic log reports agentModeTask: failed -> needs_attention
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-err', 'c_db_err', ?)", (now_ts - 90.0,))
        conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('u-err', 4, 0, ?, 210, 0)", (now_ts - 90.0,))
        conn.commit()
        conn.close()

        (logs_dir / "diagnostic_20261209.log").write_text(
            "20261209-201000 [main] objectId=/bard-client-sync/c_db_err agentModeTask: failed\n",
            encoding="utf-8",
        )

        self.env["GEMINI_CACHE_BASE"] = str(cache_base)
        self.env["GEMINI_DIAG_LOGS_DIR"] = str(logs_dir)

        self.run_cli(TRACKER_PATH, "register", "--conversation-id", "c_db_run", "--title", "[进行中][Demo]运行中")
        self.run_cli(TRACKER_PATH, "register", "--conversation-id", "c_db_fin", "--title", "[进行中][Demo]已结束回合")
        self.run_cli(TRACKER_PATH, "register", "--conversation-id", "c_db_err", "--title", "[进行中][Demo]流异常")

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        with mock.patch.dict(os.environ, self.env), \
             mock.patch.object(tracker, "run_cua_call", side_effect=AssertionError("UI AX must not be called in --no-ui mode")), \
             mock.patch.object(tracker.time, "time", return_value=now_ts):
            code, payload = tracker.cmd_patrol(argparse.Namespace(fixture=None, no_ui=True))
            self.assertEqual(code, tracker.EXIT_ACTIONABLE)
            self.assertEqual(payload["mode"], "no_ui_sqlite")
            by_cid = {t["conversation_id"]: t for t in payload["open_tasks"]}
            self.assertEqual(by_cid["c_db_run"]["patrol_action"], "still_running")
            self.assertEqual(by_cid["c_db_fin"]["patrol_action"], "turn_finished_needs_review")
            self.assertTrue(by_cid["c_db_fin"]["local_db"]["has_task_artifacts"])
            self.assertEqual(by_cid["c_db_err"]["patrol_action"], "needs_attention")

            rc_l, listed = tracker.cmd_list(argparse.Namespace(all=False))
            self.assertEqual(rc_l, 0)
            self.assertTrue(listed["db_accessible"])
            self.assertEqual(listed["tasks"][0]["local_db"]["max_message_index"], 3)

    def test_patrol_no_ui_auto_reconcile_reclaims_missing_and_stale(self) -> None:
        import argparse
        import sqlite3
        from unittest import mock

        cache_base = self.root / "GeminiCacheRec"
        user0 = cache_base / "user0"
        logs_dir = self.root / "GeminiLogsRec"
        user0.mkdir(parents=True)
        logs_dir.mkdir(parents=True)

        now_ts = 1_800_020_000.0
        db_path = user0 / "ChatInfo2.store"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL)"
        )
        conn.execute(
            "CREATE TABLE ZCHATMESSAGESTOREDMODEL (ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER, ZHASTASKARTIFACTS INTEGER)"
        )
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-live', 'c_live_run', ?)", (now_ts - 5.0,))
        conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('u-live', 2, 1, ?, 100, 0)", (now_ts - 5.0,))
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-stale', 'c_stale_zombie', ?)", (now_ts - 18000.0,))
        conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('u-stale', 4, 0, ?, 200, 0)", (now_ts - 18000.0,))
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-fresh', 'c_fresh_review', ?)", (now_ts - 300.0,))
        conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('u-fresh', 4, 0, ?, 200, 0)", (now_ts - 300.0,))
        conn.commit()
        conn.close()

        self.env["GEMINI_CACHE_BASE"] = str(cache_base)
        self.env["GEMINI_DIAG_LOGS_DIR"] = str(logs_dir)
        self.env["GEMINI_TRACKER_ASSUME_NO_ACTIVE_PROC"] = "1"

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        with mock.patch.dict(os.environ, self.env):
            with mock.patch.object(tracker.time, "time", return_value=now_ts - 18000.0):
                tracker.register_task_entry(conversation_id="c_stale_zombie", title="[进行中][Demo]超时僵尸")
            with mock.patch.object(tracker.time, "time", return_value=now_ts - 300.0):
                tracker.register_task_entry(conversation_id="c_live_run", title="[进行中][Demo]运行中")
                tracker.register_task_entry(conversation_id="c_missing_db", title="[进行中][Demo]DB已删")
                tracker.register_task_entry(conversation_id="c_fresh_review", title="[进行中][Demo]待审阅")

            with mock.patch.object(tracker.time, "time", return_value=now_ts):
                code, payload = tracker.cmd_patrol(
                    argparse.Namespace(fixture=None, no_ui=True, auto_reconcile=True, stale_sec=14400.0)
                )

            self.assertEqual(code, tracker.EXIT_ACTIONABLE)
            self.assertEqual(payload["reconciled_count"], 2)
            rec_by_id = {r["conversation_id"]: r for r in payload["reconciled_tasks"]}
            self.assertEqual(rec_by_id["c_missing_db"]["reason"], "auto-reconcile: missing_from_db")
            self.assertEqual(rec_by_id["c_stale_zombie"]["reason"], "auto-reconcile: stale_no_active_process")
            open_ids = {t["conversation_id"] for t in payload["open_tasks"]}
            self.assertEqual(open_ids, {"c_live_run", "c_fresh_review"})

    def test_patrol_ui_auto_reconcile_reclaims_terminal_and_missing(self) -> None:
        import argparse
        from unittest import mock

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        with mock.patch.dict(os.environ, self.env):
            tracker.register_task_entry(conversation_id="c_ui_term", title="[进行中][Demo]终态")
            tracker.register_task_entry(conversation_id="c_ui_missing", title="[进行中][Demo]侧栏已删")
            tracker.register_task_entry(conversation_id="c_ui_run", title="[进行中][Demo]活跃")

            probe = {
                "ok": True,
                "pid": 123,
                "window_id": 1,
                "rows": {
                    "c_ui_term": {
                        "conversation_id": "c_ui_term",
                        "title": "[已完成][Demo]终态",
                        "title_status": "已完成",
                        "ui_state": "idle",
                    },
                    "c_ui_run": {
                        "conversation_id": "c_ui_run",
                        "title": "[进行中][Demo]活跃",
                        "title_status": "进行中",
                        "ui_state": "in_progress",
                    },
                },
            }
            with mock.patch.object(tracker, "probe_sidebar", return_value=probe), \
                 mock.patch.object(tracker, "probe_local_db_and_logs", return_value={"accessible": False, "records": {}}):
                code, payload = tracker.cmd_patrol(
                    argparse.Namespace(fixture=None, no_ui=False, auto_reconcile=True, stale_sec=14400.0)
                )

            self.assertEqual(code, tracker.EXIT_STILL_RUNNING)
            self.assertEqual(payload["reconciled_count"], 2)
            rec_by_id = {r["conversation_id"]: r for r in payload["reconciled_tasks"]}
            self.assertEqual(rec_by_id["c_ui_term"]["status"], "已完成")
            self.assertEqual(rec_by_id["c_ui_missing"]["status"], "已废弃")
            self.assertEqual([t["conversation_id"] for t in payload["open_tasks"]], ["c_ui_run"])

    def test_probe_sidebar_prefers_native_gemini_allow_without_cua(self) -> None:
        from unittest import mock

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        fake_stdout = json.dumps({
            "ok": True,
            "pid": 999,
            "count": 1,
            "rows": [
                {
                    "id": "sidebar.conversation.c_nat_1",
                    "conversation_id": "c_nat_1",
                    "raw_label": "[进行中][Demo]原生读取, In progress",
                    "title": "[进行中][Demo]原生读取",
                    "selected": True,
                }
            ],
        })
        with mock.patch.dict(os.environ, self.env), \
             mock.patch.object(tracker, "_resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
             mock.patch.object(tracker.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=fake_stdout, stderr="")), \
             mock.patch.object(tracker, "run_cua_call", side_effect=AssertionError("cua-driver must not be called")):
            res = tracker.probe_sidebar()
        self.assertTrue(res["ok"])
        self.assertIn("c_nat_1", res["rows"])
        self.assertEqual(res["rows"]["c_nat_1"]["ui_state"], "in_progress")

    def test_probe_sidebar_does_not_fallback_to_cua_on_not_running_or_no_window(self) -> None:
        from unittest import mock

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        for code, expected_state in (
            ("gemini_not_running", "gemini_not_running"),
            ("no_chat_window", "gemini_not_running"),
            ("accessibility_not_trusted", "ax_unavailable"),
        ):
            fake_stdout = json.dumps({"ok": False, "code": code, "error": f"err-{code}"})
            with mock.patch.dict(os.environ, self.env), \
                 mock.patch.object(tracker, "_resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                 mock.patch.object(tracker.subprocess, "run", return_value=mock.Mock(returncode=2, stdout=fake_stdout, stderr="")), \
                 mock.patch.object(tracker, "run_cua_call", side_effect=AssertionError("cua-driver must not be called")):
                res = tracker.probe_sidebar()
            self.assertFalse(res["ok"])
            self.assertEqual(res["state"], expected_state)
            self.assertEqual(res["reason"], code)


class LockKeyAndStaleReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {
            "GEMINI_DISPATCH_STATE_DIR": self.tmp.name,
            "GEMINI_TASK_STATE_DIR": self.tmp.name,
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_register_persists_lock_key_and_allow_concurrent_dir(self) -> None:
        from unittest import mock
        import gemini_task_tracker as tracker

        with mock.patch.dict(os.environ, self.env):
            entry = tracker.register_task_entry(
                conversation_id="c_lock_test_1",
                title="[进行中][TryJoy]并发子工作树",
                worktree="/Volumes/ORICO/Development/TryJoy.c/TryJoyMono",
                branch="feat/a",
                owner="test",
                lock_key="/Volumes/ORICO/Development/TryJoy.c/TryJoyMono/.codex-worktrees/wt-a",
                allow_concurrent_dir=True,
            )
            self.assertEqual(
                entry["lock_key"],
                "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono/.codex-worktrees/wt-a",
            )
            self.assertTrue(entry["allow_concurrent_dir"])
            paths = tracker.get_paths()
            ledger = tracker.load_ledger(paths["ledger_file"])
            self.assertEqual(ledger["tasks"][0]["lock_key"], entry["lock_key"])
            self.assertTrue(ledger["tasks"][0]["allow_concurrent_dir"])

    def test_probe_local_db_reads_ztitle_for_db_title_terminal_reconcile(self) -> None:
        import argparse
        import sqlite3
        import time
        from unittest import mock
        import gemini_task_tracker as tracker

        cache_base = Path(self.tmp.name) / "cache"
        u0 = cache_base / "user0"
        u0.mkdir(parents=True, exist_ok=True)
        logs_dir = Path(self.tmp.name) / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(u0 / "ChatInfo2.store")
        conn.execute(
            "CREATE TABLE ZCHATINFOSTOREDMODEL "
            "(ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL, ZTITLE TEXT)"
        )
        conn.execute(
            "CREATE TABLE ZCHATMESSAGESTOREDMODEL "
            "(ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER, ZHASTASKARTIFACTS INTEGER)"
        )
        now_cd = time.time() - 978307200.0
        conn.execute(
            "INSERT INTO ZCHATINFOSTOREDMODEL VALUES (?, ?, ?, ?)",
            ("c_db_title_1", "r_db_title_1", now_cd, "[已完成][Demo]数据库终态标题"),
        )
        conn.execute(
            "INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES (?, ?, ?, ?, ?, ?)",
            ("c_db_title_1", 2, 0, now_cd, 512, 0),
        )
        conn.commit()
        conn.close()

        env = dict(self.env)
        env["GEMINI_CACHE_BASE"] = str(cache_base)
        env["GEMINI_DIAG_LOGS_DIR"] = str(logs_dir)
        with mock.patch.dict(os.environ, env):
            tracker.register_task_entry(
                conversation_id="c_db_title_1",
                title="[进行中][Demo]数据库终态标题",
                worktree="/tmp/demo",
                owner="test",
            )
            rc, res = tracker.cmd_patrol(
                argparse.Namespace(
                    fixture=None,
                    no_ui=True,
                    auto_reconcile=True,
                    stale_sec=14400.0,
                )
            )
        self.assertEqual(rc, 0, res)
        reconciled = res.get("reconciled_tasks") or []
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["conversation_id"], "c_db_title_1")
        self.assertEqual(reconciled[0]["status"], "已完成")
        self.assertIn("db_title_terminal", reconciled[0].get("reason", ""))

    def test_sync_task_board_aggregates_all_sources_and_isolates_mirror(self):
        from unittest import mock
        import gemini_task_tracker as tracker

        state_dir = Path(self.tmp.name)
        (state_dir / "dispatch-queue" / "pending").mkdir(parents=True, exist_ok=True)
        (state_dir / "dispatch-queue" / "failed").mkdir(parents=True, exist_ok=True)
        (state_dir / "review-chains").mkdir(parents=True, exist_ok=True)

        ledger = {
            "version": 1,
            "tasks": [
                {
                    "id": "c_run_1",
                    "conversation_id": "c_run_1",
                    "title": "[进行中][gemini-allow]开发任务看板",
                    "status": "进行中",
                    "closed": False,
                    "worktree": "/Users/lincoln.law/tasks/gemini-allow-task-board",
                    "branch": "feat/local-task-board",
                    "updated_at": 1798160000.0,
                },
                {
                    "id": "c_done_old",
                    "conversation_id": "c_done_old",
                    "title": "[已完成][TryJoy]旧已完成任务",
                    "status": "已完成",
                    "closed": True,
                    "worktree": "/tmp/wt_old",
                    "updated_at": 1798100000.0,
                },
                {
                    "id": "c_done_new",
                    "conversation_id": "c_done_new",
                    "title": "[已完结][TryJoy]新已完结任务",
                    "status": "已完结",
                    "closed": True,
                    "worktree": "/tmp/wt_new",
                    "updated_at": 1798150000.0,
                },
                {
                    "id": "c_blk_1",
                    "conversation_id": "c_blk_1",
                    "title": "[阻塞][Pocket]等待外部密钥",
                    "status": "阻塞",
                    "closed": False,
                    "worktree": "/tmp/wt_blk",
                    "updated_at": 1798140000.0,
                },
                {
                    "id": "c_dep_1",
                    "conversation_id": "c_dep_1",
                    "title": "[已废弃][Demo]已废弃实验",
                    "status": "已废弃",
                    "closed": True,
                    "worktree": "/tmp/wt_dep",
                    "updated_at": 1798120000.0,
                },
            ],
        }
        (state_dir / "gemini-dispatched-tasks.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        (state_dir / "dispatch-queue" / "pending" / "q_disp_1.json").write_text(
            json.dumps(
                {
                    "id": "q_disp_1",
                    "kind": "dispatch",
                    "title": "[进行中][gemini-allow]排队业务任务",
                    "dir": "/tmp/wt_q1",
                    "priority": 10,
                    "created_at": 1798161000.0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (state_dir / "dispatch-queue" / "pending" / "q_ren_1.json").write_text(
            json.dumps(
                {
                    "id": "q_ren_1",
                    "kind": "rename",
                    "title": "[已完成][Demo]后台改名",
                    "created_at": 1798161010.0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (state_dir / "dispatch-queue" / "pending" / "q_del_1.json").write_text(
            json.dumps(
                {
                    "id": "q_del_1",
                    "kind": "delete",
                    "match_title": "[已废弃][Demo]后台删除",
                    "created_at": 1798161020.0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # Corrupted pending file must not crash aggregation
        (state_dir / "dispatch-queue" / "pending" / "q_broken.json").write_text(
            "{not valid json", encoding="utf-8"
        )

        (state_dir / "dispatch-queue" / "failed" / "q_fail_1.json").write_text(
            json.dumps(
                {
                    "id": "q_fail_1",
                    "kind": "dispatch",
                    "title": "[进行中][Demo]派发失败项",
                    "dir": "/tmp/wt_fail",
                    "failure": "timeout waiting for focus",
                    "finished_at": 1798160500.0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (state_dir / "dispatch-queue" / "failed" / "q_fail_broken.json").write_text(
            "[]", encoding="utf-8"
        )

        (state_dir / "review-chains" / "rc_active_1.json").write_text(
            json.dumps(
                {
                    "chain_id": "rc_active_1",
                    "status": "reviewing",
                    "round": 2,
                    "max_review_rounds": 3,
                    "project": "gemini-allow",
                    "base_title": "本地任务看板",
                    "dir": "/Users/lincoln.law/tasks/gemini-allow-task-board",
                    "branch": "feat/local-task-board",
                    "updated_at": 1798162000.0,
                    "rounds": [
                        {"round": 1, "phase": "rework", "summary": "R1 需补单测"},
                        {"round": 2, "phase": "submit", "summary": "R2 单测全绿送审"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (state_dir / "review-chains" / "rc_approved_1.json").write_text(
            json.dumps(
                {
                    "chain_id": "rc_approved_1",
                    "status": "approved",
                    "round": 1,
                    "max_review_rounds": 3,
                    "project": "TryJoy",
                    "base_title": "音频模块验收",
                    "dir": "/tmp/wt_audio",
                    "branch": "feat/audio-ok",
                    "updated_at": 1798155000.0,
                    "rounds": [{"round": 1, "phase": "approve", "summary": "CARBON R1 一次过审"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        env = dict(self.env)
        env.pop("GEMINI_TASK_BOARD_MIRROR", None)
        with mock.patch.dict(os.environ, env, clear=True):
            res = tracker.sync_task_board(state_dir)

        self.assertTrue(res["ok"])
        md_path = state_dir / "TASKS.md"
        js_path = state_dir / "tasks-board.json"
        self.assertTrue(md_path.exists())
        self.assertTrue(js_path.exists())
        # Strict test isolation: custom temp dir must NEVER mirror to real /Users/lincoln.law/tasks/TASKS.md
        self.assertEqual(res["markdown_paths"], [str(md_path)])

        board_json = json.loads(js_path.read_text(encoding="utf-8"))
        summary = board_json["summary"]
        self.assertEqual(summary["in_progress_count"], 1)
        self.assertEqual(summary["pending_dispatch_count"], 1)
        self.assertEqual(summary["pending_housekeeping_count"], 2)
        self.assertEqual(summary["active_review_chains_count"], 1)
        self.assertEqual(summary["approved_review_chains_count"], 1)
        self.assertEqual(summary["completed_count"], 2)
        self.assertEqual(summary["blocked_count"], 1)
        self.assertEqual(summary["deprecated_count"], 1)
        self.assertEqual(summary["failed_queue_count"], 1)

        md_text = md_path.read_text(encoding="utf-8")
        for heading in (
            "## 总览统计",
            "## 进行中的任务",
            "## 已完成的任务",
            "## 阻塞与异常任务",
            "## 所有任务全量清单",
        ):
            self.assertIn(heading, md_text)
        self.assertIn("开发任务看板", md_text)
        self.assertIn("排队业务任务", md_text)
        self.assertIn("R2/3", md_text)
        self.assertIn("R2 单测全绿送审", md_text)
        self.assertIn("CARBON R1 一次过审", md_text)
        self.assertIn("等待外部密钥", md_text)
        self.assertIn("timeout waiting for focus", md_text)
        # Completed sessions must be reverse chronological (newer before older)
        self.assertLess(md_text.index("新已完结任务"), md_text.index("旧已完成任务"))

    def test_sync_task_board_env_mirror_and_cli_board(self):
        import argparse
        from unittest import mock
        import gemini_task_tracker as tracker

        state_dir = Path(self.tmp.name)
        mirror_md = state_dir / "mirror" / "TASKS.md"
        custom_md = state_dir / "custom" / "BOARD.md"
        custom_js = state_dir / "custom" / "board.json"

        env = dict(self.env)
        env["GEMINI_TASK_BOARD_MIRROR"] = str(mirror_md)
        with mock.patch.dict(os.environ, env, clear=True):
            tracker.register_task_entry(
                conversation_id="c_auto_hook_1",
                title="[进行中][gemini-allow]保存账本自动刷新看板",
                worktree="/tmp/wt_auto_hook",
                owner="test",
            )
            # save_ledger() auto-hook must have created state TASKS.md, tasks-board.json, and env mirror
            self.assertTrue((state_dir / "TASKS.md").exists())
            self.assertTrue((state_dir / "tasks-board.json").exists())
            self.assertTrue(mirror_md.exists())
            self.assertIn("保存账本自动刷新看板", mirror_md.read_text(encoding="utf-8"))

            rc, res = tracker.cmd_board(
                argparse.Namespace(
                    output=str(custom_md),
                    json_output=str(custom_js),
                )
            )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["ok"])
        self.assertTrue(custom_md.exists())
        self.assertTrue(custom_js.exists())
        self.assertIn("保存账本自动刷新看板", custom_md.read_text(encoding="utf-8"))

    def test_sync_task_board_fault_tolerant_malformed_ints_and_single_markdown_path(self):
        import gemini_task_tracker as tracker

        state_dir = Path(self.tmp.name)
        pending_dir = state_dir / "dispatch-queue" / "pending"
        rc_dir = state_dir / "review-chains"
        pending_dir.mkdir(parents=True, exist_ok=True)
        rc_dir.mkdir(parents=True, exist_ok=True)

        # Malformed numeric fields: strings and bools must never crash board sync
        (pending_dir / "q_bad_prio.json").write_text(
            json.dumps(
                {
                    "id": "q_bad_prio",
                    "kind": "dispatch",
                    "title": "[进行中][Demo]损坏优先级测试",
                    "priority": "bad",
                    "created_at": 1700000100,
                }
            ),
            encoding="utf-8",
        )
        (rc_dir / "rc_bad_round.json").write_text(
            json.dumps(
                {
                    "chain_id": "rc_bad_round",
                    "status": "reviewing",
                    "round": "R1",
                    "max_review_rounds": True,
                    "base_title": "[进行中][Demo]损坏轮次测试",
                    "updated_at": 1700000200,
                }
            ),
            encoding="utf-8",
        )

        single_md_str = str(state_dir / "single_str_board.md")
        single_md_path = state_dir / "single_path_board.md"
        res_str = tracker.sync_task_board(state_dir, markdown_paths=single_md_str)
        res_path = tracker.sync_task_board(state_dir, markdown_paths=single_md_path)

        self.assertTrue(Path(single_md_str).exists())
        self.assertTrue(single_md_path.exists())
        self.assertEqual(res_str["markdown_paths"], [single_md_str])
        self.assertEqual(res_path["markdown_paths"], [str(single_md_path)])
        board_data = json.loads((state_dir / "tasks-board.json").read_text(encoding="utf-8"))
        self.assertEqual(board_data["in_progress"]["pending_dispatch"][0]["priority"], 0)
        self.assertEqual(board_data["in_progress"]["active_review_chains"][0]["round"], 1)
        self.assertEqual(board_data["in_progress"]["active_review_chains"][0]["max_review_rounds"], 3)

    def test_sync_task_board_recognizes_queue_root_and_blocks_real_mirror(self):
        from unittest import mock
        import gemini_task_tracker as tracker

        state_dir = Path(self.tmp.name)
        custom_qroot = state_dir / "custom-queue-root"
        (custom_qroot / "pending").mkdir(parents=True, exist_ok=True)
        (custom_qroot / "pending" / "q_from_root.json").write_text(
            json.dumps(
                {
                    "id": "q_from_root",
                    "kind": "dispatch",
                    "title": "[进行中][Demo]来自QUEUE_ROOT的排队任务",
                    "priority": 10,
                    "created_at": 1700000300,
                }
            ),
            encoding="utf-8",
        )

        env = dict(self.env)
        env["GEMINI_DISPATCH_QUEUE_ROOT"] = str(custom_qroot)
        env.pop("GEMINI_TASK_BOARD_MIRROR", None)
        with mock.patch.dict(os.environ, env, clear=True):
            tracker.sync_task_board(state_dir)
            board_data = json.loads((state_dir / "tasks-board.json").read_text(encoding="utf-8"))
            titles = [j["title"] for j in board_data["in_progress"]["pending_dispatch"]]
            self.assertIn("[进行中][Demo]来自QUEUE_ROOT的排队任务", titles)

            # Even if called with real default state dir while GEMINI_DISPATCH_QUEUE_ROOT points to tmp,
            # _resolve_board_markdown_targets must NEVER include real ~/tasks/TASKS.md
            real_home = tracker._resolve_real_user_home()
            default_real_state = real_home / ".local" / "state" / "gemini-dispatch"
            targets = tracker._resolve_board_markdown_targets(default_real_state, None)
            real_mirror = (real_home / "tasks" / "TASKS.md").resolve()
            self.assertNotIn(real_mirror, [t.resolve() for t in targets])


if __name__ == "__main__":
    unittest.main()
