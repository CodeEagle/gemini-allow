#!/usr/bin/env python3
"""Unit tests for gemini_dispatch_guard.py using isolated temporary state paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPT_PATH = SCRIPT_DIR / "gemini_dispatch_guard.py"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import gemini_dispatch_guard  # noqa: E402


class GeminiDispatchGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gemini-dispatch-guard-test-")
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

    def run_guard(self, *args: str, check: bool = True) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        if check:
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr} stdout={proc.stdout}")
        data = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
        return proc.returncode, data

    def test_single_begin_and_end_pauses_and_resumes(self) -> None:
        self.log_file.write_text("2026-12-08T00:00:00Z PAUSED\n", encoding="utf-8")
        _, begin = self.run_guard("begin", "--id", "t1", "--title", "Single", "--wait-pause", "0.2")
        self.assertTrue(begin["paused"])
        self.assertTrue(begin["paused_by_guard"])
        self.assertFalse(begin["manual_stop_preexisting"])
        self.assertEqual(begin["active_count"], 1)
        self.assertTrue(self.stop_file.exists())

        _, end = self.run_guard("end", "--id", "t1")
        self.assertTrue(end["removed"])
        self.assertTrue(end["resumed"])
        self.assertEqual(end["remaining_count"], 0)
        self.assertFalse(self.stop_file.exists())

    def test_interleaved_three_tasks_resume_only_on_last(self) -> None:
        _, a = self.run_guard("begin", "--id", "A", "--wait-pause", "0")
        self.assertEqual(a["active_count"], 1)
        self.assertTrue(self.stop_file.exists())

        _, b = self.run_guard("begin", "--id", "B", "--wait-pause", "0")
        self.assertEqual(b["active_count"], 2)

        _, c = self.run_guard("begin", "--id", "C", "--wait-pause", "0")
        self.assertEqual(c["active_count"], 3)

        _, end_a = self.run_guard("end", "--id", "A")
        self.assertFalse(end_a["resumed"])
        self.assertEqual(end_a["remaining_ids"], ["B", "C"])
        self.assertEqual(end_a["handoff_to"], "B")
        self.assertTrue(self.stop_file.exists())

        _, end_c = self.run_guard("end", "--id", "C")
        self.assertFalse(end_c["resumed"])
        self.assertEqual(end_c["remaining_ids"], ["B"])
        self.assertEqual(end_c["handoff_to"], "B")
        self.assertTrue(self.stop_file.exists())

        _, end_b = self.run_guard("end", "--id", "B")
        self.assertTrue(end_b["resumed"])
        self.assertEqual(end_b["remaining_count"], 0)
        self.assertIsNone(end_b["handoff_to"])
        self.assertFalse(self.stop_file.exists())

    def test_preexisting_manual_stop_is_preserved(self) -> None:
        self.stop_file.write_text("manual\n", encoding="utf-8")
        _, begin = self.run_guard("begin", "--id", "m1", "--wait-pause", "0")
        self.assertTrue(begin["manual_stop_preexisting"])
        self.assertFalse(begin["paused_by_guard"])
        self.assertTrue(self.stop_file.exists())

        _, end = self.run_guard("end", "--id", "m1")
        self.assertFalse(end["resumed"])
        self.assertEqual(end["reason"], "manual_stop_preexisting")
        self.assertTrue(self.stop_file.exists())

    def test_expired_ttl_and_dead_pid_prune_resumes(self) -> None:
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait()

        self.run_guard("begin", "--id", "exp", "--ttl", "1", "--wait-pause", "0")
        self.run_guard("begin", "--id", "dead", "--ttl", "300", "--watch-pid", str(dead_proc.pid), "--wait-pause", "0")
        time.sleep(1.15)

        _, status = self.run_guard("status")
        self.assertEqual(status["active_count"], 0)
        self.assertCountEqual(status["stale_ids"], ["exp", "dead"])
        self.assertTrue(self.stop_file.exists())

        _, pruned = self.run_guard("prune")
        self.assertCountEqual(pruned["pruned_ids"], ["exp", "dead"])
        self.assertTrue(pruned["resumed"])
        self.assertFalse(self.stop_file.exists())

    def test_concurrent_run_subprocesses_preserve_lock_and_resume(self) -> None:
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "run",
                    "--id",
                    f"worker-{i}",
                    "--wait-pause",
                    "0",
                    "--",
                    sys.executable,
                    "-c",
                    "import time; time.sleep(0.15)",
                ],
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(8)
        ]
        for proc in procs:
            _, stderr = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, stderr)

        _, status = self.run_guard("status")
        self.assertEqual(status["active_count"], 0)
        self.assertFalse(status["paused"])
        self.assertFalse(self.stop_file.exists())

    def test_run_propagates_nonzero_exit_and_cleans_up(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "run",
                "--id",
                "fail-1",
                "--wait-pause",
                "0",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(42)",
            ],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 42)
        _, status = self.run_guard("status")
        self.assertEqual(status["active_count"], 0)
        self.assertFalse(self.stop_file.exists())

    def test_wait_pause_detects_delayed_log_line(self) -> None:
        self.log_file.write_text("2026-12-08T00:00:00Z HEARTBEAT\n", encoding="utf-8")

        def append_paused() -> None:
            time.sleep(0.25)
            with open(self.log_file, "a", encoding="utf-8") as fh:
                fh.write("2026-12-08T00:00:01Z PAUSED：STOP 文件存在（删除后自动恢复）\n")

        writer = threading.Thread(target=append_paused, daemon=True)
        writer.start()
        _, begin = self.run_guard("begin", "--id", "log-1", "--wait-pause", "2.0")
        writer.join(timeout=2.0)
        self.assertTrue(begin["gemini_allow_settled"])
        self.run_guard("end", "--id", "log-1")

    def test_quota_mark_check_clear_and_begin_blocking(self) -> None:
        rc, q0 = self.run_guard("quota-check")
        self.assertEqual(rc, 0)
        self.assertTrue(q0["available"])

        _, marked = self.run_guard(
            "quota-mark",
            "--exhausted",
            "--cooldown-minutes",
            "60",
            "--reason",
            "You've reached your current usage limit",
            "--source",
            "ui_banner",
        )
        self.assertFalse(marked["available"])

        rc, q1 = self.run_guard("quota-check", check=False)
        self.assertEqual(rc, 40)
        self.assertFalse(q1["available"])
        self.assertEqual(q1["source"], "quota_state")

        # begin without --ignore-quota must fail with exit 40 and MUST NOT touch STOP file
        rc, blocked = self.run_guard("begin", "--id", "blocked-1", "--wait-pause", "0", check=False)
        self.assertEqual(rc, 40)
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["blocked_by_quota"])
        self.assertFalse(self.stop_file.exists())

        # --ignore-quota allows Workflow C rename/cleanup
        rc, forced = self.run_guard("begin", "--id", "rename-1", "--ignore-quota", "--wait-pause", "0")
        self.assertEqual(rc, 0)
        self.assertTrue(forced["paused"])
        self.assertTrue(self.stop_file.exists())
        self.run_guard("end", "--id", "rename-1")

        # quota-clear restores availability
        _, cleared = self.run_guard("quota-clear")
        self.assertTrue(cleared["available"])
        rc, q2 = self.run_guard("quota-check")
        self.assertEqual(rc, 0)
        self.assertTrue(q2["available"])

    def test_quota_expiry_autoclears(self) -> None:
        quota_file = self.state_dir / "gemini-quota-state.json"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        quota_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "exhausted": True,
                    "marked_at": time.time() - 100,
                    "expires_at": time.time() - 10,
                    "reason": "expired",
                }
            ),
            encoding="utf-8",
        )
        rc, q = self.run_guard("quota-check")
        self.assertEqual(rc, 0)
        self.assertTrue(q["available"])

    def test_paused_ack_file_and_mirror_log_quiescent_handshake(self) -> None:
        self.assertEqual(gemini_dispatch_guard.DEFAULT_WAIT_PAUSE_SEC, 8.0)
        paths = {
            "paused_ack_file": self.state_dir / "gemini-allow.paused",
            "log_file": self.log_file,
            "mirror_log_file": self.state_dir / "gemini-allow.log",
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        stop_mtime = time.time()
        # 1) paused_ack_file newer than stop_mtime - 0.1 settles immediately
        paths["paused_ack_file"].write_text(f"{stop_mtime:.6f}\n", encoding="utf-8")
        self.assertTrue(
            gemini_dispatch_guard.wait_for_gemini_allow_quiescent(paths, 0, 0, stop_mtime, 0.5)
        )
        # 2) stale paused_ack_file falls back to mirror_log_file PAUSED line
        old_ts = stop_mtime - 10.0
        os.utime(paths["paused_ack_file"], (old_ts, old_ts))
        paths["mirror_log_file"].write_text("2026-12-11T00:00:00Z PAUSED：STOP 文件或派发队列运行中\n", encoding="utf-8")
        self.assertTrue(
            gemini_dispatch_guard.wait_for_gemini_allow_quiescent(paths, 0, 0, stop_mtime, 0.5)
        )


    def test_residual_guard_stop_file_self_heals_in_begin_end_and_prune(self) -> None:
        # Simulate stale STOP file written by guard while queue json says paused_by_guard=False
        queue_file = self.state_dir / "gemini-dispatch-queue.json"
        self.stop_file.write_text("paused_by=gemini-dispatch-guard\n", encoding="utf-8")
        queue_file.parent.mkdir(parents=True, exist_ok=True)
        queue_file.write_text(
            json.dumps({"tasks": [], "paused_by_guard": False, "manual_stop_preexisting": False}),
            encoding="utf-8",
        )
        # 1) begin should take ownership instead of marking manual_stop_preexisting=True
        rc, res_begin = self.run_guard("begin", "--id", "heal-1", "--title", "heal")
        self.assertEqual(rc, 0)
        self.assertTrue(res_begin["paused_by_guard"])
        self.assertFalse(res_begin["manual_stop_preexisting"])
        self.assertTrue(self.stop_file.exists())

        # 2) end should clean up the STOP file
        rc, res_end = self.run_guard("end", "--id", "heal-1")
        self.assertEqual(rc, 0)
        self.assertTrue(res_end["resumed"])
        self.assertFalse(self.stop_file.exists())

        # 3) prune on empty queue with residual guard-owned STOP file should also clean it
        self.stop_file.write_text("paused_by=gemini-dispatch-guard\n", encoding="utf-8")
        queue_file.write_text(
            json.dumps({"tasks": [], "paused_by_guard": False, "manual_stop_preexisting": False}),
            encoding="utf-8",
        )
        rc, res_prune = self.run_guard("prune")
        self.assertEqual(rc, 0)
        self.assertTrue(res_prune["resumed"])
        self.assertFalse(self.stop_file.exists())

        # 4) manual STOP (without guard marker) must still be preserved
        self.stop_file.write_text("manual pause\n", encoding="utf-8")
        rc, res_manual = self.run_guard("begin", "--id", "manual-1")
        self.assertEqual(rc, 0)
        self.assertTrue(res_manual["manual_stop_preexisting"])
        self.assertFalse(res_manual["paused_by_guard"])
        rc, res_manual_end = self.run_guard("end", "--id", "manual-1")
        self.assertEqual(rc, 0)
        self.assertFalse(res_manual_end["resumed"])
        self.assertTrue(self.stop_file.exists())


if __name__ == "__main__":
    unittest.main()
