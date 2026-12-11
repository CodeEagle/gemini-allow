#!/usr/bin/env python3
"""Unit tests for ios-crash-bridge (309 Crash, 298 Jetsam, UUID atos, queue E2E)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Sequence, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from bridge_daemon import (
    cleanup_expired_files,
    ensure_bridge_layout,
    process_pending_requests,
    sanitize_req_id,
)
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

    def test_devicectl_pull_enumerates_subdirs_copies_incrementally_and_normalizes(self) -> None:
        from device_puller import PullResult, _pull_devicectl

        now = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)
        recent_iso = "2026-12-10T07:30:00Z"
        crash_payload = _make_crash_309("2026-12-10 07:30:00.00 +0000")
        jetsam_payload = _make_jetsam_298("2026-12-10 07:35:00.00 +0000")

        copy_calls: List[str] = []

        def fake_run(cmd: Sequence[str], timeout: int = 30, env=None) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            if "list" in cmd_list and "devices" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "devices": [
                                    {
                                        "identifier": "CORE-DEV-1",
                                        "connectionProperties": {
                                            "tunnelState": "connected",
                                            "transportType": "wired",
                                        },
                                        "hardwareProperties": {
                                            "udid": "541AA37A-C7E2-4A02-94A1-ECB77BD9A1DE",
                                            "productType": "iPhone19,3",
                                        },
                                        "deviceProperties": {
                                            "name": "iPhone 18 Pro Max",
                                            "osVersionNumber": "27.0",
                                        },
                                    }
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""

            if "info" in cmd_list and "files" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                if "--subdirectory" in cmd_list:
                    subdir = cmd_list[cmd_list.index("--subdirectory") + 1]
                    if subdir == "Retired":
                        out_path.write_text(
                            json.dumps(
                                {
                                    "result": {
                                        "files": [
                                            {
                                                "relativePath": "Keysmith-2026-12-10-073000.ips.synced",
                                                "resources": {
                                                    "isDirectory": False,
                                                    "fileSize": len(crash_payload.encode("utf-8")),
                                                    "lastModDate": recent_iso,
                                                },
                                            }
                                        ]
                                    }
                                }
                            ),
                            encoding="utf-8",
                        )
                        return 0, "", ""
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "files": [
                                    {
                                        "relativePath": "Typewriter-2026-12-10-073000.ips.ca",
                                        "resources": {
                                            "isDirectory": False,
                                            "fileSize": len(crash_payload.encode("utf-8")),
                                            "lastModDate": recent_iso,
                                        },
                                    },
                                    {
                                        "relativePath": "JetsamEvent-2026-12-10-073500.ips",
                                        "resources": {
                                            "isDirectory": False,
                                            "fileSize": len(jetsam_payload.encode("utf-8")),
                                            "lastModDate": recent_iso,
                                        },
                                    },
                                    {
                                        "relativePath": "Retired",
                                        "resources": {"isDirectory": True},
                                    },
                                    {
                                        "relativePath": "ignore.txt",
                                        "resources": {"isDirectory": False, "fileSize": 10},
                                    },
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""

            if "copy" in cmd_list and "from" in cmd_list:
                src = cmd_list[cmd_list.index("--source") + 1]
                dst = Path(cmd_list[cmd_list.index("--destination") + 1])
                copy_calls.append(src)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if "JetsamEvent" in src:
                    dst.write_text(jetsam_payload, encoding="utf-8")
                else:
                    dst.write_text(crash_payload, encoding="utf-8")
                return 0, "", ""

            return 1, "", "unexpected cmd"

        with tempfile.TemporaryDirectory() as td:
            raw_dir = Path(td) / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)

            # 1st pull: copies all 3 crash logs (root .ips.ca, root JetsamEvent.ips, Retired/*.ips.synced)
            res1 = PullResult()
            ok1 = _pull_devicectl(
                raw_dir, res1, since_hours=168, run_cmd=fake_run, xcrun_path="/usr/bin/xcrun", now_utc=now
            )
            self.assertTrue(ok1)
            self.assertIn("devicectl", res1.backends_used)
            self.assertEqual(len(copy_calls), 3)
            self.assertIn("Retired/Keysmith-2026-12-10-073000.ips.synced", copy_calls)
            raw_names = sorted(p.name for p in raw_dir.iterdir())
            self.assertEqual(
                raw_names,
                [
                    "JetsamEvent-2026-12-10-073500.ips",
                    "Keysmith-2026-12-10-073000.ips",
                    "Typewriter-2026-12-10-073000.ips",
                ],
            )

            # 2nd pull: all 3 already cached with matching size -> 0 copy calls
            copy_calls.clear()
            res2 = PullResult()
            ok2 = _pull_devicectl(
                raw_dir, res2, since_hours=168, run_cmd=fake_run, xcrun_path="/usr/bin/xcrun", now_utc=now
            )
            self.assertTrue(ok2)
            self.assertEqual(len(copy_calls), 0)
            self.assertEqual(len(res2.copied_files), 0)

    def test_devicectl_reports_diagnostics_on_zero_files_or_error(self) -> None:
        from device_puller import PullResult, _pull_devicectl

        def fake_run_error(cmd: Sequence[str], timeout: int = 30, env=None) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            if "list" in cmd_list and "devices" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "devices": [
                                    {
                                        "identifier": "DEV-ERR",
                                        "connectionProperties": {"tunnelState": "connected"},
                                        "hardwareProperties": {"udid": "UDID-ERR", "productType": "iPhone19,3"},
                                        "deviceProperties": {"name": "TestPhone", "osVersionNumber": "27.0"},
                                    }
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""
            if "info" in cmd_list and "files" in cmd_list:
                return 1, "", "ERROR: Permission denied reading systemCrashLogs"
            return 1, "", "unexpected"

        with tempfile.TemporaryDirectory() as td:
            raw_dir = Path(td) / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            res = PullResult()
            _pull_devicectl(raw_dir, res, run_cmd=fake_run_error, xcrun_path="/usr/bin/xcrun")
            self.assertTrue(any("Permission denied" in d for d in res.diagnostics))
            self.assertTrue(any("Permission denied" in w for w in res.warnings))

    def test_process_alias_and_pipe_filter_matching(self) -> None:
        now = datetime.now(timezone.utc)
        now_str = now.strftime("%Y-%m-%d %H:%M:%S.00 +0000")

        # 1) Crash whose procName is Keysmith and bundleID is com.codeeagle.Keysmith
        header = {
            "app_name": "KeyboardSmith",
            "timestamp": now_str,
            "bug_type": "309",
            "bundleID": "com.codeeagle.KeyboardSmith",
        }
        body = {
            "procName": "Keysmith",
            "coalitionName": "com.codeeagle.KeyboardSmith",
            "captureTime": now_str,
            "usedImages": [
                {
                    "base": 0x100000000,
                    "size": 0x1000,
                    "uuid": "AAAA",
                    "name": "TypewriterKit",
                    "path": "/private/var/containers/Bundle/Application/X/Keysmith.app/Frameworks/TypewriterKit.framework/TypewriterKit",
                }
            ],
        }
        parsed = parse_ips_text(json.dumps(header) + "\n" + json.dumps(body), "Keysmith-2026.ips")
        self.assertTrue(matches_filter(parsed, process_filter="Typewriter", since_hours=24, now_utc=now))
        self.assertTrue(
            matches_filter(parsed, process_filter="Typewriter|KeyboardSmith|Keysmith", since_hours=24, now_utc=now)
        )
        self.assertFalse(matches_filter(parsed, process_filter="BitDance", since_hours=24, now_utc=now))

        # 2) Jetsam where killed process is KeysmithExtension
        j_header = {"bug_type": "298", "timestamp": now_str}
        j_body = {
            "captureTime": now_str,
            "pageSize": 16384,
            "processes": [
                {"name": "KeysmithExtension", "pid": 999, "rpages": 2000, "reason": "per-process-limit"},
                {"name": "SpringBoard", "pid": 50, "rpages": 4000},
            ],
        }
        j_parsed = parse_ips_text(json.dumps(j_header) + "\n" + json.dumps(j_body), "JetsamEvent-test.ips")
        self.assertTrue(matches_filter(j_parsed, process_filter="Typewriter", since_hours=24, now_utc=now))
        self.assertFalse(matches_filter(j_parsed, process_filter="BitDance", since_hours=24, now_utc=now))

    def test_devicectl_1001_listfiles_fallback_bulk_copy_succeeds(self) -> None:
        from device_puller import PullResult, _pull_devicectl

        crash_payload = _make_crash_309("2026-12-10 08:00:00.00 +0000")
        bulk_called = []

        def fake_run(cmd: Sequence[str], timeout: int = 30, env=None) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            if "list" in cmd_list and "devices" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "devices": [
                                    {
                                        "identifier": "DEV-1001",
                                        "connectionProperties": {"tunnelState": "connected"},
                                        "hardwareProperties": {"udid": "UDID-1001", "productType": "iPhone19,3"},
                                        "deviceProperties": {"name": "iPhone 18 Pro Max", "osVersionNumber": "27.0"},
                                    }
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""
            if "info" in cmd_list and "files" in cmd_list:
                return (
                    1,
                    "",
                    'ERROR: The capability “List Files” is not supported by this device. (com.apple.dt.CoreDeviceError error 1001 (0x3E9))',
                )
            if "copy" in cmd_list and "from" in cmd_list:
                src = cmd_list[cmd_list.index("--source") + 1]
                dst = Path(cmd_list[cmd_list.index("--destination") + 1])
                bulk_called.append(src)
                dst.mkdir(parents=True, exist_ok=True)
                (dst / "TypewriterKeyboard-2026-12-10.ips").write_text(crash_payload, encoding="utf-8")
                return 0, "", ""
            return 1, "", "unexpected"

        with tempfile.TemporaryDirectory() as td:
            raw_dir = Path(td) / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            res = PullResult()
            _pull_devicectl(raw_dir, res, run_cmd=fake_run, xcrun_path="/usr/bin/xcrun")
            self.assertEqual(bulk_called, ["."])
            self.assertEqual(len(res.copied_files), 1)
            self.assertTrue((raw_dir / "TypewriterKeyboard-2026-12-10.ips").is_file())
            self.assertEqual(res.diagnostics, [])

    def test_devicectl_1001_listfiles_and_bulk_fail_emits_remediation(self) -> None:
        from device_puller import PullResult, _pull_devicectl

        def fake_run(cmd: Sequence[str], timeout: int = 30, env=None) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            if "list" in cmd_list and "devices" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "devices": [
                                    {
                                        "identifier": "DEV-1001B",
                                        "connectionProperties": {"tunnelState": "connected"},
                                        "hardwareProperties": {"udid": "UDID-1001B", "productType": "iPhone19,3"},
                                        "deviceProperties": {"name": "iPhone 18 Pro Max", "osVersionNumber": "27.0"},
                                    }
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""
            if "info" in cmd_list and "files" in cmd_list:
                return (
                    1,
                    "",
                    'ERROR: The capability “List Files” is not supported by this device. (com.apple.dt.CoreDeviceError error 1001 (0x3E9))',
                )
            if "copy" in cmd_list and "from" in cmd_list:
                return 1, "", "ERROR: Transfer Files not supported"
            return 1, "", "unexpected"

        with tempfile.TemporaryDirectory() as td:
            raw_dir = Path(td) / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            res = PullResult()
            _pull_devicectl(raw_dir, res, run_cmd=fake_run, xcrun_path="/usr/bin/xcrun")
            self.assertTrue(any("brew install libimobiledevice" in d for d in res.diagnostics))
            self.assertTrue(any("pipx install pymobiledevice3" in d for d in res.diagnostics))

    def test_devicectl_skips_simulators_and_pulls_paired_disconnected_physical_device(self) -> None:
        """Fixture isomorphic to /tmp/twk_devices.json: skip simulated, select physical paired localNetwork/disconnected."""
        from device_puller import PullResult, _pull_devicectl

        now = datetime(2026, 12, 10, 11, 0, 0, tzinfo=timezone.utc)
        crash_payload = _make_crash_309("2026-12-10 10:30:00.00 +0000")
        seen_device_args: List[Tuple[str, str]] = []

        devices_fixture = {
            "result": {
                "devices": [
                    {
                        "identifier": "E173FA7D-EE70-4C4C-8A4F-37F5813FF726",
                        "visibilityClass": "simulators",
                        "connectionProperties": {
                            "pairingState": "paired",
                            "transportType": "sameMachine",
                            "tunnelState": "disconnected",
                        },
                        "deviceProperties": {
                            "name": "iPhone 18 Pro",
                            "osVersionNumber": "27.0",
                            "provider": "com.apple.CoreSimulator.SimulatorCoreDevicePlugin",
                        },
                        "hardwareProperties": {
                            "productType": "iPhone19,2",
                            "reality": "simulated",
                            "udid": "E173FA7D-EE70-4C4C-8A4F-37F5813FF726",
                        },
                        "properties": {
                            "connection": {
                                "pairingState": "paired",
                                "state": "disconnected",
                                "transportType": "sameMachine",
                            },
                            "hardware": {
                                "productType": "iPhone19,2",
                                "reality": "simulated",
                                "udid": "E173FA7D-EE70-4C4C-8A4F-37F5813FF726",
                            },
                            "state": {
                                "name": "iPhone 18 Pro",
                                "visibilityClass": "simulators",
                            },
                        },
                    },
                    {
                        "identifier": "541AA37A-C7E2-4A02-94A1-ECB77BD9A1DE",
                        "visibilityClass": "simulators",
                        "connectionProperties": {
                            "pairingState": "paired",
                            "transportType": "sameMachine",
                            "tunnelState": "connected",
                        },
                        "deviceProperties": {
                            "name": "iPhone 18 Pro Max",
                            "osVersionNumber": "27.0",
                            "provider": "com.apple.CoreSimulator.SimulatorCoreDevicePlugin",
                        },
                        "hardwareProperties": {
                            "productType": "iPhone19,3",
                            "reality": "simulated",
                            "udid": "541AA37A-C7E2-4A02-94A1-ECB77BD9A1DE",
                        },
                        "properties": {
                            "connection": {
                                "pairingState": "paired",
                                "state": "connected",
                                "transportType": "sameMachine",
                            },
                            "hardware": {
                                "productType": "iPhone19,3",
                                "reality": "simulated",
                                "udid": "541AA37A-C7E2-4A02-94A1-ECB77BD9A1DE",
                            },
                            "state": {
                                "name": "iPhone 18 Pro Max",
                                "visibilityClass": "simulators",
                            },
                        },
                    },
                    {
                        "identifier": "962506AB-9D4C-5FA9-A80D-B8E1B2BB463F",
                        "visibilityClass": "default",
                        "connectionProperties": {
                            "pairingState": "paired",
                            "transportType": "localNetwork",
                            "tunnelState": "disconnected",
                        },
                        "deviceProperties": {
                            "name": "lincoln-phone",
                            "osVersionNumber": "27.3",
                        },
                        "hardwareProperties": {
                            "marketingName": "iPhone 15 Pro Max",
                            "productType": "iPhone16,2",
                            "reality": "physical",
                            "udid": "00008130-000E7959262B803A",
                        },
                        "properties": {
                            "connection": {
                                "pairingState": "paired",
                                "state": "disconnected",
                                "transportType": "localNetwork",
                            },
                            "hardware": {
                                "marketingName": "iPhone 15 Pro Max",
                                "productType": "iPhone16,2",
                                "reality": "physical",
                                "udid": "00008130-000E7959262B803A",
                            },
                            "software": {
                                "osVersionNumber": {"stringValue": "27.3"},
                            },
                            "state": {
                                "name": "lincoln-phone",
                            },
                        },
                    },
                ]
            }
        }

        def fake_run(cmd: Sequence[str], timeout: int = 30, env=None) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            if "list" in cmd_list and "devices" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(json.dumps(devices_fixture), encoding="utf-8")
                return 0, "", ""

            dev_arg = cmd_list[cmd_list.index("--device") + 1] if "--device" in cmd_list else ""
            if "info" in cmd_list and "details" in cmd_list:
                seen_device_args.append(("details", dev_arg))
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(json.dumps({"result": {}}), encoding="utf-8")
                return 0, "", ""

            if "info" in cmd_list and "files" in cmd_list:
                seen_device_args.append(("files", dev_arg))
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "files": [
                                    {
                                        "relativePath": "TypewriterKeyboardExtension-2026-12-10-103000.ips",
                                        "resources": {
                                            "isDirectory": False,
                                            "fileSize": len(crash_payload.encode("utf-8")),
                                            "lastModDate": "2026-12-10T10:30:00Z",
                                        },
                                    }
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""

            if "copy" in cmd_list and "from" in cmd_list:
                seen_device_args.append(("copy", dev_arg))
                dst = Path(cmd_list[cmd_list.index("--destination") + 1])
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(crash_payload, encoding="utf-8")
                return 0, "", ""

            return 1, "", "unexpected cmd"

        with tempfile.TemporaryDirectory() as td:
            raw_dir = Path(td) / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            res = PullResult()
            ok = _pull_devicectl(
                raw_dir, res, since_hours=168, run_cmd=fake_run, xcrun_path="/usr/bin/xcrun", now_utc=now
            )
            self.assertTrue(ok)
            self.assertEqual(len(res.connected_devices), 1)
            self.assertEqual(res.connected_devices[0]["udid"], "00008130-000E7959262B803A")
            self.assertEqual(res.connected_devices[0]["name"], "lincoln-phone")
            # Ensure simulator UDIDs were never passed to any devicectl device command
            self.assertEqual(
                seen_device_args,
                [
                    ("details", "00008130-000E7959262B803A"),
                    ("files", "00008130-000E7959262B803A"),
                    ("copy", "00008130-000E7959262B803A"),
                ],
            )
            self.assertTrue((raw_dir / "TypewriterKeyboardExtension-2026-12-10-103000.ips").is_file())

    def test_select_devicectl_physical_devices_priority_and_properties_only_schema(self) -> None:
        from device_puller import _select_devicectl_physical_devices

        devices = [
            # Simulated via properties.hardware.reality only
            {
                "identifier": "SIM-ONLY-PROPS",
                "properties": {
                    "connection": {"pairingState": "paired", "state": "connected", "transportType": "sameMachine"},
                    "hardware": {"reality": "simulated", "udid": "SIM-ONLY-PROPS"},
                    "state": {"name": "Sim Only", "visibilityClass": "default"},
                },
            },
            # Unpaired physical device -> must be excluded
            {
                "identifier": "UNPAIRED-PHYS",
                "properties": {
                    "connection": {"pairingState": "unpaired", "state": "disconnected", "transportType": "localNetwork"},
                    "hardware": {"reality": "physical", "udid": "UNPAIRED-UDID"},
                    "state": {"name": "Unpaired iPhone"},
                },
            },
            # Paired localNetwork disconnected physical device (properties-only schema)
            {
                "identifier": "962506AB-9D4C-5FA9-A80D-B8E1B2BB463F",
                "properties": {
                    "connection": {"pairingState": "paired", "state": "disconnected", "transportType": "localNetwork"},
                    "hardware": {"reality": "physical", "productType": "iPhone16,2", "udid": "00008130-000E7959262B803A"},
                    "software": {"osVersionNumber": {"stringValue": "27.3"}},
                    "state": {"name": "lincoln-phone"},
                },
            },
            # Paired wired connected physical device (higher priority)
            {
                "identifier": "CORE-WIRED-1",
                "properties": {
                    "connection": {"pairingState": "paired", "state": "connected", "transportType": "wired"},
                    "hardware": {"reality": "physical", "productType": "iPhone17,1"},
                    "software": {"osVersionNumber": {"stringValue": "27.1"}},
                    "state": {"name": "USB iPhone"},
                },
            },
        ]

        selected = _select_devicectl_physical_devices(devices)
        self.assertEqual([d["udid"] for d in selected], ["CORE-WIRED-1", "00008130-000E7959262B803A"])
        self.assertEqual(selected[0]["name"], "USB iPhone")
        self.assertEqual(selected[1]["os_version"], "27.3")

    def test_devicectl_prioritizes_process_filter_and_jetsam_over_newer_generic_logs(self) -> None:
        from device_puller import PullResult, _pull_devicectl

        now = datetime(2026, 12, 10, 11, 30, 0, tzinfo=timezone.utc)
        crash_payload = _make_crash_309("2026-12-10 09:00:00.00 +0000")
        jetsam_payload = _make_jetsam_298("2026-12-10 09:30:00.00 +0000")
        copied_order: List[str] = []

        def fake_run(cmd: Sequence[str], timeout: int = 30, env=None) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            if "list" in cmd_list and "devices" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "devices": [
                                    {
                                        "identifier": "CORE-1",
                                        "connectionProperties": {"pairingState": "paired", "tunnelState": "connected"},
                                        "hardwareProperties": {"reality": "physical", "udid": "UDID-PHYS-1"},
                                        "deviceProperties": {"name": "lincoln-phone", "osVersionNumber": "27.3"},
                                    }
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""
            if "info" in cmd_list and "files" in cmd_list:
                out_path = Path(cmd_list[cmd_list.index("--json-output") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "result": {
                                "files": [
                                    {
                                        "relativePath": "DiagnosticRequest_spindump-2026-12-10-112500.ips",
                                        "resources": {"isDirectory": False, "fileSize": 100, "lastModDate": "2026-12-10T11:25:00Z"},
                                    },
                                    {
                                        "relativePath": "JetsamEvent-2026-12-10-093000.ips",
                                        "resources": {"isDirectory": False, "fileSize": len(jetsam_payload.encode("utf-8")), "lastModDate": "2026-12-10T09:30:00Z"},
                                    },
                                    {
                                        "relativePath": "TypewriterKeyboardExtension-2026-12-10-090000.ips",
                                        "resources": {"isDirectory": False, "fileSize": len(crash_payload.encode("utf-8")), "lastModDate": "2026-12-10T09:00:00Z"},
                                    },
                                ]
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""
            if "copy" in cmd_list and "from" in cmd_list:
                src = cmd_list[cmd_list.index("--source") + 1]
                dst = Path(cmd_list[cmd_list.index("--destination") + 1])
                copied_order.append(src)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(jetsam_payload if "JetsamEvent" in src else crash_payload, encoding="utf-8")
                return 0, "", ""
            return 1, "", "unexpected"

        with tempfile.TemporaryDirectory() as td:
            raw_dir = Path(td) / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            res = PullResult()
            _pull_devicectl(
                raw_dir,
                res,
                since_hours=168,
                run_cmd=fake_run,
                xcrun_path="/usr/bin/xcrun",
                now_utc=now,
                max_copy_files=2,
                process_filter="Typewriter|KeyboardSmith|Keysmith",
            )
            self.assertEqual(
                copied_order,
                [
                    "TypewriterKeyboardExtension-2026-12-10-090000.ips",
                    "JetsamEvent-2026-12-10-093000.ips",
                ],
            )

    def test_daemon_ttl_cleanup_removes_expired_files_and_keeps_recent(self) -> None:
        now_ts = time.time()
        expired_ts = now_ts - (8 * 86400)
        recent_ts = now_ts - (2 * 86400)

        with tempfile.TemporaryDirectory() as td:
            bridge_dir = Path(td) / "bridge"
            paths = ensure_bridge_layout(bridge_dir)

            expired_files = [
                paths["processed"] / "old_req.json",
                paths["responses"] / "old_resp.json",
                paths["raw"] / "old_crash.ips",
            ]
            recent_files = [
                paths["processed"] / "new_req.json",
                paths["responses"] / "new_resp.json",
                paths["raw"] / "new_crash.ips",
            ]
            for fp in expired_files:
                fp.write_text("old", encoding="utf-8")
                os.utime(fp, (expired_ts, expired_ts))
            for fp in recent_files:
                fp.write_text("new", encoding="utf-8")
                os.utime(fp, (recent_ts, recent_ts))

            # Run process_pending_requests (even with 0 pending requests, cleanup runs)
            process_pending_requests(
                bridge_dir=bridge_dir,
                skip_usb_backends=True,
                retention_days=7.0,
            )

            for fp in expired_files:
                self.assertFalse(fp.exists(), f"Expired file should be removed: {fp}")
            for fp in recent_files:
                self.assertTrue(fp.is_file(), f"Recent file should be kept: {fp}")

            # Configurable shorter retention_days (e.g. 1 day) cleans the 2-day-old files
            removed = cleanup_expired_files(
                bridge_dir=bridge_dir,
                retention_days=1.0,
                now_ts=now_ts,
            )
            self.assertEqual(removed, 3)
            for fp in recent_files:
                self.assertFalse(fp.exists(), f"2-day-old file should be removed under 1-day TTL: {fp}")

    def test_daemon_sanitizes_req_id_against_path_traversal(self) -> None:
        self.assertEqual(sanitize_req_id("../../etc/passwd"), ".._.._etc_passwd")
        self.assertEqual(sanitize_req_id("a/b\\c:d*e"), "a_b_c_d_e")
        self.assertEqual(sanitize_req_id("..", fallback="safe_fallback"), "safe_fallback")
        self.assertEqual(sanitize_req_id("...", fallback="   "), "req")
        self.assertEqual(sanitize_req_id("req_2026-12-11.01"), "req_2026-12-11.01")

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.00 +0000")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bridge_dir = root / "bridge"
            local_sync = root / "mobiledevice"
            local_sync.mkdir(parents=True, exist_ok=True)
            (local_sync / "TypewriterKeyboardExtension-2026-12-11.ips").write_text(
                _make_crash_309(now_str), encoding="utf-8"
            )

            paths = ensure_bridge_layout(bridge_dir)
            req_path = paths["requests"] / "traversal_test.json"
            req_path.write_text(
                json.dumps({"id": "../../escaped/evil", "process_filter": "Typewriter", "since_hours": 24}),
                encoding="utf-8",
            )

            responses = process_pending_requests(
                bridge_dir=bridge_dir,
                extra_local_dirs=[local_sync],
                skip_usb_backends=True,
            )
            self.assertEqual(len(responses), 1)
            expected_id = ".._.._escaped_evil"
            self.assertEqual(responses[0]["id"], expected_id)
            expected_resp = paths["responses"] / f"{expected_id}.json"
            self.assertTrue(expected_resp.is_file())
            self.assertEqual(expected_resp.resolve().parent, paths["responses"].resolve())
            self.assertFalse((root / "escaped" / "evil.json").exists())
            self.assertFalse((bridge_dir / "escaped" / "evil.json").exists())

    def test_uuid_symbolicator_cache_hit_and_invalidation(self) -> None:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.00 +0000")
        matching_uuid = "AABBCCDD-1122-3344-5566-77889900AABB"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_path = root / ".uuid-cache.json"
            dwarf_bin = root / "App.dSYM" / "Contents" / "Resources" / "DWARF" / "TypewriterKeyboardExtension"
            dwarf_bin.parent.mkdir(parents=True, exist_ok=True)
            dwarf_bin.write_bytes(b"macho-v1")

            dwarfdump_calls: List[str] = []
            atos_calls: List[List[str]] = []

            def fake_run(cmd: Sequence[str]) -> Tuple[int, str, str]:
                cmd_list = list(cmd)
                if cmd_list[0] == "dwarfdump":
                    target = cmd_list[-1]
                    dwarfdump_calls.append(target)
                    return 0, f"UUID: {matching_uuid} (arm64) {target}\n", ""
                if cmd_list[0] == "xcrun" and cmd_list[1] == "atos":
                    atos_calls.append(cmd_list)
                    return 0, "main() (in TypewriterKeyboardExtension)\n", ""
                return 1, "", "unsupported"

            # 1) Cold cache -> invokes dwarfdump once for dwarf_bin and persists .uuid-cache.json
            crash1 = parse_ips_text(_make_crash_309(now_str, uuid_str=matching_uuid), "c1.ips")
            sym1 = UUIDSymbolicator(binary_hint=str(root), run_cmd=fake_run, cache_path=cache_path)
            matched1 = sym1.symbolicate_parsed(crash1)
            self.assertIn("TypewriterKeyboardExtension", matched1)
            dwarf_bin_resolved = str(dwarf_bin.resolve())
            self.assertEqual(dwarfdump_calls.count(dwarf_bin_resolved), 1)
            self.assertEqual(len(atos_calls), 1)
            self.assertTrue(cache_path.is_file())

            # 2) Warm cache (same path, mtime, size) -> 0 dwarfdump calls, still symbolicates
            dwarfdump_calls.clear()
            atos_calls.clear()
            crash2 = parse_ips_text(_make_crash_309(now_str, uuid_str=matching_uuid), "c2.ips")
            sym2 = UUIDSymbolicator(binary_hint=str(root), run_cmd=fake_run, cache_path=cache_path)
            matched2 = sym2.symbolicate_parsed(crash2)
            self.assertIn("TypewriterKeyboardExtension", matched2)
            self.assertEqual(len(dwarfdump_calls), 0)
            self.assertEqual(len(atos_calls), 1)

            # 3) Modified binary (size/mtime changed) -> cache invalidated, dwarfdump called again
            dwarfdump_calls.clear()
            atos_calls.clear()
            dwarf_bin.write_bytes(b"macho-v2-updated-size")
            crash3 = parse_ips_text(_make_crash_309(now_str, uuid_str=matching_uuid), "c3.ips")
            sym3 = UUIDSymbolicator(binary_hint=str(root), run_cmd=fake_run, cache_path=cache_path)
            matched3 = sym3.symbolicate_parsed(crash3)
            self.assertIn("TypewriterKeyboardExtension", matched3)
            self.assertEqual(dwarfdump_calls.count(dwarf_bin_resolved), 1)
            self.assertEqual(len(atos_calls), 1)

            # 4) Corrupt cache JSON -> graceful fallback to dwarfdump and cache repair
            dwarfdump_calls.clear()
            cache_path.write_text("{broken json", encoding="utf-8")
            crash4 = parse_ips_text(_make_crash_309(now_str, uuid_str=matching_uuid), "c4.ips")
            sym4 = UUIDSymbolicator(binary_hint=str(root), run_cmd=fake_run, cache_path=cache_path)
            matched4 = sym4.symbolicate_parsed(crash4)
            self.assertIn("TypewriterKeyboardExtension", matched4)
            self.assertEqual(dwarfdump_calls.count(dwarf_bin_resolved), 1)
            repaired = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertIn("entries", repaired)


if __name__ == "__main__":
    unittest.main()
