#!/usr/bin/env python3
"""Local FIFO dispatch queue for Gemini.app tasks (compatible with Gemini Desktop & agy).

Producers (Gemini Desktop `Gemini.app` via `client:run_command` or `agy`) enqueue jobs via `add`.
Because Gemini Desktop's macOS Seatbelt permanently excludes `~/.gemini/**`, storing scripts under
`~/.local/share/gemini-task-dispatch/` and state under `~/.local/state/gemini-dispatch/` (with
symlinks back from `~/.gemini/...`) lets Gemini Desktop run `gemini-dispatch-queue`,
`gemini-dispatch-guard`, and `gemini-task-tracker` directly without Seatbelt errors.

Supported worker backends (`--backend`):
  - `native-ax`: macOS native Swift `AXUIElement` + `CGEvent` background engine (`gemini-allow --ax-dispatch`,
                 `--ax-rename`, `--ax-delete`), zero LLM tokens, zero clipboard, natively handles cold launch,
                 window spawn, `Folders` menu, `NSOpenPanel` path mount, and sidebar right-click rename/delete.
  - `cua`      : Explicit pure-Python `cua-driver` v0.73.7+ compatibility backend (`--backend cua`, or opt-in
                 downgrade via `GEMINI_QUEUE_ALLOW_CUA_FALLBACK=1`).
  - `agy`      : Headless `agy -p` executor following `SKILL.md` + `inject-prompt`.
  - `auto`     : Closed-loop `native-ax` by default with zero `cua-driver` runtime dependency.

Queue layout (under <state_dir>/dispatch-queue/):
  pending/<id>.json   waiting jobs
  running/<id>.json   job being dispatched (+ <id>.phase, <id>.prompt.txt sidecars)
  done/<id>.json      dispatched + registered in the tracker (kept for audit/dedupe)
  failed/<id>.json    gave up (cancelled, max attempts, ...)
  review/<id>.json    outcome unknown after the send click; NEVER auto-retried (could duplicate)
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional


def _real_user_home() -> Path:
    """Unwrap Gemini Desktop Seatbelt home (/Users/<user>/.gemini/users/<slot>) to /Users/<user>."""
    h = Path.home()
    parts = h.parts
    for i in range(len(parts) - 3):
        if len(parts) == i + 4 and parts[i + 1] == ".gemini" and parts[i + 2] == "users":
            return Path(*parts[: i + 1])
    return h


def _expand_user_path(raw: str | Path) -> Path:
    s = str(raw)
    if s == "~":
        return _real_user_home()
    if s.startswith("~/"):
        return _real_user_home() / s[2:]
    return Path(s).expanduser()


def _default_state_dir() -> Path:
    """Prefer XDG ~/.local/state/gemini-dispatch when present (accessible inside Gemini Desktop Seatbelt)."""
    env_val = os.environ.get("GEMINI_DISPATCH_STATE_DIR")
    if env_val:
        return _expand_user_path(env_val)
    real_home = _real_user_home()
    xdg_dir = real_home / ".local" / "state" / "gemini-dispatch"
    if xdg_dir.exists():
        return xdg_dir
    return real_home / ".gemini" / "state"


_INITIAL_STATE_DIR = _default_state_dir()

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    import gemini_dispatch_guard as guard  # type: ignore
except Exception:  # pragma: no cover
    guard = None  # type: ignore

try:
    import gemini_task_tracker as tracker  # type: ignore
except Exception:  # pragma: no cover
    tracker = None  # type: ignore

STATES = ("pending", "running", "done", "failed", "review")
TITLE_RE = re.compile(r"^\[进行中\]\[[^\]]+\].+$")
MGMT_TITLE_RE = re.compile(r"^\[管理\]\s*\S.*")
RENAME_TITLE_RE = re.compile(
    r"^(\[(待开始|进行中|已完成|已完结|阻塞|已废弃)\]\[[^\]]+\].+|\[管理\](\s*\S.*|\[[^\]]+\].+))$"
)
RELAY_COMPLETED_TITLE_RE = re.compile(r"^\[(已完成|已完结)\]\[[^\]]+\].+$")
RELAY_NEXT_TITLE_RE = re.compile(r"^\[进行中\]\[Relay\]\[[^\]]+\].+$")
PROTECTED_MGMT_RE = re.compile(r"^\[管理\]")
TERMINAL_STATUS_RE = re.compile(r"^\[(已完成|已完结|完结|已废弃|阻塞)\]")
TERMINAL_DELETE_PREFIX_RE = re.compile(r"^\[(已完成|已完结|完结|已废弃)\]")
GLOBAL_TERMINAL_EXACT_PREFIXES = {"[已完成]", "[已废弃]", "[已完结]", "[完结]"}
DELETABLE_TERMINAL_RE = TERMINAL_DELETE_PREFIX_RE
ACTIVE_TASK_STATUS_RE = re.compile(r"^\[(进行中|待开始|阻塞)\]")
DELETE_PREFIX_GATE_RE = re.compile(r"^\[(已完成|已完结|完结|已废弃)\]\s*\S+")
PHASES = ("composer_ready", "folder_attached", "pasted", "submitted", "renamed")
POST_SEND_PHASES = ("submitted", "renamed")
GEMINI_BUNDLE_ID = "com.google.GeminiMacOS"
SETTINGS_TITLE_RE = re.compile(r"^(设置|Settings)\b", re.IGNORECASE)
SEND_LABEL_RE = re.compile(r"^(提交|发送|Submit|Send)(\s*[（(]Return[)）])?$", re.IGNORECASE)
NEW_CHAT_RE = re.compile(r"^(New chat|发起新对话|新对话)\b", re.IGNORECASE)
TASK_MODE_RE = re.compile(r"^(Task|分配任务)$", re.IGNORECASE)
FOLDERS_BTN_RE = re.compile(r"^(Folders|Folder|文件夹|資料夾|Select folders|选择文件夹|選取資料夾)$", re.IGNORECASE)
CHIP_COUNT_RE = re.compile(r"\+\d+\b")
ADD_FOLDER_RE = re.compile(r"(Add new folder|Add folder|添加新文件夹|添加文件夹|新增資料夾)", re.IGNORECASE)
ALL_FILES_AND_FOLDERS_CHIP_RE = re.compile(
    r"^(All files\s*(?:&|and)\s*folders|所有文件和文件夹|所有檔案和資料夾)$",
    re.IGNORECASE,
)
RENAME_ITEM_RE = re.compile(r"^(Rename|重命名)$", re.IGNORECASE)
DELETE_ITEM_RE = re.compile(
    r"^(Delete|删除|Delete chat|Delete conversation|删除对话|删除会话|删除聊天)(\s*…|\.{3})?$",
    re.IGNORECASE,
)
DELETE_CONFIRM_BTN_RE = re.compile(
    r"^(Delete|Confirm|OK|Yes|删除|确认|确定|删除对话|删除会话|永久删除)$",
    re.IGNORECASE,
)
CANCEL_BTN_RE = re.compile(r"^(Cancel|取消|No|否|Keep|保留)$", re.IGNORECASE)
ACTIVE_RAW_SUFFIXES = (", In progress", "，进行中", ", Needs attention", "，需要注意")
SIDEBAR_UI_SUFFIXES = (
    ", In progress",
    "，进行中",
    ", Needs attention",
    "，需要注意",
    ", Ready",
    "，就绪",
    ", Unread",
    "，未读",
    ", Pinned",
    "，已固定",
)
QUOTA_BANNER_RE = re.compile(
    r"(reached your (?:current )?usage limit|Tasks will be available again|已达到(?:当前)?用量(?:上限|限额)|达到使用上限|任务将于.*恢复)",
    re.IGNORECASE,
)
PLACEHOLDER_HINTS = {
    "assign a task",
    "describe a task",
    "分配任务",
    "描述任务",
    "ask gemini",
    "问问 gemini",
    "what's next?",
    "what’s next?",
    "接下来做什么？",
    "接下来做什么?",
}
DEFAULT_MAX_OPEN = 7
QUEUE_CONFIG_FILENAME = "queue-config.json"
MODEL_BLOCKS_FILENAME = "model-blocks.json"
DEFAULT_MODEL_QUOTA_COOLDOWN_SEC = 240.0 * 60.0
DEFAULT_MODEL_NOT_FOUND_COOLDOWN_SEC = 360.0 * 60.0
DEFAULT_MIN_IDLE_SEC = float(os.environ.get("GEMINI_QUEUE_MIN_IDLE_SEC", "3.0"))
DEFAULT_MAX_JOBS_PER_RUN = 5
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_EXEC_TIMEOUT_SEC = 900
DEFAULT_BACKEND = os.environ.get("GEMINI_QUEUE_BACKEND", "auto")
DEFAULT_AGY_MODEL = os.environ.get("GEMINI_QUEUE_AGY_MODEL", "gemini-4-carbon-low")
VALID_GEMINI_MODELS = ("neon", "carbon", "helium", "hydrogen", "auto")
GEMINI_MODEL_ALIASES: dict[str, str] = {
    "neon": "neon",
    "carbon": "carbon",
    "helium": "helium",
    "hydrogen": "hydrogen",
    "auto": "auto",
    "自动": "auto",
    "自動": "auto",
    "auto mode": "auto",
    "自动模式": "auto",
    "自動模式": "auto",
}
DEFAULT_MAX_REVIEW_ROUNDS = 3
DEFAULT_KEEP_REVIEW_HISTORY = 1
REVIEW_CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PROJECT_TITLE_PARSE_RE = re.compile(
    r"^\[(?:进行中|待开始|已完成|已完结|阻塞|已废弃)\](?:\[(?:Review|Relay|Fix-R\d+)\])?\[([^\]]+)\](.+)$"
)
MODEL_QUOTA_HINT_RE = re.compile(
    r"(usage limit reached|limit reached|已达到用量限额|已达到上限|已達到用量限額|已達到上限|用量已达上限)",
    re.IGNORECASE,
)
DEDUPE_DONE_WINDOW_SEC = 24 * 3600
LAUNCHD_LABEL = "local.gemini-dispatch-queue"
DEFAULT_DELETE_PRIORITY = -100
AUTO_CLEANUP_PROJECT_COOLDOWN_SEC = 180.0
SIDEBAR_RECONCILE_INTERVAL_SEC = 600.0
FOCUS_ELEVATION_MIN_IDLE_SEC = float(os.environ.get("GEMINI_QUEUE_FOCUS_IDLE_SEC", "15.0"))
UMBRELLA_GUARD_MAX_HOLD_SEC = float(os.environ.get("GEMINI_QUEUE_GUARD_YIELD_SEC", "15.0"))
UMBRELLA_GUARD_YIELD_COOLDOWN_SEC = float(os.environ.get("GEMINI_QUEUE_GUARD_YIELD_COOLDOWN_SEC", "8.0"))
# Global scheduling priority: P1 send/rename/dispatch tier -> P2 delete (lowest)
JOB_KIND_PRIORITY_TIER: dict[str, int] = {"send": 0, "dispatch": 0, "rename": 1, "delete": 2}
RECONNECT_PREEMPT_RE = re.compile(
    r"(重新连接上线|重连上线|重新上线|重新连接|客户端重连|客户端上线|恢复本机连接|恢复本地连接|连上本机|连接本机|桌面端重连|reconnect client)",
    re.IGNORECASE,
)

RESULT_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"enum": ["dispatched", "quota_exhausted", "failed"]},
        "conversation_id": {"type": "string"},
        "title": {"type": "string"},
        "reset_hint": {"type": "string"},
        "detail": {"type": "string"},
    },
}


# --------------------------------------------------------------------------- paths / io


def state_dir_path() -> Path:
    return _default_state_dir()


@contextlib.contextmanager
def _with_tracker_state_dir():
    """Point gemini_task_tracker at state_dir_path() even when Seatbelt remaps $HOME."""
    prev = os.environ.get("GEMINI_DISPATCH_STATE_DIR")
    target = str(state_dir_path())
    if prev != target:
        os.environ["GEMINI_DISPATCH_STATE_DIR"] = target
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("GEMINI_DISPATCH_STATE_DIR", None)
        else:
            os.environ["GEMINI_DISPATCH_STATE_DIR"] = prev


def skill_md_path() -> Path:
    local_candidate = SCRIPT_DIR.parent / "SKILL.md"
    if local_candidate.exists():
        return local_candidate
    real_home = _real_user_home()
    xdg_candidate = real_home / ".local" / "share" / "gemini-task-dispatch" / "SKILL.md"
    if xdg_candidate.exists():
        return xdg_candidate
    return real_home / ".gemini" / "config" / "skills" / "gemini-task-dispatch" / "SKILL.md"


def queue_root() -> Path:
    return Path(os.environ.get("GEMINI_DISPATCH_QUEUE_ROOT") or (state_dir_path() / "dispatch-queue")).expanduser()


def log_path() -> Path:
    return Path(
        os.environ.get("GEMINI_DISPATCH_QUEUE_LOG") or (Path.home() / "Library" / "Logs" / "gemini-dispatch-queue.log")
    ).expanduser()


def _diag_base_dir() -> Path:
    if os.environ.get("GEMINI_DISPATCH_QUEUE_ROOT") and not os.environ.get("GEMINI_DISPATCH_STATE_DIR"):
        return queue_root().parent
    return state_dir_path()


def mirror_log_path() -> Path:
    return _diag_base_dir() / "dispatch-queue.log"


def failures_dir_path() -> Path:
    return _diag_base_dir() / "failures"


def queue_config_path() -> Path:
    return _diag_base_dir() / QUEUE_CONFIG_FILENAME


def review_chains_dir_path() -> Path:
    return _diag_base_dir() / "review-chains"


def review_chain_file_path(chain_id: str) -> Path:
    cid = str(chain_id or "").strip()
    if not cid or not REVIEW_CHAIN_ID_RE.match(cid):
        raise ValueError(f"invalid review chain_id: {chain_id!r}")
    return review_chains_dir_path() / f"{cid}.json"


def review_feedback_file_path(chain_id: str, round_num: int) -> Path:
    cid = str(chain_id or "").strip()
    if not cid or not REVIEW_CHAIN_ID_RE.match(cid):
        raise ValueError(f"invalid review chain_id: {chain_id!r}")
    return review_chains_dir_path() / f"{cid}-R{int(round_num)}-feedback.md"


def normalize_gemini_model(raw: Optional[str]) -> str:
    if raw is None:
        return ""
    cleaned = str(raw).strip().strip("\"'“”‘’").strip().lower()
    if not cleaned:
        return ""
    canonical = GEMINI_MODEL_ALIASES.get(cleaned)
    if canonical is None:
        raise ValueError(
            f"invalid Gemini model {raw!r}; expected one of: {', '.join(VALID_GEMINI_MODELS)} (or '自动')"
        )
    return canonical


def ensure_dirs(root: Path) -> None:
    for name in STATES:
        (root / name).mkdir(parents=True, exist_ok=True)


def _append_rotated_log(path: Path, line: str, max_bytes: int = 2_000_000) -> None:
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > max_bytes:
            bak = path.with_name(path.name + ".1")
            with contextlib.suppress(OSError):
                bak.unlink()
            os.replace(path, bak)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}\n"
    lp = log_path()
    _append_rotated_log(lp, line, max_bytes=5_000_000)
    mp = mirror_log_path()
    if mp != lp and state_dir_path().exists():
        _append_rotated_log(mp, line, max_bytes=2_000_000)
    if os.environ.get("GEMINI_DISPATCH_QUEUE_QUIET") != "1":
        sys.stderr.write(line)


_ACTIVE_TRACE: list[dict[str, Any]] = []
_ACTIVE_LAST_UI: dict[str, Any] = {}


def _reset_active_trace() -> None:
    _ACTIVE_TRACE.clear()
    _ACTIVE_LAST_UI.clear()


def _trace_step(step: str, **fields: Any) -> None:
    entry: dict[str, Any] = {"t": round(time.time(), 3), "step": step}
    for k, v in fields.items():
        if isinstance(v, set):
            entry[k] = sorted(str(x) for x in v)
        else:
            entry[k] = v
    _ACTIVE_TRACE.append(entry)
    del _ACTIVE_TRACE[:-80]


def resolve_screencapture_bin() -> Optional[str]:
    env_bin = (os.environ.get("GEMINI_SCREENCAPTURE_BIN") or "").strip()
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    if os.access("/usr/sbin/screencapture", os.X_OK):
        return "/usr/sbin/screencapture"
    return shutil.which("screencapture")


def _capture_failure_screenshots(stem: str, fdir: Path) -> list[str]:
    """Capture Gemini.app / NSOpenPanel failure screenshots via macOS native screencapture (zero cua_call)."""
    saved: list[str] = []
    sc_bin = resolve_screencapture_bin()
    if not sc_bin:
        return saved

    targets: list[tuple[str, int]] = []
    seen_wids: set[int] = set()
    seen_tags: set[str] = set()

    def _add_target(base_tag: str, raw_wid: Any) -> None:
        try:
            wid = int(raw_wid)
        except (TypeError, ValueError):
            return
        if wid <= 0 or wid in seen_wids:
            return
        tag = base_tag
        idx = 2
        while tag in seen_tags:
            tag = f"{base_tag}{idx}"
            idx += 1
        if base_tag == "win" and idx > 3:
            return
        if base_tag == "openpanel" and idx > 2:
            return
        seen_wids.add(wid)
        seen_tags.add(tag)
        targets.append((tag, wid))

    if _ACTIVE_LAST_UI.get("window_id"):
        _add_target("win", _ACTIVE_LAST_UI.get("window_id"))
    if _ACTIVE_LAST_UI.get("open_wid"):
        _add_target("openpanel", _ACTIVE_LAST_UI.get("open_wid"))

    live_window_probe_ok = False
    if ("win" not in seen_tags or "openpanel" not in seen_tags) and resolve_gemini_allow_bin() and gemini_allow_supports_window_ids():
        with contextlib.suppress(Exception):
            rc_w, w_data, _ = _run_gemini_allow_json(["--window-ids"], timeout_s=3.0)
            if rc_w == 0 and isinstance(w_data, dict) and w_data.get("ok") is True:
                live_window_probe_ok = True
                for w in w_data.get("windows") or []:
                    if not isinstance(w, dict):
                        continue
                    kind = "openpanel" if str(w.get("kind") or "") == "openpanel" else "win"
                    _add_target(kind, w.get("window_id"))

    for tag, t_wid in targets:
        dst = fdir / f"{stem}_{tag}.png"
        with contextlib.suppress(Exception):
            res = subprocess.run(
                [sc_bin, "-x", "-o", "-l", str(t_wid), str(dst)],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                saved.append(str(dst))

    fullscreen_opt = (os.environ.get("GEMINI_QUEUE_SCREENSHOT_FULLSCREEN") or "").strip().lower() in ("1", "true", "yes", "on")
    if not saved and not targets and (fullscreen_opt or live_window_probe_ok):
        dst = fdir / f"{stem}_screen.png"
        with contextlib.suppress(Exception):
            res = subprocess.run(
                [sc_bin, "-x", str(dst)],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                saved.append(str(dst))

    return saved


def record_failure_bundle(
    job: dict[str, Any],
    *,
    event: str,
    reason: str,
    phase: str = "",
    elapsed: float = 0.0,
    workspace_ctx: Optional[dict[str, Any]] = None,
    capture_screenshots: bool = True,
) -> str:
    """Persist structured failure telemetry + optional UI screenshots under <state_dir>/failures/."""
    with contextlib.suppress(Exception):
        fdir = failures_dir_path()
        fdir.mkdir(parents=True, exist_ok=True)
        attempt_num = int(job.get("attempts", 0)) + (1 if event == "attempt_failed" else 0)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        stem = f"{stamp}_{job.get('id', 'unknown')}_a{attempt_num}"
        screenshots = _capture_failure_screenshots(stem, fdir) if capture_screenshots else []
        wctx_clean: dict[str, Any] = {}
        for k, v in (workspace_ctx or {}).items():
            if k == "existing_conv_ids":
                wctx_clean["existing_conv_count"] = len(v) if hasattr(v, "__len__") else 0
            elif k == "initial_elements":
                wctx_clean["initial_elements_count"] = len(v) if hasattr(v, "__len__") else 0
            else:
                wctx_clean[k] = v
        payload = {
            "recorded_at": time.time(),
            "recorded_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
            "event": event,
            "job_id": job.get("id"),
            "kind": job_kind(job),
            "title": job.get("title"),
            "attempt": attempt_num,
            "max_attempts": job.get("max_attempts", DEFAULT_MAX_ATTEMPTS),
            "dir": job.get("dir"),
            "extra_dirs": job.get("extra_dirs"),
            "needs_home": job.get("needs_home"),
            "required_folders": _required_folders(job) if job_kind(job) == "dispatch" and job.get("dir") else [],
            "phase": phase,
            "elapsed_sec": elapsed,
            "reason": reason,
            "workspace_ctx": wctx_clean,
            "last_ui_target": dict(_ACTIVE_LAST_UI),
            "screenshots": screenshots,
            "trace": list(_ACTIVE_TRACE),
        }
        out_file = fdir / f"{stem}.json"
        write_json_atomic(out_file, payload)
        job["last_failure_diag"] = str(out_file)
        # Prune older bundles beyond 60 JSON reports (+ companion PNGs)
        json_files = sorted(fdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale_json in json_files[60:]:
            stale_prefix = stale_json.stem
            with contextlib.suppress(OSError):
                stale_json.unlink()
            for stale_png in fdir.glob(f"{stale_prefix}_*.png"):
                with contextlib.suppress(OSError):
                    stale_png.unlink()
        log(f"QUEUE failure-diag {job.get('id')} event={event} file={out_file.name} steps={len(_ACTIVE_TRACE)} shots={len(screenshots)}")
        return str(out_file)
    return ""


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def load_runtime_config() -> dict[str, Any]:
    """Load <state_dir>/queue-config.json, sanitizing max_open if present."""
    raw = read_json(queue_config_path())
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = dict(raw)
    if "max_open" in out:
        val = out.get("max_open")
        if isinstance(val, bool) or val is None:
            out.pop("max_open", None)
        else:
            try:
                ival = int(val)
            except (TypeError, ValueError):
                out.pop("max_open", None)
            else:
                if ival >= 1:
                    out["max_open"] = ival
                else:
                    out.pop("max_open", None)
    if "ignore_quota" in out and not isinstance(out.get("ignore_quota"), bool):
        out.pop("ignore_quota", None)
    if "backend" in out:
        bval = str(out.get("backend") or "").strip().lower()
        if bval in ("auto", "native-ax", "cua", "agy"):
            out["backend"] = bval
        else:
            out.pop("backend", None)
    if "allow_cua_fallback" in out and not isinstance(out.get("allow_cua_fallback"), bool):
        out.pop("allow_cua_fallback", None)
    if "allow_screen_locked" in out and not isinstance(out.get("allow_screen_locked"), bool):
        out.pop("allow_screen_locked", None)
    if "shared_monorepo_dirs" in out:
        raw_sdirs = out.get("shared_monorepo_dirs")
        if isinstance(raw_sdirs, (list, tuple)):
            norm_sdirs = []
            for item in raw_sdirs:
                s = str(item or "").strip()
                if s:
                    nd = norm_dir(s)
                    if nd and nd not in norm_sdirs:
                        norm_sdirs.append(nd)
            out["shared_monorepo_dirs"] = norm_sdirs
        else:
            out.pop("shared_monorepo_dirs", None)
    for mkey in ("default_model", "default_review_model"):
        if mkey in out:
            try:
                norm_m = normalize_gemini_model(str(out.get(mkey) or ""))
            except ValueError:
                norm_m = ""
            if norm_m:
                out[mkey] = norm_m
            else:
                out.pop(mkey, None)
    return out


def resolve_effective_shared_monorepo_dirs(*, ignore_runtime_config: bool = False) -> set[str]:
    if ignore_runtime_config:
        return set()
    cfg = load_runtime_config()
    raw = cfg.get("shared_monorepo_dirs")
    if not isinstance(raw, (list, tuple)):
        return set()
    return {norm_dir(str(d)) for d in raw if str(d or "").strip()}


def _should_bypass_idle_gate_for_native_ax(opts: "Options") -> bool:
    """Pure-background native-ax (--no-focus-steal) never steals focus/cursor/clipboard,
    so global macOS HIDIdleTime should not starve task dispatch while the user works."""
    if opts.executor is not None:
        return False
    if os.environ.get("GEMINI_QUEUE_ENFORCE_IDLE_FOR_NATIVE_AX", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    ignore_rc = bool(getattr(opts, "ignore_runtime_config", False))
    eff_backend = resolve_effective_backend(opts.backend, ignore_runtime_config=ignore_rc)
    if eff_backend not in ("auto", "native-ax"):
        return False
    allow_cua, _ = resolve_effective_allow_cua_fallback(ignore_runtime_config=ignore_rc)
    return not allow_cua


def resolve_effective_task_model(
    explicit_model: Optional[str] = None,
    *,
    ignore_runtime_config: bool = False,
) -> tuple[str, str]:
    norm_exp = normalize_gemini_model(explicit_model)
    if norm_exp:
        return norm_exp, "cli"
    if not ignore_runtime_config:
        cfg_m = str(load_runtime_config().get("default_model") or "").strip()
        if cfg_m in VALID_GEMINI_MODELS:
            return cfg_m, "queue_config"
    return "", "default"


def resolve_effective_review_model(
    explicit_review_model: Optional[str] = None,
    *,
    ignore_runtime_config: bool = False,
) -> tuple[str, str]:
    norm_exp = normalize_gemini_model(explicit_review_model)
    if norm_exp:
        return norm_exp, "cli"
    if not ignore_runtime_config:
        cfg_rm = str(load_runtime_config().get("default_review_model") or "").strip()
        if cfg_rm in VALID_GEMINI_MODELS:
            return cfg_rm, "queue_config"
    return "", "default"


def resolve_effective_ignore_quota(*, ignore_runtime_config: bool = False) -> tuple[bool, str]:
    raw_env = os.environ.get("GEMINI_IGNORE_QUOTA", "").strip().lower()
    if raw_env in ("1", "true", "yes", "on"):
        return True, "env"
    if raw_env in ("0", "false", "no", "off"):
        return False, "env"
    if not ignore_runtime_config:
        cfg = load_runtime_config()
        if isinstance(cfg.get("ignore_quota"), bool):
            return bool(cfg["ignore_quota"]), "queue_config"
    if tracker is not None and hasattr(tracker, "is_ignore_quota_enabled"):
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            en, src = tracker.is_ignore_quota_enabled(state_dir_path())
            if src != "queue_config" or not ignore_runtime_config:
                return bool(en), str(src)
    return False, "default"


def resolve_effective_max_open(
    cli_max_open: int,
    *,
    ignore_runtime_config: bool = False,
) -> tuple[int, str, Optional[int]]:
    """Resolve effective max_open, preferring <state_dir>/queue-config.json unless ignored."""
    cfg = load_runtime_config()
    raw_rt = cfg.get("max_open")
    runtime_val = raw_rt if (isinstance(raw_rt, int) and not isinstance(raw_rt, bool) and raw_rt >= 1) else None
    if not ignore_runtime_config and runtime_val is not None:
        return runtime_val, "queue_config", runtime_val
    return int(cli_max_open), "cli_or_default", runtime_val


def resolve_effective_backend(cli_backend: str, *, ignore_runtime_config: bool = False) -> str:
    req = str(cli_backend or "auto").strip().lower()
    if not ignore_runtime_config and req in ("", "auto"):
        cfg_backend = str(load_runtime_config().get("backend") or "").strip().lower()
        if cfg_backend in ("native-ax", "cua", "agy", "auto"):
            return cfg_backend
    return req or "auto"


def resolve_effective_allow_screen_locked(*, ignore_runtime_config: bool = False) -> tuple[bool, str]:
    """Allow pure-background native-ax dispatch/rename/delete while screen is locked when AX tree is readable."""
    raw_env = (os.environ.get("GEMINI_QUEUE_ALLOW_SCREEN_LOCKED") or "").strip().lower()
    if raw_env in ("1", "true", "yes", "on"):
        return True, "env"
    if raw_env in ("0", "false", "no", "off"):
        return False, "env"
    if not ignore_runtime_config:
        cfg_val = load_runtime_config().get("allow_screen_locked")
        if isinstance(cfg_val, bool):
            return cfg_val, "queue_config"
    return True, "default"


def wake_pending_dir(root: Optional[Path] = None) -> str:
    """Trigger directory-write WatchPaths wakeup and update mtime on <queue_root>/pending."""
    qroot = root if root is not None else queue_root()
    ensure_dirs(qroot)
    pdir = qroot / "pending"
    wake_marker = pdir / f".wake.{os.getpid()}.{secrets.token_hex(2)}"
    with contextlib.suppress(OSError):
        wake_marker.write_text("", encoding="utf-8")
        wake_marker.unlink()
    with contextlib.suppress(OSError):
        os.utime(pdir, None)
    return str(pdir)


@contextlib.contextmanager
def queue_lock(root: Path):
    """Short critical sections (add/claim/cancel/retry). Blocking flock."""
    ensure_dirs(root)
    with open(root / "queue.lock", "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def worker_lock(root: Path):
    """Single consumer: non-blocking. Yields True if acquired, else False."""
    ensure_dirs(root)
    fh = open(root / "worker.lock", "a+")
    acquired = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


@contextlib.contextmanager
def drain_lock(root: Path):
    """Dedicated single-drain consumer mutex (non-blocking). Keeps queue_lock strictly millisecond-short."""
    ensure_dirs(root)
    fh = open(root / "drain.lock", "a+")
    acquired = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _is_flock_busy(lock_path: Path) -> bool:
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "a+") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _is_native_ax_or_queue_busy(root: Optional[Path] = None) -> bool:
    qroot = root or queue_root()
    candidates = [
        qroot.parent / "native-ax.lock",
        _default_state_dir() / "native-ax.lock",
        Path("/tmp/gemini-allow-native-ax.lock"),
        qroot / "drain.lock",
        qroot / "worker.lock",
    ]
    return any(_is_flock_busy(p) for p in candidates)


def job_file(root: Path, state: str, job_id: str) -> Path:
    return root / state / f"{job_id}.json"


def phase_file(root: Path, job_id: str) -> Path:
    return root / "running" / f"{job_id}.phase"


def prompt_file(root: Path, job_id: str) -> Path:
    return root / "running" / f"{job_id}.prompt.txt"


def write_phase_atomic(root: Path, job_id: str, phase: str) -> None:
    tmp = phase_file(root, job_id).with_suffix(".phase.tmp")
    tmp.write_text(phase + "\n", encoding="utf-8")
    os.replace(tmp, phase_file(root, job_id))


def read_phase(root: Path, job_id: str) -> str:
    try:
        return phase_file(root, job_id).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def cleanup_sidecars(root: Path, job_id: str) -> None:
    for p in (phase_file(root, job_id), prompt_file(root, job_id)):
        with contextlib.suppress(OSError):
            p.unlink()


def list_jobs(root: Path, state: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    d = root / state
    if not d.is_dir():
        return jobs
    for p in sorted(d.glob("q_*.json")):
        job = read_json(p)
        if job and job.get("id"):
            jobs.append(job)
    return jobs


def find_job(root: Path, job_id: str) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    for state in STATES:
        job = read_json(job_file(root, state, job_id))
        if job:
            return state, job
    return None, None


def add_history(job: dict[str, Any], event: str, detail: str = "") -> None:
    job.setdefault("history", []).append({"t": time.time(), "event": event, "detail": detail})
    del job["history"][:-30]


def move_job(root: Path, job: dict[str, Any], src: str, dst: str) -> None:
    """Persist updated job into dst and remove it from src (write first, then unlink)."""
    write_json_atomic(job_file(root, dst, job["id"]), job)
    if src != dst:
        with contextlib.suppress(OSError):
            job_file(root, src, job["id"]).unlink()


def norm_dir(path: str) -> str:
    try:
        return str(_expand_user_path(path).resolve())
    except OSError:
        return str(path)


def job_kind(job: dict[str, Any]) -> str:
    raw = str(job.get("kind") or "").strip().lower()
    if raw in ("rename", "delete", "send"):
        return raw
    return "dispatch"


def _clean_sidebar_label(raw_label: str) -> str:
    cleaned = (raw_label or "").strip()
    changed = True
    while changed:
        changed = False
        for suffix in SIDEBAR_UI_SUFFIXES:
            if cleaned.endswith(suffix):
                cleaned = cleaned[: -len(suffix)].strip()
                changed = True
        if len(cleaned) >= 2 and ((cleaned[0] == "“" and cleaned[-1] == "”") or (cleaned[0] == '"' and cleaned[-1] == '"')):
            cleaned = cleaned[1:-1].strip()
            changed = True
    return cleaned


def _counts_by_kind(root: Path) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {
        "dispatch": {s: 0 for s in STATES},
        "rename": {s: 0 for s in STATES},
        "delete": {s: 0 for s in STATES},
        "send": {s: 0 for s in STATES},
    }
    for s in STATES:
        for j in list_jobs(root, s):
            out[job_kind(j)][s] += 1
    return out


# --------------------------------------------------------------------------- cua-driver v0.73.7 helpers


def resolve_cua_bin() -> Optional[str]:
    candidates = [
        os.environ.get("CUA_DRIVER_PATH") or "",
        shutil.which("cua-driver") or "",
        str(Path.home() / ".local" / "bin" / "cua-driver"),
        str(_real_user_home() / ".local" / "bin" / "cua-driver"),
        "/Applications/CuaDriver.app/Contents/MacOS/cua-driver",
    ]
    for cand in candidates:
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def resolve_gemini_allow_bin() -> Optional[str]:
    candidates = [
        os.environ.get("GEMINI_ALLOW_BIN") or "",
        shutil.which("gemini-allow") or "",
        str(_real_user_home() / ".local" / "bin" / "gemini-allow"),
        str(Path.home() / ".local" / "bin" / "gemini-allow"),
    ]
    for cand in candidates:
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def resolve_authorized_folders(
    timeout_s: float = 1.5,
    skip_if_busy: bool = False,
    root: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    raw_override = (os.environ.get("GEMINI_DISPATCH_AUTHORIZED_FOLDERS_JSON") or "").strip()
    if raw_override:
        try:
            text = raw_override if raw_override.startswith("{") else Path(raw_override).read_text(encoding="utf-8")
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("authorized_folders"), list):
                return parsed
        except Exception:
            return None
    if os.environ.get("GEMINI_DISPATCH_MOUNT_CHECK", "1") == "0":
        return None
    if skip_if_busy and _is_native_ax_or_queue_busy(root):
        return None
    timeout_s = min(max(0.2, float(timeout_s)), 1.5)
    bin_path = resolve_gemini_allow_bin()
    if not bin_path:
        return None
    try:
        auth_env = dict(os.environ, HOME=str(_real_user_home()))
        res = subprocess.run(
            [bin_path, "--authorized-folders"],
            env=auth_env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if res.returncode == 0:
            parsed = _parse_json_dict(res.stdout)
            if parsed and parsed.get("ok") and isinstance(parsed.get("authorized_folders"), list):
                return parsed
    except Exception:
        pass
    return None


def _is_under_root(target_norm: str, root_norm: str) -> bool:
    if not target_norm or not root_norm:
        return False
    if target_norm == root_norm:
        return True
    prefix = "/" if root_norm == "/" else root_norm + os.sep
    return target_norm.startswith(prefix)


def check_dirs_mount_coverage(
    dirs: list[str],
    auth_info: Optional[dict[str, Any]] = None,
    skip_if_busy: bool = False,
    root: Optional[Path] = None,
) -> dict[str, Any]:
    info = auth_info if auth_info is not None else resolve_authorized_folders(
        timeout_s=1.5,
        skip_if_busy=skip_if_busy,
        root=root,
    )
    if not info:
        return {
            "checked": False,
            "active_user_alias": "",
            "authorized_folders": [],
            "covered": {},
            "uncovered_dirs": [],
        }
    roots = [norm_dir(str(r)) for r in (info.get("authorized_folders") or []) if str(r).strip()]
    covered: dict[str, str] = {}
    uncovered: list[str] = []
    for raw_d in dirs:
        d = norm_dir(raw_d)
        if not d:
            continue
        best = ""
        for r in roots:
            if _is_under_root(d, r) and len(r) > len(best):
                best = r
        if best:
            covered[d] = best
        else:
            uncovered.append(d)
    return {
        "checked": True,
        "active_user_alias": str(info.get("active_user_alias") or ""),
        "authorized_folders": roots,
        "covered": covered,
        "uncovered_dirs": uncovered,
    }


def _parse_json_dict(text: str) -> Optional[dict[str, Any]]:
    s = (text or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    return _first_json_object(s)


def _unwrap_cua_json(raw: str) -> dict[str, Any]:
    obj = _parse_json_dict(raw)
    if not isinstance(obj, dict):
        return {}
    merged: dict[str, Any] = dict(obj)
    content = obj.get("content")
    if isinstance(content, list):
        parsed_text = False
        for item in content:
            if not isinstance(item, dict):
                continue
            if not parsed_text and isinstance(item.get("text"), str):
                inner = _parse_json_dict(item["text"])
                if isinstance(inner, dict):
                    merged.update(inner)
                    parsed_text = True
            if (
                item.get("type") == "image"
                and isinstance(item.get("data"), str)
                and item["data"]
                and not merged.get("screenshot_base64")
            ):
                merged["screenshot_base64"] = item["data"]
    sc = obj.get("structuredContent")
    if isinstance(sc, dict):
        merged.update(sc)
    return merged


_CUA_USE_CALL_SUBCMD: bool = True
CUA_AUTOWAKE_COOLDOWN_SEC: float = 15.0
CUA_AUTOWAKE_WAIT_SEC: float = 5.0
CUA_AUTOWAKE_POLL_INTERVAL_SEC: float = 0.25
_CUA_LAST_AUTOWAKE_TS: Optional[float] = None


def _reset_cua_autowake_state() -> None:
    global _CUA_LAST_AUTOWAKE_TS
    _CUA_LAST_AUTOWAKE_TS = None


def _cua_daemon_socket_path() -> Path:
    env_sock = (os.environ.get("CUA_DRIVER_SOCKET") or "").strip()
    if env_sock:
        return _expand_user_path(env_sock)
    return _real_user_home() / "Library" / "Caches" / "cua-driver" / "cua-driver.sock"


def _is_cua_daemon_down_error(err_msg: str, stderr: str = "", stdout: str = "") -> bool:
    blob = f"{err_msg or ''}\n{stderr or ''}\n{stdout or ''}".lower()
    if "cua driver daemon is not running" in blob or "cua-driver daemon is not running" in blob:
        return True
    if "cua-driver.sock" in blob:
        return True
    return False


def _invoke_cua_once(
    cua_bin: str,
    tool: str,
    payload: dict[str, Any],
    timeout_s: float = 20.0,
) -> tuple[bool, dict[str, Any], str, bool]:
    global _CUA_USE_CALL_SUBCMD
    arg_json = json.dumps(payload, ensure_ascii=False)
    argvs = (
        [[cua_bin, "call", tool, arg_json], [cua_bin, tool, arg_json]]
        if _CUA_USE_CALL_SUBCMD
        else [[cua_bin, tool, arg_json]]
    )
    for argv in argvs:
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
        except (OSError, subprocess.SubprocessError) as exc:
            err_s = str(exc)
            return False, {}, err_s, _is_cua_daemon_down_error(err_s)
        stderr = (res.stderr or "").strip()
        stdout_trim = (res.stdout or "").strip()
        if (
            res.returncode != 0
            and "unrecognized subcommand" in stderr.lower()
            and len(argv) == 4
            and argv[1] == "call"
        ):
            _CUA_USE_CALL_SUBCMD = False
            continue
        data = _unwrap_cua_json(stdout_trim)
        refusal = data.get("refusal") if isinstance(data.get("refusal"), dict) else None
        refusal_msg = (
            f"{refusal.get('code', 'refusal')}: {refusal.get('message', '')}".strip(": ")
            if refusal
            else ""
        )
        is_err = bool(res.returncode != 0 or data.get("isError") or data.get("error") or refusal)
        err_msg = str(
            data.get("error")
            or refusal_msg
            or data.get("message")
            or stderr
            or (stdout_trim[:200] if is_err and stdout_trim else "")
            or f"rc={res.returncode}"
        ).strip()
        daemon_down = bool(
            is_err and not refusal and _is_cua_daemon_down_error(err_msg, stderr, stdout_trim)
        )
        return (not is_err), data, ("" if not is_err else err_msg), daemon_down
    return False, {}, "cua-driver tool invocation failed", False


def _probe_cua_daemon_ready(cua_bin: str, sock_path: Path) -> bool:
    try:
        if not sock_path.exists():
            return False
    except OSError:
        return False
    ok_probe, _, _, daemon_down = _invoke_cua_once(cua_bin, "check_permissions", {}, timeout_s=1.5)
    return bool(ok_probe and not daemon_down)


def _ensure_cua_daemon_running(cua_bin: str) -> bool:
    """Silently wake CuaDriver in background (throttled by cooldown) and poll cua-driver.sock up to 5s."""
    global _CUA_LAST_AUTOWAKE_TS
    now = time.monotonic()
    if _CUA_LAST_AUTOWAKE_TS is not None:
        elapsed_since_last = now - _CUA_LAST_AUTOWAKE_TS
        if 0.0 <= elapsed_since_last < CUA_AUTOWAKE_COOLDOWN_SEC:
            rem = round(CUA_AUTOWAKE_COOLDOWN_SEC - elapsed_since_last, 1)
            log(f"QUEUE cua-autowake throttled (last attempt {round(elapsed_since_last, 1)}s ago, cooldown {rem}s left)")
            return False
    _CUA_LAST_AUTOWAKE_TS = now

    open_cmds = (
        ["/usr/bin/open", "-g", "-j", "-a", "CuaDriver"],
        ["/usr/bin/open", "-g", "-a", "CuaDriver"],
    )
    launched = False
    used_cmd: list[str] = []
    open_errors: list[str] = []
    for cmd in open_cmds:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
        except (OSError, subprocess.SubprocessError) as exc:
            open_errors.append(f"{' '.join(cmd)}: {exc}")
            continue
        if res.returncode == 0:
            launched = True
            used_cmd = cmd
            break
        err_detail = (res.stderr or res.stdout or f"rc={res.returncode}").strip()
        open_errors.append(f"{' '.join(cmd)}: {err_detail}")

    if not launched:
        log(f"QUEUE cua-autowake failed to launch CuaDriver in background ({'; '.join(open_errors)})")
        return False

    sock_path = _cua_daemon_socket_path()
    wait_s = max(0.0, float(CUA_AUTOWAKE_WAIT_SEC))
    poll_s = max(0.01, float(CUA_AUTOWAKE_POLL_INTERVAL_SEC))
    max_polls = max(1, int(round(wait_s / poll_s))) if wait_s > 0 else 0
    start_ts = time.monotonic()
    deadline = start_ts + wait_s

    log(f"QUEUE cua-autowake launched {' '.join(used_cmd)}; waiting up to {wait_s}s for {sock_path}")
    for step in range(max_polls + 1):
        if _probe_cua_daemon_ready(cua_bin, sock_path):
            waited = round(max(0.0, time.monotonic() - start_ts), 2)
            log(f"QUEUE cua-autowake daemon ready on {sock_path} after {waited}s (polls={step + 1})")
            return True
        if step >= max_polls or time.monotonic() >= deadline:
            break
        time.sleep(poll_s)

    sock_exists = False
    with contextlib.suppress(OSError):
        sock_exists = sock_path.exists()
    log(
        f"QUEUE cua-autowake timed out after {wait_s}s waiting for CuaDriver daemon "
        f"(socket={sock_path}, exists={sock_exists})"
    )
    return False


def cua_call(tool: str, payload: dict[str, Any], timeout_s: float = 20.0) -> tuple[bool, dict[str, Any], str]:
    cua_bin = resolve_cua_bin()
    if not cua_bin:
        return False, {}, "cua-driver binary not found"
    ok, data, err_msg, daemon_down = _invoke_cua_once(cua_bin, tool, payload, timeout_s=timeout_s)
    if ok or not daemon_down:
        return ok, data, err_msg
    log(f"QUEUE cua-autowake detected offline daemon on tool={tool}: {err_msg}")
    if _ensure_cua_daemon_running(cua_bin):
        ok_retry, data_retry, err_retry, _ = _invoke_cua_once(cua_bin, tool, payload, timeout_s=timeout_s)
        if ok_retry:
            log(f"QUEUE cua-autowake recovered tool={tool} on transparent retry")
            return True, data_retry, ""
        final_err = err_retry or err_msg
        log(f"QUEUE cua-autowake retry still failed on tool={tool}: {final_err}")
        return False, data_retry, final_err
    return False, data, err_msg



def _cua_call_with_optional_fg(tool: str, payload: dict[str, Any], *, prefer_fg: bool = False, timeout_s: float = 8.0) -> tuple[bool, dict[str, Any], str]:
    """Try delivery_mode='foreground' when prefer_fg=True, falling back ONLY if schema rejects delivery_mode."""
    if prefer_fg:
        fg_payload = dict(payload, delivery_mode="foreground")
        ok_fg, data_fg, err_fg = cua_call(tool, fg_payload, timeout_s=timeout_s)
        if ok_fg:
            return ok_fg, data_fg, err_fg
        err_low = err_fg.lower()
        if "delivery_mode" in err_low and any(k in err_low for k in ("invalid_arguments", "unknown", "unexpected")):
            clean_payload = {k: v for k, v in payload.items() if k != "delivery_mode"}
            return cua_call(tool, clean_payload, timeout_s=timeout_s)
        return ok_fg, data_fg, err_fg
    clean_payload = {k: v for k, v in payload.items() if k != "delivery_mode"}
    return cua_call(tool, clean_payload, timeout_s=timeout_s)


def _click_or_press_cua(
    pid: int,
    win_id: int,
    element_token: str,
    session: str,
    *,
    timeout_s: float = 10.0,
) -> tuple[bool, dict[str, Any], str]:
    """Click element_token via cua-driver, falling back to AXPress perform_action when window is off-Space."""
    payload = {
        "target": {"kind": "window", "pid": pid, "window_id": win_id},
        "element_token": str(element_token),
        "session": session,
    }
    ok, data, err = cua_call("click", payload, timeout_s=timeout_s)
    if ok:
        return ok, data, err
    err_low = (err or "").lower()
    if any(k in err_low for k in ("off_space", "not_on_screen", "outside_target_window", "ax_unresolved", "not_visible")):
        ok_pa, data_pa, err_pa = cua_call(
            "perform_action",
            {**payload, "action": "AXPress"},
            timeout_s=timeout_s,
        )
        if ok_pa:
            return ok_pa, data_pa, err_pa
        return ok_pa, data_pa, f"{err} | perform_action:{err_pa}"
    return ok, data, err


def _el_attrs(el: dict[str, Any]) -> dict[str, Any]:
    attrs = el.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def _el_role(el: dict[str, Any]) -> str:
    attrs = _el_attrs(el)
    return str(el.get("role") or attrs.get("AXRole") or "").strip().lower()


def _el_label(el: dict[str, Any]) -> str:
    attrs = _el_attrs(el)
    for val in (
        el.get("label"),
        el.get("name"),
        el.get("title"),
        el.get("description"),
        el.get("AXTitle"),
        el.get("AXDescription"),
        attrs.get("AXTitle"),
        attrs.get("AXDescription"),
        attrs.get("AXLabel"),
    ):
        if val is not None and str(val).strip():
            return str(val).strip()
    role = _el_role(el)
    if role not in ("textarea", "axtextarea", "textfield", "axtextfield"):
        v = el.get("value") if el.get("value") is not None else attrs.get("AXValue")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _el_ident(el: dict[str, Any]) -> str:
    attrs = _el_attrs(el)
    for val in (
        el.get("identifier"),
        el.get("id"),
        el.get("ax_id"),
        el.get("ax_identifier"),
        el.get("accessibility_id"),
        el.get("AXIdentifier"),
        attrs.get("AXIdentifier"),
        attrs.get("identifier"),
        attrs.get("id"),
    ):
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _el_token(el: dict[str, Any], snapshot_id: str = "") -> str:
    for key in ("element_token", "token", "ref", "element_ref"):
        val = el.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    if snapshot_id:
        for idx_key in ("index", "element_index", "idx"):
            idx_val = el.get(idx_key)
            if idx_val is not None and str(idx_val).strip().isdigit():
                return f"{snapshot_id}:{str(idx_val).strip()}"
    return ""


def _normalize_element(el: dict[str, Any], snapshot_id: str = "") -> dict[str, Any]:
    out = dict(el)
    ident = _el_ident(el)
    tok = _el_token(el, snapshot_id=snapshot_id)
    lbl = _el_label(el)
    if ident and not out.get("identifier"):
        out["identifier"] = ident
    if tok and not out.get("element_token"):
        out["element_token"] = tok
    if lbl and not out.get("label"):
        out["label"] = lbl
    attrs = _el_attrs(el)
    if "enabled" not in out and "AXEnabled" in attrs:
        out["enabled"] = bool(attrs["AXEnabled"])
    if "selected" not in out and "AXSelected" in attrs:
        out["selected"] = bool(attrs["AXSelected"])
    if "focused" not in out and "AXFocused" in attrs:
        out["focused"] = bool(attrs["AXFocused"])
    if "value" not in out and "AXValue" in attrs:
        out["value"] = attrs["AXValue"]
    return out


# ---- Gemini 1.156.8.1774+ & Legacy Dual-Compatible Permission Button Helpers ----

ALLOW_SHEET_QUERY = (
    "action-button-1|agentBrowser.allow|SensitiveSiteConfirmationCardAllowButton|drive.approvals.approve|"
    "Allow|允许|允許|继续|繼續|Continue|Connect|连接|連接|Trust|信任"
)

DIRECT_ALLOW_BUTTON_IDS = {
    "agentBrowser.allow",
    "SensitiveSiteConfirmationCardAllowButton",
    "drive.approvals.approve",
}

DENY_PERMISSION_BUTTON_IDS_LOWER = {
    "agentbrowser.deny",
    "agentbrowser.card.cancel",
    "sensitivesiteconfirmationcarddenybutton",
    "action-button-2",
    "cancelbutton",
    "drive.approvals.cancel",
}

TOMBSTONE_CONSENT_LABELS_LOWER = {
    "declined",
    "已拒绝",
    "已拒絕",
    "canceled",
    "cancelled",
    "已取消",
}

EXACT_DENY_PERMISSION_LABELS_LOWER = {
    "不允许",
    "不允許",
    "don't allow",
    "拒绝",
    "拒絕",
    "deny",
    "取消",
    "cancel",
    "以后再说",
    "以後再說",
    "暫時不要",
    "暂时不要",
    "稍后再说",
    "not now",
}

HIGH_RISK_DENY_SUBSTRINGS_LOWER = (
    "拒绝",
    "拒絕",
    "不允许",
    "不允許",
    "取消",
    "删除",
    "安装",
    "以后再说",
    "以後再說",
    "暫時不要",
    "暂时不要",
    "don't allow",
    "deny",
    "cancel",
    "delete",
    "install",
    "not now",
    "密码",
    "password",
    "keychain",
    "钥匙串",
    "settings",
)

PRIMARY_ALLOW_PERMISSION_LABELS_LOWER = {
    "允许",
    "允許",
    "allow",
    "允许一次",
    "允許一次",
    "allow once",
    "始终允许",
    "一律允許",
    "always allow",
    "在此对话中允许",
    "在這個對話中允許",
    "允許此對話使用",
    "allow for this chat",
    "allow for thread",
    "allow for this thread",
    "在此会话中允许",
    "在此會話中允許",
    "本会话允许",
    "本會話允許",
    "允许此会话使用",
    "允許此會話使用",
}

CONDITIONAL_CONTINUE_PERMISSION_LABELS_LOWER = {
    "继续",
    "繼續",
    "continue",
}

FOLDER_SHEET_EXTRA_ALLOW_LABELS_LOWER = {
    "connect",
    "连接",
    "連接",
    "trust",
    "信任",
}

_PURE_ALLOW_BADGE_TOKENS_LOWER = {
    "⌘↩",
    "⌘↵",
    "⌘⏎",
    "⌘ ↩",
    "⌘ ↵",
    "⌘ ⏎",
    "⌘return",
    "⌘ return",
    "⌘enter",
    "⌘ enter",
    "command return",
    "command+return",
    "command-return",
    "cmd return",
    "cmd+return",
    "cmd enter",
    "cmd+enter",
    "⏎",
    "↩",
    "↵",
    "return",
    "enter",
    "键盘快捷键为 command return",
    "鍵盤快捷鍵為 command return",
    "keyboard shortcut command return",
}

_PURE_DENY_BADGE_TOKENS_LOWER = {
    "esc",
    "escape",
    "⎋",
    "键盘快捷键为 escape",
    "鍵盤快捷鍵為 escape",
    "keyboard shortcut escape",
    "键盘快捷键为 esc",
    "keyboard shortcut esc",
}

_PURE_MODIFIER_BADGE_TOKENS_LOWER = {"⌘", "cmd", "command"}

_DENY_SHORTCUT_SUFFIX_RE = re.compile(
    r"(?:[，,\s]+(?:键盘快捷键为|鍵盤快捷鍵為|keyboard\s+shortcut(?:\s+is)?)\s*(?:esc|escape|⎋)"
    r"|[\s,，(（\[]+(?:esc|escape)|[\s,，(（\[]*⎋)[\s)）\]]*$",
    re.IGNORECASE,
)

_ALLOW_SHORTCUT_SUFFIX_RE = re.compile(
    r"(?:[，,\s]+(?:键盘快捷键为|鍵盤快捷鍵為|keyboard\s+shortcut(?:\s+is)?)\s*(?:(?:command|cmd|⌘)[\s+\-]*)?(?:return|enter|↩|↵|⏎)"
    r"|[\s,，(（\[]*(?:⌘[\s,，+]*(?:↩|↵|⏎|return|enter)|(?:command|cmd)[\s+\-]+(?:return|enter|↩|↵|⏎))"
    r"|[\s,，(（\[]*(?:↩|↵|⏎)|[\s,，(（\[]+(?:return|enter))[\s)）\]]*$",
    re.IGNORECASE,
)

_EXCLUDED_NON_CONFIRM_IDENT_PREFIXES = (
    "sidebar.",
    "copy-button-",
    "chatinput.",
    "composer.",
    "toolbar.",
)

_EXCLUDED_NON_CONFIRM_IDENTS_LOWER = {
    "chat_input_text_field",
    "send_button",
    "mic_button",
    "stop_button",
    "chat.interruptedturnretrybutton",
    "settings_search_field",
    "chatinput.queuedprompt.sendbutton",
    "chat.scrolltobottombutton",
    "copy-button",
    "thumb-up-unselected",
    "thumb-down-unselected",
    "thumb-up-selected",
    "thumb-down-selected",
    "report-legal-issue",
}


def _normalize_permission_button_spaces(raw: str) -> str:
    s = (
        str(raw or "")
        .replace("’", "'")
        .replace("‘", "'")
        .replace("\u00a0", " ")
        .replace("\u202f", " ")
        .replace("\u2009", " ")
    )
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def _unwrap_permission_badge_brackets(raw: str) -> str:
    s = _normalize_permission_button_spaces(raw)
    while len(s) >= 2 and ((s[0] == "(" and s[-1] == ")") or (s[0] == "（" and s[-1] == "）") or (s[0] == "[" and s[-1] == "]")):
        s = s[1:-1].strip()
    return s.strip(",， ")


def _strip_permission_shortcut_badge(raw: str) -> tuple[str, bool, bool]:
    norm = _normalize_permission_button_spaces(raw)
    if not norm or len(norm) > 140:
        return norm, False, False
    dm = _DENY_SHORTCUT_SUFFIX_RE.search(norm)
    if dm and dm.start() > 0:
        prefix = norm[: dm.start()].strip().rstrip(",，").strip()
        flat = _normalize_permission_button_spaces(prefix.replace("\n", " "))
        if flat:
            return flat, False, True
    am = _ALLOW_SHORTCUT_SUFFIX_RE.search(norm)
    if am and am.start() > 0:
        prefix = norm[: am.start()].strip().rstrip(",，").strip()
        flat = _normalize_permission_button_spaces(prefix.replace("\n", " "))
        if flat:
            return flat, True, False
    flat = _normalize_permission_button_spaces(norm.replace("\n", " "))
    return flat, False, False


def _extract_permission_button_candidates(el: dict[str, Any]) -> tuple[list[tuple[str, str, bool, bool]], bool, bool]:
    child_semantic: list[str] = []
    child_display: list[str] = []
    child_allow_badge = False
    child_deny_badge = False

    raw_children = el.get("children")
    if isinstance(raw_children, list):
        for ch in raw_children[:10]:
            ct = _el_label(ch) if isinstance(ch, dict) else str(ch or "")
            flat = _normalize_permission_button_spaces(ct.replace("\n", " "))
            if not flat:
                continue
            child_display.append(flat)
            tok = _unwrap_permission_badge_brackets(flat).lower()
            if tok in _PURE_DENY_BADGE_TOKENS_LOWER:
                child_deny_badge = True
                continue
            if tok in _PURE_ALLOW_BADGE_TOKENS_LOWER:
                child_allow_badge = True
                continue
            if tok in _PURE_MODIFIER_BADGE_TOKENS_LOWER:
                continue
            child_semantic.append(flat)

    cands: list[tuple[str, str, bool, bool]] = []
    attrs = _el_attrs(el)
    raw_labels = [
        el.get("label"),
        el.get("title"),
        el.get("name"),
        el.get("description"),
        el.get("AXTitle"),
        el.get("AXDescription"),
        attrs.get("AXTitle"),
        attrs.get("AXDescription"),
    ]
    for val in raw_labels:
        if val is None or not str(val).strip():
            continue
        raw_s = str(val).strip()
        base, a_b, d_b = _strip_permission_shortcut_badge(raw_s)
        if not base:
            continue
        disp = _normalize_permission_button_spaces(raw_s.replace("\n", " "))
        entry = (disp, base, a_b or child_allow_badge, d_b or child_deny_badge)
        if entry not in cands:
            cands.append(entry)

    if child_semantic:
        joined_sem = " ".join(child_semantic)
        joined_disp = " ".join(child_display)
        base, a_b, d_b = _strip_permission_shortcut_badge(joined_sem)
        if base:
            entry = (joined_disp, base, a_b or child_allow_badge, d_b or child_deny_badge)
            if entry not in cands:
                cands.append(entry)
    return cands, child_allow_badge, child_deny_badge


def _is_excluded_non_permission_button_el(el: dict[str, Any]) -> bool:
    if el.get("enabled") is False:
        return True
    role = _el_role(el)
    if role not in ("button", "axbutton"):
        return True
    ident = _el_ident(el).strip()
    ident_low = ident.lower()
    if ident_low:
        if any(ident_low.startswith(p) for p in _EXCLUDED_NON_CONFIRM_IDENT_PREFIXES):
            return True
        if "usermessage" in ident_low or "expand_button" in ident_low:
            return True
        if ident_low in _EXCLUDED_NON_CONFIRM_IDENTS_LOWER:
            return True
    lbl = _el_label(el).strip()
    if lbl and SEND_LABEL_RE.match(lbl):
        return True
    return False


def _is_deny_permission_button_el(el: dict[str, Any]) -> bool:
    if el.get("enabled") is False or _el_role(el) not in ("button", "axbutton"):
        return False
    ident = _el_ident(el).strip()
    ident_low = ident.lower()
    if ident_low:
        if ident_low.startswith("sidebar.") or "usermessage" in ident_low:
            return False
        if ident_low in DENY_PERMISSION_BUTTON_IDS_LOWER:
            return True
    cands, _, child_deny_badge = _extract_permission_button_candidates(el)
    if child_deny_badge:
        return True
    for _, base, _, has_deny_badge in cands:
        base_low = base.lower()
        if base_low in TOMBSTONE_CONSENT_LABELS_LOWER:
            return False
        if has_deny_badge or base_low in EXACT_DENY_PERMISSION_LABELS_LOWER:
            return True
    return False


def _score_allow_permission_button_el(
    el: dict[str, Any],
    *,
    has_paired_deny: bool = False,
    allow_folder_verbs: bool = True,
) -> int:
    if _is_excluded_non_permission_button_el(el) or _is_deny_permission_button_el(el):
        return 0
    cands, child_allow_badge, child_deny_badge = _extract_permission_button_candidates(el)
    if child_deny_badge:
        return 0
    for disp, base, _, _ in cands:
        base_low = base.lower()
        disp_low = disp.lower()
        if base_low in TOMBSTONE_CONSENT_LABELS_LOWER:
            return 0
        if len(disp) <= 140 and any(w in disp_low or w in base_low for w in HIGH_RISK_DENY_SUBSTRINGS_LOWER):
            return 0

    ident = _el_ident(el).strip()
    if ident in DIRECT_ALLOW_BUTTON_IDS:
        return 190

    if ident == "action-button-1":
        for _, base, _, _ in cands:
            base_low = base.lower()
            if (
                base_low in PRIMARY_ALLOW_PERMISSION_LABELS_LOWER
                or base_low in CONDITIONAL_CONTINUE_PERMISSION_LABELS_LOWER
                or (allow_folder_verbs and base_low in FOLDER_SHEET_EXTRA_ALLOW_LABELS_LOWER)
            ):
                return 185

    for disp, base, has_allow_badge, _ in cands:
        if len(disp) > 140:
            continue
        base_low = base.lower()
        badge_bonus = 100 if (has_allow_badge or child_allow_badge) else 0
        if base_low in PRIMARY_ALLOW_PERMISSION_LABELS_LOWER:
            tier = 45 if base_low in ("允许一次", "允許一次", "allow once") else 55
            return tier + badge_bonus
        if allow_folder_verbs and base_low in FOLDER_SHEET_EXTRA_ALLOW_LABELS_LOWER:
            return 50 + badge_bonus
        if base_low in CONDITIONAL_CONTINUE_PERMISSION_LABELS_LOWER:
            if has_allow_badge or child_allow_badge or has_paired_deny:
                return 30 + badge_bonus
    return 0


def _is_allow_permission_button_el(
    el: dict[str, Any],
    *,
    has_paired_deny: bool = False,
    allow_folder_verbs: bool = True,
) -> bool:
    return _score_allow_permission_button_el(
        el,
        has_paired_deny=has_paired_deny,
        allow_folder_verbs=allow_folder_verbs,
    ) > 0


def _pick_allow_permission_button(
    items: list[dict[str, Any]],
    *,
    allow_folder_verbs: bool = True,
) -> Optional[dict[str, Any]]:
    has_paired_deny = any(_is_deny_permission_button_el(e) for e in items if isinstance(e, dict))
    best_el: Optional[dict[str, Any]] = None
    best_score = 0
    for e in items:
        if not isinstance(e, dict) or not e.get("element_token"):
            continue
        sc = _score_allow_permission_button_el(
            e,
            has_paired_deny=has_paired_deny,
            allow_folder_verbs=allow_folder_verbs,
        )
        if sc > best_score:
            best_score = sc
            best_el = e
    return best_el


def _non_settings_windows(windows: list[dict[str, Any]], expected_pid: Optional[int] = None) -> list[dict[str, Any]]:
    valid: list[dict[str, Any]] = []
    for w in windows:
        if not isinstance(w, dict) or w.get("window_id") is None:
            continue
        if expected_pid is not None:
            raw_pid = w.get("pid")
            try:
                win_pid = int(raw_pid) if raw_pid is not None else expected_pid
            except (TypeError, ValueError):
                continue
            if win_pid != expected_pid:
                continue
        raw_bid = w.get("bundle_id")
        if raw_bid is not None and str(raw_bid).strip() and str(raw_bid).strip() != GEMINI_BUNDLE_ID:
            continue
        raw_layer = w.get("layer")
        if raw_layer is not None:
            try:
                if int(raw_layer) != 0:
                    continue
            except (TypeError, ValueError):
                continue
        w_title = str(w.get("title") or "").strip()
        if SETTINGS_TITLE_RE.search(w_title) or w_title in ("Open", "打开") or w.get("identifier") == "open-panel":
            continue
        valid.append(w)
    valid.sort(
        key=lambda w: (
            2 if w.get("is_on_screen") is True else (0 if w.get("is_on_screen") is False else 1),
            float(w.get("width") or (w.get("frame") or {}).get("width") or 0),
        ),
        reverse=True,
    )
    return valid


def _extract_window_geometry(win: dict[str, Any]) -> Optional[dict[str, int]]:
    src = (
        win.get("frame")
        if isinstance(win.get("frame"), dict)
        else win.get("bounds")
        if isinstance(win.get("bounds"), dict)
        else win
    )
    try:
        x = int(round(float(src["x"])))
        y = int(round(float(src["y"])))
        w = int(round(float(src["width"])))
        h = int(round(float(src["height"])))
    except (KeyError, TypeError, ValueError):
        return None
    return {"x": x, "y": y, "width": w, "height": h} if (w >= 200 and h >= 200) else None


def _is_gemini_frontmost(session: str) -> bool:
    ok, data, _ = cua_call("list_apps", {"session": session}, timeout_s=8.0)
    if not ok:
        return False
    for app in data.get("apps") or []:
        if isinstance(app, dict) and app.get("bundle_id") == GEMINI_BUNDLE_ID:
            return bool(app.get("active") or app.get("frontmost"))
    return False


_MD_ROLE_RE = re.compile(r"\b(?P<role>AX[A-Za-z0-9_]+)\b")
_MD_NODE_START_RE = re.compile(r"^\s*(?:[-*+~]?\s*\[[^\]]+\]\s*AX[A-Za-z0-9_]+\b|[-*+~]\s+AX[A-Za-z0-9_]+\b)")
_MD_LEAD_IDX_RE = re.compile(r"^\s*[-*+~]?\s*\[(?P<idx>[^\]]+)\]")
_MD_META_START_RE = re.compile(
    r"\s+(?:\[(?:id=|identifier=|ax_id=|AXIdentifier=|token=|element_token=|ref=|enabled=|disabled\b|selected\b|focused\b|value=|s[A-Za-z0-9_-]+:\d+)|@\s*\()"
)


def _parse_tree_markdown_elements(tree_markdown: str, snapshot_id: str = "") -> list[dict[str, Any]]:
    logical_lines: list[str] = []
    current = ""
    for raw_line in (tree_markdown or "").splitlines():
        if _MD_NODE_START_RE.match(raw_line):
            if current:
                logical_lines.append(current)
            current = raw_line.strip()
        elif not current:
            if _MD_ROLE_RE.search(raw_line):
                current = raw_line.strip()
        else:
            cont = raw_line.strip()
            if cont:
                current = f"{current} {cont}"
    if current:
        logical_lines.append(current)

    els: list[dict[str, Any]] = []
    for line in logical_lines:
        m_role = _MD_ROLE_RE.search(line)
        if not m_role:
            continue
        role = m_role.group("role").strip()
        after_role = line[m_role.end() :].strip()
        m_lead = _MD_LEAD_IDX_RE.match(line)
        idx_raw = (m_lead.group("idx") or "").strip() if m_lead else ""

        label = ""
        m_meta = _MD_META_START_RE.search(after_role)
        lbl_head = after_role[: m_meta.start()].strip() if m_meta else after_role
        if len(lbl_head) >= 2 and lbl_head[0] == "(" and lbl_head[-1] == ")":
            label = lbl_head[1:-1].strip()
        elif len(lbl_head) >= 2 and lbl_head[0] == '"' and lbl_head[-1] == '"':
            label = lbl_head[1:-1].strip()
        else:
            m_lbl = re.match(r'^\((.*?)\)(?=\s+\[|\s+@|\s*$)', after_role)
            if m_lbl:
                label = m_lbl.group(1).strip()
            else:
                m_lbl2 = re.match(r'^"([^"]*)"', after_role)
                if m_lbl2:
                    label = m_lbl2.group(1).strip()
        if len(label) >= 2 and label[0] == '"' and label[-1] == '"':
            label = label[1:-1].strip()

        ident = ""
        token = ""
        enabled: Optional[bool] = None
        selected: Optional[bool] = None
        value = ""

        m_id = re.search(r"\b(?:id|identifier|ax_id|AXIdentifier)=([^\s\],]+)", after_role)
        if m_id:
            ident = m_id.group(1).strip().strip('"\'"')
        m_tok = re.search(r"\b(?:element_token|token|ref)=([^\s\],]+)", line)
        if m_tok:
            token = m_tok.group(1).strip().strip('"\'"')
        if not token:
            m_snap_tok = re.search(r"\[(s[A-Za-z0-9_-]+:\d+)\]", line)
            if m_snap_tok:
                token = m_snap_tok.group(1).strip()
        if not token:
            if ":" in idx_raw:
                token = idx_raw
            elif snapshot_id and idx_raw.isdigit():
                token = f"{snapshot_id}:{idx_raw}"

        if re.search(r"\benabled=false\b|\bdisabled\b", after_role, re.IGNORECASE):
            enabled = False
        elif re.search(r"\benabled=true\b", after_role, re.IGNORECASE):
            enabled = True
        if re.search(r"\bselected=true\b|\bselected\b", after_role, re.IGNORECASE):
            selected = True
        focused = bool(re.search(r"\bfocused=true\b|\bfocused\b", after_role, re.IGNORECASE))
        m_pos = re.search(r"@\s*\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", after_role)
        m_val = re.search(r'\bvalue="([^"]*)"', after_role)
        if m_val:
            value = m_val.group(1)
        if not value:
            m_eq = re.search(r'=\s*"((?:[^"\\]|\\.)*)"', after_role)
            if m_eq:
                value = m_eq.group(1).replace('\\"', '"').replace('\\n', '\n')

        el: dict[str, Any] = {
            "role": role,
            "label": label,
            "identifier": ident,
            "element_token": token,
        }
        if enabled is not None:
            el["enabled"] = enabled
        if selected is not None:
            el["selected"] = selected
        if focused:
            el["focused"] = True
        if m_pos:
            el["_md_xy"] = (int(round(float(m_pos.group(1)))), int(round(float(m_pos.group(2)))))
        if value:
            el["value"] = value
        els.append(el)
    return els


def _merge_elements_with_markdown(
    raw_els: list[dict[str, Any]], md_els: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not raw_els:
        return md_els
    if not md_els:
        return raw_els
    md_by_tok = {str(e["element_token"]): e for e in md_els if e.get("element_token")}
    md_by_role_lbl: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in md_els:
        key = (_el_role(e), _el_label(e))
        md_by_role_lbl.setdefault(key, []).append(e)

    merged: list[dict[str, Any]] = []
    for e in raw_els:
        item = dict(e)
        tok = _el_token(item)
        src = md_by_tok.get(tok) if tok else None
        if src is None:
            bucket = md_by_role_lbl.get((_el_role(item), _el_label(item)))
            if bucket:
                src = bucket.pop(0)
        if src is not None:
            if not _el_ident(item) and _el_ident(src):
                item["identifier"] = _el_ident(src)
            if not _el_token(item) and _el_token(src):
                item["element_token"] = _el_token(src)
            if not _el_label(item) and _el_label(src):
                item["label"] = _el_label(src)
            if "selected" not in item and "selected" in src:
                item["selected"] = src["selected"]
            if "focused" not in item and "focused" in src:
                item["focused"] = src["focused"]
            if "_md_xy" not in item and "_md_xy" in src:
                item["_md_xy"] = src["_md_xy"]
            if "enabled" not in item and "enabled" in src:
                item["enabled"] = src["enabled"]
            if not item.get("value") and src.get("value"):
                item["value"] = src["value"]
        merged.append(item)

    merged_ids = sum(1 for e in merged if _el_ident(e))
    md_ids = sum(1 for e in md_els if _el_ident(e))
    merged_toks = sum(1 for e in merged if _el_token(e))
    md_toks = sum(1 for e in md_els if _el_token(e))
    if (merged_ids == 0 and md_ids > 0) or (merged_toks == 0 and md_toks > 0):
        return md_els
    return merged


def probe_gemini_pids() -> set[int]:
    try:
        res = subprocess.run(
            ["pgrep", "-f", "/Gemini.app/Contents/MacOS/Gemini"], capture_output=True, text=True, timeout=5
        )
        if res.returncode != 0:
            return set()
        return {int(tok) for tok in res.stdout.split() if tok.strip().isdigit()}
    except (OSError, subprocess.SubprocessError):
        return set()


def _resolve_gemini_windows(session: str) -> tuple[Optional[int], list[dict[str, Any]], str]:
    """Locate native Gemini.app PID via pgrep/list_apps (strict bundle_id) and query list_windows by pid only."""
    last_err = ""
    tried_pids: set[int] = set()

    def _query_pid_windows(pid: int) -> list[dict[str, Any]]:
        nonlocal last_err
        if pid <= 0 or pid in tried_pids:
            return []
        tried_pids.add(pid)
        ok_w, wdata, err_w = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=10.0)
        if ok_w and isinstance(wdata.get("windows"), list):
            wins = _non_settings_windows(wdata["windows"], expected_pid=pid)
            if wins:
                return wins
        elif err_w:
            last_err = err_w
        return []

    # 1) Native process PIDs from pgrep -f /Gemini.app/Contents/MacOS/Gemini (immune to Chrome web tabs)
    for pid in sorted(probe_gemini_pids()):
        wins = _query_pid_windows(pid)
        if wins:
            return pid, wins, ""

    # 2) Strict bundle_id match from cua-driver list_apps -> list_windows({pid})
    ok_a, adata, err_a = cua_call("list_apps", {"session": session}, timeout_s=8.0)
    if ok_a:
        for app in adata.get("apps") or []:
            if isinstance(app, dict) and app.get("bundle_id") == GEMINI_BUNDLE_ID and isinstance(app.get("pid"), int):
                pid = int(app["pid"])
                wins = _query_pid_windows(pid)
                if wins:
                    return pid, wins, ""
    elif err_a:
        last_err = err_a

    # 3) Last resort: launch_app (only when native Gemini.app is not running or has no windows)
    ok_l, ldata, err_l = cua_call("launch_app", {"bundle_id": GEMINI_BUNDLE_ID, "session": session}, timeout_s=15.0)
    if ok_l and isinstance(ldata.get("pid"), int) and int(ldata["pid"]) > 0:
        pid = int(ldata["pid"])
        ok_w3, wdata3, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=10.0)
        raw = (wdata3.get("windows") if (ok_w3 and isinstance(wdata3.get("windows"), list)) else ldata.get("windows")) or []
        wins = _non_settings_windows(raw, expected_pid=pid) if isinstance(raw, list) else []
        if wins:
            return pid, wins, ""
        return pid, [], "no non-settings Gemini.app windows found"
    return None, [], err_l or last_err or "failed to resolve Gemini.app window"


def _read_elements(
    pid: int,
    window_id: Optional[int],
    session: str,
    query: str = "",
    max_elements: int = 400,
    timeout_ms: int = 45000,
    since: str = "",
    max_depth: Optional[int] = 13,
) -> tuple[bool, list[dict[str, Any]], str]:
    args: dict[str, Any] = {
        "pid": pid,
        "include_screenshot": False,
        "max_elements": max_elements,
        "timeout_ms": timeout_ms,
        "session": session,
    }
    if window_id is not None:
        args["window_id"] = window_id
    if query:
        args["query"] = query
    if since:
        args["since"] = since
    if max_depth is not None and max_depth > 0:
        args["max_depth"] = max_depth
    sub_timeout = max(8.0, (timeout_ms / 1000.0) + 5.0)
    ok, state, err = cua_call("get_window_state", args, timeout_s=sub_timeout)
    if not ok:
        err_low = err.lower()
        if any(k in err_low for k in ("invalid_arguments", "unknown", "unexpected")):
            for drop_keys in (("max_depth",), ("since", "max_depth"), ("timeout_ms", "since", "max_depth"), ("max_elements", "timeout_ms", "since", "max_depth"), ("max_elements", "timeout_ms", "since", "max_depth", "session")):
                fallback_args = {k: v for k, v in args.items() if k not in drop_keys}
                ok, state, err = cua_call("get_window_state", fallback_args, timeout_s=sub_timeout)
                if ok:
                    break
        if not ok:
            return False, [], err

    def _extract(st: dict[str, Any]) -> tuple[list[dict[str, Any]], str, str]:
        out_snap = str(st.get("snapshot_id") or "")
        raw_els = st.get("elements")
        if not isinstance(raw_els, list) or not raw_els:
            ax_tree = st.get("accessibility_tree")
            if isinstance(ax_tree, dict) and isinstance(ax_tree.get("elements"), list):
                raw_els = ax_tree.get("elements")
            elif isinstance(st.get("nodes"), list):
                raw_els = st.get("nodes")
        norm_els = [_normalize_element(e, snapshot_id=out_snap) for e in (raw_els or []) if isinstance(e, dict)]
        out_md = str(st.get("tree_markdown") or "")
        md_els = _parse_tree_markdown_elements(out_md, snapshot_id=out_snap) if out_md else []
        out_els = _merge_elements_with_markdown(norm_els, md_els)
        return out_els, out_md, out_snap

    els, md, snap_id = _extract(state)
    if not els and not md and not since and not any(k in state for k in ("elements", "tree_markdown", "snapshot_id")):
        # Retry with minimal stateless payload only when response lacked snapshot keys
        min_args: dict[str, Any] = {"pid": pid, "include_screenshot": False, "timeout_ms": timeout_ms}
        if window_id is not None:
            min_args["window_id"] = window_id
        if query:
            min_args["query"] = query
        ok2, state2, _ = cua_call("get_window_state", min_args, timeout_s=sub_timeout)
        if ok2:
            state = state2
            els, md, snap_id = _extract(state2)
    if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
        with contextlib.suppress(Exception):
            write_json_atomic(
                state_dir_path() / "last-window-state.json",
                {
                    "t": time.time(),
                    "query": query,
                    "keys": sorted(state.keys()),
                    "snapshot_id": snap_id,
                    "els_count": len(els),
                    "els_head": els[:3],
                    "md_head": md[:600],
                },
            )
    return True, els, md


def _cua_query_term(raw: str) -> str:
    """Sanitize a literal substring token for cua-driver query ('a|b' pipe-separated case-insensitive substring, NOT regex)."""
    return re.sub(r"\|+", " ", (raw or "").strip()).strip()


def _win_rect_dict(w: Optional[dict[str, Any]]) -> dict[str, float]:
    """Extract window geometry dict supporting cua-driver flat {x,y,width,height} as well as nested bounds/frame."""
    if not isinstance(w, dict):
        return {}
    src = (
        w.get("bounds")
        if isinstance(w.get("bounds"), dict)
        else w.get("frame")
        if isinstance(w.get("frame"), dict)
        else w
    )
    try:
        width = float(src.get("width") or 0)
        height = float(src.get("height") or 0)
        if width <= 0 and height <= 0 and "x" not in src and "y" not in src:
            return {}
        return {
            "x": float(src.get("x") or 0),
            "y": float(src.get("y") or 0),
            "width": width,
            "height": height,
        }
    except (TypeError, ValueError):
        return {}


def _composer_query(*extra: str, include_sidebar: bool = True) -> str:
    """Strict composer/toolbar AX query (paired with max_depth=13 & 45s ceiling so WebView streaming never truncates composer buttons)."""
    parts = (["sidebar.conversation."] if include_sidebar else []) + [
        "chat_input_text_field",
        "chat-input-mode-assign",
        "Folders",
        "folders",
        "folder",
        "文件夹",
        "資料夾",
        "个文件夹",
        "個資料夾",
        "All files & folders",
        "All files and folders",
        "所有文件和文件夹",
        "所有檔案和資料夾",
        "Home",
        "~",
        "Attach",
        "Remove",
        "移除",
        "send_button",
        "Assign a task",
        "分配任务",
        "New chat",
        "发起新对话",
        "新对话",
        "New notebook",
        "Students",
        "Scheduled",
        "Choose model",
        "选择模型",
        "Hydrogen",
        "usage limit",
        "Tasks will be",
        "上限",
        "恢复",
    ]
    home_base = _cua_query_term(Path(_real_user_home()).name)
    if home_base:
        parts.append(home_base)
    for item in extra:
        s = _cua_query_term(item)
        if s:
            parts.append(s)
    return "|".join(parts)


def _window_has_native_gemini_ident(els: list[dict[str, Any]]) -> bool:
    return any(
        _el_ident(el).startswith("sidebar.conversation.")
        or _el_ident(el) in ("chat_input_text_field", "chat-input-mode-assign")
        for el in els
    )


def _window_has_priority_native_ui(els: list[dict[str, Any]]) -> bool:
    return _window_has_native_gemini_ident(els)


def _window_has_gemini_ui(els: list[dict[str, Any]]) -> bool:
    """Return True when a native com.google.GeminiMacOS window shows conversation/composer UI or New chat."""
    if _window_has_native_gemini_ident(els):
        return True
    for el in els:
        if _el_role(el) in ("button", "axbutton") and NEW_CHAT_RE.search(_el_label(el)):
            return True
    return False


def _pick_verified_gemini_window(
    pid: int, wins: list[dict[str, Any]], session: str, *, require_gemini_ui: bool = False
) -> tuple[Optional[int], list[dict[str, Any]], str]:
    """Choose an on-screen native Gemini.app window whose AX tree is non-empty.

    Note: `wins` is already strictly filtered by `/Gemini.app/Contents/MacOS/Gemini` PID (`com.google.GeminiMacOS`).
    Native Gemini.app 1.153+ left sidebar natively includes `Library`, `Images`, `Scheduled`, `Students`, and
    `New notebook` nav buttons, so those labels MUST NEVER cause a native window to be rejected.
    Priority order:
      1) Non-Settings layer==0 window with `sidebar.conversation.*`, `chat_input_text_field`, or `chat-input-mode-assign`;
      2) Non-Settings layer==0 window with `New chat`;
      3) Non-Settings layer==0 window with any non-empty AX tree (when `require_gemini_ui=False`).
    """
    ui_fallback_wid: Optional[int] = None
    ui_fallback_els: list[dict[str, Any]] = []
    fallback_wid: Optional[int] = None
    fallback_els: list[dict[str, Any]] = []
    last_err = "empty AX tree"
    for w in wins:
        try:
            if int(w.get("layer") or 0) != 0:
                continue
        except (TypeError, ValueError):
            pass
        wid = int(w["window_id"])
        ok, els, md = _read_elements(pid, wid, session, query=f"{_composer_query()}|sidebar.conversation.", max_elements=800, max_depth=12)
        if not ok or not els:
            ok, els, md = _read_elements(pid, wid, session, query="sidebar.conversation.", max_elements=500)
        if not ok or not els:
            ok, els, md = _read_elements(pid, wid, session, max_elements=800, max_depth=12)
        if not ok:
            last_err = md or "get_window_state failed"
            continue
        if not els:
            last_err = f"win={wid} returned els=0"
            continue
        if any(_el_ident(e) == "settings_search_field" for e in els):
            last_err = f"win={wid} is Settings window"
            continue
        if not _window_has_priority_native_ui(els):
            ok_sb, sb_probe, _ = _read_elements(
                pid,
                wid,
                session,
                query="sidebar.conversation.|chat-input-mode-assign|chat_input_text_field",
                max_elements=120,
                timeout_ms=2500,
            )
            if ok_sb and sb_probe:
                els = list(els) + [e for e in sb_probe if e not in els]
        if _window_has_priority_native_ui(els):
            return wid, els, ""
        if _window_has_gemini_ui(els):
            if ui_fallback_wid is None:
                ui_fallback_wid = wid
                ui_fallback_els = els
            continue
        if not require_gemini_ui and fallback_wid is None:
            fallback_wid = wid
            fallback_els = els
        elif require_gemini_ui:
            last_err = f"win={wid} lacks Gemini conversation/New chat UI"
    if ui_fallback_wid is not None:
        return ui_fallback_wid, ui_fallback_els, ""
    if fallback_wid is not None:
        return fallback_wid, fallback_els, ""
    return None, [], last_err


def _extract_draft_and_convs(elements: list[dict[str, Any]]) -> tuple[bool, str, set[str]]:
    composer, send_btn = _find_composer_and_send(elements)
    selected_conv_id = ""
    conv_ids: set[str] = set()
    for el in elements:
        ident = _el_ident(el)
        if ident.startswith("sidebar.conversation."):
            conv_ids.add(ident)
            if el.get("selected") is True and not selected_conv_id:
                selected_conv_id = ident
    has_draft = False
    if composer and send_btn is not None:
        val = str(composer.get("value") or "").strip()
        if (
            val
            and val.lower() not in PLACEHOLDER_HINTS
            and not val.lower().startswith(("describe ", "ask ", "assign ", "enter ", "follow up", "type ", "reply", "message ", "queue ", "send "))
            and not (not selected_conv_id and val == Path.home().name)
        ):
            has_draft = True
    return has_draft, selected_conv_id, conv_ids


def _extract_draft_preview(elements: list[dict[str, Any]]) -> str:
    composer, _ = _find_composer_and_send(elements)
    if not composer:
        return ""
    return str(composer.get("value") or "").strip()[:80]


def _inspect_window_draft_and_selected_conv(
    pid: int,
    window_id: int,
    session: str,
    *,
    out_meta: Optional[dict[str, Any]] = None,
    window_title: str = "",
    prefetched_els: Optional[list[dict[str, Any]]] = None,
) -> tuple[bool, str, set[str]]:
    """Return (has_unsent_user_draft, selected_conversation_identifier, all_existing_conv_ids) in 1 fast bounded scan."""
    if prefetched_els is not None and any(_el_ident(e).startswith("sidebar.conversation.") for e in prefetched_els):
        combined_els = prefetched_els
        ok_comb = True
    else:
        ok_comb, combined_els, _ = _read_elements(
            pid,
            window_id,
            session,
            query=f"{_composer_query()}|sidebar.conversation.",
            max_elements=900,
            timeout_ms=45000,
            max_depth=13,
        )
    if not ok_comb:
        return False, "", set()
    has_draft, selected_conv_id, conv_ids = _extract_draft_and_convs(combined_els)
    if out_meta is not None:
        out_meta["draft_preview"] = _extract_draft_preview(combined_els) if has_draft else ""
        out_meta["elements"] = combined_els
    clean_wt = (window_title or "").strip()
    if not selected_conv_id and clean_wt and clean_wt.lower() != "gemini":
        for el in combined_els:
            ident = _el_ident(el)
            if ident.startswith("sidebar.conversation.") and _clean_sidebar_label(_el_label(el)) == clean_wt:
                selected_conv_id = ident
                break
    return has_draft, selected_conv_id, conv_ids


_NEW_WINDOW_MENU_UNSUPPORTED: bool = False


def _should_try_new_window() -> bool:
    """Return True when either GEMINI_QUEUE_SPAWN_NEW_WINDOW or GEMINI_QUEUE_TRY_NEW_WINDOW is '1'."""
    return (
        os.environ.get("GEMINI_QUEUE_SPAWN_NEW_WINDOW", "0") == "1"
        or os.environ.get("GEMINI_QUEUE_TRY_NEW_WINDOW", "0") == "1"
    )


def _allow_new_window_on_user_draft() -> bool:
    """Allow escaping primary-window user draft via secondary window unless explicitly disabled (=0)."""
    if _should_try_new_window():
        return True
    for env_key in ("GEMINI_QUEUE_SPAWN_NEW_WINDOW", "GEMINI_QUEUE_TRY_NEW_WINDOW"):
        raw = os.environ.get(env_key)
        if raw is not None and raw.strip() == "0":
            return False
    return True


def _try_open_secondary_gemini_window(
    pid: int,
    base_win_id: int,
    existing_ids: set[int],
    session: str,
    *,
    allow_hotkey_fallback: bool = True,
    force: bool = False,
) -> Optional[int]:
    """Attempt to spawn a dedicated secondary Gemini window in background (via File->New Window or Cmd+N)."""
    global _NEW_WINDOW_MENU_UNSUPPORTED
    if not force and _NEW_WINDOW_MENU_UNSUPPORTED and os.environ.get("GEMINI_QUEUE_FORCE_NEW_WINDOW") != "1":
        return None

    def _poll_spawned_window() -> Optional[int]:
        for wait_s in (0.35, 0.25):
            time.sleep(wait_s)
            ok_w, win_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
            if not ok_w or not isinstance(win_data.get("windows"), list):
                continue
            for w in _non_settings_windows(win_data["windows"], expected_pid=pid):
                if w.get("is_on_screen") is False:
                    continue
                wid = int(w["window_id"])
                if wid not in existing_ids:
                    verified = _pick_verified_gemini_window(pid, [w], session, require_gemini_ui=True)
                    if verified is not None:
                        return wid
        return None

    menu_invoked = False
    for menu_path in (["File", "New Window"], ["文件", "新建窗口"]):
        ok_m, _, _ = cua_call(
            "invoke_menu",
            {"pid": pid, "window_id": base_win_id, "path": menu_path, "session": session},
            timeout_s=5.0,
        )
        if ok_m:
            menu_invoked = True
            break
    if menu_invoked:
        spawned_wid = _poll_spawned_window()
        if spawned_wid is not None:
            _NEW_WINDOW_MENU_UNSUPPORTED = False
            return spawned_wid

    if allow_hotkey_fallback:
        ok_hk, _, _ = cua_call(
            "hotkey",
            {
                "target": {"kind": "window", "pid": pid, "window_id": base_win_id},
                "keys": ["cmd", "n"],
                "session": session,
            },
            timeout_s=5.0,
        )
        if ok_hk:
            spawned_wid = _poll_spawned_window()
            if spawned_wid is not None:
                _NEW_WINDOW_MENU_UNSUPPORTED = False
                return spawned_wid

    if not force:
        _NEW_WINDOW_MENU_UNSUPPORTED = True
    return None


def _restore_selected_conversation(pid: int, window_id: int, conv_ident: str, session: str) -> None:
    if not conv_ident:
        return
    ok, elements, _ = _read_elements(pid, window_id, session, query=conv_ident, max_elements=150, timeout_ms=1800, max_depth=13)
    if not ok:
        return
    for el in elements:
        if _el_ident(el) == conv_ident and el.get("element_token"):
            cua_call(
                "click",
                {
                    "target": {"kind": "window", "pid": pid, "window_id": window_id},
                    "element_token": str(el["element_token"]),
                    "session": session,
                },
                timeout_s=6.0,
            )
            return


@contextlib.contextmanager
def offscreen_gemini_workspace(job_id: str, *, enabled: bool = True):
    """Prepare Gemini.app target window in background mode, preferring any resident secondary window."""
    ctx: dict[str, Any] = {
        "cua_session": f"qdisp-{job_id}-{secrets.token_hex(3)}",
        "pid": None,
        "window_id": None,
        "display_id": None,
        "parked": False,
        "secondary_window": False,
        "keep_secondary": False,
        "has_user_draft": False,
        "draft_preview": "",
        "parent_conv_ident": "",
        "existing_conv_ids": set(),
        "initial_elements": [],
    }
    if not enabled or not resolve_cua_bin():
        yield ctx
        return

    use_agent_display = os.environ.get("GEMINI_QUEUE_AGENT_DISPLAY", "0") == "1"
    try_new_window = _should_try_new_window()
    keep_secondary = os.environ.get("GEMINI_QUEUE_KEEP_SECONDARY_WINDOW", "1") != "0"
    session = ctx["cua_session"]
    orig_geom: Optional[dict[str, int]] = None
    gemini_frontmost = False
    verified_els: list[dict[str, Any]] = []
    try:
        pid, valid_wins, _ = _resolve_gemini_windows(session)
        if isinstance(pid, int) and pid > 0:
            ctx["pid"] = pid
            if valid_wins:
                on_screen_wins = [w for w in valid_wins if w.get("is_on_screen") is not False]
                existing_ids = {int(w["window_id"]) for w in valid_wins}
                if use_agent_display:
                    gemini_frontmost = _is_gemini_frontmost(session)

                # 1) Reuse an already-open resident secondary window so Window #0 never switches tabs
                reused_sec_wid: Optional[int] = None
                if len(on_screen_wins) >= 2:
                    sec_wid_cand, sec_els_cand, _ = _pick_verified_gemini_window(
                        pid, on_screen_wins[1:], session, require_gemini_ui=True
                    )
                    if sec_wid_cand is not None:
                        reused_sec_wid = sec_wid_cand
                        verified_els = sec_els_cand

                if reused_sec_wid is not None:
                    ctx["window_id"] = reused_sec_wid
                    ctx["secondary_window"] = True
                    ctx["keep_secondary"] = True
                    log(f"QUEUE secondary-window {job_id} reusing resident background win={reused_sec_wid}")
                elif len(on_screen_wins) == 1:
                    # Single on-screen window fast path: skip separate _pick_verified_gemini_window scan!
                    primary = on_screen_wins[0]
                    primary_id = int(primary["window_id"])
                    if try_new_window:
                        sec_id = _try_open_secondary_gemini_window(pid, primary_id, existing_ids, session)
                        if sec_id is not None:
                            ctx["window_id"] = sec_id
                            ctx["secondary_window"] = True
                            ctx["keep_secondary"] = keep_secondary
                            log(f"QUEUE secondary-window {job_id} opened dedicated win={sec_id} (keep={keep_secondary})")
                        else:
                            ctx["window_id"] = primary_id
                            orig_geom = _extract_window_geometry(primary)
                    else:
                        ctx["window_id"] = primary_id
                        orig_geom = _extract_window_geometry(primary)
                else:
                    verified_wid, verified_els, _ = _pick_verified_gemini_window(pid, valid_wins, session)
                    primary = next((w for w in valid_wins if int(w["window_id"]) == verified_wid), valid_wins[0])
                    ctx["window_id"] = int(primary["window_id"])
                    orig_geom = _extract_window_geometry(primary)

                if ctx["window_id"]:
                    _ACTIVE_LAST_UI.update({"pid": pid, "window_id": ctx["window_id"], "session": session})
                    target_win_meta = next(
                        (w for w in valid_wins if int(w["window_id"]) == int(ctx["window_id"])), {}
                    )
                    draft_meta: dict[str, Any] = {}
                    has_draft, parent_conv, conv_ids = _inspect_window_draft_and_selected_conv(
                        pid,
                        ctx["window_id"],
                        session,
                        out_meta=draft_meta,
                        window_title=str(target_win_meta.get("title") or ""),
                        prefetched_els=verified_els if verified_els else None,
                    )
                    ctx["existing_conv_ids"] = conv_ids
                    ctx["initial_elements"] = list(draft_meta.get("elements") or verified_els or [])

                    # If the selected window has an unsent user draft and secondary window is allowed,
                    # escape immediately by reusing another clean window or spawning one (File->New Window / Cmd+N)
                    # instead of overwriting a draft or stalling in an endless 15s deferred_user_draft loop.
                    if has_draft and _allow_new_window_on_user_draft():
                        primary_draft_wid = int(ctx["window_id"])
                        escaped_sec_id: Optional[int] = None
                        escaped_sec_els: list[dict[str, Any]] = []
                        escaped_sec_convs: set[str] = set()
                        other_wins = [w for w in valid_wins if int(w["window_id"]) != primary_draft_wid]
                        if other_wins:
                            cand_wid, cand_els, _ = _pick_verified_gemini_window(
                                pid, other_wins, session, require_gemini_ui=False
                            )
                            if cand_wid is not None:
                                cand_meta: dict[str, Any] = {}
                                cand_has_draft, _, cand_convs = _inspect_window_draft_and_selected_conv(
                                    pid,
                                    cand_wid,
                                    session,
                                    out_meta=cand_meta,
                                    prefetched_els=cand_els if cand_els else None,
                                )
                                if not cand_has_draft:
                                    escaped_sec_id = cand_wid
                                    escaped_sec_els = list(cand_meta.get("elements") or cand_els or [])
                                    escaped_sec_convs = cand_convs
                        if escaped_sec_id is None:
                            spawned_sec = _try_open_secondary_gemini_window(
                                pid,
                                primary_draft_wid,
                                existing_ids,
                                session,
                                allow_hotkey_fallback=True,
                                force=True,
                            )
                            if spawned_sec is not None:
                                escaped_sec_id = spawned_sec
                                sec_meta: dict[str, Any] = {}
                                _, _, sec_convs = _inspect_window_draft_and_selected_conv(
                                    pid, spawned_sec, session, out_meta=sec_meta
                                )
                                escaped_sec_els = list(sec_meta.get("elements") or [])
                                escaped_sec_convs = sec_convs
                        if escaped_sec_id is not None:
                            ctx["window_id"] = escaped_sec_id
                            ctx["secondary_window"] = True
                            ctx["keep_secondary"] = keep_secondary
                            ctx["has_user_draft"] = False
                            ctx["draft_preview"] = ""
                            ctx["parent_conv_ident"] = ""
                            ctx["existing_conv_ids"] = escaped_sec_convs or conv_ids
                            ctx["initial_elements"] = escaped_sec_els
                            orig_geom = None
                            has_draft = False
                            _ACTIVE_LAST_UI.update({"pid": pid, "window_id": escaped_sec_id, "session": session})
                            log(
                                f"QUEUE secondary-window {job_id} primary win={primary_draft_wid} had user draft; "
                                f"switched to dedicated win={escaped_sec_id} (keep={keep_secondary})"
                            )
                            _trace_step(
                                "workspace_draft_escaped_to_secondary",
                                primary_wid=primary_draft_wid,
                                secondary_wid=escaped_sec_id,
                                keep_secondary=keep_secondary,
                            )

                    if has_draft:
                        ctx["secondary_window"] = False
                        ctx["keep_secondary"] = False
                        ctx["has_user_draft"] = True
                        ctx["draft_preview"] = str(draft_meta.get("draft_preview") or "")
                        ctx["parent_conv_ident"] = parent_conv
                    elif not ctx["secondary_window"]:
                        ctx["has_user_draft"] = False
                        ctx["draft_preview"] = ""
                        ctx["parent_conv_ident"] = parent_conv
                    _trace_step(
                        "workspace_selected",
                        pid=pid,
                        window_id=ctx["window_id"],
                        secondary_window=ctx["secondary_window"],
                        keep_secondary=ctx["keep_secondary"],
                        on_screen_wins=[int(w["window_id"]) for w in on_screen_wins],
                        has_user_draft=ctx["has_user_draft"],
                        draft_preview=ctx["draft_preview"],
                    )

        should_park = bool(
            use_agent_display
            and ctx["pid"]
            and ctx["window_id"]
            and not ctx["has_user_draft"]
            and (ctx["secondary_window"] or not gemini_frontmost)
        )
        if should_park:
            ok_d, disp, err_d = cua_call(
                "agent_display",
                {"action": "create", "width": 1440, "height": 960, "session": session},
                timeout_s=12.0,
            )
            if ok_d and disp.get("display_id") is not None:
                disp_id = disp["display_id"]
                dx = float(disp.get("x") or 0.0)
                dy = float(disp.get("y") or 0.0)
                if abs(dx) < 1.0 and abs(dy) < 1.0:
                    log(f"QUEUE agent_display {job_id} returned (0,0) mirror; removing to preserve user display")
                    cua_call("agent_display", {"action": "remove", "display_id": disp_id, "session": session}, timeout_s=8.0)
                else:
                    ctx["display_id"] = disp_id
                    ok_f, _, err_f = cua_call(
                        "set_window_frame",
                        {
                            "pid": ctx["pid"],
                            "window_id": ctx["window_id"],
                            "x": int(dx) + 40,
                            "y": int(dy) + 40,
                            "width": 1320,
                            "height": 860,
                            "session": session,
                        },
                        timeout_s=10.0,
                    )
                    ctx["parked"] = ok_f
                    log(
                        f"QUEUE agent_display {job_id} parked={ok_f} display={disp_id} "
                        f"origin=({int(dx)},{int(dy)}) win={ctx['window_id']} secondary={ctx['secondary_window']} err={err_f or '-'}"
                    )
            else:
                log(f"QUEUE agent_display {job_id} unavailable ({err_d or 'no display_id'}); continuing in-place background")
        yield ctx
    finally:
        with contextlib.suppress(Exception):
            if ctx["secondary_window"] and ctx["pid"] and ctx["window_id"]:
                if not ctx.get("keep_secondary"):
                    cua_call(
                        "hotkey",
                        {
                            "target": {"kind": "window", "pid": ctx["pid"], "window_id": ctx["window_id"]},
                            "keys": ["cmd", "w"],
                            "session": session,
                        },
                        timeout_s=6.0,
                    )
            else:
                if ctx["parent_conv_ident"] and ctx["pid"] and ctx["window_id"]:
                    _restore_selected_conversation(ctx["pid"], ctx["window_id"], ctx["parent_conv_ident"], session)
                if ctx["parked"] and orig_geom and ctx["pid"] and ctx["window_id"]:
                    cua_call(
                        "set_window_frame",
                        {
                            "pid": ctx["pid"],
                            "window_id": ctx["window_id"],
                            **orig_geom,
                            "session": session,
                        },
                        timeout_s=8.0,
                    )
            if ctx["display_id"] is not None:
                cua_call(
                    "agent_display",
                    {"action": "remove", "display_id": ctx["display_id"], "session": session},
                    timeout_s=8.0,
                )
            cua_call("end_session", {"session": session}, timeout_s=8.0)


# --------------------------------------------------------------------------- probes & ledger fallbacks (patchable in tests)


def probe_gemini_running() -> bool:
    return bool(probe_gemini_pids())


def probe_screen_locked() -> bool:
    try:
        res = subprocess.run(["ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=5)
        data = plistlib.loads(res.stdout)
    except Exception:
        return False
    users = data.get("IOConsoleUsers") if isinstance(data, dict) else None
    if isinstance(users, list):
        for u in users:
            if isinstance(u, dict) and u.get("CGSSessionScreenIsLocked"):
                return True
    return False


def probe_native_ax_readable_when_locked() -> tuple[bool, str]:
    """Verify Gemini.app's AX sidebar tree is still readable in pure background while screen is locked."""
    rc, data, err = _run_gemini_allow_json(["--list-sidebar"], timeout_s=45.0)
    if rc == 0 and bool(data.get("ok")) and int(data.get("count") or 0) > 0:
        return True, f"sidebar_count={int(data.get('count') or 0)}"
    detail = str(data.get("code") or data.get("error") or err or f"rc={rc}")[:160]
    return False, detail


def _safe_is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def _latest_chatstore_mtime() -> float:
    """Stat-only (<1ms) check for recent ChatInfo2.store / WAL writes from remote/assistant activity."""
    base = _real_user_home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Gemini"
    if not _safe_is_dir(base):
        return 0.0
    latest = 0.0
    with contextlib.suppress(OSError):
        for p in base.glob("user*/ChatInfo2.store*"):
            with contextlib.suppress(OSError):
                mt = p.stat().st_mtime
                if mt > latest:
                    latest = mt
    return latest


def probe_idle_seconds() -> float:
    try:
        res = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=5)
        for line in res.stdout.splitlines():
            if "HIDIdleTime" in line:
                return int(line.split("=")[-1].strip()) / 1_000_000_000.0
    except Exception:
        pass
    return 9999.0  # unknown -> do not block


def probe_quota_available() -> dict[str, Any]:
    ign_en, ign_src = resolve_effective_ignore_quota()
    if ign_en:
        return {"available": True, "ignored": True, "source": f"ignore_quota:{ign_src}"}
    if tracker is not None:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            return tracker.check_quota_availability()
    qfile = state_dir_path() / "gemini-quota-state.json"
    qdata = read_json(qfile) or {}
    exhausted = bool(qdata.get("exhausted"))
    until = max(float(qdata.get("cooldown_until") or 0), float(qdata.get("expires_at") or 0))
    if exhausted and until > time.time():
        return {"available": False, "source": str(qdata.get("source") or "quota_state_file")}
    return {"available": True, "source": "fallback_state_file"}


def open_task_worktrees() -> tuple[int, set[str]]:
    ledger: Optional[dict[str, Any]] = None
    if tracker is not None:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            paths = tracker.get_paths()
            ledger = tracker.load_ledger(paths["ledger_file"])
    if ledger is None:
        ledger = read_json(state_dir_path() / "gemini-dispatched-tasks.json") or {}
    count = 0
    dirs: set[str] = set()
    for t in ledger.get("tasks", []):
        if isinstance(t, dict) and not t.get("closed"):
            count += 1
            wt = str(t.get("worktree") or "").strip()
            if wt:
                dirs.add(norm_dir(wt))
    return count, dirs


def _reconcile_tracker_slots(root: Optional[Path] = None) -> dict[str, Any]:
    """Run zero-UI --auto-reconcile patrol to reclaim zombie tracker slots before max_open blocks dispatch."""
    if tracker is None:
        return {}
    with contextlib.suppress(Exception), _with_tracker_state_dir():
        _, res = tracker.cmd_patrol(
            argparse.Namespace(
                fixture=None,
                no_ui=True,
                auto_reconcile=True,
                stale_sec=float(getattr(tracker, "DEFAULT_STALE_RECONCILE_SEC", 14400.0)),
            )
        )
        if not isinstance(res, dict):
            return {}
        eff_root = root or queue_root()
        reconciled = res.get("reconciled_tasks") or []
        if reconciled and eff_root.exists():
            rename_ids: list[str] = []
            with queue_lock(eff_root):
                for rt in reconciled:
                    if not isinstance(rt, dict):
                        continue
                    cid = str(rt.get("conversation_id") or rt.get("id") or "").strip()
                    st = str(rt.get("status") or "已废弃").strip()
                    raw_t = str(rt.get("title") or "").strip()
                    target_title = _canonical_title_with_status(raw_t, st)
                    if not cid or not target_title:
                        continue
                    jid = _enqueue_reconcile_rename_locked(
                        eff_root,
                        cid,
                        target_title,
                        f"reconcile_stale_tracker:{st}",
                        close_tracker=False,
                    )
                    if jid:
                        rename_ids.append(jid)
            if rename_ids:
                res["sidebar_rename_job_ids"] = rename_ids
                log(f"QUEUE auto-reconcile enqueued sidebar renames={rename_ids}")
        return res
    return {}


# --------------------------------------------------------------------------- gates & eligibility


class Options:
    def __init__(
        self,
        *,
        max_open: int = DEFAULT_MAX_OPEN,
        min_idle: float = DEFAULT_MIN_IDLE_SEC,
        max_jobs: int = DEFAULT_MAX_JOBS_PER_RUN,
        use_guard: bool = True,
        executor: Optional[Callable[..., tuple[int, str]]] = None,
        dry_run: bool = False,
        exec_timeout: int = DEFAULT_EXEC_TIMEOUT_SEC,
        effort: str = "low",
        model: str = DEFAULT_AGY_MODEL,
        backend: str = DEFAULT_BACKEND,
        use_agent_display: Optional[bool] = None,
        ignore_runtime_config: bool = False,
    ) -> None:
        self.max_open = max_open
        self.min_idle = min_idle
        self.max_jobs = max_jobs
        self.use_guard = use_guard
        self.executor = executor
        self.dry_run = dry_run
        self.exec_timeout = exec_timeout
        self.effort = effort
        self.model = model
        self.backend = backend
        self.use_agent_display = (executor is None) if use_agent_display is None else bool(use_agent_display)
        self.ignore_runtime_config = bool(ignore_runtime_config)


def evaluate_global_gates(opts: Options) -> dict[str, Any]:
    """Gates that do not depend on the job (idle gate is evaluated per job: urgent/rename bypasses it)."""
    blocked: list[str] = []
    hard_blocked: list[str] = []
    dispatch_blocked: list[str] = []
    details: dict[str, Any] = {}
    eff_max_open, max_open_source, runtime_max_open = resolve_effective_max_open(
        opts.max_open,
        ignore_runtime_config=bool(getattr(opts, "ignore_runtime_config", False)),
    )
    quota = probe_quota_available()
    ign_en, ign_src = resolve_effective_ignore_quota(ignore_runtime_config=bool(getattr(opts, "ignore_runtime_config", False)))
    details["quota"] = {"available": bool(quota.get("available")), "source": quota.get("source"), "ignore_quota": ign_en, "ignore_quota_source": ign_src}
    if not quota.get("available"):
        blocked.append("quota_exhausted")
        dispatch_blocked.append("quota_exhausted")
    if not probe_gemini_running():
        blocked.append("gemini_not_running")
        hard_blocked.append("gemini_not_running")
    if probe_screen_locked():
        ignore_rc = bool(getattr(opts, "ignore_runtime_config", False))
        allow_locked, allow_locked_src = resolve_effective_allow_screen_locked(ignore_runtime_config=ignore_rc)
        eff_backend = resolve_executor_backend(
            resolve_effective_backend(opts.backend, ignore_runtime_config=ignore_rc)
        )
        if allow_locked and opts.executor is None and eff_backend == "native-ax":
            ax_ok, ax_detail = probe_native_ax_readable_when_locked()
            details["screen_locked"] = {
                "locked": True,
                "bypassed": bool(ax_ok),
                "ax_readable": bool(ax_ok),
                "allow_screen_locked": True,
                "source": allow_locked_src,
                "backend": eff_backend,
                "detail": ax_detail,
            }
            if not ax_ok:
                blocked.append("screen_locked")
                hard_blocked.append("screen_locked")
        else:
            details["screen_locked"] = {
                "locked": True,
                "bypassed": False,
                "ax_readable": None,
                "allow_screen_locked": bool(allow_locked),
                "source": allow_locked_src,
                "backend": eff_backend,
            }
            blocked.append("screen_locked")
            hard_blocked.append("screen_locked")
    else:
        details["screen_locked"] = {"locked": False}
    open_count, open_dirs = open_task_worktrees()
    details["open_tasks"] = open_count
    details["max_open"] = eff_max_open
    details["max_open_source"] = max_open_source
    if runtime_max_open is not None:
        details["runtime_max_open"] = runtime_max_open
    details["open_dirs"] = sorted(open_dirs)
    details["blocked_models"] = load_active_model_blocks()
    if open_count >= eff_max_open:
        cap = f"open_cap({open_count}/{eff_max_open})"
        blocked.append(cap)
        dispatch_blocked.append(cap)
    return {
        "ok": not blocked,
        "blocked_by": blocked,
        "hard_blocked_by": hard_blocked,
        "dispatch_blocked_by": dispatch_blocked,
        "details": details,
        "open_dirs": open_dirs,
    }


def _clean_depends_on(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(d).strip() for d in raw if str(d).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def eligible_jobs(
    root: Path,
    opts: Options,
    open_dirs: set[str],
    *,
    allow_dispatch: bool = True,
    allow_mgmt_dispatch: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    now = time.time()
    done_ids = {j["id"] for j in list_jobs(root, "done")}
    failed_aux_ids = {
        j["id"] for j in list_jobs(root, "failed") if job_kind(j) in ("rename", "delete", "send")
    }
    satisfied_dep_ids = done_ids | failed_aux_ids
    running_dirs = {
        norm_dir(str(j.get("dir") or ""))
        for j in list_jobs(root, "running")
        if job_kind(j) == "dispatch" and j.get("dir") and not j.get("allow_mgmt_title")
    }
    busy = running_dirs | open_dirs
    active_model_blocks = load_active_model_blocks(now=now)
    ignore_rc = bool(getattr(opts, "ignore_runtime_config", False))
    shared_monorepo_dirs = resolve_effective_shared_monorepo_dirs(ignore_runtime_config=ignore_rc)
    ready: list[dict[str, Any]] = []
    skipped: dict[str, str] = {}
    pending = sorted(
        list_jobs(root, "pending"),
        key=lambda j: (
            JOB_KIND_PRIORITY_TIER.get(job_kind(j), 1),
            -int(j.get("priority", 0)),
            float(j.get("created_at", 0)),
        ),
    )
    for job in pending:
        jid = job["id"]
        kind = job_kind(job)
        if float(job.get("not_before", 0) or 0) > now:
            skipped[jid] = "backoff"
            continue
        deps = [d for d in _clean_depends_on(job.get("depends_on")) if d not in satisfied_dep_ids]
        if deps:
            skipped[jid] = "waiting_for:" + ",".join(deps)
            continue
        if kind == "dispatch":
            is_mgmt_dispatch = bool(job.get("allow_mgmt_title"))
            if not allow_dispatch and not (allow_mgmt_dispatch and is_mgmt_dispatch):
                skipped[jid] = "dispatch_gated"
                continue
            eff_m = _effective_job_model(job, ignore_runtime_config=ignore_rc)
            bkey = eff_m or "__default__"
            if bkey in active_model_blocks:
                breason = str(active_model_blocks[bkey].get("reason") or "unavailable")
                skipped[jid] = f"model_blocked:{bkey}:{breason}"
                continue
            target_dir = norm_dir(str(job.get("dir") or ""))
            if job.get("wait_for_dir"):
                if target_dir and not Path(target_dir).is_dir():
                    skipped[jid] = "dir_not_ready"
                    continue
            elif opts.executor is None and target_dir and not resolve_execution_mount_dir(job):
                skipped[jid] = "dir_not_ready"
                continue
            if not is_mgmt_dispatch and target_dir in busy and target_dir not in shared_monorepo_dirs:
                skipped[jid] = "worktree_busy"
                continue
        ready.append(job)
    return ready, skipped


# --------------------------------------------------------------------------- producer & helper commands


PROMPT_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_~])(/(?:Volumes|Users|opt)/[^\s\"'`:;,()<>\[\]{}]+)")
PROMPT_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_~])(~/[^\s\"'`:;,()<>\[\]{}]+)")
HOME_CMD_RE = re.compile(r"\b(?:git\s+(?:push|fetch)|gh\s+)")
IGNORED_SYSTEM_PREFIXES = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/Applications",
    "/dev",
    "/etc",
    "/var",
    "/private",
    "/tmp",
)
NON_ATTACHABLE_ROOTS = {"/", "/Volumes", "/Users", "/opt"}


def _decode_prompt_b64(raw: str) -> str:
    cleaned = re.sub(r"\s+", "", raw)
    if not cleaned:
        raise ValueError("invalid --prompt-b64: empty")
    if not re.fullmatch(r"[A-Za-z0-9+/_-]+={0,2}", cleaned):
        raise ValueError("invalid --prompt-b64: invalid base64 characters")
    norm = cleaned.replace("-", "+").replace("_", "/")
    rem = len(norm) % 4
    if rem == 1:
        raise ValueError("invalid --prompt-b64: invalid base64 length")
    if rem:
        norm += "=" * (4 - rem)
    try:
        return base64.b64decode(norm, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid --prompt-b64: {exc}") from exc


def read_prompt(args: argparse.Namespace) -> str:
    prompt_b64 = getattr(args, "prompt_b64", None)
    if prompt_b64:
        return _decode_prompt_b64(str(prompt_b64))
    if args.prompt_file:
        if args.prompt_file == "-":
            return sys.stdin.read()
        return Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    if args.prompt:
        return args.prompt
    raise ValueError("one of --prompt-b64 / --prompt-file / --prompt is required")


def _is_ignored_system_path(path_str: str) -> bool:
    return any(path_str == p or path_str.startswith(p + "/") for p in IGNORED_SYSTEM_PREFIXES)


_WORKTREE_PLACEHOLDER_SLUGS = {"slug", "name", "xxx", "example", "branch", "worktree"}


def _extract_unique_isolated_worktree_dir(prompt: str, directory: str) -> str:
    """When --dir points to an existing main repo <repo> and prompt uniquely names <repo>-wt-<slug>, return that worktree path."""
    repo_norm = norm_dir(directory)
    if not repo_norm or not Path(repo_norm).is_dir():
        return ""
    if "-wt-" in Path(repo_norm).name:
        return ""
    home_str = norm_dir(str(_real_user_home()))
    prefixes: list[tuple[str, str]] = [(repo_norm, repo_norm)]
    if repo_norm.startswith(home_str + os.sep):
        rel = repo_norm[len(home_str) + 1 :]
        if rel:
            prefixes.append((f"~/{rel}", repo_norm))

    matched: list[str] = []
    for raw_prefix, canon_prefix in prefixes:
        pat = re.compile(rf"(?<![A-Za-z0-9_~/-]){re.escape(raw_prefix)}-wt-([A-Za-z0-9][A-Za-z0-9._-]*)")
        for m in pat.finditer(prompt or ""):
            slug = m.group(1).rstrip("._-")
            if not slug or slug.lower() in _WORKTREE_PLACEHOLDER_SLUGS:
                continue
            cand = norm_dir(f"{canon_prefix}-wt-{slug}")
            if cand and cand != repo_norm and cand not in matched:
                matched.append(cand)
    return matched[0] if len(matched) == 1 else ""


def resolve_execution_mount_dir(job: dict[str, Any]) -> str:
    """Resolve an existing physical directory to mount for execution while keeping job['dir'] as logical worktree mutex key."""
    target_dir = norm_dir(str(job.get("dir") or ""))
    if target_dir and Path(target_dir).is_dir():
        return target_dir
    for raw_ed in job.get("extra_dirs") or []:
        ed = norm_dir(str(raw_ed))
        if ed and Path(ed).is_dir():
            return ed
    home_str = norm_dir(str(_real_user_home()))
    if bool(job.get("needs_home")) and home_str and Path(home_str).is_dir():
        return home_str
    if target_dir:
        cur = Path(target_dir).parent
        while cur != cur.parent:
            cur_s = norm_dir(str(cur))
            if cur_s in NON_ATTACHABLE_ROOTS:
                break
            under_home = bool(home_str and (cur_s == home_str or cur_s.startswith(home_str + os.sep)))
            if not under_home and _is_ignored_system_path(cur_s):
                break
            if cur.is_dir():
                return cur_s
            cur = cur.parent
    return ""


def _infer_and_validate_job_dirs(
    prompt: str,
    directory: str,
    explicit_extra_dirs: list[str],
    needs_home: bool,
    allow_missing_dir: bool,
    *,
    wait_for_dir: bool = False,
) -> tuple[Optional[str], list[str], list[str]]:
    """Pre-flight validate --dir/--extra-dir/--no-home and auto-infer external dirs from prompt."""
    home_str = norm_dir(str(_real_user_home()))
    home_parent = norm_dir(str(Path(home_str).parent))
    home_tasks = norm_dir(str(Path(home_str) / "tasks"))

    # 1) --no-home conflict check
    if not needs_home:
        conflicts: list[str] = []
        for m in PROMPT_TILDE_PATH_RE.findall(prompt):
            conflicts.append(m.rstrip(".,。，、；：！？"))
        if f"{home_str}/" in prompt or re.search(rf"(?<![A-Za-z0-9_~]){re.escape(home_str)}(?![A-Za-z0-9_-])", prompt):
            conflicts.append(home_str)
        for token in ("~/.ssh", "~/.pocket", "~/.local"):
            if token in prompt and token not in conflicts:
                conflicts.append(token)
        for cmd_m in HOME_CMD_RE.findall(prompt):
            cmd_s = " ".join(cmd_m.split())
            if cmd_s not in conflicts:
                conflicts.append(cmd_s)
        if conflicts:
            deduped = list(dict.fromkeys(conflicts))[:5]
            return (
                f"pre-flight directory check failed: --no-home conflicts with prompt paths/commands requiring ~ ({', '.join(deduped)})",
                [],
                [],
            )

    # 2) Explicit --extra-dir existence check (evaluated first so valid extra_dirs can back deferred worktree creation)
    merged_extra: list[str] = []
    has_existing_extra_dir = False
    for raw_ed in explicit_extra_dirs:
        ed = norm_dir(raw_ed)
        if not ed:
            continue
        ed_exists = Path(ed).is_dir()
        if not ed_exists and not allow_missing_dir:
            return f"extra_dir not found: {ed}", [], []
        if ed_exists:
            has_existing_extra_dir = True
        if ed not in merged_extra:
            merged_extra.append(ed)

    # 3) --dir existence check (auto-mkdir under ~/tasks/ or /tmp/, or allow uncreated worktree when mountable parent exists)
    dir_path = Path(directory)
    if not dir_path.is_dir():
        is_auto_mkdir = (
            directory == home_tasks
            or directory.startswith(home_tasks + os.sep)
            or directory.startswith("/tmp/")
            or directory.startswith("/private/tmp/")
        )
        if is_auto_mkdir:
            dir_path.mkdir(parents=True, exist_ok=True)
        else:
            parent_path = dir_path.parent
            parent_norm = norm_dir(str(parent_path)) if str(parent_path) else ""
            parent_under_home = bool(
                home_str and (parent_norm == home_str or parent_norm.startswith(home_str + os.sep))
            )
            under_home_existing_parent = (
                needs_home
                and directory.startswith(home_str + os.sep)
                and parent_under_home
                and parent_norm not in NON_ATTACHABLE_ROOTS
                and parent_path.is_dir()
            )
            extra_dir_with_existing_parent = (
                has_existing_extra_dir
                and bool(parent_norm)
                and parent_norm not in NON_ATTACHABLE_ROOTS
                and parent_path.is_dir()
            )
            can_defer_worktree_creation = (not wait_for_dir) and (
                under_home_existing_parent or extra_dir_with_existing_parent
            )
            if not allow_missing_dir and not can_defer_worktree_creation:
                return f"dir not found: {directory}", [], []

    # 4) Scan prompt for external absolute paths outside ~ and auto-infer nearest existing dir
    candidates: list[str] = list(PROMPT_ABS_PATH_RE.findall(prompt))
    # When Path.home() is redirected to a test tempdir outside /Users, also scan sibling paths under home_parent.
    allow_mock_parent = bool(home_parent and home_parent not in NON_ATTACHABLE_ROOTS)
    if allow_mock_parent:
        mock_re = re.compile(rf"(?<![A-Za-z0-9_~])({re.escape(home_parent)}/[^\s\"'`:;,()<>\[\]{{}}]+)")
        candidates.extend(mock_re.findall(prompt))

    inferred: list[str] = []
    for raw_cand in candidates:
        cleaned = raw_cand.rstrip(".,。，、；：！？")
        if not cleaned:
            continue
        under_mock_parent = allow_mock_parent and (cleaned == home_parent or cleaned.startswith(home_parent + os.sep))
        if not under_mock_parent and _is_ignored_system_path(cleaned):
            continue
        cand_norm = norm_dir(cleaned)
        if cand_norm == home_str or cand_norm.startswith(home_str + os.sep):
            continue
        # Walk upward to nearest existing directory on disk
        cur = Path(cand_norm)
        found_dir: Optional[str] = None
        while True:
            cur_s = norm_dir(str(cur))
            if cur_s in NON_ATTACHABLE_ROOTS:
                break
            if not under_mock_parent and _is_ignored_system_path(cur_s):
                break
            if cur.is_dir():
                found_dir = cur_s
                break
            if cur.parent == cur:
                break
            cur = cur.parent
        if not found_dir:
            continue
        if found_dir == home_str or found_dir.startswith(home_str + os.sep):
            continue
        if found_dir == directory or found_dir.startswith(directory + os.sep):
            continue
        if found_dir not in merged_extra:
            merged_extra.append(found_dir)
            inferred.append(found_dir)

    return None, merged_extra, inferred


def _parse_project_and_base_title(title: str) -> tuple[str, str]:
    t = str(title or "").strip()
    m = PROJECT_TITLE_PARSE_RE.match(t)
    if m:
        proj = m.group(1).strip()
        rest = re.sub(r"\s*\(R\d+(?:提交送审|通过|打回)?\)\s*$", "", m.group(2).strip()).strip()
        return proj, (rest or m.group(2).strip())
    m2 = re.match(r"^\[[^\]]+\]\[([^\]]+)\](.+)$", t)
    if m2:
        return m2.group(1).strip(), m2.group(2).strip()
    return "通用", t


def _project_terminal_cleanup_prefixes(project: str) -> list[str]:
    p = str(project or "").strip()
    if not p:
        return []
    return [
        f"[已完成][{p}]",
        f"[已完结][{p}]",
        f"[已废弃][{p}]",
        f"[已完成][Review][{p}]",
        f"[已废弃][Review][{p}]",
        f"[已完成][Relay][{p}]",
        f"[已废弃][Relay][{p}]",
    ]


def resolve_effective_auto_cleanup_terminal(
    cli_flag: Optional[bool] = None,
    *,
    ignore_runtime_config: bool = False,
) -> tuple[bool, str]:
    if cli_flag is False:
        return False, "cli"
    raw_env = (os.environ.get("GEMINI_DISPATCH_AUTO_CLEANUP_TERMINAL") or "").strip().lower()
    if raw_env in ("0", "false", "no", "off"):
        return False, "env"
    if raw_env in ("1", "true", "yes", "on"):
        return True, "env"
    if not ignore_runtime_config:
        val = load_runtime_config().get("auto_cleanup_terminal")
        if isinstance(val, bool):
            return val, "queue_config"
    if cli_flag is True:
        return True, "cli_default"
    return False, "compat_default"


def _enqueue_project_terminal_cleanup_locked(
    root: Path,
    project: str,
    owner: str,
    now_ts: float,
) -> dict[str, Any]:
    proj = str(project or "").strip()
    if not proj or proj == "通用":
        return {"enqueued": False, "reason": "skipped_generic_project", "project": proj}
    prefixes = _project_terminal_cleanup_prefixes(proj)
    dedupe_key = hashlib.sha1(f"auto-cleanup-project\0{proj}".encode("utf-8")).hexdigest()[:16]
    for state in ("pending", "running", "review", "done"):
        for j in list_jobs(root, state):
            if j.get("dedupe_key") != dedupe_key:
                continue
            if state == "done" and now_ts - float(j.get("finished_at", 0) or 0) > AUTO_CLEANUP_PROJECT_COOLDOWN_SEC:
                continue
            return {
                "enqueued": False,
                "reason": "duplicate_or_cooldown",
                "existing_id": j.get("id", ""),
                "existing_state": state,
                "project": proj,
                "prefixes": prefixes,
            }
    reserved = {j["id"] for s in STATES for j in list_jobs(root, s) if j.get("id")}
    del_id = _new_unique_job_id(reserved)
    del_job: dict[str, Any] = {
        "version": 1,
        "kind": "delete",
        "id": del_id,
        "created_at": now_ts,
        "priority": DEFAULT_DELETE_PRIORITY,
        "urgent": False,
        "title": f"delete:auto-cleanup[{proj}]",
        "conversation_id": "",
        "match_title": "",
        "prefix": ",".join(prefixes),
        "prefixes": prefixes,
        "max_delete": 50,
        "allow_global_prefix": False,
        "allow_untagged": False,
        "allow_retire_mgmt": False,
        "close_tracker": True,
        "summary": f"auto-cleanup terminal chats for [{proj}] on new dispatch",
        "dir": "",
        "owner": owner or "auto-cleanup-on-dispatch",
        "depends_on": [],
        "dedupe_key": dedupe_key,
        "attempts": 0,
        "max_attempts": DEFAULT_MAX_ATTEMPTS,
        "not_before": now_ts + 20.0,
        "history": [],
    }
    add_history(del_job, "added", f"auto-cleanup project={proj}")
    write_json_atomic(job_file(root, "pending", del_id), del_job)
    log(f"QUEUE auto-cleanup-add {del_id} project=[{proj}] prefixes={len(prefixes)} not_before=+20s")
    return {
        "enqueued": True,
        "id": del_id,
        "project": proj,
        "prefixes": prefixes,
    }


def _canonical_title_with_status(title: str, status: str) -> str:
    t = str(title or "").strip()
    st = str(status or "").strip()
    if not t or not st or _is_protected_mgmt_label(t):
        return ""
    updated = re.sub(r"^\[(待开始|进行中|已完成|已完结|已废弃|阻塞)\]", f"[{st}]", t, count=1)
    if updated == t and not updated.startswith(f"[{st}]"):
        return ""
    return updated if RENAME_TITLE_RE.match(updated) else ""


def _norm_title_for_match(title: str) -> str:
    return re.sub(r"\]\s+", "]", str(title or "").strip()).strip()


def _resolve_conv_id_from_job_id(root: Path, job_id: str) -> str:
    jid = str(job_id or "").strip()
    if not jid:
        return ""
    for st in ("done", "running", "review", "pending", "failed"):
        p = job_file(root, st, jid)
        if not p.exists():
            continue
        data = read_json(p)
        if not isinstance(data, dict):
            continue
        res = data.get("result")
        raw = ""
        if isinstance(res, dict):
            raw = str(res.get("conversation_id") or "").strip()
        if not raw:
            raw = str(data.get("conversation_id") or "").strip()
        if raw.startswith("sidebar.conversation."):
            raw = raw.replace("sidebar.conversation.", "", 1)
        if raw:
            return raw
    return ""


def _enqueue_reconcile_rename_locked(
    root: Path,
    conv_id: str,
    new_title: str,
    reason: str,
    *,
    close_tracker: bool = False,
    priority: int = 40,
) -> Optional[str]:
    cid = str(conv_id or "").strip()
    if cid.startswith("sidebar.conversation."):
        cid = cid.replace("sidebar.conversation.", "", 1)
    clean_title = str(new_title or "").strip()
    if not cid or not clean_title or not RENAME_TITLE_RE.match(clean_title) or _is_protected_mgmt_label(clean_title):
        return None
    dedupe_key = hashlib.sha1(f"reconcile-rename\0{cid}\0{clean_title}".encode("utf-8")).hexdigest()[:16]
    now = time.time()
    for state in ("pending", "running", "review", "done"):
        for j in list_jobs(root, state):
            if j.get("dedupe_key") == dedupe_key:
                if state == "done" and now - float(j.get("finished_at", 0) or 0) > 1800.0:
                    continue
                return None
            if (
                state in ("pending", "running")
                and job_kind(j) == "rename"
                and str(j.get("conversation_id") or "").strip() == cid
                and str(j.get("title") or "").strip() == clean_title
            ):
                return None
    reserved = {j["id"] for s in STATES for j in list_jobs(root, s) if j.get("id")}
    job_id = _new_unique_job_id(reserved)
    job: dict[str, Any] = {
        "version": 1,
        "kind": "rename",
        "id": job_id,
        "created_at": now,
        "priority": int(priority),
        "urgent": False,
        "title": clean_title,
        "conversation_id": cid,
        "match_title": "",
        "allow_mgmt_rename": False,
        "close_tracker": bool(close_tracker),
        "summary": reason,
        "dir": "",
        "owner": "sidebar-reconcile",
        "depends_on": [],
        "dedupe_key": dedupe_key,
        "attempts": 0,
        "max_attempts": DEFAULT_MAX_ATTEMPTS,
        "not_before": 0,
        "history": [],
    }
    add_history(job, "added", reason)
    write_json_atomic(job_file(root, "pending", job_id), job)
    log(f"QUEUE reconcile-rename-add {job_id} conv={cid} title={clean_title!r} reason={reason}")
    return job_id


def reconcile_sidebar_titles(
    root: Path,
    *,
    dry_run: bool = False,
    sidebar_rows: Optional[list[dict[str, Any]]] = None,
    max_jobs: int = 20,
) -> dict[str, Any]:
    """Reconcile unnamed/drifted or stale-closed [进行中] sidebar rows against gemini-task-tracker."""
    ensure_dirs(root)
    if sidebar_rows is None:
        rc_ls, ls_data, ls_err = _run_gemini_allow_json(["--list-sidebar"], timeout_s=45.0)
        if rc_ls != 0 or not isinstance(ls_data, dict) or not ls_data.get("ok"):
            return {
                "ok": False,
                "action": "reconcile-sidebar",
                "error": str((ls_data or {}).get("error") or ls_err or f"list-sidebar failed (rc={rc_ls})"),
            }
        rows = list(ls_data.get("rows") or [])
    else:
        rows = list(sidebar_rows)

    tasks_by_cid: dict[str, dict[str, Any]] = {}
    eq_id_map: dict[str, set[str]] = {}
    if tracker is not None:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            paths = tracker.get_paths()
            ledger = tracker.load_ledger(paths["ledger_file"])
            seed_ids: set[str] = set()
            for r in rows:
                rcid = str(r.get("conversation_id") or "").strip().replace("sidebar.conversation.", "", 1)
                if rcid:
                    seed_ids.add(rcid)
            for t in ledger.get("tasks", []):
                if isinstance(t, dict):
                    for k in (t.get("conversation_id"), t.get("id"), t.get("robin_conversation_id")):
                        if k:
                            seed_ids.add(str(k).strip())
            if hasattr(tracker, "build_conversation_id_equivalence_map") and seed_ids:
                eq_id_map = tracker.build_conversation_id_equivalence_map(seed_ids)
            for t in ledger.get("tasks", []):
                if not isinstance(t, dict):
                    continue
                expanded_keys: set[str] = set()
                for raw_key in (
                    str(t.get("conversation_id") or "").strip(),
                    str(t.get("id") or "").strip(),
                    str(t.get("robin_conversation_id") or "").strip(),
                ):
                    if not raw_key:
                        continue
                    expanded_keys.add(raw_key)
                    if hasattr(tracker, "expand_conversation_id_variants"):
                        for v in tracker.expand_conversation_id_variants(raw_key):
                            expanded_keys.update(eq_id_map.get(v, {v}))
                for key in expanded_keys:
                    prev = tasks_by_cid.get(key)
                    if prev is None or (bool(t.get("closed")) and not bool(prev.get("closed"))) or float(t.get("updated_at") or 0.0) >= float(prev.get("updated_at") or 0.0):
                        tasks_by_cid[key] = t

    def _expand_chain_cids(raw_cid: str) -> set[str]:
        if not raw_cid:
            return set()
        if tracker is not None and hasattr(tracker, "resolve_equivalent_conversation_ids"):
            with contextlib.suppress(Exception):
                return tracker.resolve_equivalent_conversation_ids(raw_cid) | {raw_cid}
        return set(_resolve_sidebar_conv_ids_from_db(raw_cid)) | {raw_cid}

    chain_closed_map: dict[str, str] = {}
    cdir = review_chains_dir_path()
    if cdir.is_dir():
        for cp in sorted(cdir.glob("*.json")):
            cdata = read_json(cp)
            if not isinstance(cdata, dict) or not cdata.get("chain_id"):
                continue
            c_proj = str(cdata.get("project") or "通用").strip() or "通用"
            c_base = str(cdata.get("base_title") or "").strip()
            if not c_base:
                continue
            c_status = str(cdata.get("status") or "").strip()
            c_cur_round = int(cdata.get("round") or 1)
            c_max_rounds = int(cdata.get("max_review_rounds") or DEFAULT_MAX_REVIEW_ROUNDS)
            for rnd in cdata.get("rounds") or []:
                if not isinstance(rnd, dict):
                    continue
                r_num = int(rnd.get("round") or 1)
                exec_jid = str(rnd.get("exec_job_id") or "").strip()
                rev_jid = str(rnd.get("review_job_id") or "").strip()
                verdict = str(rnd.get("verdict") or "").strip().lower()
                if exec_jid and (
                    rev_jid
                    or c_status in ("reviewing", "approved", "blocked_max_rounds")
                    or c_cur_round > r_num
                    or bool(rnd.get("submitted_commit"))
                ):
                    exec_cid = _resolve_conv_id_from_job_id(root, exec_jid)
                    arch_exec = f"[已完成][{c_proj}]{c_base} (R{r_num}提交送审)"
                    if exec_cid and RENAME_TITLE_RE.match(arch_exec):
                        for ec in _expand_chain_cids(exec_cid):
                            chain_closed_map[ec] = arch_exec
                if rev_jid and verdict in ("approved", "rework", "blocked_max_rounds"):
                    rev_cid = _resolve_conv_id_from_job_id(root, rev_jid)
                    if verdict == "approved":
                        arch_rev = f"[已完成][Review][{c_proj}]{c_base} (R{r_num}通过)"
                    elif verdict == "blocked_max_rounds" or (c_status == "blocked_max_rounds" and r_num >= c_max_rounds):
                        arch_rev = f"[阻塞][Review][{c_proj}]{c_base} (达到最大打回轮次R{r_num})"
                    else:
                        arch_rev = f"[已完成][Review][{c_proj}]{c_base} (R{r_num}打回)"
                    if rev_cid and RENAME_TITLE_RE.match(arch_rev):
                        for rc_id in _expand_chain_cids(rev_cid):
                            chain_closed_map[rc_id] = arch_rev

    candidates: list[dict[str, Any]] = []
    untracked_stopped: list[dict[str, str]] = []
    untracked_unnamed: list[dict[str, str]] = []
    terminal_set = {"已完成", "已完结", "已废弃", "阻塞"}

    for r in rows:
        cid = str(r.get("conversation_id") or "").strip()
        if cid.startswith("sidebar.conversation."):
            cid = cid.replace("sidebar.conversation.", "", 1)
        raw_lbl = str(r.get("raw_label") or r.get("title") or "").strip()
        clean_title = _clean_sidebar_label(str(r.get("clean_label") or r.get("title") or raw_lbl))
        if not cid or _is_protected_mgmt_label(clean_title) or _is_protected_mgmt_label(raw_lbl):
            continue
        is_ui_active = any(sfx in raw_lbl for sfx in ACTIVE_RAW_SUFFIXES)

        if cid in chain_closed_map:
            target_arch = chain_closed_map[cid]
            needs_chain_fix = (not clean_title) or (not RENAME_TITLE_RE.match(clean_title))
            if clean_title == target_arch or (target_arch.startswith("[阻塞]") and clean_title.startswith("[阻塞]")):
                needs_chain_fix = False
            elif not needs_chain_fix:
                if target_arch.startswith("[阻塞]"):
                    needs_chain_fix = clean_title.startswith(("[进行中]", "[待开始]"))
                else:
                    needs_chain_fix = ACTIVE_TASK_STATUS_RE.match(clean_title) is not None
            if needs_chain_fix and not is_ui_active:
                candidates.append(
                    {
                        "conversation_id": cid,
                        "observed_title": clean_title,
                        "expected_title": target_arch,
                        "reason": "review_chain_finished",
                        "close_tracker": True,
                    }
                )
                continue

        t = tasks_by_cid.get(cid)
        if t is None:
            if not clean_title or not RENAME_TITLE_RE.match(clean_title):
                untracked_unnamed.append({"conversation_id": cid, "observed_title": clean_title})
            elif ACTIVE_TASK_STATUS_RE.match(clean_title) and not is_ui_active:
                untracked_stopped.append({"conversation_id": cid, "title": clean_title, "state": "untracked_idle"})
            continue

        t_closed = bool(t.get("closed"))
        t_status = str(t.get("status") or "进行中").strip()
        expected_status = t_status if (t_closed and t_status in terminal_set) else (t_status if t_status in ("待开始", "进行中") else "进行中")
        expected_title = _canonical_title_with_status(str(t.get("title") or ""), expected_status)
        if not expected_title:
            continue

        is_unnamed_or_drifted = (not clean_title) or (not RENAME_TITLE_RE.match(clean_title))
        is_stale_closed = (
            t_closed
            and expected_status in terminal_set
            and ACTIVE_TASK_STATUS_RE.match(clean_title) is not None
            and not clean_title.startswith(f"[{expected_status}]")
            and clean_title != expected_title
            and not is_ui_active
        )
        if is_unnamed_or_drifted:
            candidates.append(
                {
                    "conversation_id": cid,
                    "observed_title": clean_title,
                    "expected_title": expected_title,
                    "reason": "unnamed_or_drifted",
                    "close_tracker": False,
                }
            )
        elif is_stale_closed:
            candidates.append(
                {
                    "conversation_id": cid,
                    "observed_title": clean_title,
                    "expected_title": expected_title,
                    "reason": f"tracker_closed:{expected_status}",
                    "close_tracker": False,
                }
            )
        elif ACTIVE_TASK_STATUS_RE.match(clean_title) and not is_ui_active:
            untracked_stopped.append({"conversation_id": cid, "title": clean_title, "state": "tracker_open_idle"})

    enqueued: list[dict[str, str]] = []
    cap = max(1, int(max_jobs or 20))
    if not dry_run and candidates:
        with queue_lock(root):
            for item in candidates[:cap]:
                jid = _enqueue_reconcile_rename_locked(
                    root,
                    item["conversation_id"],
                    item["expected_title"],
                    item["reason"],
                    close_tracker=bool(item.get("close_tracker", False)),
                )
                if jid:
                    enqueued.append(
                        {
                            "job_id": jid,
                            "conversation_id": item["conversation_id"],
                            "title": item["expected_title"],
                            "reason": item["reason"],
                        }
                    )

    return {
        "ok": True,
        "action": "reconcile-sidebar",
        "dry_run": bool(dry_run),
        "scanned_rows": len(rows),
        "matched_candidates": len(candidates),
        "candidates": candidates,
        "enqueued_count": len(enqueued),
        "enqueued": enqueued,
        "untracked_stopped_in_progress": untracked_stopped,
        "untracked_unnamed": untracked_unnamed,
    }


def cmd_reconcile_sidebar(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    res = reconcile_sidebar_titles(
        root,
        dry_run=bool(getattr(args, "dry_run", False)),
        max_jobs=int(getattr(args, "max_jobs", 20) or 20),
    )
    return (0 if res.get("ok") else 1), res


def _git_isolated_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git_head_commit(directory: str) -> str:
    if not directory or not Path(directory).is_dir():
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", directory, "rev-parse", "HEAD"],
            env=_git_isolated_env(),
            capture_output=True,
            text=True,
            timeout=8,
        )
        if res.returncode == 0:
            return (res.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _check_git_worktree_clean(directory: str) -> tuple[bool, str, list[str]]:
    try:
        git_res = subprocess.run(
            ["git", "-C", directory, "status", "--porcelain"],
            env=_git_isolated_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"dirty_worktree_refused: git status error: {exc}", []
    if git_res.returncode != 0:
        err_tail = (git_res.stderr or git_res.stdout or "").strip()[:200]
        return False, f"dirty_worktree_refused: git status exited {git_res.returncode}: {err_tail}", []
    if git_res.stdout.strip():
        dirty_lines = [ln.rstrip() for ln in git_res.stdout.strip().splitlines() if ln.strip()]
        preview = " | ".join(dirty_lines[:8])
        return False, f"dirty_worktree_refused: {preview}", dirty_lines
    return True, "", []


def _queue_cli_invocation_str() -> str:
    return f'python3 "{Path(__file__).resolve()}"'


def _append_exec_review_protocol(
    *,
    original_prompt: str,
    chain_id: str,
    round_num: int,
    max_review_rounds: int,
    exec_model: str,
    review_model: str,
    active_title: str,
    directory: str,
    project: str,
    base_title: str,
    rework_feedback: str = "",
    rework_feedback_file: str = "",
) -> str:
    state_dir_str = str(_diag_base_dir())
    cli_cmd = _queue_cli_invocation_str()
    exec_label = (exec_model or "default").upper()
    rev_label = review_model.upper()
    archived_preview = f"[已完成][{project}]{base_title} (R{round_num}提交送审)"
    review_preview = f"[进行中][Review][{project}]{base_title} (R{round_num})"

    parts: list[str] = []
    if round_num > 1 and rework_feedback:
        parts.append(
            f"# 【第 R{round_num}/{max_review_rounds} 轮修复任务（{rev_label} Code Review 打回重修）】\n\n"
            f"上一轮（R{round_num - 1}）由 `{rev_label}` 执行的严格代码审查未通过。"
            f"请结合下方【原始任务需求规格】与【{rev_label} 打回修改意见】逐条完成修复、补充回归测试并实跑全绿后再次提交复审。\n"
        )
        parts.append(f"## 一、原始任务完整需求规格\n\n{original_prompt.strip()}\n")
        fb_ref = f"（反馈归档：`{rework_feedback_file}`）" if rework_feedback_file else ""
        parts.append(f"## 二、{rev_label} 第 R{round_num - 1} 轮打回修改意见{fb_ref}\n\n{rework_feedback.strip()}\n")
    else:
        parts.append(original_prompt.strip())

    protocol = f"""

================================================================
【自动送审协议（Review Handoff Protocol — Round R{round_num}/{max_review_rounds}）】
================================================================
本任务已启用「{exec_label} 执行 ⇄ {rev_label} 自动 Code Review」闭环（Chain ID: `{chain_id}`，目标目录: `{directory}`）。
当你完成全部代码开发、补充单测并本地实跑验证 100% 通过后，请严格按以下步骤交接送审：

1. **保持工作区干净并完成本地 Git Commit**：
   - 将所有有效业务代码与测试修改在 `{directory}` 目标分支上执行 `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "{directory}" commit ...`。
   - 严禁在业务仓库内遗留任何临时文件或未提交改动（确保 `git -C "{directory}" status --porcelain` 输出为空）。
   - 不要提前手动改名当前会话，也不要在未过审前执行最终破坏性发布操作（原任务收尾动作将在 `{rev_label}` 验收通过时收口）。

2. **执行单条原子送审命令（自动释放目录锁并唤起 `{rev_label}` Code Review）**：
   ```bash
   GEMINI_DISPATCH_STATE_DIR="{state_dir_str}" \\
   {cli_cmd} review \\
     --chain-id "{chain_id}" \\
     --phase submit \\
     --current-match-title "{active_title}" \\
     --summary "<一句话概括本轮改动文件、核心逻辑与实跑测试结果>"
   ```
   （该命令会自动将当前会话归档为 `{archived_preview}`、释放目录锁，并自动派发 `{review_preview}` 交由 `{rev_label}` 严格审查。）
"""
    return "\n\n".join(parts) + protocol


def _build_carbon_review_prompt(chain: dict[str, Any], round_num: int, submit_summary: str, submitted_commit: str) -> str:
    chain_id = str(chain["chain_id"])
    max_rounds = int(chain.get("max_review_rounds") or DEFAULT_MAX_REVIEW_ROUNDS)
    exec_label = str(chain.get("exec_model") or "default").upper()
    rev_label = str(chain.get("review_model") or "carbon").upper()
    project = str(chain.get("project") or "通用")
    base_title = str(chain.get("base_title") or "")
    directory = str(chain.get("dir") or "")
    branch = str(chain.get("branch") or "")
    base_commit = str(chain.get("base_commit") or "")
    last_rev_commit = str(chain.get("last_reviewed_commit") or "")
    review_title = f"[进行中][Review][{project}]{base_title} (R{round_num})"
    state_dir_str = str(_diag_base_dir())
    cli_cmd = _queue_cli_invocation_str()
    fb_path = str(review_feedback_file_path(chain_id, round_num))

    history_lines: list[str] = []
    for r_item in chain.get("rounds") or []:
        if not isinstance(r_item, dict):
            continue
        rn = int(r_item.get("round") or 0)
        if rn <= 0 or rn >= round_num:
            continue
        history_lines.append(
            f"- **R{rn}**: 提交摘要={r_item.get('submit_summary') or '-'} | "
            f"Commit={r_item.get('submitted_commit') or '-'} | "
            f"结论={r_item.get('verdict') or '-'} | "
            f"审查备注={r_item.get('review_summary') or '-'}"
        )
    history_block = "\n".join(history_lines) if history_lines else "- 当前为首轮送审（R1）。"

    if base_commit and submitted_commit and base_commit != submitted_commit:
        diff_cmds = (
            f'GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "{directory}" log --stat {base_commit}..{submitted_commit}\n'
            f'GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "{directory}" diff {base_commit}..{submitted_commit}'
        )
        if last_rev_commit and last_rev_commit not in (base_commit, submitted_commit):
            diff_cmds += (
                f'\n# 本轮增量修复 diff (R{round_num}):\n'
                f'GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "{directory}" diff {last_rev_commit}..{submitted_commit}'
            )
    else:
        diff_cmds = (
            f'GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "{directory}" log -n 5 --stat\n'
            f'GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "{directory}" show --stat HEAD'
        )

    return f"""# 【{rev_label} 独立代码审查（Code Review — Round R{round_num}/{max_rounds}）】

你是 `{rev_label}` 独立审查员，正在验收 `{exec_label}` 提交的第 **R{round_num}/{max_rounds}** 轮代码改动（Chain ID: `{chain_id}`，目标目录: `{directory}`{f"，分支: `{branch}`" if branch else ""}）。

## 一、原始任务完整需求规格（验收唯一准绳）

{str(chain.get("original_prompt") or "").strip()}

## 二、历史轮次与本轮送审摘要 & Git Diff 审查范围

### 历史轮次记录
{history_block}

### 本轮（R{round_num}）`{exec_label}` 送审摘要
- **送审摘要**：{submit_summary or "（未提供文字摘要，请直接核查 Git 提交与源码）"}
- **基准 Commit**：`{base_commit or "N/A"}`
- **本轮送审 HEAD**：`{submitted_commit or "HEAD"}`

请首先在 `{directory}` 执行以下只读 Git 审查命令核对完整改动：
```bash
{diff_cmds}
```

## 三、强制严格审查清单（严禁走过场或仅看摘要放行）

1. **功能完整性**：逐项对照【原始任务完整需求规格】，检查是否有遗漏需求、半成品逻辑、硬编码假数据或未接线分支。
2. **边界条件与并发/状态安全**：核查异常路径、空输入、跨进程锁/状态一致性、资源泄漏及潜在死锁风险。
3. **性能、安全与工作区洁净度**：检查是否存在性能退化、命令注入/越权风险，以及业务 Git 仓库是否混入无关临时文件（`git status --porcelain` 必须干净）。
4. **测试覆盖与实跑验证**：必须**亲自运行**相关单元测试 / 自检命令核验 100% 绿灯，并检查新增测试是否真正覆盖核心逻辑与边界场景。

## 四、审查终态裁决命令（二选一原子执行）

> **注意**：你在审查过程中**切勿修改业务代码替执行者修 Bug**（除非是原需求明确要求在最终验收通过后执行的 git push / merge 收尾动作），保持工作区 `git status --porcelain` 干净，然后严格按审查结论二选一执行：

### 路径 A：审查全部通过（Pass -> `approve` 完结任务链）
若所有需求、代码质量与实跑测试 100% 达标，请完成原任务要求的最终收尾动作（如原需求要求 push / merge 则执行，否则保持分支干净就绪），然后运行：
```bash
GEMINI_DISPATCH_STATE_DIR="{state_dir_str}" \\
{cli_cmd} review \\
  --chain-id "{chain_id}" \\
  --phase approve \\
  --current-match-title "{review_title}" \\
  --summary "<验收通过结论：已核验改动点、实跑测试结果与最终 commit>"
```

### 路径 B：发现问题不通过（Changes Requested -> `rework` 自动打回给 `{exec_label}` 修复）
若存在任何功能缺失、Bug、边界隐患或测试未覆盖/失败，请将**具体问题清单、文件路径与行号、复现方式及明确修复要求**写入状态目录反馈文件（绝不污染业务 git 工作区！），并执行原子打回命令：
```bash
cat <<'EOF_FEEDBACK' > "{fb_path}"
# R{round_num} Code Review 打回意见
1. [问题级别] `<文件路径>:<行号>` — 问题描述、根因分析与必须满足的修复验收标准
2. ...
EOF_FEEDBACK

GEMINI_DISPATCH_STATE_DIR="{state_dir_str}" \\
{cli_cmd} review \\
  --chain-id "{chain_id}" \\
  --phase rework \\
  --current-match-title "{review_title}" \\
  --feedback-file "{fb_path}" \\
  --summary "<一句话打回原因摘要>"
```
"""


def cmd_add(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    try:
        prompt = read_prompt(args).strip()
    except (OSError, ValueError) as exc:
        return 2, {"ok": False, "action": "add", "error": str(exc)}
    if not prompt:
        return 2, {"ok": False, "action": "add", "error": "empty prompt"}
    title = args.title.strip()
    allow_mgmt_title = bool(getattr(args, "allow_mgmt_title", False))
    if allow_mgmt_title:
        if not (TITLE_RE.match(title) or MGMT_TITLE_RE.match(title)):
            return 2, {"ok": False, "action": "add", "error": "title with --allow-mgmt-title must match ^\\[管理\\]\\s*\\S.* or ^\\[进行中\\]\\[项目\\]<内容>", "title": title}
    elif not TITLE_RE.match(title):
        return 2, {"ok": False, "action": "add", "error": "title must match ^\\[进行中\\]\\[项目\\]<内容>", "title": title}

    try:
        eff_model, model_source = resolve_effective_task_model(getattr(args, "model", None))
    except ValueError as exc:
        return 2, {"ok": False, "action": "add", "error": str(exc)}

    raw_rev_arg = getattr(args, "review_model", None)
    try:
        if allow_mgmt_title and not str(raw_rev_arg or "").strip():
            eff_review_model, review_model_source = "", "disabled_for_mgmt"
        else:
            eff_review_model, review_model_source = resolve_effective_review_model(raw_rev_arg)
    except ValueError as exc:
        return 2, {"ok": False, "action": "add", "error": str(exc)}

    max_review_rounds = int(
        getattr(args, "max_review_rounds", DEFAULT_MAX_REVIEW_ROUNDS)
        if getattr(args, "max_review_rounds", None) is not None
        else DEFAULT_MAX_REVIEW_ROUNDS
    )
    if max_review_rounds < 1:
        return 2, {"ok": False, "action": "add", "error": "--max-review-rounds must be >= 1"}

    keep_review_history = int(
        getattr(args, "keep_review_history", DEFAULT_KEEP_REVIEW_HISTORY)
        if getattr(args, "keep_review_history", None) is not None
        else DEFAULT_KEEP_REVIEW_HISTORY
    )
    if keep_review_history < 0:
        return 2, {"ok": False, "action": "add", "error": "--keep-review-history must be >= 0"}

    raw_chain_id = str(getattr(args, "review_chain_id", "") or "").strip()
    if raw_chain_id and not REVIEW_CHAIN_ID_RE.match(raw_chain_id):
        return 2, {"ok": False, "action": "add", "error": f"invalid --review-chain-id: {raw_chain_id!r}"}

    raw_directory = norm_dir(args.dir)
    directory = raw_directory
    no_home = bool(getattr(args, "no_home", False))
    needs_home = not no_home
    wait_for_dir = bool(getattr(args, "wait_for_dir", False))
    if eff_review_model and not needs_home:
        return 2, {
            "ok": False,
            "action": "add",
            "error": "--review-model requires home directory (~) mounted so the worker can invoke gemini-dispatch-queue review",
        }
    explicit_extra_list = [str(d) for d in (args.extra_dir or [])]
    promoted_worktree_dir = ""
    if not allow_mgmt_title and not wait_for_dir:
        cand_wt = _extract_unique_isolated_worktree_dir(prompt, raw_directory)
        if cand_wt:
            promoted_worktree_dir = cand_wt
            directory = cand_wt
            if raw_directory not in [norm_dir(x) for x in explicit_extra_list if str(x).strip()]:
                explicit_extra_list = [raw_directory] + explicit_extra_list
    preflight_err, merged_extra_dirs, inferred_extra_dirs = _infer_and_validate_job_dirs(
        prompt=prompt,
        directory=directory,
        explicit_extra_dirs=explicit_extra_list,
        needs_home=needs_home,
        allow_missing_dir=bool(getattr(args, "allow_missing_dir", False)),
        wait_for_dir=wait_for_dir,
    )
    if preflight_err:
        return 2, {"ok": False, "action": "add", "error": preflight_err}
    mount_probe_dir = (
        directory
        if Path(directory).is_dir()
        else (resolve_execution_mount_dir({"dir": directory, "extra_dirs": merged_extra_dirs, "needs_home": needs_home}) or directory)
    )
    pending_dirs = [mount_probe_dir] + [d for d in merged_extra_dirs if d != mount_probe_dir]
    if needs_home:
        home_norm = norm_dir(str(_real_user_home()))
        if home_norm not in pending_dirs:
            pending_dirs = [home_norm] + pending_dirs
    require_auth = bool(getattr(args, "require_authorized", False)) or (
        os.environ.get("GEMINI_DISPATCH_REQUIRE_AUTHORIZED", "0") == "1"
    )
    mount_check = check_dirs_mount_coverage(pending_dirs, skip_if_busy=not require_auth, root=root)
    if mount_check.get("checked") and mount_check.get("uncovered_dirs"):
        uncovered = mount_check["uncovered_dirs"]
        if require_auth:
            return 2, {
                "ok": False,
                "action": "add",
                "error": f"directories not under Gemini authorized folders: {', '.join(uncovered)}",
                "mount_check": mount_check,
            }
        log(f"QUEUE add mount_check warning: uncovered_dirs={uncovered} alias={mount_check.get('active_user_alias') or '-'}")

    if args.dedupe_key:
        dedupe_key = args.dedupe_key
    elif eff_model or eff_review_model:
        dedupe_key = hashlib.sha1(
            f"{directory}\0{title}\0{prompt}\0{eff_model}\0{eff_review_model}".encode("utf-8")
        ).hexdigest()[:16]
    else:
        dedupe_key = hashlib.sha1(f"{directory}\0{title}\0{prompt}".encode("utf-8")).hexdigest()[:16]

    review_chain_id = ""
    review_chain_path_str = ""
    precomputed_base_commit = (_git_head_commit(directory) or _git_head_commit(raw_directory)) if eff_review_model else ""

    with queue_lock(root):
        if not args.force:
            now = time.time()
            for state in ("pending", "running", "review", "done"):
                for j in list_jobs(root, state):
                    if j.get("dedupe_key") != dedupe_key:
                        continue
                    if state == "done" and now - float(j.get("finished_at", 0) or 0) > DEDUPE_DONE_WINDOW_SEC:
                        continue
                    dup_resp: dict[str, Any] = {
                        "ok": True,
                        "action": "add",
                        "duplicate": True,
                        "id": j["id"],
                        "state": state,
                    }
                    if j.get("review_chain_id"):
                        dup_resp["review_chain_id"] = j["review_chain_id"]
                    return 0, dup_resp

        now_ts = time.time()
        job_id = f"q_{int(now_ts * 1000)}_{secrets.token_hex(2)}"
        caller_origin = args.owner or ("gemini-desktop" if ".gemini/users/" in str(Path.cwd()) else "")
        dispatched_prompt = prompt

        if eff_review_model:
            review_chain_id = raw_chain_id or f"rc_{int(now_ts * 1000)}_{secrets.token_hex(2)}"
            cfile = review_chain_file_path(review_chain_id)
            if cfile.exists() and not args.force:
                return 2, {"ok": False, "action": "add", "error": f"review chain already exists: {review_chain_id}"}
            project, base_title = _parse_project_and_base_title(title)
            base_commit = precomputed_base_commit
            dispatched_prompt = _append_exec_review_protocol(
                original_prompt=prompt,
                chain_id=review_chain_id,
                round_num=1,
                max_review_rounds=max_review_rounds,
                exec_model=eff_model,
                review_model=eff_review_model,
                active_title=title,
                directory=directory,
                project=project,
                base_title=base_title,
            )
            chain_state: dict[str, Any] = {
                "version": 1,
                "chain_id": review_chain_id,
                "status": "executing",
                "round": 1,
                "max_review_rounds": max_review_rounds,
                "keep_review_history": keep_review_history,
                "exec_model": eff_model,
                "review_model": eff_review_model,
                "project": project,
                "base_title": base_title,
                "initial_title": title,
                "active_title": title,
                "dir": directory,
                "branch": args.branch or "",
                "extra_dirs": merged_extra_dirs,
                "needs_home": needs_home,
                "owner": caller_origin,
                "priority": int(args.priority),
                "base_commit": base_commit,
                "last_reviewed_commit": "",
                "original_prompt": prompt,
                "rounds": [
                    {
                        "round": 1,
                        "exec_job_id": job_id,
                        "exec_title": title,
                        "exec_enqueued_at": now_ts,
                        "submit_summary": "",
                        "submitted_commit": "",
                        "review_job_id": "",
                        "review_title": "",
                        "verdict": "",
                        "review_summary": "",
                        "feedback_file": "",
                    }
                ],
                "completed_history": [],
                "created_at": now_ts,
                "updated_at": now_ts,
            }
            cfile.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(cfile, chain_state)
            review_chain_path_str = str(cfile)

        job: dict[str, Any] = {
            "version": 1,
            "kind": "dispatch",
            "id": job_id,
            "created_at": now_ts,
            "priority": int(args.priority),
            "urgent": bool(args.urgent),
            "title": title,
            "allow_mgmt_title": allow_mgmt_title,
            "dir": directory,
            "branch": args.branch or "",
            "extra_dirs": merged_extra_dirs,
            "needs_home": needs_home,
            "owner": caller_origin,
            "depends_on": _clean_depends_on(args.depends_on),
            "dedupe_key": dedupe_key,
            "prompt": dispatched_prompt,
            "attempts": 0,
            "max_attempts": int(args.max_attempts),
            "not_before": 0,
            "history": [],
        }
        if wait_for_dir:
            job["wait_for_dir"] = True
        if eff_model:
            job["model"] = eff_model
        if review_chain_id:
            job["review_chain_id"] = review_chain_id
            job["review_model"] = eff_review_model
            job["review_round"] = 1
            job["review_role"] = "exec"

        add_history(job, "added", f"owner={job['owner']}" + (f" model={eff_model}" if eff_model else "") + (f" review={eff_review_model}({review_chain_id})" if review_chain_id else ""))
        write_json_atomic(job_file(root, "pending", job_id), job)
        position = len(list_jobs(root, "pending"))

        auto_cleanup_info: Optional[dict[str, Any]] = None
        if not allow_mgmt_title:
            eff_cleanup, cleanup_src = resolve_effective_auto_cleanup_terminal(
                getattr(args, "cleanup_terminal", None)
            )
            if eff_cleanup:
                cleanup_proj, _ = _parse_project_and_base_title(title)
                auto_cleanup_info = _enqueue_project_terminal_cleanup_locked(
                    root, cleanup_proj, caller_origin, now_ts
                )
                auto_cleanup_info["source"] = cleanup_src
            elif getattr(args, "cleanup_terminal", None) is False or cleanup_src in ("cli", "env", "queue_config"):
                auto_cleanup_info = {"enqueued": False, "reason": "disabled", "source": cleanup_src}

    attached_dirs = _required_folders(job)
    log(
        f"QUEUE add {job_id} title={title!r} dir={directory} model={eff_model or '-'} "
        f"review={eff_review_model or '-'} chain={review_chain_id or '-'} owner={caller_origin or '-'} "
        f"position={position} attached={attached_dirs}"
        + (f" promoted_from={raw_directory}" if promoted_worktree_dir else "")
    )
    resp: dict[str, Any] = {
        "ok": True,
        "action": "add",
        "kind": "dispatch",
        "duplicate": False,
        "id": job_id,
        "position": position,
        "dir": directory,
        "model": eff_model,
        "model_source": model_source,
        "attached_dirs": attached_dirs,
        "auto_inferred_extra_dirs": inferred_extra_dirs,
        "mount_check": mount_check,
    }
    if promoted_worktree_dir:
        resp["auto_promoted_worktree_dir"] = promoted_worktree_dir
    if auto_cleanup_info is not None:
        resp["auto_cleanup"] = auto_cleanup_info
    active_blocks = load_active_model_blocks()
    add_bkey = eff_model or "__default__"
    if add_bkey in active_blocks:
        resp["model_currently_blocked"] = active_blocks[add_bkey]
    if review_chain_id:
        resp["review_chain_id"] = review_chain_id
        resp["review_model"] = eff_review_model
        resp["review_model_source"] = review_model_source
        resp["max_review_rounds"] = max_review_rounds
        resp["keep_review_history"] = keep_review_history
        resp["review_chain_file"] = review_chain_path_str
    return 0, resp


def cmd_resolve_mount(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    target = norm_dir(args.dir)
    cov = check_dirs_mount_coverage([target])
    if not cov.get("checked"):
        return 1, {
            "ok": False,
            "action": "resolve-mount",
            "target": target,
            "error": "gemini-allow --authorized-folders unavailable",
        }
    mount_dir = (cov.get("covered") or {}).get(target, "")
    return 0, {
        "ok": True,
        "action": "resolve-mount",
        "target": target,
        "active_user_alias": cov.get("active_user_alias", ""),
        "mounted": bool(mount_dir),
        "mount_dir": mount_dir,
        "authorized_folders": cov.get("authorized_folders", []),
    }


def cmd_rename(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    conv_id = (args.conversation_id or "").strip()
    if conv_id.startswith("sidebar.conversation."):
        conv_id = conv_id.replace("sidebar.conversation.", "", 1)
    match_title = (args.match_title or "").strip()
    if not conv_id and not match_title:
        return 2, {"ok": False, "action": "rename", "error": "one of --conversation-id or --match-title is required"}
    title = (args.title or "").strip()
    if not RENAME_TITLE_RE.match(title):
        return 2, {
            "ok": False,
            "action": "rename",
            "error": "title must match canonical [状态][项目]<内容> or [管理] format",
            "title": title,
        }
    dedupe_key = args.dedupe_key or hashlib.sha1(f"rename\0{conv_id}\0{match_title}\0{title}".encode("utf-8")).hexdigest()[:16]

    with queue_lock(root):
        if not args.force:
            now = time.time()
            for state in ("pending", "running", "review", "done"):
                for j in list_jobs(root, state):
                    if j.get("dedupe_key") != dedupe_key:
                        continue
                    if state == "done" and now - float(j.get("finished_at", 0) or 0) > DEDUPE_DONE_WINDOW_SEC:
                        continue
                    return 0, {
                        "ok": True,
                        "action": "rename",
                        "kind": "rename",
                        "duplicate": True,
                        "id": j["id"],
                        "state": state,
                    }
        job_id = f"q_{int(time.time() * 1000)}_{secrets.token_hex(2)}"
        caller_origin = args.owner or ("gemini-desktop" if ".gemini/users/" in str(Path.cwd()) else "")
        job = {
            "version": 1,
            "kind": "rename",
            "id": job_id,
            "created_at": time.time(),
            "priority": int(args.priority),
            "urgent": bool(args.urgent),
            "title": title,
            "conversation_id": conv_id,
            "match_title": match_title,
            "allow_mgmt_rename": bool(getattr(args, "allow_mgmt_rename", False)),
            "close_tracker": bool(args.close_tracker),
            "summary": (args.summary or "").strip(),
            "dir": "",
            "owner": caller_origin,
            "depends_on": _clean_depends_on(args.depends_on),
            "dedupe_key": dedupe_key,
            "attempts": 0,
            "max_attempts": int(args.max_attempts),
            "not_before": (time.time() + float(getattr(args, "delay_sec", 0.0) or 0.0))
            if float(getattr(args, "delay_sec", 0.0) or 0.0) > 0
            else 0,
            "history": [],
        }
        add_history(job, "added", f"rename target={conv_id or match_title}")
        write_json_atomic(job_file(root, "pending", job_id), job)
        position = len(list_jobs(root, "pending"))
    log(f"QUEUE rename-add {job_id} target={conv_id or match_title!r} title={title!r} position={position}")
    return 0, {"ok": True, "action": "rename", "kind": "rename", "duplicate": False, "id": job_id, "position": position}


def cmd_delete(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    conv_id = (args.conversation_id or "").strip()
    if conv_id.startswith("sidebar.conversation."):
        conv_id = conv_id.replace("sidebar.conversation.", "", 1)
    match_title = (args.match_title or "").strip()
    raw_pf = getattr(args, "prefixes", None) or getattr(args, "prefix", None)
    if isinstance(raw_pf, (list, tuple)):
        prefixes = [str(p).strip() for p in raw_pf if str(p).strip()]
    else:
        s_pf = str(raw_pf or "").strip()
        prefixes = [s_pf] if s_pf else []
    allow_untagged = bool(getattr(args, "allow_untagged", False))
    allow_retire_mgmt = bool(getattr(args, "allow_retire_mgmt", False))
    allow_global_prefix = bool(getattr(args, "allow_global_prefix", False))
    max_delete = max(1, int(getattr(args, "max_delete", 50) or 50))

    if not conv_id and not match_title and not prefixes:
        return 2, {
            "ok": False,
            "action": "delete",
            "error": "one of --conversation-id, --match-title, or --prefix is required",
        }
    if prefixes and (conv_id or match_title):
        return 2, {
            "ok": False,
            "action": "delete",
            "error": "cannot combine --prefix batch mode with --conversation-id or --match-title",
        }
    if allow_untagged and not conv_id:
        return 2, {
            "ok": False,
            "action": "delete",
            "error": "--allow-untagged requires an explicit --conversation-id",
        }
    if allow_retire_mgmt and (not conv_id or prefixes):
        return 2, {
            "ok": False,
            "action": "delete",
            "error": "--allow-retire-mgmt requires an explicit --conversation-id and cannot be used with --prefix",
        }

    for p in prefixes:
        if _is_protected_mgmt_label(p) or "[管理]" in p:
            return 2, {
                "ok": False,
                "action": "delete",
                "error": f"refused_protected_mgmt: prefix {p!r} targets protected [管理] conversations",
            }
        if ACTIVE_TASK_STATUS_RE.match(p):
            return 2, {
                "ok": False,
                "action": "delete",
                "error": f"refused_active_task: prefix {p!r} targets active/blocked conversations",
            }
        is_valid_global = allow_global_prefix and (p in GLOBAL_TERMINAL_EXACT_PREFIXES)
        if not is_valid_global and (not TERMINAL_DELETE_PREFIX_RE.match(p) or len(p) < 5 or not DELETE_PREFIX_GATE_RE.match(p)):
            return 2, {
                "ok": False,
                "action": "delete",
                "error": f"prefix {p!r} must start with [已完成], [已完结], [完结], or [已废弃] followed by a project scope (or pass --allow-global-prefix)",
            }

    if match_title:
        if _is_protected_mgmt_label(match_title):
            return 2, {
                "ok": False,
                "action": "delete",
                "error": f"refused_protected_mgmt: cannot delete protected [管理] conversation {match_title!r}",
            }
        if ACTIVE_TASK_STATUS_RE.match(match_title):
            return 2, {
                "ok": False,
                "action": "delete",
                "error": f"refused_active_task: cannot delete active/blocked conversation {match_title!r}",
            }
        if not conv_id and not DELETABLE_TERMINAL_RE.match(match_title):
            return 2, {
                "ok": False,
                "action": "delete",
                "error": "--match-title without --conversation-id must start with [已完成], [已完结], or [已废弃]",
            }

    target_desc = ",".join(prefixes) if prefixes else (conv_id or match_title)
    dedupe_key = args.dedupe_key or hashlib.sha1(
        f"delete\0{conv_id}\0{match_title}\0{'|'.join(prefixes)}".encode("utf-8")
    ).hexdigest()[:16]

    with queue_lock(root):
        if not args.force:
            now = time.time()
            for state in ("pending", "running", "review", "done"):
                for j in list_jobs(root, state):
                    if j.get("dedupe_key") != dedupe_key:
                        continue
                    if state == "done" and now - float(j.get("finished_at", 0) or 0) > DEDUPE_DONE_WINDOW_SEC:
                        continue
                    return 0, {
                        "ok": True,
                        "action": "delete",
                        "kind": "delete",
                        "duplicate": True,
                        "id": j["id"],
                        "state": state,
                    }
        deps = _clean_depends_on(args.depends_on)
        if conv_id:
            for existing in list_jobs(root, "pending") + list_jobs(root, "running"):
                if (
                    job_kind(existing) == "rename"
                    and str(existing.get("conversation_id") or "").strip() == conv_id
                    and str(existing.get("id") or "") not in deps
                ):
                    deps.append(str(existing["id"]))
        job_id = f"q_{int(time.time() * 1000)}_{secrets.token_hex(2)}"
        caller_origin = args.owner or ("gemini-desktop" if ".gemini/users/" in str(Path.cwd()) else "")
        job = {
            "version": 1,
            "kind": "delete",
            "id": job_id,
            "created_at": time.time(),
            "priority": int(args.priority),
            "urgent": bool(args.urgent),
            "title": f"delete:{target_desc}",
            "conversation_id": conv_id,
            "match_title": match_title,
            "prefix": prefixes[0] if len(prefixes) == 1 else (",".join(prefixes) if prefixes else ""),
            "prefixes": prefixes,
            "max_delete": max_delete,
            "allow_global_prefix": allow_global_prefix,
            "allow_untagged": bool(allow_untagged and conv_id),
            "allow_retire_mgmt": bool(allow_retire_mgmt and conv_id and not prefixes),
            "close_tracker": bool(args.close_tracker),
            "summary": (args.summary or "").strip(),
            "dir": "",
            "owner": caller_origin,
            "depends_on": deps,
            "dedupe_key": dedupe_key,
            "attempts": 0,
            "max_attempts": int(args.max_attempts),
            "not_before": (time.time() + float(getattr(args, "delay_sec", 0.0) or 0.0))
            if float(getattr(args, "delay_sec", 0.0) or 0.0) > 0
            else 0,
            "history": [],
        }
        add_history(job, "added", f"delete target={target_desc}")
        write_json_atomic(job_file(root, "pending", job_id), job)
        position = len(list_jobs(root, "pending"))
    log(f"QUEUE delete-add {job_id} target={target_desc!r} position={position}")
    return 0, {"ok": True, "action": "delete", "kind": "delete", "duplicate": False, "id": job_id, "position": position}


def _new_unique_job_id(reserved: set[str]) -> str:
    while True:
        cand = f"q_{int(time.time() * 1000)}_{secrets.token_hex(2)}"
        if cand not in reserved:
            reserved.add(cand)
            return cand


def _relay_global_marker_paths() -> tuple[Path, Path, Path]:
    real_home = _real_user_home()
    return (
        real_home / ".gemini-allow.NORELAY",
        real_home / "tasks" / "endless_relay" / "PAUSE",
        real_home / ".gemini-allow.NOAUTO",
    )


def _set_global_relay_switch(mode: str) -> dict[str, Any]:
    norelay_path, endless_pause_path, noauto_path = _relay_global_marker_paths()
    m = str(mode or "status").strip().lower()
    if m not in ("on", "off", "toggle", "status"):
        raise ValueError(f"unsupported relay switch mode: {mode}")
    currently_paused = any(p.exists() for p in (norelay_path, endless_pause_path, noauto_path))
    if m == "toggle":
        m = "on" if currently_paused else "off"
    action_taken = "none"
    if m == "on":
        removed: list[str] = []
        for p in (norelay_path, endless_pause_path, noauto_path):
            if p.exists():
                with contextlib.suppress(OSError):
                    p.unlink()
                    removed.append(str(p))
        action_taken = "resumed"
    elif m == "off":
        norelay_path.parent.mkdir(parents=True, exist_ok=True)
        norelay_path.write_text(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n", encoding="utf-8")
        action_taken = "paused"
    norelay_exists = norelay_path.exists()
    endless_exists = endless_pause_path.exists()
    noauto_exists = noauto_path.exists()
    paused = norelay_exists or endless_exists or noauto_exists
    reasons: list[str] = []
    if norelay_exists:
        reasons.append(str(norelay_path))
    if endless_exists:
        reasons.append(str(endless_pause_path))
    if noauto_exists:
        reasons.append(str(noauto_path))
    return {
        "mode": m,
        "action_taken": action_taken,
        "relay_enabled": not paused,
        "paused": paused,
        "norelay_file": str(norelay_path),
        "norelay_exists": norelay_exists,
        "endless_pause_file": str(endless_pause_path),
        "endless_pause_exists": endless_exists,
        "noauto_file": str(noauto_path),
        "noauto_exists": noauto_exists,
        "pause_reasons": reasons,
    }


def _detect_relay_pause_reason(state_file: Path, directory: str, wave: int, max_wave: int) -> str:
    real_home = _real_user_home()
    norelay_path, home_relay_pause, noauto_path = _relay_global_marker_paths()
    candidates: list[Path] = [
        norelay_path,
        noauto_path,
        state_file.parent / "PAUSE",
    ]
    if state_file.parent.parent.name == "endless_relay":
        candidates.append(state_file.parent.parent / "PAUSE")
    real_home_str = norm_dir(str(real_home))
    state_str = norm_dir(str(state_file))
    if state_str.startswith(real_home_str + os.sep) or directory.startswith(real_home_str + os.sep):
        candidates.append(home_relay_pause)
    lincoln_pause = Path("/Users/lincoln/tasks/endless_relay/PAUSE")
    if state_str.startswith("/Users/lincoln/") or directory.startswith("/Users/lincoln/"):
        candidates.append(lincoln_pause)
    seen: set[str] = set()
    for p in candidates:
        ps = str(p)
        if ps in seen:
            continue
        seen.add(ps)
        if p.exists():
            return f"pause_file:{ps}"
    if max_wave > 0 and wave >= max_wave:
        return f"max_wave_reached:{wave}>={max_wave}"
    return ""


def cmd_relay(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Single-wave zero-history atomic relay: clean-check -> assemble -> close-tracker -> archive/prune -> dispatch next."""
    root = queue_root()
    track = str(getattr(args, "track", "") or "").strip()
    if not track or not re.fullmatch(r"[A-Za-z0-9._-]+", track):
        return 2, {"ok": False, "action": "relay", "error": f"invalid --track slug: {track!r}"}
    try:
        wave = int(args.wave)
    except (TypeError, ValueError):
        return 2, {"ok": False, "action": "relay", "error": "invalid --wave integer"}
    if wave < 0:
        return 2, {"ok": False, "action": "relay", "error": f"--wave must be >= 0 (got {wave})"}

    current_conv_id = str(getattr(args, "current_conv_id", "") or "").strip()
    if current_conv_id.startswith("sidebar.conversation."):
        current_conv_id = current_conv_id.replace("sidebar.conversation.", "", 1)
    current_match_title = str(getattr(args, "current_match_title", "") or "").strip()
    if not current_conv_id and not current_match_title:
        return 2, {
            "ok": False,
            "action": "relay",
            "error": "at least one of --current-conv-id or --current-match-title is required",
        }

    completed_title = str(getattr(args, "completed_title", "") or "").strip()
    if not RELAY_COMPLETED_TITLE_RE.match(completed_title) or not RENAME_TITLE_RE.match(completed_title):
        return 2, {
            "ok": False,
            "action": "relay",
            "error": "--completed-title must match ^\\[(已完成|已完结)\\]\\[项目\\]<内容>",
            "completed_title": completed_title,
        }

    next_title = str(getattr(args, "next_title", "") or "").strip()
    if not RELAY_NEXT_TITLE_RE.match(next_title):
        return 2, {
            "ok": False,
            "action": "relay",
            "error": "--next-title must match ^\\[进行中\\]\\[Relay\\]\\[[^\\]]+\\].+$",
            "next_title": next_title,
        }

    keep_history = int(getattr(args, "keep_history", 1) if getattr(args, "keep_history", None) is not None else 1)
    if keep_history < 0:
        return 2, {"ok": False, "action": "relay", "error": "--keep-history must be >= 0"}
    max_wave = int(getattr(args, "max_wave", 0) or 0)
    delay_sec = max(0.0, float(getattr(args, "delay_sec", 20.0) if getattr(args, "delay_sec", None) is not None else 20.0))
    priority = int(getattr(args, "priority", 20) if getattr(args, "priority", None) is not None else 20)
    owner = str(getattr(args, "owner", "") or "").strip() or f"relay:{track}"
    branch = str(getattr(args, "branch", "") or "").strip()
    allow_dirty = bool(getattr(args, "allow_dirty", False))
    try:
        eff_relay_model, _ = resolve_effective_task_model(getattr(args, "model", None))
    except ValueError as exc:
        return 2, {"ok": False, "action": "relay", "error": str(exc)}

    raw_dir = str(getattr(args, "dir", "") or "").strip()
    if not raw_dir:
        return 2, {"ok": False, "action": "relay", "error": "--dir is required"}
    directory = norm_dir(raw_dir)
    if not Path(directory).is_dir():
        return 2, {"ok": False, "action": "relay", "error": f"dir not found: {directory}"}

    raw_state_file = str(getattr(args, "state_file", "") or "").strip()
    if raw_state_file:
        state_file = _expand_user_path(raw_state_file).resolve()
    else:
        state_file = (_real_user_home() / "tasks" / "endless_relay" / track / "relay_state.json").resolve()

    # Step 1: Dirty worktree hard gate
    if not allow_dirty:
        git_env = dict(os.environ)
        git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        git_env["GIT_CONFIG_NOSYSTEM"] = "1"
        try:
            git_res = subprocess.run(
                ["git", "-C", directory, "status", "--porcelain"],
                env=git_env,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return 2, {"ok": False, "action": "relay", "error": f"dirty_worktree_refused: git status error: {exc}"}
        if git_res.returncode != 0:
            err_tail = (git_res.stderr or git_res.stdout or "").strip()[:200]
            return 2, {
                "ok": False,
                "action": "relay",
                "error": f"dirty_worktree_refused: git status exited {git_res.returncode}: {err_tail}",
            }
        if git_res.stdout.strip():
            dirty_lines = [ln.rstrip() for ln in git_res.stdout.strip().splitlines() if ln.strip()]
            preview = " | ".join(dirty_lines[:8])
            return 2, {
                "ok": False,
                "action": "relay",
                "error": f"dirty_worktree_refused: {preview}",
                "dirty_files": dirty_lines,
            }

    # Step 2: Two-layer lossless prompt assembly
    base_contract_path = _expand_user_path(str(getattr(args, "base_contract", "") or "").strip())
    if not base_contract_path.is_file():
        return 2, {"ok": False, "action": "relay", "error": f"base_contract not found: {base_contract_path}"}
    base_contract_text = base_contract_path.read_text(encoding="utf-8").strip()
    if not base_contract_text:
        return 2, {"ok": False, "action": "relay", "error": f"base_contract is empty: {base_contract_path}"}

    next_spec_path = _expand_user_path(str(getattr(args, "next_spec", "") or "").strip())
    if not next_spec_path.is_file():
        return 2, {"ok": False, "action": "relay", "error": f"next_spec not found: {next_spec_path}"}
    next_spec_text = next_spec_path.read_text(encoding="utf-8").strip()
    if len(next_spec_text) < 80:
        return 2, {
            "ok": False,
            "action": "relay",
            "error": f"next_spec too short ({len(next_spec_text)} < 80 chars): {next_spec_path}",
        }

    handoff_header = ""
    raw_handoff = str(getattr(args, "handoff_json", "") or "").strip()
    if raw_handoff:
        handoff_path = _expand_user_path(raw_handoff)
        if not handoff_path.is_file():
            return 2, {"ok": False, "action": "relay", "error": f"handoff_json not found: {handoff_path}"}
        try:
            handoff_obj = json.loads(handoff_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            return 2, {"ok": False, "action": "relay", "error": f"invalid handoff_json ({handoff_path}): {exc}"}
        handoff_pretty = json.dumps(handoff_obj, ensure_ascii=False, indent=2)
        handoff_header = f"## 结构化接力基线 (Handoff Baseline JSON)\n```json\n{handoff_pretty}\n```\n\n"

    assembled_prompt = f"{base_contract_text}\n\n{handoff_header}{next_spec_text}\n"
    preflight_err, merged_extra_dirs, inferred_extra_dirs = _infer_and_validate_job_dirs(
        prompt=assembled_prompt,
        directory=directory,
        explicit_extra_dirs=[],
        needs_home=True,
        allow_missing_dir=False,
    )
    if preflight_err:
        return 2, {"ok": False, "action": "relay", "error": preflight_err}

    # Step 3: Pre-emptive atomic tracker close (releases worktree_busy & open_cap immediately)
    closed_tracker_ids: list[str] = []
    if tracker is not None:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            t_paths = tracker.get_paths()
            ledger = tracker.load_ledger(t_paths["ledger_file"])
            to_close: list[str] = []
            eq_curr = (
                tracker.resolve_equivalent_conversation_ids(current_conv_id)
                if (current_conv_id and hasattr(tracker, "resolve_equivalent_conversation_ids"))
                else ({current_conv_id} if current_conv_id else set())
            )
            for entry in ledger.get("tasks", []):
                if not isinstance(entry, dict) or entry.get("closed"):
                    continue
                eid = str(entry.get("conversation_id") or entry.get("id") or "").strip()
                ewt = norm_dir(str(entry.get("worktree") or "").strip()) if entry.get("worktree") else ""
                entry_ids = {str(entry.get("id") or "").strip(), str(entry.get("conversation_id") or "").strip(), str(entry.get("robin_conversation_id") or "").strip()} - {""}
                match_conv = bool(eq_curr and (entry_ids & eq_curr))
                match_wt = bool(ewt and ewt == directory)
                if (match_conv or match_wt) and eid and eid not in to_close:
                    to_close.append(eid)
            for cid in to_close:
                rc_c, _ = tracker.cmd_close(
                    argparse.Namespace(
                        id=cid,
                        status="已完成",
                        summary=f"relay {track} W{wave} completed ({completed_title})",
                        verify_sidebar=False,
                        fixture=None,
                    )
                )
                if rc_c == 0:
                    closed_tracker_ids.append(cid)
            if not current_conv_id:
                for cid in closed_tracker_ids:
                    raw_cid = cid.split("sidebar.conversation.", 1)[-1]
                    if raw_cid.startswith("c_"):
                        current_conv_id = raw_cid
                        break

    # Step 4: Circuit breaker (PAUSE file & --max-wave)
    pause_reason = _detect_relay_pause_reason(state_file, directory, wave, max_wave)

    now = time.time()
    reserved_ids: set[str] = set()
    delete_job_ids: list[str] = []
    next_job_id = ""
    attached_dirs: list[str] = []

    with queue_lock(root):
        prev_state = read_json(state_file) or {}
        raw_hist = prev_state.get("completed_history")
        completed_history: list[dict[str, Any]] = [
            dict(item) for item in (raw_hist if isinstance(raw_hist, list) else []) if isinstance(item, dict)
        ]

        for st_name in STATES:
            for existing_j in list_jobs(root, st_name):
                reserved_ids.add(str(existing_j["id"]))

        # Enqueue current wave delayed rename (used in both Step 4 paused & Step 5 active relay)
        rename_job_id = _new_unique_job_id(reserved_ids)
        rename_dedupe = hashlib.sha1(
            f"relay-rename\0{track}\0{wave}\0{current_conv_id}\0{current_match_title}\0{completed_title}".encode("utf-8")
        ).hexdigest()[:16]
        rename_job: dict[str, Any] = {
            "version": 1,
            "kind": "rename",
            "id": rename_job_id,
            "created_at": now,
            "priority": 88,
            "urgent": True,
            "title": completed_title,
            "conversation_id": current_conv_id,
            "match_title": current_match_title,
            "allow_mgmt_rename": False,
            "close_tracker": True,
            "summary": f"relay {track} W{wave} archived",
            "dir": "",
            "owner": owner,
            "depends_on": [],
            "dedupe_key": rename_dedupe,
            "attempts": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "not_before": now + delay_sec,
            "history": [],
        }
        add_history(rename_job, "added", f"relay {track} W{wave} rename")
        write_json_atomic(job_file(root, "pending", rename_job_id), rename_job)

        # Record current wave in completed_history
        existing_entry = next(
            (it for it in completed_history if it.get("wave") == wave and it.get("title") == completed_title),
            None,
        )
        if existing_entry is not None:
            existing_entry["conv_id"] = current_conv_id or existing_entry.get("conv_id", "")
            existing_entry["rename_job_id"] = rename_job_id
            existing_entry["updated_at"] = now
        else:
            completed_history.append(
                {
                    "wave": wave,
                    "title": completed_title,
                    "conv_id": current_conv_id,
                    "rename_job_id": rename_job_id,
                    "recorded_at": now,
                }
            )

        if pause_reason:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            paused_state: dict[str, Any] = {
                "track": track,
                "wave": wave,
                "paused": True,
                "paused_after_wave": wave,
                "pause_reason": pause_reason,
                "rename_job_id": rename_job_id,
                "completed_title": completed_title,
                "pending_next_title": next_title,
                "dir": directory,
                "branch": branch,
                "closed_tracker_ids": closed_tracker_ids,
                "completed_history": completed_history,
                "updated_at": now,
            }
            write_json_atomic(state_file, paused_state)
            log(f"QUEUE relay-paused {track} W{wave} reason={pause_reason} rename={rename_job_id}")
            return 0, {
                "ok": True,
                "action": "relay",
                "paused": True,
                "pause_reason": pause_reason,
                "paused_after_wave": wave,
                "track": track,
                "wave": wave,
                "closed_tracker_ids": closed_tracker_ids,
                "rename_job_id": rename_job_id,
                "delete_job_ids": [],
                "next_job_id": None,
                "state_file": str(state_file),
            }

        # Step 5: Auto-delete older completed waves beyond --keep-history
        retained = [it for it in completed_history if not it.get("delete_job_id")]
        prune_count = max(0, len(retained) - keep_history)
        to_prune = retained[:prune_count]
        for old_item in to_prune:
            old_title = str(old_item.get("title") or "").strip()
            if not old_title or not DELETABLE_TERMINAL_RE.match(old_title) or _is_protected_mgmt_label(old_title):
                continue
            del_job_id = _new_unique_job_id(reserved_ids)
            del_deps: list[str] = []
            if old_item.get("rename_job_id") == rename_job_id:
                del_deps.append(rename_job_id)
            del_dedupe = hashlib.sha1(f"relay-delete\0{track}\0{old_item.get('wave')}\0{old_title}".encode("utf-8")).hexdigest()[:16]
            del_job: dict[str, Any] = {
                "version": 1,
                "kind": "delete",
                "id": del_job_id,
                "created_at": now,
                "priority": DEFAULT_DELETE_PRIORITY,
                "urgent": False,
                "title": f"delete:{old_title}",
                "conversation_id": str(old_item.get("conv_id") or "").strip(),
                "match_title": old_title,
                "prefix": "",
                "prefixes": [],
                "max_delete": 1,
                "allow_global_prefix": False,
                "allow_untagged": False,
                "close_tracker": True,
                "summary": f"relay {track} auto-prune W{old_item.get('wave')}",
                "dir": "",
                "owner": owner,
                "depends_on": del_deps,
                "dedupe_key": del_dedupe,
                "attempts": 0,
                "max_attempts": DEFAULT_MAX_ATTEMPTS,
                "not_before": now + delay_sec + 10.0,
                "history": [],
            }
            add_history(del_job, "added", f"relay {track} prune W{old_item.get('wave')}")
            write_json_atomic(job_file(root, "pending", del_job_id), del_job)
            old_item["delete_job_id"] = del_job_id
            old_item["pruned_at"] = now
            delete_job_ids.append(del_job_id)

        # Step 6: Enqueue next wave zero-history dispatch
        next_job_id = _new_unique_job_id(reserved_ids)
        next_dedupe = hashlib.sha1(
            f"relay-dispatch\0{track}\0{wave + 1}\0{directory}\0{next_title}".encode("utf-8")
        ).hexdigest()[:16]
        next_job: dict[str, Any] = {
            "version": 1,
            "kind": "dispatch",
            "id": next_job_id,
            "created_at": now,
            "priority": priority,
            "urgent": False,
            "title": next_title,
            "dir": directory,
            "branch": branch,
            "extra_dirs": merged_extra_dirs,
            "needs_home": True,
            "owner": owner,
            "depends_on": [rename_job_id],
            "dedupe_key": next_dedupe,
            "prompt": assembled_prompt,
            "attempts": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "not_before": now + delay_sec + 4.0,
            "history": [],
        }
        if eff_relay_model:
            next_job["model"] = eff_relay_model
        add_history(next_job, "added", f"relay {track} W{wave}->W{wave + 1}" + (f" model={eff_relay_model}" if eff_relay_model else ""))
        write_json_atomic(job_file(root, "pending", next_job_id), next_job)

        attached_dirs = _required_folders(next_job)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        active_state: dict[str, Any] = {
            "track": track,
            "wave": wave,
            "next_wave": wave + 1,
            "paused": False,
            "paused_after_wave": None,
            "rename_job_id": rename_job_id,
            "delete_job_ids": delete_job_ids,
            "next_job_id": next_job_id,
            "completed_title": completed_title,
            "next_title": next_title,
            "model": eff_relay_model,
            "dir": directory,
            "branch": branch,
            "closed_tracker_ids": closed_tracker_ids,
            "completed_history": completed_history,
            "updated_at": now,
        }
        write_json_atomic(state_file, active_state)
    log(
        f"QUEUE relay {track} W{wave}->W{wave + 1} model={eff_relay_model or '-'} closed={closed_tracker_ids} "
        f"rename={rename_job_id} delete={delete_job_ids} next={next_job_id}"
    )
    return 0, {
        "ok": True,
        "action": "relay",
        "paused": False,
        "track": track,
        "wave": wave,
        "next_wave": wave + 1,
        "model": eff_relay_model,
        "closed_tracker_ids": closed_tracker_ids,
        "rename_job_id": rename_job_id,
        "delete_job_ids": delete_job_ids,
        "next_job_id": next_job_id,
        "attached_dirs": attached_dirs,
        "auto_inferred_extra_dirs": inferred_extra_dirs,
        "prompt_chars": len(assembled_prompt),
        "state_file": str(state_file),
    }


def _mgmt_relay_root() -> Path:
    raw = os.environ.get("GEMINI_MGMT_RELAY_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (_real_user_home() / "tasks" / "mgmt_relay").resolve()


def _mgmt_bare_name(title: str) -> str:
    return re.sub(r"^\[管理\]\s*", "", str(title or "").strip()).strip()


def _mgmt_relay_slug(title: str) -> str:
    bare = _mgmt_bare_name(title)
    ascii_part = re.sub(r"[^A-Za-z0-9._-]+", "-", bare).strip("-._").lower()
    if ascii_part and ascii_part == bare.lower() and re.fullmatch(r"[a-z0-9._-]{1,48}", ascii_part):
        return ascii_part
    h = hashlib.sha1((bare or str(title)).encode("utf-8")).hexdigest()[:6]
    if ascii_part:
        return f"{ascii_part[:32]}-{h}"
    return f"mgmt-{h}"


def _read_mgmt_chatstore_stats() -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    env_base = os.environ.get("GEMINI_CACHE_BASE", "").strip()
    caches_root = Path(env_base).expanduser() if env_base else (_real_user_home() / "Library" / "Caches" / "com.google.GeminiMacOS")
    if not _safe_is_dir(caches_root):
        return stats
    stores = sorted(caches_root.glob("**/ChatInfo2.store"), key=lambda p: p.stat().st_mtime, reverse=True)
    for db_path in stores[:4]:
        with contextlib.suppress(Exception):
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            try:
                cur = conn.cursor()
                cols = {r[1] for r in cur.execute("PRAGMA table_info(ZCHATMESSAGESTOREDMODEL)")}
                byte_expr = "COALESCE(SUM(ZBYTESIZE), 0)" if "ZBYTESIZE" in cols else "0"
                sql = (
                    "SELECT c.ZROBINCONVERSATIONID, c.ZCHATUUID, COUNT(m.Z_PK), COALESCE(MAX(m.ZMESSAGEINDEX), 0), "
                    f"{byte_expr}, COALESCE(c.ZLASTUPDATEDTIME, 0) "
                    "FROM ZCHATINFOSTOREDMODEL c "
                    "LEFT JOIN ZCHATMESSAGESTOREDMODEL m ON c.ZCHATUUID = m.ZCHATUUID "
                    "GROUP BY c.ZCHATUUID, c.ZROBINCONVERSATIONID"
                )
                for robin_id, uuid, cnt, max_idx, total_b, upd in cur.execute(sql).fetchall():
                    entry = {
                        "msg_count": int(cnt or 0),
                        "max_idx": int(max_idx or 0),
                        "total_bytes": int(total_b or 0),
                        "last_updated": float(upd or 0),
                    }
                    for key in (str(robin_id or "").strip(), str(uuid or "").strip()):
                        if key and (key not in stats or entry["msg_count"] > stats[key]["msg_count"]):
                            stats[key] = entry
            finally:
                conn.close()
    return stats


def _mgmt_severity(msg_count: int, total_bytes: int) -> str:
    if msg_count >= 150 or total_bytes >= 2_500_000:
        return "red"
    if msg_count >= 60 or total_bytes >= 800_000:
        return "orange"
    return "green"


def _load_mgmt_sessions_raw(*, no_ui: bool = False) -> list[dict[str, Any]]:
    snap_path = state_dir_path() / "mgmt-sessions.json"
    sessions: list[dict[str, Any]] = []
    snap = read_json(snap_path)
    if isinstance(snap, dict) and isinstance(snap.get("sessions"), list):
        for item in snap["sessions"]:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("conversation_id") or "").strip().replace("sidebar.conversation.", "", 1)
            title = str(item.get("title") or "").strip()
            if cid and MGMT_TITLE_RE.match(title):
                sessions.append({"conversation_id": cid, "title": title, "max_idx": int(item.get("max_idx") or 0)})
    if not sessions and not no_ui:
        rc_ls, ls_data, _ = _run_gemini_allow_json(["--list-sidebar"], timeout_s=30.0)
        if rc_ls == 0 and isinstance(ls_data, dict) and ls_data.get("ok"):
            for r in ls_data.get("rows") or []:
                cid = str(r.get("conversation_id") or "").strip()
                title = str(r.get("title") or "").strip()
                if cid and MGMT_TITLE_RE.match(title):
                    sessions.append({"conversation_id": cid, "title": title, "max_idx": 0})
    return sessions


def _load_and_validate_mgmt_schedules(
    schedules_path: Path,
    *,
    allow_missing: bool = False,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Validate and normalize exported Gemini Desktop schedules (`schedules.json`) before Gen N+1 commit."""
    if not schedules_path.is_file():
        if allow_missing:
            return True, [], ""
        return (
            False,
            [],
            f"schedules.json not found: {schedules_path}. Please load `system:scheduled-actions`, "
            f"list & pause ONLY this conversation's schedules, export them (or `checked: true, schedules: []` if none) "
            f"to `{schedules_path}`, and re-run commit.",
        )
    try:
        data = json.loads(schedules_path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return False, [], f"invalid schedules.json ({schedules_path}): {exc}"
    if not isinstance(data, dict):
        return False, [], f"schedules.json must be a JSON object: {schedules_path}"
    if not allow_missing and data.get("checked") is not True:
        return False, [], f"schedules.json must set `\"checked\": true`: {schedules_path}"
    raw_items = data.get("schedules")
    if not isinstance(raw_items, list):
        return False, [], f"schedules.json must include a list field `schedules`: {schedules_path}"

    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            return False, [], f"schedules[{idx}] must be an object in {schedules_path}"
        sid = str(entry.get("id") or entry.get("schedule_id") or "").strip()
        stitle = str(entry.get("title") or entry.get("name") or "").strip()
        squery = str(entry.get("query") or entry.get("prompt") or entry.get("instruction") or "").strip()
        if not sid and not stitle:
            return False, [], f"schedules[{idx}] missing non-empty id or title in {schedules_path}"
        if len(re.sub(r"\s+", "", squery)) < 5:
            return False, [], f"schedules[{idx}] missing verbatim non-empty query in {schedules_path}"
        item = dict(entry)
        item["id"] = sid
        item["title"] = stitle or sid
        item["type"] = str(entry.get("type") or "time_based").strip()
        item["cron"] = str(entry.get("cron") or entry.get("cron_expression") or "").strip()
        item["trigger_description"] = str(entry.get("trigger_description") or entry.get("schedule_description") or "").strip()
        item["condition"] = str(entry.get("condition") or "").strip()
        item["query"] = squery
        item["timezone"] = str(entry.get("timezone") or "").strip()
        item["paused_on_source"] = bool(entry.get("paused_on_source", False))
        item["raw"] = entry.get("raw") if isinstance(entry.get("raw"), dict) else dict(entry)
        normalized.append(item)
    return True, normalized, ""


def _build_mgmt_relay_stage1_prompt(
    *,
    title: str,
    cid: str,
    slug: str,
    generation: int,
    relay_dir: Path,
    base_contract_path: Path,
    handoff_path: Path,
    schedules_path: Path,
    directory: str,
    keep_history: int,
    delay_sec: float,
    explicit_model: str,
) -> str:
    state_dir = str(state_dir_path())
    home_dir = str(_real_user_home())
    model_flag = f" \\\n  --model {shlex.quote(explicit_model)}" if explicit_model else ""
    commit_cmd = (
        f"HOME={shlex.quote(home_dir)} GEMINI_DISPATCH_STATE_DIR={shlex.quote(state_dir)} "
        f"~/.local/bin/gemini-dispatch-queue mgmt-relay commit \\\n"
        f"  --slug {shlex.quote(slug)} \\\n"
        f"  --current-conv-id {shlex.quote(cid)} \\\n"
        f"  --title {shlex.quote(title)} \\\n"
        f"  --dir {shlex.quote(directory)} \\\n"
        f"  --keep-history {keep_history} \\\n"
        f"  --delay-sec {delay_sec}{model_flag}"
    )
    return (
        f"# [管理] 会话一键无损接力交接指令（{title}）\n\n"
        "当前管理会话上下文已较长，正在执行「一键 Relay 无损换代」。\n"
        "**禁止改动任何业务代码或新建开发派发**，请按以下 5 步一次性完成交接：\n\n"
        f"1. **检查并补充长期铁律 `{base_contract_path}`**：\n"
        "   如果该文件尚不存在或不完整，写入或更新本管理轨道的长期项目边界、仓库与 worktree 布局、"
        "用户偏好、验收标准与派发规范；如已存在且无新增长期规则，保留原有核心条款即可。\n"
        f"2. **写入当前现场快照 `{handoff_path}`**（不少于 120 字 Markdown）：\n"
        "   必须概括当前全盘状态：\n"
        "   - 正在推进的 `[进行中]` 任务与分支/worktree；\n"
        "   - 现存 `[阻塞]` 项及阻塞原因；\n"
        "   - 最近已合入的波次、发布包（Build/Tag）与核心量化结论；\n"
        "   - 尚未决定的用户问题与下一代接手后应立刻核查/推进的事项。\n"
        f"3. **检查、完整导出并暂停本会话绑定的全部定时任务（`{schedules_path}`）**：\n"
        "   - 先展开加载 `system:scheduled-actions`（`retriever:expand_tools` 获取 `schedules:*` 工具），列出当前全部定时任务。\n"
        f"   - **红线警告**：仅允许筛选**绑定在当前会话（`{cid}` / `{title}`）或属于本管理项目**的定时任务，**严禁触碰、暂停或删除其他项目/会话的定时任务**！\n"
        f"   - 将本会话绑定的每一条定时任务完整原样写入 `{schedules_path}`（**必须一字不差保留 `id`、`title`、`cron`、`trigger_description`、`condition`（如有）、`query`、`timezone` 及 `raw` 原始字段，禁止缩写或省略**）。\n"
        "   - 对导出名单中处于启用状态的旧定时任务，在本会话内调用暂停工具（如有 pause/disable 工具）；**严禁在 Stage-1 删除任何定时任务**（若当前工具不支持直接暂停，先将对应项的 `\"paused_on_source\"` 设为 `false`，由新一代在重建成功后再删除旧任务）。\n"
        "   - 写入 JSON 格式示例（**即使本会话没有任何绑定定时任务，也必须写入 `\"checked\": true` 且 `\"schedules\": []` 的合法 JSON，否则 `commit` 会被门禁拒绝**）：\n\n"
        "```json\n"
        "{\n"
        "  \"checked\": true,\n"
        f"  \"source_conv_id\": \"{cid}\",\n"
        f"  \"source_generation\": {generation},\n"
        f"  \"exported_at\": {int(time.time())},\n"
        "  \"schedules\": [\n"
        "    {\n"
        "      \"id\": \"<schedule_id>\",\n"
        "      \"title\": \"<原始标题>\",\n"
        "      \"type\": \"time_based\",\n"
        "      \"cron\": \"30 * * * *\",\n"
        "      \"trigger_description\": \"每小时 30 分左右执行\",\n"
        "      \"condition\": \"<如有条件表达式原样保留>\",\n"
        "      \"query\": \"<100% 原始完整 query 文本>\",\n"
        "      \"timezone\": \"Asia/Shanghai\",\n"
        "      \"paused_on_source\": true,\n"
        "      \"raw\": {}\n"
        "    }\n"
        "  ]\n"
        "}\n"
        "```\n\n"
        "4. **调用以下单条原子交接命令**（不要修改参数）：\n\n"
        f"```bash\n{commit_cmd}\n```\n\n"
        "5. 命令返回 `\"ok\": true` 后，输出不超过 3 行的交接完成摘要即可停止（后台队列会在延迟后自动归档本窗口并拉起新一代 `[管理]` 会话）。\n"
    )


def _build_mgmt_relay_stage2_prompt(
    *,
    title: str,
    next_gen: int,
    prev_cid: str,
    slug: str,
    relay_dir: Path,
    base_contract_text: str,
    handoff_text: str,
    schedules: list[dict[str, Any]],
    schedules_path: Path,
    open_tasks_lines: list[str],
    directory: str,
    explicit_model: str,
) -> str:
    state_dir = str(state_dir_path())
    home_dir = str(_real_user_home())
    trigger_cmd = (
        f"HOME={shlex.quote(home_dir)} GEMINI_DISPATCH_STATE_DIR={shlex.quote(state_dir)} "
        f"~/.local/bin/gemini-dispatch-queue mgmt-relay trigger --slug {shlex.quote(slug)}"
    )
    open_block = "\n".join(open_tasks_lines) if open_tasks_lines else "- 当前 tracker 暂无活跃 `[进行中]` 任务。"
    contract_section = (
        base_contract_text.strip()
        if base_contract_text.strip()
        else "（首次交接暂未生成独立 `base_contract.md`，请沿用上方交接快照中的项目边界与派发规范。）"
    )
    schedule_section = ""
    if schedules:
        receipt_base = (
            f"HOME={shlex.quote(home_dir)} GEMINI_DISPATCH_STATE_DIR={shlex.quote(state_dir)} "
            f"~/.local/bin/gemini-dispatch-queue mgmt-relay mark-schedules-migrated "
            f"--slug {shlex.quote(slug)} --generation {next_gen} --mapping <OLD_ID>=<NEW_ID>"
        )
        serialized = json.dumps(schedules, ensure_ascii=False, indent=2)
        if len(serialized.encode("utf-8")) <= 16000:
            payload_block = f"```json\n{serialized}\n```"
        else:
            brief_lines = [
                f"- `id={s.get('id') or '-'}`, `title={s.get('title') or '-'}`, `cron={s.get('cron') or '-'}`, `trigger_description={s.get('trigger_description') or '-'}`"
                for s in schedules
            ]
            payload_block = (
                "导出清单体积较大，已摘要如下；**完整一字不差的 `query` 与参数请直接读取 `{}`**：\n{}".format(
                    schedules_path,
                    "\n".join(brief_lines),
                )
            )
        prev_gen = max(1, next_gen - 1)
        schedule_section = (
            "## 零、定时任务迁移（接手后最优先执行，严禁跳过）\n\n"
            f"上一代管理会话共导出 **{len(schedules)}** 条待迁移定时任务（快照亦落盘于 `{schedules_path}`）。请立刻按以下 4 步先创建再删旧，保证幂等无丢单：\n"
            f"1. **幂等排查**：先加载 `system:scheduled-actions`（`schedules:*`）并调用 `schedules:list`；若某条任务在本 Gen {next_gen} 会话内已经重建成功，跳过重复创建。\n"
            f"2. **原样重建**：在本 Gen {next_gen} 会话内逐条调用 `schedules:create_time_based`（或对应 `schedules:*` 工具），**一字不差还原 `title`、`cron`、`trigger_description`、`condition`（如有）、`query` 与 `timezone` 等参数**。\n"
            f"3. **先建后删**：**仅当上一步创建成功并拿到 `<NEW_ID>` 后**，才能调用 `schedules:delete(id=\"<OLD_ID>\")`（若无 delete 则用 `schedules:mark_completed`）清理旧 Gen {prev_gen} 的残留定时任务；**严禁误删其他项目/会话的定时任务**！\n"
            "4. **写入迁移回执**：全部迁移完成后立即执行以下命令登记新旧 ID 映射（每迁移一条附带一个 `--mapping <OLD_ID>=<NEW_ID>`）：\n\n"
            f"```bash\n{receipt_base}\n```\n\n"
            "### 待迁移定时任务完整清单\n\n"
            f"{payload_block}\n\n"
        )
        no_sched_note = ""
    else:
        no_sched_note = "- 定时任务迁移核验：上一代已完成检查，当前绑定定时任务为 `0` 条，无需重建。\n"

    return (
        f"# {title} — Gen {next_gen} 无损接力就位\n\n"
        f"你已从上一代管理会话（`{prev_cid}`，轨道 `{slug}`）无损接棒，工作目录：`{directory}`。\n\n"
        f"{schedule_section}"
        "## 一、长期项目规范与边界（`base_contract.md`）\n\n"
        f"{contract_section}\n\n"
        "## 二、上一代实时现场交接快照（`handoff.md`）\n\n"
        f"{handoff_text.strip()}\n\n"
        "## 三、当前 `gemini-task-tracker` 活跃任务快览\n\n"
        f"{open_block}\n\n"
        "## 四、接手要求与下次换代触发方式\n"
        f"{no_sched_note}"
        "- 如需只读确认进度，先使用 `~/.local/bin/gemini-dispatch-queue status` / `patrol --no-ui` 核对当前状态后向用户简短报到：已就位、摘要当前在途与待决策项。\n"
        "- 若后续对话再次过长，用户可在顶部 SwiftBar 菜单点一键接力、在对话发送「一键relay」，或让你执行：\n"
        f"  `{trigger_cmd}`\n"
    )


def _mgmt_relay_list(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    no_ui = bool(getattr(args, "no_ui", False))
    raw_sessions = _load_mgmt_sessions_raw(no_ui=no_ui)
    db_stats = _read_mgmt_chatstore_stats()
    relay_root = _mgmt_relay_root()
    out_items: list[dict[str, Any]] = []
    for item in raw_sessions:
        cid = item["conversation_id"]
        title = item["title"]
        slug = _mgmt_relay_slug(title)
        st = read_json(relay_root / slug / "state.json") or {}
        st_info = db_stats.get(cid) or {}
        msg_count = int(st_info.get("msg_count") or item.get("max_idx") or 0)
        max_idx = int(st_info.get("max_idx") or item.get("max_idx") or 0)
        total_bytes = int(st_info.get("total_bytes") or 0)
        sev = _mgmt_severity(msg_count, total_bytes)
        out_items.append(
            {
                "conversation_id": cid,
                "title": title,
                "bare_name": _mgmt_bare_name(title),
                "slug": slug,
                "generation": int(st.get("generation") or 1),
                "msg_count": msg_count,
                "max_idx": max_idx,
                "total_bytes": total_bytes,
                "severity": sev,
                "schedules_count": int(st.get("schedules_count") or 0),
                "schedules_migrated": bool(st.get("schedules_migrated", True)),
                "state_file": str(relay_root / slug / "state.json"),
            }
        )
    out_items.sort(key=lambda x: (-x["msg_count"], -x["total_bytes"], x["title"]))
    return 0, {
        "ok": True,
        "action": "mgmt-relay",
        "subaction": "list",
        "count": len(out_items),
        "sessions": out_items,
    }


def _mgmt_relay_trigger(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    conv_id = str(getattr(args, "conv_id", "") or "").strip().replace("sidebar.conversation.", "", 1)
    title = str(getattr(args, "title", "") or "").strip()
    slug_arg = str(getattr(args, "slug", "") or "").strip()
    directory = str(getattr(args, "dir", "") or "").strip() or str(_real_user_home())
    model_raw = str(getattr(args, "model", "") or "").strip()
    source = str(getattr(args, "source", "") or "cli").strip()
    keep_history = max(0, int(getattr(args, "keep_history", 1) if getattr(args, "keep_history", None) is not None else 1))
    delay_sec = max(5.0, float(getattr(args, "delay_sec", 15.0) if getattr(args, "delay_sec", None) is not None else 15.0))

    if slug_arg and (not conv_id or not title):
        st_existing = read_json(_mgmt_relay_root() / slug_arg / "state.json") or {}
        if not title:
            title = str(st_existing.get("title") or "").strip()
        if not conv_id:
            conv_id = str(st_existing.get("current_conv_id") or "").strip()

    if not conv_id or not title:
        raw_sessions = _load_mgmt_sessions_raw(no_ui=False)
        for item in raw_sessions:
            if conv_id and item["conversation_id"] == conv_id and not title:
                title = item["title"]
                break
            if title and not conv_id and (item["title"] == title or _mgmt_bare_name(item["title"]) == _mgmt_bare_name(title)):
                conv_id = item["conversation_id"]
                title = item["title"]
                break
            if slug_arg and _mgmt_relay_slug(item["title"]) == slug_arg:
                conv_id = conv_id or item["conversation_id"]
                title = title or item["title"]
                break

    if not conv_id:
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "trigger", "error": "--conv-id is required (or resolvable from --title/--slug)"}
    if not title or not MGMT_TITLE_RE.match(title):
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "trigger", "error": f"target title must start with [管理]: {title!r}"}

    eff_model = ""
    if model_raw:
        try:
            eff_model = normalize_gemini_model(model_raw)
        except ValueError as exc:
            return 2, {"ok": False, "action": "mgmt-relay", "subaction": "trigger", "error": str(exc)}

    slug = slug_arg or _mgmt_relay_slug(title)
    relay_dir = _mgmt_relay_root() / slug
    relay_dir.mkdir(parents=True, exist_ok=True)
    state_file = relay_dir / "state.json"
    base_contract_path = relay_dir / "base_contract.md"
    handoff_path = relay_dir / "handoff.md"
    schedules_path = relay_dir / "schedules.json"
    now = time.time()
    prev_state = read_json(state_file) or {}
    gen = max(1, int(prev_state.get("generation") or 1))
    state_payload = {
        **prev_state,
        "slug": slug,
        "title": title,
        "bare_name": _mgmt_bare_name(title),
        "generation": gen,
        "current_conv_id": conv_id,
        "dir": directory,
        "stage": "triggered",
        "last_source": source,
        "updated_at": now,
    }
    write_json_atomic(state_file, state_payload)

    prompt = _build_mgmt_relay_stage1_prompt(
        title=title,
        cid=conv_id,
        slug=slug,
        generation=gen,
        relay_dir=relay_dir,
        base_contract_path=base_contract_path,
        handoff_path=handoff_path,
        schedules_path=schedules_path,
        directory=directory,
        keep_history=keep_history,
        delay_sec=delay_sec,
        explicit_model=eff_model,
    )

    root = queue_root()
    ensure_dirs(root)
    window_bucket = int(now // 120)
    dedupe_key = hashlib.sha1(f"mgmt-relay-trigger\0{conv_id}\0{window_bucket}".encode("utf-8")).hexdigest()[:16]
    with queue_lock(root):
        dup = next(
            (
                (st, j)
                for st in ("pending", "running", "review", "done")
                for j in list_jobs(root, st)
                if j.get("dedupe_key") == dedupe_key
            ),
            None,
        )
        if dup is not None:
            dup_state, dup_job = dup
            return 0, {
                "ok": True,
                "action": "mgmt-relay",
                "subaction": "trigger",
                "duplicate": True,
                "id": dup_job["id"],
                "state": dup_state,
                "slug": slug,
                "conversation_id": conv_id,
                "title": title,
                "generation": gen,
            }
        reserved_ids = {j["id"] for st in STATES for j in list_jobs(root, st)}
        jid = _new_unique_job_id(reserved_ids)
        job: dict[str, Any] = {
            "version": 1,
            "kind": "send",
            "id": jid,
            "created_at": now,
            "priority": 92,
            "urgent": True,
            "title": f"mgmt-relay:{title}",
            "conversation_id": conv_id,
            "match_title": title,
            "prompt": prompt,
            "dir": "",
            "owner": f"mgmt-relay:{source}",
            "mgmt_relay_slug": slug,
            "mgmt_relay_stage": "trigger",
            "depends_on": [],
            "dedupe_key": dedupe_key,
            "attempts": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "not_before": 0,
            "history": [],
        }
        add_history(job, "added", f"mgmt-relay trigger {slug} source={source} Gen{gen}")
        write_json_atomic(job_file(root, "pending", jid), job)
    log(f"QUEUE mgmt-relay-trigger {slug} jid={jid} conv={conv_id} Gen={gen} source={source}")
    return 0, {
        "ok": True,
        "action": "mgmt-relay",
        "subaction": "trigger",
        "duplicate": False,
        "id": jid,
        "slug": slug,
        "conversation_id": conv_id,
        "title": title,
        "generation": gen,
        "relay_dir": str(relay_dir),
        "schedules_file": str(schedules_path),
    }


def _mgmt_relay_commit(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    slug = str(getattr(args, "slug", "") or "").strip()
    conv_id = str(getattr(args, "conv_id", "") or getattr(args, "current_conv_id", "") or "").strip().replace("sidebar.conversation.", "", 1)
    title = str(getattr(args, "title", "") or "").strip()
    directory = str(getattr(args, "dir", "") or "").strip() or str(_real_user_home())
    model_raw = str(getattr(args, "model", "") or "").strip()
    keep_history = max(0, int(getattr(args, "keep_history", 1) if getattr(args, "keep_history", None) is not None else 1))
    delay_sec = max(5.0, float(getattr(args, "delay_sec", 15.0) if getattr(args, "delay_sec", None) is not None else 15.0))
    allow_missing_schedules = bool(getattr(args, "allow_missing_schedules", False))

    if not slug:
        slug = _mgmt_relay_slug(title) if title else ""
    if not slug:
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "commit", "error": "--slug or --title is required"}

    relay_dir = _mgmt_relay_root() / slug
    state_file = relay_dir / "state.json"
    prev_state = read_json(state_file) or {}
    if not title:
        title = str(prev_state.get("title") or "").strip()
    if not conv_id:
        conv_id = str(prev_state.get("current_conv_id") or "").strip()
    if not conv_id:
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "commit", "error": "--current-conv-id is required"}
    if not title or not MGMT_TITLE_RE.match(title):
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "commit", "error": f"--title must start with [管理]: {title!r}"}

    eff_model = ""
    if model_raw:
        try:
            eff_model = normalize_gemini_model(model_raw)
        except ValueError as exc:
            return 2, {"ok": False, "action": "mgmt-relay", "subaction": "commit", "error": str(exc)}

    handoff_path = relay_dir / "handoff.md"
    if not handoff_path.is_file():
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "commit", "error": f"handoff.md not found: {handoff_path}"}
    handoff_text = handoff_path.read_text(encoding="utf-8", errors="replace").strip()
    if len(re.sub(r"\s+", "", handoff_text)) < 80:
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "commit", "error": f"handoff.md too short (<80 non-space chars): {handoff_path}"}

    schedules_path = relay_dir / "schedules.json"
    sched_ok, schedules, sched_err = _load_and_validate_mgmt_schedules(
        schedules_path,
        allow_missing=allow_missing_schedules,
    )
    if not sched_ok:
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "commit", "error": sched_err}

    base_contract_path = relay_dir / "base_contract.md"
    base_contract_text = ""
    if base_contract_path.is_file():
        base_contract_text = base_contract_path.read_text(encoding="utf-8", errors="replace")

    open_tasks_lines: list[str] = []
    if tracker is not None:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            t_paths = tracker.get_paths()
            ledger = tracker.load_ledger(t_paths["ledger_file"])
            for entry in ledger.get("tasks", []):
                if isinstance(entry, dict) and not entry.get("closed"):
                    open_tasks_lines.append(
                        f"- {entry.get('title') or entry.get('conversation_id')} (dir={entry.get('dir') or '-'}, conv={entry.get('conversation_id') or '-'})"
                    )
                    if len(open_tasks_lines) >= 20:
                        break

    gen = max(1, int(prev_state.get("generation") or 1))
    next_gen = gen + 1
    if schedules_path.is_file():
        with contextlib.suppress(Exception):
            (relay_dir / f"schedules.gen{gen}.json").write_text(
                schedules_path.read_text(encoding="utf-8", errors="replace"),
                encoding="utf-8",
            )
    bare = _mgmt_bare_name(title)
    archive_title = f"[已完成][管理归档] {bare} (Gen {gen})"
    now = time.time()
    next_prompt = _build_mgmt_relay_stage2_prompt(
        title=title,
        next_gen=next_gen,
        prev_cid=conv_id,
        slug=slug,
        relay_dir=relay_dir,
        base_contract_text=base_contract_text,
        handoff_text=handoff_text,
        schedules=schedules,
        schedules_path=schedules_path,
        open_tasks_lines=open_tasks_lines,
        directory=directory,
        explicit_model=eff_model,
    )

    root = queue_root()
    ensure_dirs(root)
    delete_job_ids: list[str] = []
    with queue_lock(root):
        reserved_ids = {j["id"] for st in STATES for j in list_jobs(root, st)}
        rename_job_id = _new_unique_job_id(reserved_ids)
        rename_dedupe = hashlib.sha1(f"mgmt-relay-rename\0{slug}\0{gen}\0{conv_id}".encode("utf-8")).hexdigest()[:16]
        rename_job: dict[str, Any] = {
            "version": 1,
            "kind": "rename",
            "id": rename_job_id,
            "created_at": now,
            "priority": 92,
            "urgent": True,
            "title": archive_title,
            "conversation_id": conv_id,
            "match_title": title,
            "allow_mgmt_rename": True,
            "allow_retire_mgmt": True,
            "pin_action": "unpin",
            "close_tracker": False,
            "summary": f"mgmt-relay {slug} archive Gen {gen}",
            "dir": "",
            "owner": f"mgmt-relay:{slug}",
            "mgmt_relay_slug": slug,
            "mgmt_relay_stage": "archive",
            "depends_on": [],
            "dedupe_key": rename_dedupe,
            "attempts": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "not_before": now + delay_sec,
            "history": [],
        }
        add_history(rename_job, "added", f"mgmt-relay {slug} Gen{gen} archive+unpin")
        write_json_atomic(job_file(root, "pending", rename_job_id), rename_job)

        next_job_id = _new_unique_job_id(reserved_ids)
        next_dedupe = hashlib.sha1(f"mgmt-relay-next\0{slug}\0{next_gen}\0{title}".encode("utf-8")).hexdigest()[:16]
        next_job: dict[str, Any] = {
            "version": 1,
            "kind": "dispatch",
            "id": next_job_id,
            "created_at": now,
            "priority": 95,
            "urgent": False,
            "title": title,
            "dir": directory,
            "branch": "",
            "extra_dirs": [str(relay_dir)],
            "needs_home": True,
            "allow_mgmt_title": True,
            "pin_after_dispatch": True,
            "mgmt_relay_slug": slug,
            "mgmt_relay_stage": "spawn_next",
            "owner": f"mgmt-relay:{slug}",
            "depends_on": [rename_job_id],
            "dedupe_key": next_dedupe,
            "prompt": next_prompt,
            "attempts": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "not_before": now + delay_sec + 4.0,
            "history": [],
        }
        if eff_model:
            next_job["model"] = eff_model
        add_history(next_job, "added", f"mgmt-relay {slug} spawn Gen{next_gen}")
        write_json_atomic(job_file(root, "pending", next_job_id), next_job)

        raw_hist = prev_state.get("archived_history")
        archived_history: list[dict[str, Any]] = [
            dict(it) for it in (raw_hist if isinstance(raw_hist, list) else []) if isinstance(it, dict)
        ]
        archived_history.append(
            {
                "generation": gen,
                "title": archive_title,
                "conv_id": conv_id,
                "rename_job_id": rename_job_id,
                "archived_at": now,
            }
        )
        retained = [it for it in archived_history if not it.get("delete_job_id")]
        prune_count = max(0, len(retained) - keep_history)
        for old_item in retained[:prune_count]:
            old_title = str(old_item.get("title") or "").strip()
            old_cid = str(old_item.get("conv_id") or "").strip()
            if not old_title or not DELETABLE_TERMINAL_RE.match(old_title) or _is_protected_mgmt_label(old_title):
                continue
            del_job_id = _new_unique_job_id(reserved_ids)
            del_deps = [rename_job_id] if old_item.get("rename_job_id") == rename_job_id else []
            del_not_before = now + delay_sec + 10.0
            if schedules and old_cid == conv_id:
                if next_job_id not in del_deps:
                    del_deps.append(next_job_id)
                del_not_before = now + delay_sec + 30.0
            del_dedupe = hashlib.sha1(f"mgmt-relay-delete\0{slug}\0{old_item.get('generation')}\0{old_cid}".encode("utf-8")).hexdigest()[:16]
            del_job: dict[str, Any] = {
                "version": 1,
                "kind": "delete",
                "id": del_job_id,
                "created_at": now,
                "priority": DEFAULT_DELETE_PRIORITY,
                "urgent": False,
                "title": f"delete:{old_title}",
                "conversation_id": old_cid,
                "match_title": old_title,
                "prefix": "",
                "prefixes": [],
                "max_delete": 1,
                "allow_global_prefix": False,
                "allow_untagged": False,
                "allow_retire_mgmt": True,
                "close_tracker": False,
                "summary": f"mgmt-relay {slug} prune Gen{old_item.get('generation')}",
                "dir": "",
                "owner": f"mgmt-relay:{slug}",
                "depends_on": del_deps,
                "dedupe_key": del_dedupe,
                "attempts": 0,
                "max_attempts": DEFAULT_MAX_ATTEMPTS,
                "not_before": del_not_before,
                "history": [],
            }
            add_history(del_job, "added", f"mgmt-relay {slug} prune Gen{old_item.get('generation')}")
            write_json_atomic(job_file(root, "pending", del_job_id), del_job)
            old_item["delete_job_id"] = del_job_id
            old_item["pruned_at"] = now
            delete_job_ids.append(del_job_id)

        new_state = {
            "slug": slug,
            "title": title,
            "bare_name": bare,
            "generation": next_gen,
            "prev_conv_id": conv_id,
            "current_conv_id": "",
            "dir": directory,
            "model": eff_model,
            "stage": "committed",
            "rename_job_id": rename_job_id,
            "delete_job_ids": delete_job_ids,
            "next_job_id": next_job_id,
            "archived_history": archived_history,
            "schedules_file": str(schedules_path),
            "schedules_count": len(schedules),
            "schedules_migrated": (len(schedules) == 0),
            "schedules_migrated_at": (now if len(schedules) == 0 else 0),
            "schedules_mapping": {},
            "updated_at": now,
        }
        write_json_atomic(state_file, new_state)

    log(f"QUEUE mgmt-relay-commit {slug} Gen{gen}->Gen{next_gen} schedules={len(schedules)} rename={rename_job_id} delete={delete_job_ids} next={next_job_id}")
    return 0, {
        "ok": True,
        "action": "mgmt-relay",
        "subaction": "commit",
        "slug": slug,
        "title": title,
        "archived_title": archive_title,
        "generation_from": gen,
        "generation_to": next_gen,
        "rename_job_id": rename_job_id,
        "delete_job_ids": delete_job_ids,
        "next_job_id": next_job_id,
        "schedules_count": len(schedules),
        "schedules_migrated": (len(schedules) == 0),
        "schedules_file": str(schedules_path),
        "state_file": str(state_file),
    }


def _mgmt_relay_mark_schedules_migrated(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    slug = str(getattr(args, "slug", "") or "").strip()
    title = str(getattr(args, "title", "") or "").strip()
    conv_id = str(getattr(args, "conv_id", "") or getattr(args, "current_conv_id", "") or "").strip().replace("sidebar.conversation.", "", 1)
    if not slug:
        slug = _mgmt_relay_slug(title) if title else ""
    if not slug:
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "mark-schedules-migrated", "error": "--slug or --title is required"}

    relay_dir = _mgmt_relay_root() / slug
    state_file = relay_dir / "state.json"
    st = read_json(state_file)
    if not isinstance(st, dict):
        return 2, {"ok": False, "action": "mgmt-relay", "subaction": "mark-schedules-migrated", "error": f"state.json not found: {state_file}"}

    raw_mappings = getattr(args, "mapping", None) or []
    parsed_mapping: dict[str, str] = {}
    existing_map = st.get("schedules_mapping")
    if isinstance(existing_map, dict):
        parsed_mapping.update({str(k): str(v) for k, v in existing_map.items()})
    for item in raw_mappings:
        raw_str = str(item or "").strip()
        if "=" not in raw_str:
            return 2, {"ok": False, "action": "mgmt-relay", "subaction": "mark-schedules-migrated", "error": f"invalid --mapping (expected OLD_ID=NEW_ID): {raw_str!r}"}
        old_id, new_id = [part.strip() for part in raw_str.split("=", 1)]
        if not old_id or not new_id:
            return 2, {"ok": False, "action": "mgmt-relay", "subaction": "mark-schedules-migrated", "error": f"invalid --mapping (empty id): {raw_str!r}"}
        parsed_mapping[old_id] = new_id

    now = time.time()
    gen_arg = getattr(args, "generation", None)
    eff_gen = int(gen_arg) if gen_arg is not None else int(st.get("generation") or 1)
    updated = dict(st)
    updated["schedules_migrated"] = True
    updated["schedules_migrated_at"] = now
    updated["schedules_mapping"] = parsed_mapping
    updated["generation"] = eff_gen
    if conv_id:
        updated["current_conv_id"] = conv_id
    updated["updated_at"] = now
    write_json_atomic(state_file, updated)

    schedules_path = relay_dir / "schedules.json"
    if schedules_path.is_file():
        with contextlib.suppress(Exception):
            sdata = json.loads(schedules_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(sdata, dict):
                sdata["migrated_to_generation"] = eff_gen
                sdata["migrated_at"] = now
                sdata["id_mapping"] = parsed_mapping
                write_json_atomic(schedules_path, sdata)

    log(f"QUEUE mgmt-relay-schedules-migrated {slug} Gen{eff_gen} mapped={len(parsed_mapping)}")
    return 0, {
        "ok": True,
        "action": "mgmt-relay",
        "subaction": "mark-schedules-migrated",
        "slug": slug,
        "generation": eff_gen,
        "schedules_migrated": True,
        "schedules_mapping": parsed_mapping,
        "state_file": str(state_file),
    }


def cmd_mgmt_relay(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    sub = str(getattr(args, "mgmt_action", "list") or "list").strip().lower()
    if sub == "list":
        return _mgmt_relay_list(args)
    if sub == "trigger":
        return _mgmt_relay_trigger(args)
    if sub == "commit":
        return _mgmt_relay_commit(args)
    if sub == "mark-schedules-migrated":
        return _mgmt_relay_mark_schedules_migrated(args)
    return 2, {"ok": False, "action": "mgmt-relay", "error": f"unknown mgmt-relay subaction: {sub}"}


def _close_open_tracker_for_worktree_or_conv(
    directory: str,
    current_conv_id: str,
    *,
    close_status: str,
    summary: str,
    match_title: str = "",
) -> tuple[list[str], str]:
    closed_tracker_ids: list[str] = []
    resolved_conv = current_conv_id
    if tracker is None:
        return closed_tracker_ids, resolved_conv
    with contextlib.suppress(Exception), _with_tracker_state_dir():
        t_paths = tracker.get_paths()
        ledger = tracker.load_ledger(t_paths["ledger_file"])
        open_entries = [
            entry for entry in ledger.get("tasks", [])
            if isinstance(entry, dict) and not entry.get("closed")
        ]
        to_close: list[str] = []
        if resolved_conv:
            eq_resolved = (
                tracker.resolve_equivalent_conversation_ids(resolved_conv)
                if hasattr(tracker, "resolve_equivalent_conversation_ids")
                else {resolved_conv}
            )
            for entry in open_entries:
                eid = str(entry.get("conversation_id") or entry.get("id") or "").strip()
                entry_ids = {str(entry.get("id") or "").strip(), str(entry.get("conversation_id") or "").strip(), str(entry.get("robin_conversation_id") or "").strip()} - {""}
                if (entry_ids & eq_resolved) and eid and eid not in to_close:
                    to_close.append(eid)
        if not to_close:
            norm_want = _norm_title_for_match(match_title)
            title_matches: list[str] = []
            if norm_want:
                for entry in open_entries:
                    eid = str(entry.get("conversation_id") or entry.get("id") or "").strip()
                    norm_e = _norm_title_for_match(str(entry.get("title") or ""))
                    if not eid or not norm_e:
                        continue
                    if norm_e == norm_want or (len(norm_want) >= 16 and norm_e.startswith(norm_want)) or (len(norm_e) >= 16 and norm_want.startswith(norm_e)):
                        if eid not in title_matches:
                            title_matches.append(eid)
            if title_matches:
                to_close = title_matches
            elif directory:
                wt_matches: list[str] = []
                for entry in open_entries:
                    eid = str(entry.get("conversation_id") or entry.get("id") or "").strip()
                    ewt = norm_dir(str(entry.get("worktree") or "").strip()) if entry.get("worktree") else ""
                    if ewt == directory and eid and eid not in wt_matches:
                        wt_matches.append(eid)
                # Only infer from directory when there is a single unambiguous open task in that directory
                if len(wt_matches) == 1:
                    to_close = wt_matches
        for cid in to_close:
            rc_c, _ = tracker.cmd_close(
                argparse.Namespace(
                    id=cid,
                    status=close_status,
                    summary=summary,
                    verify_sidebar=False,
                    fixture=None,
                )
            )
            if rc_c == 0:
                closed_tracker_ids.append(cid)
        if not resolved_conv:
            for cid in closed_tracker_ids:
                raw_cid = cid.split("sidebar.conversation.", 1)[-1]
                if raw_cid.startswith("c_"):
                    resolved_conv = raw_cid
                    break
    return closed_tracker_ids, resolved_conv


def _enqueue_review_history_prunes(
    *,
    root: Path,
    chain_id: str,
    completed_history: list[dict[str, Any]],
    keep_history: int,
    current_rename_job_id: str,
    reserved_ids: set[str],
    owner: str,
    now: float,
    delay_sec: float,
) -> list[str]:
    delete_job_ids: list[str] = []
    retained = [
        it
        for it in completed_history
        if not it.get("delete_job_id")
        and DELETABLE_TERMINAL_RE.match(str(it.get("title") or "").strip())
    ]
    prune_count = max(0, len(retained) - max(0, int(keep_history)))
    for old_item in retained[:prune_count]:
        old_title = str(old_item.get("title") or "").strip()
        if not old_title or not DELETABLE_TERMINAL_RE.match(old_title) or _is_protected_mgmt_label(old_title):
            continue
        del_job_id = _new_unique_job_id(reserved_ids)
        del_deps: list[str] = []
        old_ren_id = str(old_item.get("rename_job_id") or "").strip()
        if old_ren_id and (old_ren_id == current_rename_job_id or job_file(root, "pending", old_ren_id).exists()):
            del_deps.append(old_ren_id)
        del_dedupe = hashlib.sha1(
            f"review-delete\0{chain_id}\0{old_item.get('step_tag')}\0{old_title}".encode("utf-8")
        ).hexdigest()[:16]
        del_job: dict[str, Any] = {
            "version": 1,
            "kind": "delete",
            "id": del_job_id,
            "created_at": now,
            "priority": DEFAULT_DELETE_PRIORITY,
            "urgent": False,
            "title": f"delete:{old_title}",
            "conversation_id": str(old_item.get("conv_id") or "").strip(),
            "match_title": old_title,
            "prefix": "",
            "prefixes": [],
            "max_delete": 1,
            "allow_global_prefix": False,
            "allow_untagged": False,
            "close_tracker": True,
            "summary": f"review-chain {chain_id} auto-prune {old_item.get('step_tag')}",
            "dir": "",
            "owner": owner,
            "depends_on": del_deps,
            "dedupe_key": del_dedupe,
            "attempts": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "not_before": now + delay_sec + 10.0,
            "history": [],
        }
        add_history(del_job, "added", f"review {chain_id} prune {old_item.get('step_tag')}")
        write_json_atomic(job_file(root, "pending", del_job_id), del_job)
        old_item["delete_job_id"] = del_job_id
        old_item["pruned_at"] = now
        delete_job_ids.append(del_job_id)
    return delete_job_ids


def cmd_review(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Atomic Execution ⇄ Code Review closed-loop handoff (submit -> review -> approve | rework | max-rounds block)."""
    root = queue_root()
    if bool(getattr(args, "list_chains", False)):
        cdir = review_chains_dir_path()
        chains: list[dict[str, Any]] = []
        if cdir.is_dir():
            for p in sorted(cdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
                obj = read_json(p)
                if isinstance(obj, dict) and obj.get("chain_id"):
                    chains.append(
                        {
                            "chain_id": obj.get("chain_id"),
                            "status": obj.get("status"),
                            "round": obj.get("round"),
                            "max_review_rounds": obj.get("max_review_rounds"),
                            "exec_model": obj.get("exec_model"),
                            "review_model": obj.get("review_model"),
                            "project": obj.get("project"),
                            "base_title": obj.get("base_title"),
                            "active_title": obj.get("active_title"),
                            "dir": obj.get("dir"),
                            "updated_at": obj.get("updated_at"),
                        }
                    )
        return 0, {"ok": True, "action": "review", "phase": "list", "count": len(chains), "chains": chains}

    chain_id = str(getattr(args, "chain_id", "") or "").strip()
    if not chain_id:
        return 2, {"ok": False, "action": "review", "error": "--chain-id is required (or pass --list)"}
    try:
        chain_path = review_chain_file_path(chain_id)
    except ValueError as exc:
        return 2, {"ok": False, "action": "review", "error": str(exc)}

    chain = read_json(chain_path)
    if not isinstance(chain, dict):
        return 2, {"ok": False, "action": "review", "error": f"review chain not found: {chain_id}"}

    phase = str(getattr(args, "phase", "status") or "status").strip().lower()
    if phase == "status":
        return 0, {
            "ok": True,
            "action": "review",
            "phase": "status",
            "chain_id": chain_id,
            "chain_file": str(chain_path),
            "chain": chain,
        }

    cur_status = str(chain.get("status") or "")
    if cur_status in ("approved", "blocked_max_rounds"):
        return 2, {
            "ok": False,
            "action": "review",
            "error": f"review chain {chain_id} is already in terminal status {cur_status!r}",
            "status": cur_status,
        }
    if phase == "submit" and cur_status != "executing":
        return 2, {
            "ok": False,
            "action": "review",
            "error": f"--phase submit requires chain status 'executing' (current={cur_status!r})",
            "status": cur_status,
        }
    if phase in ("approve", "rework") and cur_status != "reviewing":
        return 2, {
            "ok": False,
            "action": "review",
            "error": f"--phase {phase} requires chain status 'reviewing' (current={cur_status!r})",
            "status": cur_status,
        }

    directory = norm_dir(str(chain.get("dir") or ""))
    if not directory or not Path(directory).is_dir():
        return 2, {"ok": False, "action": "review", "error": f"target dir not found: {directory}"}

    round_num = int(chain.get("round") or 1)
    max_rounds = int(chain.get("max_review_rounds") or DEFAULT_MAX_REVIEW_ROUNDS)
    keep_history_arg = getattr(args, "keep_review_history", None)
    keep_history = (
        int(keep_history_arg)
        if keep_history_arg is not None
        else int(chain.get("keep_review_history", DEFAULT_KEEP_REVIEW_HISTORY))
    )
    if keep_history < 0:
        return 2, {"ok": False, "action": "review", "error": "--keep-review-history must be >= 0"}

    delay_sec = max(
        0.0,
        float(getattr(args, "delay_sec", 12.0) if getattr(args, "delay_sec", None) is not None else 12.0),
    )
    base_prio = int(chain.get("priority") or 0)
    priority = (
        int(args.priority)
        if getattr(args, "priority", None) is not None
        else max(20, base_prio + 10)
    )
    allow_dirty = bool(getattr(args, "allow_dirty", False))
    summary = str(getattr(args, "summary", "") or "").strip()

    current_conv_id = str(getattr(args, "current_conv_id", "") or "").strip()
    if current_conv_id.startswith("sidebar.conversation."):
        current_conv_id = current_conv_id.replace("sidebar.conversation.", "", 1)
    current_match_title = (
        str(getattr(args, "current_match_title", "") or "").strip()
        or str(chain.get("active_title") or "").strip()
    )
    if not current_conv_id and not current_match_title:
        return 2, {
            "ok": False,
            "action": "review",
            "error": "at least one of --current-conv-id or --current-match-title is required",
        }

    # Resolve rework feedback BEFORE git clean check in case caller passed a feedback file
    feedback_text = ""
    canonical_fb_path = review_feedback_file_path(chain_id, round_num)
    if phase == "rework":
        inline_fb = str(getattr(args, "feedback", "") or "").strip()
        raw_fb_file = str(getattr(args, "feedback_file", "") or "").strip()
        file_fb = ""
        if raw_fb_file:
            fb_src_path = _expand_user_path(raw_fb_file)
            if not fb_src_path.is_file():
                return 2, {"ok": False, "action": "review", "error": f"feedback_file not found: {fb_src_path}"}
            try:
                file_fb = fb_src_path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                return 2, {"ok": False, "action": "review", "error": f"failed reading feedback_file: {exc}"}
        if inline_fb and file_fb and inline_fb != file_fb:
            feedback_text = f"{inline_fb}\n\n{file_fb}"
        else:
            feedback_text = file_fb or inline_fb
        if not feedback_text:
            return 2, {
                "ok": False,
                "action": "review",
                "error": "--phase rework requires non-empty --feedback or readable --feedback-file",
            }

    # Step 1: Verify git worktree is clean (unless --allow-dirty)
    if not allow_dirty:
        clean_ok, dirty_err, dirty_files = _check_git_worktree_clean(directory)
        if not clean_ok:
            resp_dirty: dict[str, Any] = {"ok": False, "action": "review", "phase": phase, "error": dirty_err}
            if dirty_files:
                resp_dirty["dirty_files"] = dirty_files
            return 2, resp_dirty

    head_commit = _git_head_commit(directory)
    project = str(chain.get("project") or "通用")
    base_title = str(chain.get("base_title") or "")
    exec_model = str(chain.get("exec_model") or "")
    review_model = str(chain.get("review_model") or "carbon")
    owner = str(chain.get("owner") or "").strip() or f"review:{chain_id}"
    branch = str(chain.get("branch") or "")
    extra_dirs = [str(d) for d in (chain.get("extra_dirs") or []) if str(d).strip()]
    needs_home = bool(chain.get("needs_home", True))

    is_max_round_block = bool(phase == "rework" and round_num >= max_rounds)
    close_tracker_status = "阻塞" if is_max_round_block else "已完成"

    if not current_conv_id:
        for rnd in chain.get("rounds") or []:
            if isinstance(rnd, dict) and int(rnd.get("round") or 0) == round_num:
                expected_jid = str(rnd.get("exec_job_id") or "") if phase == "submit" else str(rnd.get("review_job_id") or "")
                if expected_jid:
                    current_conv_id = _resolve_conv_id_from_job_id(root, expected_jid)
                break

    # Step 2: Pre-emptive atomic tracker close so worktree_busy & open_cap release immediately
    closed_tracker_ids, current_conv_id = _close_open_tracker_for_worktree_or_conv(
        directory,
        current_conv_id,
        close_status=close_tracker_status,
        summary=summary or f"review {chain_id} R{round_num} {phase}",
        match_title=current_match_title,
    )

    now = time.time()
    reserved_ids: set[str] = set()
    delete_job_ids: list[str] = []
    next_job_id: Optional[str] = None
    next_title = ""

    with queue_lock(root):
        # Reload latest chain inside lock
        latest_chain = read_json(chain_path)
        if isinstance(latest_chain, dict):
            chain = latest_chain
        raw_hist = chain.get("completed_history")
        completed_history: list[dict[str, Any]] = [
            dict(it) for it in (raw_hist if isinstance(raw_hist, list) else []) if isinstance(it, dict)
        ]
        rounds_list: list[dict[str, Any]] = [
            dict(r) for r in (chain.get("rounds") or []) if isinstance(r, dict)
        ]
        cur_round_rec = next((r for r in rounds_list if int(r.get("round") or 0) == round_num), None)
        if cur_round_rec is None:
            cur_round_rec = {"round": round_num}
            rounds_list.append(cur_round_rec)

        for st_name in STATES:
            for existing_j in list_jobs(root, st_name):
                reserved_ids.add(str(existing_j["id"]))

        if phase == "submit":
            archive_title = f"[已完成][{project}]{base_title} (R{round_num}提交送审)"
            step_tag = f"R{round_num}-submit"
        elif phase == "approve":
            archive_title = f"[已完成][Review][{project}]{base_title} (R{round_num}通过)"
            step_tag = f"R{round_num}-approve"
        elif is_max_round_block:
            archive_title = f"[阻塞][Review][{project}]{base_title} (达到最大打回轮次R{round_num})"
            step_tag = f"R{round_num}-blocked"
        else:
            archive_title = f"[已完成][Review][{project}]{base_title} (R{round_num}打回)"
            step_tag = f"R{round_num}-rework"

        # Persist rework feedback under <state_dir>/review-chains/ (never inside business git repo)
        if phase == "rework":
            canonical_fb_path.parent.mkdir(parents=True, exist_ok=True)
            canonical_fb_path.write_text(feedback_text + "\n", encoding="utf-8")

        # Enqueue archive/status rename job
        rename_job_id = _new_unique_job_id(reserved_ids)
        rename_dedupe = hashlib.sha1(
            f"review-rename\0{chain_id}\0{step_tag}\0{current_conv_id}\0{archive_title}".encode("utf-8")
        ).hexdigest()[:16]
        rename_job: dict[str, Any] = {
            "version": 1,
            "kind": "rename",
            "id": rename_job_id,
            "created_at": now,
            "priority": 88,
            "urgent": True,
            "title": archive_title,
            "conversation_id": current_conv_id,
            "match_title": current_match_title,
            "allow_mgmt_rename": False,
            "close_tracker": True,
            "summary": summary or f"review {chain_id} {step_tag}",
            "dir": "",
            "owner": owner,
            "depends_on": [],
            "dedupe_key": rename_dedupe,
            "attempts": 0,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "not_before": now + delay_sec,
            "history": [],
        }
        add_history(rename_job, "added", f"review {chain_id} {step_tag} rename")
        write_json_atomic(job_file(root, "pending", rename_job_id), rename_job)

        if not is_max_round_block:
            completed_history.append(
                {
                    "round": round_num,
                    "step_tag": step_tag,
                    "title": archive_title,
                    "conv_id": current_conv_id,
                    "rename_job_id": rename_job_id,
                    "recorded_at": now,
                }
            )
            delete_job_ids = _enqueue_review_history_prunes(
                root=root,
                chain_id=chain_id,
                completed_history=completed_history,
                keep_history=keep_history,
                current_rename_job_id=rename_job_id,
                reserved_ids=reserved_ids,
                owner=owner,
                now=now,
                delay_sec=delay_sec,
            )

        if phase == "submit":
            next_title = f"[进行中][Review][{project}]{base_title} (R{round_num})"
            review_prompt = _build_carbon_review_prompt(chain, round_num, summary, head_commit)
            next_job_id = _new_unique_job_id(reserved_ids)
            next_dedupe = hashlib.sha1(
                f"review-dispatch\0{chain_id}\0R{round_num}\0review\0{next_title}".encode("utf-8")
            ).hexdigest()[:16]
            review_job: dict[str, Any] = {
                "version": 1,
                "kind": "dispatch",
                "id": next_job_id,
                "created_at": now,
                "priority": priority,
                "urgent": False,
                "title": next_title,
                "dir": directory,
                "branch": branch,
                "extra_dirs": extra_dirs,
                "needs_home": needs_home,
                "owner": owner,
                "depends_on": [rename_job_id],
                "dedupe_key": next_dedupe,
                "prompt": review_prompt,
                "model": review_model,
                "review_chain_id": chain_id,
                "review_model": review_model,
                "review_round": round_num,
                "review_role": "review",
                "attempts": 0,
                "max_attempts": DEFAULT_MAX_ATTEMPTS,
                "not_before": now + delay_sec + 4.0,
                "history": [],
            }
            add_history(review_job, "added", f"review {chain_id} R{round_num} dispatch ({review_model})")
            write_json_atomic(job_file(root, "pending", next_job_id), review_job)

            cur_round_rec["submit_summary"] = summary
            cur_round_rec["submitted_commit"] = head_commit
            cur_round_rec["submitted_at"] = now
            cur_round_rec["exec_rename_job_id"] = rename_job_id
            cur_round_rec["review_job_id"] = next_job_id
            cur_round_rec["review_title"] = next_title
            chain["status"] = "reviewing"
            chain["active_title"] = next_title

        elif phase == "approve":
            cur_round_rec["verdict"] = "approved"
            cur_round_rec["review_summary"] = summary
            cur_round_rec["reviewed_commit"] = head_commit
            cur_round_rec["reviewed_at"] = now
            cur_round_rec["review_rename_job_id"] = rename_job_id
            chain["status"] = "approved"
            chain["active_title"] = archive_title
            chain["approved_at"] = now
            chain["approved_commit"] = head_commit

        elif is_max_round_block:
            cur_round_rec["verdict"] = "blocked_max_rounds"
            cur_round_rec["review_summary"] = summary
            cur_round_rec["feedback_file"] = str(canonical_fb_path)
            cur_round_rec["reviewed_commit"] = head_commit
            cur_round_rec["reviewed_at"] = now
            cur_round_rec["review_rename_job_id"] = rename_job_id
            chain["status"] = "blocked_max_rounds"
            chain["active_title"] = archive_title
            chain["blocked_at"] = now

        else:
            # phase == "rework" and round_num < max_rounds -> bounce back to exec_model!
            next_round = round_num + 1
            next_title = f"[进行中][Fix-R{next_round}][{project}]{base_title}"
            fix_prompt = _append_exec_review_protocol(
                original_prompt=str(chain.get("original_prompt") or ""),
                chain_id=chain_id,
                round_num=next_round,
                max_review_rounds=max_rounds,
                exec_model=exec_model,
                review_model=review_model,
                active_title=next_title,
                directory=directory,
                project=project,
                base_title=base_title,
                rework_feedback=feedback_text,
                rework_feedback_file=str(canonical_fb_path),
            )
            next_job_id = _new_unique_job_id(reserved_ids)
            next_dedupe = hashlib.sha1(
                f"review-dispatch\0{chain_id}\0R{next_round}\0fix\0{next_title}".encode("utf-8")
            ).hexdigest()[:16]
            fix_job: dict[str, Any] = {
                "version": 1,
                "kind": "dispatch",
                "id": next_job_id,
                "created_at": now,
                "priority": priority,
                "urgent": False,
                "title": next_title,
                "dir": directory,
                "branch": branch,
                "extra_dirs": extra_dirs,
                "needs_home": needs_home,
                "owner": owner,
                "depends_on": [rename_job_id],
                "dedupe_key": next_dedupe,
                "prompt": fix_prompt,
                "review_chain_id": chain_id,
                "review_model": review_model,
                "review_round": next_round,
                "review_role": "exec",
                "attempts": 0,
                "max_attempts": DEFAULT_MAX_ATTEMPTS,
                "not_before": now + delay_sec + 4.0,
                "history": [],
            }
            if exec_model:
                fix_job["model"] = exec_model
            add_history(fix_job, "added", f"review {chain_id} R{round_num}->Fix-R{next_round} ({exec_model or 'default'})")
            write_json_atomic(job_file(root, "pending", next_job_id), fix_job)

            cur_round_rec["verdict"] = "rework"
            cur_round_rec["review_summary"] = summary
            cur_round_rec["feedback_file"] = str(canonical_fb_path)
            cur_round_rec["reviewed_commit"] = head_commit
            cur_round_rec["reviewed_at"] = now
            cur_round_rec["review_rename_job_id"] = rename_job_id

            rounds_list.append(
                {
                    "round": next_round,
                    "exec_job_id": next_job_id,
                    "exec_title": next_title,
                    "exec_enqueued_at": now,
                    "submit_summary": "",
                    "submitted_commit": "",
                    "review_job_id": "",
                    "review_title": "",
                    "verdict": "",
                    "review_summary": "",
                    "feedback_file": "",
                }
            )
            chain["round"] = next_round
            chain["status"] = "executing"
            chain["active_title"] = next_title
            chain["last_reviewed_commit"] = head_commit or str(cur_round_rec.get("submitted_commit") or "")

        chain["keep_review_history"] = keep_history
        chain["rounds"] = rounds_list
        chain["completed_history"] = completed_history
        chain["updated_at"] = now
        chain_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(chain_path, chain)

    wake_pending_dir(root)
    log(
        f"QUEUE review chain={chain_id} phase={phase} round={round_num} status={chain['status']} "
        f"closed={closed_tracker_ids} rename={rename_job_id} delete={delete_job_ids} next={next_job_id or '-'}"
    )
    out_res: dict[str, Any] = {
        "ok": True,
        "action": "review",
        "phase": phase,
        "chain_id": chain_id,
        "status": chain["status"],
        "round": round_num,
        "current_round": int(chain.get("round") or round_num),
        "max_review_rounds": max_rounds,
        "blocked": is_max_round_block,
        "exec_model": exec_model,
        "review_model": review_model,
        "archived_title": archive_title,
        "next_title": next_title or None,
        "closed_tracker_ids": closed_tracker_ids,
        "rename_job_id": rename_job_id,
        "delete_job_ids": delete_job_ids,
        "next_job_id": next_job_id,
        "chain_file": str(chain_path),
    }
    if phase == "rework":
        out_res["feedback_file"] = str(canonical_fb_path)
    return 0, out_res


def _summarize_job(j: dict[str, Any], *, state: Optional[str] = None) -> dict[str, Any]:
    kind = job_kind(j)
    item: dict[str, Any] = {
        "id": j["id"],
        "kind": kind,
        "title": j.get("title"),
        "dir": j.get("dir"),
        "owner": j.get("owner"),
        "priority": j.get("priority"),
        "attempts": j.get("attempts"),
        "not_before": j.get("not_before"),
        "depends_on": j.get("depends_on"),
        "result": j.get("result"),
        "last": (j.get("history") or [{}])[-1],
    }
    if state is not None:
        item["state"] = state
    if kind == "dispatch":
        item["model"] = j.get("model") or ""
        if j.get("review_chain_id"):
            item["review_chain_id"] = j.get("review_chain_id")
            item["review_model"] = j.get("review_model") or ""
            item["review_round"] = j.get("review_round")
            item["review_role"] = j.get("review_role") or ""
    if kind == "rename":
        item["conversation_id"] = j.get("conversation_id") or ""
        item["match_title"] = j.get("match_title") or ""
        item["close_tracker"] = bool(j.get("close_tracker"))
    elif kind == "send":
        item["conversation_id"] = j.get("conversation_id") or ""
        item["match_title"] = j.get("match_title") or ""
        if j.get("mgmt_relay_slug"):
            item["mgmt_relay_slug"] = j.get("mgmt_relay_slug")
            item["mgmt_relay_stage"] = j.get("mgmt_relay_stage") or ""
    elif kind == "delete":
        item["conversation_id"] = j.get("conversation_id") or ""
        item["match_title"] = j.get("match_title") or ""
        item["prefixes"] = list(j.get("prefixes") or [])
        item["max_delete"] = int(j.get("max_delete") or 80)
        item["close_tracker"] = bool(j.get("close_tracker", True))
    if j.get("allow_mgmt_title"):
        item["allow_mgmt_title"] = True
        if j.get("mgmt_relay_slug"):
            item["mgmt_relay_slug"] = j.get("mgmt_relay_slug")
    return item


def cmd_list(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    ensure_dirs(root)
    states = STATES if args.all else ("pending", "running", "review")
    out: dict[str, Any] = {"ok": True, "action": "list", "jobs": {}}
    for state in states:
        out["jobs"][state] = [_summarize_job(j) for j in list_jobs(root, state)]
    out["counts"] = {s: len(list_jobs(root, s)) for s in STATES}
    out["counts_by_kind"] = _counts_by_kind(root)
    return 0, out


def cmd_show(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    state, job = find_job(root, args.id)
    if not job:
        return 2, {"ok": False, "action": "show", "error": "not found", "id": args.id}
    return 0, {"ok": True, "action": "show", "state": state, "phase": read_phase(root, args.id), "job": job}


def cmd_cancel(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    with queue_lock(root):
        state, job = find_job(root, args.id)
        if not job:
            return 2, {"ok": False, "action": "cancel", "error": "not found", "id": args.id}
        if state == "running":
            return 2, {"ok": False, "action": "cancel", "error": "job is running; wait for it to finish", "id": args.id}
        if state in ("done", "failed"):
            return 2, {"ok": False, "action": "cancel", "error": f"already {state}", "id": args.id}
        job["finished_at"] = time.time()
        job["failure"] = "cancelled"
        add_history(job, "cancelled", args.reason or "")
        move_job(root, job, state, "failed")
    log(f"QUEUE cancel {args.id} reason={args.reason!r}")
    return 0, {"ok": True, "action": "cancel", "id": args.id}


def cmd_retry(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    with queue_lock(root):
        state, job = find_job(root, args.id)
        if not job or state not in ("failed", "review"):
            return 2, {"ok": False, "action": "retry", "error": "job must be in failed/ or review/", "id": args.id}
        if state == "review" and not args.force:
            return 2, {
                "ok": False,
                "action": "retry",
                "error": "job may already have been sent to Gemini; verify the sidebar then use --force",
                "id": args.id,
            }
        job["attempts"] = 0
        job["not_before"] = 0
        job.pop("failure", None)
        add_history(job, "retried", state)
        move_job(root, job, state, "pending")
    log(f"QUEUE retry {args.id} from={state}")
    return 0, {"ok": True, "action": "retry", "id": args.id}


def cmd_phase(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    if args.phase not in PHASES:
        return 2, {"ok": False, "action": "phase", "error": f"phase must be one of {PHASES}"}
    if not job_file(root, "running", args.id).exists():
        return 2, {"ok": False, "action": "phase", "error": "job not running", "id": args.id}
    write_phase_atomic(root, args.id, args.phase)
    return 0, {"ok": True, "action": "phase", "id": args.id, "phase": args.phase}


def _find_composer_and_send(elements: list[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    composer: Optional[dict[str, Any]] = None
    send_btn: Optional[dict[str, Any]] = None
    for el in elements:
        if not isinstance(el, dict) or not el.get("element_token"):
            continue
        role = _el_role(el)
        ident = _el_ident(el)
        label = _el_label(el)
        if ident == "chat_input_text_field":
            composer = el
        elif role in ("textarea", "axtextarea") and "搜索" not in label and "search" not in label.lower():
            composer = el
        if role in ("button", "axbutton") and el.get("enabled") is not False:
            if ident == "send_button" or SEND_LABEL_RE.match(label):
                send_btn = el
    return composer, send_btn


def cmd_inject_prompt(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Inject running/<id>.prompt.txt into Gemini.app's composer via pure-background AX set_value (zero clipboard)."""
    root = queue_root()
    if not job_file(root, "running", args.id).exists():
        return 2, {"ok": False, "action": "inject-prompt", "error": "job not running", "id": args.id}
    pfile = prompt_file(root, args.id)
    try:
        raw_text = pfile.read_text(encoding="utf-8")
    except OSError as exc:
        return 2, {"ok": False, "action": "inject-prompt", "error": f"cannot read prompt file: {exc}", "id": args.id}
    prompt_text = raw_text[:-1] if raw_text.endswith("\n") else raw_text
    if not prompt_text.strip():
        return 2, {"ok": False, "action": "inject-prompt", "error": "empty prompt file", "id": args.id}

    session = args.session or f"qdisp-{args.id}-{secrets.token_hex(3)}"
    pid = int(args.pid)
    win_id = int(args.window_id)
    token = (args.element_token or "").strip()

    if not token:
        ok_s, elements, err_s = _read_elements(pid, win_id, session, query=_composer_query(), max_elements=800, max_depth=12)
        if not ok_s:
            return 1, {"ok": False, "action": "inject-prompt", "error": f"get_window_state failed: {err_s}"}
        composer, _ = _find_composer_and_send(elements)
        if not composer:
            return 1, {"ok": False, "action": "inject-prompt", "error": "composer AXTextArea not found in window"}
        token = str(composer["element_token"])

    ok_w, write_res, err_w = cua_call(
        "set_value",
        {"pid": pid, "element_token": token, "value": prompt_text, "session": session},
        timeout_s=20.0,
    )
    if not ok_w or write_res.get("effect") in ("not_applied", "refused"):
        return 1, {
            "ok": False,
            "action": "inject-prompt",
            "error": err_w or f"set_value effect={write_res.get('effect')}",
            "hint": write_res.get("hint", ""),
        }

    time.sleep(0.15)
    head_expect = prompt_text[:40].strip()
    head_short = prompt_text[:20].strip()
    tail_expect = prompt_text[-40:].strip()
    ok_v, verify_els, verify_md = _read_elements(
        pid, win_id, session, query=_composer_query(head_short, include_sidebar=False), max_elements=800, timeout_ms=45000, max_depth=13
    )
    if not ok_v:
        return 1, {"ok": False, "action": "inject-prompt", "error": f"post-write verify failed: {verify_md}"}

    composer_after, send_btn = _find_composer_and_send(verify_els)
    observed_val = str((composer_after or {}).get("value") or "")
    verified = bool(
        (
            observed_val
            and (not head_expect or head_expect in observed_val)
            and (not tail_expect or tail_expect in observed_val)
        )
        or (head_short and verify_md and head_short in verify_md)
    )
    eff_low = str(write_res.get("effect") or "").lower()
    write_confirmed = bool(ok_w and eff_low not in ("not_applied", "refused", "failed"))
    if not verified and len(observed_val) < min(len(prompt_text), 16) and not (write_confirmed and send_btn is not None):
        return 1, {
            "ok": False,
            "action": "inject-prompt",
            "error": f"composer readback mismatch after set_value (effect={eff_low or 'none'}, send={send_btn is not None})",
            "expected_chars": len(prompt_text),
            "observed_chars": len(observed_val),
        }

    write_phase_atomic(root, args.id, "pasted")
    return 0, {
        "ok": True,
        "action": "inject-prompt",
        "id": args.id,
        "phase": "pasted",
        "chars": len(prompt_text),
        "composer_element_token": (composer_after or {}).get("element_token"),
        "send_element_token": (send_btn or {}).get("element_token"),
        "send_enabled": send_btn is not None,
    }


def cmd_gates(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    ignore_rc = bool(getattr(args, "ignore_runtime_config", False))
    eff_max_open, _, _ = resolve_effective_max_open(args.max_open, ignore_runtime_config=ignore_rc)
    opts = Options(max_open=eff_max_open, min_idle=args.min_idle, ignore_runtime_config=ignore_rc)
    gates = evaluate_global_gates(opts)
    idle = probe_idle_seconds()
    gates["idle_seconds"] = round(idle, 1)
    gates["idle_ok"] = idle >= opts.min_idle
    gates.pop("open_dirs", None)
    return 0, {"ok": True, "action": "gates", **gates}


def cmd_status(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    ensure_dirs(root)
    ignore_rc = bool(getattr(args, "ignore_runtime_config", False))
    eff_max_open, max_open_src, _ = resolve_effective_max_open(args.max_open, ignore_runtime_config=ignore_rc)
    _, listing = cmd_list(argparse.Namespace(all=False))
    _, gates = cmd_gates(
        argparse.Namespace(
            max_open=eff_max_open,
            min_idle=args.min_idle,
            ignore_runtime_config=ignore_rc,
        )
    )
    plist = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    try:
        launchd_installed: Optional[bool] = plist.exists()
    except OSError:
        launchd_installed = None
    rename_queue: list[dict[str, Any]] = []
    send_queue: list[dict[str, Any]] = []
    delete_queue: list[dict[str, Any]] = []
    dispatch_queue: list[dict[str, Any]] = []
    for state in ("running", "pending", "review"):
        for item in listing["jobs"].get(state, []):
            entry = dict(item, state=state)
            if entry.get("kind") == "rename":
                rename_queue.append(entry)
            elif entry.get("kind") == "send":
                send_queue.append(entry)
            elif entry.get("kind") == "delete":
                delete_queue.append(entry)
            else:
                dispatch_queue.append(entry)
    return 0, {
        "ok": True,
        "action": "status",
        "max_open": eff_max_open,
        "max_open_source": max_open_src,
        "runtime_config": load_runtime_config(),
        "config_file": str(queue_config_path()),
        "counts": listing["counts"],
        "counts_by_kind": listing["counts_by_kind"],
        "rename_queue": rename_queue,
        "send_queue": send_queue,
        "delete_queue": delete_queue,
        "dispatch_queue": dispatch_queue,
        "pending": listing["jobs"].get("pending", []),
        "running": listing["jobs"].get("running", []),
        "review": listing["jobs"].get("review", []),
        "gates": {k: v for k, v in gates.items() if k not in ("ok", "action")},
        "launchd_installed": launchd_installed,
        "state_dir": str(state_dir_path()),
        "root": str(root),
    }


def _sync_ignore_quota_marker_file(enable: Optional[bool]) -> None:
    """Keep ~/.gemini-allow.IGNORE_QUOTA in sync when running against default user state dir."""
    sdir = state_dir_path().resolve()
    real_home = _real_user_home()
    default_dirs = {
        (Path.home() / ".gemini" / "state").resolve(),
        (Path.home() / ".local" / "state" / "gemini-dispatch").resolve(),
        (real_home / ".local" / "state" / "gemini-dispatch").resolve(),
    }
    if sdir not in default_dirs:
        return
    marker = real_home / ".gemini-allow.IGNORE_QUOTA"
    with contextlib.suppress(OSError):
        if enable is True:
            marker.write_text("1\n", encoding="utf-8")
        else:
            marker.unlink(missing_ok=True)


def cmd_config(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    set_max_open = getattr(args, "max_open", None)
    clear_max_open = bool(getattr(args, "clear_max_open", False))
    set_ignore_quota = getattr(args, "ignore_quota", None)
    clear_ignore_quota = bool(getattr(args, "clear_ignore_quota", False))
    set_allow_cua_fb = getattr(args, "allow_cua_fallback", None)
    clear_allow_cua_fb = bool(getattr(args, "clear_allow_cua_fallback", False))
    set_allow_screen_locked = getattr(args, "allow_screen_locked", None)
    clear_allow_screen_locked = bool(getattr(args, "clear_allow_screen_locked", False))
    set_auto_cleanup = getattr(args, "auto_cleanup_terminal", None)
    clear_auto_cleanup = bool(getattr(args, "clear_auto_cleanup_terminal", False))
    set_default_model = getattr(args, "default_model", None)
    clear_default_model = bool(getattr(args, "clear_default_model", False))
    set_default_review_model = getattr(args, "default_review_model", None)
    clear_default_review_model = bool(getattr(args, "clear_default_review_model", False))
    set_relay = getattr(args, "relay", None)
    show_flag = bool(getattr(args, "show", False))
    if set_max_open is not None and clear_max_open:
        return 2, {"ok": False, "action": "config", "error": "cannot combine --max-open and --clear-max-open"}
    if set_ignore_quota is not None and clear_ignore_quota:
        return 2, {"ok": False, "action": "config", "error": "cannot combine --ignore-quota and --clear-ignore-quota"}
    if set_allow_cua_fb is not None and clear_allow_cua_fb:
        return 2, {"ok": False, "action": "config", "error": "cannot combine --allow-cua-fallback and --clear-allow-cua-fallback"}
    if set_allow_screen_locked is not None and clear_allow_screen_locked:
        return 2, {"ok": False, "action": "config", "error": "cannot combine --allow-screen-locked and --clear-allow-screen-locked"}
    if set_auto_cleanup is not None and clear_auto_cleanup:
        return 2, {"ok": False, "action": "config", "error": "cannot combine --auto-cleanup-terminal and --clear-auto-cleanup-terminal"}
    if set_default_model is not None and clear_default_model:
        return 2, {"ok": False, "action": "config", "error": "cannot combine --default-model and --clear-default-model"}
    if set_default_review_model is not None and clear_default_review_model:
        return 2, {"ok": False, "action": "config", "error": "cannot combine --default-review-model and --clear-default-review-model"}
    if set_max_open is not None:
        if isinstance(set_max_open, bool) or int(set_max_open) < 1:
            return 2, {"ok": False, "action": "config", "error": "--max-open must be >= 1"}
    norm_def_model = ""
    if set_default_model is not None:
        try:
            norm_def_model = normalize_gemini_model(set_default_model)
        except ValueError as exc:
            return 2, {"ok": False, "action": "config", "error": str(exc)}
        if not norm_def_model:
            return 2, {"ok": False, "action": "config", "error": "--default-model cannot be empty"}
    norm_def_rev_model = ""
    if set_default_review_model is not None:
        try:
            norm_def_rev_model = normalize_gemini_model(set_default_review_model)
        except ValueError as exc:
            return 2, {"ok": False, "action": "config", "error": str(exc)}
        if not norm_def_rev_model:
            return 2, {"ok": False, "action": "config", "error": "--default-review-model cannot be empty"}

    cfg_path = queue_config_path()
    root = queue_root()
    updated = False
    woke_pending = False
    pending_dir_str = str(root / "pending")

    if (
        set_max_open is not None
        or clear_max_open
        or set_ignore_quota is not None
        or clear_ignore_quota
        or set_allow_cua_fb is not None
        or clear_allow_cua_fb
        or set_allow_screen_locked is not None
        or clear_allow_screen_locked
        or set_auto_cleanup is not None
        or clear_auto_cleanup
        or set_default_model is not None
        or clear_default_model
        or set_default_review_model is not None
        or clear_default_review_model
    ):
        new_iq_bool: Optional[bool] = None
        with queue_lock(root):
            raw = read_json(cfg_path)
            data = dict(raw) if isinstance(raw, dict) else {}
            if set_max_open is not None:
                data["max_open"] = int(set_max_open)
            elif clear_max_open:
                data.pop("max_open", None)
            if set_ignore_quota is not None:
                mode = str(set_ignore_quota).strip().lower()
                if mode == "toggle":
                    cur_en, _ = resolve_effective_ignore_quota()
                    new_iq_bool = not cur_en
                else:
                    new_iq_bool = mode in ("on", "1", "true", "ignore")
                data["ignore_quota"] = new_iq_bool
            elif clear_ignore_quota:
                data.pop("ignore_quota", None)
                new_iq_bool = None
            if set_allow_cua_fb is not None:
                fb_mode = str(set_allow_cua_fb).strip().lower()
                if fb_mode == "toggle":
                    cur_fb = bool(data.get("allow_cua_fallback") is True)
                    data["allow_cua_fallback"] = not cur_fb
                else:
                    data["allow_cua_fallback"] = fb_mode in ("on", "1", "true", "yes")
            elif clear_allow_cua_fb:
                data.pop("allow_cua_fallback", None)
            if set_allow_screen_locked is not None:
                sl_mode = str(set_allow_screen_locked).strip().lower()
                if sl_mode == "toggle":
                    cur_sl, _ = resolve_effective_allow_screen_locked()
                    data["allow_screen_locked"] = not cur_sl
                else:
                    data["allow_screen_locked"] = sl_mode in ("on", "1", "true", "yes")
            elif clear_allow_screen_locked:
                data.pop("allow_screen_locked", None)
            if set_auto_cleanup is not None:
                ac_mode = str(set_auto_cleanup).strip().lower()
                if ac_mode == "toggle":
                    cur_ac = data.get("auto_cleanup_terminal")
                    eff_cur = True if cur_ac is None else bool(cur_ac)
                    data["auto_cleanup_terminal"] = not eff_cur
                else:
                    data["auto_cleanup_terminal"] = ac_mode in ("on", "1", "true", "yes")
            elif clear_auto_cleanup:
                data.pop("auto_cleanup_terminal", None)
            if set_default_model is not None:
                data["default_model"] = norm_def_model
            elif clear_default_model:
                data.pop("default_model", None)
            if set_default_review_model is not None:
                data["default_review_model"] = norm_def_rev_model
            elif clear_default_review_model:
                data.pop("default_review_model", None)
            if data:
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                write_json_atomic(cfg_path, data)
            elif cfg_path.exists():
                with contextlib.suppress(OSError):
                    cfg_path.unlink()
        if set_ignore_quota is not None:
            _sync_ignore_quota_marker_file(new_iq_bool)
            if new_iq_bool and tracker is not None:
                with contextlib.suppress(Exception), _with_tracker_state_dir():
                    tracker.clear_quota_state()
        elif clear_ignore_quota:
            _sync_ignore_quota_marker_file(None)
        pending_dir_str = wake_pending_dir(root)
        updated = True
        woke_pending = True
        log(f"QUEUE config updated file={cfg_path} data={load_runtime_config()}")

    relay_state = _set_global_relay_switch(set_relay if set_relay is not None else "status")
    if set_relay is not None:
        updated = True
        log(f"QUEUE relay switch updated mode={set_relay} enabled={relay_state['relay_enabled']}")

    cfg = load_runtime_config()
    eff_max_open, max_open_src, _ = resolve_effective_max_open(DEFAULT_MAX_OPEN, ignore_runtime_config=False)
    eff_ignore_quota, ignore_quota_src = resolve_effective_ignore_quota(ignore_runtime_config=False)
    eff_allow_cua_fb, allow_cua_fb_src = resolve_effective_allow_cua_fallback(ignore_runtime_config=False)
    eff_allow_locked, allow_locked_src = resolve_effective_allow_screen_locked(ignore_runtime_config=False)
    eff_auto_cleanup, auto_cleanup_src = resolve_effective_auto_cleanup_terminal(cli_flag=True, ignore_runtime_config=False)
    return 0, {
        "ok": True,
        "action": "config",
        "show": bool(show_flag or not updated),
        "updated": updated,
        "woke_pending": woke_pending,
        "pending_dir": pending_dir_str,
        "config_file": str(cfg_path),
        "exists": cfg_path.exists(),
        "config": cfg,
        "max_open": cfg.get("max_open"),
        "effective_max_open": eff_max_open,
        "max_open_source": max_open_src,
        "default_max_open": DEFAULT_MAX_OPEN,
        "ignore_quota": cfg.get("ignore_quota"),
        "effective_ignore_quota": eff_ignore_quota,
        "ignore_quota_source": ignore_quota_src,
        "allow_cua_fallback": cfg.get("allow_cua_fallback"),
        "effective_allow_cua_fallback": eff_allow_cua_fb,
        "allow_cua_fallback_source": allow_cua_fb_src,
        "allow_screen_locked": cfg.get("allow_screen_locked"),
        "effective_allow_screen_locked": eff_allow_locked,
        "allow_screen_locked_source": allow_locked_src,
        "auto_cleanup_terminal": cfg.get("auto_cleanup_terminal"),
        "effective_auto_cleanup_terminal": eff_auto_cleanup,
        "auto_cleanup_terminal_source": auto_cleanup_src,
        "default_model": cfg.get("default_model"),
        "default_review_model": cfg.get("default_review_model"),
        "gemini_allow_supports_window_ids": gemini_allow_supports_window_ids(),
        "relay": relay_state,
    }


def cmd_relay_switch(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    mode = str(getattr(args, "mode", "status") or "status").strip().lower()
    relay_state = _set_global_relay_switch(mode)
    if mode != "status":
        log(f"QUEUE relay-switch mode={mode} enabled={relay_state['relay_enabled']}")
    return 0, {
        "ok": True,
        "action": "relay-switch",
        **relay_state,
    }


# --------------------------------------------------------------------------- executors (native `cua` & `agy`)


def _required_folders(job: dict[str, Any]) -> list[str]:
    dirs: list[str] = []
    home_str = norm_dir(str(_real_user_home()))
    raw_target = norm_dir(str(job["dir"]))
    target_str = raw_target if Path(raw_target).is_dir() else (resolve_execution_mount_dir(job) or raw_target)
    if job.get("needs_home"):
        dirs.append(home_str)
        if not target_str.startswith(home_str + os.sep) and target_str != home_str:
            dirs.append(target_str)
    else:
        dirs.append(target_str)
    for extra in job.get("extra_dirs") or []:
        nd = norm_dir(str(extra))
        if not nd:
            continue
        if not Path(nd).is_dir() and nd != target_str:
            continue
        if nd not in dirs and not any(_is_under_root(nd, existing) for existing in dirs):
            dirs.append(nd)
    return dirs


def _is_under_home(folder_path: str) -> bool:
    home_str = norm_dir(str(_real_user_home()))
    target_str = norm_dir(folder_path)
    return target_str == home_str or target_str.startswith(home_str + os.sep)


def _is_sidebar_el(el: dict[str, Any]) -> bool:
    return _el_ident(el).startswith("sidebar.")



def _is_ignore_quota_enabled() -> bool:
    return resolve_effective_ignore_quota()[0]


def _parse_active_model_from_cua_label(label: str) -> str:
    raw = str(label or "").strip()
    if not raw:
        return ""
    stripped = re.sub(r"(?:[,，\s]+)?(?:choose\s+model|选择模型|選擇模型)\s*$", "", raw, flags=re.IGNORECASE).strip()
    low = stripped.lower()
    for m in ("neon", "carbon", "helium", "hydrogen"):
        if low == m or low.startswith(m + " ") or low.startswith(m + ",") or low.startswith(m + "，") or low.startswith(m + "("):
            return m
    if low == "auto" or low.startswith("auto ") or stripped.startswith("自动") or stripped.startswith("自動"):
        return "auto"
    return ""


def _ensure_requested_model_cua(
    pid: int,
    win_id: int,
    session: str,
    requested_model: str,
    els: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]], str]:
    """Switch Gemini.app's Choose model picker to requested_model (neon|carbon|helium|hydrogen|auto) via CUA."""
    target = normalize_gemini_model(requested_model)
    if not target:
        return True, els, "no_model_requested"

    is_live_cua = getattr(cua_call, "__name__", "") == "cua_call"

    def _find_model_btn(items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        for e in items:
            if _is_sidebar_el(e) or _el_role(e) not in FOLDER_BTN_ROLES:
                continue
            ident = _el_ident(e)
            lbl = _el_label(e)
            low = lbl.lower()
            if (ident == "tab_stop_model_selector" or "choose model" in low or "选择模型" in lbl or "選擇模型" in lbl) and e.get("element_token"):
                return e
        return None

    model_btn = _find_model_btn(els)
    if model_btn is None:
        ok_m, m_els, _ = _read_elements(
            pid, win_id, session, query="tab_stop_model_selector|Choose model|选择模型|選擇模型", max_elements=160, timeout_ms=30000, max_depth=13
        )
        if ok_m and m_els:
            model_btn = _find_model_btn(m_els)
    if model_btn is None:
        return False, els, "choose_model_button_not_found"

    cur_lbl = _el_label(model_btn)
    if _parse_active_model_from_cua_label(cur_lbl) == target:
        return True, els, f"already_{target}:{cur_lbl}"

    _trace_step("model_switch_click_picker", requested_model=target, current_model_btn=cur_lbl)

    before_wids: set[int] = set()
    have_before_wids = False
    ok_bw, bw_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=5.0)
    if ok_bw and isinstance(bw_data, dict) and isinstance(bw_data.get("windows"), list):
        have_before_wids = True
        for bw in bw_data["windows"]:
            if isinstance(bw, dict) and bw.get("window_id") is not None:
                with contextlib.suppress(TypeError, ValueError):
                    before_wids.add(int(bw["window_id"]))

    match_terms = ("auto", "自动", "自動") if target == "auto" else (target,)

    def _pick_model_item(items: list[dict[str, Any]], btn_tok: str) -> tuple[Optional[dict[str, Any]], bool]:
        for pref_roles in (
            ("menuitem", "axmenuitem", "button", "axbutton", "radio", "axradiobutton", "checkbox", "axcheckbox"),
            ("row", "axrow", "cell", "axcell", "group", "axgroup", "statictext", "axstatictext"),
        ):
            for e in items:
                if _is_sidebar_el(e) or str(e.get("element_token") or "") == btn_tok:
                    continue
                role = _el_role(e)
                if role not in pref_roles and "menuitem" not in role:
                    continue
                raw_txt = f"{_el_label(e)} {e.get('value') or ''}".strip()
                low_txt = raw_txt.lower()
                if "choose model" in low_txt or "选择模型" in raw_txt or "選擇模型" in raw_txt or "atomic number" in low_txt:
                    continue
                if any(term in low_txt or term in raw_txt for term in match_terms) and e.get("element_token"):
                    other_models = [m for m in ("neon", "carbon", "helium", "hydrogen") if m != target and m in low_txt]
                    if other_models:
                        continue
                    is_already = (
                        f"using {target}" in low_txt
                        or f"正在使用“{target}”" in low_txt
                        or (target == "auto" and ("auto mode active" in low_txt or "已启用自动模式" in raw_txt))
                    )
                    quota_hit = (not is_already) and (
                        bool(MODEL_QUOTA_HINT_RE.search(raw_txt)) or (e.get("enabled") is False)
                    )
                    return e, quota_hit
        return None, False

    def _find_list_view_btn(items: list[dict[str, Any]], btn_tok: str) -> Optional[dict[str, Any]]:
        for e in items:
            if _is_sidebar_el(e) or str(e.get("element_token") or "") == btn_tok or not e.get("element_token"):
                continue
            blob = f"{_el_label(e)} {e.get('help') or ''} {e.get('AXHelp') or ''}".lower()
            if any(k in blob for k in ("list view", "standard model list", "列表视图", "列表檢視")):
                return e
        return None

    def _find_periodic_tile(items: list[dict[str, Any]], btn_tok: str) -> tuple[Optional[dict[str, Any]], bool]:
        if target == "auto":
            return None, False
        for e in items:
            if _is_sidebar_el(e) or str(e.get("element_token") or "") == btn_tok or not e.get("element_token"):
                continue
            raw_txt = f"{_el_label(e)} {e.get('value') or ''}".strip()
            low_txt = raw_txt.lower()
            if "atomic number" not in low_txt and "原子序数" not in raw_txt:
                continue
            if target in low_txt and not any(m != target and m in low_txt for m in ("neon", "carbon", "helium", "hydrogen")):
                quota_hit = bool(MODEL_QUOTA_HINT_RE.search(raw_txt)) or (e.get("enabled") is False)
                return e, quota_hit
        return None, False

    def _scan_model_popup_once(btn_tok: str) -> tuple[Optional[dict[str, Any]], bool, int, Optional[dict[str, Any]], Optional[dict[str, Any]], list[list[Any]]]:
        seen_popups: list[list[Any]] = []
        list_btn_hit: Optional[dict[str, Any]] = None
        list_btn_wid = win_id
        tile_hit: Optional[dict[str, Any]] = None
        tile_quota = False
        tile_wid = win_id

        ok_lw, lw_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=5.0)
        if ok_lw and isinstance(lw_data, dict) and isinstance(lw_data.get("windows"), list):
            for w in lw_data["windows"]:
                if not isinstance(w, dict) or w.get("window_id") is None or w.get("is_on_screen") is False:
                    continue
                cwid = int(w["window_id"])
                if cwid == win_id:
                    continue
                try:
                    clayer = int(w.get("layer") or 0)
                except (TypeError, ValueError):
                    clayer = 0
                ctitle = str(w.get("title") or "").strip()
                is_new_popup = have_before_wids and cwid not in before_wids
                if (clayer == 0 and not is_new_popup) or ctitle in ("Open", "打开", "Choose", "选择") or w.get("identifier") == "open-panel":
                    continue
                ok_pw, pw_els, _ = _read_elements(pid, cwid, session, max_elements=220, timeout_ms=700, max_depth=12)
                seen_popups.append([cwid, clayer, len(pw_els) if ok_pw and pw_els else 0])
                if ok_pw and pw_els:
                    cand, qhit = _pick_model_item(pw_els, btn_tok)
                    if cand is not None:
                        return cand, qhit, cwid, None, None, seen_popups
                    if list_btn_hit is None:
                        lb = _find_list_view_btn(pw_els, btn_tok)
                        if lb is not None:
                            list_btn_hit, list_btn_wid = lb, cwid
                    if tile_hit is None:
                        th, tq = _find_periodic_tile(pw_els, btn_tok)
                        if th is not None:
                            tile_hit, tile_quota, tile_wid = th, tq, cwid

        q_base = "Auto|自动|自動" if target == "auto" else f"{target.capitalize()}|{target}"
        q_str = f"{q_base}|List view|列表视图|Switch to|Use |Using |atomic number"
        ok_in, in_els, _ = _read_elements(pid, win_id, session, query=q_str, max_elements=260, timeout_ms=1200, max_depth=14)
        if ok_in and in_els:
            cand_in, qhit_in = _pick_model_item(in_els, btn_tok)
            if cand_in is not None:
                return cand_in, qhit_in, win_id, None, None, seen_popups
            if list_btn_hit is None:
                lb_in = _find_list_view_btn(in_els, btn_tok)
                if lb_in is not None:
                    list_btn_hit, list_btn_wid = lb_in, win_id
            if tile_hit is None:
                th_in, tq_in = _find_periodic_tile(in_els, btn_tok)
                if th_in is not None:
                    tile_hit, tile_quota, tile_wid = th_in, tq_in, win_id

        if list_btn_hit is not None:
            return None, False, list_btn_wid, list_btn_hit, tile_hit, seen_popups
        return None, tile_quota, tile_wid, None, tile_hit, seen_popups

    def _run_picker_attempt(active_btn: dict[str, Any]) -> tuple[Optional[dict[str, Any]], bool, int, list[list[Any]], bool]:
        btn_tok = str(active_btn["element_token"])
        cua_call(
            "click",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": btn_tok, "session": session},
            timeout_s=8.0,
        )
        seen_popups: list[list[Any]] = []
        list_btn_hit: Optional[dict[str, Any]] = None
        list_btn_wid = win_id
        tile_hit: Optional[dict[str, Any]] = None
        tile_quota = False
        tile_wid = win_id

        for poll_i in range(4):
            time.sleep(0.25 if poll_i == 0 else 0.22)
            cand, qhit, cwid, lb, th, popups = _scan_model_popup_once(btn_tok)
            seen_popups = popups
            if cand is not None:
                return cand, qhit, cwid, seen_popups, False
            if lb is not None:
                list_btn_hit, list_btn_wid = lb, cwid
            if th is not None:
                tile_hit, tile_quota, tile_wid = th, qhit, cwid
            if list_btn_hit is not None or tile_hit is not None:
                break

        if list_btn_hit is not None:
            cua_call(
                "click",
                {"target": {"kind": "window", "pid": pid, "window_id": list_btn_wid}, "element_token": str(list_btn_hit["element_token"]), "session": session},
                timeout_s=8.0,
            )
            time.sleep(0.25)
            cand, qhit, cwid, _, _, popups = _scan_model_popup_once(btn_tok)
            seen_popups = popups or seen_popups
            if cand is not None:
                return cand, qhit, cwid, seen_popups, False

        if tile_hit is not None:
            if tile_quota:
                return tile_hit, True, tile_wid, seen_popups, False
            cua_call(
                "click",
                {"target": {"kind": "window", "pid": pid, "window_id": tile_wid}, "element_token": str(tile_hit["element_token"]), "session": session},
                timeout_s=8.0,
            )
            time.sleep(0.25)
            ok_chk, chk_els, _ = _read_elements(
                pid, win_id, session, query="tab_stop_model_selector|Choose model|选择模型|選擇模型", max_elements=160, timeout_ms=3000, max_depth=13
            )
            if ok_chk and chk_els:
                chk_btn = _find_model_btn(chk_els)
                if chk_btn and _parse_active_model_from_cua_label(_el_label(chk_btn)) == target:
                    return None, False, win_id, seen_popups, True
            cand, qhit, cwid, _, _, popups = _scan_model_popup_once(btn_tok)
            seen_popups = popups or seen_popups
            if cand is not None:
                return cand, qhit, cwid, seen_popups, False

        return None, False, win_id, seen_popups, False

    prev_front_pid: Optional[int] = None
    brought_front = False
    try:
        picked_item, picked_quota, target_wid, seen_popups, already_switched = _run_picker_attempt(model_btn)
        if not already_switched and picked_item is None and is_live_cua:
            cua_call("press_key", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session}, timeout_s=4.0)
            ok_apps, apps_data, _ = cua_call("list_apps", {"session": session}, timeout_s=4.0)
            if ok_apps and isinstance(apps_data, dict):
                for a in apps_data.get("apps") or []:
                    if isinstance(a, dict) and (a.get("active") or a.get("frontmost")):
                        if a.get("bundle_id") != GEMINI_BUNDLE_ID and isinstance(a.get("pid"), int):
                            prev_front_pid = int(a["pid"])
                        break
            cua_call("bring_to_front", {"pid": pid, "window_id": win_id, "session": session}, timeout_s=5.0)
            brought_front = True
            time.sleep(0.18)
            ok_rfm, rfm_els, _ = _read_elements(
                pid, win_id, session, query="tab_stop_model_selector|Choose model|选择模型|選擇模型", max_elements=160, timeout_ms=5000, max_depth=13
            )
            rfm_btn = _find_model_btn(rfm_els) if (ok_rfm and rfm_els) else None
            if rfm_btn is not None:
                model_btn = rfm_btn
                if _parse_active_model_from_cua_label(_el_label(model_btn)) == target:
                    already_switched = True
            if not already_switched:
                picked_item, picked_quota, target_wid, seen_popups, already_switched = _run_picker_attempt(model_btn)

        if already_switched:
            cua_call("press_key", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session}, timeout_s=4.0)
            ok_rf, rf_els, _ = _read_elements(pid, win_id, session, query=_composer_query(include_sidebar=False), max_elements=800, timeout_ms=45000, max_depth=13)
            _trace_step("model_switch_done", requested_model=target, ok_click=True, err="", target_wid=win_id, item_label=f"periodic:{target}")
            return True, (rf_els if ok_rf and rf_els else els), "switched"

        if picked_item is None:
            _trace_step("model_switch_not_found", requested_model=target, observed_popups=seen_popups, retried_fg=brought_front)
            cua_call("press_key", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session}, timeout_s=4.0)
            return False, els, f"{target}_item_not_found"

        if picked_quota:
            cua_call("press_key", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session}, timeout_s=4.0)
            return False, els, f"quota_exhausted:model {target} usage limit reached"

        ok_mc, _, err_mc = cua_call(
            "click",
            {"target": {"kind": "window", "pid": pid, "window_id": target_wid}, "element_token": str(picked_item["element_token"]), "session": session},
            timeout_s=8.0,
        )
        time.sleep(0.28)
        ok_rf, rf_els, _ = _read_elements(pid, win_id, session, query=_composer_query(include_sidebar=False), max_elements=800, timeout_ms=45000, max_depth=13)
        _trace_step("model_switch_done", requested_model=target, ok_click=ok_mc, err=err_mc, target_wid=target_wid, item_label=_el_label(picked_item))
        return bool(ok_mc), (rf_els if ok_rf and rf_els else els), ("switched" if ok_mc else f"click_failed:{err_mc}")
    finally:
        if brought_front and prev_front_pid and prev_front_pid != pid:
            with contextlib.suppress(Exception):
                cua_call("bring_to_front", {"pid": prev_front_pid, "session": session}, timeout_s=4.0)


def _ensure_hydrogen_model_cua(
    pid: int,
    win_id: int,
    session: str,
    els: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]], str]:
    """When Carbon/Pro quota is exhausted and ignore_quota is enabled, switch Choose model picker to Hydrogen."""
    return _ensure_requested_model_cua(pid, win_id, session, "hydrogen", els)

def _find_quota_banner(els: list[dict[str, Any]], md: str = "") -> str:
    for el in els:
        txt = f"{_el_label(el)} {el.get('value') or ''}"
        if QUOTA_BANNER_RE.search(txt):
            return txt.strip()[:160]
    if md:
        m = QUOTA_BANNER_RE.search(md)
        if m:
            return m.group(0)[:160]
    return ""


FOLDER_BTN_ROLES = ("button", "axbutton", "menubutton", "axmenubutton", "popupbutton", "axpopupbutton")
FOLDER_COUNT_CHIP_RE = re.compile(r"^\d+\s*(folders?|个文件夹)$", re.IGNORECASE)


def _is_already_in_task_mode(task_toggle: Optional[dict[str, Any]]) -> bool:
    """Return True when chat-input-mode-assign tooltip/value indicates Task mode is already active."""
    if not isinstance(task_toggle, dict):
        return False
    blob = " ".join(
        str(task_toggle.get(k) or "")
        for k in ("value", "help", "description", "AXHelp", "AXDescription")
    ).lower()
    return any(tok in blob for tok in ("switch to chat", "切换到对话", "切换回对话"))


def _menu_item_matches_folder(label: str, folder_path: str, home_path: str) -> bool:
    raw = (label or "").strip()
    if not raw or not folder_path:
        return False
    target = norm_dir(folder_path)
    target_parent = norm_dir(str(Path(target).parent))
    home = norm_dir(home_path) if home_path else norm_dir(str(Path.home()))
    basename = Path(target).name

    def _expand_path(p: str) -> str:
        p_clean = p.strip().strip("\"'()[]<>,;")
        if p_clean == "~":
            return home
        if p_clean.startswith("~/"):
            return os.path.normpath(os.path.join(home, p_clean[2:]))
        return os.path.normpath(p_clean)

    def _matches_ellipsized(pat: str, cand: str) -> bool:
        p_clean = pat.strip().strip("\"'()[]<>,;")
        if len(p_clean) > 1 and p_clean.endswith("/"):
            p_clean = p_clean[:-1]
        tok = "…" if "…" in p_clean else ("..." if "..." in p_clean else "")
        if not tok or not cand:
            return False
        parts = p_clean.split(tok)
        if len(parts) < 2:
            return False
        home_clean = home.rstrip("/") if len(home) > 1 else home
        if parts[0] == "~":
            parts[0] = home_clean
        elif parts[0].startswith("~/"):
            parts[0] = home_clean + "/" + parts[0][2:]
        if not any(parts):
            return False
        idx = 0
        if parts[0]:
            if not cand.startswith(parts[0]):
                return False
            idx = len(parts[0])
        for mid in parts[1:-1]:
            if not mid:
                continue
            hit = cand.find(mid, idx)
            if hit < 0:
                return False
            idx = hit + len(mid)
        if parts[-1] and not cand[idx:].endswith(parts[-1]):
            return False
        return True

    if "/" in raw:
        path_re = re.compile(r"(?<![A-Za-z0-9_])(?:~/[^\s—–|,;()\"']+|~(?=$|\s|[—–|,;()\"'])|/[^\s—–|,;()\"']+)")
        candidates: list[str] = []
        for seg in re.split(r"\s+[—–-]\s+|\n|\|", raw):
            s = seg.strip()
            if s == "~" or s.startswith("~/") or s.startswith("/"):
                candidates.append(s)
        for m in path_re.finditer(raw):
            tok = m.group(0)
            if tok not in candidates:
                candidates.append(tok)

        remainder = path_re.sub(" ", raw)
        name_segs: list[str] = []
        for part in re.split(r"\s+[—–-]\s+|\s+|\||\n", remainder):
            p = part.strip(" ,;:\"'()[]✓✔☑")
            if p and p not in ("—", "–", "-") and not re.match(r"^\+\d+$", p) and p not in name_segs:
                name_segs.append(p)

        has_matching_name = bool(basename and basename in name_segs) or (
            target == home and any(nm in ("~", "Home") for nm in name_segs)
        )

        for cand in candidates:
            if "…" in cand or "..." in cand:
                if (has_matching_name and _matches_ellipsized(cand, target_parent)) or _matches_ellipsized(cand, target):
                    return True
                continue
            exp = _expand_path(cand)
            if exp == target:
                return True
            exp_last = Path(exp).name
            for nm in name_segs:
                if nm and nm != exp_last and "/" not in nm and nm != "~":
                    if os.path.normpath(os.path.join(exp, nm)) == target:
                        return True
        return False

    if re.search(r"(?:^|\s|[—–-])~(?:$|\s|\+\d*)", raw):
        # Handle "dirname — ~" or "dirname ~" (~/dirname) without mistaking it for ~ itself
        rem = re.sub(r"(?:^|\s|[—–-])~(?:$|\s|\+\d*)", " ", raw).strip()
        nm_clean_list: list[str] = []
        for nm in re.split(r"\s+[—–-]\s+|\s+|\||\n", rem):
            nm_clean = nm.strip(" ,;:\"'()[]✓✔☑")
            if not nm_clean or nm_clean in ("—", "–", "-") or re.match(r"^\+\d+$", nm_clean):
                continue
            nm_clean_list.append(nm_clean)
        for nm_clean in nm_clean_list:
            if "/" not in nm_clean and nm_clean not in (Path(home).name, "Home", "~"):
                if os.path.normpath(os.path.join(home, nm_clean)) == target:
                    return True
        if target == home:
            return not nm_clean_list or all(nm in (Path(home).name, "Home", "~") for nm in nm_clean_list)
        return False

    clean = raw.strip()
    if basename and (clean == basename or clean.startswith(f"{basename} +")):
        return True
    if target == home and (clean in ("~", "Home") or clean.startswith("~ +") or clean.startswith("Home +")):
        return True
    return False


_EXCLUDED_REMOVE_FOLDER_TARGETS_LOW = {
    "attachment", "attachments",
    "all", "all folders",
    "connected folder", "connected folder?",
    "access", "this chat", "conversation",
    "skill", "skills", "filter",
    "附件", "全部", "所有", "所有文件夹",
    "关联的文件夹", "連結的資料夾",
    "技能", "对话", "對話",
}


def _unwrap_folder_chip_quotes(raw: str) -> str:
    s = (raw or "").strip()
    pairs = (("“", "”"), ('"', '"'), ("'", "'"), ("「", "」"), ("『", "』"))
    changed = True
    while changed and len(s) >= 2:
        changed = False
        for lq, rq in pairs:
            if s.startswith(lq) and s.endswith(rq):
                s = s[len(lq) : -len(rq)].strip()
                changed = True
                break
    return s


def _el_effective_folder_label(el: dict[str, Any]) -> str:
    lbl = _el_label(el).strip()
    if lbl and lbl not in ("0", "1", "true", "false", "True", "False", "✓", "✔", "☑"):
        return lbl
    raw_children = el.get("children")
    if isinstance(raw_children, list):
        parts: list[str] = []
        for ch in raw_children[:12]:
            ct = (_el_label(ch) if isinstance(ch, dict) else str(ch or "")).strip()
            if ct and ct not in ("0", "1", "true", "false", "True", "False", "✓", "✔", "☑") and ct not in parts:
                parts.append(ct)
        if parts:
            return " ".join(parts)
    return lbl


def _extract_removed_connected_folder_target(el: dict[str, Any]) -> Optional[str]:
    if not isinstance(el, dict) or _is_sidebar_el(el):
        return None
    ident_low = _el_ident(el).strip().lower()
    if ident_low and (
        ident_low.startswith("sidebar.")
        or "usermessage" in ident_low
        or "attachment" in ident_low
        or "skill" in ident_low
        or ident_low == "settings_search_field"
    ):
        return None
    attrs = _el_attrs(el)
    lbl = _el_effective_folder_label(el)
    help_s = str(el.get("help") or el.get("AXHelp") or attrs.get("AXHelp") or "").strip()
    desc_s = str(el.get("description") or el.get("AXDescription") or attrs.get("AXDescription") or "").strip()
    if (lbl == "移除" or help_s == "移除") and "选择" in help_s:
        return "*"
    for cand in (lbl, desc_s, help_s):
        if not cand:
            continue
        low = cand.lower()
        if low in ("remove", "移除", "remove this selection") or cand in ("移除此选择", "移除此選擇"):
            return "*"
        if any(q in cand for q in ("?", "？", "吗", "嗎")):
            continue
        if low.startswith("remove "):
            target = _unwrap_folder_chip_quotes(cand[len("remove ") :])
            t_low = target.lower()
            if (
                target
                and t_low not in _EXCLUDED_REMOVE_FOLDER_TARGETS_LOW
                and not t_low.startswith("attachment ")
                and not t_low.startswith("access to ")
            ):
                return target
        for zh_pref in ("移除 ", "移除"):
            if cand.startswith(zh_pref) and len(cand) > len(zh_pref):
                target = _unwrap_folder_chip_quotes(cand[len(zh_pref) :])
                t_low = target.lower()
                if (
                    target
                    and target not in ("此选择", "此選擇")
                    and t_low not in _EXCLUDED_REMOVE_FOLDER_TARGETS_LOW
                    and not target.startswith("对“")
                    and not target.startswith("對「")
                ):
                    return target
    return None


def _is_remove_connected_folder_button(el: dict[str, Any]) -> bool:
    return _extract_removed_connected_folder_target(el) is not None


def _is_all_files_and_folders_chip_el(el: dict[str, Any]) -> bool:
    if not isinstance(el, dict) or _is_sidebar_el(el):
        return False
    role = _el_role(el)
    if role not in (*FOLDER_BTN_ROLES, "statictext", "axstatictext", "group", "axgroup"):
        return False
    lbl = _el_effective_folder_label(el)
    if lbl and ALL_FILES_AND_FOLDERS_CHIP_RE.match(lbl):
        return True
    removed_target = _extract_removed_connected_folder_target(el)
    if removed_target and removed_target != "*" and ALL_FILES_AND_FOLDERS_CHIP_RE.match(removed_target):
        return True
    return False


def _folder_chip_attached(els: list[dict[str, Any]], folder_path: str) -> bool:
    if any(_is_all_files_and_folders_chip_el(el) for el in els):
        return True
    home_str = str(Path.home())
    target = norm_dir(folder_path)
    home = norm_dir(home_str)
    under_home = _is_under_home(folder_path)
    for el in els:
        if _is_sidebar_el(el) or _el_role(el) not in (*FOLDER_BTN_ROLES, "statictext", "axstatictext"):
            continue
        removed_target = _extract_removed_connected_folder_target(el)
        if removed_target and removed_target != "*":
            if _menu_item_matches_folder(removed_target, folder_path, home_str):
                return True
            if under_home and target != home and _menu_item_matches_folder(removed_target, home_str, home_str):
                return True
            continue
        if _el_role(el) not in FOLDER_BTN_ROLES:
            continue
        label = _el_effective_folder_label(el)
        if not label or ADD_FOLDER_RE.search(label) or NEW_CHAT_RE.search(label):
            continue
        lbl_low = label.lower()
        if "@" in label or "google account" in lbl_low or "账号" in label:
            continue
        if _menu_item_matches_folder(label, folder_path, home_str):
            return True
        if under_home and target != home and _menu_item_matches_folder(label, home_str, home_str):
            return True
    return False


def _find_folder_menu_button(els: list[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], bool]:
    """Return (button_el, is_exact_folders_button)."""
    for e in els:
        if _is_sidebar_el(e) or _el_role(e) not in FOLDER_BTN_ROLES:
            continue
        if _is_remove_connected_folder_button(e):
            continue
        if FOLDERS_BTN_RE.match(_el_effective_folder_label(e)):
            return e, True
    home_str = str(Path.home())
    for e in els:
        if _is_sidebar_el(e) or _el_role(e) not in FOLDER_BTN_ROLES:
            continue
        if _is_remove_connected_folder_button(e):
            continue
        label = _el_effective_folder_label(e)
        lbl_low = label.lower()
        ident = _el_ident(e).lower()
        if ADD_FOLDER_RE.search(label) or NEW_CHAT_RE.search(label):
            continue
        if (
            "@" in label
            or "account and settings" in lbl_low
            or "google account" in lbl_low
            or "账号" in label
            or "temporary chat" in lbl_low
            or "临时对话" in label
            or "what's on your mind" in lbl_low
            or "what’s on your mind" in lbl_low
        ):
            continue
        if (
            _is_all_files_and_folders_chip_el(e)
            or _menu_item_matches_folder(label, home_str, home_str)
            or CHIP_COUNT_RE.search(label)
            or FOLDER_COUNT_CHIP_RE.match(label)
            or label in ("~", "Home")
            or ("folder" in ident)
        ):
            return e, False
    # Structural composer toolbar fallback: when another folder (e.g. 'gemini-allow') is already
    # attached, its chip button sits directly between 'Attach' and 'Share screen' / 'Choose model'.
    attach_idx: Optional[int] = None
    for idx, e in enumerate(els):
        if _is_sidebar_el(e) or _el_role(e) not in FOLDER_BTN_ROLES:
            continue
        lbl = _el_effective_folder_label(e).lower()
        if lbl in ("attach", "添加", "附加"):
            attach_idx = idx
            break
    if attach_idx is not None:
        for e in els[attach_idx + 1 :]:
            if _is_sidebar_el(e) or _el_role(e) not in FOLDER_BTN_ROLES:
                continue
            lbl = _el_effective_folder_label(e)
            lbl_low = lbl.lower()
            ident = _el_ident(e).lower()
            if (
                "share screen" in lbl_low
                or "共享屏幕" in lbl_low
                or "choose model" in lbl_low
                or "选择模型" in lbl_low
                or "選擇模型" in lbl_low
                or "new model" in lbl_low
                or "新模型" in lbl_low
                or "loading models" in lbl_low
                or "正在加载模型" in lbl_low
                or "neon" in lbl_low
                or "hydrogen" in lbl_low
                or "carbon" in lbl_low
                or "oxygen" in lbl_low
                or lbl_low == "auto" or lbl_low.startswith("auto ") or lbl_low.startswith("auto,") or lbl.startswith("自动") or lbl.startswith("自動")
                or lbl_low in ("pro", "flash", "2.5 pro", "2.5 flash", "chat", "task")
                or lbl in ("问问", "分配任务")
                or "microphone" in lbl_low
                or "麦克风" in lbl_low
                or ident in ("send_button", "chat-input-mode-assign", "chat-input-mode-ask", "tab_stop_model_selector")
                or SEND_LABEL_RE.match(lbl)
            ):
                break
            if not lbl or lbl_low in ("clear", "清除") or _is_remove_connected_folder_button(e) or ADD_FOLDER_RE.search(lbl):
                continue
            return e, False
    return None, False


def _attached_folder_chip_count(els: list[dict[str, Any]]) -> int:
    """Return how many folders are currently shown on the composer folder chip button (0 if 'Folders')."""
    named_removes: list[str] = []
    saw_all_files = False
    for e in els:
        if _is_sidebar_el(e):
            continue
        if _is_all_files_and_folders_chip_el(e):
            saw_all_files = True
        if _el_role(e) not in FOLDER_BTN_ROLES:
            continue
        rem_target = _extract_removed_connected_folder_target(e)
        if rem_target is not None:
            named_removes.append(rem_target)
            continue
        lbl = _el_effective_folder_label(e)
        if FOLDERS_BTN_RE.match(lbl):
            return 0
        m_cnt = re.match(r"^(\d+)\s*(?:folders?|个文件夹|個資料夾)$", lbl, re.IGNORECASE)
        if m_cnt:
            return int(m_cnt.group(1))
        if not ADD_FOLDER_RE.search(lbl) and not NEW_CHAT_RE.search(lbl):
            m_plus = re.search(r"\+(\d+)\b", lbl)
            if m_plus:
                return 1 + int(m_plus.group(1))
    if named_removes:
        return len(named_removes)
    if saw_all_files:
        return 1
    btn, is_exact = _find_folder_menu_button(els)
    if btn is not None:
        return 0 if is_exact else 1
    return 0


def _format_observed_buttons(els: list[dict[str, Any]], limit: int = 16) -> str:
    items: list[str] = []
    for e in els:
        if _is_sidebar_el(e) or _el_role(e) not in FOLDER_BTN_ROLES:
            continue
        lbl = _el_label(e) or _el_ident(e) or "<unnamed>"
        items.append(f"{lbl}(enabled={e.get('enabled')})")
    if not items:
        return "none"
    return ", ".join(items[-limit:])


def _attach_one_folder_cua(
    pid: int,
    win_id: int,
    folder_path: str,
    session: str,
    *,
    pre_els: Optional[list[dict[str, Any]]] = None,
    focus_state: Optional[dict[str, Any]] = None,
) -> tuple[bool, str]:
    _is_live_cua_attach = getattr(cua_call, "__name__", "") == "cua_call"
    _local_prev_front_pid: Optional[int] = None
    _local_brought_front = False

    def _modal_activated() -> bool:
        return bool(focus_state.get("brought_front")) if isinstance(focus_state, dict) else _local_brought_front

    def _activate_gemini_for_modal(
        *,
        prefer_open_panel: bool = False,
        target_open_pid: Optional[int] = None,
        target_open_wid: Optional[int] = None,
    ) -> Optional[int]:
        nonlocal _local_prev_front_pid, _local_brought_front
        already = _modal_activated()
        if not already:
            ok_apps, apps_data, _ = cua_call("list_apps", {"session": session}, timeout_s=4.0)
            if ok_apps:
                for app in apps_data.get("apps") or []:
                    if isinstance(app, dict) and (app.get("active") or app.get("frontmost")):
                        if app.get("bundle_id") != GEMINI_BUNDLE_ID and isinstance(app.get("pid"), int):
                            _local_prev_front_pid = int(app["pid"])
                        break
            if isinstance(focus_state, dict):
                if focus_state.get("prev_front_pid") is None and _local_prev_front_pid is not None:
                    focus_state["prev_front_pid"] = _local_prev_front_pid
                focus_state["brought_front"] = True
            _local_brought_front = True
        if prefer_open_panel and target_open_pid and target_open_wid:
            ok_btf, _, _ = cua_call(
                "bring_to_front",
                {"pid": int(target_open_pid), "window_id": int(target_open_wid), "session": session},
                timeout_s=5.0,
            )
            if not ok_btf:
                cua_call("bring_to_front", {"pid": pid, "window_id": win_id, "session": session}, timeout_s=5.0)
        else:
            ok_btf, _, _ = cua_call("bring_to_front", {"pid": pid, "window_id": win_id, "session": session}, timeout_s=5.0)
            if not ok_btf:
                cua_call("bring_to_front", {"pid": pid, "session": session}, timeout_s=5.0)
        if not already:
            time.sleep(0.15 if _is_live_cua_attach else 0.12)
        return focus_state.get("prev_front_pid") if isinstance(focus_state, dict) else _local_prev_front_pid

    basename = Path(folder_path).name
    comp_q = _composer_query(basename, include_sidebar=False)
    if pre_els:
        ok, els, md = True, list(pre_els), ""
    else:
        ok, els, md = _read_elements(pid, win_id, session, query=comp_q, max_elements=900, timeout_ms=45000, max_depth=13)
    if not ok:
        return False, f"cannot read composer before folder attach: {md}"

    banner = "" if _is_ignore_quota_enabled() else _find_quota_banner(els, md)
    if banner:
        return False, f"quota_exhausted:{banner}"

    # Check if chip already attached (including home chip like 'lincoln' / 'lincoln +10' for ~ or ~/...)
    if _folder_chip_attached(els, folder_path):
        return True, ""

    folder_btn, is_exact = _find_folder_menu_button(els)
    if folder_btn is None and pre_els:
        # pre_els may have been truncated; re-read composer directly with a generous 15s timeout
        ok_f, els_f, md_f = _read_elements(pid, win_id, session, query=comp_q, max_elements=900, timeout_ms=45000, max_depth=13)
        if ok_f and els_f:
            if _folder_chip_attached(els_f, folder_path):
                return True, ""
            folder_btn, is_exact = _find_folder_menu_button(els_f)
            els, md = els_f, md_f

    if folder_btn is None:
        # Unfiltered fallback read in case the attached folder chip label was excluded by comp_q
        ok_u, els_u, md_u = _read_elements(pid, win_id, session, max_elements=1400, timeout_ms=45000, max_depth=13)
        if ok_u and els_u:
            banner_u = "" if _is_ignore_quota_enabled() else _find_quota_banner(els_u, md_u)
            if banner_u:
                return False, f"quota_exhausted:{banner_u}"
            if _folder_chip_attached(els_u, folder_path):
                return True, ""
            folder_btn, is_exact = _find_folder_menu_button(els_u)
            if folder_btn is not None or len(els_u) >= len(els):
                els, md = els_u, md_u

    if folder_btn is None:
        # Retry switching to Task mode once ONLY if not already in Task mode
        task_toggle = next(
            (e for e in els if _el_ident(e) == "chat-input-mode-assign" or TASK_MODE_RE.match(_el_label(e))),
            None,
        )
        if task_toggle and task_toggle.get("element_token") and not _is_already_in_task_mode(task_toggle):
            _click_or_press_cua(pid, win_id, str(task_toggle["element_token"]), session, timeout_s=10.0)
            time.sleep(0.25)
            ok2, els2, md2 = _read_elements(pid, win_id, session, query=comp_q, max_elements=1000, timeout_ms=45000, max_depth=13)
            if ok2 and els2:
                els, md = els2, md2
                banner = "" if _is_ignore_quota_enabled() else _find_quota_banner(els, md)
                if banner:
                    return False, f"quota_exhausted:{banner}"
                if _folder_chip_attached(els, folder_path):
                    return True, ""
                folder_btn, is_exact = _find_folder_menu_button(els)

    if folder_btn is None:
        ok_lw_nf, lw_nf, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=8.0)
        with contextlib.suppress(Exception):
            write_json_atomic(
                state_dir_path() / "debug-no-folders.json",
                {
                    "t": time.time(),
                    "comp_q": comp_q,
                    "els_count": len(els),
                    "els": els[-40:],
                    "md": md[-1600:],
                    "windows": lw_nf.get("windows") if ok_lw_nf else [],
                },
            )
        observed = _format_observed_buttons(els)
        tail_els = [
            f"{_el_role(e)}:{_el_label(e)!r}[id={_el_ident(e)} val={str(e.get('value') or '')[:30]!r}]"
            for e in els[-15:]
            if not _is_sidebar_el(e)
        ]
        extra = f"; tail={tail_els}" if tail_els else f"; els={len(els)} md={md[:160]!r}"
        return False, f"folders_button_not_found; buttons={observed}{extra}"

    if folder_btn.get("enabled") is False:
        if is_exact:
            return False, "quota_or_folders_disabled"
        banner = _find_quota_banner(els, md)
        if banner:
            return False, f"quota_exhausted:{banner}"
        return False, f"folder_trigger_disabled({_el_label(folder_btn)}); buttons={_format_observed_buttons(els)}"

    if not folder_btn.get("element_token"):
        return False, f"folder_button_missing_token; buttons={_format_observed_buttons(els)}"

    def _find_open_panel() -> Optional[dict[str, Any]]:
        ok_lw, lw_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
        hit = next(
            (
                w
                for w in (lw_data.get("windows") or [])
                if isinstance(w, dict)
                and int(w.get("pid") or pid) == pid
                and (str(w.get("title") or "") in ("Open", "打开") or w.get("identifier") == "open-panel")
            ),
            None,
        )
        if hit:
            return hit
        ok_lwa, lwa_data, _ = cua_call("list_windows", {"session": session}, timeout_s=6.0)
        all_wins = [w for w in (lwa_data.get("windows") or []) if isinstance(w, dict)]
        host_hit = next(
            (
                w
                for w in all_wins
                if int(w.get("pid") or 0) == pid
                and (str(w.get("title") or "") in ("Open", "打开") or w.get("identifier") == "open-panel")
            ),
            None,
        )
        if host_hit:
            return host_hit
        # Never match another unrelated app's Open dialog (e.g. Finder/Xcode/Chrome); only accept XPC OpenAndSavePanelService
        return next(
            (
                w
                for w in all_wins
                if (
                    "openandsavepanel" in re.sub(r"\s+", "", f"{w.get('app_name') or ''} {w.get('bundle_id') or ''} {w.get('owner_name') or ''}".lower())
                    or "面板服务" in f"{w.get('app_name') or ''} {w.get('owner_name') or ''}"
                    or (w.get("identifier") == "open-panel" and not (w.get("app_name") or w.get("bundle_id") or w.get("owner_name")))
                )
                and w.get("is_on_screen") is not False
            ),
            None,
        )

    _ACTIVE_LAST_UI.update({"pid": pid, "window_id": win_id, "session": session})
    # Dismiss any lingering NSOpenPanel ('Open' / '打开') from a previous attempt BEFORE clicking Folders
    stale_open = _find_open_panel()
    if stale_open is not None and stale_open.get("window_id") is not None:
        stale_pid = int(stale_open.get("pid") or pid)
        stale_wid = int(stale_open["window_id"])
        ok_esc_stale, _, _ = cua_call(
            "press_key",
            {
                "target": {"kind": "window", "pid": stale_pid, "window_id": stale_wid},
                "key": "escape",
                "session": session,
            },
            timeout_s=5.0,
        )
        time.sleep(0.15)
        if not ok_esc_stale or _find_open_panel() is not None:
            ok_fg_esc, _, _ = _cua_call_with_optional_fg(
                "press_key",
                {
                    "target": {"kind": "window", "pid": stale_pid, "window_id": stale_wid},
                    "key": "escape",
                    "session": session,
                },
                prefer_fg=True,
                timeout_s=5.0,
            )
            if not ok_fg_esc and stale_wid != win_id:
                _cua_call_with_optional_fg(
                    "press_key",
                    {
                        "target": {"kind": "window", "pid": pid, "window_id": win_id},
                        "key": "escape",
                        "session": session,
                    },
                    prefer_fg=True,
                    timeout_s=5.0,
                )
            time.sleep(0.15)
        time.sleep(0.35)
        _trace_step(
            "dismissed_stale_open_panel",
            stale_pid=stale_pid,
            stale_wid=stale_wid,
            title=stale_open.get("title"),
        )
        # Re-read composer after sheet teardown so folder_btn token is fresh and unblocked.
        ok_post_stale, els_post_stale, _ = _read_elements(
            pid, win_id, session, query=comp_q, max_elements=900, timeout_ms=45000, max_depth=13
        )
        if ok_post_stale and els_post_stale:
            if _folder_chip_attached(els_post_stale, folder_path):
                return True, ""
            fb_fresh, _ = _find_folder_menu_button(els_post_stale)
            if fb_fresh and fb_fresh.get("element_token"):
                els = els_post_stale
                folder_btn = fb_fresh

    before_chip_count = _attached_folder_chip_count(els)
    _trace_step(
        "folder_attach_start",
        folder_path=folder_path,
        win_id=win_id,
        before_chip_count=before_chip_count,
        folder_btn=_el_label(folder_btn),
        buttons_before=_format_observed_buttons(els),
    )
    def _click_allow_sheet_early() -> bool:
        _, a_els, _ = _read_elements(pid, win_id, session, query=ALLOW_SHEET_QUERY, max_elements=150, timeout_ms=1100, max_depth=14)
        a_btn = _pick_allow_permission_button(a_els, allow_folder_verbs=True)
        if a_btn is None:
            _, a_els_all, _ = _read_elements(pid, win_id, session, max_elements=300, timeout_ms=1200, max_depth=14)
            a_btn = _pick_allow_permission_button(a_els_all, allow_folder_verbs=True)
        if a_btn is None:
            return False
        _click_or_press_cua(pid, win_id, str(a_btn["element_token"]), session, timeout_s=8.0)
        _trace_step("clicked_blocking_allow_sheet", win_id=win_id, label=(_el_label(a_btn).strip() or _el_ident(a_btn)))
        time.sleep(0.25)
        return True

    ok_ck, _, ck_err = _click_or_press_cua(
        pid, win_id, str(folder_btn["element_token"]), session, timeout_s=10.0
    )
    ck_err_low = (ck_err or "").lower()
    if not ok_ck and any(k in ck_err_low for k in ("attached sheet", "stale_element_token", "app_unresponsive")):
        if "attached sheet" in ck_err_low:
            _click_allow_sheet_early()
        if "app_unresponsive" in ck_err_low:
            time.sleep(0.45)
        ok_rf_s, els_rf_s, _ = _read_elements(pid, win_id, session, query=comp_q, max_elements=800, timeout_ms=45000, max_depth=13)
        if not ok_rf_s or not els_rf_s:
            ok_rf_s, els_rf_s, _ = _read_elements(pid, win_id, session, max_elements=1200, timeout_ms=45000, max_depth=14)
        if ok_rf_s and els_rf_s:
            if _folder_chip_attached(els_rf_s, folder_path):
                return True, ""
            fb_retry, _ = _find_folder_menu_button(els_rf_s)
            if fb_retry and fb_retry.get("element_token"):
                folder_btn = fb_retry
                ok_ck, _, ck_err = _click_or_press_cua(
                    pid, win_id, str(folder_btn["element_token"]), session, timeout_s=10.0
                )
    time.sleep(0.2)
    home_norm = norm_dir(str(Path.home()))
    target_norm = norm_dir(folder_path)
    home_terms = "|~|Home|主目录" if target_norm == home_norm else ""
    basename_q = _cua_query_term(basename)
    menu_q = (
        "AXMenu|AXMenuItem|Search folders|搜索文件夹|搜尋資料夾|"
        f"Add new folder|添加新文件夹|新增資料夾|Add folder|添加文件夹|performAction|{basename_q}{home_terms}"
    )

    def _item_matches_target_folder(item: dict[str, Any], home_str: str) -> bool:
        for cand_lbl in (_el_label(item), _el_effective_folder_label(item)):
            if cand_lbl and _menu_item_matches_folder(cand_lbl, folder_path, home_str):
                return True
        raw_val = str(item.get("value") or "").strip()
        if raw_val and raw_val not in ("0", "1", "true", "false", "True", "False") and _menu_item_matches_folder(raw_val, folder_path, home_str):
            return True
        return False

    def _find_folder_menu_search_field(items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        for e in items:
            if _is_sidebar_el(e) or not e.get("element_token"):
                continue
            role = _el_role(e)
            if role not in ("textfield", "axtextfield", "searchfield", "axsearchfield"):
                continue
            ident = _el_ident(e)
            if ident == "settings_search_field":
                continue
            attrs = _el_attrs(e)
            ph = str(
                e.get("placeholder")
                or e.get("placeholder_value")
                or e.get("AXPlaceholderValue")
                or attrs.get("AXPlaceholderValue")
                or ""
            )
            desc = str(e.get("description") or e.get("help") or attrs.get("AXDescription") or "")
            blob = f"{ident} {_el_label(e)} {desc} {ph}".lower()
            if any(tok in blob for tok in ("search folders", "search folder", "搜索文件夹", "搜尋資料夾")):
                return e
        return None

    def _find_menu_targets(items: list[dict[str, Any]], *, is_popup_win: bool = False) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        interactive_roles = ("menuitem", "axmenuitem", "checkbox", "axcheckbox", "button", "axbutton", "radiobutton", "axradiobutton")
        fallback_roles = ("row", "axrow", "cell", "axcell", "group", "axgroup", "statictext", "axstatictext")
        folder_btn_tok = str(folder_btn.get("element_token") or "")
        home_str = str(Path.home())

        def _is_menubar_el(e: dict[str, Any]) -> bool:
            r = _el_role(e)
            return r in ("menubar", "axmenubar", "menubaritem", "axmenubaritem")

        def _is_add_item_el(e: dict[str, Any]) -> bool:
            if _is_menubar_el(e):
                return False
            if _el_ident(e) == "performAction":
                return True
            eff = _el_effective_folder_label(e)
            low = eff.lower()
            if any(ex in low for ex in ("connect all folders", "关联所有文件夹", "連結所有資料夾", "all files & folders", "所有文件和文件夹", "所有檔案和資料夾")):
                return False
            return bool(ADD_FOLDER_RE.search(eff))

        def _match_recent(roles: tuple[str, ...]) -> Optional[dict[str, Any]]:
            return next(
                (
                    e
                    for e in items
                    if not _is_menubar_el(e)
                    and (
                        "menuitem" in _el_role(e)
                        or (
                            _el_role(e) in roles
                            and not _is_sidebar_el(e)
                            and str(e.get("element_token") or "") != folder_btn_tok
                        )
                    )
                    and _item_matches_target_folder(e, home_str)
                    and not _is_add_item_el(e)
                    and e.get("element_token")
                ),
                None,
            )

        # Two-pass priority: interactive controls first; fallback to ClosureMenuItemView containers/statictext in popup
        r_item = _match_recent(interactive_roles)
        if r_item is None and is_popup_win:
            r_item = _match_recent(fallback_roles)
        a_item = next(
            (
                e
                for e in items
                if _is_add_item_el(e) and e.get("element_token")
            ),
            None,
        )
        return r_item, a_item

    def _is_menu_item_checked(item: dict[str, Any]) -> bool:
        if item.get("selected") is True:
            return True
        val = str(item.get("value") or "").strip()
        if val in ("1", "true", "True", "✓", "✔", "☑"):
            return True
        lbl = f"{_el_label(item)} {_el_effective_folder_label(item)}"
        if "✓" in lbl or "✔" in lbl or "☑" in lbl:
            return True
        raw_children = item.get("children")
        if isinstance(raw_children, list):
            for ch in raw_children[:12]:
                ct = (_el_label(ch) if isinstance(ch, dict) else str(ch or "")).strip()
                if "✓" in ct or "✔" in ct or "☑" in ct:
                    return True
        return False

    target_menu_wid = win_id
    popup_win: Optional[dict[str, Any]] = None
    main_win_cached: Optional[dict[str, Any]] = None
    popup_debug: list[dict[str, Any]] = []
    menu_els: list[dict[str, Any]] = []
    menu_md = ""
    recent_item: Optional[dict[str, Any]] = None
    add_item: Optional[dict[str, Any]] = None
    did_search_filter = False

    def _read_menu_scope(scope_wid: Optional[int]) -> tuple[bool, list[dict[str, Any]], str]:
        if scope_wid is not None and scope_wid != win_id:
            return _read_elements(pid, scope_wid, session, max_elements=600, timeout_ms=1200, max_depth=16)
        if scope_wid == win_id:
            return _read_elements(pid, win_id, session, query=menu_q, max_elements=600, timeout_ms=15000, max_depth=15)
        return _read_elements(pid, None, session, query=menu_q, max_elements=600, timeout_ms=15000, max_depth=15)

    def _try_filter_connected_folder_menu(cur_items: list[dict[str, Any]], menu_wid: Optional[int]) -> None:
        nonlocal recent_item, add_item, menu_els, menu_md, target_menu_wid, did_search_filter
        if did_search_filter or recent_item is not None or not basename:
            return
        sf = _find_folder_menu_search_field(cur_items)
        if sf is None or not sf.get("element_token"):
            return
        did_search_filter = True
        ok_sf, _, _ = cua_call(
            "set_value",
            {"pid": pid, "element_token": str(sf["element_token"]), "value": basename, "session": session},
            timeout_s=4.0,
        )
        if not ok_sf:
            return
        time.sleep(0.15)
        ok_flt, flt_els, flt_md = _read_menu_scope(menu_wid)
        if ok_flt and flt_els:
            r_flt, a_flt = _find_menu_targets(flt_els, is_popup_win=True)
            if r_flt is not None:
                recent_item = r_flt
                if a_flt is not None:
                    add_item = a_flt
                menu_els, menu_md = flt_els, flt_md
                if menu_wid is not None:
                    target_menu_wid = menu_wid
                _trace_step("folders_search_filter_hit", query=basename, label=_el_effective_folder_label(r_flt))
                return
            if a_flt is not None:
                add_item = a_flt
                if menu_wid is not None:
                    target_menu_wid = menu_wid
                return
        sf_clear = _find_folder_menu_search_field(flt_els if (ok_flt and flt_els) else cur_items) or sf
        if sf_clear and sf_clear.get("element_token"):
            cua_call(
                "set_value",
                {"pid": pid, "element_token": str(sf_clear["element_token"]), "value": "", "session": session},
                timeout_s=4.0,
            )
            time.sleep(0.12)
            ok_rst, rst_els, rst_md = _read_menu_scope(menu_wid)
            if ok_rst and rst_els:
                r_rst, a_rst = _find_menu_targets(rst_els, is_popup_win=True)
                if r_rst is not None:
                    recent_item = r_rst
                if a_rst is not None:
                    add_item = a_rst
                menu_els, menu_md = rst_els, rst_md
                if menu_wid is not None:
                    target_menu_wid = menu_wid

    def _scan_open_folders_menu() -> tuple[bool, str]:
        nonlocal target_menu_wid, popup_win, main_win_cached, menu_els, menu_md, recent_item, add_item
        ok_lw_m, lw_m, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=5.0)
        if ok_lw_m and isinstance(lw_m.get("windows"), list):
            for w in lw_m["windows"]:
                if not isinstance(w, dict) or w.get("window_id") is None:
                    continue
                cand_wid = int(w["window_id"])
                if cand_wid == win_id:
                    main_win_cached = w
                    continue
                if w.get("is_on_screen") is False:
                    continue
                try:
                    cand_layer = int(w.get("layer") or 0)
                except (TypeError, ValueError):
                    cand_layer = 0
                cand_title = str(w.get("title") or "").strip()
                # Strictly skip normal layer==0 windows and lingering NSOpenPanel ('Open' / '打开') windows
                # so Finder sidebar AXCells (e.g. 'lincoln') are NEVER mistaken for a Folders popup menu item.
                if cand_layer == 0 or cand_title in ("Open", "打开") or w.get("identifier") == "open-panel":
                    continue
                b = _win_rect_dict(w)
                is_layer101 = cand_layer == 101 and float(b.get("width") or 0) >= 200 and float(b.get("height") or 0) >= 100
                if popup_win is None and is_layer101:
                    popup_win = w
                ok_pw, pw_els, pw_md = _read_elements(pid, cand_wid, session, max_elements=600, timeout_ms=1100, max_depth=14)
                if not pw_els and is_layer101:
                    time.sleep(0.15)
                    ok_pw, pw_els, pw_md = _read_elements(pid, cand_wid, session, max_elements=600, timeout_ms=1200, max_depth=18)
                popup_debug.append(
                    {
                        "window_id": cand_wid,
                        "layer": w.get("layer"),
                        "bounds": b,
                        "ok": ok_pw,
                        "els_count": len(pw_els),
                        "md": pw_md[:1200],
                    }
                )
                if ok_pw and pw_els:
                    r_pw, a_pw = _find_menu_targets(pw_els, is_popup_win=True)
                    has_sf_pw = _find_folder_menu_search_field(pw_els) is not None
                    if r_pw or a_pw or has_sf_pw:
                        recent_item, add_item = r_pw, a_pw
                        menu_els, menu_md = pw_els, pw_md
                        target_menu_wid = cand_wid
                        if recent_item is None and has_sf_pw:
                            _try_filter_connected_folder_menu(pw_els, cand_wid)
                        if recent_item or add_item:
                            break

        if not recent_item and not add_item:
            ok_m, menu_els, menu_md = _read_elements(
                pid, win_id, session, query=menu_q, max_elements=600, timeout_ms=30000, max_depth=15
            )
            if not ok_m and popup_win is None:
                return False, menu_md
            if ok_m and menu_els:
                has_sf_win = _find_folder_menu_search_field(menu_els) is not None
                has_open_popover = (popup_win is not None) or has_sf_win or any(
                    _el_ident(e) == "performAction" or ADD_FOLDER_RE.search(_el_effective_folder_label(e)) for e in menu_els
                )
                recent_item, add_item = _find_menu_targets(menu_els, is_popup_win=has_open_popover)
                if recent_item is None and has_sf_win:
                    _try_filter_connected_folder_menu(menu_els, win_id)
                if recent_item or add_item:
                    target_menu_wid = win_id

        if not recent_item and not add_item:
            ok_app, app_els, app_md = _read_elements(pid, None, session, query=menu_q, max_elements=600, timeout_ms=30000, max_depth=15)
            if ok_app and app_els:
                recent_item, add_item = _find_menu_targets(app_els, is_popup_win=True)
                if recent_item is None and _find_folder_menu_search_field(app_els) is not None:
                    _try_filter_connected_folder_menu(app_els, None)
                if recent_item or add_item:
                    menu_els, menu_md = app_els, app_md
        return True, ""

    ok_scan_m, scan_err_m = _scan_open_folders_menu()
    # Two-phase menu wakeup (mirrors native-ax openFolderMenu): if cold/post-sheet window absorbed the first
    # background click without opening the Folders menu, activate Gemini.app on live cua and click Folders once more.
    if _is_live_cua_attach and not recent_item and not add_item and popup_win is None and _find_open_panel() is None:
        _activate_gemini_for_modal()
        ok_rf_m, els_rf_m, _ = _read_elements(pid, win_id, session, query=comp_q, max_elements=800, timeout_ms=45000, max_depth=13)
        if ok_rf_m and els_rf_m:
            if _folder_chip_attached(els_rf_m, folder_path):
                return True, ""
            fb_m2, _ = _find_folder_menu_button(els_rf_m)
            if fb_m2 and fb_m2.get("element_token"):
                folder_btn = fb_m2
        ok_ck, _, ck_err = _click_or_press_cua(
            pid, win_id, str(folder_btn["element_token"]), session, timeout_s=10.0
        )
        time.sleep(0.25)
        ok_scan_m, scan_err_m = _scan_open_folders_menu()

    if not ok_scan_m and not recent_item and not add_item and popup_win is None:
        _trace_step("folders_menu_read_failed", win_id=win_id, err=scan_err_m[:160])
        return False, "cannot read Folders menu"

    _trace_step(
        "folders_popup_inspected",
        target_menu_wid=target_menu_wid,
        popup_wid=(popup_win or {}).get("window_id"),
        menu_els_count=len(menu_els),
        recent_label=_el_label(recent_item) if recent_item else "",
        recent_role=_el_role(recent_item) if recent_item else "",
        add_label=_el_label(add_item) if add_item else "",
        popup_windows=[(p.get("window_id"), p.get("layer"), p.get("els_count")) for p in popup_debug],
    )

    def _click_allow_if_present() -> None:
        _, allow_els, _ = _read_elements(pid, win_id, session, query=ALLOW_SHEET_QUERY, max_elements=150, timeout_ms=1100, max_depth=14)
        allow_btn = _pick_allow_permission_button(allow_els, allow_folder_verbs=True)
        if allow_btn is None:
            _, allow_els_all, _ = _read_elements(pid, win_id, session, max_elements=300, timeout_ms=1200, max_depth=14)
            allow_btn = _pick_allow_permission_button(allow_els_all, allow_folder_verbs=True)
        if allow_btn:
            btn_lbl = _el_label(allow_btn).strip() or _el_ident(allow_btn)
            alert_texts: list[str] = []
            if btn_lbl in ("OK", "好", "确定"):
                _, al_els, _ = _read_elements(pid, win_id, session, max_elements=120, timeout_ms=600, max_depth=12)
                alert_texts = [_el_label(x)[:120] for x in al_els if "statictext" in _el_role(x) and _el_label(x)][:5]
            _click_or_press_cua(pid, win_id, str(allow_btn["element_token"]), session, timeout_s=8.0)
            _trace_step("clicked_folder_allow", win_id=win_id, label=btn_lbl, alert_texts=alert_texts)
            time.sleep(0.18)

    def _chip_matches_or_collapsed(items: list[dict[str, Any]], cnt: int) -> bool:
        if _folder_chip_attached(items, folder_path):
            return True
        # Only collapsed multi-folder badges ('2 folders' / 'N 个文件夹', cnt >= 2) hide individual names;
        # when cnt == 1, Gemini always displays the single folder's name, so require _folder_chip_attached.
        return bool(cnt >= 2 and cnt > before_chip_count)

    def _inspect_chip_state() -> tuple[bool, int]:
        ok_v, v_els, _ = _read_elements(pid, win_id, session, query=comp_q, max_elements=800, timeout_ms=45000, max_depth=13)
        if ok_v and v_els:
            cnt = _attached_folder_chip_count(v_els)
            if _chip_matches_or_collapsed(v_els, cnt):
                return True, cnt
            if any(FOLDERS_BTN_RE.match(_el_label(e)) for e in v_els if not _is_sidebar_el(e)):
                return False, 0
        ok_v2, v_els2, _ = _read_elements(pid, win_id, session, max_elements=1400, timeout_ms=45000, max_depth=14)
        if ok_v2 and v_els2:
            cnt2 = _attached_folder_chip_count(v_els2)
            if _chip_matches_or_collapsed(v_els2, cnt2):
                return True, cnt2
            return False, cnt2
        return False, 0

    def _verify_folder_chip_attached() -> bool:
        attached, _ = _inspect_chip_state()
        return attached

    def _reopen_folders_if_closed() -> Optional[dict[str, Any]]:
        ok_lwr, lwr, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
        for w in (lwr.get("windows") or []) if ok_lwr else []:
            if (
                isinstance(w, dict)
                and int(w.get("layer") or 0) == 101
                and w.get("is_on_screen") is not False
                and str(w.get("title") or "").strip() not in ("Open", "打开")
            ):
                return w
        ok_r, r_els, _ = _read_elements(pid, win_id, session, query=comp_q, max_elements=800, timeout_ms=45000, max_depth=13)
        if not ok_r:
            return None
        fb, _ = _find_folder_menu_button(r_els)
        if not fb or not fb.get("element_token"):
            return None
        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(fb["element_token"]),
                "session": session,
            },
            timeout_s=10.0,
        )
        time.sleep(0.2)
        ok_lwr2, lwr2, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
        for w in (lwr2.get("windows") or []) if ok_lwr2 else []:
            if (
                isinstance(w, dict)
                and int(w.get("layer") or 0) == 101
                and w.get("is_on_screen") is not False
                and str(w.get("title") or "").strip() not in ("Open", "打开")
            ):
                return w
        return None

    if recent_item and recent_item.get("element_token"):
        if _is_menu_item_checked(recent_item):
            cua_call(
                "press_key",
                {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
                timeout_s=5.0,
            )
            _trace_step("recent_item_already_checked", label=_el_label(recent_item))
            return True, ""
        _click_or_press_cua(
            pid, target_menu_wid, str(recent_item["element_token"]), session, timeout_s=10.0
        )
        time.sleep(0.2)
        _click_allow_if_present()
        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        time.sleep(0.12)
        attached_ok, after_cnt = _inspect_chip_state()
        _trace_step(
            "recent_item_clicked",
            target_menu_wid=target_menu_wid,
            label=_el_label(recent_item),
            role=_el_role(recent_item),
            attached_ok=attached_ok,
            after_cnt=after_cnt,
        )
        if attached_ok:
            return True, ""
        # Toggle-off trap: folder WAS already attached inside collapsed '2 folders' / 'N 个文件夹' chip,
        # and clicking recent_item toggled it OFF (after_cnt < before_chip_count). Toggle it right back ON!
        if before_chip_count > 0 and after_cnt < before_chip_count:
            reopened_tog = _reopen_folders_if_closed()
            tog_wid = int(reopened_tog["window_id"]) if reopened_tog is not None else win_id
            r_tog: Optional[dict[str, Any]] = None
            if reopened_tog is not None:
                ok_rt, rt_els, _ = _read_elements(pid, tog_wid, session, max_elements=250, timeout_ms=1000, max_depth=18)
                if ok_rt and rt_els:
                    r_tog = _find_menu_targets(rt_els, is_popup_win=True)[0]
            if r_tog is None:
                tog_wid = win_id
                ok_rt, rt_els, _ = _read_elements(pid, win_id, session, query=menu_q, max_elements=400, timeout_ms=30000, max_depth=15)
                if ok_rt and rt_els:
                    has_open_tog = (reopened_tog is not None) or any(
                        _el_ident(e) == "performAction" or ADD_FOLDER_RE.search(_el_label(e)) for e in rt_els
                    )
                    r_tog = _find_menu_targets(rt_els, is_popup_win=has_open_tog)[0]
            if r_tog and r_tog.get("element_token"):
                _click_or_press_cua(pid, tog_wid, str(r_tog["element_token"]), session, timeout_s=10.0)
                time.sleep(0.2)
                _click_allow_if_present()
                cua_call(
                    "press_key",
                    {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
                    timeout_s=5.0,
                )
                time.sleep(0.12)
                attached_restored, restored_cnt = _inspect_chip_state()
                _trace_step("recent_item_toggled_back", attached_restored=attached_restored, restored_cnt=restored_cnt)
                if attached_restored or (restored_cnt >= 2 and restored_cnt >= before_chip_count):
                    return True, ""
        # recent_item click did not attach the folder chip; reopen Folders popup and fall through to NSOpenPanel
        need_reopen_folders_menu = True
    else:
        need_reopen_folders_menu = False

    pop_click_ok, pop_click_err = True, ""
    debug_trace: dict[str, Any] = {}

    def _open_nsopenpanel_from_folders_menu(*, reopen_menu: bool = False) -> Optional[dict[str, Any]]:
        """Open NSOpenPanel from the Folders menu via either add_item AX token OR layer-101 popup_win relative coordinates."""
        nonlocal add_item, popup_win, target_menu_wid, main_win_cached, pop_click_ok, pop_click_err, debug_trace
        # On live macOS, ensure Gemini.app (win_id) is ALREADY frontmost BEFORE spawning NSRemoteOpenPanel
        # so XPC OpenAndSavePanelService inherits first-responder keyboard focus on Folder #1, #2, #3+.
        if _is_live_cua_attach and not _modal_activated():
            _activate_gemini_for_modal()
            reopen_menu = True

        reopened_pop_local: Optional[dict[str, Any]] = None
        if reopen_menu:
            add_item = None
            reopened_pop_local = _reopen_folders_if_closed()
            if reopened_pop_local is not None:
                popup_win = reopened_pop_local
                target_menu_wid = int(reopened_pop_local["window_id"])
                ok_rp, rp_els, _ = _read_elements(pid, target_menu_wid, session, max_elements=250, timeout_ms=1200, max_depth=18)
                if ok_rp and rp_els:
                    _, add_item = _find_menu_targets(rp_els, is_popup_win=True)
            if add_item is None:
                ok_rm, rm_els, _ = _read_elements(pid, win_id, session, query=menu_q, max_elements=400, timeout_ms=30000, max_depth=15)
                if ok_rm and rm_els:
                    has_open_rm = (reopened_pop_local is not None) or any(
                        _el_ident(e) == "performAction" or ADD_FOLDER_RE.search(_el_label(e)) for e in rm_els
                    )
                    _, add_item = _find_menu_targets(rm_els, is_popup_win=has_open_rm)
                    if add_item is not None:
                        target_menu_wid = win_id
            if add_item is None and reopened_pop_local is None:
                ok_ra, ra_els, _ = _read_elements(pid, None, session, query=menu_q, max_elements=400, timeout_ms=30000, max_depth=15)
                if ok_ra and ra_els:
                    _, add_item = _find_menu_targets(ra_els, is_popup_win=True)

        found_open: Optional[dict[str, Any]] = None
        if add_item and add_item.get("element_token"):
            pop_click_ok, _, pop_click_err = _click_or_press_cua(
                pid, target_menu_wid, str(add_item["element_token"]), session, timeout_s=10.0
            )
            for wait_p in (0.25, 0.35):
                time.sleep(wait_p)
                found_open = _find_open_panel()
                if found_open:
                    return found_open

        if popup_win is not None:
            # Click "+ Add new folder..." in the open layer-101 Folders popup via main window relative coordinates.
            # (`popup_bg` on layer-101 is always refused with off_space_or_ax_unresolved; `main_bg` succeeds directly.)
            strategies = (
                ("main_bg", 95.0),
                ("main_bg", 52.0),
                ("main_bg", 26.0),
                ("main_fg", 95.0),
                ("main_fg", 52.0),
                ("main_fg", 26.0),
            )
            if main_win_cached is None:
                ok_lwm3, lwm3, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
                main_win_cached = next(
                    (w for w in ((lwm3.get("windows") or []) if ok_lwm3 else []) if isinstance(w, dict) and int(w.get("window_id") or -1) == win_id),
                    None,
                )
            mb = _win_rect_dict(main_win_cached)
            mw = float(mb.get("width") or 1553)
            mh = float(mb.get("height") or 1323)
            for attempt_idx, (mode, bottom_inset) in enumerate(strategies):
                if attempt_idx == 0 and (not reopen_menu or reopened_pop_local is not None):
                    cur_pop = popup_win
                else:
                    cur_pop = _reopen_folders_if_closed()
                if cur_pop is None:
                    debug_trace[f"try_{attempt_idx}_{mode}"] = {"reopen_failed": True}
                    break
                popup_win = cur_pop
                cur_pop_wid = int(cur_pop["window_id"])
                pb = _win_rect_dict(cur_pop)
                pw = float(pb.get("width") or 505)
                ph = float(pb.get("height") or 692)
                ok_pss, pss_data, _ = cua_call(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": win_id,
                        "include_screenshot": True,
                        "include_accessibility_tree": False,
                        "session": session,
                    },
                    timeout_s=8.0,
                )
                img_w = float((pss_data or {}).get("screenshot_width") or mw)
                img_h = float((pss_data or {}).get("screenshot_height") or mh)
                rel_x = (float(pb.get("x") or 0) - float(mb.get("x") or 0)) + pw * 0.5
                rel_y = min(mh - 8.0, (float(pb.get("y") or 0) - float(mb.get("y") or 0)) + max(20.0, ph - bottom_inset))
                tx = int(round(rel_x * (img_w / mw))) if mw > 0 else int(round(rel_x))
                ty = int(round(rel_y * (img_h / mh))) if mh > 0 else int(round(rel_y))
                click_payload: dict[str, Any] = {
                    "target": {"kind": "window", "pid": pid, "window_id": win_id},
                    "x": tx,
                    "y": ty,
                    "session": session,
                }
                pop_click_ok, _, pop_click_err = _cua_call_with_optional_fg(
                    "click", click_payload, prefer_fg=(mode == "main_fg"), timeout_s=8.0
                )
                debug_trace[f"try_{attempt_idx}_{mode}"] = {
                    "inset": bottom_inset,
                    "pop_wid": cur_pop_wid,
                    "txy": [tx, ty],
                    "pss_ok": ok_pss,
                    "ok": pop_click_ok,
                    "err": pop_click_err[:120],
                }
                for wait_p in (0.25, 0.35):
                    time.sleep(wait_p)
                    found_open = _find_open_panel()
                    if found_open:
                        break
                if found_open:
                    break
            if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
                with contextlib.suppress(Exception):
                    write_json_atomic(state_dir_path() / "debug-folders-meta.json", {"t": time.time(), **debug_trace})
            return found_open

        return None

    # Fallback: Add new folder... -> NSOpenPanel (either via AX token or layer-101 Folders popup strategies)
    if not need_reopen_folders_menu and not (add_item and add_item.get("element_token")) and popup_win is None:
        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        non_sb = [
            ln for ln in (menu_md or "").splitlines()
            if "sidebar.conversation." not in ln and "AXRow [" not in ln
        ]
        if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
            with contextlib.suppress(Exception):
                write_json_atomic(
                    state_dir_path() / "debug-folder-menu.json",
                    {
                        "t": time.time(),
                        "folder_btn": {"label": _el_label(folder_btn), "ident": _el_ident(folder_btn), "token": folder_btn.get("element_token")},
                        "click_ok": ok_ck,
                        "click_err": ck_err,
                        "popup_debug": popup_debug,
                        "menu_els_count": len(menu_els),
                        "non_sidebar_lines": non_sb[-80:],
                    },
                )
        return (
            False,
            f"folder {basename!r} not in recent menu and Add new folder item missing (btn={_el_label(folder_btn)!r}, ck_ok={ok_ck}, ck_err={ck_err[:60]!r}, menu_cnt={len(menu_els)}, popups={len(popup_debug)})",
        )

    open_win = _open_nsopenpanel_from_folders_menu(reopen_menu=need_reopen_folders_menu)

    if not open_win:
        ok_lw, lw_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
        cua_call("press_key", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session}, timeout_s=5.0)
        win_summary = [(w.get("window_id"), w.get("layer"), w.get("title"), w.get("is_on_screen")) for w in (lw_data.get("windows") or []) if isinstance(w, dict)]
        if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
            with contextlib.suppress(Exception):
                ok_lwa, lwa_data, _ = cua_call("list_windows", {"session": session}, timeout_s=6.0)
                ok_chk, chk_els, _ = _read_elements(pid, win_id, session, query=comp_q, max_elements=300)
                write_json_atomic(
                    state_dir_path() / "debug-nsopenpanel.json",
                    {
                        "t": time.time(),
                        "folder_path": folder_path,
                        "folder_btn": {"label": _el_label(folder_btn), "ident": _el_ident(folder_btn)},
                        "popup_win": popup_win,
                        "popup_debug": popup_debug,
                        "debug_trace": debug_trace,
                        "chip_attached_now": _folder_chip_attached(chk_els, folder_path) if ok_chk else None,
                        "buttons_now": _format_observed_buttons(chk_els) if ok_chk else "",
                        "pid_windows": lw_data.get("windows") if ok_lw else [],
                        "all_windows_count": len(lwa_data.get("windows") or []) if ok_lwa else 0,
                    },
                )
        return False, f"NSOpenPanel window did not appear (pop_ok={pop_click_ok}, pop_err={pop_click_err[:80]!r}, wins={win_summary[:5]})"
    open_panel_q = "PathTextField|path|GoTo|Go to|前往|路径|OKButton|CancelButton|Open|打开|Choose|选择|Select|/|~"

    def _has_search_meta(el: dict[str, Any]) -> bool:
        ident = _el_ident(el).lower()
        subrole = str(el.get("subrole") or el.get("ax_subrole") or "").lower()
        label = _el_label(el).lower()
        placeholder = str(el.get("placeholder") or el.get("placeholder_value") or "").lower()
        desc = str(el.get("description") or el.get("help") or "").lower()
        for field in (ident, subrole, label, placeholder, desc):
            if "search" in field or "搜索" in field:
                return True
        return False

    def _is_search_field(el: dict[str, Any]) -> bool:
        role = _el_role(el)
        if role in ("searchfield", "axsearchfield") or "search" in role:
            return True
        return _has_search_meta(el)

    def _el_geom_sig(el: dict[str, Any]) -> Optional[tuple[int, int, int, int]]:
        src = (
            el.get("frame")
            if isinstance(el.get("frame"), dict)
            else el.get("bounds")
            if isinstance(el.get("bounds"), dict)
            else el
        )
        try:
            if "x" in src and "y" in src:
                return (
                    int(round(float(src["x"]))),
                    int(round(float(src["y"]))),
                    int(round(float(src.get("width") or 0))),
                    int(round(float(src.get("height") or 0))),
                )
        except (TypeError, ValueError):
            pass
        md_xy = el.get("_md_xy")
        if isinstance(md_xy, (tuple, list)) and len(md_xy) >= 2:
            return (int(md_xy[0]), int(md_xy[1]), 0, 0)
        return None

    open_pid = int(open_win.get("pid") or pid)
    open_wid = int(open_win["window_id"])
    _ACTIVE_LAST_UI.update({"open_pid": open_pid, "open_wid": open_wid})
    _trace_step("nsopenpanel_opened", open_pid=open_pid, open_wid=open_wid, title=open_win.get("title"), debug_trace=debug_trace)

    def _is_panel_service_win(w_meta: dict[str, Any]) -> bool:
        raw_app = f"{w_meta.get('app_name') or ''} {w_meta.get('bundle_id') or ''} {w_meta.get('owner_name') or ''}"
        compact = re.sub(r"\s+", "", raw_app.lower())
        return "openandsavepanel" in compact or "面板服务" in raw_app

    # Snapshot pre-existing windows + empty AXTextFields BEFORE Cmd+Shift+G WITHOUT comparing per-snapshot element_token
    # (cua-driver element_token is sequential per snapshot e.g. e1..e180, NOT a cross-snapshot UUID, and
    # NSOpenPanel already has >=1 empty AXTextField before GoToFolder opens).
    pre_win_keys: set[tuple[int, int]] = set()
    panel_svc_wins: list[tuple[int, int]] = []
    ok_lwa_pre, lwa_pre, _ = cua_call("list_windows", {"session": session}, timeout_s=4.0)
    if ok_lwa_pre and isinstance(lwa_pre.get("windows"), list):
        for pw_item in lwa_pre["windows"]:
            if isinstance(pw_item, dict) and pw_item.get("window_id") is not None:
                p_pid = int(pw_item.get("pid") or 0)
                p_wid = int(pw_item["window_id"])
                if p_pid > 0:
                    pre_win_keys.add((p_pid, p_wid))
                    if _is_panel_service_win(pw_item) and pw_item.get("is_on_screen") is not False:
                        panel_svc_wins.append((p_pid, p_wid))

    open_panel_shallow_path_q = "PathTextField|Go to|goto|path|前往|路径|AXSheet|AXTextField|AXComboBox"
    pre_op_els: list[dict[str, Any]] = []
    pre_total_els = 0
    pre_empty_count = 0
    pre_shallow_empty_count = 0
    pre_empty_geoms: set[tuple[int, int, int, int]] = set()
    pre_focused_empty = False
    pre_search_count = 0

    def _collect_empty_tfs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            e
            for e in items
            if _el_role(e) in ("textfield", "axtextfield", "combobox", "axcombobox")
            and not _is_search_field(e)
            and str(e.get("value") or "").strip() == ""
            and _el_label(e).strip() == ""
        ]

    def _snapshot_open_panel_baseline() -> None:
        nonlocal pre_op_els, pre_total_els, pre_empty_count, pre_shallow_empty_count
        nonlocal pre_empty_geoms, pre_focused_empty, pre_search_count
        _, pre_sh_els, _ = _read_elements(
            open_pid,
            open_wid,
            session,
            query=open_panel_shallow_path_q,
            max_elements=250,
            timeout_ms=1000,
            max_depth=7,
        )
        pre_sh_empty = _collect_empty_tfs(pre_sh_els)
        pre_shallow_empty_count = len(pre_sh_empty)
        _, pre_op_els, _ = _read_elements(open_pid, open_wid, session, max_elements=800, timeout_ms=1600, max_depth=None)
        pre_total_els = len(pre_op_els)
        pre_empty_tfs = _collect_empty_tfs(pre_op_els)
        pre_empty_count = len(pre_empty_tfs)
        pre_empty_geoms = {
            g for g in (_el_geom_sig(e) for e in (pre_sh_empty + pre_empty_tfs)) if g is not None
        }
        pre_focused_empty = any(bool(e.get("focused")) for e in (pre_sh_empty + pre_empty_tfs))
        pre_search_count = sum(1 for e in pre_op_els if "search" in _el_role(e) and not _has_search_meta(e))

    _snapshot_open_panel_baseline()

    def _is_path_like_text(txt: str) -> bool:
        s = (txt or "").strip()
        return s.startswith("/") or s == "~" or s.startswith("~/")

    def _find_path_field(
        els_list: list[dict[str, Any]],
        *,
        is_child_win: bool = False,
        is_delta_since: bool = False,
        empty_count_baseline: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        exact = next(
            (
                e
                for e in els_list
                if (
                    _el_ident(e) == "PathTextField"
                    or any(k in _el_ident(e).lower() for k in ("pathtextfield", "pathfield", "gotofolder", "go_to_folder"))
                )
                and e.get("element_token")
            ),
            None,
        )
        if exact:
            return exact
        cur_empty_tfs: list[dict[str, Any]] = []
        anon_search_fields: list[dict[str, Any]] = []
        for e in els_list:
            role = _el_role(e)
            if role not in ("textfield", "axtextfield", "combobox", "axcombobox", "searchfield", "axsearchfield"):
                continue
            if not e.get("element_token") or e.get("enabled") is False or _has_search_meta(e):
                continue
            val = str(e.get("value") or "").strip()
            lbl = _el_label(e).strip()
            ident_low = _el_ident(e).lower()
            ph_low = str(e.get("placeholder") or e.get("placeholder_value") or "").lower()
            desc_low = str(e.get("description") or e.get("help") or "").lower()
            meta_blob = f"{ident_low} {lbl.lower()} {ph_low} {desc_low}"
            has_path_hint = any(h in meta_blob for h in ("go to", "goto", "path", "前往", "路径"))
            has_path_val = _is_path_like_text(val) or _is_path_like_text(lbl)
            # Never mistake a Finder file-list filename cell (e.g. 'AGENTS.md') for GoToFolder PathTextField
            if val and not _is_path_like_text(val) and not has_path_hint:
                continue
            if "search" in role:
                if is_child_win or has_path_hint or has_path_val:
                    return e
                anon_search_fields.append(e)
                continue
            if is_child_win or has_path_hint or has_path_val:
                return e
            if val == "" and not lbl:
                cur_empty_tfs.append(e)

        eff_empty_baseline = pre_empty_count if empty_count_baseline is None else empty_count_baseline
        if cur_empty_tfs:
            if is_delta_since:
                return next((e for e in reversed(cur_empty_tfs) if e.get("focused")), cur_empty_tfs[-1])
            if not pre_focused_empty:
                focused_hit = next((e for e in reversed(cur_empty_tfs) if e.get("focused")), None)
                if focused_hit is not None:
                    return focused_hit
            if pre_empty_geoms:
                new_geom_hit = next(
                    (
                        e
                        for e in reversed(cur_empty_tfs)
                        if _el_geom_sig(e) is not None and _el_geom_sig(e) not in pre_empty_geoms
                    ),
                    None,
                )
                if new_geom_hit is not None:
                    return new_geom_hit
            if len(cur_empty_tfs) > eff_empty_baseline:
                return next((e for e in reversed(cur_empty_tfs) if e.get("focused")), cur_empty_tfs[-1])

        if anon_search_fields and (is_delta_since or len(anon_search_fields) > pre_search_count):
            return next((e for e in reversed(anon_search_fields) if e.get("focused")), anon_search_fields[-1])
        return None

    last_extra_wins: list[dict[str, Any]] = []

    def _read_open_panel_elements(
        *, after_shortcut: bool = False
    ) -> tuple[list[dict[str, Any]], str, int, int, Optional[dict[str, Any]]]:
        nonlocal last_extra_wins
        last_extra_wins = []
        if after_shortcut:
            _, els_since, md_since = _read_elements(
                open_pid, open_wid, session, max_elements=200, timeout_ms=900, since="latest", max_depth=None
            )
            is_true_delta = bool(els_since and (pre_total_els == 0 or len(els_since) < pre_total_els))
            if is_true_delta:
                pf_since = _find_path_field(els_since, is_child_win=False, is_delta_since=True)
                if pf_since:
                    return els_since, md_since, open_pid, open_wid, pf_since
        # Shallow targeted scan first (max_depth=7, max_elements=250): bypasses deep Finder file-list rows
        # so GoToFolder PathTextField is resolved in <100ms even when the directory has thousands of files.
        _, els_shallow, md_shallow = _read_elements(
            open_pid,
            open_wid,
            session,
            query=open_panel_shallow_path_q,
            max_elements=250,
            timeout_ms=1000,
            max_depth=7,
        )
        pf_shallow = _find_path_field(
            els_shallow,
            is_child_win=False,
            empty_count_baseline=pre_shallow_empty_count,
        )
        if pf_shallow:
            return els_shallow, md_shallow, open_pid, open_wid, pf_shallow
        _, els_main, md_main = _read_elements(
            open_pid, open_wid, session, max_elements=800, timeout_ms=1600, max_depth=None
        )
        pf_main = _find_path_field(els_main, is_child_win=False)
        if pf_main:
            return els_main, md_main, open_pid, open_wid, pf_main
        if len(els_main) >= 750:
            # Huge directory (>800 elements): run targeted query so PathTextField/GoToFolder is never truncated
            _, els_q, md_q = _read_elements(
                open_pid, open_wid, session, query=open_panel_q, max_elements=250, timeout_ms=1200, max_depth=None
            )
            pf_q = _find_path_field(els_q, is_child_win=False)
            if pf_q:
                return els_q, md_q, open_pid, open_wid, pf_q
        # Sonoma/Sequoia/Tahoe GoToFolder sheet may appear in a child window or XPC 'Open and Save Panel Service' floating popover
        ok_lwo, lwo, _ = cua_call("list_windows", {"pid": open_pid, "session": session}, timeout_s=5.0)
        for ow in (lwo.get("windows") or []) if ok_lwo else []:
            if not isinstance(ow, dict) or ow.get("window_id") is None or ow.get("is_on_screen") is False:
                continue
            c_wid = int(ow["window_id"])
            if c_wid in (open_wid, win_id):
                continue
            c_pid = int(ow.get("pid") or open_pid)
            is_new_child = not pre_win_keys or (c_pid, c_wid) not in pre_win_keys
            if not is_new_child and int(ow.get("layer") or 0) == 0:
                continue
            _, c_els, c_md = _read_elements(c_pid, c_wid, session, max_elements=200, timeout_ms=1000, max_depth=None)
            last_extra_wins.append({"pid": c_pid, "wid": c_wid, "els": len(c_els), "src": "open_pid"})
            pf_child = _find_path_field(c_els, is_child_win=True)
            if pf_child:
                return c_els, c_md, c_pid, c_wid, pf_child
        ok_lwa_p, lwa_p, _ = cua_call("list_windows", {"session": session}, timeout_s=5.0)
        for ow in (lwa_p.get("windows") or []) if ok_lwa_p else []:
            if not isinstance(ow, dict) or ow.get("window_id") is None or ow.get("is_on_screen") is False:
                continue
            c_wid = int(ow["window_id"])
            c_pid = int(ow.get("pid") or 0)
            if c_wid in (open_wid, win_id) or c_pid <= 0 or c_pid == open_pid:
                continue
            title_s = str(ow.get("title") or "")
            is_svc = _is_panel_service_win(ow)
            is_new_global = bool(pre_win_keys and (c_pid, c_wid) not in pre_win_keys)
            is_panel_title = title_s in ("Open", "打开", "Go to Folder", "前往文件夹")
            if not (is_svc or is_new_global or is_panel_title):
                continue
            _, c_els, c_md = _read_elements(c_pid, c_wid, session, max_elements=400, timeout_ms=1000, max_depth=None)
            last_extra_wins.append(
                {"pid": c_pid, "wid": c_wid, "app": ow.get("app_name"), "title": title_s, "new": is_new_global, "els": len(c_els)}
            )
            is_floating_goto = is_new_global or title_s in ("Go to Folder", "前往文件夹") or (is_svc and title_s not in ("Open", "打开"))
            pf_svc = _find_path_field(c_els, is_child_win=is_floating_goto)
            if pf_svc:
                return c_els, c_md, c_pid, c_wid, pf_svc
        return (els_main or els_shallow), (md_main or md_shallow), open_pid, open_wid, None

    prev_front_pid: Optional[int] = None
    brought_panel_front = False
    focused_panel_header = False

    def _refresh_open_panel_target(new_open_win: dict[str, Any], *, stage_reason: str = "") -> None:
        nonlocal open_win, open_pid, open_wid, brought_panel_front, focused_panel_header
        open_win = new_open_win
        open_pid = int(new_open_win.get("pid") or pid)
        open_wid = int(new_open_win["window_id"])
        brought_panel_front = False
        focused_panel_header = False
        _ACTIVE_LAST_UI.update({"open_pid": open_pid, "open_wid": open_wid})
        _snapshot_open_panel_baseline()
        _trace_step(
            "nsopenpanel_reopened",
            open_pid=open_pid,
            open_wid=open_wid,
            title=new_open_win.get("title"),
            reason=stage_reason,
        )

    is_live_cua = getattr(cua_call, "__name__", "") == "cua_call"

    def _ensure_panel_front_for_fg() -> None:
        nonlocal prev_front_pid, brought_panel_front
        if brought_panel_front:
            return
        _activate_gemini_for_modal(prefer_open_panel=not is_live_cua, target_open_pid=open_pid, target_open_wid=open_wid)
        brought_panel_front = True

    def _focus_open_panel_header() -> None:
        """Give XPC OpenAndSavePanelService explicit first-responder focus without bouncing away from Gemini.app."""
        nonlocal focused_panel_header, main_win_cached
        if focused_panel_header:
            return
        focused_panel_header = True
        if is_live_cua:
            _ensure_panel_front_for_fg()
            inert_lbl = next(
                (
                    e
                    for e in pre_op_els
                    if _el_role(e) in ("statictext", "axstatictext")
                    and _el_label(e).strip() in ("Favourites", "Favorites", "Locations", "Tags", "个人收藏", "位置", "标签")
                    and e.get("element_token")
                ),
                None,
            )
            if inert_lbl is not None:
                ok_in_ck, _, _ = cua_call(
                    "click",
                    {
                        "target": {"kind": "window", "pid": open_pid, "window_id": open_wid},
                        "element_token": str(inert_lbl["element_token"]),
                        "session": session,
                    },
                    timeout_s=5.0,
                )
                if ok_in_ck:
                    time.sleep(0.1)
                    return
            ob_live = _win_rect_dict(open_win)
            ow_live = float(ob_live.get("width") or 0)
            if ow_live > 0:
                dx = int(round(float(ob_live.get("x") or 0) + ow_live * 0.5))
                dy = int(round(float(ob_live.get("y") or 0) + 18.0))
                ok_dt_ck, _, _ = cua_call("click", {"x": dx, "y": dy, "scope": "desktop"}, timeout_s=5.0)
                if ok_dt_ck:
                    time.sleep(0.1)
                    return
        ob = _win_rect_dict(open_win)
        if not ob:
            return
        if main_win_cached is None:
            ok_lwm_f, lwm_f, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=5.0)
            main_win_cached = next(
                (w for w in ((lwm_f.get("windows") or []) if ok_lwm_f else []) if isinstance(w, dict) and int(w.get("window_id") or -1) == win_id),
                None,
            )
        mb_f = _win_rect_dict(main_win_cached)
        mw_f = float(mb_f.get("width") or 0)
        mh_f = float(mb_f.get("height") or 0)
        ow_f = float(ob.get("width") or 0)
        if mw_f <= 0 or mh_f <= 0 or ow_f <= 0:
            return
        ok_ss_f, ss_f, _ = cua_call(
            "get_window_state",
            {"pid": pid, "window_id": win_id, "include_screenshot": True, "include_accessibility_tree": False, "session": session},
            timeout_s=6.0,
        )
        if not ok_ss_f:
            return
        img_wf = float((ss_f or {}).get("screenshot_width") or mw_f)
        img_hf = float((ss_f or {}).get("screenshot_height") or mh_f)
        rx = max(12.0, min(mw_f - 12.0, (float(ob.get("x") or 0) - float(mb_f.get("x") or 0)) + ow_f * 0.5))
        ry = max(12.0, min(mh_f - 12.0, (float(ob.get("y") or 0) - float(mb_f.get("y") or 0)) + 16.0))
        fx = int(round(rx * (img_wf / mw_f)))
        fy = int(round(ry * (img_hf / mh_f)))
        _cua_call_with_optional_fg(
            "click",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "x": fx, "y": fy, "session": session},
            prefer_fg=not is_live_cua,
            timeout_s=6.0,
        )
        time.sleep(0.1)

    def _panel_action(
        tool_name: str,
        base_payload: dict[str, Any],
        *,
        target_pid: int,
        target_wid: int,
        prefer_fg: bool,
        timeout_s: float = 6.0,
    ) -> tuple[bool, dict[str, Any], str]:
        # On live macOS XPC NSRemoteOpenPanel, window-targeted delivery_mode='foreground' raises win_id
        # and restores the prior app after EVERY call, immediately dismissing transient GoToFolder popovers.
        # Route keyboard input via primary desktop HID while Gemini.app remains persistently frontmost.
        force_win_fg = bool(base_payload.get("_force_win_fg"))
        base_payload = {k: v for k, v in base_payload.items() if k != "_force_win_fg"}
        if is_live_cua and prefer_fg and not force_win_fg and "element_token" not in base_payload and tool_name in ("hotkey", "type_text", "press_key"):
            _ensure_panel_front_for_fg()
            dt_payload = {k: v for k, v in base_payload.items() if k not in ("delivery_mode", "target", "pid", "window_id")}
            dt_payload["scope"] = "desktop"
            ok_dt, d_dt, e_dt = cua_call(tool_name, dt_payload, timeout_s=timeout_s)
            if ok_dt:
                return ok_dt, d_dt, e_dt
        p1 = dict(base_payload, target={"kind": "window", "pid": target_pid, "window_id": target_wid})
        ok1, d1, e1 = _cua_call_with_optional_fg(tool_name, p1, prefer_fg=prefer_fg, timeout_s=timeout_s)
        if ok1:
            return ok1, d1, e1
        # NSRemoteOpenPanel (open_wid) is not in Gemini.app's AXWindows, so cua-driver refuses foreground
        # calls targeting open_wid with off_space_or_ax_unresolved; route foreground HID via main win_id.
        if prefer_fg and target_wid != win_id and "element_token" not in base_payload:
            p2 = dict(base_payload, target={"kind": "window", "pid": pid, "window_id": win_id})
            ok2, d2, e2 = _cua_call_with_optional_fg(tool_name, p2, prefer_fg=True, timeout_s=timeout_s)
            if ok2:
                return ok2, d2, e2
            return ok2, d2, f"{e1[:60]} | main:{e2[:60]}"
        return ok1, d1, e1

    def _restore_prev_front_app() -> None:
        if focus_state is not None:
            # Multi-folder caller restores desktop focus once after ALL folders finish attaching.
            return
        if brought_panel_front and prev_front_pid and prev_front_pid != pid:
            with contextlib.suppress(Exception):
                cua_call("bring_to_front", {"pid": prev_front_pid, "session": session}, timeout_s=4.0)

    ok_btn_labels_low = {
        "open", "打开", "choose", "选择",
        "select", "select folder", "选择文件夹", "選取資料夾", "選取",
    }

    def _pick_ok_btn_early(items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return next(
            (
                e
                for e in items
                if (
                    _el_ident(e) == "OKButton"
                    or (_el_role(e) in ("button", "axbutton") and _el_label(e).strip().lower() in ok_btn_labels_low)
                )
                and e.get("enabled") is not False
                and e.get("element_token")
            ),
            None,
        )

    def _try_home_shortcut_attach(stage_tag: str) -> bool:
        """Navigate NSOpenPanel directly to ~ via AppKit Cmd+Shift+H (zero transient GoToFolder popover) and confirm."""
        _ensure_panel_front_for_fg()
        ok_hm, _, err_hm = _panel_action(
            "hotkey",
            {"keys": ["cmd", "shift", "h"], "session": session},
            target_pid=open_pid,
            target_wid=open_wid,
            prefer_fg=True,
            timeout_s=6.0,
        )
        time.sleep(0.22)
        # Shallow targeted scan first (max_depth=6) so large directories (/Users/lincoln) never truncate bottom Open button
        _, hm_els, _ = _read_elements(
            open_pid, open_wid, session, query=open_panel_q, max_elements=250, timeout_ms=1200, max_depth=6
        )
        hm_ok_btn = _pick_ok_btn_early(hm_els)
        if hm_ok_btn is None:
            _, hm_els_sh, _ = _read_elements(
                open_pid, open_wid, session, max_elements=300, timeout_ms=1200, max_depth=6
            )
            hm_ok_btn = _pick_ok_btn_early(hm_els_sh)
        if hm_ok_btn is None:
            _, hm_els_full, _ = _read_elements(open_pid, open_wid, session, max_elements=800, timeout_ms=1400, max_depth=None)
            hm_ok_btn = _pick_ok_btn_early(hm_els_full)
        if hm_ok_btn is None:
            # NEVER blindly press Return when OKButton is missing (would enter a subfolder or dismiss panel without attaching)
            _trace_step(
                "nsopenpanel_home_shortcut",
                stage=stage_tag,
                ok_hm=ok_hm,
                err_hm=err_hm[:80],
                ok_btn=False,
                attached=False,
                after_cnt=before_chip_count,
            )
            return False

        cua_call(
            "click",
            {"target": {"kind": "window", "pid": open_pid, "window_id": open_wid}, "element_token": str(hm_ok_btn["element_token"]), "session": session},
            timeout_s=8.0,
        )
        time.sleep(0.22)
        if _find_open_panel() is not None:
            _panel_action(
                "click",
                {"element_token": str(hm_ok_btn["element_token"]), "session": session},
                target_pid=open_pid,
                target_wid=open_wid,
                prefer_fg=True,
                timeout_s=6.0,
            )
            time.sleep(0.18)
            if _find_open_panel() is not None:
                _panel_action(
                    "press_key",
                    {"key": "return", "session": session},
                    target_pid=open_pid,
                    target_wid=open_wid,
                    prefer_fg=True,
                    timeout_s=6.0,
                )
                time.sleep(0.22)
        _click_allow_if_present()
        attached_hm, cnt_hm = _inspect_chip_state()
        _trace_step(
            "nsopenpanel_home_shortcut",
            stage=stage_tag,
            ok_hm=ok_hm,
            err_hm=err_hm[:80],
            ok_btn=True,
            attached=attached_hm,
            after_cnt=cnt_hm,
        )
        return attached_hm

    # Skip flaky Cmd+Shift+H fast_pre_goto by default (it can mis-select a child folder or close NSOpenPanel);
    # Cmd+Shift+G handles ~ deterministically, with _try_home_shortcut_attach("fallback_no_path_field") as fallback.
    if target_norm == home_norm and os.environ.get("GEMINI_DISPATCH_FAST_PRE_GOTO") == "1" and not hasattr(cua_call, "_mock_name"):
        if _try_home_shortcut_attach("fast_pre_goto"):
            _restore_prev_front_app()
            _ACTIVE_LAST_UI.pop("open_pid", None)
            _ACTIVE_LAST_UI.pop("open_wid", None)
            return True, ""
        ok_chk_w, els_chk_w, _ = _read_elements(pid, win_id, session, max_elements=400, timeout_ms=1200, max_depth=12)
        if ok_chk_w and _attached_folder_chip_count(els_chk_w) > before_chip_count and not _folder_chip_attached(els_chk_w, folder_path):
            rm_wrong = next(
                (
                    e for e in els_chk_w
                    if not _is_sidebar_el(e)
                    and _el_role(e) in FOLDER_BTN_ROLES
                    and _is_remove_connected_folder_button(e)
                    and e.get("element_token")
                ),
                None,
            )
            if rm_wrong is not None:
                cua_call(
                    "click",
                    {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": str(rm_wrong["element_token"]), "session": session},
                    timeout_s=6.0,
                )
                _trace_step("removed_misselected_home_child_chip")
                time.sleep(0.15)
        if _find_open_panel() is None:
            # Reopen NSOpenPanel via unified helper (covers BOTH add_item token AND layer-101 popup_win coords)
            re_open = _open_nsopenpanel_from_folders_menu(reopen_menu=True)
            if re_open is not None:
                _refresh_open_panel_target(re_open, stage_reason="after_fast_pre_goto")
            else:
                _restore_prev_front_app()
                _ACTIVE_LAST_UI.pop("open_pid", None)
                _ACTIVE_LAST_UI.pop("open_wid", None)
                return False, "NSOpenPanel closed after Home shortcut and reopen failed"

    def _maybe_upgrade_empty_open_panel(stage_reason: str) -> bool:
        if pre_total_els > 0 and open_pid == pid:
            return False
        cand = _find_open_panel()
        if (
            cand is not None
            and cand.get("window_id") is not None
            and (int(cand.get("pid") or pid), int(cand["window_id"])) != (open_pid, open_wid)
        ):
            c_pid = int(cand.get("pid") or pid)
            c_wid = int(cand["window_id"])
            if c_pid == pid or pre_total_els == 0:
                _, c_chk, _ = _read_elements(c_pid, c_wid, session, max_elements=50, timeout_ms=800, max_depth=None)
                if c_chk:
                    _refresh_open_panel_target(cand, stage_reason=stage_reason)
                    return True
        return False

    if pre_total_els == 0 or open_pid != pid:
        _maybe_upgrade_empty_open_panel("pre_goto_empty_panel")

    path_field: Optional[dict[str, Any]] = None
    path_pid = open_pid
    path_wid = open_wid
    used_goto = ""
    goto_diag: list[dict[str, Any]] = []
    op_els: list[dict[str, Any]] = []
    goto_attempts: list[tuple[str, bool, bool, str, dict[str, Any], float]] = (
        [
            ("fg_cmd_shift_g", True, False, "hotkey", {"keys": ["cmd", "shift", "g"], "session": session}, 0.32),
            ("fg_focus_cmd_shift_g", True, True, "hotkey", {"keys": ["cmd", "shift", "g"], "session": session}, 0.32),
            ("fg_win_cmd_shift_g", True, False, "hotkey", {"keys": ["cmd", "shift", "g"], "_force_win_fg": True, "session": session}, 0.32),
            ("fg_slash", True, True, "press_key", {"key": "/", "session": session}, 0.28),
            ("bg_cmd_shift_g", False, False, "hotkey", {"keys": ["cmd", "shift", "g"], "session": session}, 0.20),
        ]
        if is_live_cua
        else [
            ("bg_cmd_shift_g", False, False, "hotkey", {"keys": ["cmd", "shift", "g"], "session": session}, 0.18),
            ("fg_cmd_shift_g", True, False, "hotkey", {"keys": ["cmd", "shift", "g"], "session": session}, 0.25),
            ("fg_focus_cmd_shift_g", True, True, "hotkey", {"keys": ["cmd", "shift", "g"], "session": session}, 0.25),
            ("fg_slash", True, True, "press_key", {"key": "/", "session": session}, 0.25),
        ]
    )
    for goto_tag, is_fg, click_hdr, tool_name, payload, wait_s in goto_attempts:
        if is_fg:
            _ensure_panel_front_for_fg()
        if click_hdr:
            _focus_open_panel_header()
        ok_gt, _, err_gt = _panel_action(
            tool_name, payload, target_pid=open_pid, target_wid=open_wid, prefer_fg=is_fg, timeout_s=6.0
        )
        if "window_not_found" in (err_gt or "").lower() or (not ok_gt and _find_open_panel() is None):
            re_open_mid = _open_nsopenpanel_from_folders_menu(reopen_menu=True)
            if re_open_mid is None:
                goto_diag.append(
                    {
                        "tag": goto_tag,
                        "ok": ok_gt,
                        "err": err_gt[:100],
                        "reopen_failed": True,
                        "els": 0,
                        "extra_wins": [],
                    }
                )
                break
            _refresh_open_panel_target(re_open_mid, stage_reason=f"window_not_found:{goto_tag}")
            if is_fg:
                _ensure_panel_front_for_fg()
            if click_hdr:
                _focus_open_panel_header()
            ok_gt, _, err_gt = _panel_action(
                tool_name, payload, target_pid=open_pid, target_wid=open_wid, prefer_fg=is_fg, timeout_s=6.0
            )
        if not is_fg and panel_svc_wins:
            svc_pid0, svc_wid0 = panel_svc_wins[0]
            if (svc_pid0, svc_wid0) != (open_pid, open_wid):
                _panel_action(tool_name, payload, target_pid=svc_pid0, target_wid=svc_wid0, prefer_fg=False, timeout_s=4.0)
        time.sleep(wait_s)
        op_els, _, path_pid, path_wid, path_field = _read_open_panel_elements(after_shortcut=True)
        goto_diag.append({"tag": goto_tag, "ok": ok_gt, "err": err_gt[:100], "els": len(op_els), "extra_wins": list(last_extra_wins)})
        if not path_field and not op_els and _maybe_upgrade_empty_open_panel(f"goto_empty:{goto_tag}"):
            if is_fg:
                _ensure_panel_front_for_fg()
            if click_hdr:
                _focus_open_panel_header()
            ok_gt2, _, err_gt2 = _panel_action(
                tool_name, payload, target_pid=open_pid, target_wid=open_wid, prefer_fg=is_fg, timeout_s=6.0
            )
            time.sleep(wait_s)
            op_els, _, path_pid, path_wid, path_field = _read_open_panel_elements(after_shortcut=True)
            goto_diag.append(
                {
                    "tag": f"{goto_tag}_upgraded",
                    "ok": ok_gt2,
                    "err": err_gt2[:100],
                    "els": len(op_els),
                    "extra_wins": list(last_extra_wins),
                }
            )
        if path_field:
            used_goto = goto_tag
            break

    if (not path_field or not path_field.get("element_token")) and target_norm == home_norm:
        if _find_open_panel() is None:
            re_open_fb = _open_nsopenpanel_from_folders_menu(reopen_menu=True)
            if re_open_fb is not None:
                _refresh_open_panel_target(re_open_fb, stage_reason="before_fallback_home_shortcut")
        if _find_open_panel() is not None and _try_home_shortcut_attach("fallback_no_path_field"):
            _restore_prev_front_app()
            _ACTIVE_LAST_UI.pop("open_pid", None)
            _ACTIVE_LAST_UI.pop("open_wid", None)
            return True, ""

    if not path_field or not path_field.get("element_token"):
        seen_inputs = [
            {
                "role": _el_role(e),
                "id": _el_ident(e),
                "lbl": _el_label(e)[:40],
                "val": str(e.get("value") or "")[:40],
                "focused": bool(e.get("focused")),
            }
            for e in (op_els or pre_op_els)
            if any(k in _el_role(e) for k in ("text", "combo", "search"))
        ][:15]
        _trace_step(
            "nsopenpanel_path_field_missing",
            open_pid=open_pid,
            open_wid=open_wid,
            pre_empty_count=pre_empty_count,
            goto_diag=goto_diag,
            seen_inputs=seen_inputs,
        )
        if _find_open_panel() is not None:
            _panel_action(
                "press_key",
                {"key": "escape", "session": session},
                target_pid=open_pid,
                target_wid=open_wid,
                prefer_fg=True,
                timeout_s=5.0,
            )
        _restore_prev_front_app()
        _ACTIVE_LAST_UI.pop("open_pid", None)
        _ACTIVE_LAST_UI.pop("open_wid", None)
        return False, "PathTextField not reachable in NSOpenPanel"

    # Write folder_path into PathTextField WITHOUT raising main win_id when GoToFolder transient popover is open!
    if not used_goto.startswith("fg_") and not path_field.get("focused"):
        cua_call(
            "click",
            {"target": {"kind": "window", "pid": path_pid, "window_id": path_wid}, "element_token": str(path_field["element_token"]), "session": session},
            timeout_s=6.0,
        )
    is_live_cua = getattr(cua_call, "__name__", "") == "cua_call"
    typed_dir_path = (folder_path.rstrip("/") or "/") if folder_path else folder_path
    pf_readback = ""
    raw_sv_val = ""
    ok_sv_pf, sv_pf_res = False, {}
    if not is_live_cua:
        ok_sv_pf, sv_pf_res, _ = cua_call(
            "set_value",
            {"pid": path_pid, "element_token": str(path_field["element_token"]), "value": folder_path, "session": session},
            timeout_s=8.0,
        )
        _, _, _, _, pf_after_sv = _read_open_panel_elements(after_shortcut=False)
        raw_sv_val = str((pf_after_sv or {}).get("value") or "").strip()
        if raw_sv_val and _is_path_like_text(raw_sv_val):
            pf_readback = raw_sv_val
    used_fg_type = False
    if (
        is_live_cua
        or used_goto.startswith("fg_")
        or not ok_sv_pf
        or sv_pf_res.get("effect") in ("not_applied", "refused")
        or (raw_sv_val and (not _is_path_like_text(raw_sv_val) or raw_sv_val.rstrip("/") != folder_path.rstrip("/")))
    ):
        if not used_goto.startswith("fg_"):
            # Clear existing PathTextField text via set_value("") first so background type_text never appends
            # onto pre-filled text (bg Cmd+A via CGEventPostToPid does not select-all in SwiftUI GoToFolder).
            cua_call(
                "set_value",
                {"pid": path_pid, "element_token": str(path_field["element_token"]), "value": "", "session": session},
                timeout_s=4.0,
            )
            _panel_action("hotkey", {"keys": ["cmd", "a"], "session": session}, target_pid=path_pid, target_wid=path_wid, prefer_fg=False, timeout_s=4.0)
            _panel_action("type_text", {"text": typed_dir_path if is_live_cua else folder_path, "session": session}, target_pid=path_pid, target_wid=path_wid, prefer_fg=False, timeout_s=6.0)
            time.sleep(0.12)
            _, _, _, _, pf_after_bg = _read_open_panel_elements(after_shortcut=False)
            bg_val = str((pf_after_bg or {}).get("value") or "").strip()
        else:
            bg_val = ""
        if bg_val and _is_path_like_text(bg_val) and bg_val.rstrip("/") == folder_path.rstrip("/"):
            pf_readback = bg_val
        else:
            used_fg_type = True
            _ensure_panel_front_for_fg()
            if not is_live_cua:
                cua_call(
                    "set_value",
                    {"pid": path_pid, "element_token": str(path_field["element_token"]), "value": "", "session": session},
                    timeout_s=4.0,
                )
            _panel_action(
                "hotkey",
                {"keys": ["cmd", "a"], "session": session},
                target_pid=path_pid,
                target_wid=path_wid,
                prefer_fg=True,
                timeout_s=6.0,
            )
            if not is_live_cua:
                _panel_action(
                    "press_key",
                    {"key": "delete", "session": session},
                    target_pid=path_pid,
                    target_wid=path_wid,
                    prefer_fg=True,
                    timeout_s=4.0,
                )
            _panel_action(
                "type_text",
                (
                    {"text": typed_dir_path, "delay_ms": 6, "literal": True, "session": session}
                    if is_live_cua
                    else {"text": folder_path, "session": session}
                ),
                target_pid=path_pid,
                target_wid=path_wid,
                prefer_fg=True,
                timeout_s=8.0,
            )
            time.sleep(0.18)
            _, _, _, _, pf_after_fg = _read_open_panel_elements(after_shortcut=False)
            fg_val = str((pf_after_fg or {}).get("value") or "").strip()
            if is_live_cua and pf_after_fg is not None and (not _is_path_like_text(fg_val) or fg_val.rstrip("/") != typed_dir_path.rstrip("/")):
                cua_call(
                    "set_value",
                    {"pid": path_pid, "element_token": str(pf_after_fg["element_token"]), "value": typed_dir_path, "session": session},
                    timeout_s=6.0,
                )
                time.sleep(0.15)
                _, _, _, _, pf_after_fg = _read_open_panel_elements(after_shortcut=False)
                fg_val = str((pf_after_fg or {}).get("value") or "").strip()
            if fg_val and _is_path_like_text(fg_val):
                pf_readback = fg_val

    clicked_goto_suggestion = False
    if is_live_cua and not used_fg_type and not used_goto.startswith("fg_"):
        _, sugg_els, _ = _read_elements(path_pid, path_wid, session, max_elements=250, timeout_ms=1100, max_depth=8)
        pf_tok_cur = str(path_field.get("element_token") or "")
        sugg_go_btn = next(
            (
                e
                for e in sugg_els
                if str(e.get("element_token") or "") not in ("", pf_tok_cur)
                and _el_role(e) in ("button", "axbutton")
                and _el_label(e).strip() in ("Go", "前往")
            ),
            None,
        )
        if sugg_go_btn is not None:
            ok_sg, _, _ = cua_call(
                "click",
                {"target": {"kind": "window", "pid": path_pid, "window_id": path_wid}, "element_token": str(sugg_go_btn["element_token"]), "session": session},
                timeout_s=6.0,
            )
            clicked_goto_suggestion = bool(ok_sg)
            if clicked_goto_suggestion:
                time.sleep(0.28)
    if not clicked_goto_suggestion:
        if is_live_cua:
            _ensure_panel_front_for_fg()
        _panel_action(
            "press_key",
            {"key": "return", "session": session},
            target_pid=path_pid,
            target_wid=path_wid,
            prefer_fg=bool(is_live_cua or used_fg_type or used_goto.startswith("fg_")),
            timeout_s=8.0,
        )
        if not is_live_cua and not used_fg_type and not used_goto.startswith("fg_") and panel_svc_wins:
            for svc_p, svc_w in panel_svc_wins[:2]:
                if (svc_p, svc_w) != (path_pid, path_wid):
                    _panel_action("press_key", {"key": "return", "session": session}, target_pid=svc_p, target_wid=svc_w, prefer_fg=False, timeout_s=4.0)
    time.sleep(0.45 if is_live_cua else 0.25)
    _, _, path_pid2, path_wid2, pf_still = _read_open_panel_elements(after_shortcut=False)
    if pf_still is not None:
        still_val = str(pf_still.get("value") or "").strip()
        if folder_path in still_val:
            if is_live_cua:
                _ensure_panel_front_for_fg()
            # Second Return confirms Sonoma/Sequoia/Tahoe GoToFolder autocomplete selection
            _panel_action("press_key", {"key": "return", "session": session}, target_pid=path_pid2, target_wid=path_wid2, prefer_fg=bool(is_live_cua or used_fg_type or used_goto.startswith("fg_")), timeout_s=6.0)
            time.sleep(0.3)
        elif not used_fg_type:
            used_fg_type = True
            _ensure_panel_front_for_fg()
            _panel_action(
                "click",
                {"element_token": str(pf_still["element_token"]), "session": session},
                target_pid=path_pid2,
                target_wid=path_wid2,
                prefer_fg=True,
                timeout_s=6.0,
            )
            _panel_action(
                "hotkey",
                {"keys": ["cmd", "a"], "session": session},
                target_pid=path_pid2,
                target_wid=path_wid2,
                prefer_fg=True,
                timeout_s=6.0,
            )
            _panel_action(
                "type_text",
                {"text": folder_path, "session": session},
                target_pid=path_pid2,
                target_wid=path_wid2,
                prefer_fg=True,
                timeout_s=8.0,
            )
            time.sleep(0.12)
            _panel_action(
                "press_key",
                {"key": "return", "session": session},
                target_pid=path_pid2,
                target_wid=path_wid2,
                prefer_fg=True,
                timeout_s=8.0,
            )
            time.sleep(0.25)

    def _pick_ok_btn(items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return _pick_ok_btn_early(items)

    def _scan_ok_btn() -> tuple[Optional[dict[str, Any]], int, int, str, bool]:
        ok_t, ok_p, ok_w, md_out, disabled_seen = None, open_pid, open_wid, "", False
        for q_arg, m_els, t_ms, m_dep in (
            (open_panel_q, 250, 1200, 6),
            (None, 300, 1200, 6),
            (open_panel_q, 250, 1500, None),
            (None, 800, 1500, None),
        ):
            kw: dict[str, Any] = {"max_elements": m_els, "timeout_ms": t_ms, "max_depth": m_dep}
            if q_arg is not None:
                kw["query"] = q_arg
            _, els_scan, md_scan = _read_elements(open_pid, open_wid, session, **kw)
            if md_scan:
                md_out = md_scan
            ok_t = _pick_ok_btn(els_scan)
            if ok_t is not None:
                return ok_t, ok_p, ok_w, md_out, disabled_seen
            if any(
                (_el_ident(e) == "OKButton" or (_el_role(e) in ("button", "axbutton") and _el_label(e).strip().lower() in ok_btn_labels_low))
                and e.get("enabled") is False
                for e in els_scan
            ):
                disabled_seen = True
        # Also scan sibling Open / OpenAndSavePanelService windows if OKButton lives on an XPC service window
        ok_lwa_ok, lwa_ok, _ = cua_call("list_windows", {"session": session}, timeout_s=4.0)
        for ow in (lwa_ok.get("windows") or []) if ok_lwa_ok else []:
            if not isinstance(ow, dict) or ow.get("window_id") is None or ow.get("is_on_screen") is False:
                continue
            c_pid = int(ow.get("pid") or 0)
            c_wid = int(ow["window_id"])
            if c_pid <= 0 or (c_pid, c_wid) in ((open_pid, open_wid), (pid, win_id)):
                continue
            title_s = str(ow.get("title") or "")
            if not (_is_panel_service_win(ow) or title_s.strip().lower() in ok_btn_labels_low):
                continue
            _, svc_els, svc_md = _read_elements(c_pid, c_wid, session, query=open_panel_q, max_elements=250, timeout_ms=1000, max_depth=8)
            ok_t = _pick_ok_btn(svc_els)
            if ok_t is not None:
                return ok_t, c_pid, c_wid, (svc_md or md_out), disabled_seen
        return None, ok_p, ok_w, md_out, disabled_seen

    ok_btn, ok_pid, ok_wid, op_md2, ok_disabled_seen = _scan_ok_btn()
    if ok_btn is None:
        time.sleep(0.35)
        ok_btn, ok_pid, ok_wid, op_md2_retry, ok_disabled_seen2 = _scan_ok_btn()
        if op_md2_retry:
            op_md2 = op_md2_retry
        ok_disabled_seen = ok_disabled_seen or ok_disabled_seen2
    _trace_step(
        "nsopenpanel_goto_done",
        used_goto=used_goto,
        used_fg_type=used_fg_type,
        pf_readback=pf_readback,
        basename_in_panel=bool(basename and basename in op_md2),
        ok_btn_found=bool(ok_btn),
        ok_btn_label=_el_label(ok_btn) if ok_btn else "",
        ok_disabled_seen=ok_disabled_seen,
        ok_target=(ok_pid, ok_wid) if ok_btn else None,
    )
    if ok_btn:
        _click_or_press_cua(ok_pid, ok_wid, str(ok_btn["element_token"]), session, timeout_s=8.0)
    time.sleep(0.25)
    _click_allow_if_present()
    attached_ns, cnt_ns = _inspect_chip_state()
    if attached_ns:
        _restore_prev_front_app()
        _ACTIVE_LAST_UI.pop("open_pid", None)
        _ACTIVE_LAST_UI.pop("open_wid", None)
        _trace_step("nsopenpanel_attached_bg", after_cnt=cnt_ns)
        return True, ""

    # Secondary-window / RemoteViewService fallback: dismiss NSOpenPanel via foreground OKButton click or Return via main AXWindow.
    still_open = _find_open_panel()
    if still_open is not None:
        _ensure_panel_front_for_fg()
        ok_btn3, ok_pid3, ok_wid3, _, _ = _scan_ok_btn()
        ok_btn3 = ok_btn3 or ok_btn
        if ok_btn3 is None:
            ok_pid3, ok_wid3 = open_pid, open_wid
        fg_clicked = False
        if ok_btn3 and ok_btn3.get("element_token"):
            fg_clicked, _, _ = _panel_action(
                "click",
                {"element_token": str(ok_btn3["element_token"]), "session": session},
                target_pid=ok_pid3,
                target_wid=ok_wid3,
                prefer_fg=True,
                timeout_s=8.0,
            )
        if not fg_clicked:
            if not used_goto.startswith("fg_"):
                _focus_open_panel_header()
            _panel_action(
                "press_key",
                {"key": "return", "session": session},
                target_pid=open_pid,
                target_wid=open_wid,
                prefer_fg=True,
                timeout_s=8.0,
            )
        _trace_step("nsopenpanel_submit_fg_fallback", fg_clicked=fg_clicked)

    for poll_idx in range(10):
        time.sleep(0.26)
        _click_allow_if_present()
        attached_ns, cnt_ns = _inspect_chip_state()
        if attached_ns:
            _restore_prev_front_app()
            _ACTIVE_LAST_UI.pop("open_pid", None)
            _ACTIVE_LAST_UI.pop("open_wid", None)
            _trace_step("nsopenpanel_attached", poll_idx=poll_idx, after_cnt=cnt_ns)
            return True, ""

    ok_end, end_els, _ = _read_elements(pid, win_id, session, max_elements=1400, timeout_ms=45000, max_depth=13)
    if ok_end and end_els:
        cnt_end = _attached_folder_chip_count(end_els)
        if _chip_matches_or_collapsed(end_els, cnt_end):
            _restore_prev_front_app()
            _ACTIVE_LAST_UI.pop("open_pid", None)
            _ACTIVE_LAST_UI.pop("open_wid", None)
            _trace_step("nsopenpanel_attached_end_fallback", after_cnt=cnt_end)
            return True, ""
        if cnt_end > before_chip_count:
            rm_wrong_end = next(
                (
                    e for e in end_els
                    if not _is_sidebar_el(e)
                    and _el_role(e) in FOLDER_BTN_ROLES
                    and _el_label(e).lower() in ("remove", "移除")
                    and e.get("element_token")
                ),
                None,
            )
            if rm_wrong_end is not None:
                cua_call(
                    "click",
                    {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": str(rm_wrong_end["element_token"]), "session": session},
                    timeout_s=6.0,
                )
                time.sleep(0.18)
    still_open_end = _find_open_panel()
    _trace_step(
        "nsopenpanel_verify_failed",
        after_cnt=cnt_ns,
        panel_still_open=bool(still_open_end),
        buttons_after=_format_observed_buttons(end_els) if ok_end else "unreadable",
    )
    if still_open_end is not None:
        _panel_action(
            "press_key",
            {"key": "escape", "session": session},
            target_pid=open_pid,
            target_wid=open_wid,
            prefer_fg=True,
            timeout_s=5.0,
        )
    _restore_prev_front_app()
    return False, f"folder_chip_verify_failed:{folder_path}"


def _ensure_sidebar_expanded(pid: int, win_id: int, session: str) -> bool:
    """Attempt to expand a collapsed Gemini.app left sidebar via Toggle Sidebar button or View menu."""
    ok_ts, ts_els, _ = _read_elements(
        pid,
        win_id,
        session,
        query="Toggle Sidebar|Show Sidebar|切换侧边栏|显示侧边栏|侧边栏",
        max_elements=60,
        timeout_ms=1500,
    )
    ts_btn = next(
        (e for e in (ts_els if ok_ts else []) if _el_role(e) in ("button", "axbutton") and e.get("element_token")),
        None,
    )
    if ts_btn is not None:
        ok_clk, _, _ = cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(ts_btn["element_token"]),
                "session": session,
            },
            timeout_s=8.0,
        )
        if ok_clk:
            time.sleep(0.35)
            return True
    for menu_path in (["View", "Show Sidebar"], ["View", "Toggle Sidebar"], ["显示", "显示边栏"], ["视图", "显示侧边栏"]):
        ok_m, _, _ = cua_call(
            "invoke_menu",
            {"pid": pid, "window_id": win_id, "path": menu_path, "session": session},
            timeout_s=5.0,
        )
        if ok_m:
            time.sleep(0.35)
            return True
    return False


def cua_direct_executor(
    job: dict[str, Any],
    prompt_path: Path,
    opts: Options,
    workspace_ctx: Optional[dict[str, Any]] = None,
) -> tuple[int, str]:
    """Pure-Python deterministic cua-driver v0.73.7+ executor (no external agy CLI needed)."""
    root = queue_root()
    jid = job["id"]
    wctx = workspace_ctx or {}
    session = str(wctx.get("cua_session") or f"qdisp-{jid}-{secrets.token_hex(3)}")
    pid = wctx.get("pid")
    win_id = wctx.get("window_id")
    before_convs: set[str] = set(wctx.get("existing_conv_ids") or set())
    initial_els: list[dict[str, Any]] = list(wctx.get("initial_elements") or [])

    if not pid or not win_id:
        resolved_pid, wins, err = _resolve_gemini_windows(session)
        if not resolved_pid or not wins:
            return 1, json.dumps({"status": "failed", "detail": f"resolve Gemini window failed: {err}"}, ensure_ascii=False)
        pid = int(resolved_pid)
        verified_wid, verified_els, err_v = _pick_verified_gemini_window(pid, wins, session)
        if verified_wid is None:
            return 1, json.dumps({"status": "failed", "detail": f"no readable Gemini.app window: {err_v}"}, ensure_ascii=False)
        win_id = verified_wid
        draft_meta: dict[str, Any] = {}
        _, _, before_convs = _inspect_window_draft_and_selected_conv(
            pid, win_id, session, out_meta=draft_meta, prefetched_els=verified_els if verified_els else None
        )
        initial_els = list(draft_meta.get("elements") or verified_els or [])

    # 0) On live cua, dismiss any lingering NSOpenPanel ('Open' / '打开') BEFORE clicking New chat
    # so modal sheets left over from an earlier attempt never swallow New chat or Task mode clicks.
    is_live_cua_exec = getattr(cua_call, "__name__", "") == "cua_call"
    if is_live_cua_exec:
        ok_pre_lw, pre_lw_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=5.0)
        stale_pre_open = next(
            (
                w
                for w in ((pre_lw_data.get("windows") or []) if ok_pre_lw else [])
                if isinstance(w, dict)
                and w.get("window_id") is not None
                and (str(w.get("title") or "") in ("Open", "打开") or w.get("identifier") == "open-panel")
            ),
            None,
        )
        if stale_pre_open is not None:
            sp_pid = int(stale_pre_open.get("pid") or pid)
            sp_wid = int(stale_pre_open["window_id"])
            cua_call(
                "press_key",
                {"target": {"kind": "window", "pid": sp_pid, "window_id": sp_wid}, "key": "escape", "session": session},
                timeout_s=5.0,
            )
            time.sleep(0.35)
            initial_els = []
            _trace_step("dismissed_pre_new_chat_open_panel", stale_pid=sp_pid, stale_wid=sp_wid)

    # 1) Open New chat (reuse workspace initial_elements snapshot when already fetched)
    if initial_els:
        ok_e, els, err_e = True, initial_els, ""
    else:
        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        time.sleep(0.08)
        ok_e, els, err_e = _read_elements(pid, win_id, session, query=_composer_query(), max_elements=1000, max_depth=13)
    if not ok_e or not els:
        return 1, json.dumps(
            {"status": "failed", "detail": f"initial AX tree empty or unreadable (els={len(els)}, err={err_e})"},
            ensure_ascii=False,
        )
    new_btn = next((e for e in els if _el_role(e) in ("button", "axbutton") and NEW_CHAT_RE.search(_el_label(e))), None)
    def _invoke_new_chat_menu() -> bool:
        for menu_path in (["File", "New Chat"], ["文件", "新对话"], ["File", "发起新对话"], ["文件", "发起新对话"]):
            ok_mc, _, _ = cua_call(
                "invoke_menu",
                {"pid": pid, "window_id": win_id, "path": menu_path, "session": session},
                timeout_s=5.0,
            )
            if ok_mc:
                time.sleep(0.25)
                return True
        return False

    used_menu_new_chat = False
    if new_btn and new_btn.get("element_token"):
        ok_nc, _, err_nc = _click_or_press_cua(pid, win_id, str(new_btn["element_token"]), session, timeout_s=10.0)
        _trace_step("new_chat_click", ok=ok_nc, err=err_nc[:120])
        if ok_nc:
            time.sleep(0.18)
        else:
            used_menu_new_chat = _invoke_new_chat_menu()
            _trace_step("new_chat_menu_fallback", ok=used_menu_new_chat)
    else:
        composer_now, _ = _find_composer_and_send(els)
        has_task_toggle = any(
            _el_ident(e) == "chat-input-mode-assign" or TASK_MODE_RE.match(_el_label(e)) for e in els
        )
        composer_val = str((composer_now or {}).get("value") or "").strip().lower()
        composer_fresh = bool(composer_now and (not composer_val or composer_val in PLACEHOLDER_HINTS))
        if not (has_task_toggle and composer_fresh):
            if _ensure_sidebar_expanded(pid, win_id, session):
                ok_sb_retry, els_sb_retry, _ = _read_elements(
                    pid, win_id, session, query=_composer_query(), max_elements=1000, max_depth=12
                )
                if ok_sb_retry and els_sb_retry:
                    els = els_sb_retry
                    new_btn = next(
                        (e for e in els if _el_role(e) in ("button", "axbutton") and NEW_CHAT_RE.search(_el_label(e))),
                        None,
                    )
            ok_nc2 = False
            if new_btn and new_btn.get("element_token"):
                ok_nc2, _, err_nc2 = _click_or_press_cua(
                    pid, win_id, str(new_btn["element_token"]), session, timeout_s=10.0
                )
                _trace_step("new_chat_click_after_expand", ok=ok_nc2, err=err_nc2[:120])
                if ok_nc2:
                    time.sleep(0.18)
            if not ok_nc2:
                used_menu_new_chat = _invoke_new_chat_menu()
                if not used_menu_new_chat:
                    return 1, json.dumps(
                        {
                            "status": "failed",
                            "detail": f"New chat button not found and composer not ready; els={len(els)}; buttons={_format_observed_buttons(els)}",
                        },
                        ensure_ascii=False,
                    )
    write_phase_atomic(root, jid, "composer_ready")

    # 2) Wait briefly for composer/Task toggle after New chat, switch to Task mode & inspect quota banner
    ok_e2, els2, md2 = False, [], ""
    task_toggle = None
    for attempt_i in range(6):
        ok_e2, els2, md2 = _read_elements(pid, win_id, session, query=_composer_query(include_sidebar=False), max_elements=1000, timeout_ms=45000, max_depth=13)
        if ok_e2:
            task_toggle = next(
                (e for e in els2 if _el_ident(e) == "chat-input-mode-assign" or TASK_MODE_RE.match(_el_label(e))),
                None,
            )
            if task_toggle or _find_folder_menu_button(els2)[0] is not None or _find_quota_banner(els2, md2):
                break
            if attempt_i == 0 and not used_menu_new_chat:
                used_menu_new_chat = _invoke_new_chat_menu()
                _trace_step("new_chat_menu_retry_when_composer_missing", ok=used_menu_new_chat)
                continue
            if attempt_i == 2 and is_live_cua_exec:
                nb_retry = next(
                    (e for e in els2 if _el_role(e) in ("button", "axbutton") and NEW_CHAT_RE.search(_el_label(e)) and e.get("element_token")),
                    None,
                )
                if nb_retry is not None:
                    _click_or_press_cua(pid, win_id, str(nb_retry["element_token"]), session, timeout_s=10.0)
                else:
                    cua_call(
                        "hotkey",
                        {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "keys": ["cmd", "shift", "o"], "session": session},
                        timeout_s=5.0,
                    )
                _trace_step("new_chat_retry_on_missing_composer", used_button=bool(nb_retry))
                time.sleep(0.25)
                continue
        if attempt_i < 5:
            time.sleep(0.18)
    if not ok_e2:
        return 1, json.dumps({"status": "failed", "detail": f"post-new-chat read failed: {md2}"}, ensure_ascii=False)
    if (
        _find_folder_menu_button(els2)[0] is None
        and task_toggle
        and task_toggle.get("element_token")
        and not _is_already_in_task_mode(task_toggle)
    ):
        ok_tt, _, err_tt = _click_or_press_cua(
            pid, win_id, str(task_toggle["element_token"]), session, timeout_s=10.0
        )
        _trace_step("task_mode_toggle", ok=ok_tt, err=err_tt[:120])
        for attempt_j in range(5):
            time.sleep(0.18)
            ok_e2, els2, md2 = _read_elements(pid, win_id, session, query=_composer_query(include_sidebar=False), max_elements=1000, timeout_ms=45000, max_depth=13)
            if ok_e2 and (_find_folder_menu_button(els2)[0] is not None or _find_quota_banner(els2, md2)):
                break

    detected_banner = _find_quota_banner(els2, md2)
    if _is_ignore_quota_enabled() and detected_banner:
        ok_hyd, els2, hyd_note = _ensure_hydrogen_model_cua(pid, win_id, session, els2)
        _trace_step("ignore_quota_hydrogen_fallback", banner=detected_banner, ok_hyd=ok_hyd, note=hyd_note)
    else:
        if detected_banner:
            return 0, json.dumps(
                {"status": "quota_exhausted", "reset_hint": detected_banner[:160], "detail": "quota banner detected"},
                ensure_ascii=False,
            )

    # 3) Attach required folders (keep Gemini.app persistently frontmost across all NSOpenPanel mounts, restoring once at end)
    req_folders = _required_folders(job)
    cleared_stale_chip = False
    has_all_files_chip = any(_is_all_files_and_folders_chip_el(e) for e in els2 if not _is_sidebar_el(e))
    init_chip_cnt = _attached_folder_chip_count(els2)
    keep_single_matching = (
        len(req_folders) == 1
        and init_chip_cnt == 1
        and _folder_chip_attached(els2, req_folders[0])
    )
    if not has_all_files_chip and init_chip_cnt >= 1 and not keep_single_matching:
        for rm_round in range(6):
            rm_btn = next(
                (
                    e
                    for e in els2
                    if not _is_sidebar_el(e)
                    and _el_role(e) in FOLDER_BTN_ROLES
                    and _is_remove_connected_folder_button(e)
                    and e.get("element_token")
                ),
                None,
            )
            if rm_btn is None:
                break
            cua_call(
                "click",
                {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": str(rm_btn["element_token"]), "session": session},
                timeout_s=8.0,
            )
            cleared_stale_chip = True
            if rm_round == 0:
                _trace_step("cleared_stale_chips", before_cnt=init_chip_cnt, buttons_before=_format_observed_buttons(els2))
            time.sleep(0.18)
            ok_rf_rm, els_rf_rm, _ = _read_elements(
                pid, win_id, session, query=_composer_query(include_sidebar=False), max_elements=800, timeout_ms=45000, max_depth=13
            )
            if ok_rf_rm and els_rf_rm:
                els2 = els_rf_rm
            if _attached_folder_chip_count(els2) == 0:
                break

    folder_focus_state: dict[str, Any] = {"prev_front_pid": None, "brought_front": False}
    pass_focus_state = getattr(_attach_one_folder_cua, "__name__", "") == "_attach_one_folder_cua"
    try:
        for idx_f, folder in enumerate(req_folders):
            pre_for_folder = els2 if (idx_f == 0 and not cleared_stale_chip) else None
            attach_kw: dict[str, Any] = {}
            if pre_for_folder is not None:
                attach_kw["pre_els"] = pre_for_folder
            if pass_focus_state:
                attach_kw["focus_state"] = folder_focus_state
            ok_f, reason_f = _attach_one_folder_cua(pid, win_id, folder, session, **attach_kw)
            if not ok_f:
                if reason_f == "quota_or_folders_disabled" or reason_f.startswith("quota_exhausted:"):
                    hint = reason_f.split(":", 1)[1].strip() if ":" in reason_f else "Folders disabled in Task mode"
                    return 0, json.dumps(
                        {"status": "quota_exhausted", "reset_hint": hint, "detail": reason_f},
                        ensure_ascii=False,
                    )
                return 1, json.dumps({"status": "failed", "detail": f"folder attach failed: {reason_f}"}, ensure_ascii=False)
    finally:
        prev_pid_restore = folder_focus_state.get("prev_front_pid")
        if folder_focus_state.get("brought_front") and isinstance(prev_pid_restore, int) and prev_pid_restore > 0 and prev_pid_restore != pid:
            with contextlib.suppress(Exception):
                cua_call("bring_to_front", {"pid": prev_pid_restore, "session": session}, timeout_s=4.0)
    write_phase_atomic(root, jid, "folder_attached")

    # 3.5) Select requested model in Choose model picker if specified on job or runtime config
    req_cua_model, _ = resolve_effective_task_model(
        str(job.get("model") or ""),
        ignore_runtime_config=bool(getattr(opts, "ignore_runtime_config", False)),
    )
    if req_cua_model:
        ok_msw, els2, detail_msw = _ensure_requested_model_cua(pid, win_id, session, req_cua_model, els2)
        if not ok_msw:
            if detail_msw.startswith("quota_exhausted:"):
                hint_m = detail_msw.split(":", 1)[1].strip()
                return 0, json.dumps(
                    {
                        "status": "quota_exhausted",
                        "code": "model_quota_exhausted",
                        "model": req_cua_model,
                        "reset_hint": hint_m,
                        "detail": hint_m,
                    },
                    ensure_ascii=False,
                )
            if detail_msw.endswith("_item_not_found") or "not found" in detail_msw.lower():
                return 1, json.dumps(
                    {
                        "status": "model_unavailable",
                        "code": "model_not_found",
                        "model": req_cua_model,
                        "detail": f"model '{req_cua_model}' not found in model selector ({detail_msw})",
                    },
                    ensure_ascii=False,
                )
            return 1, json.dumps(
                {"status": "failed", "detail": f"model switch to {req_cua_model} failed: {detail_msw}"},
                ensure_ascii=False,
            )

    # Refresh top sidebar snapshot BEFORE Step 4 inject-prompt so we don't invalidate send_tok
    ok_sb_pre, sb_pre_els, _ = _read_elements(
        pid, win_id, session, query="sidebar.conversation.", max_elements=220, timeout_ms=25000, max_depth=13
    )
    if ok_sb_pre and sb_pre_els:
        before_convs.update(
            _el_ident(e) for e in sb_pre_els if _el_ident(e).startswith("sidebar.conversation.")
        )

    # 4) Inject prompt verbatim via set_value (zero clipboard)
    inj_rc, inj_res = cmd_inject_prompt(
        argparse.Namespace(id=jid, pid=pid, window_id=win_id, element_token="", session=session)
    )
    if (inj_rc != 0 or not inj_res.get("ok")) and _is_ignore_quota_enabled():
        _ensure_hydrogen_model_cua(pid, win_id, session, els2)
        inj_rc, inj_res = cmd_inject_prompt(
            argparse.Namespace(id=jid, pid=pid, window_id=win_id, element_token="", session=session)
        )
    if inj_rc != 0 or not inj_res.get("ok"):
        return 1, json.dumps(
            {"status": "failed", "detail": f"inject-prompt failed: {inj_res.get('error')}"},
            ensure_ascii=False,
        )

    send_tok = str(inj_res.get("send_element_token") or "")
    if not send_tok:
        _, els_pre_send, _ = _read_elements(pid, win_id, session, query=_composer_query(include_sidebar=False), max_elements=800, timeout_ms=45000, max_depth=13)
        _, send_el = _find_composer_and_send(els_pre_send)
        send_tok = str((send_el or {}).get("element_token") or "")
    if not send_tok:
        return 1, json.dumps({"status": "failed", "detail": "send_button not enabled after set_value"}, ensure_ascii=False)

    # 5) Click Send & record submitted immediately (retry once on stale_element_token)
    ok_send, _, err_send = _click_or_press_cua(pid, win_id, send_tok, session, timeout_s=10.0)
    if not ok_send and "stale_element_token" in str(err_send or ""):
        _, els_retry_send, _ = _read_elements(pid, win_id, session, query=_composer_query(include_sidebar=False), max_elements=800, timeout_ms=45000, max_depth=13)
        _, retry_send_el = _find_composer_and_send(els_retry_send)
        retry_tok = str((retry_send_el or {}).get("element_token") or "")
        if retry_tok:
            send_tok = retry_tok
            ok_send, _, err_send = _click_or_press_cua(pid, win_id, send_tok, session, timeout_s=10.0)
    if not ok_send:
        return 1, json.dumps({"status": "failed", "detail": f"send click failed: {err_send}"}, ensure_ascii=False)
    write_phase_atomic(root, jid, "submitted")

    # 6) Wait for new sidebar.conversation.c_* row, then background right-click -> Rename
    parent_conv_ident = str(wctx.get("parent_conv_ident") or "")
    new_conv_ident = ""
    new_conv_row: Optional[dict[str, Any]] = None
    for _ in range(14):
        time.sleep(0.18)
        ok_sb, sb_els, _ = _read_elements(
            pid, win_id, session, query="sidebar.conversation.", max_elements=220, timeout_ms=25000, max_depth=13
        )
        if not ok_sb:
            continue
        candidates = [el for el in sb_els if _is_eligible_new_conv_row(el, before_convs, parent_conv_ident)]
        if candidates:
            selected_cand = next((el for el in candidates if el.get("selected") is True), None)
            new_conv_row = selected_cand or candidates[0]
            new_conv_ident = _el_ident(new_conv_row)
            break

    if new_conv_row is None:
        return 1, json.dumps(
            {"status": "failed", "detail": "已发送，但未在侧边栏检测到新会话行"},
            ensure_ascii=False,
        )

    conv_id = new_conv_ident.replace("sidebar.conversation.", "", 1)
    time.sleep(0.12)
    ok_ren, ren_detail, _ = _perform_sidebar_row_rename_cua(pid, win_id, new_conv_row, job["title"], session, allow_mgmt_rename=bool(job.get("allow_mgmt_title", False)))
    if ok_ren:
        write_phase_atomic(root, jid, "renamed")

    cua_out: dict[str, Any] = {
        "status": "dispatched",
        "conversation_id": conv_id,
        "title": job["title"],
        "reset_hint": "",
        "detail": f"cua pure-background dispatched ({ren_detail})",
    }
    if req_cua_model:
        cua_out["model"] = req_cua_model
    return 0, json.dumps(cua_out, ensure_ascii=False)


EXECUTOR_PROMPT = """你是 Gemini.app 纯后台派发执行器（基于 cua-driver v0.73.7+）。你的唯一任务：在不抢占用户前台焦点、不移动物理鼠标、不触碰系统剪贴板的前提下，把下面这个已经写好的任务【原样】派发到 Gemini.app，然后只返回一行 JSON 结果。
绝对不要自己去完成任务内容本身（不要改代码、不要执行任务里的命令）。

先阅读：{skill_md} 的 Workflow A（门禁、切 Task 模式、先挂目录再注入提示词、提交前核验、重命名、提取 conversation_id）。以下是本次执行的【最高优先级覆盖规则】：
1. 守护进程与工作窗口已由队列接管：
   - gemini-allow 已暂停并会在你结束后自动恢复：禁止运行 `gemini-dispatch-guard begin/end/run`，禁止运行 `quota-check`。
   - 队列已预先为你选定目标窗口：{workspace_hint}。只允许操作这一个 `window_id`，结束时不要关闭窗口、不要销毁 `agent_display` 或调用 `end_session`（队列 finally 会统一归位清理）。
2. 【硬性后台红线（cua-driver v0.73.7 闭合 Schema）】：
   - 严禁传入 `delivery_mode: "foreground"`、`foreground_fallback: true`、`bring_to_front`，严禁运行 `open -a`、`osascript ... activate`、`cliclick` 或 `pbcopy` / `Cmd+V`。
   - 所有语义操作一律传最新快照的 `element_token`（形如 `"s0000001a:12"`），禁止传已废弃的 `element_index` 或 `snapshot_id`。
   - `click`、`right_click`、`type_text`、`press_key`、`hotkey` 必须使用 `target: {{"kind": "window", "pid": PID, "window_id": WIN_ID}}`（禁止与顶层扁平 `pid`/`window_id`/`scope` 混传）；`get_window_state` 与 `set_value` 则只传顶层 `pid`（及 `window_id`），不传 `target`。
3. 新建对话、切 Task 模式与挂载目录：
   - 在新建的干净对话中，先后台点击 `chat-input-mode-assign`（`Task` / `分配任务`），检查未出现额度耗尽横幅且 `Folders` 为 `enabled=true`。
   - 必须挂载 {dir_desc}（禁止调用 `bring_to_front`，直接在后台 `click` `Folders` 按钮并从最近目录项后台点击选择；仅当目录不在列表中弹出独立 `NSOpenPanel` 时，允许对该面板发送路径选择）。校验目录芯片存在后，运行 `{queue_script} phase {job_id} folder_attached`。
4. 零剪贴板原样注入提示词（替代旧版 pbcopy + Cmd+V）：
   - 提示词已保存在 `{prompt_file}`。挂载目录芯片成功后，直接执行以下命令完成逐字节后台 `AXValue` 直写与首尾核验（该命令会自动记录 `pasted` 阶段并返回 `send_element_token`）：
     `{queue_script} inject-prompt {job_id} --pid <PID> --window-id <WIN_ID> --session {cua_session}`
   - 严禁读取提示词自己重打或改写，严禁调用 `pbcopy` 或 `clipboard_write`。
5. 纯后台提交与重命名：
   - 使用 `inject-prompt` 返回的 `send_element_token`（或最新 `get_window_state` 查到的发送按钮 `element_token`）执行后台 `click`。
   - 点击发送按钮成功后，立刻运行：`{queue_script} phase {job_id} submitted`。
   - 随后在侧边栏对该会话执行后台重命名为：`{title}`（后台 `right_click` 会话 `element_token` -> 后台 `click` 重命名菜单项 -> `set_value` 写入标题 -> 窗口级后台 `press_key` `"return"`），重命名成功后运行：`{queue_script} phase {job_id} renamed`。
6. 若检测到 Task 额度耗尽（横幅/Folders 被禁用），立即停止，不要回退到本地执行，返回 `status="quota_exhausted"` 并在 `reset_hint` 里写恢复时间原文。
7. 不要登记 `gemini-task-tracker`（队列会登记）；不要启动任何定时巡检；如果已经点击过发送，绝对不要再次点击发送，任何后续失败都必须在 `detail` 中注明“已发送”。

最后只输出一行 JSON（不要 Markdown、不要多余文字）：
{{"status":"dispatched|quota_exhausted|failed","conversation_id":"c_...","title":"最终侧边栏标题","reset_hint":"","detail":"一句话"}}

任务元数据：job_id={job_id}；工作目录={dir}；分支={branch}
"""


def build_executor_prompt(job: dict[str, Any], prompt_path: Path, workspace_ctx: Optional[dict[str, Any]] = None) -> str:
    extra = [d for d in job.get("extra_dirs", []) if d]
    if job.get("needs_home"):
        dir_desc = f"主目录 ~（{Path.home()}）" + (
            f" 以及目标工作区 {job['dir']}" if norm_dir(job["dir"]) != norm_dir(str(Path.home())) else ""
        )
    else:
        dir_desc = f"目标目录 {job['dir']}"
    if extra:
        dir_desc += "，另外 " + "、".join(extra)

    wctx = workspace_ctx or {}
    cua_session = str(wctx.get("cua_session") or f"qdisp-{job['id']}")
    if wctx.get("pid") and wctx.get("window_id"):
        if wctx.get("secondary_window"):
            park_note = "专用副窗口，已停靠离屏 agent_display" if wctx.get("parked") else "专用副窗口"
        else:
            park_note = "已移入离屏虚拟显示器 agent_display" if wctx.get("parked") else "保持原地后台模式（结束后自动切回父会话）"
        workspace_hint = (
            f"Gemini.app pid={wctx['pid']}, window_id={wctx['window_id']}, "
            f"session={cua_session}（{park_note}）"
        )
    else:
        workspace_hint = (
            f"请先通过 launch_app({{\"bundle_id\":\"{GEMINI_BUNDLE_ID}\"}}) 获取 pid 与主窗口 window_id（跳过设置窗），"
            f"session={cua_session}"
        )

    return EXECUTOR_PROMPT.format(
        skill_md=str(skill_md_path()),
        prompt_file=str(prompt_path),
        dir_desc=dir_desc,
        title=job["title"],
        job_id=job["id"],
        dir=job["dir"],
        branch=job.get("branch") or "-",
        workspace_hint=workspace_hint,
        cua_session=cua_session,
        queue_script=str(Path(__file__).resolve()),
    )


OPT_IN_CUA_FALLBACK_CODES = {
    "need_open_panel",
    "menu_not_found",
    "sidebar_row_not_found",
    "ax_failed",
    "no_chat_window",
    "gemini_not_running",
    "accessibility_not_trusted",
    "native_ax_unavailable",
    "native_ax_timeout",
}
# Default `--backend auto` runs 100% closed-loop on `native-ax` once `gemini-allow` supports `--window-ids`.
# Transitional / opt-in downgrade is enabled when `queue-config.json` sets `allow_cua_fallback: true`,
# `GEMINI_QUEUE_ALLOW_CUA_FALLBACK=1`, or the on-disk `gemini-allow` binary predates `--window-ids`.
NATIVE_AX_FALLBACK_CODES: set[str] = set()
_GEMINI_ALLOW_CAP_CACHE: dict[tuple[str, int], bool] = {}


def gemini_allow_supports_window_ids() -> bool:
    """Return True when the installed `gemini-allow` binary supports `--window-ids` (post-2723998 native-ax)."""
    bin_path = resolve_gemini_allow_bin()
    if not bin_path:
        return False
    try:
        st = os.stat(bin_path)
        mtime_ns = st.st_mtime_ns
    except FileNotFoundError:
        # Synthetic unit-test mock paths (e.g. '/usr/local/bin/gemini-allow') default to modern capabilities.
        return True
    except OSError:
        mtime_ns = 0
    cache_key = (bin_path, mtime_ns)
    if mtime_ns and cache_key in _GEMINI_ALLOW_CAP_CACHE:
        return _GEMINI_ALLOW_CAP_CACHE[cache_key]
    supported = False
    try:
        proc = subprocess.run(
            [bin_path, "--help"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        blob = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        supported = "--window-ids" in blob
    except Exception:
        supported = False
    if mtime_ns:
        _GEMINI_ALLOW_CAP_CACHE[cache_key] = supported
    return supported


def resolve_effective_allow_cua_fallback(*, ignore_runtime_config: bool = False) -> tuple[bool, str]:
    raw_env = (os.environ.get("GEMINI_QUEUE_ALLOW_CUA_FALLBACK") or "").strip().lower()
    if raw_env in ("1", "true", "yes", "on"):
        return True, "env"
    if raw_env in ("0", "false", "no", "off"):
        return False, "env"
    if not ignore_runtime_config and load_runtime_config().get("allow_cua_fallback") is True:
        return True, "queue_config"
    if resolve_gemini_allow_bin() and not gemini_allow_supports_window_ids():
        return True, "legacy_gemini_allow_binary"
    return False, "default_pure_native_ax"


def _format_native_ax_fallback_diag(parsed: dict[str, Any], raw_out: str = "") -> str:
    code = parsed.get("code")
    detail = str(
        parsed.get("detail")
        or parsed.get("error")
        or extract_executor_error(raw_out)
        or ""
    ).strip().replace("\n", " ")[:240]
    if detail:
        return f"code={code} detail={detail!r}"
    return f"code={code}"


def should_fallback_native_ax_to_cua(requested_backend: str, error_code: str) -> bool:
    if probe_screen_locked():
        return False
    req = (requested_backend or "auto").strip().lower()
    code = (error_code or "").strip()
    if req != "auto" or not code:
        return False
    allow_fb, _ = resolve_effective_allow_cua_fallback()
    if allow_fb:
        return (code in OPT_IN_CUA_FALLBACK_CODES or code in NATIVE_AX_FALLBACK_CODES) and bool(resolve_cua_bin())
    return (code in NATIVE_AX_FALLBACK_CODES) and bool(resolve_cua_bin())


def resolve_executor_backend(requested: str = "auto") -> str:
    req = (requested or "auto").strip().lower()
    if req in ("native-ax", "cua", "agy"):
        return req
    if resolve_gemini_allow_bin():
        return "native-ax"
    if resolve_cua_bin():
        return "cua"
    return "agy"


def _run_gemini_allow_json(args: list[str], timeout_s: float = 25.0) -> tuple[int, dict[str, Any], str]:
    bin_path = resolve_gemini_allow_bin()
    if not bin_path:
        return 1, {"ok": False, "code": "native_ax_unavailable", "error": "gemini-allow binary not found"}, "gemini-allow not found"
    env = os.environ.copy()
    cur_home = env.get("HOME", "")
    if "/.gemini/users/" in cur_home:
        env["HOME"] = str(_real_user_home())
    env.setdefault("GEMINI_DISPATCH_STATE_DIR", str(state_dir_path()))
    try:
        proc = subprocess.run(
            [bin_path] + args,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return 124, {"ok": False, "code": "native_ax_timeout", "error": f"gemini-allow {' '.join(args[:2])} timed out"}, "timeout"
    except Exception as exc:
        return 1, {"ok": False, "code": "native_ax_unavailable", "error": str(exc)}, str(exc)
    parsed = _parse_json_dict(proc.stdout) or {}
    err = str(parsed.get("error") or proc.stderr or "").strip()
    return proc.returncode, parsed, err


def _run_gemini_allow_with_focus_policy(
    base_args: list[str],
    job: dict[str, Any],
    *,
    timeout_s: float,
) -> tuple[int, dict[str, Any], str, bool]:
    """Run gemini-allow with --no-focus-steal first; retry with --allow-focus-steal only when urgent or user is idle."""
    idle_before = probe_idle_seconds()
    rc, data, err = _run_gemini_allow_json(list(base_args) + ["--no-focus-steal"], timeout_s=timeout_s)
    code = str(data.get("code") or "")
    if code == "needs_focus":
        if probe_screen_locked():
            return (
                1,
                {
                    "ok": False,
                    "status": "deferred_needs_focus",
                    "code": "needs_focus",
                    "detail": "screen_locked: background AX requires focus (e.g. NSOpenPanel/modal), deferred until unlock",
                },
                err,
                True,
            )
        idle_after = probe_idle_seconds()
        eff_idle = max(idle_before, idle_after)
        if bool(job.get("urgent")) or eff_idle >= FOCUS_ELEVATION_MIN_IDLE_SEC:
            log(f"QUEUE focus-elevate {job.get('id', '?')} idle={eff_idle:.1f}s urgent={bool(job.get('urgent'))}")
            rc, data, err = _run_gemini_allow_json(list(base_args) + ["--allow-focus-steal"], timeout_s=timeout_s)
        else:
            return (
                1,
                {
                    "ok": False,
                    "status": "deferred_needs_focus",
                    "code": "needs_focus",
                    "detail": f"deferred to avoid stealing focus (idle={eff_idle:.1f}s < {FOCUS_ELEVATION_MIN_IDLE_SEC:.0f}s)",
                },
                err,
                True,
            )
    elif rc != 0 and code in ("empty_ax_tree", "no_window", "no_chat_window") and probe_screen_locked():
        return (
            1,
            {
                "ok": False,
                "status": "deferred_needs_focus",
                "code": code,
                "detail": f"screen_locked: {code}, deferred until display/AX ready",
            },
            err,
            True,
        )
    return rc, data, err, False


def native_ax_dispatch_executor(
    job: dict[str, Any],
    prompt_path: Path,
    opts: Options,
) -> tuple[int, str]:
    req_folders = _required_folders(job)
    logical_norm = norm_dir(str(job["dir"]))
    exec_dir = resolve_execution_mount_dir(job) or str(job["dir"])
    exec_norm = norm_dir(exec_dir)
    home_norm = norm_dir(str(_real_user_home()))
    req_model, _ = resolve_effective_task_model(
        str(job.get("model") or ""),
        ignore_runtime_config=bool(getattr(opts, "ignore_runtime_config", False)) or bool(job.get("allow_mgmt_title")),
    )
    args = [
        "--ax-dispatch",
        "--dir",
        exec_dir,
        "--title",
        str(job["title"]),
        "--prompt-file",
        str(prompt_path),
    ]
    if req_model:
        args.extend(["--model", req_model])
    if job.get("pin_after_dispatch"):
        args.append("--pin")
    if not bool(job.get("needs_home", True)):
        args.append("--no-home")
    for rf in req_folders:
        rf_norm = norm_dir(rf)
        if rf_norm in (exec_norm, logical_norm, home_norm):
            continue
        if not Path(rf_norm).is_dir():
            continue
        args.extend(["--extra-dir", rf_norm])
    rc, data, err, deferred_focus = _run_gemini_allow_with_focus_policy(args, job, timeout_s=180.0)
    if deferred_focus:
        return 1, json.dumps(data, ensure_ascii=False)
    status = str(data.get("status") or "")
    eff_model_out = str(data.get("model") or req_model or "").strip()
    if rc == 0 and status == "dispatched":
        canonical_title = str(job["title"])
        renamed_ok = bool(data.get("renamed", True))
        out_payload: dict[str, Any] = {
            "status": "dispatched",
            "conversation_id": str(data.get("conversation_id") or ""),
            "title": canonical_title,
            "renamed": renamed_ok,
            "rename_error": "" if renamed_ok else str(data.get("rename_error") or "rename failed"),
            "observed_title": str(data.get("observed_title") or ""),
            "backend": "native-ax",
        }
        if eff_model_out:
            out_payload["model"] = eff_model_out
        return 0, json.dumps(out_payload, ensure_ascii=False)
    nat_err = str(data.get("detail") or data.get("error") or err or "").strip()
    nat_code = str(data.get("code") or "ax_failed")
    if status == "quota_exhausted" or nat_code in ("quota_exhausted", "model_quota_exhausted"):
        q_payload: dict[str, Any] = {
            "status": "quota_exhausted",
            "code": nat_code if nat_code in ("quota_exhausted", "model_quota_exhausted") else "quota_exhausted",
            "reset_hint": nat_err or "quota exhausted",
            "detail": nat_err or "quota exhausted",
        }
        if eff_model_out:
            q_payload["model"] = eff_model_out
        return 1, json.dumps(q_payload, ensure_ascii=False)
    if status == "model_unavailable" or nat_code == "model_not_found":
        mu_payload: dict[str, Any] = {
            "status": "model_unavailable",
            "code": "model_not_found",
            "detail": nat_err or f"model '{eff_model_out or 'requested'}' not found in model selector",
        }
        if eff_model_out:
            mu_payload["model"] = eff_model_out
        return 1, json.dumps(mu_payload, ensure_ascii=False)
    if status == "deferred_user_draft" or nat_code == "deferred_user_draft":
        return 1, json.dumps(
            {"status": "deferred_user_draft", "code": "deferred_user_draft", "detail": nat_err or "unsent user draft"},
            ensure_ascii=False,
        )
    nat_phase = str(data.get("phase") or "").strip()
    fail_payload: dict[str, Any] = {
        "status": "failed",
        "code": nat_code,
        "detail": nat_err or f"native-ax dispatch failed (rc={rc})",
    }
    if nat_code == "post_send_sidebar_missing" or nat_phase in POST_SEND_PHASES:
        fail_payload["phase"] = nat_phase if nat_phase in POST_SEND_PHASES else "submitted"
    return 1, json.dumps(fail_payload, ensure_ascii=False)


def native_ax_rename_executor(job: dict[str, Any], opts: Options) -> tuple[int, str]:
    _ = opts
    conv_id = str(job.get("conversation_id") or "").strip()
    match_title = str(job.get("match_title") or "").strip()
    target_title = str(job.get("title") or "").strip()
    args = ["--ax-rename", "--title", target_title]
    if conv_id:
        args.extend(["--conv-id", conv_id])
    if match_title:
        args.extend(["--match-title", match_title])
    if job.get("allow_mgmt_rename"):
        args.append("--allow-mgmt-rename")
    if job.get("allow_retire_mgmt"):
        args.append("--allow-retire-mgmt")
    if job.get("pin_action") in ("pin", "unpin"):
        args.append(f"--{job['pin_action']}")
    rc, data, err, deferred_focus = _run_gemini_allow_with_focus_policy(args, job, timeout_s=75.0)
    if deferred_focus:
        return 1, json.dumps(data, ensure_ascii=False)
    if rc == 0 and data.get("ok"):
        return 0, json.dumps(
            {
                "status": "renamed",
                "conversation_id": str(data.get("conversation_id") or conv_id),
                "title": str(data.get("title") or target_title),
                "backend": "native-ax",
            },
            ensure_ascii=False,
        )
    nat_rn_err = str(data.get("detail") or data.get("error") or err or "").strip()
    return 1, json.dumps(
        {
            "status": "failed",
            "code": str(data.get("code") or "ax_failed"),
            "detail": nat_rn_err or f"native-ax rename failed (rc={rc})",
        },
        ensure_ascii=False,
    )


def native_ax_delete_executor(job: dict[str, Any], opts: Options) -> tuple[int, str]:
    _ = opts
    conv_id = str(job.get("conversation_id") or "").strip()
    match_title = str(job.get("match_title") or "").strip()
    prefixes = [str(p).strip() for p in (job.get("prefixes") or []) if str(p).strip()]
    allow_untagged = bool(job.get("allow_untagged", False))
    allow_retire_mgmt = bool(job.get("allow_retire_mgmt", False))
    max_delete = max(1, int(job.get("max_delete") or 50))

    if not prefixes:
        if conv_id and _conversation_exists_in_local_db(conv_id) is False:
            return 0, json.dumps(
                {
                    "status": "deleted",
                    "conversation_id": conv_id,
                    "title": match_title,
                    "deleted_count": 0,
                    "deleted": [],
                    "idempotent": True,
                    "detail": f"conversation {conv_id!r} absent from local ChatInfo2.store; idempotently converged",
                },
                ensure_ascii=False,
            )
        args = ["--ax-delete"]
        if conv_id:
            args.extend(["--conv-id", conv_id])
        if match_title:
            args.extend(["--match-title", match_title])
        if allow_untagged:
            args.append("--allow-untagged")
        if allow_retire_mgmt:
            args.append("--allow-retire-mgmt")
        rc, data, err, deferred_focus = _run_gemini_allow_with_focus_policy(args, job, timeout_s=60.0)
        if deferred_focus:
            return 1, json.dumps(data, ensure_ascii=False)
        if not (rc == 0 and data.get("ok")) and str(data.get("code") or "") in ("menu_not_found", "sidebar_row_not_found"):
            _, pos_before, _ = _run_gemini_allow_json(["--sidebar-scroll", "read"], timeout_s=5.0)
            orig_pos = pos_before.get("pos") if isinstance(pos_before, dict) and pos_before.get("ok") else None
            try:
                for scroll_pos in ("0.45", "0.80", "1.0", "0.0"):
                    _run_gemini_allow_json(["--sidebar-scroll", scroll_pos], timeout_s=5.0)
                    time.sleep(0.18)
                    rc, data, err, deferred_focus = _run_gemini_allow_with_focus_policy(args, job, timeout_s=60.0)
                    if deferred_focus:
                        return 1, json.dumps(data, ensure_ascii=False)
                    if rc == 0 and data.get("ok"):
                        break
                    if str(data.get("code") or "") not in ("menu_not_found", "sidebar_row_not_found"):
                        break
            finally:
                if orig_pos is not None:
                    _run_gemini_allow_json(["--sidebar-scroll", str(orig_pos)], timeout_s=5.0)
        if rc == 0 and data.get("ok"):
            return 0, json.dumps(
                {
                    "status": "deleted",
                    "conversation_id": str(data.get("conversation_id") or conv_id),
                    "title": str(data.get("title") or match_title),
                    "deleted_count": int(data.get("deleted_count", 1)),
                    "deleted": list(data.get("deleted") or []),
                    "backend": "native-ax",
                },
                ensure_ascii=False,
            )
        nat_del_err = str(data.get("detail") or data.get("error") or err or "").strip()
        return 1, json.dumps(
            {
                "status": "failed",
                "code": str(data.get("code") or "ax_failed"),
                "detail": nat_del_err or f"native-ax delete failed (rc={rc})",
            },
            ensure_ascii=False,
        )

    # Batch prefix delete using --list-sidebar --ensure-window + per-row --ax-delete
    rc_ls, ls_data, ls_err = _run_gemini_allow_json(["--list-sidebar", "--ensure-window"], timeout_s=60.0)
    if rc_ls != 0 or not ls_data.get("ok"):
        nat_ls_err = str(ls_data.get("detail") or ls_data.get("error") or ls_err or "").strip()
        return 1, json.dumps(
            {"status": "failed", "code": str(ls_data.get("code") or "ax_failed"), "detail": nat_ls_err or "list-sidebar failed"},
            ensure_ascii=False,
        )
    raw_rows = ls_data.get("rows") or []
    if not raw_rows:
        return 1, json.dumps({"status": "failed", "code": "ax_failed", "detail": "empty_sidebar_read"}, ensure_ascii=False)

    root = queue_root()
    batch_started_at = time.time()
    deleted: list[dict[str, str]] = []
    seen_cids: set[str] = set()
    skipped_protected = 0
    attempted_rows = 0
    consecutive_failures = 0

    def _delete_matching_rows_in_snapshot(pass_rows: list[dict[str, Any]]) -> tuple[Optional[tuple[int, str]], int]:
        nonlocal skipped_protected, attempted_rows, consecutive_failures
        deleted_in_pass = 0
        for row in pass_rows:
            if len(deleted) >= max_delete:
                return None, deleted_in_pass
            if deleted or attempted_rows > 0:
                yield_reason = _should_yield_delete_batch(root, opts, batch_started_at)
                if yield_reason:
                    return (
                        0,
                        json.dumps(
                            {
                                "status": "yielded",
                                "deleted_count": len(deleted),
                                "deleted": deleted,
                                "detail": yield_reason,
                            },
                            ensure_ascii=False,
                        ),
                    ), deleted_in_pass
            cid = str(row.get("conversation_id") or "").strip()
            if not cid or cid in seen_cids:
                continue
            raw_lbl = str(row.get("raw_label") or row.get("title") or "").strip()
            clean = _clean_sidebar_label(raw_lbl)
            if not any(clean.startswith(p) for p in prefixes):
                continue
            ok_safe, _ = _check_row_delete_safety({"identifier": f"sidebar.conversation.{cid}", "label": raw_lbl})
            if not ok_safe:
                skipped_protected += 1
                continue
            seen_cids.add(cid)
            attempted_rows += 1
            rc_d, d_data, d_err, deferred_focus = _run_gemini_allow_with_focus_policy(
                ["--ax-delete", "--conv-id", cid], job, timeout_s=45.0
            )
            if deferred_focus:
                if deleted:
                    return (
                        0,
                        json.dumps(
                            {
                                "status": "yielded",
                                "deleted_count": len(deleted),
                                "deleted": deleted,
                                "detail": str(d_data.get("detail") or "deferred_needs_focus"),
                            },
                            ensure_ascii=False,
                        ),
                    ), deleted_in_pass
                return (1, json.dumps(d_data, ensure_ascii=False)), deleted_in_pass
            if rc_d == 0 and d_data.get("ok"):
                deleted.append({"conversation_id": cid, "title": clean})
                deleted_in_pass += 1
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                last_row_error = str(d_data.get("detail") or d_data.get("error") or d_err or f"rc={rc_d}").strip()
                if consecutive_failures >= 3 and not deleted:
                    return (
                        1,
                        json.dumps(
                            {
                                "status": "failed",
                                "code": str(d_data.get("code") or "ax_failed"),
                                "detail": last_row_error or "repeated native-ax delete row failures",
                            },
                            ensure_ascii=False,
                        ),
                    ), deleted_in_pass
        return None, deleted_in_pass

    early_ret, _ = _delete_matching_rows_in_snapshot(raw_rows)
    if early_ret is not None:
        return early_ret

    if len(deleted) < max_delete:
        rc_rd, pos_before, _ = _run_gemini_allow_json(["--sidebar-scroll", "read"], timeout_s=5.0)
        if rc_rd == 0 and isinstance(pos_before, dict) and pos_before.get("ok"):
            orig_pos = pos_before.get("pos")
            try:
                for scroll_pos in ("0.0", "0.18", "0.36", "0.54", "0.72", "0.90", "1.0"):
                    if len(deleted) >= max_delete:
                        break
                    if deleted or attempted_rows > 0:
                        yield_reason = _should_yield_delete_batch(root, opts, batch_started_at)
                        if yield_reason:
                            return 0, json.dumps(
                                {
                                    "status": "yielded",
                                    "deleted_count": len(deleted),
                                    "deleted": deleted,
                                    "detail": yield_reason,
                                },
                                ensure_ascii=False,
                            )
                    rc_sc, sc_data, _ = _run_gemini_allow_json(["--sidebar-scroll", scroll_pos], timeout_s=5.0)
                    if rc_sc != 0 or not sc_data.get("ok"):
                        break
                    time.sleep(0.18)
                    for _pass_idx in range(3):
                        if len(deleted) >= max_delete:
                            break
                        rc_ls2, ls_data2, _ = _run_gemini_allow_json(["--list-sidebar"], timeout_s=30.0)
                        if rc_ls2 != 0 or not ls_data2.get("ok"):
                            break
                        pass_rows = ls_data2.get("rows") or []
                        if not pass_rows:
                            break
                        early_ret2, deleted_in_pass = _delete_matching_rows_in_snapshot(pass_rows)
                        if early_ret2 is not None:
                            return early_ret2
                        if deleted_in_pass <= 0:
                            break
            finally:
                if orig_pos is not None:
                    _run_gemini_allow_json(["--sidebar-scroll", str(orig_pos)], timeout_s=5.0)

    return 0, json.dumps(
        {
            "status": "deleted",
            "deleted_count": len(deleted),
            "deleted": deleted,
            "skipped_protected": skipped_protected,
            "backend": "native-ax",
        },
        ensure_ascii=False,
    )


def _agy_base_cmd(prompt: str, effort: str, timeout_s: int, model: str) -> list[str]:
    cmd = [
        os.environ.get("GEMINI_QUEUE_AGY_BIN", "agy"),
        "-p",
        prompt,
        "--output-format",
        "json",
        "--effort",
        effort,
        "--print-timeout",
        f"{timeout_s}s",
        "--json-schema",
        json.dumps(RESULT_SCHEMA),
    ]
    mode = os.environ.get("GEMINI_QUEUE_AGY_MODE", "").strip()
    if mode:
        cmd += ["--mode", mode]
    if os.environ.get("GEMINI_QUEUE_AGY_SKIP_PERMS", "1") != "0":
        cmd.append("--dangerously-skip-permissions")
    if model:
        cmd += ["--model", model]
    return cmd


def agy_executor(
    job: dict[str, Any],
    prompt_path: Path,
    opts: Options,
    workspace_ctx: Optional[dict[str, Any]] = None,
) -> tuple[int, str]:
    cmd = _agy_base_cmd(build_executor_prompt(job, prompt_path, workspace_ctx), opts.effort, opts.exec_timeout, opts.model)
    extra = os.environ.get("GEMINI_QUEUE_AGY_EXTRA_ARGS", "").split()
    cmd += extra
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=opts.exec_timeout + 60)
    except subprocess.TimeoutExpired as exc:
        return 124, (exc.stdout or "") if isinstance(exc.stdout, str) else ""
    except OSError as exc:
        return 127, f"executor error: {exc}"
    return res.returncode, res.stdout


def dispatch_executor(
    job: dict[str, Any],
    prompt_path: Path,
    opts: Options,
    workspace_ctx: Optional[dict[str, Any]] = None,
) -> tuple[int, str]:
    backend = resolve_executor_backend(opts.backend)
    if backend == "native-ax":
        return native_ax_dispatch_executor(job, prompt_path, opts)
    if backend == "cua":
        return cua_direct_executor(job, prompt_path, opts, workspace_ctx)
    return agy_executor(job, prompt_path, opts, workspace_ctx)


def _first_json_object(s: str) -> Optional[dict[str, Any]]:
    start = s.find("{")
    end = s.rfind("}")
    while start != -1 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        start = s.find("{", start + 1)
    return None


def extract_executor_error(stdout: str) -> str:
    text = (stdout or "").strip()
    if not text:
        return ""
    top = _first_json_object(text)
    if isinstance(top, dict):
        if top.get("error"):
            return str(top["error"]).strip()
        denied = top.get("denied_actions")
        if isinstance(denied, list) and denied:
            names = [
                str(a.get("display_name") or a.get("action") or a) if isinstance(a, dict) else str(a) for a in denied
            ]
            return "denied_actions: " + ", ".join(names)
    return ""


def parse_executor_output(stdout: str) -> Optional[dict[str, Any]]:
    """Accept raw result JSON, structured_output, or agy `--output-format json` envelope."""
    text = (stdout or "").strip()
    if not text:
        return None
    top = _first_json_object(text)
    if top is None:
        return None
    valid = ("dispatched", "renamed", "deleted", "sent", "busy_streaming", "yielded", "quota_exhausted", "model_unavailable", "deferred_user_draft", "deferred_needs_focus", "failed")
    if "status" in top and top.get("status") in valid:
        return top
    structured = top.get("structured_output")
    if isinstance(structured, dict) and structured.get("status") in valid:
        return structured
    inner = top.get("response")
    if isinstance(inner, str):
        obj = _first_json_object(inner)
        if obj and obj.get("status") in valid:
            return obj
    if isinstance(inner, dict) and inner.get("status") in valid:
        return inner
    return None


# --------------------------------------------------------------------------- worker


def _defer_job_for_needs_focus(
    root: Path,
    job: dict[str, Any],
    detail: str,
    *,
    kind: Optional[str] = None,
) -> dict[str, Any]:
    jid = job["id"]
    delay_s = 30.0 if ("screen_locked:" in detail or probe_screen_locked()) else 15.0
    with queue_lock(root):
        job["not_before"] = time.time() + delay_s
        add_history(job, "deferred_needs_focus", detail)
        move_job(root, job, "running", "pending")
        cleanup_sidecars(root, jid)
    log(f"QUEUE deferred-needs-focus {jid} detail={detail}")
    out: dict[str, Any] = {"id": jid, "outcome": "deferred_needs_focus"}
    if kind:
        out["kind"] = kind
    return out


def backoff_seconds(attempts: int) -> float:
    return float(min(1800, 60 * (2 ** max(attempts - 1, 0))))


def fail_or_retry(root: Path, job: dict[str, Any], src: str, reason: str) -> str:
    job["attempts"] = int(job.get("attempts", 0)) + 1
    add_history(job, "attempt_failed", reason)
    if job["attempts"] >= int(job.get("max_attempts", DEFAULT_MAX_ATTEMPTS)):
        job["finished_at"] = time.time()
        job["failure"] = reason
        with queue_lock(root):
            move_job(root, job, src, "failed")
            cleanup_sidecars(root, job["id"])
        log(f"QUEUE failed {job['id']} attempts={job['attempts']} reason={reason}")
        return "failed"
    job["not_before"] = time.time() + backoff_seconds(job["attempts"])
    with queue_lock(root):
        move_job(root, job, src, "pending")
        cleanup_sidecars(root, job["id"])
    log(f"QUEUE retry-later {job['id']} attempts={job['attempts']} reason={reason}")
    return "retry"


def recover_orphans(root: Path) -> list[dict[str, str]]:
    """Called while holding the worker lock: any running/ job is an orphan of a dead worker."""
    out: list[dict[str, str]] = []
    for job in list_jobs(root, "running"):
        phase = read_phase(root, job["id"])
        if phase in POST_SEND_PHASES:
            job["failure"] = f"orphaned after send (phase={phase}); verify the Gemini sidebar before retry"
            add_history(job, "needs_review", job["failure"])
            move_job(root, job, "running", "review")
            cleanup_sidecars(root, job["id"])
            log(f"QUEUE review {job['id']} orphaned phase={phase}")
            out.append({"id": job["id"], "to": "review"})
        else:
            to = fail_or_retry(root, job, "running", f"orphaned (phase={phase or 'none'})")
            out.append({"id": job["id"], "to": "pending" if to == "retry" else "failed"})
    return out


def register_in_tracker(job: dict[str, Any], conversation_id: str, title: str) -> dict[str, Any]:
    if tracker is None:
        raise RuntimeError("gemini_task_tracker module unavailable")
    with _with_tracker_state_dir():
        return tracker.register_task_entry(
            conversation_id=conversation_id,
            title=title,
            worktree=job.get("dir", ""),
            branch=job.get("branch", ""),
            owner=job.get("owner") or "dispatch-queue",
            status="进行中",
            notes=f"queue:{job['id']}",
        )


def model_blocks_path() -> Path:
    return state_dir_path() / MODEL_BLOCKS_FILENAME


def guard_yield_until_path() -> Path:
    return state_dir_path() / "guard-yield.until"


def _effective_job_model(job: dict[str, Any], *, ignore_runtime_config: bool = False) -> str:
    eff_m, _ = resolve_effective_task_model(
        str(job.get("model") or ""),
        ignore_runtime_config=ignore_runtime_config or bool(job.get("allow_mgmt_title")),
    )
    return eff_m


def _normalize_block_model_key(raw_model: str) -> str:
    s = str(raw_model or "").strip()
    if not s or s == "__default__":
        return "__default__"
    try:
        norm_m = normalize_gemini_model(s)
    except ValueError:
        return s.lower()
    return norm_m or "__default__"


def load_active_model_blocks(*, now: Optional[float] = None) -> dict[str, dict[str, Any]]:
    """Return active per-model blocks keyed by model name ('carbon', 'neon', ..., or '__default__')."""
    cur_now = time.time() if now is None else float(now)
    raw = read_json(model_blocks_path())
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, dict):
        return {}
    qdata = read_json(state_dir_path() / "gemini-quota-state.json") or {}
    cleared_at = 0.0
    if not bool(qdata.get("exhausted")):
        with contextlib.suppress(TypeError, ValueError):
            cleared_at = float(qdata.get("cleared_at") or 0.0)
    active: dict[str, dict[str, Any]] = {}
    for k, entry in models.items():
        if not isinstance(entry, dict):
            continue
        reason = str(entry.get("reason") or "").strip()
        if not reason:
            continue
        with contextlib.suppress(TypeError, ValueError):
            blocked_at = float(entry.get("blocked_at") or 0.0)
            if reason == "quota_exhausted" and cleared_at > blocked_at:
                continue
        cd_until = 0.0
        with contextlib.suppress(TypeError, ValueError):
            cd_until = float(entry.get("cooldown_until") or 0.0)
        if cd_until > 0 and cd_until <= cur_now:
            continue
        active[str(k)] = dict(entry)
    return active


def mark_model_blocked(
    model: str,
    *,
    reason: str,
    detail: str = "",
    job_id: str = "",
    cooldown_sec: Optional[float] = None,
) -> dict[str, Any]:
    key = _normalize_block_model_key(model)
    now_ts = time.time()
    eff_cd = float(
        cooldown_sec
        if cooldown_sec is not None
        else (DEFAULT_MODEL_NOT_FOUND_COOLDOWN_SEC if reason == "model_not_found" else DEFAULT_MODEL_QUOTA_COOLDOWN_SEC)
    )
    entry: dict[str, Any] = {
        "model": key,
        "reason": reason,
        "detail": str(detail or "")[:240],
        "blocked_at": now_ts,
        "cooldown_until": (now_ts + eff_cd) if eff_cd > 0 else 0.0,
        "source_job_id": str(job_id or ""),
    }
    mb_path = model_blocks_path()
    root = queue_root()
    with queue_lock(root):
        raw = read_json(mb_path)
        data = dict(raw) if isinstance(raw, dict) else {}
        models = dict(data.get("models") or {}) if isinstance(data.get("models"), dict) else {}
        models[key] = entry
        data["models"] = models
        data["updated_at"] = now_ts
        mb_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(mb_path, data)
    log(f"QUEUE model-block model={key} reason={reason} cooldown={int(eff_cd)}s job={job_id} detail={str(detail or '')[:160]!r}")
    return entry


def clear_model_blocks(
    model: str = "",
    *,
    reasons: Optional[set[str]] = None,
    reason: str = "manual",
) -> list[str]:
    mb_path = model_blocks_path()
    target_key = _normalize_block_model_key(model) if str(model or "").strip() else ""
    cleared: list[str] = []
    if mb_path.exists():
        root = queue_root()
        with queue_lock(root):
            raw = read_json(mb_path)
            models = dict(raw.get("models") or {}) if isinstance(raw, dict) and isinstance(raw.get("models"), dict) else {}
            for k in list(models.keys()):
                if target_key and k != target_key:
                    continue
                entry = models.get(k)
                entry_reason = str(entry.get("reason") or "") if isinstance(entry, dict) else ""
                if reasons is not None and entry_reason not in reasons:
                    continue
                models.pop(k, None)
                cleared.append(str(k))
            if cleared:
                if models:
                    write_json_atomic(mb_path, {"models": models, "updated_at": time.time()})
                else:
                    with contextlib.suppress(OSError):
                        mb_path.unlink()
    if cleared:
        wake_pending_dir(queue_root())
        log(f"QUEUE model-unblock cleared={sorted(cleared)} reason={reason}")
    return sorted(cleared)


def mark_quota(reason: str, reset_hint: str) -> None:
    marked = False
    if tracker is not None:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            tracker.mark_quota_exhausted(reason=reason, source="dispatch_queue", reset_at="", cooldown_minutes=240.0)
            marked = True
    if not marked:
        qfile = state_dir_path() / "gemini-quota-state.json"
        qfile.parent.mkdir(parents=True, exist_ok=True)
        now_ts = time.time()
        write_json_atomic(
            qfile,
            {
                "exhausted": True,
                "source": "dispatch_queue",
                "reason": reason,
                "reset_hint": reset_hint,
                "marked_at": now_ts,
                "cooldown_until": now_ts + 240.0 * 60.0,
            },
        )
    log(f"QUEUE quota-mark reason={reason} reset_hint={reset_hint!r}")


def clear_quota(reason: str = "manual resume-limit") -> list[str]:
    if tracker is not None:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            if hasattr(tracker, "clear_quota_state"):
                tracker.clear_quota_state()
    qfile = state_dir_path() / "gemini-quota-state.json"
    if qfile.exists():
        write_json_atomic(
            qfile,
            {"exhausted": False, "source": "dispatch_queue", "reason": reason, "cleared_at": time.time(), "cooldown_until": 0.0},
        )
    cleared_models = clear_model_blocks(reasons={"quota_exhausted"}, reason=reason)
    log(f"QUEUE quota-clear reason={reason}")
    return cleared_models


def cmd_resume_limit(args: Optional[argparse.Namespace] = None) -> tuple[int, dict[str, Any]]:
    cleared_models = clear_quota("cli resume-limit")
    if getattr(args, "all_models", False):
        cleared_models = sorted(set(cleared_models) | set(clear_model_blocks(reason="cli resume-limit --all-models")))
    return 0, {
        "ok": True,
        "action": "resume-limit",
        "quota": probe_quota_available(),
        "cleared_model_blocks": cleared_models,
        "blocked_models": load_active_model_blocks(),
    }


def cmd_unblock_model(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    raw_model = "" if bool(getattr(args, "all", False)) else str(getattr(args, "model", "") or "").strip()
    if raw_model and raw_model != "__default__":
        try:
            raw_model = normalize_gemini_model(raw_model)
        except ValueError as exc:
            return 2, {"ok": False, "action": "unblock-model", "error": str(exc)}
    cleared = clear_model_blocks(model=raw_model, reason="cli unblock-model")
    return 0, {
        "ok": True,
        "action": "unblock-model",
        "target": raw_model or "all",
        "cleared": cleared,
        "blocked_models": load_active_model_blocks(),
    }


_LEADING_STATUS_RE = re.compile(r"^\[(?:待开始|进行中|已完成|已完结|阻塞|已废弃)\]")


def _is_protected_mgmt_label(raw_label: str) -> bool:
    return bool(PROTECTED_MGMT_RE.match(_clean_sidebar_label(raw_label or "")))


def _element_xy(el: dict[str, Any]) -> Optional[tuple[int, int]]:
    xy = el.get("_md_xy")
    if isinstance(xy, (tuple, list)) and len(xy) >= 2:
        try:
            return int(round(float(xy[0]))), int(round(float(xy[1])))
        except (TypeError, ValueError):
            pass
    for key in ("frame", "bounds", "rect"):
        box = el.get(key)
        if isinstance(box, dict) and box.get("x") is not None and box.get("y") is not None:
            try:
                bx = float(box["x"]) + float(box.get("width") or 0) * 0.5
                by = float(box["y"]) + float(box.get("height") or 0) * 0.5
                return int(round(bx)), int(round(by))
            except (TypeError, ValueError):
                pass
    return None


def _sidebar_clickable_y_band(
    win_geom: Optional[dict[str, int]],
    rows: Optional[list[dict[str, Any]]] = None,
) -> tuple[int, int]:
    if not win_geom or int(win_geom.get("height") or 0) <= 200:
        return (140, 620)
    wy = int(win_geom.get("y", 0))
    wh = int(win_geom.get("height", 800))
    base_y = wy
    if wy > 80 and rows:
        ys = [xy[1] for xy in (_element_xy(r) for r in rows) if xy is not None]
        if ys and min(ys) < (wy - 20) and max(ys) <= (wh + 40):
            base_y = 0
    top_pad = min(175, max(110, wh // 6))
    bot_pad = min(145, max(95, wh // 7))
    return (base_y + top_pad, base_y + max(top_pad + 120, wh - bot_pad))


def _pick_sidebar_scroll_anchor(
    sb_els: list[dict[str, Any]],
    *,
    direction: str = "down",
    win_geom: Optional[dict[str, int]] = None,
) -> str:
    """Pick an in-viewport sidebar conversation token for scroll (NEVER vis_toks[-1] which can be off-viewport!)."""
    rows = [
        e
        for e in sb_els
        if _el_ident(e).startswith("sidebar.conversation.") and e.get("element_token")
    ]
    if not rows:
        return ""

    if win_geom and win_geom.get("height", 0) > 160:
        wy = int(win_geom.get("y", 0))
        wh = int(win_geom.get("height", 800))
        wx = int(win_geom.get("x", 0))
        ww = int(win_geom.get("width", 1200))
        y_lo = wy + 80
        y_hi = wy + max(180, wh - 60)
        x_lo = wx + 5
        x_hi = wx + min(ww, 380)
        in_view: list[tuple[int, str]] = []
        for r in rows:
            xy = _element_xy(r)
            if xy is not None and x_lo <= xy[0] <= x_hi and y_lo <= xy[1] <= y_hi:
                in_view.append((xy[1], str(r["element_token"])))
        if in_view:
            in_view.sort(key=lambda item: item[0])
            return in_view[-1][1] if direction == "down" else in_view[0][1]

    in_band: list[tuple[int, str]] = []
    for r in rows:
        xy = _element_xy(r)
        if xy is not None and 90 <= xy[1] <= 620:
            in_band.append((xy[1], str(r["element_token"])))
    if in_band:
        in_band.sort(key=lambda item: item[0])
        return in_band[-1][1] if direction == "down" else in_band[0][1]

    # Safe middle-upper fallback (index min(6, len-1) avoids both pinned top header and off-viewport tail rows)
    idx = min(6, len(rows) - 1) if direction == "down" else 0
    return str(rows[idx]["element_token"])


def _scroll_sidebar_native_ax(direction: str, amount: int) -> bool:
    if os.environ.get("GEMINI_DISPATCH_NATIVE_SCROLL", "1") == "0":
        return False
    bin_path = resolve_gemini_allow_bin()
    if not bin_path:
        return False
    try:
        r_res = subprocess.run(
            [bin_path, "--sidebar-scroll", "read"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        r_data = _parse_json_dict(r_res.stdout) if r_res.returncode == 0 else None
        if not r_data or not r_data.get("ok") or r_data.get("pos") is None:
            return False
        cur_pos = float(r_data["pos"])
        step = min(0.45, max(0.08, float(amount) * 0.03))
        new_pos = min(1.0, cur_pos + step) if direction == "down" else max(0.0, cur_pos - step)
        if abs(new_pos - cur_pos) < 0.005:
            return False
        s_res = subprocess.run(
            [bin_path, "--sidebar-scroll", f"{new_pos:.4f}"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        s_data = _parse_json_dict(s_res.stdout) if s_res.returncode == 0 else None
        return bool(s_data and s_data.get("ok"))
    except Exception:
        return False


def _scroll_sidebar_cua(
    pid: int,
    win_id: int,
    session: str,
    *,
    direction: str,
    amount: int,
    sb_els: list[dict[str, Any]],
    win_geom: Optional[dict[str, int]] = None,
    prefer_coords: bool = False,
) -> bool:
    if os.environ.get("GEMINI_DISPATCH_NATIVE_SCROLL", "0") == "1":
        if _scroll_sidebar_native_ax(direction, amount):
            return True
    anchor_tok = "" if prefer_coords else _pick_sidebar_scroll_anchor(sb_els, direction=direction, win_geom=win_geom)
    target = {"kind": "window", "pid": pid, "window_id": win_id}
    if anchor_tok:
        ok_sc, sc_data, _ = cua_call(
            "scroll",
            {
                "target": target,
                "element_token": anchor_tok,
                "direction": direction,
                "amount": amount,
                "session": session,
            },
            timeout_s=8.0,
        )
        eff_sc = str((sc_data or {}).get("effect") or "").lower() if isinstance(sc_data, dict) else ""
        if ok_sc and eff_sc not in ("refused", "not_applied", "failed"):
            return True
    # Immediate fallback: scroll without element_token at safe window-relative sidebar coordinates (130, 360)
    ok_rel, rel_data, _ = cua_call(
        "scroll",
        {
            "target": target,
            "x": 130,
            "y": 360,
            "direction": direction,
            "amount": amount,
            "session": session,
        },
        timeout_s=8.0,
    )
    eff_rel = str((rel_data or {}).get("effect") or "").lower() if isinstance(rel_data, dict) else ""
    if ok_rel and eff_rel not in ("refused", "not_applied", "failed"):
        return True
    if win_geom and win_geom.get("height", 0) > 160:
        sx = int(win_geom.get("x", 0)) + 130
        sy = int(win_geom.get("y", 0)) + min(max(220, int(win_geom["height"]) // 2), 450)
        if (sx, sy) != (130, 360):
            ok_xy, xy_data, _ = cua_call(
                "scroll",
                {
                    "target": target,
                    "x": sx,
                    "y": sy,
                    "direction": direction,
                    "amount": amount,
                    "session": session,
                },
                timeout_s=8.0,
            )
            eff_xy = str((xy_data or {}).get("effect") or "").lower() if isinstance(xy_data, dict) else ""
            if ok_xy and eff_xy not in ("refused", "not_applied", "failed"):
                return True
    ok_w, _, _ = cua_call(
        "scroll",
        {"target": target, "direction": direction, "amount": amount, "session": session},
        timeout_s=8.0,
    )
    if ok_w:
        return True
    return _scroll_sidebar_native_ax(direction, amount)


def _resolve_sidebar_conv_ids_from_db(conv_id: str) -> list[str]:
    """Map Robin conversation ID (c_...) <-> sidebar ChatUUID via GeminiMacOS ChatInfo2.store when accessible."""
    clean = (conv_id or "").strip()
    if clean.startswith("sidebar.conversation."):
        clean = clean.replace("sidebar.conversation.", "", 1)
    if not clean:
        return []
    out: list[str] = [clean]
    raw_hex = clean[2:] if clean.startswith("c_") else clean
    c_prefixed = f"c_{raw_hex}"
    if c_prefixed not in out:
        out.append(c_prefixed)

    env_base = os.environ.get("GEMINI_CACHE_BASE", "").strip()
    caches_root = Path(env_base).expanduser() if env_base else (Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS")
    if not env_base and not _safe_is_dir(caches_root):
        caches_root = _real_user_home() / "Library" / "Caches" / "com.google.GeminiMacOS"
    with contextlib.suppress(Exception):
        if not _safe_is_dir(caches_root):
            return out
        stores = sorted(caches_root.glob("**/ChatInfo2.store"), key=lambda p: p.stat().st_mtime, reverse=True)
        for db_path in stores[:4]:
            with contextlib.suppress(Exception):
                uri = f"file:{db_path}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=0.4)
                try:
                    cur = conn.cursor()
                    tables = [
                        r[0]
                        for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                        if isinstance(r[0], str) and r[0].upper().startswith("Z")
                    ]
                    for tbl in tables:
                        cols = [
                            str(c[1])
                            for c in cur.execute(f"PRAGMA table_info({tbl})").fetchall()
                            if len(c) > 1 and isinstance(c[1], str)
                        ]
                        id_cols = [
                            c
                            for c in cols
                            if any(k in c.upper() for k in ("ROBIN", "UUID", "CONV", "CHATID", "IDENTIFIER"))
                        ]
                        if len(id_cols) < 2:
                            continue
                        col_expr = ", ".join(id_cols)
                        where_expr = " OR ".join(f"{c} IN (?, ?, ?)" for c in id_cols)
                        params: list[str] = []
                        for _ in id_cols:
                            params.extend([clean, raw_hex, c_prefixed])
                        for row in cur.execute(f"SELECT {col_expr} FROM {tbl} WHERE {where_expr} LIMIT 10", params):
                            for val in row:
                                if not isinstance(val, str) or not val.strip():
                                    continue
                                v = val.strip()
                                v_cid = v if v.startswith("c_") else f"c_{v.replace('-', '').lower()}"
                                for cand in (v, v_cid):
                                    if cand and cand not in out:
                                        out.append(cand)
                finally:
                    conn.close()
    return out


def _conversation_exists_in_local_db(conv_id: str) -> Optional[bool]:
    """Check local ChatInfo2.store to confirm whether a conversation still exists.

    Returns True if found, False if at least one accessible DB was checked and it is absent,
    or None if no local DB is accessible.
    """
    clean = (conv_id or "").strip()
    if clean.startswith("sidebar.conversation."):
        clean = clean.replace("sidebar.conversation.", "", 1)
    if not clean:
        return None
    raw_hex = clean[2:] if clean.startswith("c_") else clean
    c_prefixed = f"c_{raw_hex}"

    env_base = os.environ.get("GEMINI_CACHE_BASE", "").strip()
    caches_root = Path(env_base).expanduser() if env_base else (Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS")
    if not env_base and not _safe_is_dir(caches_root):
        caches_root = _real_user_home() / "Library" / "Caches" / "com.google.GeminiMacOS"
    if not _safe_is_dir(caches_root):
        return None

    stores: list[Path] = []
    with contextlib.suppress(Exception):
        stores = sorted(caches_root.glob("**/ChatInfo2.store"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not stores:
        return None

    db_checked = 0
    for db_path in stores[:4]:
        with contextlib.suppress(Exception):
            uri = f"file:{db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.4)
            try:
                cur = conn.cursor()
                tables = [
                    r[0]
                    for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    if isinstance(r[0], str) and r[0].upper().startswith("Z")
                ]
                db_checked += 1
                for tbl in tables:
                    cols = [
                        str(c[1])
                        for c in cur.execute(f"PRAGMA table_info({tbl})").fetchall()
                        if len(c) > 1 and isinstance(c[1], str)
                    ]
                    id_cols = [
                        c
                        for c in cols
                        if any(k in c.upper() for k in ("ROBIN", "UUID", "CONV", "CHATID", "IDENTIFIER"))
                    ]
                    if not id_cols:
                        continue
                    where_expr = " OR ".join(f"{c} IN (?, ?, ?)" for c in id_cols)
                    params: list[str] = []
                    for _ in id_cols:
                        params.extend([clean, raw_hex, c_prefixed])
                    if cur.execute(f"SELECT 1 FROM {tbl} WHERE {where_expr} LIMIT 1", params).fetchone() is not None:
                        return True
            finally:
                conn.close()
    return False if db_checked > 0 else None


def _sidebar_boundary_signature(els: list[dict[str, Any]]) -> tuple[str, str]:
    """Return (first_ident, last_ident) of visible sidebar.conversation.* rows."""
    ids = [_el_ident(e) for e in els if _el_ident(e).startswith("sidebar.conversation.")]
    return (ids[0], ids[-1]) if ids else ("", "")


def _verify_ax_menu_open(
    pid: int,
    win_id: int,
    session: str,
    menu_query: str,
    item_re: re.Pattern[str],
    *,
    exclude_sidebar: bool = False,
) -> tuple[bool, list[dict[str, Any]], str, Optional[dict[str, Any]]]:
    """Verify whether an AXMenu / target menu item actually popped up after right_click."""
    ok_m, menu_els, menu_md = _read_elements(
        pid, win_id, session, query=menu_query, max_elements=200, timeout_ms=1200, max_depth=10
    )
    if not ok_m:
        return False, [], "", None
    matched = next(
        (
            e
            for e in menu_els
            if (not exclude_sidebar or not _is_sidebar_el(e))
            and item_re.match(_el_label(e).strip())
            and e.get("element_token")
        ),
        None,
    )
    has_menu_role = any(
        (not exclude_sidebar or not _is_sidebar_el(e))
        and _el_role(e) in ("AXMenu", "AXMenuItem")
        for e in menu_els
    )
    if matched is not None or has_menu_role or "AXMenu" in (menu_md or ""):
        return True, menu_els, menu_md, matched
    return False, menu_els, menu_md, None


def _is_eligible_new_conv_row(
    el: dict[str, Any],
    before_convs: set[str],
    parent_conv_ident: str = "",
) -> bool:
    ident = _el_ident(el)
    if not ident.startswith("sidebar.conversation.") or not el.get("element_token"):
        return False
    if ident in before_convs:
        return False
    if parent_conv_ident and ident == parent_conv_ident:
        return False
    clean = _clean_sidebar_label(_el_label(el))
    if PROTECTED_MGMT_RE.match(clean):
        return False
    if TERMINAL_STATUS_RE.match(clean) or _LEADING_STATUS_RE.match(clean):
        return False
    return True


def _strip_status_prefix(title: str) -> str:
    return _LEADING_STATUS_RE.sub("", (title or "").strip(), count=1).strip()


def _normalize_match_text(text: str) -> str:
    s = re.sub(r"(?:`+|\*\*|__|#)", "", text or "")
    return re.sub(r"\s+", " ", s).strip()


def _prompt_fallback_match_title(prompt: str, max_len: int = 60) -> str:
    for ln in (prompt or "").splitlines():
        norm = _normalize_match_text(ln)
        if norm:
            return norm[:max_len].strip()
    return ""


def _find_sidebar_target_row(
    els: list[dict[str, Any]],
    conv_id: str,
    match_title: str,
    target_title: str,
    *,
    allow_mgmt_rename: bool = False,
) -> Optional[dict[str, Any]]:
    want_ident = f"sidebar.conversation.{conv_id}" if conv_id and not conv_id.startswith("sidebar.conversation.") else conv_id
    want_body = _strip_status_prefix(target_title) if target_title else ""
    norm_match = _normalize_match_text(match_title) if match_title else ""
    prefix_hit: Optional[dict[str, Any]] = None
    substr_hit: Optional[dict[str, Any]] = None
    norm_prefix_hit: Optional[dict[str, Any]] = None
    norm_substr_hit: Optional[dict[str, Any]] = None
    body_hit: Optional[dict[str, Any]] = None
    already_hit: Optional[dict[str, Any]] = None
    for el in els:
        ident = _el_ident(el)
        if not ident.startswith("sidebar.conversation.") or not el.get("element_token"):
            continue
        clean = _clean_sidebar_label(_el_label(el))
        if _is_protected_mgmt_label(clean):
            if not (target_title or "").startswith("[管理]"):
                continue
            if clean != target_title and not allow_mgmt_rename:
                continue
        if want_ident and ident == want_ident:
            return el
        if match_title:
            if clean == match_title:
                return el
            if clean.startswith(match_title) and prefix_hit is None:
                prefix_hit = el
            elif match_title in clean and substr_hit is None:
                substr_hit = el
            if norm_match:
                norm_clean = _normalize_match_text(clean)
                if norm_clean == norm_match and norm_prefix_hit is None:
                    norm_prefix_hit = el
                elif norm_clean.startswith(norm_match) and norm_prefix_hit is None:
                    norm_prefix_hit = el
                elif norm_match in norm_clean and norm_substr_hit is None:
                    norm_substr_hit = el
        if target_title and clean == target_title and already_hit is None:
            already_hit = el
        if want_body and len(want_body) >= 12 and body_hit is None:
            clean_body = _strip_status_prefix(clean)
            if clean_body == want_body or (
                len(clean_body) >= 16 and (want_body.startswith(clean_body) or clean_body.startswith(want_body))
            ):
                body_hit = el
    return prefix_hit or substr_hit or norm_prefix_hit or norm_substr_hit or body_hit or already_hit


def _perform_sidebar_row_rename_cua(
    pid: int,
    win_id: int,
    target_row: dict[str, Any],
    target_title: str,
    session: str,
    *,
    allow_mgmt_rename: bool = False,
) -> tuple[bool, str, str]:
    """Shared pure-background single-row sidebar rename with immutability guard, off-viewport scroll retry & popup scan."""
    found_ident = _el_ident(target_row)
    found_conv_id = found_ident.replace("sidebar.conversation.", "", 1)
    current_clean = _clean_sidebar_label(_el_label(target_row))
    if _is_protected_mgmt_label(current_clean):
        if not (target_title or "").startswith("[管理]"):
            return (
                False,
                f"refused_protected_mgmt: cannot rename protected [管理] row {current_clean!r} ({found_conv_id}) to non-[管理] title {target_title!r}",
                "",
            )
        if current_clean != target_title and not allow_mgmt_rename:
            return (
                False,
                f"refused_protected_mgmt: protected [管理] row {current_clean!r} ({found_conv_id}) requires --allow-mgmt-rename",
                "",
            )
    if current_clean == target_title:
        return True, "already renamed", ""

    tok = str(target_row.get("element_token") or "")
    if not tok:
        return False, "target_row missing element_token", ""

    prefetched_menu: Optional[tuple[list[dict[str, Any]], str, Optional[dict[str, Any]]]] = None

    def _refresh_row_token(fallback_tok: str) -> str:
        if not found_ident:
            return fallback_tok
        ok_ref, ref_els, _ = _read_elements(pid, win_id, session, query=found_ident, max_elements=50)
        if ok_ref and ref_els:
            hit_ref = next((e for e in ref_els if _el_ident(e) == found_ident and e.get("element_token")), None)
            if hit_ref:
                return str(hit_ref["element_token"])
        return fallback_tok

    def _try_right_click(cur_tok: str) -> tuple[bool, dict[str, Any], str]:
        nonlocal prefetched_menu
        attempts = [
            ("click", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": cur_tok, "button": "right", "session": session}),
            ("right_click", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": cur_tok, "session": session}),
        ]
        ok_r, r_data, r_err = False, {}, ""
        for rc_tool, rc_payload in attempts:
            ok_r, r_data, r_err = cua_call(rc_tool, rc_payload, timeout_s=8.0)
            rc_trace.append({"tool": rc_tool, "keys": sorted(rc_payload.keys()), "ok": ok_r, "err": r_err[:120]})
            if ok_r:
                return True, r_data, r_err
            if "-25204" in r_err:
                time.sleep(0.12)
                m_open, m_els, m_md, m_hit = _verify_ax_menu_open(
                    pid, win_id, session, "Rename|重命名|AXMenu|AXMenuItem", RENAME_ITEM_RE
                )
                if m_open:
                    prefetched_menu = (m_els, m_md, m_hit)
                    return True, r_data, r_err
                ref_tok = _refresh_row_token(cur_tok)
                for retry_tool, retry_payload in (
                    ("perform_action", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": ref_tok, "action": "AXShowMenu", "session": session}),
                    ("right_click", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": ref_tok, "session": session}),
                ):
                    ok_rt, rt_data, rt_err = cua_call(retry_tool, retry_payload, timeout_s=8.0)
                    rc_trace.append({"tool": f"{retry_tool}_retry", "keys": sorted(retry_payload.keys()), "ok": ok_rt, "err": rt_err[:120]})
                    if ok_rt:
                        return True, rt_data, rt_err
                    if "-25204" in rt_err:
                        time.sleep(0.12)
                        m_open2, m_els2, m_md2, m_hit2 = _verify_ax_menu_open(
                            pid, win_id, session, "Rename|重命名|AXMenu|AXMenuItem", RENAME_ITEM_RE
                        )
                        if m_open2:
                            prefetched_menu = (m_els2, m_md2, m_hit2)
                            return True, rt_data, rt_err
        return False, r_data, r_err

    def _has_off_viewport_or_stale(trace_items: list[dict[str, Any]]) -> bool:
        return any(
            any(
                code in str(t.get("err") or "")
                for code in (
                    "element_outside_target_window",
                    "stale_element_token",
                    "invalid_action_target",
                    "not_visible",
                    "offscreen",
                )
            )
            for t in trace_items
        )

    rc_trace: list[dict[str, Any]] = []
    ok_rc, rc_data, err_rc = _try_right_click(tok)
    if not ok_rc and _has_off_viewport_or_stale(rc_trace):
        for direction, steps, amount in (("up", 6, 8), ("down", 12, 8)):
            for _ in range(steps):
                ok_sb_s, sb_s_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=250)
                _scroll_sidebar_cua(
                    pid,
                    win_id,
                    session,
                    direction=direction,
                    amount=amount,
                    sb_els=sb_s_els if ok_sb_s else [],
                )
                time.sleep(0.2)
                refreshed_tok = _refresh_row_token("")
                if refreshed_tok:
                    tok = refreshed_tok
                    prev_len = len(rc_trace)
                    ok_rc, rc_data, err_rc = _try_right_click(tok)
                    if ok_rc:
                        break
                    if not _has_off_viewport_or_stale(rc_trace[prev_len:]):
                        break
            if ok_rc:
                break
    if not ok_rc:
        if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
            with contextlib.suppress(Exception):
                write_json_atomic(
                    state_dir_path() / "debug-right-click.json",
                    {"t": time.time(), "target_row": target_row, "trace": rc_trace, "last_data": rc_data},
                )
        return False, f"right_click failed: {err_rc} (trace={json.dumps(rc_trace, ensure_ascii=False)[:220]})", ""

    rename_menu_wid = win_id
    if prefetched_menu is not None:
        menu_els, menu_md, rename_item = prefetched_menu
    else:
        time.sleep(0.2)
        _, menu_els, menu_md = _read_elements(pid, win_id, session, query="Rename|重命名|AXMenu|AXMenuItem", max_elements=200, timeout_ms=1200, max_depth=10)
        rename_item = next(
            (e for e in menu_els if RENAME_ITEM_RE.match(_el_label(e)) and e.get("element_token")),
            None,
        )
    since_md = ""
    if not rename_item:
        _, since_els, since_md = _read_elements(pid, win_id, session, max_elements=250, timeout_ms=1000, since="latest")
        rename_item = next(
            (e for e in since_els if RENAME_ITEM_RE.match(_el_label(e)) and e.get("element_token")),
            None,
        )
    if not rename_item:
        ok_lw_r, lw_r, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
        if ok_lw_r and isinstance(lw_r.get("windows"), list):
            for w in lw_r["windows"]:
                if not isinstance(w, dict) or w.get("window_id") is None or w.get("is_on_screen") is False:
                    continue
                cwid = int(w["window_id"])
                if cwid == win_id:
                    continue
                _, pm_els, _ = _read_elements(pid, cwid, session, max_elements=150, timeout_ms=1000, max_depth=8)
                hit = next((e for e in pm_els if RENAME_ITEM_RE.match(_el_label(e)) and e.get("element_token")), None)
                if hit:
                    rename_item = hit
                    rename_menu_wid = cwid
                    break
    full_md = ""
    if not rename_item:
        _, full_els, full_md = _read_elements(pid, win_id, session, max_elements=400, timeout_ms=1500, max_depth=12)
        rename_item = next(
            (e for e in full_els if RENAME_ITEM_RE.match(_el_label(e)) and e.get("element_token")),
            None,
        )
    if not rename_item:
        _, app_menu_els, _ = _read_elements(pid, None, session, query="Rename|重命名|AXMenu|AXMenuItem", max_elements=200, timeout_ms=1200)
        rename_item = next(
            (e for e in app_menu_els if RENAME_ITEM_RE.match(_el_label(e)) and e.get("element_token")),
            None,
        )
    if not rename_item:
        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        ok_lw_rm, lw_rm, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
        non_sb_rm = [
            ln for ln in (full_md or menu_md or "").splitlines()
            if "sidebar.conversation." not in ln and "AXRow [" not in ln
        ]
        if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
            with contextlib.suppress(Exception):
                write_json_atomic(
                    state_dir_path() / "debug-rename-menu.json",
                    {
                        "t": time.time(),
                        "rc_trace": rc_trace,
                        "rc_data": rc_data,
                        "menu_els": menu_els[:30],
                        "non_sidebar_lines": non_sb_rm[-60:],
                        "since_md": since_md[:1000],
                        "windows": lw_rm.get("windows") if ok_lw_rm else [],
                    },
                )
        return False, "Rename menu item not found after right_click", ""

    cua_call(
        "click",
        {
            "target": {"kind": "window", "pid": pid, "window_id": rename_menu_wid},
            "element_token": str(rename_item["element_token"]),
            "session": session,
        },
        timeout_s=8.0,
    )
    time.sleep(0.25)

    def _pick_rename_tf(items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return next(
            (
                e
                for e in items
                if _el_role(e) in ("textfield", "axtextfield")
                and _el_ident(e) not in ("settings_search_field", "chat_input_text_field")
                and "search folder" not in (_el_label(e) + " " + str(e.get("value") or "")).lower()
                and e.get("element_token")
            ),
            None,
        )

    sheet_wid = win_id
    _, sheet_els, sheet_md = _read_elements(pid, win_id, session, max_elements=200, timeout_ms=1800, max_depth=6)
    rename_tf = _pick_rename_tf(sheet_els)
    if not rename_tf:
        _, sheet_els, sheet_md = _read_elements(pid, win_id, session, max_elements=400, timeout_ms=1800, max_depth=10)
        rename_tf = _pick_rename_tf(sheet_els)
    if not rename_tf:
        ok_lw_sh, lw_sh, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
        if ok_lw_sh and isinstance(lw_sh.get("windows"), list):
            for w in lw_sh["windows"]:
                if not isinstance(w, dict) or w.get("window_id") is None or w.get("is_on_screen") is False:
                    continue
                swid = int(w["window_id"])
                if swid == win_id:
                    continue
                _, sw_els, _ = _read_elements(pid, swid, session, max_elements=150, timeout_ms=1500, max_depth=8)
                rename_tf = _pick_rename_tf(sw_els)
                if rename_tf:
                    sheet_els = sw_els
                    sheet_wid = swid
                    break
    if not rename_tf:
        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        non_sb_sh = [
            ln for ln in (sheet_md or "").splitlines()
            if "sidebar.conversation." not in ln and "AXRow [" not in ln
        ]
        if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
            with contextlib.suppress(Exception):
                write_json_atomic(
                    state_dir_path() / "debug-rename-sheet.json",
                    {"t": time.time(), "sheet_els_count": len(sheet_els), "non_sidebar_lines": non_sb_sh[-60:]},
                )
        return False, "Rename AXTextField not found in AXSheet", ""

    ok_sv, _, err_sv = cua_call(
        "set_value",
        {"pid": pid, "element_token": str(rename_tf["element_token"]), "value": target_title, "session": session},
        timeout_s=10.0,
    )
    if not ok_sv:
        cua_call("press_key", {"target": {"kind": "window", "pid": pid, "window_id": sheet_wid}, "key": "escape", "session": session}, timeout_s=5.0)
        return False, f"rename set_value failed: {err_sv}", ""
    time.sleep(0.12)
    _, sh2, sh2_md = _read_elements(pid, sheet_wid, session, max_elements=200, timeout_ms=1500, max_depth=6)

    def _pick_confirm_btn(items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return next(
            (
                e
                for e in items
                if _el_role(e) in ("button", "axbutton")
                and not _is_sidebar_el(e)
                and (
                    _el_ident(e) in ("action-button-1", "OKButton", "confirmButton")
                    or re.match(r"^(Rename|Save|OK|Done|Confirm|Apply|重命名|保存|确定|确认|完成)$", _el_label(e), re.IGNORECASE)
                )
                and e.get("enabled") is not False
                and e.get("element_token")
            ),
            None,
        )

    confirm_btn = _pick_confirm_btn(sh2 or sheet_els)
    if not confirm_btn:
        _, sh2_full, sh2_md = _read_elements(pid, sheet_wid, session, max_elements=400, timeout_ms=1500, max_depth=10)
        confirm_btn = _pick_confirm_btn(sh2_full)
    if confirm_btn:
        ok_cf, _, err_cf = cua_call(
            "click",
            {"target": {"kind": "window", "pid": pid, "window_id": sheet_wid}, "element_token": str(confirm_btn["element_token"]), "session": session},
            timeout_s=8.0,
        )
    else:
        if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
            with contextlib.suppress(Exception):
                non_sb_cf = [ln for ln in (sh2_md or "").splitlines() if "sidebar.conversation." not in ln and "AXRow [" not in ln]
                write_json_atomic(
                    state_dir_path() / "debug-rename-confirm.json",
                    {"t": time.time(), "rename_tf": rename_tf, "non_sidebar_lines": non_sb_cf[-50:]},
                )
        ok_cf, _, err_cf = cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": sheet_wid}, "key": "return", "session": session},
            timeout_s=8.0,
        )
    if not ok_cf:
        cua_call("press_key", {"target": {"kind": "window", "pid": pid, "window_id": sheet_wid}, "key": "escape", "session": session}, timeout_s=5.0)
        return False, f"rename confirm failed: {err_cf}", ""

    verified = False
    cur_selected = ""
    observed_label = ""
    for _ in range(4):
        time.sleep(0.25)
        ok_v, verify_els, _ = _read_elements(pid, win_id, session, query=found_ident, max_elements=100, timeout_ms=1200, max_depth=13)
        if not ok_v or not verify_els:
            ok_v, verify_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=250, timeout_ms=1500, max_depth=13)
        if ok_v:
            for el in verify_els:
                ident = _el_ident(el)
                if ident.startswith("sidebar.conversation.") and el.get("selected") is True:
                    cur_selected = ident
                if ident == found_ident:
                    observed_label = _clean_sidebar_label(_el_label(el))
                    if observed_label == target_title or (
                        len(observed_label) >= 16 and target_title.startswith(observed_label.rstrip("…"))
                    ):
                        verified = True
        if verified:
            break
    if not verified:
        return (
            False,
            f"rename verification failed for {found_conv_id} (observed={observed_label!r}, expected={target_title!r}, confirm_btn={bool(confirm_btn)})",
            cur_selected,
        )
    return True, "cua pure-background renamed", cur_selected


def cua_rename_executor(job: dict[str, Any], opts: Options) -> tuple[int, str]:
    """Pure-background zero-focus-stealing sidebar rename via cua-driver v0.73.7+."""
    jid = job["id"]
    session = f"qren-{jid}-{secrets.token_hex(3)}"
    conv_id = str(job.get("conversation_id") or "").strip()
    match_title = str(job.get("match_title") or "").strip()
    target_title = str(job.get("title") or "").strip()
    allow_mgmt_rename = bool(job.get("allow_mgmt_rename", False))

    pid: Optional[int] = None
    win_id: Optional[int] = None
    parent_conv_ident = ""
    is_secondary_win = False
    try:
        resolved_pid, wins, err_w = _resolve_gemini_windows(session)
        if not resolved_pid or not wins:
            return 1, json.dumps({"status": "failed", "detail": f"resolve Gemini window failed: {err_w}"}, ensure_ascii=False)
        pid = int(resolved_pid)
        on_screen_wins = [w for w in wins if w.get("is_on_screen") is not False]
        verified_wid: Optional[int] = None
        err_v = ""
        if len(on_screen_wins) >= 2:
            verified_wid, _, err_v = _pick_verified_gemini_window(pid, on_screen_wins[1:], session)
            if verified_wid is not None:
                is_secondary_win = True
        if verified_wid is None:
            verified_wid, _, err_v = _pick_verified_gemini_window(pid, wins, session)
        if verified_wid is None:
            return 1, json.dumps({"status": "failed", "detail": f"no readable Gemini.app window: {err_v}"}, ensure_ascii=False)
        win_id = verified_wid
        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        time.sleep(0.1)

        cand_conv_ids = _resolve_sidebar_conv_ids_from_db(conv_id) if conv_id else [""]
        want_ident = f"sidebar.conversation.{cand_conv_ids[0]}" if cand_conv_ids and cand_conv_ids[0] else ""
        chosen_win_meta = next((w for w in wins if int(w.get("window_id") or -1) == win_id), {})
        win_geom = _extract_window_geometry(chosen_win_meta)
        ok_sb, sb_els, sb_md = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
        if not ok_sb:
            return 1, json.dumps({"status": "failed", "detail": f"sidebar read failed: {sb_md}"}, ensure_ascii=False)
        for el in sb_els:
            ident = _el_ident(el)
            if ident.startswith("sidebar.conversation.") and el.get("selected") is True:
                parent_conv_ident = ident
                break

        def _match_any_cand(items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
            for cid in cand_conv_ids:
                hit = _find_sidebar_target_row(items, cid, match_title, target_title, allow_mgmt_rename=allow_mgmt_rename)
                if hit is not None:
                    return hit
            return None

        target_row = _match_any_cand(sb_els)
        if target_row is None:
            for cid in cand_conv_ids:
                if not cid:
                    continue
                w_id = f"sidebar.conversation.{cid}" if not cid.startswith("sidebar.conversation.") else cid
                ok_d, direct_els, _ = _read_elements(pid, win_id, session, query=w_id, max_elements=100)
                if ok_d and direct_els:
                    target_row = _find_sidebar_target_row(direct_els, cid, match_title, target_title, allow_mgmt_rename=allow_mgmt_rename)
                    if target_row is not None:
                        break
        if target_row is None and match_title:
            ok_d, direct_els, _ = _read_elements(pid, win_id, session, query=re.escape(match_title[:40]), max_elements=100)
            if ok_d and direct_els:
                target_row = _match_any_cand(direct_els)
        if target_row is None:
            for direction, steps, amount in (("down", 14, 10), ("up", 8, 15)):
                prev_sig = _sidebar_boundary_signature(sb_els)
                unchanged_steps = 0
                for _ in range(steps):
                    _scroll_sidebar_cua(
                        pid,
                        win_id,
                        session,
                        direction=direction,
                        amount=amount,
                        sb_els=sb_els,
                        win_geom=win_geom,
                    )
                    time.sleep(0.22)
                    ok_sb, sb_els, sb_md = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
                    if ok_sb:
                        target_row = _match_any_cand(sb_els)
                        if target_row is not None:
                            break
                    if not ok_sb or len(sb_els) >= 500:
                        for cid in cand_conv_ids:
                            if not cid:
                                continue
                            w_id = f"sidebar.conversation.{cid}" if not cid.startswith("sidebar.conversation.") else cid
                            ok_d, direct_els, _ = _read_elements(pid, win_id, session, query=w_id, max_elements=100)
                            if ok_d and direct_els:
                                target_row = _find_sidebar_target_row(direct_els, cid, match_title, target_title, allow_mgmt_rename=allow_mgmt_rename)
                                if target_row is not None:
                                    break
                        if target_row is not None:
                            break
                    if ok_sb:
                        cur_sig = _sidebar_boundary_signature(sb_els)
                        if cur_sig != ("", "") and cur_sig == prev_sig:
                            unchanged_steps += 1
                            if unchanged_steps >= 2:
                                break
                        else:
                            unchanged_steps = 0
                        prev_sig = cur_sig
                if target_row is not None:
                    break

        if target_row is None:
            all_sb = [
                {"id": _el_ident(e).replace("sidebar.conversation.", "", 1), "label": _el_label(e)[:60], "tok": e.get("element_token")}
                for e in sb_els
                if _el_ident(e).startswith("sidebar.conversation.")
            ]
            if os.environ.get("GEMINI_QUEUE_DEBUG_STATE") == "1":
                with contextlib.suppress(Exception):
                    write_json_atomic(
                        state_dir_path() / "debug-sidebar.json",
                        {"t": time.time(), "target": conv_id or match_title, "count": len(all_sb), "items": all_sb[:60], "tail": all_sb[-20:]},
                    )
            sample_ids = [x["id"] for x in all_sb[:6]]
            tok_count = sum(1 for x in all_sb if x.get("tok"))
            id_in_els = any(_el_ident(e) == want_ident for e in sb_els) if want_ident else False
            return 1, json.dumps(
                {
                    "status": "failed",
                    "detail": f"sidebar conversation not found for target={conv_id or match_title!r} (sb_count={len(sb_els)}, tok_count={tok_count}, id_in_els={id_in_els}, sample={sample_ids}, md={sb_md[:160]!r})",
                },
                ensure_ascii=False,
            )

        found_ident = _el_ident(target_row)
        found_conv_id = found_ident.replace("sidebar.conversation.", "", 1)
        ok_ren, detail, cur_selected = _perform_sidebar_row_rename_cua(
            pid, win_id, target_row, target_title, session, allow_mgmt_rename=allow_mgmt_rename
        )
        if not is_secondary_win and parent_conv_ident and cur_selected and cur_selected != parent_conv_ident:
            _restore_selected_conversation(pid, win_id, parent_conv_ident, session)
        if not ok_ren:
            return 1, json.dumps({"status": "failed", "detail": detail}, ensure_ascii=False)
        return 0, json.dumps(
            {
                "status": "renamed",
                "conversation_id": found_conv_id,
                "title": target_title,
                "detail": detail,
            },
            ensure_ascii=False,
        )
    finally:
        with contextlib.suppress(Exception):
            cua_call("end_session", {"session": session}, timeout_s=8.0)


def _close_in_tracker_if_needed(job: dict[str, Any], conv_id: str, final_title: str) -> tuple[bool, str]:
    title_hint = str(job.get("match_title") or final_title or "").strip()
    if tracker is None or (not conv_id and not title_hint):
        return False, ""
    m = TERMINAL_STATUS_RE.match(final_title)
    raw_terminal = m.group(1) if m else ""
    terminal_status = "已完结" if raw_terminal == "完结" else raw_terminal
    should_close = bool(job.get("close_tracker"))
    if not should_close and terminal_status:
        with contextlib.suppress(Exception), _with_tracker_state_dir():
            paths = tracker.get_paths()
            ledger = tracker.load_ledger(paths["ledger_file"])
            idx = tracker.find_task_index(
                ledger["tasks"],
                conv_id,
                match_title=title_hint,
                prefer_open=True,
                allow_unique_open_title_fallback=True,
            )
            if idx is not None and not ledger["tasks"][idx].get("closed"):
                should_close = True
    if not should_close or not terminal_status:
        return False, ""
    try:
        with _with_tracker_state_dir():
            rc, res = tracker.cmd_close(
                argparse.Namespace(
                    id=conv_id,
                    status=terminal_status,
                    summary=str(job.get("summary") or f"renamed via queue:{job['id']}"),
                    title=title_hint,
                    verify_sidebar=False,
                    fixture=None,
                )
            )
        if rc == 0:
            return True, ""
        err = str(res.get("error") or "")
        if err == "task_not_found":
            return False, ""
        return False, err
    except Exception as exc:
        return False, str(exc)


def run_rename_job(root: Path, job: dict[str, Any], opts: Options) -> dict[str, Any]:
    _reset_active_trace()
    jid = job["id"]
    with queue_lock(root):
        if not job_file(root, "pending", jid).exists():
            return {"id": jid, "kind": "rename", "outcome": "gone"}
        add_history(job, "claimed")
        move_job(root, job, "pending", "running")
    log(f"QUEUE rename-claim {jid} target={job.get('conversation_id') or job.get('match_title')!r} title={job['title']!r}")

    begun = False
    try:
        if opts.use_guard and guard is not None:
            guard.cmd_begin(
                argparse.Namespace(
                    id=f"queue-{jid}",
                    title=job["title"],
                    owner="dispatch-queue",
                    ttl=120.0,
                    watch_pid=os.getpid(),
                    wait_pause=5.0,
                    ignore_quota=True,
                )
            )
            begun = True
        started = time.time()
        try:
            if opts.executor is not None:
                rc, out = opts.executor(job, prompt_file(root, jid), opts)
            else:
                backend = resolve_executor_backend(opts.backend)
                if backend == "native-ax":
                    rc, out = native_ax_rename_executor(job, opts)
                    parsed_rn = parse_executor_output(out) or {}
                    if rc != 0 and should_fallback_native_ax_to_cua(opts.backend, str(parsed_rn.get("code") or "")):
                        log(f"QUEUE rename-fallback {jid} native-ax -> cua ({_format_native_ax_fallback_diag(parsed_rn, out)})")
                        rc, out = cua_rename_executor(job, opts)
                else:
                    rc, out = cua_rename_executor(job, opts)
        except Exception as exc:
            rc, out = 1, f"rename executor exception: {exc}"
        elapsed = round(time.time() - started, 1)
    finally:
        if begun and guard is not None:
            with contextlib.suppress(Exception):
                guard.cmd_end(argparse.Namespace(id=f"queue-{jid}"))

    result = parse_executor_output(out)
    status = (result or {}).get("status")
    log(f"QUEUE rename-executor {jid} rc={rc} status={status} elapsed={elapsed}s")

    if status == "deferred_needs_focus":
        return _defer_job_for_needs_focus(
            root,
            job,
            str((result or {}).get("detail") or "deferred to avoid stealing focus"),
            kind="rename",
        )

    if status in ("renamed", "dispatched"):
        conv = str((result or {}).get("conversation_id") or job.get("conversation_id") or "").strip()
        final_title = str((result or {}).get("title") or job["title"]).strip() or job["title"]
        closed_ok, tracker_error = _close_in_tracker_if_needed(job, conv, final_title)
        job["finished_at"] = time.time()
        job["result"] = {
            "conversation_id": conv,
            "title": final_title,
            "tracker_closed": closed_ok,
            "tracker_error": tracker_error,
        }
        add_history(job, "renamed", conv or final_title)
        move_job(root, job, "running", "done")
        cleanup_sidecars(root, jid)
        log(f"QUEUE rename-done {jid} conversation={conv or '-'} tracker_closed={closed_ok}")
        return {"id": jid, "kind": "rename", "outcome": "renamed", "conversation_id": conv, "title": final_title}

    err_msg = extract_executor_error(out)
    detail = str((result or {}).get("detail") or (f"rc={rc}: {err_msg}" if err_msg else f"rc={rc}, unparseable output"))[:300]
    record_failure_bundle(
        job,
        event="rename_failed",
        reason=detail,
        elapsed=elapsed,
        capture_screenshots=(opts.executor is None and not probe_screen_locked()),
    )
    if "refused_protected_mgmt:" in detail:
        with queue_lock(root):
            job["finished_at"] = time.time()
            job["last_error"] = detail
            add_history(job, "failed", detail)
            move_job(root, job, "running", "failed")
            cleanup_sidecars(root, jid)
        log(f"QUEUE rename-refused {jid} detail={detail}")
        return {"id": jid, "kind": "rename", "outcome": "failed", "detail": detail}
    to = fail_or_retry(root, job, "running", detail)
    return {"id": jid, "kind": "rename", "outcome": to}


def _check_row_delete_safety(
    el: dict[str, Any],
    *,
    allow_untagged_single: bool = False,
    allow_retire_mgmt_single: bool = False,
) -> tuple[bool, str]:
    """4-layer deletion safety firewall:
    1. [管理] conversations have permanent deletion immunity (unless single-ID --allow-retire-mgmt).
    2. [进行中]/[待开始]/[阻塞] or live ', In progress'/', Needs attention' rows are immune.
    3. Row must carry [已完成]/[已完结]/[已废弃] unless allow_untagged_single or allow_retire_mgmt_single is explicitly True.
    """
    raw_lbl = _el_label(el) or ""
    clean = _clean_sidebar_label(raw_lbl)
    found_id = _el_ident(el).replace("sidebar.conversation.", "", 1)
    if _is_protected_mgmt_label(clean) or clean.startswith("[管理]"):
        if not allow_retire_mgmt_single:
            return False, f"refused_protected_mgmt: permanent immunity for [管理] row {clean!r} ({found_id})"
    if ACTIVE_TASK_STATUS_RE.match(clean) or any(sfx in raw_lbl for sfx in ACTIVE_RAW_SUFFIXES):
        return False, f"refused_active_task: cannot delete active/in-progress/blocked row {clean!r} ({found_id})"
    if not DELETABLE_TERMINAL_RE.match(clean) and not allow_untagged_single and not allow_retire_mgmt_single:
        return False, f"refused_non_terminal: row {clean!r} ({found_id}) lacks [已完成]/[已完结]/[已废弃] tag"
    return True, ""


def _find_sidebar_delete_single_row(
    els: list[dict[str, Any]],
    cand_conv_ids: list[str],
    match_title: str,
) -> Optional[dict[str, Any]]:
    want_idents = {
        (f"sidebar.conversation.{cid}" if not cid.startswith("sidebar.conversation.") else cid)
        for cid in cand_conv_ids
        if cid
    }
    norm_match = _normalize_match_text(match_title) if match_title else ""
    prefix_hit: Optional[dict[str, Any]] = None
    norm_hit: Optional[dict[str, Any]] = None
    for el in els:
        ident = _el_ident(el)
        if not ident.startswith("sidebar.conversation.") or not el.get("element_token"):
            continue
        if want_idents and ident in want_idents:
            return el
        clean = _clean_sidebar_label(_el_label(el))
        if match_title:
            if clean == match_title:
                return el
            # Never fuzzy-match onto a protected [管理] or active row when searching by title prefix
            if _is_protected_mgmt_label(clean) or ACTIVE_TASK_STATUS_RE.match(clean):
                continue
            if clean.startswith(match_title) and prefix_hit is None:
                prefix_hit = el
            elif norm_match and _normalize_match_text(clean) == norm_match and norm_hit is None:
                norm_hit = el
    return prefix_hit or norm_hit


def _find_confirm_delete_button(els: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    for e in els:
        if not e.get("element_token") or _is_sidebar_el(e):
            continue
        role = _el_role(e)
        ident = _el_ident(e)
        lbl = _el_label(e).strip()
        if ident in ("action-button-2", "send_button", "chat-input-mode-assign", "chat_input_text_field"):
            continue
        if CANCEL_BTN_RE.match(lbl) or NEW_CHAT_RE.search(lbl) or FOLDERS_BTN_RE.match(lbl):
            continue
        if role in ("button", "axbutton"):
            if ident in ("action-button-1", "OKButton", "confirmButton", "deleteButton"):
                return e
            if DELETE_CONFIRM_BTN_RE.match(lbl):
                return e
    return None


def _perform_sidebar_row_delete_cua(
    pid: int,
    win_id: int,
    target_row: dict[str, Any],
    session: str,
    *,
    win_geom: Optional[dict[str, int]] = None,
    allow_untagged: bool = False,
    allow_retire_mgmt: bool = False,
) -> tuple[bool, str]:
    """Delete a single Gemini.app sidebar conversation row after passing the 4-layer safety firewall."""
    found_ident = _el_ident(target_row)
    found_conv_id = found_ident.replace("sidebar.conversation.", "", 1)
    current_clean = _clean_sidebar_label(_el_label(target_row))

    ok_safe, safe_err = _check_row_delete_safety(
        target_row,
        allow_untagged_single=allow_untagged,
        allow_retire_mgmt_single=allow_retire_mgmt,
    )
    if not ok_safe:
        return False, safe_err

    tok = str(target_row.get("element_token") or "")
    if not tok:
        return False, "target_row missing element_token"

    # Pre-scroll off-viewport target rows into the safe clickable sidebar band before right_click
    cur_xy = _element_xy(target_row)
    if win_geom and win_geom.get("height", 0) > 200 and found_ident:
        y_lo, y_hi = _sidebar_clickable_y_band(win_geom, [target_row])
        prev_y: Optional[int] = None
        unchanged_y = 0
        for _ in range(10):
            if cur_xy is None or (y_lo <= cur_xy[1] <= y_hi):
                break
            sc_dir = "down" if cur_xy[1] > y_hi else "up"
            ok_sb_p, sb_p_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=250)
            if ok_sb_p and sb_p_els:
                y_lo, y_hi = _sidebar_clickable_y_band(win_geom, sb_p_els)
            _scroll_sidebar_cua(
                pid,
                win_id,
                session,
                direction=sc_dir,
                amount=10,
                sb_els=sb_p_els if ok_sb_p else [],
                win_geom=win_geom,
                prefer_coords=(unchanged_y >= 1),
            )
            time.sleep(0.18)
            ok_ref_p, ref_p_els, _ = _read_elements(pid, win_id, session, query=found_ident, max_elements=50)
            hit_p = next((e for e in ref_p_els if _el_ident(e) == found_ident and e.get("element_token")), None) if ok_ref_p else None
            if hit_p is None:
                break
            tok = str(hit_p["element_token"])
            next_xy = _element_xy(hit_p)
            if next_xy is not None and prev_y is not None and abs(next_xy[1] - prev_y) <= 2:
                unchanged_y += 1
                if unchanged_y >= 3:
                    break
            prev_y = cur_xy[1] if cur_xy is not None else None
            cur_xy = next_xy

    def _try_right_click(cur_tok: str) -> tuple[bool, dict[str, Any], str]:
        attempts = [
            ("click", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": cur_tok, "button": "right", "session": session}),
            ("right_click", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": cur_tok, "session": session}),
        ]
        ok_r, r_data, r_err = False, {}, ""
        for rc_tool, rc_payload in attempts:
            ok_r, r_data, r_err = cua_call(rc_tool, rc_payload, timeout_s=8.0)
            rc_trace.append({"tool": rc_tool, "keys": sorted(rc_payload.keys()), "ok": ok_r, "err": r_err[:120]})
            if ok_r:
                return True, r_data, r_err
            if "-25204" in r_err:
                time.sleep(0.12)
                m_open, _, _, _ = _verify_ax_menu_open(
                    pid, win_id, session, "Delete|删除|AXMenu|AXMenuItem", DELETE_ITEM_RE, exclude_sidebar=True
                )
                if m_open:
                    return True, r_data, r_err
                ref_tok = cur_tok
                if found_ident:
                    ok_ref, ref_els, _ = _read_elements(pid, win_id, session, query=found_ident, max_elements=50)
                    if ok_ref and ref_els:
                        hit_ref = next((e for e in ref_els if _el_ident(e) == found_ident and e.get("element_token")), None)
                        if hit_ref:
                            ref_tok = str(hit_ref["element_token"])
                for retry_tool, retry_payload in (
                    ("perform_action", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": ref_tok, "action": "AXShowMenu", "session": session}),
                    ("right_click", {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "element_token": ref_tok, "session": session}),
                ):
                    ok_rt, rt_data, rt_err = cua_call(retry_tool, retry_payload, timeout_s=8.0)
                    rc_trace.append({"tool": f"{retry_tool}_retry", "keys": sorted(retry_payload.keys()), "ok": ok_rt, "err": rt_err[:120]})
                    if ok_rt:
                        return True, rt_data, rt_err
                    if "-25204" in rt_err:
                        time.sleep(0.12)
                        m_open2, _, _, _ = _verify_ax_menu_open(
                            pid, win_id, session, "Delete|删除|AXMenu|AXMenuItem", DELETE_ITEM_RE, exclude_sidebar=True
                        )
                        if m_open2:
                            return True, rt_data, rt_err
        return False, r_data, r_err

    def _has_off_viewport_or_stale(trace_items: list[dict[str, Any]]) -> bool:
        return any(
            any(
                code in str(t.get("err") or "")
                for code in (
                    "element_outside_target_window",
                    "stale_element_token",
                    "invalid_action_target",
                    "not_visible",
                    "offscreen",
                )
            )
            for t in trace_items
        )

    def _scan_delete_menu_item() -> tuple[Optional[dict[str, Any]], int]:
        d_wid = win_id
        menu_q = "Delete|删除|AXMenu|AXMenuItem"
        _, menu_els, _ = _read_elements(pid, win_id, session, query=menu_q, max_elements=300, timeout_ms=1200, max_depth=10)
        item = next(
            (e for e in menu_els if not _is_sidebar_el(e) and DELETE_ITEM_RE.match(_el_label(e).strip()) and e.get("element_token")),
            None,
        )
        if not item:
            _, since_els, _ = _read_elements(pid, win_id, session, max_elements=300, timeout_ms=1000, since="latest")
            item = next(
                (e for e in since_els if not _is_sidebar_el(e) and DELETE_ITEM_RE.match(_el_label(e).strip()) and e.get("element_token")),
                None,
            )
        if not item:
            ok_lw_d, lw_d, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=6.0)
            if ok_lw_d and isinstance(lw_d.get("windows"), list):
                for w in lw_d["windows"]:
                    if not isinstance(w, dict) or w.get("window_id") is None or w.get("is_on_screen") is False:
                        continue
                    cwid = int(w["window_id"])
                    if cwid == win_id:
                        continue
                    _, pm_els, _ = _read_elements(pid, cwid, session, max_elements=160, timeout_ms=900, max_depth=9)
                    hit = next(
                        (e for e in pm_els if not _is_sidebar_el(e) and DELETE_ITEM_RE.match(_el_label(e).strip()) and e.get("element_token")),
                        None,
                    )
                    if hit:
                        item = hit
                        d_wid = cwid
                        break
        if not item:
            _, full_els, _ = _read_elements(pid, win_id, session, max_elements=800, timeout_ms=1500, max_depth=12)
            item = next(
                (e for e in full_els if not _is_sidebar_el(e) and DELETE_ITEM_RE.match(_el_label(e).strip()) and e.get("element_token")),
                None,
            )
        if not item:
            _, app_els, _ = _read_elements(pid, None, session, query=menu_q, max_elements=300, timeout_ms=1200)
            item = next(
                (e for e in app_els if not _is_sidebar_el(e) and DELETE_ITEM_RE.match(_el_label(e).strip()) and e.get("element_token")),
                None,
            )
        return item, d_wid

    rc_trace: list[dict[str, Any]] = []
    delete_item: Optional[dict[str, Any]] = None
    delete_menu_wid = win_id
    err_rc = ""
    max_menu_attempts = 3 if found_ident else 1
    for menu_attempt in range(max_menu_attempts):
        prev_rc_idx = len(rc_trace)
        ok_rc, _, err_rc = _try_right_click(tok)
        if not ok_rc and _has_off_viewport_or_stale(rc_trace[prev_rc_idx:]):
            for direction, steps, amount in (("down", 6, 9), ("up", 8, 9)):
                for step_i in range(steps):
                    ok_sb_s, sb_s_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=250)
                    _scroll_sidebar_cua(
                        pid,
                        win_id,
                        session,
                        direction=direction,
                        amount=amount,
                        sb_els=sb_s_els if ok_sb_s else [],
                        win_geom=win_geom,
                        prefer_coords=(step_i >= 1),
                    )
                    time.sleep(0.2)
                    refreshed_tok = ""
                    if found_ident:
                        ok_ref, ref_els, _ = _read_elements(
                            pid, win_id, session, query=found_ident, max_elements=100, timeout_ms=2200
                        )
                        if ok_ref and ref_els:
                            hit_ref = next((e for e in ref_els if _el_ident(e) == found_ident and e.get("element_token")), None)
                            if hit_ref:
                                refreshed_tok = str(hit_ref["element_token"])
                                cur_xy = _element_xy(hit_ref)
                    if refreshed_tok:
                        tok = refreshed_tok
                        prev_len = len(rc_trace)
                        ok_rc, _, err_rc = _try_right_click(tok)
                        if ok_rc:
                            break
                        if not _has_off_viewport_or_stale(rc_trace[prev_len:]):
                            break
                if ok_rc:
                    break

        if not ok_rc:
            return False, f"right_click failed on {found_conv_id}: {err_rc}"

        time.sleep(0.2)
        delete_item, delete_menu_wid = _scan_delete_menu_item()
        if delete_item is not None:
            break

        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        if menu_attempt + 1 >= max_menu_attempts:
            break

        # Row was clipped by top/bottom sidebar overlay; scroll it toward the center band and refresh token
        ok_sb_m, sb_m_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=300)
        sb_rows = [e for e in (sb_m_els if ok_sb_m else []) if _el_ident(e).startswith("sidebar.conversation.")]
        row_idx = next((idx for idx, e in enumerate(sb_rows) if _el_ident(e) == found_ident), -1)
        y_lo_m, y_hi_m = _sidebar_clickable_y_band(win_geom, sb_rows)
        mid_y = (y_lo_m + y_hi_m) // 2
        if cur_xy is not None:
            nudge_dir = "up" if cur_xy[1] < mid_y else "down"
        elif 0 <= row_idx <= 3:
            nudge_dir = "up"
        else:
            nudge_dir = "down" if menu_attempt == 0 else "up"
        _scroll_sidebar_cua(
            pid,
            win_id,
            session,
            direction=nudge_dir,
            amount=8,
            sb_els=sb_rows,
            win_geom=win_geom,
            prefer_coords=True,
        )
        time.sleep(0.22)
        ok_ref_m, ref_m_els, _ = _read_elements(pid, win_id, session, query=found_ident, max_elements=80, timeout_ms=2000)
        hit_m = next((e for e in ref_m_els if _el_ident(e) == found_ident and e.get("element_token")), None) if ok_ref_m else None
        if hit_m is None and sb_rows:
            ok_sb_m2, sb_m2_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=400)
            if ok_sb_m2:
                hit_m = next((e for e in sb_m2_els if _el_ident(e) == found_ident and e.get("element_token")), None)
        if hit_m is None:
            break
        tok = str(hit_m["element_token"])
        cur_xy = _element_xy(hit_m)

    if not delete_item:
        return False, f"Delete menu item not found after right_click on {current_clean!r} ({found_conv_id})"

    ok_dm, _, err_dm = cua_call(
        "click",
        {
            "target": {"kind": "window", "pid": pid, "window_id": delete_menu_wid},
            "element_token": str(delete_item["element_token"]),
            "session": session,
        },
        timeout_s=8.0,
    )
    if not ok_dm and delete_menu_wid != win_id:
        ok_dm, _, err_dm = cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(delete_item["element_token"]),
                "session": session,
            },
            timeout_s=8.0,
        )
    if not ok_dm and "-25204" not in err_dm:
        return False, f"click Delete menu item failed: {err_dm}"

    # Avoid broad 'OK'/'Delete' substrings in confirm_id_q so sidebar titles ('EndlessInvok', 'delete命令') never consume max_elements!
    confirm_id_q = "action-button-1|action-button-2|OKButton|confirmButton|deleteButton"

    def _locate_confirm_dialog(deep: bool = False) -> tuple[Optional[dict[str, Any]], Optional[int], bool]:
        c_wid: Optional[int] = win_id
        has_cancel = False
        _, c_els, _ = _read_elements(
            pid, win_id, session, query=confirm_id_q, max_elements=120, timeout_ms=2200, max_depth=14
        )
        btn = _find_confirm_delete_button(c_els)
        if any(
            _el_role(e) in ("button", "axbutton") and (_el_ident(e) == "action-button-2" or CANCEL_BTN_RE.match(_el_label(e).strip()))
            for e in c_els
        ):
            has_cancel = True
        if btn is not None:
            return btn, c_wid, has_cancel

        # Shallow top-level AXWindow scan (max_depth=5) catches AXSheet/AXDialog Delete button in ~30ms,
        # bypassing thousands of deep (depth 6-14) chat transcript and sidebar nodes.
        _, c_shallow, _ = _read_elements(pid, win_id, session, max_elements=180, timeout_ms=1100, max_depth=5)
        btn = _find_confirm_delete_button(c_shallow)
        if any(
            _el_role(e) in ("button", "axbutton") and (_el_ident(e) == "action-button-2" or CANCEL_BTN_RE.match(_el_label(e).strip()))
            for e in c_shallow
        ):
            has_cancel = True
        if btn is not None:
            return btn, c_wid, has_cancel

        _, c_since, _ = _read_elements(pid, win_id, session, max_elements=250, timeout_ms=1400, since="latest")
        btn = _find_confirm_delete_button(c_since)
        if any(
            _el_role(e) in ("button", "axbutton") and (_el_ident(e) == "action-button-2" or CANCEL_BTN_RE.match(_el_label(e).strip()))
            for e in c_since
        ):
            has_cancel = True
        if btn is not None:
            return btn, c_wid, has_cancel

        ok_lw_c, lw_c, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=5.0)
        if ok_lw_c and isinstance(lw_c.get("windows"), list):
            for w in lw_c["windows"]:
                if not isinstance(w, dict) or w.get("window_id") is None or w.get("is_on_screen") is False:
                    continue
                swid = int(w["window_id"])
                if swid == win_id:
                    continue
                _, sw_els, _ = _read_elements(pid, swid, session, max_elements=200, timeout_ms=1200, max_depth=12)
                if _window_has_gemini_ui(sw_els):
                    continue
                hit_btn = _find_confirm_delete_button(sw_els)
                if hit_btn is not None:
                    return hit_btn, swid, True
                if any(
                    _el_role(e) in ("button", "axbutton") and (_el_ident(e) == "action-button-2" or CANCEL_BTN_RE.match(_el_label(e).strip()))
                    for e in sw_els
                ):
                    has_cancel = True
                    c_wid = swid

        if deep:
            _, c_app, _ = _read_elements(
                pid, None, session, query=confirm_id_q, max_elements=150, timeout_ms=1800, max_depth=14
            )
            btn = _find_confirm_delete_button(c_app)
            if btn is not None:
                return btn, None, True
            _, c_full, _ = _read_elements(pid, win_id, session, max_elements=900, timeout_ms=2600, max_depth=14)
            btn = _find_confirm_delete_button(c_full)
            if any(
                _el_role(e) in ("button", "axbutton") and (_el_ident(e) == "action-button-2" or CANCEL_BTN_RE.match(_el_label(e).strip()))
                for e in c_full
            ):
                has_cancel = True
        return btn, c_wid, has_cancel

    confirm_btn: Optional[dict[str, Any]] = None
    confirm_wid: Optional[int] = win_id
    has_cancel_btn = False
    for poll_i in range(6):
        time.sleep(0.25)
        confirm_btn, confirm_wid, has_cancel_btn = _locate_confirm_dialog(deep=(poll_i >= 1))
        if confirm_btn is not None or has_cancel_btn:
            break

    def _trigger_confirm(btn: Optional[dict[str, Any]], c_wid: Optional[int], has_cancel: bool) -> bool:
        if btn is not None:
            tok_cf = str(btn["element_token"])
            targets: list[dict[str, Any]] = []
            if c_wid is not None:
                targets.append({"kind": "window", "pid": pid, "window_id": c_wid})
            if c_wid != win_id:
                targets.append({"kind": "window", "pid": pid, "window_id": win_id})
            targets.append({"kind": "app", "pid": pid})
            ok_cf = False
            for tgt in targets:
                ok_cf, _, _ = cua_call(
                    "click",
                    {"target": tgt, "element_token": tok_cf, "session": session},
                    timeout_s=8.0,
                )
                if ok_cf:
                    break
            _trace_step("clicked_delete_confirm", conv_id=found_conv_id, label=_el_label(btn), ok=ok_cf)
            return True
        if has_cancel:
            tgt_k = {"kind": "window", "pid": pid, "window_id": c_wid if c_wid is not None else win_id}
            cua_call("press_key", {"target": tgt_k, "key": "return", "session": session}, timeout_s=6.0)
            _trace_step("pressed_return_delete_confirm", conv_id=found_conv_id, confirm_wid=c_wid)
            return True
        return False

    _trigger_confirm(confirm_btn, confirm_wid, has_cancel_btn)

    # Verify row disappeared from sidebar using full 2500ms budget so deep rows never false-positive time out!
    for verify_i in range(8):
        time.sleep(0.25)
        if found_ident:
            ok_v, v_els, _ = _read_elements(
                pid, win_id, session, query=found_ident, max_elements=150, timeout_ms=2500, max_depth=12
            )
            if ok_v and not any(_el_ident(e) == found_ident for e in v_els):
                return True, "deleted"
        else:
            ok_v, v_els, _ = _read_elements(
                pid, win_id, session, query="sidebar.conversation.", max_elements=500, timeout_ms=2500, max_depth=12
            )
            if ok_v and not any(_clean_sidebar_label(_el_label(e)) == current_clean for e in v_els):
                return True, "deleted"
        if verify_i == 3:
            retry_btn, retry_wid, retry_cancel = _locate_confirm_dialog(deep=True)
            if retry_btn is not None or retry_cancel:
                _trigger_confirm(retry_btn, retry_wid, retry_cancel)

    cua_call(
        "press_key",
        {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
        timeout_s=5.0,
    )
    return False, f"row {current_clean!r} ({found_conv_id}) still present in sidebar after delete confirmation"



def _should_yield_delete_batch(root: Path, opts: Options, started_at: float) -> str:
    """Return non-empty reason if delete batch must yield immediately to time-slice, P0 (重新上线/重新连接), or P1/P2 (dispatch/rename)."""
    max_hold_s = 18.0
    with contextlib.suppress(Exception):
        max_hold_s = max(5.0, float(os.environ.get("GEMINI_DELETE_BATCH_MAX_HOLD_SEC", "18.0") or "18.0"))
    if started_at > 0:
        held_s = time.time() - started_at
        if held_s >= max_hold_s:
            return f"delete_batch_time_slice({held_s:.1f}s)"

    # 1) Check if any eligible P1 dispatch, send, or rename job is waiting in pending/
    with contextlib.suppress(Exception):
        gates = evaluate_global_gates(opts)
        if not (gates.get("hard_blocked_by") or []):
            disp_blocked = gates.get("dispatch_blocked_by") or []
            allow_disp = not bool(disp_blocked)
            allow_mgmt_disp = not any(not str(b).startswith("open_cap(") for b in disp_blocked)
            ready, _ = eligible_jobs(root, opts, gates["open_dirs"], allow_dispatch=allow_disp, allow_mgmt_dispatch=allow_mgmt_disp)
            for cand in ready:
                ck = job_kind(cand)
                if ck in ("dispatch", "rename", "send"):
                    return f"higher_priority_{ck}_ready:{cand['id']}"

    # 2) Check if gemini-allow has a fresh reconnect signal in ChatInfo2.store (P0 重新上线/重新连接 signal)
    env_base = os.environ.get("GEMINI_CACHE_BASE", "").strip()
    caches_root = Path(env_base).expanduser() if env_base else (Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS")
    with contextlib.suppress(Exception):
        if caches_root.is_dir():
            # CoreData epoch is 2001-01-01 00:00:00 UTC (+978307200s from Unix epoch)
            coredata_cutoff = (started_at - 4.0) - 978307200.0
            stores = sorted(caches_root.glob("**/ChatInfo2.store"), key=lambda p: p.stat().st_mtime, reverse=True)
            for db_path in stores[:2]:
                if db_path.stat().st_mtime < started_at - 2.0:
                    continue
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.3)
                try:
                    cur = conn.cursor()
                    rows = cur.execute(
                        "SELECT ZISUSERTURN, ZBYTESIZE, ZCREATEDTIME FROM ZCHATMESSAGESTOREDMODEL "
                        "WHERE ZISUSERTURN = 1 AND ZBYTESIZE > 0 AND ZBYTESIZE <= 512 AND ZCREATEDTIME >= ? "
                        "ORDER BY ZCREATEDTIME DESC LIMIT 1",
                        (coredata_cutoff,),
                    ).fetchall()
                    if rows:
                        return "p0_remote_reconnect_short_turn_detected"
                    assist_rows = cur.execute(
                        "SELECT ZISUSERTURN, ZBYTESIZE, ZCREATEDTIME FROM ZCHATMESSAGESTOREDMODEL "
                        "WHERE ZISUSERTURN = 0 AND ZBYTESIZE > 0 AND ZBYTESIZE <= 4096 AND ZCREATEDTIME >= ? "
                        "ORDER BY ZCREATEDTIME DESC LIMIT 1",
                        (coredata_cutoff,),
                    ).fetchall()
                    if assist_rows:
                        return "p0_assistant_reconnect_turn_detected"
                finally:
                    conn.close()
    return ""


@contextlib.contextmanager
def _short_delete_row_guard(jid: str, title: str, *, enabled: bool):
    """Acquire dispatch-guard ONLY for a single ~2s row delete so ~/.gemini-allow.STOP is never held across batches."""
    begun = False
    if enabled and guard is not None:
        with contextlib.suppress(Exception):
            guard.cmd_begin(
                argparse.Namespace(
                    id=f"queue-{jid}",
                    title=title,
                    owner="dispatch-queue-delete",
                    ttl=20.0,
                    watch_pid=os.getpid(),
                    wait_pause=0.4,
                    ignore_quota=True,
                )
            )
            begun = True
    try:
        yield
    finally:
        if begun and guard is not None:
            with contextlib.suppress(Exception):
                guard.cmd_end(argparse.Namespace(id=f"queue-{jid}"))


def cua_delete_executor(job: dict[str, Any], opts: Options) -> tuple[int, str]:
    """Pure-background Gemini.app sidebar conversation deletion executor (single-target & terminal-prefix batch modes)."""
    jid = job["id"]
    session = f"qdel-{jid}-{secrets.token_hex(3)}"
    conv_id = str(job.get("conversation_id") or "").strip()
    match_title = str(job.get("match_title") or "").strip()
    raw_job_pf = job.get("prefixes") or ([job["prefix"]] if job.get("prefix") else [])
    prefixes = [str(p).strip() for p in raw_job_pf if str(p).strip()]
    max_delete = max(1, int(job.get("max_delete") or 50))
    allow_untagged = bool(job.get("allow_untagged", False) and conv_id)
    allow_retire_mgmt = bool(job.get("allow_retire_mgmt", False) and conv_id and not prefixes)

    pid: Optional[int] = None
    win_id: Optional[int] = None
    parent_conv_ident = ""
    is_secondary_win = False
    try:
        resolved_pid, wins, err_w = _resolve_gemini_windows(session)
        if not resolved_pid or not wins:
            return 1, json.dumps({"status": "failed", "detail": f"resolve Gemini window failed: {err_w}"}, ensure_ascii=False)
        pid = int(resolved_pid)
        on_screen_wins = [w for w in wins if w.get("is_on_screen") is not False]
        verified_wid: Optional[int] = None
        err_v = ""
        if len(on_screen_wins) >= 2:
            verified_wid, _, err_v = _pick_verified_gemini_window(pid, on_screen_wins[1:], session, require_gemini_ui=True)
            if verified_wid is not None:
                is_secondary_win = True
        if verified_wid is None:
            verified_wid, _, err_v = _pick_verified_gemini_window(pid, wins, session, require_gemini_ui=True)
        if verified_wid is None:
            return 1, json.dumps({"status": "failed", "detail": f"no readable Gemini.app window: {err_v}"}, ensure_ascii=False)
        win_id = verified_wid
        _ACTIVE_LAST_UI.update({"pid": pid, "window_id": win_id, "session": session})
        chosen_win_meta = next((w for w in wins if int(w.get("window_id") or -1) == win_id), {})
        win_geom = _extract_window_geometry(chosen_win_meta)

        cua_call(
            "press_key",
            {"target": {"kind": "window", "pid": pid, "window_id": win_id}, "key": "escape", "session": session},
            timeout_s=5.0,
        )
        time.sleep(0.1)

        ok_sb, sb_els, sb_md = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500, timeout_ms=3500)
        if not ok_sb:
            return 1, json.dumps({"status": "failed", "detail": f"sidebar read failed: {sb_md}"}, ensure_ascii=False)
        if not any(_el_ident(e).startswith("sidebar.conversation.") for e in sb_els):
            if _ensure_sidebar_expanded(pid, win_id, session):
                ok_sb, sb_els, sb_md = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500, timeout_ms=3500)
        if not any(_el_ident(e).startswith("sidebar.conversation.") for e in sb_els):
            return 1, json.dumps({"status": "failed", "detail": "sidebar has 0 conversation rows (collapsed or non-native window)"}, ensure_ascii=False)
        for el in sb_els:
            ident = _el_ident(el)
            if ident.startswith("sidebar.conversation.") and el.get("selected") is True:
                parent_conv_ident = ident
                break

        deleted_items: list[dict[str, str]] = []
        deleted_idents: set[str] = set()
        batch_started_at = time.time()
        root_dir = queue_root()

        if prefixes:
            # Scroll to top of sidebar first so batch sweep covers top -> bottom deterministically
            prev_head: tuple[str, ...] = ()
            for _ in range(5):
                cur_head = tuple(_el_ident(e) for e in sb_els[:6] if _el_ident(e).startswith("sidebar.conversation."))
                if cur_head and cur_head == prev_head:
                    break
                prev_head = cur_head
                _scroll_sidebar_cua(pid, win_id, session, direction="up", amount=15, sb_els=sb_els, win_geom=win_geom)
                time.sleep(0.18)
                ok_sb_u, sb_els_u, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
                if ok_sb_u and sb_els_u:
                    sb_els = sb_els_u

            stagnant_steps = 0
            scroll_steps = 0
            last_tail_sig: tuple[str, ...] = ()
            did_return_top_sweep = False
            failed_rows: list[str] = []
            failed_idents: set[str] = set()

            def _is_row_in_viewport(row_el: dict[str, Any], all_rows: Optional[list[dict[str, Any]]] = None) -> bool:
                if not win_geom or win_geom.get("height", 0) <= 200:
                    return True
                xy = _element_xy(row_el)
                if xy is None:
                    return True
                y_lo_v, y_hi_v = _sidebar_clickable_y_band(win_geom, all_rows)
                return y_lo_v <= xy[1] <= y_hi_v

            while len(deleted_items) < max_delete:
                if deleted_items or failed_idents or scroll_steps > 0:
                    early_yield = _should_yield_delete_batch(root_dir, opts, batch_started_at)
                    if early_yield:
                        _trace_step("batch_delete_yielded", reason=early_yield, deleted_so_far=len(deleted_items))
                        if not is_secondary_win and parent_conv_ident and parent_conv_ident not in deleted_idents:
                            _restore_selected_conversation(pid, win_id, parent_conv_ident, session)
                        return 0, json.dumps(
                            {
                                "status": "yielded",
                                "deleted_count": len(deleted_items),
                                "deleted": deleted_items,
                                "detail": early_yield,
                            },
                            ensure_ascii=False,
                        )
                ok_sb, sb_els, sb_md = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
                if not ok_sb:
                    return 1, json.dumps(
                        {"status": "failed", "detail": f"sidebar read failed during batch delete: {sb_md}", "deleted": deleted_items},
                        ensure_ascii=False,
                    )
                in_view_match: Optional[dict[str, Any]] = None
                any_match: Optional[dict[str, Any]] = None
                for el in sb_els:
                    ident = _el_ident(el)
                    if (
                        not ident.startswith("sidebar.conversation.")
                        or not el.get("element_token")
                        or ident in deleted_idents
                        or ident in failed_idents
                    ):
                        continue
                    clean = _clean_sidebar_label(_el_label(el))
                    if not any(clean.startswith(p) for p in prefixes):
                        continue
                    ok_safe, _ = _check_row_delete_safety(el, allow_untagged_single=False)
                    if not ok_safe:
                        continue
                    if any_match is None:
                        any_match = el
                    if _is_row_in_viewport(el, sb_els):
                        in_view_match = el
                        break

                match_row = in_view_match or any_match
                if match_row is not None:
                    if deleted_items:
                        yield_reason = _should_yield_delete_batch(root_dir, opts, batch_started_at)
                        if yield_reason:
                            _trace_step("batch_delete_yielded", reason=yield_reason, deleted_so_far=len(deleted_items))
                            if not is_secondary_win and parent_conv_ident and parent_conv_ident not in deleted_idents:
                                _restore_selected_conversation(pid, win_id, parent_conv_ident, session)
                            return 0, json.dumps(
                                {
                                    "status": "yielded",
                                    "deleted_count": len(deleted_items),
                                    "deleted": deleted_items,
                                    "detail": yield_reason,
                                },
                                ensure_ascii=False,
                            )
                    row_ident = _el_ident(match_row)
                    row_cid = row_ident.replace("sidebar.conversation.", "", 1)
                    row_title = _clean_sidebar_label(_el_label(match_row))
                    with _short_delete_row_guard(jid, str(job.get("title") or "delete"), enabled=opts.use_guard):
                        ok_del, del_detail = _perform_sidebar_row_delete_cua(
                            pid, win_id, match_row, session, win_geom=win_geom, allow_untagged=False
                        )
                    if not ok_del:
                        failed_idents.add(row_ident)
                        failed_rows.append(f"{row_title!r} ({row_cid}): {del_detail}")
                        _trace_step("batch_row_delete_failed", conv_id=row_cid, title=row_title, detail=del_detail[:120])
                        continue
                    deleted_idents.add(row_ident)
                    deleted_items.append({"conversation_id": row_cid, "title": row_title})
                    _trace_step("batch_row_deleted", conv_id=row_cid, title=row_title, count=len(deleted_items))
                    stagnant_steps = 0
                    last_tail_sig = ()
                    time.sleep(0.15)
                    continue

                tail_sig = tuple(_el_ident(e) for e in sb_els[-8:] if _el_ident(e).startswith("sidebar.conversation."))
                if tail_sig and tail_sig == last_tail_sig:
                    stagnant_steps += 1
                else:
                    stagnant_steps = 0
                    last_tail_sig = tail_sig

                if stagnant_steps >= 2 or scroll_steps >= 20:
                    if not did_return_top_sweep:
                        did_return_top_sweep = True
                        stagnant_steps = 0
                        scroll_steps = 0
                        last_tail_sig = ()
                        top_head: tuple[str, ...] = ()
                        for _ in range(8):
                            ok_t, t_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
                            if ok_t and t_els:
                                sb_els = t_els
                            cur_h = tuple(_el_ident(e) for e in sb_els[:6] if _el_ident(e).startswith("sidebar.conversation."))
                            if cur_h and cur_h == top_head:
                                break
                            top_head = cur_h
                            _scroll_sidebar_cua(pid, win_id, session, direction="up", amount=15, sb_els=sb_els, win_geom=win_geom)
                            time.sleep(0.18)
                        continue
                    break

                _scroll_sidebar_cua(pid, win_id, session, direction="down", amount=10, sb_els=sb_els, win_geom=win_geom)
                scroll_steps += 1
                time.sleep(0.2)

            if not is_secondary_win and parent_conv_ident and parent_conv_ident not in deleted_idents:
                _restore_selected_conversation(pid, win_id, parent_conv_ident, session)

            if failed_rows:
                return 1, json.dumps(
                    {
                        "status": "failed",
                        "detail": f"deleted {len(deleted_items)}, failed {len(failed_rows)}: {failed_rows[0]}",
                        "deleted_count": len(deleted_items),
                        "deleted": deleted_items,
                    },
                    ensure_ascii=False,
                )

            return 0, json.dumps(
                {
                    "status": "deleted",
                    "deleted_count": len(deleted_items),
                    "deleted": deleted_items,
                    "detail": f"deleted {len(deleted_items)} conversation(s) matching {prefixes}",
                },
                ensure_ascii=False,
            )

        # Single-target delete mode (--conversation-id or --match-title)
        cand_conv_ids = _resolve_sidebar_conv_ids_from_db(conv_id) if conv_id else []
        target_row = _find_sidebar_delete_single_row(sb_els, cand_conv_ids, match_title)
        if target_row is None:
            for cid in cand_conv_ids:
                w_id = f"sidebar.conversation.{cid}" if not cid.startswith("sidebar.conversation.") else cid
                ok_d, direct_els, _ = _read_elements(pid, win_id, session, query=w_id, max_elements=100)
                if ok_d and direct_els:
                    target_row = _find_sidebar_delete_single_row(direct_els, [cid], match_title)
                    if target_row is not None:
                        break
        if target_row is None and match_title:
            ok_d, direct_els, _ = _read_elements(pid, win_id, session, query=re.escape(match_title[:40]), max_elements=100)
            if ok_d and direct_els:
                target_row = _find_sidebar_delete_single_row(direct_els, cand_conv_ids, match_title)
        if target_row is None and conv_id and _conversation_exists_in_local_db(conv_id) is False:
            return 0, json.dumps(
                {
                    "status": "deleted",
                    "conversation_id": conv_id,
                    "title": match_title,
                    "deleted_count": 0,
                    "deleted": [],
                    "idempotent": True,
                    "detail": f"conversation {conv_id!r} absent from local ChatInfo2.store; idempotently converged",
                },
                ensure_ascii=False,
            )
        if target_row is None:
            for direction, steps, amount in (("down", 14, 10), ("up", 8, 15)):
                prev_sig = _sidebar_boundary_signature(sb_els)
                unchanged_steps = 0
                for _ in range(steps):
                    _scroll_sidebar_cua(
                        pid, win_id, session, direction=direction, amount=amount, sb_els=sb_els, win_geom=win_geom
                    )
                    time.sleep(0.22)
                    ok_sb, sb_els, sb_md = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
                    if ok_sb:
                        target_row = _find_sidebar_delete_single_row(sb_els, cand_conv_ids, match_title)
                        if target_row is not None:
                            break
                    if not ok_sb or len(sb_els) >= 500:
                        for cid in cand_conv_ids:
                            w_id = f"sidebar.conversation.{cid}" if not cid.startswith("sidebar.conversation.") else cid
                            ok_d, direct_els, _ = _read_elements(pid, win_id, session, query=w_id, max_elements=100)
                            if ok_d and direct_els:
                                target_row = _find_sidebar_delete_single_row(direct_els, [cid], match_title)
                                if target_row is not None:
                                    break
                        if target_row is not None:
                            break
                    if ok_sb:
                        cur_sig = _sidebar_boundary_signature(sb_els)
                        if cur_sig != ("", "") and cur_sig == prev_sig:
                            unchanged_steps += 1
                            if unchanged_steps >= 2:
                                break
                        else:
                            unchanged_steps = 0
                        prev_sig = cur_sig
                if target_row is not None:
                    break

        if target_row is None:
            if conv_id and _conversation_exists_in_local_db(conv_id) is False:
                return 0, json.dumps(
                    {
                        "status": "deleted",
                        "conversation_id": conv_id,
                        "title": match_title,
                        "deleted_count": 0,
                        "deleted": [],
                        "idempotent": True,
                        "detail": f"conversation {conv_id!r} absent from local ChatInfo2.store; idempotently converged",
                    },
                    ensure_ascii=False,
                )
            return 1, json.dumps(
                {"status": "failed", "detail": f"sidebar conversation not found for delete target={conv_id or match_title!r}"},
                ensure_ascii=False,
            )

        found_ident = _el_ident(target_row)
        found_cid = found_ident.replace("sidebar.conversation.", "", 1)
        found_title = _clean_sidebar_label(_el_label(target_row))
        with _short_delete_row_guard(jid, str(job.get("title") or "delete"), enabled=opts.use_guard):
            ok_del, detail = _perform_sidebar_row_delete_cua(
                pid, win_id, target_row, session, win_geom=win_geom, allow_untagged=allow_untagged, allow_retire_mgmt=allow_retire_mgmt
            )
        if not is_secondary_win and parent_conv_ident and parent_conv_ident != found_ident:
            _restore_selected_conversation(pid, win_id, parent_conv_ident, session)
        if not ok_del:
            return 1, json.dumps({"status": "failed", "detail": detail}, ensure_ascii=False)
        return 0, json.dumps(
            {
                "status": "deleted",
                "conversation_id": found_cid,
                "title": found_title,
                "deleted_count": 1,
                "deleted": [{"conversation_id": found_cid, "title": found_title}],
                "detail": detail,
            },
            ensure_ascii=False,
        )
    finally:
        with contextlib.suppress(Exception):
            cua_call("end_session", {"session": session}, timeout_s=8.0)


def run_delete_job(root: Path, job: dict[str, Any], opts: Options) -> dict[str, Any]:
    _reset_active_trace()
    jid = job["id"]
    with queue_lock(root):
        if not job_file(root, "pending", jid).exists():
            return {"id": jid, "kind": "delete", "outcome": "gone"}
        add_history(job, "claimed")
        move_job(root, job, "pending", "running")
    target_desc = ",".join(job.get("prefixes") or []) or job.get("conversation_id") or job.get("match_title")
    log(f"QUEUE delete-claim {jid} target={target_desc!r}")

    started = time.time()
    try:
        if opts.executor is not None:
            rc, out = opts.executor(job, prompt_file(root, jid), opts)
        else:
            backend = resolve_executor_backend(opts.backend)
            if backend == "native-ax":
                rc, out = native_ax_delete_executor(job, opts)
                parsed_del = parse_executor_output(out) or {}
                if rc != 0 and should_fallback_native_ax_to_cua(opts.backend, str(parsed_del.get("code") or "")):
                    log(f"QUEUE delete-fallback {jid} native-ax -> cua ({_format_native_ax_fallback_diag(parsed_del, out)})")
                    rc, out = cua_delete_executor(job, opts)
            else:
                rc, out = cua_delete_executor(job, opts)
    except Exception as exc:
        rc, out = 1, f"delete executor exception: {exc}"
    elapsed = round(time.time() - started, 1)

    result = parse_executor_output(out)
    status = (result or {}).get("status")
    log(f"QUEUE delete-executor {jid} rc={rc} status={status} elapsed={elapsed}s")

    if status == "deferred_needs_focus":
        return _defer_job_for_needs_focus(
            root,
            job,
            str((result or {}).get("detail") or "deferred to avoid stealing focus"),
            kind="delete",
        )

    if status == "yielded":
        deleted_list = list((result or {}).get("deleted") or [])
        if job.get("close_tracker", True):
            for item in deleted_list:
                cid = str(item.get("conversation_id") or "").strip()
                ctitle = str(item.get("title") or "").strip()
                if cid:
                    _close_in_tracker_if_needed(job, cid, ctitle or "[已完成]")
        yield_detail = str((result or {}).get("detail") or "yielded_to_higher_priority")
        prev_total = int(job.get("batch_deleted_total") or 0)
        new_total = prev_total + len(deleted_list)
        prev_max = max(1, int(job.get("max_delete") or 50))
        remaining_max = prev_max - len(deleted_list)
        if len(deleted_list) > 0 and remaining_max <= 0:
            with queue_lock(root):
                job["finished_at"] = time.time()
                job["batch_deleted_total"] = new_total
                job["result"] = {
                    "deleted_count": new_total,
                    "deleted": deleted_list,
                    "detail": yield_detail,
                }
                add_history(job, "deleted", f"count={new_total} (slice_cap:{yield_detail})")
                move_job(root, job, "running", "done")
                cleanup_sidecars(root, jid)
            log(f"QUEUE delete-done {jid} deleted_count={new_total}")
            return {"id": jid, "kind": "delete", "outcome": "deleted", "deleted_count": new_total}
        backoff_s = 12.0 if yield_detail.startswith(("p0_", "delete_batch_time_slice")) else 3.0
        with queue_lock(root):
            job["batch_deleted_total"] = new_total
            if deleted_list:
                job["max_delete"] = max(1, remaining_max)
            job["not_before"] = time.time() + backoff_s
            add_history(job, "yielded", f"deleted={len(deleted_list)} total={new_total} reason={yield_detail}")
            move_job(root, job, "running", "pending")
            cleanup_sidecars(root, jid)
        log(f"QUEUE delete-yield {jid} partial_deleted={len(deleted_list)} total_deleted={new_total} reason={yield_detail}")
        return {"id": jid, "kind": "delete", "outcome": "yielded", "deleted_count": len(deleted_list), "detail": yield_detail}

    if status == "deleted":
        deleted_list = list((result or {}).get("deleted") or [])
        deleted_count = int((result or {}).get("deleted_count", len(deleted_list)))
        total_deleted_count = int(job.get("batch_deleted_total") or 0) + deleted_count
        closed_ids: list[str] = []
        if job.get("close_tracker", True):
            close_items = list(deleted_list)
            if not close_items:
                fallback_cid = str((result or {}).get("conversation_id") or job.get("conversation_id") or "").strip()
                fallback_title = str((result or {}).get("title") or job.get("match_title") or "").strip()
                if fallback_cid:
                    close_items.append({"conversation_id": fallback_cid, "title": fallback_title})
            for item in close_items:
                cid = str(item.get("conversation_id") or "").strip()
                ctitle = str(item.get("title") or "").strip()
                if cid:
                    close_title = ctitle if TERMINAL_STATUS_RE.match(ctitle) else (f"[已完成]{ctitle[5:]}" if ctitle.startswith(("[进行中]", "[待开始]")) else "[已完成]")
                    ok_c, _ = _close_in_tracker_if_needed(job, cid, close_title)
                    if ok_c:
                        closed_ids.append(cid)
        job["finished_at"] = time.time()
        job["batch_deleted_total"] = total_deleted_count
        job["result"] = {
            "deleted_count": total_deleted_count,
            "deleted": deleted_list,
            "conversation_id": str((result or {}).get("conversation_id") or ""),
            "tracker_closed_ids": closed_ids,
            "detail": str((result or {}).get("detail") or ""),
        }
        add_history(job, "deleted", f"count={total_deleted_count}")
        move_job(root, job, "running", "done")
        cleanup_sidecars(root, jid)
        log(f"QUEUE delete-done {jid} deleted_count={total_deleted_count}")
        return {"id": jid, "kind": "delete", "outcome": "deleted", "deleted_count": total_deleted_count}

    err_msg = extract_executor_error(out)
    detail = str((result or {}).get("detail") or (f"rc={rc}: {err_msg}" if err_msg else f"rc={rc}, unparseable output"))[:300]
    record_failure_bundle(
        job,
        event="delete_failed",
        reason=detail,
        elapsed=elapsed,
        capture_screenshots=(opts.executor is None and not probe_screen_locked()),
    )
    if any(tag in detail for tag in ("refused_protected_mgmt:", "refused_active_task:", "refused_non_terminal:")):
        with queue_lock(root):
            job["finished_at"] = time.time()
            job["last_error"] = detail
            add_history(job, "failed", detail)
            move_job(root, job, "running", "failed")
            cleanup_sidecars(root, jid)
        log(f"QUEUE delete-refused {jid} detail={detail}")
        return {"id": jid, "kind": "delete", "outcome": "failed", "detail": detail}
    to = fail_or_retry(root, job, "running", detail)
    return {"id": jid, "kind": "delete", "outcome": to}


def native_ax_send_executor(job: dict[str, Any], prompt_path: Path, opts: Options) -> tuple[int, str]:
    _ = opts
    conv_id = str(job.get("conversation_id") or "").strip()
    match_title = str(job.get("match_title") or "").strip()
    args = ["--ax-send", "--prompt-file", str(prompt_path)]
    if conv_id:
        args.extend(["--conv-id", conv_id])
    if match_title:
        args.extend(["--match-title", match_title])
    rc, data, err, deferred_focus = _run_gemini_allow_with_focus_policy(args, job, timeout_s=90.0)
    if deferred_focus:
        return 1, json.dumps(data, ensure_ascii=False)
    status = str(data.get("status") or "")
    code = str(data.get("code") or "")
    if rc == 0 and data.get("ok") and status == "sent":
        return 0, json.dumps(
            {
                "status": "sent",
                "conversation_id": str(data.get("conversation_id") or conv_id),
                "title": str(data.get("title") or match_title),
                "backend": "native-ax",
            },
            ensure_ascii=False,
        )
    if status in ("deferred_user_draft", "busy_streaming") or code in ("deferred_user_draft", "conversation_streaming"):
        norm_status = "busy_streaming" if ("streaming" in status or "streaming" in code) else "deferred_user_draft"
        return 1, json.dumps(
            {
                "status": norm_status,
                "code": code or norm_status,
                "detail": str(data.get("detail") or data.get("error") or err or norm_status),
            },
            ensure_ascii=False,
        )
    nat_err = str(data.get("detail") or data.get("error") or err or "").strip()
    return 1, json.dumps(
        {
            "status": "failed",
            "code": code or "ax_failed",
            "detail": nat_err or f"native-ax send failed (rc={rc})",
        },
        ensure_ascii=False,
    )


def run_send_job(root: Path, job: dict[str, Any], opts: Options) -> dict[str, Any]:
    _reset_active_trace()
    jid = job["id"]
    ppath = prompt_file(root, jid)
    ppath.write_text(str(job.get("prompt") or ""), encoding="utf-8")
    with queue_lock(root):
        if not job_file(root, "pending", jid).exists():
            return {"id": jid, "kind": "send", "outcome": "gone"}
        add_history(job, "claimed")
        move_job(root, job, "pending", "running")
    target_desc = job.get("conversation_id") or job.get("match_title") or ""
    log(f"QUEUE send-claim {jid} target={target_desc!r}")

    started = time.time()
    try:
        if opts.executor is not None:
            rc, out = opts.executor(job, ppath, opts)
        else:
            rc, out = native_ax_send_executor(job, ppath, opts)
    except Exception as exc:
        rc, out = 1, f"send executor exception: {exc}"
    elapsed = round(time.time() - started, 1)

    result = parse_executor_output(out)
    status = (result or {}).get("status")
    res_code = str((result or {}).get("code") or "")
    log(f"QUEUE send-executor {jid} rc={rc} status={status} elapsed={elapsed}s")

    if status == "deferred_needs_focus":
        return _defer_job_for_needs_focus(
            root,
            job,
            str((result or {}).get("detail") or "deferred to avoid stealing focus"),
            kind="send",
        )
    if status in ("deferred_user_draft", "busy_streaming") or res_code in ("deferred_user_draft", "conversation_streaming"):
        detail = str((result or {}).get("detail") or status or res_code)
        with queue_lock(root):
            job["not_before"] = time.time() + 15.0
            add_history(job, status or res_code, detail)
            move_job(root, job, "running", "pending")
            cleanup_sidecars(root, jid)
        log(f"QUEUE send-defer {jid} reason={res_code or status} (15s)")
        return {"id": jid, "kind": "send", "outcome": status or res_code, "detail": detail}
    if status == "sent":
        conv = str((result or {}).get("conversation_id") or job.get("conversation_id") or "").strip()
        job["finished_at"] = time.time()
        job["result"] = {
            "conversation_id": conv,
            "title": str((result or {}).get("title") or job.get("match_title") or ""),
        }
        add_history(job, "sent", conv)
        move_job(root, job, "running", "done")
        cleanup_sidecars(root, jid)
        log(f"QUEUE send-done {jid} conversation={conv}")
        return {"id": jid, "kind": "send", "outcome": "sent", "conversation_id": conv}

    err_msg = extract_executor_error(out)
    detail = str((result or {}).get("detail") or (f"rc={rc}: {err_msg}" if err_msg else f"rc={rc}, unparseable output"))[:300]
    to = fail_or_retry(root, job, "running", detail)
    return {"id": jid, "kind": "send", "outcome": to}


def run_job(root: Path, job: dict[str, Any], opts: Options) -> dict[str, Any]:
    _reset_active_trace()
    kind = job_kind(job)
    if kind == "rename":
        return run_rename_job(root, job, opts)
    if kind == "delete":
        return run_delete_job(root, job, opts)
    if kind == "send":
        return run_send_job(root, job, opts)
    jid = job["id"]
    with queue_lock(root):
        if not job_file(root, "pending", jid).exists():
            return {"id": jid, "outcome": "gone"}
        add_history(job, "claimed")
        move_job(root, job, "pending", "running")
    pfile = prompt_file(root, jid)
    pfile.write_text(job["prompt"] + "\n", encoding="utf-8")
    log(f"QUEUE claim {jid} title={job['title']!r} dir={job['dir']} owner={job.get('owner') or '-'}")

    begun = False
    deferred_for_draft = False
    deferred_for_focus_detail: Optional[str] = None
    captured_wctx: dict[str, Any] = {}
    try:
        if opts.use_guard and guard is not None:
            res = guard.cmd_begin(
                argparse.Namespace(
                    id=f"queue-{jid}",
                    title=job["title"],
                    owner="dispatch-queue",
                    ttl=float(opts.exec_timeout + 180),
                    watch_pid=os.getpid(),
                    wait_pause=5.0,
                    ignore_quota=False,
                )
            )
            if res.get("blocked_by_quota"):
                add_history(job, "quota_blocked_before_start")
                move_job(root, job, "running", "pending")
                cleanup_sidecars(root, jid)
                return {"id": jid, "outcome": "quota"}
            begun = True
        started = time.time()
        ran_native = False
        backend_chosen = resolve_executor_backend(opts.backend) if opts.executor is None else ""
        if opts.executor is None and backend_chosen == "native-ax":
            try:
                rc, out = dispatch_executor(job, pfile, opts, None)
            except Exception as exc:
                rc, out = 1, json.dumps({"status": "failed", "code": "ax_failed", "detail": f"native-ax exception: {exc}"})
            nat_res = parse_executor_output(out) or {}
            if nat_res.get("status") == "deferred_user_draft":
                deferred_for_draft = True
                captured_wctx = {"backend": "native-ax", "draft_preview": str(nat_res.get("detail") or "")}
                ran_native = True
            elif nat_res.get("status") == "deferred_needs_focus":
                deferred_for_focus_detail = str(nat_res.get("detail") or "deferred to avoid stealing focus")
                ran_native = True
            elif (
                rc != 0
                and nat_res.get("status") not in ("quota_exhausted", "model_unavailable")
                and should_fallback_native_ax_to_cua(opts.backend, str(nat_res.get("code") or ""))
            ):
                log(f"QUEUE dispatch-fallback {jid} native-ax -> cua ({_format_native_ax_fallback_diag(nat_res, out)})")
            else:
                ran_native = True
                if nat_res.get("status") not in ("dispatched", "quota_exhausted", "model_unavailable"):
                    pre_err = extract_executor_error(out)
                    pre_detail = str(nat_res.get("detail") or (f"rc={rc}: {pre_err}" if pre_err else f"rc={rc}"))[:300]
                    if not QUOTA_BANNER_RE.search(pre_detail):
                        record_failure_bundle(
                            job,
                            event="attempt_failed",
                            reason=pre_detail,
                            phase=read_phase(root, jid),
                            elapsed=round(time.time() - started, 1),
                            workspace_ctx={"backend": "native-ax", "code": nat_res.get("code")},
                            capture_screenshots=(not probe_screen_locked()),
                        )

        if not ran_native:
            with offscreen_gemini_workspace(jid, enabled=opts.use_agent_display) as workspace_ctx:
                captured_wctx = dict(workspace_ctx)
                if workspace_ctx.get("has_user_draft"):
                    deferred_for_draft = True
                    rc, out = 0, ""
                else:
                    try:
                        if opts.executor is not None:
                            rc, out = opts.executor(job, pfile, opts)
                        elif backend_chosen == "native-ax":
                            rc, out = cua_direct_executor(job, pfile, opts, workspace_ctx)
                        else:
                            rc, out = dispatch_executor(job, pfile, opts, workspace_ctx)
                    except Exception as exc:  # never leave the job stuck in running/
                        rc, out = 1, f"executor exception: {exc}"
                        _trace_step("executor_exception", error=str(exc))
                    # Capture UI screenshot BEFORE workspace finally closes/restores window if dispatch failed
                    pre_res = parse_executor_output(out)
                    if (pre_res or {}).get("status") not in ("dispatched", "quota_exhausted", "model_unavailable"):
                        pre_err = extract_executor_error(out)
                        pre_detail = str((pre_res or {}).get("detail") or (f"rc={rc}: {pre_err}" if pre_err else f"rc={rc}"))[:1200]
                        if not QUOTA_BANNER_RE.search(pre_detail):
                            record_failure_bundle(
                                job,
                                event="attempt_failed",
                                reason=pre_detail,
                                phase=read_phase(root, jid),
                                elapsed=round(time.time() - started, 1),
                                workspace_ctx=captured_wctx,
                                capture_screenshots=(opts.executor is None),
                            )
        elapsed = round(time.time() - started, 1)
    finally:
        if begun and guard is not None:
            with contextlib.suppress(Exception):
                guard.cmd_end(argparse.Namespace(id=f"queue-{jid}"))

    if deferred_for_draft:
        job["not_before"] = time.time() + 15.0
        draft_msg = f"unsent draft text in Gemini.app composer: {captured_wctx.get('draft_preview', '')!r}"
        record_failure_bundle(
            job,
            event="deferred_user_draft",
            reason=draft_msg,
            elapsed=elapsed,
            workspace_ctx=captured_wctx,
            capture_screenshots=False,
        )
        add_history(job, "deferred_user_draft", draft_msg)
        move_job(root, job, "running", "pending")
        cleanup_sidecars(root, jid)
        log(f"QUEUE defer {jid} unsent user draft detected in Gemini.app composer (15s)")
        return {"id": jid, "outcome": "deferred_user_draft"}

    if deferred_for_focus_detail is not None:
        return _defer_job_for_needs_focus(root, job, deferred_for_focus_detail)

    result = parse_executor_output(out)
    phase = read_phase(root, jid)
    res_phase = str((result or {}).get("phase") or "").strip()
    if not phase and (res_phase in POST_SEND_PHASES or (result or {}).get("code") == "post_send_sidebar_missing"):
        phase = res_phase if res_phase in POST_SEND_PHASES else "submitted"
        write_phase_atomic(root, jid, phase)
    status = (result or {}).get("status")
    log(f"QUEUE executor {jid} rc={rc} status={status} phase={phase or '-'} elapsed={elapsed}s")

    if status == "dispatched":
        conv = str((result or {}).get("conversation_id") or "").strip()
        canonical_title = str(job.get("title") or "").strip()
        raw_res_title = str((result or {}).get("title") or "").strip()
        final_title = canonical_title or raw_res_title
        renamed_flag = (result or {}).get("renamed")
        renamed_ok = True if renamed_flag is None else bool(renamed_flag)
        rename_error = str((result or {}).get("rename_error") or "").strip()
        observed_title = str((result or {}).get("observed_title") or ("" if raw_res_title == final_title else raw_res_title)).strip()
        if not conv:
            job["failure"] = "executor reported dispatched without conversation_id"
            add_history(job, "needs_review", job["failure"])
            move_job(root, job, "running", "review")
            cleanup_sidecars(root, jid)
            return {"id": jid, "outcome": "review"}
        tracker_error = ""
        if not job.get("allow_mgmt_title"):
            try:
                register_in_tracker(job, conv, final_title)
            except Exception as exc:  # keep the job done: it IS dispatched
                tracker_error = str(exc)
                log(f"QUEUE tracker-register-failed {jid}: {exc}")
        eff_dispatched_model = str((result or {}).get("model") or job.get("model") or "").strip()
        job["finished_at"] = time.time()
        job["result"] = {
            "conversation_id": conv,
            "title": final_title,
            "tracker_error": tracker_error,
        }
        if not renamed_ok:
            job["result"]["renamed"] = False
            if rename_error:
                job["result"]["rename_error"] = rename_error
            if observed_title:
                job["result"]["observed_title"] = observed_title
            log(f"QUEUE dispatch-rename-deferred {jid} conv={conv} err={rename_error or 'unrenamed'}")
        if eff_dispatched_model:
            job["result"]["model"] = eff_dispatched_model
        add_history(job, "dispatched", conv + (f" model={eff_dispatched_model}" if eff_dispatched_model else ""))
        move_job(root, job, "running", "done")
        cleanup_sidecars(root, jid)
        log(f"QUEUE done {jid} conversation={conv}")
        if job_kind(job) == "dispatch":
            verify_delay = 3.0 if not renamed_ok else 15.0
            verify_id = f"q_{int(time.time() * 1000)}_{secrets.token_hex(2)}"
            verify_match = observed_title or _prompt_fallback_match_title(str(job.get("prompt") or ""))
            verify_dedupe = hashlib.sha1(
                f"post-dispatch-verify\0{jid}\0{conv}\0{final_title}".encode("utf-8")
            ).hexdigest()[:16]
            verify_job = {
                "version": 1,
                "kind": "rename",
                "id": verify_id,
                "created_at": time.time(),
                "priority": 90,
                "urgent": False,
                "title": final_title,
                "allow_mgmt_rename": bool(job.get("allow_mgmt_title", False)),
                "conversation_id": conv,
                "match_title": verify_match,
                "close_tracker": False,
                "summary": "",
                "dir": "",
                "owner": "post-dispatch-verify",
                "depends_on": [],
                "dedupe_key": verify_dedupe,
                "attempts": 0,
                "max_attempts": 3,
                "not_before": time.time() + verify_delay,
                "history": [],
            }
            add_history(verify_job, "added", f"post-dispatch-verify for {jid} conv={conv}")
            with queue_lock(root):
                write_json_atomic(job_file(root, "pending", verify_id), verify_job)
            log(f"QUEUE verify-rename-add {verify_id} for={jid} conv={conv} not_before=+{int(verify_delay)}s")
        return {"id": jid, "outcome": "dispatched", "conversation_id": conv}

    res_code = str((result or {}).get("code") or "").strip()
    raw_res_model = str((result or {}).get("model") or "").strip()
    res_model = ""
    if raw_res_model:
        try:
            res_model = normalize_gemini_model(raw_res_model)
        except ValueError:
            res_model = raw_res_model.lower()
    job_eff_model = _effective_job_model(job, ignore_runtime_config=bool(getattr(opts, "ignore_runtime_config", False)))
    err_msg = extract_executor_error(out)
    detail = str((result or {}).get("detail") or (f"rc={rc}: {err_msg}" if err_msg else f"rc={rc}, unparseable output"))[:300]
    detail_low = detail.lower()

    if phase not in POST_SEND_PHASES and (
        status == "model_unavailable"
        or res_code == "model_not_found"
        or "not found in model selector" in detail_low
        or detail_low.endswith("_item_not_found")
    ):
        blocked_m = res_model or job_eff_model or "__default__"
        mark_model_blocked(blocked_m, reason="model_not_found", detail=detail, job_id=jid)
        add_history(job, "model_blocked", f"model_not_found:{blocked_m}: {detail}")
        move_job(root, job, "running", "pending")
        cleanup_sidecars(root, jid)
        return {"id": jid, "outcome": "model_blocked", "model": blocked_m, "reason": "model_not_found", "detail": detail}

    is_quota_signal = (
        status == "quota_exhausted"
        or res_code == "model_quota_exhausted"
        or bool(QUOTA_BANNER_RE.search(detail))
        or bool(QUOTA_BANNER_RE.search(out or ""))
    )
    if phase not in POST_SEND_PHASES and is_quota_signal:
        hint = str((result or {}).get("reset_hint") or detail or "")
        combined_low = f"{hint} {detail} {out or ''}".lower()
        is_global_banner = any(
            tok in combined_low
            for tok in ("folders button disabled", "gemini task quota limit banner", "task quota")
        )
        is_per_model = (not is_global_banner) and (
            res_code == "model_quota_exhausted"
            or bool(res_model)
            or (bool(job_eff_model) and f"model {job_eff_model}" in combined_low)
        )
        if is_per_model:
            blocked_m = res_model or job_eff_model
            mark_model_blocked(blocked_m, reason="quota_exhausted", detail=hint, job_id=jid)
            add_history(job, "model_blocked", f"quota_exhausted:{blocked_m}: {hint}")
            move_job(root, job, "running", "pending")
            cleanup_sidecars(root, jid)
            return {"id": jid, "outcome": "model_blocked", "model": blocked_m, "reason": "quota_exhausted", "reset_hint": hint}
        with contextlib.suppress(Exception):
            mark_quota("dispatch_queue: Gemini Task quota exhausted", hint)
        if resolve_effective_ignore_quota(ignore_runtime_config=bool(getattr(opts, "ignore_runtime_config", False)))[0]:
            mark_model_blocked(job_eff_model or "__default__", reason="quota_exhausted", detail=hint, job_id=jid)
        add_history(job, "quota_exhausted", hint)
        move_job(root, job, "running", "pending")
        cleanup_sidecars(root, jid)
        return {"id": jid, "outcome": "quota", "reset_hint": hint}

    # failed / unknown output / timeout
    if phase in POST_SEND_PHASES:
        job["failure"] = f"executor failed after send (phase={phase}): {detail}"
        add_history(job, "needs_review", job["failure"])
        move_job(root, job, "running", "review")
        cleanup_sidecars(root, jid)
        log(f"QUEUE review {jid} {job['failure']}")
        return {"id": jid, "outcome": "review"}
    to = fail_or_retry(root, job, "running", detail)
    return {"id": jid, "outcome": to}


def drain(opts: Options) -> dict[str, Any]:
    root = queue_root()
    ensure_dirs(root)
    eff_max_open, max_open_src, _ = resolve_effective_max_open(
        opts.max_open,
        ignore_runtime_config=bool(getattr(opts, "ignore_runtime_config", False)),
    )
    summary: dict[str, Any] = {
        "ok": True,
        "action": "drain",
        "max_open": eff_max_open,
        "max_open_source": max_open_src,
        "processed": [],
        "recovered": [],
        "reconciled": [],
        "blocked_by": [],
    }
    reconciled_attempted = False
    with drain_lock(root) as drain_acquired, worker_lock(root) as acquired:
        if not drain_acquired or not acquired:
            summary["skipped"] = "worker_busy"
            return summary
        summary["recovered"] = recover_orphans(root)
        if opts.executor is None and opts.use_guard and not opts.dry_run and UMBRELLA_GUARD_YIELD_COOLDOWN_SEC > 0:
            gy_path = guard_yield_until_path()
            now_gy = time.time()
            with contextlib.suppress(OSError, ValueError):
                if gy_path.is_file():
                    until_ts = float(gy_path.read_text(encoding="utf-8").strip() or "0")
                    if until_ts > now_gy:
                        rem_s = max(0.1, until_ts - now_gy)
                        summary["blocked_by"] = [f"guard_yield_cooldown({rem_s:.1f}s)"]
                        summary["yielded_for_gemini_allow"] = True
                        return summary
        umbrella_guard_id: Optional[str] = None
        umbrella_guard_acquired_at: float = 0.0
        umbrella_guard_db_mtime: float = 0.0

        def _release_umbrella_guard() -> None:
            nonlocal umbrella_guard_id
            if umbrella_guard_id is not None and guard is not None:
                with contextlib.suppress(Exception):
                    guard.cmd_end(argparse.Namespace(id=umbrella_guard_id))
                umbrella_guard_id = None
            if guard is not None:
                with contextlib.suppress(Exception):
                    gpaths = guard.get_paths()
                    with guard.state_lock(gpaths["lock_file"]):
                        gst = guard.load_state(gpaths["queue_file"])
                        guard.prune_stale(gst, now=time.time())
                        if not gst.get("tasks") and (gst.get("paused_by_guard") or guard.is_guard_owned_stop_file(gpaths["stop_file"])):
                            guard.finalize_empty_queue(gst, gpaths["stop_file"])
                            guard.save_state(gpaths["queue_file"], gst)

        try:
            for _ in range(max(1, opts.max_jobs)):
                if not list_jobs(root, "pending"):
                    break
                gates = evaluate_global_gates(opts)
                if not reconciled_attempted and any(
                    b.startswith("open_cap(") for b in (gates.get("dispatch_blocked_by") or [])
                ):
                    reconciled_attempted = True
                    rec_res = _reconcile_tracker_slots(root)
                    freed = rec_res.get("reconciled_tasks") or []
                    if freed:
                        summary["reconciled"].extend(freed)
                        log(f"QUEUE auto-reconcile freed={len(freed)} ids={[r.get('id') for r in freed]}")
                        gates = evaluate_global_gates(opts)
                summary["max_open"] = int(gates.get("details", {}).get("max_open", eff_max_open))
                summary["max_open_source"] = str(gates.get("details", {}).get("max_open_source", max_open_src))
                hard_blocked = gates.get("hard_blocked_by") or []
                if hard_blocked:
                    summary["blocked_by"] = gates["blocked_by"]
                    break
                dispatch_blocked = gates.get("dispatch_blocked_by") or []
                allow_mgmt_disp = not any(not str(b).startswith("open_cap(") for b in dispatch_blocked)
                ready, skipped = eligible_jobs(
                    root,
                    opts,
                    gates["open_dirs"],
                    allow_dispatch=not dispatch_blocked,
                    allow_mgmt_dispatch=allow_mgmt_disp,
                )
                summary["skipped"] = skipped
                if not ready:
                    if dispatch_blocked:
                        summary["blocked_by"] = dispatch_blocked
                    elif any(str(v).startswith("model_blocked:") for v in skipped.values()):
                        summary["blocked_by"] = sorted({str(v) for v in skipped.values() if str(v).startswith("model_blocked:")})
                    break
                if (
                    opts.min_idle > 0
                    and not _should_bypass_idle_gate_for_native_ax(opts)
                    and probe_idle_seconds() < opts.min_idle
                ):
                    ready = [j for j in ready if j.get("urgent") or job_kind(j) in ("rename", "delete", "send")]
                    if not ready:
                        summary["blocked_by"] = [f"user_active(idle<{opts.min_idle:.0f}s)"]
                        break
                job = ready[0]
                if opts.dry_run:
                    summary["processed"].append(
                        {"id": job["id"], "kind": job_kind(job), "outcome": "dry_run", "title": job["title"]}
                    )
                    break
                if opts.use_guard and guard is not None and umbrella_guard_id is None:
                    umbrella_guard_id = f"drain-{os.getpid()}-{secrets.token_hex(4)}"
                    umbrella_guard_acquired_at = time.time()
                    umbrella_guard_db_mtime = _latest_chatstore_mtime()
                    with contextlib.suppress(Exception):
                        guard.cmd_begin(
                            argparse.Namespace(
                                id=umbrella_guard_id,
                                title="dispatch-queue-drain-batch",
                                owner="dispatch-queue-drain",
                                ttl=300.0,
                                watch_pid=os.getpid(),
                                wait_pause=8.0,
                                ignore_quota=True,
                            )
                        )
                ran_kind = job_kind(job)
                outcome = run_job(root, job, opts)
                summary["processed"].append(outcome)
                if umbrella_guard_id is not None and guard is not None:
                    with contextlib.suppress(Exception):
                        guard.cmd_heartbeat(argparse.Namespace(id=umbrella_guard_id, ttl=300.0))
                if umbrella_guard_id is not None and opts.executor is None:
                    cur_db_mtime = _latest_chatstore_mtime()
                    if ran_kind in ("rename", "delete") and outcome.get("outcome") not in (
                        "retry",
                        "failed",
                        "deferred_needs_focus",
                        "quota",
                        "deferred_user_draft",
                    ):
                        # Lightweight rename/delete actions write ChatInfo2.store themselves; don't yield to self-writes.
                        umbrella_guard_db_mtime = max(umbrella_guard_db_mtime, cur_db_mtime)
                    held_s = max(0.0, time.time() - umbrella_guard_acquired_at)
                    yield_reason = ""
                    if umbrella_guard_db_mtime > 0 and cur_db_mtime > umbrella_guard_db_mtime:
                        yield_reason = "chatstore_activity"
                    elif held_s >= UMBRELLA_GUARD_MAX_HOLD_SEC:
                        yield_reason = f"max_hold({held_s:.1f}s)"
                    elif outcome.get("outcome") in ("retry", "failed", "deferred_needs_focus"):
                        yield_reason = f"outcome:{outcome.get('outcome')}"
                    if yield_reason:
                        _release_umbrella_guard()
                        if UMBRELLA_GUARD_YIELD_COOLDOWN_SEC > 0:
                            gy_path = guard_yield_until_path()
                            with contextlib.suppress(OSError):
                                gy_path.parent.mkdir(parents=True, exist_ok=True)
                                gy_path.write_text(
                                    f"{time.time() + UMBRELLA_GUARD_YIELD_COOLDOWN_SEC:.3f}\n",
                                    encoding="utf-8",
                                )
                        summary["yielded_for_gemini_allow"] = True
                        log(f"QUEUE guard-yield reason={yield_reason} held={held_s:.1f}s")
                        break
                if outcome.get("outcome") in ("quota", "deferred_user_draft", "deferred_needs_focus"):
                    if outcome.get("outcome") == "quota":
                        summary["blocked_by"] = ["quota_exhausted"]
                    has_ready_aux = any(job_kind(j) in ("rename", "delete", "send") for j in list_jobs(root, "pending"))
                    if not has_ready_aux:
                        break
        finally:
            _release_umbrella_guard()
    return summary


def _maybe_periodic_sidebar_reconcile(opts: Options) -> Optional[dict[str, Any]]:
    if opts.dry_run or opts.executor is not None or opts.backend not in ("auto", "native-ax"):
        return None
    if os.environ.get("GEMINI_DISPATCH_DISABLE_AUTO_RECONCILE") == "1":
        return None
    sdir = state_dir_path()
    ts_file = sdir / "last-sidebar-reconcile.ts"
    now = time.time()
    with contextlib.suppress(OSError, ValueError):
        if ts_file.exists():
            prev = float(ts_file.read_text(encoding="utf-8").strip() or "0")
            if now - prev < SIDEBAR_RECONCILE_INTERVAL_SEC:
                return None
    with contextlib.suppress(OSError):
        sdir.mkdir(parents=True, exist_ok=True)
        ts_file.write_text(f"{now:.3f}\n", encoding="utf-8")
    with contextlib.suppress(Exception):
        rec = reconcile_sidebar_titles(queue_root(), dry_run=False, max_jobs=10)
        if rec.get("ok") and rec.get("enqueued_count", 0) > 0:
            log(f"QUEUE periodic sidebar-reconcile enqueued={rec['enqueued_count']}")
        return rec
    return None


def _rotate_launchd_stdout_log(
    log_path: Optional[Path] = None,
    max_bytes: int = 2_000_000,
) -> bool:
    """Copy-and-truncate launchd stdout log in place once size exceeds max_bytes."""
    if log_path is None:
        default_real_state_dir = _real_user_home() / ".local" / "state" / "gemini-dispatch"
        if os.environ.get("GEMINI_DISPATCH_QUEUE_QUIET") != "1" or state_dir_path() != default_real_state_dir:
            return False
        log_path = _real_user_home() / "Library" / "Logs" / "gemini-dispatch-queue.stdout.log"
    try:
        if not log_path.exists() or log_path.stat().st_size <= max_bytes:
            return False
        bak = log_path.with_name(log_path.name + ".1")
        with open(log_path, "rb") as src, open(bak, "wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                dst.write(chunk)
        # Truncate in place because launchd holds an open fd to StandardOutPath.
        with open(log_path, "wb"):
            pass
        return True
    except OSError:
        return False


def cmd_drain(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    _rotate_launchd_stdout_log()
    ignore_rc = bool(getattr(args, "ignore_runtime_config", False))
    eff_max_open, _, _ = resolve_effective_max_open(args.max_open, ignore_runtime_config=ignore_rc)
    eff_backend = resolve_effective_backend(args.backend, ignore_runtime_config=ignore_rc)
    opts = Options(
        max_open=eff_max_open,
        min_idle=args.min_idle,
        max_jobs=1 if args.once else args.max_jobs,
        dry_run=args.dry_run,
        exec_timeout=args.exec_timeout,
        effort=args.effort,
        model=args.model,
        backend=eff_backend,
        ignore_runtime_config=ignore_rc,
    )
    _maybe_periodic_sidebar_reconcile(opts)
    summary = drain(opts)
    if summary["processed"] or summary["recovered"]:
        log(f"QUEUE drain {json.dumps(summary, ensure_ascii=False)}")
    return 0, summary


# --------------------------------------------------------------------------- selftest & launchd


def cmd_selftest_agy(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Verify native-ax (gemini-allow), cua-driver daemon, or headless agy MCP readiness."""
    backend = resolve_executor_backend(getattr(args, "backend", "auto"))
    if backend == "native-ax":
        rc_a, data_a, err_a = _run_gemini_allow_json(["--authorized-folders"], timeout_s=5.0)
        rc_s, data_s, err_s = _run_gemini_allow_json(["--list-sidebar"], timeout_s=45.0)
        sidebar_ready = bool((rc_s == 0 and data_s.get("ok")) or data_s.get("code") in ("gemini_not_running", "no_chat_window"))
        ok = bool(rc_a == 0 and data_a.get("ok") and sidebar_ready)
        return (0 if ok else 1), {
            "ok": ok,
            "action": "selftest-agy",
            "backend": "native-ax",
            "authorized_folders_count": len(data_a.get("authorized_folders") or []),
            "sidebar_rows_count": int(data_s.get("count") or 0),
            "sidebar_state": str(data_s.get("code") or ("ok" if data_s.get("ok") else "error")),
            "error": "" if ok else (err_a or err_s),
        }
    if backend == "cua":
        ok_p, pdata, err_p = cua_call("check_permissions", {}, timeout_s=10.0)
        ok = bool(ok_p and pdata.get("accessibility") is True)
        return (0 if ok else 1), {
            "ok": ok,
            "action": "selftest-agy",
            "backend": "cua",
            "permissions": pdata,
            "error": err_p,
        }
    prompt = (
        "只做环境自检，不要做其它事。1) 调用 cua-driver MCP 的 check_permissions 工具（传空参数 {}，不要传未知字段）；"
        "2) 运行 shell 命令 `echo selftest-ok`。最后只输出一行 JSON："
        '{"status":"dispatched","detail":"accessibility=<true|false> screen_recording=<true|false> shell=<命令输出>","conversation_id":"selftest"}'
    )
    cmd = _agy_base_cmd(prompt, "low", 180, args.model)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    except Exception as exc:
        return 1, {"ok": False, "action": "selftest-agy", "backend": "agy", "error": str(exc)}
    parsed = parse_executor_output(res.stdout)
    ok = bool(parsed and parsed.get("status") == "dispatched" and "selftest-ok" in str(parsed.get("detail", "")))
    payload: dict[str, Any] = {
        "ok": ok,
        "action": "selftest-agy",
        "backend": "agy",
        "rc": res.returncode,
        "model": args.model,
        "parsed": parsed,
        "stdout_head": res.stdout[:400],
    }
    if not ok:
        err_msg = extract_executor_error(res.stdout)
        if err_msg:
            payload["error"] = err_msg
    return (0 if ok else 1), payload


def launchd_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def cmd_install_launchd(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    ensure_dirs(root)
    script = str(Path(__file__).resolve())
    python_bin = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
    path_env = os.pathsep.join(
        [str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    )
    prog_args = [
        python_bin,
        script,
        "drain",
        "--max-open",
        str(args.max_open),
        "--min-idle",
        str(args.min_idle),
        "--backend",
        args.backend,
    ]
    env_vars = {
        "PATH": path_env,
        "GEMINI_DISPATCH_QUEUE_QUIET": "1",
        "GEMINI_DISPATCH_STATE_DIR": str(state_dir_path()),
        "GEMINI_QUEUE_BACKEND": args.backend,
        "GEMINI_QUEUE_TRY_NEW_WINDOW": "1",
        "GEMINI_QUEUE_SPAWN_NEW_WINDOW": "1",
        "GEMINI_QUEUE_KEEP_SECONDARY_WINDOW": "1",
    }
    if args.model:
        prog_args += ["--model", args.model]
        env_vars["GEMINI_QUEUE_AGY_MODEL"] = args.model
    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": prog_args,
        "WatchPaths": [str(root / "pending")],
        "StartInterval": int(args.interval),
        "RunAtLoad": True,
        "ThrottleInterval": 5,
        "EnvironmentVariables": env_vars,
        "StandardOutPath": str(Path.home() / "Library" / "Logs" / "gemini-dispatch-queue.stdout.log"),
        "StandardErrorPath": str(Path.home() / "Library" / "Logs" / "gemini-dispatch-queue.stderr.log"),
    }
    pp = launchd_plist_path()
    pp.parent.mkdir(parents=True, exist_ok=True)
    with open(pp, "wb") as fh:
        plistlib.dump(plist, fh)
    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], capture_output=True)
    res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(pp)], capture_output=True, text=True)
    return (0 if res.returncode == 0 else 1), {
        "ok": res.returncode == 0,
        "action": "install-launchd",
        "plist": str(pp),
        "state_dir": str(state_dir_path()),
        "watch": str(root / "pending"),
        "backend": args.backend,
        "interval": int(args.interval),
        "stderr": res.stderr.strip(),
    }


def cmd_uninstall_launchd(_: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], capture_output=True)
    pp = launchd_plist_path()
    existed = pp.exists()
    with contextlib.suppress(OSError):
        pp.unlink()
    return 0, {"ok": True, "action": "uninstall-launchd", "removed": existed}


# --------------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gemini-dispatch-queue", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="Enqueue a Gemini.app dispatch job (works from Gemini Desktop or agy).")
    a.add_argument("--title", required=True, help="Canonical title: [进行中][项目]<内容>")
    a.add_argument("--dir", required=True, help="Target repo/worktree directory.")
    a.add_argument("--prompt-b64", help="Base64-encoded prompt (standard or URL-safe; avoids /tmp files & shell keyword blocks).")
    a.add_argument("--prompt-file", help="File with the self-contained prompt ('-' = stdin).")
    a.add_argument("--prompt", help="Inline prompt text.")
    a.add_argument("--branch", default="")
    a.add_argument("--owner", default="")
    a.add_argument("--priority", type=int, default=0, help="Higher runs first (default 0).")
    a.add_argument("--urgent", action="store_true", help="Bypass the user-idle gate.")
    a.add_argument("--needs-home", action="store_true", default=True, help="Attach ~ (default: enabled for all tasks; kept for backward compatibility).")
    a.add_argument("--no-home", action="store_true", help="Explicitly disable default ~ mount (blocked if prompt needs ~ or git push/fetch/gh).")
    a.add_argument("--extra-dir", action="append", help="Additional directory to mention/attach.")
    a.add_argument("--depends-on", action="append", help="Job id that must be done first (repeatable).")
    a.add_argument("--dedupe-key", default="")
    a.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    a.add_argument("--allow-missing-dir", action="store_true")
    a.add_argument("--wait-for-dir", action="store_true", help="Explicitly hold dispatch in dir_not_ready until --dir physically exists on disk.")
    a.add_argument("--allow-mgmt-title", action="store_true", help="Allow [管理] <Title> for management orchestrator handoff (skips task tracker).")
    a.add_argument("--model", default="", help="Target Gemini.app execution model: neon, carbon, helium, hydrogen, or auto (also supports '自动').")
    a.add_argument("--review-model", default="", help="Enable automated Code Review closed-loop with specified review model (e.g. carbon).")
    a.add_argument("--max-review-rounds", type=int, default=DEFAULT_MAX_REVIEW_ROUNDS, help=f"Max review/rework rounds before marking [阻塞][Review]... (default {DEFAULT_MAX_REVIEW_ROUNDS}).")
    a.add_argument("--keep-review-history", type=int, default=DEFAULT_KEEP_REVIEW_HISTORY, help=f"Keep at most K completed review-chain sessions in sidebar (default {DEFAULT_KEEP_REVIEW_HISTORY}).")
    a.add_argument("--review-chain-id", default="", help="Optional custom review chain slug (auto-generated rc_<ts>_<hex> if omitted).")
    a.add_argument("--require-authorized", action="store_true", help="Reject enqueue if target dirs are not under Gemini authorized folders.")
    a.add_argument("--force", action="store_true", help="Skip duplicate detection.")
    a_cln = a.add_mutually_exclusive_group()
    a_cln.add_argument(
        "--cleanup-terminal",
        dest="cleanup_terminal",
        action="store_true",
        default=True,
        help="Auto-enqueue a low-priority cleanup job for this project's [已完成]/[已完结]/[已废弃] chats (default: enabled).",
    )
    a_cln.add_argument(
        "--no-cleanup-terminal",
        dest="cleanup_terminal",
        action="store_false",
        help="Disable automatic terminal-chat cleanup for this dispatch.",
    )

    rn = sub.add_parser("rename", help="Enqueue a pure-background Gemini.app sidebar rename job (exempt from quota/open_cap).")
    rn.add_argument("--conversation-id", default="", help="Target sidebar conversation ID (e.g. c_644a3590ff0941e5).")
    rn.add_argument("--match-title", default="", help="Existing sidebar title prefix to match when conversation-id is unknown.")
    rn.add_argument("--title", required=True, help="New canonical title: [已完成][项目]<内容> or [管理]...")
    rn.add_argument("--allow-mgmt-rename", action="store_true", help="Allow renaming a [管理] row to another [管理] title (never to non-[管理]).")
    rn.add_argument("--close-tracker", action="store_true", help="Also close the conversation in gemini-task-tracker.")
    rn.add_argument("--summary", default="", help="Optional close summary for gemini-task-tracker.")
    rn.add_argument("--owner", default="")
    rn.add_argument("--priority", type=int, default=50, help="Higher runs first (default 50).")
    rn.add_argument("--delay-sec", type=float, default=0.0, help="Delay execution by N seconds (sets not_before).")
    rn.add_argument("--urgent", action="store_true", help="Bypass the user-idle gate (rename already bypasses idle).")
    rn.add_argument("--depends-on", action="append", help="Job id that must be done first (repeatable).")
    rn.add_argument("--dedupe-key", default="")
    rn.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    rn.add_argument("--force", action="store_true", help="Skip duplicate detection.")

    dl = sub.add_parser("delete", help="Enqueue a pure-background Gemini.app sidebar delete job (4-layer safety firewall, exempt from quota/open_cap).")
    dl.add_argument("--conversation-id", default="", help="Target sidebar/Robin conversation ID (e.g. c_644a3590ff0941e5).")
    dl.add_argument("--match-title", default="", help="Exact terminal-tagged sidebar title to delete when conversation-id is unknown.")
    dl.add_argument(
        "--prefix",
        "--match-prefix",
        dest="prefixes",
        action="append",
        help="Batch-delete all sidebar conversations starting with this terminal-tagged prefix (repeatable, e.g. '[已完成][gemini-allow]').",
    )
    dl.add_argument("--max-delete", type=int, default=50, help="Maximum conversations to delete in batch mode (default 50).")
    dl.add_argument("--allow-global-prefix", action="store_true", help="Allow cross-project bare terminal prefixes like '[已完成]' or '[已废弃]' ([管理] and [进行中] remain 100%% immune).")
    dl.add_argument("--allow-untagged", action="store_true", help="Allow deleting an untagged conversation ONLY with explicit --conversation-id (never overrides [管理] or [进行中]/[阻塞]).")
    dl.add_argument("--allow-retire-mgmt", action="store_true", help="Allow retiring a single [管理] conversation ONLY with explicit --conversation-id (forbidden with --prefix).")
    dl.add_argument("--close-tracker", dest="close_tracker", action="store_true", default=True, help="Close deleted conversations in gemini-task-tracker (default: enabled).")
    dl.add_argument("--no-close-tracker", dest="close_tracker", action="store_false", help="Do not touch gemini-task-tracker.")
    dl.add_argument("--summary", default="", help="Optional close summary for gemini-task-tracker.")
    dl.add_argument("--owner", default="")
    dl.add_argument("--priority", type=int, default=DEFAULT_DELETE_PRIORITY, help="Lowest scheduling tier (default -100; always yields to reconnect & dispatch).")
    dl.add_argument("--delay-sec", type=float, default=0.0, help="Delay execution by N seconds (sets not_before).")
    dl.add_argument("--urgent", action="store_true", help="Bypass user-idle gate (delete already bypasses idle).")
    dl.add_argument("--depends-on", action="append", help="Job id that must be done first (repeatable).")
    dl.add_argument("--dedupe-key", default="")
    dl.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    dl.add_argument("--force", action="store_true", help="Skip duplicate detection.")

    rl = sub.add_parser(
        "relay",
        help="Atomic single-wave zero-history relay: verify clean worktree, release tracker lock, archive current window, prune old completed history, and enqueue next [Relay] window.",
    )
    rl.add_argument("--track", required=True, help="Unique track slug (e.g. sky-ocean).")
    rl.add_argument("--wave", type=int, required=True, help="Wave integer just completed (e.g. 21).")
    rl.add_argument("--state-file", default="", help="Path to relay_state.json (default ~/tasks/endless_relay/<track>/relay_state.json).")
    rl.add_argument("--current-conv-id", default="", help="Current conversation ID (e.g. c_...).")
    rl.add_argument("--current-match-title", default="", help="Current sidebar title or prefix (at least one of --current-conv-id / --current-match-title required).")
    rl.add_argument("--completed-title", required=True, help="Archive title matching ^[(已完成|已完结)][项目]<内容>.")
    rl.add_argument("--next-title", required=True, help="Next-wave title matching ^[进行中][Relay][项目]<内容>.")
    rl.add_argument("--dir", required=True, help="Isolated git worktree absolute path.")
    rl.add_argument("--branch", default="", help="Git branch name.")
    rl.add_argument("--base-contract", required=True, help="Read-only fixed track redline .md file path.")
    rl.add_argument("--next-spec", required=True, help="Next-wave incremental spec .md file path (>=80 chars).")
    rl.add_argument("--handoff-json", default="", help="Optional structured baseline JSON file path.")
    rl.add_argument("--max-wave", type=int, default=0, help="Optional max wave cap (default 0 = controlled by PAUSE file).")
    rl.add_argument("--keep-history", type=int, default=1, help="Keep at most N recent completed conversations in sidebar (default 1; 0 also deletes current after rename).")
    rl.add_argument("--delay-sec", type=float, default=20.0, help="Seconds before rename runs (default 20.0; next dispatch at +4s, old delete at +10s).")
    rl.add_argument("--priority", type=int, default=20, help="Priority for next-wave dispatch job (default 20).")
    rl.add_argument("--model", default="", help="Optional Gemini.app model for next wave: neon, carbon, helium, hydrogen, or auto.")
    rl.add_argument("--owner", default="", help="Owner label (default relay:<track>).")
    rl.add_argument("--allow-dirty", action="store_true", default=False, help="Bypass git status --porcelain clean check (tests/emergency only).")

    rv = sub.add_parser(
        "review",
        help="Atomic Execution ⇄ Code Review handoff: submit for review, approve & close, or bounce rework back to execution model.",
    )
    rv.add_argument("--chain-id", default="", help="Review chain ID (from add --review-model or <state_dir>/review-chains/<chain_id>.json).")
    rv.add_argument("--list", dest="list_chains", action="store_true", help="List persisted review chains in <state_dir>/review-chains/.")
    rv.add_argument("--phase", default="status", choices=["status", "submit", "approve", "rework"], help="Handoff phase: submit (exec->review), approve (pass), rework (changes requested->fix), or status.")
    rv.add_argument("--current-conv-id", default="", help="Current conversation ID (e.g. c_...; auto-resolved from tracker if omitted).")
    rv.add_argument("--current-match-title", default="", help="Current sidebar conversation title (defaults to chain active_title).")
    rv.add_argument("--summary", default="", help="Concise submission, approval, or rework summary.")
    rv.add_argument("--feedback", default="", help="Inline Code Review rework issues & fix instructions (for --phase rework).")
    rv.add_argument("--feedback-file", default="", help="Path to Markdown/text file with rework issues (copied to <state_dir>/review-chains/<chain_id>-R<round>-feedback.md).")
    rv.add_argument("--keep-review-history", type=int, default=None, help="Override max completed chain conversations retained in sidebar.")
    rv.add_argument("--delay-sec", type=float, default=12.0, help="Seconds before archiving current session (default 12.0; next dispatch at +4s).")
    rv.add_argument("--priority", type=int, default=None, help="Priority for enqueued review/fix job (default max(20, initial_priority + 10)).")
    rv.add_argument("--allow-dirty", action="store_true", default=False, help="Bypass git status --porcelain clean check (emergency/tests only).")

    mr = sub.add_parser(
        "mgmt-relay",
        help="One-click lossless relay for long [管理] conversations: list, trigger Stage-1 handoff, commit Gen N -> Gen N+1, or mark schedules migrated.",
    )
    mr.add_argument("mgmt_action", nargs="?", default="list", choices=["list", "trigger", "commit", "mark-schedules-migrated"])
    mr.add_argument("--conv-id", "--conversation-id", "--current-conv-id", dest="conv_id", default="", help="Target [管理] conversation ID (c_...).")
    mr.add_argument("--title", default="", help="[管理] conversation title.")
    mr.add_argument("--slug", default="", help="Relay track slug (derived automatically from title when omitted).")
    mr.add_argument("--dir", default="", help="Workspace directory for next [管理] window (default ~).")
    mr.add_argument("--model", default="", help="Optional model override for next [管理] window (omit to use default).")
    mr.add_argument("--keep-history", type=int, default=1, help="Keep N archived [管理归档] generations in sidebar (default 1).")
    mr.add_argument("--delay-sec", type=float, default=15.0, help="Delay seconds before archiving old [管理] session (default 15.0).")
    mr.add_argument("--source", default="cli", help="Trigger source label (swiftbar | chat | cli | mcp).")
    mr.add_argument("--no-ui", action="store_true", help="Only read local snapshot/SQLite without waking Gemini.app UI (for list).")
    mr.add_argument("--allow-missing-schedules", action="store_true", help="Bypass schedules.json requirement on commit (emergency/tests only).")
    mr.add_argument("--generation", type=int, default=None, help="Target generation number for mark-schedules-migrated.")
    mr.add_argument("--mapping", action="append", default=None, help="Schedule ID migration pair OLD_ID=NEW_ID (repeatable).")

    l = sub.add_parser("list", help="List queued jobs.")
    l.add_argument("--all", action="store_true", help="Include done/failed.")

    s = sub.add_parser("show", help="Show one job.")
    s.add_argument("id")

    c = sub.add_parser("cancel", help="Cancel a pending/review job.")
    c.add_argument("id")
    c.add_argument("--reason", default="")

    r = sub.add_parser("retry", help="Move a failed/review job back to pending.")
    r.add_argument("id")
    r.add_argument("--force", action="store_true", help="Required for review/ (may duplicate).")

    ph = sub.add_parser("phase", help="(executor) record dispatch progress for crash recovery.")
    ph.add_argument("id")
    ph.add_argument("phase", choices=PHASES)

    ip = sub.add_parser(
        "inject-prompt",
        help="(executor) inject running/<id>.prompt.txt into Gemini.app via background AX set_value (zero clipboard).",
    )
    ip.add_argument("id")
    ip.add_argument("--pid", type=int, required=True)
    ip.add_argument("--window-id", type=int, required=True)
    ip.add_argument("--element-token", default="", help="Optional composer element_token from latest snapshot.")
    ip.add_argument("--session", default="", help="cua-driver session name (defaults to qdisp-<id>).")

    for name in ("gates", "status"):
        g = sub.add_parser(name, help=f"Show {name}.")
        g.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN)
        g.add_argument("--min-idle", type=float, default=DEFAULT_MIN_IDLE_SEC)
        g.add_argument(
            "--ignore-runtime-config",
            action="store_true",
            help="Ignore <state_dir>/queue-config.json max_open override.",
        )

    cfg_p = sub.add_parser(
        "config",
        help="Read or update dynamic runtime parameters in <state_dir>/queue-config.json and wake pending/.",
    )
    cfg_grp = cfg_p.add_mutually_exclusive_group(required=False)
    cfg_grp.add_argument(
        "--max-open",
        type=int,
        default=None,
        help="Dynamically override max_open (>= 1) in <state_dir>/queue-config.json.",
    )
    cfg_grp.add_argument(
        "--clear-max-open",
        action="store_true",
        help="Clear dynamic max_open override from <state_dir>/queue-config.json.",
    )
    cfg_iq_grp = cfg_p.add_mutually_exclusive_group()
    cfg_iq_grp.add_argument(
        "--ignore-quota",
        choices=["on", "off", "toggle", "ignore", "enforce"],
        help="Set or toggle dynamic ignore_quota switch (Hydrogen fallback) in <state_dir>/queue-config.json and ~/.gemini-allow.IGNORE_QUOTA.",
    )
    cfg_iq_grp.add_argument(
        "--clear-ignore-quota",
        action="store_true",
        help="Clear dynamic ignore_quota override from <state_dir>/queue-config.json.",
    )
    cfg_cua_grp = cfg_p.add_mutually_exclusive_group()
    cfg_cua_grp.add_argument(
        "--allow-cua-fallback",
        choices=["on", "off", "toggle", "true", "false"],
        help="Set or toggle dynamic allow_cua_fallback boolean in <state_dir>/queue-config.json.",
    )
    cfg_cua_grp.add_argument(
        "--clear-allow-cua-fallback",
        action="store_true",
        help="Clear dynamic allow_cua_fallback override from <state_dir>/queue-config.json.",
    )
    cfg_sl_grp = cfg_p.add_mutually_exclusive_group()
    cfg_sl_grp.add_argument(
        "--allow-screen-locked",
        choices=["on", "off", "toggle", "true", "false", "1", "0"],
        help="Allow pure-background native-ax dispatch/rename/delete while screen is locked when AX tree is readable.",
    )
    cfg_sl_grp.add_argument(
        "--clear-allow-screen-locked",
        action="store_true",
        help="Clear dynamic allow_screen_locked override from <state_dir>/queue-config.json.",
    )
    cfg_ac_grp = cfg_p.add_mutually_exclusive_group()
    cfg_ac_grp.add_argument(
        "--auto-cleanup-terminal",
        choices=["on", "off", "toggle", "true", "false"],
        help="Set or toggle automatic per-project terminal-chat cleanup on dispatch in <state_dir>/queue-config.json.",
    )
    cfg_ac_grp.add_argument(
        "--clear-auto-cleanup-terminal",
        action="store_true",
        help="Clear dynamic auto_cleanup_terminal override from <state_dir>/queue-config.json.",
    )
    cfg_dm_grp = cfg_p.add_mutually_exclusive_group()
    cfg_dm_grp.add_argument(
        "--default-model",
        default=None,
        help="Set global default Gemini.app execution model (neon, carbon, helium, hydrogen, auto) in <state_dir>/queue-config.json.",
    )
    cfg_dm_grp.add_argument(
        "--clear-default-model",
        action="store_true",
        help="Clear global default_model from <state_dir>/queue-config.json.",
    )
    cfg_drm_grp = cfg_p.add_mutually_exclusive_group()
    cfg_drm_grp.add_argument(
        "--default-review-model",
        default=None,
        help="Set global default automated Code Review model (carbon, neon, hydrogen, auto) in <state_dir>/queue-config.json.",
    )
    cfg_drm_grp.add_argument(
        "--clear-default-review-model",
        action="store_true",
        help="Clear global default_review_model from <state_dir>/queue-config.json.",
    )
    cfg_p.add_argument(
        "--relay",
        choices=["on", "off", "toggle"],
        default=None,
        help="Set or toggle global Relay auto-continue switch (~/.gemini-allow.NORELAY & ~/tasks/endless_relay/PAUSE).",
    )
    cfg_p.add_argument(
        "--show",
        action="store_true",
        help="Show current runtime config and effective max_open.",
    )

    rs_p = sub.add_parser(
        "relay-switch",
        help="Control or inspect global Relay switch (~/.gemini-allow.NORELAY & ~/tasks/endless_relay/PAUSE).",
    )
    rs_p.add_argument("mode", nargs="?", default="status", choices=["on", "off", "toggle", "status"])

    d = sub.add_parser("drain", help="Worker: dispatch eligible jobs one at a time, then exit.")
    d.add_argument("--once", action="store_true", help="Dispatch at most one job.")
    d.add_argument("--max-jobs", type=int, default=DEFAULT_MAX_JOBS_PER_RUN)
    d.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN)
    d.add_argument("--min-idle", type=float, default=DEFAULT_MIN_IDLE_SEC)
    d.add_argument(
        "--ignore-runtime-config",
        action="store_true",
        help="Ignore <state_dir>/queue-config.json max_open override.",
    )
    d.add_argument("--dry-run", action="store_true", help="Evaluate gates/eligibility only.")
    d.add_argument("--exec-timeout", type=int, default=DEFAULT_EXEC_TIMEOUT_SEC)
    d.add_argument("--effort", default="low", choices=["low", "medium", "high", "xhigh", "max"])
    d.add_argument("--model", default=DEFAULT_AGY_MODEL)
    d.add_argument("--backend", default=DEFAULT_BACKEND, choices=["auto", "native-ax", "cua", "agy"])

    st = sub.add_parser("selftest-agy", help="Check native-ax (gemini-allow), cua-driver daemon, or headless agy readiness.")
    st.add_argument("--model", default=DEFAULT_AGY_MODEL)
    st.add_argument("--backend", default=DEFAULT_BACKEND, choices=["auto", "native-ax", "cua", "agy"])

    fl = sub.add_parser("failures", help="List recent structured failure telemetry bundles & step traces.")
    fl.add_argument("--limit", type=int, default=10, help="Max failure reports to return (default 10).")
    fl.add_argument("--id", default="", help="Filter by specific job id.")
    fl.add_argument("--full", action="store_true", help="Include full step-by-step trace array.")

    il = sub.add_parser("install-launchd", help="Install the LaunchAgent (WatchPaths on pending/ + periodic tick).")
    il.add_argument("--interval", type=int, default=30)
    il.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN)
    il.add_argument("--min-idle", type=float, default=DEFAULT_MIN_IDLE_SEC)
    il.add_argument("--model", default=DEFAULT_AGY_MODEL)
    il.add_argument("--backend", default=DEFAULT_BACKEND, choices=["auto", "native-ax", "cua", "agy"])
    sub.add_parser("uninstall-launchd", help="Remove the LaunchAgent.")
    rl_p = sub.add_parser("resume-limit", help="Manually clear quota limit pause state and allow queue drain to resume.")
    rl_p.add_argument("--all-models", action="store_true", help="Also clear model_not_found blocks in addition to quota_exhausted.")
    um_p = sub.add_parser("unblock-model", help="Clear per-model quota/unavailable blocks and wake pending/.")
    um_p.add_argument("model", nargs="?", default="", help="Model name to unblock (neon, carbon, helium, hydrogen, auto, __default__; omit or --all for all).")
    um_p.add_argument("--all", action="store_true", help="Clear all blocked models.")
    rm = sub.add_parser("resolve-mount", help="Check whether --dir is covered by Gemini.app authorized folders.")
    rm.add_argument("--dir", required=True, help="Directory path to check.")
    rsb = sub.add_parser("reconcile-sidebar", help="Reconcile unnamed/drifted or stale-closed [进行中] sidebar rows with tracker.")
    rsb.add_argument("--dry-run", action="store_true", help="Inspect mismatched/stopped rows without enqueuing renames.")
    rsb.add_argument("--max-jobs", type=int, default=20, help="Maximum rename jobs to enqueue (default 20).")
    return p


def cmd_failures(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    fdir = failures_dir_path()
    reports: list[dict[str, Any]] = []
    want_id = str(getattr(args, "id", "") or "").strip()
    limit = max(1, int(getattr(args, "limit", 10) or 10))
    include_full = bool(getattr(args, "full", False))
    if fdir.is_dir():
        for p in sorted(fdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            data = read_json(p)
            if not isinstance(data, dict):
                continue
            if want_id and str(data.get("job_id") or "") != want_id:
                continue
            item = dict(data)
            item["diag_file"] = str(p)
            if not include_full:
                trace = item.pop("trace", [])
                item["trace_steps_count"] = len(trace) if isinstance(trace, list) else 0
                item["last_steps"] = trace[-5:] if isinstance(trace, list) else []
            reports.append(item)
            if len(reports) >= limit:
                break
    return 0, {
        "ok": True,
        "action": "failures",
        "failures_dir": str(fdir),
        "mirror_log": str(mirror_log_path()),
        "count": len(reports),
        "failures": reports,
    }


HANDLERS: dict[str, Callable[[argparse.Namespace], tuple[int, dict[str, Any]]]] = {
    "add": cmd_add,
    "rename": cmd_rename,
    "delete": cmd_delete,
    "relay": cmd_relay,
    "review": cmd_review,
    "mgmt-relay": cmd_mgmt_relay,
    "list": cmd_list,
    "show": cmd_show,
    "cancel": cmd_cancel,
    "retry": cmd_retry,
    "phase": cmd_phase,
    "inject-prompt": cmd_inject_prompt,
    "gates": cmd_gates,
    "status": cmd_status,
    "config": cmd_config,
    "relay-switch": cmd_relay_switch,
    "drain": cmd_drain,
    "failures": cmd_failures,
    "selftest-agy": cmd_selftest_agy,
    "install-launchd": cmd_install_launchd,
    "uninstall-launchd": cmd_uninstall_launchd,
    "resume-limit": cmd_resume_limit,
    "unblock-model": cmd_unblock_model,
    "resolve-mount": cmd_resolve_mount,
    "reconcile-sidebar": cmd_reconcile_sidebar,
}


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    code, payload = HANDLERS[args.cmd](args)
    print(json.dumps(payload, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
