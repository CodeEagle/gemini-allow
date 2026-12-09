#!/usr/bin/env bash
set -euo pipefail

LABEL="local.gemini-allow"
DISPATCH_LABEL="local.gemini-dispatch-queue"
UID_NUM="$(id -u)"
PLIST_PATH="$HOME/Library/LaunchAgents/local.gemini-allow.plist"
DISPATCH_PLIST_PATH="$HOME/Library/LaunchAgents/local.gemini-dispatch-queue.plist"
BIN_PATH="$HOME/.local/bin/gemini-allow"

echo "==> 正在停止并卸载 LaunchAgent 守护进程..."
launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
launchctl bootout "gui/$UID_NUM/$DISPATCH_LABEL" 2>/dev/null || true
rm -f "$PLIST_PATH" "$DISPATCH_PLIST_PATH"

echo "==> 正在删除二进制、临时状态文件与 dispatch 入口软链..."
rm -f "$BIN_PATH" "$HOME/.gemini-allow.STOP"
rm -f "$HOME/.local/bin/gemini-dispatch-queue" "$HOME/.local/bin/gemini-dispatch-guard" "$HOME/.local/bin/gemini-task-tracker"

echo "==> 正在清理 SwiftBar 插件符号链接..."
SWIFTBAR_DIRS=(
    "$HOME/.config/swiftbar"
    "$HOME/Library/Application Support/SwiftBar/Plugins"
)
for sdir in "${SWIFTBAR_DIRS[@]}"; do
    if [ -L "$sdir/gemini-allow.5s.sh" ]; then
        rm -f "$sdir/gemini-allow.5s.sh"
        echo "已移除: $sdir/gemini-allow.5s.sh"
    fi
done

echo ""
echo "gemini-allow 与 gemini-task-dispatch 已成功卸载。"
echo "（注意：配置文件 ~/.gemini-allow.conf、日志 ~/Library/Logs/gemini-allow.log 与任务账本 ~/.local/state/gemini-dispatch 已保留，如需彻底清理可手动删除）"
