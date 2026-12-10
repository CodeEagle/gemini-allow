#!/bin/sh
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
#
# SwiftBar Plugin: Gemini.app Auto-Approver & Dispatch/Rename Queue Controller
#
# Backend: LaunchAgent local.gemini-allow (~/.local/bin/gemini-allow)
# Queue:   LaunchAgent local.gemini-dispatch-queue (~/.local/bin/gemini-dispatch-queue)

STOP="$HOME/.gemini-allow.STOP"
AUTO_STOP="$HOME/.gemini-allow.NOAUTO"
CONF="$HOME/.gemini-allow.conf"
LOG="$HOME/Library/Logs/gemini-allow.log"
QUEUE_LOG="$HOME/Library/Logs/gemini-dispatch-queue.log"
CRASH_LOG="$HOME/Library/Logs/ios-crash-bridge.log"
CRASH_SUMMARY="/tmp/ios-crash-bridge/latest/summary.md"
BIN="$HOME/.local/bin/gemini-allow"
QUEUE_BIN="$HOME/.local/bin/gemini-dispatch-queue"
CRASH_BIN="$HOME/.local/bin/ios-crash-bridge"
LABEL="local.gemini-allow"

if [ -d "$HOME/.local/state/gemini-dispatch" ]; then
    STATE_DIR="$HOME/.local/state/gemini-dispatch"
else
    STATE_DIR="$HOME/.gemini/state"
fi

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
    toggle-auto)
        if [ -x "$BIN" ]; then
            "$BIN" --toggle-auto >/dev/null 2>&1 || {
                if [ -f "$AUTO_STOP" ]; then
                    /bin/rm -f "$AUTO_STOP"
                else
                    /usr/bin/touch "$AUTO_STOP"
                fi
            }
        else
            if [ -f "$AUTO_STOP" ]; then
                /bin/rm -f "$AUTO_STOP"
            else
                /usr/bin/touch "$AUTO_STOP"
            fi
        fi
        exit 0
        ;;
    restart)
        /bin/launchctl kickstart -k "gui/$(/usr/bin/id -u)/$LABEL"
        exit 0
        ;;
    restart-gemini)
        [ -x "$BIN" ] && "$BIN" --restart-gemini >/dev/null 2>&1 || true
        exit 0
        ;;
    log)
        /usr/bin/open "$LOG"
        exit 0
        ;;
    queue-log)
        [ -f "$QUEUE_LOG" ] || /usr/bin/touch "$QUEUE_LOG"
        /usr/bin/open "$QUEUE_LOG"
        exit 0
        ;;
    wake-queue)
        if [ -x "$QUEUE_BIN" ]; then
            GEMINI_DISPATCH_STATE_DIR="$STATE_DIR" "$QUEUE_BIN" resume-limit >/dev/null 2>&1 || true
            (GEMINI_DISPATCH_STATE_DIR="$STATE_DIR" "$QUEUE_BIN" drain >/dev/null 2>&1 &)
        fi
        exit 0
        ;;
    ios-crash-pull)
        if [ -x "$CRASH_BIN" ]; then
            ("$CRASH_BIN" trigger --since-hours 24 --timeout 30 >/dev/null 2>&1 &)
        fi
        exit 0
        ;;
    ios-crash-summary)
        if [ -f "$CRASH_SUMMARY" ]; then
            /usr/bin/open "$CRASH_SUMMARY"
        else
            /usr/bin/open "/tmp/ios-crash-bridge"
        fi
        exit 0
        ;;
    ios-crash-log)
        [ -f "$CRASH_LOG" ] || /usr/bin/touch "$CRASH_LOG"
        /usr/bin/open "$CRASH_LOG"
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
AUTO_FILE_PAUSED=0
[ -f "$AUTO_STOP" ] && AUTO_FILE_PAUSED=1
AUTO_CONF_DISABLED=0
if [ -f "$CONF" ]; then
    AUTO_CONF_VAL=$(/usr/bin/grep -E '^[[:space:]]*AUTO_TAG_CONTINUE_ENABLED[[:space:]]*=' "$CONF" 2>/dev/null | /usr/bin/tail -1 | /usr/bin/sed 's/^[^=]*=//' | /usr/bin/tr -d ' \t\r"' | /usr/bin/tr '[:upper:]' '[:lower:]')
    case "$AUTO_CONF_VAL" in
        0|false|no|off) AUTO_CONF_DISABLED=1 ;;
    esac
