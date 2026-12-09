#!/usr/bin/env python3
"""Local FIFO dispatch queue for Gemini.app tasks (compatible with Gemini Desktop & agy).

Producers (Gemini Desktop `Gemini.app` via `client:run_command` or `agy`) enqueue jobs via `add`.
Because Gemini Desktop's macOS Seatbelt permanently excludes `~/.gemini/**`, storing scripts under
`~/.local/share/gemini-task-dispatch/` and state under `~/.local/state/gemini-dispatch/` (with
symlinks back from `~/.gemini/...`) lets Gemini Desktop run `gemini-dispatch-queue`,
`gemini-dispatch-guard`, and `gemini-task-tracker` directly without Seatbelt errors.

Supported worker backends (`--backend`):
  - `cua`  : Pure-Python direct `cua-driver` v0.73.7+ background UI driver (~3-5s, zero LLM tokens,
             drives Gemini.app `New chat` -> `Task` -> `Folders` -> `set_value` -> `Submit` -> `Rename`
             and restores `PARENT_CONV_ID` when Gemini Desktop is frontmost).
  - `agy`  : Headless `agy -p` executor following `SKILL.md` + `inject-prompt`.
  - `auto` : Uses `cua` by default (falls back to `agy` if requested or if `NSOpenPanel` recovery needs it).

Queue layout (under <state_dir>/dispatch-queue/):
  pending/<id>.json   waiting jobs
  running/<id>.json   job being dispatched (+ <id>.phase, <id>.prompt.txt sidecars)
  done/<id>.json      dispatched + registered in the tracker (kept for audit/dedupe)
  failed/<id>.json    gave up (cancelled, max attempts, ...)
  review/<id>.json    outcome unknown after the send click; NEVER auto-retried (could duplicate)
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional


def _default_state_dir() -> Path:
    """Prefer XDG ~/.local/state/gemini-dispatch when present (accessible inside Gemini Desktop Seatbelt)."""
    env_val = os.environ.get("GEMINI_DISPATCH_STATE_DIR")
    if env_val:
        return Path(env_val).expanduser()
    xdg_dir = Path.home() / ".local" / "state" / "gemini-dispatch"
    if xdg_dir.exists():
        os.environ.setdefault("GEMINI_DISPATCH_STATE_DIR", str(xdg_dir))
        return xdg_dir
    return Path.home() / ".gemini" / "state"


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
RENAME_TITLE_RE = re.compile(
    r"^(\[(待开始|进行中|已完成|已完结|阻塞|已废弃)\]\[[^\]]+\].+|\[管理\](\s*\S+|\[[^\]]+\].+))$"
)
TERMINAL_STATUS_RE = re.compile(r"^\[(已完成|已完结|已废弃|阻塞)\]")
PHASES = ("composer_ready", "folder_attached", "pasted", "submitted", "renamed")
POST_SEND_PHASES = ("submitted", "renamed")
GEMINI_BUNDLE_ID = "com.google.GeminiMacOS"
SETTINGS_TITLE_RE = re.compile(r"^(设置|Settings)\b", re.IGNORECASE)
SEND_LABEL_RE = re.compile(r"^(提交|发送|Submit|Send)(\s*[（(]Return[)）])?$", re.IGNORECASE)
NEW_CHAT_RE = re.compile(r"^(New chat|发起新对话|新对话)\b", re.IGNORECASE)
TASK_MODE_RE = re.compile(r"^(Task|分配任务)$", re.IGNORECASE)
FOLDERS_BTN_RE = re.compile(r"^(Folders|文件夹)$", re.IGNORECASE)
CHIP_COUNT_RE = re.compile(r"\+\d+\b")
ADD_FOLDER_RE = re.compile(r"(Add new folder|添加新文件夹)", re.IGNORECASE)
RENAME_ITEM_RE = re.compile(r"^(Rename|重命名)$", re.IGNORECASE)
SIDEBAR_UI_SUFFIXES = (
    ", In progress",
    "，进行中",
    ", Needs attention",
    "，需要注意",
    ", Ready",
    "，就绪",
    ", Unread",
    "，未读",
)
QUOTA_BANNER_RE = re.compile(
    r"(reached your (?:current )?usage limit|Tasks will be available again|已达到(?:当前)?用量(?:上限|限额)|达到使用上限|任务将于.*恢复)",
    re.IGNORECASE,
)
PLACEHOLDER_HINTS = {
    "assign a task",
    "分配任务",
    "ask gemini",
    "问问 gemini",
    "what's next?",
    "what’s next?",
    "接下来做什么？",
    "接下来做什么?",
}
DEFAULT_MAX_OPEN = 3
DEFAULT_MIN_IDLE_SEC = float(os.environ.get("GEMINI_QUEUE_MIN_IDLE_SEC", "3.0"))
DEFAULT_MAX_JOBS_PER_RUN = 5
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_EXEC_TIMEOUT_SEC = 900
DEFAULT_BACKEND = os.environ.get("GEMINI_QUEUE_BACKEND", "auto")
DEFAULT_AGY_MODEL = os.environ.get("GEMINI_QUEUE_AGY_MODEL", "gemini-4-carbon-low")
DEDUPE_DONE_WINDOW_SEC = 24 * 3600
LAUNCHD_LABEL = "local.gemini-dispatch-queue"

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


def skill_md_path() -> Path:
    local_candidate = SCRIPT_DIR.parent / "SKILL.md"
    if local_candidate.exists():
        return local_candidate
    xdg_candidate = Path.home() / ".local" / "share" / "gemini-task-dispatch" / "SKILL.md"
    if xdg_candidate.exists():
        return xdg_candidate
    return Path.home() / ".gemini" / "config" / "skills" / "gemini-task-dispatch" / "SKILL.md"


def queue_root() -> Path:
    return Path(os.environ.get("GEMINI_DISPATCH_QUEUE_ROOT") or (state_dir_path() / "dispatch-queue")).expanduser()


def log_path() -> Path:
    return Path(
        os.environ.get("GEMINI_DISPATCH_QUEUE_LOG") or (Path.home() / "Library" / "Logs" / "gemini-dispatch-queue.log")
    ).expanduser()


def ensure_dirs(root: Path) -> None:
    for name in STATES:
        (root / name).mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}\n"
    with contextlib.suppress(OSError):
        lp = log_path()
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(lp, "a", encoding="utf-8") as fh:
            fh.write(line)
    if os.environ.get("GEMINI_DISPATCH_QUEUE_QUIET") != "1":
        sys.stderr.write(line)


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
        return str(Path(path).expanduser().resolve())
    except OSError:
        return str(path)


def job_kind(job: dict[str, Any]) -> str:
    return "rename" if str(job.get("kind") or "").strip().lower() == "rename" else "dispatch"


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
    out: dict[str, dict[str, int]] = {"dispatch": {s: 0 for s in STATES}, "rename": {s: 0 for s in STATES}}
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
        "/Applications/CuaDriver.app/Contents/MacOS/cua-driver",
    ]
    for cand in candidates:
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def _unwrap_cua_json(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    obj = _first_json_object(text)
    if not isinstance(obj, dict):
        return {}
    merged: dict[str, Any] = dict(obj)
    content = obj.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                inner = _first_json_object(item["text"])
                if isinstance(inner, dict):
                    merged.update(inner)
                    break
    sc = obj.get("structuredContent")
    if isinstance(sc, dict):
        merged.update(sc)
    return merged


def cua_call(tool: str, payload: dict[str, Any], timeout_s: float = 20.0) -> tuple[bool, dict[str, Any], str]:
    cua_bin = resolve_cua_bin()
    if not cua_bin:
        return False, {}, "cua-driver binary not found"
    arg_json = json.dumps(payload, ensure_ascii=False)
    for argv in ([cua_bin, "call", tool, arg_json], [cua_bin, tool, arg_json]):
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, {}, str(exc)
        stderr = (res.stderr or "").strip()
        stdout_trim = (res.stdout or "").strip()
        if res.returncode != 0 and "unrecognized subcommand" in stderr.lower() and argv[1] == "call":
            continue
        data = _unwrap_cua_json(res.stdout)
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
        return (not is_err), data, ("" if not is_err else err_msg)
    return False, {}, "cua-driver tool invocation failed"


def _el_label(el: dict[str, Any]) -> str:
    return str(el.get("label") or el.get("name") or el.get("title") or "").strip()


def _el_ident(el: dict[str, Any]) -> str:
    return str(el.get("identifier") or el.get("id") or el.get("ax_identifier") or el.get("accessibility_id") or "").strip()


def _el_role(el: dict[str, Any]) -> str:
    return str(el.get("role") or "").strip().lower()


def _non_settings_windows(windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    valid = [
        w
        for w in windows
        if isinstance(w, dict)
        and w.get("window_id") is not None
        and not SETTINGS_TITLE_RE.search(str(w.get("title") or "").strip())
    ]
    valid.sort(key=lambda w: float(w.get("width") or (w.get("frame") or {}).get("width") or 0), reverse=True)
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


_MD_LINE_RE = re.compile(
    r"^\s*[-*+~]?\s*(?:\[(?P<idx>[^\]]+)\]\s+)?(?P<role>AX[A-Za-z0-9_]+)(?P<rest>.*)$"
)


def _parse_tree_markdown_elements(tree_markdown: str, snapshot_id: str = "") -> list[dict[str, Any]]:
    els: list[dict[str, Any]] = []
    for line in (tree_markdown or "").splitlines():
        m = _MD_LINE_RE.match(line)
        if not m:
            continue
        idx_raw = (m.group("idx") or "").strip()
        role = (m.group("role") or "").strip()
        rest = (m.group("rest") or "").strip()
        label = ""
        m_lbl = re.match(r'^\((.*?)\)(?=\s+\[|\s+@|\s*$)', rest)
        if m_lbl:
            label = m_lbl.group(1).strip()
        else:
            m_lbl2 = re.match(r'^"([^"]*)"', rest)
            if m_lbl2:
                label = m_lbl2.group(1).strip()
        if len(label) >= 2 and label[0] == '"' and label[-1] == '"':
            label = label[1:-1].strip()
        ident = ""
        token = ""
        enabled: Optional[bool] = None
        selected: Optional[bool] = None
        value = ""

        if rest:
            m_id = re.search(r"\bid=([^\s\]]+)", rest)
            if m_id:
                ident = m_id.group(1).strip()
            m_tok = re.search(r"\b(?:token|element_token)=([^\s\]]+)", rest)
            if m_tok:
                token = m_tok.group(1).strip()
            if re.search(r"\benabled=false\b|\bdisabled\b", rest, re.IGNORECASE):
                enabled = False
            elif re.search(r"\benabled=true\b", rest, re.IGNORECASE):
                enabled = True
            if re.search(r"\bselected=true\b|\bselected\b", rest, re.IGNORECASE):
                selected = True
            m_val = re.search(r'\bvalue="([^"]*)"', rest)
            if m_val:
                value = m_val.group(1)

        if not token:
            if ":" in idx_raw:
                token = idx_raw
            elif snapshot_id and idx_raw.isdigit():
                token = f"{snapshot_id}:{idx_raw}"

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
        if value:
            el["value"] = value
        els.append(el)
    return els


def _resolve_gemini_windows(session: str) -> tuple[Optional[int], list[dict[str, Any]], str]:
    """Locate running Gemini.app pid & non-settings windows without forcing launch_app first."""
    last_err = ""
    # 1) Direct list_windows by app bundle_id (works cleanly on running Gemini.app without FocusRestoreGuard)
    for payload in ({"app": GEMINI_BUNDLE_ID, "session": session}, {"app": GEMINI_BUNDLE_ID}):
        ok_w, wdata, err_w = cua_call("list_windows", payload, timeout_s=10.0)
        if ok_w and isinstance(wdata.get("windows"), list):
            wins = _non_settings_windows(wdata["windows"])
            if wins:
                pid = wins[0].get("pid")
                if isinstance(pid, int) and pid > 0:
                    return pid, wins, ""
        elif err_w:
            last_err = err_w

    # 2) Fallback: list_apps -> pid -> list_windows
    ok_a, adata, err_a = cua_call("list_apps", {"session": session}, timeout_s=8.0)
    if ok_a:
        for app in adata.get("apps") or []:
            if isinstance(app, dict) and app.get("bundle_id") == GEMINI_BUNDLE_ID and isinstance(app.get("pid"), int):
                pid = int(app["pid"])
                ok_w2, wdata2, err_w2 = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=10.0)
                if ok_w2 and isinstance(wdata2.get("windows"), list):
                    wins = _non_settings_windows(wdata2["windows"])
                    if wins:
                        return pid, wins, ""
                elif err_w2:
                    last_err = err_w2
    elif err_a:
        last_err = err_a

    # 3) Last resort: launch_app
    ok_l, ldata, err_l = cua_call("launch_app", {"bundle_id": GEMINI_BUNDLE_ID, "session": session}, timeout_s=15.0)
    if ok_l and isinstance(ldata.get("pid"), int) and int(ldata["pid"]) > 0:
        pid = int(ldata["pid"])
        ok_w3, wdata3, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=10.0)
        raw = (wdata3.get("windows") if (ok_w3 and isinstance(wdata3.get("windows"), list)) else ldata.get("windows")) or []
        wins = _non_settings_windows(raw) if isinstance(raw, list) else []
        if wins:
            return pid, wins, ""
        return pid, [], "no non-settings Gemini.app windows found"
    return None, [], err_l or last_err or "failed to resolve Gemini.app window"


def _read_elements(pid: int, window_id: int, session: str, query: str = "", max_elements: int = 800) -> tuple[bool, list[dict[str, Any]], str]:
    args: dict[str, Any] = {
        "pid": pid,
        "window_id": window_id,
        "tree_format": "elements",
        "include_screenshot": False,
        "max_elements": max_elements,
        "session": session,
    }
    if query:
        args["query"] = query
    ok, state, err = cua_call("get_window_state", args, timeout_s=15.0)
    if not ok:
        # Retry with progressively stricter closed-schema payloads (matching gemini_task_tracker.py)
        for drop_keys in (("tree_format",), ("tree_format", "max_elements"), ("tree_format", "max_elements", "session")):
            fallback_args = {k: v for k, v in args.items() if k not in drop_keys}
            ok, state, err = cua_call("get_window_state", fallback_args, timeout_s=15.0)
            if ok:
                break
        if not ok:
            return False, [], err

    def _extract(st: dict[str, Any]) -> tuple[list[dict[str, Any]], str, str]:
        raw_els = st.get("elements")
        if not isinstance(raw_els, list) or not raw_els:
            ax_tree = st.get("accessibility_tree")
            if isinstance(ax_tree, dict) and isinstance(ax_tree.get("elements"), list):
                raw_els = ax_tree.get("elements")
            elif isinstance(st.get("nodes"), list):
                raw_els = st.get("nodes")
        out_els = [e for e in (raw_els or []) if isinstance(e, dict)]
        out_md = str(st.get("tree_markdown") or "")
        out_snap = str(st.get("snapshot_id") or "")
        if not out_els and out_md:
            out_els = _parse_tree_markdown_elements(out_md, snapshot_id=out_snap)
        return out_els, out_md, out_snap

    els, md, snap_id = _extract(state)
    if not els and not md:
        # Retry with minimal stateless payload (exact schema proven in gemini_task_tracker.py)
        min_args: dict[str, Any] = {"pid": pid, "window_id": window_id, "include_screenshot": False}
        if query:
            min_args["query"] = query
        ok2, state2, _ = cua_call("get_window_state", min_args, timeout_s=15.0)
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


def _inspect_window_draft_and_selected_conv(pid: int, window_id: int, session: str) -> tuple[bool, str, set[str]]:
    """Return (has_unsent_user_draft, selected_conversation_identifier, all_existing_conv_ids)."""
    ok, elements, _ = _read_elements(pid, window_id, session, max_elements=700)
    if not ok:
        return False, "", set()
    composer, _ = _find_composer_and_send(elements)
    has_draft = False
    if composer:
        val = str(composer.get("value") or "").strip()
        if val and val.lower() not in PLACEHOLDER_HINTS:
            has_draft = True
    selected_conv_id = ""
    conv_ids: set[str] = set()
    for el in elements:
        ident = _el_ident(el)
        if ident.startswith("sidebar.conversation."):
            conv_ids.add(ident)
            if el.get("selected") is True and not selected_conv_id:
                selected_conv_id = ident
    return has_draft, selected_conv_id, conv_ids


def _try_open_secondary_gemini_window(pid: int, base_win_id: int, existing_ids: set[int], session: str) -> Optional[int]:
    """Attempt to spawn a dedicated secondary Gemini window in background so the user's active chat stays untouched."""
    for menu_path in (["File", "New Window"], ["文件", "新建窗口"]):
        ok_m, _, _ = cua_call(
            "invoke_menu",
            {"pid": pid, "window_id": base_win_id, "path": menu_path, "session": session},
            timeout_s=8.0,
        )
        if ok_m:
            break
    time.sleep(0.45)
    ok_w, win_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=8.0)
    if not ok_w or not isinstance(win_data.get("windows"), list):
        return None
    for w in _non_settings_windows(win_data["windows"]):
        wid = int(w["window_id"])
        if wid not in existing_ids:
            return wid
    return None


