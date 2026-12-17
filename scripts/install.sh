#!/usr/bin/env bash
set -euo pipefail

# install.sh: 一键安装部署 gemini-allow 服务、SwiftBar 插件、gemini-task-dispatch、ios-crash-bridge 与 ambient-asset-loop
# 用法:
#   ./scripts/install.sh                       # 完整安装全部组件
#   ./scripts/install.sh --allow-only          # 仅安装 gemini-allow
#   ./scripts/install.sh --dispatch-only       # 仅安装 gemini-task-dispatch
#   ./scripts/install.sh --crash-bridge-only   # 仅安装 ios-crash-bridge
#   ./scripts/install.sh --ambient-loop-only   # 仅同步 ambient-asset-loop 动态资产管线

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="all"
for arg in "$@"; do
    case "$arg" in
        --allow-only) MODE="allow" ;;
        --dispatch-only) MODE="dispatch" ;;
        --crash-bridge-only) MODE="crash-bridge" ;;
        --ambient-loop-only) MODE="ambient-loop" ;;
        *)
            echo "未知参数: $arg"
            echo "用法: $0 [--allow-only | --dispatch-only | --crash-bridge-only | --ambient-loop-only]"
            exit 1
            ;;
    esac
done

if [ "$MODE" = "ambient-loop" ]; then
    exec "$ROOT_DIR/scripts/install-ambient-loop.sh"
fi

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
REAL_HOME="${REAL_HOME:-$HOME}"

if [ "$HOME" != "$REAL_HOME" ] && [[ "$HOME" == *"/.gemini/users/"* ]]; then
    echo "❌ 检测到当前在 Gemini Desktop 沙盒终端中运行（HOME=$HOME != $REAL_HOME），无法正确写入宿主机目录与 LaunchAgent。"
    echo "   请在系统自带 Terminal / iTerm2 中执行："
    echo "   bash \"$ROOT_DIR/scripts/install.sh\""
    exit 1
fi

if [ "$MODE" = "dispatch" ]; then
    exec "$ROOT_DIR/scripts/install-dispatch.sh"
fi
if [ "$MODE" = "crash-bridge" ]; then
    exec "$ROOT_DIR/scripts/install-crash-bridge.sh"
fi

BIN_DIR="$HOME/.local/bin"
BIN_PATH="$BIN_DIR/gemini-allow"
CONF_FILE="$HOME/.gemini-allow.conf"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$LAUNCH_AGENTS_DIR/local.gemini-allow.plist"
LOG_DIR="$HOME/Library/Logs"
LABEL="local.gemini-allow"
UID_NUM="$(id -u)"

echo "=== [1/7] 编译并签名 gemini-allow 二进制 ==="
GEMINI_ALLOW_NO_RELOAD=1 "$ROOT_DIR/scripts/build.sh" "$BIN_DIR"

echo "=== [2/7] 初始化配置文件 ==="
if [ ! -f "$CONF_FILE" ]; then
    cp "$ROOT_DIR/config/gemini-allow.conf.example" "$CONF_FILE"
    echo "已生成默认配置文件: $CONF_FILE"
else
    echo "配置文件已存在，保持原样: $CONF_FILE"
fi

echo "=== [3/7] 安装 LaunchAgent 服务 ==="
mkdir -p "$LAUNCH_AGENTS_DIR" "$LOG_DIR"
sed -e "s|__BIN_PATH__|$BIN_PATH|g" \
    -e "s|__LOG_DIR__|$LOG_DIR|g" \
    "$ROOT_DIR/launchagent/local.gemini-allow.plist.template" > "$PLIST_PATH"

echo "已安装 LaunchAgent 描述文件: $PLIST_PATH"

if launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1; then
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do
        launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || break
        sleep 0.2
    done
fi
launchctl enable "gui/$UID_NUM/$LABEL" 2>/dev/null || true

BOOTSTRAPPED=0
for _ in 1 2 3 4 5; do
    if launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH" 2>/dev/null; then
        BOOTSTRAPPED=1
        break
    fi
    if launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1; then
        BOOTSTRAPPED=1
        break
    fi
    sleep 0.4