fi
AUTO_PAUSED=0
if [ "$AUTO_FILE_PAUSED" = 1 ] || [ "$AUTO_CONF_DISABLED" = 1 ]; then
    AUTO_PAUSED=1
fi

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
AUTO_CONTINUE_COUNT=0
RECONNECT_COUNT=0
RESTART_GEMINI_COUNT=0
if [ -f "$LOG" ]; then
    COUNT=$(/usr/bin/grep -c "^$TODAY.*PRESS" "$LOG" 2>/dev/null)
    [ -n "$COUNT" ] || COUNT=0
    CONTINUE_COUNT=$(/usr/bin/grep -c "^$TODAY.*CONTINUE\[" "$LOG" 2>/dev/null)
    [ -n "$CONTINUE_COUNT" ] || CONTINUE_COUNT=0
    AUTO_CONTINUE_COUNT=$(/usr/bin/grep -c "^$TODAY.*AUTO_CONTINUE " "$LOG" 2>/dev/null)
    [ -n "$AUTO_CONTINUE_COUNT" ] || AUTO_CONTINUE_COUNT=0
    RECONNECT_COUNT=$(/usr/bin/grep -c "^$TODAY.*RECONNECT\[" "$LOG" 2>/dev/null)
    [ -n "$RECONNECT_COUNT" ] || RECONNECT_COUNT=0
    RESTART_GEMINI_COUNT=$(/usr/bin/grep -c "^$TODAY.*RESTART_GEMINI\[" "$LOG" 2>/dev/null)
    [ -n "$RESTART_GEMINI_COUNT" ] || RESTART_GEMINI_COUNT=0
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

