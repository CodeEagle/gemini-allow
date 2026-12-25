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

    def test_dual_id_equivalence_close_patrol_and_unique_title_fallback(self) -> None:
        import argparse
        import sqlite3
        from unittest import mock

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        cache_base = self.root / "GeminiCacheDual"
        user0 = cache_base / "user0"
        logs_dir = self.root / "GeminiLogsDual"
        user0.mkdir(parents=True)
        logs_dir.mkdir(parents=True)

        db_path = user0 / "ChatInfo2.store"
        now_ts = 1_800_100_000.0
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL)"
        )
        conn.execute(
            "CREATE TABLE ZCHATMESSAGESTOREDMODEL (ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER, ZHASTASKARTIFACTS INTEGER)"
        )
        conn.execute(
            "INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('81c5c94fbeef477d', 'c_09cfb88198542fe0', ?)",
            (now_ts - 120.0,),
        )
        conn.execute(
            "INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('81c5c94fbeef477d', 8, 0, ?, 1200, 1)",
            (now_ts - 120.0,),
        )
        conn.execute(
            "INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('aa11bb22cc33dd44', 'c_robin_rev_99', ?)",
            (now_ts - 90.0,),
        )
        conn.execute(
            "INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('aa11bb22cc33dd44', 4, 0, ?, 640, 0)",
            (now_ts - 90.0,),
        )
        conn.commit()
        conn.close()

        env = dict(self.env, GEMINI_CACHE_BASE=str(cache_base), GEMINI_DIAG_LOGS_DIR=str(logs_dir))
        with mock.patch.dict(os.environ, env):
            # 1) Registered with sidebar c_<ZCHATUUID>, probed via --no-ui, closed via Robin ID
            tracker.register_task_entry(
                conversation_id="c_81c5c94fbeef477d",
                title="[进行中][EndlessInvok]P0总装收口",
                worktree="/tmp/wt-endless-p0",
            )
            eq_ids = tracker.resolve_equivalent_conversation_ids("c_09cfb88198542fe0")
            self.assertIn("c_81c5c94fbeef477d", eq_ids)
            self.assertIn("81c5c94fbeef477d", eq_ids)
            self.assertIn("c_09cfb88198542fe0", eq_ids)

            with mock.patch.object(tracker.time, "time", return_value=now_ts):
                rc_p, patrol_res = tracker.cmd_patrol(argparse.Namespace(fixture=None, no_ui=True))
            self.assertEqual(rc_p, tracker.EXIT_ACTIONABLE, patrol_res)
            self.assertEqual(patrol_res["open_tasks"][0]["patrol_action"], "turn_finished_needs_review")

            rc_c1, close_res1 = tracker.cmd_close(
                argparse.Namespace(
                    id="c_09cfb88198542fe0",
                    status="已完成",
                    summary="closed by Robin ID",
                    title="[已完成][EndlessInvok]P0总装收口",
                    verify_sidebar=False,
                    fixture=None,
                )
            )
            self.assertEqual(rc_c1, 0, close_res1)
            self.assertTrue(close_res1["task"]["closed"])
            self.assertEqual(close_res1["task"]["robin_conversation_id"], "c_09cfb88198542fe0")
            self.assertEqual(close_res1["open_count"], 0)

            # 2) Reverse direction: registered with Robin ID, closed via c_<ZCHATUUID>
            tracker.register_task_entry(
                conversation_id="c_robin_rev_99",
                title="[进行中][Demo]反向双ID关闭",
                worktree="/tmp/wt-rev",
            )
            rc_c2, close_res2 = tracker.cmd_close(
                argparse.Namespace(
                    id="c_aa11bb22cc33dd44",
                    status="已完成",
                    summary="closed by local ChatUUID",
                    title="",
                    verify_sidebar=False,
                    fixture=None,
                )
            )
            self.assertEqual(rc_c2, 0, close_res2)
            self.assertTrue(close_res2["task"]["closed"])
            self.assertEqual(close_res2["open_count"], 0)

            # 3) Fallback when ChatInfo2.store has no mapping (e.g. sandboxed): unique open canonical title matches,
            #    while ambiguous duplicate open titles refuse to guess.
            tracker.register_task_entry(
                conversation_id="c_local_unmapped_1",
                title="[进行中][Demo]沙盒唯一标题兜底关闭",
                worktree="/tmp/wt-unmapped-1",
            )
            rc_c3, close_res3 = tracker.cmd_close(
                argparse.Namespace(
                    id="c_robin_unmapped_1",
                    status="已完成",
                    summary="closed via unique open canonical title",
                    title="[已完成][Demo]沙盒唯一标题兜底关闭",
                    verify_sidebar=False,
                    fixture=None,
                )
            )
            self.assertEqual(rc_c3, 0, close_res3)
            self.assertTrue(close_res3["task"]["closed"])

            tracker.register_task_entry(conversation_id="c_dup_1", title="[进行中][Demo]重名任务", worktree="/tmp/wt-d1")
            tracker.register_task_entry(conversation_id="c_dup_2", title="[进行中][Demo]重名任务", worktree="/tmp/wt-d2")
            rc_dup, close_dup = tracker.cmd_close(
                argparse.Namespace(
                    id="c_robin_unknown_dup",
                    status="已完成",
                    summary="must not close ambiguous duplicate title",
                    title="[已完成][Demo]重名任务",
                    verify_sidebar=False,
                    fixture=None,
                )
            )
            self.assertEqual(rc_dup, tracker.EXIT_REJECTED)
            self.assertEqual(close_dup["error"], "task_not_found")

    def test_quota_schema_interop_and_diag_log_probe(self) -> None:
        import time
        from unittest import mock

        sys.path.insert(0, str(SCRIPT_DIR))
        import gemini_task_tracker as tracker

        logs_dir = self.root / "GeminiQuotaLogs"
        logs_dir.mkdir(parents=True)
        diag = logs_dir / "diagnostic20261225-100707-B759.log"

        with mock.patch.dict(os.environ, self.env):
            # 1) gemini-allow writes cooldown_until without expires_at -> must honor and NOT overwrite!
            paths = tracker.get_paths()
            now_ts = time.time()
            tracker.save_quota_state(
                paths["quota_file"],
                {
                    "exhausted": True,
                    "source": "gemini_allow",
                    "reason": "gemini_allow: over quota / modes disabled",
                    "marked_at": now_ts,
                    "cooldown_until": now_ts + 3600.0,
                },
            )
            res = tracker.check_quota_availability()
            self.assertFalse(res["available"], res)
            self.assertEqual(res["source"], "quota_state")
            self.assertEqual(res["state_source"], "gemini_allow")
            persisted = tracker.load_quota_state(paths["quota_file"])
            self.assertTrue(persisted["exhausted"], "must not wipe cooldown_until-only quota state")

            # 2) mark_quota_exhausted writes both expires_at and cooldown_until
            st = tracker.mark_quota_exhausted(reason="manual limit", source="test", cooldown_minutes=60.0, now=now_ts)
            self.assertAlmostEqual(st["expires_at"], now_ts + 3600.0, places=2)
            self.assertAlmostEqual(st["cooldown_until"], st["expires_at"], places=2)

            # 3) clear_quota_state -> falls back to diagnostic log check when diag_logs_dir passed
            tracker.clear_quota_state(now=1_000_000.0)
            t_local = time.localtime(now_ts - 60.0)
            ts_prefix = time.strftime("%Y%m%d-%H%M%S", t_local)
            diag.write_text(
                f"{ts_prefix}.000 [main] [QuotaEnforcementServiceImpl.swift fetchModeFeatureQuota():826] CheckModeFeatureQuota:\n"
                "    7 modes disabled,\n",
                encoding="utf-8",
            )
            res_diag = tracker.check_quota_availability(diag_logs_dir=logs_dir)
            self.assertFalse(res_diag["available"], res_diag)
            self.assertEqual(res_diag["source"], "gemini_diag_log")

            # 4) Inline single-line CheckModeFeatureQuota also blocks, and 0 modes clears it
            diag.write_text(
                f"{ts_prefix}.500 [main] [QuotaEnforcementServiceImpl.swift applyInlineQuotaEnforcement(_:chatId:):919] Inline CheckModeFeatureQuota:     2 modes disabled,     7 actions disabled\n",
                encoding="utf-8",
            )
            res_inline = tracker.check_quota_availability(diag_logs_dir=logs_dir)
            self.assertFalse(res_inline["available"], res_inline)

            diag.write_text(
                f"{ts_prefix}.900 [main] [QuotaEnforcementServiceImpl.swift fetchModeFeatureQuota():826] CheckModeFeatureQuota:\n"
                "    0 modes disabled,\n",
                encoding="utf-8",
            )
            res_ok = tracker.check_quota_availability(diag_logs_dir=logs_dir)
            self.assertTrue(res_ok["available"], res_ok)

            # 5) Explicit clear_quota_state after log timestamp overrides stale limited entry
            diag.write_text(
                f"{ts_prefix}.500 [main] [QuotaEnforcementServiceImpl.swift applyInlineQuotaEnforcement(_:chatId:):919] Inline CheckModeFeatureQuota:     2 modes disabled,     7 actions disabled\n",
                encoding="utf-8",
            )
            os.utime(diag, (now_ts - 60.0, now_ts - 60.0))
            tracker.clear_quota_state(now=now_ts + 5.0)
            res_after_clear = tracker.check_quota_availability(diag_logs_dir=logs_dir, now=now_ts + 10.0)
            self.assertTrue(res_after_clear["available"], res_after_clear)

            # 6) Production _with_tracker_state_dir sets GEMINI_DISPATCH_STATE_DIR to real default state dir:
            #    must still resolve real home diag logs dir (not skip it as isolated test dir).
            fake_home = self.root / "ProdHome"
            prod_state = fake_home / ".local" / "state" / "gemini-dispatch"
            prod_logs = fake_home / "Library" / "Caches" / "com.google.GeminiMacOS" / "Logs"
            prod_state.mkdir(parents=True)
            prod_logs.mkdir(parents=True)
            (prod_logs / "diagnostic20261225-110000-PROD.log").write_text(
                f"{ts_prefix}.500 [main] [QuotaEnforcementServiceImpl.swift fetchModeFeatureQuota():826] CheckModeFeatureQuota:\n"
                "    7 modes disabled,\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(prod_state)}), \
                 mock.patch.object(tracker, "_resolve_real_user_home", return_value=fake_home), \
                 mock.patch.object(tracker.Path, "home", return_value=fake_home):
                res_prod = tracker.check_quota_availability(now=now_ts + 10.0)
            self.assertFalse(res_prod["available"], res_prod)
            self.assertEqual(res_prod["source"], "gemini_diag_log")


if __name__ == "__main__":
    unittest.main()
