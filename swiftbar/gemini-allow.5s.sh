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
NORELAY_FILE="$HOME/.gemini-allow.NORELAY"
RELAY_PAUSE_FILE="$HOME/tasks/endless_relay/PAUSE"
AUTO_STOP="$HOME/.gemini-allow.NOAUTO"
IGNORE_QUOTA_FILE="$HOME/.gemini-allow.IGNORE_QUOTA"
CONF="$HOME/.gemini-allow.conf"
LOG="$HOME/Library/Logs/gemini-allow.log"
QUEUE_LOG="$HOME/Library/Logs/gemini-dispatch-queue.log"
CRASH_LOG="$HOME/Library/Logs/ios-crash-bridge.log"
CRASH_SUMMARY="/tmp/ios-crash-bridge/latest/summary.md"
BIN="$HOME/.local/bin/gemini-allow"
QUEUE_BIN="$HOME/.local/bin/gemini-dispatch-queue"
CRASH_BIN="$HOME/.local/bin/ios-crash-bridge"
LABEL="local.gemini-allow"
QUEUE_LABEL="local.gemini-dispatch-queue"

if [ -d "$HOME/.local/state/gemini-dispatch" ]; then
    STATE_DIR="$HOME/.local/state/gemini-dispatch"
else
    STATE_DIR="$HOME/.gemini/state"
fi