# 一次性读取派发/改名队列、配额状态与追踪台账
QUEUE_ACTIVE_COUNT=0
GUARD_ACTIVE_COUNT=0
QUEUE_MENU_LINES=""
if command -v python3 >/dev/null 2>&1; then
    PY_OUT=$(python3 - "$STATE_DIR" <<'PY' 2>/dev/null || true
import glob, json, os, sys, time

state_dir = sys.argv[1]
qroot = os.path.join(state_dir, "dispatch-queue")
now = time.time()

def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except Exception:
        return None

def clean(text, maxlen=54):
    s = str(text or "").replace("|", "｜").replace("\n", " ").strip()
    return (s[: maxlen - 1] + "…") if len(s) > maxlen else s

# 1) Guard active count
guard_active = 0
gdata = read_json(os.path.join(state_dir, "gemini-dispatch-queue.json")) or {}
if gdata.get("paused_by_guard"):
    guard_active = sum(
        1 for t in (gdata.get("tasks") or [])
        if isinstance(t, dict) and float(t.get("expires_at", 0) or 0) > now
    )

# 2) Queue jobs by kind & state
rename_active = []
dispatch_active = []
counts = {"pending": 0, "running": 0, "review": 0, "failed": 0, "done": 0}
state_labels = {"running": "执行中", "pending": "排队", "review": "待核验"}

for st in ("running", "pending", "review", "failed", "done"):
    dpath = os.path.join(qroot, st)
    if not os.path.isdir(dpath):
        continue
    files = sorted(glob.glob(os.path.join(dpath, "q_*.json")))
    counts[st] = len(files)
    if st not in ("running", "pending", "review"):
        continue
    for fp in files:
        job = read_json(fp)
        if not job:
            continue
        kind = "rename" if str(job.get("kind") or "").lower() == "rename" else "dispatch"
        entry = {
            "state": st,
            "state_zh": state_labels.get(st, st),
            "id": str(job.get("id") or ""),
            "title": str(job.get("title") or job.get("match_title") or job.get("conversation_id") or ""),
            "priority": int(job.get("priority") or 0),
            "attempts": int(job.get("attempts") or 0),
            "not_before": float(job.get("not_before") or 0),
            "failure": str(job.get("failure") or ""),
        }
        if kind == "rename":
            rename_active.append(entry)
        else:
            dispatch_active.append(entry)

rename_active.sort(key=lambda x: (0 if x["state"] == "running" else 1 if x["state"] == "pending" else 2, -x["priority"]))
dispatch_active.sort(key=lambda x: (0 if x["state"] == "running" else 1 if x["state"] == "pending" else 2, -x["priority"]))

active_total = len(rename_active) + len(dispatch_active)

# 3) Quota state
qstate = read_json(os.path.join(state_dir, "gemini-quota-state.json")) or {}
quota_locked = False
quota_rem_min = 0
quota_reason = ""
if qstate.get("exhausted"):
    exp = float(qstate.get("expires_at") or qstate.get("cooldown_until") or 0)
    if exp > now:
        quota_locked = True
        quota_rem_min = max(1, int((exp - now) / 60))
        quota_reason = clean(qstate.get("reason") or "Task 限额冷却中", 42)

# 4) Open tracked tasks
ledger = read_json(os.path.join(state_dir, "gemini-dispatched-tasks.json")) or {}
open_tasks = [t for t in (ledger.get("tasks") or []) if isinstance(t, dict) and not t.get("closed")]

print(f"META|{active_total}|{guard_active}")

# Rename Queue section
if rename_active:
    print(f"LINE|待改名会话队列（Rename Queue: {len(rename_active)}） | size=12 color=cyan")
    for item in rename_active[:8]:
        color = "orange" if item["state"] == "review" else ("cyan" if item["state"] == "running" else "white")
        extra = f" · 重试{item['attempts']}" if item["attempts"] > 0 else ""
        print(f"LINE|--[{item['state_zh']}] {clean(item['title'], 50)}{extra} | size=11 color={color}")
    if len(rename_active) > 8:
        print(f"LINE|--… 其余 {len(rename_active) - 8} 条 | size=11 color=gray")
else:
    print("LINE|待改名会话队列（Rename Queue: 0） | size=11 color=gray")

# Dispatch Queue section
if dispatch_active:
    qtag = f" · 限额冷却 {quota_rem_min}m" if quota_locked else ""
    qcol = "orange" if quota_locked else "yellow"
    print(f"LINE|待派发任务队列（Dispatch Queue: {len(dispatch_active)}{qtag}） | size=12 color={qcol}")
    if quota_locked and quota_reason:
        print(f"LINE|--配额状态：{quota_reason}（改名队列不受影响） | size=11 color=orange")
    for item in dispatch_active[:8]:
        color = "red" if item["state"] == "review" else ("green" if item["state"] == "running" else "white")
        suffix = ""
        if item["not_before"] > now:
            suffix = f" · 退避{max(1, int(item['not_before'] - now))}s"
        elif item["attempts"] > 0:
            suffix = f" · 重试{item['attempts']}"
        print(f"LINE|--[{item['state_zh']}] {clean(item['title'], 50)}{suffix} | size=11 color={color}")
    if len(dispatch_active) > 8:
        print(f"LINE|--… 其余 {len(dispatch_active) - 8} 条 | size=11 color=gray")
else:
    if quota_locked:
        print(f"LINE|待派发任务队列（Dispatch Queue: 0 · 限额冷却 {quota_rem_min}m） | size=11 color=orange")
    else:
        print("LINE|待派发任务队列（Dispatch Queue: 0） | size=11 color=gray")

# Tracked Tasks section
if open_tasks:
    print(f"LINE|运行中追踪任务（Tracked Tasks: {len(open_tasks)}） | size=12 color=green")
    for t in open_tasks[:8]:
        title = clean(t.get("title") or t.get("id") or "", 48)
        st = clean(t.get("status") or "进行中", 10)
        ui = str(t.get("last_ui_state") or "")
        ui_tag = f" · {ui}" if ui and ui != "idle" else ""
        print(f"LINE|--[{st}] {title}{ui_tag} | size=11")
    if len(open_tasks) > 8:
        print(f"LINE|--… 其余 {len(open_tasks) - 8} 条 | size=11 color=gray")
else:
    print("LINE|运行中追踪任务（Tracked Tasks: 0） | size=11 color=gray")

if counts["failed"] > 0 or counts["done"] > 0:
    print(f"LINE|队列累计：已完成 {counts['done']} · 失败/取消 {counts['failed']} | size=10 color=gray")
PY
)
    META_LINE=$(printf '%s\n' "$PY_OUT" | /usr/bin/grep '^META|' | /usr/bin/head -n 1)
    if [ -n "$META_LINE" ]; then
        QUEUE_ACTIVE_COUNT=$(printf '%s' "$META_LINE" | /usr/bin/cut -d'|' -f2)
        GUARD_ACTIVE_COUNT=$(printf '%s' "$META_LINE" | /usr/bin/cut -d'|' -f3)
    fi
    QUEUE_MENU_LINES=$(printf '%s\n' "$PY_OUT" | /usr/bin/grep '^LINE|' | /usr/bin/sed 's/^LINE|//')
