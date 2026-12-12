#!/usr/bin/env bash
set -euo pipefail

# setup-agent.sh: 一键幂等接入 gemini-dispatch MCP 与 Skill 到 Antigravity / Codex / Claude Code / Cursor

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLED_SKILL_DIR="$HOME/.local/share/gemini-task-dispatch"
REPO_SKILL_DIR="$ROOT_DIR/skills/gemini-task-dispatch"
if [[ -f "$INSTALLED_SKILL_DIR/scripts/gemini_dispatch_mcp.py" ]]; then
  SKILL_DIR="$INSTALLED_SKILL_DIR"
else
  SKILL_DIR="$REPO_SKILL_DIR"
fi
MCP_SERVER_PATH="$SKILL_DIR/scripts/gemini_dispatch_mcp.py"

AGENT="all"
DRY_RUN=0

usage() {
  cat <<'EOF'
用法: bash scripts/setup-agent.sh [选项]

选项:
  --agent <target>  指定宿主: antigravity | codex | claude | cursor | all (默认: all)
  --dry-run         仅演练输出将要执行的变更，不修改任何配置文件
  -h, --help        显示帮助
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --agent)
      AGENT="${2:-}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ! -f "$MCP_SERVER_PATH" ]]; then
  echo "错误：未找到 $MCP_SERVER_PATH" >&2
  exit 1
fi

PYTHON_BIN=""
for cand in "$(command -v python3 2>/dev/null || true)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [[ -n "$cand" && -x "$cand" ]]; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
      PYTHON_BIN="$cand"
      break
    fi
  fi
done
if [[ -z "$PYTHON_BIN" ]]; then
  echo "错误：未找到 Python 3.9+ 可执行文件" >&2
  exit 1
fi

MCP_PATH_ENV="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:${HOME}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

setup_antigravity() {
  echo ""
  echo "--- 配置 Antigravity ---"
  local cfg="$HOME/.gemini/config/mcp_config.json"
  local skill_link="$HOME/.agents/skills/gemini-task-dispatch"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将链接 Skill 到 $skill_link -> $SKILL_DIR"
    echo "[dry-run] 将合并写入 ${cfg} -> mcpServers.gemini-dispatch ($PYTHON_BIN $MCP_SERVER_PATH)"
    return
  fi
  mkdir -p "$(dirname "$cfg")" "$(dirname "$skill_link")"
  if [[ -L "$skill_link" || ! -e "$skill_link" ]]; then
    ln -sfn "$SKILL_DIR" "$skill_link"
    echo "✓ 已更新 Antigravity Skill 软链: $skill_link"
  fi
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import json, shutil, sys
from pathlib import Path

cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
data = {}
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            data = loaded
servers = data.setdefault("mcpServers", {})
servers["gemini-dispatch"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ 已写入 Antigravity MCP: ${cfg}"
}

setup_codex() {
  echo ""
  echo "--- 配置 Codex (CLI & ChatGPT 桌面端) ---"
  local cfg="$HOME/.codex/config.toml"
  local skill_link="$HOME/.codex/skills/gemini-task-dispatch"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将链接 Skill 到 $skill_link -> $SKILL_DIR"
    echo "[dry-run] 将幂等写入 [mcp_servers.gemini-dispatch] 到 ${cfg}"
    return
  fi
  mkdir -p "$(dirname "$cfg")" "$(dirname "$skill_link")"
  if [[ -L "$skill_link" || ! -e "$skill_link" ]]; then
    ln -sfn "$SKILL_DIR" "$skill_link"
    echo "✓ 已更新 Codex Skill 软链: $skill_link"
  fi
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import re, shutil, sys
from pathlib import Path

cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
block = (
    "[mcp_servers.gemini-dispatch]\n"
    f'command = "{py_bin}"\n'
    f'args = ["{srv_path}"]\n'
    f'env = {{ PATH = "{env_path}" }}\n'
)
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".toml.bak"))
    text = cfg_path.read_text(encoding="utf-8")
else:
    text = ""
pattern = re.compile(r"(?ms)^\[mcp_servers\.gemini-dispatch\]\s*\n.*?(?=^\[|\Z)")
if pattern.search(text):
    new_text = pattern.sub(block + "\n", text, count=1)
else:
    sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
    new_text = text + sep + block
cfg_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ 已写入 Codex MCP: ${cfg}"
}

setup_claude() {
  echo ""
  echo "--- 配置 Claude Code ---"
  local dest="$HOME/.claude/skills/gemini-task-dispatch"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将安装 Skill 到 $dest"
    echo "[dry-run] 将执行: claude mcp add -s user gemini-dispatch -- $PYTHON_BIN $MCP_SERVER_PATH"
    return
  fi
  mkdir -p "$(dirname "$dest")"
  if [[ -L "$dest" || ! -e "$dest" ]]; then
    ln -sfn "$SKILL_DIR" "$dest"
  else
    cp -R "$SKILL_DIR/." "$dest/"
  fi
  echo "✓ 已安装 Claude Code Skill: $dest"
  if command -v claude >/dev/null 2>&1; then
    claude mcp remove gemini-dispatch >/dev/null 2>&1 || true
    claude mcp add -s user gemini-dispatch -- "$PYTHON_BIN" "$MCP_SERVER_PATH"
    echo "✓ 已通过 claude CLI 注册 user 级 MCP: gemini-dispatch"
  else
    echo "提示：未检测到 claude CLI，安装后可执行："
    echo "  claude mcp add -s user gemini-dispatch -- $PYTHON_BIN $MCP_SERVER_PATH"
  fi
}

setup_cursor() {
  echo ""
  echo "--- 配置 Cursor ---"
  local cfg="$HOME/.cursor/mcp.json"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] 将合并写入 ${cfg} -> mcpServers.gemini-dispatch ($PYTHON_BIN $MCP_SERVER_PATH)"
    return
  fi
  mkdir -p "$(dirname "$cfg")"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import json, shutil, sys
from pathlib import Path

cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
data = {}
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            data = loaded
servers = data.setdefault("mcpServers", {})
servers["gemini-dispatch"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ 已写入 Cursor MCP: ${cfg}"
}

case "$AGENT" in
  antigravity) setup_antigravity ;;
  codex) setup_codex ;;
  claude) setup_claude ;;
  cursor) setup_cursor ;;
  all)
    FOUND=0
    if [[ -d "/Applications/Antigravity.app" || -d "$HOME/.gemini/config" ]]; then
      setup_antigravity
      FOUND=1
    fi
    if [[ -d "$HOME/.codex" ]] || command -v codex >/dev/null 2>&1; then
      setup_codex
      FOUND=1
    fi
    if [[ -d "$HOME/.claude" ]] || command -v claude >/dev/null 2>&1; then
      setup_claude
      FOUND=1
    fi
    if [[ -d "/Applications/Cursor.app" || -d "$HOME/.cursor" ]]; then
      setup_cursor
      FOUND=1
    fi
    if [[ "$FOUND" -eq 0 ]]; then
      echo "未自动检测到 Antigravity / Codex / Claude Code / Cursor，请显式指定 --agent <target>。" >&2
      exit 1
    fi
    ;;
  *)
    echo "错误：不支持的 --agent 值 '${AGENT}'（可选：antigravity | codex | claude | cursor | all）" >&2
    exit 2
    ;;
esac

echo ""
echo "=== 接入完成 ==="
echo "提示：请重启对应宿主应用以加载 gemini-dispatch MCP 工具。"
