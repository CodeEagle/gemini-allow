#!/usr/bin/env bash
set -euo pipefail

# install-dispatch.sh: 安装并同步 gemini-task-dispatch (兼容 Gemini Desktop + agy 双宿主)
# 默认主引擎: gemini-allow 原生 AX (--backend auto 纯 native-ax 闭环，零 cua-driver 依赖)
# 用法:
#   bash scripts/install-dispatch.sh              # 完整安装（含 ~/.gemini 软链与 LaunchAgent）
#   bash scripts/install-dispatch.sh --sync-only  # 仅同步 ~/.local/share 与 ~/.local/bin（兼容沙盒内执行）

SYNC_ONLY=0
if [[ "${1:-}" == "--sync-only" ]]; then
  SYNC_ONLY=1
fi

REQUIRED_CUA_VERSION="0.73.7"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_SKILL_DIR="$ROOT_DIR/skills/gemini-task-dispatch"

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"
if [[ -z "$REAL_HOME" && "$HOME" == *"/.gemini/users/"* ]]; then
  REAL_HOME="${HOME%%/.gemini/users/*}"
fi
REAL_HOME="${REAL_HOME:-$HOME}"

IN_SEATBELT=0
if [ "$HOME" != "$REAL_HOME" ] && [[ "$HOME" == *"/.gemini/users/"* ]]; then
  IN_SEATBELT=1
  if [[ "$SYNC_ONLY" -ne 1 ]]; then
    echo "❌ 检测到当前在 Gemini Desktop 沙盒终端中运行，无法写入 ~/.gemini/ 软链或重载 launchd。"
    echo "   若仅需同步 ~/.local/share/gemini-task-dispatch 与 ~/.local/bin 软链，请执行："
    echo "   bash \"$ROOT_DIR/scripts/install-dispatch.sh\" --sync-only"
    echo "   完整安装请在宿主机 Terminal / iTerm2 中执行："
    echo "   bash \"$ROOT_DIR/scripts/install-dispatch.sh\""
    exit 1
  fi
fi

OLD_SKILL_DIR="$REAL_HOME/.gemini/config/skills/gemini-task-dispatch"
NEW_SKILL_DIR="$REAL_HOME/.local/share/gemini-task-dispatch"
OLD_STATE_DIR="$REAL_HOME/.gemini/state"
NEW_STATE_DIR="$REAL_HOME/.local/state/gemini-dispatch"
LOCAL_BIN="$REAL_HOME/.local/bin"
TS="$(date +%Y%m%d%H%M%S)"

echo "==> [1/6] 准备目录 (时间戳: $TS, sync_only=$SYNC_ONLY)"
mkdir -p "$REAL_HOME/.local/share" "$REAL_HOME/.local/state" "$NEW_STATE_DIR" "$LOCAL_BIN"

if [[ "$IN_SEATBELT" -eq 0 ]]; then
  if [ -d "$OLD_SKILL_DIR" ] && [ ! -L "$OLD_SKILL_DIR" ]; then
    cp -a "$OLD_SKILL_DIR" "${OLD_SKILL_DIR}.bak.${TS}"
    rsync -a "$OLD_SKILL_DIR/" "$NEW_SKILL_DIR/"
  else
    mkdir -p "$NEW_SKILL_DIR/scripts" "$NEW_SKILL_DIR/references"
  fi

  if [ -d "$OLD_STATE_DIR" ] && [ ! -L "$OLD_STATE_DIR" ]; then
    cp -a "$OLD_STATE_DIR" "${OLD_STATE_DIR}.bak.${TS}"
    rsync -a "$OLD_STATE_DIR/" "$NEW_STATE_DIR/"
    rm -rf "$OLD_STATE_DIR"
    ln -s "$NEW_STATE_DIR" "$OLD_STATE_DIR"
    echo "    已迁移状态目录至 $NEW_STATE_DIR 并建立 ~/.gemini/state 兼容软链"
  elif [ ! -e "$OLD_STATE_DIR" ]; then
    mkdir -p "$(dirname "$OLD_STATE_DIR")"
    ln -s "$NEW_STATE_DIR" "$OLD_STATE_DIR"
  fi
fi

echo "==> [2/6] 同步 SKILL.md、gemini-ui-map.md 与全部队列/守卫/追踪/MCP 脚本"
mkdir -p "$NEW_SKILL_DIR/references" "$NEW_SKILL_DIR/scripts"
cp "$SRC_SKILL_DIR/SKILL.md" "$NEW_SKILL_DIR/SKILL.md"
cp "$SRC_SKILL_DIR/references/gemini-ui-map.md" "$NEW_SKILL_DIR/references/gemini-ui-map.md"
cp "$SRC_SKILL_DIR/scripts/gemini_dispatch_queue.py" "$NEW_SKILL_DIR/scripts/gemini_dispatch_queue.py"
cp "$SRC_SKILL_DIR/scripts/gemini_dispatch_guard.py" "$NEW_SKILL_DIR/scripts/gemini_dispatch_guard.py"
cp "$SRC_SKILL_DIR/scripts/gemini_task_tracker.py" "$NEW_SKILL_DIR/scripts/gemini_task_tracker.py"
if [ -f "$SRC_SKILL_DIR/scripts/gemini_dispatch_mcp.py" ]; then
  cp "$SRC_SKILL_DIR/scripts/gemini_dispatch_mcp.py" "$NEW_SKILL_DIR/scripts/gemini_dispatch_mcp.py"
