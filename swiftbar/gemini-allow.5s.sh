#!/bin/sh
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
#
# SwiftBar Plugin: Gemini.app Auto-Approver Status & Controller
#
# Backend: LaunchAgent local.gemini-allow (~/.local/bin/gemini-allow)
# Monitors daemon state and logs without requiring Accessibility privileges.

STOP="$HOME/.gemini-allow.STOP"
LOG="$HOME/Library/Logs/gemini-allow.log"
BIN="$HOME/.local/bin/gemini-allow"
LABEL="local.gemini-allow"

case "$0" in
    /*) SELF="$0" ;;
    *)  SELF="$PWD/$0" ;;
esac

case "$1" in
    toggle)
        if [ -f "$STOP" ]; then
            /bin/rm -f "$STOP"
        else
            /usr/bin/touch "$STOP"
        fi
        exit 0
        ;;
    restart)
        /bin/launchctl kickstart -k "gui/$(/usr/bin/id -u)/$LABEL"
        exit 0
        ;;
    log)
        /usr/bin/open "$LOG"
        exit 0
        ;;
    accessibility)
        /usr/bin/open "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_Accessibility"
        exit 0
        ;;
esac

RUNNING=0
/usr/bin/pgrep -x gemini-allow >/dev/null 2>&1 && RUNNING=1
PAUSED=0
[ -f "$STOP" ] && PAUSED=1

WAITING=0
LAST_STATE=""
if [ -f "$LOG" ]; then
    LAST_STATE=$(/usr/bin/grep -E ' (START|WAIT|PAUSED|RESUME|HEARTBEAT|PRESS|FLAG|CONTINUE)' "$LOG" 2>/dev/null | /usr/bin/tail -1)
    case "$LAST_STATE" in
        *" WAIT "*) WAITING=1 ;;
    esac
fi

TODAY=$(/bin/date -u +%Y-%m-%d)
COUNT=0
CONTINUE_COUNT=0
if [ -f "$LOG" ]; then
    COUNT=$(/usr/bin/grep -c "^$TODAY.*PRESS" "$LOG" 2>/dev/null)
    [ -n "$COUNT" ] || COUNT=0
    CONTINUE_COUNT=$(/usr/bin/grep -c "^$TODAY.*CONTINUE\[" "$LOG" 2>/dev/null)
    [ -n "$CONTINUE_COUNT" ] || CONTINUE_COUNT=0
fi

# 限额(5h limit)状态与限额恢复续命统计（需 AUTO_RESUME_AFTER_LIMIT=1）
LIMIT_RESUME_COUNT=0
LIMITED=0
if [ -f "$LOG" ]; then
    LIMIT_RESUME_COUNT=$(/usr/bin/grep -c "^$TODAY.*LIMIT_RESUME " "$LOG" 2>/dev/null)
    [ -n "$LIMIT_RESUME_COUNT" ] || LIMIT_RESUME_COUNT=0
    LIMIT_LAST=$(/usr/bin/grep -E ' LIMIT (检测到限额|限额已恢复)' "$LOG" 2>/dev/null | /usr/bin/tail -1)
    case "$LIMIT_LAST" in
        *"检测到限额"*) LIMITED=1 ;;
    esac
fi

if [ "$RUNNING" = 0 ]; then
    printf '自动允许 离线 | sfimage=hand.raised.fill color=red\n'
elif [ "$PAUSED" = 1 ]; then
    printf '自动允许 暂停 | sfimage=hand.raised.fill color=orange\n'
elif [ "$WAITING" = 1 ]; then
    printf '自动允许 未授权 | sfimage=exclamationmark.triangle.fill color=red\n'
else
    printf '自动允许 %s | sfimage=hand.raised.fill color=green\n' "$COUNT"
fi

printf -- '---\n'
if [ "$RUNNING" = 0 ]; then
    printf '服务未运行 | size=11 color=red\n'
elif [ "$PAUSED" = 1 ]; then
    DISPATCH_COUNT=0
    QUEUE="$HOME/.gemini/state/gemini-dispatch-queue.json"
    if [ -f "$QUEUE" ] && command -v python3 >/dev/null 2>&1; then
        DISPATCH_COUNT=$(python3 -c '
import json, sys, time
try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        data = json.load(fh)
    now = time.time()
    if data.get("paused_by_guard"):
        active = [t for t in data.get("tasks", []) if isinstance(t, dict) and float(t.get("expires_at", 0) or 0) > now]
        print(len(active))
    else:
        print(0)
except Exception:
    print(0)
' "$QUEUE" 2>/dev/null || echo 0)
    fi
    case "$DISPATCH_COUNT" in
        ''|*[!0-9]*) DISPATCH_COUNT=0 ;;
    esac
    if [ "$DISPATCH_COUNT" -gt 0 ] 2>/dev/null; then
        printf '已暂停：派发任务进行中（%s 个） | size=11 color=orange\n' "$DISPATCH_COUNT"
    else
        printf '已暂停：STOP 文件存在 | size=11 color=orange\n'
    fi
elif [ "$WAITING" = 1 ]; then
    printf '等待辅助功能授权（正在自动重试） | size=11 color=red\n'
else
    printf '运行中：自动点击 Gemini.app 的「允许」 | size=11 color=green\n'
fi
printf '今日已自动点 %s 次 | size=11\n' "$COUNT"
printf '今日已自动续命 %s 次 | size=11\n' "$CONTINUE_COUNT"
if [ "$LIMITED" = 1 ]; then
    printf '额度限额中：恢复后将自动续命 [进行中] 会话 | size=11 color=orange\n'
fi
if [ "$LIMIT_RESUME_COUNT" -gt 0 ] 2>/dev/null; then
    printf '今日限额恢复续命 %s 次 | size=11\n' "$LIMIT_RESUME_COUNT"
fi
printf -- '---\n'
if [ "$WAITING" = 1 ]; then
    printf '打开辅助功能设置 | bash="%s" param1=accessibility terminal=false refresh=false\n' "$SELF"
fi
if [ "$PAUSED" = 1 ]; then
    printf '恢复监控 | bash="%s" param1=toggle terminal=false refresh=true\n' "$SELF"
else
    printf '暂停监控 | bash="%s" param1=toggle terminal=false refresh=true\n' "$SELF"
fi
printf '重启服务 | bash="%s" param1=restart terminal=false refresh=true\n' "$SELF"
printf '查看日志 | bash="%s" param1=log terminal=false refresh=true\n' "$SELF"
printf -- '---\n'
printf '后端：%s | size=11 color=gray\n' "$BIN"
