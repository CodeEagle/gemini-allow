#!/usr/bin/env bash
set -euo pipefail

# install-dispatch.sh: 安装并迁移 gemini-task-dispatch (兼容 Gemini Desktop + agy 双宿主)
# 依赖固定版本: cua-driver >= 0.73.7 (推荐 0.73.7)

REQUIRED_CUA_VERSION="0.73.7"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_SKILL_DIR="$ROOT_DIR/skills/gemini-task-dispatch"

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
REAL_HOME="${REAL_HOME:-$HOME}"

if [ "$HOME" != "$REAL_HOME" ] && [[ "$HOME" == *"/.gemini/users/"* ]]; then
  echo "❌ 检测到当前在 Gemini Desktop 沙盒终端中运行，无法写入 ~/.gemini/ 软链。"
  echo "   请在系统自带 Terminal / iTerm2 中执行："
  echo "   bash \"$ROOT_DIR/scripts/install-dispatch.sh\""
  exit 1
fi

OLD_SKILL_DIR="$REAL_HOME/.gemini/config/skills/gemini-task-dispatch"
NEW_SKILL_DIR="$REAL_HOME/.local/share/gemini-task-dispatch"
OLD_STATE_DIR="$REAL_HOME/.gemini/state"
NEW_STATE_DIR="$REAL_HOME/.local/state/gemini-dispatch"
LOCAL_BIN="$REAL_HOME/.local/bin"
TS="$(date +%Y%m%d%H%M%S)"

echo "==> [1/6] 准备目录与备份原有 dispatch 数据 (时间戳: $TS)"
mkdir -p "$REAL_HOME/.local/share" "$REAL_HOME/.local/state" "$LOCAL_BIN"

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
  mkdir -p "$NEW_STATE_DIR" "$(dirname "$OLD_STATE_DIR")"
  ln -s "$NEW_STATE_DIR" "$OLD_STATE_DIR"
else
  mkdir -p "$NEW_STATE_DIR"
fi

echo "==> [2/6] 安装双宿主版 SKILL.md、gemini-ui-map.md 与全部队列/守卫/追踪脚本"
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

# 让 guard 和 tracker 自动优先识别 ~/.local/state/gemini-dispatch
for pyfile in "$NEW_SKILL_DIR/scripts/gemini_dispatch_guard.py" "$NEW_SKILL_DIR/scripts/gemini_task_tracker.py"; do
  if [ -f "$pyfile" ]; then
    /usr/bin/python3 - "$pyfile" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
src = p.read_text(encoding="utf-8")
old = 'Path.home() / ".gemini" / "state"'
new = '(Path.home() / ".local" / "state" / "gemini-dispatch" if (Path.home() / ".local" / "state" / "gemini-dispatch").exists() else Path.home() / ".gemini" / "state")'
if old in src and ".local" not in src:
    p.write_text(src.replace(old, new), encoding="utf-8")
    print(f"    已为 {p.name} 注入 ~/.local/state/gemini-dispatch 自动感知")
PY
  fi
done

echo "==> [3/6] 建立反向软链 (~/.gemini -> ~/.local) 以兼容 agy 与 Gemini Desktop"
if [ -d "$OLD_SKILL_DIR" ] && [ ! -L "$OLD_SKILL_DIR" ]; then
  rm -rf "$OLD_SKILL_DIR"
fi
if [ ! -L "$OLD_SKILL_DIR" ]; then
  mkdir -p "$(dirname "$OLD_SKILL_DIR")"
  ln -s "$NEW_SKILL_DIR" "$OLD_SKILL_DIR"
fi

ln -sfn "$NEW_SKILL_DIR/scripts/gemini_dispatch_queue.py" "$LOCAL_BIN/gemini-dispatch-queue"
if [ -f "$NEW_SKILL_DIR/scripts/gemini_dispatch_guard.py" ]; then
  ln -sfn "$NEW_SKILL_DIR/scripts/gemini_dispatch_guard.py" "$LOCAL_BIN/gemini-dispatch-guard"
fi
if [ -f "$NEW_SKILL_DIR/scripts/gemini_task_tracker.py" ]; then
  ln -sfn "$NEW_SKILL_DIR/scripts/gemini_task_tracker.py" "$LOCAL_BIN/gemini-task-tracker"
fi
if [ -f "$NEW_SKILL_DIR/scripts/gemini_dispatch_mcp.py" ]; then
  ln -sfn "$NEW_SKILL_DIR/scripts/gemini_dispatch_mcp.py" "$LOCAL_BIN/gemini-dispatch-mcp"
fi

echo "==> [4/6] 检查原生 AX 主引擎 (gemini-allow) 与可选 cua-driver 兜底后端"
if [ -x "$LOCAL_BIN/gemini-allow" ]; then
  echo "    ✅ 原生 AX 主引擎就绪: $LOCAL_BIN/gemini-allow (--backend auto 优先使用 native-ax)"
else
  echo "    ⚠️  未检测到 $LOCAL_BIN/gemini-allow（请运行 ./scripts/build.sh 编译签名）"
fi
CUA_BIN="$LOCAL_BIN/cua-driver"
if [ -d "/Applications/CuaDriver.app" ]; then
  xattr -dr com.apple.quarantine "/Applications/CuaDriver.app" 2>/dev/null || true
  if [ -f "/Applications/CuaDriver.app/Contents/MacOS/cua-driver" ]; then
    chmod +x "/Applications/CuaDriver.app/Contents/MacOS/cua-driver" || true
  fi
fi

if [ -x "$CUA_BIN" ]; then
  RAW_VER="$("$CUA_BIN" --version 2>/dev/null || true)"
  DETECTED_VER="$(printf '%s' "$RAW_VER" | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
  if [ -n "$DETECTED_VER" ]; then
    VER_OK="$(/usr/bin/python3 -c "import sys; d=tuple(map(int,'$DETECTED_VER'.split('.'))); r=tuple(map(int,'$REQUIRED_CUA_VERSION'.split('.'))); print('1' if d>=r else '0')")"
    if [ "$VER_OK" = "1" ]; then
      echo "    ✅ 可选 cua-driver 兜底后端就绪: $DETECTED_VER (要求 >= $REQUIRED_CUA_VERSION)"
    else
      echo "    ⚠️  可选 cua-driver 版本 $DETECTED_VER 低于 $REQUIRED_CUA_VERSION（常规派发走 native-ax 不受影响）"
    fi
  fi
else
  echo "    ℹ️  未安装可选 cua-driver（常规派发/重命名/删除/巡检已全部走原生 gemini-allow AX，无需 cua-driver）"
fi

echo "==> [5/6] Python 语法校验与安装 LaunchAgent (--backend auto: 原生 AX 优先)"
/usr/bin/python3 -m py_compile "$NEW_SKILL_DIR/scripts/"*.py
"$LOCAL_BIN/gemini-dispatch-queue" install-launchd --interval 30 --max-open 7 --min-idle 3 --backend auto

echo "==> [6/6] 验收 dispatch 队列状态"
"$LOCAL_BIN/gemini-dispatch-queue" status

echo ""
echo "✅ gemini-task-dispatch 安装完成 (默认 --backend auto：原生 AX 主引擎优先，cua-driver 为可选兜底)！"