fi
chmod +x "$NEW_SKILL_DIR/scripts/"*.py

echo "==> [3/6] 更新 ~/.local/bin 可执行软链"
if [[ "$IN_SEATBELT" -eq 0 ]]; then
  if [ -d "$OLD_SKILL_DIR" ] && [ ! -L "$OLD_SKILL_DIR" ]; then
    rm -rf "$OLD_SKILL_DIR"
  fi
  if [ ! -L "$OLD_SKILL_DIR" ]; then
    mkdir -p "$(dirname "$OLD_SKILL_DIR")"
    ln -s "$NEW_SKILL_DIR" "$OLD_SKILL_DIR"
  fi
fi

ln -sfn "$NEW_SKILL_DIR/scripts/gemini_dispatch_queue.py" "$LOCAL_BIN/gemini-dispatch-queue"
ln -sfn "$NEW_SKILL_DIR/scripts/gemini_dispatch_guard.py" "$LOCAL_BIN/gemini-dispatch-guard"
ln -sfn "$NEW_SKILL_DIR/scripts/gemini_task_tracker.py" "$LOCAL_BIN/gemini-task-tracker"
if [ -f "$NEW_SKILL_DIR/scripts/gemini_dispatch_mcp.py" ]; then
  ln -sfn "$NEW_SKILL_DIR/scripts/gemini_dispatch_mcp.py" "$LOCAL_BIN/gemini-dispatch-mcp"
fi
if [ -f "$ROOT_DIR/scripts/dispatch-watchdog-repair.sh" ]; then
  chmod +x "$ROOT_DIR/scripts/dispatch-watchdog-repair.sh"
  ln -sfn "$ROOT_DIR/scripts/dispatch-watchdog-repair.sh" "$LOCAL_BIN/gemini-dispatch-watchdog-repair"
fi

echo "==> [4/6] 检查原生 AX 主引擎 (gemini-allow) 与可选显式 cua 兼容后端"
if [ -x "$LOCAL_BIN/gemini-allow" ]; then
  echo "    ✅ 原生 AX 主引擎就绪: $LOCAL_BIN/gemini-allow (--backend auto 默认 100% 纯 native-ax 闭环)"
else
  echo "    ⚠️  未检测到 $LOCAL_BIN/gemini-allow（请在宿主机运行 ./scripts/build.sh 编译签名）"
fi

CUA_BIN="$LOCAL_BIN/cua-driver"
if [ -x "$CUA_BIN" ]; then
  RAW_VER="$("$CUA_BIN" --version 2>/dev/null || true)"
  DETECTED_VER="$(printf '%s' "$RAW_VER" | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
  if [ -n "$DETECTED_VER" ]; then
    echo "    ℹ️  检测到可选 cua-driver ($DETECTED_VER)，仅在显式 --backend cua 或 GEMINI_QUEUE_ALLOW_CUA_FALLBACK=1 时启用"
  fi
else
  echo "    ℹ️  未安装 cua-driver（默认链路零 cua 依赖，派发/NSOpenPanel挂载/重命名/删除/巡检/失败截图全部原生闭环）"
fi

echo "==> [5/6] Python 语法校验"
/usr/bin/python3 -m py_compile "$NEW_SKILL_DIR/scripts/"*.py

if [[ "$SYNC_ONLY" -eq 1 ]]; then
  echo "==> [6/6] --sync-only 模式：跳过 LaunchAgent 重装，验收队列状态"
  HOME="$REAL_HOME" "$LOCAL_BIN/gemini-dispatch-queue" status
  echo ""
  echo "✅ gemini-task-dispatch 脚本同步完成 ($NEW_SKILL_DIR)！"
  exit 0
fi

echo "==> [6/6] 安装 LaunchAgent (--backend auto: 纯原生 AX 闭环) 并验收状态"
"$LOCAL_BIN/gemini-dispatch-queue" install-launchd --interval 30 --max-open 7 --min-idle 0 --backend auto
"$LOCAL_BIN/gemini-dispatch-queue" status

echo ""
echo "✅ gemini-task-dispatch 安装完成 (默认 --backend auto：纯原生 AX 闭环，零 cua-driver 依赖)！"
