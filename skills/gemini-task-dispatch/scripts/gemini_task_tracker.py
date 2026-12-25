#!/usr/bin/env python3
"""Persistent lifecycle tracker and read-only patrol for dispatched Gemini.app tasks."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

APPLE_EPOCH_OFFSET = 978307200.0

ACTIVE_STATUSES = ("待开始", "进行中")
TERMINAL_STATUSES = ("已完成", "已完结", "已废弃", "阻塞")
ALL_STATUSES = ACTIVE_STATUSES + TERMINAL_STATUSES

DEFAULT_QUOTA_COOLDOWN_SEC = 4 * 3600
DEFAULT_LEDGER_LOOKBACK_SEC = 4 * 3600
DEFAULT_STALE_RECONCILE_SEC = 4 * 3600
EXIT_QUOTA_EXHAUSTED = 40
QUOTA_EXHAUSTED_RE = re.compile(
    r"额度耗尽|额度已用完|无额度|没有额度|达到.*上限|usage limit|quota.*exhausted|Tasks will be available again|任务将于.*恢复",
    re.IGNORECASE,
)

TITLE_RE = re.compile(r"^\[(待开始|进行中|已完成|已完结|已废弃|阻塞)\]\[([^\]]+)\](.+)$")
SIDEBAR_ROW_RE = re.compile(
    r"AXButton \((?P<label>.+?)\)\s+\[id=sidebar\.conversation\.(?P<conv_id>c_[A-Za-z0-9_]+)\b"
)

UI_SUFFIXES: list[tuple[str, str]] = [
    (", In progress", "in_progress"),
    ("，进行中", "in_progress"),
    (", Needs attention", "needs_attention"),
    ("，需要注意", "needs_attention"),
    (", Ready", "ready"),
    ("，就绪", "ready"),
]

EXIT_ALL_TERMINAL = 0
EXIT_STILL_RUNNING = 10
EXIT_ACTIONABLE = 20
EXIT_UNAVAILABLE = 30
EXIT_REJECTED = 2


def _real_user_home() -> Path:
    raw = str(Path.home())
    marker = "/.gemini/users/"
    if marker in raw:
        prefix = raw.split(marker, 1)[0]
        if prefix:
            return Path(prefix)
    return Path.home()


def get_paths() -> dict[str, Path]:
    """Resolve ledger, lock, and optional fixture paths from environment or defaults."""
    real_home = _real_user_home()
    local_state = real_home / ".local" / "state" / "gemini-dispatch"
    default_state = local_state if local_state.exists() else (real_home / ".gemini" / "state")
    state_dir = Path(os.environ.get("GEMINI_DISPATCH_STATE_DIR") or default_state).expanduser()
    return {
        "state_dir": state_dir,
        "ledger_file": state_dir / "gemini-dispatched-tasks.json",
        "lock_file": state_dir / "gemini-dispatched-tasks.lock",
        "quota_file": state_dir / "gemini-quota-state.json",
    }


def parse_iso_timestamp(value: str | None) -> float | None:
    """Parse an ISO-8601 timestamp string into epoch seconds, or return None."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


def load_quota_state(quota_file: Path) -> dict[str, Any]:
    """Load persisted quota state JSON, returning a clean default when absent."""
    if not quota_file.exists():
        return {"version": 1, "exhausted": False}
    try:
        raw = json.loads(quota_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"version": 1, "exhausted": False}
        return raw
    except (OSError, ValueError, TypeError):
        return {"version": 1, "exhausted": False}