def _restore_selected_conversation(pid: int, window_id: int, conv_ident: str, session: str) -> None:
    if not conv_ident:
        return
    ok, elements, _ = _read_elements(pid, window_id, session, query=conv_ident, max_elements=300)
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
                timeout_s=8.0,
            )
            return


@contextlib.contextmanager
def offscreen_gemini_workspace(job_id: str, *, enabled: bool = True):
    """Prepare a non-intrusive Gemini.app target window (safe even when initiated from Gemini Desktop itself)."""
    ctx: dict[str, Any] = {
        "cua_session": f"qdisp-{job_id}-{secrets.token_hex(3)}",
        "pid": None,
        "window_id": None,
        "display_id": None,
        "parked": False,
        "secondary_window": False,
        "has_user_draft": False,
        "parent_conv_ident": "",
        "existing_conv_ids": set(),
    }
    if not enabled or os.environ.get("GEMINI_QUEUE_AGENT_DISPLAY", "1") == "0" or not resolve_cua_bin():
        yield ctx
        return

    session = ctx["cua_session"]
    orig_geom: Optional[dict[str, int]] = None
    gemini_frontmost = False
    try:
        pid, valid_wins, _ = _resolve_gemini_windows(session)
        if isinstance(pid, int) and pid > 0:
            ctx["pid"] = pid
            gemini_frontmost = _is_gemini_frontmost(session)
            if valid_wins:
                primary = valid_wins[0]
                primary_id = int(primary["window_id"])
                existing_ids = {int(w["window_id"]) for w in valid_wins}
                if len(valid_wins) >= 2 and gemini_frontmost:
                    secondary = valid_wins[-1]
                    ctx["window_id"] = int(secondary["window_id"])
                    orig_geom = _extract_window_geometry(secondary)
                elif gemini_frontmost and os.environ.get("GEMINI_QUEUE_TRY_NEW_WINDOW", "1") != "0":
                    sec_id = _try_open_secondary_gemini_window(pid, primary_id, existing_ids, session)
                    if sec_id is not None:
                        ctx["window_id"] = sec_id
                        ctx["secondary_window"] = True
                        log(f"QUEUE secondary-window {job_id} opened dedicated win={sec_id} while Gemini Desktop frontmost")
                    else:
                        ctx["window_id"] = primary_id
                        orig_geom = _extract_window_geometry(primary)
                else:
                    ctx["window_id"] = primary_id
                    orig_geom = _extract_window_geometry(primary)

                if ctx["window_id"]:
                    has_draft, parent_conv, conv_ids = _inspect_window_draft_and_selected_conv(pid, ctx["window_id"], session)
                    ctx["existing_conv_ids"] = conv_ids
                    if not ctx["secondary_window"]:
                        ctx["has_user_draft"] = has_draft
                        ctx["parent_conv_ident"] = parent_conv

        should_park = bool(
            ctx["pid"]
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
                if gemini_frontmost and ctx["parent_conv_ident"] and ctx["pid"] and ctx["window_id"]:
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
    try:
        res = subprocess.run(
            ["pgrep", "-f", "Gemini.app/Contents/MacOS/Gemini"], capture_output=True, text=True, timeout=5
        )
        return res.returncode == 0 and bool(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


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
    if tracker is not None:
        with contextlib.suppress(Exception):
            return tracker.check_quota_availability()
    qfile = state_dir_path() / "gemini-quota-state.json"
    qdata = read_json(qfile) or {}
    exhausted = bool(qdata.get("exhausted"))
    until = float(qdata.get("cooldown_until") or 0)
    if exhausted and until > time.time():
        return {"available": False, "source": str(qdata.get("source") or "quota_state_file")}
    return {"available": True, "source": "fallback_state_file"}


def open_task_worktrees() -> tuple[int, set[str]]:
    ledger: Optional[dict[str, Any]] = None
    if tracker is not None:
        with contextlib.suppress(Exception):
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


def evaluate_global_gates(opts: Options) -> dict[str, Any]:
    """Gates that do not depend on the job (idle gate is evaluated per job: urgent/rename bypasses it)."""
    blocked: list[str] = []
    hard_blocked: list[str] = []
    dispatch_blocked: list[str] = []
    details: dict[str, Any] = {}
    quota = probe_quota_available()
    details["quota"] = {"available": bool(quota.get("available")), "source": quota.get("source")}
    if not quota.get("available"):
        blocked.append("quota_exhausted")
        dispatch_blocked.append("quota_exhausted")
    if not probe_gemini_running():
        blocked.append("gemini_not_running")
        hard_blocked.append("gemini_not_running")
    if probe_screen_locked():
        blocked.append("screen_locked")
        hard_blocked.append("screen_locked")
    open_count, open_dirs = open_task_worktrees()
    details["open_tasks"] = open_count
    details["open_dirs"] = sorted(open_dirs)
    if open_count >= opts.max_open:
        cap = f"open_cap({open_count}/{opts.max_open})"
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


def eligible_jobs(
    root: Path,
    opts: Options,
    open_dirs: set[str],
    *,
    allow_dispatch: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    now = time.time()
    done_ids = {j["id"] for j in list_jobs(root, "done")}
    running_dirs = {
        norm_dir(str(j.get("dir") or ""))
        for j in list_jobs(root, "running")
        if job_kind(j) == "dispatch" and j.get("dir")
    }
    busy = running_dirs | open_dirs
    ready: list[dict[str, Any]] = []
    skipped: dict[str, str] = {}
    pending = sorted(list_jobs(root, "pending"), key=lambda j: (-int(j.get("priority", 0)), float(j.get("created_at", 0))))
    for job in pending:
        jid = job["id"]
        kind = job_kind(job)
        if float(job.get("not_before", 0) or 0) > now:
            skipped[jid] = "backoff"
            continue
        deps = [d for d in job.get("depends_on", []) if d not in done_ids]
        if deps:
            skipped[jid] = "waiting_for:" + ",".join(deps)
            continue
        if kind == "dispatch":
            if not allow_dispatch:
                skipped[jid] = "dispatch_gated"
                continue
            if norm_dir(str(job.get("dir") or "")) in busy:
                skipped[jid] = "worktree_busy"
                continue
        ready.append(job)
    return ready, skipped


# --------------------------------------------------------------------------- producer & helper commands


def read_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        if args.prompt_file == "-":
            return sys.stdin.read()
        return Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    if args.prompt:
        return args.prompt
    raise ValueError("one of --prompt-file / --prompt is required")


def cmd_add(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    try:
        prompt = read_prompt(args).strip()
    except (OSError, ValueError) as exc:
        return 2, {"ok": False, "action": "add", "error": str(exc)}
    if not prompt:
        return 2, {"ok": False, "action": "add", "error": "empty prompt"}
    title = args.title.strip()
    if not TITLE_RE.match(title):
        return 2, {"ok": False, "action": "add", "error": "title must match ^\\[进行中\\]\\[项目\\]<内容>", "title": title}
    directory = norm_dir(args.dir)
    if not Path(directory).is_dir() and not args.allow_missing_dir:
        return 2, {"ok": False, "action": "add", "error": f"dir not found: {directory}"}
    dedupe_key = args.dedupe_key or hashlib.sha1(f"{directory}\0{title}\0{prompt}".encode("utf-8")).hexdigest()[:16]

    with queue_lock(root):
        if not args.force:
            now = time.time()
            for state in ("pending", "running", "review", "done"):
                for j in list_jobs(root, state):
                    if j.get("dedupe_key") != dedupe_key:
                        continue
                    if state == "done" and now - float(j.get("finished_at", 0) or 0) > DEDUPE_DONE_WINDOW_SEC:
                        continue
                    return 0, {"ok": True, "action": "add", "duplicate": True, "id": j["id"], "state": state}
        job_id = f"q_{int(time.time() * 1000)}_{secrets.token_hex(2)}"
        caller_origin = args.owner or ("gemini-desktop" if ".gemini/users/" in str(Path.cwd()) else "")
        job = {
            "version": 1,
            "kind": "dispatch",
            "id": job_id,
            "created_at": time.time(),
            "priority": int(args.priority),
            "urgent": bool(args.urgent),
            "title": title,
            "dir": directory,
            "branch": args.branch or "",
            "extra_dirs": [norm_dir(d) for d in (args.extra_dir or [])],
            "needs_home": bool(args.needs_home),
            "owner": caller_origin,
            "depends_on": list(args.depends_on or []),
            "dedupe_key": dedupe_key,
            "prompt": prompt,
            "attempts": 0,
            "max_attempts": int(args.max_attempts),
            "not_before": 0,
            "history": [],
        }
        add_history(job, "added", f"owner={job['owner']}")
        write_json_atomic(job_file(root, "pending", job_id), job)
        position = len(list_jobs(root, "pending"))
    log(f"QUEUE add {job_id} title={title!r} dir={directory} owner={caller_origin or '-'} position={position}")
    return 0, {"ok": True, "action": "add", "kind": "dispatch", "duplicate": False, "id": job_id, "position": position}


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
            "close_tracker": bool(args.close_tracker),
            "summary": (args.summary or "").strip(),
            "dir": "",
            "owner": caller_origin,
            "depends_on": list(args.depends_on or []),
            "dedupe_key": dedupe_key,
            "attempts": 0,
            "max_attempts": int(args.max_attempts),
            "not_before": 0,
            "history": [],
        }
        add_history(job, "added", f"rename target={conv_id or match_title}")
        write_json_atomic(job_file(root, "pending", job_id), job)
        position = len(list_jobs(root, "pending"))
    log(f"QUEUE rename-add {job_id} target={conv_id or match_title!r} title={title!r} position={position}")
    return 0, {"ok": True, "action": "rename", "kind": "rename", "duplicate": False, "id": job_id, "position": position}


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
    if kind == "rename":
        item["conversation_id"] = j.get("conversation_id") or ""
        item["match_title"] = j.get("match_title") or ""
        item["close_tracker"] = bool(j.get("close_tracker"))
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
        ok_s, elements, err_s = _read_elements(pid, win_id, session, max_elements=800)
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

    time.sleep(0.25)
    ok_v, verify_els, err_v = _read_elements(pid, win_id, session, max_elements=800)
    if not ok_v:
        return 1, {"ok": False, "action": "inject-prompt", "error": f"post-write verify failed: {err_v}"}

    composer_after, send_btn = _find_composer_and_send(verify_els)
    observed_val = str((composer_after or {}).get("value") or "")
    head_expect = prompt_text[:40].strip()
    tail_expect = prompt_text[-40:].strip()
    verified = bool(
        observed_val
        and (not head_expect or head_expect in observed_val)
        and (not tail_expect or tail_expect in observed_val)
    )
    if not verified and len(observed_val) < min(len(prompt_text), 16):
        return 1, {
            "ok": False,
            "action": "inject-prompt",
            "error": "composer readback mismatch after set_value",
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
    opts = Options(max_open=args.max_open, min_idle=args.min_idle)
    gates = evaluate_global_gates(opts)
    idle = probe_idle_seconds()
    gates["idle_seconds"] = round(idle, 1)
    gates["idle_ok"] = idle >= opts.min_idle
    gates.pop("open_dirs", None)
    return 0, {"ok": True, "action": "gates", **gates}


def cmd_status(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = queue_root()
    ensure_dirs(root)
    _, listing = cmd_list(argparse.Namespace(all=False))
    _, gates = cmd_gates(argparse.Namespace(max_open=args.max_open, min_idle=args.min_idle))
    plist = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    try:
        launchd_installed: Optional[bool] = plist.exists()
    except OSError:
        launchd_installed = None
    rename_queue: list[dict[str, Any]] = []
    dispatch_queue: list[dict[str, Any]] = []
    for state in ("running", "pending", "review"):
        for item in listing["jobs"].get(state, []):
            entry = dict(item, state=state)
            if entry.get("kind") == "rename":
                rename_queue.append(entry)
            else:
                dispatch_queue.append(entry)
    return 0, {
        "ok": True,
        "action": "status",
        "counts": listing["counts"],
        "counts_by_kind": listing["counts_by_kind"],
        "rename_queue": rename_queue,
        "dispatch_queue": dispatch_queue,
        "pending": listing["jobs"].get("pending", []),
        "running": listing["jobs"].get("running", []),
        "review": listing["jobs"].get("review", []),
        "gates": {k: v for k, v in gates.items() if k not in ("ok", "action")},
        "launchd_installed": launchd_installed,
        "state_dir": str(state_dir_path()),
        "root": str(root),
    }


# --------------------------------------------------------------------------- executors (native `cua` & `agy`)


def _required_folders(job: dict[str, Any]) -> list[str]:
    dirs: list[str] = []
    home_str = norm_dir(str(Path.home()))
    target_str = norm_dir(str(job["dir"]))
    if job.get("needs_home"):
        dirs.append(home_str)
        if not target_str.startswith(home_str + os.sep) and target_str != home_str:
            dirs.append(target_str)
    else:
        dirs.append(target_str)
    for extra in job.get("extra_dirs") or []:
        nd = norm_dir(str(extra))
        if nd and nd not in dirs:
            dirs.append(nd)
    return dirs


def _is_under_home(folder_path: str) -> bool:
    home_str = norm_dir(str(Path.home()))
    target_str = norm_dir(folder_path)
    return target_str == home_str or target_str.startswith(home_str + os.sep)


def _is_sidebar_el(el: dict[str, Any]) -> bool:
    return _el_ident(el).startswith("sidebar.")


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


def _folder_chip_attached(els: list[dict[str, Any]], folder_path: str) -> bool:
    basename = Path(folder_path).name
    home_name = Path.home().name
    under_home = _is_under_home(folder_path)
    for el in els:
        if _is_sidebar_el(el) or _el_role(el) not in ("button", "axbutton"):
            continue
        label = _el_label(el)
        if not label or ADD_FOLDER_RE.search(label) or NEW_CHAT_RE.search(label):
            continue
        if basename and (label == basename or basename in label):
            return True
        if under_home and home_name and (label == home_name or home_name in label):
            return True
    return False


def _find_folder_menu_button(els: list[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], bool]:
    """Return (button_el, is_exact_folders_button)."""
    for e in els:
        if _is_sidebar_el(e) or _el_role(e) not in ("button", "axbutton"):
            continue
        if FOLDERS_BTN_RE.match(_el_label(e)):
            return e, True
    home_name = Path.home().name
    for e in els:
        if _is_sidebar_el(e) or _el_role(e) not in ("button", "axbutton"):
            continue
        label = _el_label(e)
        ident = _el_ident(e).lower()
        if ADD_FOLDER_RE.search(label) or NEW_CHAT_RE.search(label):
            continue
        if (home_name and home_name in label) or CHIP_COUNT_RE.search(label) or ("folder" in ident):
            return e, False
    return None, False


def _format_observed_buttons(els: list[dict[str, Any]], limit: int = 20) -> str:
    items: list[str] = []
    for e in els:
        if _is_sidebar_el(e) or _el_role(e) not in ("button", "axbutton"):
            continue
        lbl = _el_label(e) or _el_ident(e) or "<unnamed>"
        items.append(f"{lbl}(enabled={e.get('enabled')})")
        if len(items) >= limit:
            break
    return ", ".join(items) if items else "none"


def _attach_one_folder_cua(pid: int, win_id: int, folder_path: str, session: str) -> tuple[bool, str]:
    basename = Path(folder_path).name
    ok, els, md = _read_elements(pid, win_id, session, max_elements=600)
    if not ok:
        return False, f"cannot read composer before folder attach: {md}"

    banner = _find_quota_banner(els, md)
    if banner:
        return False, f"quota_exhausted:{banner}"

    # Check if chip already attached (including home chip like 'lincoln' / 'lincoln +10' for ~ or ~/...)
    if _folder_chip_attached(els, folder_path):
        return True, ""

    folder_btn, is_exact = _find_folder_menu_button(els)
    if folder_btn is None:
        # Retry switching to Task mode once in case mode switch hasn't settled yet
        task_toggle = next(
            (e for e in els if _el_ident(e) == "chat-input-mode-assign" or TASK_MODE_RE.match(_el_label(e))),
            None,
        )
        if task_toggle and task_toggle.get("element_token"):
            cua_call(
                "click",
                {
                    "target": {"kind": "window", "pid": pid, "window_id": win_id},
                    "element_token": str(task_toggle["element_token"]),
                    "session": session,
                },
                timeout_s=10.0,
            )
            time.sleep(0.4)
            ok2, els2, md2 = _read_elements(pid, win_id, session, max_elements=600)
            if ok2:
                els, md = els2, md2
                banner = _find_quota_banner(els, md)
                if banner:
                    return False, f"quota_exhausted:{banner}"
                if _folder_chip_attached(els, folder_path):
                    return True, ""
                folder_btn, is_exact = _find_folder_menu_button(els)

    if folder_btn is None:
        observed = _format_observed_buttons(els)
        extra = f"; els={len(els)} md={md[:160]!r}" if observed == "none" else ""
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

    cua_call(
        "click",
        {
            "target": {"kind": "window", "pid": pid, "window_id": win_id},
            "element_token": str(folder_btn["element_token"]),
            "session": session,
        },
        timeout_s=10.0,
    )
    time.sleep(0.35)
    ok_m, menu_els, _ = _read_elements(pid, win_id, session, max_elements=600)
    if not ok_m:
        return False, "cannot read Folders menu"

    recent_item = next(
        (
            e
            for e in menu_els
            if "menuitem" in _el_role(e)
            and (basename == _el_label(e) or _el_label(e).endswith("/" + basename) or basename in _el_label(e))
            and not ADD_FOLDER_RE.search(_el_label(e))
        ),
        None,
    )
    if recent_item and recent_item.get("element_token"):
        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(recent_item["element_token"]),
                "session": session,
            },
            timeout_s=10.0,
        )
        time.sleep(0.35)
        return True, ""

    # Fallback: Add new folder... -> NSOpenPanel
    add_item = next(
        (
            e
            for e in menu_els
            if (_el_ident(e) == "performAction" or ADD_FOLDER_RE.search(_el_label(e))) and e.get("element_token")
        ),
        None,
    )
    if not add_item:
        return False, f"folder {basename!r} not in recent menu and Add new folder item missing"

    cua_call(
        "click",
        {
            "target": {"kind": "window", "pid": pid, "window_id": win_id},
            "element_token": str(add_item["element_token"]),
            "session": session,
        },
        timeout_s=10.0,
    )
    time.sleep(0.6)
    ok_lw, lw_data, _ = cua_call("list_windows", {"pid": pid, "session": session}, timeout_s=8.0)
    open_win = next(
        (
            w
            for w in (lw_data.get("windows") or [])
            if isinstance(w, dict) and (str(w.get("title") or "") in ("Open", "打开") or w.get("identifier") == "open-panel")
        ),
        None,
    )
    if not open_win:
        return False, "NSOpenPanel window did not appear"
    open_wid = int(open_win["window_id"])
    cua_call(
        "press_key",
        {"target": {"kind": "window", "pid": pid, "window_id": open_wid}, "key": "/", "session": session},
        timeout_s=8.0,
    )
    time.sleep(0.35)
    ok_op, op_els, _ = _read_elements(pid, open_wid, session, max_elements=500)
    path_field = next(
        (e for e in op_els if _el_ident(e) == "PathTextField" or _el_role(e) in ("textfield", "axtextfield")),
        None,
    )
    if not path_field:
        cua_call(
            "press_key",
            {
                "target": {"kind": "window", "pid": pid, "window_id": open_wid},
                "key": "/",
                "delivery_mode": "foreground",
                "session": session,
            },
            timeout_s=8.0,
        )
        time.sleep(0.35)
        ok_op, op_els, _ = _read_elements(pid, open_wid, session, max_elements=500)
        path_field = next(
            (e for e in op_els if _el_ident(e) == "PathTextField" or _el_role(e) in ("textfield", "axtextfield")),
            None,
        )
    if not path_field or not path_field.get("element_token"):
        return False, "PathTextField not reachable in NSOpenPanel"

    cua_call(
        "set_value",
        {"pid": pid, "element_token": str(path_field["element_token"]), "value": folder_path, "session": session},
        timeout_s=8.0,
    )
    cua_call(
        "press_key",
        {"target": {"kind": "window", "pid": pid, "window_id": open_wid}, "key": "return", "session": session},
        timeout_s=8.0,
    )
    time.sleep(0.4)
    _, op_els2, _ = _read_elements(pid, open_wid, session, max_elements=500)
    ok_btn = next((e for e in op_els2 if _el_ident(e) == "OKButton" and e.get("element_token")), None)
    if ok_btn:
        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": open_wid},
                "element_token": str(ok_btn["element_token"]),
                "session": session,
            },
            timeout_s=8.0,
        )
    time.sleep(0.4)
    _, post_els, _ = _read_elements(pid, win_id, session, max_elements=400)
    allow_btn = next((e for e in post_els if _el_ident(e) == "action-button-1" and e.get("element_token")), None)
    if allow_btn:
        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(allow_btn["element_token"]),
                "session": session,
            },
            timeout_s=8.0,
        )
        time.sleep(0.3)
    return True, ""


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

    if not pid or not win_id:
        resolved_pid, wins, err = _resolve_gemini_windows(session)
        if not resolved_pid or not wins:
            return 1, json.dumps({"status": "failed", "detail": f"resolve Gemini window failed: {err}"}, ensure_ascii=False)
        pid = int(resolved_pid)
        win_id = int(wins[0]["window_id"])
        _, _, before_convs = _inspect_window_draft_and_selected_conv(pid, win_id, session)

    # 1) Open New chat
    ok_e, els, err_e = _read_elements(pid, win_id, session, max_elements=700)
    if not ok_e:
        return 1, json.dumps({"status": "failed", "detail": f"initial get_window_state failed: {err_e}"}, ensure_ascii=False)
    new_btn = next((e for e in els if _el_role(e) in ("button", "axbutton") and NEW_CHAT_RE.search(_el_label(e))), None)
    if new_btn and new_btn.get("element_token"):
        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(new_btn["element_token"]),
                "session": session,
            },
            timeout_s=10.0,
        )
    else:
        cua_call(
            "hotkey",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "keys": ["cmd", "shift", "o"],
                "session": session,
            },
            timeout_s=10.0,
        )
    time.sleep(0.4)
    write_phase_atomic(root, jid, "composer_ready")

    # 2) Switch to Task mode & inspect quota banner
    ok_e2, els2, md2 = _read_elements(pid, win_id, session, max_elements=700)
    if not ok_e2:
        return 1, json.dumps({"status": "failed", "detail": f"post-new-chat read failed: {md2}"}, ensure_ascii=False)
    task_toggle = next(
        (e for e in els2 if _el_ident(e) == "chat-input-mode-assign" or TASK_MODE_RE.match(_el_label(e))),
        None,
    )
    if task_toggle and task_toggle.get("element_token"):
        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(task_toggle["element_token"]),
                "session": session,
            },
            timeout_s=10.0,
        )
        time.sleep(0.35)
        ok_e2, els2, md2 = _read_elements(pid, win_id, session, max_elements=700)

    for el in els2:
        txt = f"{_el_label(el)} {el.get('value') or ''}"
        m = QUOTA_BANNER_RE.search(txt)
        if m:
            return 0, json.dumps(
                {"status": "quota_exhausted", "reset_hint": txt.strip()[:160], "detail": "quota banner detected"},
                ensure_ascii=False,
            )
    if md2 and QUOTA_BANNER_RE.search(md2):
        m2 = QUOTA_BANNER_RE.search(md2)
        return 0, json.dumps(
            {"status": "quota_exhausted", "reset_hint": (m2.group(0) if m2 else "quota limit"), "detail": "quota banner"},
            ensure_ascii=False,
        )

    # 3) Attach required folders in pure background
    for folder in _required_folders(job):
        ok_f, reason_f = _attach_one_folder_cua(pid, win_id, folder, session)
        if not ok_f:
            if reason_f == "quota_or_folders_disabled" or reason_f.startswith("quota_exhausted:"):
                hint = reason_f.split(":", 1)[1].strip() if ":" in reason_f else "Folders disabled in Task mode"
                return 0, json.dumps(
                    {"status": "quota_exhausted", "reset_hint": hint, "detail": reason_f},
                    ensure_ascii=False,
                )
            return 1, json.dumps({"status": "failed", "detail": f"folder attach failed: {reason_f}"}, ensure_ascii=False)
    write_phase_atomic(root, jid, "folder_attached")

    # 4) Inject prompt verbatim via set_value (zero clipboard)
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
        _, els_pre_send, _ = _read_elements(pid, win_id, session, max_elements=700)
        _, send_el = _find_composer_and_send(els_pre_send)
        send_tok = str((send_el or {}).get("element_token") or "")
    if not send_tok:
        return 1, json.dumps({"status": "failed", "detail": "send_button not enabled after set_value"}, ensure_ascii=False)

    # 5) Click Send & record submitted immediately
    ok_send, _, err_send = cua_call(
        "click",
        {
            "target": {"kind": "window", "pid": pid, "window_id": win_id},
            "element_token": send_tok,
            "session": session,
        },
        timeout_s=10.0,
    )
    if not ok_send:
        return 1, json.dumps({"status": "failed", "detail": f"send click failed: {err_send}"}, ensure_ascii=False)
    write_phase_atomic(root, jid, "submitted")

    # 6) Wait for new sidebar.conversation.c_* row, then background right-click -> Rename
    new_conv_ident = ""
    new_conv_token = ""
    for _ in range(8):
        time.sleep(0.55)
        ok_sb, sb_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=400)
        if not ok_sb:
            continue
        for el in sb_els:
            ident = _el_ident(el)
            if ident.startswith("sidebar.conversation.") and ident not in before_convs and el.get("element_token"):
                new_conv_ident = ident
                new_conv_token = str(el["element_token"])
                break
        if new_conv_ident:
            break

    if not new_conv_ident:
        return 1, json.dumps(
            {"status": "failed", "detail": "已发送，但未在侧边栏检测到新会话行"},
            ensure_ascii=False,
        )

    conv_id = new_conv_ident.replace("sidebar.conversation.", "", 1)
    cua_call(
        "right_click",
        {
            "target": {"kind": "window", "pid": pid, "window_id": win_id},
            "element_token": new_conv_token,
            "session": session,
        },
        timeout_s=8.0,
    )
    time.sleep(0.3)
    _, menu_els, _ = _read_elements(pid, win_id, session, query="Rename|重命名", max_elements=250)
    rename_item = next(
        (e for e in menu_els if RENAME_ITEM_RE.match(_el_label(e)) and e.get("element_token")),
        None,
    )
    if rename_item:
        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(rename_item["element_token"]),
                "session": session,
            },
            timeout_s=8.0,
        )
        time.sleep(0.35)
        _, sheet_els, _ = _read_elements(pid, win_id, session, max_elements=500)
        rename_tf = next(
            (
                e
                for e in sheet_els
                if _el_role(e) in ("textfield", "axtextfield")
                and _el_ident(e) != "settings_search_field"
                and e.get("element_token")
            ),
            None,
        )
        if rename_tf:
            cua_call(
                "run_steps",
                {
                    "session": session,
                    "delay_ms": 150,
                    "steps": [
                        {
                            "tool": "set_value",
                            "args": {
                                "pid": pid,
                                "element_token": str(rename_tf["element_token"]),
                                "value": job["title"],
                            },
                        },
                        {
                            "tool": "press_key",
                            "args": {
                                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                                "key": "return",
                            },
                        },
                    ],
                    "observe": {"since": "latest", "include_screenshot": False},
                },
                timeout_s=12.0,
            )
            time.sleep(0.35)
            write_phase_atomic(root, jid, "renamed")

    return 0, json.dumps(
        {
            "status": "dispatched",
            "conversation_id": conv_id,
            "title": job["title"],
            "reset_hint": "",
            "detail": "cua pure-background dispatched",
        },
        ensure_ascii=False,
    )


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


