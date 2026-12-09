#!/usr/bin/env python3
"""Unit tests for ios-crash-bridge (309 Crash, 298 Jetsam, UUID atos, queue E2E)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Sequence, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from bridge_daemon import ensure_bridge_layout, process_pending_requests
from device_puller import PullResult
from ips_parser import matches_filter, parse_ips_text
from renderer import render_summary_markdown
from symbolicator import UUIDSymbolicator


def _make_crash_309(timestamp_str: str, uuid_str: str = "AABBCCDD-1122-3344-5566-77889900AABB") -> str:
    header = {
        "app_name": "TypewriterKeyboardExtension",
        "timestamp": timestamp_str,
        "app_version": "1.2.3",
        "bug_type": "309",
        "os_version": "iPhone OS 18.2 (22C152)",
        "bundleID": "com.codeeagle.TypewriterKeyboard.Extension",
        "incident_id": "INC-309-TEST",
    }
    body = {
        "procName": "TypewriterKeyboardExtension",
        "captureTime": timestamp_str,
        "modelCode": "iPhone16,2",
        "osVersion": {"train": "iPhone OS 18.2", "build": "22C152"},
        "bundleInfo": {
            "CFBundleIdentifier": "com.codeeagle.TypewriterKeyboard.Extension",
            "CFBundleShortVersionString": "1.2.3",
        },
        "exception": {
            "type": "EXC_CRASH",
            "signal": "SIGABRT",
            "subtype": "0x0",
        },
        "termination": {
            "namespace": "SIGNAL",
            "code": 6,
            "indicator": "Abort trap: 6",
            "byProc": "exc handler",
        },
        "asi": {
            "Metal": [
                "MTLDebugRenderCommandEncoder: failed assertion `setVertexBytes:length:atIndex: length (8192) must be <= 4096'"
            ],
            "libswiftCore.dylib": [
                "TypewriterRenderer.swift:142: Fatal error: Unexpectedly found nil while unwrapping an Optional value"
            ],
        },
        "faultingThread": 0,
        "threads": [
            {
                "triggered": True,
                "name": "com.apple.main-thread",
                "frames": [
                    {"imageIndex": 0, "imageOffset": 0x1040},
                    {"imageIndex": 0, "imageOffset": 0x2080},
                    {"imageIndex": 1, "imageOffset": 0x500, "symbol": "abort", "symbolLocation": 168},
                ],
            }
        ],
        "usedImages": [
            {
                "base": 0x104000000,
                "size": 0x100000,
                "uuid": uuid_str,
                "name": "TypewriterKeyboardExtension",
                "path": "/private/var/containers/Bundle/Application/X/TypewriterKeyboardExtension",
                "arch": "arm64",
            },
            {
                "base": 0x1A0000000,
                "size": 0x80000,
                "uuid": "11111111-2222-3333-4444-555555555555",
                "name": "libsystem_c.dylib",
                "path": "/usr/lib/system/libsystem_c.dylib",
                "arch": "arm64e",
            },
        ],
    }
    return json.dumps(header) + "\n" + json.dumps(body, indent=2)


def _make_jetsam_298(timestamp_str: str) -> str:
    header = {
        "bug_type": "298",
        "timestamp": timestamp_str,
        "os_version": "iPhone OS 18.2 (22C152)",
    }
    body = {
        "captureTime": timestamp_str,
        "modelCode": "iPhone16,2",
        "osVersion": {"train": "iPhone OS 18.2", "build": "22C152"},
        "pageSize": 16384,
        "largestProcess": "TypewriterKeyboardExtension",
        "processes": [
            {
                "name": "TypewriterKeyboardExtension",
                "pid": 4123,
                "uuid": "AABBCCDD-1122-3344-5566-77889900AABB",
                "rpages": 1792,      # 1792 * 16384 = 28.0 MB (>25MB limit)
                "rpages_max": 1920,  # 30.0 MB
                "reason": "per-process-limit",
                "states": ["frontmost", "active"],
            },
            {
                "name": "SpringBoard",
                "pid": 52,
                "rpages": 4096,
                "states": ["daemon"],
            },
        ],
    }
    return json.dumps(header) + "\n" + json.dumps(body, indent=2)


class TestIOSCrashBridge(unittest.TestCase):
    def test_parse_crash_309_and_jetsam_298_and_filters(self) -> None:
        now = datetime.now(timezone.utc)
        recent_str = now.strftime("%Y-%m-%d %H:%M:%S.00 +0000")
        old_str = (now - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S.00 +0000")

        crash = parse_ips_text(_make_crash_309(recent_str), "Typewriter-recent.ips")
        self.assertEqual(crash.bug_type, "309")
        self.assertEqual(crash.proc_name, "TypewriterKeyboardExtension")
        self.assertEqual(crash.exception.get("signal"), "SIGABRT")
        self.assertIn("Metal", crash.asi)
        self.assertEqual(len(crash.frames), 3)
        self.assertEqual(crash.frames[0].address, 0x104001040)
        self.assertTrue(matches_filter(crash, process_filter="Typewriter", since_hours=24, now_utc=now))
        self.assertFalse(matches_filter(crash, process_filter="BitDance", since_hours=24, now_utc=now))

        old_crash = parse_ips_text(_make_crash_309(old_str), "Typewriter-old.ips")
        self.assertFalse(matches_filter(old_crash, process_filter="Typewriter", since_hours=24, now_utc=now))

        jetsam = parse_ips_text(_make_jetsam_298(recent_str), "JetsamEvent-2026-12-09.ips")
        self.assertEqual(jetsam.bug_type, "298")
        self.assertTrue(matches_filter(jetsam, process_filter="Typewriter", since_hours=24, now_utc=now))
        twk = [p for p in jetsam.jetsam_processes if p.name == "TypewriterKeyboardExtension"][0]
        self.assertEqual(twk.reason, "per-process-limit")
        self.assertAlmostEqual(twk.memory_mb, 28.0, places=2)
        self.assertAlmostEqual(twk.peak_mb, 30.0, places=2)
        self.assertTrue(twk.exceeds_extension_limit)

    def test_uuid_strict_symbolicator_matches_and_rejects_mismatch(self) -> None:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.00 +0000")
        matching_uuid = "AABBCCDD-1122-3344-5566-77889900AABB"
        wrong_uuid = "DEADBEEF-0000-0000-0000-000000000000"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dwarf_good = root / "Good.dSYM" / "Contents" / "Resources" / "DWARF" / "TypewriterKeyboardExtension"
            dwarf_good.parent.mkdir(parents=True, exist_ok=True)
            dwarf_good.write_bytes(b"fake-macho-good")

            dwarf_bad = root / "Bad.dSYM" / "Contents" / "Resources" / "DWARF" / "TypewriterKeyboardExtension"
            dwarf_bad.parent.mkdir(parents=True, exist_ok=True)
            dwarf_bad.write_bytes(b"fake-macho-bad")

            atos_calls: List[List[str]] = []

            def fake_run(cmd: Sequence[str]) -> Tuple[int, str, str]:
                cmd_list = list(cmd)
                if cmd_list[0] == "dwarfdump":
                    target = cmd_list[-1]
                    if "Good.dSYM" in target:
                        return 0, f"UUID: {matching_uuid} (arm64) {target}\n", ""
                    return 0, f"UUID: {wrong_uuid} (arm64) {target}\n", ""
                if cmd_list[0] == "xcrun" and cmd_list[1] == "atos":
                    atos_calls.append(cmd_list)
                    return (
                        0,
                        "TypewriterRenderer.drawFrame() (in TypewriterKeyboardExtension) (TypewriterRenderer.swift:142)\n"
                        "KeyboardViewController.viewDidLoad() (in TypewriterKeyboardExtension) (KeyboardViewController.swift:88)\n",
                        "",
                    )
                return 1, "", "unsupported"

            # 1) Matching UUID -> calls atos and populates frames
            crash_ok = parse_ips_text(_make_crash_309(now_str, uuid_str=matching_uuid), "ok.ips")
            sym = UUIDSymbolicator(binary_hint=str(root), run_cmd=fake_run)
            matched = sym.symbolicate_parsed(crash_ok)
            self.assertIn("TypewriterKeyboardExtension", matched)
            self.assertEqual(len(atos_calls), 1)
            self.assertIn("TypewriterRenderer.swift:142", crash_ok.frames[0].symbolicated)

            # 2) Mismatched UUID -> strictly refuses to call atos
            atos_calls.clear()
            crash_mismatch = parse_ips_text(_make_crash_309(now_str, uuid_str="99999999-8888-7777-6666-555555555555"), "bad.ips")
            matched_bad = sym.symbolicate_parsed(crash_mismatch)
            self.assertEqual(matched_bad, {})
            self.assertEqual(len(atos_calls), 0)
            self.assertEqual(crash_mismatch.frames[0].symbolicated, "")

    def test_renderer_includes_diagnostics_asi_and_jetsam_table(self) -> None:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.00 +0000")
        crash = parse_ips_text(_make_crash_309(now_str), "crash.ips")
        jetsam = parse_ips_text(_make_jetsam_298(now_str), "jetsam.ips")
        pr = PullResult(
            connected_devices=[],
            backends_available=["local_mobiledevice"],
            backends_used=["local_mobiledevice"],
            total_raw_files=2,
            diagnostics=["未检测到已连接并解锁信任本机的 iPhone 真机"],
        )
        md = render_summary_markdown(
            entries=[crash, jetsam],
            pull_result=pr,
            symbolicated_map={},
            request_id="req_render",
            process_filter="Typewriter",
            since_hours=24,
        )
        self.assertIn("MTLDebugRenderCommandEncoder", md)
        self.assertIn("TypewriterRenderer.swift:142", md)
        self.assertIn("per-process-limit", md)
        self.assertIn("超 25MB 扩展限额", md)
        self.assertIn("未检测到已连接并解锁信任本机的 iPhone 真机", md)

    def test_daemon_request_response_queue_e2e(self) -> None:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.00 +0000")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bridge_dir = root / "bridge"
            local_sync = root / "mobiledevice"
            local_sync.mkdir(parents=True, exist_ok=True)
            (local_sync / "TypewriterKeyboardExtension-2026-12-09.ips").write_text(
                _make_crash_309(now_str), encoding="utf-8"
            )
            (local_sync / "JetsamEvent-2026-12-09.ips").write_text(
                _make_jetsam_298(now_str), encoding="utf-8"
            )

            paths = ensure_bridge_layout(bridge_dir)
            req_path = paths["requests"] / "req_e2e.json"
            req_path.write_text(
                json.dumps({"id": "req_e2e", "process_filter": "Typewriter", "since_hours": 24}),
                encoding="utf-8",
            )

            responses = process_pending_requests(
                bridge_dir=bridge_dir,
                extra_local_dirs=[local_sync],
                skip_usb_backends=True,
            )
            self.assertEqual(len(responses), 1)
            resp = responses[0]
            self.assertEqual(resp["status"], "ok")
            self.assertEqual(resp["matched_count"], 2)
            self.assertFalse(req_path.exists())
            self.assertTrue((paths["responses"] / "req_e2e.json").is_file())
            summary_text = paths["summary"].read_text(encoding="utf-8")
            self.assertIn("[Crash 309]", summary_text)
            self.assertIn("[Jetsam 298]", summary_text)


if __name__ == "__main__":
    unittest.main()