def save_quota_state(quota_file: Path, state: dict[str, Any]) -> None:
    """Atomically write quota state JSON with fsync + os.replace."""
    quota_file.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".gemini-quota-state.", suffix=".tmp", dir=str(quota_file.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, quota_file)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def mark_quota_exhausted(
    *,
    reason: str = "",
    source: str = "manual",
    reset_at: str = "",
    cooldown_minutes: float = 240.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Persist Gemini.app Task quota exhaustion state."""
    paths = get_paths()
    ts = time.time() if now is None else now
    parsed_reset = parse_iso_timestamp(reset_at)
    if parsed_reset is not None and parsed_reset > ts:
        expires_at = parsed_reset
    else:
        expires_at = ts + max(60.0, float(cooldown_minutes) * 60.0)
    state: dict[str, Any] = {
        "version": 1,
        "exhausted": True,
        "marked_at": ts,
        "expires_at": expires_at,
        "reset_at": reset_at or None,
        "reason": reason,
        "source": source,
    }
    with ledger_lock(paths["lock_file"]):
        save_quota_state(paths["quota_file"], state)
    return state


def clear_quota_state(*, now: float | None = None) -> dict[str, Any]:
    """Reset quota exhaustion state and record cleared_at to ignore older ledger closures."""
    paths = get_paths()
    ts = time.time() if now is None else now
    state = {
        "version": 1,
        "exhausted": False,
        "cleared_at": ts,
    }
    with ledger_lock(paths["lock_file"]):
        save_quota_state(paths["quota_file"], state)
    return state




def _resolve_real_user_home() -> Path:
    import pwd
    with contextlib.suppress(Exception):
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    return Path.home()


def is_ignore_quota_enabled(state_dir: Path | None = None) -> tuple[bool, str]:
    """Check whether IGNORE_QUOTA is active via env, queue-config.json, marker file, or ~/.gemini-allow.conf."""
    raw_env = os.environ.get("GEMINI_IGNORE_QUOTA", "").strip().lower()
    if raw_env in ("1", "true", "yes", "on"):
        return True, "env"
    if raw_env in ("0", "false", "no", "off"):
        return False, "env"
    sdir = state_dir or get_paths()["state_dir"]
    qcfg_path = sdir / "queue-config.json"
    if qcfg_path.exists():
        with contextlib.suppress(OSError, ValueError, TypeError):
            qcfg = json.loads(qcfg_path.read_text(encoding="utf-8"))
            if isinstance(qcfg, dict) and isinstance(qcfg.get("ignore_quota"), bool):
                return bool(qcfg["ignore_quota"]), "queue_config"
    # In isolated unit tests (custom GEMINI_DISPATCH_STATE_DIR outside default state dirs), only check state_dir/env unless default state_dir or isolated HOME
    home_candidates: list[Path] = [Path.home()]
    default_state_dirs = {
        (Path.home() / ".gemini" / "state").resolve(),
        (Path.home() / ".local" / "state" / "gemini-dispatch").resolve(),
        (_resolve_real_user_home() / ".local" / "state" / "gemini-dispatch").resolve(),
    }
    if sdir.resolve() in default_state_dirs and _resolve_real_user_home() not in home_candidates:
        home_candidates.append(_resolve_real_user_home())
    for h in home_candidates:
        marker = h / ".gemini-allow.IGNORE_QUOTA"
        if marker.exists():
            with contextlib.suppress(OSError):
                txt = marker.read_text(encoding="utf-8").strip().lower()
                if txt in ("0", "false", "no", "off"):
                    return False, "marker_file"
            return True, "marker_file"
    for h in home_candidates:
        conf = h / ".gemini-allow.conf"
        if conf.exists():
            with contextlib.suppress(OSError):
                val = None
                for line in conf.read_text(encoding="utf-8").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    if k.strip() == "IGNORE_QUOTA":
                        val = v.split("#", 1)[0].strip().strip('"').strip("'").lower()
                if val in ("1", "true", "yes", "on"):
                    return True, "conf"
                if val in ("0", "false", "no", "off"):
                    return False, "conf"
    return False, "default"


def check_quota_availability(
    *,
    ledger_lookback_sec: float = DEFAULT_LEDGER_LOOKBACK_SEC,
    now: float | None = None,
) -> dict[str, Any]:
    """Check whether Gemini.app Task quota is believed available without touching UI."""
    paths = get_paths()
    ign, ign_src = is_ignore_quota_enabled(paths["state_dir"])
    if ign:
        return {"ok": True, "action": "quota-check", "available": True, "ignored": True, "source": f"ignore_quota:{ign_src}"}
    ts = time.time() if now is None else now
    with ledger_lock(paths["lock_file"]):
        qstate = load_quota_state(paths["quota_file"])
        cleared_at = float(qstate.get("cleared_at") or 0.0)
        if qstate.get("exhausted"):
            expires_at = qstate.get("expires_at")
            parsed_reset = parse_iso_timestamp(qstate.get("reset_at"))
            effective_expiry = None
            if isinstance(expires_at, (int, float)):
                effective_expiry = float(expires_at)
            if parsed_reset is not None:
                effective_expiry = parsed_reset
            if effective_expiry is not None and ts < effective_expiry:
                return {
                    "ok": True,
                    "action": "quota-check",
                    "available": False,
                    "source": "quota_state",
                    "reason": qstate.get("reason") or "Gemini.app Task quota marked exhausted",
                    "reset_at": qstate.get("reset_at"),
                    "expires_at": effective_expiry,
                    "remaining_sec": round(effective_expiry - ts, 1),
                    "marked_at": qstate.get("marked_at"),
                }
            # Expired: auto-clear persisted exhausted flag
            save_quota_state(paths["quota_file"], {"version": 1, "exhausted": False, "cleared_at": ts})
            cleared_at = ts

        ledger = load_ledger(paths["ledger_file"])
        cutoff = ts - max(0.0, float(ledger_lookback_sec))
        for task in reversed(ledger.get("tasks", [])):
            if not task.get("closed"):
                continue
            closed_at = float(task.get("closed_at") or task.get("updated_at") or 0.0)
            if closed_at <= cleared_at or closed_at < cutoff:
                continue
            summary = str(task.get("close_summary") or "")
            notes = str(task.get("notes") or "")
            if QUOTA_EXHAUSTED_RE.search(summary) or QUOTA_EXHAUSTED_RE.search(notes):
                return {
                    "ok": True,
                    "action": "quota-check",
                    "available": False,
                    "source": "recent_ledger_closure",
                    "reason": summary or notes,
                    "task_id": task.get("id"),
                    "closed_at": closed_at,
                    "expires_at": closed_at + float(ledger_lookback_sec),
                    "remaining_sec": round((closed_at + float(ledger_lookback_sec)) - ts, 1),
                }

    return {
        "ok": True,
        "action": "quota-check",
        "available": True,
        "source": "clear",
    }


def default_ledger() -> dict[str, Any]:
    """Return an empty task ledger structure."""
    return {
        "version": 1,
        "updated_at": time.time(),
        "tasks": [],
    }


@contextlib.contextmanager
def ledger_lock(lock_file: Path):
    """Acquire an exclusive flock around ledger mutations."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_ledger(ledger_file: Path) -> dict[str, Any]:
    """Load task ledger from disk, resetting cleanly if missing or malformed."""
    if not ledger_file.exists():
        return default_ledger()
    try:
        raw = json.loads(ledger_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_ledger()
        tasks = raw.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        return {
            "version": int(raw.get("version", 1)),
            "updated_at": float(raw.get("updated_at", time.time())),
            "tasks": [t for t in tasks if isinstance(t, dict) and isinstance(t.get("id"), str)],
        }
    except (OSError, ValueError, TypeError):
        return default_ledger()


def save_ledger(ledger_file: Path, ledger: dict[str, Any]) -> None:
    """Atomically write task ledger JSON with fsync + os.replace."""
    ledger_file.parent.mkdir(parents=True, exist_ok=True)
    ledger["updated_at"] = time.time()
    payload = json.dumps(ledger, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".gemini-dispatched-tasks.", suffix=".tmp", dir=str(ledger_file.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, ledger_file)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    with contextlib.suppress(Exception):
        sync_task_board(ledger_file.parent)


def parse_title_status(title: str) -> str | None:
    """Extract canonical [状态] tag from a conversation title, if present."""
    match = TITLE_RE.match(title.strip())
    return match.group(1) if match else None


def parse_sidebar_label(raw_label: str) -> tuple[str, str, str | None]:
    """Split a sidebar AXButton label into (clean_title, ui_state, title_status)."""
    cleaned = raw_label.strip()
    ui_state = "idle"
    for suffix, state in UI_SUFFIXES:
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip()
            ui_state = state
            break
    return cleaned, ui_state, parse_title_status(cleaned)


def parse_sidebar_tree(tree_markdown: str) -> dict[str, dict[str, Any]]:
    """Parse `sidebar.conversation.*` rows from cua-driver `tree_markdown`."""
    rows: dict[str, dict[str, Any]] = {}
    for line in tree_markdown.splitlines():
        match = SIDEBAR_ROW_RE.search(line)
        if not match:
            continue
        conv_id = match.group("conv_id")
        raw_label = match.group("label")
        title, ui_state, title_status = parse_sidebar_label(raw_label)
        rows[conv_id] = {
            "conversation_id": conv_id,
            "raw_label": raw_label,
            "title": title,
            "ui_state": ui_state,
            "title_status": title_status,
        }
    return rows


def run_cua_call(tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Invoke `cua-driver call <tool> <json>` and parse JSON stdout."""
    cua_bin = os.environ.get("CUA_DRIVER_BIN") or "cua-driver"
    proc = subprocess.run(
        [cua_bin, "call", tool, json.dumps(payload, ensure_ascii=False)],
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cua-driver {tool} failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    stdout = proc.stdout.strip()
    if not stdout:
        raise RuntimeError(f"cua-driver {tool} returned empty output")
    return json.loads(stdout)


def _resolve_gemini_allow_bin() -> str | None:
    real_home = _real_user_home()
    candidates = [
        os.environ.get("GEMINI_ALLOW_BIN") or "",
        shutil.which("gemini-allow") or "",
        str(real_home / ".local" / "bin" / "gemini-allow"),
        str(Path.home() / ".local" / "bin" / "gemini-allow"),
    ]
    for cand in candidates:
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def probe_sidebar_native_ax() -> dict[str, Any] | None:
    """Read Gemini.app sidebar rows via native `gemini-allow --list-sidebar` (zero cua-driver)."""
    if os.environ.get("GEMINI_TRACKER_FORCE_CUA") == "1":
        return None
    bin_path = _resolve_gemini_allow_bin()
    if not bin_path:
        return None
    env = os.environ.copy()
    if "/.gemini/users/" in env.get("HOME", ""):
        env["HOME"] = str(_real_user_home())
    try:
        proc = subprocess.run(
            [bin_path, "--list-sidebar"],
            text=True,
            capture_output=True,
            check=False,
            timeout=6,
            env=env,
        )
    except Exception as exc:
        if os.environ.get("GEMINI_TRACKER_ALLOW_CUA_FALLBACK") == "1":
            return None
        return {"ok": False, "state": "ax_unavailable", "reason": f"gemini-allow --list-sidebar failed: {exc}", "rows": {}}

    raw_out = (proc.stdout or "").strip()
    data: dict[str, Any] | None = None
    if raw_out:
        with contextlib.suppress(ValueError):
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                data = parsed

    if isinstance(data, dict) and data.get("ok") and isinstance(data.get("rows"), list):
        rows: dict[str, dict[str, Any]] = {}
        for item in data["rows"]:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("conversation_id") or "").strip()
            if not cid:
                continue
            raw_label = str(item.get("raw_label") or item.get("title") or "").strip()
            title, ui_state, title_status = parse_sidebar_label(raw_label)
            rows[cid] = {
                "conversation_id": cid,
                "raw_label": raw_label,
                "title": title,
                "ui_state": ui_state,
                "title_status": title_status,
            }
        return {"ok": True, "state": "ok", "pid": data.get("pid"), "window_id": None, "rows": rows}

    code = str((data or {}).get("code") or "").strip()
    err_detail = str((data or {}).get("error") or (proc.stderr or "").strip() or code or f"rc={proc.returncode}")
    if code in ("gemini_not_running", "no_chat_window"):
        return {"ok": False, "state": "gemini_not_running", "reason": code, "rows": {}}
    if code == "accessibility_not_trusted":
        return {"ok": False, "state": "ax_unavailable", "reason": code, "rows": {}}
    if os.environ.get("GEMINI_TRACKER_ALLOW_CUA_FALLBACK") == "1":
        return None
    return {"ok": False, "state": "ax_error", "reason": err_detail, "rows": {}}


def probe_sidebar(fixture_path: str | None = None) -> dict[str, Any]:
    """Read Gemini.app sidebar rows in read-only mode (native AX closed-loop; cua-driver only on explicit opt-in)."""
    resolved_fixture = fixture_path or os.environ.get("GEMINI_PATROL_FIXTURE")
    if resolved_fixture:
        raw = json.loads(Path(resolved_fixture).read_text(encoding="utf-8"))
        if raw.get("degraded"):
            reason = str(raw.get("degraded_reason") or "degraded")
            state = "screen_locked" if "screen_locked" in reason else "degraded"
            return {"ok": False, "state": state, "reason": reason, "rows": {}}
        if isinstance(raw.get("windows"), list) and not raw["windows"]:
            return {"ok": False, "state": "gemini_not_running", "reason": "no_windows", "rows": {}}
        tree_md = str(raw.get("tree_markdown") or "")
        return {
            "ok": True,
            "state": "ok",
            "pid": raw.get("pid"),
            "window_id": raw.get("window_id"),
            "rows": parse_sidebar_tree(tree_md),
        }

    native = probe_sidebar_native_ax()
    if native is not None:
        return native

    allow_cua = os.environ.get("GEMINI_TRACKER_FORCE_CUA") == "1" or os.environ.get("GEMINI_TRACKER_ALLOW_CUA_FALLBACK") == "1"
    if not allow_cua:
        return {"ok": False, "state": "ax_unavailable", "reason": "gemini-allow --list-sidebar unavailable", "rows": {}}

    real_home = _real_user_home()
    cua_bin = (
        os.environ.get("CUA_DRIVER_BIN")
        or shutil.which("cua-driver")
        or str(real_home / ".local" / "bin" / "cua-driver")
        or str(Path.home() / ".local" / "bin" / "cua-driver")
    )
    if not (cua_bin and os.access(cua_bin, os.X_OK)):
        return {"ok": False, "state": "ax_unavailable", "reason": "gemini-allow --list-sidebar unavailable and cua-driver not installed", "rows": {}}

    try:
        win_data = run_cua_call("list_windows", {"app": "com.google.GeminiMacOS"})
    except Exception as exc:
        return {"ok": False, "state": "cua_error", "reason": str(exc), "rows": {}}

    windows = win_data.get("windows") or []
    if not windows:
        return {"ok": False, "state": "gemini_not_running", "reason": "no_windows", "rows": {}}

    chosen = next((w for w in windows if w.get("is_on_screen")), windows[0])
    pid = chosen.get("pid")
    window_id = chosen.get("window_id")
    try:
        state_data = run_cua_call(
            "get_window_state",
            {
                "pid": pid,
                "window_id": window_id,
                "include_screenshot": False,
                "query": "sidebar.conversation.",
                "timeout_ms": 3000,
            },
        )
    except Exception as exc:
        return {"ok": False, "state": "cua_error", "reason": str(exc), "rows": {}}

    if state_data.get("degraded"):
        reason = str(state_data.get("degraded_reason") or "degraded")
        state = "screen_locked" if "screen_locked" in reason else "degraded"
        return {"ok": False, "state": state, "reason": reason, "rows": {}}

    tree_md = str(state_data.get("tree_markdown") or "")
    rows = parse_sidebar_tree(tree_md)
    if not rows and int(state_data.get("element_count", 0)) == 0:
        return {"ok": False, "state": "screen_locked", "reason": "empty_ax_tree", "rows": {}}

    return {"ok": True, "state": "ok", "pid": pid, "window_id": window_id, "rows": rows}


def probe_git_worktree(worktree: str) -> dict[str, Any] | None:
    """Read-only git status/HEAD probe for a tracked worktree path."""
    if not worktree:
        return None
    wt_path = Path(worktree).expanduser()
    if not wt_path.exists():
        return {"exists": False}
    try:
        head_proc = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--short", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
        branch_proc = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
        status_proc = subprocess.run(
            ["git", "-C", str(wt_path), "status", "--porcelain"],
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
        dirty_lines = [line for line in status_proc.stdout.splitlines() if line.strip()]
        return {
            "exists": True,
            "head": head_proc.stdout.strip() if head_proc.returncode == 0 else None,
            "branch": branch_proc.stdout.strip() if branch_proc.returncode == 0 else None,
            "dirty_count": len(dirty_lines),
        }
    except Exception as exc:
        return {"exists": True, "error": str(exc)}


def _normalize_coredata_ts(raw_ts: Any) -> float | None:
    if raw_ts is None:
        return None
    try:
        val = float(raw_ts)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return val if val > 1_200_000_000.0 else (val + APPLE_EPOCH_OFFSET)


def probe_local_db_and_logs(
    conv_ids: set[str] | list[str] | None = None,
    *,
    cache_base: Path | None = None,
    logs_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only zero-UI probe of Gemini.app local ChatInfo2.store SQLite metadata and diagnostic*.log."""
    home = Path.home()
    resolved_cache = cache_base or Path(
        os.environ.get("GEMINI_CACHE_BASE") or (home / "Library" / "Caches" / "com.google.GeminiMacOS" / "Gemini")
    ).expanduser()
    resolved_logs = logs_dir or Path(
        os.environ.get("GEMINI_DIAG_LOGS_DIR") or (home / "Library" / "Caches" / "com.google.GeminiMacOS" / "Logs")
    ).expanduser()

    wanted = {
        c.replace("sidebar.conversation.", "", 1).strip()
        for c in (conv_ids or [])
        if isinstance(c, str) and c.strip()
    }
    records: dict[str, dict[str, Any]] = {}
    accessible = False
    db_files_checked = 0
    last_error = ""

    try:
        user_dirs = sorted(p for p in resolved_cache.iterdir() if p.is_dir() and p.name.startswith("user")) if resolved_cache.exists() else []
    except OSError as exc:
        user_dirs = []
        last_error = str(exc)

    for udir in user_dirs:
        db_file = udir / "ChatInfo2.store"
        try:
            if not db_file.exists():
                continue
        except OSError as exc:
            last_error = str(exc)
            continue
        uri = f"file:{urllib.parse.quote(str(db_file))}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=0.25)
        except sqlite3.Error as exc:
            last_error = str(exc)
            continue
        try:
            accessible = True
            db_files_checked += 1
            cur = conn.cursor()
            msg_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(ZCHATMESSAGESTOREDMODEL)").fetchall()}
            byte_expr = "ZBYTESIZE" if "ZBYTESIZE" in msg_cols else "0"
            art_expr = "ZHASTASKARTIFACTS" if "ZHASTASKARTIFACTS" in msg_cols else "0"
            info_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(ZCHATINFOSTOREDMODEL)").fetchall()}
            title_expr = "ZTITLE" if "ZTITLE" in info_cols else "NULL"

            if wanted:
                placeholders = ",".join("?" for _ in wanted)
                wanted_list = sorted(wanted)
                info_rows = cur.execute(
                    f"SELECT ZCHATUUID, ZROBINCONVERSATIONID, ZLASTUPDATEDTIME, {title_expr} "
                    "FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL "
                    f"AND (ZCHATUUID IN ({placeholders}) OR ZROBINCONVERSATIONID IN ({placeholders}))",
                    wanted_list + wanted_list,
                ).fetchall()
            else:
                info_rows = cur.execute(
                    f"SELECT ZCHATUUID, ZROBINCONVERSATIONID, ZLASTUPDATEDTIME, {title_expr} "
                    "FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL "
                    "ORDER BY ZLASTUPDATEDTIME DESC LIMIT 200"
                ).fetchall()
            for raw_uuid, raw_robin, raw_upd, raw_title in info_rows:
                cuuid = str(raw_uuid or "").strip()
                robin = str(raw_robin or "").strip()
                if not cuuid:
                    continue
                keys = [k for k in (cuuid, robin) if k]
                if wanted and not any(k in wanted for k in keys):
                    continue
                msg_row = cur.execute(
                    f"SELECT ZMESSAGEINDEX, ZISUSERTURN, ZCREATEDTIME, {byte_expr}, {art_expr} "
                    "FROM ZCHATMESSAGESTOREDMODEL WHERE ZCHATUUID = ? "
                    "ORDER BY ZMESSAGEINDEX DESC, ZISUSERTURN ASC LIMIT 1",
                    (cuuid,),
                ).fetchone()
                rec: dict[str, Any] = {
                    "chat_uuid": cuuid,
                    "robin_conversation_id": robin or None,
                    "title": str(raw_title or "").strip() or None,
                    "last_updated_at": _normalize_coredata_ts(raw_upd),
                    "max_message_index": int(msg_row[0]) if (msg_row and msg_row[0] is not None) else None,
                    "latest_is_user_turn": bool(msg_row[1]) if (msg_row and msg_row[1] is not None) else None,
                    "latest_created_at": _normalize_coredata_ts(msg_row[2]) if msg_row else None,
                    "latest_byte_size": int(msg_row[3] or 0) if msg_row else 0,
                    "has_task_artifacts": bool(msg_row[4]) if msg_row else False,
                    "diag_event": None,
                }
                for k in keys:
                    if not wanted or k in wanted:
                        records[k] = rec
        except sqlite3.Error as exc:
            last_error = str(exc)
        finally:
            conn.close()

    # Tail latest diagnostic*.log (read-only, last 128 KB) for task/stream signals
    try:
        diag_files = sorted(p for p in resolved_logs.iterdir() if p.name.startswith("diagnostic") and p.name.endswith(".log")) if resolved_logs.exists() else []
        if diag_files:
            latest_log = diag_files[-1]
            with open(latest_log, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                sz = fh.tell()
                fh.seek(max(0, sz - 131072), os.SEEK_SET)
                tail_txt = fh.read().decode("utf-8", errors="replace")
            robin_re = re.compile(r"\b(c_[A-Za-z0-9_]{4,40})\b")
            last_ctx_id = ""
            for ln in tail_txt.splitlines():
                m_id = robin_re.search(ln)
                cid = m_id.group(1) if m_id else last_ctx_id
                if m_id:
                    last_ctx_id = cid
                if not cid:
                    continue
                ev: str | None = None
                if "agentModeTask: started" in ln:
                    ev = "started"
                elif "agentModeTask: ended (success=true)" in ln:
                    ev = "ended_ok"
                elif "agentModeTask: failed" in ln or "agentModeTask: ended (success=false)" in ln:
                    ev = "failed"
                elif "isAborted=true" in ln:
                    ev = "aborted"
                elif "[RemoteControl] Stream error:" in ln or "Loop exited with ERROR" in ln:
                    ev = "stream_error"
                if ev and cid in records:
                    records[cid]["diag_event"] = ev
    except OSError:
        pass

    return {
        "accessible": accessible,
        "db_files_checked": db_files_checked,
        "records": records,
        "error": last_error,
    }


def find_task_index(tasks: list[dict[str, Any]], identifier: str) -> int | None:
    """Locate task index matching either `id` or `conversation_id`."""
    for idx, task in enumerate(tasks):
        if task.get("id") == identifier or (identifier and task.get("conversation_id") == identifier):
            return idx
    return None


def register_task_entry(
    *,
    task_id: str | None = None,
    conversation_id: str = "",
    title: str = "",
    worktree: str = "",
    branch: str = "",
    owner: str = "",
    status: str = "进行中",
    notes: str = "",
    lock_key: str = "",
    allow_concurrent_dir: bool = False,
) -> dict[str, Any]:
    """Register or update a tracked Gemini task in the persistent ledger."""
    if (title or "").strip().startswith("[管理]"):
        raise ValueError(f"Protected [管理] conversation cannot be registered in task tracker: {title!r}")
    if status not in ACTIVE_STATUSES:
        raise ValueError(f"Initial task status must be one of {ACTIVE_STATUSES}, got: {status!r}")
    conv_id = conversation_id.strip()
    norm_lock_key = str(lock_key or "").strip()
    resolved_id = (task_id or "").strip() or conv_id or f"tsk-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    paths = get_paths()
    now = time.time()

    with ledger_lock(paths["lock_file"]):
        ledger = load_ledger(paths["ledger_file"])
        idx = find_task_index(ledger["tasks"], resolved_id)
        if idx is None and conv_id:
            idx = find_task_index(ledger["tasks"], conv_id)

        if idx is not None:
            existing = ledger["tasks"][idx]
            existing["id"] = existing.get("id") or resolved_id
            if conv_id:
                existing["conversation_id"] = conv_id
            if title:
                existing["title"] = title
            if worktree:
                existing["worktree"] = worktree
            if branch:
                existing["branch"] = branch
            if owner:
                existing["owner"] = owner
            if notes:
                existing["notes"] = notes
            if norm_lock_key:
                existing["lock_key"] = norm_lock_key
            if allow_concurrent_dir:
                existing["allow_concurrent_dir"] = True
            existing["status"] = status
            existing["closed"] = False
            existing["closed_at"] = None
            existing["close_summary"] = ""
            existing["updated_at"] = now
            entry = existing
        else:
            entry = {
                "id": resolved_id,
                "conversation_id": conv_id,
                "title": title,
                "worktree": worktree,
                "branch": branch,
                "owner": owner,
                "status": status,
                "closed": False,
                "notes": notes,
                "created_at": now,
                "updated_at": now,
                "closed_at": None,
                "close_summary": "",
                "last_patrol_at": None,
                "last_sidebar_title": None,
                "last_title_status": parse_title_status(title) if title else None,
                "last_ui_state": None,
                "last_git": None,
            }
            if norm_lock_key:
                entry["lock_key"] = norm_lock_key
            if allow_concurrent_dir:
                entry["allow_concurrent_dir"] = True
            ledger["tasks"].append(entry)

        save_ledger(paths["ledger_file"], ledger)
    return entry


def classify_patrol_action(row: dict[str, Any] | None) -> str:
    """Classify the next action for an open tracked task from its sidebar row."""
    if row is None:
        return "missing_from_sidebar"
    ui_state = row.get("ui_state")
    title_status = row.get("title_status")
    if ui_state == "in_progress":
        return "still_running"
    if ui_state == "needs_attention":
        return "needs_attention"
    if title_status in TERMINAL_STATUSES:
        return "ready_to_close"
    return "turn_finished_needs_review"


def cmd_register(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """CLI handler for `register`."""
    try:
        entry = register_task_entry(
            task_id=args.id,
            conversation_id=args.conversation_id,
            title=args.title,
            worktree=args.worktree,
            branch=args.branch,
            owner=args.owner,
            status=args.status,
            notes=args.notes,
            lock_key=getattr(args, "lock_key", "") or "",
            allow_concurrent_dir=bool(getattr(args, "allow_concurrent_dir", False)),
        )
    except ValueError as exc:
        return EXIT_REJECTED, {"ok": False, "action": "register", "error": str(exc)}
    return 0, {"ok": True, "action": "register", "task": entry}


def classify_db_patrol_action(db_rec: dict[str, Any] | None, *, now: float) -> str:
    """Classify task state strictly from ChatInfo2.store + diagnostic.log without touching UI."""
    if db_rec is None:
        return "missing_from_db"
    diag_ev = db_rec.get("diag_event")
    if diag_ev in ("failed", "aborted", "stream_error"):
        return "needs_attention"
    if diag_ev == "ended_ok":
        return "turn_finished_needs_review"
    last_upd = db_rec.get("last_updated_at") or db_rec.get("latest_created_at")
    if db_rec.get("latest_is_user_turn") is True:
        return "still_running"
    if diag_ev == "started" or (isinstance(last_upd, (int, float)) and (now - float(last_upd)) < 20.0):
        return "still_running"
    return "turn_finished_needs_review"


def cmd_list(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """CLI handler for `list`."""
    paths = get_paths()
    with ledger_lock(paths["lock_file"]):
        ledger = load_ledger(paths["ledger_file"])
    all_tasks = ledger["tasks"]
    open_tasks = [t for t in all_tasks if not t.get("closed")]
    closed_tasks = [t for t in all_tasks if t.get("closed")]
    shown = all_tasks if args.all else open_tasks
    conv_ids = {str(t.get("conversation_id") or "") for t in shown if t.get("conversation_id")}
    db_probe = probe_local_db_and_logs(conv_ids) if conv_ids else {"accessible": False, "records": {}}
    enriched: list[dict[str, Any]] = []
    for t in shown:
        item = dict(t)
        cid = str(t.get("conversation_id") or "")
        if cid and cid in db_probe["records"]:
            item["local_db"] = db_probe["records"][cid]
        enriched.append(item)
    return 0, {
        "ok": True,
        "action": "list",
        "ledger_file": str(paths["ledger_file"]),
        "db_accessible": bool(db_probe.get("accessible")),
        "open_count": len(open_tasks),
        "closed_count": len(closed_tasks),
        "all_terminal": len(open_tasks) == 0,
        "tasks": enriched,
    }


def _has_active_task_process(task: dict[str, Any]) -> bool:
    """Return True if a live worker/agent process appears to be running for this task."""
    if os.environ.get("GEMINI_TRACKER_ASSUME_NO_ACTIVE_PROC") == "1":
        return False
    conv_id = str(task.get("conversation_id") or "").strip()
    worktree = str(task.get("worktree") or "").strip()
    if not conv_id and not worktree:
        return False
    try:
        proc = subprocess.run(["ps", "-axo", "args="], text=True, capture_output=True, check=False, timeout=4)
        if proc.returncode != 0:
            return False
        for line in proc.stdout.splitlines():
            if "gemini_task_tracker.py" in line or "gemini_dispatch_queue.py" in line:
                continue
            if conv_id and conv_id in line:
                return True
            if worktree and len(worktree) > 3 and worktree in line:
                return True
    except Exception:
        return False
    return False


def _evaluate_auto_reconcile(
    task: dict[str, Any],
    *,
    now: float,
    stale_sec: float,
    action: str,
    db_accessible: bool,
    db_rec: dict[str, Any] | None,
    sidebar_row: dict[str, Any] | None,
    no_ui: bool,
) -> tuple[bool, str, str]:
    """Decide whether an open ledger task is a zombie slot eligible for auto-reclamation."""
    conv_id = str(task.get("conversation_id") or "").strip()
    title_status = parse_title_status(str(task.get("title") or ""))
    if sidebar_row is not None and sidebar_row.get("title_status") in TERMINAL_STATUSES and sidebar_row.get("ui_state") != "in_progress":
        return True, str(sidebar_row["title_status"]), "auto-reconcile: sidebar_terminal"
    if task.get("status") in TERMINAL_STATUSES:
        return True, str(task["status"]), "auto-reconcile: ledger_terminal"
    if title_status in TERMINAL_STATUSES:
        return True, title_status, "auto-reconcile: title_terminal"
    db_title_status = parse_title_status(str((db_rec or {}).get("title") or ""))
    if db_title_status in TERMINAL_STATUSES and (sidebar_row is None or sidebar_row.get("ui_state") != "in_progress"):
        return True, db_title_status, "auto-reconcile: db_title_terminal"
    if db_accessible and conv_id and db_rec is None and (sidebar_row is None or sidebar_row.get("ui_state") != "in_progress"):
        return True, "已废弃", "auto-reconcile: missing_from_db"
    if not no_ui and sidebar_row is None and conv_id and (not db_accessible or db_rec is None):
        return True, "已废弃", "auto-reconcile: missing_from_sidebar"
    if action != "still_running" and not _has_active_task_process(task):
        created_at = float(task.get("created_at") or 0.0)
        updated_at = float(task.get("updated_at") or 0.0)
        last_patrol_at = float(task.get("last_patrol_at") or 0.0)
        db_upd = float((db_rec or {}).get("last_updated_at") or 0.0)
        db_msg = float((db_rec or {}).get("latest_created_at") or 0.0)
        candidates = [created_at, db_upd, db_msg]
        if updated_at > 0.0 and abs(updated_at - last_patrol_at) > 1e-3:
            candidates.append(updated_at)
        last_ts = max(candidates)
        if last_ts > 0.0 and (now - last_ts) >= stale_sec:
            return True, "已废弃", "auto-reconcile: stale_no_active_process"
    return False, "", ""


def cmd_patrol(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """CLI handler for read-only `patrol` (supports `--no-ui` zero-AX SQLite + log mode and `--auto-reconcile`)."""
    paths = get_paths()
    no_ui = bool(getattr(args, "no_ui", False))
    auto_reconcile = bool(getattr(args, "auto_reconcile", False))
    stale_sec = max(60.0, float(getattr(args, "stale_sec", DEFAULT_STALE_RECONCILE_SEC) or DEFAULT_STALE_RECONCILE_SEC))
    now = time.time()

    if no_ui:
        with ledger_lock(paths["lock_file"]):
            ledger = load_ledger(paths["ledger_file"])
        active_entries = [t for t in ledger["tasks"] if not t.get("closed")]
        if not active_entries:
            return EXIT_ALL_TERMINAL, {
                "ok": True,
                "action": "patrol",
                "mode": "no_ui_sqlite",
                "checked_at": now,
                "all_terminal": True,
                "open_count": 0,
                "actionable_count": 0,
                "reconciled_count": 0,
                "reconciled_tasks": [],
                "open_tasks": [],
                "actionable_tasks": [],
                "untracked_active": [],
            }
        wanted_ids = {str(t.get("conversation_id") or "") for t in active_entries if t.get("conversation_id")}
        db_probe = probe_local_db_and_logs(wanted_ids)
        if not db_probe["accessible"]:
            return EXIT_UNAVAILABLE, {
                "ok": False,
                "action": "patrol",
                "mode": "no_ui_sqlite",
                "state": "db_inaccessible",
                "reason": db_probe.get("error") or "ChatInfo2.store not readable",
                "open_count": len(active_entries),
                "all_terminal": False,
                "checked_at": now,
            }
        open_tasks_db: list[dict[str, Any]] = []
        actionable_db: list[dict[str, Any]] = []
        reconciled_db: list[dict[str, Any]] = []
        mutated_db = False
        with ledger_lock(paths["lock_file"]):
            ledger = load_ledger(paths["ledger_file"])
            for task in ledger["tasks"]:
                if task.get("closed"):
                    continue
                conv_id = str(task.get("conversation_id") or "")
                db_rec = db_probe["records"].get(conv_id) if conv_id else None
                action = classify_db_patrol_action(db_rec, now=now)
                git_info = probe_git_worktree(str(task.get("worktree") or ""))
                do_close, close_status, close_reason = (
                    _evaluate_auto_reconcile(
                        task,
                        now=now,
                        stale_sec=stale_sec,
                        action=action,
                        db_accessible=True,
                        db_rec=db_rec,
                        sidebar_row=None,
                        no_ui=True,
                    )
                    if auto_reconcile
                    else (False, "", "")
                )
                task["last_patrol_at"] = now
                if git_info is not None:
                    task["last_git"] = git_info
                task["updated_at"] = now
                mutated_db = True

                if do_close:
                    task["status"] = close_status
                    task["closed"] = True
                    task["closed_at"] = now
                    task["close_summary"] = close_reason
                    reconciled_db.append(
                        {
                            "id": task["id"],
                            "conversation_id": conv_id,
                            "worktree": task.get("worktree") or "",
                            "lock_key": task.get("lock_key") or "",
                            "status": close_status,
                            "reason": close_reason,
                        }
                    )
                    continue

                report_item = {
                    "id": task["id"],
                    "conversation_id": conv_id,
                    "title": task.get("title") or "",
                    "status": task.get("status"),
                    "patrol_action": action,
                    "sidebar_row": None,
                    "local_db": db_rec,
                    "git": git_info,
                }
                open_tasks_db.append(report_item)
                if action != "still_running":
                    actionable_db.append(report_item)
            if mutated_db:
                save_ledger(paths["ledger_file"], ledger)
        all_terminal_db = len(open_tasks_db) == 0
        if all_terminal_db:
            code_db = EXIT_ALL_TERMINAL
        elif actionable_db:
            code_db = EXIT_ACTIONABLE
        else:
            code_db = EXIT_STILL_RUNNING
        return code_db, {
            "ok": True,
            "action": "patrol",
            "mode": "no_ui_sqlite",
            "checked_at": now,
            "all_terminal": all_terminal_db,
            "open_count": len(open_tasks_db),
            "actionable_count": len(actionable_db),
            "reconciled_count": len(reconciled_db),
            "reconciled_tasks": reconciled_db,
            "open_tasks": open_tasks_db,
            "actionable_tasks": actionable_db,
            "untracked_active": [],
        }

    probe = probe_sidebar(fixture_path=args.fixture)
    if not probe["ok"]:
        with ledger_lock(paths["lock_file"]):
            ledger = load_ledger(paths["ledger_file"])
        open_tasks = [t for t in ledger["tasks"] if not t.get("closed")]
        return EXIT_UNAVAILABLE, {
            "ok": False,
            "action": "patrol",
            "state": probe["state"],
            "reason": probe["reason"],
            "open_count": len(open_tasks),
            "all_terminal": len(open_tasks) == 0,
            "checked_at": time.time(),
        }

    rows: dict[str, dict[str, Any]] = probe["rows"]

    with ledger_lock(paths["lock_file"]):
        ledger = load_ledger(paths["ledger_file"])
        wanted_conv_ids = {str(t.get("conversation_id") or "") for t in ledger["tasks"] if not t.get("closed") and t.get("conversation_id")}
        db_probe = probe_local_db_and_logs(wanted_conv_ids) if wanted_conv_ids else {"accessible": False, "records": {}}
        open_tasks: list[dict[str, Any]] = []
        actionable_tasks: list[dict[str, Any]] = []
        reconciled_tasks: list[dict[str, Any]] = []
        tracked_conv_ids: set[str] = set()
        mutated_ui = False

        for task in ledger["tasks"]:
            if task.get("closed"):
                continue
            conv_id = str(task.get("conversation_id") or "")
            if conv_id:
                tracked_conv_ids.add(conv_id)
            row = rows.get(conv_id) if conv_id else None
            db_rec = db_probe["records"].get(conv_id) if conv_id else None
            action = classify_patrol_action(row)
            git_info = probe_git_worktree(str(task.get("worktree") or ""))

            do_close, close_status, close_reason = (
                _evaluate_auto_reconcile(
                    task,
                    now=now,
                    stale_sec=stale_sec,
                    action=action,
                    db_accessible=bool(db_probe.get("accessible")),
                    db_rec=db_rec,
                    sidebar_row=row,
                    no_ui=False,
                )
                if auto_reconcile
                else (False, "", "")
            )

            task["last_patrol_at"] = now
            if row is not None:
                task["last_sidebar_title"] = row["title"]
                task["last_title_status"] = row["title_status"]
                task["last_ui_state"] = row["ui_state"]
            else:
                task["last_ui_state"] = "missing"
            if git_info is not None:
                task["last_git"] = git_info
            task["updated_at"] = now
            mutated_ui = True

            if do_close:
                task["status"] = close_status
                task["closed"] = True
                task["closed_at"] = now
                task["close_summary"] = close_reason
                if row is not None:
                    task["title"] = row["title"]
                reconciled_tasks.append(
                    {
                        "id": task["id"],
                        "conversation_id": conv_id,
                        "status": close_status,
                        "reason": close_reason,
                    }
                )
                continue

            report_item = {
                "id": task["id"],
                "conversation_id": conv_id,
                "title": task.get("title") or (row["title"] if row else ""),
                "status": task.get("status"),
                "patrol_action": action,
                "sidebar_row": row,
                "local_db": db_rec,
                "git": git_info,
            }
            open_tasks.append(report_item)
            if action != "still_running":
                actionable_tasks.append(report_item)

        if mutated_ui:
            save_ledger(paths["ledger_file"], ledger)

    untracked_active = [
        row
        for conv_id, row in rows.items()
        if conv_id not in tracked_conv_ids
        and not str(row.get("title") or "").strip().startswith("[管理]")
        and (row.get("title_status") in ACTIVE_STATUSES or row.get("ui_state") in {"in_progress", "needs_attention"})
    ]

    all_terminal = len(open_tasks) == 0
    if all_terminal:
        code = EXIT_ALL_TERMINAL
    elif actionable_tasks:
        code = EXIT_ACTIONABLE
    else:
        code = EXIT_STILL_RUNNING

    return code, {
        "ok": True,
        "action": "patrol",
        "checked_at": now,
        "pid": probe.get("pid"),
        "window_id": probe.get("window_id"),
        "db_accessible": bool(db_probe.get("accessible")),
        "all_terminal": all_terminal,
        "open_count": len(open_tasks),
        "actionable_count": len(actionable_tasks),
        "reconciled_count": len(reconciled_tasks),
        "reconciled_tasks": reconciled_tasks,
        "open_tasks": open_tasks,
        "actionable_tasks": actionable_tasks,
        "untracked_active": untracked_active,
    }


def cmd_close(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """CLI handler for `close`, enforcing terminal-status and optional sidebar verification gates."""
    if args.status not in TERMINAL_STATUSES:
        return EXIT_REJECTED, {
            "ok": False,
            "action": "close",
            "id": args.id,
            "error": "non_terminal_status",
            "message": f"Cannot close task with non-terminal status {args.status!r}; allowed: {list(TERMINAL_STATUSES)}",
        }

    paths = get_paths()
    sidebar_row: dict[str, Any] | None = None

    with ledger_lock(paths["lock_file"]):
        ledger = load_ledger(paths["ledger_file"])
        idx = find_task_index(ledger["tasks"], args.id)
        if idx is None:
            return EXIT_REJECTED, {"ok": False, "action": "close", "id": args.id, "error": "task_not_found"}
        task = ledger["tasks"][idx]

        if args.verify_sidebar:
            probe = probe_sidebar(fixture_path=args.fixture)
            if not probe["ok"]:
                return EXIT_UNAVAILABLE, {
                    "ok": False,
                    "action": "close",
                    "id": args.id,
                    "error": f"sidebar_unavailable:{probe['state']}",
                    "reason": probe["reason"],
                }
            conv_id = str(task.get("conversation_id") or "")
            sidebar_row = probe["rows"].get(conv_id) if conv_id else None
            if sidebar_row is None:
                return EXIT_REJECTED, {
                    "ok": False,
                    "action": "close",
                    "id": args.id,
                    "error": "sidebar_row_missing",
                    "conversation_id": conv_id,
                }
            if sidebar_row.get("ui_state") == "in_progress":
                return EXIT_REJECTED, {
                    "ok": False,
                    "action": "close",
                    "id": args.id,
                    "error": "task_still_in_progress",
                    "sidebar_row": sidebar_row,
                }
            if sidebar_row.get("title_status") not in TERMINAL_STATUSES:
                return EXIT_REJECTED, {
                    "ok": False,
                    "action": "close",
                    "id": args.id,
                    "error": "sidebar_title_not_terminal",
                    "sidebar_row": sidebar_row,
                }

        now = time.time()
        task["status"] = args.status
        task["closed"] = True
        task["closed_at"] = now
        task["updated_at"] = now
        if args.summary:
            task["close_summary"] = args.summary
        if sidebar_row is not None:
            task["last_sidebar_title"] = sidebar_row["title"]
            task["last_title_status"] = sidebar_row["title_status"]
            task["last_ui_state"] = sidebar_row["ui_state"]
            task["title"] = sidebar_row["title"]

        save_ledger(paths["ledger_file"], ledger)
        if args.summary and QUOTA_EXHAUSTED_RE.search(args.summary):
            save_quota_state(
                paths["quota_file"],
                {
                    "version": 1,
                    "exhausted": True,
                    "marked_at": now,
                    "expires_at": now + DEFAULT_QUOTA_COOLDOWN_SEC,
                    "reset_at": None,
                    "reason": args.summary,
                    "source": "tracker_close",
                    "task_id": task["id"],
                },
            )
        open_count = sum(1 for t in ledger["tasks"] if not t.get("closed"))

    return 0, {
        "ok": True,
        "action": "close",
        "id": task["id"],
        "conversation_id": task.get("conversation_id"),
        "status": task["status"],
        "open_count": open_count,
        "all_terminal": open_count == 0,
        "task": task,
    }


def cmd_reopen(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """CLI handler for `reopen`."""
    if args.status not in ACTIVE_STATUSES:
        return EXIT_REJECTED, {
            "ok": False,
            "action": "reopen",
            "id": args.id,
            "error": "invalid_active_status",
            "allowed": list(ACTIVE_STATUSES),
        }
    paths = get_paths()
    now = time.time()
    with ledger_lock(paths["lock_file"]):
        ledger = load_ledger(paths["ledger_file"])
        idx = find_task_index(ledger["tasks"], args.id)
        if idx is None:
            return EXIT_REJECTED, {"ok": False, "action": "reopen", "id": args.id, "error": "task_not_found"}
        task = ledger["tasks"][idx]
        task["status"] = args.status
        task["closed"] = False
        task["closed_at"] = None
        task["updated_at"] = now
        if args.notes:
            task["notes"] = args.notes
        save_ledger(paths["ledger_file"], ledger)

    return 0, {"ok": True, "action": "reopen", "task": task}


BOARD_PROJECT_RE = re.compile(
    r"^\[(?:进行中|待开始|已完成|已完结|阻塞|已废弃)\](?:\[(?:Review|Relay|Fix-R\d+)\])?\[([^\]]+)\](.+)$"
)


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    """Atomically write UTF-8 text via tempfile.mkstemp + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from disk with read-only fault tolerance."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _coerce_ts(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        parsed = parse_iso_timestamp(value)
        if parsed is not None:
            return parsed
        with contextlib.suppress(ValueError):
            return float(value)
    return 0.0


def _coerce_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if val != val or val in (float("inf"), float("-inf")):
            return default
        return int(val)
    s = str(val).strip()
    if not s:
        return default
    try:
        return int(s)
    except ValueError:
        try:
            f = float(s)
            if f != f or f in (float("inf"), float("-inf")):
                return default
            return int(f)
        except ValueError:
            return default


def _format_board_ts(ts: Any) -> str:
    val = _coerce_ts(ts)
    if val <= 0.0:
        return "-"
    try:
        return datetime.fromtimestamp(val).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return "-"


def _md_cell(value: Any, max_len: int = 120) -> str:
    text = str(value if value is not None else "").replace("\r\n", " ").replace("\n", " ").replace("\r", " ").strip()
    text = re.sub(r"\s+", " ", text)
    if not text:
        return "-"
    if max_len > 3 and len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text.replace("|", "\\|")


def _extract_project_and_title(title: str, explicit_project: str = "") -> tuple[str, str]:
    raw = str(title or "").strip()
    proj = str(explicit_project or "").strip()
    if not proj and raw:
        m = BOARD_PROJECT_RE.match(raw)
        if m:
            proj = m.group(1).strip()
        else:
            m2 = re.match(r"^\[[^\]]+\]\[([^\]]+)\](.+)$", raw)
            if m2:
                proj = m2.group(1).strip()
            else:
                m3 = re.search(r"\[([^\]]+)\]", raw)
                if m3 and m3.group(1) not in ALL_STATUSES:
                    proj = m3.group(1).strip()
    return (proj or "-"), (raw or "-")


def _format_dir_branch(directory: str, branch: str) -> str:
    d = str(directory or "").strip()
    b = str(branch or "").strip()
    real_home = str(_resolve_real_user_home())
    if d and real_home and (d == real_home or d.startswith(real_home + "/")):
        d = "~" + d[len(real_home):]
    if d and b:
        return f"`{d}` (`{b}`)"
    if d:
        return f"`{d}`"
    if b:
        return f"`{b}`"
    return "-"


def _extract_chain_latest_summary(chain: dict[str, Any]) -> str:
    rounds = chain.get("rounds")
    if isinstance(rounds, list):
        for rnd in reversed(rounds):
            if not isinstance(rnd, dict):
                continue
            for key in ("review_summary", "submit_summary", "summary"):
                val = str(rnd.get(key) or "").strip()
                if val:
                    return val
    for key in ("summary", "review_summary", "submit_summary"):
        val = str(chain.get(key) or "").strip()
        if val:
            return val
    return ""


def _resolve_board_markdown_targets(
    state_dir: Path,
    markdown_paths: str | Path | list[str | Path] | None,
) -> list[Path]:
    if markdown_paths is not None:
        raw_paths = [markdown_paths] if isinstance(markdown_paths, (str, Path)) else list(markdown_paths)
        targets: list[Path] = []
        seen: set[Path] = set()
        for p in raw_paths:
            cand = Path(p).expanduser()
            res = cand.resolve()
            if res not in seen:
                seen.add(res)
                targets.append(cand)
        return targets

    targets = [state_dir / "TASKS.md"]
    seen = {targets[0].resolve()}
    real_home = _resolve_real_user_home()
    default_real_state = (real_home / ".local" / "state" / "gemini-dispatch").resolve()
    is_default_real = state_dir.resolve() == default_real_state
    env_qroot = (os.environ.get("GEMINI_DISPATCH_QUEUE_ROOT") or "").strip()
    if env_qroot:
        qroot_res = Path(env_qroot).expanduser().resolve()
        if qroot_res != default_real_state and not str(qroot_res).startswith(str(default_real_state) + os.sep):
            is_default_real = False

    env_mirror = os.environ.get("GEMINI_TASK_BOARD_MIRROR")
    if env_mirror is not None:
        cleaned = env_mirror.strip()
        if cleaned and cleaned.lower() not in ("0", "false", "no", "off", "none"):
            mirror_p = Path(cleaned).expanduser()
            if mirror_p.resolve() not in seen:
                targets.append(mirror_p)
                seen.add(mirror_p.resolve())
    elif is_default_real:
        mirror_p = real_home / "tasks" / "TASKS.md"
        if mirror_p.resolve() not in seen:
            targets.append(mirror_p)
            seen.add(mirror_p.resolve())
    return targets


def _render_task_board_markdown(board: dict[str, Any]) -> str:
    s = board["summary"]
    in_prog = board["in_progress"]
    completed = board["completed"]
    blocked_grp = board["blocked_and_failed"]
    all_tasks = board["all_tasks"]

    lines: list[str] = [
        "# 本地任务看板 (Gemini Dispatch Task Board)",
        "",
        "> 自动聚合自 `gemini-dispatched-tasks.json`、`dispatch-queue/pending`、`dispatch-queue/failed` 与 `review-chains`。",
        "",
        "## 总览统计",
        "",
        "| 指标 | 数量 |",
        "| --- | ---: |",
        f"| 更新时间 | {board['updated_at_local']} |",
        f"| 所有任务总数 | {s['total_all_tasks']} |",
        f"| 进行中任务（执行中） | {s['in_progress_count']} |",
        f"| 队列排队待派发（业务 dispatch） | {s['pending_dispatch_count']} |",
        f"| 后台整理排队（rename / delete） | {s['pending_housekeeping_count']} |",
        f"| 活跃审查链（executing / reviewing） | {s['active_review_chains_count']} |",
        f"| 已完成 / 已完结任务 | {s['completed_count']} |",
        f"| 已过审审查链（approved） | {s['approved_review_chains_count']} |",
        f"| 阻塞 / 已废弃任务 | {s['blocked_or_deprecated_count']} |",
        f"| 派发失败待排查队列项 | {s['failed_queue_count']} |",
        "",
        "## 进行中的任务",
        "",
        f"### ① 正在执行的任务（{len(in_prog['running_tasks'])}）",
        "",
    ]

    if in_prog["running_tasks"]:
        lines.append("| 状态 | 项目 | 任务标题 | 会话 ID | 目录 / 分支 | 更新时间 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for t in in_prog["running_tasks"]:
            lines.append(
                f"| {_md_cell(t['status'], 16)} | {_md_cell(t['project'], 32)} | {_md_cell(t['title'], 96)} | "
                f"`{_md_cell(t['conversation_id'] or t['id'], 32)}` | "
                f"{_format_dir_branch(t['worktree'], t['branch'])} | {_format_board_ts(t['updated_at'])} |"
            )
    else:
        lines.append("_当前无正在执行的任务。_")

    lines.extend([
        "",
        f"### ② 队列排队待派发的业务任务（{len(in_prog['pending_dispatch'])}）",
        "",
    ])
    if in_prog["pending_dispatch"]:
        lines.append("| 优先级 | 项目 | 任务标题 | 队列 ID | 模型 / 依赖 | 目录 / 分支 | 入队时间 |")
        lines.append("| ---: | --- | --- | --- | --- | --- | --- |")
        for j in in_prog["pending_dispatch"]:
            meta_parts: list[str] = []
            if j.get("model"):
                meta_parts.append(str(j["model"]))
            if j.get("depends_on"):
                meta_parts.append("dep:" + ",".join(j["depends_on"]))
            meta_str = " / ".join(meta_parts) if meta_parts else "-"
            lines.append(
                f"| {j['priority']} | {_md_cell(j['project'], 32)} | {_md_cell(j['title'], 96)} | "
                f"`{_md_cell(j['id'], 32)}` | {_md_cell(meta_str, 48)} | "
                f"{_format_dir_branch(j['dir'], j['branch'])} | {_format_board_ts(j['created_at'])} |"
            )
    else:
        lines.append("_当前无排队待派发的业务任务。_")

    hk_list = in_prog["pending_housekeeping"]
    if hk_list:
        hk_rename = sum(1 for x in hk_list if x["kind"] == "rename")
        hk_delete = sum(1 for x in hk_list if x["kind"] == "delete")
        lines.extend([
            "",
            f"> 后台整理排队项（非业务派发）：共 **{len(hk_list)}** 条（`rename`: {hk_rename}，`delete`: {hk_delete}）。",
        ])

    lines.extend([
        "",
        f"### ③ 活跃审查链进度（{len(in_prog['active_review_chains'])}）",
        "",
    ])
    if in_prog["active_review_chains"]:
        lines.append("| 链状态 | 轮次 | 项目 | 任务标题 | 分支 / 目录 | 最新审查摘要 | 更新时间 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for rc in in_prog["active_review_chains"]:
            round_lbl = f"R{rc['round']}/{rc['max_review_rounds']}"
            lines.append(
                f"| {_md_cell(rc['status'], 20)} | {round_lbl} | {_md_cell(rc['project'], 32)} | "
                f"{_md_cell(rc['title'], 88)} | {_format_dir_branch(rc['dir'], rc['branch'])} | "
                f"{_md_cell(rc['latest_summary'], 80)} | {_format_board_ts(rc['updated_at'])} |"
            )
    else:
        lines.append("_当前无活跃审查链。_")

    lines.extend([
        "",
        "## 已完成的任务",
        "",
        f"### ① 已过审（approved）审查链（{len(completed['approved_review_chains'])}）",
        "",
    ])
    if completed["approved_review_chains"]:
        lines.append("| 轮次 | 项目 | 任务标题 | 分支 / 目录 | 最新审查摘要 | 过审时间 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for rc in completed["approved_review_chains"]:
            round_lbl = f"R{rc['round']}/{rc['max_review_rounds']}"
            lines.append(
                f"| {round_lbl} | {_md_cell(rc['project'], 32)} | {_md_cell(rc['title'], 88)} | "
                f"{_format_dir_branch(rc['dir'], rc['branch'])} | "
                f"{_md_cell(rc['latest_summary'], 80)} | {_format_board_ts(rc['completed_at'] or rc['updated_at'])} |"
            )
    else:
        lines.append("_暂无已过审审查链。_")

    lines.extend([
        "",
        f"### ② 已完成 / 已完结任务记录（{len(completed['completed_tasks'])}）",
        "",
    ])
    if completed["completed_tasks"]:
        lines.append("| 状态 | 项目 | 任务标题 | 会话 ID | 目录 / 分支 | 摘要 | 完成时间 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for t in completed["completed_tasks"]:
            lines.append(
                f"| {_md_cell(t['status'], 16)} | {_md_cell(t['project'], 32)} | {_md_cell(t['title'], 88)} | "
                f"`{_md_cell(t['conversation_id'] or t['id'], 32)}` | "
                f"{_format_dir_branch(t['worktree'], t['branch'])} | "
                f"{_md_cell(t['summary'], 72)} | {_format_board_ts(t['closed_at'] or t['updated_at'])} |"
            )
    else:
        lines.append("_暂无已完成任务记录。_")

    lines.extend([
        "",
        "## 阻塞与异常任务",
        "",
    ])
    has_anomalies = bool(
        blocked_grp["blocked_tasks"]
        or blocked_grp["blocked_review_chains"]
        or blocked_grp["failed_queue_jobs"]
    )
    if not has_anomalies:
        lines.append("_当前无阻塞会话或失败队列项。_")
    else:
        if blocked_grp["blocked_tasks"]:
            lines.append(f"### 阻塞会话（{len(blocked_grp['blocked_tasks'])}）")
            lines.append("")
            lines.append("| 状态 | 项目 | 任务标题 | 会话 ID | 目录 / 分支 | 原因 / 摘要 | 更新时间 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for t in blocked_grp["blocked_tasks"]:
                lines.append(
                    f"| {_md_cell(t['status'], 16)} | {_md_cell(t['project'], 32)} | {_md_cell(t['title'], 88)} | "
                    f"`{_md_cell(t['conversation_id'] or t['id'], 32)}` | "
                    f"{_format_dir_branch(t['worktree'], t['branch'])} | "
                    f"{_md_cell(t['summary'], 72)} | {_format_board_ts(t['updated_at'])} |"
                )
            lines.append("")
        if blocked_grp["blocked_review_chains"]:
            lines.append(f"### 阻塞审查链（{len(blocked_grp['blocked_review_chains'])}）")
            lines.append("")
            lines.append("| 链状态 | 轮次 | 项目 | 任务标题 | 分支 / 目录 | 最新摘要 | 更新时间 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for rc in blocked_grp["blocked_review_chains"]:
                round_lbl = f"R{rc['round']}/{rc['max_review_rounds']}"
                lines.append(
                    f"| {_md_cell(rc['status'], 24)} | {round_lbl} | {_md_cell(rc['project'], 32)} | "
                    f"{_md_cell(rc['title'], 88)} | {_format_dir_branch(rc['dir'], rc['branch'])} | "
                    f"{_md_cell(rc['latest_summary'], 80)} | {_format_board_ts(rc['updated_at'])} |"
                )
            lines.append("")
        if blocked_grp["failed_queue_jobs"]:
            total_failed = len(blocked_grp["failed_queue_jobs"])
            shown_failed = blocked_grp["failed_queue_jobs"][:30]
            lines.append(f"### 最近失败队列项（展示最新 {len(shown_failed)} / 共 {total_failed} 条）")
            lines.append("")
            lines.append("| 类型 | 项目 | 任务标题 | 队列 ID | 失败原因 | 目录 / 分支 | 时间 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for fj in shown_failed:
                lines.append(
                    f"| {_md_cell(fj['kind'], 16)} | {_md_cell(fj['project'], 32)} | {_md_cell(fj['title'], 80)} | "
                    f"`{_md_cell(fj['id'], 32)}` | {_md_cell(fj['error'], 80)} | "
                    f"{_format_dir_branch(fj['dir'], fj['branch'])} | {_format_board_ts(fj['failed_at'])} |"
                )
            lines.append("")

    lines.extend([
        "## 所有任务全量清单",
        "",
        f"共 **{len(all_tasks)}** 条任务记录（含执行中、排队待派发、审查链及历史终态记录）：",
        "",
    ])
    if all_tasks:
        lines.append("| 状态 | 项目 | 标题 | 阶段 / 来源 | 目录 / 分支 | 更新时间 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for row in all_tasks:
            lines.append(
                f"| {_md_cell(row['status'], 20)} | {_md_cell(row['project'], 32)} | {_md_cell(row['title'], 96)} | "
                f"{_md_cell(row['stage_source'], 36)} | {_format_dir_branch(row['dir'], row['branch'])} | "
                f"{_format_board_ts(row['updated_at'])} |"
            )
    else:
        lines.append("_暂无任务记录。_")

    return "\n".join(lines).rstrip() + "\n"


def sync_task_board(
    state_dir: str | Path | None = None,
    *,
    markdown_paths: str | Path | list[str | Path] | None = None,
    json_path: str | Path | None = None,
) -> dict[str, Any]:
    """Aggregate local task state (ledger, dispatch-queue, review-chains) and atomically write TASKS.md & tasks-board.json."""
    sdir = Path(state_dir).expanduser() if state_dir is not None else get_paths()["state_dir"]
    now = time.time()
    now_local = datetime.fromtimestamp(now).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")

    # 1. Read ledger (read-only, fault-tolerant)
    ledger = load_ledger(sdir / "gemini-dispatched-tasks.json")
    running_tasks: list[dict[str, Any]] = []
    completed_tasks: list[dict[str, Any]] = []
    blocked_tasks: list[dict[str, Any]] = []
    deprecated_tasks: list[dict[str, Any]] = []

    for t in ledger.get("tasks", []):
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "").strip()
        cid = str(t.get("conversation_id") or "").strip()
        raw_title = str(t.get("title") or t.get("last_sidebar_title") or tid or cid).strip()
        proj, clean_title = _extract_project_and_title(raw_title)
        status = str(t.get("status") or ("已完成" if t.get("closed") else "进行中")).strip()
        closed = bool(t.get("closed"))
        wt = str(t.get("worktree") or "").strip()
        git_branch = ""
        if isinstance(t.get("last_git"), dict):
            git_branch = str(t["last_git"].get("branch") or "").strip()
        branch = str(t.get("branch") or git_branch).strip()
        updated_at = _coerce_ts(t.get("updated_at") or t.get("closed_at") or t.get("created_at"))
        closed_at = _coerce_ts(t.get("closed_at"))
        summary_txt = str(t.get("close_summary") or t.get("notes") or "").strip()

        rec = {
            "id": tid,
            "conversation_id": cid,
            "status": status,
            "closed": closed,
            "project": proj,
            "title": clean_title,
            "worktree": wt,
            "branch": branch,
            "owner": str(t.get("owner") or "").strip(),
            "summary": summary_txt,
            "created_at": _coerce_ts(t.get("created_at")),
            "updated_at": updated_at,
            "closed_at": closed_at,
        }
        if not closed and status in ACTIVE_STATUSES:
            running_tasks.append(rec)
        elif status == "阻塞":
            blocked_tasks.append(rec)
        elif status == "已废弃":
            deprecated_tasks.append(rec)
        elif closed or status in ("已完成", "已完结"):
            completed_tasks.append(rec)
        else:
            running_tasks.append(rec)

    running_tasks.sort(key=lambda x: x["updated_at"], reverse=True)
    completed_tasks.sort(key=lambda x: (x["closed_at"] or x["updated_at"]), reverse=True)
    blocked_tasks.sort(key=lambda x: x["updated_at"], reverse=True)
    deprecated_tasks.sort(key=lambda x: (x["closed_at"] or x["updated_at"]), reverse=True)

    # 2. Read dispatch-queue/pending/*.json (read-only, fault-tolerant)
    queue_base = sdir / "dispatch-queue"
    env_qdir = (
        os.environ.get("GEMINI_DISPATCH_QUEUE_ROOT")
        or os.environ.get("GEMINI_DISPATCH_QUEUE_DIR")
        or os.environ.get("GEMINI_QUEUE_DIR")
        or ""
    ).strip()
    if env_qdir:
        cand_q = Path(env_qdir).expanduser()
        cand_res = cand_q.resolve()
        sdir_res = sdir.resolve()
        if cand_q.is_dir() and (
            sdir_res == get_paths()["state_dir"].resolve()
            or cand_res == sdir_res
            or str(cand_res).startswith(str(sdir_res) + os.sep)
        ):
            queue_base = cand_q
    pending_dispatch: list[dict[str, Any]] = []
    pending_housekeeping: list[dict[str, Any]] = []
    pending_dir = queue_base / "pending"
    if pending_dir.is_dir():
        for p in sorted(pending_dir.glob("*.json")):
            job = _read_json_safe(p)
            if not job:
                continue
            kind = str(job.get("kind") or "dispatch").strip().lower()
            if kind not in ("dispatch", "rename", "delete"):
                kind = "dispatch"
            jid = str(job.get("id") or p.stem).strip()
            raw_title = str(job.get("title") or job.get("match_title") or jid).strip()
            proj, clean_title = _extract_project_and_title(raw_title, str(job.get("project") or ""))
            deps = [str(d).strip() for d in (job.get("depends_on") or []) if str(d).strip()] if isinstance(job.get("depends_on"), list) else []
            rec = {
                "id": jid,
                "kind": kind,
                "project": proj,
                "title": clean_title,
                "priority": _coerce_int(job.get("priority"), 0),
                "urgent": bool(job.get("urgent")),
                "model": str(job.get("model") or "").strip(),
                "dir": str(job.get("dir") or "").strip(),
                "branch": str(job.get("branch") or "").strip(),
                "depends_on": deps,
                "review_chain_id": str(job.get("review_chain_id") or "").strip(),
                "created_at": _coerce_ts(job.get("created_at")),
                "updated_at": _coerce_ts(job.get("updated_at") or job.get("created_at")),
            }
            if kind == "dispatch":
                pending_dispatch.append(rec)
            else:
                pending_housekeeping.append(rec)
    pending_dispatch.sort(key=lambda x: (-x["priority"], x["created_at"]))
    pending_housekeeping.sort(key=lambda x: (-x["priority"], x["created_at"]))

    # 3. Read dispatch-queue/failed/*.json (read-only, fault-tolerant)
    failed_queue_jobs: list[dict[str, Any]] = []
    failed_dir = queue_base / "failed"
    if failed_dir.is_dir():
        for p in sorted(failed_dir.glob("*.json")):
            job = _read_json_safe(p)
            if not job:
                continue
            kind = str(job.get("kind") or "dispatch").strip().lower()
            jid = str(job.get("id") or p.stem).strip()
            raw_title = str(job.get("title") or job.get("match_title") or jid).strip()
            proj, clean_title = _extract_project_and_title(raw_title, str(job.get("project") or ""))
            err_txt = str(job.get("failure") or job.get("error") or job.get("last_error") or "").strip()
            if not err_txt and isinstance(job.get("history"), list) and job["history"]:
                last_h = job["history"][-1]
                if isinstance(last_h, dict):
                    err_txt = str(last_h.get("detail") or last_h.get("event") or "").strip()
            failed_at = _coerce_ts(
                job.get("failed_at")
                or job.get("finished_at")
                or job.get("updated_at")
                or job.get("created_at")
            )
            if failed_at <= 0.0:
                with contextlib.suppress(OSError):
                    failed_at = p.stat().st_mtime
            failed_queue_jobs.append({
                "id": jid,
                "kind": kind,
                "project": proj,
                "title": clean_title,
                "dir": str(job.get("dir") or "").strip(),
                "branch": str(job.get("branch") or "").strip(),
                "error": err_txt or "failed",
                "failed_at": failed_at,
            })
    failed_queue_jobs.sort(key=lambda x: x["failed_at"], reverse=True)

    # 4. Read review-chains/*.json (read-only, fault-tolerant)
    active_review_chains: list[dict[str, Any]] = []
    approved_review_chains: list[dict[str, Any]] = []
    blocked_review_chains: list[dict[str, Any]] = []
    rc_dir = sdir / "review-chains"
    if rc_dir.is_dir():
        for p in sorted(rc_dir.glob("*.json")):
            chain = _read_json_safe(p)
            if not chain or not chain.get("chain_id"):
                continue
            rc_status = str(chain.get("status") or "executing").strip().lower()
            raw_title = str(chain.get("base_title") or chain.get("active_title") or chain.get("initial_title") or chain["chain_id"]).strip()
            proj, clean_title = _extract_project_and_title(raw_title, str(chain.get("project") or ""))
            rc_rec = {
                "chain_id": str(chain["chain_id"]).strip(),
                "status": rc_status,
                "round": _coerce_int(chain.get("round"), 1),
                "max_review_rounds": _coerce_int(chain.get("max_review_rounds"), 3),
                "project": proj,
                "title": clean_title,
                "active_title": str(chain.get("active_title") or clean_title).strip(),
                "dir": str(chain.get("dir") or "").strip(),
                "branch": str(chain.get("branch") or "").strip(),
                "exec_model": str(chain.get("exec_model") or "").strip(),
                "review_model": str(chain.get("review_model") or "").strip(),
                "latest_summary": _extract_chain_latest_summary(chain),
                "created_at": _coerce_ts(chain.get("created_at")),
                "updated_at": _coerce_ts(chain.get("updated_at") or chain.get("created_at")),
                "completed_at": _coerce_ts(chain.get("approved_at") or chain.get("blocked_at") or chain.get("updated_at")),
            }
            if rc_status == "approved":
                approved_review_chains.append(rc_rec)
            elif rc_status in ("blocked", "blocked_max_rounds"):
                blocked_review_chains.append(rc_rec)
            else:
                active_review_chains.append(rc_rec)
    active_review_chains.sort(key=lambda x: x["updated_at"], reverse=True)
    approved_review_chains.sort(key=lambda x: (x["completed_at"] or x["updated_at"]), reverse=True)
    blocked_review_chains.sort(key=lambda x: x["updated_at"], reverse=True)

    # 5. Build unified all-tasks index
    all_tasks: list[dict[str, Any]] = []
    for t in running_tasks:
        all_tasks.append({
            "status": t["status"],
            "project": t["project"],
            "title": t["title"],
            "stage_source": "ledger:执行中",
            "dir": t["worktree"],
            "branch": t["branch"],
            "updated_at": t["updated_at"],
            "id": t["conversation_id"] or t["id"],
            "_order": 0,
        })
    for j in pending_dispatch:
        all_tasks.append({
            "status": "排队中",
            "project": j["project"],
            "title": j["title"],
            "stage_source": f"queue:pending(p={j['priority']})",
            "dir": j["dir"],
            "branch": j["branch"],
            "updated_at": j["updated_at"],
            "id": j["id"],
            "_order": 1,
        })
    for rc in active_review_chains:
        all_tasks.append({
            "status": "审查中" if rc["status"] == "reviewing" else "审查链执行中",
            "project": rc["project"],
            "title": rc["title"],
            "stage_source": f"review-chain:R{rc['round']}/{rc['max_review_rounds']}({rc['status']})",
            "dir": rc["dir"],
            "branch": rc["branch"],
            "updated_at": rc["updated_at"],
            "id": rc["chain_id"],
            "_order": 2,
        })
    for t in blocked_tasks:
        all_tasks.append({
            "status": t["status"],
            "project": t["project"],
            "title": t["title"],
            "stage_source": "ledger:阻塞",
            "dir": t["worktree"],
            "branch": t["branch"],
            "updated_at": t["updated_at"],
            "id": t["conversation_id"] or t["id"],
            "_order": 3,
        })
    for rc in blocked_review_chains:
        all_tasks.append({
            "status": "阻塞",
            "project": rc["project"],
            "title": rc["title"],
            "stage_source": f"review-chain:R{rc['round']}/{rc['max_review_rounds']}({rc['status']})",
            "dir": rc["dir"],
            "branch": rc["branch"],
            "updated_at": rc["updated_at"],
            "id": rc["chain_id"],
            "_order": 3,
        })
    for rc in approved_review_chains:
        all_tasks.append({
            "status": "已过审",
            "project": rc["project"],
            "title": rc["title"],
            "stage_source": f"review-chain:R{rc['round']}/{rc['max_review_rounds']}(approved)",
            "dir": rc["dir"],
            "branch": rc["branch"],
            "updated_at": rc["completed_at"] or rc["updated_at"],
            "id": rc["chain_id"],
            "_order": 4,
        })
    for t in completed_tasks:
        all_tasks.append({
            "status": t["status"],
            "project": t["project"],
            "title": t["title"],
            "stage_source": "ledger:已完成",
            "dir": t["worktree"],
            "branch": t["branch"],
            "updated_at": t["closed_at"] or t["updated_at"],
            "id": t["conversation_id"] or t["id"],
            "_order": 5,
        })
    for t in deprecated_tasks:
        all_tasks.append({
            "status": t["status"],
            "project": t["project"],
            "title": t["title"],
            "stage_source": "ledger:已废弃",
            "dir": t["worktree"],
            "branch": t["branch"],
            "updated_at": t["closed_at"] or t["updated_at"],
            "id": t["conversation_id"] or t["id"],
            "_order": 6,
        })
    all_tasks.sort(key=lambda x: (x["_order"], -x["updated_at"]))
    for row in all_tasks:
        row.pop("_order", None)

    summary = {
        "total_all_tasks": len(all_tasks),
        "in_progress_count": len(running_tasks),
        "pending_dispatch_count": len(pending_dispatch),
        "pending_housekeeping_count": len(pending_housekeeping),
        "active_review_chains_count": len(active_review_chains),
        "completed_count": len(completed_tasks),
        "approved_review_chains_count": len(approved_review_chains),
        "blocked_count": len(blocked_tasks) + len(blocked_review_chains),
        "deprecated_count": len(deprecated_tasks),
        "blocked_or_deprecated_count": len(blocked_tasks) + len(blocked_review_chains) + len(deprecated_tasks),
        "failed_queue_count": len(failed_queue_jobs),
    }
    board_data: dict[str, Any] = {
        "version": 1,
        "updated_at": now,
        "updated_at_local": now_local,
        "state_dir": str(sdir),
        "summary": summary,
        "in_progress": {
            "running_tasks": running_tasks,
            "pending_dispatch": pending_dispatch,
            "pending_housekeeping": pending_housekeeping,
            "active_review_chains": active_review_chains,
        },
        "completed": {
            "approved_review_chains": approved_review_chains,
            "completed_tasks": completed_tasks,
        },
        "blocked_and_failed": {
            "blocked_tasks": blocked_tasks,
            "blocked_review_chains": blocked_review_chains,
            "deprecated_tasks": deprecated_tasks,
            "failed_queue_jobs": failed_queue_jobs,
        },
        "all_tasks": all_tasks,
    }

    md_text = _render_task_board_markdown(board_data)
    md_targets = _resolve_board_markdown_targets(sdir, markdown_paths)
    written_md: list[str] = []
    for mp in md_targets:
        _atomic_write_text(mp, md_text)
        written_md.append(str(mp))

    json_target = Path(json_path).expanduser() if json_path is not None else (sdir / "tasks-board.json")
    _atomic_write_text(json_target, json.dumps(board_data, ensure_ascii=False, indent=2) + "\n")

    return {
        "ok": True,
        "action": "board",
        "state_dir": str(sdir),
        "markdown_paths": written_md,
        "json_path": str(json_target),
        "summary": summary,
    }


def cmd_board(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """CLI handler for `board`."""
    paths = get_paths()
    md_paths = [args.output] if getattr(args, "output", None) else None
    json_out = getattr(args, "json_output", None) or None
    res = sync_task_board(paths["state_dir"], markdown_paths=md_paths, json_path=json_out)
    return 0, res


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="gemini-task-tracker",
        description="Track dispatched Gemini.app tasks, patrol read-only, and enforce terminal-state closing.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_reg = sub.add_parser("register", help="Register or reopen an active dispatched Gemini task.")
    p_reg.add_argument("--id", help="Explicit tracker task ID (defaults to --conversation-id).")
    p_reg.add_argument("--conversation-id", default="", help="Gemini sidebar conversation ID (e.g. c_2ea995025b5551e1).")
    p_reg.add_argument("--title", default="", help="Canonical [状态][项目]<内容> title.")
    p_reg.add_argument("--worktree", default="", help="Optional git worktree path for read-only status checks.")
    p_reg.add_argument("--branch", default="", help="Optional git branch name.")
    p_reg.add_argument("--owner", default="", help="Caller conversation ID or owner.")
    p_reg.add_argument("--status", default="进行中", choices=list(ACTIVE_STATUSES), help="Initial active status.")
    p_reg.add_argument("--notes", default="", help="Optional task notes.")
    p_reg.add_argument("--lock-key", default="", help="Optional concurrency lock key decoupled from worktree path.")
    p_reg.add_argument("--allow-concurrent-dir", action="store_true", help="Allow concurrent tasks on the same directory unless sharing lock_key/branch.")

    p_list = sub.add_parser("list", help="List tracked tasks.")
    p_list.add_argument("--all", action="store_true", help="Include closed terminal tasks.")

    p_patrol = sub.add_parser("patrol", help="Patrol Gemini.app sidebar read-only and report open task states.")
    p_patrol.add_argument("--fixture", help="Optional JSON file mocking get_window_state for testing.")
    p_patrol.add_argument(
        "--no-ui",
        action="store_true",
        help="Zero-UI mode: inspect ChatInfo2.store SQLite metadata, diagnostic*.log, and git worktrees without AX calls.",
    )
    p_patrol.add_argument(
        "--auto-reconcile",
        action="store_true",
        help="Automatically close zombie ledger entries confirmed missing/terminal in DB/sidebar or stale without active process.",
    )
    p_patrol.add_argument(
        "--stale-sec",
        type=float,
        default=DEFAULT_STALE_RECONCILE_SEC,
        help=f"Stale age threshold in seconds for --auto-reconcile when no active process is found (default: {DEFAULT_STALE_RECONCILE_SEC}).",
    )

    p_close = sub.add_parser("close", help="Close a tracked task ONLY when it has reached a terminal state.")
    p_close.add_argument("--id", required=True, help="Task ID or conversation ID.")
    p_close.add_argument("--status", required=True, help=f"Terminal status ({'/'.join(TERMINAL_STATUSES)}).")
    p_close.add_argument("--summary", default="", help="Short completion/blocking/deprecation summary.")
    p_close.add_argument(
        "--verify-sidebar",
        action="store_true",
        help="Verify Gemini.app sidebar is no longer In progress and has a terminal [状态] prefix.",
    )
    p_close.add_argument("--fixture", help="Optional JSON file mocking get_window_state for testing.")

    p_reopen = sub.add_parser("reopen", help="Reopen a closed task for follow-up work.")
    p_reopen.add_argument("--id", required=True, help="Task ID or conversation ID.")
    p_reopen.add_argument("--status", default="进行中", choices=list(ACTIVE_STATUSES), help="Active status.")
    p_reopen.add_argument("--notes", default="", help="Optional reopen reason.")

    p_board = sub.add_parser("board", help="Aggregate local task sources and atomically write TASKS.md and tasks-board.json.")
    p_board.add_argument("--output", help="Override Markdown output path (default: <state_dir>/TASKS.md + real-user mirror).")
    p_board.add_argument("--json-output", help="Override JSON output path (default: <state_dir>/tasks-board.json).")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "register": cmd_register,
        "list": cmd_list,
        "patrol": cmd_patrol,
        "close": cmd_close,
        "reopen": cmd_reopen,
        "board": cmd_board,
    }
    exit_code, result = handlers[args.subcommand](args)
    print(json.dumps(result, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