def resolve_executor_backend(requested: str = "auto") -> str:
    req = (requested or "auto").strip().lower()
    if req in ("cua", "agy"):
        return req
    if resolve_cua_bin():
        return "cua"
    return "agy"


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
    valid = ("dispatched", "renamed", "quota_exhausted", "failed")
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


def backoff_seconds(attempts: int) -> float:
    return float(min(1800, 60 * (2 ** max(attempts - 1, 0))))


def fail_or_retry(root: Path, job: dict[str, Any], src: str, reason: str) -> str:
    job["attempts"] = int(job.get("attempts", 0)) + 1
    add_history(job, "attempt_failed", reason)
    if job["attempts"] >= int(job.get("max_attempts", DEFAULT_MAX_ATTEMPTS)):
        job["finished_at"] = time.time()
        job["failure"] = reason
        move_job(root, job, src, "failed")
        cleanup_sidecars(root, job["id"])
        log(f"QUEUE failed {job['id']} attempts={job['attempts']} reason={reason}")
        return "failed"
    job["not_before"] = time.time() + backoff_seconds(job["attempts"])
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
    return tracker.register_task_entry(
        conversation_id=conversation_id,
        title=title,
        worktree=job.get("dir", ""),
        branch=job.get("branch", ""),
        owner=job.get("owner") or "dispatch-queue",
        status="进行中",
        notes=f"queue:{job['id']}",
    )


