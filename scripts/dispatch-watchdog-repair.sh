#!/usr/bin/env bash
set -euo pipefail

# gemini-dispatch-watchdog-repair:
# Invoked automatically by gemini-allow's DispatchQueueWatchdog when pending dispatch
# jobs remain stalled for >= 10 minutes (DISPATCH_WATCHDOG_ESCALATE_SEC) while quota is
# available and slots are not full.
#
# Phase 1 (deterministic, zero-token):
#   1. Prune stale guard locks & expired guard-yield cooldown
#   2. Reconcile zombie open tracker slots (zero-UI)
#   3. Verify local.gemini-dispatch-queue LaunchAgent is loaded
#   4. Attempt an immediate `gemini-dispatch-queue drain --min-idle 0`
#
# Phase 2 (optional AI self-repair if Phase 1 still could not unblock a single job):
#   Enabled by default when `~/.local/bin/agy` exists (disable via
#   GEMINI_WATCHDOG_ALLOW_AGY_REPAIR=0), rate-limited to once per 30 minutes via stamp file.

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"
REAL_HOME="${REAL_HOME:-$HOME}"
STATE_DIR="${GEMINI_DISPATCH_STATE_DIR:-$REAL_HOME/.local/state/gemini-dispatch}"
LOCAL_BIN="$REAL_HOME/.local/bin"
export PATH="$LOCAL_BIN:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

LOG_FILE="$STATE_DIR/watchdog-repair.log"
LOCK_FILE="$STATE_DIR/watchdog-repair.lock"
AGY_STAMP_FILE="$STATE_DIR/watchdog-repair-agy.last"
ALERT_FILE="${GEMINI_STALL_ALERT_FILE:-$STATE_DIR/dispatch-stall-alert.json}"
REPO_DIR="${GEMINI_ALLOW_REPO_DIR:-$REAL_HOME/gemini-allow}"

mkdir -p "$STATE_DIR"

ts() { date "+%Y-%m-%dT%H:%M:%S%z"; }
log() { printf '%s WATCHDOG_REPAIR %s\n' "$(ts)" "$*" >> "$LOG_FILE"; }

# Non-blocking single-instance lock via python flock
exec 9>"$LOCK_FILE"
if ! /usr/bin/python3 -c 'import fcntl,sys; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null; then
    log "skip: another repair instance is already running"
    exit 0
fi

log "start alert_file=$ALERT_FILE"

# 1) Prune stale guard locks & expired yield cooldown
if [ -x "$LOCAL_BIN/gemini-dispatch-guard" ]; then
    "$LOCAL_BIN/gemini-dispatch-guard" prune >> "$LOG_FILE" 2>&1 || true
fi
rm -f "$STATE_DIR/guard-yield.until"

# 2) Zero-UI tracker slot reconcile
if [ -x "$LOCAL_BIN/gemini-task-tracker" ]; then
    "$LOCAL_BIN/gemini-task-tracker" patrol --no-ui --auto-reconcile >> "$LOG_FILE" 2>&1 || true
fi

# 3) Ensure local.gemini-dispatch-queue LaunchAgent is loaded
UID_NUM="$(id -u)"
if ! launchctl print "gui/$UID_NUM/local.gemini-dispatch-queue" >/dev/null 2>&1; then
    PLIST="$REAL_HOME/Library/LaunchAgents/local.gemini-dispatch-queue.plist"
    if [ -f "$PLIST" ]; then
        log "launchd local.gemini-dispatch-queue not loaded; bootstrapping $PLIST"
        launchctl bootstrap "gui/$UID_NUM" "$PLIST" >> "$LOG_FILE" 2>&1 || true
    fi
fi

# 4) Ensure Gemini.app is running in background
if ! pgrep -x Gemini >/dev/null 2>&1; then
    log "Gemini.app not running; launching in background"
    /usr/bin/open -g -a Gemini || true
    sleep 3
fi

# 5) Try deterministic drain right now
DRAIN_OUT="$("$LOCAL_BIN/gemini-dispatch-queue" drain --min-idle 0 2>&1 || true)"
log "deterministic drain result: ${DRAIN_OUT:0:400}"

PROCESSED_OK="$(/usr/bin/python3 -c '
import json, sys
try:
    d = json.loads(sys.argv[1])
    proc = d.get("processed") or []
    blocked = d.get("blocked_by") or []
    ok = any(p.get("outcome") in ("dispatched", "renamed", "deleted") for p in proc)
    external_gate = any(("quota" in str(b) or "screen_locked" in str(b)) for b in blocked)
    if ok:
        print("dispatched")
    elif external_gate:
        print("external_gate")
    else:
        print("no")
except Exception:
    print("no")
' "$DRAIN_OUT" 2>/dev/null || echo "no")"

if [ "$PROCESSED_OK" = "dispatched" ]; then
    rm -f "$ALERT_FILE"
    log "resolved deterministically (dispatched); cleared alert and skipping agy repair"
    exit 0
fi

if [ "$PROCESSED_OK" = "external_gate" ]; then
    rm -f "$ALERT_FILE"
    log "gated by external OS/quota condition (quota or screen_locked with AX unreadable); cleared alert and skipping agy repair"
    exit 0
fi

# Phase 2: Cooldown-gated headless agy auto-repair (default ON, max once per 30m)
if [ "${GEMINI_WATCHDOG_ALLOW_AGY_REPAIR:-1}" != "1" ]; then
    log "agy repair disabled by GEMINI_WATCHDOG_ALLOW_AGY_REPAIR"
    exit 0
fi

if [ ! -x "$LOCAL_BIN/agy" ] || [ ! -d "$REPO_DIR" ]; then
    log "agy or repo missing (agy=$LOCAL_BIN/agy repo=$REPO_DIR); done"
    exit 0
fi

NOW_TS="$(date +%s)"
LAST_AGY_TS="$(cat "$AGY_STAMP_FILE" 2>/dev/null || echo 0)"
COOLDOWN_SEC="${GEMINI_WATCHDOG_AGY_COOLDOWN_SEC:-1800}"
if [ $((NOW_TS - LAST_AGY_TS)) -lt "$COOLDOWN_SEC" ]; then
    log "agy repair in cooldown ($((NOW_TS - LAST_AGY_TS))s < ${COOLDOWN_SEC}s)"
    exit 0
fi
printf '%s\n' "$NOW_TS" > "$AGY_STAMP_FILE"

PROMPT="gemini-allow 派发看门狗检测到派发队列持续停滞 >=10 分钟且未触达限额（告警文件: $ALERT_FILE）。请你在 $REPO_DIR 中只做精准排障与修复：1) 读取 $ALERT_FILE、~/.local/state/gemini-dispatch/dispatch-queue.log 尾部与 ~/.local/state/gemini-dispatch/failures/ 最新失败记录，定位根因；2) 若为配置/锁/进程/代码问题则直接修复，必要时运行 scripts/build.sh 与 scripts/install-dispatch.sh --sync-only 并重启服务；3) 触发一次 gemini-dispatch-queue drain --min-idle 0 验证队列恢复正常派发；4) 不要破坏已有运行中的 Gemini 会话或人工 STOP。最后简要输出根因与修复结果。"

log "invoking headless agy repair in $REPO_DIR"
(
    cd "$REPO_DIR"
    "$LOCAL_BIN/agy" -p "$PROMPT" --model "${GEMINI_WATCHDOG_AGY_MODEL:-gemini-4-carbon-low}" >> "$LOG_FILE" 2>&1 || true
)
log "agy repair finished"
