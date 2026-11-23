#!/usr/bin/env bash
set -euo pipefail

LABEL="local.gemini-allow"
UID_NUM="$(id -u)"
PLIST_PATH="$HOME/Library/LaunchAgents/local.gemini-allow.plist"
BIN_PATH="$HOME/.local/bin/gemini-allow"

echo "==> 正在停止并卸载 LaunchAgent 守护进程..."
launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
rm -f "$PLIST_PATH"

echo "==> 正在删除二进制与临时状态文件..."
rm -f "$BIN_PATH" "$HOME/.gemini-allow.STOP"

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
echo "gemini-allow 已成功卸载。"
echo "（注意：配置文件 ~/.gemini-allow.conf 与日志 ~/Library/Logs/gemini-allow.log 已为您保留，如需彻底清理可手动删除）"
