#!/usr/bin/env python3
"""Coordinate Gemini.app task dispatches with pause/resume control for gemini-allow."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import gemini_task_tracker  # noqa: E402

DEFAULT_TTL_SEC = 300.0
DEFAULT_WAIT_PAUSE_SEC = 8.0
POLL_INTERVAL_SEC = 0.15


def _real_user_home() -> Path:
    raw = str(Path.home())
    marker = "/.gemini/users/"
    if marker in raw:
        prefix = raw.split(marker, 1)[0]
        if prefix:
            return Path(prefix)
    return Path.home()


def get_paths() -> dict[str, Path]:
    """Resolve runtime state, lock, stop, and log paths from environment or defaults."""
    real_home = _real_user_home()
    local_state = real_home / ".local" / "state" / "gemini-dispatch"
    default_state = local_state if local_state.exists() else (real_home / ".gemini" / "state")
    state_dir = Path(os.environ.get("GEMINI_DISPATCH_STATE_DIR") or default_state).expanduser()
    stop_file = Path(os.environ.get("GEMINI_ALLOW_STOP_FILE") or (real_home / ".gemini-allow.STOP")).expanduser()
    log_file = Path(
        os.environ.get("GEMINI_ALLOW_LOG_FILE") or (real_home / "Library" / "Logs" / "gemini-allow.log")
    ).expanduser()
    return {
        "state_dir": state_dir,
        "queue_file": state_dir / "gemini-dispatch-queue.json",
        "lock_file": state_dir / "gemini-dispatch.lock",
        "quota_file": state_dir / "gemini-quota-state.json",
        "stop_file": stop_file,
        "log_file": log_file,
        "paused_ack_file": state_dir / "gemini-allow.paused",
        "mirror_log_file": state_dir / "gemini-allow.log",
    }


def check_proc_enabled() -> bool:
    """Return whether pgrep process probing for gemini-allow is enabled."""
    val = os.environ.get("GEMINI_ALLOW_CHECK_PROC", "1").strip().lower()
    return val not in {"0", "false", "no", "off"}


def is_gemini_allow_running() -> bool:
    """Check whether the gemini-allow daemon process is running."""
    if not check_proc_enabled():
        return True
    try:
        res = subprocess.run(
            ["pgrep", "-x", "gemini-allow"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return res.returncode == 0
    except OSError:
        return False


def is_pid_alive(pid: int) -> bool:
    """Return True if a watched process PID exists (or permission denies signaling it)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def default_state() -> dict[str, Any]:
    """Return an empty queue state structure."""
    return {
        "version": 1,
        "paused_by_guard": False,
        "manual_stop_preexisting": False,
        "updated_at": time.time(),
        "tasks": [],
    }


