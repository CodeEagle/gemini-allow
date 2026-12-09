#!/usr/bin/env python3
"""Sandbox-safe lightweight client to trigger host ios-crash-bridge via /tmp/ios-crash-bridge."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_BRIDGE_DIR = Path("/tmp/ios-crash-bridge")


def trigger_request(
    bridge_dir: Path = DEFAULT_BRIDGE_DIR,
    process_filter: Optional[str] = None,
    since_hours: Optional[float] = 24.0,
    binary_hint: Optional[str] = None,
    timeout: float = 30.0,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    req_dir = bridge_dir / "requests"
    resp_dir = bridge_dir / "responses"
    req_dir.mkdir(parents=True, exist_ok=True)
    resp_dir.mkdir(parents=True, exist_ok=True)

    req_id = request_id or f"req_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    payload: Dict[str, Any] = {
        "id": req_id,
        "since_hours": since_hours,
    }
    if process_filter:
        payload["process_filter"] = process_filter
    if binary_hint:
        payload["binary_hint"] = binary_hint

    # Atomic write so launchd WatchPaths never sees a half-written JSON file
    req_path = req_dir / f"{req_id}.json"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{req_id}.", dir=str(req_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, req_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    resp_path = resp_dir / f"{req_id}.json"
    deadline = time.monotonic() + max(0.5, float(timeout))
    while time.monotonic() < deadline:
        if resp_path.is_file():
            try:
                data = json.loads(resp_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (json.JSONDecodeError, OSError):
                pass
        time.sleep(0.2)

    return {
        "id": req_id,
        "status": "timeout",
        "error": (
            f"等待宿主机守护响应超时（{timeout}s）。"
            "请确认宿主机已安装并启动 local.ios-crash-bridge LaunchAgent："
            "bash /Users/lincoln/gemini-allow/scripts/install-crash-bridge.sh"
        ),
        "request_path": str(req_path),
        "expected_response_path": str(resp_path),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Trigger host ios-crash-bridge pull from inside sandbox")
    parser.add_argument("--bridge-dir", default=str(DEFAULT_BRIDGE_DIR), help="Bridge exchange directory")
    parser.add_argument("--process", dest="process_filter", default=None, help="Process name substring filter")
    parser.add_argument("--since-hours", type=float, default=24.0, help="Only include logs within N hours (0=all)")
    parser.add_argument("--binary-hint", default=None, help="Path or glob prefix for dSYM/.app symbolication")
    parser.add_argument("--timeout", type=float, default=30.0, help="Seconds to wait for host daemon response")
    parser.add_argument("--id", dest="request_id", default=None, help="Custom request ID")
    parser.add_argument("--print-summary", action="store_true", help="Print latest/summary.md after response")
    args = parser.parse_args(argv)

    since_val = args.since_hours if args.since_hours and args.since_hours > 0 else None
    resp = trigger_request(
        bridge_dir=Path(args.bridge_dir),
        process_filter=args.process_filter,
        since_hours=since_val,
        binary_hint=args.binary_hint,
        timeout=args.timeout,
        request_id=args.request_id,
    )
    print(json.dumps(resp, ensure_ascii=False, indent=2))
    if args.print_summary and resp.get("status") == "ok":
        summary_path = Path(str(resp.get("summary_path") or (Path(args.bridge_dir) / "latest" / "summary.md")))
        if summary_path.is_file():
            print("\n" + summary_path.read_text(encoding="utf-8"))
    return 0 if resp.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
