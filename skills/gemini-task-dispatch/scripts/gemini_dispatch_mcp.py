#!/usr/bin/env python3
"""Minimal zero-dependency stdio MCP server for gemini-dispatch-queue & gemini-task-tracker (Python 3.9+)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SERVER_INFO = {"name": "gemini-dispatch", "version": "1.1.0"}
PROTOCOL_VERSION = "2024-11-05"

_STANDARD_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
]


def _resolve_script_bin(env_var: str, sibling_name: str, cli_name: str) -> Path:
    override = (os.environ.get(env_var) or "").strip()
    if override:
        return Path(override).expanduser()
    sibling = SCRIPT_DIR / sibling_name
    if sibling.is_file():
        return sibling
    which_hit = shutil.which(cli_name)
    if which_hit:
        return Path(which_hit)
    return Path.home() / ".local" / "bin" / cli_name


def _queue_bin() -> Path:
    return _resolve_script_bin("GEMINI_DISPATCH_QUEUE_BIN", "gemini_dispatch_queue.py", "gemini-dispatch-queue")


def _tracker_bin() -> Path:
    return _resolve_script_bin("GEMINI_TASK_TRACKER_BIN", "gemini_task_tracker.py", "gemini-task-tracker")


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cur = [p for p in env.get("PATH", "").split(":") if p]
    for p in _STANDARD_PATHS:
        if p not in cur:
            cur.append(p)
    env["PATH"] = ":".join(cur)
    if not env.get("GEMINI_DISPATCH_STATE_DIR"):
        local_state = Path.home() / ".local" / "state" / "gemini-dispatch"
        if local_state.exists():
            env["GEMINI_DISPATCH_STATE_DIR"] = str(local_state)
    return env


TOOLS: list[dict[str, Any]] = [
    {
        "name": "dispatch",
        "description": "向本机 Gemini.app 派发后台任务（支持指定执行模型如 neon、自动挂载目录，并可选开启 carbon 自动 Code Review 与打回重修闭环）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标仓库或 worktree 的绝对路径"},
                "title": {"type": "string", "description": "规范标题，格式必须为 [进行中][项目]<内容>"},
                "prompt": {"type": "string", "description": "完整自包含任务提示词"},
                "model": {
                    "type": "string",
                    "enum": ["neon", "carbon", "hydrogen", "auto"],
                    "description": "可选指定执行模型（neon / carbon / hydrogen / auto；不传则保持当前默认模型）",
                },
                "review_model": {
                    "type": "string",
                    "enum": ["carbon", "neon", "hydrogen", "auto"],
                    "description": "可选启用自动 Code Review 闭环并指定审查模型（例如 model='neon', review_model='carbon'）",
                },
                "max_review_rounds": {
                    "type": "integer",
                    "description": "最大自动审查打回轮次（默认 3，超限仍不通过自动转为 [阻塞][Review]...）",
                    "default": 3,
                },
                "keep_review_history": {
                    "type": "integer",
                    "description": "侧边栏最多保留最近几轮已归档的审查链会话（默认 1，自动清理更早轮次）",
                    "default": 1,
                },
                "branch": {"type": "string", "description": "可选 Git 分支名"},
                "priority": {"type": "integer", "description": "优先级（数值越大越先执行，默认 0）", "default": 0},
                "urgent": {"type": "boolean", "description": "是否绕过用户空闲门禁立即派发", "default": False},
                "extra_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选额外挂载目录列表",
                },
                "no_home": {"type": "boolean", "description": "显式关闭默认 ~ 主目录挂载（谨慎使用）", "default": False},
                "require_authorized": {"type": "boolean", "description": "若目录不在 Gemini 已授权目录内则拒绝入队", "default": False},
                "cleanup_terminal": {
                    "type": "boolean",
                    "description": "派发时自动入队低优先级后台任务清理当前 [项目] 的 [已完成]/[已完结]/[已废弃] 会话（默认 true）",
                    "default": True,
                },
            },
            "required": ["dir", "title", "prompt"],
        },
    },
    {
        "name": "review_task",
        "description": "查询或推进「执行 ⇄ 自动 Code Review」任务链状态（支持 list / status 只读查询，以及 submit 送审、approve 验收通过、rework 打回重修原子交接）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chain_id": {"type": "string", "description": "审查链 ID（如 rc_...；list_chains=true 时可省略）"},
                "list_chains": {"type": "boolean", "description": "列出所有已持久化的审查链摘要", "default": False},
                "phase": {
                    "type": "string",
                    "enum": ["status", "submit", "approve", "rework"],
                    "description": "阶段：status（查询状态）、submit（执行完送审）、approve（审查通过收口）、rework（审查不通过打回重修）",
                    "default": "status",
                },
                "current_conv_id": {"type": "string", "description": "可选当前会话 ID（c_...）"},
                "current_match_title": {"type": "string", "description": "可选当前会话标题（不传默认取链上 active_title）"},
                "summary": {"type": "string", "description": "本轮改动摘要、验收结论或打回摘要"},
                "feedback": {"type": "string", "description": "phase='rework' 时的具体问题清单与修改要求文本"},
                "feedback_file": {"type": "string", "description": "phase='rework' 时的问题清单文件路径"},
                "keep_review_history": {"type": "integer", "description": "可选覆盖侧边栏保留历史会话数"},
                "delay_sec": {"type": "number", "description": "延迟归档秒数（默认 12.0）"},
                "allow_dirty": {"type": "boolean", "description": "紧急跳过 git 工作区干净检查", "default": False},
            },
        },
    },
    {
        "name": "status",
        "description": "查看 gemini-dispatch-queue 当前门禁、额度与各状态队列计数（可选附带任务明细）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_jobs": {"type": "boolean", "description": "是否附带任务列表", "default": False},
                "all_jobs": {"type": "boolean", "description": "include_jobs=true 时是否包含 done/failed 历史任务", "default": False},
            },
        },
    },
    {
        "name": "patrol",
        "description": "只读巡检已派发任务的运行状态（支持 --no-ui 零 AX 巡检）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "no_ui": {"type": "boolean", "description": "仅读取 SQLite/诊断日志/Git worktree，不触发 AX UI 扫描", "default": False},
            },
        },
    },
    {
        "name": "rename",
        "description": "纯后台重命名 Gemini.app 侧边栏会话标题，并在终态时可选关闭 tracker 账本。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "新标题，如 [已完成][项目]<内容>"},
                "conversation_id": {"type": "string", "description": "会话 ID（如 c_...）"},
                "match_title": {"type": "string", "description": "按既有标题前缀匹配"},
                "close_tracker": {"type": "boolean", "description": "是否同时关闭 tracker 账本记录", "default": False},
                "summary": {"type": "string", "description": "可选关闭摘要"},
                "allow_mgmt_rename": {"type": "boolean", "description": "是否允许在 [管理] 标题之间重命名", "default": False},
            },
            "required": ["title"],
        },
    },
    {
        "name": "delete",
        "description": "纯后台安全删除已完结会话（受四层防火墙保护：绝不删 [管理] 或 [进行中]）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "目标会话 ID（c_...）"},
                "match_title": {"type": "string", "description": "精确终态标题"},
                "prefixes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "按终态前缀批量清理（如 ['[已完成][项目]']）",
                },
                "allow_global_prefix": {"type": "boolean", "description": "允许跨项目裸终态前缀（如 [已完成]）", "default": False},
                "summary": {"type": "string", "description": "可选 tracker 关闭摘要"},
            },
        },
    },
    {
        "name": "resolve_mount",
        "description": "检查目标目录是否已被本机 Gemini.app 活跃账号授权挂载（只读，不碰 UI）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "需要校验的绝对目录路径"},
            },
            "required": ["dir"],
        },
    },
    {
        "name": "mgmt_relay",
        "description": "长对话 [管理] 会话一键无损 Relay（含定时任务迁移）：支持 list（列出 [管理] 会话与上下文长度）、trigger（发交接与定时导出指令给老会话）、commit（校验 handoff.md + schedules.json 并归档 Gen N + 拉起 Gen N+1）及 mark-schedules-migrated（登记新旧定时任务 ID 映射回执）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "trigger", "commit", "mark-schedules-migrated"],
                    "default": "list",
                    "description": "子动作：list / trigger / commit / mark-schedules-migrated",
                },
                "conv_id": {"type": "string", "description": "目标 [管理] 会话 ID（c_...）"},
                "title": {"type": "string", "description": "目标 [管理] 会话完整标题（必须以 [管理] 开头）"},
                "slug": {"type": "string", "description": "可选管理轨道英文 slug（留空自动根据标题派生）"},
                "dir": {"type": "string", "description": "可选工作目录（默认用户主目录 ~）"},
                "model": {
                    "type": "string",
                    "enum": ["neon", "carbon", "helium", "hydrogen", "auto"],
                    "description": "可选指定新一代 [管理] 会话模型（默认不传，沿用客户端当前模型）",
                },
                "keep_history": {"type": "integer", "default": 1, "description": "侧边栏保留最近几代已归档 [管理归档] 会话（默认 1）"},
                "delay_sec": {"type": "number", "default": 15.0, "description": "归档旧窗口前延迟秒数（默认 15.0）"},
                "no_ui": {"type": "boolean", "default": False, "description": "list 时仅读本地快照/SQLite，不唤醒 Gemini.app UI"},
                "source": {"type": "string", "default": "mcp", "description": "触发来源标记"},
                "allow_missing_schedules": {
                    "type": "boolean",
                    "default": False,
                    "description": "commit 时是否允许跳过 schedules.json 校验（仅应急/测试使用）",
                },
                "generation": {
                    "type": "integer",
                    "description": "mark-schedules-migrated 对应的目标代次（如 2）",
                },
                "mappings": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "定时任务新旧 ID 映射列表，格式如 [\"old_id=new_id\"]",
                },
            },
        },
    },
]


def _run_json_cmd(cmd: list[str], *, ok_exit_codes: tuple[int, ...] = (0,)) -> dict[str, Any]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=_subprocess_env(), timeout=90)
    except Exception as exc:
        return {"isError": True, "content": [{"type": "text", "text": f"命令执行失败: {exc}"}]}
    out_text = (proc.stdout or "").strip()
    err_text = (proc.stderr or "").strip()
    if proc.returncode not in ok_exit_codes:
        msg = out_text or err_text or f"exit {proc.returncode}"
        return {"isError": True, "content": [{"type": "text", "text": f"执行失败 (exit {proc.returncode}): {msg}"}]}
    text = out_text or err_text or json.dumps({"ok": True, "returncode": proc.returncode})
    return {"content": [{"type": "text", "text": text}]}


def _call_dispatch(args: dict[str, Any]) -> dict[str, Any]:
    prompt_b64 = base64.b64encode(str(args["prompt"]).encode("utf-8")).decode("ascii")
    cmd = [
        sys.executable,
        str(_queue_bin()),
        "add",
        "--title",
        str(args["title"]),
        "--dir",
        str(args["dir"]),
        "--prompt-b64",
        prompt_b64,
    ]
    if args.get("model"):
        cmd.extend(["--model", str(args["model"])])
    if args.get("review_model"):
        cmd.extend(["--review-model", str(args["review_model"])])
    if args.get("max_review_rounds") is not None:
        cmd.extend(["--max-review-rounds", str(int(args["max_review_rounds"]))])
    if args.get("keep_review_history") is not None:
        cmd.extend(["--keep-review-history", str(int(args["keep_review_history"]))])
    if args.get("branch"):
        cmd.extend(["--branch", str(args["branch"])])
    if args.get("priority") is not None:
        cmd.extend(["--priority", str(int(args["priority"]))])
    if args.get("urgent"):
        cmd.append("--urgent")
    for ed in args.get("extra_dirs") or []:
        if str(ed).strip():
            cmd.extend(["--extra-dir", str(ed)])
    if args.get("no_home"):
        cmd.append("--no-home")
    if args.get("require_authorized"):
        cmd.append("--require-authorized")
    if args.get("cleanup_terminal") is False:
        cmd.append("--no-cleanup-terminal")
    return _run_json_cmd(cmd)


def _call_review_task(args: dict[str, Any]) -> dict[str, Any]:
    cmd = [sys.executable, str(_queue_bin()), "review"]
    if args.get("list_chains"):
        cmd.append("--list")
        return _run_json_cmd(cmd)
    chain_id = str(args.get("chain_id") or "").strip()
    if not chain_id:
        raise KeyError("chain_id")
    cmd.extend(["--chain-id", chain_id])
    phase = str(args.get("phase") or "status").strip()
    cmd.extend(["--phase", phase])
    if args.get("current_conv_id"):
        cmd.extend(["--current-conv-id", str(args["current_conv_id"])])
    if args.get("current_match_title"):
        cmd.extend(["--current-match-title", str(args["current_match_title"])])
    if args.get("summary"):
        cmd.extend(["--summary", str(args["summary"])])
    if args.get("feedback"):
        cmd.extend(["--feedback", str(args["feedback"])])
    if args.get("feedback_file"):
        cmd.extend(["--feedback-file", str(args["feedback_file"])])
    if args.get("keep_review_history") is not None:
        cmd.extend(["--keep-review-history", str(int(args["keep_review_history"]))])
    if args.get("delay_sec") is not None:
        cmd.extend(["--delay-sec", str(float(args["delay_sec"]))])
    if args.get("allow_dirty"):
        cmd.append("--allow-dirty")
    return _run_json_cmd(cmd)


def _call_status(args: dict[str, Any]) -> dict[str, Any]:
    q_bin = str(_queue_bin())
    res = _run_json_cmd([sys.executable, q_bin, "status"])
    if res.get("isError") or not args.get("include_jobs"):
        return res
    list_cmd = [sys.executable, q_bin, "list"]
    if args.get("all_jobs"):
        list_cmd.append("--all")
    list_res = _run_json_cmd(list_cmd)
    if list_res.get("isError"):
        return list_res
    try:
        st_obj = json.loads(res["content"][0]["text"])
        ls_obj = json.loads(list_res["content"][0]["text"])
        combined = {"status": st_obj, "list": ls_obj}
        return {"content": [{"type": "text", "text": json.dumps(combined, ensure_ascii=False, indent=2)}]}
    except Exception:
        return res


def _call_patrol(args: dict[str, Any]) -> dict[str, Any]:
    cmd = [sys.executable, str(_tracker_bin()), "patrol"]
    if args.get("no_ui"):
        cmd.append("--no-ui")
    # patrol uses 0 (all_terminal), 10 (still_running), 20 (actionable), 30 (unavailable) as semantic exit codes
    return _run_json_cmd(cmd, ok_exit_codes=(0, 10, 20, 30))


def _call_rename(args: dict[str, Any]) -> dict[str, Any]:
    cmd = [sys.executable, str(_queue_bin()), "rename", "--title", str(args["title"])]
    if args.get("conversation_id"):
        cmd.extend(["--conversation-id", str(args["conversation_id"])])
    if args.get("match_title"):
        cmd.extend(["--match-title", str(args["match_title"])])
    if args.get("close_tracker"):
        cmd.append("--close-tracker")
    if args.get("summary"):
        cmd.extend(["--summary", str(args["summary"])])
    if args.get("allow_mgmt_rename"):
        cmd.append("--allow-mgmt-rename")
    return _run_json_cmd(cmd)


def _call_delete(args: dict[str, Any]) -> dict[str, Any]:
    cmd = [sys.executable, str(_queue_bin()), "delete"]
    if args.get("conversation_id"):
        cmd.extend(["--conversation-id", str(args["conversation_id"])])
    if args.get("match_title"):
        cmd.extend(["--match-title", str(args["match_title"])])
    for pref in args.get("prefixes") or []:
        if str(pref).strip():
            cmd.extend(["--prefix", str(pref)])
    if args.get("allow_global_prefix"):
        cmd.append("--allow-global-prefix")
    if args.get("summary"):
        cmd.extend(["--summary", str(args["summary"])])
    return _run_json_cmd(cmd)


def _call_resolve_mount(args: dict[str, Any]) -> dict[str, Any]:
    cmd = [sys.executable, str(_queue_bin()), "resolve-mount", "--dir", str(args["dir"])]
    return _run_json_cmd(cmd, ok_exit_codes=(0, 1))


def _call_mgmt_relay(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "list").strip().lower()
    cmd = [sys.executable, str(_queue_bin()), "mgmt-relay", action]
    if args.get("conv_id"):
        cmd.extend(["--conv-id", str(args["conv_id"])])
    if args.get("title"):
        cmd.extend(["--title", str(args["title"])])
    if args.get("slug"):
        cmd.extend(["--slug", str(args["slug"])])
    if args.get("dir"):
        cmd.extend(["--dir", str(args["dir"])])
    if args.get("model"):
        cmd.extend(["--model", str(args["model"])])
    if args.get("keep_history") is not None:
        cmd.extend(["--keep-history", str(int(args["keep_history"]))])
    if args.get("delay_sec") is not None:
        cmd.extend(["--delay-sec", str(float(args["delay_sec"]))])
    if args.get("source"):
        cmd.extend(["--source", str(args["source"])])
    elif action == "trigger":
        cmd.extend(["--source", "mcp"])
    if args.get("no_ui"):
        cmd.append("--no-ui")
    if args.get("allow_missing_schedules"):
        cmd.append("--allow-missing-schedules")
    if args.get("generation") is not None:
        cmd.extend(["--generation", str(int(args["generation"]))])
    for mp in args.get("mappings") or []:
        if str(mp).strip():
            cmd.extend(["--mapping", str(mp).strip()])
    return _run_json_cmd(cmd)


def handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        handlers = {
            "dispatch": _call_dispatch,
            "dispatch_task": _call_dispatch,
            "review_task": _call_review_task,
            "review": _call_review_task,
            "status": _call_status,
            "patrol": _call_patrol,
            "rename": _call_rename,
            "delete": _call_delete,
            "resolve_mount": _call_resolve_mount,
            "mgmt_relay": _call_mgmt_relay,
        }
        fn = handlers.get(str(name))
        if fn is None:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
        try:
            res = fn(args)
        except KeyError as exc:
            res = {"isError": True, "content": [{"type": "text", "text": f"缺少必填参数: {exc}"}]}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: dict[str, Any] = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if not isinstance(req, dict):
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        out = handle_request(req)
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