fi

case "$QUEUE_ACTIVE_COUNT" in
    ''|*[!0-9]*) QUEUE_ACTIVE_COUNT=0 ;;
esac
case "$GUARD_ACTIVE_COUNT" in
    ''|*[!0-9]*) GUARD_ACTIVE_COUNT=0 ;;
esac

QUEUE_BADGE=""
if [ "$QUEUE_ACTIVE_COUNT" -gt 0 ] 2>/dev/null; then
    QUEUE_BADGE=" · 队列 $QUEUE_ACTIVE_COUNT"
fi

AUTO_BADGE=""
if [ "$AUTO_PAUSED" = 1 ]; then
    AUTO_BADGE=" · Auto关"
fi

if [ "$RUNNING" = 0 ]; then
    printf '自动允许 离线%s | sfimage=hand.raised.fill color=red\n' "$QUEUE_BADGE"
elif [ "$PAUSED" = 1 ]; then
    printf '自动允许 暂停%s | sfimage=hand.raised.fill color=orange\n' "$QUEUE_BADGE"
elif [ "$WAITING" = 1 ]; then
    printf '自动允许 未授权%s | sfimage=exclamationmark.triangle.fill color=red\n' "$QUEUE_BADGE"
else
    printf '自动允许 %s%s%s | sfimage=hand.raised.fill color=green\n' "$COUNT" "$AUTO_BADGE" "$QUEUE_BADGE"
fi

printf -- '---\n'
if [ "$RUNNING" = 0 ]; then
    printf '服务未运行 | size=11 color=red\n'
elif [ "$PAUSED" = 1 ]; then
    if [ "$GUARD_ACTIVE_COUNT" -gt 0 ] 2>/dev/null; then
        printf '已暂停：派发任务进行中（%s 个） | size=11 color=orange\n' "$GUARD_ACTIVE_COUNT"
    else
        printf '已暂停：STOP 文件存在 | size=11 color=orange\n'
    fi
elif [ "$WAITING" = 1 ]; then
    printf '等待辅助功能授权（正在自动重试） | size=11 color=red\n'
else
    printf '运行中：自动点击 Gemini.app 的「允许」 | size=11 color=green\n'