def mark_quota(reason: str, reset_hint: str) -> None:
    marked = False
    if tracker is not None:
        with contextlib.suppress(Exception):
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


def clear_quota(reason: str = "manual resume-limit") -> None:
    if tracker is not None:
        with contextlib.suppress(Exception):
            if hasattr(tracker, "clear_quota_state"):
                tracker.clear_quota_state()
    qfile = state_dir_path() / "gemini-quota-state.json"
    if qfile.exists():
        write_json_atomic(
            qfile,
            {"exhausted": False, "source": "dispatch_queue", "reason": reason, "cleared_at": time.time(), "cooldown_until": 0.0},
        )
    log(f"QUEUE quota-clear reason={reason}")


def cmd_resume_limit(_: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    clear_quota("cli resume-limit")
    return 0, {"ok": True, "action": "resume-limit", "quota": probe_quota_available()}


def _find_sidebar_target_row(
    els: list[dict[str, Any]],
    conv_id: str,
    match_title: str,
    target_title: str,
) -> Optional[dict[str, Any]]:
    want_ident = f"sidebar.conversation.{conv_id}" if conv_id and not conv_id.startswith("sidebar.conversation.") else conv_id
    prefix_hit: Optional[dict[str, Any]] = None
    substr_hit: Optional[dict[str, Any]] = None
    already_hit: Optional[dict[str, Any]] = None
    for el in els:
        ident = _el_ident(el)
        if not ident.startswith("sidebar.conversation.") or not el.get("element_token"):
            continue
        if want_ident and ident == want_ident:
            return el
        clean = _clean_sidebar_label(_el_label(el))
        if match_title:
            if clean == match_title:
                return el
            if clean.startswith(match_title) and prefix_hit is None:
                prefix_hit = el
            elif match_title in clean and substr_hit is None:
                substr_hit = el
        if target_title and clean == target_title and already_hit is None:
            already_hit = el
    return prefix_hit or substr_hit or already_hit


def cua_rename_executor(job: dict[str, Any], opts: Options) -> tuple[int, str]:
    """Pure-background zero-focus-stealing sidebar rename via cua-driver v0.73.7+."""
    jid = job["id"]
    session = f"qren-{jid}-{secrets.token_hex(3)}"
    conv_id = str(job.get("conversation_id") or "").strip()
    match_title = str(job.get("match_title") or "").strip()
    target_title = str(job.get("title") or "").strip()

    pid: Optional[int] = None
    win_id: Optional[int] = None
    parent_conv_ident = ""
    try:
        resolved_pid, wins, err_w = _resolve_gemini_windows(session)
        if not resolved_pid or not wins:
            return 1, json.dumps({"status": "failed", "detail": f"resolve Gemini window failed: {err_w}"}, ensure_ascii=False)
        pid = int(resolved_pid)
        win_id = int(wins[0]["window_id"])

        ok_sb, sb_els, err_sb = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
        if not ok_sb:
            return 1, json.dumps({"status": "failed", "detail": f"sidebar read failed: {err_sb}"}, ensure_ascii=False)
        for el in sb_els:
            ident = _el_ident(el)
            if ident.startswith("sidebar.conversation.") and el.get("selected") is True:
                parent_conv_ident = ident
                break

        target_row = _find_sidebar_target_row(sb_els, conv_id, match_title, target_title)
        if target_row is None:
            # Search UP first (recover if sidebar was scrolled down), then DOWN
            for direction, steps, amount in (("up", 4, 15), ("down", 10, 8)):
                for _ in range(steps):
                    anchor_tok = next(
                        (str(e["element_token"]) for e in sb_els if _el_ident(e).startswith("sidebar.conversation.") and e.get("element_token")),
                        "",
                    )
                    scroll_args: dict[str, Any] = {
                        "target": {"kind": "window", "pid": pid, "window_id": win_id},
                        "direction": direction,
                        "amount": amount,
                        "session": session,
                    }
                    if anchor_tok:
                        scroll_args["element_token"] = anchor_tok
                    cua_call("scroll", scroll_args, timeout_s=8.0)
                    time.sleep(0.25)
                    ok_sb, sb_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
                    if not ok_sb:
                        continue
                    target_row = _find_sidebar_target_row(sb_els, conv_id, match_title, target_title)
                    if target_row is not None:
                        break
                if target_row is not None:
                    break

        if target_row is None:
            sample_ids = [_el_ident(e).replace("sidebar.conversation.", "", 1) for e in sb_els if _el_ident(e).startswith("sidebar.conversation.")][:6]
            return 1, json.dumps(
                {"status": "failed", "detail": f"sidebar conversation not found for target={conv_id or match_title!r} (sb_count={len(sb_els)}, sample={sample_ids})"},
                ensure_ascii=False,
            )

        found_ident = _el_ident(target_row)
        found_conv_id = found_ident.replace("sidebar.conversation.", "", 1)
        current_clean = _clean_sidebar_label(_el_label(target_row))
        if current_clean == target_title:
            return 0, json.dumps(
                {
                    "status": "renamed",
                    "conversation_id": found_conv_id,
                    "title": target_title,
                    "detail": "already renamed",
                },
                ensure_ascii=False,
            )

        ok_rc, _, err_rc = cua_call(
            "right_click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(target_row["element_token"]),
                "session": session,
            },
            timeout_s=8.0,
        )
        if not ok_rc:
            return 1, json.dumps({"status": "failed", "detail": f"right_click failed: {err_rc}"}, ensure_ascii=False)
        time.sleep(0.3)
        _, menu_els, _ = _read_elements(pid, win_id, session, query="Rename|重命名", max_elements=250)
        rename_item = next(
            (e for e in menu_els if RENAME_ITEM_RE.match(_el_label(e)) and e.get("element_token")),
            None,
        )
        if not rename_item:
            return 1, json.dumps({"status": "failed", "detail": "Rename menu item not found after right_click"}, ensure_ascii=False)

        cua_call(
            "click",
            {
                "target": {"kind": "window", "pid": pid, "window_id": win_id},
                "element_token": str(rename_item["element_token"]),
                "session": session,
            },
            timeout_s=8.0,
        )
        time.sleep(0.35)
        _, sheet_els, _ = _read_elements(pid, win_id, session, max_elements=500)
        rename_tf = next(
            (
                e
                for e in sheet_els
                if _el_role(e) in ("textfield", "axtextfield")
                and _el_ident(e) not in ("settings_search_field", "chat_input_text_field")
                and e.get("element_token")
            ),
            None,
        )
        if not rename_tf:
            return 1, json.dumps({"status": "failed", "detail": "Rename AXTextField not found in AXSheet"}, ensure_ascii=False)

        ok_rs, _, err_rs = cua_call(
            "run_steps",
            {
                "session": session,
                "delay_ms": 150,
                "steps": [
                    {
                        "tool": "set_value",
                        "args": {
                            "pid": pid,
                            "element_token": str(rename_tf["element_token"]),
                            "value": target_title,
                        },
                    },
                    {
                        "tool": "press_key",
                        "args": {
                            "target": {"kind": "window", "pid": pid, "window_id": win_id},
                            "key": "return",
                        },
                    },
                ],
                "observe": {"since": "latest", "include_screenshot": False},
            },
            timeout_s=12.0,
        )
        if not ok_rs:
            return 1, json.dumps({"status": "failed", "detail": f"rename run_steps failed: {err_rs}"}, ensure_ascii=False)
        time.sleep(0.4)

        # Verify updated title and restore parent selection if focus shifted
        ok_v, verify_els, _ = _read_elements(pid, win_id, session, query="sidebar.conversation.", max_elements=500)
        verified = False
        cur_selected = ""
        if ok_v:
            for el in verify_els:
                ident = _el_ident(el)
                if ident.startswith("sidebar.conversation.") and el.get("selected") is True:
                    cur_selected = ident
                if ident == found_ident and _clean_sidebar_label(_el_label(el)) == target_title:
                    verified = True
        if parent_conv_ident and cur_selected and cur_selected != parent_conv_ident:
            _restore_selected_conversation(pid, win_id, parent_conv_ident, session)

        if not verified:
            return 1, json.dumps(
                {"status": "failed", "detail": f"rename verification failed for {found_conv_id}"},
                ensure_ascii=False,
            )

        return 0, json.dumps(
            {
                "status": "renamed",
                "conversation_id": found_conv_id,
                "title": target_title,
                "detail": "cua pure-background renamed",
            },
            ensure_ascii=False,
        )
    finally:
        with contextlib.suppress(Exception):
            cua_call("end_session", {"session": session}, timeout_s=8.0)


