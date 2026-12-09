#!/usr/bin/env bash
set -euo pipefail

# install-crash-bridge.sh: 安装并启动 iOS 真机崩溃日志与 Jetsam 沙盒外桥接守护 (local.ios-crash-bridge)
# 共享交换目录固定为 /tmp/ios-crash-bridge/

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_DIR="$ROOT_DIR/skills/ios-crash-bridge"
PLIST_TEMPLATE="$ROOT_DIR/launchagent/local.ios-crash-bridge.plist.template"

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
REAL_HOME="${REAL_HOME:-$HOME}"

if [ "$HOME" != "$REAL_HOME" ] && [[ "$HOME" == *"/.gemini/users/"* ]]; then
  echo "❌ 检测到当前在 Gemini Desktop 沙盒终端中运行，无法写入 ~/Library/LaunchAgents。"
  echo "   请在宿主机系统自带 Terminal / iTerm2 中执行："
  echo "   bash \"$ROOT_DIR/scripts/install-crash-bridge.sh\""
  exit 1
fi

INSTALL_DIR="$REAL_HOME/.local/share/gemini-ios-crash-bridge"
LOCAL_BIN="$REAL_HOME/.local/bin"
LOG_DIR="$REAL_HOME/Library/Logs"
LAUNCH_AGENTS_DIR="$REAL_HOME/Library/LaunchAgents"
LABEL="local.ios-crash-bridge"
LEGACY_LABEL="com.codeeagle.ios-crash-bridge"
PLIST_PATH="$LAUNCH_AGENTS_DIR/${LABEL}.plist"
LEGACY_PLIST_PATH="$LAUNCH_AGENTS_DIR/${LEGACY_LABEL}.plist"
BRIDGE_DIR="/tmp/ios-crash-bridge"
UID_NUM="$(id -u)"

echo "==> [1/5] 同步 ios-crash-bridge 源码至 $INSTALL_DIR"
mkdir -p "$INSTALL_DIR/scripts" "$INSTALL_DIR/tests" "$LOCAL_BIN" "$LOG_DIR" "$LAUNCH_AGENTS_DIR"
cp "$SRC_DIR/SKILL.md" "$INSTALL_DIR/SKILL.md"
cp "$SRC_DIR/AGENT_USAGE.md" "$INSTALL_DIR/AGENT_USAGE.md"
cp "$SRC_DIR/scripts/"*.py "$INSTALL_DIR/scripts/"
cp "$SRC_DIR/tests/"*.py "$INSTALL_DIR/tests/"
chmod +x "$INSTALL_DIR/scripts/ios_crash_bridge.py" "$INSTALL_DIR/scripts/bridge_daemon.py" "$INSTALL_DIR/scripts/client_trigger.py"

echo "==> [2/5] 建立命令行入口软链 -> $LOCAL_BIN/ios-crash-bridge"
ln -sfn "$INSTALL_DIR/scripts/ios_crash_bridge.py" "$LOCAL_BIN/ios-crash-bridge"

echo "==> [3/5] 初始化共享交换目录 $BRIDGE_DIR"
mkdir -p "$BRIDGE_DIR/requests/.processed" "$BRIDGE_DIR/responses" "$BRIDGE_DIR/latest/raw"
chmod 777 "$BRIDGE_DIR" "$BRIDGE_DIR/requests" "$BRIDGE_DIR/requests/.processed" "$BRIDGE_DIR/responses" "$BRIDGE_DIR/latest" "$BRIDGE_DIR/latest/raw" 2>/dev/null || true

echo "==> [4/5] 语法校验并注册 LaunchAgent ($LABEL)"
/usr/bin/python3 -m py_compile "$INSTALL_DIR/scripts/"*.py

# 清理旧版独立标签，避免双守护同时监听 /tmp/ios-crash-bridge/requests
launchctl bootout "gui/$UID_NUM/$LEGACY_LABEL" 2>/dev/null || true
rm -f "$LEGACY_PLIST_PATH"

sed -e "s|__DAEMON_SCRIPT__|$INSTALL_DIR/scripts/bridge_daemon.py|g" \
    -e "s|__LOCAL_BIN__|$LOCAL_BIN|g" \
    -e "s|__REAL_HOME__|$REAL_HOME|g" \
    -e "s|__LOG_DIR__|$LOG_DIR|g" \
    "$PLIST_TEMPLATE" > "$PLIST_PATH"

launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"
launchctl kickstart -k "gui/$UID_NUM/$LABEL" 2>/dev/null || true

echo "==> [5/5] 检查 USB 真机拉取后端并输出状态"
FOUND_BACKEND=0
for tool in pymobiledevice3 idevicecrashreport; do
  if command -v "$tool" >/dev/null 2>&1; then
    echo "    ✅ 检测到 USB 拉取后端: $(command -v "$tool")"
    FOUND_BACKEND=1
  fi
done
if [ "$FOUND_BACKEND" -eq 0 ]; then
  echo "    ⚠️  暂未检测到 pymobiledevice3 或 idevicecrashreport。"
  echo "       如需通过 USB Lockdown 通道直连拉取 iPhone 崩溃日志，请安装其一："
  echo "       pipx install pymobiledevice3   或   brew install libimobiledevice"
fi

"$LOCAL_BIN/ios-crash-bridge" status

echo ""
echo "✅ ios-crash-bridge 已安装并启动 ($LABEL)！"
echo "   • 交换目录: $BRIDGE_DIR"
echo "   • 命令行:   $LOCAL_BIN/ios-crash-bridge"
echo "   • 运行日志: $LOG_DIR/ios-crash-bridge.log"
