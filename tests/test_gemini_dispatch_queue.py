#!/usr/bin/env python3
"""Unit tests for gemini_dispatch_queue.py using an isolated temporary state dir (no Gemini UI, no agy)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
_SKILL_SCRIPTS_DIR = SCRIPT_DIR.parent / "skills" / "gemini-task-dispatch" / "scripts"
if not (SCRIPT_DIR / "gemini_dispatch_queue.py").exists() and _SKILL_SCRIPTS_DIR.exists():
    SCRIPT_DIR = _SKILL_SCRIPTS_DIR
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import gemini_dispatch_queue as q  # noqa: E402


def add_args(**kw):
    base = dict(
        title="[进行中][Demo]任务A",
        dir="",
        prompt_b64=None,
        prompt_file=None,
        prompt="do the thing",
        branch="",
        owner="t",
        priority=0,
        urgent=False,
        needs_home=True,
        no_home=False,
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
        pending = q.list_jobs(self.root, "pending")
        self.assertEqual([j for j in pending if q.job_kind(j) == "dispatch"], [])
        self.assertEqual(len(pending), 2)
        self.assertTrue(all(j.get("kind") == "rename" and j.get("owner") == "post-dispatch-verify" for j in pending))
        self.assertTrue(all(float(j.get("not_before", 0)) > time.time() for j in pending))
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

    def test_screen_locked_native_ax_bypass_when_ax_readable(self) -> None:
        opts = q.Options(backend="auto", executor=None, ignore_runtime_config=False)
        with (
            mock.patch.object(q, "probe_screen_locked", return_value=True),
            mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"),
            mock.patch.object(
                q, "probe_native_ax_readable_when_locked", return_value=(True, "sidebar_count=5")
            ) as m_probe,
        ):
            gates = q.evaluate_global_gates(opts)
        m_probe.assert_called_once()
        self.assertEqual(gates["hard_blocked_by"], [])
        self.assertEqual(gates["blocked_by"], [])
        sl = gates["details"]["screen_locked"]
        self.assertTrue(sl["locked"])
        self.assertTrue(sl["bypassed"])
        self.assertTrue(sl["ax_readable"])
        self.assertEqual(sl["backend"], "native-ax")

    def test_screen_locked_native_ax_blocks_when_ax_unreadable(self) -> None:
        opts = q.Options(backend="native-ax", executor=None, ignore_runtime_config=False)
        with (
            mock.patch.object(q, "probe_screen_locked", return_value=True),
            mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"),
            mock.patch.object(
                q, "probe_native_ax_readable_when_locked", return_value=(False, "empty_ax_tree")
            ),
        ):
            gates = q.evaluate_global_gates(opts)
        self.assertIn("screen_locked", gates["hard_blocked_by"])
        self.assertIn("screen_locked", gates["blocked_by"])
        sl = gates["details"]["screen_locked"]
        self.assertTrue(sl["locked"])
        self.assertFalse(sl["bypassed"])
        self.assertFalse(sl["ax_readable"])

    def test_screen_locked_config_toggle_and_env_override(self) -> None:
        parser = q.build_parser()
        rc0, st0 = q.cmd_config(parser.parse_args(["config", "--show"]))
        self.assertEqual(rc0, 0)
        self.assertTrue(st0["effective_allow_screen_locked"])
        self.assertEqual(st0["allow_screen_locked_source"], "default")

        rc_off, st_off = q.cmd_config(parser.parse_args(["config", "--allow-screen-locked", "off"]))
        self.assertEqual(rc_off, 0)
        self.assertIs(q.load_runtime_config().get("allow_screen_locked"), False)
        self.assertFalse(st_off["effective_allow_screen_locked"])
        self.assertEqual(st_off["allow_screen_locked_source"], "queue_config")

        opts = q.Options(backend="auto", executor=None)
        with (
            mock.patch.object(q, "probe_screen_locked", return_value=True),
            mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"),
            mock.patch.object(q, "probe_native_ax_readable_when_locked", return_value=(True, "sidebar_count=5")) as m_probe,
        ):
            gates_off = q.evaluate_global_gates(opts)
        m_probe.assert_not_called()
        self.assertIn("screen_locked", gates_off["hard_blocked_by"])

        rc_tog, st_tog = q.cmd_config(parser.parse_args(["config", "--allow-screen-locked", "toggle"]))
        self.assertEqual(rc_tog, 0)
        self.assertTrue(st_tog["effective_allow_screen_locked"])

        with mock.patch.dict(os.environ, {"GEMINI_QUEUE_ALLOW_SCREEN_LOCKED": "0"}):
            en_env, src_env = q.resolve_effective_allow_screen_locked()
        self.assertFalse(en_env)
        self.assertEqual(src_env, "env")

        # Sanitization ignores non-bool allow_screen_locked values
        q.write_json_atomic(q.queue_config_path(), {"allow_screen_locked": "invalid"})
        self.assertNotIn("allow_screen_locked", q.load_runtime_config())

        rc_clr, st_clr = q.cmd_config(parser.parse_args(["config", "--clear-allow-screen-locked"]))
        self.assertEqual(rc_clr, 0)
        self.assertIsNone(st_clr["allow_screen_locked"])
        self.assertTrue(st_clr["effective_allow_screen_locked"])
        self.assertEqual(st_clr["allow_screen_locked_source"], "default")

    def test_screen_locked_forbids_focus_elevation_and_cua_fallback(self) -> None:
        calls: list[list[str]] = []

        def fake_ax(args: list[str], timeout_s: float = 25.0):
            calls.append(list(args))
            return 1, {"ok": False, "code": "needs_focus", "error": "NSOpenPanel requires foreground focus"}, ""

        with (
            mock.patch.object(q, "probe_screen_locked", return_value=True),
            mock.patch.object(q, "probe_idle_seconds", return_value=9999.0),
            mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_ax),
            mock.patch.object(q, "resolve_cua_bin", return_value="/usr/local/bin/cua"),
            mock.patch.object(q, "resolve_effective_allow_cua_fallback", return_value=(True, "test")),
        ):
            rc, data, _, deferred_focus = q._run_gemini_allow_with_focus_policy(
                ["--ax-dispatch", "--dir", str(self.workdir)],
                {"id": "q_locked_test", "urgent": True},
                timeout_s=10.0,
            )
            self.assertEqual(rc, 1)
            self.assertTrue(deferred_focus)
            self.assertEqual(data.get("status"), "deferred_needs_focus")
            self.assertIn("screen_locked:", str(data.get("detail") or ""))
            self.assertEqual(len(calls), 1)
            self.assertIn("--no-focus-steal", calls[0])
            self.assertNotIn("--allow-focus-steal", calls[0])
            self.assertFalse(q.should_fallback_native_ax_to_cua("auto", "ax_failed"))

    def test_screen_locked_mid_drain_no_chat_window_defers_without_burning_attempt(self) -> None:
        def fake_ax_no_chat_win(args: list[str], timeout_s: float = 25.0):
            return 1, {"ok": False, "code": "no_chat_window", "error": "no readable Gemini.app chat window"}, ""

        with (
            mock.patch.object(q, "probe_screen_locked", return_value=True),
            mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_ax_no_chat_win),
        ):
            rc, data, _, deferred_focus = q._run_gemini_allow_with_focus_policy(
                ["--ax-dispatch", "--dir", str(self.workdir)],
                {"id": "q_locked_no_chat_win"},
                timeout_s=10.0,
            )
            self.assertEqual(rc, 1)
            self.assertTrue(deferred_focus)
            self.assertEqual(data.get("status"), "deferred_needs_focus")
            self.assertEqual(data.get("code"), "no_chat_window")
            self.assertIn("screen_locked:", str(data.get("detail") or ""))

    def test_model_quota_blocks_same_model_but_allows_other_models_even_with_ignore_quota(self) -> None:
        parser = q.build_parser()
        q.cmd_config(parser.parse_args(["config", "--ignore-quota", "on"]))
        w1 = self.base / "wt_c1"
        w2 = self.base / "wt_c2"
        w3 = self.base / "wt_n1"
        for wp in (w1, w2, w3):
            wp.mkdir(parents=True, exist_ok=True)
        _, r_c1 = q.cmd_add(add_args(title="[进行中][Demo]Carbon1", dir=str(w1), prompt="c1", model="carbon"))
        _, r_c2 = q.cmd_add(add_args(title="[进行中][Demo]Carbon2", dir=str(w2), prompt="c2", model="carbon"))
        _, r_n1 = q.cmd_add(add_args(title="[进行中][Demo]Neon1", dir=str(w3), prompt="n1", model="neon"))

        calls: list[str] = []

        def fake_allow(args: list[str], timeout_s: float = 25.0):
            model_arg = args[args.index("--model") + 1] if "--model" in args else ""
            calls.append(model_arg)
            if model_arg == "carbon":
                return 1, {
                    "ok": False,
                    "status": "quota_exhausted",
                    "code": "model_quota_exhausted",
                    "model": "carbon",
                    "error": "model carbon usage limit reached",
                }, "model carbon usage limit reached"
            return 0, {
                "ok": True,
                "status": "dispatched",
                "conversation_id": "c_neon_ok",
                "title": "[进行中][Demo]Neon1",
                "model": "neon",
                "renamed": True,
            }, ""

        with (
            mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"),
            mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow),
        ):
            summary = q.drain(q.Options(max_jobs=10, use_guard=False, use_agent_display=False, backend="native-ax"))

        self.assertEqual(calls, ["carbon", "neon"])
        self.assertEqual(summary["skipped"].get(r_c2["id"]), "model_blocked:carbon:quota_exhausted")
        self.assertTrue(q.job_file(self.root, "pending", r_c1["id"]).exists())
        self.assertTrue(q.job_file(self.root, "pending", r_c2["id"]).exists())
        self.assertTrue(q.job_file(self.root, "done", r_n1["id"]).exists())
        c1_job = q.read_json(q.job_file(self.root, "pending", r_c1["id"]))
        assert c1_job is not None
        self.assertEqual(c1_job["attempts"], 0)
        self.assertEqual(list(q.load_active_model_blocks().keys()), ["carbon"])

        rc_rl, res_rl = q.cmd_resume_limit(parser.parse_args(["resume-limit"]))
        self.assertEqual(rc_rl, 0)
        self.assertIn("carbon", res_rl["cleared_model_blocks"])
        self.assertEqual(q.load_active_model_blocks(), {})

    def test_model_not_found_stops_job_and_all_same_model_jobs_without_retries(self) -> None:
        parser = q.build_parser()
        w1 = self.base / "wt_h1"
        w2 = self.base / "wt_h2"
        w3 = self.base / "wt_n2"
        for wp in (w1, w2, w3):
            wp.mkdir(parents=True, exist_ok=True)
        _, r_h1 = q.cmd_add(add_args(title="[进行中][Demo]Helium1", dir=str(w1), prompt="h1", model="helium"))
        _, r_h2 = q.cmd_add(add_args(title="[进行中][Demo]Helium2", dir=str(w2), prompt="h2", model="helium"))
        _, r_n2 = q.cmd_add(add_args(title="[进行中][Demo]Neon2", dir=str(w3), prompt="n2", model="neon"))

        calls: list[str] = []

        def fake_allow(args: list[str], timeout_s: float = 25.0):
            model_arg = args[args.index("--model") + 1] if "--model" in args else ""
            calls.append(model_arg)
            if model_arg == "helium":
                return 1, {
                    "ok": False,
                    "status": "model_unavailable",
                    "code": "model_not_found",
                    "model": "helium",
                    "error": "model 'helium' not found in model selector (available: carbon,neon)",
                }, "model 'helium' not found"
            return 0, {
                "ok": True,
                "status": "dispatched",
                "conversation_id": "c_neon_ok2",
                "title": "[进行中][Demo]Neon2",
                "model": "neon",
                "renamed": True,
            }, ""

        with (
            mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"),
            mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow),
        ):
            s1 = q.drain(q.Options(max_jobs=10, use_guard=False, use_agent_display=False, backend="native-ax"))
            s2 = q.drain(q.Options(max_jobs=10, use_guard=False, use_agent_display=False, backend="native-ax"))

        self.assertEqual(calls, ["helium", "neon"])
        self.assertEqual(s1["skipped"].get(r_h2["id"]), "model_blocked:helium:model_not_found")
        self.assertEqual(s2["blocked_by"], ["model_blocked:helium:model_not_found"])
        self.assertTrue(q.job_file(self.root, "pending", r_h1["id"]).exists())
        self.assertTrue(q.job_file(self.root, "pending", r_h2["id"]).exists())
        self.assertFalse(q.job_file(self.root, "failed", r_h1["id"]).exists())
        self.assertTrue(q.job_file(self.root, "done", r_n2["id"]).exists())
        h1_job = q.read_json(q.job_file(self.root, "pending", r_h1["id"]))
        assert h1_job is not None
        self.assertEqual(h1_job["attempts"], 0)

        rc_ub, res_ub = q.cmd_unblock_model(parser.parse_args(["unblock-model", "helium"]))
        self.assertEqual(rc_ub, 0)
        self.assertEqual(res_ub["cleared"], ["helium"])
        self.assertEqual(q.load_active_model_blocks(), {})

    def test_global_quota_with_ignore_quota_blocks_hard_banner_loop(self) -> None:
        parser = q.build_parser()
        q.cmd_config(parser.parse_args(["config", "--ignore-quota", "on"]))
        _, r_def = q.cmd_add(add_args(title="[进行中][Demo]GlobalBanner", dir=str(self.workdir), prompt="g1"))
        def_job = q.read_json(q.job_file(self.root, "pending", r_def["id"]))
        assert def_job is not None

        def fake_banner(args: list[str], timeout_s: float = 25.0):
            return 1, {
                "ok": False,
                "status": "quota_exhausted",
                "code": "quota_exhausted",
                "error": "Folders button disabled in Task mode",
            }, "Folders button disabled in Task mode"

        with (
            mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"),
            mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_banner),
            mock.patch.object(q, "mark_quota") as m_quota,
        ):
            out = q.run_job(self.root, def_job, q.Options(use_guard=False, use_agent_display=False, backend="native-ax"))

        self.assertEqual(out["outcome"], "quota")
        m_quota.assert_called_once()
        blocks = q.load_active_model_blocks()
        self.assertIn("__default__", blocks)
        self.assertEqual(blocks["__default__"]["reason"], "quota_exhausted")

    def test_drain_yields_umbrella_guard_when_chatstore_updates(self) -> None:
        w1 = self.base / "wt_y1"
        w2 = self.base / "wt_y2"
        w1.mkdir(parents=True, exist_ok=True)
        w2.mkdir(parents=True, exist_ok=True)
        _, r1 = q.cmd_add(add_args(title="[进行中][Demo]Yield1", dir=str(w1), prompt="y1"))
        _, r2 = q.cmd_add(add_args(title="[进行中][Demo]Yield2", dir=str(w2), prompt="y2"))
        stop_file = self.base / "STOP"
        guard_calls: list[str] = []

        class FakeGuard:
            @staticmethod
            def get_paths():
                return {"lock_file": self.base / "g.lock", "queue_file": self.base / "g.json", "stop_file": stop_file}

            @staticmethod
            @contextlib.contextmanager
            def state_lock(_p):
                yield

            @staticmethod
            def load_state(_p):
                return {"tasks": [], "paused_by_guard": False}

            @staticmethod
            def prune_stale(_st, now=0.0):
                pass

            @staticmethod
            def is_guard_owned_stop_file(_sf):
                return False

            @staticmethod
            def finalize_empty_queue(_st, _sf):
                pass

            @staticmethod
            def save_state(_p, _st):
                pass

            @staticmethod
            def cmd_begin(_ns):
                guard_calls.append("begin")
                stop_file.write_text("1", encoding="utf-8")
                return {"blocked_by_quota": False}

            @staticmethod
            def cmd_heartbeat(_ns):
                guard_calls.append("hb")

            @staticmethod
            def cmd_end(_ns):
                guard_calls.append("end")
                stop_file.unlink(missing_ok=True)

        mtimes = iter([100.0, 105.0])

        def fake_native(job, pfile, opts):
            return 0, json.dumps({"status": "dispatched", "conversation_id": f"c_{job['id']}", "renamed": True})

        with (
            mock.patch.object(q, "guard", FakeGuard),
            mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"),
            mock.patch.object(q, "native_ax_dispatch_executor", side_effect=fake_native),
            mock.patch.object(q, "_latest_chatstore_mtime", side_effect=lambda: next(mtimes, 105.0)),
        ):
            summary = q.drain(q.Options(max_jobs=5, use_guard=True, use_agent_display=False, backend="native-ax"))
            self.assertEqual(len(summary["processed"]), 1)
            self.assertTrue(summary.get("yielded_for_gemini_allow"))
            self.assertIn("end", guard_calls)
            self.assertFalse(stop_file.exists())
            self.assertTrue(q.job_file(self.root, "done", r1["id"]).exists())
            self.assertTrue(q.job_file(self.root, "pending", r2["id"]).exists())

            calls_before_cooldown = len(guard_calls)
            summary2 = q.drain(q.Options(max_jobs=5, use_guard=True, use_agent_display=False, backend="native-ax"))
            self.assertEqual(summary2["processed"], [])
            self.assertTrue(summary2.get("yielded_for_gemini_allow"))
            self.assertTrue((summary2.get("blocked_by") or [""])[0].startswith("guard_yield_cooldown("))
            self.assertEqual(len(guard_calls), calls_before_cooldown)

    def test_focus_policy_uses_pre_call_idle_when_cgevent_resets_hid_idle(self) -> None:
        idles = iter([120.0, 3.5])
        calls: list[list[str]] = []

        def fake_ax(args: list[str], timeout_s: float = 25.0):
            calls.append(list(args))
            if "--no-focus-steal" in args:
                return 1, {"ok": False, "code": "needs_focus", "error": "context menu Rename/重命名 requires focus"}, ""
            return 0, {"ok": True, "status": "renamed", "conversation_id": "c_idle_test", "title": "[已完成][Demo]test"}, ""

        with (
            mock.patch.object(q, "probe_screen_locked", return_value=False),
            mock.patch.object(q, "probe_idle_seconds", side_effect=lambda: next(idles, 3.5)),
            mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_ax),
        ):
            rc, data, _, deferred_focus = q._run_gemini_allow_with_focus_policy(
                ["--ax-rename", "--conv-id", "c_idle_test", "--title", "[已完成][Demo]test"],
                {"id": "q_idle_test", "urgent": False},
                timeout_s=10.0,
            )

        self.assertEqual(rc, 0)
        self.assertFalse(deferred_focus)
        self.assertTrue(data.get("ok"))
        self.assertEqual(len(calls), 2)
        self.assertIn("--no-focus-steal", calls[0])
        self.assertIn("--allow-focus-steal", calls[1])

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
        self.assertEqual(guard_calls, [True, True])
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

    def test_resolve_windows_filters_chrome_and_uses_pid_only(self):
        calls: list[tuple[str, dict]] = []

        def fake_cua(tool, payload, timeout_s=20.0):
            calls.append((tool, payload))
            if tool == "list_apps":
                return True, {
                    "apps": [
                        {"bundle_id": "com.google.Chrome", "pid": 555, "name": "Google Chrome"},
                        {"bundle_id": "com.google.GeminiMacOS", "pid": 777, "name": "Gemini"},
                    ]
                }, ""
            if tool == "list_windows":
                self.assertNotIn("app", payload)
                self.assertEqual(payload.get("pid"), 777)
                return True, {
                    "windows": [
                        {"pid": 555, "bundle_id": "com.google.Chrome", "window_id": 999, "title": "Gemini - Google Chrome", "width": 1600, "is_on_screen": True},
                        {"pid": 777, "bundle_id": "com.google.GeminiMacOS", "window_id": 887, "title": "Settings", "width": 600, "is_on_screen": True},
                        {"pid": 777, "bundle_id": "com.google.GeminiMacOS", "window_id": 888, "title": "Gemini", "width": 1200, "is_on_screen": True},
                    ]
                }, ""
            return False, {}, "should not be called"

        with mock.patch.object(q, "probe_gemini_pids", return_value=set()), \
             mock.patch.object(q, "cua_call", side_effect=fake_cua):
            pid, wins, err = q._resolve_gemini_windows("sess-test")
        self.assertEqual(pid, 777)
        self.assertEqual([w["window_id"] for w in wins], [888])
        self.assertEqual(err, "")
        self.assertEqual([c[0] for c in calls], ["list_apps", "list_windows"])

        # When pgrep already finds native Gemini PID, skip list_apps and query list_windows({pid}) directly
        calls.clear()
        with mock.patch.object(q, "probe_gemini_pids", return_value={777}), \
             mock.patch.object(q, "cua_call", side_effect=fake_cua):
            pid2, wins2, err2 = q._resolve_gemini_windows("sess-test2")
        self.assertEqual(pid2, 777)
        self.assertEqual([w["window_id"] for w in wins2], [888])
        self.assertEqual(err2, "")
        self.assertEqual([c[0] for c in calls], ["list_windows"])

    def test_in_place_workspace_does_not_park_or_open_secondary_window(self):
        called_tools: list[str] = []

        def fake_cua(tool, payload, timeout_s=20.0):
            called_tools.append(tool)
            if tool == "list_windows":
                return True, {
                    "windows": [
                        {"pid": 777, "bundle_id": "com.google.GeminiMacOS", "window_id": 100, "title": "Ghost", "width": 1400, "is_on_screen": False},
                        {"pid": 777, "bundle_id": "com.google.GeminiMacOS", "window_id": 101, "title": "Gemini", "width": 1200, "is_on_screen": True},
                    ]
                }, ""
            if tool == "get_window_state":
                if payload.get("window_id") == 100:
                    return True, {"elements": [], "tree_markdown": ""}, ""
                return True, {
                    "snapshot_id": "s10",
                    "tree_markdown": "\n".join(
                        [
                            "  - [s10:1] AXButton (New chat)",
                            "  - [s10:2] AXButton ([管理] BitDance) [id=sidebar.conversation.c_parent selected]",
                            '  - [s10:3] AXTextArea (Assign a task) [id=chat_input_text_field]',
                        ]
                    ),
                }, ""
            return True, {}, ""

        with mock.patch.object(q, "resolve_cua_bin", return_value="/fake/cua"), \
             mock.patch.object(q, "probe_gemini_pids", return_value={777}), \
             mock.patch.object(q, "cua_call", side_effect=fake_cua):
            with q.offscreen_gemini_workspace("job1", enabled=True) as wctx:
                self.assertEqual(wctx["pid"], 777)
                self.assertEqual(wctx["window_id"], 101)
                self.assertFalse(wctx["parked"])
                self.assertFalse(wctx["secondary_window"])
                self.assertEqual(wctx["parent_conv_ident"], "sidebar.conversation.c_parent")

        for forbidden in ("agent_display", "set_window_frame", "invoke_menu", "hotkey"):
            self.assertNotIn(forbidden, called_tools)
        self.assertIn("click", called_tools)  # restored parent_conv_ident
        self.assertIn("end_session", called_tools)

    def test_cua_direct_executor_aborts_on_empty_ax_tree_without_hotkey(self):
        called_tools: list[str] = []

        def fake_cua(tool, payload, timeout_s=20.0):
            called_tools.append(tool)
            if tool == "get_window_state":
                return True, {"elements": [], "tree_markdown": ""}, ""
            return True, {}, ""

        job = {"id": "q_empty", "title": "[进行中][Demo]x", "dir": str(self.workdir), "prompt": "hi"}
        with mock.patch.object(q, "cua_call", side_effect=fake_cua):
            rc, out = q.cua_direct_executor(
                job,
                self.base / "p.txt",
                self.opts(None),
                {"pid": 777, "window_id": 101, "cua_session": "s-empty"},
            )
        self.assertEqual(rc, 1)
        self.assertIn("initial AX tree empty", out)
        self.assertNotIn("hotkey", called_tools)

    def test_read_elements_merges_tree_markdown_when_elements_strip_identifiers(self):
        # Simulates cua-driver returning elements[] without AXIdentifier while tree_markdown has full [id=...] & [sXXXX:NN]
        real_state = {
            "snapshot_id": "s0042",
            "elements": [
                {"role": "AXButton", "label": "[进行中][BitDance]R44A, In progress"},
                {"role": "AXButton", "name": "Folders", "enabled": True},
                {"role": "AXButton", "title": "Task", "attributes": {"AXIdentifier": "chat-input-mode-assign"}, "ref": "s0042:30"},
                {"role": "AXTextArea", "description": "Assign a task", "token": "s0042:31"},
                {"role": "AXButton", "label": "Submit (Return)", "token": "s0042:32", "enabled": True},
            ],
            "tree_markdown": "\n".join(
                [
                    "  - [s0042:26] AXButton ([进行中][BitDance]R44A, In progress) [id=sidebar.conversation.c_644a3590ff0941e5 selected]",
                    '  - [s0042:29] AXButton "Folders" [id=folders_button enabled=true]',
                    "  - [s0042:30] AXButton (Task) [id=chat-input-mode-assign]",
                    '  - [s0042:31] AXTextArea (Assign a task) [id=chat_input_text_field value="hello"]',
                    "  - [s0042:32] AXButton (Submit (Return)) [id=send_button enabled=true]",
                ]
            ),
        }

        def fake_cua(tool, payload, timeout_s=20.0):
            self.assertEqual(tool, "get_window_state")
            self.assertNotIn("tree_format", payload)
            return True, real_state, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua):
            ok, els, _ = q._read_elements(777, 101, "sess-md", query="sidebar.conversation.")

        self.assertTrue(ok)
        by_id = {q._el_ident(e): e for e in els if q._el_ident(e)}
        self.assertIn("sidebar.conversation.c_644a3590ff0941e5", by_id)
        self.assertEqual(by_id["sidebar.conversation.c_644a3590ff0941e5"]["element_token"], "s0042:26")
        self.assertTrue(by_id["sidebar.conversation.c_644a3590ff0941e5"]["selected"])
        self.assertEqual(by_id["folders_button"]["element_token"], "s0042:29")
        self.assertEqual(by_id["chat-input-mode-assign"]["element_token"], "s0042:30")
        self.assertEqual(by_id["chat_input_text_field"]["element_token"], "s0042:31")
        self.assertEqual(by_id["send_button"]["element_token"], "s0042:32")
        composer, send_btn = q._find_composer_and_send(els)
        self.assertIsNotNone(composer)
        self.assertIsNotNone(send_btn)
        self.assertEqual(send_btn["element_token"], "s0042:32")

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

    def test_is_already_in_task_mode_guard(self):
        self.assertTrue(q._is_already_in_task_mode({"value": "Switch to chat (⌘.)", "identifier": "chat-input-mode-assign"}))
        self.assertTrue(q._is_already_in_task_mode({"help": "切换到对话 (⌘.)"}))
        self.assertFalse(q._is_already_in_task_mode({"value": "Switch to task (⌘.)", "identifier": "chat-input-mode-assign"}))
        self.assertFalse(q._is_already_in_task_mode(None))

    def test_find_folder_menu_button_structural_slot(self):
        els = [
            {"role": "AXButton", "label": "Attach", "element_token": "s1:169"},
            {"role": "AXButton", "label": "Remove", "element_token": "s1:170"},
            {"role": "AXButton", "label": "gemini-allow", "element_token": "s1:171"},
            {"role": "AXButton", "label": "Share screen", "element_token": "s1:172"},
            {"role": "AXButton", "label": "Submit", "identifier": "send_button", "element_token": "s1:175"},
        ]
        btn, is_exact = q._find_folder_menu_button(els)
        self.assertIsNotNone(btn)
        self.assertFalse(is_exact)
        self.assertEqual(btn["label"], "gemini-allow")

    def test_parse_tree_markdown_escaped_quotes_and_newlines(self):
        md = '[167] AXScrollArea = "line1\\n\\"quoted\\" text" [s1:167]\n[177] AXButton (Task) [id=chat-input-mode-assign help="Switch to chat (⌘.)"] [s1:177]'
        parsed = q._parse_tree_markdown_elements(md, snapshot_id="s1")
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["value"], 'line1\n"quoted" text')
        self.assertEqual(parsed[1]["identifier"], "chat-input-mode-assign")
        self.assertEqual(parsed[1]["value"], "Switch to chat (⌘.)")

    def test_strip_status_prefix_body_match(self):
        els = [
            {
                "role": "AXButton",
                "identifier": "sidebar.conversation.c_abc123",
                "label": "[进行中][BitDance]R44A PortalCream Offset+Bloom",
                "element_token": "s1:22",
            }
        ]
        hit = q._find_sidebar_target_row(
            els,
            conv_id="c_other",
            match_title="",
            target_title="[已完成][BitDance]R44A PortalCream Offset+Bloom",
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit["identifier"], "sidebar.conversation.c_abc123")

    def test_extract_draft_ignores_describe_a_task_placeholder(self):
        els = [
            {
                "role": "AXTextArea",
                "identifier": "chat_input_text_field",
                "value": "Describe a task",
                "element_token": "s1:168",
            },
            {
                "role": "AXButton",
                "identifier": "send_button",
                "label": "Submit",
                "enabled": True,
                "element_token": "s1:175",
            },
        ]
        has_draft, _, _ = q._extract_draft_and_convs(els)
        self.assertFalse(has_draft)

    def test_parse_tree_markdown_multiline_sidebar_row_and_markdown_match(self):
        md = (
            '- [12] AXRow "请在干净隔离工作区 `/Users/lincoln/TypewriterKeyboard`\n'
            '1. 合并 **feat/a** 与 __feat/b__\n'
            '2. # 跑全量测试\n'
            '4. 汇报最终主干 SHA..." [id=sidebar.conversation.c_dbd085ef89cd1636] [s1:12]\n'
            '- [13] AXRow "[已完成][Demo]普通单行会话" [id=sidebar.conversation.c_single01] [s1:13]\n'
        )
        els = q._parse_tree_markdown_elements(md, snapshot_id="s1")
        self.assertEqual(len(els), 2)
        self.assertEqual(els[0]["identifier"], "sidebar.conversation.c_dbd085ef89cd1636")
        self.assertEqual(els[0]["element_token"], "s1:12")
        self.assertIn("请在干净隔离工作区", els[0]["label"])
        self.assertIn("汇报最终主干 SHA", els[0]["label"])

        hit_by_id = q._find_sidebar_target_row(els, "c_dbd085ef89cd1636", "", "[进行中][TypewriterKeyboard]双分支合入")
        self.assertIsNotNone(hit_by_id)
        self.assertEqual(hit_by_id["element_token"], "s1:12")

        hit_by_norm = q._find_sidebar_target_row(
            els,
            "",
            "请在干净隔离工作区 /Users/lincoln/TypewriterKeyboard 1. 合并 feat/a 与 feat/b",
            "[进行中][TypewriterKeyboard]双分支合入",
        )
        self.assertIsNotNone(hit_by_norm)
        self.assertEqual(hit_by_norm["identifier"], "sidebar.conversation.c_dbd085ef89cd1636")

    def test_menu_item_matches_folder_and_chip_strict_home_vs_subdir(self):
        home = "/Users/lincoln"
        subdir = "/Users/lincoln/gemini-allow"
        self.assertFalse(q._menu_item_matches_folder("gemini-allow — /Users/lincoln/gemini-allow", home, home))
        self.assertTrue(q._menu_item_matches_folder("gemini-allow — /Users/lincoln/gemini-allow", subdir, home))
        self.assertTrue(q._menu_item_matches_folder("lincoln — /Users/lincoln", home, home))
        self.assertFalse(q._menu_item_matches_folder("~/gemini-allow", home, home))
        self.assertTrue(q._menu_item_matches_folder("~/gemini-allow", subdir, home))
        self.assertTrue(q._menu_item_matches_folder("~", home, home))
        self.assertTrue(q._menu_item_matches_folder("Home", home, home))
        self.assertTrue(q._menu_item_matches_folder("lincoln +10", home, home))
        self.assertFalse(q._menu_item_matches_folder("gemini-allow +2", home, home))
        # ConnectedFolderNSMenu 1.159.4 title + parent-path / ellipsized-path subtitle formats
        self.assertTrue(q._menu_item_matches_folder("lincoln.law /Users", "/Users/lincoln.law", "/Users/lincoln.law"))
        self.assertTrue(
            q._menu_item_matches_folder(
                "dev-dx-polish\n/Volumes/ORICO/Development/Github/pocket-platform/worktrees",
                "/Volumes/ORICO/Development/Github/pocket-platform/worktrees/dev-dx-polish",
                "/Users/lincoln.law",
            )
        )
        self.assertTrue(q._menu_item_matches_folder("gemini-allow — ~", "/Users/lincoln/gemini-allow", home))
        self.assertFalse(q._menu_item_matches_folder("gemini-allow — ~", home, home))
        self.assertTrue(
            q._menu_item_matches_folder(
                "dev-dx-polish /Volumes/ORICO/…/worktrees",
                "/Volumes/ORICO/Development/Github/pocket-platform/worktrees/dev-dx-polish",
                "/Users/lincoln.law",
            )
        )

        real_home = str(Path.home())
        real_home_name = Path.home().name
        real_sub = str(Path.home() / "gemini-allow")
        els_subdir_and_avatar = [
            {"role": "AXButton", "label": f"Google Account: {real_home_name}@gmail.com", "element_token": "s1:1"},
            {"role": "AXButton", "label": f"{real_home_name} 账号", "element_token": "s1:2"},
            {"role": "AXButton", "label": "gemini-allow", "element_token": "s1:3"},
            {"role": "AXButton", "label": f"gemini-allow — {real_sub}", "element_token": "s1:4"},
        ]
        self.assertFalse(q._folder_chip_attached(els_subdir_and_avatar, real_home))
        self.assertTrue(q._folder_chip_attached(els_subdir_and_avatar, real_sub))

        els_home_chip = [{"role": "AXButton", "label": real_home_name, "element_token": "s1:5"}]
        self.assertTrue(q._folder_chip_attached(els_home_chip, real_home))
        self.assertTrue(q._folder_chip_attached(els_home_chip, real_sub))

    def test_perform_sidebar_row_rename_cua_independent_popup_menu(self):
        target_row = {
            "role": "AXRow",
            "identifier": "sidebar.conversation.c_pop99",
            "label": "未重命名多行标题",
            "element_token": "s1:12",
        }
        target_title = "[进行中][Demo]弹窗菜单重命名验证"
        calls = []

        def fake_cua(tool, payload, timeout_s=10.0):
            calls.append((tool, payload))
            if tool == "click" and payload.get("button") == "right":
                return True, {}, ""
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 100, "is_on_screen": True}, {"window_id": 777, "is_on_screen": True}]}, ""
            if tool == "click" and payload.get("element_token") == "s2:4":
                return True, {}, ""
            if tool == "set_value":
                return True, {}, ""
            if tool == "click" and payload.get("element_token") == "s3:9":
                return True, {}, ""
            return True, {}, ""

        def fake_read(pid, win_id, session, **kwargs):
            qstr = kwargs.get("query") or ""
            if win_id == 777:
                return True, [{"role": "AXMenuItem", "label": "Rename", "element_token": "s2:4"}], ""
            if "Rename" in qstr or kwargs.get("since") == "latest":
                return True, [], ""
            if kwargs.get("max_depth") == 6 and not any(c[0] == "set_value" for c in calls):
                return True, [{"role": "AXTextField", "identifier": "rename_field", "label": "", "element_token": "s3:8"}], ""
            if kwargs.get("max_depth") == 6 and any(c[0] == "set_value" for c in calls):
                return True, [{"role": "AXButton", "identifier": "action-button-1", "label": "Rename", "enabled": True, "element_token": "s3:9"}], ""
            if "sidebar.conversation.c_pop99" in qstr:
                return True, [{"role": "AXRow", "identifier": "sidebar.conversation.c_pop99", "label": target_title, "selected": True, "element_token": "s4:12"}], ""
            return True, [], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep", return_value=None):
            ok, detail, cur_sel = q._perform_sidebar_row_rename_cua(42, 100, target_row, target_title, "sess-1")

        self.assertTrue(ok, detail)
        self.assertEqual(detail, "cua pure-background renamed")
        self.assertEqual(cur_sel, "sidebar.conversation.c_pop99")
        popup_clicks = [p for t, p in calls if t == "click" and p.get("element_token") == "s2:4"]
        self.assertEqual(len(popup_clicks), 1)
        self.assertEqual(popup_clicks[0]["target"]["window_id"], 777)

    def test_post_dispatch_verify_auto_enqueued_without_rename_recursion(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        work = Path(td.name) / "repo"
        work.mkdir()
        env = mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": td.name, "GEMINI_DISPATCH_QUEUE_LOG": str(Path(td.name) / "q.log")})
        env.start()
        self.addCleanup(env.stop)
        root = q.queue_root()
        q.ensure_dirs(root)

        rc, _ = q.cmd_add(
            argparse.Namespace(
                title="[进行中][Demo]防覆盖测试",
                dir=str(work),
                prompt="# **第一行** `提示词`\n第二行",
                prompt_file=None,
                needs_home=False,
                extra_dir=[],
                branch="",
                priority=10,
                urgent=False,
                depends_on=[],
                owner="tester",
                dedupe_key="",
                max_attempts=3,
                force=True,
                no_kick=True,
            )
        )
        self.assertEqual(rc, 0)
        job = q.list_jobs(root, "pending")[0]

        def fake_dispatch_exec(j, pfile, opts):
            return 0, json.dumps({"status": "dispatched", "conversation_id": "c_verify1", "title": j["title"]})

        opts = q.Options(
            use_guard=False,
            use_agent_display=False,
            executor=fake_dispatch_exec,
        )
        with mock.patch.object(q, "register_in_tracker", return_value=None):
            out = q.run_job(root, job, opts)
        self.assertEqual(out["outcome"], "dispatched")

        pending = q.list_jobs(root, "pending")
        self.assertEqual(len(pending), 1)
        vj = pending[0]
        self.assertEqual(vj["kind"], "rename")
        self.assertEqual(vj["owner"], "post-dispatch-verify")
        self.assertEqual(vj["priority"], 90)
        self.assertFalse(vj["close_tracker"])
        self.assertEqual(vj["conversation_id"], "c_verify1")
        self.assertEqual(vj["title"], "[进行中][Demo]防覆盖测试")
        self.assertEqual(vj["match_title"], "第一行 提示词")
        self.assertGreater(float(vj["not_before"]), time.time() + 5.0)

        # Running the rename job must NOT recursively enqueue another verify job
        vj["not_before"] = 0
        q.write_json_atomic(q.job_file(root, "pending", vj["id"]), vj)
        with mock.patch.object(
            q,
            "cua_rename_executor",
            return_value=(0, json.dumps({"status": "renamed", "conversation_id": "c_verify1", "title": vj["title"], "detail": "already renamed"})),
        ):
            cua_opts = q.Options(
                use_guard=False,
                use_agent_display=False,
                backend="cua",
            )
            out2 = q.run_job(root, vj, cua_opts)
        self.assertEqual(out2["outcome"], "renamed")
        self.assertEqual(q.list_jobs(root, "pending"), [])

    def test_rename_title_regex_supports_spaced_mgmt_and_cli_flag(self) -> None:
        self.assertIsNotNone(q.RENAME_TITLE_RE.match("[管理] Gemini Allow"))
        self.assertIsNotNone(q.RENAME_TITLE_RE.match("[管理][项目]总控"))
        self.assertIsNone(q.RENAME_TITLE_RE.match("[管理]"))
        self.assertIsNone(q.RENAME_TITLE_RE.match("[管理]   "))

        parser = q.build_parser()
        ns_default = parser.parse_args(["rename", "--conversation-id", "c_1", "--title", "[管理] Gemini Allow"])
        self.assertFalse(ns_default.allow_mgmt_rename)
        ns_allow = parser.parse_args(["rename", "--conversation-id", "c_1", "--title", "[管理] Gemini Allow", "--allow-mgmt-rename"])
        self.assertTrue(ns_allow.allow_mgmt_rename)

    def test_mgmt_immutability_firewall_across_layers(self) -> None:
        mgmt_row = {
            "identifier": "sidebar.conversation.c_d45a0b656b82eeaa",
            "label": "[管理] Gemini Allow",
            "element_token": "tok_mgmt",
        }
        misnamed_row = {
            "identifier": "sidebar.conversation.c_d45a0b656b82eeaa",
            "label": "[进行中][Demo]误改",
            "element_token": "tok_mis",
        }
        # Layer 3a: _find_sidebar_target_row never matches [管理] for non-[管理] target, even by exact conv_id or allow_mgmt_rename=True
        self.assertIsNone(
            q._find_sidebar_target_row([mgmt_row], "c_d45a0b656b82eeaa", "", "[进行中][Demo]Foo", allow_mgmt_rename=True)
        )
        # [管理] -> [管理] B requires allow_mgmt_rename=True
        self.assertIsNone(
            q._find_sidebar_target_row([mgmt_row], "c_d45a0b656b82eeaa", "", "[管理] Gemini Allow v2", allow_mgmt_rename=False)
        )
        self.assertIs(
            q._find_sidebar_target_row([mgmt_row], "c_d45a0b656b82eeaa", "", "[管理] Gemini Allow v2", allow_mgmt_rename=True),
            mgmt_row,
        )
        # Restoring a misnamed non-[管理] row back to [管理] Gemini Allow is allowed
        self.assertIs(
            q._find_sidebar_target_row([misnamed_row], "c_d45a0b656b82eeaa", "", "[管理] Gemini Allow", allow_mgmt_rename=False),
            misnamed_row,
        )

        # Layer 3b: _perform_sidebar_row_rename_cua hard-refuses without calling cua_call
        with mock.patch.object(q, "cua_call") as m_cua:
            ok1, det1, _ = q._perform_sidebar_row_rename_cua(123, 1, mgmt_row, "[进行中][Demo]Foo", "s1", allow_mgmt_rename=True)
            self.assertFalse(ok1)
            self.assertIn("refused_protected_mgmt:", det1)
            ok2, det2, _ = q._perform_sidebar_row_rename_cua(123, 1, mgmt_row, "[管理] New", "s1", allow_mgmt_rename=False)
            self.assertFalse(ok2)
            self.assertIn("refused_protected_mgmt:", det2)
            m_cua.assert_not_called()

        # Layer 3c: run_rename_job moves refused_protected_mgmt directly to failed without retry
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": td.name}):
            root = q.queue_root()
            q.ensure_dirs(root)
            rc, added = q.cmd_rename(
                argparse.Namespace(
                    conversation_id="c_d45a0b656b82eeaa",
                    match_title="",
                    title="[进行中][Demo]Foo",
                    allow_mgmt_rename=False,
                    close_tracker=False,
                    summary="",
                    owner="tester",
                    priority=50,
                    urgent=False,
                    depends_on=[],
                    dedupe_key="",
                    max_attempts=3,
                    force=True,
                )
            )
            self.assertEqual(rc, 0, added)
            job = q.read_json(q.job_file(root, "pending", added["id"]))
            opts = q.Options(
                use_guard=False,
                use_agent_display=False,
                executor=lambda j, p, o: (1, json.dumps({"status": "failed", "detail": "refused_protected_mgmt: blocked"})),
            )
            out = q.run_rename_job(root, job, opts)
            self.assertEqual(out["outcome"], "failed")
            self.assertEqual(q.list_jobs(root, "pending"), [])
            self.assertEqual(len(q.list_jobs(root, "failed")), 1)

    def test_is_eligible_new_conv_row_rejects_mgmt_and_tagged_rows(self) -> None:
        before = {"sidebar.conversation.c_old"}
        cases = [
            ({"identifier": "sidebar.conversation.c_old", "label": "fresh", "element_token": "t1"}, False),
            ({"identifier": "sidebar.conversation.c_parent", "label": "fresh", "element_token": "t2"}, False),
            ({"identifier": "sidebar.conversation.c_m", "label": "[管理] Gemini Allow", "element_token": "t3"}, False),
            ({"identifier": "sidebar.conversation.c_a", "label": "[进行中][P]Task", "element_token": "t4"}, False),
            ({"identifier": "sidebar.conversation.c_d", "label": "[已完成][P]Done", "element_token": "t5"}, False),
            ({"identifier": "sidebar.conversation.c_new", "label": "请帮我检查最新改动", "element_token": "t6"}, True),
        ]
        for el, expected in cases:
            self.assertEqual(
                q._is_eligible_new_conv_row(el, before, parent_conv_ident="sidebar.conversation.c_parent"),
                expected,
                msg=f"el={el}",
            )

    def test_perform_sidebar_row_rename_off_viewport_scroll_retry_and_no_perform_action(self) -> None:
        row = {
            "identifier": "sidebar.conversation.c_off1",
            "label": "BitDance Pocket R45B Optimization",
            "element_token": "tok_old",
        }
        called_tools: list[str] = []
        row_state = {"label": "BitDance Pocket R45B Optimization"}

        def fake_cua(tool: str, payload: dict, timeout_s: float = 10.0):
            called_tools.append(tool)
            if tool == "click" and payload.get("element_token") == "tok_old":
                return False, {}, "element_outside_target_window"
            if tool == "right_click" and payload.get("element_token") == "tok_old":
                return False, {}, "invalid_action_target"
            if tool == "scroll":
                return True, {}, ""
            if tool == "click" and payload.get("element_token") == "tok_new" and payload.get("button") == "right":
                return True, {}, ""
            if tool == "click" and payload.get("element_token") == "tok_rename_item":
                return True, {}, ""
            if tool == "set_value":
                row_state["label"] = str(payload.get("value") or row_state["label"])
                return True, {}, ""
            if tool == "press_key":
                return True, {}, ""
            return True, {}, ""

        def fake_read(pid, wid, session, **kwargs):
            qry = kwargs.get("query") or ""
            if qry == "sidebar.conversation.c_off1":
                return True, [{"identifier": "sidebar.conversation.c_off1", "label": row_state["label"], "element_token": "tok_new"}], ""
            if qry == "sidebar.conversation.":
                return True, [
                    {"identifier": "sidebar.conversation.c_vis", "label": "Visible", "element_token": "tok_vis"},
                    {"identifier": "sidebar.conversation.c_off1", "label": row_state["label"], "element_token": "tok_new"},
                ], ""
            if "Rename" in qry:
                return True, [{"role": "AXMenuItem", "label": "Rename", "element_token": "tok_rename_item"}], ""
            return True, [{"role": "AXTextField", "element_token": "tok_tf"}], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok, detail, _ = q._perform_sidebar_row_rename_cua(123, 1, row, "[已废弃][BitDance]R45B首轮漏挂目录中断", "s1")

        self.assertTrue(ok, detail)
        self.assertNotIn("perform_action", called_tools)
        self.assertIn("scroll", called_tools)

    def test_attach_folder_two_pass_role_priority_and_fallback_to_nsopenpanel(self) -> None:
        folder = "/Users/lincoln/myproj"
        state = {"attached": False, "clicked_tokens": [], "set_values": [], "got_cmd_shift_g": False}

        def fake_cua(tool: str, payload: dict, timeout_s: float = 10.0):
            if tool == "click":
                tok = payload.get("element_token")
                state["clicked_tokens"].append(tok)
                if tok == "tok_ok_btn":
                    state["attached"] = True
                return True, {}, ""
            if tool == "list_windows":
                if "tok_add_item" in state["clicked_tokens"]:
                    return True, {"windows": [{"window_id": 999, "pid": 123, "title": "Open", "identifier": "open-panel"}]}, ""
                return True, {"windows": [{"window_id": 200, "pid": 123, "layer": 101, "is_on_screen": True, "bounds": {"width": 400, "height": 500}}]}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                state["got_cmd_shift_g"] = True
                return True, {}, ""
            if tool == "set_value":
                state["set_values"].append((payload.get("element_token"), payload.get("value")))
                return True, {}, ""
            return True, {}, ""

        def fake_read(pid, wid, session, **kwargs):
            if wid == 999:
                # NSOpenPanel has a SearchField BEFORE PathTextField — must skip SearchField!
                els = [
                    {"role": "AXTextField", "identifier": "NSSearchField", "placeholder": "Search", "element_token": "tok_search"},
                    {"role": "AXButton", "identifier": "OKButton", "label": "Open", "element_token": "tok_ok_btn"},
                ]
                if state["got_cmd_shift_g"]:
                    els.append({"role": "AXTextField", "identifier": "PathTextField", "element_token": "tok_path_tf"})
                return True, els, ""
            if wid == 200:
                # Popup has AXStaticText BEFORE AXButton for same folder — Pass 1 must pick AXButton!
                return True, [
                    {"role": "AXStaticText", "label": "myproj", "element_token": "tok_static_recent"},
                    {"role": "AXButton", "label": "myproj", "element_token": "tok_btn_recent"},
                    {"role": "AXButton", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add_item"},
                ], ""
            if kwargs.get("query") == "action-button-1|Allow|允许":
                return True, [], ""
            # Main window composer read
            els = [{"role": "AXButton", "label": "Folders", "element_token": "tok_folders_btn", "enabled": True}]
            if state["attached"]:
                els.append({"role": "AXButton", "label": "myproj", "element_token": "tok_chip_myproj"})
            return True, els, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok, reason = q._attach_one_folder_cua(123, 1, folder, "s1")

        self.assertTrue(ok, reason)
        # Pass 1 picked interactive AXButton, NOT AXStaticText
        self.assertIn("tok_btn_recent", state["clicked_tokens"])
        self.assertNotIn("tok_static_recent", state["clicked_tokens"])
        # Because recent_item didn't attach chip, it fell through to Add new folder -> NSOpenPanel
        self.assertIn("tok_add_item", state["clicked_tokens"])
        # NSOpenPanel ignored NSSearchField and wrote into PathTextField
        self.assertEqual(state["set_values"], [("tok_path_tf", folder)])

    def test_default_needs_home_and_no_home_flag(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "fake_home"
            repo = fake_home / "repo"
            repo.mkdir(parents=True)
            state_dir = base / "state"
            parser = q.build_parser()
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home):
                args_default = parser.parse_args(["add", "--title", "[进行中][Demo]默认主目录", "--dir", str(repo), "--prompt", "check status"])
                rc1, res1 = q.cmd_add(args_default)
                self.assertEqual(rc1, 0, res1)
                job1 = q.read_json(q.job_file(q.queue_root(), "pending", res1["id"]))
                self.assertTrue(job1["needs_home"])
                self.assertIn(q.norm_dir(str(fake_home)), q._required_folders(job1))
                self.assertEqual(res1["attached_dirs"], q._required_folders(job1))

                args_no_home = parser.parse_args(["add", "--title", "[进行中][Demo]关闭主目录", "--dir", str(repo), "--prompt", "run unit tests", "--no-home"])
                rc2, res2 = q.cmd_add(args_no_home)
                self.assertEqual(rc2, 0, res2)
                job2 = q.read_json(q.job_file(q.queue_root(), "pending", res2["id"]))
                self.assertFalse(job2["needs_home"])
                self.assertNotIn(q.norm_dir(str(fake_home)), q._required_folders(job2))

    def test_preflight_dir_scan_validation_and_auto_mkdir(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "fake_home"
            repo = fake_home / "repo"
            ext_root = base / "ext_vol"
            ext_repo = ext_root / "sibling_repo"
            repo.mkdir(parents=True)
            ext_repo.mkdir(parents=True)
            state_dir = base / "state"

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home):
                # 1) External existing dir + non-existent child worktree auto-inferred into extra_dirs
                prompt_ext = f"请同步 {ext_repo} 并在 {ext_root}/new-wt-x 创建 worktree"
                rc_ext, res_ext = q.cmd_add(add_args(title="[进行中][Demo]外置目录推导", dir=str(repo), prompt=prompt_ext))
                self.assertEqual(rc_ext, 0, res_ext)
                job_ext = q.read_json(q.job_file(q.queue_root(), "pending", res_ext["id"]))
                self.assertIn(q.norm_dir(str(ext_repo)), job_ext["extra_dirs"])
                self.assertIn(q.norm_dir(str(ext_root)), job_ext["extra_dirs"])
                self.assertIn(q.norm_dir(str(ext_repo)), res_ext["attached_dirs"])
                self.assertIn(q.norm_dir(str(ext_root)), res_ext["auto_inferred_extra_dirs"])

                # 2) --no-home conflicts with ~/.ssh or git push -> rc == 2
                rc_ssh, res_ssh = q.cmd_add(add_args(title="[进行中][Demo]禁主目录冲突1", dir=str(repo), prompt="使用 ~/.ssh/id_ed25519 拉取", no_home=True))
                self.assertEqual(rc_ssh, 2)
                self.assertIn("pre-flight directory check failed", res_ssh["error"])

                rc_push, res_push = q.cmd_add(add_args(title="[进行中][Demo]禁主目录冲突2", dir=str(repo), prompt="完成后执行 git push origin main", no_home=True))
                self.assertEqual(rc_push, 2)
                self.assertIn("pre-flight directory check failed", res_push["error"])

                # 3) Non-existent explicit --extra-dir -> rc == 2
                missing_extra = str(base / "does_not_exist")
                rc_me, res_me = q.cmd_add(add_args(title="[进行中][Demo]缺失额外目录", dir=str(repo), extra_dir=[missing_extra]))
                self.assertEqual(rc_me, 2)
                self.assertIn("extra_dir not found", res_me["error"])

                # 4) --dir <fake_home>/tasks/new_slug auto-creates dir and succeeds
                auto_dir = fake_home / "tasks" / "new_slug"
                self.assertFalse(auto_dir.exists())
                rc_mk, res_mk = q.cmd_add(add_args(title="[进行中][Demo]自动建目录", dir=str(auto_dir), prompt="hello"))
                self.assertEqual(rc_mk, 0, res_mk)
                self.assertTrue(auto_dir.is_dir())

    def test_prompt_b64_standard_urlsafe_and_invalid(self):
        import base64

        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            repo = base / "repo"
            repo.mkdir()
            state_dir = base / "state"
            sample_text = "中文提示词\n第一行：kill -SIGTERM 123\n第二行：git push origin main & SIGKILL"
            std_b64 = base64.b64encode(sample_text.encode("utf-8")).decode("ascii")
            url_b64 = base64.urlsafe_b64encode(sample_text.encode("utf-8")).decode("ascii").rstrip("=")

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}):
                rc1, res1 = q.cmd_add(add_args(title="[进行中][Demo]标准B64", dir=str(repo), prompt=None, prompt_b64=std_b64))
                self.assertEqual(rc1, 0, res1)
                j1 = q.read_json(q.job_file(q.queue_root(), "pending", res1["id"]))
                self.assertEqual(j1["prompt"], sample_text)

                rc2, res2 = q.cmd_add(add_args(title="[进行中][Demo]URL安全B64", dir=str(repo), prompt=None, prompt_b64=url_b64, force=True))
                self.assertEqual(rc2, 0, res2)
                j2 = q.read_json(q.job_file(q.queue_root(), "pending", res2["id"]))
                self.assertEqual(j2["prompt"], sample_text)

                rc_bad, res_bad = q.cmd_add(add_args(title="[进行中][Demo]非法B64", dir=str(repo), prompt=None, prompt_b64="!!!not-base64!!!"))
                self.assertEqual(rc_bad, 2)
                self.assertIn("--prompt-b64", res_bad["error"])

    def test_attached_folder_chip_count_and_plus_one_verification(self):
        self.assertEqual(q._attached_folder_chip_count([{"role": "AXButton", "label": "Folders"}]), 0)
        self.assertEqual(q._attached_folder_chip_count([{"role": "AXButton", "label": "2 folders"}]), 2)
        self.assertEqual(q._attached_folder_chip_count([{"role": "AXButton", "label": "3 个文件夹"}]), 3)
        self.assertEqual(q._attached_folder_chip_count([{"role": "AXButton", "label": "pxc_stage +1"}]), 2)
        self.assertEqual(
            q._attached_folder_chip_count([
                {"role": "AXButton", "label": "Attach"},
                {"role": "AXButton", "label": "pxc_stage"},
                {"role": "AXButton", "label": "Choose model"},
            ]),
            1,
        )

        # Simulate pre-attached 'pxc_stage' (count=1) -> click recent_item -> 'pxc_stage +1' (count=2)
        folder = "/Users/lincoln"
        state = {"clicked_recent": False}

        def fake_cua(tool, params, timeout_s=10.0):
            if tool == "click" and params.get("element_token") == "tok_recent_home":
                state["clicked_recent"] = True
            return True, {}, ""

        def fake_read(pid, wid, session, **kwargs):
            qry = kwargs.get("query") or ""
            if "Add new folder" in qry:
                return True, [
                    {"role": "AXMenuItem", "label": "lincoln", "element_token": "tok_recent_home"},
                ], ""
            if qry == "action-button-1|Allow|允许":
                return True, [], ""
            chip_label = "pxc_stage +1" if state["clicked_recent"] else "pxc_stage"
            return True, [
                {"role": "AXButton", "label": "Attach", "element_token": "tok_attach"},
                {"role": "AXButton", "label": chip_label, "element_token": "tok_chip", "enabled": True},
                {"role": "AXButton", "label": "Choose model", "element_token": "tok_model"},
            ], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok, reason = q._attach_one_folder_cua(123, 1, folder, "s1")
        self.assertTrue(ok, reason)
        self.assertEqual(reason, "")

    def test_cua_direct_executor_sidebar_refresh_before_inject_and_stale_send_retry(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state_dir = base / "state"
            prompt_path = base / "p.txt"
            prompt_path.write_text("run task", encoding="utf-8")
            job = {
                "id": "q_test_stale",
                "title": "[进行中][Demo]重试发送",
                "dir": str(base),
                "needs_home": False,
                "extra_dirs": [],
                "prompt": "run task",
            }
            events: list[str] = []
            send_clicks = {"count": 0}

            def fake_cua(tool, params, timeout_s=10.0):
                tok = str(params.get("element_token") or "")
                if tool == "click" and tok in ("tok_send_old", "tok_send_fresh"):
                    send_clicks["count"] += 1
                    events.append(f"click:{tok}")
                    if tok == "tok_send_old":
                        return False, {}, "stale_element_token"
                    return True, {}, ""
                return True, {}, ""

            def fake_read(pid, wid, session, **kwargs):
                qry = kwargs.get("query") or ""
                if qry == "sidebar.conversation.":
                    events.append("read_sidebar")
                    if send_clicks["count"] >= 2:
                        return True, [
                            {"role": "AXButton", "identifier": "sidebar.conversation.c_old", "label": "[管理] 总控"},
                            {"role": "AXButton", "identifier": "sidebar.conversation.c_new99", "label": "run task", "selected": True, "element_token": "tok_new_row"},
                        ], ""
                    return True, [
                        {"role": "AXButton", "identifier": "sidebar.conversation.c_old", "label": "[管理] 总控"},
                    ], ""
                # Composer read
                send_tok = "tok_send_fresh" if send_clicks["count"] >= 1 else "tok_send_old"
                return True, [
                    {"role": "AXButton", "label": "New chat", "element_token": "tok_new"},
                    {"role": "AXButton", "identifier": "chat-input-mode-assign", "label": "Assign a task", "value": "1", "element_token": "tok_task"},
                    {"role": "AXButton", "label": "Folders", "element_token": "tok_folders", "enabled": True},
                    {"role": "AXTextArea", "identifier": "chat_input_text_field", "element_token": "tok_ta"},
                    {"role": "AXButton", "identifier": "send_button", "label": "Submit", "enabled": True, "element_token": send_tok},
                ], ""

            def fake_inject(ns):
                events.append("inject_prompt")
                return 0, {"ok": True, "send_element_token": "tok_send_old"}

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}), \
                 mock.patch.object(q, "cua_call", side_effect=fake_cua), \
                 mock.patch.object(q, "_read_elements", side_effect=fake_read), \
                 mock.patch.object(q, "_attach_one_folder_cua", return_value=(True, "")), \
                 mock.patch.object(q, "cmd_inject_prompt", side_effect=fake_inject), \
                 mock.patch.object(q, "_perform_sidebar_row_rename_cua", return_value=(True, "", {})), \
                 mock.patch.object(q.time, "sleep"):
                q.ensure_dirs(q.queue_root())
                rc, out = q.cua_direct_executor(job, prompt_path, q.Options(), {"pid": 123, "window_id": 1, "cua_session": "s1"})

            self.assertEqual(rc, 0, out)
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "dispatched")
            self.assertEqual(parsed["conversation_id"], "c_new99")
            # Verify sidebar refresh occurred BEFORE inject_prompt
            self.assertLess(events.index("read_sidebar"), events.index("inject_prompt"))
            # Verify stale_element_token triggered retry with fresh send_tok
            self.assertEqual(events[events.index("inject_prompt") + 1 : events.index("inject_prompt") + 3], ["click:tok_send_old", "click:tok_send_fresh"])

    def test_attach_folder_collapsed_two_folders_toggle_off_recovery_and_prechecked(self):
        home_path = str(Path.home())

        # Case A: Pre-checked '~' item in layer-101 popup when composer shows collapsed '2 folders' chip
        clicks_a: list[str] = []

        def fake_cua_a(tool, payload, timeout_s=10.0):
            if tool == "click":
                clicks_a.append(str(payload.get("element_token")))
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 201, "pid": 123, "layer": 101, "is_on_screen": True, "bounds": {"width": 420, "height": 520}}]}, ""
            return True, {}, ""

        def fake_read_a(pid, wid, session, **kwargs):
            if wid == 201:
                return True, [
                    {"role": "AXMenuItem", "label": "✓ ~", "selected": True, "element_token": "tok_home_checked"},
                    {"role": "AXButton", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"},
                ], ""
            qry = kwargs.get("query") or ""
            if "Add new folder" in qry:
                return True, [], ""
            return True, [
                {"role": "AXButton", "label": "Attach", "element_token": "tok_att"},
                {"role": "AXButton", "label": "2 folders", "enabled": True, "element_token": "tok_chip_2"},
                {"role": "AXButton", "label": "Choose model", "element_token": "tok_mod"},
            ], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_a), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_a), \
             mock.patch.object(q.time, "sleep"):
            ok_a, reason_a = q._attach_one_folder_cua(123, 1, home_path, "s-pre")
        self.assertTrue(ok_a, reason_a)
        self.assertEqual(clicks_a, ["tok_chip_2"])  # Never clicked tok_home_checked or tok_add!

        # Case B: Unmarked '~' item in layer-101 popup when composer shows '2 folders' -> click toggles 2->1 -> auto-restores 1->2
        state_b = {"count": 2, "clicks": []}

        def fake_cua_b(tool, payload, timeout_s=10.0):
            if tool == "click":
                tok = str(payload.get("element_token"))
                state_b["clicks"].append(tok)
                if tok == "tok_home_toggle":
                    state_b["count"] = 1 if state_b["count"] == 2 else 2
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 202, "pid": 123, "layer": 101, "is_on_screen": True, "bounds": {"width": 420, "height": 520}}]}, ""
            return True, {}, ""

        def fake_read_b(pid, wid, session, **kwargs):
            if wid == 202:
                return True, [
                    {"role": "AXButton", "label": "~", "element_token": "tok_home_toggle"},
                    {"role": "AXButton", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"},
                ], ""
            qry = kwargs.get("query") or ""
            if "Add new folder" in qry or qry == "action-button-1|Allow|允许":
                return True, [], ""
            chip_lbl = "2 folders" if state_b["count"] == 2 else "other-worktree"
            return True, [
                {"role": "AXButton", "label": "Attach", "element_token": "tok_att"},
                {"role": "AXButton", "label": chip_lbl, "enabled": True, "element_token": "tok_chip_btn"},
                {"role": "AXButton", "label": "Choose model", "element_token": "tok_mod"},
            ], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_b), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_b), \
             mock.patch.object(q.time, "sleep"):
            ok_b, reason_b = q._attach_one_folder_cua(123, 1, home_path, "s-tog")
        self.assertTrue(ok_b, reason_b)
        self.assertEqual(state_b["count"], 2)
        self.assertEqual(state_b["clicks"].count("tok_home_toggle"), 2)
        self.assertNotIn("tok_add", state_b["clicks"])

    def test_resident_secondary_window_reused_and_kept_open(self):
        called: list[tuple[str, dict]] = []

        def fake_cua(tool, payload, timeout_s=20.0):
            called.append((tool, payload))
            if tool == "list_windows":
                return True, {
                    "windows": [
                        {"pid": 777, "bundle_id": "com.google.GeminiMacOS", "window_id": 101, "title": "[管理] Primary", "width": 1400, "is_on_screen": True},
                        {"pid": 777, "bundle_id": "com.google.GeminiMacOS", "window_id": 202, "title": "Gemini Secondary", "width": 1100, "is_on_screen": True},
                    ]
                }, ""
            if tool == "get_window_state":
                wid = payload.get("window_id")
                return True, {
                    "snapshot_id": f"s{wid}",
                    "tree_markdown": "\n".join(
                        [
                            f"  - [s{wid}:1] AXButton (New chat)",
                            f"  - [s{wid}:2] AXButton ([进行中][Demo]Sec) [id=sidebar.conversation.c_sec selected]",
                            f"  - [s{wid}:3] AXTextArea (Assign a task) [id=chat_input_text_field]",
                        ]
                    ),
                }, ""
            return True, {}, ""

        with mock.patch.object(q, "resolve_cua_bin", return_value="/fake/cua"), \
             mock.patch.object(q, "probe_gemini_pids", return_value={777}), \
             mock.patch.object(q, "cua_call", side_effect=fake_cua):
            with q.offscreen_gemini_workspace("job_sec", enabled=True) as wctx:
                self.assertEqual(wctx["window_id"], 202)
                self.assertTrue(wctx["secondary_window"])
                self.assertTrue(wctx["keep_secondary"])

        # Must NOT send Cmd+W hotkey on resident secondary window, and must NOT read or click Window 101
        self.assertFalse(any(t == "hotkey" for t, _ in called))
        self.assertFalse(any(t == "get_window_state" and p.get("window_id") == 101 for t, p in called))

    def test_single_mismatched_chip_rejected_and_secondary_nsopenpanel_fg_okbutton_fallback(self):
        home_path = str(Path.home())
        state = {"open_panel": False, "chip": "Folders", "fg_ok_clicked": False}

        def fake_cua(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if state["open_panel"]:
                    wins.append({"window_id": 99, "pid": 456, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "tok_add":
                    state["open_panel"] = True
                elif tok == "tok_ok":
                    # Simulate secondary window bug: pure-background OKButton click fails to close NSOpenPanel,
                    # whereas foreground fallback closes NSOpenPanel and attaches the real home chip.
                    if payload.get("delivery_mode") == "foreground":
                        state["fg_ok_clicked"] = True
                        state["open_panel"] = False
                        state["chip"] = Path(home_path).name
                    else:
                        state["chip"] = "pxc_stage"
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 99:
                return True, [
                    {"role": "AXTextField", "identifier": "PathTextField", "value": home_path, "element_token": "tok_path"},
                    {"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_ok"},
                ], f"PathTextField {Path(home_path).name} OKButton"
            if "Add new folder" in query:
                return True, [
                    {"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"},
                ], "Add new folder..."
            return True, [
                {"role": "AXButton", "label": state["chip"], "enabled": True, "element_token": "tok_folders"},
            ], state["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            q._reset_active_trace()
            ok, reason = q._attach_one_folder_cua(123, 1, home_path, "s-sec-ns")

        # Must NOT accept the mismatched single 'pxc_stage' chip after bg click; must run fg OKButton fallback!
        self.assertTrue(ok, reason)
        self.assertTrue(state["fg_ok_clicked"])
        self.assertEqual(state["chip"], Path(home_path).name)

    def test_failure_telemetry_bundle_and_cmd_failures_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            qroot = Path(tmp) / "dispatch-queue"
            repo = Path(tmp) / "repo"
            repo.mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {"GEMINI_DISPATCH_QUEUE_ROOT": str(qroot), "GEMINI_DISPATCH_STATE_DIR": ""},
                clear=False,
            ):
                os.environ.pop("GEMINI_DISPATCH_STATE_DIR", None)
                rc, added = q.cmd_add(
                    q.build_parser().parse_args(
                        ["add", "--title", "[进行中][Demo]失败取证测试", "--dir", str(repo), "--prompt", "hello", "--no-home"]
                    )
                )
                self.assertEqual(rc, 0)
                jid = added["id"]
                job = q.read_json(q.job_file(qroot, "pending", jid))

                def failing_exec(j, pf, opts):
                    q._trace_step("folder_attach_start", folder_path=str(repo), before_chip_count=0)
                    return 1, json.dumps({"status": "failed", "detail": "folder attach failed: simulated"})

                res = q.run_job(
                    qroot,
                    job,
                    q.Options(use_guard=False, use_agent_display=False, executor=failing_exec),
                )
                self.assertEqual(res["outcome"], "retry")
                rc_f, flist = q.cmd_failures(q.build_parser().parse_args(["failures", "--id", jid, "--full"]))
                self.assertEqual(rc_f, 0)
                self.assertEqual(flist["count"], 1)
                bundle = flist["failures"][0]
                self.assertEqual(bundle["job_id"], jid)
                self.assertIn("folder attach failed: simulated", bundle["reason"])
                self.assertTrue(any(s["step"] == "folder_attach_start" for s in bundle["trace"]))

    def test_nsopenpanel_ignores_filelist_textfields_and_unwrap_image_base64(self):
        # 1) _unwrap_cua_json extracts content[type=="image"].data into screenshot_base64
        raw_mcp = json.dumps(
            {
                "content": [
                    {"type": "text", "text": json.dumps({"window_id": 42})},
                    {"type": "image", "data": "aGVsbG8="},
                ]
            }
        )
        unwrapped = q._unwrap_cua_json(raw_mcp)
        self.assertEqual(unwrapped["window_id"], 42)
        self.assertEqual(unwrapped["screenshot_base64"], "aGVsbG8=")

        # 2) NSOpenPanel ignores Finder file-list AXTextField rows ('Applications', 'pxc_stage'),
        #    escalates bg_cmd_shift_g -> fg_cmd_shift_g, navigates GoToFolder, and clicks OKButton.
        home_path = str(Path.home())
        state = {
            "open_panel": False,
            "goto_open": False,
            "typed_path": "",
            "chip": "Folders",
            "goto_modes": [],
        }

        def fake_cua(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if state["open_panel"]:
                    wins.append({"window_id": 99, "pid": 123, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "tok_add":
                    state["open_panel"] = True
                elif tok == "tok_ok" and state["typed_path"] == home_path and not state["goto_open"]:
                    state["open_panel"] = False
                    state["chip"] = Path(home_path).name
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                mode = payload.get("delivery_mode", "background")
                state["goto_modes"].append(mode)
                if mode == "foreground":
                    state["goto_open"] = True
                return True, {"effect": "applied"}, ""
            if tool == "type_text":
                if state["goto_open"]:
                    state["typed_path"] = str(payload.get("text") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return":
                if state["goto_open"]:
                    state["goto_open"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 99:
                els = [
                    {"role": "AXTextField", "value": "Applications", "element_token": "tok_row_apps"},
                    {"role": "AXTextField", "value": "pxc_stage", "element_token": "tok_row_pxc"},
                    {"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_ok"},
                ]
                if state["goto_open"]:
                    els.append({"role": "AXTextField", "value": state["typed_path"] or "/Applications/", "element_token": "tok_goto_pf"})
                return True, els, "OpenPanel"
            if "Add new folder" in query:
                return True, [
                    {"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"},
                ], "Add new folder..."
            return True, [
                {"role": "AXButton", "label": state["chip"], "enabled": True, "element_token": "tok_folders"},
            ], state["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            q._reset_active_trace()
            ok, reason = q._attach_one_folder_cua(123, 1, home_path, "s-filelist-guard")

        self.assertTrue(ok, reason)
        self.assertEqual(state["goto_modes"], ["background", "foreground"])
        self.assertEqual(state["typed_path"], home_path)
        self.assertEqual(state["chip"], Path(home_path).name)

    def test_nsopenpanel_sequential_tokens_and_preexisting_empty_textfield(self):
        """Regression test: sequential per-snapshot tokens (e1..eN) + pre-existing empty AXTextField in NSOpenPanel."""
        target_dir = str(Path.home())
        state = {"open_panel": False, "goto_open": False, "path_val": "", "chip": "Folders"}

        def fake_cua(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if state["open_panel"]:
                    wins.append({"window_id": 99, "pid": 123, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "e2":
                    state["open_panel"] = True
                elif tok == "e5" and state["path_val"] == target_dir and not state["goto_open"]:
                    state["open_panel"] = False
                    state["chip"] = Path(target_dir).name
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                state["goto_open"] = True
                return True, {"effect": "applied"}, ""
            if tool == "set_value" and state["goto_open"]:
                # e4 is the newly inserted GoToFolder field (even though e4 existed in pre_op_els as OKButton!)
                if payload.get("element_token") == "e4":
                    state["path_val"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return":
                if state["goto_open"] and state["path_val"] == target_dir:
                    state["goto_open"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 99:
                if not state["goto_open"]:
                    # Pre-Cmd+Shift+G (and post-Return): sequential e1..e4/e5, WITH a pre-existing empty AXTextField (e1)!
                    return True, [
                        {"role": "AXTextField", "value": "", "label": "", "element_token": "e1"},
                        {"role": "AXTextField", "value": "Applications", "element_token": "e2"},
                        {"role": "AXTextField", "identifier": "NSSearchField", "placeholder": "Search", "element_token": "e3"},
                        {"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "e5" if state["path_val"] else "e4"},
                    ], "OpenPanel"
                # Post-Cmd+Shift+G: anonymous empty GoToFolder AXTextField gets sequential token 'e4' (which collided with pre_op_els!)
                return True, [
                    {"role": "AXTextField", "value": "", "label": "", "element_token": "e1"},
                    {"role": "AXTextField", "value": "Applications", "element_token": "e2"},
                    {"role": "AXTextField", "identifier": "NSSearchField", "placeholder": "Search", "element_token": "e3"},
                    {"role": "AXTextField", "value": state["path_val"], "label": "", "element_token": "e4"},
                    {"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "e5"},
                ], "OpenPanel+GoTo"
            if "Add new folder" in query:
                return True, [
                    {"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "e2"},
                ], "Add new folder..."
            return True, [
                {"role": "AXButton", "label": state["chip"], "enabled": True, "element_token": "e1"},
            ], state["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            q._reset_active_trace()
            ok, reason = q._attach_one_folder_cua(123, 1, target_dir, "s-seq-tok")

        self.assertTrue(ok, reason)
        self.assertEqual(state["path_val"], target_dir)
        self.assertEqual(state["chip"], Path(target_dir).name)

    def test_nsopenpanel_spaced_service_popover_and_home_shortcut_fallback(self):
        """Verify floating GoToFolder window owned by 'Open and Save Panel Service' (with spaces, title='') and Cmd+Shift+H ~ fallback."""
        ext_dir = "/Volumes/WorkSSD/repo"
        st_a = {"open_panel": False, "popover": False, "path_val": "", "chip": "Folders"}

        def fake_cua_a(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                if payload.get("pid") == 123:
                    wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                    if st_a["open_panel"]:
                        wins.append({"window_id": 99, "pid": 123, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                    return True, {"windows": wins}, ""
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if st_a["open_panel"]:
                    wins.append({"window_id": 99, "pid": 123, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                if st_a["popover"]:
                    wins.append({"window_id": 555, "pid": 888, "app_name": "Open and Save Panel Service", "title": "", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "e_add":
                    st_a["open_panel"] = True
                elif tok == "e_ok" and st_a["path_val"] == ext_dir and not st_a["popover"]:
                    st_a["open_panel"] = False
                    st_a["chip"] = "repo"
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                st_a["popover"] = True
                return True, {"effect": "applied"}, ""
            if tool == "set_value" and payload.get("pid") == 888 and payload.get("element_token") == "p1":
                st_a["path_val"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return" and st_a["popover"]:
                st_a["popover"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read_a(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 555:
                return True, [{"role": "AXTextField", "value": st_a["path_val"] or "/", "element_token": "p1"}], "popover"
            if wid == 99:
                return True, [{"role": "AXButton", "identifier": "OKButton", "label": "Select Folder", "enabled": True, "element_token": "e_ok"}], "Open"
            if "Add new folder" in query:
                return True, [{"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "e_add"}], "menu"
            return True, [{"role": "AXButton", "label": st_a["chip"], "enabled": True, "element_token": "e_f"}], st_a["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_a), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_a), \
             mock.patch.object(q.time, "sleep"):
            ok_a, reason_a = q._attach_one_folder_cua(123, 1, ext_dir, "s-spaced-svc")
        self.assertTrue(ok_a, reason_a)
        self.assertEqual(st_a["path_val"], ext_dir)

        home_dir = str(Path.home())
        st_b = {"open_panel": False, "at_home": False, "chip": "Folders"}

        def fake_cua_b(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if st_b["open_panel"]:
                    wins.append({"window_id": 99, "pid": 123, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "e_add":
                    st_b["open_panel"] = True
                elif tok == "e_ok" and st_b["at_home"]:
                    st_b["open_panel"] = False
                    st_b["chip"] = Path(home_dir).name
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "h"]:
                st_b["at_home"] = True
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read_b(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 99:
                return True, [{"role": "AXButton", "label": "Select Folder", "enabled": True, "element_token": "e_ok"}], "Open"
            if "Add new folder" in query:
                return True, [{"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "e_add"}], "menu"
            return True, [{"role": "AXButton", "label": st_b["chip"], "enabled": True, "element_token": "e_f"}], st_b["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_b), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_b), \
             mock.patch.object(q.time, "sleep"):
            ok_b, reason_b = q._attach_one_folder_cua(123, 1, home_dir, "s-home-shortcut")
        self.assertTrue(ok_b, reason_b)
        self.assertTrue(st_b["at_home"])

    def test_bug1_empty_layer101_popup_still_scans_parent_window_menu(self) -> None:
        home_dir = str(Path.home())
        home_name = Path(home_dir).name
        st = {"chip": "Folders", "clicked_home": False}

        def fake_cua(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                return True, {
                    "windows": [
                        {"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True},
                        {"window_id": 42115, "pid": 123, "layer": 101, "bounds": {"width": 260, "height": 180}, "is_on_screen": True},
                    ]
                }, ""
            if tool == "click" and payload.get("element_token") == "e_home":
                st["clicked_home"] = True
                st["chip"] = home_name
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 42115:
                return True, [], ""
            if "Add new folder" in query and wid == 1:
                return True, [{"role": "AXMenuItem", "label": home_name, "element_token": "e_home"}], "menu"
            return True, [{"role": "AXButton", "label": st["chip"], "enabled": True, "element_token": "e_f"}], st["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok, reason = q._attach_one_folder_cua(123, 1, home_dir, "s-layer101-fallback")
        self.assertTrue(ok, reason)
        self.assertTrue(st["clicked_home"])

    def test_bug2_non_settings_windows_excludes_nonzero_layer_popups(self) -> None:
        wins = [
            {"window_id": 100, "pid": 55, "layer": 0, "title": "Gemini", "width": 1200, "is_on_screen": True},
            {"window_id": 42115, "pid": 55, "layer": 101, "title": "", "width": 260, "is_on_screen": True},
            {"window_id": 101, "pid": 55, "title": "Gemini", "width": 1000, "is_on_screen": True},
        ]
        filtered = q._non_settings_windows(wins, expected_pid=55)
        self.assertEqual([w["window_id"] for w in filtered], [100, 101])

    def test_bug3_pick_sidebar_scroll_anchor_avoids_off_viewport_tail(self) -> None:
        sb_els = [
            {"identifier": "sidebar.conversation.c_1", "element_token": "t1", "_md_xy": (110, 140)},
            {"identifier": "sidebar.conversation.c_2", "element_token": "t2", "_md_xy": (110, 420)},
            {"identifier": "sidebar.conversation.c_99", "element_token": "t99", "_md_xy": (110, 2400)},
        ]
        win_geom = {"x": 0, "y": 25, "width": 1200, "height": 800}
        self.assertEqual(q._pick_sidebar_scroll_anchor(sb_els, direction="down", win_geom=win_geom), "t2")
        self.assertEqual(q._pick_sidebar_scroll_anchor(sb_els, direction="up", win_geom=win_geom), "t1")

    def test_delete_cli_and_4layer_safety_firewall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            q.ensure_dirs(q.queue_root())
            for bad_prefix in ("[管理] Gemini Allow", "[进行中][gemini-allow]", "[阻塞][gemini-allow]", "[已完成]", "gemini-allow"):
                rc_bad, res_bad = q.cmd_delete(
                    q.build_parser().parse_args(["delete", "--prefix", bad_prefix, "--force"])
                )
                self.assertEqual(rc_bad, 2, f"expected rc=2 for {bad_prefix!r}: {res_bad}")

            rc_ut, _ = q.cmd_delete(
                q.build_parser().parse_args(["delete", "--match-title", "Random Chat", "--allow-untagged", "--force"])
            )
            self.assertEqual(rc_ut, 2)

            rc_ok, res_ok = q.cmd_delete(
                q.build_parser().parse_args(
                    ["delete", "--prefix", "[已完成][gemini-allow]", "--match-prefix", "[已完成] BitDance", "--force"]
                )
            )
            self.assertEqual(rc_ok, 0, res_ok)
            self.assertEqual(res_ok["kind"], "delete")

        ok_m, err_m = q._check_row_delete_safety(
            {"identifier": "sidebar.conversation.c_mgmt", "label": "[管理] Gemini Allow"},
            allow_untagged_single=True,
        )
        self.assertFalse(ok_m)
        self.assertIn("refused_protected_mgmt:", err_m)

        ok_act, err_act = q._check_row_delete_safety(
            {"identifier": "sidebar.conversation.c_act", "label": "[进行中][gemini-allow]任务A"},
            allow_untagged_single=True,
        )
        self.assertFalse(ok_act)
        self.assertIn("refused_active_task:", err_act)

        ok_prog, err_prog = q._check_row_delete_safety(
            {"identifier": "sidebar.conversation.c_prog", "label": "[已完成][gemini-allow]实际仍在跑, In progress"},
            allow_untagged_single=True,
        )
        self.assertFalse(ok_prog)
        self.assertIn("refused_active_task:", err_prog)

        ok_term, _ = q._check_row_delete_safety(
            {"identifier": "sidebar.conversation.c_done", "label": "[已完成][gemini-allow]清理测试"},
            allow_untagged_single=False,
        )
        self.assertTrue(ok_term)

    def test_cua_delete_executor_batch_deletes_only_terminal_matches_and_exempt_from_quota(self) -> None:
        rows = [
            {"identifier": "sidebar.conversation.c_mgmt", "label": "[管理] Gemini Allow", "element_token": "tok_mgmt", "selected": True},
            {"identifier": "sidebar.conversation.c_act", "label": "[进行中][gemini-allow]保持存活", "element_token": "tok_act"},
            {"identifier": "sidebar.conversation.c_done1", "label": "[已完成][gemini-allow]旧任务一", "element_token": "tok_d1"},
            {"identifier": "sidebar.conversation.c_obs1", "label": "[已废弃][gemini-allow]旧任务二", "element_token": "tok_d2"},
            {"identifier": "sidebar.conversation.c_other", "label": "[已完成][BitDance]其他项目", "element_token": "tok_other"},
        ]
        state = {"menu_for": "", "pending_confirm_for": ""}

        def fake_cua(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True, "bounds": {"x": 0, "y": 0, "width": 1200, "height": 800}}]}, ""
            if tool in ("click", "right_click"):
                tok = payload.get("element_token")
                if payload.get("button") == "right" or tool == "right_click":
                    hit = next((r for r in rows if r["element_token"] == tok), None)
                    if hit:
                        state["menu_for"] = hit["identifier"]
                    return True, {"effect": "applied"}, ""
                if tok == "tok_menu_del" and state["menu_for"]:
                    state["pending_confirm_for"] = state["menu_for"]
                    state["menu_for"] = ""
                    return True, {"effect": "applied"}, ""
                if tok == "tok_confirm_del" and state["pending_confirm_for"]:
                    cid = state["pending_confirm_for"]
                    rows[:] = [r for r in rows if r["identifier"] != cid]
                    state["pending_confirm_for"] = ""
                    return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if "Delete|删除|AXMenu" in query and state["menu_for"]:
                return True, [{"role": "AXMenuItem", "label": "Delete", "element_token": "tok_menu_del"}], "Delete"
            if "action-button-1" in query and state["pending_confirm_for"]:
                return True, [
                    {"role": "AXButton", "identifier": "action-button-2", "label": "Cancel", "element_token": "tok_cancel"},
                    {"role": "AXButton", "identifier": "action-button-1", "label": "Delete", "element_token": "tok_confirm_del"},
                ], "Confirm"
            if query.startswith("sidebar.conversation.c_"):
                matched = [dict(r) for r in rows if r["identifier"] == query]
                return True, matched, ""
            if "sidebar.conversation." in query or "_composer_query" in query or "chat_input_text_field" in query:
                return True, [dict(r) for r in rows], "sidebar"
            return True, [dict(r) for r in rows], ""

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            q.ensure_dirs(q.queue_root())
            rc_add, res_add = q.cmd_delete(
                q.build_parser().parse_args(
                    ["delete", "--prefix", "[已完成][gemini-allow]", "--prefix", "[已废弃][gemini-allow]", "--force"]
                )
            )
            self.assertEqual(rc_add, 0)
            jid = res_add["id"]

            # Simulate quota exhausted & max_open reached — delete must STILL drain!
            q.mark_quota("quota reached", "tomorrow")
            with mock.patch.object(q, "probe_gemini_running", return_value=True), \
                 mock.patch.object(q, "probe_screen_locked", return_value=False), \
                 mock.patch.object(q, "probe_gemini_pids", return_value={123}), \
                 mock.patch.object(q, "open_task_worktrees", return_value=(3, set())), \
                 mock.patch.object(q, "probe_idle_seconds", return_value=0.1), \
                 mock.patch.object(q, "cua_call", side_effect=fake_cua), \
                 mock.patch.object(q, "_read_elements", side_effect=fake_read), \
                 mock.patch.object(q.time, "sleep"):
                summary = q.drain(q.Options(max_open=3, min_idle=10.0, use_guard=False, backend="cua"))

            self.assertEqual(len(summary["processed"]), 1)
            self.assertEqual(summary["processed"][0]["outcome"], "deleted")
            self.assertEqual(summary["processed"][0]["deleted_count"], 2)
            remaining_ids = [r["identifier"] for r in rows]
            self.assertEqual(
                remaining_ids,
                ["sidebar.conversation.c_mgmt", "sidebar.conversation.c_act", "sidebar.conversation.c_other"],
            )
            _, shown = q.cmd_show(argparse.Namespace(id=jid))
            self.assertEqual(shown["state"], "done")
            self.assertEqual(shown["job"]["result"]["deleted_count"], 2)

    def test_native_window_with_sidebar_nav_not_rejected_and_priority_identifiers_win(self) -> None:
        """Native Gemini.app 1.153+ window with New chat + Scheduled/Students/New notebook is NEVER rejected, while sidebar.conversation./chat_input_text_field/chat-input-mode-assign take top priority."""
        collapsed_native_els = [
            {"role": "AXButton", "label": "New chat", "element_token": "w1"},
            {"role": "AXButton", "label": "Library", "element_token": "w2"},
            {"role": "AXButton", "label": "Scheduled", "element_token": "w3"},
            {"role": "AXButton", "label": "Students", "element_token": "w4"},
            {"role": "AXButton", "label": "New notebook", "element_token": "w5"},
        ]
        self.assertTrue(q._window_has_gemini_ui(collapsed_native_els))
        self.assertIn("sidebar.conversation.", q._composer_query())
        for nav_word in ("New notebook", "Students", "Scheduled"):
            self.assertIn(nav_word, q._composer_query())

        wins = [
            {"window_id": 41255, "pid": 777, "layer": 0, "is_on_screen": True},
            {"window_id": 41099, "pid": 777, "layer": 0, "is_on_screen": True},
            {"window_id": 41002, "pid": 777, "layer": 0, "is_on_screen": True},
        ]

        def fake_read(pid, wid, session, **kwargs):
            qry = str(kwargs.get("query") or "")
            if wid == 41255:
                if qry == "sidebar.conversation.|chat_input_text_field|chat-input-mode-assign":
                    return True, [], ""
                return True, collapsed_native_els, "collapsed_streaming"
            if wid == 41099:
                return True, [{"role": "AXTextField", "identifier": "settings_search_field", "element_token": "s1"}], "settings"
            if wid == 41002:
                return True, [
                    {"role": "AXButton", "label": "New chat", "element_token": "m1"},
                    {"role": "AXRow", "identifier": "sidebar.conversation.c_main", "label": "[管理] 总控", "element_token": "m2"},
                    {"role": "AXButton", "identifier": "chat-input-mode-assign", "label": "Task", "element_token": "m3"},
                ], "native"
            return False, [], "unknown"

        with mock.patch.object(q, "_read_elements", side_effect=fake_read):
            # Sole native window 41255 with Scheduled/Students/New notebook MUST succeed (not false-positive rejected!)
            sole_wid, _, sole_err = q._pick_verified_gemini_window(777, [wins[0], wins[1]], "s-sole", require_gemini_ui=True)
            self.assertEqual(sole_wid, 41255, sole_err)
            # Settings window alone is still rejected
            set_wid, _, set_err = q._pick_verified_gemini_window(777, [wins[1]], "s-set", require_gemini_ui=True)
            self.assertIsNone(set_wid)
            self.assertIn("Settings", set_err)
            # When another window exposes sidebar.conversation.* / chat-input-mode-assign, it is prioritized over New chat only
            best_wid, _, _ = q._pick_verified_gemini_window(777, wins, "s-multi", require_gemini_ui=True)
            self.assertEqual(best_wid, 41002)

    def test_scroll_sidebar_cua_middle_anchor_and_130_360_coord_fallback(self) -> None:
        """Bug Fix 2: No-coord fallback picks index min(len-1, 6), and token scroll refusal falls back to (x=130, y=360)."""
        rows_no_coords = [{"identifier": f"sidebar.conversation.c_{i}", "element_token": f"t_{i}"} for i in range(15)]
        self.assertEqual(q._pick_sidebar_scroll_anchor(rows_no_coords, direction="down"), "t_6")

        scroll_calls: list[dict] = []

        def fake_cua(tool, payload, timeout_s=8.0):
            if tool == "scroll":
                scroll_calls.append(dict(payload))
                if "element_token" in payload:
                    return False, {"effect": "refused"}, "element_outside_target_window"
                return True, {"effect": "applied"}, ""
            return True, {}, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua):
            ok_sc = q._scroll_sidebar_cua(777, 101, "s-sc", direction="down", amount=10, sb_els=rows_no_coords)
        self.assertTrue(ok_sc)
        self.assertEqual(len(scroll_calls), 2)
        self.assertEqual(scroll_calls[0].get("element_token"), "t_6")
        self.assertNotIn("element_token", scroll_calls[1])
        self.assertEqual((scroll_calls[1].get("x"), scroll_calls[1].get("y")), (130, 360))

    def test_delete_wanjie_shanhai_prefix_and_tracker_status_mapping(self) -> None:
        """Verify [完结] 山海 prefix validation, batch deletion, and '完结' -> '已完结' tracker auto-close."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            q.ensure_dirs(q.queue_root())
            rc_short, _ = q.cmd_delete(q.build_parser().parse_args(["delete", "--prefix", "[完结]"]))
            self.assertEqual(rc_short, 2)
            ns_sh = q.build_parser().parse_args(["delete", "--prefix", "[完结] 山海", "--priority", "94", "--urgent"])
            self.assertEqual(ns_sh.max_delete, 50)
            rc_sh, res_sh = q.cmd_delete(ns_sh)
            self.assertEqual(rc_sh, 0, res_sh)

            ok_safe, reason_safe = q._check_row_delete_safety(
                {"identifier": "sidebar.conversation.c_sh1", "label": "[完结] 山海第一期归档"}
            )
            self.assertTrue(ok_safe, reason_safe)

            fake_tracker = mock.MagicMock()
            fake_tracker.cmd_close.return_value = (0, {"ok": True})
            with mock.patch.object(q, "tracker", fake_tracker):
                closed_ok, close_err = q._close_in_tracker_if_needed(
                    {"id": res_sh["id"], "close_tracker": True, "summary": "山海清理"},
                    "c_sh1",
                    "[完结] 山海第一期归档",
                )
            self.assertTrue(closed_ok, close_err)
            self.assertEqual(fake_tracker.cmd_close.call_args[0][0].status, "已完结")

    def test_delete_retries_scroll_when_context_menu_missing_first_try(self) -> None:
        """When first right-click hits an overlay without opening Delete menu, scroll (130,360), refresh token, and retry."""
        rc_count = 0
        deleted = False
        scroll_payloads: list[dict[str, object]] = []

        def fake_cua(tool: str, payload: dict[str, object], timeout_s: float = 20.0):
            nonlocal rc_count, deleted
            if tool == "click" and payload.get("button") == "right":
                rc_count += 1
                return True, {"ok": True}, ""
            if tool == "scroll":
                scroll_payloads.append(payload)
                return True, {"ok": True, "effect": "scrolled"}, ""
            if tool == "click" and payload.get("element_token") == "tok_del_menu":
                return True, {"ok": True}, ""
            if tool == "click" and payload.get("element_token") == "tok_confirm_del":
                deleted = True
                return True, {"ok": True}, ""
            if tool in ("press_key", "list_windows"):
                return True, {"windows": []}, ""
            if tool == "get_window_state":
                qry = str(payload.get("query") or "")
                if "Delete|删除" in qry:
                    if rc_count >= 2:
                        return True, {"elements": [{"role": "AXMenuItem", "label": "Delete", "element_token": "tok_del_menu"}]}, ""
                    return True, {"elements": []}, ""
                if "action-button-1" in qry:
                    if rc_count >= 2 and not deleted:
                        return True, {"elements": [{"role": "AXButton", "identifier": "action-button-1", "label": "Delete", "element_token": "tok_confirm_del"}]}, ""
                    return True, {"elements": []}, ""
                if "sidebar.conversation.c_edge1" in qry or "sidebar.conversation." in qry:
                    if deleted:
                        return True, {"elements": []}, ""
                    tok_now = "tok_row_v2" if scroll_payloads else "tok_row_v1"
                    return True, {
                        "elements": [
                            {
                                "role": "AXButton",
                                "identifier": "sidebar.conversation.c_edge1",
                                "label": "[已完成][EndlessInvok]边缘行删除测试",
                                "element_token": tok_now,
                                "_md_xy": (120, 320 if scroll_payloads else 120),
                            }
                        ]
                    }, ""
                return True, {"elements": []}, ""
            return True, {"ok": True}, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), mock.patch("time.sleep", return_value=None):
            ok_del, detail = q._perform_sidebar_row_delete_cua(
                45058,
                41255,
                {
                    "identifier": "sidebar.conversation.c_edge1",
                    "label": "[已完成][EndlessInvok]边缘行删除测试",
                    "element_token": "tok_row_v1",
                    "_md_xy": (120, 260),
                },
                "sess-edge",
                win_geom={"x": 0, "y": 40, "width": 1200, "height": 900},
            )
        self.assertTrue(ok_del, detail)
        self.assertGreaterEqual(rc_count, 2)
        self.assertTrue(any((p.get("x"), p.get("y")) == (130, 360) for p in scroll_payloads))


    def test_priority_hierarchy_dispatch_beats_rename_beats_delete_and_shallow_axsheet(self) -> None:
        """Enforce P1 dispatch > P2 rename > P3 delete regardless of numeric priority, plus max_depth=5 AXSheet confirm."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            q.ensure_dirs(q.queue_root())
            work_dir = Path(tmp) / "work_repo"
            work_dir.mkdir(parents=True, exist_ok=True)

            # Enqueue delete FIRST with even an explicit high numeric priority=999
            ns_del = q.build_parser().parse_args(["delete", "--prefix", "[已完成][gemini-allow]", "--priority", "999", "--force"])
            rc_d, res_d = q.cmd_delete(ns_del)
            self.assertEqual(rc_d, 0)
            # Default delete priority when omitted must be DEFAULT_DELETE_PRIORITY (-100)
            ns_del_def = q.build_parser().parse_args(["delete", "--prefix", "[已废弃][gemini-allow]"])
            self.assertEqual(ns_del_def.priority, -100)

            # Enqueue rename SECOND with default priority=50
            ns_ren = q.build_parser().parse_args(["rename", "--conversation-id", "c_ren1", "--title", "[已完成][Demo]收尾", "--force"])
            rc_r, res_r = q.cmd_rename(ns_ren)
            self.assertEqual(rc_r, 0)

            # Enqueue dispatch THIRD with low priority=0
            rc_a, res_a = q.cmd_add(add_args(title="[进行中][Demo]高优派发", dir=str(work_dir), priority=0, force=True))
            self.assertEqual(rc_a, 0)

            ready, _ = q.eligible_jobs(q.queue_root(), q.Options(), open_dirs=set(), allow_dispatch=True)
            self.assertEqual([q.job_kind(j) for j in ready], ["dispatch", "rename", "delete"])
            self.assertEqual([j["id"] for j in ready], [res_a["id"], res_r["id"], res_d["id"]])


    def test_delete_allow_global_prefix_and_empty_sidebar_guard(self) -> None:
        """Bare '[已完成]'/'[已废弃]' requires --allow-global-prefix, and 0-row sidebar fails instead of false deleted=0."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            q.ensure_dirs(q.queue_root())
            rc_no_flag, _ = q.cmd_delete(q.build_parser().parse_args(["delete", "--prefix", "[已完成]", "--force"]))
            self.assertEqual(rc_no_flag, 2)

            rc_global, res_global = q.cmd_delete(
                q.build_parser().parse_args(
                    ["delete", "--allow-global-prefix", "--prefix", "[已完成]", "--prefix", "[已废弃]", "--max-delete", "200", "--force"]
                )
            )
            self.assertEqual(rc_global, 0, res_global)
            _, shown = q.cmd_show(argparse.Namespace(id=res_global["id"]))
            job = shown["job"]
            self.assertEqual(job["prefixes"], ["[已完成]", "[已废弃]"])
            self.assertTrue(job["allow_global_prefix"])

            # Verify empty sidebar fails instead of falsely marking done with deleted_count=0
            with mock.patch.object(q, "_resolve_gemini_windows", return_value=(123, [{"window_id": 1, "pid": 123, "layer": 0, "is_on_screen": True}], "")),                  mock.patch.object(q, "_pick_verified_gemini_window", return_value=(1, [{"role": "AXButton", "label": "New chat", "element_token": "n1"}], "")),                  mock.patch.object(q, "_read_elements", return_value=(True, [], "")),                  mock.patch.object(q, "cua_call", return_value=(True, {}, "")),                  mock.patch.object(q.time, "sleep"):
                rc_ex, out_ex = q.cua_delete_executor(job, q.Options(use_guard=False))
            self.assertEqual(rc_ex, 1)
            self.assertIn("0 conversation rows", out_ex)

    def test_native_window_in_chat_mode_with_scheduled_nav_still_probes_sidebar_and_succeeds(self) -> None:
        """Regression for win=41255: native Gemini.app has Scheduled/Students/New notebook in _composer_query(), so sidebar probe MUST still run."""
        wins = [{"window_id": 41255, "pid": 45058, "layer": 0, "is_on_screen": True}]

        def fake_read(pid, wid, session, **kwargs):
            qry = str(kwargs.get("query") or "")
            if "sidebar.conversation." in qry:
                return True, [
                    {"role": "AXRow", "identifier": "sidebar.conversation.c_real1", "label": "[已完成][BitDance]R45A", "element_token": "r1"}
                ], "sb"
            return True, [
                {"role": "AXButton", "label": "New chat", "element_token": "b1"},
                {"role": "AXButton", "label": "Scheduled", "element_token": "b2"},
                {"role": "AXButton", "label": "Students", "element_token": "b3"},
                {"role": "AXButton", "label": "New notebook", "element_token": "b4"},
            ], "composer"

        with mock.patch.object(q, "_read_elements", side_effect=fake_read):
            wid, els, err = q._pick_verified_gemini_window(45058, wins, "s-41255", require_gemini_ui=True)
        self.assertEqual(wid, 41255, err)
        self.assertTrue(any(q._el_ident(e) == "sidebar.conversation.c_real1" for e in els))

    def test_multi_tag_relay_title_regexes_and_seatbelt_home_unwrap(self) -> None:
        """Verify TITLE_RE, RENAME_TITLE_RE, DELETE_PREFIX_GATE_RE, RELAY_*_RE, and Seatbelt ~/.gemini/users/userN unwrap."""
        active_relay = "[进行中][Relay][EndlessInvok]素材工坊A W21 紫穹天凤与归墟祖鲲扩库"
        done_relay = "[已完成][Relay][EndlessInvok]素材工坊A W21 紫穹天凤与归墟祖鲲扩库"
        active_std = "[进行中][EndlessInvok]形态切换专项"
        done_std = "[已完成][EndlessInvok]形态切换专项"

        self.assertIsNotNone(q.TITLE_RE.match(active_relay))
        self.assertIsNotNone(q.TITLE_RE.match(active_std))
        self.assertIsNotNone(q.RELAY_NEXT_TITLE_RE.match(active_relay))
        self.assertIsNone(q.RELAY_NEXT_TITLE_RE.match(active_std))
        self.assertIsNone(q.RELAY_NEXT_TITLE_RE.match("[进行中][Auto][EndlessInvok]旧长会话"))

        for t in (active_relay, done_relay, active_std, done_std):
            self.assertIsNotNone(q.RENAME_TITLE_RE.match(t), t)
            if q.tracker is not None:
                self.assertIsNotNone(q.tracker.TITLE_RE.match(t), t)

        self.assertIsNotNone(q.RELAY_COMPLETED_TITLE_RE.match(done_relay))
        self.assertIsNotNone(q.DELETE_PREFIX_GATE_RE.match("[已完成][Relay][EndlessInvok]"))
        self.assertIsNotNone(q.DELETE_PREFIX_GATE_RE.match("[已废弃][EndlessInvok]旧Auto长会话归档-"))

        with mock.patch.object(q.Path, "home", return_value=Path("/Users/lincoln/.gemini/users/user2")):
            self.assertEqual(q._real_user_home(), Path("/Users/lincoln"))

    def _init_git_repo(self, path: Path) -> None:
        import subprocess

        path.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "-C", str(path), "init"], env=env, check=True, capture_output=True)
        (path / "README.md").write_text("# clean baseline\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "README.md"], env=env, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-C", str(path), "commit", "-m", "init"],
            env=env,
            check=True,
            capture_output=True,
        )

    def test_cmd_relay_dirty_worktree_refused_and_pause_brake(self) -> None:
        """Step 1 & Step 4: Dirty git worktree returns rc=2; PAUSE file or --max-wave archives current wave only without next dispatch."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "fake_home"
            state_dir = base / "state"
            wt = fake_home / "Develop" / "EndlessInvok-wt-sky"
            self._init_git_repo(wt)

            relay_dir = fake_home / "tasks" / "endless_relay" / "sky-ocean"
            relay_dir.mkdir(parents=True)
            base_contract = relay_dir / "base_contract.md"
            next_spec = relay_dir / "next_wave_spec.md"
            base_contract.write_text("# 固定红线底模\n1. 单轮仅执行一个 Wave。", encoding="utf-8")
            next_spec.write_text(
                "# Wave 22 增量规格书\n请完成苍穹瀚海第 22 波部件扩库，严格控制 SHPK 64 桶体积门禁并在提交推送干净后执行 relay 原子接力。" * 2,
                encoding="utf-8",
            )

            # Make worktree dirty -> must refuse with rc=2
            (wt / "untracked_wip.ts").write_text("export const wip = 1;\n", encoding="utf-8")
            parser = q.build_parser()
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home):
                ns_dirty = parser.parse_args([
                    "relay",
                    "--track", "sky-ocean",
                    "--wave", "21",
                    "--current-conv-id", "c_sky_w21",
                    "--completed-title", "[已完成][Relay][EndlessInvok]素材工坊A W21 紫穹天凤与归墟祖鲲扩库",
                    "--next-title", "[进行中][Relay][EndlessInvok]素材工坊A W22 太虚鲲鹏扩库",
                    "--dir", str(wt),
                    "--base-contract", str(base_contract),
                    "--next-spec", str(next_spec),
                ])
                rc_dirty, res_dirty = q.cmd_relay(ns_dirty)
                self.assertEqual(rc_dirty, 2)
                self.assertIn("dirty_worktree_refused", res_dirty["error"])
                self.assertEqual(len(q.list_jobs(q.queue_root(), "pending")), 0)

                # Clean worktree, then touch PAUSE -> archives current wave (rename only), paused=True, no dispatch!
                (wt / "untracked_wip.ts").unlink()
                pause_file = fake_home / "tasks" / "endless_relay" / "PAUSE"
                pause_file.write_text("paused by user\n", encoding="utf-8")

                rc_pause, res_pause = q.cmd_relay(ns_dirty)
                self.assertEqual(rc_pause, 0, res_pause)
                self.assertTrue(res_pause["paused"])
                self.assertEqual(res_pause["paused_after_wave"], 21)
                self.assertIsNone(res_pause["next_job_id"])
                pending = q.list_jobs(q.queue_root(), "pending")
                self.assertEqual(len(pending), 1)
                self.assertEqual(q.job_kind(pending[0]), "rename")
                self.assertEqual(pending[0]["priority"], 88)
                self.assertTrue(pending[0]["close_tracker"])

                st = q.read_json(relay_dir / "relay_state.json")
                self.assertTrue(st["paused"])
                self.assertEqual(st["paused_after_wave"], 21)

                # Remove PAUSE and test --max-wave 21 -> also pauses cleanly after wave 21
                pause_file.unlink()
                ns_max = parser.parse_args([
                    "relay",
                    "--track", "sky-ocean",
                    "--wave", "21",
                    "--max-wave", "21",
                    "--current-match-title", "[进行中][Relay][EndlessInvok]素材工坊A W21",
                    "--completed-title", "[已完成][Relay][EndlessInvok]素材工坊A W21 紫穹天凤与归墟祖鲲扩库",
                    "--next-title", "[进行中][Relay][EndlessInvok]素材工坊A W22 太虚鲲鹏扩库",
                    "--dir", str(wt),
                    "--base-contract", str(base_contract),
                    "--next-spec", str(next_spec),
                ])
                rc_max, res_max = q.cmd_relay(ns_max)
                self.assertEqual(rc_max, 0, res_max)
                self.assertTrue(res_max["paused"])
                self.assertIn("max_wave_reached", res_max["pause_reason"])

    def test_cmd_relay_unlocks_tracker_assembles_prompt_and_chains_rename_delete_dispatch(self) -> None:
        """Steps 2, 3, 5, 6: Pre-emptive tracker close releases open_cap/worktree_busy, assembles base+handoff+spec, and chains rename -> dispatch + auto-deletes W<N-1>."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "fake_home"
            state_dir = base / "state"
            wt_target = fake_home / "Develop" / "EndlessInvok-wt-myth"
            wt_other1 = fake_home / "Develop" / "Other1"
            wt_other2 = fake_home / "Develop" / "Other2"
            self._init_git_repo(wt_target)
            wt_other1.mkdir(parents=True)
            wt_other2.mkdir(parents=True)

            relay_dir = fake_home / "tasks" / "endless_relay" / "myth-fauna"
            relay_dir.mkdir(parents=True)
            base_contract = relay_dir / "base_contract.md"
            handoff_json = relay_dir / "handoff.json"
            next_spec = relay_dir / "next_wave_spec.md"
            base_contract.write_text("## 固定红线\n严禁修改独占边界外文件，单轮仅做 1 个 Wave。", encoding="utf-8")
            handoff_json.write_text(json.dumps({"wave": 24, "true_forms": 499, "head_torso": "595:597"}, ensure_ascii=False), encoding="utf-8")
            next_spec.write_text(
                "## Wave 25 增量目标\n在 499 真形基线上新增 10 尊远古与神话真形冲击 509 真形，跑通 check_pocket_compliance 与 run_unit_suite。",
                encoding="utf-8",
            )

            parser = q.build_parser()
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home), \
                 mock.patch.object(q, "probe_gemini_running", return_value=True), \
                 mock.patch.object(q, "probe_screen_locked", return_value=False):
                # Seed 3 open tasks in tracker (hitting max_open=3 AND locking wt_target!)
                q.tracker.register_task_entry(conversation_id="c_other1", title="[进行中][Other]任务1", worktree=str(wt_other1), status="进行中")
                q.tracker.register_task_entry(conversation_id="c_other2", title="[进行中][Other]任务2", worktree=str(wt_other2), status="进行中")
                q.tracker.register_task_entry(
                    conversation_id="c_myth_w24",
                    title="[进行中][Relay][EndlessInvok]素材工坊B W24 万界神话扩库",
                    worktree=str(wt_target),
                    branch="feat/iter-assets-myth-fauna",
                    status="进行中",
                )
                gates_before = q.evaluate_global_gates(q.Options(max_open=3))
                self.assertIn("open_cap(3/3)", gates_before["dispatch_blocked_by"])
                self.assertIn(q.norm_dir(str(wt_target)), gates_before["open_dirs"])

                # Wave 24 finishes and calls relay (keep_history=1 -> no delete yet on first wave)
                t0 = time.time()
                ns_w24 = parser.parse_args([
                    "relay",
                    "--track", "myth-fauna",
                    "--wave", "24",
                    "--current-match-title", "[进行中][Relay][EndlessInvok]素材工坊B W24",
                    "--completed-title", "[已完成][Relay][EndlessInvok]素材工坊B W24 万界神话扩库",
                    "--next-title", "[进行中][Relay][EndlessInvok]素材工坊B W25 五百真形里程碑",
                    "--dir", str(wt_target),
                    "--branch", "feat/iter-assets-myth-fauna",
                    "--base-contract", str(base_contract),
                    "--handoff-json", str(handoff_json),
                    "--next-spec", str(next_spec),
                    "--keep-history", "1",
                    "--delay-sec", "20",
                    "--priority", "24",
                ])
                rc24, res24 = q.cmd_relay(ns_w24)
                self.assertEqual(rc24, 0, res24)
                self.assertFalse(res24["paused"])
                # Step 3 closed c_myth_w24 by matching worktree even when --current-conv-id was omitted!
                self.assertEqual(res24["closed_tracker_ids"], ["c_myth_w24"])
                gates_after = q.evaluate_global_gates(q.Options(max_open=3))
                self.assertEqual(gates_after["dispatch_blocked_by"], [])
                self.assertNotIn(q.norm_dir(str(wt_target)), gates_after["open_dirs"])

                # First relay with keep_history=1 has 0 delete jobs
                self.assertEqual(res24["delete_job_ids"], [])
                ren24 = q.read_json(q.job_file(q.queue_root(), "pending", res24["rename_job_id"]))
                disp25 = q.read_json(q.job_file(q.queue_root(), "pending", res24["next_job_id"]))
                self.assertEqual(ren24["priority"], 88)
                self.assertGreaterEqual(ren24["not_before"], t0 + 19.5)
                self.assertEqual(disp25["depends_on"], [res24["rename_job_id"]])
                self.assertAlmostEqual(disp25["not_before"] - ren24["not_before"], 4.0, places=2)
                self.assertTrue(disp25["needs_home"])
                self.assertEqual(disp25["priority"], 24)
                self.assertEqual(disp25["owner"], "relay:myth-fauna")
                # Two-layer + handoff prompt order check
                p_txt = disp25["prompt"]
                idx_base = p_txt.index("## 固定红线")
                idx_json = p_txt.index('"true_forms": 499')
                idx_spec = p_txt.index("## Wave 25 增量目标")
                self.assertLess(idx_base, idx_json)
                self.assertLess(idx_json, idx_spec)

                # Now simulate Wave 25 finishing -> keep_history=1 MUST auto-enqueue delete for Wave 24 completed title!
                ns_w25 = parser.parse_args([
                    "relay",
                    "--track", "myth-fauna",
                    "--wave", "25",
                    "--current-conv-id", "c_myth_w25",
                    "--completed-title", "[已完成][Relay][EndlessInvok]素材工坊B W25 五百真形里程碑",
                    "--next-title", "[进行中][Relay][EndlessInvok]素材工坊B W26 太古神系扩库",
                    "--dir", str(wt_target),
                    "--branch", "feat/iter-assets-myth-fauna",
                    "--base-contract", str(base_contract),
                    "--next-spec", str(next_spec),
                    "--keep-history", "1",
                    "--delay-sec", "15",
                ])
                rc25, res25 = q.cmd_relay(ns_w25)
                self.assertEqual(rc25, 0, res25)
                self.assertEqual(len(res25["delete_job_ids"]), 1)
                del_w24 = q.read_json(q.job_file(q.queue_root(), "pending", res25["delete_job_ids"][0]))
                ren25 = q.read_json(q.job_file(q.queue_root(), "pending", res25["rename_job_id"]))
                self.assertEqual(del_w24["match_title"], "[已完成][Relay][EndlessInvok]素材工坊B W24 万界神话扩库")
                self.assertAlmostEqual(del_w24["not_before"] - ren25["not_before"], 10.0, places=2)

                # And keep_history=0 also schedules delete for current wave depending on its rename job!
                ns_w26 = parser.parse_args([
                    "relay",
                    "--track", "myth-fauna",
                    "--wave", "26",
                    "--current-conv-id", "c_myth_w26",
                    "--completed-title", "[已完成][Relay][EndlessInvok]素材工坊B W26 太古神系扩库",
                    "--next-title", "[进行中][Relay][EndlessInvok]素材工坊B W27 沧海神系扩库",
                    "--dir", str(wt_target),
                    "--base-contract", str(base_contract),
                    "--next-spec", str(next_spec),
                    "--keep-history", "0",
                    "--delay-sec", "10",
                ])
                rc26, res26 = q.cmd_relay(ns_w26)
                self.assertEqual(rc26, 0, res26)
                self.assertEqual(len(res26["delete_job_ids"]), 2)
                del_jobs = [q.read_json(q.job_file(q.queue_root(), "pending", did)) for did in res26["delete_job_ids"]]
                cur_del = next(d for d in del_jobs if "W26" in d["match_title"])
                self.assertEqual(cur_del["depends_on"], [res26["rename_job_id"]])

    def test_resolve_mount_and_cmd_add_mount_check_and_parser_help(self) -> None:
        parser = q.build_parser()
        # Verify help formatting on all subcommands does not raise ValueError (Python 3.14 % escaping)
        _ = parser.format_help()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "home"
            work = base / "work"
            work_sub = work / "sub"
            repo = work_sub / "repo"
            work2 = base / "work2" / "repo"
            fake_home.mkdir(parents=True)
            repo.mkdir(parents=True)
            work2.mkdir(parents=True)
            state_dir = base / "state"
            auth_json = json.dumps({
                "ok": True,
                "active_user_alias": "user2",
                "authorized_folders": [str(fake_home), str(work), str(work_sub)],
            })
            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_AUTHORIZED_FOLDERS_JSON": auth_json,
                },
            ), mock.patch.object(q.Path, "home", return_value=fake_home):
                rc_rm1, out_rm1 = q.cmd_resolve_mount(parser.parse_args(["resolve-mount", "--dir", str(repo)]))
                self.assertEqual(rc_rm1, 0)
                self.assertTrue(out_rm1["mounted"])
                self.assertEqual(out_rm1["mount_dir"], q.norm_dir(str(work_sub)))
                self.assertEqual(out_rm1["active_user_alias"], "user2")

                rc_rm2, out_rm2 = q.cmd_resolve_mount(parser.parse_args(["resolve-mount", "--dir", str(work2)]))
                self.assertEqual(rc_rm2, 0)
                self.assertFalse(out_rm2["mounted"])
                self.assertEqual(out_rm2["mount_dir"], "")

                # Uncovered dir warns (rc=0) by default, rejects (rc=2) with --require-authorized
                rc_warn, out_warn = q.cmd_add(add_args(title="[进行中][Demo]未授权目录警告", dir=str(work2), prompt="test"))
                self.assertEqual(rc_warn, 0, out_warn)
                self.assertTrue(out_warn["mount_check"]["checked"])
                self.assertIn(q.norm_dir(str(work2)), out_warn["mount_check"]["uncovered_dirs"])

                ns_req = parser.parse_args([
                    "add", "--title", "[进行中][Demo]未授权目录拦截",
                    "--dir", str(work2), "--prompt", "test", "--require-authorized",
                ])
                rc_req, out_req = q.cmd_add(ns_req)
                self.assertEqual(rc_req, 2)
                self.assertIn("not under Gemini authorized folders", out_req["error"])

                ns_ok = parser.parse_args([
                    "add", "--title", "[进行中][Demo]已授权目录放行",
                    "--dir", str(repo), "--prompt", "test", "--require-authorized",
                ])
                rc_ok, out_ok = q.cmd_add(ns_ok)
                self.assertEqual(rc_ok, 0, out_ok)
                self.assertEqual(out_ok["mount_check"]["uncovered_dirs"], [])

    def test_scroll_sidebar_native_ax_fallback_when_cua_fails(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, capture_output=True, text=True, timeout=2.0):
            calls.append(list(cmd))
            if cmd[1:] == ["--sidebar-scroll", "read"]:
                return mock.Mock(returncode=0, stdout='{"ok":true,"mode":"read","pos":0.2}')
            return mock.Mock(returncode=0, stdout='{"ok":true,"mode":"set","pos":0.5}')

        with mock.patch.object(q, "cua_call", return_value=(False, {"effect": "refused"}, "err")), \
             mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
             mock.patch.object(q.subprocess, "run", side_effect=fake_run):
            ok = q._scroll_sidebar_cua(777, 101, "s-native", direction="down", amount=10, sb_els=[])
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1:], ["--sidebar-scroll", "read"])
        self.assertEqual(calls[1][1], "--sidebar-scroll")


class CuaDaemonAutowakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_use_call = q._CUA_USE_CALL_SUBCMD
        q._CUA_USE_CALL_SUBCMD = True
        q._reset_cua_autowake_state()

    def tearDown(self) -> None:
        q._CUA_USE_CALL_SUBCMD = self._orig_use_call
        q._reset_cua_autowake_state()

    @staticmethod
    def _proc(rc: int = 0, stdout: str = "", stderr: str = "") -> mock.MagicMock:
        res = mock.MagicMock()
        res.returncode = rc
        res.stdout = stdout
        res.stderr = stderr
        return res

    def test_cua_call_autowakes_daemon_and_retries_transparently_with_zero_job_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "fake_home"
            state_dir = base / "state"
            fake_home.mkdir(parents=True)
            sock_path = fake_home / "Library" / "Caches" / "cua-driver" / "cua-driver.sock"
            daemon_err = f"Cua Driver daemon is not running on {sock_path}."

            calls: list[list[str]] = []
            sleeps: list[float] = []
            daemon_online = {"up": False}

            def fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                if len(sleeps) >= 2 and not sock_path.exists():
                    sock_path.parent.mkdir(parents=True, exist_ok=True)
                    sock_path.write_text("", encoding="utf-8")
                    daemon_online["up"] = True

            def fake_run(argv, **kwargs):
                cmd = [str(x) for x in argv]
                calls.append(cmd)
                if cmd[:1] == ["/usr/bin/open"]:
                    return self._proc(0)
                tool = cmd[2] if len(cmd) >= 4 and cmd[1] == "call" else cmd[1]
                if not daemon_online["up"]:
                    return self._proc(1, stderr=daemon_err)
                if tool == "check_permissions":
                    return self._proc(0, stdout=json.dumps({"accessibility": True, "screen_recording": True}))
                if tool == "list_windows":
                    return self._proc(
                        0,
                        stdout=json.dumps(
                            {"windows": [{"window_id": 101, "pid": 4321, "title": "Gemini", "layer": 0, "is_on_screen": True}]}
                        ),
                    )
                if tool == "get_window_state":
                    return self._proc(
                        0,
                        stdout=json.dumps(
                            {
                                "snapshot_id": "s1",
                                "elements": [
                                    {
                                        "role": "AXRow",
                                        "identifier": "sidebar.conversation.c_autowake1",
                                        "label": "[已完成][Demo]自动唤醒零感知",
                                        "element_token": "s1:1",
                                        "selected": True,
                                    }
                                ],
                            }
                        ),
                    )
                return self._proc(0, stdout="{}")

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir), "GEMINI_DISPATCH_QUEUE_QUIET": "1"}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home), \
                 mock.patch.object(q, "resolve_cua_bin", return_value="/fake/bin/cua-driver"), \
                 mock.patch.object(q, "probe_gemini_pids", return_value={4321}), \
                 mock.patch.object(q.time, "sleep", side_effect=fake_sleep), \
                 mock.patch.object(q.subprocess, "run", side_effect=fake_run):
                # 1) Direct cua_call wakes CuaDriver via open -g -j -a and transparently retries once
                ok, data, err = q.cua_call("list_windows", {"pid": 4321, "session": "s_test"})
                self.assertTrue(ok, err)
                self.assertEqual(err, "")
                self.assertEqual(len(data.get("windows") or []), 1)
                self.assertIn(["/usr/bin/open", "-g", "-j", "-a", "CuaDriver"], calls)
                self.assertEqual(sleeps[:2], [0.25, 0.25])

                # 2) Queue rename job hitting offline daemon recovers transparently with attempts == 0
                q._reset_cua_autowake_state()
                daemon_online["up"] = False
                sock_path.unlink()
                sleeps.clear()
                calls.clear()

                rc_add, res_add = q.cmd_rename(
                    rename_args(conversation_id="c_autowake1", title="[已完成][Demo]自动唤醒零感知")
                )
                self.assertEqual(rc_add, 0, res_add)
                job_id = res_add["id"]
                job_obj = q.read_json(q.job_file(q.queue_root(), "pending", job_id))
                assert job_obj is not None
                outcome = q.run_rename_job(q.queue_root(), job_obj, q.Options(use_guard=False, backend="cua"))
                self.assertEqual(outcome["outcome"], "renamed", outcome)
                done_job = q.read_json(q.job_file(q.queue_root(), "done", job_id))
                self.assertIsNotNone(done_job)
                self.assertEqual(done_job["attempts"], 0)
                self.assertEqual(calls.count(["/usr/bin/open", "-g", "-j", "-a", "CuaDriver"]), 1)

    def test_autowake_falls_back_to_open_without_j_when_hidden_flag_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td).resolve() / "fake_home"
            sock_path = fake_home / "Library" / "Caches" / "cua-driver" / "cua-driver.sock"
            calls: list[list[str]] = []
            woke = {"up": False}

            def fake_run(argv, **kwargs):
                cmd = [str(x) for x in argv]
                calls.append(cmd)
                if cmd == ["/usr/bin/open", "-g", "-j", "-a", "CuaDriver"]:
                    return self._proc(1, stderr="open: unrecognized option -j")
                if cmd == ["/usr/bin/open", "-g", "-a", "CuaDriver"]:
                    sock_path.parent.mkdir(parents=True, exist_ok=True)
                    sock_path.write_text("", encoding="utf-8")
                    woke["up"] = True
                    return self._proc(0)
                tool = cmd[2] if len(cmd) >= 4 and cmd[1] == "call" else cmd[1]
                if not woke["up"]:
                    return self._proc(1, stderr=f"connect {sock_path}: No such file or directory")
                if tool == "check_permissions":
                    return self._proc(0, stdout=json.dumps({"accessibility": True}))
                return self._proc(0, stdout=json.dumps({"apps": [{"bundle_id": q.GEMINI_BUNDLE_ID, "pid": 99}]}))

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(fake_home / "state"), "GEMINI_DISPATCH_QUEUE_QUIET": "1"}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home), \
                 mock.patch.object(q, "resolve_cua_bin", return_value="/fake/bin/cua-driver"), \
                 mock.patch.object(q.time, "sleep"), \
                 mock.patch.object(q.subprocess, "run", side_effect=fake_run):
                ok, data, err = q.cua_call("list_apps", {"session": "s_fb"})
                self.assertTrue(ok, err)
                self.assertEqual(data["apps"][0]["pid"], 99)
                self.assertIn(["/usr/bin/open", "-g", "-j", "-a", "CuaDriver"], calls)
                self.assertIn(["/usr/bin/open", "-g", "-a", "CuaDriver"], calls)

    def test_autowake_failure_does_not_infinite_loop_and_preserves_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "fake_home"
            state_dir = base / "state"
            log_file = base / "queue.log"
            sock_path = fake_home / "Library" / "Caches" / "cua-driver" / "cua-driver.sock"
            # Even with a stale socket file on disk, failed lightweight probes must time out cleanly without looping
            sock_path.parent.mkdir(parents=True, exist_ok=True)
            sock_path.write_text("", encoding="utf-8")
            orig_err = f"Cua Driver daemon is not running on {sock_path}."

            sleeps: list[float] = []
            list_windows_calls = {"n": 0}
            open_calls = {"n": 0}

            def fake_run_timeout(argv, **kwargs):
                cmd = [str(x) for x in argv]
                if cmd[:1] == ["/usr/bin/open"]:
                    open_calls["n"] += 1
                    return self._proc(0)
                tool = cmd[2] if len(cmd) >= 4 and cmd[1] == "call" else cmd[1]
                if tool == "list_windows":
                    list_windows_calls["n"] += 1
                return self._proc(1, stderr=orig_err)

            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_QUEUE_LOG": str(log_file),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                },
            ), \
                 mock.patch.object(q.Path, "home", return_value=fake_home), \
                 mock.patch.object(q, "resolve_cua_bin", return_value="/fake/bin/cua-driver"), \
                 mock.patch.object(q.time, "sleep", side_effect=lambda s: sleeps.append(s)), \
                 mock.patch.object(q.subprocess, "run", side_effect=fake_run_timeout):
                ok, data, err = q.cua_call("list_windows", {"pid": 1})
                self.assertFalse(ok)
                self.assertEqual(data, {})
                self.assertEqual(err, orig_err)
                self.assertEqual(open_calls["n"], 1)
                # Wake failed -> original list_windows was invoked once and NOT retried in a loop
                self.assertEqual(list_windows_calls["n"], 1)
                self.assertEqual(len(sleeps), 20)
                self.assertTrue(all(s == 0.25 for s in sleeps))
                self.assertIn("cua-autowake timed out", log_file.read_text(encoding="utf-8"))

                # Subcase B: wake probe succeeds, but the 1x transparent retry itself still fails -> retries at most once
                q._reset_cua_autowake_state()
                retry_calls = {"list_windows": 0, "open": 0}

                def fake_run_retry_still_down(argv, **kwargs):
                    cmd = [str(x) for x in argv]
                    if cmd[:1] == ["/usr/bin/open"]:
                        retry_calls["open"] += 1
                        return self._proc(0)
                    tool = cmd[2] if len(cmd) >= 4 and cmd[1] == "call" else cmd[1]
                    if tool == "check_permissions":
                        return self._proc(0, stdout=json.dumps({"accessibility": True}))
                    if tool == "list_windows":
                        retry_calls["list_windows"] += 1
                        return self._proc(1, stderr=f"connect {sock_path}: Connection refused")
                    return self._proc(1, stderr=orig_err)

                with mock.patch.object(q.subprocess, "run", side_effect=fake_run_retry_still_down):
                    ok2, _, err2 = q.cua_call("list_windows", {"pid": 1})
                    self.assertFalse(ok2)
                    self.assertIn("cua-driver.sock: Connection refused", err2)
                    self.assertEqual(retry_calls["open"], 1)
                    self.assertEqual(retry_calls["list_windows"], 2)  # initial + 1 transparent retry only

    def test_autowake_cooldown_throttles_repeated_launches_within_15s_and_allows_after_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td).resolve() / "fake_home"
            sock_path = fake_home / "Library" / "Caches" / "cua-driver" / "cua-driver.sock"
            clock = {"t": 100.0}
            open_calls = {"n": 0}
            allow_wake = {"ok": False}

            def fake_monotonic() -> float:
                return clock["t"]

            def fake_sleep(sec: float) -> None:
                clock["t"] += sec

            def fake_run(argv, **kwargs):
                cmd = [str(x) for x in argv]
                if cmd[:1] == ["/usr/bin/open"]:
                    open_calls["n"] += 1
                    if allow_wake["ok"]:
                        sock_path.parent.mkdir(parents=True, exist_ok=True)
                        sock_path.write_text("", encoding="utf-8")
                    return self._proc(0)
                tool = cmd[2] if len(cmd) >= 4 and cmd[1] == "call" else cmd[1]
                if allow_wake["ok"] and sock_path.exists():
                    if tool == "check_permissions":
                        return self._proc(0, stdout=json.dumps({"accessibility": True}))
                    return self._proc(0, stdout=json.dumps({"apps": []}))
                return self._proc(1, stderr=f"Cua Driver daemon is not running on {sock_path}.")

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(fake_home / "state"), "GEMINI_DISPATCH_QUEUE_QUIET": "1"}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home), \
                 mock.patch.object(q, "resolve_cua_bin", return_value="/fake/bin/cua-driver"), \
                 mock.patch.object(q.time, "monotonic", side_effect=fake_monotonic), \
                 mock.patch.object(q.time, "sleep", side_effect=fake_sleep), \
                 mock.patch.object(q.subprocess, "run", side_effect=fake_run):
                # 1st attempt at t=100.0 -> triggers open (#1) and times out at t=105.0
                ok1, _, _ = q.cua_call("list_apps", {})
                self.assertFalse(ok1)
                self.assertEqual(open_calls["n"], 1)

                # Subsequent calls at t=106.0 and t=114.9 (< 100.0 + 15.0) MUST be throttled (0 extra open calls, 0 sleep)
                clock["t"] = 106.0
                t_before = clock["t"]
                ok2, _, _ = q.cua_call("list_apps", {})
                self.assertFalse(ok2)
                self.assertEqual(open_calls["n"], 1)
                self.assertEqual(clock["t"], t_before)

                clock["t"] = 114.9
                ok3, _, _ = q.cua_call("list_apps", {})
                self.assertFalse(ok3)
                self.assertEqual(open_calls["n"], 1)

                # At t=115.1 (> 15s since t=100.0), cooldown expires -> triggers open (#2) and recovers!
                clock["t"] = 115.1
                allow_wake["ok"] = True
                ok4, data4, err4 = q.cua_call("list_apps", {})
                self.assertTrue(ok4, err4)
                self.assertEqual(data4, {"apps": []})
                self.assertEqual(open_calls["n"], 2)

    def test_non_daemon_refusal_error_never_triggers_autowake(self) -> None:
        open_calls = {"n": 0}

        def fake_run(argv, **kwargs):
            cmd = [str(x) for x in argv]
            if cmd[:1] == ["/usr/bin/open"]:
                open_calls["n"] += 1
                return self._proc(0)
            return self._proc(
                0,
                stdout=json.dumps(
                    {"refusal": {"code": "stale_element_token", "message": "element expired (cua-driver.sock active)"}}
                ),
            )

        with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_QUEUE_QUIET": "1"}), \
             mock.patch.object(q, "resolve_cua_bin", return_value="/fake/bin/cua-driver"), \
             mock.patch.object(q.subprocess, "run", side_effect=fake_run):
            ok, _, err = q.cua_call("click", {"element_token": "s1:9"})
            self.assertFalse(ok)
            self.assertIn("stale_element_token", err)
            self.assertEqual(open_calls["n"], 0)


def assert_all_parser_actions_expand_help(test_case: unittest.TestCase) -> int:
    """Walk build_parser() root + subparsers across queue/guard/tracker and expand every action help string."""
    import gemini_dispatch_guard as guard_mod
    import gemini_task_tracker as tracker_mod

    expanded_count = 0
    for mod_name, mod in (
        ("gemini_dispatch_queue", q),
        ("gemini_dispatch_guard", guard_mod),
        ("gemini_task_tracker", tracker_mod),
    ):
        root_parser = mod.build_parser()
        seen_ids: set[int] = set()
        queue_stack: list[tuple[str, argparse.ArgumentParser]] = [(mod_name, root_parser)]
        visited_names: set[str] = set()
        while queue_stack:
            parser_path, parser = queue_stack.pop(0)
            if id(parser) in seen_ids:
                continue
            seen_ids.add(id(parser))
            visited_names.add(parser_path)
            formatter = parser._get_formatter()
            for action in parser._actions:
                if action.help and action.help is not argparse.SUPPRESS:
                    expanded = formatter._expand_help(action)
                    test_case.assertIsInstance(expanded, str, f"{parser_path}:{action.option_strings or action.dest}")
                    expanded_count += 1
                if isinstance(action, argparse._SubParsersAction):
                    for choice_action in getattr(action, "_choices_actions", ()):
                        if choice_action.help and choice_action.help is not argparse.SUPPRESS:
                            expanded_choice = formatter._expand_help(choice_action)
                            test_case.assertIsInstance(expanded_choice, str, f"{parser_path}:{choice_action.dest}")
                            expanded_count += 1
                    for sub_name, sub_parser in action.choices.items():
                        queue_stack.append((f"{parser_path}.{sub_name}", sub_parser))
            rendered_help = parser.format_help()
            test_case.assertIsInstance(rendered_help, str)
            if parser_path == "gemini_dispatch_queue.delete":
                test_case.assertIn("100% immune", " ".join(rendered_help.split()))
        if mod_name == "gemini_dispatch_queue":
            for expected_sub in ("add", "rename", "delete", "relay", "status", "gates", "config", "drain", "install-launchd"):
                test_case.assertIn(f"gemini_dispatch_queue.{expected_sub}", visited_names)
    test_case.assertGreater(expanded_count, 50)
    return expanded_count


class ArgparsePy314HelpRegressionTests(unittest.TestCase):
    def test_all_parsers_and_subparsers_expand_help_without_unescaped_percent_crash(self) -> None:
        assert_all_parser_actions_expand_help(self)


class DynamicRuntimeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gemini-queue-dyn-cfg-")
        self.base = Path(self.tmp.name)
        self.state_dir = self.base / "state"
        self.workdir = self.base / "repo"
        self.workdir.mkdir(parents=True)
        self.env = mock.patch.dict(
            os.environ,
            {
                "GEMINI_DISPATCH_STATE_DIR": str(self.state_dir),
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
        self.patches = [
            mock.patch.object(q, "probe_gemini_running", return_value=True),
            mock.patch.object(q, "probe_screen_locked", return_value=False),
            mock.patch.object(q, "probe_idle_seconds", return_value=999.0),
            mock.patch.object(q, "probe_quota_available", return_value={"available": True, "source": "clear"}),
            mock.patch.object(q, "register_in_tracker", return_value={}),
            mock.patch.object(q, "mark_quota"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_default_max_open_is_7_across_cli_and_install_script(self) -> None:
        self.assertEqual(q.DEFAULT_MAX_OPEN, 7)
        parser = q.build_parser()
        for subcmd in ("drain", "status", "gates", "install-launchd"):
            ns = parser.parse_args([subcmd])
            self.assertEqual(ns.max_open, 7, subcmd)
        install_sh = SCRIPT_DIR.parent.parent.parent / "scripts" / "install-dispatch.sh"
        if install_sh.is_file():
            content = install_sh.read_text(encoding="utf-8")
            self.assertIn("install-launchd --interval 30 --max-open 7", content)

    def test_queue_config_json_overrides_cli_max_open_in_drain_and_status_unless_ignored(self) -> None:
        rc_add, added = q.cmd_add(
            add_args(
                dir=str(self.workdir),
                title="[进行中][Demo]动态并发覆盖测试",
                prompt="verify dynamic max_open override",
            )
        )
        self.assertEqual(rc_add, 0, added)
        parser = q.build_parser()

        def fake_exec(job, pfile, opts, workspace_ctx=None):
            return 0, json.dumps({"status": "dispatched", "conversation_id": "c_dyn_cfg_1", "title": job["title"]})

        with mock.patch.object(q, "open_task_worktrees", return_value=(5, set())), \
             mock.patch.object(q, "dispatch_executor", side_effect=fake_exec), \
             mock.patch.object(q, "resolve_cua_bin", return_value=None):
            # 1) Without queue-config.json, CLI --max-open 3 blocks when 5 tasks are open
            rc_st0, st0 = q.cmd_status(parser.parse_args(["status", "--max-open", "3"]))
            self.assertEqual(rc_st0, 0)
            self.assertEqual(st0["max_open"], 3)
            self.assertEqual(st0["max_open_source"], "cli_or_default")
            self.assertIn("open_cap(5/3)", st0["gates"]["blocked_by"])

            rc_d0, d0 = q.cmd_drain(parser.parse_args(["drain", "--max-open", "3"]))
            self.assertEqual(rc_d0, 0)
            self.assertEqual(d0["processed"], [])
            self.assertIn("open_cap(5/3)", d0["blocked_by"])

            # 2) Write <state_dir>/queue-config.json with {"max_open": 10} -> overrides CLI --max-open 3
            cfg_file = self.state_dir / "queue-config.json"
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(json.dumps({"max_open": 10}), encoding="utf-8")

            rc_st1, st1 = q.cmd_status(parser.parse_args(["status", "--max-open", "3"]))
            self.assertEqual(rc_st1, 0)
            self.assertEqual(st1["max_open"], 10)
            self.assertEqual(st1["max_open_source"], "queue_config")
            self.assertEqual(st1["gates"]["details"]["max_open"], 10)
            self.assertEqual(st1["gates"]["blocked_by"], [])

            # 3) Passing --ignore-runtime-config honors CLI --max-open 3 again
            rc_st_ign, st_ign = q.cmd_status(parser.parse_args(["status", "--max-open", "3", "--ignore-runtime-config"]))
            self.assertEqual(rc_st_ign, 0)
            self.assertEqual(st_ign["max_open"], 3)
            self.assertEqual(st_ign["max_open_source"], "cli_or_default")
            self.assertIn("open_cap(5/3)", st_ign["gates"]["blocked_by"])

            rc_d_ign, d_ign = q.cmd_drain(parser.parse_args(["drain", "--max-open", "3", "--ignore-runtime-config"]))
            self.assertEqual(rc_d_ign, 0)
            self.assertEqual(d_ign["max_open"], 3)
            self.assertEqual(d_ign["processed"], [])
            self.assertIn("open_cap(5/3)", d_ign["blocked_by"])

            # 4) Standard drain --max-open 3 uses queue-config.json (10) and dispatches the pending job!
            rc_d1, d1 = q.cmd_drain(parser.parse_args(["drain", "--max-open", "3"]))
            self.assertEqual(rc_d1, 0)
            self.assertEqual(d1["max_open"], 10)
            self.assertEqual(d1["max_open_source"], "queue_config")
            self.assertEqual(len(d1["processed"]), 1)
            self.assertEqual(d1["processed"][0]["id"], added["id"])
            self.assertEqual(d1["processed"][0]["outcome"], "dispatched")

    def test_config_subcommand_read_write_clear_validation_and_pending_wakeup(self) -> None:
        parser = q.build_parser()
        pending_dir = self.root / "pending"
        cfg_file = self.state_dir / "queue-config.json"

        # Initial --show: absent config -> defaults to 7, does not wake pending
        old_ts = time.time() - 300.0
        os.utime(pending_dir, (old_ts, old_ts))
        before_mtime = pending_dir.stat().st_mtime

        rc_show0, out_show0 = q.cmd_config(parser.parse_args(["config", "--show"]))
        self.assertEqual(rc_show0, 0)
        self.assertFalse(out_show0["exists"])
        self.assertFalse(out_show0["updated"])
        self.assertFalse(out_show0["woke_pending"])
        self.assertEqual(out_show0["effective_max_open"], 7)
        self.assertEqual(out_show0["max_open_source"], "cli_or_default")
        self.assertAlmostEqual(pending_dir.stat().st_mtime, before_mtime, places=1)

        # Validation: --max-open < 1 rejected with exit code 2
        rc_bad, out_bad = q.cmd_config(parser.parse_args(["config", "--max-open", "0"]))
        self.assertEqual(rc_bad, 2)
        self.assertFalse(out_bad["ok"])
        self.assertFalse(cfg_file.exists())

        # Set --max-open 11 -> writes queue-config.json & wakes pending/ without leaving stray dotfiles
        rc_set, out_set = q.cmd_config(parser.parse_args(["config", "--max-open", "11"]))
        self.assertEqual(rc_set, 0, out_set)
        self.assertTrue(out_set["updated"])
        self.assertTrue(out_set["woke_pending"])
        self.assertTrue(cfg_file.exists())
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8")), {"max_open": 11})
        self.assertEqual(out_set["effective_max_open"], 11)
        self.assertEqual(out_set["max_open_source"], "queue_config")
        self.assertGreater(pending_dir.stat().st_mtime, before_mtime + 100.0)
        self.assertEqual(list(pending_dir.iterdir()), [])

        # Clear --clear-max-open -> removes override, restores default 7, and wakes pending/
        os.utime(pending_dir, (old_ts, old_ts))
        rc_clr, out_clr = q.cmd_config(parser.parse_args(["config", "--clear-max-open"]))
        self.assertEqual(rc_clr, 0, out_clr)
        self.assertTrue(out_clr["updated"])
        self.assertTrue(out_clr["woke_pending"])
        self.assertEqual(out_clr["effective_max_open"], 7)
        self.assertEqual(out_clr["max_open_source"], "cli_or_default")
        self.assertIsNone(out_clr["max_open"])
        self.assertFalse(cfg_file.exists())
        self.assertGreater(pending_dir.stat().st_mtime, before_mtime + 100.0)

    def test_malformed_runtime_config_falls_back_cleanly(self) -> None:
        cfg_file = self.state_dir / "queue-config.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        parser = q.build_parser()
        for bad_content in ("{not valid json", json.dumps({"max_open": 0}), json.dumps({"max_open": "abc"}), json.dumps({"max_open": True})):
            cfg_file.write_text(bad_content, encoding="utf-8")
            rc_st, st = q.cmd_status(parser.parse_args(["status", "--max-open", "4"]))
            self.assertEqual(rc_st, 0)
            self.assertEqual(st["max_open"], 4)
            self.assertEqual(st["max_open_source"], "cli_or_default")


class NSOpenPanelTruncationAndSecondaryWindowTests(unittest.TestCase):
    """Regression coverage for the 4 telemetry-verified NSOpenPanel & secondary-window root causes."""

    def setUp(self) -> None:
        q._NEW_WINDOW_MENU_UNSUPPORTED = False
        q._reset_active_trace()

    def tearDown(self) -> None:
        q._NEW_WINDOW_MENU_UNSUPPORTED = False
        q._reset_active_trace()

    def test_rc1_large_dir_shallow_scan_hits_pathtextfield_and_okbutton_without_truncation(self) -> None:
        """Root Cause 1b: >800 Finder file rows truncate full DFS scan, but shallow max_depth=7/6 targeted scans hit PathTextField & OKButton."""
        target_dir = "/Volumes/WorkSSD/large-workspace"
        file_list_rows = [
            {"role": "AXTextField", "value": f"item_{i:04d}.txt", "element_token": f"tok_row_{i}"}
            for i in range(800)
        ]
        state = {
            "open_panel": False,
            "goto_open": False,
            "typed_path": "",
            "chip": "Folders",
            "open_panel_reads": [],
        }

        def fake_cua(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if state["open_panel"]:
                    wins.append({"window_id": 45430, "pid": 123, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "tok_add":
                    state["open_panel"] = True
                elif tok == "tok_ok_shallow" and state["typed_path"] == target_dir and not state["goto_open"]:
                    state["open_panel"] = False
                    state["chip"] = "large-workspace"
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                state["goto_open"] = True
                return True, {"effect": "applied"}, ""
            if tool == "set_value" and state["goto_open"] and payload.get("element_token") == "tok_path_shallow":
                state["typed_path"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return" and state["goto_open"]:
                state["goto_open"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 45430:
                state["open_panel_reads"].append((max_depth, query, max_elements, since))
                if since == "latest":
                    # Simulate non-delta full dump (> pre_total_els) or empty delta
                    return True, [], ""
                if max_depth == 7 and "PathTextField" in query and max_elements == 250:
                    els_sh = [{"role": "AXTextField", "identifier": "NSSearchField", "placeholder": "Search", "element_token": "tok_search"}]
                    if state["goto_open"]:
                        els_sh.append(
                            {
                                "role": "AXTextField",
                                "identifier": "PathTextField",
                                "value": state["typed_path"] or "/Users/lincoln/",
                                "focused": True,
                                "element_token": "tok_path_shallow",
                            }
                        )
                    return True, els_sh, "ShallowPathScan"
                if max_depth == 6:
                    # Shallow OKButton scan returns bottom Open button without 800-row Finder truncation
                    return True, [
                        {"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_ok_shallow"},
                    ], "ShallowOkScan"
                # Full DFS scan (max_depth=None, max_elements=800) is truncated by 800 Finder file-list items!
                # Neither PathTextField nor OKButton appears in the first 800 elements.
                return True, list(file_list_rows), "Truncated800FileRows"
            if "Add new folder" in query:
                return True, [{"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"}], "menu"
            return True, [{"role": "AXButton", "label": state["chip"], "enabled": True, "element_token": "tok_folders"}], state["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok, reason = q._attach_one_folder_cua(123, 1, target_dir, "s-rc1-large")

        self.assertTrue(ok, reason)
        self.assertEqual(state["typed_path"], target_dir)
        self.assertEqual(state["chip"], "large-workspace")
        # Confirm shallow targeted scan (max_depth=7, max_elements=250) was issued
        self.assertTrue(
            any(
                md == 7 and "PathTextField|Go to|goto|path|前往|路径|AXSheet|AXTextField|AXComboBox" == qry and me == 250
                for md, qry, me, _ in state["open_panel_reads"]
            ),
            f"expected max_depth=7 shallow PathTextField scan, got {state['open_panel_reads']}",
        )

    def test_rc1_home_shortcut_shallow_okbutton_and_forbids_blind_return_when_okbutton_missing(self) -> None:
        """Root Cause 1a: _try_home_shortcut_attach uses shallow max_depth=6 OKButton scan and NEVER sends blind Return when hm_ok_btn is None."""
        home_dir = str(Path.home())
        home_name = Path(home_dir).name
        truncated_rows = [
            {"role": "AXTextField", "value": f"home_file_{i}.md", "element_token": f"hf_{i}"}
            for i in range(800)
        ]

        # Subcase A: Full scan truncated at 800 rows, shallow max_depth=6 finds '打开' button -> attaches immediately
        st_a = {"open_panel": False, "at_home": False, "chip": "Folders"}

        def fake_cua_a(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if st_a["open_panel"]:
                    wins.append({"window_id": 45431, "pid": 123, "layer": 0, "title": "打开", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "tok_add":
                    st_a["open_panel"] = True
                elif tok == "tok_hm_ok_shallow" and st_a["at_home"]:
                    st_a["open_panel"] = False
                    st_a["chip"] = home_name
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "h"]:
                st_a["at_home"] = True
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read_a(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 45431:
                if max_depth == 6 and query:
                    return True, [{"role": "AXButton", "label": "打开", "enabled": True, "element_token": "tok_hm_ok_shallow"}], "shallow6"
                return True, list(truncated_rows), "truncated800"
            if "Add new folder" in query:
                return True, [{"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"}], "menu"
            return True, [{"role": "AXButton", "label": st_a["chip"], "enabled": True, "element_token": "tok_folders"}], st_a["chip"]

        # Note: use new=fake_cua_a (plain function without _mock_name) to exercise live fast_pre_goto path!
        with mock.patch.object(q, "cua_call", new=fake_cua_a), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_a), \
             mock.patch.object(q.time, "sleep"):
            ok_a, reason_a = q._attach_one_folder_cua(123, 1, home_dir, "s-rc1-hm-ok")
        self.assertTrue(ok_a, reason_a)
        self.assertEqual(st_a["chip"], home_name)

        # Subcase B: hm_ok_btn is None across all scans -> MUST NOT send press_key('return') during Home shortcut!
        st_b = {
            "open_panel": False,
            "in_home_shortcut": False,
            "goto_open": False,
            "blind_returns_during_home": 0,
            "typed_path": "",
            "chip": "Folders",
        }

        def fake_cua_b(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if st_b["open_panel"]:
                    wins.append({"window_id": 45432, "pid": 123, "layer": 0, "title": "Open", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "tok_add":
                    st_b["open_panel"] = True
                elif tok == "tok_goto_ok" and st_b["typed_path"] == home_dir:
                    st_b["open_panel"] = False
                    st_b["chip"] = home_name
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "h"]:
                st_b["in_home_shortcut"] = True
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                st_b["in_home_shortcut"] = False
                st_b["goto_open"] = True
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return":
                if st_b["in_home_shortcut"] and not st_b["goto_open"]:
                    st_b["blind_returns_during_home"] += 1
                    # If blind return were sent, it would enter a subfolder or close panel!
                    st_b["open_panel"] = False
                elif st_b["goto_open"]:
                    st_b["goto_open"] = False
                return True, {"effect": "applied"}, ""
            if tool == "set_value" and st_b["goto_open"]:
                st_b["typed_path"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read_b(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 45432:
                if st_b["in_home_shortcut"]:
                    # OKButton temporarily missing / truncated -> hm_ok_btn is None
                    return True, [{"role": "AXTextField", "value": "SubfolderA", "element_token": "sub1"}], "no_ok"
                els = []
                if st_b["goto_open"]:
                    els.append({"role": "AXTextField", "identifier": "PathTextField", "value": st_b["typed_path"], "element_token": "tok_pf"})
                if st_b["typed_path"] == home_dir and not st_b["goto_open"]:
                    els.append({"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_goto_ok"})
                return True, els, "goto"
            if "Add new folder" in query:
                return True, [{"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"}], "menu"
            return True, [{"role": "AXButton", "label": st_b["chip"], "enabled": True, "element_token": "tok_folders"}], st_b["chip"]

        with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_FAST_PRE_GOTO": "1"}), \
             mock.patch.object(q, "cua_call", new=fake_cua_b), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_b), \
             mock.patch.object(q.time, "sleep"):
            ok_b, reason_b = q._attach_one_folder_cua(123, 1, home_dir, "s-rc1-no-blind-ret")
        self.assertTrue(ok_b, reason_b)
        self.assertEqual(st_b["blind_returns_during_home"], 0)
        self.assertEqual(st_b["typed_path"], home_dir)

    def test_default_skips_fast_pre_goto_and_retries_okbutton_across_xpc_panel_service(self) -> None:
        """Default attach for ~ skips Cmd+Shift+H fast_pre_goto and scans delayed/XPC OpenAndSavePanelService OKButton."""
        home_dir = str(Path.home())
        home_name = Path(home_dir).name
        st = {
            "open_panel": False,
            "goto_open": False,
            "typed_path": "",
            "chip": "Folders",
            "home_shortcuts": 0,
            "ok_scans": 0,
            "clicked_xpc": False,
        }

        def fake_cua(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if st["open_panel"]:
                    wins.append({"window_id": 45600, "pid": 123, "layer": 0, "title": "Open", "is_on_screen": True})
                    wins.append({"window_id": 45601, "pid": 999, "layer": 0, "app_name": "Open and Save Panel Service", "title": "Open", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                tgt = payload.get("target") or {}
                if tok == "tok_add":
                    st["open_panel"] = True
                elif tok == "tok_xpc_ok" and tgt.get("pid") == 999 and tgt.get("window_id") == 45601:
                    st["clicked_xpc"] = True
                    st["open_panel"] = False
                    st["chip"] = home_name
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "h"]:
                st["home_shortcuts"] += 1
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                st["goto_open"] = True
                return True, {"effect": "applied"}, ""
            if tool == "set_value" and st["goto_open"]:
                st["typed_path"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return" and st["goto_open"]:
                st["goto_open"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 45600:
                if st["goto_open"]:
                    return True, [{"role": "AXTextField", "identifier": "PathTextField", "value": st["typed_path"], "element_token": "tok_pf"}], "goto"
                if st["typed_path"] == home_dir:
                    st["ok_scans"] += 1
                    return True, [{"role": "AXButton", "identifier": "OKButton", "label": "Select folder", "enabled": False, "element_token": "tok_dis"}], "disabled_ok"
                return True, [], "empty"
            if wid == 45601:
                if st["typed_path"] == home_dir and not st["goto_open"] and st["ok_scans"] >= 5:
                    return True, [{"role": "AXButton", "identifier": "OKButton", "label": "Select folder", "enabled": True, "element_token": "tok_xpc_ok"}], "xpc_ok"
                return True, [], "xpc_wait"
            if "Add new folder" in query:
                return True, [{"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"}], "menu"
            return True, [{"role": "AXButton", "label": st["chip"], "enabled": True, "element_token": "tok_folders"}], st["chip"]

        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(q, "cua_call", new=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            os.environ.pop("GEMINI_DISPATCH_FAST_PRE_GOTO", None)
            ok_res, reason_res = q._attach_one_folder_cua(123, 1, home_dir, "s-skip-fast-xpc-ok")
        self.assertTrue(ok_res, reason_res)
        self.assertEqual(st["home_shortcuts"], 0)
        self.assertTrue(st["clicked_xpc"])

    def test_upgrades_empty_xpc_open_panel_to_host_open_window(self) -> None:
        """When XPC OpenAndSavePanelService (els=0) is initially picked, upgrade to host Open window (els>0)."""
        home_dir = str(Path.home())
        home_name = Path(home_dir).name
        st = {
            "open_panel": False,
            "host_open_ready": False,
            "list_calls": 0,
            "goto_open": False,
            "typed_path": "",
            "chip": "Folders",
            "cmd_shift_g_wids": [],
        }

        def fake_cua(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "list_windows":
                st["list_calls"] += 1
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if st["open_panel"]:
                    if st["list_calls"] >= 6:
                        st["host_open_ready"] = True
                    if payload.get("pid") in (None, 999):
                        wins.append({"window_id": 45601, "pid": 999, "layer": 0, "app_name": "Open and Save Panel Service", "title": "Open", "is_on_screen": True})
                    if st["host_open_ready"] and payload.get("pid") in (None, 123):
                        wins.append({"window_id": 45600, "pid": 123, "layer": 0, "app_name": "Gemini", "title": "Open", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "tok_add":
                    st["open_panel"] = True
                elif tok == "tok_ok":
                    st["open_panel"] = False
                    st["chip"] = home_name
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                tgt = payload.get("target") or {}
                st["cmd_shift_g_wids"].append(tgt.get("window_id"))
                if tgt.get("window_id") == 45600:
                    st["goto_open"] = True
                    return True, {"effect": "applied"}, ""
                return False, {"code": "off_space_or_ax_unresolved"}, "off_space_or_ax_unresolved"
            if tool == "set_value" and st["goto_open"]:
                st["typed_path"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return" and st["goto_open"]:
                st["goto_open"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 45601:
                return True, [], "xpc_empty"
            if wid == 45600:
                if st["goto_open"]:
                    return True, [{"role": "AXTextField", "identifier": "PathTextField", "value": st["typed_path"], "element_token": "tok_pf"}], "goto"
                if st["typed_path"] == home_dir:
                    return True, [{"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_ok"}], "ok_ready"
                return True, [{"role": "AXOutline", "label": "Files", "element_token": "tok_tree"}], "host_open_tree"
            if "Add new folder" in query:
                return True, [{"role": "AXMenuItem", "label": "Add new folder...", "identifier": "performAction", "element_token": "tok_add"}], "menu"
            return True, [{"role": "AXButton", "label": st["chip"], "enabled": True, "element_token": "tok_folders"}], st["chip"]

        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(q, "cua_call", new=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            os.environ.pop("GEMINI_DISPATCH_FAST_PRE_GOTO", None)
            ok_res, reason_res = q._attach_one_folder_cua(123, 1, home_dir, "s-upgrade-xpc-to-host")
        self.assertTrue(ok_res, reason_res)
        self.assertIn(45600, st["cmd_shift_g_wids"])
        self.assertEqual(st["typed_path"], home_dir)

    def test_deep_chip_verification_and_blocking_allow_sheet_self_heal(self) -> None:
        """Verify chip at depth>12 (max_depth=None fallback) and self-heal when attached Allow sheet blocks Folders button."""
        home_dir = str(Path.home())
        home_name = Path(home_dir).name
        st = {"sheet_blocking": True, "chip": "Folders"}

        def fake_cua(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "click":
                tok = payload.get("element_token")
                if tok == "tok_folders" and st["sheet_blocking"]:
                    return False, {}, "stale_element_token: An attached sheet blocks this element"
                if tok == "tok_allow":
                    st["sheet_blocking"] = False
                    st["chip"] = home_name
                    return True, {"effect": "applied"}, ""
            return True, {"windows": [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if "Allow" in query and st["sheet_blocking"]:
                return True, [{"role": "AXButton", "label": "Allow", "enabled": True, "element_token": "tok_allow"}], "allow_sheet"
            if st["chip"] == home_name and max_depth is not None and max_depth <= 12:
                # Simulate deep SwiftUI hierarchy where composer chip is deeper than max_depth=12
                return True, [], "shallow_truncated"
            return True, [{"role": "AXButton", "label": st["chip"], "enabled": True, "element_token": "tok_folders"}], st["chip"]

        with mock.patch.object(q, "cua_call", new=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok_res, reason_res = q._attach_one_folder_cua(123, 1, home_dir, "s-deep-chip-allow-heal")
        self.assertTrue(ok_res, reason_res)
        self.assertFalse(st["sheet_blocking"])

    def test_rc2_popup_win_coord_click_reopens_nsopenpanel_after_close_or_window_not_found(self) -> None:
        """Root Cause 2: layer-101 popup_win coordinate click reopens NSOpenPanel & refreshes open_wid when panel closes or hits window_not_found."""
        home_dir = str(Path.home())
        home_name = Path(home_dir).name

        # Subcase A: add_item is None (layer-101 popup_win els_count=0); fast_pre_goto closes first panel (45430),
        # _open_nsopenpanel_from_folders_menu(reopen_menu=True) reopens via popup_win relative coords -> new wid 45500!
        st_a = {
            "popup_open": False,
            "open_wid": None,
            "next_open_wid": 45430,
            "goto_open": False,
            "typed_path": "",
            "chip": "Folders",
            "cmd_shift_g_targets": [],
            "coord_clicks": 0,
        }

        def fake_cua_a(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "list_windows":
                wins = [
                    {
                        "window_id": 1,
                        "pid": 123,
                        "layer": 0,
                        "title": "Gemini",
                        "is_on_screen": True,
                        "bounds": {"x": 100, "y": 100, "width": 1200, "height": 900},
                    }
                ]
                if st_a["popup_open"]:
                    wins.append(
                        {
                            "window_id": 45444,
                            "pid": 123,
                            "layer": 101,
                            "title": "",
                            "is_on_screen": True,
                            "bounds": {"x": 220, "y": 260, "width": 360, "height": 420},
                        }
                    )
                if st_a["open_wid"] is not None:
                    wins.append(
                        {
                            "window_id": st_a["open_wid"],
                            "pid": 123,
                            "layer": 0,
                            "title": "Open",
                            "identifier": "open-panel",
                            "is_on_screen": True,
                        }
                    )
                return True, {"windows": wins}, ""
            if tool == "get_window_state" and payload.get("include_screenshot"):
                return True, {"screenshot_width": 1200, "screenshot_height": 900}, ""
            if tool == "click":
                if payload.get("element_token") == "tok_folders":
                    st_a["popup_open"] = True
                    return True, {"effect": "applied"}, ""
                if "x" in payload and "y" in payload and st_a["popup_open"]:
                    st_a["coord_clicks"] += 1
                    st_a["popup_open"] = False
                    st_a["open_wid"] = st_a["next_open_wid"]
                    st_a["next_open_wid"] = 45500
                    return True, {"effect": "applied"}, ""
                if payload.get("element_token") == "tok_hm_ok_bad" and st_a["open_wid"] == 45430:
                    # Simulate first NSOpenPanel (45430) closing unexpectedly without attaching chip!
                    st_a["open_wid"] = None
                    return True, {"effect": "applied"}, ""
                if payload.get("element_token") == "tok_ok_45500" and st_a["open_wid"] == 45500 and st_a["typed_path"] == home_dir:
                    st_a["open_wid"] = None
                    st_a["chip"] = home_name
                    return True, {"effect": "applied"}, ""
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                tgt_wid = (payload.get("target") or {}).get("window_id")
                st_a["cmd_shift_g_targets"].append(tgt_wid)
                if tgt_wid == 45430:
                    return False, {}, "window_not_found: Window 45430 closed"
                st_a["goto_open"] = True
                return True, {"effect": "applied"}, ""
            if tool == "set_value" and st_a["goto_open"]:
                st_a["typed_path"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return" and st_a["goto_open"]:
                st_a["goto_open"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read_a(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 45444:
                # Layer-101 SwiftUI popup has 0 AX elements -> add_item is None, forcing popup_win coordinate click!
                return True, [], ""
            if wid == 45430:
                return True, [{"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_hm_ok_bad"}], "op1"
            if wid == 45500:
                els = [{"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_ok_45500"}]
                if st_a["goto_open"]:
                    els.append({"role": "AXTextField", "identifier": "PathTextField", "value": st_a["typed_path"], "element_token": "tok_pf_45500"})
                return True, els, "op2"
            if "Add new folder" in query:
                return True, [], ""
            return True, [{"role": "AXButton", "label": st_a["chip"], "enabled": True, "element_token": "tok_folders"}], st_a["chip"]

        with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_FAST_PRE_GOTO": "1"}), \
             mock.patch.object(q, "cua_call", new=fake_cua_a), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_a), \
             mock.patch.object(q.time, "sleep"):
            ok_a, reason_a = q._attach_one_folder_cua(123, 1, home_dir, "s-rc2-popup-reopen")

        self.assertTrue(ok_a, reason_a)
        self.assertEqual(st_a["coord_clicks"], 2)  # Opened 45430, then reopened 45500 via popup_win coords!
        self.assertNotIn(45430, st_a["cmd_shift_g_targets"])  # NEVER sent Cmd+Shift+G to dead 45430!
        self.assertEqual(st_a["cmd_shift_g_targets"], [45500])

        # Subcase B: Mid-goto_attempts window_not_found on non-home folder reopens via popup_win and refreshes open_wid
        ext_dir = "/Volumes/WorkSSD/subproj"
        st_b = {
            "popup_open": False,
            "open_wid": None,
            "next_open_wid": 45430,
            "goto_open": False,
            "typed_path": "",
            "chip": "Folders",
            "cmd_shift_g_targets": [],
        }

        def fake_cua_b(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "list_windows":
                wins = [
                    {
                        "window_id": 1,
                        "pid": 123,
                        "layer": 0,
                        "title": "Gemini",
                        "is_on_screen": True,
                        "bounds": {"x": 0, "y": 0, "width": 1200, "height": 900},
                    }
                ]
                if st_b["popup_open"]:
                    wins.append(
                        {
                            "window_id": 45445,
                            "pid": 123,
                            "layer": 101,
                            "title": "",
                            "is_on_screen": True,
                            "bounds": {"x": 150, "y": 200, "width": 360, "height": 420},
                        }
                    )
                if st_b["open_wid"] is not None:
                    wins.append({"window_id": st_b["open_wid"], "pid": 123, "layer": 0, "title": "Open", "is_on_screen": True})
                return True, {"windows": wins}, ""
            if tool == "get_window_state" and payload.get("include_screenshot"):
                return True, {"screenshot_width": 1200, "screenshot_height": 900}, ""
            if tool == "click":
                if payload.get("element_token") == "tok_folders":
                    st_b["popup_open"] = True
                elif "x" in payload and "y" in payload and st_b["popup_open"]:
                    st_b["popup_open"] = False
                    st_b["open_wid"] = st_b["next_open_wid"]
                    st_b["next_open_wid"] = 45600
                elif payload.get("element_token") == "tok_ok_45600" and st_b["open_wid"] == 45600:
                    st_b["open_wid"] = None
                    st_b["chip"] = "subproj"
                return True, {"effect": "applied"}, ""
            if tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                tgt_wid = (payload.get("target") or {}).get("window_id")
                st_b["cmd_shift_g_targets"].append(tgt_wid)
                if tgt_wid == 45430:
                    st_b["open_wid"] = None
                    return False, {}, "window_not_found: Window 45430 vanished"
                st_b["goto_open"] = True
                return True, {"effect": "applied"}, ""
            if tool == "set_value" and st_b["goto_open"]:
                st_b["typed_path"] = str(payload.get("value") or "")
                return True, {"effect": "applied"}, ""
            if tool == "press_key" and payload.get("key") == "return" and st_b["goto_open"]:
                st_b["goto_open"] = False
                return True, {"effect": "applied"}, ""
            return True, {"effect": "applied"}, ""

        def fake_read_b(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid == 45445:
                return True, [], ""
            if wid == 45430:
                return True, [], ""
            if wid == 45600:
                els = [{"role": "AXButton", "identifier": "OKButton", "label": "Open", "enabled": True, "element_token": "tok_ok_45600"}]
                if st_b["goto_open"]:
                    els.append({"role": "AXTextField", "identifier": "PathTextField", "value": st_b["typed_path"], "element_token": "tok_pf_45600"})
                return True, els, "op45600"
            if "Add new folder" in query:
                return True, [], ""
            return True, [{"role": "AXButton", "label": st_b["chip"], "enabled": True, "element_token": "tok_folders"}], st_b["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_b), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_b), \
             mock.patch.object(q.time, "sleep"):
            ok_b, reason_b = q._attach_one_folder_cua(123, 1, ext_dir, "s-rc2-wnf-mid")

        self.assertTrue(ok_b, reason_b)
        self.assertEqual(st_b["cmd_shift_g_targets"], [45430, 45600])
        self.assertEqual(st_b["chip"], "subproj")

    def test_rc3_lingering_layer0_open_panel_dismissed_and_never_scanned_as_folders_popup(self) -> None:
        """Root Cause 3: Lingering layer=0 'Open' window is dismissed via Escape before Folders click, and layer=0 / 'Open' windows are strictly skipped in popup scan."""
        home_dir = str(Path.home())
        home_name = Path(home_dir).name

        # Verify _non_settings_windows also filters lingering Open / open-panel windows
        wins_raw = [
            {"window_id": 101, "pid": 123, "layer": 0, "title": "Gemini", "width": 1200, "is_on_screen": True},
            {"window_id": 45449, "pid": 123, "layer": 0, "title": "Open", "width": 900, "is_on_screen": True},
            {"window_id": 45450, "pid": 123, "layer": 0, "title": "打开", "width": 900, "is_on_screen": True},
            {"window_id": 45451, "pid": 123, "layer": 0, "title": "", "identifier": "open-panel", "width": 900, "is_on_screen": True},
        ]
        self.assertEqual([w["window_id"] for w in q._non_settings_windows(wins_raw, expected_pid=123)], [101])

        state = {
            "stale_open_alive": True,
            "escape_targets": [],
            "folders_clicked": False,
            "clicked_tokens": [],
            "scanned_popup_wids": [],
            "chip": "Folders",
        }

        def fake_cua(tool: str, payload: dict, timeout_s: float = 20.0):
            if tool == "press_key" and payload.get("key") == "escape":
                tgt_wid = (payload.get("target") or {}).get("window_id")
                state["escape_targets"].append((tgt_wid, state["folders_clicked"]))
                if tgt_wid == 45449 and not state["folders_clicked"]:
                    state["stale_open_alive"] = False
                return True, {"effect": "applied"}, ""
            if tool == "click":
                tok = payload.get("element_token")
                state["clicked_tokens"].append(tok)
                if tok == "tok_folders":
                    state["folders_clicked"] = True
                elif tok == "tok_real_popup_home":
                    state["chip"] = home_name
                return True, {"effect": "applied"}, ""
            if tool == "list_windows":
                wins = [
                    {"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True},
                    # Another normal layer=0 Gemini window that must ALSO be skipped by Folders popup scan
                    {"window_id": 2, "pid": 123, "layer": 0, "title": "Gemini Secondary", "is_on_screen": True},
                ]
                if state["stale_open_alive"]:
                    wins.append({"window_id": 45449, "pid": 123, "layer": 0, "title": "Open", "is_on_screen": True})
                if state["folders_clicked"]:
                    # Even if an 'Open' titled window appeared at non-zero layer alongside real layer-101 popup, skip it!
                    wins.append({"window_id": 45499, "pid": 123, "layer": 101, "title": "Open", "bounds": {"width": 800, "height": 600}, "is_on_screen": True})
                    wins.append({"window_id": 45444, "pid": 123, "layer": 101, "title": "", "bounds": {"width": 320, "height": 420}, "is_on_screen": True})
                return True, {"windows": wins}, ""
            return True, {"effect": "applied"}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=10000, since="", max_depth=None):
            if wid in (2, 45449, 45499):
                state["scanned_popup_wids"].append(wid)
                # Poison trap: Finder sidebar AXCell labeled home_name ('lincoln')
                return True, [
                    {"role": "AXCell", "label": home_name, "element_token": f"tok_poison_axcell_{wid}"},
                ], "FinderSidebarPoison"
            if wid == 45444:
                state["scanned_popup_wids"].append(wid)
                return True, [
                    {"role": "AXButton", "label": home_name, "element_token": "tok_real_popup_home"},
                ], "RealFoldersPopup"
            if query == "action-button-1|Allow|允许|Connect|连接|Trust|信任":
                return True, [], ""
            return True, [{"role": "AXButton", "label": state["chip"], "enabled": True, "element_token": "tok_folders"}], state["chip"]

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok, reason = q._attach_one_folder_cua(123, 1, home_dir, "s-rc3-stale-open")

        self.assertTrue(ok, reason)
        # 1) Lingering Open panel (45449) was dismissed with Escape BEFORE clicking Folders (folders_clicked == False)
        self.assertIn((45449, False), state["escape_targets"])
        self.assertFalse(state["stale_open_alive"])
        # 2) Popup scan ONLY inspected real layer-101 popup 45444 — NEVER layer=0 win 2 or Open-titled 45449/45499
        self.assertEqual(state["scanned_popup_wids"], [45444])
        self.assertIn("tok_real_popup_home", state["clicked_tokens"])
        self.assertFalse(any(str(t).startswith("tok_poison_axcell_") for t in state["clicked_tokens"]))

    def test_rc4_env_var_compat_launchd_dual_vars_and_user_draft_auto_switches_to_secondary_window(self) -> None:
        """Root Cause 4: GEMINI_QUEUE_TRY_NEW_WINDOW/SPAWN_NEW_WINDOW dual support, install-launchd writes both, and primary draft auto-spawns/switches to secondary window."""
        import plistlib

        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "fake_home"
            state_dir = base / "state"
            repo = base / "repo"
            fake_home.mkdir(parents=True)
            repo.mkdir(parents=True)

            # 4a-1) cmd_install_launchd writes BOTH GEMINI_QUEUE_TRY_NEW_WINDOW=1 and GEMINI_QUEUE_SPAWN_NEW_WINDOW=1
            fake_proc = mock.MagicMock(returncode=0, stdout="", stderr="")
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir), "GEMINI_DISPATCH_QUEUE_QUIET": "1"}), \
                 mock.patch.object(q.Path, "home", return_value=fake_home), \
                 mock.patch.object(q.subprocess, "run", return_value=fake_proc):
                ns_inst = q.build_parser().parse_args(["install-launchd", "--interval", "30", "--max-open", "7"])
                rc_inst, res_inst = q.cmd_install_launchd(ns_inst)
                self.assertEqual(rc_inst, 0, res_inst)
                plist_data = plistlib.loads(Path(res_inst["plist"]).read_bytes())
                env_vars = plist_data["EnvironmentVariables"]
                self.assertEqual(env_vars.get("GEMINI_QUEUE_TRY_NEW_WINDOW"), "1")
                self.assertEqual(env_vars.get("GEMINI_QUEUE_SPAWN_NEW_WINDOW"), "1")
                self.assertEqual(env_vars.get("GEMINI_QUEUE_KEEP_SECONDARY_WINDOW"), "1")

            # 4a-2) GEMINI_QUEUE_TRY_NEW_WINDOW=1 alone triggers proactive secondary window in offscreen_gemini_workspace
            proactive_state = {"sec_spawned": False}

            def fake_cua_proactive(tool: str, payload: dict, timeout_s: float = 20.0):
                if tool == "invoke_menu" and payload.get("path") == ["File", "New Window"]:
                    proactive_state["sec_spawned"] = True
                    return True, {}, ""
                if tool == "list_windows":
                    wins = [{"pid": 777, "bundle_id": q.GEMINI_BUNDLE_ID, "window_id": 101, "title": "Gemini", "width": 1400, "is_on_screen": True}]
                    if proactive_state["sec_spawned"]:
                        wins.append({"pid": 777, "bundle_id": q.GEMINI_BUNDLE_ID, "window_id": 202, "title": "Gemini", "width": 1200, "is_on_screen": True})
                    return True, {"windows": wins}, ""
                if tool == "get_window_state":
                    wid = payload.get("window_id")
                    return True, {
                        "snapshot_id": f"sp{wid}",
                        "elements": [
                            {"role": "AXButton", "label": "New chat", "element_token": f"sp{wid}:1"},
                            {"role": "AXTextArea", "identifier": "chat_input_text_field", "value": "Assign a task", "element_token": f"sp{wid}:2"},
                        ],
                    }, ""
                return True, {}, ""

            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                    "GEMINI_QUEUE_TRY_NEW_WINDOW": "1",
                },
                clear=False,
            ):
                os.environ.pop("GEMINI_QUEUE_SPAWN_NEW_WINDOW", None)
                self.assertTrue(q._should_try_new_window())
                with mock.patch.object(q, "resolve_cua_bin", return_value="/fake/cua"), \
                     mock.patch.object(q, "probe_gemini_pids", return_value={777}), \
                     mock.patch.object(q, "cua_call", side_effect=fake_cua_proactive), \
                     mock.patch.object(q.time, "sleep"):
                    with q.offscreen_gemini_workspace("job_try_env", enabled=True) as wctx:
                        self.assertEqual(wctx["window_id"], 202)
                        self.assertTrue(wctx["secondary_window"])
                        self.assertFalse(wctx["has_user_draft"])

            # 4b-1) Primary window has unsent user draft + invoke_menu unsupported -> Cmd+N fallback spawns secondary window 303
            #       and run_job dispatches cleanly instead of looping deferred_user_draft!
            draft_state = {"cmd_n_spawned": False, "tools_on_101": []}

            def fake_cua_draft_escape(tool: str, payload: dict, timeout_s: float = 20.0):
                tgt_wid = (payload.get("target") or {}).get("window_id") or payload.get("window_id")
                if tgt_wid == 101:
                    draft_state["tools_on_101"].append(tool)
                if tool == "invoke_menu":
                    return False, {}, "menu_item_not_found"
                if tool == "hotkey" and payload.get("keys") == ["cmd", "n"]:
                    draft_state["cmd_n_spawned"] = True
                    return True, {"effect": "applied"}, ""
                if tool == "list_windows":
                    wins = [{"pid": 777, "bundle_id": q.GEMINI_BUNDLE_ID, "window_id": 101, "title": "[管理] 总控", "width": 1400, "is_on_screen": True}]
                    if draft_state["cmd_n_spawned"]:
                        wins.append({"pid": 777, "bundle_id": q.GEMINI_BUNDLE_ID, "window_id": 303, "title": "Gemini", "width": 1200, "is_on_screen": True})
                    return True, {"windows": wins}, ""
                if tool == "get_window_state":
                    if payload.get("window_id") == 101:
                        return True, {
                            "snapshot_id": "s101",
                            "elements": [
                                {"role": "AXButton", "label": "New chat", "element_token": "s101:1"},
                                {"role": "AXRow", "identifier": "sidebar.conversation.c_mgmt", "label": "[管理] 总控", "selected": True, "element_token": "s101:2"},
                                {"role": "AXTextArea", "identifier": "chat_input_text_field", "value": "我正在主窗口输入长草稿，绝不能阻塞或覆盖", "element_token": "s101:3"},
                                {"role": "AXButton", "identifier": "send_button", "label": "Submit", "enabled": True, "element_token": "s101:4"},
                            ],
                        }, ""
                    return True, {
                        "snapshot_id": "s303",
                        "elements": [
                            {"role": "AXButton", "label": "New chat", "element_token": "s303:1"},
                            {"role": "AXRow", "identifier": "sidebar.conversation.c_mgmt", "label": "[管理] 总控", "element_token": "s303:2"},
                            {"role": "AXTextArea", "identifier": "chat_input_text_field", "value": "Assign a task", "element_token": "s303:3"},
                        ],
                    }, ""
                return True, {}, ""

            dispatched_wids: list[int] = []

            def fake_exec_on_sec(job, pfile, opts, workspace_ctx=None):
                wctx_in = workspace_ctx or {}
                dispatched_wids.append(int(wctx_in.get("window_id") or 0))
                return 0, json.dumps({"status": "dispatched", "conversation_id": "c_from_sec303", "title": job["title"]})

            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                },
                clear=False,
            ):
                os.environ.pop("GEMINI_QUEUE_TRY_NEW_WINDOW", None)
                os.environ.pop("GEMINI_QUEUE_SPAWN_NEW_WINDOW", None)
                q.ensure_dirs(q.queue_root())
                rc_add, added = q.cmd_add(
                    add_args(title="[进行中][Demo]主窗草稿自动切副窗", dir=str(repo), prompt="dispatch in secondary win", no_home=True, force=True)
                )
                self.assertEqual(rc_add, 0, added)
                job_obj = q.read_json(q.job_file(q.queue_root(), "pending", added["id"]))
                assert job_obj is not None

                with mock.patch.object(q, "resolve_cua_bin", return_value="/fake/cua"), \
                     mock.patch.object(q, "probe_gemini_pids", return_value={777}), \
                     mock.patch.object(q, "cua_call", side_effect=fake_cua_draft_escape), \
                     mock.patch.object(q, "dispatch_executor", side_effect=fake_exec_on_sec), \
                     mock.patch.object(q, "register_in_tracker", return_value={}), \
                     mock.patch.object(q.time, "sleep"):
                    out_escape = q.run_job(
                        q.queue_root(),
                        job_obj,
                        q.Options(use_guard=False, use_agent_display=True, backend="cua"),
                    )

                self.assertEqual(out_escape["outcome"], "dispatched", out_escape)
                self.assertEqual(dispatched_wids, [303])
                self.assertTrue(draft_state["cmd_n_spawned"])
                # Primary window 101 was NEVER clicked or typed into!
                self.assertNotIn("click", draft_state["tools_on_101"])
                self.assertNotIn("set_value", draft_state["tools_on_101"])

            # 4b-2) When secondary window is explicitly forbidden (GEMINI_QUEUE_TRY_NEW_WINDOW=0), primary draft safely defers
            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                    "GEMINI_QUEUE_TRY_NEW_WINDOW": "0",
                },
                clear=False,
            ):
                os.environ.pop("GEMINI_QUEUE_SPAWN_NEW_WINDOW", None)
                self.assertFalse(q._allow_new_window_on_user_draft())
                rc_add2, added2 = q.cmd_add(
                    add_args(title="[进行中][Demo]禁副窗保留草稿退避", dir=str(repo), prompt="defer when disabled", no_home=True, force=True)
                )
                self.assertEqual(rc_add2, 0, added2)
                job_obj2 = q.read_json(q.job_file(q.queue_root(), "pending", added2["id"]))
                assert job_obj2 is not None
                draft_state["cmd_n_spawned"] = False

                with mock.patch.object(q, "resolve_cua_bin", return_value="/fake/cua"), \
                     mock.patch.object(q, "probe_gemini_pids", return_value={777}), \
                     mock.patch.object(q, "cua_call", side_effect=fake_cua_draft_escape), \
                     mock.patch.object(q.time, "sleep"):
                    out_defer = q.run_job(
                        q.queue_root(),
                        job_obj2,
                        q.Options(use_guard=False, use_agent_display=True, backend="cua"),
                    )
                self.assertEqual(out_defer["outcome"], "deferred_user_draft")



class IgnoreQuotaAndHydrogenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "GEMINI_DISPATCH_STATE_DIR": str(self.state_dir),
                "GEMINI_DISPATCH_QUEUE_QUIET": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        os.environ.pop("GEMINI_IGNORE_QUOTA", None)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_config_ignore_quota_toggle_and_quota_gate_bypass(self) -> None:
        # Mark quota exhausted first
        q.tracker.mark_quota_exhausted(reason="over quota / modes disabled")
        self.assertFalse(q.probe_quota_available()["available"])

        # Enable ignore_quota via cmd_config
        rc, res = q.cmd_config(
            argparse.Namespace(
                max_open=None,
                clear_max_open=False,
                ignore_quota="on",
                clear_ignore_quota=False,
                show=False,
            )
        )
        self.assertEqual(rc, 0)
        self.assertTrue(res["effective_ignore_quota"])
        self.assertEqual(res["ignore_quota_source"], "queue_config")
        q_avail = q.probe_quota_available()
        self.assertTrue(q_avail["available"])
        self.assertTrue(q_avail.get("ignored"))

        # Toggle off -> enforces quota again when re-marked
        rc2, res2 = q.cmd_config(
            argparse.Namespace(
                max_open=None,
                clear_max_open=False,
                ignore_quota="toggle",
                clear_ignore_quota=False,
                show=False,
            )
        )
        self.assertEqual(rc2, 0)
        self.assertFalse(res2["effective_ignore_quota"])
        q.tracker.mark_quota_exhausted(reason="over quota / modes disabled")
        self.assertFalse(q.probe_quota_available()["available"])

    def test_ensure_hydrogen_model_cua_switches_from_carbon_via_layer101_popup(self) -> None:
        clicks: list[tuple[int, str]] = []
        state = {"model": "Carbon, Choose model", "popup_open": False}

        def fake_cua(tool, payload, timeout_s=10.0):
            if tool == "click":
                wid = int((payload.get("target") or {}).get("window_id") or 0)
                tok = str(payload.get("element_token") or "")
                clicks.append((wid, tok))
                if tok == "tok_model_picker":
                    state["popup_open"] = True
                elif tok == "tok_hyd_item":
                    state["popup_open"] = False
                    state["model"] = "Hydrogen, Choose model"
                return True, {"effect": "applied"}, ""
            if tool == "list_windows":
                wins = [{"window_id": 100, "pid": 55, "layer": 0, "is_on_screen": True}]
                if state["popup_open"]:
                    wins.append({"window_id": 901, "pid": 55, "layer": 101, "is_on_screen": True, "title": ""})
                return True, {"windows": wins}, ""
            return True, {}, ""

        def fake_read(pid, wid, session, query="", max_elements=800, timeout_ms=1000, since="", max_depth=None):
            if wid == 901:
                return True, [
                    {"role": "AXMenuItem", "label": "Carbon", "element_token": "tok_carbon_item"},
                    {"role": "AXMenuItem", "label": "Hydrogen", "element_token": "tok_hyd_item"},
                ], "Carbon\nHydrogen"
            return True, [
                {"role": "AXButton", "label": state["model"], "element_token": "tok_model_picker"},
            ], state["model"]

        init_els = [{"role": "AXButton", "label": "Carbon, Choose model", "element_token": "tok_model_picker"}]
        with mock.patch.object(q, "cua_call", side_effect=fake_cua),              mock.patch.object(q, "_read_elements", side_effect=fake_read),              mock.patch.object(q.time, "sleep"):
            ok, new_els, note = q._ensure_hydrogen_model_cua(55, 100, "s-hyd", init_els)

        self.assertTrue(ok, note)
        self.assertEqual(clicks, [(100, "tok_model_picker"), (901, "tok_hyd_item")])
        self.assertIn("Hydrogen", new_els[0]["label"])

    def test_failed_rename_dependency_does_not_deadlock_downstream_dispatch(self) -> None:
        root = q.queue_root()
        q.ensure_dirs(root)
        failed_rn = {"version": 1, "kind": "rename", "id": "q_rn_failed", "title": "[已完成][Relay][X]W1"}
        q.write_json_atomic(q.job_file(root, "failed", "q_rn_failed"), failed_rn)
        work_dir = Path(self.tmp.name) / "wt"
        work_dir.mkdir(parents=True, exist_ok=True)
        disp = {
            "version": 1,
            "kind": "dispatch",
            "id": "q_disp_next",
            "created_at": 1.0,
            "priority": 20,
            "title": "[进行中][Relay][X]W2",
            "dir": str(work_dir),
            "depends_on": ["q_rn_failed"],
            "not_before": 0,
        }
        q.write_json_atomic(q.job_file(root, "pending", "q_disp_next"), disp)
        ready, skipped = q.eligible_jobs(root, q.Options(min_idle=0), set(), allow_dispatch=True)
        self.assertEqual([j["id"] for j in ready], ["q_disp_next"])
        self.assertEqual(skipped, {})

    def test_poll_spawned_window_skips_offscreen_or_empty_phantom_windows(self) -> None:
        def fake_cua(tool, payload, timeout_s=10.0):
            if tool == "invoke_menu":
                return True, {}, ""
            if tool == "list_windows":
                return True, {
                    "windows": [
                        {"window_id": 100, "pid": 77, "title": "Gemini", "is_on_screen": True},
                        {"window_id": 45246, "pid": 77, "title": "Gemini", "is_on_screen": False},
                        {"window_id": 45248, "pid": 77, "title": "Gemini", "is_on_screen": True},
                        {"window_id": 45249, "pid": 77, "title": "Gemini", "is_on_screen": True},
                    ]
                }, ""
            return True, {}, ""

        def fake_pick(pid, wins, session, *, require_gemini_ui=True):
            w = wins[0]
            return w if int(w["window_id"]) == 45249 else None

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_pick_verified_gemini_window", side_effect=fake_pick), \
             mock.patch.object(q.time, "sleep"):
            wid = q._try_open_secondary_gemini_window(77, 100, {100}, "s-spawn", force=True)
        self.assertEqual(wid, 45249)

    def test_drain_holds_umbrella_guard_lease_across_batch(self) -> None:
        root = q.queue_root()
        q.ensure_dirs(root)
        work_dir = Path(self.tmp.name) / "wt_umbrella"
        work_dir.mkdir(parents=True, exist_ok=True)
        for idx in (1, 2):
            job = {
                "version": 1,
                "kind": "dispatch",
                "id": f"q_umb_{idx}",
                "created_at": float(idx),
                "priority": 20,
                "title": f"[进行中][Relay][U{idx}]任务{idx}",
                "dir": str(work_dir),
                "not_before": 0,
                "prompt": "test prompt",
            }
            q.write_json_atomic(q.job_file(root, "pending", job["id"]), job)
            q.prompt_file(root, job["id"]).write_text("test prompt", encoding="utf-8")

        events: list[tuple[str, str, bool]] = []
        orig_begin = q.guard.cmd_begin
        orig_hb = q.guard.cmd_heartbeat
        orig_end = q.guard.cmd_end
        stop_file = Path(self.tmp.name) / "gemini-allow.STOP"

        def wrapped_begin(args):
            res = orig_begin(args)
            events.append(("begin", args.id, stop_file.exists()))
            return res

        def wrapped_hb(args):
            res = orig_hb(args)
            events.append(("heartbeat", args.id, stop_file.exists()))
            return res

        def wrapped_end(args):
            res = orig_end(args)
            events.append(("end", args.id, stop_file.exists()))
            return res

        def fake_exec(job, prompt_path, opts):
            self.assertTrue(stop_file.exists(), "STOP must stay held during job execution")
            return 0, json.dumps({"status": "dispatched", "conversation_id": f"c_{job['id']}"})

        with mock.patch.dict(os.environ, {"GEMINI_ALLOW_STOP_FILE": str(stop_file)}), \
             mock.patch.object(q.guard, "cmd_begin", side_effect=wrapped_begin), \
             mock.patch.object(q.guard, "cmd_heartbeat", side_effect=wrapped_hb), \
             mock.patch.object(q.guard, "cmd_end", side_effect=wrapped_end), \
             mock.patch.object(q, "evaluate_global_gates", return_value={"hard_blocked_by": [], "dispatch_blocked_by": [], "blocked_by": [], "open_dirs": set(), "details": {"max_open": 4, "max_open_source": "test"}}):
            summary = q.drain(q.Options(min_idle=0, max_jobs=4, use_guard=True, executor=fake_exec))

        self.assertEqual(len(summary["processed"]), 2)
        umbrella_begins = [e for e in events if e[0] == "begin" and e[1].startswith("drain-")]
        self.assertEqual(len(umbrella_begins), 1)
        umbrella_id = umbrella_begins[0][1]
        # Child end events must keep STOP file alive (True), only umbrella end removes it (False)
        child_ends = [e for e in events if e[0] == "end" and e[1] != umbrella_id]
        self.assertTrue(all(held for _, _, held in child_ends), f"STOP dropped early: {events}")
        umbrella_ends = [e for e in events if e[0] == "end" and e[1] == umbrella_id]
        self.assertEqual(len(umbrella_ends), 1)
        self.assertFalse(umbrella_ends[0][2])

    def test_collapsed_sidebar_auto_expands_for_direct_and_delete(self) -> None:
        state = {"expanded": False}

        def fake_cua(tool, payload, timeout_s=10.0):
            if tool == "click" and payload.get("element_token") == "tok_toggle_sb":
                state["expanded"] = True
                return True, {}, ""
            return True, {}, ""

        def fake_read(pid, win_id, session, query="", max_elements=500, timeout_ms=3500, max_depth=12):
            if "Toggle Sidebar" in query:
                return True, [{"role": "AXButton", "label": "Toggle Sidebar", "element_token": "tok_toggle_sb"}], ""
            if not state["expanded"]:
                return True, [{"role": "AXButton", "label": "Settings", "element_token": "tok_set"}], ""
            return True, [
                {"role": "AXButton", "label": "New chat", "element_token": "tok_new_chat"},
                {"role": "AXGroup", "identifier": "sidebar.conversation.c_1", "label": "[已完成]旧对话", "selected": False, "element_token": "tok_conv_1"},
            ], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            self.assertTrue(q._ensure_sidebar_expanded(55, 100, "s-exp"))
            self.assertTrue(state["expanded"])
            ok_after, els_after, _ = fake_read(55, 100, "s-exp", query="sidebar.conversation.")
            self.assertTrue(ok_after)
            self.assertTrue(any(e.get("identifier") == "sidebar.conversation.c_1" for e in els_after))


class RelayAndPerfFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gemini-relay-perf-test-")
        self.state_dir = Path(self.tmp.name) / "state"
        self.fake_home = Path(self.tmp.name) / "home"
        self.state_dir.mkdir(parents=True)
        self.fake_home.mkdir(parents=True)
        self._env_patch = mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(self.state_dir)})
        self._env_patch.start()
        self._home_patch = mock.patch.object(q.Path, "home", return_value=self.fake_home)
        self._home_patch.start()
        self.root = q.queue_root()
        q.ensure_dirs(self.root)

    def tearDown(self) -> None:
        self._home_patch.stop()
        self._env_patch.stop()
        self.tmp.cleanup()

    def test_relay_prune_propagates_conv_id_and_delete_idempotent_absent_db(self) -> None:
        import sqlite3

        work_dir = Path(self.tmp.name) / "relay_repo"
        work_dir.mkdir()
        base_contract = Path(self.tmp.name) / "base_contract.md"
        base_contract.write_text("base contract", encoding="utf-8")
        next_spec = Path(self.tmp.name) / "next_spec.md"
        next_spec.write_text("## Wave Next Spec\n" + ("Complete all unit tests and verify relay state safely. " * 3), encoding="utf-8")
        state_file = Path(self.tmp.name) / "relay_state.json"

        state_file.write_text(
            json.dumps(
                {
                    "track": "t-p01",
                    "wave": 1,
                    "completed_history": [
                        {
                            "wave": 1,
                            "title": "[已完成][Relay][t-p01]W1 任务",
                            "conv_id": "c_w1_conv_999",
                            "rename_job_id": "q_old_ren",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        parser = q.build_parser()
        ns = parser.parse_args(
            [
                "relay",
                "--track", "t-p01",
                "--wave", "2",
                "--keep-history", "1",
                "--dir", str(work_dir),
                "--branch", "main",
                "--owner", "tester",
                "--priority", "50",
                "--delay-sec", "0",
                "--current-conv-id", "c_w2_conv_888",
                "--completed-title", "[已完成][Relay][t-p01]W2 任务",
                "--next-title", "[进行中][Relay][t-p01]W3 任务",
                "--base-contract", str(base_contract),
                "--next-spec", str(next_spec),
                "--state-file", str(state_file),
                "--allow-dirty",
            ]
        )
        rc, res = q.cmd_relay(ns)
        self.assertEqual(rc, 0, res)
        self.assertEqual(len(res["delete_job_ids"]), 1)
        del_job = q.read_json(q.job_file(self.root, "pending", res["delete_job_ids"][0]))
        self.assertEqual(del_job["conversation_id"], "c_w1_conv_999")

        cache_base = Path(self.tmp.name) / "GeminiCacheDel"
        user0 = cache_base / "user0"
        user0.mkdir(parents=True)
        conn = sqlite3.connect(str(user0 / "ChatInfo2.store"))
        conn.execute("CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT)")
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-other', 'c_other_conv')")
        conn.commit()
        conn.close()

        scroll_calls = []

        def fake_cua(tool, payload, timeout_s=10.0):
            if tool == "start_session":
                return True, {"session": "s-del"}, ""
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 100, "pid": 42, "is_on_screen": True}]}, ""
            return True, {}, ""

        def fake_read(pid, win_id, session, **kwargs):
            return True, [{"role": "AXRow", "identifier": "sidebar.conversation.c_other_conv", "label": "Other", "element_token": "s1:1"}], ""

        with mock.patch.dict(os.environ, {"GEMINI_CACHE_BASE": str(cache_base)}), \
             mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_resolve_gemini_windows", return_value=(42, [{"window_id": 100, "pid": 42, "is_on_screen": True}], "")), \
             mock.patch.object(q, "_pick_verified_gemini_window", return_value={"window_id": 100, "pid": 42, "is_on_screen": True}), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q, "_scroll_sidebar_cua", side_effect=lambda *a, **kw: scroll_calls.append(1) or True):
            rc_del, out_del = q.cua_delete_executor(del_job, q.Options(use_guard=False))

        self.assertEqual(rc_del, 0, out_del)
        parsed = json.loads(out_del)
        self.assertEqual(parsed["status"], "deleted")
        self.assertEqual(parsed["deleted_count"], 0)
        self.assertTrue(parsed.get("idempotent"))
        self.assertEqual(len(scroll_calls), 0)

    def test_relay_state_file_read_and_write_inside_queue_lock(self) -> None:
        import contextlib

        work_dir = Path(self.tmp.name) / "relay_lock_repo"
        work_dir.mkdir()
        base_contract = Path(self.tmp.name) / "base_contract_lock.md"
        base_contract.write_text("base contract lock", encoding="utf-8")
        next_spec = Path(self.tmp.name) / "next_spec_lock.md"
        next_spec.write_text("## Wave Next Spec Lock\n" + ("Verify relay_state.json read and write occur inside queue_lock. " * 3), encoding="utf-8")
        state_file = Path(self.tmp.name) / "relay_lock_state.json"

        lock_events: list[tuple[str, bool]] = []
        in_lock = {"active": False}
        orig_queue_lock = q.queue_lock
        orig_read_json = q.read_json
        orig_write_atomic = q.write_json_atomic

        @contextlib.contextmanager
        def tracked_lock(root_p):
            with orig_queue_lock(root_p):
                in_lock["active"] = True
                try:
                    yield
                finally:
                    in_lock["active"] = False

        def tracked_read(path):
            if Path(path).name == state_file.name:
                lock_events.append(("read", in_lock["active"]))
            return orig_read_json(path)

        def tracked_write(path, data):
            if Path(path).name == state_file.name:
                lock_events.append(("write", in_lock["active"]))
            return orig_write_atomic(path, data)

        parser = q.build_parser()
        ns = parser.parse_args(
            [
                "relay",
                "--track", "t-p02",
                "--wave", "1",
                "--keep-history", "2",
                "--dir", str(work_dir),
                "--branch", "main",
                "--owner", "tester",
                "--priority", "50",
                "--delay-sec", "0",
                "--current-conv-id", "c_lock_1",
                "--completed-title", "[已完成][Relay][t-p02]W1",
                "--next-title", "[进行中][Relay][t-p02]W2",
                "--base-contract", str(base_contract),
                "--next-spec", str(next_spec),
                "--state-file", str(state_file),
                "--allow-dirty",
            ]
        )
        with mock.patch.object(q, "queue_lock", side_effect=tracked_lock), \
             mock.patch.object(q, "read_json", side_effect=tracked_read), \
             mock.patch.object(q, "write_json_atomic", side_effect=tracked_write):
            rc, res = q.cmd_relay(ns)

        self.assertEqual(rc, 0, res)
        self.assertEqual(lock_events, [("read", True), ("write", True)])

    def test_perform_sidebar_row_rename_cua_25204_verifies_axmenu(self) -> None:
        target_row = {
            "role": "AXRow",
            "identifier": "sidebar.conversation.c_25204",
            "label": "旧标题",
            "element_token": "s1:10",
        }
        target_title = "[进行中][Demo]25204校验"

        cua_tools_a: list[str] = []

        def fake_cua_a(tool, payload, timeout_s=10.0):
            cua_tools_a.append(tool)
            if tool in ("click", "right_click", "perform_action"):
                return False, {}, "error -25204 kAXErrorCannotComplete"
            return True, {}, ""

        def fake_read_a(pid, win_id, session, **kwargs):
            return True, [], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_a), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_a), \
             mock.patch.object(q.time, "sleep", return_value=None):
            ok_a, detail_a, _ = q._perform_sidebar_row_rename_cua(42, 100, target_row, target_title, "s-a")

        self.assertFalse(ok_a)
        self.assertIn("right_click failed", detail_a)
        self.assertNotIn("list_windows", cua_tools_a)

        def fake_cua_b(tool, payload, timeout_s=10.0):
            if tool == "click" and payload.get("button") == "right":
                return False, {}, "error -25204"
            return True, {}, ""

        read_queries_b: list[str] = []

        def fake_read_b(pid, win_id, session, **kwargs):
            qstr = kwargs.get("query") or ""
            read_queries_b.append(qstr)
            if "AXMenu" in qstr:
                return True, [{"role": "AXMenuItem", "label": "Rename", "element_token": "s2:7"}], ""
            if kwargs.get("max_depth") == 6:
                return True, [
                    {"role": "AXTextField", "identifier": "rename_field", "label": "", "element_token": "s3:8"},
                    {"role": "AXButton", "identifier": "action-button-1", "label": "Rename", "enabled": True, "element_token": "s3:9"},
                ], ""
            if "sidebar.conversation.c_25204" in qstr:
                return True, [{"role": "AXRow", "identifier": "sidebar.conversation.c_25204", "label": target_title, "selected": True, "element_token": "s4:10"}], ""
            return True, [], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_b), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_b), \
             mock.patch.object(q.time, "sleep", return_value=None):
            ok_b, detail_b, _ = q._perform_sidebar_row_rename_cua(42, 100, target_row, target_title, "s-b")

        self.assertTrue(ok_b, detail_b)
        self.assertEqual(sum(1 for rq in read_queries_b if "AXMenu" in rq), 1)

    def test_drain_triggers_auto_reconcile_before_max_open_blocks(self) -> None:
        import sqlite3

        cache_base = Path(self.tmp.name) / "GeminiCacheDrain"
        user0 = cache_base / "user0"
        logs_dir = Path(self.tmp.name) / "GeminiLogsDrain"
        user0.mkdir(parents=True)
        logs_dir.mkdir(parents=True)
        conn = sqlite3.connect(str(user0 / "ChatInfo2.store"))
        conn.execute("CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL)")
        conn.execute("CREATE TABLE ZCHATMESSAGESTOREDMODEL (ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER, ZHASTASKARTIFACTS INTEGER)")
        now_ts = time.time()
        conn.execute("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('u-live', 'c_slot_live', ?)", (now_ts - 2.0,))
        conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('u-live', 1, 1, ?, 80, 0)", (now_ts - 2.0,))
        conn.commit()
        conn.close()

        q.tracker.register_task_entry(conversation_id="c_slot_live", title="[进行中][Demo]活跃槽位")
        q.tracker.register_task_entry(conversation_id="c_slot_zombie", title="[进行中][Demo]僵尸槽位")

        repo = Path(self.tmp.name) / "drain_repo"
        repo.mkdir()
        rc_add, _ = q.cmd_add(add_args(dir=str(repo), title="[进行中][Demo]等待槽位"))
        self.assertEqual(rc_add, 0)

        def ok_exec(job, prompt_path, opts):
            return 0, json.dumps({"status": "dispatched", "conversation_id": "c_new_slot", "title": job["title"]})

        with mock.patch.dict(os.environ, {"GEMINI_CACHE_BASE": str(cache_base), "GEMINI_DIAG_LOGS_DIR": str(logs_dir)}), \
             mock.patch.object(q, "probe_gemini_running", return_value=True), \
             mock.patch.object(q, "probe_screen_locked", return_value=False), \
             mock.patch.object(q, "probe_quota_available", return_value={"available": True, "source": "test"}), \
             mock.patch.object(q, "probe_idle_seconds", return_value=999.0):
            summary = q.drain(q.Options(max_open=2, min_idle=0.0, use_guard=False, executor=ok_exec, ignore_runtime_config=True))

        self.assertEqual(len(summary["reconciled"]), 1)
        self.assertEqual(summary["reconciled"][0]["conversation_id"], "c_slot_zombie")
        self.assertEqual(len(summary["processed"]), 1)
        self.assertEqual(summary["processed"][0]["outcome"], "dispatched")

    def test_rename_scroll_loop_early_stops_on_unchanged_boundary(self) -> None:
        rc_ren, ren = q.cmd_rename(rename_args(conversation_id="c_missing_target", title="[已完成][Demo]不存在"))
        self.assertEqual(rc_ren, 0, ren)
        job = q.read_json(q.job_file(self.root, "pending", ren["id"]))
        scroll_dirs: list[str] = []
        static_rows = [
            {"role": "AXRow", "identifier": "sidebar.conversation.c_top", "label": "Top", "element_token": "s1:1"},
            {"role": "AXRow", "identifier": "sidebar.conversation.c_bot", "label": "Bot", "element_token": "s1:2"},
        ]

        def fake_cua(tool, payload, timeout_s=10.0):
            if tool == "start_session":
                return True, {"session": "s-ren"}, ""
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 100, "pid": 42, "is_on_screen": True}]}, ""
            return True, {}, ""

        def fake_read(pid, win_id, session, **kwargs):
            qstr = kwargs.get("query") or ""
            if qstr == "sidebar.conversation.":
                return True, static_rows, ""
            return True, [], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_resolve_gemini_windows", return_value=(42, [{"window_id": 100, "pid": 42, "is_on_screen": True}], "")), \
             mock.patch.object(q, "_pick_verified_gemini_window", return_value={"window_id": 100, "pid": 42, "is_on_screen": True}), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q, "_scroll_sidebar_cua", side_effect=lambda *a, **kw: scroll_dirs.append(kw["direction"]) or True), \
             mock.patch.object(q.time, "sleep", return_value=None):
            rc, out = q.cua_rename_executor(job, q.Options(use_guard=False))

        self.assertEqual(rc, 1, out)
        self.assertEqual(scroll_dirs, ["down", "down", "up", "up"])


    def test_add_allow_mgmt_title_skips_tracker_and_propagates_verify_rename(self) -> None:
        repo = Path(self.tmp.name) / "mgmt_repo"
        repo.mkdir(parents=True, exist_ok=True)
        # Without --allow-mgmt-title, [管理] title is rejected
        rc_bad, bad = q.cmd_add(add_args(title="[管理] Gemini Allow", dir=str(repo), prompt="init mgmt"))
        self.assertEqual(rc_bad, 2, bad)

        # With --allow-mgmt-title via CLI parser, accepted and stored
        ns = q.build_parser().parse_args([
            "add", "--allow-mgmt-title", "--title", "[管理] Gemini Allow",
            "--dir", str(repo), "--prompt", "init mgmt",
        ])
        rc_ok, ok = q.cmd_add(ns)
        self.assertEqual(rc_ok, 0, ok)
        job = q.read_json(q.job_file(self.root, "pending", ok["id"]))
        self.assertTrue(job["allow_mgmt_title"])

        def ok_exec(j, prompt_path, opts):
            return 0, json.dumps({"status": "dispatched", "conversation_id": "c_new_mgmt_1", "title": j["title"]})

        with mock.patch.object(q, "register_in_tracker") as m_reg, \
             mock.patch.object(q, "probe_gemini_running", return_value=True), \
             mock.patch.object(q, "probe_screen_locked", return_value=False), \
             mock.patch.object(q, "probe_quota_available", return_value={"available": True, "source": "test"}), \
             mock.patch.object(q, "probe_idle_seconds", return_value=999.0):
            summary = q.drain(q.Options(max_open=5, min_idle=0.0, use_guard=False, executor=ok_exec, ignore_runtime_config=True))

        self.assertEqual(summary["processed"][0]["outcome"], "dispatched")
        m_reg.assert_not_called()
        pending_after = q.list_jobs(self.root, "pending")
        verify_jobs = [j for j in pending_after if j.get("owner") == "post-dispatch-verify"]
        self.assertEqual(len(verify_jobs), 1)
        self.assertTrue(verify_jobs[0]["allow_mgmt_rename"])

    def test_delete_allow_retire_mgmt_and_delay_sec(self) -> None:
        parser = q.build_parser()
        # Missing conversation-id -> exit 2
        ns_no_id = parser.parse_args(["delete", "--match-title", "[管理] Gemini Allow", "--allow-retire-mgmt"])
        rc1, r1 = q.cmd_delete(ns_no_id)
        self.assertEqual(rc1, 2, r1)

        # Combined with --prefix -> exit 2
        ns_pf = parser.parse_args(["delete", "--prefix", "[已完成]", "--allow-global-prefix", "--allow-retire-mgmt"])
        rc2, r2 = q.cmd_delete(ns_pf)
        self.assertEqual(rc2, 2, r2)

        # Explicit conversation-id + --delay-sec -> accepted
        ns_ok = parser.parse_args(["delete", "--conversation-id", "c_92a8e42da3e30d4c", "--allow-retire-mgmt", "--delay-sec", "30"])
        rc3, r3 = q.cmd_delete(ns_ok)
        self.assertEqual(rc3, 0, r3)
        del_job = q.read_json(q.job_file(self.root, "pending", r3["id"]))
        self.assertTrue(del_job["allow_retire_mgmt"])
        self.assertGreater(del_job["not_before"], time.time() + 10.0)

        # Safety firewall: [管理] row immune by default, allowed only with allow_retire_mgmt_single=True
        mgmt_row = {"identifier": "sidebar.conversation.c_92a8e42da3e30d4c", "label": "[管理] Gemini Allow", "element_token": "tok1"}
        safe_default, _ = q._check_row_delete_safety(mgmt_row)
        self.assertFalse(safe_default)
        safe_retire, _ = q._check_row_delete_safety(mgmt_row, allow_retire_mgmt_single=True)
        self.assertTrue(safe_retire)


    def test_global_relay_switch_norelay_and_pause_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            endless_pause = fake_home / "tasks" / "endless_relay" / "PAUSE"
            norelay = fake_home / ".gemini-allow.NORELAY"
            relay_dir = fake_home / "tasks" / "endless_relay" / "track-a"
            relay_dir.mkdir(parents=True)
            state_file = relay_dir / "relay_state.json"

            with mock.patch.object(q, "_real_user_home", return_value=fake_home):
                parser = q.build_parser()
                # Initial status: enabled
                rc, st0 = q.cmd_relay_switch(parser.parse_args(["relay-switch", "status"]))
                self.assertEqual(rc, 0)
                self.assertTrue(st0["relay_enabled"])
                self.assertEqual(q._detect_relay_pause_reason(state_file, str(relay_dir), 1, 0), "")

                # Pause via config --relay off -> creates NORELAY and triggers _detect_relay_pause_reason
                rc, cfg_off = q.cmd_config(parser.parse_args(["config", "--relay", "off"]))
                self.assertEqual(rc, 0)
                self.assertTrue(norelay.exists())
                self.assertFalse(cfg_off["relay"]["relay_enabled"])
                reason = q._detect_relay_pause_reason(state_file, str(relay_dir), 1, 0)
                self.assertIn(".gemini-allow.NORELAY", reason)

                # Touch PAUSE as well, then resume via relay-switch on -> cleans both NORELAY and PAUSE
                endless_pause.write_text("1\n", encoding="utf-8")
                rc, st_on = q.cmd_relay_switch(parser.parse_args(["relay-switch", "on"]))
                self.assertEqual(rc, 0)
                self.assertTrue(st_on["relay_enabled"])
                self.assertFalse(norelay.exists())
                self.assertFalse(endless_pause.exists())
                self.assertEqual(q._detect_relay_pause_reason(state_file, str(relay_dir), 1, 0), "")

                # Toggle off and back on
                rc, st_tog1 = q.cmd_relay_switch(parser.parse_args(["relay-switch", "toggle"]))
                self.assertEqual(rc, 0)
                self.assertFalse(st_tog1["relay_enabled"])
                self.assertTrue(norelay.exists())
                rc, st_tog2 = q.cmd_relay_switch(parser.parse_args(["relay-switch", "toggle"]))
                self.assertEqual(rc, 0)
                self.assertTrue(st_tog2["relay_enabled"])
                self.assertFalse(norelay.exists())


class NativeAXBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        p = mock.patch.object(q, "probe_screen_locked", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_auto_prefers_native_ax_without_cua_and_falls_back_when_absent(self) -> None:
        with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
             mock.patch.object(q, "resolve_cua_bin", return_value=None):
            self.assertEqual(q.resolve_executor_backend("auto"), "native-ax")
            self.assertEqual(q.resolve_executor_backend("native-ax"), "native-ax")
        with mock.patch.object(q, "resolve_gemini_allow_bin", return_value=None), \
             mock.patch.object(q, "resolve_cua_bin", return_value="/usr/local/bin/cua-driver"):
            self.assertEqual(q.resolve_executor_backend("auto"), "cua")
        with mock.patch.object(q, "resolve_gemini_allow_bin", return_value=None), \
             mock.patch.object(q, "resolve_cua_bin", return_value=None):
            self.assertEqual(q.resolve_executor_backend("auto"), "agy")

    def test_native_ax_dispatch_rename_delete_without_cua(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": td}):
            root = q.queue_root()
            q.ensure_dirs(root)
            repo = Path(td) / "repo"
            repo.mkdir()
            rc_add, res_add = q.cmd_add(add_args(dir=str(repo), title="[进行中][Demo]原生派发", prompt="run tests"))
            self.assertEqual(rc_add, 0)
            job = q.read_json(q.job_file(root, "pending", res_add["id"]))
            assert job is not None

            def fake_allow_json(args, timeout_s=25.0):
                if "--ax-dispatch" in args:
                    return 0, {"ok": True, "status": "dispatched", "conversation_id": "c_nat_disp1", "title": job["title"]}, ""
                if "--ax-rename" in args:
                    return 0, {"ok": True, "status": "renamed", "conversation_id": "c_nat_disp1", "title": "[已完成][Demo]原生派发"}, ""
                if "--list-sidebar" in args:
                    return 0, {
                        "ok": True,
                        "rows": [
                            {"conversation_id": "c_mgmt", "raw_label": "[管理] 总控"},
                            {"conversation_id": "c_nat_disp1", "raw_label": "[已完成][Demo]原生派发"},
                        ],
                    }, ""
                if "--ax-delete" in args:
                    return 0, {"ok": True, "status": "deleted", "conversation_id": "c_nat_disp1", "deleted_count": 1, "deleted": [{"conversation_id": "c_nat_disp1", "title": "[已完成][Demo]原生派发"}]}, ""
                return 1, {}, "unexpected"

            with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                 mock.patch.object(q, "resolve_cua_bin", return_value=None), \
                 mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_json), \
                 mock.patch.object(q, "cua_call", side_effect=AssertionError("cua_call must not run on native-ax")), \
                 mock.patch.object(q, "register_in_tracker", return_value=None):
                out_d = q.run_job(root, job, q.Options(use_guard=False, backend="auto"))
                self.assertEqual(out_d["outcome"], "dispatched")
                self.assertEqual(out_d["conversation_id"], "c_nat_disp1")

                rc_rn, res_rn = q.cmd_rename(rename_args(conversation_id="c_nat_disp1", title="[已完成][Demo]原生派发"))
                self.assertEqual(rc_rn, 0)
                rn_job = q.read_json(q.job_file(root, "pending", res_rn["id"]))
                assert rn_job is not None
                out_r = q.run_rename_job(root, rn_job, q.Options(use_guard=False, backend="auto"))
                self.assertEqual(out_r["outcome"], "renamed")

                rc_dl, res_dl = q.cmd_delete(q.build_parser().parse_args(["delete", "--prefix", "[已完成][Demo]"]))
                self.assertEqual(rc_dl, 0)
                dl_job = q.read_json(q.job_file(root, "pending", res_dl["id"]))
                assert dl_job is not None
                out_dl = q.run_delete_job(root, dl_job, q.Options(use_guard=False, backend="auto"))
                self.assertEqual(out_dl["outcome"], "deleted")
                self.assertEqual(out_dl["deleted_count"], 1)

    def test_native_ax_batch_delete_yields_after_failed_row_and_passes_epoch_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": td}):
            root = q.queue_root()
            q.ensure_dirs(root)
            seen_started_at: list[float] = []
            delete_calls: list[list[str]] = []

            def fake_allow_json(args, timeout_s=25.0):
                if "--list-sidebar" in args:
                    return 0, {
                        "ok": True,
                        "rows": [
                            {"conversation_id": "c_done_1", "raw_label": "[已完成][Demo]第一条"},
                            {"conversation_id": "c_done_2", "raw_label": "[已完成][Demo]第二条"},
                        ],
                    }, ""
                if "--ax-delete" in args:
                    delete_calls.append(list(args))
                    return 1, {"ok": False, "code": "ax_failed", "error": "timed out"}, ""
                return 1, {}, "unexpected"

            def fake_should_yield(r, opts, started_at):
                seen_started_at.append(started_at)
                return "higher_priority_dispatch_ready:q_disp_1"

            dl_job = {
                "id": "q_del_yield",
                "kind": "delete",
                "prefixes": ["[已完成][Demo]"],
                "max_delete": 50,
            }
            with mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_json), \
                 mock.patch.object(q, "_should_yield_delete_batch", side_effect=fake_should_yield):
                rc, payload = q.native_ax_delete_executor(dl_job, q.Options(use_guard=False, backend="auto"))
            self.assertEqual(rc, 0)
            res = json.loads(payload)
            self.assertEqual(res["status"], "yielded")
            self.assertEqual(res["deleted_count"], 0)
            self.assertEqual(res["detail"], "higher_priority_dispatch_ready:q_disp_1")
            self.assertEqual(len(delete_calls), 1)
            self.assertTrue(seen_started_at and seen_started_at[0] > 1_700_000_000)

    def test_auto_does_not_fallback_to_cua_on_menu_window_or_openpanel_errors(self) -> None:
        for code in ("menu_not_found", "no_chat_window", "need_open_panel", "ax_failed", "sidebar_row_not_found"):
            with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ,
                {"GEMINI_DISPATCH_STATE_DIR": td, "GEMINI_QUEUE_ALLOW_CUA_FALLBACK": ""},
                clear=False,
            ):
                root = q.queue_root()
                q.ensure_dirs(root)
                repo = Path(td) / "repo"
                repo.mkdir()
                rc_add, res_add = q.cmd_add(add_args(dir=str(repo), title=f"[进行中][Demo]零回退-{code}", prompt="run native"))
                self.assertEqual(rc_add, 0)
                job = q.read_json(q.job_file(root, "pending", res_add["id"]))
                assert job is not None

                with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                     mock.patch.object(q, "resolve_cua_bin", return_value="/usr/local/bin/cua-driver"), \
                     mock.patch.object(q, "resolve_screencapture_bin", return_value=None), \
                     mock.patch.object(q, "_run_gemini_allow_json", return_value=(1, {"ok": False, "code": code, "error": f"sim-{code}"}, f"sim-{code}")), \
                     mock.patch.object(q, "cua_direct_executor", side_effect=AssertionError("cua_direct_executor must not run on auto")), \
                     mock.patch.object(q, "cua_call", side_effect=AssertionError("cua_call must not run on auto")):
                    out = q.run_job(root, job, q.Options(use_guard=False, use_agent_display=False, backend="auto"))
                self.assertEqual(out["outcome"], "retry")
                rc_f, flist = q.cmd_failures(q.build_parser().parse_args(["failures", "--id", res_add["id"], "--full"]))
                self.assertEqual(rc_f, 0)
                self.assertEqual(flist["count"], 1)
                self.assertEqual(flist["failures"][0]["workspace_ctx"]["backend"], "native-ax")
                self.assertEqual(flist["failures"][0]["workspace_ctx"]["code"], code)

    def test_explicit_cua_backend_and_opt_in_fallback_remain_supported(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ,
            {"GEMINI_DISPATCH_STATE_DIR": td, "GEMINI_QUEUE_ALLOW_CUA_FALLBACK": "1"},
            clear=False,
        ):
            root = q.queue_root()
            q.ensure_dirs(root)
            repo = Path(td) / "repo"
            repo.mkdir()
            rc_add, res_add = q.cmd_add(add_args(dir=str(repo), title="[进行中][Demo]显式降级", prompt="run opt-in fallback"))
            self.assertEqual(rc_add, 0)
            job = q.read_json(q.job_file(root, "pending", res_add["id"]))
            assert job is not None

            with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                 mock.patch.object(q, "resolve_cua_bin", return_value="/usr/local/bin/cua-driver"), \
                 mock.patch.object(q, "_run_gemini_allow_json", return_value=(1, {"ok": False, "code": "need_open_panel", "error": "missing"}, "missing")), \
                 mock.patch.object(q, "cua_direct_executor", return_value=(0, json.dumps({"status": "dispatched", "conversation_id": "c_fb_optin", "title": job["title"]}))) as m_cua, \
                 mock.patch.object(q, "register_in_tracker", return_value=None):
                out = q.run_job(root, job, q.Options(use_guard=False, use_agent_display=False, backend="auto"))
            self.assertEqual(out["outcome"], "dispatched")
            self.assertEqual(out["conversation_id"], "c_fb_optin")
            m_cua.assert_called_once()

    def test_native_ax_prunes_redundant_child_extra_dirs_but_keeps_required_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            repo = base / "repo"
            ext = base / "ext"
            ext_sub = ext / "bin"
            for d in (repo, ext, ext_sub):
                d.mkdir(parents=True, exist_ok=True)
            prompt_file = base / "p.txt"
            prompt_file.write_text("do work", encoding="utf-8")
            job = {
                "id": "q_cov_1",
                "title": "[进行中][Demo]保留会话级挂载并裁剪冗余子目录",
                "dir": str(repo),
                "needs_home": True,
                "extra_dirs": [str(ext), str(ext_sub)],
            }
            captured_args: list[str] = []

            def fake_run(args, timeout_s=25.0):
                captured_args.extend(args)
                return 0, {"ok": True, "status": "dispatched", "conversation_id": "c_cov1", "title": job["title"]}, ""

            with mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_run):
                rc, raw = q.native_ax_dispatch_executor(job, prompt_file, q.Options(use_guard=False))
            self.assertEqual(rc, 0)
            self.assertNotIn("--no-home", captured_args)
            self.assertEqual(
                [captured_args[i + 1] for i, a in enumerate(captured_args) if a == "--extra-dir"],
                [q.norm_dir(str(ext))],
            )
            self.assertEqual(json.loads(raw)["conversation_id"], "c_cov1")

    def test_hydrogen_badge_not_mistaken_for_attached_folder_chip(self) -> None:
        els = [
            {"role": "AXButton", "label": "Attach", "element_token": "e1"},
            {"role": "AXButton", "label": "Hydrogen", "element_token": "e2"},
            {"role": "AXButton", "label": "Choose model", "element_token": "e3"},
        ]
        btn, is_exact = q._find_folder_menu_button(els)
        self.assertIsNone(btn)
        self.assertFalse(is_exact)
        self.assertEqual(q._attached_folder_chip_count(els), 0)

    def test_eligible_jobs_skips_missing_target_dir_until_created(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": td}):
            root = q.queue_root()
            q.ensure_dirs(root)
            future_wt = Path(td) / "worktrees" / "mobile-responsive"
            job = {
                "version": 1,
                "kind": "dispatch",
                "id": "q_future_wt",
                "created_at": time.time(),
                "priority": 14,
                "urgent": True,
                "title": "[进行中][Demo]等待工作树创建",
                "dir": str(future_wt),
                "depends_on": [],
                "not_before": 0,
            }
            q.write_json_atomic(q.job_file(root, "pending", job["id"]), job)
            ready0, skipped0 = q.eligible_jobs(root, q.Options(use_guard=False), set())
            self.assertEqual(ready0, [])
            self.assertEqual(skipped0.get("q_future_wt"), "dir_not_ready")
            future_wt.mkdir(parents=True)
            ready1, skipped1 = q.eligible_jobs(root, q.Options(use_guard=False), set())
            self.assertEqual([j["id"] for j in ready1], ["q_future_wt"])
            self.assertNotIn("q_future_wt", skipped1)

    def test_attach_one_folder_clicks_popover_row_in_main_window_without_openpanel(self) -> None:
        state = {"attached": False}
        clicked_tokens: list[tuple[int, str]] = []

        def fake_cua(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                return True, {
                    "windows": [
                        {"window_id": 100, "pid": 42, "layer": 0, "is_on_screen": True},
                        {
                            "window_id": 104432,
                            "pid": 42,
                            "layer": 101,
                            "is_on_screen": True,
                            "bounds": {"x": 200, "y": 400, "width": 320, "height": 260},
                        },
                    ]
                }, ""
            if tool == "get_window_state":
                wid = payload.get("window_id")
                if wid == 104432:
                    return True, {"elements": []}, ""
                q_str = str(payload.get("query") or "")
                if "Add new folder" in q_str:
                    self.assertEqual(payload.get("max_depth"), 15)
                    return True, {
                        "elements": [
                            {"role": "AXRow", "label": "pocket-platform — /Volumes/ORICO/Development/Github/pocket-platform", "element_token": "e_row_pp"},
                            {"role": "AXButton", "label": "Add new folder…", "identifier": "performAction", "element_token": "e_add"},
                        ]
                    }, ""
                chip_lbl = "pocket-platform" if state["attached"] else "Folders"
                return True, {
                    "elements": [
                        {"role": "AXButton", "label": "Attach", "element_token": "e1"},
                        {"role": "AXButton", "label": chip_lbl, "element_token": "e2"},
                        {"role": "AXButton", "label": "Hydrogen", "element_token": "e3"},
                        {"role": "AXButton", "label": "Choose model", "element_token": "e4"},
                    ]
                }, ""
            if tool == "click":
                tgt_wid = int((payload.get("target") or {}).get("window_id") or 0)
                tok = str(payload.get("element_token") or "")
                clicked_tokens.append((tgt_wid, tok))
                if tok == "e_row_pp":
                    state["attached"] = True
                return True, {}, ""
            return True, {}, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), mock.patch.object(q.time, "sleep"):
            ok, reason = q._attach_one_folder_cua(
                42,
                100,
                "/Volumes/ORICO/Development/Github/pocket-platform",
                "sess1",
            )
        self.assertTrue(ok, reason)
        self.assertEqual(reason, "")
        self.assertIn((100, "e_row_pp"), clicked_tokens)
        self.assertNotIn((100, "e_add"), clicked_tokens)

    def test_off_space_click_falls_back_to_perform_action_axpress(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_cua(tool, payload, timeout_s=10.0):
            calls.append((tool, payload))
            if tool == "click":
                return False, {}, "off_space_or_ax_unresolved: window is on another Space"
            if tool == "perform_action":
                return True, {"effect": "applied"}, ""
            return True, {}, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua):
            ok, _, err = q._click_or_press_cua(42, 100, "e_new_chat", "s1")
        self.assertTrue(ok, err)
        self.assertEqual([c[0] for c in calls], ["click", "perform_action"])
        self.assertEqual(calls[1][1]["action"], "AXPress")

    def test_record_failure_bundle_captures_native_screencapture_without_cua(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": td}):
            q._reset_active_trace()
            fdir = q.failures_dir_path()
            fdir.mkdir(parents=True, exist_ok=True)

            def fake_allow_json(args, timeout_s=25.0):
                if args == ["--window-ids"]:
                    return 0, {
                        "ok": True,
                        "count": 2,
                        "windows": [
                            {"window_id": 4101, "pid": 888, "owner": "Gemini", "kind": "win"},
                            {"window_id": 4102, "pid": 889, "owner": "Open and Save Panel Service", "kind": "openpanel"},
                        ],
                    }, ""
                return 1, {}, "unexpected"

            captured_cmds: list[list[str]] = []

            def fake_subproc_run(cmd, *a, **kw):
                captured_cmds.append(list(cmd))
                dst = Path(cmd[-1])
                dst.write_bytes(b"\x89PNG\r\n\x1a\nfake")
                return mock.Mock(returncode=0, stdout="", stderr="")

            job = {"id": "j_shot1", "kind": "dispatch", "title": "[进行中][Demo]原生截图", "dir": td, "attempts": 0}
            with mock.patch.object(q, "resolve_screencapture_bin", return_value="/usr/sbin/screencapture"), \
                 mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                 mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_json), \
                 mock.patch.object(q.subprocess, "run", side_effect=fake_subproc_run), \
                 mock.patch.object(q, "cua_call", side_effect=AssertionError("cua_call must never be used for screenshots")):
                diag_file = q.record_failure_bundle(job, event="attempt_failed", reason="sim failure", capture_screenshots=True)

            self.assertTrue(os.path.isfile(diag_file))
            payload = q.read_json(Path(diag_file))
            assert payload is not None
            self.assertEqual(len(payload["screenshots"]), 2)
            self.assertTrue(any(p.endswith("_win.png") for p in payload["screenshots"]))
            self.assertTrue(any(p.endswith("_openpanel.png") for p in payload["screenshots"]))
            self.assertEqual(len(captured_cmds), 2)
            self.assertEqual(captured_cmds[0][:5], ["/usr/sbin/screencapture", "-x", "-o", "-l", "4101"])
            self.assertEqual(captured_cmds[1][:5], ["/usr/sbin/screencapture", "-x", "-o", "-l", "4102"])

    def test_config_allow_cua_fallback_and_legacy_binary_auto_transition(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ,
            {"GEMINI_DISPATCH_STATE_DIR": td, "GEMINI_QUEUE_ALLOW_CUA_FALLBACK": ""},
            clear=False,
        ):
            q._GEMINI_ALLOW_CAP_CACHE.clear()
            root = q.queue_root()
            q.ensure_dirs(root)
            repo = Path(td) / "repo"
            repo.mkdir()
            fake_bin = Path(td) / "gemini-allow"
            # 1) Legacy binary without --window-ids in --help -> auto transitional fallback to cua
            fake_bin.write_text("#!/bin/sh\necho 'Options: --list-sidebar --ax-dispatch'\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            with mock.patch.object(q, "resolve_gemini_allow_bin", return_value=str(fake_bin)), \
                 mock.patch.object(q, "resolve_cua_bin", return_value="/usr/local/bin/cua-driver"):
                self.assertFalse(q.gemini_allow_supports_window_ids())
                eff_fb, src_fb = q.resolve_effective_allow_cua_fallback()
                self.assertTrue(eff_fb)
                self.assertEqual(src_fb, "legacy_gemini_allow_binary")
                self.assertTrue(q.should_fallback_native_ax_to_cua("auto", "menu_not_found"))

                rc_add, res_add = q.cmd_add(add_args(dir=str(repo), title="[进行中][Demo]旧二进制自动过渡", prompt="run transitional"))
                self.assertEqual(rc_add, 0)
                job = q.read_json(q.job_file(root, "pending", res_add["id"]))
                assert job is not None
                with mock.patch.object(q, "_run_gemini_allow_json", return_value=(1, {"ok": False, "code": "menu_not_found", "error": "not in recent Folders"}, "not in recent Folders")), \
                     mock.patch.object(q, "cua_direct_executor", return_value=(0, json.dumps({"status": "dispatched", "conversation_id": "c_legacy_fb", "title": job["title"]}))) as m_cua, \
                     mock.patch.object(q, "register_in_tracker", return_value=None):
                    out = q.run_job(root, job, q.Options(use_guard=False, use_agent_display=False, backend="auto"))
                self.assertEqual(out["outcome"], "dispatched")
                self.assertEqual(out["conversation_id"], "c_legacy_fb")
                m_cua.assert_called_once()

                # 2) Host rebuilds gemini-allow with --window-ids -> automatically restores 100% pure native-ax closed-loop!
                q._GEMINI_ALLOW_CAP_CACHE.clear()
                fake_bin.write_text("#!/bin/sh\necho 'Options: --window-ids --list-sidebar --ax-dispatch'\n", encoding="utf-8")
                fake_bin.chmod(0o755)
                os.utime(fake_bin, (time.time() + 5, time.time() + 5))
                self.assertTrue(q.gemini_allow_supports_window_ids())
                eff_fb2, src_fb2 = q.resolve_effective_allow_cua_fallback()
                self.assertFalse(eff_fb2)
                self.assertEqual(src_fb2, "default_pure_native_ax")
                self.assertFalse(q.should_fallback_native_ax_to_cua("auto", "menu_not_found"))

                # 3) Explicit queue-config.json allow_cua_fallback via cmd_config overrides & clears cleanly
                parser = q.build_parser()
                rc_c1, st_c1 = q.cmd_config(parser.parse_args(["config", "--allow-cua-fallback", "on"]))
                self.assertEqual(rc_c1, 0)
                self.assertIs(q.load_runtime_config().get("allow_cua_fallback"), True)
                self.assertTrue(st_c1["effective_allow_cua_fallback"])
                self.assertEqual(st_c1["allow_cua_fallback_source"], "queue_config")
                self.assertTrue(q.should_fallback_native_ax_to_cua("auto", "menu_not_found"))

                # Sanitization ignores non-bool allow_cua_fallback values
                q.write_json_atomic(q.queue_config_path(), {"allow_cua_fallback": "invalid"})
                self.assertNotIn("allow_cua_fallback", q.load_runtime_config())

                rc_c2, st_c2 = q.cmd_config(parser.parse_args(["config", "--clear-allow-cua-fallback"]))
                self.assertEqual(rc_c2, 0)
                self.assertIsNone(st_c2["allow_cua_fallback"])
                self.assertFalse(st_c2["effective_allow_cua_fallback"])

    def test_cua_query_term_no_regex_backslash_and_win_rect_flat_geometry(self) -> None:
        self.assertEqual(q._cua_query_term("lincoln.law"), "lincoln.law")
        self.assertEqual(q._cua_query_term("pocket-platform|worktrees"), "pocket-platform worktrees")
        cq = q._composer_query("lincoln.law", "threert-package")
        self.assertIn("lincoln.law", cq)
        self.assertNotIn(r"lincoln\.law", cq)
        self.assertIn("threert-package", cq)

        flat_rect = q._win_rect_dict({"window_id": 107949, "x": 220, "y": 140, "width": 760, "height": 520})
        self.assertEqual(flat_rect, {"x": 220.0, "y": 140.0, "width": 760.0, "height": 520.0})
        nested_rect = q._win_rect_dict({"window_id": 107950, "bounds": {"x": 10, "y": 20, "width": 500, "height": 680}})
        self.assertEqual(nested_rect, {"x": 10.0, "y": 20.0, "width": 500.0, "height": 680.0})
        self.assertEqual(q._win_rect_dict({"window_id": 9}), {})

    def test_attach_folder_matches_axvalue_and_defers_focus_restore_with_focus_state(self) -> None:
        calls: list[tuple[str, dict]] = []
        target_dir = "/Volumes/ORICO/Development/Github/pocket/worktrees/threert-package"
        attached = {"done": False}

        def fake_cua(tool: str, payload: dict, timeout_s: float = 20.0):
            calls.append((tool, dict(payload)))
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 100, "pid": 42, "layer": 0, "x": 0, "y": 0, "width": 1200, "height": 900}]}, ""
            if tool == "get_window_state":
                q_str = str(payload.get("query") or "")
                if "AXMenu|AXMenuItem" in q_str:
                    # Ensure dotted/hyphenated basename was NOT regex-escaped with backslashes
                    self.assertNotIn("\\", q_str)
                    return True, {
                        "snapshot_id": "s_menu",
                        "elements": [
                            {"role": "AXMenuItem", "label": "Recent worktree", "value": target_dir, "element_token": "s_menu:1"},
                            {"role": "AXMenuItem", "label": "Add new folder…", "identifier": "performAction", "element_token": "s_menu:2"},
                        ],
                    }, ""
                if attached["done"]:
                    return True, {
                        "snapshot_id": "s_after",
                        "elements": [
                            {"role": "AXButton", "label": "threert-package", "element_token": "s_after:1", "enabled": True},
                        ],
                    }, ""
                return True, {
                    "snapshot_id": "s_comp",
                    "elements": [
                        {"role": "AXButton", "label": "Folders", "element_token": "s_comp:1", "enabled": True},
                    ],
                }, ""
            if tool == "click":
                if payload.get("element_token") == "s_menu:1":
                    attached["done"] = True
                return True, {"ok": True}, ""
            return True, {"ok": True}, ""

        focus_state = {"prev_front_pid": 999, "brought_front": True}
        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q.time, "sleep", return_value=None):
            ok, reason = q._attach_one_folder_cua(42, 100, target_dir, "sess-1", focus_state=focus_state)
        self.assertTrue(ok, reason)
        # Should have clicked recent AXMenuItem via AXValue match without opening NSOpenPanel or restoring prev_front_pid mid-loop
        self.assertTrue(any(t == "click" and p.get("element_token") == "s_menu:1" for t, p in calls))
        self.assertFalse(any(t == "bring_to_front" and p.get("pid") == 999 for t, p in calls))


class PermissionButtonDualCompatTests(unittest.TestCase):
    """Tests for Gemini 1.156.8.1774+ and legacy permission/folder allow & deny button recognition."""

    def test_new_1_156_8_allow_variants_and_shortcut_badges(self) -> None:
        allow_labels = [
            "允许",
            "允許",
            "Allow",
            "允许 ⌘↩",
            "允许 ⌘↵",
            "允许 ⌘⏎",
            "允许 ⌘Return",
            "允许 ⏎",
            "允许\n⌘↩",
            "Allow ⌘↩",
            "Allow ⌘↵",
            "Allow ⏎",
            "允许一次",
            "允許一次",
            "Allow once",
            "允许一次 ⌘↩",
            "Allow once ⌘↵",
            "始终允许",
            "一律允許",
            "Always allow",
            "在此对话中允许",
            "在這個對話中允許",
            "允許此對話使用",
            "Allow for this chat",
            "Connect",
            "连接",
            "Trust",
            "信任",
        ]
        for lbl in allow_labels:
            el = {"role": "AXButton", "label": lbl, "element_token": "tok_a"}
            self.assertTrue(q._is_allow_permission_button_el(el), f"should match allow label: {lbl!r}")
            self.assertFalse(q._is_deny_permission_button_el(el), f"should not be deny: {lbl!r}")

    def test_legacy_command_return_allow_variants(self) -> None:
        legacy_labels = [
            "允许，键盘快捷键为 Command Return",
            "允许, keyboard shortcut Command Return",
            "允许一次，键盘快捷键为 Command Return",
            "继续，键盘快捷键为 Command Return",
            "Allow, keyboard shortcut Command Return",
            "Allow，键盘快捷键为 Command Return",
            "Allow once, keyboard shortcut Command Return",
            "Continue, keyboard shortcut Command Return",
        ]
        for lbl in legacy_labels:
            el = {"role": "AXButton", "label": lbl, "element_token": "tok_leg"}
            self.assertTrue(q._is_allow_permission_button_el(el), f"should match legacy label: {lbl!r}")

    def test_continue_requires_badge_or_paired_deny(self) -> None:
        cont_plain = {"role": "AXButton", "label": "继续", "element_token": "tok_cont"}
        cont_en = {"role": "AXButton", "label": "Continue", "element_token": "tok_cont_en"}
        deny_sib = {"role": "AXButton", "label": "取消 Esc", "element_token": "tok_cancel"}

        self.assertFalse(q._is_allow_permission_button_el(cont_plain, has_paired_deny=False))
        self.assertFalse(q._is_allow_permission_button_el(cont_en, has_paired_deny=False))
        self.assertIsNone(q._pick_allow_permission_button([cont_plain]))

        self.assertTrue(q._is_allow_permission_button_el(cont_plain, has_paired_deny=True))
        picked = q._pick_allow_permission_button([deny_sib, cont_plain])
        self.assertIsNotNone(picked)
        assert picked is not None
        self.assertEqual(picked["element_token"], "tok_cont")

        cont_badged = {"role": "AXButton", "label": "Continue ⌘↩", "element_token": "tok_cb"}
        self.assertTrue(q._is_allow_permission_button_el(cont_badged, has_paired_deny=False))

    def test_child_static_text_assembly_and_direct_identifiers(self) -> None:
        child_allow = {
            "role": "AXButton",
            "label": "",
            "children": [{"role": "AXStaticText", "label": "允许"}, {"role": "AXStaticText", "label": "⌘↩"}],
            "element_token": "tok_child_ok",
        }
        self.assertTrue(q._is_allow_permission_button_el(child_allow))

        child_deny = {
            "role": "AXButton",
            "label": "",
            "children": [{"role": "AXStaticText", "label": "不允许"}, {"role": "AXStaticText", "label": "Esc"}],
            "element_token": "tok_child_no",
        }
        self.assertTrue(q._is_deny_permission_button_el(child_deny))
        self.assertFalse(q._is_allow_permission_button_el(child_deny))

        for aid in ("agentBrowser.allow", "SensitiveSiteConfirmationCardAllowButton", "drive.approvals.approve"):
            el = {"role": "AXButton", "identifier": aid, "label": "", "element_token": f"tok_{aid}"}
            self.assertTrue(q._is_allow_permission_button_el(el), aid)

    def test_deny_tombstone_and_zero_misclick_exclusions(self) -> None:
        deny_cases = [
            {"role": "AXButton", "label": "不允许", "element_token": "t1"},
            {"role": "AXButton", "label": "不允许 Esc", "element_token": "t2"},
            {"role": "AXButton", "label": "拒绝", "element_token": "t3"},
            {"role": "AXButton", "label": "拒绝 Esc", "element_token": "t4"},
            {"role": "AXButton", "label": "Don’t allow", "element_token": "t5"},
            {"role": "AXButton", "label": "Don't allow Esc", "element_token": "t6"},
            {"role": "AXButton", "label": "Deny Esc", "element_token": "t7"},
            {"role": "AXButton", "label": "取消 Esc", "element_token": "t8"},
            {"role": "AXButton", "label": "Not now", "element_token": "t9"},
            {"role": "AXButton", "label": "以后再说", "element_token": "t10"},
            {"role": "AXButton", "identifier": "agentBrowser.deny", "label": "Allow", "element_token": "t11"},
            {"role": "AXButton", "identifier": "action-button-2", "label": "Allow", "element_token": "t12"},
            {"role": "AXButton", "identifier": "SensitiveSiteConfirmationCardDenyButton", "label": "Allow", "element_token": "t13"},
        ]
        for dc in deny_cases:
            self.assertTrue(q._is_deny_permission_button_el(dc), f"should be deny: {dc!r}")
            self.assertFalse(q._is_allow_permission_button_el(dc), f"must never allow: {dc!r}")

        for tomb in ("Declined", "已拒绝", "已拒絕"):
            te = {"role": "AXButton", "label": tomb, "element_token": "tok_tomb"}
            self.assertFalse(q._is_allow_permission_button_el(te))
            self.assertFalse(q._is_deny_permission_button_el(te))

        non_targets = [
            {"role": "AXButton", "identifier": "sidebar.conversation.c_1", "label": "允许", "element_token": "n1"},
            {"role": "AXButton", "identifier": "userMessage.bubble.1", "label": "允许", "element_token": "n2"},
            {"role": "AXButton", "label": "Allow all apps", "element_token": "n3"},
            {"role": "AXButton", "identifier": "send_button", "label": "Send (Return)", "element_token": "n4"},
            {"role": "AXButton", "identifier": "copy-button-code-widget-0", "label": "允许", "element_token": "n5"},
            {"role": "AXButton", "label": "允许 ⌘↩", "enabled": False, "element_token": "n6"},
        ]
        for nt in non_targets:
            self.assertFalse(q._is_allow_permission_button_el(nt), f"must not misclick: {nt!r}")


class ConnectedFolderMenu1156Tests(unittest.TestCase):
    """Regression coverage for Gemini.app 1.156.8.1774 ConnectedFolderNSMenu, 'Remove %@', 'All files & folders', NSOpenPanel 'AGENTS.md' guard, and fallback diagnostics."""

    def test_remove_connected_folder_chip_variants_and_exclusions(self) -> None:
        home_dir = str(Path.home())
        home_name = Path(home_dir).name
        sub_dir = str(Path(home_dir) / "gemini-allow")

        valid_removes = [
            ({"role": "AXButton", "label": f"Remove {home_name}", "element_token": "r1"}, home_name),
            ({"role": "AXButton", "label": f"移除 {home_name}", "element_token": "r2"}, home_name),
            ({"role": "AXButton", "label": f"移除“{home_name}”", "element_token": "r3"}, home_name),
            ({"role": "AXButton", "label": f"移除「{home_name}」", "element_token": "r4"}, home_name),
            ({"role": "AXButton", "label": "Remove this selection", "element_token": "r5"}, "*"),
            ({"role": "AXButton", "label": "移除此选择", "element_token": "r6"}, "*"),
            ({"role": "AXButton", "label": "移除", "help": "移除此选择", "element_token": "r7"}, "*"),
        ]
        for el, expected_tgt in valid_removes:
            self.assertTrue(q._is_remove_connected_folder_button(el), f"should detect remove button: {el!r}")
            self.assertEqual(q._extract_removed_connected_folder_target(el), expected_tgt)

        excluded_removes = [
            {"role": "AXButton", "label": "Remove attachment", "element_token": "x1"},
            {"role": "AXButton", "label": "移除附件", "element_token": "x2"},
            {"role": "AXButton", "label": "Remove All", "element_token": "x3"},
            {"role": "AXButton", "label": "Remove all folders", "element_token": "x4"},
            {"role": "AXButton", "label": "Remove connected folder?", "element_token": "x5"},
            {"role": "AXButton", "label": "移除关联的文件夹？", "element_token": "x6"},
            {"role": "AXButton", "label": "Remove skill", "element_token": "x7"},
            {"role": "AXButton", "identifier": "sidebar.conversation.c_1", "label": f"Remove {home_name}", "element_token": "x8"},
            {"role": "AXButton", "identifier": "userMessage.1", "label": f"Remove {home_name}", "element_token": "x9"},
        ]
        for ex in excluded_removes:
            self.assertFalse(q._is_remove_connected_folder_button(ex), f"must exclude non-folder remove button: {ex!r}")

        # Composer with only 1.156.8 'Remove <home_name>' + chip trigger button:
        els_1156 = [
            {"role": "AXButton", "label": "Attach", "element_token": "t_att"},
            {"role": "AXButton", "label": f"Remove {home_name}", "element_token": "t_rm"},
            {"role": "AXButton", "label": "", "children": [{"role": "AXStaticText", "label": home_name}], "element_token": "t_chip"},
            {"role": "AXButton", "label": "Choose model", "element_token": "t_mod"},
        ]
        self.assertTrue(q._folder_chip_attached(els_1156, home_dir))
        self.assertTrue(q._folder_chip_attached(els_1156, sub_dir))
        self.assertEqual(q._attached_folder_chip_count(els_1156), 1)
        btn, is_exact = q._find_folder_menu_button(els_1156)
        self.assertIsNotNone(btn)
        assert btn is not None
        self.assertEqual(btn["element_token"], "t_chip")
        self.assertFalse(is_exact)

    def test_all_files_and_folders_chip_short_circuit_and_stale_chip_cleanup(self) -> None:
        for all_lbl in ("All files & folders", "All files and folders", "所有文件和文件夹", "所有檔案和資料夾"):
            chip_el = {"role": "AXButton", "label": all_lbl, "element_token": "tok_all"}
            self.assertTrue(q._is_all_files_and_folders_chip_el(chip_el), all_lbl)
            self.assertTrue(q._folder_chip_attached([chip_el], "/Volumes/ExternalSSD/AnyRepo"))
            self.assertEqual(q._attached_folder_chip_count([chip_el]), 1)

            with mock.patch.object(q, "_read_elements", return_value=(True, [chip_el], "")), \
                 mock.patch.object(q, "cua_call", side_effect=AssertionError("cua_call must not open Folders menu when All files & folders is attached")):
                ok, reason = q._attach_one_folder_cua(123, 1, "/Volumes/ExternalSSD/AnyRepo", "s-all")
            self.assertTrue(ok, reason)

        # Verify cua_direct_executor removes stale 'Remove old-repo' single chip, but NEVER removes 'All files & folders'
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            prompt_path = base / "p.txt"
            prompt_path.write_text("do work", encoding="utf-8")
            job = {
                "id": "q_stale_1156",
                "title": "[进行中][Demo]清理旧1156芯片",
                "dir": str(base),
                "needs_home": False,
                "extra_dirs": [],
                "prompt": "do work",
            }
            clicked: list[str] = []
            state = {"removed_stale": False, "sent": False}

            def fake_cua(tool: str, payload: dict, timeout_s: float = 10.0):
                if tool == "click":
                    tok = str(payload.get("element_token") or "")
                    clicked.append(tok)
                    if tok == "tok_rm_stale":
                        state["removed_stale"] = True
                    elif tok == "tok_send":
                        state["sent"] = True
                return True, {}, ""

            def fake_read(pid, wid, session, **kwargs):
                qry = str(kwargs.get("query") or "")
                if qry == "sidebar.conversation.":
                    rows = [{"role": "AXButton", "identifier": "sidebar.conversation.c_mgmt", "label": "[管理] 总控"}]
                    if state["sent"]:
                        rows.append({"role": "AXButton", "identifier": "sidebar.conversation.c_new1156", "label": "do work", "selected": True, "element_token": "tok_new"})
                    return True, rows, ""
                comp_els = [
                    {"role": "AXButton", "label": "New chat", "element_token": "tok_new_chat"},
                    {"role": "AXButton", "identifier": "chat-input-mode-assign", "label": "Task", "value": "Switch to chat (⌘.)", "element_token": "tok_task"},
                    {"role": "AXTextArea", "identifier": "chat_input_text_field", "element_token": "tok_ta"},
                    {"role": "AXButton", "identifier": "send_button", "label": "Submit", "enabled": True, "element_token": "tok_send"},
                ]
                if not state["removed_stale"]:
                    comp_els.extend([
                        {"role": "AXButton", "label": "Attach", "element_token": "tok_att"},
                        {"role": "AXButton", "label": "old-unrelated-repo", "element_token": "tok_old_chip"},
                        {"role": "AXButton", "label": "Remove old-unrelated-repo", "element_token": "tok_rm_stale"},
                    ])
                else:
                    comp_els.append({"role": "AXButton", "label": "Folders", "enabled": True, "element_token": "tok_folders"})
                return True, comp_els, ""

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(base / "state")}), \
                 mock.patch.object(q, "cua_call", side_effect=fake_cua), \
                 mock.patch.object(q, "_read_elements", side_effect=fake_read), \
                 mock.patch.object(q, "_attach_one_folder_cua", return_value=(True, "")), \
                 mock.patch.object(q, "cmd_inject_prompt", return_value=(0, {"ok": True, "send_element_token": "tok_send"})), \
                 mock.patch.object(q, "_perform_sidebar_row_rename_cua", return_value=(True, "", {})), \
                 mock.patch.object(q.time, "sleep"):
                q.ensure_dirs(q.queue_root())
                rc, out = q.cua_direct_executor(job, prompt_path, q.Options(), {"pid": 123, "window_id": 1, "cua_session": "s-stale"})

            self.assertEqual(rc, 0, out)
            self.assertIn("tok_rm_stale", clicked)

    def test_connected_folder_nsmenu_closure_row_child_text_aggregation_and_menubar_exclusion(self) -> None:
        home_dir = str(Path.home())
        home_name = Path(home_dir).name
        state = {"attached": False, "clicks": [], "escapes": 0}

        def fake_cua(tool: str, payload: dict, timeout_s: float = 10.0):
            if tool == "click":
                tok = str(payload.get("element_token") or "")
                state["clicks"].append(tok)
                if tok == "tok_closure_home":
                    state["attached"] = True
            elif tool == "press_key" and payload.get("key") == "escape":
                state["escapes"] += 1
            elif tool == "list_windows":
                return True, {"windows": [{"window_id": 210, "pid": 123, "layer": 101, "is_on_screen": True, "bounds": {"width": 340, "height": 420}}]}, ""
            return True, {}, ""

        def fake_read(pid, wid, session, **kwargs):
            if wid == 210:
                return True, [
                    # Poison AXMenuBarItem carrying home_name -> MUST be ignored!
                    {"role": "AXMenuBarItem", "label": home_name, "element_token": "tok_poison_menubar"},
                    # '关联所有文件夹' -> MUST NOT be mistaken for Add new folder!
                    {"role": "AXGroup", "label": "", "children": [{"role": "AXStaticText", "label": "关联所有文件夹"}], "element_token": "tok_connect_all"},
                    # Real ClosureMenuItemView with empty label and child AXStaticTexts
                    {
                        "role": "AXGroup",
                        "label": "",
                        "children": [{"role": "AXStaticText", "label": home_name}],
                        "element_token": "tok_closure_home",
                    },
                    {
                        "role": "AXGroup",
                        "label": "",
                        "children": [{"role": "AXStaticText", "label": "添加新文件夹…"}],
                        "element_token": "tok_closure_add",
                    },
                ], ""
            if kwargs.get("query") == q.ALLOW_SHEET_QUERY:
                return True, [], ""
            comp = [{"role": "AXButton", "label": "Folders", "enabled": True, "element_token": "tok_folders"}]
            if state["attached"]:
                comp = [
                    {"role": "AXButton", "label": f"Remove {home_name}", "element_token": "tok_rm_home"},
                    {"role": "AXButton", "label": home_name, "enabled": True, "element_token": "tok_chip_home"},
                ]
            return True, comp, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q.time, "sleep"):
            ok, reason = q._attach_one_folder_cua(123, 1, home_dir, "s-closure-1156")

        self.assertTrue(ok, reason)
        self.assertNotIn("tok_poison_menubar", state["clicks"])
        self.assertNotIn("tok_connect_all", state["clicks"])
        self.assertNotIn("tok_closure_add", state["clicks"])
        self.assertIn("tok_closure_home", state["clicks"])

        # Pre-checked ClosureMenuItemView (child '✓' + home_name) closes menu immediately without clicking row
        checked_clicks: list[str] = []

        def fake_cua_checked(tool: str, payload: dict, timeout_s: float = 10.0):
            if tool == "click":
                checked_clicks.append(str(payload.get("element_token") or ""))
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 211, "pid": 123, "layer": 101, "is_on_screen": True, "bounds": {"width": 340, "height": 420}}]}, ""
            return True, {}, ""

        def fake_read_checked(pid, wid, session, **kwargs):
            if wid == 211:
                return True, [
                    {
                        "role": "AXGroup",
                        "label": "",
                        "value": "1",
                        "children": [{"role": "AXStaticText", "label": "✓"}, {"role": "AXStaticText", "label": home_name}],
                        "element_token": "tok_closure_checked",
                    }
                ], ""
            return True, [{"role": "AXButton", "label": "2 folders", "enabled": True, "element_token": "tok_folders_2"}], ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_checked), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_checked), \
             mock.patch.object(q.time, "sleep"):
            ok_chk, reason_chk = q._attach_one_folder_cua(123, 1, home_dir, "s-closure-checked")
        self.assertTrue(ok_chk, reason_chk)
        self.assertEqual(checked_clicks, ["tok_folders_2"])

    def test_connected_folder_nsmenu_search_filter_and_nsopenpanel_agents_md_guard(self) -> None:
        # Subcase A: Long folder menu -> TransparentSearchTextField ('Search folders') filters off-screen target row
        deep_dir = "/Volumes/WorkSSD/my-deep-repo"
        st_a = {"filter_query": "", "attached": False, "clicks": []}

        def fake_cua_a(tool: str, payload: dict, timeout_s: float = 10.0):
            if tool == "set_value" and payload.get("element_token") == "tok_menu_search":
                st_a["filter_query"] = str(payload.get("value") or "")
            elif tool == "click":
                tok = str(payload.get("element_token") or "")
                st_a["clicks"].append(tok)
                if tok == "tok_filtered_deep":
                    st_a["attached"] = True
            elif tool == "list_windows":
                return True, {"windows": [{"window_id": 220, "pid": 123, "layer": 101, "is_on_screen": True, "bounds": {"width": 340, "height": 460}}]}, ""
            return True, {}, ""

        def fake_read_a(pid, wid, session, **kwargs):
            if wid == 220:
                els = [
                    {"role": "AXTextField", "placeholder": "Search folders", "value": st_a["filter_query"], "element_token": "tok_menu_search"},
                ]
                if st_a["filter_query"] == "my-deep-repo":
                    els.append({
                        "role": "AXButton",
                        "label": "",
                        "children": [{"role": "AXStaticText", "label": "my-deep-repo"}],
                        "element_token": "tok_filtered_deep",
                    })
                else:
                    els.extend([
                        {"role": "AXButton", "label": "other-repo-1", "element_token": "tok_other_1"},
                        {"role": "AXButton", "label": "Add new folder…", "element_token": "tok_add"},
                    ])
                return True, els, ""
            if kwargs.get("query") == q.ALLOW_SHEET_QUERY:
                return True, [], ""
            comp = [{"role": "AXButton", "label": "Folders", "enabled": True, "element_token": "tok_folders"}]
            if st_a["attached"]:
                comp = [{"role": "AXButton", "label": "Remove my-deep-repo", "element_token": "tok_rm_deep"}]
            return True, comp, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_a), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_a), \
             mock.patch.object(q.time, "sleep"):
            ok_a, reason_a = q._attach_one_folder_cua(123, 1, deep_dir, "s-search-hit")

        self.assertTrue(ok_a, reason_a)
        self.assertEqual(st_a["filter_query"], "my-deep-repo")
        self.assertIn("tok_filtered_deep", st_a["clicks"])
        self.assertNotIn("tok_add", st_a["clicks"])

        # Subcase B: Brand-new folder absent after search -> clears search -> Add new folder… -> NSOpenPanel
        # rejects 'AGENTS.md' file-list cell, writes PathTextField, and clicks 1.156.8 'Select Folder' button!
        new_dir = "/Volumes/WorkSSD/brand-new-dir"
        st_b = {
            "search_writes": [],
            "open_panel": False,
            "goto_open": False,
            "typed_path": "",
            "attached": False,
        }

        def fake_cua_b(tool: str, payload: dict, timeout_s: float = 10.0):
            if tool == "set_value":
                tok = str(payload.get("element_token") or "")
                val = str(payload.get("value") or "")
                if tok == "tok_menu_search_zh":
                    st_b["search_writes"].append(val)
                elif tok == "tok_real_path_tf":
                    st_b["typed_path"] = val
            elif tool == "click":
                tok = str(payload.get("element_token") or "")
                if tok == "tok_add_zh":
                    st_b["open_panel"] = True
                elif tok == "tok_select_folder_btn" and st_b["typed_path"] == new_dir:
                    st_b["open_panel"] = False
                    st_b["attached"] = True
            elif tool == "hotkey" and payload.get("keys") == ["cmd", "shift", "g"]:
                st_b["goto_open"] = True
            elif tool == "press_key" and payload.get("key") == "return" and st_b["goto_open"]:
                st_b["goto_open"] = False
            elif tool == "list_windows":
                wins = [{"window_id": 1, "pid": 123, "layer": 0, "title": "Gemini", "is_on_screen": True}]
                if st_b["open_panel"]:
                    wins.append({"window_id": 901, "pid": 123, "layer": 0, "title": "Open", "identifier": "open-panel", "is_on_screen": True})
                else:
                    wins.append({"window_id": 221, "pid": 123, "layer": 101, "is_on_screen": True, "bounds": {"width": 340, "height": 460}})
                return True, {"windows": wins}, ""
            return True, {}, ""

        def fake_read_b(pid, wid, session, **kwargs):
            if wid == 221:
                cur_q = st_b["search_writes"][-1] if st_b["search_writes"] else ""
                els = [{"role": "AXTextField", "placeholder": "搜索文件夹", "value": cur_q, "element_token": "tok_menu_search_zh"}]
                if not cur_q:
                    els.append({
                        "role": "AXGroup",
                        "label": "",
                        "children": [{"role": "AXStaticText", "label": "添加新文件夹…"}],
                        "element_token": "tok_add_zh",
                    })
                return True, els, ""
            if wid == 901:
                # Finder file list has focused 'AGENTS.md' AXTextField + initially disabled 'Select Folder' button
                els = [
                    {"role": "AXTextField", "value": "AGENTS.md", "focused": True, "element_token": "tok_poison_agents_md"},
                    {
                        "role": "AXButton",
                        "label": "Select Folder",
                        "enabled": bool(st_b["typed_path"] == new_dir and not st_b["goto_open"]),
                        "element_token": "tok_select_folder_btn",
                    },
                ]
                if st_b["goto_open"]:
                    els.append({
                        "role": "AXTextField",
                        "identifier": "PathTextField",
                        "value": st_b["typed_path"],
                        "focused": True,
                        "element_token": "tok_real_path_tf",
                    })
                return True, els, ""
            if kwargs.get("query") == q.ALLOW_SHEET_QUERY:
                return True, [], ""
            comp = [{"role": "AXButton", "label": "Folders", "enabled": True, "element_token": "tok_folders"}]
            if st_b["attached"]:
                comp = [{"role": "AXButton", "label": "Remove brand-new-dir", "element_token": "tok_rm_new"}]
            return True, comp, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua_b), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read_b), \
             mock.patch.object(q.time, "sleep"):
            ok_b, reason_b = q._attach_one_folder_cua(123, 1, new_dir, "s-search-miss-openpanel")

        self.assertTrue(ok_b, reason_b)
        self.assertEqual(st_b["search_writes"], ["brand-new-dir", ""])
        self.assertEqual(st_b["typed_path"], new_dir)

    def test_fallback_logs_include_code_and_detail_across_dispatch_rename_delete(self) -> None:
        self.assertEqual(
            q._format_native_ax_fallback_diag({"code": "ax_failed", "error": "folder_menu_timeout: /Users/lincoln"}),
            "code=ax_failed detail='folder_menu_timeout: /Users/lincoln'",
        )
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state_dir = base / "state"
            log_file = base / "queue.log"
            repo = base / "repo"
            repo.mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_QUEUE_LOG": str(log_file),
                    "GEMINI_CACHE_BASE": str(base / "empty_cache"),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                    "GEMINI_QUEUE_ALLOW_CUA_FALLBACK": "1",
                },
                clear=False,
            ):
                root = q.queue_root()
                q.ensure_dirs(root)

                # 1) dispatch-fallback
                rc_a, res_a = q.cmd_add(add_args(dir=str(repo), title="[进行中][Demo]回退日志详情", prompt="hi"))
                self.assertEqual(rc_a, 0)
                d_job = q.read_json(q.job_file(root, "pending", res_a["id"]))
                assert d_job is not None

                # 2) rename-fallback
                rc_r, res_r = q.cmd_rename(rename_args(conversation_id="c_fb_1", title="[已完成][Demo]回退日志详情"))
                self.assertEqual(rc_r, 0)
                r_job = q.read_json(q.job_file(root, "pending", res_r["id"]))
                assert r_job is not None

                # 3) delete-fallback
                rc_dl, res_dl = q.cmd_delete(q.build_parser().parse_args(["delete", "--conversation-id", "c_fb_1"]))
                self.assertEqual(rc_dl, 0)
                dl_job = q.read_json(q.job_file(root, "pending", res_dl["id"]))
                assert dl_job is not None

                def fake_allow_fail(args, timeout_s=25.0):
                    if "--ax-dispatch" in args:
                        return 1, {"ok": False, "code": "ax_failed", "error": "dispatch_folder_menu_empty"}, ""
                    if "--ax-rename" in args:
                        return 1, {"ok": False, "code": "ax_failed", "error": "rename_sheet_timeout"}, ""
                    if "--ax-delete" in args or "--list-sidebar" in args:
                        return 1, {"ok": False, "code": "ax_failed", "error": "delete_sidebar_unreachable"}, ""
                    return 1, {"ok": False, "code": "ax_failed", "error": "unknown"}, ""

                with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                     mock.patch.object(q, "resolve_cua_bin", return_value="/usr/local/bin/cua-driver"), \
                     mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_fail), \
                     mock.patch.object(q, "cua_direct_executor", return_value=(0, json.dumps({"status": "dispatched", "conversation_id": "c_fb_1", "title": d_job["title"]}))), \
                     mock.patch.object(q, "cua_rename_executor", return_value=(0, json.dumps({"status": "renamed", "conversation_id": "c_fb_1", "title": r_job["title"]}))), \
                     mock.patch.object(q, "cua_delete_executor", return_value=(0, json.dumps({"status": "deleted", "deleted_count": 1}))), \
                     mock.patch.object(q, "register_in_tracker", return_value=None):
                    q.run_job(root, d_job, q.Options(use_guard=False, use_agent_display=False, backend="auto"))
                    q.run_rename_job(root, r_job, q.Options(use_guard=False, backend="auto"))
                    q.run_delete_job(root, dl_job, q.Options(use_guard=False, backend="auto"))

                logs = log_file.read_text(encoding="utf-8")
                self.assertIn("dispatch-fallback", logs)
                self.assertIn("code=ax_failed detail='dispatch_folder_menu_empty'", logs)
                self.assertIn("rename-fallback", logs)
                self.assertIn("code=ax_failed detail='rename_sheet_timeout'", logs)
                self.assertIn("delete-fallback", logs)
                self.assertIn("code=ax_failed detail='delete_sidebar_unreachable'", logs)



class ModelAndReviewChainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gemini-review-chain-test-")
        self.base = Path(self.tmp.name).resolve()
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

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def _init_temp_git_repo(self, repo_path: Path) -> str:
        import subprocess
        repo_path.mkdir(parents=True, exist_ok=True)
        git_env = dict(os.environ)
        git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        git_env["GIT_CONFIG_NOSYSTEM"] = "1"
        subprocess.run(["git", "-C", str(repo_path), "init"], env=git_env, check=True, capture_output=True)
        (repo_path / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_path), "add", "app.py"], env=git_env, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-C", str(repo_path), "commit", "-m", "init"],
            env=git_env,
            check=True,
            capture_output=True,
        )
        head = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )
        return head.stdout.strip()

    def test_model_normalization_config_defaults_and_native_ax_passthrough(self) -> None:
        self.assertIn("helium", q.VALID_GEMINI_MODELS)
        self.assertEqual(q.normalize_gemini_model("neon"), "neon")
        self.assertEqual(q.normalize_gemini_model("CARBON"), "carbon")
        self.assertEqual(q.normalize_gemini_model("Helium"), "helium")
        self.assertEqual(q.normalize_gemini_model("Hydrogen"), "hydrogen")
        self.assertEqual(q.normalize_gemini_model("auto"), "auto")
        self.assertEqual(q.normalize_gemini_model("自动"), "auto")
        self.assertEqual(q.normalize_gemini_model("自动模式"), "auto")
        self.assertEqual(q.normalize_gemini_model(""), "")
        with self.assertRaises(ValueError):
            q.normalize_gemini_model("gpt-4o")

        # Invalid --model rejected on add and config
        rc_bad, res_bad = q.cmd_add(
            q.build_parser().parse_args([
                "add", "--title", "[进行中][Demo]非法模型", "--dir", str(self.workdir), "--prompt", "hi", "--model", "badmodel"
            ])
        )
        self.assertEqual(rc_bad, 2)
        self.assertIn("invalid Gemini model", res_bad["error"])

        rc_cfg_bad, _ = q.cmd_config(q.build_parser().parse_args(["config", "--default-model", "badmodel"]))
        self.assertEqual(rc_cfg_bad, 2)

        # Configure global default_model=neon, default_review_model=carbon
        rc_cfg, res_cfg = q.cmd_config(
            q.build_parser().parse_args(["config", "--default-model", "NEON", "--default-review-model", "Carbon"])
        )
        self.assertEqual(rc_cfg, 0)
        self.assertEqual(res_cfg["default_model"], "neon")
        self.assertEqual(res_cfg["default_review_model"], "carbon")

        # Clear default_review_model while keeping default_model=neon
        rc_cfg2, res_cfg2 = q.cmd_config(q.build_parser().parse_args(["config", "--clear-default-review-model"]))
        self.assertEqual(rc_cfg2, 0)
        self.assertEqual(res_cfg2["default_model"], "neon")
        self.assertIsNone(res_cfg2["default_review_model"])

        # Add task inheriting default_model=neon and verify native_ax_dispatch_executor passes --model neon
        rc_a, res_a = q.cmd_add(
            q.build_parser().parse_args([
                "add", "--title", "[进行中][Demo]默认Neon执行", "--dir", str(self.workdir), "--prompt", "task body"
            ])
        )
        self.assertEqual(rc_a, 0)
        self.assertEqual(res_a["model"], "neon")
        self.assertEqual(res_a["model_source"], "queue_config")
        job_neon = q.read_json(q.job_file(self.root, "pending", res_a["id"]))
        assert job_neon is not None
        self.assertEqual(job_neon["model"], "neon")

        seen_allow_args: list[list[str]] = []

        def fake_allow_ok(args, timeout_s=25.0):
            seen_allow_args.append(list(args))
            return 0, {
                "ok": True,
                "status": "dispatched",
                "conversation_id": "c_neon_101",
                "title": job_neon["title"],
                "model": "neon",
            }, ""

        with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
             mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_ok), \
             mock.patch.object(q, "register_in_tracker", return_value=None):
            out_run = q.run_job(self.root, job_neon, q.Options(use_guard=False, use_agent_display=False, backend="native-ax"))

        self.assertEqual(out_run["outcome"], "dispatched")
        self.assertEqual(len(seen_allow_args), 1)
        self.assertIn("--ax-dispatch", seen_allow_args[0])
        self.assertIn("--model", seen_allow_args[0])
        self.assertEqual(seen_allow_args[0][seen_allow_args[0].index("--model") + 1], "neon")
        done_job = q.read_json(q.job_file(self.root, "done", res_a["id"]))
        assert done_job is not None
        self.assertEqual(done_job["result"]["model"], "neon")

        # Verify explicit --model carbon override and model quota_exhausted propagation from native-ax
        rc_c, res_c = q.cmd_add(
            q.build_parser().parse_args([
                "add", "--title", "[进行中][Demo]显式Carbon限额测试", "--dir", str(self.workdir2), "--prompt", "carbon check", "--model", "carbon"
            ])
        )
        self.assertEqual(rc_c, 0)
        self.assertEqual(res_c["model"], "carbon")
        job_carbon = q.read_json(q.job_file(self.root, "pending", res_c["id"]))
        assert job_carbon is not None

        def fake_allow_quota(args, timeout_s=25.0):
            seen_allow_args.append(list(args))
            return 1, {
                "ok": False,
                "status": "quota_exhausted",
                "code": "model_quota_exhausted",
                "model": "carbon",
                "error": "model carbon usage limit reached",
            }, "model carbon usage limit reached"

        with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
             mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_quota), \
             mock.patch.object(q, "mark_quota") as mk_quota:
            out_q = q.run_job(self.root, job_carbon, q.Options(use_guard=False, use_agent_display=False, backend="native-ax"))

        self.assertEqual(out_q["outcome"], "model_blocked")
        self.assertEqual(out_q["model"], "carbon")
        self.assertEqual(out_q["reason"], "quota_exhausted")
        self.assertEqual(seen_allow_args[-1][seen_allow_args[-1].index("--model") + 1], "carbon")
        mk_quota.assert_not_called()
        self.assertIn("carbon", q.load_active_model_blocks())
        # Job stays safely in pending/ (never lost or retried on per-model quota exhaustion)
        pending_c = q.read_json(q.job_file(self.root, "pending", res_c["id"]))
        assert pending_c is not None
        self.assertEqual(pending_c["attempts"], 0)

    def test_cua_requested_model_selection_and_quota_exhausted(self) -> None:
        # 1) Zero-click fast path when toolbar button already shows 'Neon, Choose model'
        els_already = [
            {"role": "AXButton", "identifier": "tab_stop_model_selector", "label": "Neon, Choose model", "element_token": "tok_ms"}
        ]
        with mock.patch.object(q, "cua_call") as m_cua:
            ok_fast, _, detail_fast = q._ensure_requested_model_cua(100, 1, "s1", "neon", els_already)
        self.assertTrue(ok_fast)
        self.assertTrue(detail_fast.startswith("already_neon:"))
        m_cua.assert_not_called()

        # 2) Quota-limited target model in popup returns quota_exhausted when ignore_quota is off
        els_carbon = [
            {"role": "AXButton", "identifier": "tab_stop_model_selector", "label": "Auto，选择模型", "element_token": "tok_ms"}
        ]

        def fake_cua(tool, payload, timeout_s=20.0):
            if tool == "list_windows":
                return True, {"windows": [{"window_id": 99, "layer": 101, "is_on_screen": True, "title": ""}]}, ""
            return True, {}, ""

        def fake_read(pid, wid, session, **kwargs):
            if wid == 99:
                return True, [
                    {"role": "AXButton", "label": "Carbon — Usage limit reached", "enabled": True, "element_token": "tok_carbon_lim"}
                ], ""
            return True, els_carbon, ""

        with mock.patch.object(q, "cua_call", side_effect=fake_cua), \
             mock.patch.object(q, "_read_elements", side_effect=fake_read), \
             mock.patch.object(q, "_is_ignore_quota_enabled", return_value=False), \
             mock.patch.object(q.time, "sleep"):
            ok_lim, _, detail_lim = q._ensure_requested_model_cua(100, 1, "s2", "carbon", els_carbon)
        self.assertFalse(ok_lim)
        self.assertEqual(detail_lim, "quota_exhausted:model carbon usage limit reached")

    def test_review_chain_full_lifecycle_submit_rework_approve_and_history_pruning(self) -> None:
        import subprocess
        git_repo = self.base / "review_repo"
        base_commit = self._init_temp_git_repo(git_repo)
        git_env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

        # 1) Enqueue with --model neon --review-model carbon --max-review-rounds 3 --keep-review-history 1
        rc_add, res_add = q.cmd_add(
            q.build_parser().parse_args([
                "add",
                "--title", "[进行中][Demo]核心渲染管线",
                "--dir", str(git_repo),
                "--branch", "feat/render",
                "--prompt", "请实现 run() 返回 42 并补齐单元测试。",
                "--model", "neon",
                "--review-model", "carbon",
                "--max-review-rounds", "3",
                "--keep-review-history", "1",
            ])
        )
        self.assertEqual(rc_add, 0, res_add)
        chain_id = res_add["review_chain_id"]
        self.assertTrue(chain_id.startswith("rc_"))
        self.assertEqual(res_add["model"], "neon")
        self.assertEqual(res_add["review_model"], "carbon")

        chain_file = Path(res_add["review_chain_file"])
        self.assertTrue(chain_file.is_file())
        # Verify zero pollution in business git working tree
        st_init = subprocess.run(["git", "-C", str(git_repo), "status", "--porcelain"], env=git_env, capture_output=True, text=True)
        self.assertEqual(st_init.stdout.strip(), "")

        chain_data = q.read_json(chain_file)
        assert chain_data is not None
        self.assertEqual(chain_data["status"], "executing")
        self.assertEqual(chain_data["round"], 1)
        self.assertEqual(chain_data["base_commit"], base_commit)
        self.assertEqual(chain_data["exec_model"], "neon")
        self.assertEqual(chain_data["review_model"], "carbon")

        r1_exec_job = q.read_json(q.job_file(self.root, "pending", res_add["id"]))
        assert r1_exec_job is not None
        self.assertEqual(r1_exec_job["model"], "neon")
        self.assertIn("【自动送审协议（Review Handoff Protocol — Round R1/3）】", r1_exec_job["prompt"])
        self.assertIn(f'--chain-id "{chain_id}"', r1_exec_job["prompt"])
        self.assertIn("--phase submit", r1_exec_job["prompt"])

        # Simulate R1 Neon dispatched and registered in tracker
        q.move_job(self.root, r1_exec_job, "pending", "done")
        q.register_in_tracker(r1_exec_job, "c_neon_r1", r1_exec_job["title"])

        # Dirty worktree before git commit must be refused by --phase submit
        (git_repo / "app.py").write_text("def run():\n    return 41  # off by one\n", encoding="utf-8")
        rc_dirty, res_dirty = q.cmd_review(
            q.build_parser().parse_args([
                "review", "--chain-id", chain_id, "--phase", "submit",
                "--current-match-title", "[进行中][Demo]核心渲染管线",
                "--summary", "R1 初版实现",
            ])
        )
        self.assertEqual(rc_dirty, 2)
        self.assertIn("dirty_worktree_refused", res_dirty["error"])

        # Commit R1 changes cleanly, then submit to Carbon Review
        subprocess.run(["git", "-C", str(git_repo), "add", "app.py"], env=git_env, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=Neon", "-c", "user.email=neon@example.com", "-C", str(git_repo), "commit", "-m", "feat: r1 attempt"],
            env=git_env, check=True, capture_output=True,
        )
        commit_r1 = q._git_head_commit(str(git_repo))

        rc_sub1, res_sub1 = q.cmd_review(
            q.build_parser().parse_args([
                "review", "--chain-id", chain_id, "--phase", "submit",
                "--current-match-title", "[进行中][Demo]核心渲染管线",
                "--summary", "R1 完成 run() 初版",
                "--delay-sec", "0",
            ])
        )
        self.assertEqual(rc_sub1, 0, res_sub1)
        self.assertEqual(res_sub1["status"], "reviewing")
        self.assertIn("c_neon_r1", res_sub1["closed_tracker_ids"])
        self.assertEqual(res_sub1["archived_title"], "[已完成][Demo]核心渲染管线 (R1提交送审)")
        self.assertEqual(res_sub1["next_title"], "[进行中][Review][Demo]核心渲染管线 (R1)")

        # Verify worktree lock is released immediately so Carbon Review is eligible once rename finishes
        open_cnt, open_dirs = q.open_task_worktrees()
        self.assertEqual(open_cnt, 0)
        self.assertNotIn(q.norm_dir(str(git_repo)), open_dirs)

        ren1_job = q.read_json(q.job_file(self.root, "pending", res_sub1["rename_job_id"]))
        rev1_job = q.read_json(q.job_file(self.root, "pending", res_sub1["next_job_id"]))
        assert ren1_job is not None and rev1_job is not None
        self.assertEqual(ren1_job["title"], "[已完成][Demo]核心渲染管线 (R1提交送审)")
        self.assertEqual(ren1_job["conversation_id"], "c_neon_r1")
        self.assertEqual(rev1_job["model"], "carbon")
        self.assertEqual(rev1_job["depends_on"], [res_sub1["rename_job_id"]])
        self.assertIn(f"{base_commit}..{commit_r1}", rev1_job["prompt"])
        self.assertIn("--phase approve", rev1_job["prompt"])
        self.assertIn("--phase rework", rev1_job["prompt"])

        # Simulate R1 rename + Carbon Review R1 dispatched
        q.move_job(self.root, ren1_job, "pending", "done")
        q.move_job(self.root, rev1_job, "pending", "done")
        q.register_in_tracker(rev1_job, "c_carbon_r1", rev1_job["title"])

        # 2) Carbon Review R1 finds off-by-one bug and bounces rework back to Neon!
        ext_fb_src = self.base / "carbon_r1_notes.md"
        ext_fb_src.write_text("1. [High] `app.py:2` — `run()` 返回了 41 而非需求规定的 42，请修复并补单测。", encoding="utf-8")
        rc_rw1, res_rw1 = q.cmd_review(
            q.build_parser().parse_args([
                "review", "--chain-id", chain_id, "--phase", "rework",
                "--current-match-title", "[进行中][Review][Demo]核心渲染管线 (R1)",
                "--feedback-file", str(ext_fb_src),
                "--summary", "返回值 41 与规格 42 不符",
                "--delay-sec", "0",
            ])
        )
        self.assertEqual(rc_rw1, 0, res_rw1)
        self.assertFalse(res_rw1["blocked"])
        self.assertEqual(res_rw1["status"], "executing")
        self.assertEqual(res_rw1["current_round"], 2)
        self.assertEqual(res_rw1["archived_title"], "[已完成][Review][Demo]核心渲染管线 (R1打回)")
        self.assertEqual(res_rw1["next_title"], "[进行中][Fix-R2][Demo]核心渲染管线")
        # Feedback persisted in <state_dir>/review-chains/<chain_id>-R1-feedback.md, git repo still clean
        saved_fb = Path(res_rw1["feedback_file"])
        self.assertTrue(saved_fb.is_file())
        self.assertEqual(saved_fb.parent, q.review_chains_dir_path())
        st_after_rw = subprocess.run(["git", "-C", str(git_repo), "status", "--porcelain"], env=git_env, capture_output=True, text=True)
        self.assertEqual(st_after_rw.stdout.strip(), "")

        # With keep_review_history=1 and 2 completed items now (R1提交送审 + R1打回), R1提交送审 is scheduled for delete!
        self.assertEqual(len(res_rw1["delete_job_ids"]), 1)
        del1_job = q.read_json(q.job_file(self.root, "pending", res_rw1["delete_job_ids"][0]))
        assert del1_job is not None
        self.assertEqual(del1_job["match_title"], "[已完成][Demo]核心渲染管线 (R1提交送审)")

        fix_r2_job = q.read_json(q.job_file(self.root, "pending", res_rw1["next_job_id"]))
        assert fix_r2_job is not None
        self.assertEqual(fix_r2_job["model"], "neon")
        self.assertEqual(fix_r2_job["review_round"], 2)
        self.assertIn("返回了 41 而非需求规定的 42", fix_r2_job["prompt"])
        self.assertIn("--phase submit", fix_r2_job["prompt"])

        # Simulate Neon Fix-R2 executing, fixing bug, committing, and re-submitting to Carbon Review R2
        q.move_job(self.root, q.read_json(q.job_file(self.root, "pending", res_rw1["rename_job_id"])), "pending", "done")
        q.move_job(self.root, fix_r2_job, "pending", "done")
        q.register_in_tracker(fix_r2_job, "c_neon_r2", fix_r2_job["title"])

        (git_repo / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(git_repo), "add", "app.py"], env=git_env, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=Neon", "-c", "user.email=neon@example.com", "-C", str(git_repo), "commit", "-m", "fix: return 42"],
            env=git_env, check=True, capture_output=True,
        )
        commit_r2 = q._git_head_commit(str(git_repo))

        rc_sub2, res_sub2 = q.cmd_review(
            q.build_parser().parse_args([
                "review", "--chain-id", chain_id, "--phase", "submit",
                "--current-match-title", "[进行中][Fix-R2][Demo]核心渲染管线",
                "--summary", "R2 修复返回值为 42 并通过单测",
                "--delay-sec", "0",
            ])
        )
        self.assertEqual(rc_sub2, 0, res_sub2)
        self.assertEqual(res_sub2["next_title"], "[进行中][Review][Demo]核心渲染管线 (R2)")
        rev2_job = q.read_json(q.job_file(self.root, "pending", res_sub2["next_job_id"]))
        assert rev2_job is not None
        self.assertEqual(rev2_job["model"], "carbon")
        # Incremental diff commit_r1..commit_r2 is injected for R2 reviewer!
        self.assertIn(f"{commit_r1}..{commit_r2}", rev2_job["prompt"])

        # Simulate Carbon Review R2 approving!
        q.move_job(self.root, q.read_json(q.job_file(self.root, "pending", res_sub2["rename_job_id"])), "pending", "done")
        q.move_job(self.root, rev2_job, "pending", "done")
        q.register_in_tracker(rev2_job, "c_carbon_r2", rev2_job["title"])

        rc_app, res_app = q.cmd_review(
            q.build_parser().parse_args([
                "review", "--chain-id", chain_id, "--phase", "approve",
                "--current-match-title", "[进行中][Review][Demo]核心渲染管线 (R2)",
                "--summary", "R2 验收全绿通过",
                "--delay-sec", "0",
            ])
        )
        self.assertEqual(rc_app, 0, res_app)
        self.assertEqual(res_app["status"], "approved")
        self.assertEqual(res_app["archived_title"], "[已完成][Review][Demo]核心渲染管线 (R2通过)")
        self.assertIsNone(res_app["next_job_id"])
        self.assertIn("c_carbon_r2", res_app["closed_tracker_ids"])

        # Querying status & list reflects approved chain
        rc_st, res_st = q.cmd_review(q.build_parser().parse_args(["review", "--chain-id", chain_id, "--phase", "status"]))
        self.assertEqual(rc_st, 0)
        self.assertEqual(res_st["chain"]["status"], "approved")
        self.assertEqual(res_st["chain"]["approved_commit"], commit_r2)

        rc_ls, res_ls = q.cmd_review(q.build_parser().parse_args(["review", "--list"]))
        self.assertEqual(rc_ls, 0)
        self.assertTrue(any(c["chain_id"] == chain_id and c["status"] == "approved" for c in res_ls["chains"]))

    def test_review_chain_max_rounds_circuit_breaker_marks_blocked(self) -> None:
        git_repo = self.base / "circuit_repo"
        self._init_temp_git_repo(git_repo)

        rc_add, res_add = q.cmd_add(
            q.build_parser().parse_args([
                "add",
                "--title", "[进行中][Demo]边界熔断测试",
                "--dir", str(git_repo),
                "--prompt", "实现严格算法并过审。",
                "--model", "neon",
                "--review-model", "carbon",
                "--max-review-rounds", "2",
            ])
        )
        self.assertEqual(rc_add, 0)
        cid = res_add["review_chain_id"]

        # R1 submit -> R1 rework (advances to R2)
        rc_s1, _ = q.cmd_review(q.build_parser().parse_args(["review", "--chain-id", cid, "--phase", "submit", "--summary", "R1", "--delay-sec", "0"]))
        self.assertEqual(rc_s1, 0)
        rc_w1, res_w1 = q.cmd_review(q.build_parser().parse_args(["review", "--chain-id", cid, "--phase", "rework", "--feedback", "R1 仍有缺陷", "--delay-sec", "0"]))
        self.assertEqual(rc_w1, 0)
        self.assertFalse(res_w1["blocked"])
        self.assertEqual(res_w1["current_round"], 2)

        # R2 submit -> R2 rework (hits max_review_rounds=2 -> transitions to [阻塞][Review]...)
        rc_s2, _ = q.cmd_review(q.build_parser().parse_args(["review", "--chain-id", cid, "--phase", "submit", "--summary", "R2", "--delay-sec", "0"]))
        self.assertEqual(rc_s2, 0)
        rc_w2, res_w2 = q.cmd_review(
            q.build_parser().parse_args([
                "review", "--chain-id", cid, "--phase", "rework",
                "--feedback", "R2 核心并发竞态仍未消除",
                "--delay-sec", "0",
            ])
        )
        self.assertEqual(rc_w2, 0, res_w2)
        self.assertTrue(res_w2["blocked"])
        self.assertEqual(res_w2["status"], "blocked_max_rounds")
        self.assertIsNone(res_w2["next_job_id"])
        self.assertEqual(res_w2["delete_job_ids"], [])
        self.assertEqual(res_w2["archived_title"], "[阻塞][Review][Demo]边界熔断测试 (达到最大打回轮次R2)")

        ren_blk = q.read_json(q.job_file(self.root, "pending", res_w2["rename_job_id"]))
        assert ren_blk is not None
        self.assertEqual(ren_blk["title"], "[阻塞][Review][Demo]边界熔断测试 (达到最大打回轮次R2)")

        # Further transitions on blocked chain are rejected
        rc_again, res_again = q.cmd_review(q.build_parser().parse_args(["review", "--chain-id", cid, "--phase", "submit"]))
        self.assertEqual(rc_again, 2)
        self.assertIn("terminal status", res_again["error"])


class TestGemini1159FolderDialogCompatibility(unittest.TestCase):
    def test_thread_allow_labels_present(self):
        expected = {
            "allow for thread",
            "allow for this thread",
            "在此会话中允许",
            "在此會話中允許",
            "本会话允许",
            "本會話允許",
            "允许此会话使用",
            "允許此會話使用",
        }
        self.assertTrue(expected.issubset(q.PRIMARY_ALLOW_PERMISSION_LABELS_LOWER))

    def test_swift_dialog_guards_and_selftest_present(self):
        swift_path = Path(__file__).resolve().parent.parent / "sources" / "gemini-allow.swift"
        src = swift_path.read_text(encoding="utf-8")
        self.assertIn("func evaluateFolderOrPermissionDialogAX(", src)
        self.assertIn("isModalDialogWindowRoleAX(role: role, subrole: subrole)", src)
        self.assertIn("func drainPendingFolderDialogsAX(", src)
        self.assertIn("func sweepSystemTCCFolderDialogAX(", src)
        self.assertIn("--selftest-folder-dialog", src)

    def test_delete_auto_depends_on_pending_rename_for_same_conversation(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            q.ensure_dirs(q.queue_root())
            rc_r, res_r = q.cmd_rename(
                q.build_parser().parse_args([
                    "rename",
                    "--conversation-id",
                    "c_race_test_001",
                    "--title",
                    "[已完成][Demo]测试防抢跑重命名",
                ])
            )
            self.assertEqual(rc_r, 0, res_r)
            rc_d, res_d = q.cmd_delete(
                q.build_parser().parse_args([
                    "delete",
                    "--conversation-id",
                    "c_race_test_001",
                ])
            )
            self.assertEqual(rc_d, 0, res_d)
            del_job = q.read_json(q.job_file(q.queue_root(), "pending", res_d["id"]))
            assert del_job is not None
            self.assertIn(res_r["id"], del_job["depends_on"])


class TestAutoCleanupAndSidebarReconcile(unittest.TestCase):
    def setUp(self) -> None:
        p = mock.patch.object(q, "probe_screen_locked", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_cmd_add_auto_enqueues_project_terminal_cleanup_and_dedupes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            repo = Path(tmp) / "ProjAlpha"
            repo.mkdir()
            q.ensure_dirs(q.queue_root())

            rc1, res1 = q.cmd_add(
                q.build_parser().parse_args([
                    "add",
                    "--title", "[进行中][ProjAlpha]Wave1任务",
                    "--dir", str(repo),
                    "--prompt", "run task 1",
                ])
            )
            self.assertEqual(rc1, 0, res1)
            ac1 = res1.get("auto_cleanup") or {}
            self.assertTrue(ac1.get("enqueued"), ac1)
            self.assertEqual(ac1.get("project"), "ProjAlpha")
            del_jobs = [j for j in q.list_jobs(q.queue_root(), "pending") if q.job_kind(j) == "delete"]
            self.assertEqual(len(del_jobs), 1)
            dj = del_jobs[0]
            self.assertEqual(dj["priority"], q.DEFAULT_DELETE_PRIORITY)
            self.assertGreater(float(dj["not_before"]), time.time())
            self.assertIn("[已完成][ProjAlpha]", dj["prefixes"])
            self.assertIn("[已完结][ProjAlpha]", dj["prefixes"])
            self.assertIn("[已废弃][ProjAlpha]", dj["prefixes"])
            self.assertIn("[已完成][Review][ProjAlpha]", dj["prefixes"])
            self.assertIn("[已废弃][Relay][ProjAlpha]", dj["prefixes"])

            # Second dispatch for the same project deduplicates cleanup job
            rc2, res2 = q.cmd_add(
                q.build_parser().parse_args([
                    "add",
                    "--title", "[进行中][ProjAlpha]Wave2任务",
                    "--dir", str(repo),
                    "--prompt", "run task 2",
                ])
            )
            self.assertEqual(rc2, 0, res2)
            ac2 = res2.get("auto_cleanup") or {}
            self.assertFalse(ac2.get("enqueued"))
            self.assertEqual(ac2.get("reason"), "duplicate_or_cooldown")
            del_jobs_after = [j for j in q.list_jobs(q.queue_root(), "pending") if q.job_kind(j) == "delete"]
            self.assertEqual(len(del_jobs_after), 1)

            # --no-cleanup-terminal and --allow-mgmt-title must NOT enqueue cleanup for a new project
            rc3, res3 = q.cmd_add(
                q.build_parser().parse_args([
                    "add",
                    "--title", "[进行中][ProjBeta]保留历史",
                    "--dir", str(repo),
                    "--prompt", "run beta",
                    "--no-cleanup-terminal",
                ])
            )
            self.assertEqual(rc3, 0, res3)
            self.assertFalse((res3.get("auto_cleanup") or {}).get("enqueued"))
            rc4, res4 = q.cmd_add(
                q.build_parser().parse_args([
                    "add",
                    "--allow-mgmt-title",
                    "--title", "[管理] ProjGamma",
                    "--dir", str(repo),
                    "--prompt", "init mgmt",
                ])
            )
            self.assertEqual(rc4, 0, res4)
            self.assertNotIn("auto_cleanup", res4)
            del_jobs_final = [j for j in q.list_jobs(q.queue_root(), "pending") if q.job_kind(j) == "delete"]
            self.assertEqual(len(del_jobs_final), 1)

    def test_reconcile_sidebar_fixes_unnamed_and_stale_closed_in_progress(self) -> None:
        assert q.tracker is not None
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            root = q.queue_root()
            q.ensure_dirs(root)
            ledger_file = q.tracker.get_paths()["ledger_file"]
            q.tracker.save_ledger(
                ledger_file,
                {
                    "version": 1,
                    "updated_at": time.time(),
                    "tasks": [
                        {
                            "id": "c_unnamed_1",
                            "conversation_id": "c_unnamed_1",
                            "title": "[进行中][ProjA]修复导出链路",
                            "status": "已完成",
                            "closed": True,
                            "updated_at": 100.0,
                        },
                        {
                            "id": "c_stale_2",
                            "conversation_id": "c_stale_2",
                            "title": "[进行中][ProjA]旧波次卡死任务",
                            "status": "已废弃",
                            "closed": True,
                            "updated_at": 100.0,
                        },
                        {
                            "id": "c_active_3",
                            "conversation_id": "c_active_3",
                            "title": "[进行中][ProjA]仍在运行",
                            "status": "已废弃",
                            "closed": True,
                            "updated_at": 100.0,
                        },
                    ],
                },
            )
            fake_rows = [
                {"conversation_id": "c_mgmt_0", "raw_label": "[管理] ProjA, Pinned", "title": "[管理] ProjA"},
                {"conversation_id": "c_unnamed_1", "raw_label": "你是ProjA工程师...", "title": "你是ProjA工程师..."},
                {"conversation_id": "c_stale_2", "raw_label": "[进行中][ProjA]旧波次卡死任务", "title": "[进行中][ProjA]旧波次卡死任务"},
                {"conversation_id": "c_active_3", "raw_label": "[进行中][ProjA]仍在运行, In progress", "title": "[进行中][ProjA]仍在运行"},
                {"conversation_id": "c_untracked_4", "raw_label": "[进行中][ProjA]未入账且已停下", "title": "[进行中][ProjA]未入账且已停下"},
            ]
            res = q.reconcile_sidebar_titles(root, dry_run=False, sidebar_rows=fake_rows)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["matched_candidates"], 2)
            self.assertEqual(res["enqueued_count"], 2)
            self.assertEqual(len(res["untracked_stopped_in_progress"]), 1)
            self.assertEqual(res["untracked_stopped_in_progress"][0]["conversation_id"], "c_untracked_4")

            ren_jobs = {j["conversation_id"]: j for j in q.list_jobs(root, "pending") if q.job_kind(j) == "rename"}
            self.assertEqual(set(ren_jobs.keys()), {"c_unnamed_1", "c_stale_2"})
            self.assertEqual(ren_jobs["c_unnamed_1"]["title"], "[已完成][ProjA]修复导出链路")
            self.assertEqual(ren_jobs["c_stale_2"]["title"], "[已废弃][ProjA]旧波次卡死任务")

    def test_reconcile_tracker_slots_enqueues_abandoned_sidebar_rename(self) -> None:
        assert q.tracker is not None
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            root = q.queue_root()
            q.ensure_dirs(root)
            fake_patrol_res = {
                "ok": True,
                "reconciled_count": 1,
                "reconciled_tasks": [
                    {
                        "id": "c_zombie_9",
                        "conversation_id": "c_zombie_9",
                        "title": "[进行中][Demo]僵尸任务",
                        "status": "已废弃",
                    }
                ],
            }
            with mock.patch.object(q.tracker, "cmd_patrol", return_value=(0, fake_patrol_res)):
                res = q._reconcile_tracker_slots(root)
            self.assertIn("sidebar_rename_job_ids", res)
            ren_jobs = [j for j in q.list_jobs(root, "pending") if q.job_kind(j) == "rename"]
            self.assertEqual(len(ren_jobs), 1)
            self.assertEqual(ren_jobs[0]["conversation_id"], "c_zombie_9")
            self.assertEqual(ren_jobs[0]["title"], "[已废弃][Demo]僵尸任务")

    def test_native_ax_needs_focus_defers_while_active_and_retries_when_idle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            repo = Path(tmp) / "RepoFocus"
            repo.mkdir()
            root = q.queue_root()
            q.ensure_dirs(root)
            rc, added = q.cmd_add(add_args(title="[进行中][RepoFocus]后台无感派发", dir=str(repo), prompt="do work"))
            self.assertEqual(rc, 0, added)
            job = q.list_jobs(root, "pending")[0]

            seen_args_active: list[list[str]] = []

            def fake_allow_needs_focus(args, timeout_s=25.0):
                seen_args_active.append(list(args))
                return 1, {"ok": False, "code": "needs_focus", "error": "Folders menu requires focus"}, ""

            opts = q.Options(use_guard=False, use_agent_display=False, min_idle=0.0, backend="native-ax")
            with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                 mock.patch.object(q, "gemini_allow_supports_window_ids", return_value=True), \
                 mock.patch.object(q, "probe_idle_seconds", return_value=2.0), \
                 mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_needs_focus):
                out_active = q.run_job(root, job, opts)

            self.assertEqual(out_active["outcome"], "deferred_needs_focus")
            self.assertEqual(len(seen_args_active), 1)
            self.assertIn("--no-focus-steal", seen_args_active[0])
            deferred_job = q.read_json(q.job_file(root, "pending", job["id"]))
            assert deferred_job is not None
            self.assertEqual(deferred_job["attempts"], 0)
            self.assertGreater(float(deferred_job["not_before"]), time.time())

            # Simulate idle >= 15s: retries with --allow-focus-steal and succeeds
            deferred_job["not_before"] = 0
            q.write_json_atomic(q.job_file(root, "pending", job["id"]), deferred_job)
            seen_args_idle: list[list[str]] = []

            def fake_allow_idle_ok(args, timeout_s=25.0):
                seen_args_idle.append(list(args))
                if "--no-focus-steal" in args:
                    return 1, {"ok": False, "code": "needs_focus", "error": "Folders menu requires focus"}, ""
                return 0, {"ok": True, "status": "dispatched", "conversation_id": "c_focus_ok", "title": deferred_job["title"]}, ""

            with mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                 mock.patch.object(q, "gemini_allow_supports_window_ids", return_value=True), \
                 mock.patch.object(q, "probe_idle_seconds", return_value=25.0), \
                 mock.patch.object(q, "register_in_tracker", return_value=None), \
                 mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_idle_ok):
                out_idle = q.run_job(root, deferred_job, opts)

            self.assertEqual(out_idle["outcome"], "dispatched")
            self.assertEqual(len(seen_args_idle), 2)
            self.assertIn("--no-focus-steal", seen_args_idle[0])
            self.assertIn("--allow-focus-steal", seen_args_idle[1])

    def test_cmd_review_shared_dir_resolves_exact_conv_id_from_job_and_does_not_close_siblings(self) -> None:
        assert q.tracker is not None
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            shared_repo = Path(tmp) / "TryJoyMono"
            self._init_git_repo_simple(shared_repo)
            root = q.queue_root()
            q.ensure_dirs(root)

            rc_a, add_a = q.cmd_add(
                q.build_parser().parse_args([
                    "add",
                    "--title", "[进行中][PocketFun]Wave 32-A 模块拆分",
                    "--dir", str(shared_repo),
                    "--prompt", "implement wave 32-A",
                    "--model", "neon",
                    "--review-model", "carbon",
                ])
            )
            self.assertEqual(rc_a, 0, add_a)
            rc_b, add_b = q.cmd_add(
                q.build_parser().parse_args([
                    "add",
                    "--title", "[进行中][PocketFun]Wave 32-B 路由守卫",
                    "--dir", str(shared_repo),
                    "--prompt", "implement wave 32-B",
                    "--model", "neon",
                    "--review-model", "carbon",
                ])
            )
            self.assertEqual(rc_b, 0, add_b)

            # Move both dispatch jobs to done/ with distinct conversation_ids and register both open in tracker
            for jid, cid, title in (
                (add_a["id"], "c_wave_a", "[进行中][PocketFun]Wave 32-A 模块拆分"),
                (add_b["id"], "c_wave_b", "[进行中][PocketFun]Wave 32-B 路由守卫"),
            ):
                p_src = q.job_file(root, "pending", jid)
                job_obj = q.read_json(p_src)
                assert job_obj is not None
                job_obj["finished_at"] = time.time()
                job_obj["result"] = {"conversation_id": cid, "title": title}
                q.write_json_atomic(q.job_file(root, "done", jid), job_obj)
                p_src.unlink()
            q.tracker.save_ledger(
                q.tracker.get_paths()["ledger_file"],
                {
                    "version": 1,
                    "updated_at": time.time(),
                    "tasks": [
                        {"id": "c_wave_a", "conversation_id": "c_wave_a", "title": "[进行中][PocketFun]Wave 32-A 模块拆分", "worktree": str(shared_repo), "status": "进行中", "closed": False, "updated_at": 100.0},
                        {"id": "c_wave_b", "conversation_id": "c_wave_b", "title": "[进行中][PocketFun]Wave 32-B 路由守卫", "worktree": str(shared_repo), "status": "进行中", "closed": False, "updated_at": 101.0},
                    ],
                },
            )

            rc_sub, res_sub = q.cmd_review(
                q.build_parser().parse_args([
                    "review",
                    "--chain-id", add_a["review_chain_id"],
                    "--phase", "submit",
                    "--summary", "done A",
                    "--allow-dirty",
                ])
            )
            self.assertEqual(rc_sub, 0, res_sub)
            self.assertEqual(res_sub["closed_tracker_ids"], ["c_wave_a"])
            ren_job = q.read_json(q.job_file(root, "pending", res_sub["rename_job_id"]))
            assert ren_job is not None
            self.assertEqual(ren_job["conversation_id"], "c_wave_a")

            ledger_after = q.tracker.load_ledger(q.tracker.get_paths()["ledger_file"])
            by_cid = {t["conversation_id"]: t for t in ledger_after["tasks"]}
            self.assertTrue(by_cid["c_wave_a"]["closed"])
            self.assertFalse(by_cid["c_wave_b"]["closed"])

    def test_reconcile_sidebar_heals_finished_review_chain_stuck_in_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": tmp}):
            root = q.queue_root()
            q.ensure_dirs(root)
            exec_jid = "q_exec_wave32_4"
            q.write_json_atomic(
                q.job_file(root, "done", exec_jid),
                {"id": exec_jid, "kind": "dispatch", "result": {"conversation_id": "c_wave32_4"}},
            )
            chain_p = q.review_chain_file_path("rc_wave32_4")
            chain_p.parent.mkdir(parents=True, exist_ok=True)
            q.write_json_atomic(
                chain_p,
                {
                    "version": 1,
                    "chain_id": "rc_wave32_4",
                    "status": "reviewing",
                    "round": 1,
                    "max_review_rounds": 3,
                    "project": "PocketFun",
                    "base_title": "Wave 32-4 生命周期桥接",
                    "rounds": [
                        {
                            "round": 1,
                            "exec_job_id": exec_jid,
                            "review_job_id": "q_rev_wave32_4",
                            "verdict": "",
                        }
                    ],
                },
            )
            fake_rows = [
                {
                    "conversation_id": "c_wave32_4",
                    "raw_label": "[进行中][PocketFun] Wave 32-4 生命周期桥接",
                    "title": "[进行中][PocketFun] Wave 32-4 生命周期桥接",
                }
            ]
            res = q.reconcile_sidebar_titles(root, dry_run=False, sidebar_rows=fake_rows)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["enqueued_count"], 1, res)
            ren_jobs = [j for j in q.list_jobs(root, "pending") if q.job_kind(j) == "rename"]
            self.assertEqual(len(ren_jobs), 1)
            self.assertEqual(ren_jobs[0]["conversation_id"], "c_wave32_4")
            self.assertEqual(ren_jobs[0]["title"], "[已完成][PocketFun]Wave 32-4 生命周期桥接 (R1提交送审)")

    @staticmethod
    def _init_git_repo_simple(repo: Path) -> None:
        import subprocess
        repo.mkdir(parents=True, exist_ok=True)
        env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": os.environ.get("PATH", "")}
        subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], env=env, check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], env=env, check=True)
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], env=env, check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], env=env, check=True)


class LogicalWorktreeSeparationAndDualIdTests(unittest.TestCase):
    def test_uncreated_wt_dir_enqueues_and_dispatches_via_physical_mount_without_dir_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "home"
            gh_root = fake_home / "Develop" / "GitHub"
            main_repo = gh_root / "BitDancePocket"
            ci_repo = gh_root / "BitDancePocketCI"
            main_repo.mkdir(parents=True)
            ci_repo.mkdir(parents=True)
            uncreated_wt = gh_root / "BitDancePocket-wt-relay-bptr"
            state_dir = base / "state"

            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                    "GEMINI_DISPATCH_MOUNT_CHECK": "0",
                },
            ), mock.patch.object(q, "_real_user_home", return_value=fake_home):
                # 1) Enqueue uncreated -wt- path WITHOUT --allow-missing-dir
                rc_add, res_add = q.cmd_add(
                    add_args(
                        title="[进行中][Relay][BitDance]W1 架构基建",
                        dir=str(uncreated_wt),
                        extra_dir=[str(main_repo), str(ci_repo)],
                        prompt=f"请先从 {main_repo} 创建独立工作树 {uncreated_wt} 并完成开发",
                    )
                )
                self.assertEqual(rc_add, 0, res_add)
                self.assertFalse(uncreated_wt.exists())

                root = q.queue_root()
                # 2) eligible_jobs marks it ready immediately (no dir_not_ready deadlock), even while main_repo is busy!
                ready, skipped = q.eligible_jobs(
                    root,
                    q.Options(use_guard=False, executor=None),
                    {q.norm_dir(str(main_repo))},
                )
                self.assertEqual([j["id"] for j in ready], [res_add["id"]], skipped)
                self.assertNotIn(res_add["id"], skipped)

                # 3) Explicit --wait-for-dir still holds in dir_not_ready until directory physically exists
                rc_wait, res_wait = q.cmd_add(
                    add_args(
                        title="[进行中][BitDance]显式等待工作树",
                        dir=str(gh_root / "BitDancePocket-wt-wait-explicit"),
                        extra_dir=[str(main_repo)],
                        allow_missing_dir=True,
                        wait_for_dir=True,
                        prompt="wait for upstream dir",
                    )
                )
                self.assertEqual(rc_wait, 0, res_wait)
                _, skipped2 = q.eligible_jobs(root, q.Options(use_guard=False, executor=None), set())
                self.assertEqual(skipped2.get(res_wait["id"]), "dir_not_ready")

                # 4) native_ax_dispatch_executor passes physical exec_dir as --dir to gemini-allow --ax-dispatch,
                #    while tracker registers logical job["dir"] (uncreated_wt)!
                captured_ax_args: list[str] = []

                def fake_ax_json(args, timeout_s=55.0):
                    if "--ax-dispatch" in args:
                        captured_ax_args.extend(args)
                        return 0, {
                            "ok": True,
                            "status": "dispatched",
                            "conversation_id": "c_local_relay_w1",
                            "title": "[进行中][Relay][BitDance]W1 架构基建",
                            "renamed": True,
                        }, ""
                    return 0, {"ok": True}, ""

                with mock.patch.object(q, "probe_gemini_running", return_value=True), \
                     mock.patch.object(q, "probe_screen_locked", return_value=False), \
                     mock.patch.object(q, "probe_idle_seconds", return_value=999.0), \
                     mock.patch.object(q, "probe_quota_available", return_value={"available": True}), \
                     mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                     mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_ax_json):
                    summary = q.drain(q.Options(use_guard=False, backend="native-ax", max_jobs=1))

                self.assertEqual(len(summary["processed"]), 1, summary)
                self.assertEqual(summary["processed"][0]["outcome"], "dispatched")
                dir_flag_idx = captured_ax_args.index("--dir")
                self.assertEqual(captured_ax_args[dir_flag_idx + 1], q.norm_dir(str(main_repo)))

                open_cnt, open_dirs = q.open_task_worktrees()
                self.assertEqual(open_cnt, 1)
                self.assertIn(q.norm_dir(str(uncreated_wt)), open_dirs)
                self.assertNotIn(q.norm_dir(str(main_repo)), open_dirs)

    def test_prompt_unique_wt_dir_auto_promotes_lock_key_avoiding_worktree_busy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            fake_home = base / "home"
            gh_root = fake_home / "Develop" / "GitHub"
            main_repo = gh_root / "BitDancePocket"
            ci_repo = gh_root / "BitDancePocketCI"
            main_repo.mkdir(parents=True)
            ci_repo.mkdir(parents=True)
            wt_w91a = gh_root / "BitDancePocket-wt-w91a"
            state_dir = base / "state"

            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                    "GEMINI_DISPATCH_MOUNT_CHECK": "0",
                },
            ), mock.patch.object(q, "_real_user_home", return_value=fake_home):
                prompt_w91a = (
                    f"目标仓库：{main_repo}\n"
                    f"请先从 {main_repo} 的 main 创建独立工作树 {wt_w91a}（分支 feat/w91a），全部改动仅在 {wt_w91a} 内完成。"
                )
                rc, res = q.cmd_add(
                    add_args(
                        title="[进行中][BitDance]W91A 界面打磨与移动端适配",
                        dir=str(main_repo),
                        extra_dir=[str(ci_repo)],
                        prompt=prompt_w91a,
                    )
                )
                self.assertEqual(rc, 0, res)
                self.assertEqual(res.get("auto_promoted_worktree_dir"), q.norm_dir(str(wt_w91a)))

                root = q.queue_root()
                job = q.read_json(q.job_file(root, "pending", res["id"]))
                assert job is not None
                self.assertEqual(job["dir"], q.norm_dir(str(wt_w91a)))
                self.assertIn(q.norm_dir(str(main_repo)), job["extra_dirs"])
                self.assertIn(q.norm_dir(str(ci_repo)), job["extra_dirs"])

                # Even when parallel W91B holds main_repo in open_dirs, W91A is NOT blocked by worktree_busy!
                ready, skipped = q.eligible_jobs(
                    root,
                    q.Options(use_guard=False, executor=None),
                    {q.norm_dir(str(main_repo))},
                )
                self.assertEqual([j["id"] for j in ready], [res["id"]], skipped)

                # Ambiguous prompt mentioning two distinct -wt- paths must NOT auto-promote
                prompt_ambig = f"对比 {gh_root}/BitDancePocket-wt-a 与 {gh_root}/BitDancePocket-wt-b"
                rc2, res2 = q.cmd_add(
                    add_args(
                        title="[进行中][BitDance]双工作树对比只读分析",
                        dir=str(main_repo),
                        prompt=prompt_ambig,
                    )
                )
                self.assertEqual(rc2, 0, res2)
                self.assertNotIn("auto_promoted_worktree_dir", res2)
                job2 = q.read_json(q.job_file(root, "pending", res2["id"]))
                assert job2 is not None
                self.assertEqual(job2["dir"], q.norm_dir(str(main_repo)))

    def test_rename_close_tracker_bridges_robin_id_and_chatuuid_releasing_open_dirs(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state_dir = base / "state"
            cache_base = base / "GeminiCache"
            user0 = cache_base / "user0"
            user0.mkdir(parents=True)
            wt_dir = base / "EndlessInvok-wt-p0-rig-composite-fix"
            wt_dir.mkdir(parents=True)

            conn = sqlite3.connect(str(user0 / "ChatInfo2.store"))
            conn.execute(
                "CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL)"
            )
            conn.execute(
                "INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('81c5c94fbeef477d', 'c_09cfb88198542fe0', ?)",
                (time.time(),),
            )
            conn.commit()
            conn.close()

            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_CACHE_BASE": str(cache_base),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                },
            ):
                assert q.tracker is not None
                q.tracker.register_task_entry(
                    conversation_id="c_81c5c94fbeef477d",
                    title="[进行中][EndlessInvok]P0总装收口:268套件终验",
                    worktree=str(wt_dir),
                )
                cnt_before, dirs_before = q.open_task_worktrees()
                self.assertEqual(cnt_before, 1)
                self.assertIn(q.norm_dir(str(wt_dir)), dirs_before)

                rc_rn, res_rn = q.cmd_rename(
                    rename_args(
                        conversation_id="c_09cfb88198542fe0",
                        title="[已完成][EndlessInvok]P0总装收口:268套件终验",
                        close_tracker=True,
                        urgent=True,
                    )
                )
                self.assertEqual(rc_rn, 0, res_rn)

                def fake_rn_exec(job, pfile, opts):
                    return 0, json.dumps(
                        {
                            "status": "renamed",
                            "conversation_id": "c_81c5c94fbeef477d",
                            "title": job["title"],
                        }
                    )

                with mock.patch.object(q, "probe_gemini_running", return_value=True), \
                     mock.patch.object(q, "probe_screen_locked", return_value=False), \
                     mock.patch.object(q, "probe_idle_seconds", return_value=999.0), \
                     mock.patch.object(q, "probe_quota_available", return_value={"available": True}):
                    summary = q.drain(q.Options(use_guard=False, executor=fake_rn_exec, max_jobs=1))

                self.assertEqual(summary["processed"][0]["outcome"], "renamed")
                done_job = q.read_json(q.job_file(q.queue_root(), "done", res_rn["id"]))
                assert done_job is not None
                self.assertTrue(done_job["result"]["tracker_closed"], done_job)

                cnt_after, dirs_after = q.open_task_worktrees()
                self.assertEqual(cnt_after, 0)
                self.assertEqual(dirs_after, set())

                # Also verify reconcile_sidebar_titles recognizes the closed task across Robin <-> ChatUUID
                rec_res = q.reconcile_sidebar_titles(
                    q.queue_root(),
                    dry_run=True,
                    sidebar_rows=[
                        {
                            "conversation_id": "c_81c5c94fbeef477d",
                            "raw_label": "[进行中][EndlessInvok]P0总装收口:268套件终验",
                            "title": "[进行中][EndlessInvok]P0总装收口:268套件终验",
                        }
                    ],
                )
                self.assertTrue(rec_res["ok"], rec_res)
                self.assertEqual(rec_res["matched_candidates"], 1, rec_res)
                self.assertEqual(rec_res["candidates"][0]["reason"], "tracker_closed:已完成")

    def test_drain_blocks_on_cooldown_until_only_state_and_diag_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            state_dir = base / "state"
            logs_dir = base / "logs"
            proj_dir = base / "repo"
            state_dir.mkdir(parents=True)
            logs_dir.mkdir(parents=True)
            proj_dir.mkdir(parents=True)

            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_DIAG_LOGS_DIR": str(logs_dir),
                    "GEMINI_DISPATCH_QUEUE_QUIET": "1",
                },
            ):
                rc_add, res_add = q.cmd_add(add_args(dir=str(proj_dir), title="[进行中][Demo]限额拦截回归"))
                self.assertEqual(rc_add, 0, res_add)

                # Case 1: cooldown_until-only state written by gemini-allow must block dispatch
                (state_dir / "gemini-quota-state.json").write_text(
                    json.dumps(
                        {
                            "exhausted": True,
                            "source": "gemini_allow",
                            "reason": "over quota / modes disabled",
                            "marked_at": time.time(),
                            "cooldown_until": time.time() + 3600.0,
                        }
                    ),
                    encoding="utf-8",
                )
                with mock.patch.object(q, "probe_gemini_running", return_value=True), \
                     mock.patch.object(q, "probe_screen_locked", return_value=False), \
                     mock.patch.object(q, "probe_idle_seconds", return_value=999.0):
                    s1 = q.drain(q.Options(use_guard=False, executor=lambda *a: (0, "{}")))
                self.assertIn("quota_exhausted", s1["blocked_by"], s1)
                self.assertEqual(s1["processed"], [], s1)
                self.assertEqual(len(q.list_jobs(q.queue_root(), "pending")), 1)

                # Case 2: even with clear quota-state file, live diag log showing 7 modes disabled blocks dispatch
                (state_dir / "gemini-quota-state.json").write_text(
                    json.dumps({"exhausted": False, "cleared_at": 100.0}),
                    encoding="utf-8",
                )
                ts_prefix = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - 30.0))
                (logs_dir / "diagnostic20261225-100707-TEST.log").write_text(
                    f"{ts_prefix}.000 [main] [QuotaEnforcementServiceImpl.swift fetchModeFeatureQuota():826] CheckModeFeatureQuota:\n"
                    "    7 modes disabled,\n",
                    encoding="utf-8",
                )
                with mock.patch.object(q, "probe_gemini_running", return_value=True), \
                     mock.patch.object(q, "probe_screen_locked", return_value=False), \
                     mock.patch.object(q, "probe_idle_seconds", return_value=999.0):
                    s2 = q.drain(q.Options(use_guard=False, executor=lambda *a: (0, "{}")))
                self.assertIn("quota_exhausted", s2["blocked_by"], s2)
                self.assertEqual(s2["processed"], [], s2)

    def test_shared_monorepo_dirs_and_native_ax_idle_bypass(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            monorepo = Path(tmp) / "mono"
            isolated = Path(tmp) / "iso"
            state_dir.mkdir(parents=True, exist_ok=True)
            monorepo.mkdir(parents=True, exist_ok=True)
            isolated.mkdir(parents=True, exist_ok=True)
            (state_dir / "queue-config.json").write_text(
                json.dumps({"shared_monorepo_dirs": [str(monorepo)], "allow_cua_fallback": False}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}, clear=False):
                root = q.queue_root()
                q.ensure_dirs(root)
                mono_job = {"id": "q_mono", "kind": "dispatch", "dir": str(monorepo), "not_before": 0, "depends_on": []}
                iso_job = {"id": "q_iso", "kind": "dispatch", "dir": str(isolated), "not_before": 0, "depends_on": []}
                q.write_json_atomic(q.job_file(root, "pending", "q_mono"), mono_job)
                q.write_json_atomic(q.job_file(root, "pending", "q_iso"), iso_job)
                open_dirs = {q.norm_dir(str(monorepo)), q.norm_dir(str(isolated))}
                ready, skipped = q.eligible_jobs(root, q.Options(executor=lambda *a: (0, "{}")), open_dirs, allow_dispatch=True)
                self.assertEqual([j["id"] for j in ready], ["q_mono"])
                self.assertEqual(skipped.get("q_iso"), "worktree_busy")

                # Pure-background native-ax bypasses idle gate when executor is None; custom executor still enforces min_idle
                self.assertTrue(q._should_bypass_idle_gate_for_native_ax(q.Options(backend="auto", min_idle=3.0, executor=None)))
                self.assertTrue(q._should_bypass_idle_gate_for_native_ax(q.Options(backend="native-ax", min_idle=3.0, executor=None)))
                self.assertFalse(q._should_bypass_idle_gate_for_native_ax(q.Options(backend="cua", min_idle=3.0, executor=None)))
                self.assertFalse(q._should_bypass_idle_gate_for_native_ax(q.Options(backend="auto", min_idle=3.0, executor=lambda *a: (0, "{}"))))


    def test_cmd_add_nonblocking_during_slow_drain(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            proj_a = Path(tmp) / "proj_a"
            proj_b = Path(tmp) / "proj_b"
            state_dir.mkdir(parents=True, exist_ok=True)
            proj_a.mkdir(parents=True, exist_ok=True)
            proj_b.mkdir(parents=True, exist_ok=True)
            started = threading.Event()
            release = threading.Event()

            def slow_executor(*_args, **_kwargs):
                started.set()
                release.wait(timeout=3.0)
                return 0, json.dumps({"ok": True, "conversation_id": "conv-slow-1"})

            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}, clear=False), \
                 mock.patch.object(q, "probe_gemini_running", return_value=True), \
                 mock.patch.object(q, "probe_screen_locked", return_value=False), \
                 mock.patch.object(q, "probe_idle_seconds", return_value=999.0):
                rc1, resp1 = q.cmd_add(add_args(dir=str(proj_a), title="[进行中][P1]Slow Job", prompt="run slow"))
                self.assertEqual(rc1, 0, resp1)

                drain_res = {}
                def run_drain():
                    drain_res["out"] = q.drain(q.Options(use_guard=False, executor=slow_executor))

                th = threading.Thread(target=run_drain, daemon=True)
                th.start()
                self.assertTrue(started.wait(timeout=2.0), "slow executor did not start")

                t0 = time.monotonic()
                rc2, resp2 = q.cmd_add(add_args(dir=str(proj_b), title="[进行中][P2]Fast Enqueue", prompt="fast enqueue"))
                elapsed = time.monotonic() - t0
                release.set()
                th.join(timeout=5.0)

                self.assertEqual(rc2, 0, resp2)
                self.assertLess(elapsed, 0.5, f"cmd_add blocked during slow drain: {elapsed:.3f}s")
                self.assertTrue((q.queue_root() / "drain.lock").exists())

    def test_cmd_add_skips_mount_probe_when_native_ax_lock_busy(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            proj = Path(tmp) / "proj"
            state_dir.mkdir(parents=True, exist_ok=True)
            proj.mkdir(parents=True, exist_ok=True)
            lock_path = state_dir / "native-ax.lock"

            def slow_subproc(*_args, **_kwargs):
                time.sleep(2.0)
                raise AssertionError("should not invoke --authorized-folders when native-ax.lock is busy")

            with open(lock_path, "a+") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    with mock.patch.dict(
                        os.environ,
                        {"GEMINI_DISPATCH_STATE_DIR": str(state_dir), "GEMINI_DISPATCH_MOUNT_CHECK": "1"},
                        clear=False,
                    ), mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/bin/true"), \
                       mock.patch.object(q.subprocess, "run", side_effect=slow_subproc) as m_run:
                        t0 = time.monotonic()
                        rc, resp = q.cmd_add(add_args(dir=str(proj), title="[进行中][P3]Nonblock Mount", prompt="hello"))
                        elapsed = time.monotonic() - t0
                        self.assertEqual(rc, 0, resp)
                        self.assertLess(elapsed, 0.5, f"cmd_add blocked on mount probe: {elapsed:.3f}s")
                        m_run.assert_not_called()
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def test_reconcile_skips_already_blocked_terminal_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            root = state_dir / "dispatch-queue"
            q.ensure_dirs(root)
            ledger_path = state_dir / "gemini-dispatched-tasks.json"
            ledger_path.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "c_blk1",
                                "conversation_id": "c_blk1",
                                "title": "[进行中][Review][BitDance]W94J",
                                "status": "阻塞",
                                "closed": True,
                                "updated_at": 100.0,
                            },
                            {
                                "id": "c_blk2",
                                "conversation_id": "c_blk2",
                                "title": "[进行中][Review][BitDance]W94H",
                                "status": "阻塞",
                                "closed": True,
                                "updated_at": 100.0,
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rows = [
                {
                    "conversation_id": "c_blk1",
                    "raw_label": "[阻塞][Review][BitDance]W94J (R3)",
                    "title": "[阻塞][Review][BitDance]W94J (R3)",
                },
                {
                    "conversation_id": "c_blk2",
                    "raw_label": "[进行中][Review][BitDance]W94H",
                    "title": "[进行中][Review][BitDance]W94H",
                },
            ]
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}, clear=False):
                res = q.reconcile_sidebar_titles(root, dry_run=False, sidebar_rows=rows)
            self.assertTrue(res["ok"], res)
            cids = [c["conversation_id"] for c in res["candidates"]]
            self.assertNotIn("c_blk1", cids)
            self.assertIn("c_blk2", cids)

    def test_drain_rename_delete_ignores_self_chatstore_mtime_while_dispatch_yields(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            root = state_dir / "dispatch-queue"
            repo = Path(tmp) / "repo"
            q.ensure_dirs(root)
            repo.mkdir(parents=True, exist_ok=True)
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}, clear=False):
                for cid in ("c_d1", "c_d2"):
                    rc, _ = q.cmd_delete(
                        q.build_parser().parse_args(["delete", "--conversation-id", cid, "--allow-untagged"])
                    )
                    self.assertEqual(rc, 0)

                mtime_state = {"t": 1000.0}

                def fake_mtime():
                    return mtime_state["t"]

                def fake_run(job, opts):
                    mtime_state["t"] += 1.0
                    if q.job_kind(job) == "delete":
                        return 0, json.dumps({"ok": True, "status": "deleted", "deleted_count": 1})
                    return 0, json.dumps({"status": "dispatched", "conversation_id": "c_new_disp", "title": "[进行中][Demo]Dispatch"})

                gates_ok = {"blocked_by": [], "dispatch_blocked_by": [], "open_dirs": set(), "open_tasks": 0, "max_open": 16, "details": {}}
                opts = q.Options(max_jobs=10, min_idle=0, use_guard=True, backend="native-ax")
                with mock.patch.object(q, "evaluate_global_gates", return_value=gates_ok), \
                     mock.patch.object(q, "_latest_chatstore_mtime", side_effect=fake_mtime), \
                     mock.patch.object(q, "native_ax_delete_executor", side_effect=lambda j, o: fake_run(j, o)), \
                     mock.patch.object(q, "guard") as m_guard:
                    m_guard.cmd_begin.return_value = {"ok": True, "blocked_by_quota": False}
                    m_guard.get_paths.return_value = {"lock_file": state_dir / "g.lock", "queue_file": state_dir / "q.json", "stop_file": state_dir / "STOP"}
                    m_guard.load_state.return_value = {"tasks": []}
                    m_guard.is_guard_owned_stop_file.return_value = False
                    summary = q.drain(opts)
                self.assertEqual(len(summary["processed"]), 2)
                self.assertFalse(summary.get("yielded_for_gemini_allow", False))

                # Dispatch job MUST still yield when ChatStore mtime advances during execution
                rc_d, _ = q.cmd_add(add_args(dir=str(repo), title="[进行中][Demo]DispYield", prompt="go"))
                self.assertEqual(rc_d, 0)
                with mock.patch.object(q, "evaluate_global_gates", return_value=gates_ok), \
                     mock.patch.object(q, "_latest_chatstore_mtime", side_effect=fake_mtime), \
                     mock.patch.object(q, "native_ax_dispatch_executor", side_effect=lambda j, p, o: fake_run(j, o)), \
                     mock.patch.object(q, "resolve_gemini_allow_bin", return_value="/usr/local/bin/gemini-allow"), \
                     mock.patch.object(q, "guard") as m_guard:
                    m_guard.cmd_begin.return_value = {"ok": True, "blocked_by_quota": False}
                    m_guard.get_paths.return_value = {"lock_file": state_dir / "g.lock", "queue_file": state_dir / "q.json", "stop_file": state_dir / "STOP"}
                    m_guard.load_state.return_value = {"tasks": []}
                    m_guard.is_guard_owned_stop_file.return_value = False
                    summary_d = q.drain(opts)
                self.assertTrue(summary_d.get("yielded_for_gemini_allow", False))

    def test_rotate_launchd_stdout_log_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "gemini-dispatch-queue.stdout.log"
            p.write_text("small", encoding="utf-8")
            self.assertFalse(q._rotate_launchd_stdout_log(log_path=p, max_bytes=100))
            self.assertEqual(p.read_text(encoding="utf-8"), "small")

            payload = "A" * 250
            p.write_text(payload, encoding="utf-8")
            self.assertTrue(q._rotate_launchd_stdout_log(log_path=p, max_bytes=100))
            bak = p.with_name(p.name + ".1")
            self.assertTrue(bak.exists())
            self.assertEqual(bak.read_text(encoding="utf-8"), payload)
            self.assertEqual(p.stat().st_size, 0)

    def test_should_yield_delete_batch_time_slice_and_real_chatstore_schema(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "queue"
            root.mkdir()
            cache_base = tmp_path / "cache"
            user2 = cache_base / "user2"
            user2.mkdir(parents=True)
            db_path = user2 / "ChatInfo2.store"

            opts = q.Options(max_jobs=5, min_idle=0, use_guard=False, backend="native-ax")
            # 1) Time-slice guard yields around max_hold even when no higher-priority jobs exist
            with mock.patch.dict(os.environ, {"GEMINI_DELETE_BATCH_MAX_HOLD_SEC": "5.0", "GEMINI_CACHE_BASE": str(cache_base)}), \
                 mock.patch.object(q, "evaluate_global_gates", return_value={"hard_blocked_by": [], "dispatch_blocked_by": [], "open_dirs": []}), \
                 mock.patch.object(q, "eligible_jobs", return_value=([], {})):
                reason_ts = q._should_yield_delete_batch(root, opts, time.time() - 6.5)
                self.assertTrue(reason_ts.startswith("delete_batch_time_slice("), reason_ts)

            # 2) ZCHATMESSAGESTOREDMODEL user short turn -> p0_remote_reconnect_short_turn_detected
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE ZCHATMESSAGESTOREDMODEL (Z_PK INTEGER PRIMARY KEY, ZISUSERTURN INTEGER, ZBYTESIZE INTEGER, ZCREATEDTIME REAL)"
            )
            now_cd = time.time() - 978307200.0
            conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES (1, 1, 24, ?)", (now_cd,))
            conn.commit()
            conn.close()

            with mock.patch.dict(os.environ, {"GEMINI_DELETE_BATCH_MAX_HOLD_SEC": "60.0", "GEMINI_CACHE_BASE": str(cache_base)}), \
                 mock.patch.object(q, "evaluate_global_gates", return_value={"hard_blocked_by": [], "dispatch_blocked_by": [], "open_dirs": []}), \
                 mock.patch.object(q, "eligible_jobs", return_value=([], {})):
                reason_user = q._should_yield_delete_batch(root, opts, time.time() - 1.0)
                self.assertEqual(reason_user, "p0_remote_reconnect_short_turn_detected")

            # 3) Fresh assistant reconnect/short turn -> p0_assistant_reconnect_turn_detected
            conn = sqlite3.connect(str(db_path))
            conn.execute("DELETE FROM ZCHATMESSAGESTOREDMODEL")
            conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES (2, 0, 600, ?)", (now_cd,))
            conn.commit()
            conn.close()

            with mock.patch.dict(os.environ, {"GEMINI_DELETE_BATCH_MAX_HOLD_SEC": "60.0", "GEMINI_CACHE_BASE": str(cache_base)}), \
                 mock.patch.object(q, "evaluate_global_gates", return_value={"hard_blocked_by": [], "dispatch_blocked_by": [], "open_dirs": []}), \
                 mock.patch.object(q, "eligible_jobs", return_value=([], {})):
                reason_assist = q._should_yield_delete_batch(root, opts, time.time() - 1.0)
                self.assertEqual(reason_assist, "p0_assistant_reconnect_turn_detected")

    def test_delete_yield_decrements_max_delete_and_uses_breathing_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}):
                q.ensure_dirs(q.queue_root())
                rc_del, res_del = q.cmd_delete(
                    argparse.Namespace(
                        conversation_id="",
                        match_title="",
                        prefixes=["[已完成]"],
                        max_delete=4,
                        allow_global_prefix=True,
                        allow_untagged=False,
                        allow_retire_mgmt=False,
                        close_tracker=False,
                        summary="",
                        owner="",
                        priority=-100,
                        delay_sec=0,
                        urgent=False,
                        depends_on=[],
                        dedupe_key="",
                        max_attempts=5,
                        force=True,
                    )
                )
                self.assertEqual(rc_del, 0, res_del)
                root = q.queue_root()
                jid = res_del["id"]
                pending_path = q.job_file(root, "pending", jid)
                self.assertTrue(pending_path.exists())
                pending_job = json.loads(pending_path.read_text(encoding="utf-8"))

                opts = q.Options(max_jobs=5, min_idle=0, use_guard=False, backend="native-ax")
                t_before = time.time()
                slice1_out = json.dumps(
                    {
                        "status": "yielded",
                        "deleted_count": 2,
                        "deleted": [
                            {"conversation_id": "c_s1_1", "title": "[已完成][A]1"},
                            {"conversation_id": "c_s1_2", "title": "[已完成][A]2"},
                        ],
                        "detail": "delete_batch_time_slice(18.2s)",
                    }
                )
                with mock.patch.object(q, "native_ax_delete_executor", return_value=(0, slice1_out)):
                    r1 = q.run_delete_job(root, pending_job, opts)
                self.assertEqual(r1["outcome"], "yielded")
                self.assertEqual(r1["deleted_count"], 2)

                requeued = json.loads(q.job_file(root, "pending", jid).read_text(encoding="utf-8"))
                self.assertEqual(requeued["max_delete"], 2)
                self.assertEqual(requeued["batch_deleted_total"], 2)
                self.assertGreaterEqual(requeued["not_before"], t_before + 10.0)

                # Slice 2 yields 2 more rows, reaching remaining max_delete == 0 -> done with cumulative count 4
                slice2_out = json.dumps(
                    {
                        "status": "yielded",
                        "deleted_count": 2,
                        "deleted": [
                            {"conversation_id": "c_s2_1", "title": "[已完成][A]3"},
                            {"conversation_id": "c_s2_2", "title": "[已完成][A]4"},
                        ],
                        "detail": "delete_batch_time_slice(18.5s)",
                    }
                )
                with mock.patch.object(q, "native_ax_delete_executor", return_value=(0, slice2_out)):
                    r2 = q.run_delete_job(root, requeued, opts)
                self.assertEqual(r2["outcome"], "deleted")
                self.assertEqual(r2["deleted_count"], 4)
                done_path = q.job_file(root, "done", jid)
                self.assertTrue(done_path.exists())
                done_job = json.loads(done_path.read_text(encoding="utf-8"))
                self.assertIsNotNone(done_job)
                self.assertEqual(done_job["batch_deleted_total"], 4)
                self.assertEqual(done_job["result"]["deleted_count"], 4)

    def test_native_ax_batch_delete_sweeps_sidebar_scroll_positions(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}):
                q.ensure_dirs(q.queue_root())
                current_pos = {"val": 0.0}
                scroll_calls: list[str] = []
                deleted_cids: list[str] = []
                remaining = {
                    0.0: [
                        {"conversation_id": "c_mgmt", "raw_label": "[管理] Main", "title": "[管理] Main"},
                        {"conversation_id": "c_act", "raw_label": "[进行中][Proj]Active", "title": "[进行中][Proj]Active"},
                    ],
                    0.36: [
                        {"conversation_id": "c_deep1", "raw_label": "[已完成][Proj]Deep1", "title": "[已完成][Proj]Deep1"},
                        {"conversation_id": "c_blk", "raw_label": "[阻塞][Proj]Blocked", "title": "[阻塞][Proj]Blocked"},
                    ],
                    0.72: [
                        {"conversation_id": "c_deep2", "raw_label": "[已废弃][Proj]Deep2", "title": "[已废弃][Proj]Deep2"},
                    ],
                }

                def fake_allow_json(args, timeout_s=60.0):
                    if args and args[0] == "--list-sidebar":
                        return 0, {"ok": True, "rows": list(remaining.get(round(current_pos["val"], 2), []))}, ""
                    if args[:1] == ["--sidebar-scroll"] and len(args) >= 2:
                        if args[1] == "read":
                            return 0, {"ok": True, "pos": current_pos["val"]}, ""
                        scroll_calls.append(args[1])
                        current_pos["val"] = float(args[1])
                        return 0, {"ok": True, "pos": current_pos["val"]}, ""
                    if args and args[0] == "--ax-delete":
                        cid = args[args.index("--conv-id") + 1]
                        deleted_cids.append(cid)
                        pos_k = round(current_pos["val"], 2)
                        remaining[pos_k] = [r for r in remaining.get(pos_k, []) if r["conversation_id"] != cid]
                        return 0, {"ok": True, "conversation_id": cid}, ""
                    return 1, {"ok": False}, ""

                dl_job = {
                    "id": "q_del_sweep",
                    "kind": "delete",
                    "prefixes": ["[已完成]", "[已废弃]"],
                    "max_delete": 50,
                }
                with mock.patch.object(q, "_run_gemini_allow_json", side_effect=fake_allow_json), \
                     mock.patch.object(q, "_run_gemini_allow_with_focus_policy", side_effect=lambda a, j, timeout_s=45.0: (*fake_allow_json(a, timeout_s), False)), \
                     mock.patch.object(q, "_should_yield_delete_batch", return_value=""):
                    rc, payload = q.native_ax_delete_executor(dl_job, q.Options(use_guard=False, backend="native-ax"))
                self.assertEqual(rc, 0, payload)
                res = json.loads(payload)
                self.assertEqual(res["status"], "deleted")
                self.assertEqual(res["deleted_count"], 2)
                self.assertEqual(deleted_cids, ["c_deep1", "c_deep2"])
                self.assertEqual(current_pos["val"], 0.0)
                self.assertIn("0.36", scroll_calls)
                self.assertIn("0.72", scroll_calls)

    def test_mgmt_relay_trigger_and_commit_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            relay_root = tmp_path / "mgmt_relay"
            work_dir = tmp_path / "home_ws"
            work_dir.mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_MGMT_RELAY_ROOT": str(relay_root),
                },
            ):
                q.ensure_dirs(q.queue_root())
                slug = q._mgmt_relay_slug("[管理] BitDance")
                self.assertEqual(slug, "bitdance")
                slug_zh = q._mgmt_relay_slug("[管理] Dota 2 饰品上架指南")
                self.assertTrue(slug_zh.startswith("dota-2-"))

                # Non-[管理] title must be refused
                rc_bad, res_bad = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="trigger",
                        conv_id="c_nonmgmt",
                        title="[进行中][BitDance] 测试",
                        slug="",
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                        source="cli",
                    )
                )
                self.assertEqual(rc_bad, 2, res_bad)

                # Stage-1 trigger enqueues a send job
                rc_t1, res_t1 = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="trigger",
                        conv_id="c_mgmt_gen1",
                        title="[管理] BitDance",
                        slug="",
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                        source="swiftbar",
                    )
                )
                self.assertEqual(rc_t1, 0, res_t1)
                self.assertFalse(res_t1["duplicate"])
                root = q.queue_root()
                send_job = json.loads(q.job_file(root, "pending", res_t1["id"]).read_text(encoding="utf-8"))
                self.assertEqual(send_job["kind"], "send")
                self.assertEqual(send_job["conversation_id"], "c_mgmt_gen1")
                self.assertIn("mgmt-relay commit", send_job["prompt"])
                self.assertIn("schedules.json", send_job["prompt"])
                self.assertIn("system:scheduled-actions", send_job["prompt"])
                self.assertIn("严禁在 Stage-1 删除", send_job["prompt"])

                # Same-window dedupe prevents duplicate sends
                rc_dup, res_dup = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="trigger",
                        conv_id="c_mgmt_gen1",
                        title="[管理] BitDance",
                        slug="",
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                        source="chat",
                    )
                )
                self.assertEqual(rc_dup, 0)
                self.assertTrue(res_dup["duplicate"])

                # Stage-2 commit fails if handoff.md missing/too short
                rc_miss, res_miss = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="commit",
                        conv_id="c_mgmt_gen1",
                        title="[管理] BitDance",
                        slug=slug,
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                    )
                )
                self.assertEqual(rc_miss, 2, res_miss)

                relay_dir = relay_root / slug
                (relay_dir / "base_contract.md").write_text("# BitDance 铁律\n- 仅主控协调与验收\n", encoding="utf-8")
                (relay_dir / "handoff.md").write_text(
                    "# 现场快照\n" + ("当前有 W100E 在途与 OTA 打包状态，" * 6),
                    encoding="utf-8",
                )

                # Hard gate: commit MUST fail if schedules.json is missing
                rc_nosched, res_nosched = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="commit",
                        conv_id="c_mgmt_gen1",
                        title="[管理] BitDance",
                        slug=slug,
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                    )
                )
                self.assertEqual(rc_nosched, 2, res_nosched)
                self.assertIn("schedules.json not found", res_nosched["error"])

                # Hard gate: commit MUST fail if checked != True or query is empty
                sched_file = relay_dir / "schedules.json"
                sched_file.write_text(json.dumps({"checked": False, "schedules": []}), encoding="utf-8")
                rc_uncheck, res_uncheck = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="commit",
                        conv_id="c_mgmt_gen1",
                        title="[管理] BitDance",
                        slug=slug,
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                    )
                )
                self.assertEqual(rc_uncheck, 2, res_uncheck)
                self.assertIn("checked", res_uncheck["error"])

                sched_file.write_text(
                    json.dumps({"checked": True, "schedules": [{"id": "s1", "title": "巡检", "query": "  "}]}),
                    encoding="utf-8",
                )
                rc_emptyq, res_emptyq = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="commit",
                        conv_id="c_mgmt_gen1",
                        title="[管理] BitDance",
                        slug=slug,
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                    )
                )
                self.assertEqual(rc_emptyq, 2, res_emptyq)
                self.assertIn("query", res_emptyq["error"])

                # Realistic exported schedule payload (paused on source Gen 1)
                sched_payload = {
                    "checked": True,
                    "source_conv_id": "c_mgmt_gen1",
                    "source_generation": 1,
                    "schedules": [
                        {
                            "id": "sched_old_1",
                            "title": "巡检推进 BitDance 自动循环优化",
                            "type": "time_based",
                            "cron": "25 * * * *",
                            "trigger_description": "每小时 25 分左右执行",
                            "condition": "过去 1 小时是否有新提交或完成波次？",
                            "query": "只读巡检在途任务与 CI 状态，并推进下一波闭环。",
                            "timezone": "Asia/Shanghai",
                            "paused_on_source": True,
                        }
                    ],
                }
                sched_file.write_text(json.dumps(sched_payload, ensure_ascii=False, indent=2), encoding="utf-8")

                # Gen 1 commit: retire Gen 1 with keep_history=1 (no delete yet) + spawn Gen 2 with Priority #0 schedule migration
                rc_c1, res_c1 = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="commit",
                        conv_id="c_mgmt_gen1",
                        title="[管理] BitDance",
                        slug=slug,
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                    )
                )
                self.assertEqual(rc_c1, 0, res_c1)
                self.assertEqual(res_c1["generation_from"], 1)
                self.assertEqual(res_c1["generation_to"], 2)
                self.assertEqual(res_c1["archived_title"], "[已完成][管理归档] BitDance (Gen 1)")
                self.assertEqual(res_c1["delete_job_ids"], [])
                self.assertEqual(res_c1["schedules_count"], 1)
                self.assertFalse(res_c1["schedules_migrated"])
                self.assertTrue((relay_dir / "schedules.gen1.json").is_file())

                rn1 = json.loads(q.job_file(root, "pending", res_c1["rename_job_id"]).read_text(encoding="utf-8"))
                self.assertEqual(rn1["kind"], "rename")
                self.assertTrue(rn1["allow_retire_mgmt"])
                self.assertEqual(rn1["pin_action"], "unpin")

                nx1 = json.loads(q.job_file(root, "pending", res_c1["next_job_id"]).read_text(encoding="utf-8"))
                self.assertEqual(nx1["kind"], "dispatch")
                self.assertEqual(nx1["title"], "[管理] BitDance")
                self.assertTrue(nx1["allow_mgmt_title"])
                self.assertTrue(nx1["pin_after_dispatch"])
                self.assertEqual(nx1.get("model", ""), "")
                self.assertIn("Gen 2", nx1["prompt"])
                self.assertIn("## 零、定时任务迁移", nx1["prompt"])
                self.assertIn("25 * * * *", nx1["prompt"])
                self.assertIn("过去 1 小时是否有新提交或完成波次？", nx1["prompt"])
                self.assertIn("只读巡检在途任务与 CI 状态，并推进下一波闭环。", nx1["prompt"])
                self.assertIn("mark-schedules-migrated", nx1["prompt"])

                with mock.patch.object(
                    q,
                    "_load_mgmt_sessions_raw",
                    return_value=[{"conversation_id": "c_mgmt_gen2", "title": "[管理] BitDance", "max_idx": 12}],
                ), mock.patch.object(q, "_read_mgmt_chatstore_stats", return_value={}):
                    rc_ls, res_ls = q.cmd_mgmt_relay(argparse.Namespace(mgmt_action="list", no_ui=True))
                self.assertEqual(rc_ls, 0, res_ls)
                self.assertEqual(res_ls["sessions"][0]["schedules_count"], 1)
                self.assertFalse(res_ls["sessions"][0]["schedules_migrated"])

                # Receipt after Gen 2 recreates sched_new_2 and deletes sched_old_1
                rc_mk, res_mk = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="mark-schedules-migrated",
                        slug=slug,
                        title="",
                        conv_id="c_mgmt_gen2",
                        generation=2,
                        mapping=["sched_old_1=sched_new_2"],
                    )
                )
                self.assertEqual(rc_mk, 0, res_mk)
                self.assertTrue(res_mk["schedules_migrated"])
                self.assertEqual(res_mk["schedules_mapping"], {"sched_old_1": "sched_new_2"})
                st_after_mk = json.loads((relay_dir / "state.json").read_text(encoding="utf-8"))
                self.assertTrue(st_after_mk["schedules_migrated"])
                self.assertEqual(st_after_mk["schedules_mapping"], {"sched_old_1": "sched_new_2"})
                sched_after_mk = json.loads(sched_file.read_text(encoding="utf-8"))
                self.assertEqual(sched_after_mk["id_mapping"], {"sched_old_1": "sched_new_2"})

                # Gen 2 commit with 0 bound schedules + keep_history=1 auto-prunes Gen 1 archived conversation
                sched_file.write_text(
                    json.dumps({"checked": True, "source_conv_id": "c_mgmt_gen2", "source_generation": 2, "schedules": []}),
                    encoding="utf-8",
                )
                rc_c2, res_c2 = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="commit",
                        conv_id="c_mgmt_gen2",
                        title="[管理] BitDance",
                        slug=slug,
                        dir=str(work_dir),
                        model="",
                        keep_history=1,
                        delay_sec=15.0,
                    )
                )
                self.assertEqual(rc_c2, 0, res_c2)
                self.assertEqual(res_c2["generation_from"], 2)
                self.assertEqual(res_c2["generation_to"], 3)
                self.assertEqual(res_c2["schedules_count"], 0)
                self.assertTrue(res_c2["schedules_migrated"])
                self.assertEqual(len(res_c2["delete_job_ids"]), 1)
                dl1 = json.loads(q.job_file(root, "pending", res_c2["delete_job_ids"][0]).read_text(encoding="utf-8"))
                self.assertEqual(dl1["kind"], "delete")
                self.assertEqual(dl1["conversation_id"], "c_mgmt_gen1")
                nx2 = json.loads(q.job_file(root, "pending", res_c2["next_job_id"]).read_text(encoding="utf-8"))
                self.assertNotIn("## 零、定时任务迁移", nx2["prompt"])
                self.assertIn("当前绑定定时任务为 `0` 条", nx2["prompt"])

    def test_mgmt_relay_dispatch_bypasses_open_cap_and_worktree_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            relay_root = tmp_path / "mgmt_relay"
            home_ws = tmp_path / "home_ws"
            home_ws.mkdir()
            with mock.patch.dict(
                os.environ,
                {
                    "GEMINI_DISPATCH_STATE_DIR": str(state_dir),
                    "GEMINI_MGMT_RELAY_ROOT": str(relay_root),
                },
            ):
                q.ensure_dirs(q.queue_root())
                relay_dir = relay_root / "bitdance"
                relay_dir.mkdir(parents=True)
                (relay_dir / "handoff.md").write_text("x" * 120, encoding="utf-8")
                rc_c, res_c = q.cmd_mgmt_relay(
                    argparse.Namespace(
                        mgmt_action="commit",
                        conv_id="c_mgmt_old",
                        title="[管理] BitDance",
                        slug="bitdance",
                        dir=str(home_ws),
                        model="",
                        keep_history=1,
                        delay_sec=10.0,
                        allow_missing_schedules=True,
                    )
                )
                self.assertEqual(rc_c, 0, res_c)
                root = q.queue_root()
                # Mark rename as done & remove not_before so dispatch job is immediately inspectable
                rn_path = q.job_file(root, "pending", res_c["rename_job_id"])
                rn_job = json.loads(rn_path.read_text(encoding="utf-8"))
                with q.queue_lock(root):
                    q.move_job(root, rn_job, "pending", "done")
                nx_path = q.job_file(root, "pending", res_c["next_job_id"])
                nx_job = json.loads(nx_path.read_text(encoding="utf-8"))
                nx_job["not_before"] = 0
                nx_path.write_text(json.dumps(nx_job), encoding="utf-8")

                opts = q.Options(max_open=1, min_idle=0, use_guard=False, backend="native-ax")
                open_dirs = {q.norm_dir(str(home_ws))}
                # When open_cap blocks normal workers (allow_dispatch=False) and home_ws is busy, allow_mgmt_dispatch=True still admits mgmt relay
                ready, skipped = q.eligible_jobs(root, opts, open_dirs, allow_dispatch=False, allow_mgmt_dispatch=True)
                self.assertEqual([j["id"] for j in ready], [res_c["next_job_id"]], skipped)
                # When quota gate also blocks (allow_mgmt_dispatch=False), it MUST remain gated
                ready_q, skipped_q = q.eligible_jobs(root, opts, open_dirs, allow_dispatch=False, allow_mgmt_dispatch=False)
                self.assertEqual(ready_q, [])
                self.assertEqual(skipped_q.get(res_c["next_job_id"]), "dispatch_gated")

    def test_send_job_handles_streaming_and_user_draft_deferral(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"GEMINI_DISPATCH_STATE_DIR": str(state_dir)}):
                q.ensure_dirs(q.queue_root())
                root = q.queue_root()
                jid = "q_send_test_1"
                job = {
                    "version": 1,
                    "kind": "send",
                    "id": jid,
                    "created_at": time.time(),
                    "priority": 92,
                    "urgent": True,
                    "title": "mgmt-relay:[管理] Demo",
                    "conversation_id": "c_demo",
                    "match_title": "[管理] Demo",
                    "prompt": "handoff test",
                    "dir": "",
                    "owner": "test",
                    "depends_on": [],
                    "attempts": 0,
                    "max_attempts": 3,
                    "not_before": 0,
                    "history": [],
                }
                q.write_json_atomic(q.job_file(root, "pending", jid), job)
                opts = q.Options(max_jobs=5, min_idle=0, use_guard=False, backend="native-ax")

                # 1) conversation_streaming -> deferred without burning attempts
                r_stream = q.run_send_job(
                    root,
                    job,
                    q.Options(
                        max_jobs=5,
                        min_idle=0,
                        use_guard=False,
                        executor=lambda j, p, o: (1, json.dumps({"status": "busy_streaming", "code": "conversation_streaming", "detail": "streaming"})),
                    ),
                )
                self.assertEqual(r_stream["outcome"], "busy_streaming")
                p1 = json.loads(q.job_file(root, "pending", jid).read_text(encoding="utf-8"))
                self.assertEqual(p1["attempts"], 0)
                self.assertGreater(p1["not_before"], time.time() + 10.0)

                # 2) sent -> done/
                p1["not_before"] = 0
                q.write_json_atomic(q.job_file(root, "pending", jid), p1)
                r_ok = q.run_send_job(
                    root,
                    p1,
                    q.Options(
                        max_jobs=5,
                        min_idle=0,
                        use_guard=False,
                        executor=lambda j, p, o: (0, json.dumps({"status": "sent", "conversation_id": "c_demo", "title": "[管理] Demo"})),
                    ),
                )
                self.assertEqual(r_ok["outcome"], "sent")
                self.assertTrue(q.job_file(root, "done", jid).exists())


if __name__ == "__main__":
    unittest.main()