fi
if [ "$AUTO_PAUSED" = 1 ]; then
    printf '[Auto] 自动发继续：已暂停（仅停发 [Auto] 继续） | size=11 color=orange\n'
else
    printf '[Auto] 自动发继续：开启中（今日 %s 次） | size=11 color=green\n' "$AUTO_CONTINUE_COUNT"
fi
printf '今日已自动点 %s 次 | size=11\n' "$COUNT"
printf '今日已自动续命 %s 次 | size=11\n' "$CONTINUE_COUNT"
printf '今日远程重连上线 %s 次 | size=11\n' "$RECONNECT_COUNT"
if [ "$RESTART_GEMINI_COUNT" -gt 0 ] 2>/dev/null; then
    printf '今日远程重启 Gemini %s 次 | size=11\n' "$RESTART_GEMINI_COUNT"
fi
if [ "$LIMITED" = 1 ]; then
    printf '额度限额中：恢复后将自动续命 [进行中] 会话 | size=11 color=orange\n'
fi
if [ "$LIMIT_RESUME_COUNT" -gt 0 ] 2>/dev/null; then
    printf '今日限额恢复续命 %s 次 | size=11\n' "$LIMIT_RESUME_COUNT"
fi

if [ -n "$QUEUE_MENU_LINES" ]; then
    printf -- '---\n'
    printf '%s\n' "$QUEUE_MENU_LINES"
fi

printf -- '---\n'
printf '立即唤醒队列（清除限额并排空） | bash="%s" param1=wake-queue terminal=false refresh=true\n' "$SELF"
printf '查看派发队列日志 | bash="%s" param1=queue-log terminal=false refresh=false\n' "$SELF"
printf -- '---\n'
CRASH_RAW_COUNT=$(/usr/bin/find /tmp/ios-crash-bridge/latest/raw -maxdepth 1 -name '*.ips' 2>/dev/null | /usr/bin/wc -l | /usr/bin/tr -d ' ')
[ -n "$CRASH_RAW_COUNT" ] || CRASH_RAW_COUNT=0
printf 'iOS 真机崩溃桥接（原始 .ips: %s） | size=12 color=cyan\n' "$CRASH_RAW_COUNT"
printf -- '--立即拉取 iPhone 崩溃日志 | bash="%s" param1=ios-crash-pull terminal=false refresh=true\n' "$SELF"
printf -- '--打开最新崩溃摘要 (summary.md) | bash="%s" param1=ios-crash-summary terminal=false refresh=false\n' "$SELF"
printf -- '--查看崩溃桥接日志 | bash="%s" param1=ios-crash-log terminal=false refresh=false\n' "$SELF"
printf -- '---\n'
if [ "$WAITING" = 1 ]; then
    printf '打开辅助功能设置 | bash="%s" param1=accessibility terminal=false refresh=false\n' "$SELF"
fi
if [ "$AUTO_PAUSED" = 1 ]; then
    printf '开启 [Auto] 自动发继续 | bash="%s" param1=toggle-auto terminal=false refresh=true\n' "$SELF"
else
    printf '暂停 [Auto] 自动发继续 | bash="%s" param1=toggle-auto terminal=false refresh=true\n' "$SELF"
fi
if [ "$PAUSED" = 1 ]; then
    printf '恢复监控 | bash="%s" param1=toggle terminal=false refresh=true\n' "$SELF"
else
    printf '暂停监控 | bash="%s" param1=toggle terminal=false refresh=true\n' "$SELF"
fi
printf '重启 Gemini 客户端 | bash="%s" param1=restart-gemini terminal=false refresh=true\n' "$SELF"
printf '重启服务 | bash="%s" param1=restart terminal=false refresh=true\n' "$SELF"
printf '查看日志 | bash="%s" param1=log terminal=false refresh=true\n' "$SELF"
printf -- '---\n'
printf '后端：%s | size=11 color=gray\n' "$BIN"