done
if [ "$BOOTSTRAPPED" != "1" ]; then
    echo "错误：launchctl bootstrap 失败，未能加载 $LABEL" >&2
    exit 1
fi

for _ in 1 2 3 4 5 6 7 8 9 10; do
    pgrep -x gemini-allow >/dev/null 2>&1 && break
    sleep 0.2
done
if ! pgrep -x gemini-allow >/dev/null 2>&1; then
    launchctl kickstart "gui/$UID_NUM/$LABEL" 2>/dev/null || true
fi
echo "已启动后台守护进程 (launchd 服务: $LABEL)"

echo "=== [4/7] 检查 SwiftBar 插件集成 ==="
SWIFTBAR_DIRS=(
    "$HOME/.config/swiftbar"
    "$HOME/Library/Application Support/SwiftBar/Plugins"
)
SWIFTBAR_INSTALLED=0
for sdir in "${SWIFTBAR_DIRS[@]}"; do
    if [ -d "$sdir" ]; then
        chmod +x "$ROOT_DIR/swiftbar/gemini-allow.5s.sh"
        ln -sfn "$ROOT_DIR/swiftbar/gemini-allow.5s.sh" "$sdir/gemini-allow.5s.sh"
        echo "已挂载 SwiftBar 菜单栏插件 -> $sdir/gemini-allow.5s.sh"
        SWIFTBAR_INSTALLED=1
        break
    fi
done
if [ "$SWIFTBAR_INSTALLED" -eq 0 ]; then
    echo "未检测到已存在的 SwiftBar 插件目录。如果使用 SwiftBar，可手动链接 swiftbar/gemini-allow.5s.sh 到插件目录。"
fi

echo "=== [5/7] 检查 macOS 辅助功能 (Accessibility) 权限 ==="
IS_TRUSTED=$(swift -e 'import Cocoa; print(AXIsProcessTrusted())' 2>/dev/null || echo "false")
echo "当前 AXIsProcessTrusted(): $IS_TRUSTED"

if [ "$MODE" = "all" ] && [ -x "$ROOT_DIR/scripts/install-dispatch.sh" ]; then
    echo "=== [6/8] 安装 gemini-task-dispatch (Gemini Desktop + agy 双宿主) ==="
    "$ROOT_DIR/scripts/install-dispatch.sh"
fi

if [ "$MODE" = "all" ] && [ -x "$ROOT_DIR/scripts/install-crash-bridge.sh" ]; then
    echo "=== [7/8] 安装 ios-crash-bridge (iPhone 真机崩溃日志沙盒外桥接) ==="
    "$ROOT_DIR/scripts/install-crash-bridge.sh"
fi

if [ "$MODE" = "all" ] && [ -x "$ROOT_DIR/scripts/install-ambient-loop.sh" ]; then
    echo "=== [8/8] 同步 ambient-asset-loop (跨端无缝循环与原生实况资产管线) ==="
    "$ROOT_DIR/scripts/install-ambient-loop.sh"
fi

echo ""
echo "================================================================="
echo "  gemini-allow + dispatch + ios-crash-bridge + ambient-asset-loop 安装完成！"
echo "================================================================="
echo "  • 二进制文件:   $BIN_PATH"
echo "  • 配置文件:     $CONF_FILE"
echo "  • 运行日志:     $LOG_DIR/gemini-allow.log"
echo "  • 服务状态:     launchctl list | grep -E 'local\.gemini-allow|local\.gemini-dispatch-queue|local\.ios-crash-bridge'"
echo "  • 暂停监控:     touch ~/.gemini-allow.STOP"
echo "  • 恢复监控:     rm ~/.gemini-allow.STOP"
echo "================================================================="
echo ""

if [ "$IS_TRUSTED" != "true" ]; then
    echo "⚠️  【关键步骤】macOS 辅助功能授权（仅需一次，后续升级永不掉）："
    echo "1. 正在为您打开「系统设置 > 隐私与安全性 > 辅助功能」..."
    open "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_Accessibility" || true
    echo "2. 在列表中找到并勾选 'gemini-allow'。"
    echo "   若列表中未出现，请点击下方 '+' 按钮，按 Shift+Command+G 输入："
    echo "   $BIN_PATH"
    echo "   选中并添加后，确保开关保持开启。"
    echo ""
fi
