#!/usr/bin/env python3
"""Unit tests for gemini_dispatch_queue.py using an isolated temporary state dir (no Gemini UI, no agy)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import gemini_dispatch_queue as q  # noqa: E402


def add_args(**kw):
    base = dict(
        title="[进行中][Demo]任务A",
        dir="",
        prompt_file=None,
        prompt="do the thing",
        branch="",
        owner="t",
        priority=0,
        urgent=False,
        needs_home=False,
        extra_dir=None,
        depends_on=None,
        dedupe_key="",
        max_attempts=3,
        allow_missing_dir=False,
        force=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def rename_args(**kw):
    base = dict(
        conversation_id="c_644a3590ff0941e5",
        match_title="",
        title="[已完成][Demo]任务A",
        close_tracker=False,
        summary="",
        owner="t",
        priority=50,
        urgent=False,
        depends_on=None,
        dedupe_key="",
        max_attempts=3,
        force=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


class QueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gemini-queue-test-")
        self.base = Path(self.tmp.name)
        self.workdir = self.base / "repo"
        self.workdir.mkdir()
        self.workdir2 = self.base / "repo2"
        self.workdir2.mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {
                "GEMINI_DISPATCH_STATE_DIR": str(self.base / "state"),
                "GEMINI_DISPATCH_QUEUE_LOG": str(self.base / "queue.log"),
                "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                "GEMINI_ALLOW_STOP_FILE": str(self.base / "STOP"),
                "GEMINI_ALLOW_LOG_FILE": str(self.base / "allow.log"),
                "GEMINI_ALLOW_CHECK_PROC": "0",
            },
        )
        self.env.start()
        self.root = q.queue_root()
        q.ensure_dirs(self.root)
        # healthy default probes
        self.patches = [
            mock.patch.object(q, "probe_gemini_running", return_value=True),
            mock.patch.object(q, "probe_screen_locked", return_value=False),
            mock.patch.object(q, "probe_idle_seconds", return_value=999.0),
            mock.patch.object(q, "probe_quota_available", return_value={"available": True, "source": "clear"}),
            mock.patch.object(q, "open_task_worktrees", return_value=(0, set())),
            mock.patch.object(q, "register_in_tracker", return_value={}),
            mock.patch.object(q, "mark_quota"),
        ]
        self.mocks = [p.start() for p in self.patches]
        self.register = self.mocks[5]
        self.mark_quota = self.mocks[6]

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    # helpers
    def add(self, **kw):
        kw.setdefault("dir", str(self.workdir))
        code, out = q.cmd_add(add_args(**kw))
        self.assertEqual(code, 0, out)
        return out

    def add_rename(self, **kw):
        code, out = q.cmd_rename(rename_args(**kw))
        self.assertEqual(code, 0, out)
        return out

    def opts(self, executor, **kw):
        return q.Options(use_guard=False, executor=executor, **kw)

    @staticmethod
    def ok_exec(conv="c_abc123"):
        def run(job, pfile, opts):
            if q.job_kind(job) == "rename":
                return 0, json.dumps({"status": "renamed", "conversation_id": job.get("conversation_id") or conv, "title": job["title"]})
            assert pfile.read_text().strip() == job["prompt"]
            return 0, json.dumps({"status": "dispatched", "conversation_id": conv, "title": job["title"]})

        return run

    # ---- add
    def test_add_validates_title_and_dir(self):
        code, out = q.cmd_add(add_args(dir=str(self.workdir), title="[已完成][Demo]x"))
        self.assertEqual(code, 2)
        code, out = q.cmd_add(add_args(dir=str(self.base / "nope")))
        self.assertEqual(code, 2)
        code, out = q.cmd_add(add_args(dir=str(self.workdir), prompt="   "))
        self.assertEqual(code, 2)

    def test_dedupe_and_force(self):
        first = self.add()
        dup = self.add()
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["id"], first["id"])
        forced = self.add(force=True)
        self.assertFalse(forced["duplicate"])
        self.assertNotEqual(forced["id"], first["id"])

    # ---- ordering / eligibility
    def test_priority_then_fifo_and_serial(self):
        a = self.add(title="[进行中][Demo]a", dir=str(self.workdir), prompt="pa")
        b = self.add(title="[进行中][Demo]b", dir=str(self.workdir2), prompt="pb", priority=5)
        order = []

        def run(job, pfile, opts):
            order.append(job["id"])
            return 0, json.dumps({"status": "dispatched", "conversation_id": "c_" + job["id"][-4:]})

        summary = q.drain(self.opts(run))
        self.assertEqual(order, [b["id"], a["id"]])
        self.assertEqual([p["outcome"] for p in summary["processed"]], ["dispatched", "dispatched"])
        self.assertEqual(q.list_jobs(self.root, "pending"), [])
        self.assertEqual(len(q.list_jobs(self.root, "done")), 2)
        self.assertEqual(self.register.call_count, 2)
        self.assertEqual(list((self.root / "running").glob("*")), [])

    def test_depends_on_blocks_until_done(self):
        a = self.add(title="[进行中][Demo]a", prompt="pa")
        b = self.add(title="[进行中][Demo]b", dir=str(self.workdir2), prompt="pb", depends_on=[a["id"]], priority=9)
        seen = []

        def run(job, pfile, opts):
            seen.append(job["id"])
            return 0, json.dumps({"status": "dispatched", "conversation_id": "c_x"})

        q.drain(self.opts(run, max_jobs=1))
        self.assertEqual(seen, [a["id"]])  # b has higher priority but must wait for a
        q.drain(self.opts(run, max_jobs=1))
        self.assertEqual(seen, [a["id"], b["id"]])

    def test_worktree_exclusion_with_open_tracker_tasks(self):
        a = self.add()
        with mock.patch.object(q, "open_task_worktrees", return_value=(1, {q.norm_dir(str(self.workdir))})):
            summary = q.drain(self.opts(self.ok_exec()))
        self.assertEqual(summary["processed"], [])
        self.assertEqual(summary["skipped"][a["id"]], "worktree_busy")

    # ---- gates
    def test_gates_block_without_touching_jobs(self):
        self.add()
        calls = []

        def run(job, pfile, opts):
            calls.append(1)
            return 0, "{}"

        cases = [
            ("probe_quota_available", {"available": False}, "quota_exhausted"),
            ("probe_gemini_running", False, "gemini_not_running"),
            ("probe_screen_locked", True, "screen_locked"),
        ]
        for name, value, label in cases:
            with mock.patch.object(q, name, return_value=value):
                summary = q.drain(self.opts(run))
            self.assertIn(label, summary["blocked_by"][0] if summary["blocked_by"] else "", name)
        with mock.patch.object(q, "open_task_worktrees", return_value=(3, set())):
            summary = q.drain(self.opts(run, max_open=3))
        self.assertTrue(summary["blocked_by"][0].startswith("open_cap"))
        self.assertEqual(calls, [])
        self.assertEqual(len(q.list_jobs(self.root, "pending")), 1)

    def test_idle_gate_and_urgent_bypass(self):
        self.add()
        with mock.patch.object(q, "probe_idle_seconds", return_value=1.0):
            summary = q.drain(self.opts(self.ok_exec(), min_idle=20))
            self.assertTrue(summary["blocked_by"][0].startswith("user_active"))
            self.assertEqual(len(q.list_jobs(self.root, "pending")), 1)
            urgent = self.add(title="[进行中][Demo]urgent", dir=str(self.workdir2), prompt="u", urgent=True)
            summary = q.drain(self.opts(self.ok_exec(), min_idle=20))
        self.assertEqual([p["id"] for p in summary["processed"]], [urgent["id"]])

    # ---- rename queue & quota/open_cap exemption
    def test_rename_enqueue_validation_and_dedupe(self):
        code, _ = q.cmd_rename(rename_args(conversation_id="", match_title=""))
        self.assertEqual(code, 2)
        code, _ = q.cmd_rename(rename_args(title="invalid title"))
        self.assertEqual(code, 2)
        ok_mgmt_code, ok_mgmt = q.cmd_rename(rename_args(conversation_id="c_mgmt", title="[管理] BitDance"))
        self.assertEqual(ok_mgmt_code, 0, ok_mgmt)
        self.assertEqual(ok_mgmt["kind"], "rename")

        first = self.add_rename()
        dup = self.add_rename()
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["id"], first["id"])

    def test_rename_bypasses_quota_and_open_cap_with_ignore_quota_guard(self):
        disp = self.add(title="[进行中][Demo]queued", prompt="p1")
        ren = self.add_rename(
            conversation_id="c_644a3590ff0941e5",
            title="[已完成][BitDance]R44A PortalCream",
        )
        seen: list[str] = []
        guard_calls: list[bool] = []

        fake_guard = mock.MagicMock()

        def fake_begin(ns):
            guard_calls.append(bool(ns.ignore_quota))
            return {"ok": True}

        fake_guard.cmd_begin.side_effect = fake_begin
        fake_guard.cmd_end.return_value = {"ok": True}

        def run(job, pfile, opts):
            seen.append(job["id"])
            return 0, json.dumps(
                {"status": "renamed", "conversation_id": job["conversation_id"], "title": job["title"]}
            )

        with mock.patch.object(q, "guard", fake_guard), \
             mock.patch.object(q, "probe_quota_available", return_value={"available": False, "source": "quota_state"}), \
             mock.patch.object(q, "open_task_worktrees", return_value=(3, set())), \
             mock.patch.object(q, "probe_idle_seconds", return_value=0.5):
            summary = q.drain(q.Options(use_guard=True, executor=run, max_open=3, min_idle=20))

        self.assertEqual(seen, [ren["id"]])
        self.assertEqual(guard_calls, [True])
        self.assertEqual(summary["processed"][0]["outcome"], "renamed")
        self.assertEqual([j["id"] for j in q.list_jobs(self.root, "done")], [ren["id"]])
        # Dispatch job stays safely pending
        self.assertEqual([j["id"] for j in q.list_jobs(self.root, "pending")], [disp["id"]])

    # ---- _attach_one_folder_cua false-positive quota fix
    def test_attach_folder_missing_button_does_not_lock_quota(self):
        fake_els = [
            {"role": "AXButton", "label": "Submit", "enabled": True, "element_token": "s1:1"},
            {"role": "AXButton", "label": "Attach", "enabled": True, "element_token": "s1:2"},
        ]
        with mock.patch.object(q, "_read_elements", return_value=(True, fake_els, "")), \
             mock.patch.object(q, "cua_call", return_value=(True, {}, "")):
            ok, reason = q._attach_one_folder_cua(123, 456, "/Volumes/External/ProjectX", "sess-1")
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("folders_button_not_found;"), reason)
        self.assertNotIn("quota", reason)
        self.assertIn("Submit(enabled=True)", reason)

    def test_attach_folder_disabled_exact_button_reports_quota(self):
        fake_els = [
            {"role": "AXButton", "label": "Folders", "enabled": False, "element_token": "s1:3"},
        ]
        with mock.patch.object(q, "_read_elements", return_value=(True, fake_els, "")):
            ok, reason = q._attach_one_folder_cua(123, 456, "/Volumes/External/ProjectX", "sess-1")
        self.assertFalse(ok)
        self.assertEqual(reason, "quota_or_folders_disabled")

    def test_attach_folder_recognizes_home_chip_and_plus_n(self):
        home_name = Path.home().name
        fake_els = [
            {"role": "AXButton", "label": f"{home_name} +10", "enabled": True, "element_token": "s1:4"},
        ]
        with mock.patch.object(q, "_read_elements", return_value=(True, fake_els, "")):
            ok_home, reason_home = q._attach_one_folder_cua(123, 456, str(Path.home()), "sess-1")
            ok_sub, reason_sub = q._attach_one_folder_cua(123, 456, str(Path.home() / "Develop" / "Repo"), "sess-1")
        self.assertTrue(ok_home, reason_home)
        self.assertTrue(ok_sub, reason_sub)

    def test_status_seatbelt_permission_error_and_kind_breakdown(self):
        self.add(title="[进行中][Demo]disp1", prompt="p1")
        self.add_rename(conversation_id="c_111", title="[已完成][Demo]ren1")
        orig_exists = Path.exists

        def guarded_exists(p: Path) -> bool:
            if "LaunchAgents" in str(p):
                raise PermissionError("Operation not permitted")
            return orig_exists(p)

        with mock.patch.object(Path, "exists", guarded_exists):
            rc, st = q.cmd_status(argparse.Namespace(max_open=3, min_idle=3.0))
        self.assertEqual(rc, 0)
        self.assertIsNone(st["launchd_installed"])
        self.assertEqual(st["counts_by_kind"]["dispatch"]["pending"], 1)
        self.assertEqual(st["counts_by_kind"]["rename"]["pending"], 1)
        self.assertEqual(len(st["rename_queue"]), 1)
        self.assertEqual(len(st["dispatch_queue"]), 1)

    def test_parse_tree_markdown_elements_and_resolve_windows_prefers_list_windows(self):
        md = "\n".join(
            [
                "  - [26] AXButton ([进行中][BitDance]R44A, In progress) [id=sidebar.conversation.c_644a selected]",
                "  - [40] AXButton (Folders) [enabled=false]",
            ]
        )
        els = q._parse_tree_markdown_elements(md, snapshot_id="s001")
        self.assertEqual(len(els), 2)
        self.assertEqual(els[0]["identifier"], "sidebar.conversation.c_644a")
        self.assertEqual(els[0]["element_token"], "s001:26")
        self.assertTrue(els[0]["selected"])
        self.assertEqual(els[1]["label"], "Folders")
        self.assertFalse(els[1]["enabled"])

        calls: list[str] = []

        def fake_cua(tool, payload, timeout_s=20.0):
            calls.append(tool)
            if tool == "list_windows":
                return True, {"windows": [{"pid": 777, "window_id": 888, "title": "Gemini", "width": 1200}]}, ""
            return False, {}, "should not be called"

        with mock.patch.object(q, "cua_call", side_effect=fake_cua):
            pid, wins, err = q._resolve_gemini_windows("sess-test")
        self.assertEqual(pid, 777)
        self.assertEqual(wins[0]["window_id"], 888)
        self.assertEqual(err, "")
        self.assertEqual(calls, ["list_windows"])

    # ---- outcomes
    def test_quota_exhausted_requeues_and_marks_quota(self):
        a = self.add()

        def run(job, pfile, opts):
            return 0, json.dumps({"status": "quota_exhausted", "reset_hint": "8:00 PM"})

        summary = q.drain(self.opts(run))
        self.assertEqual(summary["processed"][0]["outcome"], "quota")
        self.assertEqual(summary["blocked_by"], ["quota_exhausted"])
        self.mark_quota.assert_called_once()
        pending = q.list_jobs(self.root, "pending")
        self.assertEqual([j["id"] for j in pending], [a["id"]])
        self.assertEqual(pending[0]["attempts"], 0)  # quota is not a failure

    def test_failure_backoff_and_give_up(self):
        a = self.add(max_attempts=2)

        def run(job, pfile, opts):
            return 1, "boom"

        q.drain(self.opts(run))
        job = q.list_jobs(self.root, "pending")[0]
        self.assertEqual(job["attempts"], 1)
        self.assertGreater(job["not_before"], time.time())
        # backoff active: not picked
        summary = q.drain(self.opts(run))
        self.assertEqual(summary["processed"], [])
        job["not_before"] = 0
        q.write_json_atomic(q.job_file(self.root, "pending", job["id"]), job)
        q.drain(self.opts(run))
        failed = q.list_jobs(self.root, "failed")
        self.assertEqual([j["id"] for j in failed], [a["id"]])
        self.assertEqual(q.list_jobs(self.root, "pending"), [])

    def test_failure_after_send_goes_to_review_not_retry(self):
        a = self.add()

        def run(job, pfile, opts):
            q.cmd_phase(argparse.Namespace(id=job["id"], phase="submitted"))
            return 1, json.dumps({"status": "failed", "detail": "rename failed"})

        q.drain(self.opts(run))
        self.assertEqual([j["id"] for j in q.list_jobs(self.root, "review")], [a["id"]])
        self.assertEqual(q.list_jobs(self.root, "pending"), [])
        # review jobs are never auto-picked; retry needs --force
        code, _ = q.cmd_retry(argparse.Namespace(id=a["id"], force=False))
        self.assertEqual(code, 2)
        code, _ = q.cmd_retry(argparse.Namespace(id=a["id"], force=True))
        self.assertEqual(code, 0)
        self.assertEqual(len(q.list_jobs(self.root, "pending")), 1)

    def test_executor_exception_does_not_strand_running(self):
        self.add()

        def run(job, pfile, opts):
            raise RuntimeError("kaboom")

        q.drain(self.opts(run))
        self.assertEqual(q.list_jobs(self.root, "running"), [])
        self.assertEqual(len(q.list_jobs(self.root, "pending")), 1)

    def test_dispatched_without_conversation_id_needs_review(self):
        a = self.add()
        q.drain(self.opts(lambda j, p, o: (0, json.dumps({"status": "dispatched"}))))
        self.assertEqual([j["id"] for j in q.list_jobs(self.root, "review")], [a["id"]])

    def test_json_error_envelope_recorded_in_failure(self):
        a = self.add(max_attempts=1)
        err_env = json.dumps({"status": "ERROR", "error": "Third-party quota reached. Switch to Gemini models."})
        q.drain(self.opts(lambda j, p, o: (3, err_env)))
        failed = q.list_jobs(self.root, "failed")
        self.assertEqual([j["id"] for j in failed], [a["id"]])
        self.assertIn("Third-party quota reached", failed[0]["failure"])
        self.assertIn("Third-party quota reached", failed[0]["history"][-1]["detail"])

    # ---- crash recovery
    def test_orphan_recovery(self):
        pre = self.add(title="[进行中][Demo]pre", prompt="p1")
        post = self.add(title="[进行中][Demo]post", dir=str(self.workdir2), prompt="p2")
        for jid in (pre["id"], post["id"]):
            _, job = q.find_job(self.root, jid)
            q.move_job(self.root, job, "pending", "running")
        q.phase_file(self.root, post["id"]).write_text("submitted\n")
        recovered = q.recover_orphans(self.root)
        self.assertEqual({r["id"]: r["to"] for r in recovered}, {pre["id"]: "pending", post["id"]: "review"})
        self.assertEqual(q.list_jobs(self.root, "pending")[0]["attempts"], 1)
        self.assertEqual([j["id"] for j in q.list_jobs(self.root, "review")], [post["id"]])

    def test_single_worker_lock(self):
        self.add()
        with q.worker_lock(self.root) as got:
            self.assertTrue(got)
            summary = q.drain(self.opts(self.ok_exec()))
        self.assertEqual(summary.get("skipped"), "worker_busy")
        self.assertEqual(len(q.list_jobs(self.root, "pending")), 1)

    # ---- cancel
    def test_cancel(self):
        a = self.add()
        code, _ = q.cmd_cancel(argparse.Namespace(id=a["id"], reason="nope"))
        self.assertEqual(code, 0)
        self.assertEqual([j["id"] for j in q.list_jobs(self.root, "failed")], [a["id"]])
        self.assertEqual(q.list_jobs(self.root, "pending"), [])

    def test_dry_run_does_not_claim(self):
        self.add()
        summary = q.drain(q.Options(use_guard=False, executor=self.ok_exec(), dry_run=True))
        self.assertEqual(summary["processed"][0]["outcome"], "dry_run")
        self.assertEqual(len(q.list_jobs(self.root, "pending")), 1)


class ParseTests(unittest.TestCase):
    def test_parse_variants(self):
        raw = {"status": "dispatched", "conversation_id": "c_1"}
        self.assertEqual(q.parse_executor_output(json.dumps(raw))["conversation_id"], "c_1")
        env = {"conversation_id": "x", "status": "SUCCESS", "response": "ok:\n" + json.dumps(raw)}
        self.assertEqual(q.parse_executor_output(json.dumps(env))["status"], "dispatched")
        env2 = {"status": "SUCCESS", "response": raw}
        self.assertEqual(q.parse_executor_output(json.dumps(env2))["conversation_id"], "c_1")
        env3 = {"status": "SUCCESS", "response": "", "structured_output": raw}
        self.assertEqual(q.parse_executor_output(json.dumps(env3))["conversation_id"], "c_1")
        self.assertEqual(q.parse_executor_output(json.dumps({"status": "renamed", "conversation_id": "c_2"}))["status"], "renamed")
        self.assertIsNone(q.parse_executor_output(""))
        self.assertIsNone(q.parse_executor_output("not json"))
        self.assertIsNone(q.parse_executor_output(json.dumps({"status": "SUCCESS", "response": "hello"})))
        self.assertEqual(
            q.extract_executor_error(json.dumps({"status": "ERROR", "error": "Third-party quota reached."})),
            "Third-party quota reached.",
        )
        self.assertEqual(
            q.extract_executor_error(json.dumps({"status": "SUCCESS", "denied_actions": [{"action": "command", "display_name": "Bash"}]})),
            "denied_actions: Bash",
        )
        self.assertEqual(q.extract_executor_error("plain output"), "")

    def test_executor_prompt_mentions_overrides(self):
        job = {"id": "q_1", "title": "[进行中][A]b", "dir": "/tmp/x", "branch": "", "needs_home": True, "extra_dirs": []}
        text = q.build_executor_prompt(job, Path("/tmp/p.txt"))
        for needle in ("inject-prompt q_1", "phase q_1 submitted", "[进行中][A]b", "禁止运行 `gemini-dispatch-guard"):
            self.assertIn(needle, text)
        self.assertIn(str(Path.home()), text)


if __name__ == "__main__":
    unittest.main()