def _close_in_tracker_if_needed(job: dict[str, Any], conv_id: str, final_title: str) -> tuple[bool, str]:
    if tracker is None or not conv_id:
        return False, ""
    m = TERMINAL_STATUS_RE.match(final_title)
    terminal_status = m.group(1) if m else ""
    should_close = bool(job.get("close_tracker"))
    if not should_close and terminal_status:
        with contextlib.suppress(Exception):
            paths = tracker.get_paths()
            ledger = tracker.load_ledger(paths["ledger_file"])
            idx = tracker.find_task_index(ledger["tasks"], conv_id)
            if idx is not None and not ledger["tasks"][idx].get("closed"):
                should_close = True
    if not should_close or not terminal_status:
        return False, ""
    try:
        rc, res = tracker.cmd_close(
            argparse.Namespace(
                id=conv_id,
                status=terminal_status,
                summary=str(job.get("summary") or f"renamed via queue:{job['id']}"),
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
    to = fail_or_retry(root, job, "running", detail)
    return {"id": jid, "kind": "rename", "outcome": to}


def run_job(root: Path, job: dict[str, Any], opts: Options) -> dict[str, Any]:
    if job_kind(job) == "rename":
        return run_rename_job(root, job, opts)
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
        with offscreen_gemini_workspace(jid, enabled=opts.use_agent_display) as workspace_ctx:
            if workspace_ctx.get("has_user_draft"):
                deferred_for_draft = True
                rc, out = 0, ""
            else:
                try:
                    if opts.executor is not None:
                        rc, out = opts.executor(job, pfile, opts)
                    else:
                        rc, out = dispatch_executor(job, pfile, opts, workspace_ctx)
                except Exception as exc:  # never leave the job stuck in running/
                    rc, out = 1, f"executor exception: {exc}"
        elapsed = round(time.time() - started, 1)
    finally:
        if begun and guard is not None:
            with contextlib.suppress(Exception):
                guard.cmd_end(argparse.Namespace(id=f"queue-{jid}"))

    if deferred_for_draft:
        job["not_before"] = time.time() + 15.0
        add_history(job, "deferred_user_draft", "unsent draft text in Gemini.app composer")
        move_job(root, job, "running", "pending")
        cleanup_sidecars(root, jid)
        log(f"QUEUE defer {jid} unsent user draft detected in Gemini.app composer (15s)")
        return {"id": jid, "outcome": "deferred_user_draft"}

    result = parse_executor_output(out)
    phase = read_phase(root, jid)
    status = (result or {}).get("status")
    log(f"QUEUE executor {jid} rc={rc} status={status} phase={phase or '-'} elapsed={elapsed}s")

    if status == "dispatched":
        conv = str((result or {}).get("conversation_id") or "").strip()
        final_title = str((result or {}).get("title") or job["title"]).strip() or job["title"]
        if not conv:
            job["failure"] = "executor reported dispatched without conversation_id"
            add_history(job, "needs_review", job["failure"])
            move_job(root, job, "running", "review")
            cleanup_sidecars(root, jid)
            return {"id": jid, "outcome": "review"}
        tracker_error = ""
        try:
            register_in_tracker(job, conv, final_title)
        except Exception as exc:  # keep the job done: it IS dispatched
            tracker_error = str(exc)
            log(f"QUEUE tracker-register-failed {jid}: {exc}")
        job["finished_at"] = time.time()
        job["result"] = {"conversation_id": conv, "title": final_title, "tracker_error": tracker_error}
        add_history(job, "dispatched", conv)
        move_job(root, job, "running", "done")
        cleanup_sidecars(root, jid)
        log(f"QUEUE done {jid} conversation={conv}")
        return {"id": jid, "outcome": "dispatched", "conversation_id": conv}

    if status == "quota_exhausted" and phase not in POST_SEND_PHASES:
        hint = str((result or {}).get("reset_hint") or "")
        with contextlib.suppress(Exception):
            mark_quota("dispatch_queue: Gemini Task quota exhausted", hint)
        add_history(job, "quota_exhausted", hint)
        move_job(root, job, "running", "pending")
        cleanup_sidecars(root, jid)
        return {"id": jid, "outcome": "quota", "reset_hint": hint}

    # failed / unknown output / timeout
    err_msg = extract_executor_error(out)
    detail = str((result or {}).get("detail") or (f"rc={rc}: {err_msg}" if err_msg else f"rc={rc}, unparseable output"))[:300]
    if phase not in POST_SEND_PHASES and (QUOTA_BANNER_RE.search(detail) or QUOTA_BANNER_RE.search(out or "")):
        with contextlib.suppress(Exception):
            mark_quota("dispatch_queue: quota limit detected in executor output", detail)
        add_history(job, "quota_exhausted", detail)
        move_job(root, job, "running", "pending")
        cleanup_sidecars(root, jid)
        return {"id": jid, "outcome": "quota", "reset_hint": detail}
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
    summary: dict[str, Any] = {"ok": True, "action": "drain", "processed": [], "recovered": [], "blocked_by": []}
    with worker_lock(root) as acquired:
        if not acquired:
            summary["skipped"] = "worker_busy"
            return summary
        summary["recovered"] = recover_orphans(root)
        for _ in range(max(1, opts.max_jobs)):
            if not list_jobs(root, "pending"):
                break
            gates = evaluate_global_gates(opts)
            hard_blocked = gates.get("hard_blocked_by") or []
            if hard_blocked:
                summary["blocked_by"] = gates["blocked_by"]
                break
            dispatch_blocked = gates.get("dispatch_blocked_by") or []
            ready, skipped = eligible_jobs(root, opts, gates["open_dirs"], allow_dispatch=not dispatch_blocked)
            summary["skipped"] = skipped
            if not ready:
                if dispatch_blocked:
                    summary["blocked_by"] = dispatch_blocked
                break
            if opts.min_idle > 0 and probe_idle_seconds() < opts.min_idle:
                ready = [j for j in ready if j.get("urgent") or job_kind(j) == "rename"]
                if not ready:
                    summary["blocked_by"] = [f"user_active(idle<{opts.min_idle:.0f}s)"]
                    break
            job = ready[0]
            if opts.dry_run:
                summary["processed"].append(
                    {"id": job["id"], "kind": job_kind(job), "outcome": "dry_run", "title": job["title"]}
                )
                break
            outcome = run_job(root, job, opts)
            summary["processed"].append(outcome)
            if outcome.get("outcome") in ("quota", "deferred_user_draft"):
                if outcome.get("outcome") == "quota":
                    summary["blocked_by"] = ["quota_exhausted"]
                has_ready_rename = any(job_kind(j) == "rename" for j in list_jobs(root, "pending"))
                if not has_ready_rename:
                    break
    return summary


def cmd_drain(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    opts = Options(
        max_open=args.max_open,
        min_idle=args.min_idle,
        max_jobs=1 if args.once else args.max_jobs,
        dry_run=args.dry_run,
        exec_timeout=args.exec_timeout,
        effort=args.effort,
        model=args.model,
        backend=args.backend,
    )
    summary = drain(opts)
    if summary["processed"] or summary["recovered"]:
        log(f"QUEUE drain {json.dumps(summary, ensure_ascii=False)}")
    return 0, summary


# --------------------------------------------------------------------------- selftest & launchd


def cmd_selftest_agy(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Verify cua-driver v0.73.7+ daemon permissions (and agy MCP when backend=agy), without touching Gemini UI."""
    backend = resolve_executor_backend(getattr(args, "backend", "auto"))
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
    a.add_argument("--prompt-file", help="File with the self-contained prompt ('-' = stdin).")
    a.add_argument("--prompt", help="Inline prompt text.")
    a.add_argument("--branch", default="")
    a.add_argument("--owner", default="")
    a.add_argument("--priority", type=int, default=0, help="Higher runs first (default 0).")
    a.add_argument("--urgent", action="store_true", help="Bypass the user-idle gate.")
    a.add_argument("--needs-home", action="store_true", help="Also attach ~ (git commit/push, gh, cross-repo).")
    a.add_argument("--extra-dir", action="append", help="Additional directory to mention/attach.")
    a.add_argument("--depends-on", action="append", help="Job id that must be done first (repeatable).")
    a.add_argument("--dedupe-key", default="")
    a.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    a.add_argument("--allow-missing-dir", action="store_true")
    a.add_argument("--force", action="store_true", help="Skip duplicate detection.")

    rn = sub.add_parser("rename", help="Enqueue a pure-background Gemini.app sidebar rename job (exempt from quota/open_cap).")
    rn.add_argument("--conversation-id", default="", help="Target sidebar conversation ID (e.g. c_644a3590ff0941e5).")
    rn.add_argument("--match-title", default="", help="Existing sidebar title prefix to match when conversation-id is unknown.")
    rn.add_argument("--title", required=True, help="New canonical title: [已完成][项目]<内容> or [管理]...")
    rn.add_argument("--close-tracker", action="store_true", help="Also close the conversation in gemini-task-tracker.")
    rn.add_argument("--summary", default="", help="Optional close summary for gemini-task-tracker.")
    rn.add_argument("--owner", default="")
    rn.add_argument("--priority", type=int, default=50, help="Higher runs first (default 50).")
    rn.add_argument("--urgent", action="store_true", help="Bypass the user-idle gate (rename already bypasses idle).")
    rn.add_argument("--depends-on", action="append", help="Job id that must be done first (repeatable).")
    rn.add_argument("--dedupe-key", default="")
    rn.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    rn.add_argument("--force", action="store_true", help="Skip duplicate detection.")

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

    d = sub.add_parser("drain", help="Worker: dispatch eligible jobs one at a time, then exit.")
    d.add_argument("--once", action="store_true", help="Dispatch at most one job.")
    d.add_argument("--max-jobs", type=int, default=DEFAULT_MAX_JOBS_PER_RUN)
    d.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN)
    d.add_argument("--min-idle", type=float, default=DEFAULT_MIN_IDLE_SEC)
    d.add_argument("--dry-run", action="store_true", help="Evaluate gates/eligibility only.")
    d.add_argument("--exec-timeout", type=int, default=DEFAULT_EXEC_TIMEOUT_SEC)
    d.add_argument("--effort", default="low", choices=["low", "medium", "high", "xhigh", "max"])
    d.add_argument("--model", default=DEFAULT_AGY_MODEL)
    d.add_argument("--backend", default=DEFAULT_BACKEND, choices=["auto", "cua", "agy"])

    st = sub.add_parser("selftest-agy", help="Check cua-driver daemon (or headless agy + MCP) readiness.")
    st.add_argument("--model", default=DEFAULT_AGY_MODEL)
    st.add_argument("--backend", default=DEFAULT_BACKEND, choices=["auto", "cua", "agy"])

    il = sub.add_parser("install-launchd", help="Install the LaunchAgent (WatchPaths on pending/ + periodic tick).")
    il.add_argument("--interval", type=int, default=30)
    il.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN)
    il.add_argument("--min-idle", type=float, default=DEFAULT_MIN_IDLE_SEC)
    il.add_argument("--model", default=DEFAULT_AGY_MODEL)
    il.add_argument("--backend", default=DEFAULT_BACKEND, choices=["auto", "cua", "agy"])
    sub.add_parser("uninstall-launchd", help="Remove the LaunchAgent.")
    sub.add_parser("resume-limit", help="Manually clear quota limit pause state and allow queue drain to resume.")
    return p


HANDLERS: dict[str, Callable[[argparse.Namespace], tuple[int, dict[str, Any]]]] = {
    "add": cmd_add,
    "rename": cmd_rename,
    "list": cmd_list,
    "show": cmd_show,
    "cancel": cmd_cancel,
    "retry": cmd_retry,
    "phase": cmd_phase,
    "inject-prompt": cmd_inject_prompt,
    "gates": cmd_gates,
    "status": cmd_status,
    "drain": cmd_drain,
    "selftest-agy": cmd_selftest_agy,
    "install-launchd": cmd_install_launchd,
    "uninstall-launchd": cmd_uninstall_launchd,
    "resume-limit": cmd_resume_limit,
}


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    code, payload = HANDLERS[args.cmd](args)
    print(json.dumps(payload, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
