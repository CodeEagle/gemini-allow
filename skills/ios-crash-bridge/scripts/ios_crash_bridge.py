#!/usr/bin/env python3
"""Unified CLI for gemini-allow iOS Crash Bridge (works inside sandbox & on host)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from bridge_daemon import (
    DEFAULT_BRIDGE_DIR,
    ensure_bridge_layout,
    execute_pull_and_analyze,
    process_pending_requests,
)
from client_trigger import trigger_request


def _cmd_status(bridge_dir: Path) -> int:
    req_dir = bridge_dir / "requests"
    resp_dir = bridge_dir / "responses"
    raw_dir = bridge_dir / "latest" / "raw"
    summary_path = bridge_dir / "latest" / "summary.md"

    pending = len([p for p in req_dir.glob("*.json") if p.is_file() and not p.name.startswith(".")]) if req_dir.is_dir() else 0
    raw_count = len([p for p in raw_dir.glob("*.ips") if p.is_file()]) if raw_dir.is_dir() else 0

    latest_resp = None
    if resp_dir.is_dir():
        resp_files = sorted(resp_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if resp_files:
            try:
                latest_resp = json.loads(resp_files[0].read_text(encoding="utf-8"))
            except Exception:
                latest_resp = None

    plist_installed: Optional[bool] = None
    plist_path = Path.home() / "Library" / "LaunchAgents" / "local.ios-crash-bridge.plist"
    try:
        plist_installed = plist_path.exists()
    except OSError:
        plist_installed = None  # Seatbelt sandbox blocks ~/Library/LaunchAgents stat

    out = {
        "bridge_dir": str(bridge_dir),
        "bridge_dir_exists": bridge_dir.is_dir(),
        "pending_requests": pending,
        "raw_ips_count": raw_count,
        "summary_exists": summary_path.is_file(),
        "summary_path": str(summary_path),
        "launchagent_plist_installed": plist_installed,
        "latest_response": {
            "id": latest_resp.get("id"),
            "status": latest_resp.get("status"),
            "completed_at": latest_resp.get("completed_at"),
            "matched_count": latest_resp.get("matched_count"),
            "connected_devices": len(latest_resp.get("connected_devices") or []),
        }
        if isinstance(latest_resp, dict)
        else None,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ios-crash-bridge",
        description="iOS real-device crash & Jetsam diagnostic bridge (gemini-allow)",
    )
    parser.add_argument("--bridge-dir", default=str(DEFAULT_BRIDGE_DIR), help="Exchange directory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_trig = sub.add_parser("trigger", help="Drop a request into /tmp/ios-crash-bridge/requests and wait for host response")
    p_trig.add_argument("--process", dest="process_filter", default=None, help="Process name filter (e.g. Typewriter)")
    p_trig.add_argument("--since-hours", type=float, default=24.0, help="Only include logs within N hours (0=all)")
    p_trig.add_argument("--binary-hint", default=None, help="dSYM/.app path or glob prefix")
    p_trig.add_argument("--timeout", type=float, default=30.0, help="Wait timeout in seconds")
    p_trig.add_argument("--id", dest="request_id", default=None, help="Custom request ID")
    p_trig.add_argument("--print", dest="print_summary", action="store_true", help="Print summary.md after completion")

    p_pull = sub.add_parser("pull", help="Run direct host-side pull, parse, symbolicate and render summary.md")
    p_pull.add_argument("--process", dest="process_filter", default=None, help="Process name filter")
    p_pull.add_argument("--since-hours", type=float, default=24.0, help="Only include logs within N hours (0=all)")
    p_pull.add_argument("--binary-hint", default=None, help="dSYM/.app path or glob prefix")
    p_pull.add_argument("--skip-usb", action="store_true", help="Only scan local CrashReporter/MobileDevice & raw/")

    p_daemon = sub.add_parser("daemon", help="Process pending requests (invoked by launchd WatchPaths)")
    p_daemon.add_argument("--skip-usb", action="store_true", help="Skip USB pull backends")

    sub.add_parser("summary", help="Print /tmp/ios-crash-bridge/latest/summary.md")
    sub.add_parser("status", help="Show bridge directory, queue and LaunchAgent status")

    args = parser.parse_args(argv)
    bridge_dir = Path(args.bridge_dir)

    if args.cmd == "trigger":
        since_val = args.since_hours if args.since_hours and args.since_hours > 0 else None
        resp = trigger_request(
            bridge_dir=bridge_dir,
            process_filter=args.process_filter,
            since_hours=since_val,
            binary_hint=args.binary_hint,
            timeout=args.timeout,
            request_id=args.request_id,
        )
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        if args.print_summary and resp.get("status") == "ok":
            sp = Path(str(resp.get("summary_path") or (bridge_dir / "latest" / "summary.md")))
            if sp.is_file():
                print("\n" + sp.read_text(encoding="utf-8"))
        return 0 if resp.get("status") == "ok" else 1

    if args.cmd == "pull":
        since_val = args.since_hours if args.since_hours and args.since_hours > 0 else None
        resp = execute_pull_and_analyze(
            bridge_dir=bridge_dir,
            request_id="direct",
            process_filter=args.process_filter,
            since_hours=since_val,
            binary_hint=args.binary_hint,
            skip_usb_backends=args.skip_usb,
        )
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "daemon":
        ensure_bridge_layout(bridge_dir)
        processed = process_pending_requests(bridge_dir=bridge_dir, skip_usb_backends=args.skip_usb)
        if processed:
            print(
                f"[ios-crash-bridge] processed {len(processed)} request(s): "
                + ", ".join(str(r.get("id")) for r in processed)
            )
        return 0

    if args.cmd == "summary":
        sp = bridge_dir / "latest" / "summary.md"
        if not sp.is_file():
            print(f"尚未生成崩溃摘要：{sp}", file=sys.stderr)
            return 1
        print(sp.read_text(encoding="utf-8"))
        return 0

    if args.cmd == "status":
        return _cmd_status(bridge_dir)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
