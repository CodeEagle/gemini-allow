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
    printf '已暂停：STOP 文件存在 | size=11 color=orange\n'
elif [ "$WAITING" = 1 ]; then
    printf '等待辅助功能授权（正在自动重试） | size=11 color=red\n'
else
    printf '运行中：自动点击 Gemini.app 的「允许」 | size=11 color=green\n'
fi
printf '今日已自动点 %s 次 | size=11\n' "$COUNT"
printf '今日已自动续命 %s 次 | size=11\n' "$CONTINUE_COUNT"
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