case "$0" in
    /*) SELF="$0" ;;
    *)  SELF="$PWD/$0" ;;
esac

kick_queue_drain() {
    UID_NUM="$(/usr/bin/id -u)"
    QUEUE_PLIST="$HOME/Library/LaunchAgents/$QUEUE_LABEL.plist"
    if ! /bin/launchctl print "gui/$UID_NUM/$QUEUE_LABEL" >/dev/null 2>&1 && [ -f "$QUEUE_PLIST" ]; then
        /bin/launchctl bootstrap "gui/$UID_NUM" "$QUEUE_PLIST" >/dev/null 2>&1 || true
    fi
    if /bin/launchctl print "gui/$UID_NUM/$QUEUE_LABEL" >/dev/null 2>&1; then
        /bin/launchctl enable "gui/$UID_NUM/$QUEUE_LABEL" >/dev/null 2>&1 || true
        if /bin/launchctl kickstart "gui/$UID_NUM/$QUEUE_LABEL" >/dev/null 2>&1; then
            return 0
        fi
    fi
    if [ -x "$QUEUE_BIN" ]; then
        (GEMINI_DISPATCH_STATE_DIR="$STATE_DIR" "$QUEUE_BIN" drain --min-idle 0 >/dev/null 2>&1 &)
    fi
}

case "$1" in
    toggle)
        if [ -f "$STOP" ]; then
            /bin/rm -f "$STOP"
        else
            /usr/bin/touch "$STOP"
        fi
        exit 0
        ;;
    toggle-relay|toggle-auto)
        if [ -x "$BIN" ]; then
            "$BIN" --toggle-relay >/dev/null 2>&1 || {
                if [ -f "$NORELAY_FILE" ] || [ -f "$RELAY_PAUSE_FILE" ] || [ -f "$AUTO_STOP" ]; then
                    /bin/rm -f "$NORELAY_FILE" "$RELAY_PAUSE_FILE" "$AUTO_STOP"
                else
                    /usr/bin/touch "$NORELAY_FILE"
                fi
            }
        else
            if [ -f "$NORELAY_FILE" ] || [ -f "$RELAY_PAUSE_FILE" ] || [ -f "$AUTO_STOP" ]; then
                /bin/rm -f "$NORELAY_FILE" "$RELAY_PAUSE_FILE" "$AUTO_STOP"
            else
                /usr/bin/touch "$NORELAY_FILE"
            fi
        fi
        exit 0
        ;;
    toggle-quota)
        if [ -x "$BIN" ]; then
            "$BIN" --toggle-ignore-quota >/dev/null 2>&1 || "$BIN" quota toggle >/dev/null 2>&1 || {
                if [ -f "$IGNORE_QUOTA_FILE" ]; then
                    /bin/rm -f "$IGNORE_QUOTA_FILE"
                else
                    /usr/bin/touch "$IGNORE_QUOTA_FILE"
                fi
            }
        else
            if [ -f "$IGNORE_QUOTA_FILE" ]; then
                /bin/rm -f "$IGNORE_QUOTA_FILE"
            else
                /usr/bin/touch "$IGNORE_QUOTA_FILE"
            fi
        fi
        exit 0
        ;;
    set-max-open)
        if [ -x "$QUEUE_BIN" ] && [ -n "$2" ]; then
            GEMINI_DISPATCH_STATE_DIR="$STATE_DIR" "$QUEUE_BIN" config --max-open "$2" >/dev/null 2>&1 || true
        fi
        exit 0
        ;;
    restart)
        UID_NUM="$(/usr/bin/id -u)"
        PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
        if /bin/launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1; then
            /bin/launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
            i=0
            while [ "$i" -lt 25 ]; do
                /bin/launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || break
                /bin/sleep 0.2
                i=$((i + 1))
            done
        fi
        /bin/launchctl enable "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
        if [ -f "$PLIST" ]; then
            BOOTSTRAPPED=0
            i=0
            while [ "$i" -lt 5 ]; do
                if /bin/launchctl bootstrap "gui/$UID_NUM" "$PLIST" >/dev/null 2>&1; then
                    BOOTSTRAPPED=1
                    break
                fi
                if /bin/launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1; then
                    BOOTSTRAPPED=1
                    break
                fi
                /bin/sleep 0.4
                i=$((i + 1))
            done
            if [ "$BOOTSTRAPPED" = 1 ]; then
                i=0
                while [ "$i" -lt 10 ]; do
                    /usr/bin/pgrep -x gemini-allow >/dev/null 2>&1 && break
                    /bin/sleep 0.2
                    i=$((i + 1))
                done
                if ! /usr/bin/pgrep -x gemini-allow >/dev/null 2>&1; then
                    /bin/launchctl kickstart "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
                fi
            fi
        else
            /bin/launchctl kickstart -k "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
        fi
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
        fi
        kick_queue_drain
        exit 0
        ;;
    mgmt-relay)
        if [ -x "$QUEUE_BIN" ] && [ -n "$2" ]; then
            if [ -n "$3" ]; then
                GEMINI_DISPATCH_STATE_DIR="$STATE_DIR" "$QUEUE_BIN" mgmt-relay trigger --conv-id "$2" --title "$3" --source swiftbar >/dev/null 2>&1 || true
            else
                GEMINI_DISPATCH_STATE_DIR="$STATE_DIR" "$QUEUE_BIN" mgmt-relay trigger --conv-id "$2" --source swiftbar >/dev/null 2>&1 || true
            fi
            kick_queue_drain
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
RELAY_FILE_PAUSED=0
RELAY_PAUSE_HINT=""
if [ -f "$NORELAY_FILE" ]; then
    RELAY_FILE_PAUSED=1
    RELAY_PAUSE_HINT="~/.gemini-allow.NORELAY"
fi
if [ -f "$RELAY_PAUSE_FILE" ]; then
    RELAY_FILE_PAUSED=1
    RELAY_PAUSE_HINT="${RELAY_PAUSE_HINT:+$RELAY_PAUSE_HINT, }~/tasks/endless_relay/PAUSE"
fi
if [ -f "$AUTO_STOP" ]; then
    RELAY_FILE_PAUSED=1
    RELAY_PAUSE_HINT="${RELAY_PAUSE_HINT:+$RELAY_PAUSE_HINT, }~/.gemini-allow.NOAUTO"
fi
AUTO_CONF_DISABLED=0
if [ -f "$CONF" ]; then
    AUTO_CONF_VAL=$(/usr/bin/grep -E '^[[:space:]]*AUTO_TAG_CONTINUE_ENABLED[[:space:]]*=' "$CONF" 2>/dev/null | /usr/bin/tail -1 | /usr/bin/sed 's/^[^=]*=//' | /usr/bin/tr -d ' \t\r"' | /usr/bin/tr '[:upper:]' '[:lower:]')
    case "$AUTO_CONF_VAL" in
        0|false|no|off) AUTO_CONF_DISABLED=1 ;;
    esac
fi
RELAY_PAUSED=0
if [ "$RELAY_FILE_PAUSED" = 1 ] || [ "$AUTO_CONF_DISABLED" = 1 ]; then
    RELAY_PAUSED=1
    [ "$AUTO_CONF_DISABLED" = 1 ] && RELAY_PAUSE_HINT="${RELAY_PAUSE_HINT:+$RELAY_PAUSE_HINT, }AUTO_TAG_CONTINUE_ENABLED=0"
fi

TODAY=$(/bin/date -u +%Y-%m-%d)
WAITING=0
COUNT=0
CONTINUE_COUNT=0
AUTO_CONTINUE_COUNT=0
RECONNECT_COUNT=0
RESTART_GEMINI_COUNT=0
LIMIT_RESUME_COUNT=0
LIMITED=0
MAX_OPEN=7
IGNORE_QUOTA=0

# 一次性流式扫描日志，并读取派发/改名/删除队列、配额配置与追踪台账
QUEUE_ACTIVE_COUNT=0
GUARD_ACTIVE_COUNT=0
QUEUE_MENU_LINES=""
if command -v python3 >/dev/null 2>&1; then
    PY_OUT=$(python3 - "$STATE_DIR" "$LOG" "$TODAY" "$IGNORE_QUOTA_FILE" "$CONF" <<'PY' 2>/dev/null || true
import json, os, re, sys, time

state_dir, log_path, today, ignore_quota_file, conf_path = sys.argv[1:6]
qroot = os.path.join(state_dir, "dispatch-queue")
now = time.time()

waiting = 0
count = 0
continue_count = 0
auto_continue_count = 0
reconnect_count = 0
restart_gemini_count = 0
limit_resume_count = 0
limited = 0

state_re = re.compile(r" (START|WAIT|PAUSED|RESUME|HEARTBEAT|PRESS|FLAG|CONTINUE)")
limit_re = re.compile(r" (?:LIMIT_PAUSE 检测到限额|LIMIT (?:检测到限额|限额已解除|限额已恢复))")

if log_path and os.path.isfile(log_path):
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if state_re.search(line):
                    waiting = 1 if " WAIT " in line else 0
                if limit_re.search(line):
                    limited = 0 if ("限额已解除" in line or "限额已恢复" in line) else 1
                if line.startswith(today):
                    if "PRESS" in line:
                        count += 1
                    if "CONTINUE[" in line:
                        continue_count += 1
                    if "AUTO_CONTINUE " in line:
                        auto_continue_count += 1
                    if "RECONNECT[" in line:
                        reconnect_count += 1
                    if "RESTART_GEMINI[" in line:
                        restart_gemini_count += 1
                    if "LIMIT_RESUME " in line:
                        limit_resume_count += 1
    except Exception:
        pass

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

# 0) Queue config & Hydrogen ignore_quota
qcfg = read_json(os.path.join(state_dir, "queue-config.json")) or {}
try:
    max_open = int(qcfg.get("max_open") or 7)
    if max_open < 1:
        max_open = 7
except Exception:
    max_open = 7

ignore_quota = None
if isinstance(qcfg.get("ignore_quota"), bool):
    ignore_quota = qcfg.get("ignore_quota")
elif ignore_quota_file and os.path.isfile(ignore_quota_file):
    ignore_quota = True
elif conf_path and os.path.isfile(conf_path):
    try:
        with open(conf_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r"^\s*IGNORE_QUOTA\s*=\s*(.+)$", line)
                if m:
                    val = m.group(1).strip().strip('"').strip("'").lower()
                    if val in ("1", "true", "yes", "on"):
                        ignore_quota = True
                    elif val in ("0", "false", "no", "off"):
                        ignore_quota = False
    except Exception:
        pass
ignore_quota_flag = 1 if ignore_quota else 0

# 1) Guard active count
guard_active = 0
gdata = read_json(os.path.join(state_dir, "gemini-dispatch-queue.json")) or {}
if gdata.get("paused_by_guard"):
    guard_active = sum(
        1 for t in (gdata.get("tasks") or [])
        if isinstance(t, dict) and float(t.get("expires_at", 0) or 0) > now
    )

# 2) Queue jobs by kind & state (use os.scandir for counting done/failed)
rename_active = []
delete_active = []
dispatch_active = []
counts = {"pending": 0, "running": 0, "review": 0, "failed": 0, "done": 0}
state_labels = {"running": "执行中", "pending": "排队", "review": "待核验"}

for st in ("running", "pending", "review", "failed", "done"):
    dpath = os.path.join(qroot, st)
    if not os.path.isdir(dpath):
        continue
    if st in ("done", "failed"):
        try:
            with os.scandir(dpath) as it:
                counts[st] = sum(1 for e in it if e.name.startswith("q_") and e.name.endswith(".json") and e.is_file())
        except Exception:
            pass
        continue
    try:
        with os.scandir(dpath) as it:
            files = sorted(e.path for e in it if e.name.startswith("q_") and e.name.endswith(".json") and e.is_file())
    except Exception:
        files = []
    counts[st] = len(files)
    for fp in files:
        job = read_json(fp)
        if not job:
            continue
        raw_kind = str(job.get("kind") or "").lower()
        kind = raw_kind if raw_kind in ("rename", "delete") else "dispatch"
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
        elif kind == "delete":
            delete_active.append(entry)
        else:
            dispatch_active.append(entry)

for lst in (rename_active, delete_active, dispatch_active):
    lst.sort(key=lambda x: (0 if x["state"] == "running" else 1 if x["state"] == "pending" else 2, -x["priority"]))

active_total = len(rename_active) + len(delete_active) + len(dispatch_active)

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

print(f"STATS|{waiting}|{count}|{continue_count}|{auto_continue_count}|{reconnect_count}|{restart_gemini_count}|{limit_resume_count}|{limited}|{max_open}|{ignore_quota_flag}")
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

# Delete Queue section
if delete_active:
    print(f"LINE|待删除会话队列（Delete Queue: {len(delete_active)}） | size=12 color=orange")
    for item in delete_active[:8]:
        color = "red" if item["state"] == "review" else ("orange" if item["state"] == "running" else "white")
        extra = f" · 重试{item['attempts']}" if item["attempts"] > 0 else ""
        print(f"LINE|--[{item['state_zh']}] {clean(item['title'], 50)}{extra} | size=11 color={color}")
    if len(delete_active) > 8:
        print(f"LINE|--… 其余 {len(delete_active) - 8} 条 | size=11 color=gray")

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
    print(f"LINE|运行中追踪任务（Tracked Tasks: {len(open_tasks)} / {max_open}） | size=12 color=green")
    for t in open_tasks[:8]:
        title = clean(t.get("title") or t.get("id") or "", 48)
        st = clean(t.get("status") or "进行中", 10)
        ui = str(t.get("last_ui_state") or "")
        ui_tag = f" · {ui}" if ui and ui != "idle" else ""
        print(f"LINE|--[{st}] {title}{ui_tag} | size=11")
    if len(open_tasks) > 8:
        print(f"LINE|--… 其余 {len(open_tasks) - 8} 条 | size=11 color=gray")
else:
    print(f"LINE|运行中追踪任务（Tracked Tasks: 0 / {max_open}） | size=11 color=gray")

if counts["failed"] > 0 or counts["done"] > 0:
    print(f"LINE|队列累计：已完成 {counts['done']} · 失败/取消 {counts['failed']} | size=10 color=gray")

# 5) [管理] 一键 Relay 列表（零 UI，基于 mgmt-sessions.json + ChatInfo2.store 只读统计）
import sqlite3
mgmt_snap = read_json(os.path.join(state_dir, "mgmt-sessions.json")) or {}
mgmt_raw = [x for x in (mgmt_snap.get("sessions") or []) if isinstance(x, dict) and str(x.get("title") or "").startswith("[管理]")]
db_stats = {}
caches_root = os.path.expanduser("~/Library/Caches/com.google.GeminiMacOS")
if os.path.isdir(caches_root) and mgmt_raw:
    store_files = []
    for root_dir, _, fnames in os.walk(caches_root):
        if "ChatInfo2.store" in fnames:
            fp = os.path.join(root_dir, "ChatInfo2.store")
            try:
                store_files.append((os.path.getmtime(fp), fp))
            except OSError:
                pass
    store_files.sort(reverse=True)
    for _, dbp in store_files[:4]:
        try:
            conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=0.3)
            cur = conn.cursor()
            cols = {r[1] for r in cur.execute("PRAGMA table_info(ZCHATMESSAGESTOREDMODEL)")}
            bexpr = "COALESCE(SUM(ZBYTESIZE), 0)" if "ZBYTESIZE" in cols else "0"
            for r_id, u_id, cnt, midx, bsum in cur.execute(
                f"SELECT c.ZROBINCONVERSATIONID, c.ZCHATUUID, COUNT(m.Z_PK), COALESCE(MAX(m.ZMESSAGEINDEX), 0), {bexpr} "
                "FROM ZCHATINFOSTOREDMODEL c LEFT JOIN ZCHATMESSAGESTOREDMODEL m ON c.ZCHATUUID = m.ZCHATUUID "
                "GROUP BY c.ZCHATUUID, c.ZROBINCONVERSATIONID"
            ):
                ent = (int(cnt or 0), int(midx or 0), int(bsum or 0))
                for k in (str(r_id or "").strip(), str(u_id or "").strip()):
                    if k and (k not in db_stats or ent[0] > db_stats[k][0]):
                        db_stats[k] = ent
            conn.close()
        except Exception:
            pass

active_relay_cids = set()
active_relay_titles = set()
for grp in (rename_active, dispatch_active):
    for item in grp:
        t_str = str(item.get("title") or "")
        if "mgmt-relay" in t_str or t_str.startswith("[管理]"):
            active_relay_titles.add(t_str)
for st_dir in ("running", "pending"):
    sdp = os.path.join(qroot, st_dir)
    if os.path.isdir(sdp):
        try:
            for e in os.scandir(sdp):
                if e.name.startswith("q_") and e.name.endswith(".json"):
                    jb = read_json(e.path) or {}
                    if jb.get("mgmt_relay_slug"):
                        if jb.get("conversation_id"):
                            active_relay_cids.add(str(jb["conversation_id"]))
                        if jb.get("match_title"):
                            active_relay_titles.add(str(jb["match_title"]))
                        if jb.get("title"):
                            active_relay_titles.add(str(jb["title"]))
        except Exception:
            pass

mgmt_states_by_title = {}
try:
    mgmt_relay_root = os.path.join(os.path.expanduser("~"), "tasks", "mgmt_relay")
    if os.path.isdir(mgmt_relay_root):
        for ent in os.scandir(mgmt_relay_root):
            if ent.is_dir():
                st_obj = read_json(os.path.join(ent.path, "state.json")) or {}
                st_title = str(st_obj.get("title") or "").strip()
                if st_title:
                    mgmt_states_by_title[st_title] = st_obj
except Exception:
    pass

mgmt_items = []
for s in mgmt_raw:
    cid = str(s.get("conversation_id") or "").strip().replace("sidebar.conversation.", "", 1)
    title = str(s.get("title") or "").strip()
    if not cid or not title:
        continue
    cnt, midx, bsum = db_stats.get(cid, (0, int(s.get("max_idx") or 0), 0))
    eff_cnt = cnt if cnt > 0 else midx
    if eff_cnt >= 150 or bsum >= 2_500_000:
        sev, icon = "red", "🔴"
    elif eff_cnt >= 60 or bsum >= 800_000:
        sev, icon = "orange", "🟡"
    else:
        sev, icon = "green", "🟢"
    st_meta = mgmt_states_by_title.get(title) or {}
    sched_cnt = int(st_meta.get("schedules_count") or 0)
    sched_migrated = bool(st_meta.get("schedules_migrated", True))
    sched_pending = sched_cnt > 0 and (not sched_migrated)
    if sched_pending and sev == "green":
        sev, icon = "orange", "🟡"
    busy_flag = (cid in active_relay_cids) or (title in active_relay_titles)
    mgmt_items.append((sev == "red", eff_cnt, bsum, cid, title, sev, icon, busy_flag, sched_cnt if sched_pending else 0))

mgmt_items.sort(key=lambda x: (-x[1], -x[2], x[4]))
if mgmt_items:
    long_cnt = sum(1 for x in mgmt_items if x[5] in ("red", "orange"))
    hdr_col = "red" if any(x[5] == "red" for x in mgmt_items) else ("orange" if long_cnt > 0 else "cyan")
    hdr_hint = f" · 偏长 {long_cnt}" if long_cnt > 0 else ""
    print(f"MGMT|🔄 [管理] 一键接力（{len(mgmt_items)} 个{hdr_hint}） | size=12 color={hdr_col}")
    for _, eff_cnt, bsum, cid, title, sev, icon, busy_flag, sched_pend_cnt in mgmt_items[:12]:
        mb_str = f" · {bsum / 1_000_000:.1f}MB" if bsum >= 100_000 else ""
        sched_str = f" · ⏳定时待迁移({sched_pend_cnt})" if sched_pend_cnt > 0 else ""
        safe_title = title.replace('"', "").replace("|", "｜").replace("\n", " ").strip()
        disp_title = clean(title.replace("[管理]", "").strip(), 26)
        if busy_flag:
            print(f"MGMT|--⏳ {disp_title}（接力进行中…） | size=11 color=orange")
        else:
            print(f'MGMT|--{icon} {disp_title}（{eff_cnt}条{mb_str}{sched_str}）→ 点此接力 | size=11 color={sev} bash="__SELF__" param1=mgmt-relay param2={cid} param3="{safe_title}" terminal=false refresh=true')
else:
    print("MGMT|🔄 [管理] 一键接力（等待守护扫描会话…） | size=11 color=gray")
PY
)
    STATS_LINE=$(printf '%s\n' "$PY_OUT" | /usr/bin/grep '^STATS|' | /usr/bin/head -n 1)
    if [ -n "$STATS_LINE" ]; then
        IFS='|' read -r _ST WAITING COUNT CONTINUE_COUNT AUTO_CONTINUE_COUNT RECONNECT_COUNT RESTART_GEMINI_COUNT LIMIT_RESUME_COUNT LIMITED MAX_OPEN IGNORE_QUOTA <<EOF
$STATS_LINE
EOF
    fi
    META_LINE=$(printf '%s\n' "$PY_OUT" | /usr/bin/grep '^META|' | /usr/bin/head -n 1)
    if [ -n "$META_LINE" ]; then
        QUEUE_ACTIVE_COUNT=$(printf '%s' "$META_LINE" | /usr/bin/cut -d'|' -f2)
        GUARD_ACTIVE_COUNT=$(printf '%s' "$META_LINE" | /usr/bin/cut -d'|' -f3)
    fi
    QUEUE_MENU_LINES=$(printf '%s\n' "$PY_OUT" | /usr/bin/grep '^LINE|' | /usr/bin/sed 's/^LINE|//')
    MGMT_MENU_LINES=$(printf '%s\n' "$PY_OUT" | /usr/bin/grep '^MGMT|' | /usr/bin/sed 's/^MGMT|//')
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

RELAY_BADGE=""
if [ "$RELAY_PAUSED" = 1 ]; then
    RELAY_BADGE=" · Relay关"
fi

if [ "$RUNNING" = 0 ]; then
    printf '自动允许 离线%s | sfimage=hand.raised.fill color=red\n' "$QUEUE_BADGE"
elif [ "$PAUSED" = 1 ]; then
    printf '自动允许 暂停%s | sfimage=hand.raised.fill color=orange\n' "$QUEUE_BADGE"
elif [ "$WAITING" = 1 ]; then
    printf '自动允许 未授权%s | sfimage=exclamationmark.triangle.fill color=red\n' "$QUEUE_BADGE"
else
    printf '自动允许 %s%s%s | sfimage=hand.raised.fill color=green\n' "$COUNT" "$RELAY_BADGE" "$QUEUE_BADGE"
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
if [ "$RELAY_PAUSED" = 1 ]; then
    printf 'Relay 自动接力：已暂停（%s） | size=11 color=orange\n' "${RELAY_PAUSE_HINT:-已关闭}"
else
    printf 'Relay 自动接力：开启中（今日 %s 次） | size=11 color=green\n' "$AUTO_CONTINUE_COUNT"
fi
if [ "$IGNORE_QUOTA" = 1 ]; then
    printf 'Hydrogen 忽略限额: ON | size=11 color=orange\n'
else
    printf 'Hydrogen 忽略限额: OFF | size=11 color=gray\n'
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
if [ -n "$MGMT_MENU_LINES" ]; then
    printf -- '---\n'
    printf '%s\n' "$MGMT_MENU_LINES" | /usr/bin/sed "s|__SELF__|$SELF|g"
fi

printf -- '---\n'
printf '立即唤醒队列（清除限额并排空） | bash="%s" param1=wake-queue terminal=false refresh=true\n' "$SELF"
printf '设置并发上限 (当前 max_open: %s) | size=12\n' "$MAX_OPEN"
for preset in 4 7 10 12 16; do
    if [ "$MAX_OPEN" = "$preset" ]; then
        printf -- '--✓ max_open = %s | bash="%s" param1=set-max-open param2=%s terminal=false refresh=true\n' "$preset" "$SELF" "$preset"
    else
        printf -- '--max_open = %s | bash="%s" param1=set-max-open param2=%s terminal=false refresh=true\n' "$preset" "$SELF" "$preset"
    fi
done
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
if [ "$RELAY_PAUSED" = 1 ]; then
    printf '开启 Relay 自动接力 | bash="%s" param1=toggle-relay terminal=false refresh=true\n' "$SELF"
else
    printf '暂停 Relay 自动接力 | bash="%s" param1=toggle-relay terminal=false refresh=true\n' "$SELF"
fi
if [ "$IGNORE_QUOTA" = 1 ]; then
    printf '关闭 Hydrogen 忽略限额 | bash="%s" param1=toggle-quota terminal=false refresh=true\n' "$SELF"
else
    printf '开启 Hydrogen 忽略限额 | bash="%s" param1=toggle-quota terminal=false refresh=true\n' "$SELF"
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
