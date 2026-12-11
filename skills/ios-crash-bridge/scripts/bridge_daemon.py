#!/usr/bin/env python3
"""Host-side launchd WatchPaths daemon for /tmp/ios-crash-bridge."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from device_puller import PullResult, is_crash_log_filename, pull_crash_logs
from ips_parser import ParsedIPS, matches_filter, parse_ips_file
from renderer import render_summary_markdown
from symbolicator import UUIDSymbolicator

DEFAULT_BRIDGE_DIR = Path("/tmp/ios-crash-bridge")
DEFAULT_RETENTION_DAYS = 7.0
_REQ_ID_DISALLOWED_RE = re.compile(r"[^A-Za-z0-9._-]")


def sanitize_req_id(raw_id: Any, fallback: str = "req") -> str:
    """Sanitize request ID to [A-Za-z0-9._-] to prevent path traversal."""
    text = str(raw_id or "").strip()
    cleaned = _REQ_ID_DISALLOWED_RE.sub("_", text)
    if not cleaned or cleaned in {".", ".."} or cleaned.strip(".") == "":
        fb = _REQ_ID_DISALLOWED_RE.sub("_", str(fallback or "req").strip())
        if not fb or fb in {".", ".."} or fb.strip(".") == "":
            return "req"
        return fb[:128]
    return cleaned[:128]


def cleanup_expired_files(
    bridge_dir: Path = DEFAULT_BRIDGE_DIR,
    retention_days: float = DEFAULT_RETENTION_DAYS,
    now_ts: Optional[float] = None,
) -> int:
    """Remove archived/temporary files older than retention_days by mtime."""
    if retention_days is None or retention_days <= 0:
        return 0
    paths = ensure_bridge_layout(bridge_dir)
    cutoff = (now_ts if now_ts is not None else time.time()) - (float(retention_days) * 86400.0)
    removed = 0
    for target_dir in (paths["processed"], paths["responses"], paths["raw"]):
        if not target_dir.is_dir():
            continue
        try:
            entries = list(target_dir.iterdir())
        except OSError:
            continue
        for item in entries:
            try:
                if not item.is_file() and not item.is_symlink():
                    continue
                st = item.lstat() if item.is_symlink() else item.stat()
                if st.st_mtime < cutoff:
                    item.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def ensure_bridge_layout(bridge_dir: Path = DEFAULT_BRIDGE_DIR) -> Dict[str, Path]:
    paths = {
        "root": bridge_dir,
        "requests": bridge_dir / "requests",
        "processed": bridge_dir / "requests" / ".processed",
        "responses": bridge_dir / "responses",
        "latest": bridge_dir / "latest",
        "raw": bridge_dir / "latest" / "raw",
        "summary": bridge_dir / "latest" / "summary.md",
        "lock": bridge_dir / ".daemon.lock",
    }
    for key in ("root", "requests", "processed", "responses", "latest", "raw"):
        paths[key].mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(paths[key], 0o777)
        except OSError:
            pass
    return paths


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def execute_pull_and_analyze(
    bridge_dir: Path = DEFAULT_BRIDGE_DIR,
    request_id: str = "manual",
    process_filter: Optional[str] = None,
    since_hours: Optional[float] = 24.0,
    binary_hint: Optional[str] = None,
    extra_local_dirs: Optional[List[Path]] = None,
    skip_usb_backends: bool = False,
    symbolicator: Optional[UUIDSymbolicator] = None,
) -> Dict[str, Any]:
    """Pull logs, parse .ips (309 + 298), UUID-symbolicate, and write latest/summary.md."""
    paths = ensure_bridge_layout(bridge_dir)
    raw_dir = paths["raw"]

    pull_result: PullResult = pull_crash_logs(
        raw_dir=raw_dir,
        extra_local_dirs=extra_local_dirs,
        skip_usb_backends=skip_usb_backends,
        since_hours=since_hours,
        process_filter=process_filter,
    )

    now_utc = datetime.now(timezone.utc)
    matched_entries: List[ParsedIPS] = []
    for ips_path in sorted(p for p in raw_dir.iterdir() if p.is_file() and is_crash_log_filename(p.name)):
        parsed = parse_ips_file(ips_path)
        if not parsed:
            continue
        if matches_filter(
            parsed,
            process_filter=process_filter,
            since_hours=since_hours,
            now_utc=now_utc,
        ):
            matched_entries.append(parsed)

    sym = symbolicator or UUIDSymbolicator(
        binary_hint=binary_hint,
        cache_path=bridge_dir / ".uuid-cache.json",
    )
    symbolicated_map: Dict[str, Dict[str, str]] = {}
    for entry in matched_entries:
        if entry.bug_type != "298":
            symbolicated_map[entry.file_path] = sym.symbolicate_parsed(entry)

    summary_md = render_summary_markdown(
        entries=matched_entries,
        pull_result=pull_result,
        symbolicated_map=symbolicated_map,
        request_id=request_id,
        process_filter=process_filter,
        since_hours=since_hours,
        binary_hint=binary_hint,
    )
    _atomic_write_text(paths["summary"], summary_md)

    matched_entries_sorted = sorted(
        matched_entries,
        key=lambda e: e.timestamp_utc.timestamp() if e.timestamp_utc else 0.0,
        reverse=True,
    )

    response_payload: Dict[str, Any] = {
        "id": request_id,
        "status": "ok",
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "request": {
            "process_filter": process_filter,
            "since_hours": since_hours,
            "binary_hint": binary_hint,
        },
        "summary_path": str(paths["summary"]),
        "raw_dir": str(raw_dir),
        "connected_devices": pull_result.connected_devices,
        "backends_available": pull_result.backends_available,
        "backends_used": pull_result.backends_used,
        "total_raw_files": pull_result.total_raw_files,
        "new_copied_count": len(pull_result.copied_files),
        "matched_count": len(matched_entries_sorted),
        "matched_entries": [
            {
                "file": e.file_path,
                "filename": e.filename,
                "bug_type": e.bug_type,
                "proc_name": e.proc_name,
                "timestamp": e.timestamp_utc.isoformat() if e.timestamp_utc else e.timestamp_raw,
                "symbolicated_images": list(symbolicated_map.get(e.file_path, {}).keys()),
            }
            for e in matched_entries_sorted
        ],
        "warnings": pull_result.warnings,
        "diagnostics": pull_result.diagnostics,
    }
    return response_payload


def process_pending_requests(
    bridge_dir: Path = DEFAULT_BRIDGE_DIR,
    extra_local_dirs: Optional[List[Path]] = None,
    skip_usb_backends: bool = False,
    symbolicator: Optional[UUIDSymbolicator] = None,
    retention_days: float = DEFAULT_RETENTION_DAYS,
) -> List[Dict[str, Any]]:
    """Consume all pending requests/*.json under exclusive flock and write responses/<id>.json."""
    paths = ensure_bridge_layout(bridge_dir)
    results: List[Dict[str, Any]] = []

    lock_fd = os.open(str(paths["lock"]), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        req_files = sorted(
            p for p in paths["requests"].glob("*.json") if p.is_file() and not p.name.startswith(".")
        )
        for req_file in req_files:
            req_id = sanitize_req_id(req_file.stem)
            try:
                raw_req = json.loads(req_file.read_text(encoding="utf-8"))
                if not isinstance(raw_req, dict):
                    raise ValueError("Request JSON must be an object")
                req_id = sanitize_req_id(raw_req.get("id") or req_file.stem, fallback=req_id)
                process_filter = raw_req.get("process_filter")
                since_hours_raw = raw_req.get("since_hours", 24)
                since_hours = float(since_hours_raw) if since_hours_raw is not None else None
                binary_hint = raw_req.get("binary_hint")

                resp = execute_pull_and_analyze(
                    bridge_dir=bridge_dir,
                    request_id=req_id,
                    process_filter=str(process_filter) if process_filter else None,
                    since_hours=since_hours,
                    binary_hint=str(binary_hint) if binary_hint else None,
                    extra_local_dirs=extra_local_dirs,
                    skip_usb_backends=skip_usb_backends,
                    symbolicator=symbolicator,
                )
            except Exception as exc:
                resp = {
                    "id": req_id,
                    "status": "error",
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "error": str(exc),
                }

            resp_path = paths["responses"] / f"{req_id}.json"
            _atomic_write_text(resp_path, json.dumps(resp, ensure_ascii=False, indent=2) + "\n")
            results.append(resp)

            # Archive processed request so WatchPaths doesn't re-process it
            archived = paths["processed"] / f"{int(time.time())}_{req_file.name}"
            try:
                shutil.move(str(req_file), str(archived))
            except OSError:
                try:
                    req_file.unlink()
                except OSError:
                    pass

        cleanup_expired_files(bridge_dir=bridge_dir, retention_days=retention_days)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

    return results


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Host daemon for /tmp/ios-crash-bridge")
    parser.add_argument("--bridge-dir", default=str(DEFAULT_BRIDGE_DIR), help="Exchange directory")
    parser.add_argument("--skip-usb", action="store_true", help="Skip USB pull backends")
    parser.add_argument(
        "--retention-days",
        type=float,
        default=DEFAULT_RETENTION_DAYS,
        help="Delete processed/responses/raw files older than N days (default: 7)",
    )
    args = parser.parse_args(argv)

    bridge_dir = Path(args.bridge_dir)
    ensure_bridge_layout(bridge_dir)
    processed = process_pending_requests(
        bridge_dir=bridge_dir,
        skip_usb_backends=args.skip_usb,
        retention_days=args.retention_days,
    )
    if processed:
        print(
            f"[ios-crash-bridge] processed {len(processed)} request(s): "
            + ", ".join(str(r.get("id")) for r in processed)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