def load_state(queue_file: Path) -> dict[str, Any]:
    """Load queue state from disk, resetting cleanly if missing or malformed."""
    if not queue_file.exists():
        return default_state()
    try:
        raw = json.loads(queue_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_state()
        tasks = raw.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        return {
            "version": int(raw.get("version", 1)),
            "paused_by_guard": bool(raw.get("paused_by_guard", False)),
            "manual_stop_preexisting": bool(raw.get("manual_stop_preexisting", False)),
            "updated_at": float(raw.get("updated_at", time.time())),
            "tasks": [t for t in tasks if isinstance(t, dict) and isinstance(t.get("id"), str)],
        }
    except (OSError, ValueError, TypeError):
        return default_state()


def save_state(queue_file: Path, state: dict[str, Any]) -> None:
    """Atomically write queue state JSON with fsync + os.replace."""
    queue_file.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = time.time()
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".gemini-dispatch-queue.", suffix=".tmp", dir=str(queue_file.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, queue_file)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@contextlib.contextmanager
def state_lock(lock_file: Path):
    """Acquire an exclusive flock around queue and STOP file mutations."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def prune_stale(state: dict[str, Any], now: float | None = None) -> list[str]:
    """Remove expired tasks or tasks whose watched PID has died; return pruned IDs."""
    ts = time.time() if now is None else now
    kept: list[dict[str, Any]] = []
    pruned_ids: list[str] = []
    for task in state.get("tasks", []):
        task_id = str(task.get("id", ""))
        expires_at = task.get("expires_at")
        watch_pid = task.get("watch_pid")
        expired = isinstance(expires_at, (int, float)) and ts >= float(expires_at)
        dead_pid = isinstance(watch_pid, int) and not isinstance(watch_pid, bool) and not is_pid_alive(watch_pid)
        if expired or dead_pid:
            if task_id:
                pruned_ids.append(task_id)
        else:
            kept.append(task)
    state["tasks"] = kept
    return pruned_ids


def write_stop_file(stop_file: Path) -> None:
    """Create the gemini-allow STOP marker file atomically."""
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = stop_file.with_name(f".{stop_file.name}.{os.getpid()}.tmp")
    tmp.write_text("paused_by=gemini-dispatch-guard\n", encoding="utf-8")
    os.replace(tmp, stop_file)


def is_guard_owned_stop_file(stop_file: Path) -> bool:
    """Return True if stop_file exists and was written by gemini-dispatch-guard."""
    try:
        if not stop_file.is_file():
            return False
        text = stop_file.read_text(encoding="utf-8", errors="replace")
        return "paused_by=gemini-dispatch-guard" in text
    except OSError:
        return False


def remove_stop_file(stop_file: Path) -> None:
    """Remove the gemini-allow STOP marker file if present."""
    try:
        stop_file.unlink()
    except FileNotFoundError:
        pass


def get_log_offset(log_file: Path) -> int:
    """Return the current byte size of the gemini-allow log file (0 if absent)."""
    try:
        return log_file.stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return 0


def wait_for_paused_log(log_file: Path, start_offset: int, timeout_sec: float) -> bool:
    """Poll new log output until a PAUSED line is observed or timeout expires."""
    if timeout_sec <= 0:
        return False
    deadline = time.monotonic() + timeout_sec
    offset = max(0, start_offset)
    while True:
        try:
            size = log_file.stat().st_size
            if size < offset:
                offset = 0
            if size > offset:
                with open(log_file, "r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                    offset = fh.tell()
                if "PAUSED" in chunk:
                    return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(POLL_INTERVAL_SEC, max(0.01, deadline - time.monotonic())))


def wait_for_gemini_allow_quiescent(
    paths: dict[str, Path],
    log_offset: int,
    mirror_offset: int,
    stop_mtime: float,
    timeout_sec: float,
) -> bool:
    """Poll paused_ack_file and primary/mirror PAUSED logs until gemini-allow yields or timeout."""
    if timeout_sec <= 0:
        return False
    deadline = time.monotonic() + timeout_sec
    ack_file = paths.get("paused_ack_file")
    log_file = paths.get("log_file")
    mirror_file = paths.get("mirror_log_file")
    l_off = max(0, log_offset)
    m_off = max(0, mirror_offset)

    def _check_log(fpath: Path | None, offset: int) -> tuple[bool, int]:
        if fpath is None:
            return False, offset
        try:
            size = fpath.stat().st_size
            if size < offset:
                offset = 0
            if size > offset:
                with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                    offset = fh.tell()
                if "PAUSED" in chunk:
                    return True, offset
        except OSError:
            pass
        return False, offset

    while True:
        if ack_file is not None:
            try:
                st = ack_file.stat()
                if st.st_mtime >= stop_mtime - 0.1:
                    return True
            except OSError:
                pass
        hit_l, l_off = _check_log(log_file, l_off)
        if hit_l:
            return True
        hit_m, m_off = _check_log(mirror_file, m_off)
        if hit_m:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(POLL_INTERVAL_SEC, max(0.01, deadline - time.monotonic())))


def finalize_empty_queue(state: dict[str, Any], stop_file: Path) -> tuple[bool, str | None]:
    """Resume gemini-allow when queue empties unless STOP existed manually beforehand."""
    if (state.get("paused_by_guard") or is_guard_owned_stop_file(stop_file)) and not state.get("manual_stop_preexisting"):
        remove_stop_file(stop_file)
        state["paused_by_guard"] = False
        state["manual_stop_preexisting"] = False
        return True, None
    reason = "manual_stop_preexisting" if state.get("manual_stop_preexisting") else "not_paused_by_guard"
    state["paused_by_guard"] = False
    state["manual_stop_preexisting"] = False
    return False, reason


def task_ids(state: dict[str, Any]) -> list[str]:
    """Return ordered list of task IDs in the queue."""
    return [str(t["id"]) for t in state.get("tasks", [])]


def cmd_quota_check(args: argparse.Namespace) -> dict[str, Any]:
    """Check whether Gemini.app Task quota is available without touching UI."""
    res = gemini_task_tracker.check_quota_availability(
        ledger_lookback_sec=float(getattr(args, "ledger_lookback_sec", gemini_task_tracker.DEFAULT_LEDGER_LOOKBACK_SEC)),
    )
    if not res.get("available"):
        res["exit_code"] = gemini_task_tracker.EXIT_QUOTA_EXHAUSTED
    return res


def cmd_quota_mark(args: argparse.Namespace) -> dict[str, Any]:
    """Mark Gemini.app Task quota as exhausted or clear it."""
    if getattr(args, "available", False):
        state = gemini_task_tracker.clear_quota_state()
        return {"ok": True, "action": "quota-mark", "available": True, "quota_state": state}
    state = gemini_task_tracker.mark_quota_exhausted(
        reason=getattr(args, "reason", "") or "",
        source=getattr(args, "source", "") or "manual",
        reset_at=getattr(args, "reset_at", "") or "",
        cooldown_minutes=float(getattr(args, "cooldown_minutes", 240.0)),
    )
    return {"ok": True, "action": "quota-mark", "available": False, "quota_state": state}


def cmd_quota_clear(_: argparse.Namespace) -> dict[str, Any]:
    """Clear persisted Gemini.app quota exhaustion state."""
    state = gemini_task_tracker.clear_quota_state()
    return {"ok": True, "action": "quota-clear", "available": True, "quota_state": state}


def cmd_begin(args: argparse.Namespace) -> dict[str, Any]:
    """Register a dispatch task and pause gemini-allow if not already paused."""
    if not getattr(args, "ignore_quota", False):
        quota = gemini_task_tracker.check_quota_availability()
        if not quota.get("available"):
            return {
                "ok": False,
                "action": "begin",
                "blocked_by_quota": True,
                "exit_code": gemini_task_tracker.EXIT_QUOTA_EXHAUSTED,
                "available": False,
                "quota": quota,
            }

    paths = get_paths()
    dispatch_id = args.id or f"dsp-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    now = time.time()
    ttl = max(1.0, float(args.ttl))
    need_wait_pause = False
    log_offset = 0
    mirror_offset = 0
    stop_mtime = now

    with state_lock(paths["lock_file"]):
        state = load_state(paths["queue_file"])
        pruned_ids = prune_stale(state, now=now)

        if not state["tasks"]:
            stop_exists = paths["stop_file"].exists()
            if stop_exists and not state.get("paused_by_guard") and not is_guard_owned_stop_file(paths["stop_file"]):
                state["manual_stop_preexisting"] = True
                state["paused_by_guard"] = False
            else:
                log_offset = get_log_offset(paths["log_file"])
                mirror_offset = get_log_offset(paths["mirror_log_file"])
                write_stop_file(paths["stop_file"])
                try:
                    stop_mtime = paths["stop_file"].stat().st_mtime
                except OSError:
                    stop_mtime = time.time()
                state["manual_stop_preexisting"] = False
                state["paused_by_guard"] = True
                need_wait_pause = True
        else:
            if state.get("paused_by_guard") and not paths["stop_file"].exists():
                log_offset = get_log_offset(paths["log_file"])
                mirror_offset = get_log_offset(paths["mirror_log_file"])
                write_stop_file(paths["stop_file"])
                try:
                    stop_mtime = paths["stop_file"].stat().st_mtime
                except OSError:
                    stop_mtime = time.time()
                need_wait_pause = True

        entry: dict[str, Any] = {
            "id": dispatch_id,
            "title": args.title or "",
            "owner": args.owner or "",
            "watch_pid": args.watch_pid,
            "created_at": now,
            "expires_at": now + ttl,
        }
        updated = False
        for idx, existing in enumerate(state["tasks"]):
            if existing.get("id") == dispatch_id:
                entry["created_at"] = float(existing.get("created_at", now))
                state["tasks"][idx] = entry
                updated = True
                break
        if not updated:
            state["tasks"].append(entry)

        save_state(paths["queue_file"], state)
        remaining = task_ids(state)
        paused_by_guard = bool(state["paused_by_guard"])
        manual_preexisting = bool(state["manual_stop_preexisting"])
        paused = paths["stop_file"].exists()

    running = is_gemini_allow_running()
    settled = True
    if need_wait_pause and running:
        settled = wait_for_gemini_allow_quiescent(
            paths,
            log_offset,
            mirror_offset,
            stop_mtime,
            float(args.wait_pause),
        )
        if not settled:
            sys.stderr.write("[gemini-dispatch-guard] WARNING: gemini-allow did not confirm pause within timeout; STOP file remains on disk and running/*.json guard is active\n")

    return {
        "ok": True,
        "action": "begin",
        "id": dispatch_id,
        "active_count": len(remaining),
        "remaining_ids": remaining,
        "paused": paused,
        "paused_by_guard": paused_by_guard,
        "manual_stop_preexisting": manual_preexisting,
        "gemini_allow_running": running,
        "gemini_allow_settled": settled,
        "pruned_ids": pruned_ids,
    }


def cmd_end(args: argparse.Namespace) -> dict[str, Any]:
    """Complete a dispatch task and hand off or resume gemini-allow if queue is empty."""
    paths = get_paths()
    now = time.time()
    ended_entry: dict[str, Any] | None = None
    with state_lock(paths["lock_file"]):
        state = load_state(paths["queue_file"])
        pruned_ids = prune_stale(state, now=now)
        before = len(state["tasks"])
        kept_tasks: list[dict[str, Any]] = []
        for task in state["tasks"]:
            if task.get("id") == args.id:
                ended_entry = task
            else:
                kept_tasks.append(task)
        state["tasks"] = kept_tasks
        removed = len(state["tasks"]) < before
        remaining = task_ids(state)

        resumed = False
        reason: str | None = None
        handoff_to: str | None = None
        if remaining:
            handoff_to = remaining[0]
            reason = "remaining_tasks"
            if state.get("paused_by_guard") and not paths["stop_file"].exists():
                write_stop_file(paths["stop_file"])
        else:
            resumed, reason = finalize_empty_queue(state, paths["stop_file"])

        save_state(paths["queue_file"], state)
        paused = paths["stop_file"].exists()

    tracked_task: dict[str, Any] | None = None
    conv_id = getattr(args, "conversation_id", "") or ""
    should_track = bool(getattr(args, "track", False) or conv_id)
    if should_track:
        title = getattr(args, "title", "") or (ended_entry.get("title", "") if ended_entry else "")
        owner = getattr(args, "owner", "") or (ended_entry.get("owner", "") if ended_entry else "")
        tracked_task = gemini_task_tracker.register_task_entry(
            conversation_id=conv_id,
            title=title,
            worktree=getattr(args, "worktree", "") or "",
            branch=getattr(args, "branch", "") or "",
            owner=owner,
            status="进行中",
            notes=getattr(args, "notes", "") or "",
        )

    result: dict[str, Any] = {
        "ok": True,
        "action": "end",
        "id": args.id,
        "removed": removed,
        "resumed": resumed,
        "reason": reason,
        "remaining_count": len(remaining),
        "remaining_ids": remaining,
        "handoff_to": handoff_to,
        "paused": paused,
        "pruned_ids": pruned_ids,
    }
    if tracked_task is not None:
        result["tracked_task"] = tracked_task
    return result


def cmd_heartbeat(args: argparse.Namespace) -> dict[str, Any]:
    """Extend the TTL of an active dispatch task."""
    paths = get_paths()
    now = time.time()
    ttl = max(1.0, float(args.ttl))
    found = False
    expires_at: float | None = None

    with state_lock(paths["lock_file"]):
        state = load_state(paths["queue_file"])
        pruned_ids = prune_stale(state, now=now)
        for task in state["tasks"]:
            if task.get("id") == args.id:
                expires_at = now + ttl
                task["expires_at"] = expires_at
                found = True
                break
        if found or pruned_ids:
            save_state(paths["queue_file"], state)
        remaining = task_ids(state)

    return {
        "ok": found,
        "action": "heartbeat",
        "id": args.id,
        "found": found,
        "expires_at": expires_at,
        "active_count": len(remaining),
        "remaining_ids": remaining,
        "pruned_ids": pruned_ids,
    }


def cmd_status(_: argparse.Namespace) -> dict[str, Any]:
    """Inspect queue state, expired entries, STOP file, and gemini-allow status without mutating."""
    paths = get_paths()
    now = time.time()
    with state_lock(paths["lock_file"]):
        state = load_state(paths["queue_file"])
        active_tasks: list[dict[str, Any]] = []
        stale_ids: list[str] = []
        for task in state.get("tasks", []):
            expires_at = task.get("expires_at")
            watch_pid = task.get("watch_pid")
            expired = isinstance(expires_at, (int, float)) and now >= float(expires_at)
            dead_pid = isinstance(watch_pid, int) and not isinstance(watch_pid, bool) and not is_pid_alive(watch_pid)
            if expired or dead_pid:
                stale_ids.append(str(task.get("id", "")))
            else:
                active_tasks.append(task)

    return {
        "ok": True,
        "action": "status",
        "queue_file": str(paths["queue_file"]),
        "stop_file": str(paths["stop_file"]),
        "paused": paths["stop_file"].exists(),
        "paused_by_guard": bool(state.get("paused_by_guard")),
        "manual_stop_preexisting": bool(state.get("manual_stop_preexisting")),
        "gemini_allow_running": is_gemini_allow_running(),
        "active_count": len(active_tasks),
        "tasks": active_tasks,
        "stale_ids": stale_ids,
    }


def cmd_prune(_: argparse.Namespace) -> dict[str, Any]:
    """Clean stale tasks and resume gemini-allow if queue becomes empty."""
    paths = get_paths()
    now = time.time()
    with state_lock(paths["lock_file"]):
        state = load_state(paths["queue_file"])
        pruned_ids = prune_stale(state, now=now)
        remaining = task_ids(state)
        resumed = False
        reason: str | None = None
        if not remaining:
            if state.get("paused_by_guard") or state.get("manual_stop_preexisting") or is_guard_owned_stop_file(paths["stop_file"]):
                resumed, reason = finalize_empty_queue(state, paths["stop_file"])
        else:
            reason = "remaining_tasks"
        save_state(paths["queue_file"], state)
        paused = paths["stop_file"].exists()

    return {
        "ok": True,
        "action": "prune",
        "pruned_ids": pruned_ids,
        "remaining_count": len(remaining),
        "remaining_ids": remaining,
        "resumed": resumed,
        "reason": reason,
        "paused": paused,
    }


def cmd_clear(args: argparse.Namespace) -> dict[str, Any]:
    """Force-clear all queued dispatch tasks and optionally remove manual STOP."""
    if not args.force:
        return {"ok": False, "action": "clear", "error": "--force is required"}
    paths = get_paths()
    with state_lock(paths["lock_file"]):
        state = load_state(paths["queue_file"])
        cleared_ids = task_ids(state)
        state["tasks"] = []
        if args.resume_manual:
            remove_stop_file(paths["stop_file"])
            state["paused_by_guard"] = False
            state["manual_stop_preexisting"] = False
            resumed = True
            reason = "resume_manual"
        else:
            resumed, reason = finalize_empty_queue(state, paths["stop_file"])
        save_state(paths["queue_file"], state)
        paused = paths["stop_file"].exists()

    return {
        "ok": True,
        "action": "clear",
        "cleared_ids": cleared_ids,
        "resumed": resumed,
        "reason": reason,
        "paused": paused,
    }


def cmd_run(args: argparse.Namespace) -> int:
    """Wrap a command with begin/end lifecycle and watched PID cleanup."""
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print(json.dumps({"ok": False, "action": "run", "error": "missing command after --"}), file=sys.stderr)
        return 2

    dispatch_id = args.id or f"dsp-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    begin_args = argparse.Namespace(
        id=dispatch_id,
        title=args.title,
        owner=args.owner,
        ttl=args.ttl,
        watch_pid=os.getpid(),
        wait_pause=args.wait_pause,
    )
    cmd_begin(begin_args)

    ended = False
    child_proc: subprocess.Popen[bytes] | None = None

    def finish() -> None:
        nonlocal ended
        if not ended:
            ended = True
            cmd_end(argparse.Namespace(id=dispatch_id))

    def handle_signal(signum: int, _frame: Any) -> None:
        if child_proc is not None and child_proc.poll() is None:
            with contextlib.suppress(OSError):
                child_proc.send_signal(signum)
        finish()
        raise SystemExit(128 + signum)

    old_int = signal.signal(signal.SIGINT, handle_signal)
    old_term = signal.signal(signal.SIGTERM, handle_signal)
    try:
        child_proc = subprocess.Popen(command)
        return child_proc.wait()
    except OSError as exc:
        print(json.dumps({"ok": False, "action": "run", "id": dispatch_id, "error": str(exc)}), file=sys.stderr)
        return 127 if exc.errno == errno.ENOENT else 126
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)
        finish()


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="gemini-dispatch-guard",
        description="Coordinate Gemini.app task dispatches with pause/last-out-resume control for gemini-allow.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_begin = sub.add_parser("begin", help="Pause gemini-allow (if needed) and register a dispatch task.")
    p_begin.add_argument("--id", help="Explicit dispatch task ID.")
    p_begin.add_argument("--title", default="", help="Canonical task title.")
    p_begin.add_argument("--owner", default="", help="Owner identifier or conversation ID.")
    p_begin.add_argument("--ttl", type=float, default=DEFAULT_TTL_SEC, help="Task TTL in seconds (default: 300).")
    p_begin.add_argument("--watch-pid", type=int, default=None, help="Optional long-lived PID to watch for liveness.")
    p_begin.add_argument(
        "--wait-pause",
        type=float,
        default=DEFAULT_WAIT_PAUSE_SEC,
        help="Seconds to wait for gemini-allow quiescent handshake when newly pausing (default: 8.0).",
    )
    p_begin.add_argument(
        "--ignore-quota",
        action="store_true",
        help="Bypass quota pre-check (only for non-dispatch Workflow C rename/cleanup).",
    )

    p_end = sub.add_parser("end", help="Finish a dispatch UI lock and optionally register persistent task tracking.")
    p_end.add_argument("--id", required=True, help="Dispatch task ID returned by begin.")
    p_end.add_argument("--track", action="store_true", help="Register the dispatched task into persistent task tracking.")
    p_end.add_argument("--conversation-id", default="", help="Gemini sidebar conversation ID (implies --track).")
    p_end.add_argument("--title", default="", help="Canonical [状态][项目]<内容> title (defaults to begin title).")
    p_end.add_argument("--worktree", default="", help="Optional git worktree path for patrol checks.")
    p_end.add_argument("--branch", default="", help="Optional git branch name.")
    p_end.add_argument("--owner", default="", help="Caller conversation ID or owner (defaults to begin owner).")
    p_end.add_argument("--notes", default="", help="Optional notes for the tracked task.")

    p_hb = sub.add_parser("heartbeat", help="Refresh TTL of an active dispatch task.")
    p_hb.add_argument("--id", required=True, help="Dispatch task ID.")
    p_hb.add_argument("--ttl", type=float, default=DEFAULT_TTL_SEC, help="New TTL in seconds (default: 300).")

    sub.add_parser("status", help="Show current dispatch queue and gemini-allow pause state.")
    sub.add_parser("prune", help="Prune expired or dead-PID tasks and resume if queue empties.")

    p_clear = sub.add_parser("clear", help="Force-clear all queued tasks.")
    p_clear.add_argument("--force", action="store_true", help="Confirm clearing all queued tasks.")
    p_clear.add_argument("--resume-manual", action="store_true", help="Also remove pre-existing manual STOP file.")

    p_qcheck = sub.add_parser("quota-check", help="Check whether Gemini.app Task quota is available (exit 40 if exhausted).")
    p_qcheck.add_argument(
        "--ledger-lookback-sec",
        type=float,
        default=gemini_task_tracker.DEFAULT_LEDGER_LOOKBACK_SEC,
        help="Lookback window in seconds for recent quota-exhaustion task closures (default: 14400).",
    )

    p_qmark = sub.add_parser("quota-mark", help="Persist Gemini.app Task quota exhaustion or reset state.")
    qgroup = p_qmark.add_mutually_exclusive_group(required=True)
    qgroup.add_argument("--exhausted", action="store_true", help="Mark quota as exhausted.")
    qgroup.add_argument("--available", action="store_true", help="Mark quota as available again.")
    p_qmark.add_argument("--reset-at", default="", help="Optional ISO-8601 reset timestamp.")
    p_qmark.add_argument("--cooldown-minutes", type=float, default=240.0, help="Cooldown minutes when reset-at omitted (default: 240).")
    p_qmark.add_argument("--reason", default="", help="Human-readable quota exhaustion reason.")
    p_qmark.add_argument("--source", default="manual", help="Source of the quota signal.")

    sub.add_parser("quota-clear", help="Clear persisted Gemini.app quota exhaustion state.")

    p_reg = sub.add_parser("register-task", help="Register a dispatched Gemini task for periodic patrol.")
    p_reg.add_argument("--id", help="Explicit tracker task ID.")
    p_reg.add_argument("--conversation-id", default="", help="Gemini sidebar conversation ID.")
    p_reg.add_argument("--title", default="", help="Canonical [状态][项目]<内容> title.")
    p_reg.add_argument("--worktree", default="", help="Optional git worktree path.")
    p_reg.add_argument("--branch", default="", help="Optional git branch name.")
    p_reg.add_argument("--owner", default="", help="Owner identifier.")
    p_reg.add_argument("--status", default="进行中", choices=list(gemini_task_tracker.ACTIVE_STATUSES), help="Active status.")
    p_reg.add_argument("--notes", default="", help="Optional task notes.")

    p_patrol = sub.add_parser("patrol", help="Patrol Gemini.app sidebar read-only for tracked tasks.")
    p_patrol.add_argument("--fixture", help="Optional JSON file mocking get_window_state for testing.")

    p_tasks = sub.add_parser("tasks", help="List tracked dispatched Gemini tasks.")
    p_tasks.add_argument("--all", action="store_true", help="Include closed terminal tasks.")

    p_close_task = sub.add_parser("close-task", help="Close a tracked task ONLY when it reached a terminal state.")
    p_close_task.add_argument("--id", required=True, help="Task ID or conversation ID.")
    p_close_task.add_argument("--status", required=True, help=f"Terminal status ({'/'.join(gemini_task_tracker.TERMINAL_STATUSES)}).")
    p_close_task.add_argument("--summary", default="", help="Short terminal summary.")
    p_close_task.add_argument("--verify-sidebar", action="store_true", help="Verify sidebar title is terminal and not In progress.")
    p_close_task.add_argument("--fixture", help="Optional JSON file mocking get_window_state for testing.")

    p_reopen_task = sub.add_parser("reopen-task", help="Reopen a closed tracked task.")
    p_reopen_task.add_argument("--id", required=True, help="Task ID or conversation ID.")
    p_reopen_task.add_argument("--status", default="进行中", choices=list(gemini_task_tracker.ACTIVE_STATUSES), help="Active status.")
    p_reopen_task.add_argument("--notes", default="", help="Optional reopen notes.")

    p_run = sub.add_parser("run", help="Run a command wrapped with begin and guaranteed end cleanup.")
    p_run.add_argument("--id", help="Explicit dispatch task ID.")
    p_run.add_argument("--title", default="", help="Canonical task title.")
    p_run.add_argument("--owner", default="", help="Owner identifier.")
    p_run.add_argument("--ttl", type=float, default=DEFAULT_TTL_SEC, help="Task TTL in seconds (default: 300).")
    p_run.add_argument(
        "--wait-pause",
        type=float,
        default=DEFAULT_WAIT_PAUSE_SEC,
        help="Seconds to wait for gemini-allow quiescent handshake (default: 8.0).",
    )
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="Command after -- to execute.")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "run":
        return cmd_run(args)

    tracker_handlers = {
        "register-task": gemini_task_tracker.cmd_register,
        "patrol": gemini_task_tracker.cmd_patrol,
        "tasks": gemini_task_tracker.cmd_list,
        "close-task": gemini_task_tracker.cmd_close,
        "reopen-task": gemini_task_tracker.cmd_reopen,
    }
    if args.subcommand in tracker_handlers:
        exit_code, result = tracker_handlers[args.subcommand](args)
        print(json.dumps(result, ensure_ascii=False))
        return exit_code

    handlers = {
        "begin": cmd_begin,
        "end": cmd_end,
        "heartbeat": cmd_heartbeat,
        "status": cmd_status,
        "prune": cmd_prune,
        "clear": cmd_clear,
        "quota-check": cmd_quota_check,
        "quota-mark": cmd_quota_mark,
        "quota-clear": cmd_quota_clear,
    }
    result = handlers[args.subcommand](args)
    exit_code = result.pop("exit_code", None)
    print(json.dumps(result, ensure_ascii=False))
    if isinstance(exit_code, int):
        return exit_code
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
