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
        "cooldown_until": expires_at,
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
        "expires_at": 0.0,
        "cooldown_until": 0.0,
    }
    with ledger_lock(paths["lock_file"]):
        save_quota_state(paths["quota_file"], state)
    return state


_DIAG_ENTRY_TS_RE = re.compile(r"^(\d{8}-\d{6})")
_DIAG_OVER_QUOTA_RE = re.compile(r"Quota info updated,\s*(\d+)\s+modes?\s+over quota")
_DIAG_MODES_DISABLED_RE = re.compile(r"(\d+)\s+modes?\s+disabled")
_DIAG_ACTIONS_DISABLED_RE = re.compile(r"(\d+)\s+actions?\s+disabled")


def _parse_diag_entry_ts(line: str) -> float | None:
    m = _DIAG_ENTRY_TS_RE.match(line)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1), "%Y%m%d-%H%M%S"))
    except (ValueError, OverflowError):
        return None


def probe_gemini_diag_log_quota(
    *,
    logs_dir: Path,
    cleared_at: float = 0.0,
    now: float | None = None,
    max_age_sec: float = 21600.0,
) -> dict[str, Any] | None:
    """Inspect the newest Gemini.app diagnostic log tail for active over-quota signals."""
    if not logs_dir.is_dir():
        return None
    try:
        candidates = sorted(
            (p for p in logs_dir.glob("diagnostic*.log") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    if not candidates:
        return None
    latest = candidates[0]
    ts = time.time() if now is None else now
    try:
        st = latest.stat()
    except OSError:
        return None
    if cleared_at > 0 and st.st_mtime <= cleared_at:
        return {"limited": False, "log_file": latest.name}
    if (ts - st.st_mtime) > max_age_sec:
        return {"limited": False, "log_file": latest.name}

    try:
        with open(latest, "rb") as fh:
            if st.st_size > 98304:
                fh.seek(-98304, os.SEEK_END)
            raw_bytes = fh.read()
    except OSError:
        return None

    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    kind_state: dict[str, tuple[bool, float, str]] = {}
    pending_feature = False
    pending_ts: float = 0.0
    modes_dis: int | None = None
    actions_dis: int | None = None

    def _flush_pending() -> None:
        nonlocal pending_feature, modes_dis, actions_dis
        if pending_feature and (modes_dis is not None or actions_dis is not None):
            lim = ((modes_dis or 0) > 0) or ((actions_dis or 0) > 0)
            eff_ts = pending_ts if pending_ts > 0 else st.st_mtime
            reason = f"CheckModeFeatureQuota: {modes_dis or 0} modes disabled, {actions_dis or 0} actions disabled"
            kind_state["feature"] = (lim, eff_ts, reason)
        pending_feature = False
        modes_dis = None
        actions_dis = None

    for line in lines:
        entry_ts = _parse_diag_entry_ts(line)
        if pending_feature:
            if entry_ts is None:
                m_m = _DIAG_MODES_DISABLED_RE.search(line)
                if m_m:
                    modes_dis = int(m_m.group(1))
                m_a = _DIAG_ACTIONS_DISABLED_RE.search(line)
                if m_a:
                    actions_dis = int(m_a.group(1))
                if modes_dis is not None and actions_dis is not None:
                    _flush_pending()
                continue
            _flush_pending()

        if "CheckModeFeatureQuota:" in line and ("modes disabled" in line or "actions disabled" in line):
            m_m = _DIAG_MODES_DISABLED_RE.search(line)
            m_a = _DIAG_ACTIONS_DISABLED_RE.search(line)
            if m_m or m_a:
                md = int(m_m.group(1)) if m_m else 0
                ad = int(m_a.group(1)) if m_a else 0
                eff_ts = entry_ts if entry_ts is not None else st.st_mtime
                kind_state["feature"] = (md > 0 or ad > 0, eff_ts, f"Inline CheckModeFeatureQuota: {md} modes disabled, {ad} actions disabled")
                continue

        m_oq = _DIAG_OVER_QUOTA_RE.search(line)
        if m_oq:
            n = int(m_oq.group(1))
            eff_ts = entry_ts if entry_ts is not None else st.st_mtime
            kind_state["info"] = (n > 0, eff_ts, f"Quota info updated, {n} modes over quota")
            continue

        if "fetchModeFeatureQuota" in line and "CheckModeFeatureQuota:" in line:
            pending_feature = True
            pending_ts = entry_ts if entry_ts is not None else st.st_mtime
            modes_dis = None
            actions_dis = None

    _flush_pending()

    for _, (is_lim, sample_ts, reason) in kind_state.items():
        if not is_lim:
            continue
        if cleared_at > 0 and sample_ts <= cleared_at:
            continue
        if (ts - sample_ts) > max_age_sec:
            continue
        return {
            "limited": True,
            "reason": reason,
            "ts": sample_ts,
            "log_file": latest.name,
        }
    return {"limited": False, "log_file": latest.name}




def _resolve_real_user_home() -> Path:
    import pwd
    with contextlib.suppress(Exception):
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    return Path.home()


def _default_state_dirs() -> set[Path]:
    real_home = _resolve_real_user_home()
    return {
        (Path.home() / ".gemini" / "state").resolve(),
        (Path.home() / ".local" / "state" / "gemini-dispatch").resolve(),
        (real_home / ".local" / "state" / "gemini-dispatch").resolve(),
        (real_home / ".gemini" / "state").resolve(),
    }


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
    if sdir.resolve() in _default_state_dirs() and _resolve_real_user_home() not in home_candidates:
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
    diag_logs_dir: Path | None = None,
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
            cooldown_until = qstate.get("cooldown_until")
            parsed_reset = parse_iso_timestamp(qstate.get("reset_at"))
            cand_exps: list[float] = []
            for v in (expires_at, cooldown_until):
                if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0:
                    cand_exps.append(float(v))
            effective_expiry: float | None = max(cand_exps) if cand_exps else None
            if parsed_reset is not None:
                effective_expiry = max(effective_expiry, parsed_reset) if effective_expiry is not None else parsed_reset
            if effective_expiry is not None and ts < effective_expiry:
                return {
                    "ok": True,
                    "action": "quota-check",
                    "available": False,
                    "source": "quota_state",
                    "state_source": str(qstate.get("source") or "quota_state"),
                    "reason": qstate.get("reason") or "Gemini.app Task quota marked exhausted",
                    "reset_at": qstate.get("reset_at"),
                    "expires_at": effective_expiry,
                    "remaining_sec": round(effective_expiry - ts, 1),
                    "marked_at": qstate.get("marked_at"),
                }
            # Expired: auto-clear persisted exhausted flag
            save_quota_state(
                paths["quota_file"],
                {"version": 1, "exhausted": False, "cleared_at": ts, "expires_at": 0.0, "cooldown_until": 0.0},
            )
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

    eff_diag_dir: Path | None
    if diag_logs_dir is not None:
        eff_diag_dir = diag_logs_dir
    elif os.environ.get("GEMINI_DIAG_LOGS_DIR", "").strip():
        eff_diag_dir = Path(os.environ["GEMINI_DIAG_LOGS_DIR"].strip()).expanduser()
    elif (not os.environ.get("GEMINI_DISPATCH_STATE_DIR", "").strip()) or (paths["state_dir"].resolve() in _default_state_dirs()):
        eff_diag_dir = _resolve_real_user_home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Logs"
    else:
        eff_diag_dir = None

    if eff_diag_dir is not None:
        diag_res = probe_gemini_diag_log_quota(logs_dir=eff_diag_dir, cleared_at=cleared_at, now=ts)
        if diag_res and diag_res.get("limited"):
            return {
                "ok": True,
                "action": "quota-check",
                "available": False,
                "source": "gemini_diag_log",
                "reason": diag_res.get("reason") or "CheckModeFeatureQuota disabled",
                "log_file": diag_res.get("log_file"),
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
            timeout=45,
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


def _safe_path_exists(p: Path) -> bool:
    try:
        return p.exists()
    except OSError:
        return False


def _resolve_default_gemini_cache_base(cache_base: Path | None = None) -> Path:
    if cache_base is not None:
        return Path(cache_base).expanduser()
    env_val = (os.environ.get("GEMINI_CACHE_BASE") or "").strip()
    if env_val:
        return Path(env_val).expanduser()
    home_cand = Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Gemini"
    if _safe_path_exists(home_cand):
        return home_cand
    return _real_user_home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Gemini"


def _resolve_default_gemini_logs_dir(logs_dir: Path | None = None) -> Path:
    if logs_dir is not None:
        return Path(logs_dir).expanduser()
    env_val = (os.environ.get("GEMINI_DIAG_LOGS_DIR") or "").strip()
    if env_val:
        return Path(env_val).expanduser()
    home_cand = Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Logs"
    if _safe_path_exists(home_cand):
        return home_cand
    return _real_user_home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Logs"


def expand_conversation_id_variants(raw_id: str) -> set[str]:
    """Expand a single conversation identifier into local ZCHATUUID / c_<uuid> variants."""
    clean = str(raw_id or "").strip()
    if clean.startswith("sidebar.conversation."):
        clean = clean.replace("sidebar.conversation.", "", 1).strip()
    if not clean:
        return set()
    out: set[str] = {clean}
    if clean.startswith("c_"):
        body = clean[2:].strip()
        if body:
            out.add(body)
            out.add(body.lower())
            out.add(body.upper())
            out.add(f"c_{body.lower()}")
            compact = body.replace("-", "").lower()
            if compact:
                out.add(compact)
                out.add(f"c_{compact}")
    else:
        out.add(clean.lower())
        out.add(clean.upper())
        out.add(f"c_{clean}")
        out.add(f"c_{clean.lower()}")
        compact = clean.replace("-", "").lower()
        if compact:
            out.add(compact)
            out.add(compact.upper())
            out.add(f"c_{compact}")
    return {v for v in out if v}


def build_conversation_id_equivalence_map(
    conv_ids: set[str] | list[str] | None = None,
    *,
    cache_base: Path | None = None,
) -> dict[str, set[str]]:
    """Build equivalence classes linking ZCHATUUID <-> c_<uuid> <-> ZROBINCONVERSATIONID from ChatInfo2.store."""
    groups: list[set[str]] = []
    seed_variants: set[str] = set()
    if conv_ids is not None:
        for raw in conv_ids:
            vset = expand_conversation_id_variants(str(raw or ""))
            if vset:
                groups.append(set(vset))
                seed_variants.update(vset)

    resolved_cache = _resolve_default_gemini_cache_base(cache_base)
    try:
        user_dirs = (
            sorted(p for p in resolved_cache.iterdir() if p.is_dir() and p.name.startswith("user"))
            if resolved_cache.exists()
            else []
        )
    except OSError:
        user_dirs = []

    for udir in user_dirs:
        db_file = udir / "ChatInfo2.store"
        try:
            if not db_file.exists():
                continue
        except OSError:
            continue
        uri = f"file:{urllib.parse.quote(str(db_file))}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=0.25)
        except sqlite3.Error:
            continue
        try:
            cur = conn.cursor()
            if conv_ids is not None:
                if not seed_variants:
                    continue
                if len(seed_variants) <= 200:
                    vlist = sorted(seed_variants)
                    ph = ",".join("?" for _ in vlist)
                    rows = cur.execute(
                        "SELECT ZCHATUUID, ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL "
                        "WHERE ZCHATUUID IS NOT NULL AND ("
                        f"ZCHATUUID IN ({ph}) OR lower(replace(ZCHATUUID, '-', '')) IN ({ph}) "
                        f"OR ZROBINCONVERSATIONID IN ({ph}))",
                        vlist + vlist + vlist,
                    ).fetchall()
                else:
                    rows = cur.execute(
                        "SELECT ZCHATUUID, ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL"
                    ).fetchall()
            else:
                rows = cur.execute(
                    "SELECT ZCHATUUID, ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL"
                ).fetchall()
            for raw_uuid, raw_robin in rows:
                cuuid = str(raw_uuid or "").strip()
                robin = str(raw_robin or "").strip()
                row_set = expand_conversation_id_variants(cuuid) | expand_conversation_id_variants(robin)
                if row_set:
                    if conv_ids is not None and not (row_set & seed_variants) and len(seed_variants) > 200:
                        continue
                    groups.append(row_set)
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    merged: list[set[str]] = []
    for grp in groups:
        hit_indices = [i for i, existing in enumerate(merged) if existing & grp]
        if not hit_indices:
            merged.append(set(grp))
        else:
            primary = merged[hit_indices[0]]
            primary.update(grp)
            for idx in reversed(hit_indices[1:]):
                primary.update(merged.pop(idx))

    eq_map: dict[str, set[str]] = {}
    for comp in merged:
        frozen = set(comp)
        for token in frozen:
            eq_map[token] = frozen
    return eq_map


def resolve_equivalent_conversation_ids(
    conv_ids: str | set[str] | list[str],
    *,
    cache_base: Path | None = None,
) -> set[str]:
    """Return all equivalent identifiers (ZCHATUUID, c_<uuid>, ZROBINCONVERSATIONID) for conv_ids."""
    seeds = [conv_ids] if isinstance(conv_ids, str) else list(conv_ids)
    eq_map = build_conversation_id_equivalence_map(seeds, cache_base=cache_base)
    out: set[str] = set()
    for raw in seeds:
        for v in expand_conversation_id_variants(str(raw or "")):
            out.update(eq_map.get(v, {v}))
    return out


_CANONICAL_CLOSE_TITLE_BODY_RE = re.compile(
    r"^\[(?:待开始|进行中|已完成|已完结|完结|已废弃|阻塞)\](\[[^\]]+\].+)$"
)


def _canonical_title_match_key(title: str) -> str:
    norm = re.sub(r"\]\s+", "]", str(title or "").strip()).strip()
    if not norm or norm.startswith("[管理]"):
        return ""
    m = _CANONICAL_CLOSE_TITLE_BODY_RE.match(norm)
    return m.group(1).strip() if m else ""


def probe_local_db_and_logs(
    conv_ids: set[str] | list[str] | None = None,
    *,
    cache_base: Path | None = None,
    logs_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only zero-UI probe of Gemini.app local ChatInfo2.store SQLite metadata and diagnostic*.log."""
    resolved_cache = _resolve_default_gemini_cache_base(cache_base)
    resolved_logs = _resolve_default_gemini_logs_dir(logs_dir)

    wanted = {
        c.replace("sidebar.conversation.", "", 1).strip()
        for c in (conv_ids or [])
        if isinstance(c, str) and c.strip()
    }
    wanted_variants: set[str] = set()
    for w in wanted:
        wanted_variants.update(expand_conversation_id_variants(w))

    records: dict[str, dict[str, Any]] = {}
    alias_to_recs: dict[str, list[dict[str, Any]]] = {}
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

            if wanted_variants:
                placeholders = ",".join("?" for _ in wanted_variants)
                wanted_list = sorted(wanted_variants)
                info_rows = cur.execute(
                    "SELECT ZCHATUUID, ZROBINCONVERSATIONID, ZLASTUPDATEDTIME "
                    "FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL "
                    f"AND (ZCHATUUID IN ({placeholders}) OR lower(replace(ZCHATUUID, '-', '')) IN ({placeholders}) "
                    f"OR ZROBINCONVERSATIONID IN ({placeholders}))",
                    wanted_list + wanted_list + wanted_list,
                ).fetchall()
            else:
                info_rows = cur.execute(
                    "SELECT ZCHATUUID, ZROBINCONVERSATIONID, ZLASTUPDATEDTIME "
                    "FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL "
                    "ORDER BY ZLASTUPDATEDTIME DESC LIMIT 200"
                ).fetchall()
            for raw_uuid, raw_robin, raw_upd in info_rows:
                cuuid = str(raw_uuid or "").strip()
                robin = str(raw_robin or "").strip()
                if not cuuid:
                    continue
                all_keys = expand_conversation_id_variants(cuuid) | expand_conversation_id_variants(robin)
                if wanted and not (all_keys & wanted):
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
                    "last_updated_at": _normalize_coredata_ts(raw_upd),
                    "max_message_index": int(msg_row[0]) if (msg_row and msg_row[0] is not None) else None,
                    "latest_is_user_turn": bool(msg_row[1]) if (msg_row and msg_row[1] is not None) else None,
                    "latest_created_at": _normalize_coredata_ts(msg_row[2]) if msg_row else None,
                    "latest_byte_size": int(msg_row[3] or 0) if msg_row else 0,
                    "has_task_artifacts": bool(msg_row[4]) if msg_row else False,
                    "diag_event": None,
                }
                for ak in all_keys:
                    alias_to_recs.setdefault(ak, []).append(rec)
                if wanted:
                    for k in all_keys & wanted:
                        records[k] = rec
                else:
                    for k in (cuuid, f"c_{cuuid.replace('-', '').lower()}", robin):
                        if k:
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
                if ev:
                    if cid in alias_to_recs:
                        for target_rec in alias_to_recs[cid]:
                            target_rec["diag_event"] = ev
                    elif cid in records:
                        records[cid]["diag_event"] = ev
    except OSError:
        pass

    return {
        "accessible": accessible,
        "db_files_checked": db_files_checked,
        "records": records,
        "error": last_error,
    }


def find_task_index(
    tasks: list[dict[str, Any]],
    identifier: str,
    *,
    equiv_ids: set[str] | None = None,
    match_title: str = "",
    prefer_open: bool = False,
    allow_unique_open_title_fallback: bool = False,
    cache_base: Path | None = None,
) -> int | None:
    """Locate task index matching `id` / `conversation_id` / ChatInfo2.store equivalence class (or unique open canonical title)."""
    clean_id = str(identifier or "").strip()
    if clean_id.startswith("sidebar.conversation."):
        clean_id = clean_id.replace("sidebar.conversation.", "", 1).strip()

    if clean_id:
        exact_hits = [
            idx
            for idx, task in enumerate(tasks)
            if task.get("id") == clean_id
            or task.get("conversation_id") == clean_id
            or task.get("robin_conversation_id") == clean_id
            or task.get("id") == identifier
            or task.get("conversation_id") == identifier
        ]
        if exact_hits:
            if prefer_open:
                open_exact = [idx for idx in exact_hits if not tasks[idx].get("closed")]
                if open_exact:
                    return open_exact[-1]
            return exact_hits[0]

        eq_set = set(equiv_ids) if equiv_ids is not None else resolve_equivalent_conversation_ids(clean_id, cache_base=cache_base)
        if eq_set:
            eq_hits: list[int] = []
            for idx, task in enumerate(tasks):
                task_keys: set[str] = set()
                for field in ("id", "conversation_id", "robin_conversation_id"):
                    val = str(task.get(field) or "").strip()
                    if val:
                        task_keys.update(expand_conversation_id_variants(val))
                if task_keys & eq_set:
                    eq_hits.append(idx)
            if eq_hits:
                if prefer_open:
                    open_eq = [idx for idx in eq_hits if not tasks[idx].get("closed")]
                    if open_eq:
                        return open_eq[-1]
                return eq_hits[-1]

    if allow_unique_open_title_fallback and match_title:
        want_key = _canonical_title_match_key(match_title)
        if want_key:
            open_title_hits = [
                idx
                for idx, task in enumerate(tasks)
                if not task.get("closed") and _canonical_title_match_key(str(task.get("title") or "")) == want_key
            ]
            if len(open_title_hits) == 1:
                return open_title_hits[0]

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
) -> dict[str, Any]:
    """Register or update a tracked Gemini task in the persistent ledger."""
    if (title or "").strip().startswith("[管理]"):
        raise ValueError(f"Protected [管理] conversation cannot be registered in task tracker: {title!r}")
    if status not in ACTIVE_STATUSES:
        raise ValueError(f"Initial task status must be one of {ACTIVE_STATUSES}, got: {status!r}")
    conv_id = conversation_id.strip()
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
        wanted_conv_ids = {
            str(t.get("conversation_id") or "")
            for t in ledger["tasks"]
            if not t.get("closed") and t.get("conversation_id")
        }
        eq_map = build_conversation_id_equivalence_map(wanted_conv_ids | set(rows.keys())) if (wanted_conv_ids or rows) else {}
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
            eq_cands: set[str] = set()
            if conv_id:
                for v in expand_conversation_id_variants(conv_id):
                    eq_cands.update(eq_map.get(v, {v}))
                tracked_conv_ids.update(eq_cands)
            row = rows.get(conv_id) if conv_id else None
            if row is None and eq_cands:
                for cand_id in sorted(eq_cands):
                    if cand_id in rows:
                        row = rows[cand_id]
                        break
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


def close_task(
    identifier: str,
    *,
    status: str,
    summary: str = "",
    title: str = "",
    verify_sidebar: bool = False,
    fixture: str | None = None,
    cache_base: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Close a tracked task by ID, ChatInfo2.store equivalent ID (ZCHATUUID <-> Robin ID), or unique open canonical title."""
    if status not in TERMINAL_STATUSES:
        return EXIT_REJECTED, {
            "ok": False,
            "action": "close",
            "id": identifier,
            "error": "non_terminal_status",
            "message": f"Cannot close task with non-terminal status {status!r}; allowed: {list(TERMINAL_STATUSES)}",
        }

    paths = get_paths()
    sidebar_row: dict[str, Any] | None = None
    clean_req_id = str(identifier or "").strip().replace("sidebar.conversation.", "", 1).strip()
    req_equiv = resolve_equivalent_conversation_ids(clean_req_id, cache_base=cache_base) if clean_req_id else set()

    with ledger_lock(paths["lock_file"]):
        ledger = load_ledger(paths["ledger_file"])
        idx = find_task_index(
            ledger["tasks"],
            identifier,
            equiv_ids=req_equiv,
            match_title=title,
            prefer_open=True,
            allow_unique_open_title_fallback=True,
            cache_base=cache_base,
        )
        if idx is None:
            return EXIT_REJECTED, {"ok": False, "action": "close", "id": identifier, "error": "task_not_found"}
        task = ledger["tasks"][idx]

        if verify_sidebar:
            probe = probe_sidebar(fixture_path=fixture)
            if not probe["ok"]:
                return EXIT_UNAVAILABLE, {
                    "ok": False,
                    "action": "close",
                    "id": identifier,
                    "error": f"sidebar_unavailable:{probe['state']}",
                    "reason": probe["reason"],
                }
            conv_id = str(task.get("conversation_id") or "")
            sidebar_row = probe["rows"].get(conv_id) if conv_id else None
            if sidebar_row is None:
                row_equiv = set(req_equiv) | (resolve_equivalent_conversation_ids(conv_id, cache_base=cache_base) if conv_id else set())
                for cand_id in sorted(row_equiv):
                    if cand_id in probe["rows"]:
                        sidebar_row = probe["rows"][cand_id]
                        break
            if sidebar_row is None:
                return EXIT_REJECTED, {
                    "ok": False,
                    "action": "close",
                    "id": identifier,
                    "error": "sidebar_row_missing",
                    "conversation_id": conv_id,
                }
            if sidebar_row.get("ui_state") == "in_progress":
                return EXIT_REJECTED, {
                    "ok": False,
                    "action": "close",
                    "id": identifier,
                    "error": "task_still_in_progress",
                    "sidebar_row": sidebar_row,
                }
            if sidebar_row.get("title_status") not in TERMINAL_STATUSES:
                return EXIT_REJECTED, {
                    "ok": False,
                    "action": "close",
                    "id": identifier,
                    "error": "sidebar_title_not_terminal",
                    "sidebar_row": sidebar_row,
                }

        now = time.time()
        task["status"] = status
        task["closed"] = True
        task["closed_at"] = now
        task["updated_at"] = now
        if clean_req_id.startswith("c_") and clean_req_id not in (task.get("id"), task.get("conversation_id")):
            task["robin_conversation_id"] = clean_req_id
        if summary:
            task["close_summary"] = summary
        if sidebar_row is not None:
            task["last_sidebar_title"] = sidebar_row["title"]
            task["last_title_status"] = sidebar_row["title_status"]
            task["last_ui_state"] = sidebar_row["ui_state"]
            task["title"] = sidebar_row["title"]

        save_ledger(paths["ledger_file"], ledger)
        if summary and QUOTA_EXHAUSTED_RE.search(summary):
            save_quota_state(
                paths["quota_file"],
                {
                    "version": 1,
                    "exhausted": True,
                    "marked_at": now,
                    "expires_at": now + DEFAULT_QUOTA_COOLDOWN_SEC,
                    "reset_at": None,
                    "reason": summary,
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


def cmd_close(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """CLI handler for `close`, enforcing terminal-status and optional sidebar verification gates."""
    return close_task(
        args.id,
        status=args.status,
        summary=str(getattr(args, "summary", "") or ""),
        title=str(getattr(args, "title", "") or ""),
        verify_sidebar=bool(getattr(args, "verify_sidebar", False)),
        fixture=getattr(args, "fixture", None),
    )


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
    p_close.add_argument("--title", default="", help="Optional canonical title fallback when matching open task across local/Robin IDs.")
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
    }
    exit_code, result = handlers[args.subcommand](args)
    print(json.dumps(result, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
