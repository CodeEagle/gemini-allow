#!/usr/bin/env bash
set -euo pipefail

LABEL="local.gemini-allow"
DISPATCH_LABEL="local.gemini-dispatch-queue"
CRASH_BRIDGE_LABEL="local.ios-crash-bridge"
LEGACY_CRASH_BRIDGE_LABEL="com.codeeagle.ios-crash-bridge"
UID_NUM="$(id -u)"
PLIST_PATH="$HOME/Library/LaunchAgents/local.gemini-allow.plist"
DISPATCH_PLIST_PATH="$HOME/Library/LaunchAgents/local.gemini-dispatch-queue.plist"
CRASH_BRIDGE_PLIST_PATH="$HOME/Library/LaunchAgents/local.ios-crash-bridge.plist"
LEGACY_CRASH_BRIDGE_PLIST_PATH="$HOME/Library/LaunchAgents/com.codeeagle.ios-crash-bridge.plist"
BIN_PATH="$HOME/.local/bin/gemini-allow"

echo "==> 正在停止并卸载 LaunchAgent 守护进程..."
launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
launchctl bootout "gui/$UID_NUM/$DISPATCH_LABEL" 2>/dev/null || true
launchctl bootout "gui/$UID_NUM/$CRASH_BRIDGE_LABEL" 2>/dev/null || true
launchctl bootout "gui/$UID_NUM/$LEGACY_CRASH_BRIDGE_LABEL" 2>/dev/null || true
rm -f "$PLIST_PATH" "$DISPATCH_PLIST_PATH" "$CRASH_BRIDGE_PLIST_PATH" "$LEGACY_CRASH_BRIDGE_PLIST_PATH"

echo "==> 正在删除二进制、临时状态文件与组件入口软链..."
rm -f "$BIN_PATH" \
    "$HOME/.gemini-allow.STOP" \
    "$HOME/.gemini-allow.NORELAY" \
    "$HOME/.gemini-allow.NOAUTO" \
    "$HOME/.gemini-allow.IGNORE_QUOTA" \
    "$HOME/.gemini-allow.restart-state.json"
rm -f "$HOME/Library/Logs/gemini-allow.stdout.log" \
    "$HOME/Library/Logs/gemini-allow.stderr.log" \
    "$HOME/Library/Logs/gemini-allow.log.1"
rm -f "$HOME/.local/bin/gemini-dispatch-queue" \
    "$HOME/.local/bin/gemini-dispatch-guard" \
    "$HOME/.local/bin/gemini-task-tracker" \
    "$HOME/.local/bin/gemini-dispatch-mcp" \
    "$HOME/.local/bin/ios-crash-bridge" \
    "$HOME/.local/bin/make-seamless-loop" \
    "$HOME/.local/bin/make-live-photo"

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
echo "gemini-allow、gemini-task-dispatch、ios-crash-bridge 与 ambient-asset-loop 入口已成功卸载。"
echo "（注意：配置文件 ~/.gemini-allow.conf、日志 ~/Library/Logs/gemini-allow.log、任务账本 ~/.local/state/gemini-dispatch 与 /tmp/ios-crash-bridge 已保留，如需彻底清理可手动删除）"
