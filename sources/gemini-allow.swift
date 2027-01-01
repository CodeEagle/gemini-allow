import Cocoa
import ApplicationServices
import Darwin
import SQLite3
import IOKit.pwr_mgt
import IOKit.ps

// gemini-allow:
//   1. 当前会话有「允许」确认按钮 → 直接点掉
//   2. 当前没有，但会话列表里有带红旗（"需要注意"）的会话 → 自动跳进去轮询等待渲染并点掉
// 全程只做 AXPress：不移动鼠标、不改系统焦点、不发键盘事件。
// 停止：touch ~/.gemini-allow.STOP   日志：~/Library/Logs/gemini-allow.log

if CommandLine.arguments.contains("--help") || CommandLine.arguments.contains("-h") {
    print("""
    gemini-allow - Auto-approver daemon for Google Gemini macOS App

    Usage:
      gemini-allow [options]
      gemini-allow relay <on|off|toggle|status>
      gemini-allow quota <ignore|on|enforce|off|toggle|status>
      gemini-allow restart-gemini
      gemini-allow authorized-folders
      gemini-allow resolve-mount <dir>

    Options:
      --pause-relay         Pause Relay auto-continue without stopping normal allow clicks (creates ~/.gemini-allow.NORELAY).
      --resume-relay        Resume Relay auto-continue (removes ~/.gemini-allow.NORELAY and ~/tasks/endless_relay/PAUSE).
      --toggle-relay        Toggle Relay auto-continue hot switch and print the new status.
      --relay-status        Print current Relay auto-continue status (ON / PAUSED / DISABLED).
      --ignore-quota        Ignore quota exhaustion and keep auto-clicking Allow / continuing (Hydrogen accounts).
      --enforce-quota       Enforce normal quota pause behavior (default).
      --toggle-ignore-quota Toggle ignore-quota hot switch and print the new status.
      --quota-status        Print current ignore-quota status (IGNORE_QUOTA / ENFORCE_QUOTA).
      --restart-gemini      Gracefully quit and relaunch Gemini.app, then exit.
      --authorized-folders  Print active account's authorized connected folders as JSON and exit.
      --resolve-mount <dir> Check whether <dir> is under an authorized connected folder as JSON and exit.
      --sidebar-scroll <v>  Read ('read') or set ('0.0'..'1.0') sidebar AXVerticalScrollBar position as JSON and exit.
      --window-ids          List on-screen Gemini.app & OpenAndSavePanelService CGWindowIDs as JSON and exit.
      --list-sidebar        List sidebar conversations as JSON and exit (native AX, no cua-driver; add --ensure-window to wake window).
      --ax-rename           Rename a sidebar conversation via native AX (requires --title and --conv-id or --match-title; optional --allow-retire-mgmt/--pin/--unpin).
      --ax-delete           Delete a terminal sidebar conversation via native AX with 4-layer safety firewall.
      --ax-send             Send a prompt file to an existing sidebar conversation via native AX (requires --prompt-file and --conv-id or --match-title).
      --ax-dispatch         Dispatch a new Task conversation via native AX (--dir, --title, --prompt-file, [--model neon|carbon|helium|hydrogen|auto], [--pin], native NSOpenPanel mount).
      --no-focus-steal      Keep AX subcommands (--ax-dispatch/--ax-rename/--ax-delete/--ax-send) strictly background without app.activate/AXRaise (default; returns code=needs_focus if foreground is required).
      --allow-focus-steal   Allow short focus elevation with desktop snapshot/restore when background AX fails.
      --probe               Probe Gemini UI elements, list flagged sessions and allow buttons, then exit.
      --probe-chat <id>     Switch to sidebar conversation <id>, inspect latest rows and exit.
      --selftest-quota      Run offline self-tests for the quota limit/recovery detector and exit.
      --selftest-events     Run offline self-tests for SQLite watermarks, any-chat reconnect & event dedup.
      --selftest-health     Run offline self-tests for authorized folder resolution, backup-limit card & app health monitor.
      --selftest-model      Run offline self-tests for native AX ModelSelectorView parsing, matching & quota detection.
      --selftest-folder-dialog Run offline self-tests for Gemini 1.159.4+ folder access dialog & safety veto classifier.
      -h, --help            Show this help message.

    Control:
      Pause all:     touch ~/.gemini-allow.STOP
      Resume all:    rm ~/.gemini-allow.STOP
      Pause Relay:   gemini-allow --pause-relay   (or: touch ~/.gemini-allow.NORELAY)
      Resume Relay:  gemini-allow --resume-relay  (or: rm -f ~/.gemini-allow.NORELAY ~/tasks/endless_relay/PAUSE)
      Legacy Auto:   --pause-auto / --resume-auto / --toggle-auto / --auto-status (still supported)
      Logs:          tail -f ~/Library/Logs/gemini-allow.log
      Config:        ~/.gemini-allow.conf
    """)
    exit(0)
}

func unwrapSeatbeltHome(_ rawHome: String) -> String {
    let trimmed = rawHome.trimmingCharacters(in: .whitespacesAndNewlines)
    if let range = trimmed.range(of: "/.gemini/users/") {
        let prefix = String(trimmed[..<range.lowerBound])
        if !prefix.isEmpty { return prefix }
    }
    return trimmed
}

let targetBundleIds = ["com.google.GeminiMacOS", "com.google.GeminiMacOS.launcher"]
let home = unwrapSeatbeltHome(ProcessInfo.processInfo.environment["HOME"].flatMap { $0.isEmpty ? nil : $0 } ?? NSHomeDirectory())
let stopPath = home + "/.gemini-allow.STOP"
let relayStopPath = home + "/.gemini-allow.NORELAY"
let endlessRelayPausePath = home + "/tasks/endless_relay/PAUSE"
let autoStopPath = home + "/.gemini-allow.NOAUTO"
let ignoreQuotaMarkerPath = home + "/.gemini-allow.IGNORE_QUOTA"
let queueConfigPath = home + "/.local/state/gemini-dispatch/queue-config.json"
let restartStatePath = home + "/.gemini-allow.restart-state.json"
let dispatchStateDir = home + "/.local/state/gemini-dispatch"
let daemonLockPath = dispatchStateDir + "/gemini-allow-daemon.lock"
var daemonLockFD: Int32 = -1
let dispatchQueueRunningDir = dispatchStateDir + "/dispatch-queue/running"
let dispatchQueuePendingDir = dispatchStateDir + "/dispatch-queue/pending"
let dispatchQueueDoneDir = dispatchStateDir + "/dispatch-queue/done"
let dispatchQueueFailedDir = dispatchStateDir + "/dispatch-queue/failed"
let dispatchQueueWorkerLockPath = dispatchStateDir + "/dispatch-queue/worker.lock"
let dispatchGuardQueueFile = dispatchStateDir + "/gemini-dispatch-queue.json"
let dispatchTrackerLedgerFile = dispatchStateDir + "/gemini-dispatched-tasks.json"
let dispatchModelBlocksFile = dispatchStateDir + "/model-quota-state.json"
let dispatchGuardYieldPath = dispatchStateDir + "/guard-yield.until"
let dispatchStallAlertPath = dispatchStateDir + "/dispatch-stall-alert.json"
let mgmtSessionsPath = dispatchStateDir + "/mgmt-sessions.json"
let dispatchQueueBinPath = home + "/.local/bin/gemini-dispatch-queue"
let dispatchGuardBinPath = home + "/.local/bin/gemini-dispatch-guard"
let dispatchTrackerBinPath = home + "/.local/bin/gemini-task-tracker"
let dispatchWatchdogRepairDefaultPath = home + "/.local/bin/gemini-dispatch-watchdog-repair"
let pausedAckPath = dispatchStateDir + "/gemini-allow.paused"
let logPath = home + "/Library/Logs/gemini-allow.log"
let mirrorLogPath = dispatchStateDir + "/gemini-allow.log"
let waitMarkerPath = "/tmp/gemini-allow.wait"
let promptMarkerPath = "/tmp/gemini-allow.prompted"
let dumpTriggerPath = "/tmp/gemini-allow.dump"
let dumpOutputPath = "/tmp/gemini-allow.axdump.txt"
let isLaunchd = (ProcessInfo.processInfo.environment["XPC_SERVICE_NAME"] != nil) || (getppid() == 1)
let probe = CommandLine.arguments.contains("--probe")
let probeChatId: String? = {
    if let idx = CommandLine.arguments.firstIndex(of: "--probe-chat"), idx + 1 < CommandLine.arguments.count {
        return CommandLine.arguments[idx + 1]
    }
    return nil
}()
let sidebarScrollArg: String? = {
    if let idx = CommandLine.arguments.firstIndex(of: "--sidebar-scroll"), idx + 1 < CommandLine.arguments.count {
        return CommandLine.arguments[idx + 1]
    }
    return nil
}()
let listSidebarFlag = CommandLine.arguments.contains("--list-sidebar")
let ensureWindowFlag = CommandLine.arguments.contains("--ensure-window")
let axRenameFlag = CommandLine.arguments.contains("--ax-rename")
let axDeleteFlag = CommandLine.arguments.contains("--ax-delete")
let axSendFlag = CommandLine.arguments.contains("--ax-send")
let axDispatchFlag = CommandLine.arguments.contains("--ax-dispatch")
let hasNativeAXSubcommand = (sidebarScrollArg != nil) || listSidebarFlag || ensureWindowFlag || axRenameFlag || axDeleteFlag || axSendFlag || axDispatchFlag

// 默认值，实际从 ~/.gemini-allow.conf 读取；改配置不必重编译。支持用 `|` 分隔多个匹配特征。
var allowNeedleRaw = "允许，键盘快捷键为 Command Return|允许, keyboard shortcut Command Return|允许，keyboard shortcut Command Return|允许一次，键盘快捷键为 Command Return|允许一次, keyboard shortcut Command Return|允许一次，键盘快捷键为 Command Return|继续，键盘快捷键为 Command Return|继续, keyboard shortcut Command Return|继续，keyboard shortcut Command Return|Allow，键盘快捷键为 Command Return|Allow, keyboard shortcut Command Return|Allow once, keyboard shortcut Command Return|Allow once，键盘快捷键为 Command Return|Continue, keyboard shortcut Command Return|Continue，键盘快捷键为 Command Return"
var flagNeedleRaw = "需要注意|Needs attention|失败|Failed"
var sessionRetrySec = 60
var switchWaitMs = 800
var heartbeatTicks = 25
var daemonPollIntervalMs = 900
var minCrossChatSwitchGapSec: Double = 4.0
var dedicatedWorkerWindowEnabled = true
var ignoreQuotaConfigEnabled = false
var noFocusStealConfigRaw: String? = nil
var keepAwakeModeRaw: String = "off"
var keepAwakeAcOnlyEnabled: Bool = true
var autoRelaunchOnCrashEnabled: Bool = true
var dispatchWatchdogEnabled: Bool = true
var dispatchWatchdogCheckSec: Double = 15.0
var dispatchWatchdogKickCooldownSec: Double = 35.0
var dispatchWatchdogHealSec: Double = 300.0
var dispatchWatchdogEscalateSec: Double = 600.0
var dispatchWatchdogEscalateCooldownSec: Double = 600.0
var dispatchWatchdogRepairCmd: String = ""
var autoContinueEnabled = true
var autoContinueDiagWatchEnabled = true
var autoContinueStructuralEnabled = true
var autoContinueText = "继续"
var autoContinueErrorNeedleRaw = "连接已中断|网络连接已中断|管道已关闭|管道关闭|连接管道|会话异常结束|出了点问题|发生错误。请重试|用时过长|我无法完成该请求|暂时无法使用|请检查网络连接，然后重试|无法完成该搜索。请重试|完成该操作时出了点问题|Failed to send|Can’t reach Gemini|Offline. Waiting for connection|Waiting for connection|Your connection was interrupted|The session ended unexpectedly|Something went wrong|That took too long|temporarily unavailable|broken pipe|channel is closed|channel was closed|connection closed|stream closed|工具调用步数上限|单轮工具调用|步数上限|请直接回复 「继续」|请直接回复「继续」|请回复「继续」|请回复 「继续」|请直接回复“继续”|请回复“继续”|请直接回复继续|请回复继续|直接回复「继续」|直接回复 「继续」|直接回复“继续”|直接回复继续|直接回一句「终端已连接，继续」|回复「终端已连接，继续」|回复“继续”即可|回复 「继续」|回复「继续」|回复“继续”|桌面端 回复 「继续」|桌面端回复「继续」|桌面端回复 「继续」|未挂载本机工作目录|未挂载本机|来自未挂载|本地连接流刚好断开|本地连接中断|本地连接休眠断开|本地连接未挂载|本地桥接刚好又断开|本机连接休眠断开|本机连接刚断开|本机连接刚刚断开|本机连接未挂载|本机文件与终端通道离线|暂时断开了本机目录与终端通道|当前对话窗口仍处于纯云端对话模式|当前回合的本地工具连接窗口已到期|未挂载本机文件系统读写工具|本机执行桥接恢复|恢复本地连接后|恢复本地设备连接后|恢复本机连接后|恢复本机执行通道后|等待用户连接恢复|连接恢复后告诉我|连接恢复后点一下或回我|重连后直接回复|本机 Mac 连接未挂载|Mac 连接未挂载|本机 Mac 工作区连接仍处于断开状态|工作区连接仍处于断开状态|恢复本机工作区连接后回复「已重连」|恢复本机工作区连接后回复|本机文件与终端通道重新挂上|恢复连接后回复“继续”|恢复连接后回复「继续」|恢复连接后回复 「继续」|恢复连接后告知我|本机客户端连接刚刚断开|客户端连接刚刚断开|客户端连接断开|暂未直接挂载你的本机|未挂载你的本地仓库目录|未挂载你的本机|桌面端确认本机连接|桌面端重新连接|本地设备连接断开|本机终端通道断开|本机通道断开|本机桥接断开|本地桥接断开|reply \"continue\"|reply 'continue'|tool call limit|step limit"
var autoContinueDenyNeedleRaw = "已达到用量上限|已达到当前用量限额|You’ve reached your usage limit|usage limit|用量限额已满|需要重新登录|sign in again|你已让系统停止回答|You stopped this response|抱歉，我没有权限完成该请求|don't have access|don’t have access|我无法帮助处理该请求|无法协助处理|can't help with that|can’t help with that|你的请求已取消|Your request was cancelled|Your request was canceled"
var autoContinueWatchBadgeRaw = "未读|Unread|准备就绪|Ready|将在恢复联网后发送|Sending when back online"
var autoContinueWatchSessionsRaw = ""
var autoContinueTitlePrefixRaw = "[进行中]"
var autoContinueSweepTopN = 0
var autoContinueSweepCooldownSec = 1800
var autoContinueCooldownSec = 90
var autoContinueMaxRetries = 3
// 限额(5h limit)恢复后自动续命：默认关闭，开启后仅对标题前缀匹配的会话生效
var limitResumeEnabled = false
var limitResumeTitlePrefixRaw = "[进行中]"
var limitResumeTextRaw = ""
var limitResumeMaxPerSession = 2
var limitResumeGapSec = 8
var limitResumeWindowMin = 120
var limitResumeProbeSec = 900
// [Auto] 标签自动续命：标题同时包含 [进行中] 与 [Auto] 时，停下后自动恢复继续
var autoTagContinueEnabled = true
var autoTagTitlePrefixRaw = "[进行中]"
var autoTagNeedleRaw = "[Auto]"
var autoTagContinueTextRaw = ""
var autoTagSettleSec = 10
var autoTagCooldownSec = 60
var autoTagMaxRetries = 0
// 手机远程指令触发任意对话客户端重新连接上线（默认 * 支持全部对话）
var remoteReconnectEnabled = true
var remoteReconnectTitlePrefixRaw = "*"
var remoteReconnectNeedleRaw = "重新连接上线|重连上线|重新上线|重新连接|重连客户端|客户端重新连接|客户端重连|客户端上线|重新连接客户端|连接上线|恢复本机连接|恢复本地连接|连上本机|连接本机|桌面端上线|桌面端重连|本机上线|Mac上线|reconnect client|client reconnect"
var remoteReconnectText = "连接上了"
var remoteReconnectMaxMsgLen = 120
var remoteReconnectCooldownSec = 30
var remoteReconnectSweepSec = 45
// 助手提示「需要重新上线 / 本机连接断开」时桌面端一步自动回连（与 [进行中] 续命严格隔离）
var assistantReconnectEnabled = true
var assistantReconnectTitlePrefixRaw = "*"
var assistantReconnectText = "连接上了，请继续"
var assistantReconnectCooldownSec = 35
var assistantReconnectMaxConsecutive = 4
var remoteRestartEnabled = true
var remoteRestartTitlePrefixRaw = "[管理]"
var remoteRestartNeedleRaw = "重启 Gemini|重启Gemini|重启 gemini|重启gemini|重启 Gemini 应用|重启Gemini应用|重启 Gemini 客户端|重启Gemini客户端|重启客户端|重启桌面端|帮我重启 Gemini|帮我重启Gemini|restart gemini|reboot gemini"
var remoteRestartReplyText = "Gemini 已重启并连接上了"
var remoteRestartMaxMsgLen = 60
var remoteRestartCooldownSec = 60
var stuckReconnectAutoRestartEnabled = true
var stuckReconnectRestartCooldownSec = 300
var stuckReconnectBlankThreshold = 2
// 备份上限确认卡片自动放行与 AX 性能退化自愈重启
var autoDismissBackupLimitEnabled = true
var autoRestartOnSlowEnabled = true
var slowScanMedianSec: Double = 12.0
var slowScanWindow = 5
var slowTimeoutStreakThreshold = 3
var autoRestartCooldownSec = 1800
var autoRestartMaxUptimeSec = 0
let shortOnlyErrorNeedles: Set<String> = [
    "出了点问题", "发生错误。请重试", "Something went wrong",
    "用时过长", "That took too long", "我无法完成该请求", "暂时无法使用",
    "连接已中断", "网络连接已中断", "Your connection was interrupted",
    "Can’t reach Gemini", "Failed to send", "请检查网络连接，然后重试",
    "无法完成该搜索。请重试", "完成该操作时出了点问题"
]
let confPath = home + "/.gemini-allow.conf"
if let conf = try? String(contentsOfFile: confPath, encoding: .utf8) {
    for raw in conf.split(separator: "\n") {
        let line = raw.trimmingCharacters(in: .whitespaces)
        if line.isEmpty || line.hasPrefix("#") { continue }
        let parts = line.split(separator: "=", maxSplits: 1)
        guard parts.count == 2 else { continue }
        let key = parts[0].trimmingCharacters(in: .whitespaces)
        let val = String(parts[1]).trimmingCharacters(in: .whitespaces)
        switch key {
            case "ALLOW_NEEDLE" where !val.isEmpty: allowNeedleRaw = val
            case "FLAG_NEEDLE" where !val.isEmpty: flagNeedleRaw = val
            case "SESSION_RETRY_SEC": if let n = Int(val), n > 0 { sessionRetrySec = n }
            case "SWITCH_WAIT_MS": if let n = Int(val), n >= 0 { switchWaitMs = n }
            case "HEARTBEAT_TICKS": if let n = Int(val), n > 0 { heartbeatTicks = n }
            case "DAEMON_POLL_INTERVAL_MS": if let n = Int(val) { daemonPollIntervalMs = min(5000, max(250, n)) }
            case "MIN_CROSS_CHAT_SWITCH_GAP_SEC": if let d = Double(val) { minCrossChatSwitchGapSec = min(60.0, max(0.0, d)) }
            case "DEDICATED_WORKER_WINDOW":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": dedicatedWorkerWindowEnabled = true
                    case "0", "false", "no", "off": dedicatedWorkerWindowEnabled = false
                    default: break
                }
            case "AUTO_CONTINUE_ENABLED":
                switch val.lowercased() {
                    case "1", "true", "yes": autoContinueEnabled = true
                    case "0", "false", "no": autoContinueEnabled = false
                    default: break
                }
            case "AUTO_CONTINUE_DIAG_WATCH":
                switch val.lowercased() {
                    case "1", "true", "yes": autoContinueDiagWatchEnabled = true
                    case "0", "false", "no": autoContinueDiagWatchEnabled = false
                    default: break
                }
            case "AUTO_CONTINUE_STRUCTURAL_RULES":
                switch val.lowercased() {
                    case "1", "true", "yes": autoContinueStructuralEnabled = true
                    case "0", "false", "no": autoContinueStructuralEnabled = false
                    default: break
                }
            case "AUTO_CONTINUE_TEXT" where !val.isEmpty: autoContinueText = val
            case "AUTO_CONTINUE_ERROR_NEEDLE" where !val.isEmpty: autoContinueErrorNeedleRaw = val
            case "AUTO_CONTINUE_DENY_NEEDLE" where !val.isEmpty: autoContinueDenyNeedleRaw = val
            case "AUTO_CONTINUE_WATCH_BADGE": autoContinueWatchBadgeRaw = val
            case "AUTO_CONTINUE_WATCH_SESSIONS": autoContinueWatchSessionsRaw = val
            case "AUTO_CONTINUE_TITLE_PREFIX": autoContinueTitlePrefixRaw = val
            case "AUTO_CONTINUE_SWEEP_TOP_N": if let n = Int(val), n >= 0 { autoContinueSweepTopN = n }
            case "AUTO_CONTINUE_SWEEP_COOLDOWN_SEC": if let n = Int(val), n > 0 { autoContinueSweepCooldownSec = n }
            case "AUTO_CONTINUE_COOLDOWN_SEC": if let n = Int(val), n > 0 { autoContinueCooldownSec = n }
            case "AUTO_CONTINUE_MAX_RETRIES": if let n = Int(val), n > 0 { autoContinueMaxRetries = n }
            case "IGNORE_QUOTA":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": ignoreQuotaConfigEnabled = true
                    case "0", "false", "no", "off": ignoreQuotaConfigEnabled = false
                    default: break
                }
            case "AUTO_RESUME_AFTER_LIMIT":
                switch val.lowercased() {
                    case "1", "true", "yes": limitResumeEnabled = true
                    case "0", "false", "no": limitResumeEnabled = false
                    default: break
                }
            case "LIMIT_RESUME_TITLE_PREFIX": limitResumeTitlePrefixRaw = val
            case "LIMIT_RESUME_TEXT": limitResumeTextRaw = val
            case "LIMIT_RESUME_MAX_PER_SESSION": if let n = Int(val), n > 0 { limitResumeMaxPerSession = n }
            case "LIMIT_RESUME_GAP_SEC": if let n = Int(val), n >= 0 { limitResumeGapSec = n }
            case "LIMIT_RESUME_WINDOW_MIN": if let n = Int(val), n > 0 { limitResumeWindowMin = n }
            case "LIMIT_RESUME_PROBE_SEC": if let n = Int(val), n > 0 { limitResumeProbeSec = n }
            case "AUTO_TAG_CONTINUE_ENABLED":
                switch val.lowercased() {
                    case "1", "true", "yes": autoTagContinueEnabled = true
                    case "0", "false", "no": autoTagContinueEnabled = false
                    default: break
                }
            case "AUTO_TAG_TITLE_PREFIX": autoTagTitlePrefixRaw = val
            case "AUTO_TAG_NEEDLE": autoTagNeedleRaw = val
            case "AUTO_TAG_CONTINUE_TEXT": autoTagContinueTextRaw = val
            case "AUTO_TAG_SETTLE_SEC": if let n = Int(val), n >= 0 { autoTagSettleSec = n }
            case "AUTO_TAG_COOLDOWN_SEC": if let n = Int(val), n > 0 { autoTagCooldownSec = n }
            case "AUTO_TAG_MAX_RETRIES": if let n = Int(val), n >= 0 { autoTagMaxRetries = n }
            case "REMOTE_RECONNECT_ENABLED":
                switch val.lowercased() {
                    case "1", "true", "yes": remoteReconnectEnabled = true
                    case "0", "false", "no": remoteReconnectEnabled = false
                    default: break
                }
            case "REMOTE_RECONNECT_TITLE_PREFIX": remoteReconnectTitlePrefixRaw = val
            case "REMOTE_RECONNECT_NEEDLE" where !val.isEmpty: remoteReconnectNeedleRaw = val
            case "REMOTE_RECONNECT_TEXT" where !val.isEmpty: remoteReconnectText = val
            case "REMOTE_RECONNECT_MAX_MSG_LEN": if let n = Int(val), n >= 0 { remoteReconnectMaxMsgLen = n }
            case "REMOTE_RECONNECT_COOLDOWN_SEC": if let n = Int(val), n > 0 { remoteReconnectCooldownSec = n }
            case "REMOTE_RECONNECT_SWEEP_SEC": if let n = Int(val), n > 0 { remoteReconnectSweepSec = n }
            case "ASSISTANT_RECONNECT_ENABLED":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": assistantReconnectEnabled = true
                    case "0", "false", "no", "off": assistantReconnectEnabled = false
                    default: break
                }
            case "ASSISTANT_RECONNECT_TITLE_PREFIX": assistantReconnectTitlePrefixRaw = val
            case "ASSISTANT_RECONNECT_TEXT" where !val.isEmpty: assistantReconnectText = val
            case "ASSISTANT_RECONNECT_COOLDOWN_SEC": if let n = Int(val), n > 0 { assistantReconnectCooldownSec = n }
            case "ASSISTANT_RECONNECT_MAX_CONSECUTIVE": if let n = Int(val), n >= 0 { assistantReconnectMaxConsecutive = n }
            case "REMOTE_RESTART_ENABLED":
                switch val.lowercased() {
                    case "0", "false", "no", "off": remoteRestartEnabled = false
                    case "1", "true", "yes", "on": remoteRestartEnabled = true
                    default: break
                }
            case "REMOTE_RESTART_TITLE_PREFIX": remoteRestartTitlePrefixRaw = val
            case "REMOTE_RESTART_NEEDLE" where !val.isEmpty: remoteRestartNeedleRaw = val
            case "REMOTE_RESTART_REPLY_TEXT": remoteRestartReplyText = val
            case "REMOTE_RESTART_MAX_MSG_LEN": if let n = Int(val), n >= 0 { remoteRestartMaxMsgLen = n }
            case "REMOTE_RESTART_COOLDOWN_SEC": if let n = Int(val), n > 0 { remoteRestartCooldownSec = n }
            case "STUCK_RECONNECT_RESTART":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": stuckReconnectAutoRestartEnabled = true
                    case "0", "false", "no", "off": stuckReconnectAutoRestartEnabled = false
                    default: break
                }
            case "STUCK_RECONNECT_RESTART_COOLDOWN_SEC": if let n = Int(val), n >= 60 { stuckReconnectRestartCooldownSec = n }
            case "STUCK_RECONNECT_BLANK_THRESHOLD": if let n = Int(val), n >= 2 { stuckReconnectBlankThreshold = n }
            case "AUTO_DISMISS_BACKUP_LIMIT":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": autoDismissBackupLimitEnabled = true
                    case "0", "false", "no", "off": autoDismissBackupLimitEnabled = false
                    default: break
                }
            case "AUTO_RESTART_ON_SLOW":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": autoRestartOnSlowEnabled = true
                    case "0", "false", "no", "off": autoRestartOnSlowEnabled = false
                    default: break
                }
            case "SLOW_SCAN_MEDIAN_SEC": if let n = Double(val), n > 0 { slowScanMedianSec = n }
            case "SLOW_SCAN_WINDOW": if let n = Int(val), n > 0 { slowScanWindow = n }
            case "SLOW_TIMEOUT_STREAK": if let n = Int(val), n > 0 { slowTimeoutStreakThreshold = n }
            case "AUTO_RESTART_COOLDOWN_SEC": if let n = Int(val), n >= 0 { autoRestartCooldownSec = n }
            case "AUTO_RESTART_MAX_UPTIME_SEC": if let n = Int(val), n >= 0 { autoRestartMaxUptimeSec = n }
            case "NO_FOCUS_STEAL": noFocusStealConfigRaw = val
            case "KEEP_AWAKE_MODE": keepAwakeModeRaw = val
            case "KEEP_AWAKE_AC_ONLY":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": keepAwakeAcOnlyEnabled = true
                    case "0", "false", "no", "off": keepAwakeAcOnlyEnabled = false
                    default: break
                }
            case "AUTO_RELAUNCH_ON_CRASH":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": autoRelaunchOnCrashEnabled = true
                    case "0", "false", "no", "off": autoRelaunchOnCrashEnabled = false
                    default: break
                }
            case "DISPATCH_WATCHDOG_ENABLED":
                switch val.lowercased() {
                    case "1", "true", "yes", "on": dispatchWatchdogEnabled = true
                    case "0", "false", "no", "off": dispatchWatchdogEnabled = false
                    default: break
                }
            case "DISPATCH_WATCHDOG_CHECK_SEC": if let d = Double(val), d >= 5.0 { dispatchWatchdogCheckSec = d }
            case "DISPATCH_WATCHDOG_KICK_COOLDOWN_SEC": if let d = Double(val), d >= 10.0 { dispatchWatchdogKickCooldownSec = d }
            case "DISPATCH_WATCHDOG_HEAL_SEC": if let d = Double(val), d >= 30.0 { dispatchWatchdogHealSec = d }
            case "DISPATCH_WATCHDOG_ESCALATE_SEC": if let d = Double(val), d >= 60.0 { dispatchWatchdogEscalateSec = d }
            case "DISPATCH_WATCHDOG_ESCALATE_COOLDOWN_SEC": if let d = Double(val), d >= 60.0 { dispatchWatchdogEscalateCooldownSec = d }
            case "DISPATCH_WATCHDOG_REPAIR_CMD": dispatchWatchdogRepairCmd = val
            default: break
        }
    }
}
if let envRestart = ProcessInfo.processInfo.environment["GEMINI_ALLOW_STUCK_RECONNECT_RESTART"] {
    switch envRestart.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "1", "true", "yes", "on": stuckReconnectAutoRestartEnabled = true
        case "0", "false", "no", "off": stuckReconnectAutoRestartEnabled = false
        default: break
    }
}
if let envCd = ProcessInfo.processInfo.environment["GEMINI_ALLOW_STUCK_RECONNECT_RESTART_COOLDOWN_SEC"],
   let n = Int(envCd.trimmingCharacters(in: .whitespacesAndNewlines)) {
    stuckReconnectRestartCooldownSec = max(60, n)
}
if let envThr = ProcessInfo.processInfo.environment["GEMINI_ALLOW_STUCK_RECONNECT_BLANK_THRESHOLD"],
   let n = Int(envThr.trimmingCharacters(in: .whitespacesAndNewlines)) {
    stuckReconnectBlankThreshold = max(2, n)
}

let allowNeedles = allowNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let flagNeedles = flagNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let autoContinueErrorNeedles = autoContinueErrorNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let autoContinueDenyNeedles = autoContinueDenyNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let continueWatchBadges = autoContinueWatchBadgeRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let continueWatchSessions = autoContinueWatchSessionsRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let autoContinueTitlePrefixes = autoContinueTitlePrefixRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let limitResumePrefixes = limitResumeTitlePrefixRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let limitResumeText = limitResumeTextRaw.isEmpty ? autoContinueText : limitResumeTextRaw
let autoTagTitlePrefixes = autoTagTitlePrefixRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let autoTagNeedles = autoTagNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let autoTagContinueText = autoTagContinueTextRaw.isEmpty ? autoContinueText : autoTagContinueTextRaw
let remoteReconnectTitlePrefixes = remoteReconnectTitlePrefixRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let remoteReconnectNeedles = remoteReconnectNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let assistantReconnectTitlePrefixes = assistantReconnectTitlePrefixRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let remoteRestartTitlePrefixes = remoteRestartTitlePrefixRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let remoteRestartNeedles = remoteRestartNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
// 文本/流式状态扫描（断连续命、限额恢复、[Auto] 标签续命、手机远程重连、助手提示自动重连与对话触发重启共用）
let contentScanEnabled = autoContinueEnabled || limitResumeEnabled || autoTagContinueEnabled || remoteReconnectEnabled || assistantReconnectEnabled || remoteRestartEnabled
// 诊断日志里的会话级事件（robin → 侧栏）仅为断连续命服务
let robinEventsEnabled = autoContinueEnabled && autoContinueDiagWatchEnabled

private let quotaDenyHints = ["usage limit", "用量上限", "用量限额", "用量已满", "available again", "达到使用上限", "reached your current", "reached your usage", "任务将于", "限额"]
func isQuotaDenyText(_ text: String) -> Bool {
    return quotaDenyHints.contains(where: { text.localizedCaseInsensitiveContains($0) })
}

// 这些词一律不点，优先级高于 allowNeedles。
let denyWords = [
    "拒绝", "拒絕", "不允许", "不允許", "取消", "删除", "安装", "以后再说", "以後再說", "暫時不要", "暂时不要",
    "Don't Allow", "Don’t Allow", "Don't allow", "Don’t allow", "Deny", "Cancel", "Delete", "Install", "Not now",
    "密码", "Password", "Keychain", "钥匙串", "设置", "Settings"
]

let fmt = ISO8601DateFormatter()
var logFileHandles: [String: FileHandle] = [:]

func rotateFileIfNeeded(_ path: String, maxBytes: Int64) {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: path),
          let size = attrs[.size] as? NSNumber,
          size.int64Value > maxBytes else { return }
    if let fh = logFileHandles.removeValue(forKey: path) {
        fh.closeFile()
    }
    let backupPath = path + ".1"
    try? FileManager.default.removeItem(atPath: backupPath)
    try? FileManager.default.moveItem(atPath: path, toPath: backupPath)
}

func rotateLogIfNeeded() {
    rotateFileIfNeeded(logPath, maxBytes: 5_000_000)
    rotateFileIfNeeded(mirrorLogPath, maxBytes: 2_000_000)
}

func appendLogData(_ d: Data, to path: String) {
    let fm = FileManager.default
    let exists = fm.fileExists(atPath: path)
    if !exists, let stale = logFileHandles.removeValue(forKey: path) {
        stale.closeFile()
    }
    if let fh = logFileHandles[path], exists {
        fh.seekToEndOfFile()
        fh.write(d)
        return
    }
    if !exists {
        fm.createFile(atPath: path, contents: nil)
    }
    if let fh = FileHandle(forWritingAtPath: path) {
        logFileHandles[path] = fh
        fh.seekToEndOfFile()
        fh.write(d)
    } else {
        try? d.write(to: URL(fileURLWithPath: path))
    }
}

func log(_ msg: String) {
    let line = "\(fmt.string(from: Date())) \(msg)\n"
    if !(isLaunchd && !probe && probeChatId == nil) {
        print(line, terminator: "")
        fflush(stdout)
    }
    guard let d = line.data(using: .utf8) else { return }
    appendLogData(d, to: logPath)
    if FileManager.default.fileExists(atPath: dispatchStateDir) {
        appendLogData(d, to: mirrorLogPath)
    }
}

func tryAcquireDaemonSingleInstanceLock(at lockPath: String) -> Int32? {
    let parentDir = (lockPath as NSString).deletingLastPathComponent
    if !parentDir.isEmpty {
        try? FileManager.default.createDirectory(atPath: parentDir, withIntermediateDirectories: true)
    }
    let fd = open(lockPath, O_CREAT | O_RDWR | O_CLOEXEC, S_IRUSR | S_IWUSR | S_IRGRP | S_IROTH)
    guard fd >= 0 else { return nil }
    if flock(fd, LOCK_EX | LOCK_NB) != 0 {
        close(fd)
        return nil
    }
    let pidText = "\(getpid())\n"
    _ = ftruncate(fd, 0)
    _ = lseek(fd, 0, SEEK_SET)
    pidText.withCString { ptr in
        _ = write(fd, ptr, strlen(ptr))
    }
    return fd
}

func releaseDaemonSingleInstanceLock(_ fd: inout Int32) {
    guard fd >= 0 else { return }
    _ = flock(fd, LOCK_UN)
    close(fd)
    fd = -1
}

func restartSelf(after seconds: TimeInterval) -> Never {
    Thread.sleep(forTimeInterval: seconds)
    releaseDaemonSingleInstanceLock(&daemonLockFD)
    if isLaunchd {
        // 交由 launchd KeepAlive 拉起全新 PID，避免同进程内 AXIsProcessTrusted() 缓存死锁
        exit(1)
    } else {
        let exe = CommandLine.arguments[0]
        var cArgs = CommandLine.arguments.map { strdup($0) }
        cArgs.append(nil)
        execv(exe, &cArgs)
        exit(1)
    }
}

func attrWithError(_ el: AXUIElement, _ key: String) -> (CFTypeRef?, AXError) {
    var v: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(el, key as CFString, &v)
    return (err == .success ? v : nil, err)
}

func attr(_ el: AXUIElement, _ key: String) -> CFTypeRef? {
    return attrWithError(el, key).0
}

func str(_ el: AXUIElement, _ key: String) -> String { (attr(el, key) as? String) ?? "" }

func point(_ el: AXUIElement) -> CGPoint? {
    guard let v = attr(el, "AXPosition"), CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var p = CGPoint.zero
    AXValueGetValue(v as! AXValue, .cgPoint, &p)
    return p
}

func size(_ el: AXUIElement) -> CGSize? {
    guard let v = attr(el, "AXSize"), CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var s = CGSize.zero
    AXValueGetValue(v as! AXValue, .cgSize, &s)
    return s
}

func copyTitleAndDesc(_ el: AXUIElement) -> (String, String) {
    var rawValues: CFArray?
    let keys = ["AXTitle", "AXDescription"] as CFArray
    let err = AXUIElementCopyMultipleAttributeValues(el, keys, [], &rawValues)
    guard err == .success, let arr = rawValues as? [AnyObject], arr.count == 2 else {
        if err == .cannotComplete { return ("", "") }
        return (str(el, "AXTitle"), str(el, "AXDescription"))
    }
    let title = (arr[0] as? String) ?? ""
    let desc = (arr[1] as? String) ?? ""
    return (title, desc)
}

func copyRoleAndId(_ el: AXUIElement) -> (role: String, id: String, err: AXError) {
    var rawValues: CFArray?
    let keys = ["AXRole", "AXIdentifier"] as CFArray
    let err = AXUIElementCopyMultipleAttributeValues(el, keys, [], &rawValues)
    guard err == .success, let arr = rawValues as? [AnyObject], arr.count == 2 else {
        if err == .cannotComplete { return ("", "", .cannotComplete) }
        let (roleVal, roleErr) = attrWithError(el, "AXRole")
        return ((roleVal as? String) ?? "", str(el, "AXIdentifier"), roleErr)
    }
    let role = (arr[0] as? String) ?? ""
    let ident = (arr[1] as? String) ?? ""
    return (role, ident, .success)
}

func copyStaticText(_ el: AXUIElement) -> String {
    var rawValues: CFArray?
    let keys = ["AXValue", "AXTitle"] as CFArray
    let err = AXUIElementCopyMultipleAttributeValues(el, keys, [], &rawValues)
    guard err == .success, let arr = rawValues as? [AnyObject], arr.count == 2 else {
        if err == .cannotComplete { return "" }
        let val = str(el, "AXValue")
        return val.isEmpty ? str(el, "AXTitle") : val
    }
    if let val = arr[0] as? String, !val.isEmpty { return val }
    return (arr[1] as? String) ?? ""
}

func isAttributeSettable(_ el: AXUIElement, _ key: String) -> Bool {
    var settable: DarwinBoolean = false
    let err = AXUIElementIsAttributeSettable(el, key as CFString, &settable)
    return err == .success && settable.boolValue
}

func isElementEnabled(_ el: AXUIElement) -> Bool {
    return (attr(el, "AXEnabled") as? Bool) ?? true
}

func copyFrame(_ el: AXUIElement) -> CGRect? {
    var rawValues: CFArray?
    let keys = ["AXPosition", "AXSize"] as CFArray
    let err = AXUIElementCopyMultipleAttributeValues(el, keys, [], &rawValues)
    guard err == .success, let arr = rawValues as? [AnyObject], arr.count == 2 else {
        if err == .cannotComplete { return nil }
        guard let p = point(el), let s = size(el) else { return nil }
        return CGRect(origin: p, size: s)
    }
    let posObj = arr[0] as CFTypeRef
    let sizeObj = arr[1] as CFTypeRef
    guard CFGetTypeID(posObj) == AXValueGetTypeID(),
          CFGetTypeID(sizeObj) == AXValueGetTypeID() else { return nil }
    let posVal = posObj as! AXValue
    let sizeVal = sizeObj as! AXValue
    guard AXValueGetType(posVal) == .cgPoint,
          AXValueGetType(sizeVal) == .cgSize else { return nil }
    var p = CGPoint.zero
    var s = CGSize.zero
    guard AXValueGetValue(posVal, .cgPoint, &p),
          AXValueGetValue(sizeVal, .cgSize, &s) else { return nil }
    return CGRect(origin: p, size: s)
}

let errorViewIds: Set<String> = [
    "chat.failedTurnErrorView",
    "chat.noResponseBannerView",
    "chat.emptyAgentTurnBannerView"
]
let retryButtonId = "chat.interruptedTurnRetryButton"
let composerInputId = "chat_input_text_field"
let settingsSearchFieldId = "settings_search_field"
let sendButtonId = "send_button"
let micButtonId = "mic_button"
let stopButtonId = "stop_button"

func isSettingsSearchElement(_ ident: String, desc: String, ph: String) -> Bool {
    return ident == settingsSearchFieldId
        || desc == "搜索设置"
        || desc.caseInsensitiveCompare("Search settings") == .orderedSame
        || ph == "搜索"
        || ph.caseInsensitiveCompare("Search settings") == .orderedSame
}

private let geminiSettingsWindowTitlesLower: [String] = [
    "设置", "settings", "usage limits", "用量限额",
    "connected folders", "已关联的文件夹",
    "gemini sign in", "sign in", "登录",
    "about gemini", "关于 gemini",
    "keyboard shortcuts", "快捷键"
]

func isGeminiChatWindowTitlePrefix(_ rawTitle: String) -> Bool {
    let t = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !t.isEmpty else { return false }
    if t.caseInsensitiveCompare("Gemini") == .orderedSame { return true }
    let prefixes = ["Gemini –", "Gemini —", "Gemini -", "Gemini:"]
    return prefixes.contains(where: { t.range(of: $0, options: [.anchored, .caseInsensitive]) != nil })
}

func isSettingsWindowTitle(_ rawTitle: String) -> Bool {
    let t = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !t.isEmpty, !isGeminiChatWindowTitlePrefix(t) else { return false }
    let low = t.lowercased()
    return geminiSettingsWindowTitlesLower.contains(where: { low == $0 || low.hasPrefix($0) })
}

func isRenameTextFieldCandidateAX(role: String, ident: String, desc: String, placeholder: String) -> Bool {
    guard role == "AXTextField" else { return false }
    if ident == settingsSearchFieldId || ident == composerInputId { return false }
    let dLow = desc.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let pLow = placeholder.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let blockedPhrases = [
        "search", "搜索",
        "ask gemini", "assign a task", "describe a task",
        "what's next", "what’s next", "接下来",
        "问问", "分配任务", "描述任务",
        "reply", "回复", "follow-up", "follow up"
    ]
    for blocked in blockedPhrases {
        if dLow.contains(blocked) || pLow.contains(blocked) { return false }
    }
    return true
}

func parseNoFocusStealPolicyAX(args: [String], envVal: String?, configVal: String? = nil) -> Bool {
    if args.contains("--allow-focus-steal") { return false }
    if args.contains("--no-focus-steal") { return true }
    if let rawEnv = envVal?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(), !rawEnv.isEmpty {
        if ["0", "false", "no", "off"].contains(rawEnv) { return false }
        if ["1", "true", "yes", "on"].contains(rawEnv) { return true }
    }
    if let rawCfg = configVal?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(), !rawCfg.isEmpty {
        if ["0", "false", "no", "off"].contains(rawCfg) { return false }
        if ["1", "true", "yes", "on"].contains(rawCfg) { return true }
    }
    return true
}

func shouldAllowFocusElevationAX(noFocusSteal: Bool, requestedActivate: Bool) -> Bool {
    return !noFocusSteal && requestedActivate
}

enum KeepAwakeMode: String {
    case off = "off"
    case system = "system"
    case display = "display"
}

func parseKeepAwakeMode(_ raw: String?) -> KeepAwakeMode {
    guard let t = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(), !t.isEmpty else {
        return .off
    }
    switch t {
    case "display", "screen", "1", "true", "yes", "on", "full":
        return .display
    case "system", "sys", "idle":
        return .system
    default:
        return .off
    }
}

func isGuardOwnedStopFileContent(_ raw: String) -> Bool {
    return raw.contains("paused_by=gemini-dispatch-guard")
}

func isManualUserStopFile(at stopFilePath: String, guardQueueFilePath: String? = nil) -> Bool {
    guard FileManager.default.fileExists(atPath: stopFilePath) else { return false }
    if let qPath = guardQueueFilePath,
       let data = try? Data(contentsOf: URL(fileURLWithPath: qPath)),
       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
        if (obj["manual_stop_preexisting"] as? Bool) == true {
            return true
        }
        if (obj["paused_by_guard"] as? Bool) == true {
            return false
        }
    }
    if let content = try? String(contentsOfFile: stopFilePath, encoding: .utf8),
       isGuardOwnedStopFileContent(content) {
        return false
    }
    return true
}

func shouldHoldKeepAwakeAssertion(mode: KeepAwakeMode, acOnly: Bool, onACPower: Bool, isStopped: Bool) -> Bool {
    if mode == .off || isStopped { return false }
    if acOnly && !onACPower { return false }
    return true
}

final class PowerAssertionManager {
    private var activeMode: KeepAwakeMode = .off
    private var assertionID: IOPMAssertionID = 0

    static func isOnACPower() -> Bool {
        guard let info = IOPSCopyPowerSourcesInfo()?.takeRetainedValue() else {
            return true
        }
        guard let source = IOPSGetProvidingPowerSourceType(info)?.takeUnretainedValue() as String? else {
            return true
        }
        return source != (kIOPMBatteryPowerKey as String)
    }

    func sync(mode: KeepAwakeMode, acOnly: Bool, isStopped: Bool) {
        let onAC = Self.isOnACPower()
        let desired: KeepAwakeMode = shouldHoldKeepAwakeAssertion(
            mode: mode,
            acOnly: acOnly,
            onACPower: onAC,
            isStopped: isStopped
        ) ? mode : .off
        if desired == activeMode { return }
        releaseCurrent(reason: desired == .off ? (isStopped ? "stop_file" : (acOnly && !onAC ? "battery_power" : "off")) : "switch")
        guard desired != .off else { return }
        let assertionType: CFString = (desired == .display)
            ? (kIOPMAssertionTypePreventUserIdleDisplaySleep as CFString)
            : (kIOPMAssertionTypePreventUserIdleSystemSleep as CFString)
        var newID: IOPMAssertionID = 0
        let kr = IOPMAssertionCreateWithName(
            assertionType,
            IOPMAssertionLevel(kIOPMAssertionLevelOn),
            "gemini-allow keep-awake (\(desired.rawValue))" as CFString,
            &newID
        )
        if kr == kIOReturnSuccess {
            assertionID = newID
            activeMode = desired
            log("KEEP_AWAKE：已启用电源防休眠断言 mode=\(desired.rawValue) id=\(newID) acOnly=\(acOnly ? 1 : 0) onAC=\(onAC ? 1 : 0)")
        } else {
            log("KEEP_AWAKE：创建防休眠断言失败 mode=\(desired.rawValue) kr=\(kr)")
        }
    }

    private func releaseCurrent(reason: String) {
        guard activeMode != .off, assertionID != 0 else {
            activeMode = .off
            assertionID = 0
            return
        }
        let prevMode = activeMode.rawValue
        let prevID = assertionID
        IOPMAssertionRelease(prevID)
        assertionID = 0
        activeMode = .off
        log("KEEP_AWAKE：已释放防休眠断言 prevMode=\(prevMode) id=\(prevID) reason=\(reason)")
    }

    deinit {
        if activeMode != .off && assertionID != 0 {
            IOPMAssertionRelease(assertionID)
        }
    }
}

func shouldAutoRelaunchAfterCrash(
    enabled: Bool,
    hasSeenRunning: Bool,
    latestCrashAgeSec: TimeInterval?,
    recentRelaunchCount: Int,
    timeSinceLastRelaunch: TimeInterval
) -> Bool {
    guard enabled, hasSeenRunning else { return false }
    guard let age = latestCrashAgeSec, age >= 0, age <= 90.0 else { return false }
    guard recentRelaunchCount < 3 else { return false }
    guard timeSinceLastRelaunch >= 45.0 else { return false }
    return true
}

func findLatestGeminiCrashReport(homeDir: String) -> (path: String, mtime: Date)? {
    let fm = FileManager.default
    let candidatesDirs = [
        homeDir + "/Library/Logs/DiagnosticReports",
        homeDir + "/Library/Application Support/com.google.GeminiMacOS/Crashpad/completed",
    ]
    var latest: (path: String, mtime: Date)? = nil
    for dir in candidatesDirs {
        guard let names = try? fm.contentsOfDirectory(atPath: dir) else { continue }
        for name in names {
            let isIps = name.hasPrefix("Gemini-") && name.hasSuffix(".ips")
            let isDmp = name.hasSuffix(".dmp")
            guard isIps || isDmp else { continue }
            let full = dir + "/" + name
            guard let attrs = try? fm.attributesOfItem(atPath: full),
                  let mtime = attrs[.modificationDate] as? Date else { continue }
            if latest == nil || mtime > latest!.mtime {
                latest = (full, mtime)
            }
        }
    }
    return latest
}

var axNoFocusStealEnabled: Bool = parseNoFocusStealPolicyAX(
    args: CommandLine.arguments,
    envVal: ProcessInfo.processInfo.environment["GEMINI_ALLOW_NO_FOCUS_STEAL"],
    configVal: noFocusStealConfigRaw
)

func isStopButton(_ trimmed: String, ident: String) -> Bool {
    if ident == stopButtonId { return true }
    guard trimmed.count <= 40 else { return false }
    if trimmed.contains("浏览器") || trimmed.contains("browser") || trimmed.contains("选择") || trimmed.contains("selecting") {
        return false
    }
    return trimmed == "停止" || trimmed == "Stop" || trimmed.contains("停止回答") || trimmed.contains("停止任务") || trimmed.contains("Stop response") || trimmed.contains("Stop task")
}

func isSendButton(_ trimmed: String, ident: String) -> Bool {
    if ident == micButtonId || ident == stopButtonId || ident == "chatInput.queuedPrompt.sendButton" {
        return false
    }
    if ident == sendButtonId { return true }
    if trimmed.contains("反馈") || trimmed.contains("feedback") || trimmed.contains("邮件") || trimmed.contains("email") || trimmed.contains("Send text") || trimmed.contains("队列") || trimmed.contains("Queue") || trimmed.contains("queue") || trimmed.contains("麦克风") || trimmed.contains("microphone") {
        return false
    }
    return trimmed == "提交" || trimmed == "Submit" || trimmed == "发送" || trimmed == "Send" || trimmed.contains("发送（Return") || trimmed.contains("发送 (Return") || trimmed.contains("Send (return)") || trimmed.contains("Send (Return)")
}

func isRetryButton(_ trimmed: String, ident: String) -> Bool {
    if ident == retryButtonId { return true }
    if trimmed.contains("上传") || trimmed.contains("upload") { return false }
    return trimmed == "重试" || trimmed == "Try again" || trimmed == "Retry"
}

// ---- Gemini 1.156.8.1774+ & 旧版双兼容结构化确认按钮识别（零误触） ----

let knownDirectAllowButtonIds: Set<String> = [
    "agentBrowser.allow",
    "SensitiveSiteConfirmationCardAllowButton",
    "drive.approvals.approve"
]

let knownDenyButtonIds: Set<String> = [
    "agentBrowser.deny",
    "agentBrowser.card.cancel",
    "SensitiveSiteConfirmationCardDenyButton",
    "action-button-2",
    "CancelButton",
    "drive.approvals.cancel"
]

let tombstoneConsentStatusLower: Set<String> = [
    "declined", "已拒绝", "已拒絕", "canceled", "cancelled", "已取消"
]

let exactDenyConfirmationLabelsLower: Set<String> = [
    "不允许", "不允許", "don't allow",
    "拒绝", "拒絕", "deny",
    "取消", "cancel",
    "以后再说", "以後再說", "暫時不要", "暂时不要", "稍后再说", "not now"
]

let primaryAllowConfirmationLabelsLower: Set<String> = [
    "允许", "允許", "allow",
    "允许一次", "允許一次", "allow once",
    "始终允许", "一律允許", "always allow",
    "在此对话中允许", "在這個對話中允許", "允許此對話使用", "allow for this chat",
    "allow for thread", "allow for this thread",
    "在此会话中允许", "在此會話中允許", "本会话允许", "本會話允許",
    "允许此会话使用", "允許此會話使用"
]

enum FolderOrPermissionDialogDecision: Equatable {
    case click(buttonIndex: Int, reason: String)
    case dismiss(buttonIndex: Int, reason: String)
    case ignore(reason: String)
}

let folderDialogDestructiveBlacklistLower: [String] = [
    "delete", "删除", "刪除",
    "remove", "移除",
    "disconnect", "取消关联", "取消關聯", "断开", "斷開",
    "quit", "退出",
    "reset", "重置",
    "sign out", "退出登录", "退出登錄", "登出",
    "clear", "清除",
    "erase", "抹掉",
    "trash", "废纸篓", "廢紙簍"
]

let folderDialogContextKeywordsLower: [String] = [
    "allow gemini to access files in",
    "要允许 gemini 访问", "要允許 gemini 訪問", "要允許 gemini 存取",
    "work on tasks with this folder",
    "处理与此文件夹相关的任务", "處理與此資料夾相關的任務",
    "important system folder",
    "重要系统文件夹", "重要系統資料夾",
    "public cloud drive",
    "公有云端硬盘", "公有雲端硬碟",
    "let gemini use all files and folders",
    "all files and folders on this mac",
    "要允许 gemini 使用此 mac 上的所有文件和文件夹",
    "使用此 mac 上的所有文件和文件夹",
    "使用此 mac 上的所有檔案與資料夾",
    "allow access to folders",
    "允许访问文件夹", "允許存取資料夾", "允許訪問資料夾",
    "allow gemini to access files in this folder",
    "allow access to ",
    "要授予对", "要授予對",
    "allow gemini to see and control",
    "要允许 gemini 为完成任务而查看和控制",
    "search your folders",
    "搜索您的文件夹", "搜尋您的資料夾"
]

let folderDialogOnboardingKeywordsLower: [String] = [
    "try connecting a folder",
    "尝试关联文件夹", "嘗試關聯資料夾"
]

let folderDialogNeverClickLabelsLower: Set<String> = [
    "start new task", "开始新任务", "開始新任務"
]

let folderDialogContextGatedAllowLabelsLower: Set<String> = [
    "continue", "继续", "繼續",
    "add folder", "添加文件夹", "加入資料夾", "添加資料夾",
    "turn on", "开启", "開啟",
    "connect", "连接", "連接",
    "trust", "信任"
]

let folderDialogSystemTCCOkLabelsLower: Set<String> = [
    "ok", "好", "确定", "確定"
]

let folderDialogOnboardingDismissLabelsLower: Set<String> = [
    "dismiss", "close", "关闭", "關閉", "not now", "以后再说", "以後再說", "稍后", "稍後", "got it", "知道了"
]

func normalizeDialogTextForMatch(_ raw: String) -> String {
    return normalizeButtonInlineSpaces(raw)
        .replacingOccurrences(of: "“", with: "\"")
        .replacingOccurrences(of: "”", with: "\"")
        .lowercased()
}

func evaluateFolderOrPermissionDialogAX(
    title: String,
    body: String,
    buttons: [String],
    buttonHelps: [String] = [],
    isSystemTCC: Bool = false
) -> FolderOrPermissionDialogDecision {
    let combined = normalizeDialogTextForMatch(title + " " + body)
    guard !buttons.isEmpty else { return .ignore(reason: "no_buttons") }

    // 1. Negative blacklist veto (highest priority — never auto-click destructive dialogs)
    for bad in folderDialogDestructiveBlacklistLower {
        if combined.contains(bad) {
            return .ignore(reason: "blacklist_veto:\(bad)")
        }
    }

    // 2. Onboarding bubble safe dismiss ("Try connecting a folder")
    if !isSystemTCC && folderDialogOnboardingKeywordsLower.contains(where: { combined.contains($0) }) {
        for (idx, rawLabel) in buttons.enumerated() {
            let base = stripPermissionShortcutBadge(normalizeButtonInlineSpaces(rawLabel)).base.lowercased()
            if folderDialogOnboardingDismissLabelsLower.contains(base) {
                return .dismiss(buttonIndex: idx, reason: "onboarding_connect_folder")
            }
        }
        return .ignore(reason: "onboarding_no_dismiss_button")
    }

    // 3. Positive folder / disk access context check
    let isFolderOrDiskContext: Bool
    if isSystemTCC {
        let mentionsGemini = combined.contains("gemini")
        let tccAccessTerms = [
            "folder", "files", "file", "desktop", "documents", "downloads",
            "文件夹", "資料夾", "文件", "檔案", "桌面", "文稿", "下载", "下載",
            "access", "访问", "存取", "訪問"
        ]
        isFolderOrDiskContext = mentionsGemini && tccAccessTerms.contains(where: { combined.contains($0) })
    } else {
        let helpJoined = normalizeDialogTextForMatch(buttonHelps.joined(separator: " "))
        let combinedWithHelp = combined + " " + helpJoined
        let hitBase = folderDialogContextKeywordsLower.contains(where: { kw in
            if kw == "allow access to " {
                return combinedWithHelp.contains("allow access to ") && (combinedWithHelp.contains("?") || combinedWithHelp.contains("？") || combinedWithHelp.contains("folder"))
            }
            if kw == "要授予对" {
                return combinedWithHelp.contains("要授予对") && combinedWithHelp.contains("访问权限")
            }
            if kw == "要授予對" {
                return combinedWithHelp.contains("要授予對") && (combinedWithHelp.contains("存取權限") || combinedWithHelp.contains("訪問權限"))
            }
            return combinedWithHelp.contains(kw)
        })
        isFolderOrDiskContext = hitBase
    }

    // Normalize candidate button labels
    var hasDenySibling = false
    var normalizedBtns: [(idx: Int, base: String, help: String, isDeny: Bool)] = []
    for (idx, rawLabel) in buttons.enumerated() {
        let helpRaw = idx < buttonHelps.count ? buttonHelps[idx] : ""
        let normHelp = normalizeDialogTextForMatch(helpRaw)
        let norm = normalizeButtonInlineSpaces(rawLabel)
        let base = stripPermissionShortcutBadge(norm).base.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let isDeny = exactDenyConfirmationLabelsLower.contains(base)
            || folderDialogNeverClickLabelsLower.contains(base)
        if exactDenyConfirmationLabelsLower.contains(base) {
            hasDenySibling = true
        }
        normalizedBtns.append((idx, base, normHelp, isDeny))
    }

    // 4. Tier 1: Explicit allow confirmation button (requires folder context OR paired deny sibling in non-TCC dialog)
    if isFolderOrDiskContext || (!isSystemTCC && hasDenySibling) {
        for cand in normalizedBtns where !cand.isDeny {
            if primaryAllowConfirmationLabelsLower.contains(cand.base) {
                return .click(buttonIndex: cand.idx, reason: isSystemTCC ? "tcc_allow" : "dialog_allow")
            }
        }
    }

    // 5. Tier 2: Context-gated verbs ("Continue", "Add folder", "Turn on", "Connect", "Trust", or TCC "OK")
    // STRICT: Only allowed when dialog text explicitly matches folder/disk access authorization semantics.
    if isFolderOrDiskContext {
        for cand in normalizedBtns where !cand.isDeny {
            if folderDialogContextGatedAllowLabelsLower.contains(cand.base) {
                return .click(buttonIndex: cand.idx, reason: "folder_context_confirm:\(cand.base)")
            }
            if isSystemTCC && folderDialogSystemTCCOkLabelsLower.contains(cand.base) {
                return .click(buttonIndex: cand.idx, reason: "tcc_ok:\(cand.base)")
            }
        }
    }

    return .ignore(reason: isFolderOrDiskContext ? "no_matching_confirm_button" : "not_folder_permission_dialog")
}

let conditionalContinueAllowLabelsLower: Set<String> = [
    "继续", "繼續", "continue"
]

let folderSheetExtraAllowLabelsLower: Set<String> = [
    "connect", "连接", "連接", "trust", "信任"
]

private let denyShortcutSuffixRegex = try! NSRegularExpression(
    pattern: #"(?:[，,\s]+(?:键盘快捷键为|鍵盤快捷鍵為|keyboard\s+shortcut(?:\s+is)?)\s*(?:esc|escape|⎋)|[\s,，\(\（\[]+(?:esc|escape)|[\s,，\(\（\[]*⎋)[\s\)\）\]]*$"#,
    options: [.caseInsensitive]
)

private let allowShortcutSuffixRegex = try! NSRegularExpression(
    pattern: #"(?:[，,\s]+(?:键盘快捷键为|鍵盤快捷鍵為|keyboard\s+shortcut(?:\s+is)?)\s*(?:(?:command|cmd|⌘)[\s+\-]*)?(?:return|enter|↩|↵|⏎)|[\s,，\(\（\[]*(?:⌘[\s,，+]*(?:↩|↵|⏎|return|enter)|(?:command|cmd)[\s+\-]+(?:return|enter|↩|↵|⏎))|[\s,，\(\（\[]*(?:↩|↵|⏎)|[\s,，\(\（\[]+(?:return|enter))[\s\)\）\]]*$"#,
    options: [.caseInsensitive]
)

private let pureAllowShortcutBadgeTokensLower: Set<String> = [
    "⌘↩", "⌘↵", "⌘⏎", "⌘ ↩", "⌘ ↵", "⌘ ⏎",
    "⌘return", "⌘ return", "⌘enter", "⌘ enter",
    "command return", "command+return", "command-return",
    "cmd return", "cmd+return", "cmd enter", "cmd+enter",
    "⏎", "↩", "↵", "return", "enter",
    "键盘快捷键为 command return", "鍵盤快捷鍵為 command return", "keyboard shortcut command return"
]

private let pureDenyShortcutBadgeTokensLower: Set<String> = [
    "esc", "escape", "⎋",
    "键盘快捷键为 escape", "鍵盤快捷鍵為 escape", "keyboard shortcut escape",
    "键盘快捷键为 esc", "keyboard shortcut esc"
]

private let pureModifierBadgeTokensLower: Set<String> = [
    "⌘", "cmd", "command"
]

struct ButtonEvalInput {
    var role: String = "AXButton"
    var ident: String = ""
    var enabled: Bool = true
    var title: String = ""
    var desc: String = ""
    var childTexts: [String] = []
    var inMessagesContext: Bool = true
    var inSheetContext: Bool = false
    var insideUserMessage: Bool = false
    var isSettingsWindow: Bool = false
    var hasPairedDenySibling: Bool = false
}

struct AllowMatchResult {
    let matched: Bool
    let displayLabel: String
    let priority: Int
}

func normalizeButtonInlineSpaces(_ raw: String) -> String {
    var s = raw
        .replacingOccurrences(of: "’", with: "'")
        .replacingOccurrences(of: "‘", with: "'")
        .replacingOccurrences(of: "\u{00A0}", with: " ")
        .replacingOccurrences(of: "\u{202F}", with: " ")
        .replacingOccurrences(of: "\u{2009}", with: " ")
    while s.contains("  ") {
        s = s.replacingOccurrences(of: "  ", with: " ")
    }
    return s.trimmingCharacters(in: .whitespacesAndNewlines)
}

func unwrapBadgeBrackets(_ raw: String) -> String {
    var s = normalizeButtonInlineSpaces(raw)
    while s.count >= 2 {
        if (s.hasPrefix("(") && s.hasSuffix(")")) ||
           (s.hasPrefix("（") && s.hasSuffix("）")) ||
           (s.hasPrefix("[") && s.hasSuffix("]")) {
            s = String(s.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
        } else {
            break
        }
    }
    return s.trimmingCharacters(in: CharacterSet(charactersIn: ",， "))
}

func stripPermissionShortcutBadge(_ raw: String) -> (base: String, hasAllowBadge: Bool, hasDenyBadge: Bool) {
    let norm = normalizeButtonInlineSpaces(raw)
    guard !norm.isEmpty, norm.count <= 140 else { return (norm, false, false) }

    let ns = norm as NSString
    let fullRange = NSRange(location: 0, length: ns.length)
    if let dm = denyShortcutSuffixRegex.firstMatch(in: norm, options: [], range: fullRange),
       dm.range.location > 0 {
        let prefix = ns.substring(to: dm.range.location)
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: ",，"))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let flatBase = normalizeButtonInlineSpaces(prefix.replacingOccurrences(of: "\n", with: " "))
        if !flatBase.isEmpty {
            return (flatBase, false, true)
        }
    }
    if let am = allowShortcutSuffixRegex.firstMatch(in: norm, options: [], range: fullRange),
       am.range.location > 0 {
        let prefix = ns.substring(to: am.range.location)
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: ",，"))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let flatBase = normalizeButtonInlineSpaces(prefix.replacingOccurrences(of: "\n", with: " "))
        if !flatBase.isEmpty {
            return (flatBase, true, false)
        }
    }
    let flat = normalizeButtonInlineSpaces(norm.replacingOccurrences(of: "\n", with: " "))
    return (flat, false, false)
}

private struct ParsedButtonCandidate {
    let display: String
    let base: String
    let baseLower: String
    let hasAllowBadge: Bool
    let hasDenyBadge: Bool
}

private func buildParsedButtonCandidates(_ input: ButtonEvalInput) -> (candidates: [ParsedButtonCandidate], childHasAllowBadge: Bool, childHasDenyBadge: Bool) {
    var childSemanticParts: [String] = []
    var childDisplayParts: [String] = []
    var childAllowBadge = false
    var childDenyBadge = false

    for ct in input.childTexts {
        let flat = normalizeButtonInlineSpaces(ct.replacingOccurrences(of: "\n", with: " "))
        guard !flat.isEmpty else { continue }
        childDisplayParts.append(flat)
        let tok = unwrapBadgeBrackets(flat).lowercased()
        if pureDenyShortcutBadgeTokensLower.contains(tok) {
            childDenyBadge = true
            continue
        }
        if pureAllowShortcutBadgeTokensLower.contains(tok) {
            childAllowBadge = true
            continue
        }
        if pureModifierBadgeTokensLower.contains(tok) {
            continue
        }
        childSemanticParts.append(flat)
    }

    var out: [ParsedButtonCandidate] = []
    func appendRaw(_ raw: String, extraAllowBadge: Bool, extraDenyBadge: Bool, overrideDisplay: String? = nil) {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let (base, aBadge, dBadge) = stripPermissionShortcutBadge(trimmed)
        guard !base.isEmpty else { return }
        let disp = overrideDisplay ?? normalizeButtonInlineSpaces(trimmed.replacingOccurrences(of: "\n", with: " "))
        let lower = base.lowercased()
        if !out.contains(where: { $0.baseLower == lower && $0.hasAllowBadge == (aBadge || extraAllowBadge) && $0.hasDenyBadge == (dBadge || extraDenyBadge) }) {
            out.append(ParsedButtonCandidate(
                display: disp,
                base: base,
                baseLower: lower,
                hasAllowBadge: aBadge || extraAllowBadge,
                hasDenyBadge: dBadge || extraDenyBadge
            ))
        }
    }

    appendRaw(input.title, extraAllowBadge: childAllowBadge, extraDenyBadge: childDenyBadge)
    if input.desc != input.title {
        appendRaw(input.desc, extraAllowBadge: childAllowBadge, extraDenyBadge: childDenyBadge)
    }
    if !childSemanticParts.isEmpty {
        let joinedSemantic = childSemanticParts.joined(separator: " ")
        let joinedDisplay = childDisplayParts.joined(separator: " ")
        appendRaw(joinedSemantic, extraAllowBadge: childAllowBadge, extraDenyBadge: childDenyBadge, overrideDisplay: joinedDisplay)
    }
    return (out, childAllowBadge, childDenyBadge)
}

func isExcludedNonConfirmationButton(_ input: ButtonEvalInput) -> Bool {
    if !input.enabled || input.role != "AXButton" || input.isSettingsWindow || input.insideUserMessage {
        return true
    }
    let id = input.ident
    if !id.isEmpty {
        if id.hasPrefix("sidebar.")
            || id.localizedCaseInsensitiveContains("userMessage")
            || id == composerInputId
            || id == sendButtonId
            || id == micButtonId
            || id == stopButtonId
            || id == retryButtonId
            || id == settingsSearchFieldId
            || id == "chatInput.queuedPrompt.sendButton"
            || id == "chat.scrollToBottomButton"
            || id == "copy-button"
            || id.hasPrefix("copy-button-")
            || id == "thumb-up-unselected"
            || id == "thumb-down-unselected"
            || id == "thumb-up-selected"
            || id == "thumb-down-selected"
            || id == "report-legal-issue"
            || id.hasPrefix("chatInput.")
            || id.hasPrefix("composer.")
            || id.hasPrefix("toolbar.")
            || id.contains("expand_button") {
            return true
        }
    }
    let primary = (input.title.isEmpty ? input.desc : input.title).trimmingCharacters(in: .whitespacesAndNewlines)
    if !primary.isEmpty {
        if isStopButton(primary, ident: id) || isSendButton(primary, ident: id) || isRetryButton(primary, ident: id) {
            return true
        }
    }
    return false
}

func isDenyConfirmationButton(_ input: ButtonEvalInput) -> Bool {
    guard input.enabled, input.role == "AXButton", !input.isSettingsWindow, !input.insideUserMessage else { return false }
    let id = input.ident
    if !id.isEmpty {
        if id.hasPrefix("sidebar.") || id.localizedCaseInsensitiveContains("userMessage") {
            return false
        }
        if knownDenyButtonIds.contains(id) || knownDenyButtonIds.contains(where: { $0.caseInsensitiveCompare(id) == .orderedSame }) {
            return true
        }
    }
    let (cands, _, childHasDenyBadge) = buildParsedButtonCandidates(input)
    if childHasDenyBadge {
        return true
    }
    for c in cands {
        if tombstoneConsentStatusLower.contains(c.baseLower) {
            return false
        }
        if c.hasDenyBadge || exactDenyConfirmationLabelsLower.contains(c.baseLower) {
            return true
        }
    }
    return false
}

func evaluateAllowConfirmationButton(
    _ input: ButtonEvalInput,
    customAllowNeedles: [String] = allowNeedles,
    allowFolderVerbs: Bool = false
) -> AllowMatchResult {
    if isExcludedNonConfirmationButton(input) {
        return AllowMatchResult(matched: false, displayLabel: "", priority: 0)
    }
    if isDenyConfirmationButton(input) {
        return AllowMatchResult(matched: false, displayLabel: "", priority: 0)
    }

    let (cands, childHasAllowBadge, childHasDenyBadge) = buildParsedButtonCandidates(input)
    if childHasDenyBadge {
        return AllowMatchResult(matched: false, displayLabel: "", priority: 0)
    }

    for c in cands {
        if tombstoneConsentStatusLower.contains(c.baseLower) {
            return AllowMatchResult(matched: false, displayLabel: "", priority: 0)
        }
        if c.display.count <= 140 && denyWords.contains(where: { c.display.localizedCaseInsensitiveContains($0) || c.base.localizedCaseInsensitiveContains($0) }) {
            return AllowMatchResult(matched: false, displayLabel: "", priority: 0)
        }
    }

    let id = input.ident
    if !id.isEmpty && knownDirectAllowButtonIds.contains(id) {
        let disp = cands.first?.display ?? id
        return AllowMatchResult(matched: true, displayLabel: disp, priority: 190)
    }

    if input.inSheetContext && id == "action-button-1" {
        if let c = cands.first(where: {
            primaryAllowConfirmationLabelsLower.contains($0.baseLower)
                || conditionalContinueAllowLabelsLower.contains($0.baseLower)
                || (allowFolderVerbs && folderSheetExtraAllowLabelsLower.contains($0.baseLower))
        }) {
            return AllowMatchResult(matched: true, displayLabel: c.display, priority: 185)
        }
    }

    for c in cands where c.display.count <= 140 {
        let badgeBonus = (c.hasAllowBadge || childHasAllowBadge) ? 100 : 0
        if primaryAllowConfirmationLabelsLower.contains(c.baseLower) {
            let tier: Int
            if c.baseLower == "允许一次" || c.baseLower == "允許一次" || c.baseLower == "allow once" {
                tier = 45
            } else {
                tier = 55
            }
            return AllowMatchResult(matched: true, displayLabel: c.display, priority: tier + badgeBonus)
        }
        if allowFolderVerbs && input.inSheetContext && folderSheetExtraAllowLabelsLower.contains(c.baseLower) {
            return AllowMatchResult(matched: true, displayLabel: c.display, priority: 50 + badgeBonus)
        }
        if conditionalContinueAllowLabelsLower.contains(c.baseLower) {
            if c.hasAllowBadge || childHasAllowBadge || input.hasPairedDenySibling {
                return AllowMatchResult(matched: true, displayLabel: c.display, priority: 30 + badgeBonus)
            }
        }
    }

    // 向下兼容旧版 Command Return 长后缀及用户自定义 ALLOW_NEEDLE
    for rawNeedle in customAllowNeedles {
        let needle = normalizeButtonInlineSpaces(rawNeedle)
        guard !needle.isEmpty else { continue }
        let needleLower = needle.lowercased()
        let hasExplicitShortcutCue = needleLower.contains("command return")
            || needleLower.contains("keyboard shortcut")
            || needle.contains("键盘快捷键")
            || needle.contains("鍵盤快捷鍵")
            || needle.contains("⌘")

        for c in cands where c.display.count <= 140 {
            if hasExplicitShortcutCue {
                if c.display.contains(needle) {
                    return AllowMatchResult(matched: true, displayLabel: c.display, priority: 140)
                }
            } else if conditionalContinueAllowLabelsLower.contains(needleLower) {
                if (c.hasAllowBadge || childHasAllowBadge || input.hasPairedDenySibling) && c.baseLower == needleLower {
                    return AllowMatchResult(matched: true, displayLabel: c.display, priority: 35)
                }
            } else if c.display == needle || c.base == needle {
                return AllowMatchResult(matched: true, displayLabel: c.display, priority: 60)
            }
        }
    }

    return AllowMatchResult(matched: false, displayLabel: "", priority: 0)
}

func isAllowConfirmationButton(
    _ input: ButtonEvalInput,
    customAllowNeedles: [String] = allowNeedles,
    allowFolderVerbs: Bool = false
) -> Bool {
    return evaluateAllowConfirmationButton(input, customAllowNeedles: customAllowNeedles, allowFolderVerbs: allowFolderVerbs).matched
}

func copyButtonChildStaticTexts(_ el: AXUIElement, maxNodes: Int = 8, maxDepth: Int = 2) -> [String] {
    var texts: [String] = []
    var visited = 0
    func walk(_ node: AXUIElement, _ depth: Int) {
        if depth > maxDepth || visited >= maxNodes { return }
        guard let kids = attr(node, "AXChildren") as? [AXUIElement], !kids.isEmpty else { return }
        for k in kids.prefix(maxNodes) {
            if visited >= maxNodes { break }
            visited += 1
            let (role, _, err) = copyRoleAndId(k)
            if err != .success { continue }
            if role == "AXStaticText" {
                let t = copyStaticText(k).trimmingCharacters(in: .whitespacesAndNewlines)
                if !t.isEmpty { texts.append(t) }
            } else if depth < maxDepth && (role == "AXGroup" || role == "AXLayoutArea") {
                walk(k, depth + 1)
            }
        }
    }
    walk(el, 1)
    return texts
}

func makeAXButtonEvalInput(
    _ el: AXUIElement,
    role: String = "AXButton",
    ident: String,
    title: String,
    desc: String,
    inMessagesContext: Bool,
    inSheetContext: Bool = false,
    insideUserMessage: Bool = false,
    isSettingsWindow: Bool = false,
    hasPairedDenySibling: Bool = false
) -> ButtonEvalInput {
    let enabled = isElementEnabled(el)
    let tLen = title.trimmingCharacters(in: .whitespacesAndNewlines).count
    let dLen = desc.trimmingCharacters(in: .whitespacesAndNewlines).count
    let childTexts: [String]
    if enabled && max(tLen, dLen) <= 64 && !ident.hasPrefix("sidebar.") && !ident.localizedCaseInsensitiveContains("userMessage") && !ident.hasPrefix("copy-button") {
        childTexts = copyButtonChildStaticTexts(el)
    } else {
        childTexts = []
    }
    return ButtonEvalInput(
        role: role,
        ident: ident,
        enabled: enabled,
        title: title,
        desc: desc,
        childTexts: childTexts,
        inMessagesContext: inMessagesContext,
        inSheetContext: inSheetContext,
        insideUserMessage: insideUserMessage,
        isSettingsWindow: isSettingsWindow,
        hasPairedDenySibling: hasPairedDenySibling
    )
}

func normalizeSessionKey(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    for prefix in ["Gemini - ", "Gemini – ", "Gemini — "] where s.hasPrefix(prefix) {
        s = String(s.dropFirst(prefix.count))
        break
    }
    let statusSuffixes = [
        "，需要注意", ", Needs attention", "，Needs attention",
        "，进行中", ", 进行中", ", In progress", "，In progress",
        "，失败", ", Failed", "，Failed",
        "，未读", ", Unread", "，Unread",
        "，准备就绪", ", Ready", "，Ready", "，就绪",
        "，已固定", ", 已固定", ", Pinned", "，Pinned",
        "，将在恢复联网后发送", ", Sending when back online"
    ]
    var strippedAny = true
    while strippedAny {
        strippedAny = false
        let trimmedCur = s.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmedCur != s { s = trimmedCur }
        let lowerS = s.lowercased()
        for suf in statusSuffixes where lowerS.hasSuffix(suf.lowercased()) {
            s = String(s.dropLast(suf.count))
            strippedAny = true
            break
        }
    }
    if ((s.hasPrefix("“") && s.hasSuffix("”")) || (s.hasPrefix("\"") && s.hasSuffix("\""))) && s.count >= 2 {
        s = String(s.dropFirst().dropLast())
    }
    return s.trimmingCharacters(in: .whitespacesAndNewlines)
}

func isSidebarInProgress(_ raw: String) -> Bool {
    let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    let lower = s.lowercased()
    return s.hasSuffix("，进行中")
        || s.hasSuffix(", 进行中")
        || lower.hasSuffix(", in progress")
        || lower.hasSuffix("，in progress")
}

func hasAutoTagMarker(_ rawTitle: String) -> Bool {
    guard !autoTagTitlePrefixes.isEmpty, !autoTagNeedles.isEmpty else { return false }
    let norm = normalizeSessionKey(rawTitle)
    guard !norm.isEmpty else { return false }
    guard autoTagTitlePrefixes.contains(where: { norm.hasPrefix($0) }) else { return false }
    return autoTagNeedles.contains(where: { norm.localizedCaseInsensitiveContains($0) })
}

func isRelayFilePaused(fm: FileManager = .default, paths: [String] = [relayStopPath, endlessRelayPausePath, autoStopPath]) -> Bool {
    return paths.contains(where: { fm.fileExists(atPath: $0) })
}

func isAutoTagRuntimeEnabled(filePaused: Bool = isRelayFilePaused()) -> Bool {
    return autoTagContinueEnabled && !filePaused
}

func isAutoContinueAllowedTitle(_ rawTitle: String, filePaused: Bool = isRelayFilePaused()) -> Bool {
    if !isAutoTagRuntimeEnabled(filePaused: filePaused) && hasAutoTagMarker(rawTitle) {
        return false
    }
    if autoContinueTitlePrefixes.isEmpty { return true }
    let norm = normalizeSessionKey(rawTitle)
    guard !norm.isEmpty else { return false }
    return autoContinueTitlePrefixes.contains(where: { norm.hasPrefix($0) })
}

func isLimitResumeAllowedTitle(_ rawTitle: String, filePaused: Bool = isRelayFilePaused()) -> Bool {
    if !isAutoTagRuntimeEnabled(filePaused: filePaused) && hasAutoTagMarker(rawTitle) {
        return false
    }
    if limitResumePrefixes.isEmpty { return false }
    let norm = normalizeSessionKey(rawTitle)
    guard !norm.isEmpty else { return false }
    return limitResumePrefixes.contains(where: { norm.hasPrefix($0) })
}

func isAutoTagAllowedTitle(_ rawTitle: String, filePaused: Bool = isRelayFilePaused()) -> Bool {
    return isAutoTagRuntimeEnabled(filePaused: filePaused) && hasAutoTagMarker(rawTitle)
}

func isSwitchTargetMatched(
    targetCid: String,
    targetRk: String,
    windowTitle: String,
    selectedSidebarId: String?,
    selectedSidebarTitle: String
) -> Bool {
    let normWin = normalizeSessionKey(windowTitle)
    if !normWin.isEmpty && normWin != "Gemini" {
        return normWin == targetRk
    }
    if let selSid = selectedSidebarId, !selSid.isEmpty {
        return selSid == targetCid
    }
    if !selectedSidebarTitle.isEmpty {
        return selectedSidebarTitle == targetRk
    }
    return false
}

private let terminalArchivedTitlePrefixes = ["[已完成]", "[已废弃]", "[已归档]", "[已取消]"]

func isTerminalArchivedSessionTitle(_ rawTitle: String) -> Bool {
    let norm = normalizeSessionKey(rawTitle)
    guard !norm.isEmpty else { return false }
    return terminalArchivedTitlePrefixes.contains(where: { norm.hasPrefix($0) })
}

func isRemoteReconnectAllowedTitle(_ rawTitle: String, prefixes: [String] = remoteReconnectTitlePrefixes) -> Bool {
    guard remoteReconnectEnabled, !prefixes.isEmpty else { return false }
    let norm = normalizeSessionKey(rawTitle)
    guard !norm.isEmpty else { return false }
    if prefixes.contains(where: { let p = $0.lowercased(); return p == "*" || p == "all" || p == "any" }) {
        return true
    }
    return prefixes.contains(where: { norm.hasPrefix($0) })
}

func isAssistantReconnectAllowedTitle(_ rawTitle: String, prefixes: [String] = assistantReconnectTitlePrefixes) -> Bool {
    guard !prefixes.isEmpty else { return false }
    let norm = normalizeSessionKey(rawTitle)
    guard !norm.isEmpty else { return false }
    if prefixes.contains(where: { let p = $0.lowercased(); return p == "*" || p == "all" || p == "any" }) {
        return !isTerminalArchivedSessionTitle(rawTitle)
    }
    return prefixes.contains(where: { norm.hasPrefix($0) })
}

private let remoteReconnectMetaDiscussionHints = [
    "如果我发", "检测到这个关键字", "REMOTE_RECONNECT",
    "假设我发", "需求讨论", "测试关键字", "匹配关键字"
]

func matchRemoteReconnectTrigger(latestUserText: String, latestUserIdent: String) -> String? {
    _ = latestUserIdent
    guard remoteReconnectEnabled else { return nil }
    let trimmed = latestUserText.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return nil }

    let selfReply = remoteReconnectText.trimmingCharacters(in: .whitespacesAndNewlines)
    let assistReply = assistantReconnectText.trimmingCharacters(in: .whitespacesAndNewlines)
    let contReply = autoContinueText.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.caseInsensitiveCompare(selfReply) == .orderedSame
        || (!assistReply.isEmpty && trimmed.caseInsensitiveCompare(assistReply) == .orderedSame)
        || trimmed == "连接上了，请继续"
        || trimmed == "连接上了,请继续"
        || trimmed == "现在连上了"
        || trimmed == "继续"
        || trimmed.caseInsensitiveCompare(contReply) == .orderedSame {
        return nil
    }

    if remoteReconnectMaxMsgLen > 0 && trimmed.count > remoteReconnectMaxMsgLen {
        return nil
    }
    if remoteReconnectMetaDiscussionHints.contains(where: { trimmed.localizedCaseInsensitiveContains($0) }) {
        return nil
    }

    for needle in remoteReconnectNeedles {
        if trimmed.localizedCaseInsensitiveContains(needle) {
            return needle
        }
    }
    return nil
}

func isRemoteRestartAllowedTitle(_ rawTitle: String, prefixes: [String] = remoteRestartTitlePrefixes) -> Bool {
    guard !prefixes.isEmpty else { return false }
    let key = normalizeSessionKey(rawTitle)
    guard !key.isEmpty else { return false }
    if prefixes.contains("*") { return true }
    return prefixes.contains(where: { key.hasPrefix($0) })
}

let remoteRestartMetaDiscussionHints: [String] = [
    "加一个", "新增", "开发", "实现", "需求", "功能",
    "如果我发", "检测到", "关键词", "关键字", "REMOTE_RESTART",
    "配置", "代码", "测试", "文档", "脚本", "机制", "策略", "规则"
]

func matchRemoteRestartTrigger(latestUserText: String, latestUserIdent: String) -> String? {
    _ = latestUserIdent
    guard remoteRestartEnabled else { return nil }
    let trimmed = latestUserText.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return nil }

    let restartReply = remoteRestartReplyText.trimmingCharacters(in: .whitespacesAndNewlines)
    let reconnectReply = remoteReconnectText.trimmingCharacters(in: .whitespacesAndNewlines)
    let assistReply = assistantReconnectText.trimmingCharacters(in: .whitespacesAndNewlines)
    let contReply = autoContinueText.trimmingCharacters(in: .whitespacesAndNewlines)
    if (!restartReply.isEmpty && trimmed.caseInsensitiveCompare(restartReply) == .orderedSame)
        || (!reconnectReply.isEmpty && trimmed.caseInsensitiveCompare(reconnectReply) == .orderedSame)
        || (!assistReply.isEmpty && trimmed.caseInsensitiveCompare(assistReply) == .orderedSame)
        || (!contReply.isEmpty && trimmed.caseInsensitiveCompare(contReply) == .orderedSame)
        || trimmed.localizedCaseInsensitiveContains("Gemini 已重启")
        || trimmed.localizedCaseInsensitiveContains("已重启")
        || trimmed == "连接上了"
        || trimmed == "连接上了，请继续"
        || trimmed == "连接上了,请继续"
        || trimmed == "现在连上了"
        || trimmed == "继续" {
        return nil
    }

    if remoteRestartMaxMsgLen > 0 && trimmed.count > remoteRestartMaxMsgLen {
        return nil
    }
    if remoteRestartMetaDiscussionHints.contains(where: { trimmed.localizedCaseInsensitiveContains($0) }) {
        return nil
    }

    for needle in remoteRestartNeedles {
        if trimmed.localizedCaseInsensitiveContains(needle) {
            return needle
        }
    }
    return nil
}

func matchMgmtRelayTrigger(latestUserText: String, maxLen: Int = 36) -> String? {
    let trimSet = CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "!！?？。.~～,，、"))
    let cleaned = latestUserText.trimmingCharacters(in: trimSet)
    guard !cleaned.isEmpty, cleaned.count <= maxLen else { return nil }
    let candidates = [
        "一键relay",
        "一键 relay",
        "管理接力",
        "管理relay",
        "管理 relay",
        "/relay",
        "relay交接",
        "接力交接",
    ]
    let lower = cleaned.lowercased()
    for cand in candidates {
        if lower == cand.lowercased() {
            return cand
        }
    }
    return nil
}

let leafRoles: Set<String> = [
    "AXStaticText", "AXImage", "AXScrollBar", "AXValueIndicator",
    "AXSlider", "AXProgressIndicator", "AXBusyIndicator", "AXSplitter",
    "AXRuler", "AXMenuBar", "AXMenuBarItem", "AXMenu", "AXMenuItem", "AXToolbar",
    "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXComboBox",
    "AXIncrementor", "AXTextField", "AXTextArea", "AXLink", "AXColumn"
]

struct WindowScan {
    var allowButtons: [(AXUIElement, String)] = []
    var flaggedSessions: [(AXUIElement, String, String, CGPoint)] = []
    var continueWatchSessions: [(AXUIElement, String, String, CGPoint)] = []
    var sweepCandidateSessions: [(AXUIElement, String, String, CGPoint)] = []
    var autoTagIdleSessions: [(AXUIElement, String, String, CGPoint)] = []
    var remoteReconnectSessions: [(AXUIElement, String, String, CGPoint)] = []
    var inProgressConvIds: Set<String> = []
    var sidebarTitleMap: [String: String] = [:]
    var selectedSidebarId: String? = nil
    var selectedSidebarTitle: String = ""
    var visited: Int = 0
    var usedVisibleRows: Bool = false
    var timedOut: Bool = false
    var isSettingsWindow: Bool = false
    var isStreaming: Bool = false
    var errorReason: String? = nil
    var hasDenyError: Bool = false
    var denyIsQuota: Bool = false
    var quotaBannerText: String = ""
    var resumeCandidates: [(AXUIElement, String, String, CGPoint)] = []
    var composerInput: AXUIElement? = nil
    var composerInputIsExact: Bool = false
    var sendButton: AXUIElement? = nil
    var stopButton: AXUIElement? = nil
    var retryButton: AXUIElement? = nil
    var retryButtonIsExact: Bool = false
    var scrollToBottomButton: AXUIElement? = nil
    var rowsChecked: Int = 0
    var textRowsChecked: Int = 0
    var invalidRowsHit: Int = 0
    var isRemoteSynced: Bool = false
    var latestTextSample: String = ""
    var latestUserText: String = ""
    var latestUserIdent: String = ""
    var assistantReconnectReason: String? = nil
    var latestAssistantText: String = ""
    var latestAssistantHasCompletedFooter: Bool = false
    var streamingAssistantReconnectReason: String? = nil
}

// ---- 多账号与已授权文件夹静默解析（account_config protobuf + plist Security-Scoped Bookmarks） ----

func canonicalizeMountPath(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return "" }
    let expanded: String
    if trimmed == "~" {
        expanded = home
    } else if trimmed.hasPrefix("~/") {
        expanded = home + String(trimmed.dropFirst(1))
    } else {
        expanded = (trimmed as NSString).expandingTildeInPath
    }
    guard !expanded.isEmpty else { return "" }
    let url = URL(fileURLWithPath: expanded).standardizedFileURL
    let resolved = url.resolvingSymlinksInPath().path
    if resolved.count > 1 && resolved.hasSuffix("/") {
        return String(resolved.dropLast())
    }
    return resolved
}

func isMountPath(_ targetCanonical: String, under rootCanonical: String) -> Bool {
    guard !targetCanonical.isEmpty, !rootCanonical.isEmpty else { return false }
    if targetCanonical == rootCanonical { return true }
    let prefix = rootCanonical == "/" ? "/" : rootCanonical + "/"
    return targetCanonical.hasPrefix(prefix)
}

func readProtobufVarint(_ bytes: [UInt8], offset: inout Int) -> UInt64? {
    var result: UInt64 = 0
    var shift: UInt64 = 0
    while offset < bytes.count {
        let byte = bytes[offset]
        offset += 1
        if shift == 63 && byte > 1 {
            return nil
        }
        result |= UInt64(byte & 0x7F) << shift
        if (byte & 0x80) == 0 {
            return result
        }
        shift += 7
        if shift > 63 {
            return nil
        }
    }
    return nil
}

/// 解析 Gemini.app `account_config`（protobuf `argo.auth.AccountManagerConfig`）中的 field 4 (`active_user_alias`)。
func parseActiveUserAliasFromAccountConfigData(_ data: Data) -> String? {
    let bytes = [UInt8](data)
    var offset = 0
    var activeAlias: String? = nil

    while offset < bytes.count {
        guard let tag = readProtobufVarint(bytes, offset: &offset) else { return nil }
        let fieldNumber = tag >> 3
        let wireType = tag & 0x7
        guard fieldNumber > 0 else { return nil }

        switch wireType {
        case 0:
            guard readProtobufVarint(bytes, offset: &offset) != nil else { return nil }
        case 1:
            guard bytes.count - offset >= 8 else { return nil }
            offset += 8
        case 2:
            guard let lenU64 = readProtobufVarint(bytes, offset: &offset),
                  lenU64 <= UInt64(bytes.count - offset) else { return nil }
            let len = Int(lenU64)
            let start = offset
            offset += len
            if fieldNumber == 4 {
                if len == 0 {
                    activeAlias = nil
                } else {
                    guard let raw = String(bytes: bytes[start..<offset], encoding: .utf8) else { return nil }
                    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !trimmed.isEmpty,
                          trimmed == raw,
                          trimmed.unicodeScalars.allSatisfy({ $0.value >= 0x21 && $0.value <= 0x7E }) else {
                        return nil
                    }
                    activeAlias = trimmed
                }
            }
        case 5:
            guard bytes.count - offset >= 4 else { return nil }
            offset += 4
        default:
            return nil
        }
    }
    return activeAlias
}

func resolveActiveUserAlias(
    accountConfigPathOverride: String? = nil,
    envAliasOverride: String? = nil
) -> String? {
    let env = ProcessInfo.processInfo.environment
    if let raw = (envAliasOverride ?? env["GEMINI_ALLOW_USER_ALIAS"])?.trimmingCharacters(in: .whitespacesAndNewlines),
       !raw.isEmpty {
        return raw
    }
    let cfgPath: String? = {
        if let ov = accountConfigPathOverride {
            let t = ov.trimmingCharacters(in: .whitespacesAndNewlines)
            return t.isEmpty ? nil : canonicalizeMountPath(t)
        }
        if let customCfg = env["GEMINI_ALLOW_ACCOUNT_CONFIG"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !customCfg.isEmpty {
            return canonicalizeMountPath(customCfg)
        }
        if let customPlist = env["GEMINI_ALLOW_PLIST"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !customPlist.isEmpty {
            return nil
        }
        return home + "/Library/Application Support/com.google.GeminiMacOS/account_config"
    }()
    guard let p = cfgPath,
          let data = try? Data(contentsOf: URL(fileURLWithPath: p)),
          let alias = parseActiveUserAliasFromAccountConfigData(data) else {
        return nil
    }
    return alias
}

func geminiPreferencesPlistPath(override: String? = nil) -> String {
    if let ov = override?.trimmingCharacters(in: .whitespacesAndNewlines), !ov.isEmpty {
        return canonicalizeMountPath(ov)
    }
    if let envP = ProcessInfo.processInfo.environment["GEMINI_ALLOW_PLIST"]?.trimmingCharacters(in: .whitespacesAndNewlines),
       !envP.isEmpty {
        return canonicalizeMountPath(envP)
    }
    return home + "/Library/Preferences/com.google.GeminiMacOS.plist"
}

func readAuthorizedConnectedFolders(
    plistPathOverride: String? = nil,
    activeUserAlias: String? = resolveActiveUserAlias()
) -> [String] {
    let pPath = geminiPreferencesPlistPath(override: plistPathOverride)
    guard let dict = NSDictionary(contentsOfFile: pPath) else { return [] }
    let suffix = "_connected_folders_bookmarks"
    var bookmarkDicts: [[String: Data]] = []

    if let alias = activeUserAlias, !alias.isEmpty {
        if let bms = dict[alias + suffix] as? [String: Data] {
            bookmarkDicts.append(bms)
        }
    } else {
        let keys = (dict.allKeys as? [String] ?? []).sorted()
        for key in keys {
            let isBmKey = (key.count > suffix.count && key.hasSuffix(suffix)) || key == "connected_folders_bookmarks"
            guard isBmKey, let bms = dict[key] as? [String: Data] else { continue }
            bookmarkDicts.append(bms)
        }
    }

    var paths: Set<String> = []
    for bms in bookmarkDicts {
        for (_, data) in bms {
            var isStale = false
            if let url = try? URL(
                resolvingBookmarkData: data,
                options: [.withoutUI, .withoutMounting],
                relativeTo: nil,
                bookmarkDataIsStale: &isStale
            ), !isStale {
                let p = canonicalizeMountPath(url.path)
                if !p.isEmpty && p != "/" { paths.insert(p) }
            } else if let vals = URL.resourceValues(forKeys: [.pathKey], fromBookmarkData: data),
                      let rawPath = vals.path, !rawPath.isEmpty {
                let p = canonicalizeMountPath(rawPath)
                if !p.isEmpty && p != "/" && FileManager.default.fileExists(atPath: p) {
                    paths.insert(p)
                }
            }
        }
    }
    if plistPathOverride != nil || ProcessInfo.processInfo.environment["GEMINI_ALLOW_PLIST"] != nil,
       let testArr = dict["test_connected_folders"] as? [String] {
        for raw in testArr {
            let p = canonicalizeMountPath(raw)
            if !p.isEmpty && p != "/" { paths.insert(p) }
        }
    }
    return paths.sorted()
}

func findBestAuthorizedMount(targetPath: String, authorizedRoots: [String]) -> String? {
    let targetCanon = canonicalizeMountPath(targetPath)
    guard !targetCanon.isEmpty else { return nil }
    var best: String? = nil
    for raw in authorizedRoots {
        let r = canonicalizeMountPath(raw)
        guard isMountPath(targetCanon, under: r) else { continue }
        if best == nil || r.count > best!.count {
            best = r
        }
    }
    return best
}

struct ConversationWatermark: Equatable {
    let chatUuid: String
    let robinId: String
    let lastUpdatedTime: Double
    let maxMsgIdx: Int
    let latestIsUserTurn: Bool
    let latestByteSize: Int
    let latestCreatedTime: Double
    let latestShortUserTurnIdx: Int?
    let latestShortUserByteSize: Int
    let reindexEpoch: Int
    let metadataOnlyReconnect: Bool

    init(
        chatUuid: String,
        robinId: String,
        lastUpdatedTime: Double,
        maxMsgIdx: Int,
        latestIsUserTurn: Bool,
        latestByteSize: Int,
        latestCreatedTime: Double,
        latestShortUserTurnIdx: Int?,
        latestShortUserByteSize: Int,
        reindexEpoch: Int = 0,
        metadataOnlyReconnect: Bool = false
    ) {
        self.chatUuid = chatUuid
        self.robinId = robinId
        self.lastUpdatedTime = lastUpdatedTime
        self.maxMsgIdx = maxMsgIdx
        self.latestIsUserTurn = latestIsUserTurn
        self.latestByteSize = latestByteSize
        self.latestCreatedTime = latestCreatedTime
        self.latestShortUserTurnIdx = latestShortUserTurnIdx
        self.latestShortUserByteSize = latestShortUserByteSize
        self.reindexEpoch = reindexEpoch
        self.metadataOnlyReconnect = metadataOnlyReconnect
    }

    var token: String {
        let updDeci = Int((lastUpdatedTime * 10.0).rounded())
        return "\(maxMsgIdx)|\(updDeci)|\(latestIsUserTurn ? 1 : 0)|\(latestByteSize)"
    }

    var reconnectToken: String? {
        if let sIdx = latestShortUserTurnIdx {
            return reindexEpoch > 0 ? "short:\(sIdx)#\(reindexEpoch)" : "short:\(sIdx)"
        }
        if metadataOnlyReconnect && lastUpdatedTime > 0 {
            let updDeci = Int((lastUpdatedTime * 10.0).rounded())
            return "meta:\(updDeci)"
        }
        return nil
    }
}

func preferredSidebarIdForChat(uuid: String, robinId: String) -> String {
    if uuid.hasPrefix("c_") { return "sidebar.conversation.\(uuid)" }
    if !robinId.isEmpty { return "sidebar.conversation.\(robinId)" }
    return "sidebar.conversation.\(uuid)"
}

func shouldLogRemoteActivityEvent(
    prev: (idx: Int, bytes: Int, time: Date)?,
    idx: Int,
    isUserTurn: Bool,
    bytes: Int,
    hasShortTurn: Bool,
    now: Date
) -> Bool {
    guard let p = prev else { return true }
    if p.idx != idx || isUserTurn || hasShortTurn { return true }
    if (bytes - p.bytes) >= 8192 { return true }
    if now.timeIntervalSince(p.time) >= 10.0 { return true }
    return false
}

final class ChatStoreMetaObserver {
    private let geminiCacheBase: String
    private var lastRefreshTime: Date = .distantPast
    private let refreshIntervalSec: TimeInterval
    private var hasSeededInitial = false
    private var lastSeenRemoteSyncMsgIdx: [String: Int] = [:]
    private var lastTriggeredShortUserIdxBySidebarId: [String: Int] = [:]
    private var lastLoggedActivityBySid: [String: (idx: Int, bytes: Int, time: Date)] = [:]

    var robinToSidebarId: [String: String] = [:]
    var remoteSyncedSidebarIds: Set<String> = []
    var titleKeyToSidebarId: [String: String] = [:]
    var latestMsgIdxBySidebarId: [String: Int] = [:]
    var bootMaxMsgIdxBySidebarId: [String: Int] = [:]
    var bootLastUpdatedBySidebarId: [String: Double] = [:]
    var latestLastUpdatedBySidebarId: [String: Double] = [:]
    var latestCreatedTimeBySidebarId: [String: Double] = [:]
    var latestByteSizeBySidebarId: [String: Int] = [:]
    var reindexEpochBySidebarId: [String: Int] = [:]
    var watermarksBySidebarId: [String: ConversationWatermark] = [:]
    var remoteActivityConvIds: Set<String> = []
    var remoteNewTurnConvIds: Set<String> = []
    var remoteUserShortTurnConvIds: Set<String> = []
    var completedAssistantTurnConvIds: Set<String> = []

    init(cacheBase: String = home + "/Library/Caches/com.google.GeminiMacOS/Gemini", refreshIntervalSec: TimeInterval = 2.0) {
        self.geminiCacheBase = cacheBase
        self.refreshIntervalSec = refreshIntervalSec
    }

    func takeRemoteActivityConvIds() -> Set<String> {
        let ids = remoteActivityConvIds
        remoteActivityConvIds.removeAll()
        return ids
    }

    func takeRemoteNewTurnConvIds() -> Set<String> {
        let ids = remoteNewTurnConvIds
        remoteNewTurnConvIds.removeAll()
        return ids
    }

    func takeRemoteUserShortTurnConvIds() -> Set<String> {
        let ids = remoteUserShortTurnConvIds
        remoteUserShortTurnConvIds.removeAll()
        return ids
    }

    func takeCompletedAssistantTurnConvIds() -> Set<String> {
        let ids = completedAssistantTurnConvIds
        completedAssistantTurnConvIds.removeAll()
        return ids
    }

    func discoverWatchedStorePaths() -> [String] {
        return discoverStorePaths()
    }

    func watermarkToken(for sidebarId: String) -> String? {
        return watermarksBySidebarId[sidebarId]?.token
    }

    func reconnectWatermarkToken(for sidebarId: String) -> String? {
        return watermarksBySidebarId[sidebarId]?.reconnectToken
    }

    func shouldInspectForReconnect(sidebarId: String, hasUnreadBadge: Bool, lastInspectedWatermark: String?) -> Bool {
        if let wm = watermarksBySidebarId[sidebarId] {
            if wm.metadataOnlyReconnect {
                let bootUpd = bootLastUpdatedBySidebarId[sidebarId] ?? 0
                guard wm.lastUpdatedTime > bootUpd + 0.5 else { return false }
                guard let rTok = wm.reconnectToken else { return false }
                return rTok != lastInspectedWatermark
            }
            let bootMax = bootMaxMsgIdxBySidebarId[sidebarId] ?? Int.min
            guard wm.maxMsgIdx > bootMax else { return false }
            guard let shortIdx = wm.latestShortUserTurnIdx, shortIdx > bootMax else { return false }
            guard wm.latestShortUserByteSize == 0 || wm.latestShortUserByteSize <= 512 else { return false }
            guard let rTok = wm.reconnectToken else { return false }
            return rTok != lastInspectedWatermark
        }
        if hasUnreadBadge {
            return lastInspectedWatermark != "badge_unmapped"
        }
        return false
    }

    func refreshIfNeeded(now: Date = Date(), seedOnly: Bool = false) -> Set<String> {
        guard seedOnly || now.timeIntervalSince(lastRefreshTime) >= refreshIntervalSec else {
            return []
        }
        return refreshNow(now: now, seedOnly: seedOnly)
    }

    @discardableResult
    func forceRefresh(now: Date = Date()) -> Set<String> {
        return refreshNow(now: now, seedOnly: !hasSeededInitial)
    }

    private func discoverStorePaths() -> [String] {
        let fm = FileManager.default
        if let alias = resolveActiveUserAlias() {
            let preferred = geminiCacheBase + "/" + alias + "/ChatInfo2.store"
            if fm.fileExists(atPath: preferred) {
                return [preferred]
            }
        }
        guard let entries = try? fm.contentsOfDirectory(atPath: geminiCacheBase) else { return [] }
        var bestPath: String?
        var bestMtime: Date = .distantPast
        for name in entries where name.hasPrefix("user") {
            let p = geminiCacheBase + "/" + name + "/ChatInfo2.store"
            guard fm.fileExists(atPath: p) else { continue }
            var mtime: Date = .distantPast
            if let attrs = try? fm.attributesOfItem(atPath: p),
               let d = attrs[.modificationDate] as? Date, d > mtime {
                mtime = d
            }
            let walPath = p + "-wal"
            if let walAttrs = try? fm.attributesOfItem(atPath: walPath),
               let d = walAttrs[.modificationDate] as? Date, d > mtime {
                mtime = d
            }
            if bestPath == nil || mtime > bestMtime {
                bestMtime = mtime
                bestPath = p
            }
        }
        return bestPath.map { [$0] } ?? []
    }

    private static func tableHasColumn(_ handle: OpaquePointer, table: String, column: String) -> Bool {
        var stmt: OpaquePointer?
        let sql = "PRAGMA table_info(\(table))"
        guard sqlite3_prepare_v2(handle, sql, -1, &stmt, nil) == SQLITE_OK, let s = stmt else {
            if let s = stmt { sqlite3_finalize(s) }
            return false
        }
        defer { sqlite3_finalize(s) }
        while sqlite3_step(s) == SQLITE_ROW {
            if let cName = sqlite3_column_text(s, 1), String(cString: cName).caseInsensitiveCompare(column) == .orderedSame {
                return true
            }
        }
        return false
    }

    private func refreshNow(now: Date, seedOnly: Bool) -> Set<String> {
        lastRefreshTime = now
        var newRobinMap: [String: String] = [:]
        var newRemoteSynced: Set<String> = []
        var newlyTriggered: Set<String> = []

        for dbPath in discoverStorePaths() {
            var db: OpaquePointer?
            let openRc = sqlite3_open_v2(dbPath, &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_NOMUTEX, nil)
            guard openRc == SQLITE_OK, let handle = db else {
                if let h = db { sqlite3_close(h) }
                continue
            }
            defer { sqlite3_close(handle) }
            sqlite3_busy_timeout(handle, 250)

            let hasByteSizeCol = Self.tableHasColumn(handle, table: "ZCHATMESSAGESTOREDMODEL", column: "ZBYTESIZE")

            // 仅查询非加密元数据列（绝对不读取 ZENCRYPTEDPROTOBYTES）
            var mapStmt: OpaquePointer?
            let mapSql = "SELECT ZCHATUUID, ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL AND ZROBINCONVERSATIONID IS NOT NULL AND ZROBINCONVERSATIONID != ''"
            if sqlite3_prepare_v2(handle, mapSql, -1, &mapStmt, nil) == SQLITE_OK, let stmt = mapStmt {
                while sqlite3_step(stmt) == SQLITE_ROW {
                    guard let cUuid = sqlite3_column_text(stmt, 0),
                          let cRobin = sqlite3_column_text(stmt, 1) else { continue }
                    let uuid = String(cString: cUuid)
                    let robinId = String(cString: cRobin)
                    if !uuid.isEmpty && !robinId.isEmpty {
                        newRobinMap[robinId] = preferredSidebarIdForChat(uuid: uuid, robinId: robinId)
                    }
                }
                sqlite3_finalize(stmt)
            } else if let stmt = mapStmt {
                sqlite3_finalize(stmt)
            }

            var recentChats: [(uuid: String, robinId: String, lastUpdated: Double)] = []
            var recentStmt: OpaquePointer?
            let recentSql = "SELECT ZCHATUUID, COALESCE(ZROBINCONVERSATIONID, ''), COALESCE(ZLASTUPDATEDTIME, 0) FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IS NOT NULL ORDER BY ZLASTUPDATEDTIME DESC LIMIT 60"
            if sqlite3_prepare_v2(handle, recentSql, -1, &recentStmt, nil) == SQLITE_OK, let stmt = recentStmt {
                while sqlite3_step(stmt) == SQLITE_ROW {
                    if let cUuid = sqlite3_column_text(stmt, 0) {
                        let uuid = String(cString: cUuid)
                        let robinId = sqlite3_column_text(stmt, 1).map { String(cString: $0) } ?? ""
                        let lastUpd = sqlite3_column_double(stmt, 2)
                        if !uuid.isEmpty {
                            recentChats.append((uuid, robinId, lastUpd))
                        }
                    }
                }
                sqlite3_finalize(stmt)
            } else if let stmt = recentStmt {
                sqlite3_finalize(stmt)
            }

            var msgStmt: OpaquePointer?
            let byteExpr = hasByteSizeCol ? "COALESCE(ZBYTESIZE, 0)" : "0"
            let msgSql = "SELECT ZMESSAGEINDEX, ZISUSERTURN, ZCREATEDTIME, \(byteExpr) FROM ZCHATMESSAGESTOREDMODEL WHERE ZCHATUUID = ? ORDER BY ZMESSAGEINDEX DESC, ZISUSERTURN ASC LIMIT 12"
            if sqlite3_prepare_v2(handle, msgSql, -1, &msgStmt, nil) == SQLITE_OK, let stmt = msgStmt {
                let sqliteTransient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
                for chat in recentChats {
                    sqlite3_reset(stmt)
                    sqlite3_clear_bindings(stmt)
                    sqlite3_bind_text(stmt, 1, chat.uuid, -1, sqliteTransient)

                    var rows: [(idx: Int, isUser: Int, t: Double, bytes: Int)] = []
                    while sqlite3_step(stmt) == SQLITE_ROW {
                        let idx = Int(sqlite3_column_int64(stmt, 0))
                        let isUser = Int(sqlite3_column_int64(stmt, 1))
                        let t = sqlite3_column_double(stmt, 2)
                        let bytes = Int(sqlite3_column_int64(stmt, 3))
                        rows.append((idx, isUser, t, bytes))
                    }
                    var sidebarIds = ["sidebar.conversation.\(chat.uuid)"]
                    if !chat.robinId.isEmpty {
                        let robinSid = "sidebar.conversation.\(chat.robinId)"
                        if !sidebarIds.contains(robinSid) {
                            sidebarIds.append(robinSid)
                        }
                    }

                    if rows.isEmpty {
                        guard !chat.robinId.isEmpty, chat.lastUpdated > 100_000_000 else { continue }
                        var advancedMeta = false
                        for sid in sidebarIds {
                            if !hasSeededInitial || seedOnly {
                                bootLastUpdatedBySidebarId[sid] = max(bootLastUpdatedBySidebarId[sid] ?? 0, chat.lastUpdated)
                                latestLastUpdatedBySidebarId[sid] = max(latestLastUpdatedBySidebarId[sid] ?? 0, chat.lastUpdated)
                            } else {
                                let prevUpd = latestLastUpdatedBySidebarId[sid] ?? bootLastUpdatedBySidebarId[sid] ?? 0
                                if prevUpd == 0 {
                                    if (now.timeIntervalSinceReferenceDate - chat.lastUpdated) > 120.0 {
                                        bootLastUpdatedBySidebarId[sid] = chat.lastUpdated
                                        latestLastUpdatedBySidebarId[sid] = chat.lastUpdated
                                    } else {
                                        bootLastUpdatedBySidebarId[sid] = 0
                                        latestLastUpdatedBySidebarId[sid] = chat.lastUpdated
                                        remoteActivityConvIds.insert(sid)
                                        remoteNewTurnConvIds.insert(sid)
                                        remoteUserShortTurnConvIds.insert(sid)
                                        let epoch = reindexEpochBySidebarId[sid] ?? 0
                                        watermarksBySidebarId[sid] = ConversationWatermark(
                                            chatUuid: chat.uuid,
                                            robinId: chat.robinId,
                                            lastUpdatedTime: chat.lastUpdated,
                                            maxMsgIdx: -1,
                                            latestIsUserTurn: false,
                                            latestByteSize: 0,
                                            latestCreatedTime: chat.lastUpdated,
                                            latestShortUserTurnIdx: nil,
                                            latestShortUserByteSize: 0,
                                            reindexEpoch: epoch,
                                            metadataOnlyReconnect: true
                                        )
                                        advancedMeta = true
                                    }
                                } else if chat.lastUpdated > prevUpd + 0.5 {
                                    latestLastUpdatedBySidebarId[sid] = chat.lastUpdated
                                    remoteActivityConvIds.insert(sid)
                                    remoteNewTurnConvIds.insert(sid)
                                    remoteUserShortTurnConvIds.insert(sid)
                                    let epoch = reindexEpochBySidebarId[sid] ?? 0
                                    watermarksBySidebarId[sid] = ConversationWatermark(
                                        chatUuid: chat.uuid,
                                        robinId: chat.robinId,
                                        lastUpdatedTime: chat.lastUpdated,
                                        maxMsgIdx: -1,
                                        latestIsUserTurn: false,
                                        latestByteSize: 0,
                                        latestCreatedTime: chat.lastUpdated,
                                        latestShortUserTurnIdx: nil,
                                        latestShortUserByteSize: 0,
                                        reindexEpoch: epoch,
                                        metadataOnlyReconnect: true
                                    )
                                    advancedMeta = true
                                } else if watermarksBySidebarId[sid] == nil {
                                    bootLastUpdatedBySidebarId[sid] = max(bootLastUpdatedBySidebarId[sid] ?? 0, chat.lastUpdated)
                                    latestLastUpdatedBySidebarId[sid] = max(latestLastUpdatedBySidebarId[sid] ?? 0, chat.lastUpdated)
                                }
                            }
                        }
                        if advancedMeta {
                            let logSid = preferredSidebarIdForChat(uuid: chat.uuid, robinId: chat.robinId)
                            log("META_EVENT remoteMetaUpdate [\(logSid)] lastUpdated=\(Int(chat.lastUpdated))")
                        }
                        continue
                    }

                    let latest = rows[0]
                    let maxIdx = rows.map(\.idx).max() ?? latest.idx
                    let latestShortUser = rows.first(where: { $0.isUser == 1 && (!hasByteSizeCol || $0.bytes <= 512) })

                    var advancedAny = false
                    var firedShortTurnIdx: Int? = nil
                    var reindexLogged: (prevIdx: Int, curIdx: Int, deltaSec: Double)? = nil
                    var primaryWm: ConversationWatermark? = nil

                    for sid in sidebarIds {
                        if !hasSeededInitial || seedOnly {
                            let prevMaxIdx = latestMsgIdxBySidebarId[sid]
                            bootMaxMsgIdxBySidebarId[sid] = max(bootMaxMsgIdxBySidebarId[sid] ?? Int.min, maxIdx)
                            latestMsgIdxBySidebarId[sid] = max(prevMaxIdx ?? Int.min, maxIdx)
                            lastTriggeredShortUserIdxBySidebarId[sid] = max(lastTriggeredShortUserIdxBySidebarId[sid] ?? Int.min, maxIdx)
                            bootLastUpdatedBySidebarId[sid] = max(bootLastUpdatedBySidebarId[sid] ?? 0, chat.lastUpdated)
                            latestLastUpdatedBySidebarId[sid] = max(latestLastUpdatedBySidebarId[sid] ?? 0, chat.lastUpdated)
                            latestCreatedTimeBySidebarId[sid] = max(latestCreatedTimeBySidebarId[sid] ?? 0, latest.t)
                            latestByteSizeBySidebarId[sid] = latest.bytes
                            if reindexEpochBySidebarId[sid] == nil {
                                reindexEpochBySidebarId[sid] = 0
                            }
                        } else {
                            let prevMaxIdx = latestMsgIdxBySidebarId[sid]
                            let prevUpd = latestLastUpdatedBySidebarId[sid] ?? bootLastUpdatedBySidebarId[sid] ?? 0
                            let prevCreated = latestCreatedTimeBySidebarId[sid] ?? 0
                            let prevBytes = latestByteSizeBySidebarId[sid] ?? 0

                            if prevMaxIdx == nil,
                               chat.lastUpdated > 100_000_000,
                               (now.timeIntervalSinceReferenceDate - chat.lastUpdated) > 600.0 {
                                // Case A: 首次进入近期列表的陈旧历史/归档会话（静默建基线，不触发巡检或重连）
                                bootMaxMsgIdxBySidebarId[sid] = maxIdx
                                latestMsgIdxBySidebarId[sid] = maxIdx
                                lastTriggeredShortUserIdxBySidebarId[sid] = maxIdx
                                lastSeenRemoteSyncMsgIdx[sid] = maxIdx
                                bootLastUpdatedBySidebarId[sid] = chat.lastUpdated
                                latestLastUpdatedBySidebarId[sid] = chat.lastUpdated
                                latestCreatedTimeBySidebarId[sid] = latest.t
                                latestByteSizeBySidebarId[sid] = latest.bytes
                                reindexEpochBySidebarId[sid] = 0
                            } else if let prev = prevMaxIdx, maxIdx < prev {
                                // Case B: Gemini 缓存重排导致 ZMESSAGEINDEX 回退
                                reindexEpochBySidebarId[sid] = (reindexEpochBySidebarId[sid] ?? 0) + 1
                                latestByteSizeBySidebarId[sid] = latest.bytes
                                if chat.lastUpdated > prevUpd + 0.5 {
                                    latestMsgIdxBySidebarId[sid] = maxIdx
                                    latestLastUpdatedBySidebarId[sid] = chat.lastUpdated
                                    latestCreatedTimeBySidebarId[sid] = latest.t
                                    lastSeenRemoteSyncMsgIdx[sid] = maxIdx - 1
                                    remoteActivityConvIds.insert(sid)
                                    remoteNewTurnConvIds.insert(sid)
                                    advancedAny = true
                                    if latest.isUser == 0 && latest.bytes >= 240 {
                                        completedAssistantTurnConvIds.insert(sid)
                                    }
                                    reindexLogged = (prev, maxIdx, chat.lastUpdated - prevUpd)
                                    if let sRow = latestShortUser,
                                       sRow.t > prevCreated + 0.5 || abs(latest.t - sRow.t) <= 60.0 {
                                        bootMaxMsgIdxBySidebarId[sid] = sRow.idx - 1
                                        lastTriggeredShortUserIdxBySidebarId[sid] = sRow.idx
                                        remoteUserShortTurnConvIds.insert(sid)
                                        firedShortTurnIdx = sRow.idx
                                    } else {
                                        bootMaxMsgIdxBySidebarId[sid] = maxIdx - 1
                                        lastTriggeredShortUserIdxBySidebarId[sid] = maxIdx
                                    }
                                } else {
                                    // 仅本地缓存重索引，服务器无新回合 -> 静默重锚定基线
                                    bootMaxMsgIdxBySidebarId[sid] = maxIdx
                                    latestMsgIdxBySidebarId[sid] = maxIdx
                                    lastTriggeredShortUserIdxBySidebarId[sid] = maxIdx
                                    lastSeenRemoteSyncMsgIdx[sid] = maxIdx
                                    latestLastUpdatedBySidebarId[sid] = max(prevUpd, chat.lastUpdated)
                                    latestCreatedTimeBySidebarId[sid] = max(prevCreated, latest.t)
                                }
                            } else if let prev = prevMaxIdx,
                                      maxIdx == prev,
                                      ((chat.lastUpdated > prevUpd + 0.5 && latest.t > prevCreated + 0.5)
                                          || (latest.isUser == 0 && latest.bytes > prevBytes + 64)) {
                                // Case C: 相同 maxIdx 下原地覆写或助手流式文本增量落盘
                                if latest.isUser == 1 && latest.t > prevCreated + 0.5 {
                                    reindexEpochBySidebarId[sid] = (reindexEpochBySidebarId[sid] ?? 0) + 1
                                }
                                latestLastUpdatedBySidebarId[sid] = max(prevUpd, chat.lastUpdated)
                                latestCreatedTimeBySidebarId[sid] = max(prevCreated, latest.t)
                                latestByteSizeBySidebarId[sid] = latest.bytes
                                lastSeenRemoteSyncMsgIdx[sid] = maxIdx - 1
                                remoteActivityConvIds.insert(sid)
                                if latest.t > prevCreated + 0.5 {
                                    remoteNewTurnConvIds.insert(sid)
                                }
                                advancedAny = true
                                if latest.isUser == 0 && latest.bytes >= 240 {
                                    completedAssistantTurnConvIds.insert(sid)
                                }
                                if let sRow = latestShortUser, sRow.t > prevCreated + 0.5 {
                                    bootMaxMsgIdxBySidebarId[sid] = min(bootMaxMsgIdxBySidebarId[sid] ?? Int.max, sRow.idx - 1)
                                    lastTriggeredShortUserIdxBySidebarId[sid] = sRow.idx
                                    remoteUserShortTurnConvIds.insert(sid)
                                    remoteNewTurnConvIds.insert(sid)
                                    firedShortTurnIdx = sRow.idx
                                }
                            } else {
                                // Case D: 正常单调推进（或首个实时新会话）
                                if bootLastUpdatedBySidebarId[sid] == nil {
                                    bootLastUpdatedBySidebarId[sid] = 0
                                }
                                let bootMax = bootMaxMsgIdxBySidebarId[sid] ?? Int.min
                                if prevMaxIdx == nil || maxIdx > prevMaxIdx! {
                                    latestMsgIdxBySidebarId[sid] = maxIdx
                                    remoteActivityConvIds.insert(sid)
                                    remoteNewTurnConvIds.insert(sid)
                                    advancedAny = true
                                    if latest.isUser == 0 && latest.bytes >= 240 {
                                        completedAssistantTurnConvIds.insert(sid)
                                    }
                                }
                                latestLastUpdatedBySidebarId[sid] = max(prevUpd, chat.lastUpdated)
                                latestCreatedTimeBySidebarId[sid] = max(prevCreated, latest.t)
                                latestByteSizeBySidebarId[sid] = latest.bytes
                                let prevShort = lastTriggeredShortUserIdxBySidebarId[sid] ?? bootMax
                                if let sRow = latestShortUser, sRow.idx > prevShort && sRow.idx > bootMax {
                                    lastTriggeredShortUserIdxBySidebarId[sid] = sRow.idx
                                    remoteUserShortTurnConvIds.insert(sid)
                                    remoteNewTurnConvIds.insert(sid)
                                    firedShortTurnIdx = sRow.idx
                                }
                            }
                        }
                        let epoch = reindexEpochBySidebarId[sid] ?? 0
                        let wm = ConversationWatermark(
                            chatUuid: chat.uuid,
                            robinId: chat.robinId,
                            lastUpdatedTime: chat.lastUpdated,
                            maxMsgIdx: maxIdx,
                            latestIsUserTurn: latest.isUser == 1,
                            latestByteSize: latest.bytes,
                            latestCreatedTime: latest.t,
                            latestShortUserTurnIdx: latestShortUser?.idx,
                            latestShortUserByteSize: latestShortUser?.bytes ?? 0,
                            reindexEpoch: epoch
                        )
                        watermarksBySidebarId[sid] = wm
                        primaryWm = wm
                    }
                    if let wm = primaryWm {
                        let logSid = preferredSidebarIdForChat(uuid: chat.uuid, robinId: chat.robinId)
                        let sInfo = firedShortTurnIdx.map { " shortUserIdx=\($0)" } ?? ""
                        if let rx = reindexLogged {
                            lastLoggedActivityBySid[logSid] = (rx.curIdx, wm.latestByteSize, now)
                            log("META_EVENT reindex [\(logSid)] prevIdx=\(rx.prevIdx) -> idx=\(rx.curIdx) lastUpdDelta=\(String(format: "%.1f", rx.deltaSec))s\(sInfo)")
                        } else if advancedAny || firedShortTurnIdx != nil {
                            if shouldLogRemoteActivityEvent(
                                prev: lastLoggedActivityBySid[logSid],
                                idx: maxIdx,
                                isUserTurn: wm.latestIsUserTurn,
                                bytes: wm.latestByteSize,
                                hasShortTurn: firedShortTurnIdx != nil,
                                now: now
                            ) {
                                lastLoggedActivityBySid[logSid] = (maxIdx, wm.latestByteSize, now)
                                log("META_EVENT remoteActivity [\(logSid)] idx=\(maxIdx) userTurn=\(wm.latestIsUserTurn ? 1 : 0) bytes=\(wm.latestByteSize)\(sInfo)")
                            }
                        }
                    }

                    guard rows.count >= 2 else { continue }

                    let prev = rows[1]
                    let isLatestRemoteSynced = (latest.isUser == 0 && prev.isUser == 1 && abs(latest.t - prev.t) < 0.15)
                    var hasPriorLocalTurn = false
                    for i in 0..<(rows.count - 1) {
                        if rows[i].isUser == 0 && rows[i + 1].isUser == 1 && (rows[i].t - rows[i + 1].t) >= 1.0 {
                            hasPriorLocalTurn = true
                            break
                        }
                    }

                    if isLatestRemoteSynced && hasPriorLocalTurn {
                        for sid in sidebarIds {
                            newRemoteSynced.insert(sid)
                            let prevSeenIdx = lastSeenRemoteSyncMsgIdx[sid] ?? Int.min
                            if hasSeededInitial && !seedOnly && latest.idx > prevSeenIdx {
                                newlyTriggered.insert(sid)
                                remoteActivityConvIds.insert(sid)
                                remoteNewTurnConvIds.insert(sid)
                            }
                            if latest.idx > prevSeenIdx {
                                lastSeenRemoteSyncMsgIdx[sid] = latest.idx
                            }
                        }
                    }
                }
                sqlite3_finalize(stmt)
            } else if let stmt = msgStmt {
                sqlite3_finalize(stmt)
            }
        }

        if !newRobinMap.isEmpty {
            robinToSidebarId = newRobinMap
        }
        remoteSyncedSidebarIds = newRemoteSynced
        if !hasSeededInitial {
            hasSeededInitial = true
        }
        return newlyTriggered
    }

    func pruneOldSessions(maxKeep: Int = 200) {
        guard watermarksBySidebarId.count > maxKeep || titleKeyToSidebarId.count > maxKeep else { return }
        let sortedIds = watermarksBySidebarId.keys.sorted {
            (watermarksBySidebarId[$0]?.lastUpdatedTime ?? 0) > (watermarksBySidebarId[$1]?.lastUpdatedTime ?? 0)
        }
        let keepSet = Set(sortedIds.prefix(maxKeep))
        watermarksBySidebarId = watermarksBySidebarId.filter { keepSet.contains($0.key) }
        latestMsgIdxBySidebarId = latestMsgIdxBySidebarId.filter { keepSet.contains($0.key) }
        bootMaxMsgIdxBySidebarId = bootMaxMsgIdxBySidebarId.filter { keepSet.contains($0.key) }
        bootLastUpdatedBySidebarId = bootLastUpdatedBySidebarId.filter { keepSet.contains($0.key) }
        latestLastUpdatedBySidebarId = latestLastUpdatedBySidebarId.filter { keepSet.contains($0.key) }
        latestCreatedTimeBySidebarId = latestCreatedTimeBySidebarId.filter { keepSet.contains($0.key) }
        latestByteSizeBySidebarId = latestByteSizeBySidebarId.filter { keepSet.contains($0.key) }
        reindexEpochBySidebarId = reindexEpochBySidebarId.filter { keepSet.contains($0.key) }
        lastSeenRemoteSyncMsgIdx = lastSeenRemoteSyncMsgIdx.filter { keepSet.contains($0.key) }
        lastTriggeredShortUserIdxBySidebarId = lastTriggeredShortUserIdxBySidebarId.filter { keepSet.contains($0.key) }
        titleKeyToSidebarId = titleKeyToSidebarId.filter { keepSet.contains($0.value) }
    }
}

final class FileEventWakeupMonitor {
    private enum WatchKind {
        case db
        case diag
    }

    private struct WatchedEntry {
        let source: DispatchSourceFileSystemObject
        let kind: WatchKind
    }

    private let queue = DispatchQueue(label: "local.gemini-allow.fswatch")
    private let lock = NSLock()
    private let semaphore = DispatchSemaphore(value: 0)
    private var entries: [String: WatchedEntry] = [:]
    private var dbDirty = false
    private var diagDirty = false
    private var needsReattach = true
    private var signaled = false
    private var lastReconcileAt: Date = .distantPast
    private(set) var totalEvents: Int = 0

    func reconcile(dbFiles: [String], diagFiles: [String]) {
        var targets: [String: WatchKind] = [:]
        for p in dbFiles where !p.isEmpty {
            targets[p] = .db
            targets[p + "-wal"] = .db
            let parent = (p as NSString).deletingLastPathComponent
            if !parent.isEmpty { targets[parent] = .db }
        }
        for p in diagFiles where !p.isEmpty {
            targets[p] = .diag
            let parent = (p as NSString).deletingLastPathComponent
            if !parent.isEmpty && targets[parent] == nil {
                targets[parent] = .diag
            }
        }

        lock.lock()
        let existingPaths = Set(entries.keys)
        for oldPath in existingPaths where targets[oldPath] == nil {
            if let old = entries.removeValue(forKey: oldPath) {
                old.source.cancel()
            }
        }
        for (path, kind) in targets where entries[path] == nil {
            let fd = Darwin.open(path, O_EVTONLY)
            guard fd >= 0 else { continue }
            let mask: DispatchSource.FileSystemEvent = [.write, .extend, .rename, .delete, .attrib, .revoke]
            let src = DispatchSource.makeFileSystemObjectSource(fileDescriptor: fd, eventMask: mask, queue: queue)
            src.setCancelHandler {
                Darwin.close(fd)
            }
            src.setEventHandler { [weak self, weak src] in
                guard let self = self else { return }
                let ev = src?.data ?? []
                self.lock.lock()
                self.totalEvents += 1
                switch kind {
                case .db: self.dbDirty = true
                case .diag: self.diagDirty = true
                }
                if !ev.intersection([.delete, .rename, .revoke]).isEmpty {
                    self.needsReattach = true
                    if let removed = self.entries.removeValue(forKey: path) {
                        removed.source.cancel()
                    }
                }
                let shouldSignal = !self.signaled
                if shouldSignal {
                    self.signaled = true
                }
                self.lock.unlock()
                if shouldSignal {
                    self.semaphore.signal()
                }
            }
            entries[path] = WatchedEntry(source: src, kind: kind)
            src.resume()
        }
        lastReconcileAt = Date()
        needsReattach = false
        lock.unlock()
    }

    func waitForEvents(
        timeoutSec: Double,
        coalesceSec: Double = 0.08,
        dbFilesProvider: () -> [String],
        diagFilesProvider: () -> [String]
    ) -> (wokenByEvent: Bool, dbDirty: Bool, diagDirty: Bool) {
        let now = Date()
        lock.lock()
        let shouldReconcile = needsReattach || entries.isEmpty || now.timeIntervalSince(lastReconcileAt) >= 30.0
        let alreadyDirty = dbDirty || diagDirty
        lock.unlock()

        if shouldReconcile {
            reconcile(dbFiles: dbFilesProvider(), diagFiles: diagFilesProvider())
        }

        if alreadyDirty {
            if coalesceSec > 0 {
                Thread.sleep(forTimeInterval: coalesceSec)
            }
            lock.lock()
            let db = dbDirty
            let diag = diagDirty
            dbDirty = false
            diagDirty = false
            signaled = false
            lock.unlock()
            return (true, db, diag)
        }

        let waitDur = max(0.05, timeoutSec)
        let waitRes = semaphore.wait(timeout: .now() + waitDur)
        if waitRes == .success, coalesceSec > 0 {
            Thread.sleep(forTimeInterval: coalesceSec)
        }

        lock.lock()
        let db = dbDirty
        let diag = diagDirty
        let needRe = needsReattach
        dbDirty = false
        diagDirty = false
        signaled = false
        lock.unlock()

        if needRe {
            reconcile(dbFiles: dbFilesProvider(), diagFiles: diagFilesProvider())
        }
        return (waitRes == .success || db || diag, db, diag)
    }

    func stop() {
        lock.lock()
        let all = Array(entries.values)
        entries.removeAll()
        dbDirty = false
        diagDirty = false
        signaled = false
        needsReattach = true
        lock.unlock()
        for item in all {
            item.source.cancel()
        }
    }
}

// ---- 限额(5h limit)状态监控：解析 Gemini diagnostic 日志中的额度心跳 ----
// 单行：  QuotaEnforcementServiceImpl.swift fetchQuotaInfo(): Quota info updated, N modes over quota
// 多行：  fetchModeFeatureQuota(): CheckModeFeatureQuota:  /  "    N modes disabled," /  "    M actions disabled"
struct QuotaSample {
    let kind: String
    let limited: Bool
}

struct QuotaSignalParser {
    private var pendingModeFeature = false
    private var modesDisabled: Int? = nil
    private var actionsDisabled: Int? = nil

    private static let overQuotaRegex = try? NSRegularExpression(pattern: #"Quota info updated,\s*(\d+)\s+modes?\s+over quota"#)
    private static let modesDisabledRegex = try? NSRegularExpression(pattern: #"(\d+)\s+modes?\s+disabled"#)
    private static let actionsDisabledRegex = try? NSRegularExpression(pattern: #"(\d+)\s+actions?\s+disabled"#)
    private static let entryStartRegex = try? NSRegularExpression(pattern: #"^\d{8}-\d{6}"#)

    private static func firstInt(_ re: NSRegularExpression?, _ text: String) -> Int? {
        guard let re = re else { return nil }
        let ns = text as NSString
        guard let m = re.firstMatch(in: text, options: [], range: NSRange(location: 0, length: ns.length)),
              m.numberOfRanges > 1, m.range(at: 1).location != NSNotFound else { return nil }
        return Int(ns.substring(with: m.range(at: 1)))
    }

    private static func isEntryStart(_ text: String) -> Bool {
        guard let re = entryStartRegex else { return false }
        return re.firstMatch(in: text, options: [], range: NSRange(location: 0, length: (text as NSString).length)) != nil
    }

    private mutating func flush() -> QuotaSample? {
        defer { pendingModeFeature = false; modesDisabled = nil; actionsDisabled = nil }
        guard modesDisabled != nil || actionsDisabled != nil else { return nil }
        return QuotaSample(kind: "feature", limited: (modesDisabled ?? 0) > 0 || (actionsDisabled ?? 0) > 0)
    }

    mutating func feed(_ line: String) -> [QuotaSample] {
        var out: [QuotaSample] = []
        let isNewEntry = Self.isEntryStart(line)
        if pendingModeFeature {
            if !isNewEntry {
                if let n = Self.firstInt(Self.modesDisabledRegex, line) { modesDisabled = n }
                if let n = Self.firstInt(Self.actionsDisabledRegex, line) { actionsDisabled = n }
                if modesDisabled != nil && actionsDisabled != nil, let smp = flush() { out.append(smp) }
                return out
            }
            if let smp = flush() { out.append(smp) }
        }
        if line.contains("CheckModeFeatureQuota:") && (line.contains("modes disabled") || line.contains("actions disabled")) {
            let m = Self.firstInt(Self.modesDisabledRegex, line)
            let a = Self.firstInt(Self.actionsDisabledRegex, line)
            if m != nil || a != nil {
                out.append(QuotaSample(kind: "feature", limited: (m ?? 0) > 0 || (a ?? 0) > 0))
                return out
            }
        }
        if let n = Self.firstInt(Self.overQuotaRegex, line) {
            out.append(QuotaSample(kind: "info", limited: n > 0))
            return out
        }
        if line.contains("fetchModeFeatureQuota") && line.contains("CheckModeFeatureQuota:") {
            pendingModeFeature = true
            modesDisabled = nil
            actionsDisabled = nil
        }
        return out
    }
}

final class QuotaLimitMonitor {
    enum Event: Equatable {
        case limited
        case recovered(TimeInterval)
    }

    private var parser = QuotaSignalParser()
    private var kindLimited: [String: Bool] = [:]
    private(set) var limited = false
    private(set) var limitedSince: Date? = nil
    private var clearSince: Date? = nil
    private let recoverDebounceSec: TimeInterval

    init(recoverDebounceSec: TimeInterval = 20) {
        self.recoverDebounceSec = recoverDebounceSec
    }

    func consume(line: String, now: Date) -> [Event] {
        var events: [Event] = []
        for smp in parser.feed(line) {
            kindLimited[smp.kind] = smp.limited
            let anyLimited = kindLimited.values.contains(true)
            if anyLimited {
                clearSince = nil
                if !limited {
                    limited = true
                    limitedSince = now
                    events.append(.limited)
                }
            } else if limited {
                if let cs = clearSince {
                    if now.timeIntervalSince(cs) >= recoverDebounceSec {
                        let dur = now.timeIntervalSince(limitedSince ?? cs)
                        limited = false
                        limitedSince = nil
                        clearSince = nil
                        events.append(.recovered(dur))
                    }
                } else {
                    clearSince = now
                }
            }
        }
        return events
    }
}

final class DiagnosticLogTailer {
    let quotaMonitor = QuotaLimitMonitor()
    private var pendingQuotaEvents: [QuotaLimitMonitor.Event] = []

    func takeQuotaEvents() -> [QuotaLimitMonitor.Event] {
        let evs = pendingQuotaEvents
        pendingQuotaEvents.removeAll()
        return evs
    }

    private let logsDir = home + "/Library/Caches/com.google.GeminiMacOS/Logs"
    private var currentPath: String? = nil
    private var offset: UInt64 = 0
    private var partialData: Data = Data()
    private var lastPollTime: Date = .distantPast
    private let pollIntervalSec: TimeInterval = 1.5
    private var lastActiveRobinId: (id: String, time: Date)? = nil
    private var registerDeviceDegraded = false
    private var lastRegisterRecoveryEnqueue: Date = .distantPast
    private var lastDiagEventTime: [String: Date] = [:]

    private let robinContextRegex = try? NSRegularExpression(
        pattern: #"(?:objectId=/bard-client-sync/|Explicitly stopping session for key:\s*|Cancelling session for key:\s*)(c_[0-9a-f]{16})"#,
        options: []
    )
    private let anyRobinRegex = try? NSRegularExpression(
        pattern: #"c_[0-9a-f]{16}"#,
        options: []
    )

    private func latestDiagnosticLogPath() -> String? {
        let fm = FileManager.default
        guard let items = try? fm.contentsOfDirectory(atPath: logsDir) else { return nil }
        let diagFiles = items.filter { $0.hasPrefix("diagnostic") && $0.hasSuffix(".log") }.sorted()
        guard let latest = diagFiles.last else { return nil }
        return logsDir + "/" + latest
    }

    private func extractFirst(_ regex: NSRegularExpression?, in line: String) -> String? {
        guard let regex = regex else { return nil }
        let ns = line as NSString
        let range = NSRange(location: 0, length: ns.length)
        guard let m = regex.firstMatch(in: line, options: [], range: range) else { return nil }
        let capRange = m.numberOfRanges > 1 ? m.range(at: 1) : m.range(at: 0)
        guard capRange.location != NSNotFound else { return nil }
        return ns.substring(with: capRange)
    }

    func watchedLogPaths() -> (dir: String, latestLog: String?) {
        return (logsDir, latestDiagnosticLogPath())
    }

    func poll(metaObserver: ChatStoreMetaObserver, now: Date = Date(), force: Bool = false) -> Set<String> {
        guard force || now.timeIntervalSince(lastPollTime) >= pollIntervalSec else { return [] }
        lastPollTime = now

        guard let latestPath = latestDiagnosticLogPath() else { return [] }
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: latestPath),
              let sizeNum = attrs[.size] as? NSNumber else { return [] }
        let fileSize = sizeNum.uint64Value

        if currentPath == nil {
            // 首次启动直接定位到文件末尾，避免回放历史日志
            currentPath = latestPath
            offset = fileSize
            partialData = Data()
            return []
        }

        if currentPath != latestPath || fileSize < offset {
            currentPath = latestPath
            offset = 0
            partialData = Data()
        }

        guard fileSize > offset, let fh = FileHandle(forReadingAtPath: latestPath) else { return [] }
        defer { fh.closeFile() }
        try? fh.seek(toOffset: offset)

        let bytesToRead = Int(min(UInt64(262_144), fileSize - offset))
        let chunk = fh.readData(ofLength: bytesToRead)
        offset += UInt64(chunk.count)

        var combinedData = partialData
        combinedData.append(chunk)
        var lines: [String] = []
        var lineStart = combinedData.startIndex
        while let newlineIdx = combinedData[lineStart...].firstIndex(of: 0x0A) {
            var lineEnd = newlineIdx
            if lineEnd > lineStart && combinedData[combinedData.index(before: lineEnd)] == 0x0D {
                lineEnd = combinedData.index(before: lineEnd)
            }
            let lineData = combinedData[lineStart..<lineEnd]
            if let s = String(data: lineData, encoding: .utf8) ?? String(data: lineData, encoding: .isoLatin1) {
                lines.append(s)
            }
            lineStart = combinedData.index(after: newlineIdx)
        }
        partialData = Data(combinedData[lineStart...])

        var triggered: Set<String> = []
        for line in lines where !line.isEmpty {
            pendingQuotaEvents.append(contentsOf: quotaMonitor.consume(line: line, now: now))
            guard robinEventsEnabled else { continue }
            if let ctxId = extractFirst(robinContextRegex, in: line) {
                lastActiveRobinId = (ctxId, now)
            }

            if line.contains("RegisterDevice failed") {
                registerDeviceDegraded = true
                continue
            }
            if line.contains("Device registered successfully") && registerDeviceDegraded {
                registerDeviceDegraded = false
                if now.timeIntervalSince(lastRegisterRecoveryEnqueue) >= 120.0 {
                    lastRegisterRecoveryEnqueue = now
                    metaObserver.forceRefresh()
                    for sid in metaObserver.remoteSyncedSidebarIds {
                        triggered.insert(sid)
                    }
                    log("DIAG_EVENT RegisterDevice recovered -> queue \(metaObserver.remoteSyncedSidebarIds.count) remoteSync chat(s)")
                }
                continue
            }

            var eventTag: String? = nil
            if line.contains("isAborted=true") {
                eventTag = "isAborted"
            } else if line.contains("agentModeTask: failed") {
                eventTag = "agentModeTask:failed"
            } else if line.contains("agentModeTask: ended (success=false)") {
                eventTag = "agentModeTask:ended(false)"
            } else if line.contains("handleFailedUserMessage:") && line.contains("retryable=true") {
                eventTag = "handleFailedUserMessage"
            } else if line.contains("[Stream] Failure diagnostics:") || line.contains("Loop exited with ERROR") {
                eventTag = "streamError"
            } else if line.contains("[RemoteControl] Stream error:")
                        || line.contains("Server reports no active session")
                        || line.contains("Session not found")
                        || line.contains("Tool call timed out")
                        || line.contains("Tool call execution timed out") {
                eventTag = "remoteControlError"
            }

            guard let tag = eventTag else { continue }
            var robinId = extractFirst(anyRobinRegex, in: line)
            if robinId == nil, let last = lastActiveRobinId, now.timeIntervalSince(last.time) <= 6.0 {
                robinId = last.id
            }
            guard let rid = robinId else { continue }
            if metaObserver.robinToSidebarId[rid] == nil {
                metaObserver.forceRefresh()
            }
            if let sid = metaObserver.robinToSidebarId[rid] {
                let dedupKey = "\(sid)|\(tag)"
                if let prev = lastDiagEventTime[dedupKey], now.timeIntervalSince(prev) < 30.0 {
                    continue
                }
                lastDiagEventTime[dedupKey] = now
                triggered.insert(sid)
                log("DIAG_EVENT [\(tag)] robin=\(rid) -> queue \(sid)")
            }
        }
        return triggered
    }

    func pruneStaleEvents(now: Date = Date(), maxAge: TimeInterval = 86400) {
        lastDiagEventTime = lastDiagEventTime.filter { now.timeIntervalSince($0.value) <= maxAge }
    }
}

private let structHardDenyRegex = try? NSRegularExpression(
    pattern: #"(?:已达到用量上限|已达到当前用量限额|You[’']ve reached your usage limit|用量限额已满|之后再创建更多任务|需要重新登录|sign in again|由于 Mac 处于锁屏状态|由于 Mac 的显示屏处于非活动状态)"#,
    options: [.caseInsensitive]
)
private let userStoppedResponseNeedles: [String] = ["你已让系统停止回答", "You stopped this response"]
private let userStoppedResponseRegex = try? NSRegularExpression(
    pattern: #"(?:你已让系统停止回答|You stopped this response)"#,
    options: [.caseInsensitive]
)

func containsUserStoppedResponseText(_ txt: String) -> Bool {
    return firstRegexMatch(userStoppedResponseRegex, in: txt) != nil
}

func hasHardAutoContinueDenyNeedle(_ txt: String) -> Bool {
    return autoContinueDenyNeedles.contains { needle in
        !userStoppedResponseNeedles.contains(where: { $0.caseInsensitiveCompare(needle) == .orderedSame })
            && txt.localizedCaseInsensitiveContains(needle)
    }
}

func stripUserStoppedResponseText(_ txt: String) -> String {
    guard let regex = userStoppedResponseRegex, !txt.isEmpty else {
        return txt.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    let range = NSRange(location: 0, length: (txt as NSString).length)
    return regex.stringByReplacingMatches(in: txt, options: [], range: range, withTemplate: "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
}
private let structHumanDecisionRegex = try? NSRegularExpression(
    pattern: #"(?:请你确认|请确认一下|请选择|你希望我|你想先|是否需要我|请问你要|选哪一个|A\s*还是\s*B|方案\s*1\s*还是)"#,
    options: [.caseInsensitive]
)
private let structNegReplyPrefixRegex = try? NSRegularExpression(
    pattern: #"(?:不要|请勿|别|无需|不用|不必)$"#,
    options: []
)
private let structRule1Patterns: [NSRegularExpression] = [
    #"(?:请|直接|只需|只要|可以|可|麻烦|再次|回桌面端|在(?:桌面端|电脑端|本机|Mac\s*端)).{0,22}(?:回复|发送|输入|回一句|发一句|点一下|说一句|敲).{0,16}(?:「|“|"|'|『|【|\*|`| ){0,3}(?:继续|重新上线|重连上线|重新连接上线|客户端上线|已重连|已挂载|已重新挂载|已连接|终端已连接|重连|continue|resume|go\s*on)"#,
    #"(?:回复|发送|输入|回一句|发一句)\s*[「“"'『【*`]{1,2}\s*(?:继续|重新上线|重连上线|重新连接上线|客户端上线|已重连|已挂载|已重新挂载|终端已连接|continue|resume)\s*[」”"'』】*`]{1,2}"#,
    #"(?:请|直接).{0,14}(?:在|切回|回到|于).{0,10}(?:桌面端|电脑端|Mac\s*端).{0,18}(?:继续|重连|回连|重新连接|恢复连接)"#
].compactMap { try? NSRegularExpression(pattern: $0, options: [.caseInsensitive, .dotMatchesLineSeparators]) }

private let structLocalSubjectPattern = #"(?:本机|本地|桌面端|Mac|工作区|工作目录|本地目录|本地文件夹|文件夹连接|Connected\s+Folder|local\s+(?:tools?|workspace|files?|terminal|shell|env(?:ironment)?|bridge|client|device)|仓库目录|文件系统|终端通道|终端工具|执行通道|执行环境|连接管道|工具连接|工具通道|客户端连接|本地桥接|执行桥接|本地设备|本地工具|云端\s*Linux\s*环境)"#
private let structDisconnectedStatePattern = #"(?:未挂载|未连接|未绑定|未就绪|未接通|未在线|不在本机|没有挂载|没有连接|没有本地.{0,8}权限|已断开|仍断开|处于断开|刚断开|刚刚断开|暂时断开|临时断开|刚.{0,4}断开|休眠断开|流断开|连接断开|通道断开|桥接断开|出现.{0,6}断开|发生.{0,6}断开|断连|已离线|处于离线|通道离线|连接离线|设备离线|客户端离线|桥接离线|已脱落|脱落|已掉线|掉线|不可用|不可达|不可访问|无法访问|无法读写|无法直接访问|无法调用本地|无法执行本地|已关闭|已失效|已到期|已过期|已中断|纯云端|仅云端|云端模式|云端环境|路由到了云端|脱离本机|REMOTE_TOOL_DEVICE_UNREACHABLE|Client\s+stream\s+disconnected|device\s+unreachable|offline|disconnected|not\s+connected)"#
private let structRemoteStreamDisconnectedRegex = try? NSRegularExpression(
    pattern: #"(?:REMOTE_TOOL_DEVICE_UNREACHABLE|Client\s+stream\s+disconnected)"#,
    options: [.caseInsensitive]
)

private let structDisconnectPairRegex1 = try? NSRegularExpression(
    pattern: "\(structLocalSubjectPattern).{0,32}\(structDisconnectedStatePattern)",
    options: [.caseInsensitive, .dotMatchesLineSeparators]
)
private let structDisconnectPairRegex2 = try? NSRegularExpression(
    pattern: "\(structDisconnectedStatePattern).{0,32}\(structLocalSubjectPattern)",
    options: [.caseInsensitive, .dotMatchesLineSeparators]
)
private let structReconnectActionRegex = try? NSRegularExpression(
    pattern: #"(?:重连|回连|恢复|继续|重新上线|上线|重新连接|重新挂|重新绑定|重新附着|桌面端|电脑端|下一轮|下一步|触发|执行|告知我|告诉我|回复|reconnect\b)"#,
    options: [.caseInsensitive]
)
private let structStepLimitRegex = try? NSRegularExpression(
    pattern: #"(?:单轮|本轮|当前会话|本次会话|工具调用|迭代|步骤|步数|回合).{0,18}(?:上限|已满|达到限制|达到最大|已达.*上限|max\s*iterations|step\s*limit|tool\s*call\s*limit)"#,
    options: [.caseInsensitive]
)
private let structQuotaGuardRegex = try? NSRegularExpression(
    pattern: #"(?:用量上限|配额|usage\s*limit|quota)"#,
    options: [.caseInsensitive]
)
private let structStepContinueCueRegex = try? NSRegularExpression(
    pattern: #"(?:继续|下一轮|下一步|收尾|接续|恢复|推进|continue|resume)"#,
    options: [.caseInsensitive]
)

private func firstRegexMatch(_ regex: NSRegularExpression?, in text: String) -> (matched: String, range: NSRange)? {
    guard let regex = regex, !text.isEmpty else { return nil }
    let ns = text as NSString
    let full = NSRange(location: 0, length: ns.length)
    guard let m = regex.firstMatch(in: text, options: [], range: full) else { return nil }
    return (ns.substring(with: m.range), m.range)
}

func matchStructuralError(_ txt: String, isRemoteSynced: Bool) -> (reason: String?, blockedByQuota: Bool) {
    let tail900 = txt.count > 900 ? String(txt.suffix(900)) : txt
    let tail400 = txt.count > 400 ? String(txt.suffix(400)) : txt
    let tail240 = txt.count > 240 ? String(txt.suffix(240)) : txt
    let tail1200 = txt.count > 1200 ? String(txt.suffix(1200)) : txt
    let head900 = txt.count > 900 ? String(txt.prefix(900)) : ""

    if firstRegexMatch(structHardDenyRegex, in: tail400) != nil || containsUserStoppedResponseText(tail400) {
        return (nil, true)
    }

    var ctaHit: String? = nil
    for (idx, pat) in structRule1Patterns.enumerated() {
        if let m = firstRegexMatch(pat, in: tail900) {
            if idx == 1 && m.range.location > 0 {
                let ns = tail900 as NSString
                let start = max(0, m.range.location - 6)
                let prefix = ns.substring(with: NSRange(location: start, length: m.range.location - start))
                if firstRegexMatch(structNegReplyPrefixRegex, in: prefix) != nil {
                    continue
                }
            }
            ctaHit = m.matched.replacingOccurrences(of: "\n", with: " ")
            break
        }
    }
    if let cta = ctaHit {
        return ("struct:cta-continue | \(cta.prefix(48))", false)
    }

    let isHumanDecision = firstRegexMatch(structHumanDecisionRegex, in: tail240) != nil
    guard !isHumanDecision else { return (nil, false) }

    func hasDisconnectPair(_ slice: String) -> String? {
        if slice.isEmpty { return nil }
        if let m = firstRegexMatch(structDisconnectPairRegex1, in: slice) { return m.matched }
        if let m = firstRegexMatch(structDisconnectPairRegex2, in: slice) { return m.matched }
        return nil
    }

    if let pairMatch = hasDisconnectPair(tail1200) ?? hasDisconnectPair(head900) {
        let hasActionCue = firstRegexMatch(structReconnectActionRegex, in: tail1200) != nil
        if hasActionCue || isRemoteSynced {
            let clean = pairMatch.replacingOccurrences(of: "\n", with: " ")
            return ("struct:local-disconnect | \(clean.prefix(48))", false)
        }
    }

    if let limMatch = firstRegexMatch(structStepLimitRegex, in: tail1200) ?? firstRegexMatch(structStepLimitRegex, in: head900) {
        if firstRegexMatch(structQuotaGuardRegex, in: limMatch.matched) == nil &&
           firstRegexMatch(structStepContinueCueRegex, in: tail1200) != nil {
            let clean = limMatch.matched.replacingOccurrences(of: "\n", with: " ")
            return ("struct:step-limit | \(clean.prefix(48))", false)
        }
    }

    return (nil, false)
}

private let assistantReconnectCtaPatterns: [NSRegularExpression] = [
    #"(?:请|直接|只需|只要|可以|可|麻烦|需要|先|回桌面端|在(?:手机|桌面端|电脑端|本机|Mac\s*端)).{0,24}(?:回复|发送|输入|回一句|发一句|发一个|打一句|说一句|敲).{0,16}(?:「|“|"|'|『|【|\*|`| ){0,3}(?:重新上线|重连上线|重新连接上线|客户端重新连接|客户端重连|客户端上线|重新连接客户端|恢复本机连接|恢复本地连接|连上本机|连接本机|本机上线|桌面端上线|reconnect\s*client)"#,
    #"(?:回复|发送|输入|回一句|发一句|发一个)\s*[「“"'『【*`]{1,2}\s*(?:重新上线|重连上线|重新连接上线|客户端重新连接|客户端重连|客户端上线|重新连接|恢复本机连接|恢复本地连接|连上本机|reconnect\s*client)\s*[」”"'』】*`]{1,2}"#,
    #"(?<![不无别])(?:发|回)\s*[「“"'『【*`]{1,2}\s*(?:重新上线|重连上线|重新连接上线|客户端重连|客户端上线)\s*[」”"'』】*`]{1,2}"#,
    #"(?<![不无别])(?:请|请先|麻烦|需要|需要你|先|帮忙)(?:(?!不要|不用|无需|不必|请勿|别)[^\n\r。！？!；;]){0,14}(?:重新上线|重连上线|重新连接上线|重新连接本机|恢复本机连接|恢复本地连接)"#,
    #"(?:请|直接|只需|只要|可以|可|麻烦|需要|先).{0,24}(?:在|切回|回到|于)?(?:桌面端|电脑端|本机|Mac\s*端|本地\s*Gemini).{0,20}(?:发送|回复|发一句|发一条|回一句|输入).{0,16}(?:任意消息|一条消息|消息|内容|继续|重新上线)"#,
    #"(?:send|reply|type).{0,24}(?:from your Mac|on desktop|in the desktop app|to\s+reconnect|reconnect\s*client)"#
].compactMap { try? NSRegularExpression(pattern: $0, options: [.caseInsensitive, .dotMatchesLineSeparators]) }

func matchAssistantReconnectCue(_ txt: String, isRemoteSynced: Bool, allowUserStopped: Bool = false) -> (reason: String?, blockedByQuota: Bool) {
    let tail400Raw = txt.count > 400 ? String(txt.suffix(400)) : txt
    if firstRegexMatch(structHardDenyRegex, in: tail400Raw) != nil {
        return (nil, true)
    }
    if !allowUserStopped && containsUserStoppedResponseText(tail400Raw) {
        return (nil, true)
    }

    let effectiveTxt = allowUserStopped ? stripUserStoppedResponseText(txt) : txt
    let tail600 = effectiveTxt.count > 600 ? String(effectiveTxt.suffix(600)) : effectiveTxt
    let tail900 = effectiveTxt.count > 900 ? String(effectiveTxt.suffix(900)) : effectiveTxt
    let tail240 = effectiveTxt.count > 240 ? String(effectiveTxt.suffix(240)) : effectiveTxt
    let tail1200 = effectiveTxt.count > 1200 ? String(effectiveTxt.suffix(1200)) : effectiveTxt
    let head900 = effectiveTxt.count > 900 ? String(effectiveTxt.prefix(900)) : ""

    if remoteReconnectMetaDiscussionHints.contains(where: { tail900.localizedCaseInsensitiveContains($0) }) {
        return (nil, false)
    }

    for pat in assistantReconnectCtaPatterns {
        if let m = firstRegexMatch(pat, in: tail900) {
            if m.range.location > 0 {
                let ns = tail900 as NSString
                let start = max(0, m.range.location - 6)
                let prefix = ns.substring(with: NSRange(location: start, length: m.range.location - start))
                if firstRegexMatch(structNegReplyPrefixRegex, in: prefix) != nil {
                    continue
                }
            }
            let clean = m.matched.replacingOccurrences(of: "\n", with: " ")
            return ("assistant:cta-reconnect | \(clean.prefix(48))", false)
        }
    }

    // 末尾最后 1~4 个非空有效行剥离定时页脚、空白、引号括号标点及首尾 Markdown 粗体/反引号修饰后精确等于重连指令
    let standaloneReconnectLines: Set<String> = [
        "重新上线", "重连上线", "重新连接上线", "客户端重新连接", "reconnect client"
    ]
    let nonEmptyTailLines = tail600
        .components(separatedBy: .newlines)
        .map { stripScheduledActionFooterFromLine($0) }
        .filter { !$0.isEmpty }
    let mdTrimChars = CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "*_`「」“”\"'『』【】。.!！:：-—•"))
    let sentenceBoundaryPuncts = CharacterSet(charactersIn: "。.!！:：;；")
    let mdWrapperOnlyChars = mdTrimChars.subtracting(sentenceBoundaryPuncts)
    for rawLine in nonEmptyTailLines.suffix(4).reversed() {
        let stripped = rawLine.trimmingCharacters(in: mdTrimChars)
        if standaloneReconnectLines.contains(stripped.lowercased()) {
            return ("assistant:standalone-reconnect | \(stripped)", false)
        }
        let lowerStripped = stripped.lowercased()
        for cue in standaloneReconnectLines {
            if lowerStripped.hasSuffix(cue) && stripped.count > cue.count {
                let prefix = stripped.dropLast(cue.count).trimmingCharacters(in: mdWrapperOnlyChars)
                if let lastCh = prefix.last, String(lastCh).rangeOfCharacter(from: sentenceBoundaryPuncts) != nil {
                    return ("assistant:standalone-reconnect | \(cue)", false)
                }
            }
        }
    }

    if let streamDisc = firstRegexMatch(structRemoteStreamDisconnectedRegex, in: tail1200)
        ?? firstRegexMatch(structRemoteStreamDisconnectedRegex, in: head900) {
        let clean = streamDisc.matched.replacingOccurrences(of: "\n", with: " ")
        return ("assistant:local-disconnect | \(clean.prefix(48))", false)
    }

    if firstRegexMatch(structHumanDecisionRegex, in: tail240) != nil {
        return (nil, false)
    }

    func hasDisconnectPair(_ slice: String) -> String? {
        if slice.isEmpty { return nil }
        if let m = firstRegexMatch(structDisconnectPairRegex1, in: slice) { return m.matched }
        if let m = firstRegexMatch(structDisconnectPairRegex2, in: slice) { return m.matched }
        return nil
    }

    if let pairMatch = hasDisconnectPair(tail1200) ?? hasDisconnectPair(head900) {
        let hasActionCue = firstRegexMatch(structReconnectActionRegex, in: tail1200) != nil
        if hasActionCue || isRemoteSynced {
            let clean = pairMatch.replacingOccurrences(of: "\n", with: " ")
            return ("assistant:local-disconnect | \(clean.prefix(48))", false)
        }
    }

    return (nil, false)
}

func isUserStoppedStandaloneReconnect(_ txt: String, isRemoteSynced: Bool) -> String? {
    let tail400 = txt.count > 400 ? String(txt.suffix(400)) : txt
    guard containsUserStoppedResponseText(tail400),
          firstRegexMatch(structHardDenyRegex, in: tail400) == nil,
          !hasHardAutoContinueDenyNeedle(txt) else {
        return nil
    }
    let ar = matchAssistantReconnectCue(txt, isRemoteSynced: isRemoteSynced, allowUserStopped: true)
    guard !ar.blockedByQuota,
          let reason = ar.reason,
          reason.hasPrefix("assistant:standalone-reconnect |") else {
        return nil
    }
    return reason
}

private let scheduledActionFooterRegex = try? NSRegularExpression(
    pattern: #"\bran\s+on\s+(?:[A-Za-z]+\s+\d{1,2}|\d{1,2}\s+[A-Za-z]+)\s+at\s+\d{1,2}:\d{2}\b"#,
    options: [.caseInsensitive]
)

func isMessageFooterOrMetadataRow(rowTexts: [String], hasAllowOrDenyButton: Bool) -> Bool {
    guard !hasAllowOrDenyButton, !rowTexts.isEmpty else { return false }
    let joined = rowTexts
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        .filter { !$0.isEmpty }
        .joined(separator: " ")
    guard !joined.isEmpty else { return false }
    if joined.count <= 320 {
        if joined.contains("此任务的关联文件夹已备份")
            || joined.localizedCaseInsensitiveContains("Files in your connected folders are backed up")
            || joined.localizedCaseInsensitiveContains("Backups are available for up to") {
            return true
        }
        if joined.contains("Gemini 是一款 AI 工具")
            || joined.localizedCaseInsensitiveContains("Gemini is AI and can make mistakes")
            || joined.localizedCaseInsensitiveContains("Gemini can make mistakes") {
            return true
        }
    }
    if joined.count <= 220,
       firstRegexMatch(scheduledActionFooterRegex, in: joined) != nil {
        let reconnectKeywords = ["重新上线", "离线", "断开", "disconnect", "offline"]
        if !reconnectKeywords.contains(where: { joined.localizedCaseInsensitiveContains($0) }) {
            return true
        }
    }
    return false
}

func filterSubstantiveRowTexts(_ rowTexts: [String]) -> [String] {
    var out: [String] = []
    for raw in rowTexts {
        let t = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { continue }
        if isMessageFooterOrMetadataRow(rowTexts: [t], hasAllowOrDenyButton: false) {
            continue
        }
        out.append(t)
    }
    return out
}

func stripScheduledActionFooterFromLine(_ line: String) -> String {
    let cleaned = line
        .replacingOccurrences(of: "\u{00a0}", with: " ")
        .replacingOccurrences(of: "\u{fffc}", with: "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    guard !cleaned.isEmpty else { return "" }
    if firstRegexMatch(scheduledActionFooterRegex, in: cleaned) != nil {
        let cues = ["重新上线", "重连上线", "重新连接上线", "客户端重新连接", "reconnect client"]
        let mdTrim = CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "*_`「」“”\"'『』【】。.!！:：-—•"))
        for cue in cues {
            let trimmedLead = cleaned.trimmingCharacters(in: mdTrim)
            if trimmedLead.lowercased().hasPrefix(cue.lowercased()) {
                let after = trimmedLead.dropFirst(cue.count)
                if after.isEmpty || after.first?.isWhitespace == true || after.first == "，" || after.first == "," {
                    return String(trimmedLead.prefix(cue.count))
                }
            }
        }
        if isMessageFooterOrMetadataRow(rowTexts: [cleaned], hasAllowOrDenyButton: false) {
            return ""
        }
    } else if isMessageFooterOrMetadataRow(rowTexts: [cleaned], hasAllowOrDenyButton: false) {
        return ""
    }
    return cleaned
}

// 两阶段快速扫描：
// 1. 阶段一（结构容器正序 + 消息列表底端逆序）：
//    先正序访问顶部及输入区（秒级命中 composerInput 与 stop/send 按钮），再逆序检查消息列表最新几条（跳过已读用户消息之上的旧历史）。
// 2. 阶段二（仅在 collectFlags 为真时）：扫描侧栏可见会话行，收集带红旗/失败、进行中及未读/转空闲会话。
func scanWindow(
    _ root: AXUIElement,
    collectFlags: Bool,
    collectSelectionOnly: Bool = false,
    priorityConvIds: Set<String> = [],
    watchedPrevInProgress: Set<String> = [],
    isRemoteSynced: Bool = false,
    allowUserStoppedReconnect: Bool = false,
    maxNodes: Int = 1800,
    timeBudgetSec: TimeInterval = 1.0,
    stopOnFirstAllow: Bool = true,
    checkErrorText: Bool = true
) -> WindowScan {
    var result = WindowScan()
    result.isRemoteSynced = isRemoteSynced
    var visited = 0
    var consecutiveTimeouts = 0
    var foundAllow = false
    var outlines: [AXUIElement] = []
    let deadline = Date().addingTimeInterval(timeBudgetSec)

    func matchTextForError(_ rawTxt: String, allowUserStopOverride: Bool = false) {
        let txt = rawTxt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !txt.isEmpty else { return }
        if isMessageFooterOrMetadataRow(rowTexts: [txt], hasAllowOrDenyButton: false) {
            return
        }
        if result.latestTextSample.isEmpty {
            let flat = txt.replacingOccurrences(of: "\n", with: " ")
            result.latestTextSample = String(flat.suffix(180))
        }
        if result.latestAssistantText.isEmpty {
            result.latestAssistantText = String(txt.suffix(240))
        }
        guard contentScanEnabled && !result.isStreaming && result.allowButtons.isEmpty && !result.hasDenyError else { return }
        let allowUserStopBypass = allowUserStoppedReconnect
            || allowUserStopOverride
            || (isUserStoppedStandaloneReconnect(txt, isRemoteSynced: isRemoteSynced) != nil)
        if txt.count <= 300 {
            let hasHardDeny = hasHardAutoContinueDenyNeedle(txt)
            let hasUserStop = containsUserStoppedResponseText(txt)
            if hasHardDeny || (hasUserStop && !allowUserStopBypass) {
                let isQuotaTxt = isQuotaDenyText(txt)
                if isQuotaTxt && isIgnoreQuotaRuntimeEnabled() {
                    result.denyIsQuota = false
                } else {
                    result.hasDenyError = true
                    result.denyIsQuota = isQuotaTxt
                    if isQuotaTxt && result.quotaBannerText.isEmpty {
                        result.quotaBannerText = String(txt.suffix(400))
                    }
                    return
                }
            }
        }
        if assistantReconnectEnabled && result.assistantReconnectReason == nil && !result.hasDenyError {
            let ar = matchAssistantReconnectCue(txt, isRemoteSynced: isRemoteSynced, allowUserStopped: allowUserStopBypass)
            if ar.blockedByQuota {
                if !isIgnoreQuotaRuntimeEnabled() {
                    result.hasDenyError = true
                    let qSlice = txt.count > 400 ? String(txt.suffix(400)) : txt
                    result.denyIsQuota = isQuotaDenyText(qSlice)
                    if result.denyIsQuota && result.quotaBannerText.isEmpty {
                        result.quotaBannerText = qSlice
                    }
                    return
                }
            }
            if let aReason = ar.reason {
                result.assistantReconnectReason = aReason
            }
        }
        if allowUserStopBypass && result.assistantReconnectReason != nil && containsUserStoppedResponseText(txt) {
            return
        }
        if autoContinueStructuralEnabled {
            let sr = matchStructuralError(txt, isRemoteSynced: isRemoteSynced)
            if sr.blockedByQuota {
                if !isIgnoreQuotaRuntimeEnabled() {
                    result.hasDenyError = true
                    let qSlice = txt.count > 400 ? String(txt.suffix(400)) : txt
                    result.denyIsQuota = isQuotaDenyText(qSlice)
                    if result.denyIsQuota && result.quotaBannerText.isEmpty {
                        result.quotaBannerText = qSlice
                    }
                    return
                }
            }
            if let sReason = sr.reason, result.errorReason == nil {
                result.errorReason = sReason
                return
            }
        }
        let headSlice = txt.count > 4000 ? String(txt.prefix(800)) : ""
        let tailSlice = txt.count > 4000 ? String(txt.suffix(1200)) : txt
        guard result.errorReason == nil else { return }
        for needle in autoContinueErrorNeedles {
            if shortOnlyErrorNeedles.contains(needle) {
                if txt.count <= 300 && txt.localizedCaseInsensitiveContains(needle) {
                    let snippet = txt.prefix(36).replacingOccurrences(of: "\n", with: " ")
                    result.errorReason = "needle:\(needle) | \(snippet)"
                    break
                }
            } else if tailSlice.localizedCaseInsensitiveContains(needle) || (!headSlice.isEmpty && headSlice.localizedCaseInsensitiveContains(needle)) {
                let snippet = tailSlice.suffix(48).replacingOccurrences(of: "\n", with: " ")
                result.errorReason = "needle:\(needle) | \(snippet)"
                break
            }
        }
    }

    func checkButton(
        _ el: AXUIElement,
        ident: String,
        inMessageRow: Bool,
        inSheet: Bool = false,
        hasPairedDenySibling: Bool = false,
        checkAllow: Bool = true
    ) {
        let (title, desc) = copyTitleAndDesc(el)
        let name = title.isEmpty ? desc : title
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)

        if checkAllow && !result.isSettingsWindow {
            let btnInput = makeAXButtonEvalInput(
                el,
                ident: ident,
                title: title,
                desc: desc,
                inMessagesContext: inMessageRow,
                inSheetContext: inSheet,
                insideUserMessage: false,
                isSettingsWindow: result.isSettingsWindow,
                hasPairedDenySibling: hasPairedDenySibling
            )
            let allowMatch = evaluateAllowConfirmationButton(btnInput)
            if allowMatch.matched {
                result.allowButtons.append((el, allowMatch.displayLabel))
                if stopOnFirstAllow {
                    foundAllow = true
                }
                return
            }
        }

        guard !trimmed.isEmpty || ident == retryButtonId || ident == stopButtonId || ident == sendButtonId else { return }

        if contentScanEnabled {
            if !inMessageRow && isStopButton(trimmed, ident: ident) {
                result.isStreaming = true
                if result.stopButton == nil {
                    result.stopButton = el
                }
            }
            if isSendButton(trimmed, ident: ident), result.sendButton == nil {
                result.sendButton = el
            }
            if isRetryButton(trimmed, ident: ident) {
                if ident == retryButtonId {
                    result.retryButton = el
                    result.retryButtonIsExact = true
                    if result.errorReason == nil {
                        result.errorReason = "id:\(ident)"
                    }
                } else if !result.retryButtonIsExact && result.retryButton == nil {
                    result.retryButton = el
                }
            }
            // code-widget 等内嵌卡片有时把助手说明/正文挂在合并后的 AXButton AXDescription 中
            // （其 id 常为 copy-button-code-widget-...），只过滤真正的短功能按钮（如 Copy response / More actions）
            if inMessageRow,
               desc.count >= 24,
               ident != "copy-button",
               ident != "thumb-up-unselected",
               ident != "thumb-down-unselected",
               ident != "report-legal-issue",
               !ident.contains("expand_button"),
               !ident.contains("userMessage.") {
                matchTextForError(desc)
            }
        }
    }

    func scanMessageRowGroup(_ rowGroup: AXUIElement, _ baseDepth: Int) {
        let (kidsVal, kidsErr) = attrWithError(rowGroup, "AXChildren")
        if kidsErr == .cannotComplete {
            consecutiveTimeouts += 1
            if consecutiveTimeouts >= 3 { result.timedOut = true }
            return
        }
        consecutiveTimeouts = 0
        guard let kids = kidsVal as? [AXUIElement], !kids.isEmpty else { return }

        var rowsChecked = 0
        var textRowsChecked = 0
        var invalidRowStreak = 0
        var reachedUserBoundary = false
        var capturedLatestAssistantRow = false

        for idx in stride(from: kids.count - 1, through: 0, by: -1) {
            if foundAllow || visited >= maxNodes || consecutiveTimeouts >= 3 || (result.latestUserText.isEmpty ? rowsChecked >= 48 : rowsChecked >= 8) || invalidRowStreak >= 5 { break }
            if visited % 16 == 0 && Date() >= deadline {
                result.timedOut = true
                break
            }

            let rowEl = kids[idx]
            visited += 1
            let (rRole, _, rErr) = copyRoleAndId(rowEl)
            if rErr == .invalidUIElement {
                invalidRowStreak += 1
                result.invalidRowsHit += 1
                continue
            }
            if rErr == .cannotComplete {
                consecutiveTimeouts += 1
                continue
            }
            consecutiveTimeouts = 0
            if rRole == "AXColumn" || rRole == "AXScrollBar" || rRole.isEmpty {
                continue
            }
            invalidRowStreak = 0

            var rowNodes = 0
            var sawHeading = false
            var headingText = ""
            var sawUserMarker = false
            var userMarkerIdent = ""
            var userTexts: [String] = []
            var sawAssistantMarker = false
            var rowTexts: [String] = []
            var rowButtons: [(AXUIElement, String, String)] = []
            var rowEvalCandidates: [(AXUIElement, ButtonEvalInput)] = []
            var rowHasDenyButton = false

            func walkRow(_ el: AXUIElement, _ d: Int, _ insideUserNode: Bool) {
                if foundAllow || baseDepth + d > 50 || visited >= maxNodes || rowNodes >= 300 || consecutiveTimeouts >= 3 { return }
                if visited % 16 == 0 && Date() >= deadline {
                    result.timedOut = true
                    return
                }
                visited += 1
                rowNodes += 1

                let (role, ident, err) = copyRoleAndId(el)
                if err == .cannotComplete {
                    consecutiveTimeouts += 1
                    return
                }
                if err == .invalidUIElement { return }
                consecutiveTimeouts = 0
                if (d > 0 && role == "AXApplication") || role == "AXScrollBar" || role == "AXColumn" { return }

                let isUserIdent = ident.hasPrefix("userMessage.") || ident.localizedCaseInsensitiveContains("userMessage")
                let inUser = insideUserNode || isUserIdent
                if isUserIdent {
                    sawUserMarker = true
                    if userMarkerIdent.isEmpty { userMarkerIdent = ident }
                    if role == "AXGroup" {
                        let (ut, ud) = copyTitleAndDesc(el)
                        let ubody = ut.isEmpty ? ud : ut
                        let uTrimmed = ubody.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !uTrimmed.isEmpty { userTexts.append(uTrimmed) }
                    }
                }
                if contentScanEnabled && errorViewIds.contains(ident) {
                    sawAssistantMarker = true
                    if result.errorReason == nil {
                        result.errorReason = "id:\(ident)"
                    }
                }

                if role == "AXButton" {
                    let (t, desc) = copyTitleAndDesc(el)
                    let name = t.isEmpty ? desc : t
                    let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !inUser && !result.isSettingsWindow {
                        let evalIn = makeAXButtonEvalInput(
                            el,
                            ident: ident,
                            title: t,
                            desc: desc,
                            inMessagesContext: true,
                            inSheetContext: false,
                            insideUserMessage: inUser,
                            isSettingsWindow: result.isSettingsWindow,
                            hasPairedDenySibling: false
                        )
                        if isDenyConfirmationButton(evalIn) {
                            rowHasDenyButton = true
                        } else {
                            rowEvalCandidates.append((el, evalIn))
                        }
                    }
                    if isUserIdent {
                        if !trimmed.isEmpty,
                           !ident.localizedCaseInsensitiveContains("edit"),
                           !ident.localizedCaseInsensitiveContains("copy") {
                            userTexts.append(trimmed)
                        }
                    }
                    if ident == "thumb-up-unselected" || ident == "thumb-down-unselected" || ident == "copy-button" || ident == retryButtonId {
                        sawAssistantMarker = true
                    } else if isRetryButton(trimmed, ident: ident) {
                        sawAssistantMarker = true
                    }
                    rowButtons.append((el, ident, desc))
                    return
                }

                if role == "AXHeading" {
                    sawHeading = true
                    let val = copyStaticText(el)
                    let desc = str(el, "AXDescription")
                    let h = val.isEmpty ? desc : val
                    if !h.isEmpty {
                        headingText = h
                        if inUser { userTexts.append(h.trimmingCharacters(in: .whitespacesAndNewlines)) }
                    }
                    if userMarkerIdent.isEmpty && !ident.isEmpty { userMarkerIdent = ident }
                    return
                }

                if role == "AXTextArea" || role == "AXStaticText" {
                    if inUser {
                        let txt = copyStaticText(el).trimmingCharacters(in: .whitespacesAndNewlines)
                        if !txt.isEmpty { userTexts.append(txt) }
                    } else {
                        sawAssistantMarker = true
                        if checkErrorText {
                            let txt = copyStaticText(el)
                            if !txt.isEmpty { rowTexts.append(txt) }
                        }
                    }
                    return
                }

                if leafRoles.contains(role) { return }

                let (cVal, cErr) = attrWithError(el, "AXChildren")
                if cErr == .cannotComplete {
                    consecutiveTimeouts += 1
                    return
                }
                consecutiveTimeouts = 0
                guard let children = cVal as? [AXUIElement] else { return }
                for k in children.suffix(120).reversed() {
                    if foundAllow || visited >= maxNodes || rowNodes >= 300 || consecutiveTimeouts >= 3 { break }
                    walkRow(k, d + 1, inUser)
                }
            }

            walkRow(rowEl, 1, false)
            rowsChecked += 1
            result.rowsChecked += 1

            let isThinkingHeading = headingText.contains("正在深入思考") || headingText.localizedCaseInsensitiveContains("Thinking")
            if isThinkingHeading && (headingText.contains("失败") || headingText.localizedCaseInsensitiveContains("Failed")) &&
               contentScanEnabled && !result.isStreaming && result.allowButtons.isEmpty && !result.hasDenyError && result.errorReason == nil {
                result.errorReason = "progress:failed"
            }
            let isEmptySpacer = !sawHeading && !sawUserMarker && !sawAssistantMarker && rowTexts.isEmpty && rowButtons.isEmpty
            let isUserRow = sawUserMarker || (sawHeading && !sawAssistantMarker && rowTexts.isEmpty && rowButtons.isEmpty && !isThinkingHeading)

            var rowMatchedAllow = false
            if !isUserRow && !sawUserMarker && !result.isSettingsWindow && !rowEvalCandidates.isEmpty {
                var bestRowAllow: (el: AXUIElement, label: String, priority: Int)? = nil
                for (candEl, var candIn) in rowEvalCandidates.reversed() {
                    candIn.hasPairedDenySibling = rowHasDenyButton
                    let match = evaluateAllowConfirmationButton(candIn)
                    if match.matched {
                        if bestRowAllow == nil || match.priority > bestRowAllow!.priority {
                            bestRowAllow = (candEl, match.displayLabel, match.priority)
                        }
                    }
                }
                if let chosen = bestRowAllow {
                    rowMatchedAllow = true
                    result.allowButtons.append((chosen.el, chosen.label))
                    if stopOnFirstAllow {
                        foundAllow = true
                        break
                    }
                }
            }
            if foundAllow { break }

            let isFooterInfoRow = isMessageFooterOrMetadataRow(
                rowTexts: rowTexts,
                hasAllowOrDenyButton: rowHasDenyButton || rowMatchedAllow
            )

            if isUserRow {
                if result.latestUserText.isEmpty {
                    var parts: [String] = []
                    for s in userTexts.reversed() {
                        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !t.isEmpty && !parts.contains(t) { parts.append(t) }
                    }
                    if parts.isEmpty {
                        let ht = headingText.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !ht.isEmpty { parts.append(ht) }
                    }
                    if parts.isEmpty && sawUserMarker {
                        for s in rowTexts.reversed() {
                            let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
                            if !t.isEmpty && !parts.contains(t) { parts.append(t) }
                        }
                    }
                    result.latestUserText = parts.joined(separator: "\n")
                    result.latestUserIdent = userMarkerIdent
                }
                reachedUserBoundary = true
                break
            }
            if isEmptySpacer || isFooterInfoRow || reachedUserBoundary {
                continue
            }

            if checkErrorText {
                var hasSubstantiveBtnText = false
                for (btnEl, btnId, btnDesc) in rowButtons {
                    if btnDesc.count >= 24 && btnId != "copy-button" && btnId != "thumb-up-unselected" && btnId != "thumb-down-unselected" &&
                       !isMessageFooterOrMetadataRow(rowTexts: [btnDesc], hasAllowOrDenyButton: false) {
                        hasSubstantiveBtnText = true
                    }
                    checkButton(btnEl, ident: btnId, inMessageRow: true, checkAllow: false)
                }
                let rowHasCompletedControls = rowButtons.contains(where: {
                    $0.1 == "thumb-up-unselected" || $0.1 == "thumb-down-unselected" || $0.1 == "copy-button"
                })
                let substantiveTexts = filterSubstantiveRowTexts(rowTexts)
                if rowHasCompletedControls {
                    result.latestAssistantHasCompletedFooter = true
                }
                if !capturedLatestAssistantRow && !substantiveTexts.isEmpty {
                    capturedLatestAssistantRow = true
                    if result.isStreaming {
                        let latestJoined = substantiveTexts.reversed().joined(separator: "\n")
                        result.latestAssistantText = String(latestJoined.suffix(240))
                        if result.latestTextSample.isEmpty {
                            let flat = latestJoined.replacingOccurrences(of: "\n", with: " ")
                            result.latestTextSample = String(flat.suffix(180))
                        }
                        if assistantReconnectEnabled && result.streamingAssistantReconnectReason == nil && !result.hasDenyError {
                            let ar = matchAssistantReconnectCue(latestJoined, isRemoteSynced: isRemoteSynced)
                            if !ar.blockedByQuota, let aReason = ar.reason {
                                result.streamingAssistantReconnectReason = aReason
                            }
                        }
                    }
                }
                if textRowsChecked < 12 && !result.isStreaming && result.allowButtons.isEmpty && !result.hasDenyError && (!substantiveTexts.isEmpty || hasSubstantiveBtnText) {
                    textRowsChecked += 1
                    result.textRowsChecked += 1
                    var handledRowUserStop = false
                    if substantiveTexts.count > 1 {
                        let joined = substantiveTexts.reversed().joined(separator: "\n")
                        let rowUserStoppedReconnect = allowUserStoppedReconnect || (isUserStoppedStandaloneReconnect(joined, isRemoteSynced: isRemoteSynced) != nil)
                        matchTextForError(joined, allowUserStopOverride: rowUserStoppedReconnect)
                        if rowUserStoppedReconnect && result.assistantReconnectReason != nil && !result.hasDenyError {
                            handledRowUserStop = true
                        }
                    }
                    if !handledRowUserStop && !result.hasDenyError && (result.errorReason == nil || (assistantReconnectEnabled && result.assistantReconnectReason == nil)) {
                        for txt in substantiveTexts {
                            matchTextForError(txt, allowUserStopOverride: allowUserStoppedReconnect)
                            if result.hasDenyError || (result.errorReason != nil && (!assistantReconnectEnabled || result.assistantReconnectReason != nil)) { break }
                        }
                    }
                }
            }
        }
    }

    func visitAllow(
        _ el: AXUIElement,
        _ depth: Int,
        inMessagesScroll: Bool,
        inSheet: Bool = false,
        siblingHasDeny: Bool = false
    ) {
        if foundAllow || result.isSettingsWindow || depth > 50 || visited >= maxNodes { return }
        if consecutiveTimeouts >= 3 || (visited % 16 == 0 && Date() >= deadline) {
            result.timedOut = true
            return
        }
        visited += 1

        let (role, ident, roleErr) = copyRoleAndId(el)
        if roleErr == .cannotComplete {
            consecutiveTimeouts += 1
            if consecutiveTimeouts >= 3 { result.timedOut = true }
            return
        }
        consecutiveTimeouts = 0

        if depth > 0 && role == "AXApplication" { return }
        if ident.hasPrefix("sidebar.") || ident.localizedCaseInsensitiveContains("userMessage") { return }

        if role == "AXTextField" || role == "AXTextArea" {
            let desc = str(el, "AXDescription")
            let ph = str(el, "AXPlaceholderValue")
            if isSettingsSearchElement(ident, desc: desc, ph: ph) {
                result.isSettingsWindow = true
                result.composerInput = nil
                result.sendButton = nil
                result.retryButton = nil
                result.errorReason = nil
                return
            }
        }
        if ident == settingsSearchFieldId {
            result.isSettingsWindow = true
            return
        }

        if contentScanEnabled && errorViewIds.contains(ident) && result.errorReason == nil {
            result.errorReason = "id:\(ident)"
        }

        if ident == composerInputId {
            result.composerInput = el
            result.composerInputIsExact = true
            return
        }
        if role == "AXTextArea" && !inMessagesScroll {
            if !result.composerInputIsExact && result.composerInput == nil && isAttributeSettable(el, "AXValue") {
                result.composerInput = el
            }
            return
        }

        if role == "AXOutline" {
            outlines.append(el)
            return
        }
        let nextInSheet = inSheet || role == "AXSheet" || role == "AXDialog"
        if role == "AXButton" {
            if ident == "chat.scrollToBottomButton" && result.scrollToBottomButton == nil {
                result.scrollToBottomButton = el
            }
            checkButton(el, ident: ident, inMessageRow: inMessagesScroll, inSheet: nextInSheet, hasPairedDenySibling: siblingHasDeny)
            return
        }
        if role == "AXStaticText" || leafRoles.contains(role) {
            return
        }

        var nextInMessagesScroll = inMessagesScroll
        if role == "AXScrollArea", let rect = copyFrame(el), rect.width > 400, rect.height > 200 {
            nextInMessagesScroll = true
        }

        if inMessagesScroll && role == "AXGroup" {
            scanMessageRowGroup(el, depth)
            return
        }

        let (kidsVal, kidsErr) = attrWithError(el, "AXChildren")
        if kidsErr == .cannotComplete {
            consecutiveTimeouts += 1
            if consecutiveTimeouts >= 3 { result.timedOut = true }
            return
        }
        consecutiveTimeouts = 0
        guard let kids = kidsVal as? [AXUIElement] else { return }

        var nextSiblingHasDeny = siblingHasDeny
        if !nextInMessagesScroll && !nextSiblingHasDeny && kids.count >= 2 && kids.count <= 16 {
            for candKid in kids {
                let (kRole, kId, kErr) = copyRoleAndId(candKid)
                guard kErr == .success, kRole == "AXButton" else { continue }
                let (kt, kd) = copyTitleAndDesc(candKid)
                let kIn = makeAXButtonEvalInput(
                    candKid,
                    ident: kId,
                    title: kt,
                    desc: kd,
                    inMessagesContext: false,
                    inSheetContext: nextInSheet,
                    insideUserMessage: false,
                    isSettingsWindow: result.isSettingsWindow,
                    hasPairedDenySibling: false
                )
                if isDenyConfirmationButton(kIn) {
                    nextSiblingHasDeny = true
                    break
                }
            }
        }

        for k in kids.prefix(2500) {
            if foundAllow || result.isSettingsWindow || visited >= maxNodes || consecutiveTimeouts >= 3 { break }
            if visited % 16 == 0 && Date() >= deadline {
                result.timedOut = true
                break
            }
            visitAllow(k, depth + 1, inMessagesScroll: nextInMessagesScroll, inSheet: nextInSheet, siblingHasDeny: nextSiblingHasDeny)
        }
    }

    visitAllow(root, 0, inMessagesScroll: false)
    if result.isSettingsWindow {
        result.allowButtons.removeAll()
        result.flaggedSessions.removeAll()
        result.continueWatchSessions.removeAll()
        result.remoteReconnectSessions.removeAll()
        result.visited = visited
        return result
    }

    // 若消息区遍历耗尽节点/时间预算导致后续输入区与发送按钮未被访问，则跳过大消息滚动区与侧边栏执行低开销定向补扫
    if contentScanEnabled && (result.composerInput == nil || result.sendButton == nil) {
        let probeDeadline = Date().addingTimeInterval(0.25)
        var probeVisited = 0
        let probeMaxNodes = 260
        var probeTimeouts = 0
        func visitComposerProbe(_ el: AXUIElement, _ depth: Int) {
            if (result.composerInputIsExact && result.sendButton != nil) || depth > 35 || probeVisited >= probeMaxNodes { return }
            if probeTimeouts >= 3 || (probeVisited % 16 == 0 && Date() >= probeDeadline) { return }
            probeVisited += 1
            let (role, ident, roleErr) = copyRoleAndId(el)
            if roleErr == .cannotComplete {
                probeTimeouts += 1
                return
            }
            probeTimeouts = 0
            if depth > 0 && role == "AXApplication" { return }
            if ident == composerInputId {
                result.composerInput = el
                result.composerInputIsExact = true
                return
            }
            if role == "AXTextArea" {
                if !result.composerInputIsExact && result.composerInput == nil && isAttributeSettable(el, "AXValue") {
                    result.composerInput = el
                }
                return
            }
            if role == "AXButton" {
                if result.sendButton == nil {
                    let (title, desc) = copyTitleAndDesc(el)
                    let trimmed = (title.isEmpty ? desc : title).trimmingCharacters(in: .whitespacesAndNewlines)
                    if ident == sendButtonId || isSendButton(trimmed, ident: ident) {
                        result.sendButton = el
                    }
                }
                return
            }
            if role == "AXOutline" || role == "AXStaticText" || leafRoles.contains(role) { return }
            if role == "AXScrollArea", let rect = copyFrame(el), rect.width > 400, rect.height > 200 {
                return
            }
            let (kidsVal, kidsErr) = attrWithError(el, "AXChildren")
            if kidsErr == .cannotComplete {
                probeTimeouts += 1
                return
            }
            probeTimeouts = 0
            guard let kids = kidsVal as? [AXUIElement] else { return }
            for k in kids.prefix(120) {
                if (result.composerInputIsExact && result.sendButton != nil) || probeVisited >= probeMaxNodes || probeTimeouts >= 3 { break }
                if probeVisited % 16 == 0 && Date() >= probeDeadline { break }
                visitComposerProbe(k, depth + 1)
            }
        }
        visitComposerProbe(root, 0)
    }

    if (collectFlags || collectSelectionOnly) && result.allowButtons.isEmpty {
        let flagDeadline = Date().addingTimeInterval(collectSelectionOnly ? 0.25 : 0.8)
        var flagConsecutiveTimeouts = 0
        var seenConvKeys: Set<String> = []
        var seenConvIdents: Set<String> = []
        var sidebarConvsSeen = 0

        if outlines.isEmpty {
            var finderVisited = 0
            func findOutline(_ el: AXUIElement, _ depth: Int) {
                if !outlines.isEmpty || depth > 12 || finderVisited >= 300 { return }
                if flagConsecutiveTimeouts >= 3 || (finderVisited % 16 == 0 && Date() >= flagDeadline) {
                    result.timedOut = true
                    return
                }
                finderVisited += 1
                visited += 1

                let (roleVal, roleErr) = attrWithError(el, "AXRole")
                if roleErr == .cannotComplete {
                    flagConsecutiveTimeouts += 1
                    if flagConsecutiveTimeouts >= 3 { result.timedOut = true }
                    return
                }
                flagConsecutiveTimeouts = 0
                let role = (roleVal as? String) ?? ""

                if role == "AXOutline" {
                    outlines.append(el)
                    return
                }
                if (depth > 0 && role == "AXApplication") || role == "AXButton" || leafRoles.contains(role) {
                    return
                }

                let (kidsVal, kidsErr) = attrWithError(el, "AXChildren")
                if kidsErr == .cannotComplete {
                    flagConsecutiveTimeouts += 1
                    if flagConsecutiveTimeouts >= 3 { result.timedOut = true }
                    return
                }
                flagConsecutiveTimeouts = 0
                guard let kids = kidsVal as? [AXUIElement] else { return }
                for k in kids.prefix(2500) {
                    if !outlines.isEmpty || finderVisited >= 300 || flagConsecutiveTimeouts >= 3 { break }
                    findOutline(k, depth + 1)
                }
            }
            findOutline(root, 0)
        }

        func scanRow(_ el: AXUIElement, _ depth: Int, rowSelected: Bool = false, onlyPriorityIds: Set<String>? = nil) {
            if depth > 12 { return }
            if flagConsecutiveTimeouts >= 3 || Date() >= flagDeadline {
                result.timedOut = true
                return
            }
            visited += 1

            let (role, ident, roleErr) = copyRoleAndId(el)
            if roleErr == .cannotComplete {
                flagConsecutiveTimeouts += 1
                if flagConsecutiveTimeouts >= 3 { result.timedOut = true }
                return
            }
            flagConsecutiveTimeouts = 0
            let isSelectedHere = rowSelected || ((attr(el, "AXSelected") as? Bool) == true)

            if role == "AXButton" {
                if let filterIds = onlyPriorityIds, !filterIds.contains(ident) {
                    return
                }
                let (title, desc) = copyTitleAndDesc(el)
                let name = title.isEmpty ? desc : title
                guard !name.isEmpty else { return }
                let dedupKey = ident.isEmpty ? name : ident
                guard !seenConvKeys.contains(dedupKey) else { return }

                if ident.hasPrefix("sidebar.conversation.") {
                    seenConvIdents.insert(ident)
                    let titleKey = normalizeSessionKey(name)
                    if !titleKey.isEmpty {
                        result.sidebarTitleMap[titleKey] = ident
                    }
                    if isSelectedHere && result.selectedSidebarId == nil {
                        result.selectedSidebarId = ident
                        result.selectedSidebarTitle = titleKey
                    }
                }
                if collectSelectionOnly && !collectFlags {
                    return
                }

                if limitResumeEnabled, ident.hasPrefix("sidebar.conversation."), isLimitResumeAllowedTitle(name),
                   let rf = copyFrame(el), rf.width > 0, rf.height > 0 {
                    result.resumeCandidates.append((el, ident, name, rf.origin))
                }

                let isPriorityReconnect = priorityConvIds.contains(ident)
                if (remoteReconnectEnabled || assistantReconnectEnabled || remoteRestartEnabled) && ident.hasPrefix("sidebar.conversation.") && (!isSidebarInProgress(name) || isPriorityReconnect) {
                    if ((remoteReconnectEnabled && isRemoteReconnectAllowedTitle(name))
                        || (assistantReconnectEnabled && isAssistantReconnectAllowedTitle(name))
                        || (remoteRestartEnabled && isRemoteRestartAllowedTitle(name))) {
                        let pt = copyFrame(el)?.origin ?? .zero
                        if onlyPriorityIds != nil || (copyFrame(el).map { $0.width > 0 && $0.height > 0 } ?? false) {
                            result.remoteReconnectSessions.append((el, ident, name, pt))
                        }
                    }
                }

                let matchedFlags = flagNeedles.filter { name.contains($0) }
                if !matchedFlags.isEmpty {
                    let hasAttentionFlag = matchedFlags.contains(where: { $0 != "失败" && $0.caseInsensitiveCompare("Failed") != .orderedSame })
                    if !hasAttentionFlag && !isAutoContinueAllowedTitle(name) {
                        return
                    }
                    if let frame = copyFrame(el), frame.width > 0, frame.height > 0 {
                        seenConvKeys.insert(dedupKey)
                        result.flaggedSessions.append((el, dedupKey, name, frame.origin))
                    }
                    return
                }

                if (autoContinueEnabled || autoTagContinueEnabled || remoteReconnectEnabled || remoteRestartEnabled) && ident.hasPrefix("sidebar.conversation.") {
                    if isSidebarInProgress(name) {
                        result.inProgressConvIds.insert(ident)
                        return
                    }
                    if isAutoTagAllowedTitle(name),
                       let frame = copyFrame(el), frame.width > 0, frame.height > 0 {
                        result.autoTagIdleSessions.append((el, ident, name, frame.origin))
                    }
                    guard autoContinueEnabled, isAutoContinueAllowedTitle(name) else { return }
                    sidebarConvsSeen += 1
                    let hasWatchBadge = continueWatchBadges.contains(where: { name.contains($0) })
                    let becameIdle = watchedPrevInProgress.contains(ident)
                    let inWatchSessions = !continueWatchSessions.isEmpty && continueWatchSessions.contains(where: { name.localizedCaseInsensitiveContains($0) })
                    if hasWatchBadge || becameIdle || inWatchSessions {
                        if let frame = copyFrame(el), frame.width > 0, frame.height > 0 {
                            seenConvKeys.insert(dedupKey)
                            result.continueWatchSessions.append((el, ident, name, frame.origin))
                        }
                    } else if autoContinueSweepTopN > 0 && sidebarConvsSeen <= autoContinueSweepTopN {
                        if let frame = copyFrame(el), frame.width > 0, frame.height > 0 {
                            seenConvKeys.insert(dedupKey)
                            result.sweepCandidateSessions.append((el, ident, name, frame.origin))
                        }
                    }
                }
                return
            }
            if (depth > 0 && role == "AXApplication") || leafRoles.contains(role) {
                return
            }

            let (kidsVal, kidsErr) = attrWithError(el, "AXChildren")
            if kidsErr == .cannotComplete {
                flagConsecutiveTimeouts += 1
                if flagConsecutiveTimeouts >= 3 { result.timedOut = true }
                return
            }
            flagConsecutiveTimeouts = 0
            guard let kids = kidsVal as? [AXUIElement] else { return }
            for k in kids.prefix(2500) {
                if flagConsecutiveTimeouts >= 3 || Date() >= flagDeadline { break }
                scanRow(k, depth + 1, rowSelected: isSelectedHere, onlyPriorityIds: onlyPriorityIds)
            }
        }

        for outline in outlines {
            if flagConsecutiveTimeouts >= 3 || Date() >= flagDeadline {
                result.timedOut = true
                break
            }
            if let selectedRows = attr(outline, "AXSelectedRows") as? [AXUIElement], !selectedRows.isEmpty {
                for sRow in selectedRows {
                    if flagConsecutiveTimeouts >= 3 || Date() >= flagDeadline { break }
                    scanRow(sRow, 0, rowSelected: true)
                }
            }
            if collectSelectionOnly && !collectFlags && result.selectedSidebarId != nil {
                break
            }
            if let visibleRows = attr(outline, "AXVisibleRows") as? [AXUIElement], !visibleRows.isEmpty {
                result.usedVisibleRows = true
                for row in visibleRows {
                    if flagConsecutiveTimeouts >= 3 || Date() >= flagDeadline { break }
                    scanRow(row, 0)
                }
                if collectFlags {
                    let missingPriority = priorityConvIds.subtracting(seenConvIdents)
                    if !missingPriority.isEmpty, let allKids = attr(outline, "AXChildren") as? [AXUIElement] {
                        for k in allKids.prefix(400) {
                            if flagConsecutiveTimeouts >= 3 || Date() >= flagDeadline { break }
                            scanRow(k, 0, onlyPriorityIds: missingPriority)
                            if priorityConvIds.subtracting(seenConvIdents).isEmpty { break }
                        }
                    }
                }
            } else {
                let outlineBounds = copyFrame(outline)
                guard let kids = attr(outline, "AXChildren") as? [AXUIElement] else { continue }
                for k in kids.prefix(2500) {
                    if flagConsecutiveTimeouts >= 3 || Date() >= flagDeadline { break }
                    if let bounds = outlineBounds {
                        let role = str(k, "AXRole")
                        if role == "AXRow", let rf = copyFrame(k) {
                            if rf.height <= 0 || rf.maxY < (bounds.minY - 4) || rf.minY > (bounds.maxY + 4) {
                                continue
                            }
                        }
                    }
                    scanRow(k, 0)
                }
            }
        }
    }

    result.visited = visited
    return result
}

func findComposerControl(in window: AXUIElement, maxNodes: Int = 180, timeBudgetSec: TimeInterval = 0.5, matching: (String, String, AXUIElement) -> Bool) -> AXUIElement? {
    var visited = 0
    var consecutiveTimeouts = 0
    let deadline = Date().addingTimeInterval(timeBudgetSec)

    func visit(_ el: AXUIElement, _ depth: Int) -> AXUIElement? {
        if depth > 25 || visited >= maxNodes || consecutiveTimeouts >= 3 { return nil }
        if visited % 16 == 0 && Date() >= deadline { return nil }
        visited += 1

        let (role, ident, roleErr) = copyRoleAndId(el)
        if roleErr == .cannotComplete {
            consecutiveTimeouts += 1
            return nil
        }
        consecutiveTimeouts = 0

        if role == "AXOutline" || role == "AXColumn" { return nil }
        if isChatTranscriptScrollAreaAX(el) {
            return nil
        }
        if role == "AXButton" {
            let (title, desc) = copyTitleAndDesc(el)
            let name = title.isEmpty ? desc : title
            let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
            if matching(trimmed, ident, el) {
                return el
            }
            return nil
        }
        if leafRoles.contains(role) { return nil }

        let (kidsVal, kidsErr) = attrWithError(el, "AXChildren")
        if kidsErr == .cannotComplete {
            consecutiveTimeouts += 1
            return nil
        }
        consecutiveTimeouts = 0
        guard let kids = kidsVal as? [AXUIElement] else { return nil }

        for k in kids.prefix(200) {
            if let hit = visit(k, depth + 1) { return hit }
            if visited >= maxNodes || consecutiveTimeouts >= 3 || Date() >= deadline { break }
        }
        return nil
    }

    return visit(window, 0)
}

func findEnabledSendButton(in window: AXUIElement, maxNodes: Int = 180, timeBudgetSec: TimeInterval = 0.5) -> AXUIElement? {
    return findComposerControl(in: window, maxNodes: maxNodes, timeBudgetSec: timeBudgetSec) { trimmed, ident, el in
        isSendButton(trimmed, ident: ident) && isElementEnabled(el)
    }
}

func isStopButtonPresent(in window: AXUIElement, maxNodes: Int = 180, timeBudgetSec: TimeInterval = 0.4) -> Bool {
    return findComposerControl(in: window, maxNodes: maxNodes, timeBudgetSec: timeBudgetSec) { trimmed, ident, _ in
        isStopButton(trimmed, ident: ident)
    } != nil
}

// ---- 备份上限阻断卡片识别与放行 ----

func textIndicatesBackupLimit(_ text: String) -> Bool {
    if text.isEmpty { return false }
    let lower = text.lowercased()
    if lower.contains("backup can’t be completed")
        || lower.contains("backup can't be completed")
        || lower.contains("backup limit")
        || lower.contains("failed backups")
        || lower.contains("continue without a backup") {
        return true
    }
    return text.contains("无法完成备份")
        || text.contains("备份上限")
        || text.contains("备份失败")
        || text.contains("不备份继续")
}

func isBackupLimitContinueButton(role: String, ident: String, title: String, desc: String) -> Bool {
    guard role == "AXButton" else { return false }
    let label = title.isEmpty ? desc : title
    let trimmed = label.trimmingCharacters(in: .whitespacesAndNewlines)
    if denyWords.contains(where: { trimmed.localizedCaseInsensitiveContains($0) }) {
        return false
    }
    if ident == "tab_stop_继续" || ident == "tab_stop_Continue" {
        return true
    }
    return trimmed == "继续"
        || trimmed == "Continue"
        || trimmed.hasPrefix("继续，")
        || trimmed.hasPrefix("继续,")
        || trimmed.hasPrefix("Continue,")
        || trimmed.hasPrefix("Continue，")
}

func findBackupLimitContinueButton(in window: AXUIElement, maxNodes: Int = 220, timeBudgetSec: TimeInterval = 0.4) -> AXUIElement? {
    let deadline = Date().addingTimeInterval(timeBudgetSec)
    var visited = 0
    var timeouts = 0

    func groupHasBackupSignal(_ group: AXUIElement) -> Bool {
        if textIndicatesBackupLimit(str(group, "AXDescription")) { return true }
        var localNodes = 0
        func checkSignal(_ el: AXUIElement, _ d: Int) -> Bool {
            if d > 3 || localNodes >= 35 || visited >= maxNodes || timeouts >= 3 || Date() >= deadline { return false }
            visited += 1
            localNodes += 1
            let (role, ident, err) = copyRoleAndId(el)
            if err == .cannotComplete { timeouts += 1; return false }
            if err != .success { return false }
            timeouts = 0
            if role == "AXLink" && ident == "gemini://settings/tasks" { return true }
            if role == "AXHeading" || role == "AXStaticText" {
                let desc = str(el, "AXDescription")
                let val = copyStaticText(el)
                if textIndicatesBackupLimit(desc) || textIndicatesBackupLimit(val) { return true }
                return false
            }
            if leafRoles.contains(role) { return false }
            guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return false }
            for k in kids.prefix(16) {
                if checkSignal(k, d + 1) { return true }
            }
            return false
        }
        return checkSignal(group, 0)
    }

    func findContinueInGroup(_ el: AXUIElement, _ d: Int) -> AXUIElement? {
        if d > 4 || visited >= maxNodes || timeouts >= 3 || Date() >= deadline { return nil }
        visited += 1
        let (role, ident, err) = copyRoleAndId(el)
        if err == .cannotComplete { timeouts += 1; return nil }
        if err != .success { return nil }
        timeouts = 0
        if role == "AXButton" {
            let (t, desc) = copyTitleAndDesc(el)
            if isBackupLimitContinueButton(role: role, ident: ident, title: t, desc: desc) && isElementEnabled(el) {
                return el
            }
            return nil
        }
        if leafRoles.contains(role) { return nil }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return nil }
        for k in kids.prefix(16) {
            if let hit = findContinueInGroup(k, d + 1) { return hit }
        }
        return nil
    }

    func walk(_ el: AXUIElement, _ depth: Int) -> AXUIElement? {
        if depth > 14 || visited >= maxNodes || timeouts >= 3 || Date() >= deadline { return nil }
        visited += 1
        let (role, _, err) = copyRoleAndId(el)
        if err == .cannotComplete { timeouts += 1; return nil }
        if err != .success { return nil }
        timeouts = 0
        if (depth > 0 && (role == "AXApplication" || role == "AXOutline")) || leafRoles.contains(role) { return nil }
        if role == "AXGroup" && groupHasBackupSignal(el) {
            if let btn = findContinueInGroup(el, 0) {
                return btn
            }
        }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return nil }
        for k in kids.prefix(35) {
            if let hit = walk(k, depth + 1) { return hit }
        }
        return nil
    }

    return walk(window, 0)
}

// ---- 原生 AXVerticalScrollBar 侧边栏精确滚动 ----

func findSidebarVerticalScrollBar(in window: AXUIElement, maxDepth: Int = 14) -> AXUIElement? {
    func findScrollAreaWithOutline(_ el: AXUIElement, _ d: Int) -> AXUIElement? {
        if d > maxDepth { return nil }
        let (role, _, err) = copyRoleAndId(el)
        if err != .success || (d > 0 && role == "AXApplication") || leafRoles.contains(role) { return nil }
        if role == "AXScrollArea" {
            func hasOutline(_ sub: AXUIElement, _ sd: Int) -> Bool {
                if sd > 4 { return false }
                let sr = str(sub, "AXRole")
                if sr == "AXOutline" { return true }
                if leafRoles.contains(sr) { return false }
                guard let sk = attr(sub, "AXChildren") as? [AXUIElement] else { return false }
                return sk.prefix(12).contains { hasOutline($0, sd + 1) }
            }
            if hasOutline(el, 0) { return el }
        }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return nil }
        for k in kids.prefix(24) {
            if let hit = findScrollAreaWithOutline(k, d + 1) { return hit }
        }
        return nil
    }

    guard let area = findScrollAreaWithOutline(window, 0) else { return nil }
    if let obj = attr(area, "AXVerticalScrollBar"),
       CFGetTypeID(obj) == AXUIElementGetTypeID() {
        return (obj as! AXUIElement)
    }
    guard let kids = attr(area, "AXChildren") as? [AXUIElement] else { return nil }
    for k in kids.prefix(12) {
        if str(k, "AXRole") == "AXScrollBar" && str(k, "AXOrientation") == "AXVerticalOrientation" {
            return k
        }
    }
    return nil
}

func readSidebarScrollPos(in window: AXUIElement) -> Double? {
    guard let sb = findSidebarVerticalScrollBar(in: window),
          let num = attr(sb, "AXValue") as? NSNumber else { return nil }
    return num.doubleValue
}

func setSidebarScrollPos(in window: AXUIElement, value: Double) -> Bool {
    guard let sb = findSidebarVerticalScrollBar(in: window) else { return false }
    let clamped = min(1.0, max(0.0, value))
    return AXUIElementSetAttributeValue(sb, "AXValue" as CFString, NSNumber(value: clamped) as CFTypeRef) == .success
}

// ---- 原生 Swift AX 子代理操作引擎（零 cua-driver、零剪贴板、零焦点抢占） ----

func isProtectedMgmtTitle(_ title: String) -> Bool {
    return title.trimmingCharacters(in: .whitespacesAndNewlines).hasPrefix("[管理]")
}

func isTerminalDeletableTitle(_ title: String) -> Bool {
    let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
    return t.hasPrefix("[已完成]") || t.hasPrefix("[已完结]") || t.hasPrefix("[完结]") || t.hasPrefix("[已废弃]")
}

func canRetireMgmtRenameAX(oldTitle: String, newTitle: String, hasExplicitConvId: Bool, allowRetireMgmt: Bool) -> Bool {
    return allowRetireMgmt && hasExplicitConvId && isProtectedMgmtTitle(oldTitle) && isTerminalDeletableTitle(newTitle)
}

func isActiveProtectedSidebarLabel(_ rawLabel: String) -> Bool {
    let t = rawLabel.trimmingCharacters(in: .whitespacesAndNewlines)
    if t.hasPrefix("[进行中]") || t.hasPrefix("[待开始]") || t.hasPrefix("[阻塞]") {
        return true
    }
    let lower = t.lowercased()
    return t.hasSuffix("，进行中")
        || t.hasSuffix(", 进行中")
        || lower.hasSuffix(", in progress")
        || lower.hasSuffix("，in progress")
}

func cleanSidebarLabelAX(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    let suffixes = [
        "，需要注意", ", Needs attention", "，Needs attention",
        "，进行中", ", 进行中", ", In progress", "，In progress",
        "，失败", ", Failed", "，Failed",
        "，未读", ", Unread", "，Unread",
        "，准备就绪", ", Ready", "，Ready",
        "，就绪", ", Pinned", "，已固定",
        "，将在恢复联网后发送", ", Sending when back online"
    ]
    var changed = true
    while changed {
        changed = false
        for suf in suffixes where s.hasSuffix(suf) {
            s = String(s.dropLast(suf.count)).trimmingCharacters(in: .whitespacesAndNewlines)
            changed = true
        }
    }
    return s
}

func computeRequiredMountFolders(dir: String, extraDirs: [String], needsHome: Bool, homeDir: String) -> [String] {
    var out: [String] = []
    let homeCanon = canonicalizeMountPath(homeDir)
    let dirCanon = canonicalizeMountPath(dir)
    if needsHome {
        if !homeCanon.isEmpty { out.append(homeCanon) }
        if !dirCanon.isEmpty && !isMountPath(dirCanon, under: homeCanon) && !out.contains(dirCanon) {
            out.append(dirCanon)
        }
    } else if !dirCanon.isEmpty {
        out.append(dirCanon)
    }
    for raw in extraDirs {
        let ed = canonicalizeMountPath(raw)
        if !ed.isEmpty && !out.contains(ed) {
            if needsHome && isMountPath(ed, under: homeCanon) { continue }
            if out.contains(where: { isMountPath(ed, under: $0) }) { continue }
            out.append(ed)
        }
    }
    return out
}

func matchesContextMenuItem(title: String, desc: String, needles: [String]) -> Bool {
    let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    for n in needles {
        let nl = n.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !nl.isEmpty else { continue }
        if t.caseInsensitiveCompare(nl) == .orderedSame || d.caseInsensitiveCompare(nl) == .orderedSame {
            return true
        }
        if t.localizedCaseInsensitiveContains(nl) || d.localizedCaseInsensitiveContains(nl) {
            return true
        }
    }
    return false
}

// 专用于原生 AX 控件/菜单遍历的真正叶节点集合（严禁放入 AXMenu / AXMenuBar / AXMenuBarItem / AXToolbar / AXPopUpButton / AXComboBox / AXColumn！）
let nativeAXLeafRoles: Set<String> = [
    "AXStaticText", "AXImage", "AXScrollBar", "AXValueIndicator",
    "AXSlider", "AXProgressIndicator", "AXBusyIndicator", "AXSplitter",
    "AXRuler", "AXCheckBox", "AXRadioButton", "AXIncrementor",
    "AXTextField", "AXTextArea", "AXLink"
]

struct NativeSidebarRow {
    let el: AXUIElement
    let id: String
    let convId: String
    let rawLabel: String
    let cleanLabel: String
    let selected: Bool
}

func axParentElement(_ el: AXUIElement) -> AXUIElement? {
    guard let obj = attr(el, "AXParent"), CFGetTypeID(obj) == AXUIElementGetTypeID() else {
        return nil
    }
    return (obj as! AXUIElement)
}

func axBoolVal(_ el: AXUIElement, _ key: String) -> Bool? {
    if let b = attr(el, key) as? Bool { return b }
    if let n = attr(el, key) as? NSNumber { return n.boolValue }
    return nil
}

/// Returns true only when a large AXScrollArea wraps a chat transcript (e.g. AXGroup -> AXRow) rather than New Chat's landing composer container.
func isChatTranscriptScrollAreaAX(_ el: AXUIElement) -> Bool {
    guard str(el, "AXRole") == "AXScrollArea",
          let rect = copyFrame(el),
          rect.width > 400,
          rect.height > 200 else {
        return false
    }
    guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return false }
    var groupKids: [AXUIElement] = []
    for k in kids.prefix(16) {
        let kr = str(k, "AXRole")
        if kr == "AXButton" || kr == "AXTextArea" || kr == "AXScrollArea" {
            return false
        }
        if kr == "AXRow" || kr == "AXOutline" || kr == "AXTable" {
            return true
        }
        if kr == "AXGroup" {
            groupKids.append(k)
        }
    }
    for g in groupKids.prefix(4) {
        if let subKids = attr(g, "AXChildren") as? [AXUIElement] {
            for sk in subKids.prefix(12) {
                let sr = str(sk, "AXRole")
                if sr == "AXRow" || sr == "AXOutline" || sr == "AXTable" {
                    return true
                }
            }
        }
    }
    return false
}

func axFindFirst(
    _ root: AXUIElement,
    maxDepth: Int = 18,
    maxNodes: Int = 4000,
    skipLargeMessageScroll: Bool = false,
    skipSidebarOutline: Bool = false,
    pred: (AXUIElement, String, String) -> Bool
) -> AXUIElement? {
    var visited = 0
    func walk(_ el: AXUIElement, _ d: Int) -> AXUIElement? {
        if d > maxDepth || visited >= maxNodes { return nil }
        visited += 1
        let (role, ident, err) = copyRoleAndId(el)
        if err != .success { return nil }
        if d > 0 && role == "AXApplication" { return nil }
        if skipSidebarOutline && d > 0 && (role == "AXOutline" || ident.hasPrefix("sidebar.conversation.")) {
            return nil
        }
        if pred(el, role, ident) { return el }
        if d > 0 && nativeAXLeafRoles.contains(role) { return nil }
        if skipLargeMessageScroll && d > 0 && isChatTranscriptScrollAreaAX(el) {
            return nil
        }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return nil }
        for k in kids.prefix(600) {
            if let hit = walk(k, d + 1) { return hit }
        }
        return nil
    }
    return walk(root, 0)
}

func axFindAllMatching(
    _ root: AXUIElement,
    maxDepth: Int = 16,
    maxNodes: Int = 4000,
    skipLargeMessageScroll: Bool = false,
    skipSidebarOutline: Bool = false,
    pred: (AXUIElement, String, String) -> Bool
) -> [AXUIElement] {
    var out: [AXUIElement] = []
    var visited = 0
    func walk(_ el: AXUIElement, _ d: Int) {
        if d > maxDepth || visited >= maxNodes { return }
        visited += 1
        let (role, ident, err) = copyRoleAndId(el)
        if err != .success { return }
        if d > 0 && role == "AXApplication" { return }
        if skipSidebarOutline && d > 0 && (role == "AXOutline" || ident.hasPrefix("sidebar.conversation.")) {
            return
        }
        if pred(el, role, ident) { out.append(el) }
        if d > 0 && nativeAXLeafRoles.contains(role) { return }
        if skipLargeMessageScroll && d > 0 && isChatTranscriptScrollAreaAX(el) {
            return
        }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
        for k in kids.prefix(600) { walk(k, d + 1) }
    }
    walk(root, 0)
    return out
}

func axWaitUntil(timeoutSec: Double, intervalMs: UInt32 = 50, _ cond: () -> Bool) -> Bool {
    let deadline = Date().addingTimeInterval(timeoutSec)
    while Date() < deadline {
        if cond() { return true }
        usleep(intervalMs * 1000)
    }
    return cond()
}

@discardableResult
func runBackgroundProcessAX(_ path: String, _ args: [String]) -> Int32 {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    do {
        try p.run()
        p.waitUntilExit()
        return p.terminationStatus
    } catch {
        return -1
    }
}

func withNativeAXOperationLock(timeoutSec: Double = 30.0, _ body: () -> Void) -> Bool {
    let fm = FileManager.default
    var lockPath = dispatchStateDir + "/native-ax.lock"
    let parentDir = (lockPath as NSString).deletingLastPathComponent
    if !fm.fileExists(atPath: parentDir) {
        try? fm.createDirectory(atPath: parentDir, withIntermediateDirectories: true)
    }
    var fd = open(lockPath, O_CREAT | O_RDWR, 0o600)
    if fd < 0 {
        lockPath = "/tmp/gemini-allow-native-ax.lock"
        fd = open(lockPath, O_CREAT | O_RDWR, 0o600)
    }
    guard fd >= 0 else {
        body()
        return true
    }
    defer {
        _ = flock(fd, LOCK_UN)
        close(fd)
    }
    let deadline = Date().addingTimeInterval(timeoutSec)
    var acquired = false
    while Date() < deadline {
        if flock(fd, LOCK_EX | LOCK_NB) == 0 {
            acquired = true
            break
        }
        usleep(40_000)
    }
    if !acquired && flock(fd, LOCK_EX | LOCK_NB) == 0 {
        acquired = true
    }
    guard acquired else { return false }
    body()
    return true
}

func listGeminiAndPanelCGWindows() -> [[String: Any]] {
    let geminiPids = Set(targetApps().map { Int($0.processIdentifier) })
    let panelServicePids = Set(
        NSWorkspace.shared.runningApplications
            .filter { app in
                let bid = (app.bundleIdentifier ?? "").lowercased()
                let name = (app.localizedName ?? "").lowercased()
                return bid.contains("openandsavepanelservice")
                    || name.contains("open and save panel")
                    || name.contains("打开和存储面板")
            }
            .map { Int($0.processIdentifier) }
    )
    guard let infoList = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
        return []
    }
    var results: [[String: Any]] = []
    for item in infoList {
        guard let wid = item[kCGWindowNumber as String] as? Int,
              let pid = item[kCGWindowOwnerPID as String] as? Int,
              wid > 0 else { continue }
        let owner = (item[kCGWindowOwnerName as String] as? String) ?? ""
        let title = (item[kCGWindowName as String] as? String) ?? ""
        let layer = (item[kCGWindowLayer as String] as? Int) ?? 0
        let ownerLow = owner.lowercased()
        let isGemini = geminiPids.contains(pid) || ownerLow == "gemini"
        let isPanel = panelServicePids.contains(pid)
            || ownerLow.contains("open and save panel")
            || title == "Open" || title == "打开"
        guard isGemini || isPanel else { continue }
        if let bounds = item[kCGWindowBounds as String] as? [String: Any] {
            let w = (bounds["Width"] as? Double) ?? Double((bounds["Width"] as? Int) ?? 0)
            let h = (bounds["Height"] as? Double) ?? Double((bounds["Height"] as? Int) ?? 0)
            if w < 120 || h < 80 { continue }
        }
        results.append([
            "window_id": wid,
            "pid": pid,
            "owner": owner,
            "title": title,
            "layer": layer,
            "kind": isPanel ? "openpanel" : "win",
        ])
    }
    return results
}

// ---- 对齐 geminidock 的桌面状态快照与 <1s 焦点无感恢复 ----

struct DesktopSnapshotAX {
    let geminiPrevState: String // minimized | hidden | behind | front
    let prevNonGeminiApp: NSRunningApplication?
    let prevFocusedElement: AXUIElement?
    let prevAppName: String
}

func computeDesktopRestoreStepsAX(geminiPrevState: String, hasPrevNonGeminiApp: Bool, hasPrevFocus: Bool) -> [String] {
    var steps: [String] = []
    if geminiPrevState == "minimized" {
        steps.append("minimize_gemini")
    } else if geminiPrevState == "hidden" {
        steps.append("hide_gemini")
    }
    if hasPrevNonGeminiApp {
        steps.append("reactivate_prev_app")
        if hasPrevFocus {
            steps.append("restore_prev_focus")
        }
    }
    return steps
}

func captureDesktopSnapshotAX(app: NSRunningApplication, window: AXUIElement?) -> DesktopSnapshotAX {
    let frontmost = NSWorkspace.shared.frontmostApplication
    let isMinimized = window.flatMap { axBoolVal($0, "AXMinimized") } == true
    let geminiState: String
    if isMinimized {
        geminiState = "minimized"
    } else if app.isHidden {
        geminiState = "hidden"
    } else if frontmost?.processIdentifier == app.processIdentifier || targetBundleIds.contains(frontmost?.bundleIdentifier ?? "") {
        geminiState = "front"
    } else {
        geminiState = "behind"
    }

    var prevApp: NSRunningApplication? = nil
    var prevFocused: AXUIElement? = nil
    let prevName = frontmost?.localizedName ?? ""
    if let fm = frontmost,
       fm.processIdentifier != app.processIdentifier,
       !targetBundleIds.contains(fm.bundleIdentifier ?? ""),
       !fm.isTerminated {
        prevApp = fm
        let prevAX = AXUIElementCreateApplication(fm.processIdentifier)
        AXUIElementSetMessagingTimeout(prevAX, 0.4)
        if let focusedObj = attr(prevAX, "AXFocusedUIElement"),
           CFGetTypeID(focusedObj) == AXUIElementGetTypeID() {
            prevFocused = (focusedObj as! AXUIElement)
        }
    }
    return DesktopSnapshotAX(
        geminiPrevState: geminiState,
        prevNonGeminiApp: prevApp,
        prevFocusedElement: prevFocused,
        prevAppName: prevName
    )
}

func activatePreviousNonGeminiAppAX(_ prevApp: NSRunningApplication, geminiPID: pid_t) -> Bool {
    guard prevApp.processIdentifier != geminiPID,
          !targetBundleIds.contains(prevApp.bundleIdentifier ?? ""),
          !prevApp.isTerminated else {
        return false
    }
    if #available(macOS 14.0, *) {
        return prevApp.activate()
    }
    return prevApp.activate(options: NSApplication.ActivationOptions(rawValue: 2))
}

func restoreDesktopSnapshotAX(_ snapshot: DesktopSnapshotAX, app: NSRunningApplication, axApp: AXUIElement, window: AXUIElement?) {
    let steps = computeDesktopRestoreStepsAX(
        geminiPrevState: snapshot.geminiPrevState,
        hasPrevNonGeminiApp: snapshot.prevNonGeminiApp != nil,
        hasPrevFocus: snapshot.prevFocusedElement != nil
    )
    for step in steps {
        switch step {
        case "minimize_gemini":
            if let w = window ?? findMainChatWindowAX(in: axApp, preferSecondary: false)?.window {
                _ = AXUIElementSetAttributeValue(w, "AXMinimized" as CFString, kCFBooleanTrue)
            }
        case "hide_gemini":
            _ = AXUIElementSetAttributeValue(axApp, "AXHidden" as CFString, kCFBooleanTrue)
        case "reactivate_prev_app":
            if let prev = snapshot.prevNonGeminiApp {
                _ = activatePreviousNonGeminiAppAX(prev, geminiPID: app.processIdentifier)
            }
        case "restore_prev_focus":
            if let fEl = snapshot.prevFocusedElement {
                _ = AXUIElementSetAttributeValue(fEl, "AXFocused" as CFString, kCFBooleanTrue)
            }
        default:
            break
        }
    }
}

func prepareWindowForModalPopupAX(app: NSRunningApplication, axApp: AXUIElement, window: AXUIElement, activateApp: Bool) {
    if app.isHidden {
        _ = AXUIElementSetAttributeValue(axApp, "AXHidden" as CFString, kCFBooleanFalse)
        usleep(60_000)
    }
    if axBoolVal(window, "AXMinimized") == true {
        _ = AXUIElementSetAttributeValue(window, "AXMinimized" as CFString, kCFBooleanFalse)
        usleep(100_000)
    }
    if shouldAllowFocusElevationAX(noFocusSteal: axNoFocusStealEnabled, requestedActivate: activateApp) {
        if #available(macOS 14.0, *) {
            _ = app.activate()
        } else {
            _ = app.activate(options: NSApplication.ActivationOptions(rawValue: 2))
        }
        _ = AXUIElementPerformAction(window, "AXRaise" as CFString)
        _ = AXUIElementSetAttributeValue(window, "AXMain" as CFString, kCFBooleanTrue)
        _ = AXUIElementSetAttributeValue(window, "AXFocused" as CFString, kCFBooleanTrue)
        usleep(120_000)
    }
}

// ---- 窗口查找、后台冷启动与无窗自动建窗（根治 gemini_not_running / no_chat_window） ----

func windowHasNativeGeminiUI(_ window: AXUIElement, maxNodes: Int = 1200) -> Bool {
    let title = str(window, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    let ident = str(window, "AXIdentifier")
    let subrole = str(window, "AXSubrole")
    if ident == "open-panel" || isSettingsWindowTitle(title) || title == "Open" || title == "打开" || title == "Choose" || title == "选择" {
        return false
    }
    if subrole == "AXDialog" || subrole == "AXSystemDialog" || subrole == "AXFloatingWindow" {
        return false
    }
    let isMinimized = (axBoolVal(window, "AXMinimized") == true)
    if !isMinimized, let frame = copyFrame(window), (frame.width < 260 || frame.height < 200) {
        return false
    }
    if axFindFirst(window, maxDepth: 12, maxNodes: min(400, maxNodes), skipLargeMessageScroll: true, pred: { el, role, elId in
        if elId == settingsSearchFieldId { return true }
        if role == "AXTextField" || role == "AXTextArea" {
            let desc = str(el, "AXDescription")
            let ph = str(el, "AXPlaceholderValue")
            return isSettingsSearchElement(elId, desc: desc, ph: ph)
        }
        return false
    }) != nil {
        return false
    }
    if axFindFirst(window, maxDepth: 16, maxNodes: min(maxNodes, 1200), skipLargeMessageScroll: true, pred: { el, role, elId in
        if elId.hasPrefix("sidebar.conversation.") || elId == "chat-input-mode-assign" || elId == composerInputId || elId == sendButtonId || elId == stopButtonId {
            return true
        }
        if role == "AXOutline" || role == "AXSplitGroup" {
            return true
        }
        if role == "AXButton" {
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return lbl == "New chat" || lbl == "New Chat" || lbl == "发起新对话" || lbl == "Folders" || lbl == "文件夹"
        }
        return false
    }) != nil {
        return true
    }
    if subrole == "AXStandardWindow" && (title == "Gemini" || title.hasPrefix("Gemini -") || title.hasPrefix("Gemini –") || title.hasPrefix("Gemini —")) {
        return true
    }
    return false
}

func listChatWindowsAX(in axApp: AXUIElement) -> [AXUIElement] {
    guard let wins = attr(axApp, "AXWindows") as? [AXUIElement] else { return [] }
    return wins.filter { windowHasNativeGeminiUI($0) }
}

func findMainChatWindowAX(in axApp: AXUIElement, preferSecondary: Bool = true) -> (window: AXUIElement, isSecondary: Bool)? {
    let chatWins = listChatWindowsAX(in: axApp)
    guard !chatWins.isEmpty else { return nil }
    if preferSecondary && chatWins.count >= 2 {
        return (chatWins[chatWins.count - 1], true)
    }
    // 优先选择主标题为 Gemini 的标准聊天窗
    if let main = chatWins.first(where: {
        let t = str($0, "AXTitle")
        return t == "Gemini" || t.hasPrefix("Gemini -") || t.hasPrefix("Gemini –") || t.hasPrefix("Gemini —")
    }) {
        return (main, false)
    }
    return (chatWins[0], false)
}

func ensureGeminiRunningAX(allowLaunch: Bool) -> NSRunningApplication? {
    let primaryRunning = NSRunningApplication.runningApplications(withBundleIdentifier: "com.google.GeminiMacOS").filter { !$0.isTerminated }
    if let first = primaryRunning.first { return first }
    let allRunning = targetApps().filter { !$0.isTerminated }
    if let first = allRunning.first { return first }
    guard allowLaunch else { return nil }
    let geminiAppPath = "/Applications/Gemini.app"
    guard FileManager.default.fileExists(atPath: geminiAppPath) else { return nil }
    _ = runBackgroundProcessAX("/usr/bin/open", ["-g", "-j", "-a", geminiAppPath])
    _ = axWaitUntil(timeoutSec: 12.0, intervalMs: 200) {
        !NSRunningApplication.runningApplications(withBundleIdentifier: "com.google.GeminiMacOS").filter({ !$0.isTerminated }).isEmpty
    }
    usleep(600_000)
    return NSRunningApplication.runningApplications(withBundleIdentifier: "com.google.GeminiMacOS").first(where: { !$0.isTerminated })
        ?? targetApps().first(where: { !$0.isTerminated })
}

struct OpenPanelHandleAX {
    let panel: AXUIElement
    let pid: pid_t
    let isXPCService: Bool
}

func findOpenPanelAX(axApp: AXUIElement, geminiPID: pid_t, mainWindow: AXUIElement? = nil) -> OpenPanelHandleAX? {
    if let wins = attr(axApp, "AXWindows") as? [AXUIElement] {
        for w in wins {
            let ident = str(w, "AXIdentifier")
            let title = str(w, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
            if ident == "open-panel" || title == "Open" || title == "打开" || title == "Choose" || title == "选择" {
                return OpenPanelHandleAX(panel: w, pid: geminiPID, isXPCService: false)
            }
        }
    }
    if let mw = mainWindow {
        if let sh = axFindFirst(mw, maxDepth: 5, maxNodes: 200, skipLargeMessageScroll: true, pred: { el, role, ident in
            if ident == "open-panel" { return true }
            guard role == "AXSheet" || role == "AXDialog" else { return false }
            return axFindFirst(el, maxDepth: 5, maxNodes: 120, pred: { _, _, cId in
                cId == "OKButton" || cId == "CancelButton" || cId == "PathTextField"
            }) != nil
        }) {
            return OpenPanelHandleAX(panel: sh, pid: geminiPID, isXPCService: false)
        }
    }
    for svcApp in NSWorkspace.shared.runningApplications where !svcApp.isTerminated {
        let bid = (svcApp.bundleIdentifier ?? "").lowercased()
        let name = (svcApp.localizedName ?? "").lowercased()
        guard bid.contains("openandsavepanelservice")
            || name.contains("open and save panel")
            || name.contains("打开和存储面板") else { continue }
        let svcAX = AXUIElementCreateApplication(svcApp.processIdentifier)
        AXUIElementSetMessagingTimeout(svcAX, 0.6)
        if let sWins = attr(svcAX, "AXWindows") as? [AXUIElement] {
            for sw in sWins {
                let st = str(sw, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
                let sid = str(sw, "AXIdentifier")
                let hasPanelCtrl = (sid == "open-panel" || st == "Open" || st == "打开" || st == "Choose" || st == "选择" || st == "Go to Folder" || st == "前往文件夹")
                    || axFindFirst(sw, maxDepth: 6, maxNodes: 200, pred: { _, _, cid in
                        cid == "OKButton" || cid == "CancelButton" || cid == "PathTextField"
                    }) != nil
                if hasPanelCtrl {
                    return OpenPanelHandleAX(panel: sw, pid: svcApp.processIdentifier, isXPCService: true)
                }
            }
        }
    }
    return nil
}

func collectNonMenuBarPopupMenusAX(
    in root: AXUIElement,
    maxDepth: Int = 15,
    maxNodes: Int = 1200,
    includePopovers: Bool = false
) -> [AXUIElement] {
    var out: [AXUIElement] = []
    var visited = 0
    func walk(_ el: AXUIElement, _ d: Int) {
        if d > maxDepth || visited >= maxNodes { return }
        visited += 1
        let (role, ident, err) = copyRoleAndId(el)
        if err != .success { return }
        if d > 0 && role == "AXApplication" { return }
        // 严格排除应用顶栏 AXMenuBar / AXMenuBarItem 及其整棵子树，杜绝误扫顶栏菜单
        if role == "AXMenuBar" || role == "AXMenuBarItem" { return }
        if ident.hasPrefix("sidebar.conversation.") || role == "AXOutline" { return }
        if (role == "AXMenu" || (includePopovers && role == "AXPopover")) && !ident.hasPrefix("sidebar.conversation.") {
            out.append(el)
            return
        }
        if d > 0 && nativeAXLeafRoles.contains(role) { return }
        if d > 0 && isChatTranscriptScrollAreaAX(el) {
            return
        }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
        if d == 0 && role == "AXApplication" {
            // 先检查 AXApplication 直属弹出菜单/Popover，再递归非窗口子节点，最后递归 AXWindow（防窗口子树耗尽预算）
            var directPopups: [AXUIElement] = []
            var nonWindowKids: [AXUIElement] = []
            var windowKids: [AXUIElement] = []
            for k in kids.prefix(400) {
                let (kr, kId, kErr) = copyRoleAndId(k)
                if kErr != .success { continue }
                if kr == "AXMenuBar" || kr == "AXMenuBarItem" || kr == "AXOutline" || kId.hasPrefix("sidebar.conversation.") {
                    continue
                }
                if kr == "AXMenu" || (includePopovers && kr == "AXPopover") {
                    directPopups.append(k)
                } else if kr == "AXWindow" {
                    windowKids.append(k)
                } else {
                    nonWindowKids.append(k)
                }
            }
            for p in directPopups {
                if visited >= maxNodes { break }
                visited += 1
                out.append(p)
            }
            for nk in nonWindowKids {
                if visited >= maxNodes { break }
                walk(nk, d + 1)
            }
            for wk in windowKids {
                if visited >= maxNodes { break }
                walk(wk, d + 1)
            }
            return
        }
        for k in kids.prefix(400) {
            if visited >= maxNodes { break }
            walk(k, d + 1)
        }
    }
    walk(root, 0)
    return out
}

func isFastAuxiliaryPopupWindowAX(_ node: AXUIElement, mainWindow: AXUIElement?) -> Bool {
    if let mw = mainWindow, CFEqual(node, mw) {
        return false
    }
    let role = str(node, "AXRole")
    let ident = str(node, "AXIdentifier")
    let wt = str(node, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    let subrole = str(node, "AXSubrole")
    if isModalDialogWindowRoleAX(role: role, subrole: subrole) {
        return false
    }
    if ident == "open-panel"
        || isSettingsWindowTitle(wt)
        || wt == "Open"
        || wt == "打开"
        || wt == "Choose"
        || wt == "选择"
        || wt == "Gemini"
        || wt.hasPrefix("Gemini -")
        || wt.hasPrefix("Gemini –")
        || wt.hasPrefix("Gemini —") {
        return false
    }
    if subrole == "AXPopover"
        || subrole == "AXFloatingWindow"
        || subrole == "AXSystemFloatingWindow"
        || subrole == "AXUnknown"
        || (wt.isEmpty && !subrole.isEmpty && subrole != "AXStandardWindow") {
        return true
    }
    if wt.isEmpty, let frame = copyFrame(node),
       frame.width > 20 && frame.width <= 680 && frame.height > 20 && frame.height <= 760 {
        return true
    }
    return !windowHasNativeGeminiUI(node, maxNodes: 250)
}

func cancelAllMenus(in roots: [AXUIElement], targetPID: pid_t? = nil) {
    let mainWin = roots.first(where: { str($0, "AXRole") == "AXWindow" })
    var sawAuxWindow = false
    var sawUnclosedPopover = false
    var sawModalDialog = false
    for root in roots {
        let rootRole = str(root, "AXRole")
        if rootRole == "AXApplication" {
            if let appChildren = attr(root, "AXChildren") as? [AXUIElement] {
                for c in appChildren {
                    let (r, ident, err) = copyRoleAndId(c)
                    if err != .success { continue }
                    let sr = str(c, "AXSubrole")
                    if isModalDialogWindowRoleAX(role: r, subrole: sr) {
                        sawModalDialog = true
                        continue
                    }
                    if (r == "AXMenu" || r == "AXPopover") && !ident.hasPrefix("sidebar.conversation.") {
                        if AXUIElementPerformAction(c, "AXCancel" as CFString) != .success {
                            sawUnclosedPopover = true
                        }
                    } else if r == "AXWindow" && isFastAuxiliaryPopupWindowAX(c, mainWindow: mainWin) {
                        sawAuxWindow = true
                        _ = AXUIElementPerformAction(c, "AXCancel" as CFString)
                    }
                }
            }
            if let appWins = attr(root, "AXWindows") as? [AXUIElement] {
                for w in appWins {
                    let wr = str(w, "AXRole")
                    let wsr = str(w, "AXSubrole")
                    if isModalDialogWindowRoleAX(role: wr, subrole: wsr) {
                        sawModalDialog = true
                        continue
                    }
                    if isFastAuxiliaryPopupWindowAX(w, mainWindow: mainWin) {
                        sawAuxWindow = true
                        _ = AXUIElementPerformAction(w, "AXCancel" as CFString)
                    }
                }
            }
        } else if rootRole == "AXWindow" {
            if let kids = attr(root, "AXChildren") as? [AXUIElement] {
                for k in kids {
                    let kr = str(k, "AXRole")
                    let ksr = str(k, "AXSubrole")
                    if isModalDialogWindowRoleAX(role: kr, subrole: ksr) {
                        sawModalDialog = true
                        break
                    }
                }
            }
        }
        let menus = collectNonMenuBarPopupMenusAX(in: root, maxDepth: 12, maxNodes: 400, includePopovers: true)
        for m in menus {
            if AXUIElementPerformAction(m, "AXCancel" as CFString) != .success {
                sawUnclosedPopover = true
            }
        }
    }
    if (sawAuxWindow || sawUnclosedPopover), !sawModalDialog, let pid = targetPID {
        postKeyComboCGEvent(keyCode: 53, flags: [], targetPID: pid, useHID: false)
    }
}

func collectFastPopupContainersAX(
    axApp: AXUIElement,
    window: AXUIElement,
    triggerBtn: AXUIElement? = nil
) -> [AXUIElement] {
    var containers: [AXUIElement] = []
    func appendUnique(_ el: AXUIElement) {
        if !containers.contains(where: { CFEqual($0, el) }) {
            containers.append(el)
        }
    }

    // Priority 0: 检查触发按钮自身的 AXShownMenuUIElement / AXMenu / 子弹出树
    if let tb = triggerBtn {
        for attrName in ["AXShownMenuUIElement", "AXMenu"] {
            if let mObj = attr(tb, attrName), CFGetTypeID(mObj) == AXUIElementGetTypeID() {
                appendUnique(mObj as! AXUIElement)
            }
        }
        for pop in collectNonMenuBarPopupMenusAX(in: tb, maxDepth: 5, maxNodes: 120, includePopovers: true) {
            appendUnique(pop)
        }
    }

    // Priority 1: 检查 axApp 直属 children 中的 AXMenu / AXPopover / 辅助弹出窗口
    if let appChildren = attr(axApp, "AXChildren") as? [AXUIElement] {
        for c in appChildren {
            let (r, ident, err) = copyRoleAndId(c)
            if err != .success { continue }
            if (r == "AXMenu" || r == "AXPopover") && !ident.hasPrefix("sidebar.conversation.") {
                appendUnique(c)
            } else if r == "AXWindow" && isFastAuxiliaryPopupWindowAX(c, mainWindow: window) {
                appendUnique(c)
            }
        }
    }

    // Priority 2: 从当前焦点元素沿 AXParent 向上直达弹出容器（遇到 AXMenuBar 立即丢弃）
    if let focusedObj = attr(axApp, "AXFocusedUIElement"), CFGetTypeID(focusedObj) == AXUIElementGetTypeID() {
        var cur: AXUIElement? = (focusedObj as! AXUIElement)
        var hitMenuBar = false
        var candidatePopup: AXUIElement? = nil
        for _ in 0..<14 {
            guard let node = cur else { break }
            if CFEqual(node, window) { break }
            let (r, ident, err) = copyRoleAndId(node)
            if err != .success || r == "AXApplication" { break }
            if r == "AXMenuBar" || r == "AXMenuBarItem" {
                hitMenuBar = true
                break
            }
            if (r == "AXMenu" || r == "AXPopover") && !ident.hasPrefix("sidebar.conversation.") {
                candidatePopup = node
            } else if r == "AXWindow" && isFastAuxiliaryPopupWindowAX(node, mainWindow: window) {
                if candidatePopup == nil { candidatePopup = node }
            }
            cur = axParentElement(node)
        }
        if !hitMenuBar, let pop = candidatePopup {
            appendUnique(pop)
        }
    }

    // Priority 4 (fast): 扫描 axApp.AXWindows 中的弹出窗口（兼容 layer == 101 无边框弹出菜单窗口与 NSPopover）
    if let appWins = attr(axApp, "AXWindows") as? [AXUIElement] {
        for w in appWins where isFastAuxiliaryPopupWindowAX(w, mainWindow: window) {
            appendUnique(w)
        }
    }

    return containers
}

func collectDeepPopupContainersAX(
    axApp: AXUIElement,
    window: AXUIElement,
    maxWindowNodes: Int = 900,
    maxAppNodes: Int = 900
) -> [AXUIElement] {
    var containers: [AXUIElement] = []
    func appendUnique(_ el: AXUIElement) {
        if !containers.contains(where: { CFEqual($0, el) }) {
            containers.append(el)
        }
    }
    for pop in collectNonMenuBarPopupMenusAX(in: window, maxDepth: 14, maxNodes: maxWindowNodes, includePopovers: true) {
        appendUnique(pop)
    }
    for pop in collectNonMenuBarPopupMenusAX(in: axApp, maxDepth: 14, maxNodes: maxAppNodes, includePopovers: true) {
        appendUnique(pop)
    }
    return containers
}

func collectPopupContainersAX(
    axApp: AXUIElement,
    window: AXUIElement,
    triggerBtn: AXUIElement? = nil,
    maxWindowNodes: Int = 900,
    maxAppNodes: Int = 900
) -> [AXUIElement] {
    let fast = collectFastPopupContainersAX(axApp: axApp, window: window, triggerBtn: triggerBtn)
    if !fast.isEmpty {
        return fast
    }
    return collectDeepPopupContainersAX(axApp: axApp, window: window, maxWindowNodes: maxWindowNodes, maxAppNodes: maxAppNodes)
}

func dismissStaleDialogsAX(axApp: AXUIElement, geminiPID: pid_t, window: AXUIElement?) {
    var roots: [AXUIElement] = [axApp]
    if let w = window { roots.insert(w, at: 0) }
    cancelAllMenus(in: roots, targetPID: geminiPID)

    if let op = findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: window) {
        if let cancelBtn = axFindFirst(op.panel, maxDepth: 7, maxNodes: 250, pred: { el, role, ident in
            if ident == "CancelButton" { return true }
            guard role == "AXButton" else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return lbl == "Cancel" || lbl == "取消"
        }) {
            _ = AXUIElementPerformAction(cancelBtn, "AXPress" as CFString)
            _ = axWaitUntil(timeoutSec: 1.5, intervalMs: 50) {
                findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: window) == nil
            }
        }
    }

    if let w = window,
       let sheet = findDialogOrSheetFastAX(in: w, axApp: axApp, allowPopover: false) {
        if let cancelBtn = axFindFirst(sheet, maxDepth: 7, maxNodes: 120, pred: { el, role, ident in
            if ident == "action-button-2" || ident == "CancelButton" { return true }
            guard role == "AXButton" else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return lbl == "Cancel" || lbl == "取消"
        }) {
            _ = AXUIElementPerformAction(cancelBtn, "AXPress" as CFString)
            _ = axWaitUntil(timeoutSec: 1.5, intervalMs: 50) {
                findDialogOrSheetFastAX(in: w, axApp: axApp, allowPopover: false) == nil
            }
        }
    }
}

func ensureGeminiChatWindowAX(
    allowLaunch: Bool,
    allowCreateWindow: Bool,
    preferSecondary: Bool,
    avoidDraftOnPrimary: Bool
) -> (app: NSRunningApplication?, axApp: AXUIElement?, picked: (window: AXUIElement, isSecondary: Bool)?, errorCode: String?, errorDetail: String?) {
    guard let app = ensureGeminiRunningAX(allowLaunch: allowLaunch) else {
        return (nil, nil, nil, "gemini_not_running", "Gemini.app is not running")
    }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.2)

    if let existing = findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) {
        if avoidDraftOnPrimary && !existing.isSecondary && dedicatedWorkerWindowEnabled {
            if hasComposerDraftAX(in: existing.window) || isStopButtonPresent(in: existing.window) {
                _ = tryOpenDedicatedWorkerWindow(axApp: axApp, pid: app.processIdentifier)
                if let refreshed = findMainChatWindowAX(in: axApp, preferSecondary: true), refreshed.isSecondary {
                    return (app, axApp, refreshed, nil, nil)
                }
            }
        }
        return (app, axApp, existing, nil, nil)
    }

    // 搜遍其他 targetApps（如存在多个进程句柄）
    for cand in targetApps() where cand.processIdentifier != app.processIdentifier && !cand.isTerminated {
        let candAX = AXUIElementCreateApplication(cand.processIdentifier)
        AXUIElementSetMessagingTimeout(candAX, 1.2)
        if let found = findMainChatWindowAX(in: candAX, preferSecondary: preferSecondary) {
            return (cand, candAX, found, nil, nil)
        }
    }

    guard allowCreateWindow else {
        return (app, axApp, nil, "no_chat_window", "no readable Gemini.app chat window")
    }

    // 无可用聊天窗口时：优先后台唤醒已隐藏的现有窗口，再回退新建窗口，避免误报 no_chat_window 或额外开空窗
    let snapshot = captureDesktopSnapshotAX(app: app, window: nil)
    if app.isHidden {
        _ = AXUIElementSetAttributeValue(axApp, "AXHidden" as CFString, kCFBooleanFalse)
        if axWaitUntil(timeoutSec: 0.8, intervalMs: 60, {
            findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) != nil
        }), let unhiddenPicked = findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) {
            return (app, axApp, unhiddenPicked, nil, nil)
        }
    }
    var created = false

    if let mbObj = attr(axApp, "AXMenuBar"), CFGetTypeID(mbObj) == AXUIElementGetTypeID() {
        let mb = mbObj as! AXUIElement
        let openTitles: Set<String> = ["打开应用", "Open App", "Open Gemini", "New Window", "新建窗口", "发起新对话", "New Chat", "New chat"]
        if let openItem = axFindFirst(mb, maxDepth: 6, maxNodes: 400, pred: { el, role, _ in
            guard role == "AXMenuItem" && isElementEnabled(el) else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return openTitles.contains(lbl)
        }) {
            if AXUIElementPerformAction(openItem, "AXPress" as CFString) == .success {
                created = axWaitUntil(timeoutSec: 3.5, intervalMs: 100) {
                    findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) != nil
                }
            }
        }
    }

    if !created {
        _ = runBackgroundProcessAX("/usr/bin/open", ["-g", "googlegemini://newchat"])
        created = axWaitUntil(timeoutSec: 5.5, intervalMs: 120) {
            findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) != nil
        }
    }

    if !created {
        _ = runBackgroundProcessAX("/usr/bin/open", ["-g", "-a", "/Applications/Gemini.app"])
        created = axWaitUntil(timeoutSec: 4.5, intervalMs: 120) {
            findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) != nil
        }
    }

    guard let newPicked = findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) else {
        restoreDesktopSnapshotAX(snapshot, app: app, axApp: axApp, window: nil)
        return (app, axApp, nil, "no_chat_window", "failed to open or create Gemini.app chat window")
    }
    restoreDesktopSnapshotAX(snapshot, app: app, axApp: axApp, window: newPicked.window)
    return (app, axApp, findMainChatWindowAX(in: axApp, preferSecondary: preferSecondary) ?? newPicked, nil, nil)
}

// ---- 侧边栏读取、SQLite ID 双向消歧与精细滚动 ----

func ensureSidebarVisibleAX(in window: AXUIElement, axApp: AXUIElement? = nil) -> Bool {
    if axFindFirst(window, maxDepth: 14, maxNodes: 800, skipLargeMessageScroll: true, pred: { _, role, ident in
        role == "AXOutline" || ident.hasPrefix("sidebar.conversation.")
    }) != nil {
        return true
    }
    if let toggleBtn = axFindFirst(window, maxDepth: 12, maxNodes: 600, skipLargeMessageScroll: true, pred: { el, role, ident in
        guard role == "AXButton" else { return false }
        let (t, d) = copyTitleAndDesc(el)
        let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
        return ident == "sidebar_toggle"
            || ident.localizedCaseInsensitiveContains("sidebar")
            || lbl == "Toggle Sidebar"
            || lbl == "切换边栏"
            || lbl == "显示边栏"
            || lbl == "Show Sidebar"
    }) {
        _ = AXUIElementPerformAction(toggleBtn, "AXPress" as CFString)
        if axWaitUntil(timeoutSec: 1.5, intervalMs: 60, {
            axFindFirst(window, maxDepth: 14, maxNodes: 800, skipLargeMessageScroll: true, pred: { _, role, ident in
                role == "AXOutline" || ident.hasPrefix("sidebar.conversation.")
            }) != nil
        }) {
            return true
        }
    }
    if let appAX = axApp,
       let mbObj = attr(appAX, "AXMenuBar"),
       CFGetTypeID(mbObj) == AXUIElementGetTypeID() {
        let mb = mbObj as! AXUIElement
        let showTitles: Set<String> = ["Show Sidebar", "显示边栏", "顯示側邊欄"]
        if let showItem = axFindFirst(mb, maxDepth: 6, maxNodes: 400, pred: { el, role, _ in
            guard role == "AXMenuItem" && isElementEnabled(el) else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return showTitles.contains(lbl)
        }) {
            _ = AXUIElementPerformAction(showItem, "AXPress" as CFString)
            return axWaitUntil(timeoutSec: 1.2, intervalMs: 60) {
                axFindFirst(window, maxDepth: 14, maxNodes: 800, skipLargeMessageScroll: true, pred: { _, role, ident in
                    role == "AXOutline" || ident.hasPrefix("sidebar.conversation.")
                }) != nil
            }
        }
    }
    return false
}

func candidateSidebarWindowsAX(in axApp: AXUIElement, preferred: AXUIElement) -> [AXUIElement] {
    var out: [AXUIElement] = [preferred]
    for cw in listChatWindowsAX(in: axApp) {
        if !out.contains(where: { CFEqual($0, cw) }) {
            out.append(cw)
        }
    }
    return out
}

func pickWindowWithVisibleSidebarAX(in axApp: AXUIElement, preferred: AXUIElement) -> AXUIElement {
    _ = ensureSidebarVisibleAX(in: preferred, axApp: axApp)
    if !listSidebarRowsAX(in: preferred, visibleOnly: true).isEmpty {
        return preferred
    }
    for cand in candidateSidebarWindowsAX(in: axApp, preferred: preferred) where !CFEqual(cand, preferred) {
        _ = ensureSidebarVisibleAX(in: cand, axApp: nil)
        if !listSidebarRowsAX(in: cand, visibleOnly: true).isEmpty {
            return cand
        }
    }
    return preferred
}

func findSidebarRootContainerAX(in window: AXUIElement) -> AXUIElement {
    if let split = axFindFirst(window, maxDepth: 6, maxNodes: 120, skipLargeMessageScroll: true, pred: { _, role, _ in
        role == "AXSplitGroup"
    }), let kids = attr(split, "AXChildren") as? [AXUIElement], let first = kids.first {
        return first
    }
    return window
}

func listSidebarRowsAX(in window: AXUIElement, visibleOnly: Bool = false) -> [NativeSidebarRow] {
    _ = ensureSidebarVisibleAX(in: window)
    let sidebarRoot = findSidebarRootContainerAX(in: window)
    if let outline = axFindFirst(sidebarRoot, maxDepth: 12, maxNodes: 600, skipLargeMessageScroll: true, pred: { _, role, _ in role == "AXOutline" }) {
        var selectedSet: Set<String> = []
        if let selRows = attr(outline, "AXSelectedRows") as? [AXUIElement] {
            for sr in selRows {
                if let btn = axFindFirst(sr, maxDepth: 6, maxNodes: 80, pred: { _, role, ident in
                    role == "AXButton" && ident.hasPrefix("sidebar.conversation.")
                }) {
                    selectedSet.insert(str(btn, "AXIdentifier"))
                }
            }
        }
        var containers: [AXUIElement] = []
        if let vis = attr(outline, "AXVisibleRows") as? [AXUIElement], !vis.isEmpty {
            containers.append(contentsOf: vis)
        }
        if !visibleOnly, let kids = attr(outline, "AXChildren") as? [AXUIElement], !kids.isEmpty {
            containers.append(contentsOf: kids.prefix(500))
        }

        var rows: [NativeSidebarRow] = []
        var seen: Set<String> = []
        for c in containers {
            let btns = axFindAllMatching(c, maxDepth: 7, maxNodes: 80, pred: { _, role, ident in
                role == "AXButton" && ident.hasPrefix("sidebar.conversation.")
            })
            for btn in btns {
                let ident = str(btn, "AXIdentifier")
                guard !ident.isEmpty, seen.insert(ident).inserted else { continue }
                let (t, d) = copyTitleAndDesc(btn)
                let raw = (d.isEmpty ? t : d).trimmingCharacters(in: .whitespacesAndNewlines)
                let clean = cleanSidebarLabelAX(raw)
                let btnSel = (axBoolVal(btn, "AXSelected") == true)
                    || (axBoolVal(btn, "AXValue") == true)
                    || selectedSet.contains(ident)
                let convId = ident.hasPrefix("sidebar.conversation.")
                    ? String(ident.dropFirst("sidebar.conversation.".count))
                    : ident
                rows.append(NativeSidebarRow(el: btn, id: ident, convId: convId, rawLabel: raw, cleanLabel: clean, selected: btnSel))
            }
        }
        if !rows.isEmpty { return rows }
    }

    // Fallback: 对齐 geminidock listSidebarConversations，直接扫描侧栏子树内 sidebar.conversation.* 按钮
    let btns = axFindAllMatching(sidebarRoot, maxDepth: 16, maxNodes: 1500, skipLargeMessageScroll: true, pred: { _, role, ident in
        role == "AXButton" && ident.hasPrefix("sidebar.conversation.")
    })
    var rows: [NativeSidebarRow] = []
    var seen: Set<String> = []
    for btn in btns {
        let ident = str(btn, "AXIdentifier")
        guard !ident.isEmpty, seen.insert(ident).inserted else { continue }
        let (t, d) = copyTitleAndDesc(btn)
        let raw = (d.isEmpty ? t : d).trimmingCharacters(in: .whitespacesAndNewlines)
        let clean = cleanSidebarLabelAX(raw)
        let btnSel = (axBoolVal(btn, "AXSelected") == true) || (axBoolVal(btn, "AXValue") == true)
        let convId = ident.hasPrefix("sidebar.conversation.")
            ? String(ident.dropFirst("sidebar.conversation.".count))
            : ident
        rows.append(NativeSidebarRow(el: btn, id: ident, convId: convId, rawLabel: raw, cleanLabel: clean, selected: btnSel))
    }
    return rows
}

func lookupChatStoreSiblingIdsAX(_ rawConvId: String) -> [String] {
    var clean = rawConvId.trimmingCharacters(in: .whitespacesAndNewlines)
    if clean.hasPrefix("sidebar.conversation.") {
        clean = String(clean.dropFirst("sidebar.conversation.".count))
    }
    guard !clean.isEmpty else { return [] }
    var out: [String] = [clean]
    let rawHex = clean.hasPrefix("c_") ? String(clean.dropFirst(2)) : clean
    let cPref = "c_\(rawHex)"
    if !out.contains(cPref) { out.append(cPref) }

    let cacheBase = home + "/Library/Caches/com.google.GeminiMacOS/Gemini"
    let fm = FileManager.default
    guard let entries = try? fm.contentsOfDirectory(atPath: cacheBase) else { return out }
    var dbPaths: [String] = []
    if let alias = resolveActiveUserAlias() {
        let p = cacheBase + "/" + alias + "/ChatInfo2.store"
        if fm.fileExists(atPath: p) { dbPaths.append(p) }
    }
    for name in entries.sorted() where name.hasPrefix("user") {
        let p = cacheBase + "/" + name + "/ChatInfo2.store"
        if fm.fileExists(atPath: p) && !dbPaths.contains(p) {
            dbPaths.append(p)
        }
    }
    let sqliteTransient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
    for dbPath in dbPaths.prefix(4) {
        var db: OpaquePointer?
        guard sqlite3_open_v2(dbPath, &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_NOMUTEX, nil) == SQLITE_OK,
              let handle = db else {
            if let h = db { sqlite3_close(h) }
            continue
        }
        defer { sqlite3_close(handle) }
        sqlite3_busy_timeout(handle, 200)
        var stmt: OpaquePointer?
        let sql = "SELECT COALESCE(ZCHATUUID, ''), COALESCE(ZROBINCONVERSATIONID, '') FROM ZCHATINFOSTOREDMODEL WHERE ZCHATUUID IN (?, ?) OR ZROBINCONVERSATIONID IN (?, ?) LIMIT 4"
        if sqlite3_prepare_v2(handle, sql, -1, &stmt, nil) == SQLITE_OK, let s = stmt {
            sqlite3_bind_text(s, 1, clean, -1, sqliteTransient)
            sqlite3_bind_text(s, 2, rawHex, -1, sqliteTransient)
            sqlite3_bind_text(s, 3, clean, -1, sqliteTransient)
            sqlite3_bind_text(s, 4, cPref, -1, sqliteTransient)
            while sqlite3_step(s) == SQLITE_ROW {
                let u = sqlite3_column_text(s, 0).map { String(cString: $0) } ?? ""
                let r = sqlite3_column_text(s, 1).map { String(cString: $0) } ?? ""
                for v in [r, u] where !v.isEmpty && !out.contains(v) {
                    out.append(v)
                }
            }
            sqlite3_finalize(s)
        } else if let s = stmt {
            sqlite3_finalize(s)
        }
    }
    return out
}

func matchSidebarRow(_ rows: [NativeSidebarRow], convId: String?, matchTitle: String?) -> NativeSidebarRow? {
    let wantConv = (convId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    if !wantConv.isEmpty {
        let candidates = lookupChatStoreSiblingIdsAX(wantConv)
        for cand in candidates {
            let wantIdent = cand.hasPrefix("sidebar.conversation.") ? cand : "sidebar.conversation.\(cand)"
            if let exact = rows.first(where: { $0.id == wantIdent || $0.convId == cand }) {
                return exact
            }
        }
    }
    let mt = (matchTitle ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    if !mt.isEmpty {
        if let exact = rows.first(where: { $0.cleanLabel == mt }) { return exact }
        if let pref = rows.first(where: { $0.cleanLabel.hasPrefix(mt) }) { return pref }
        if let sub = rows.first(where: { $0.cleanLabel.contains(mt) }) { return sub }
    }
    return nil
}

func findSidebarRowWithScrollAX(window: AXUIElement, convId: String?, matchTitle: String?) -> (row: NativeSidebarRow?, scrolled: Bool, scrollBefore: Double?) {
    let visibleDirectRows = listSidebarRowsAX(in: window, visibleOnly: true)
    let scrollBefore = readSidebarScrollPos(in: window)
    if let hit = matchSidebarRow(visibleDirectRows, convId: convId, matchTitle: matchTitle) {
        return (hit, false, scrollBefore)
    }
    guard let origPos = scrollBefore else {
        let fallbackAll = listSidebarRowsAX(in: window, visibleOnly: false)
        return (matchSidebarRow(fallbackAll, convId: convId, matchTitle: matchTitle), false, nil)
    }
    // 对齐 geminidock 0.10 步进重叠扫描，强制匹配 AXVisibleRows 确保目标行真正进入视口后再触发右键菜单
    let step = 0.10
    let maxSteps = 22
    var targets: [Double] = []
    var pos = origPos + step
    while pos < 1.0 && targets.count < maxSteps {
        targets.append(pos)
        pos += step
    }
    if origPos < 1.0 && targets.count < maxSteps {
        targets.append(1.0)
    }
    if origPos > 0.0 && targets.count < maxSteps {
        var topPos = 0.0
        while topPos < origPos && targets.count < maxSteps {
            targets.append(topPos)
            topPos += step
        }
    }
    var didScroll = false
    for t in targets {
        if !setSidebarScrollPos(in: window, value: t) { break }
        didScroll = true
        usleep(150_000)
        let visNow = listSidebarRowsAX(in: window, visibleOnly: true)
        if let hit = matchSidebarRow(visNow, convId: convId, matchTitle: matchTitle) {
            _ = AXUIElementPerformAction(hit.el, "AXScrollToVisible" as CFString)
            return (hit, didScroll, scrollBefore)
        }
    }
    let finalAll = listSidebarRowsAX(in: window, visibleOnly: false)
    if let hit = matchSidebarRow(finalAll, convId: convId, matchTitle: matchTitle) {
        _ = AXUIElementPerformAction(hit.el, "AXScrollToVisible" as CFString)
        return (hit, didScroll, scrollBefore)
    }
    return (nil, didScroll, scrollBefore)
}

// ---- 对齐 geminidock 的侧边栏会话右键菜单触发（根治 menu_not_found 与跨行误点） ----

func isMatchingConversationContextMenuAX(
    menuId: String,
    hasTargetItem: Bool,
    frameWidth: Double,
    targetSidebarId: String,
    inTargetCell: Bool
) -> Bool {
    guard hasTargetItem else { return false }
    let mid = menuId.trimmingCharacters(in: .whitespacesAndNewlines)
    let tid = targetSidebarId.trimmingCharacters(in: .whitespacesAndNewlines)
    // 防串行护栏：严禁命中其他 sidebar.conversation.<other> 的行内隐藏 AXMenu
    if !mid.isEmpty && mid.hasPrefix("sidebar.conversation.") && !tid.isEmpty && mid != tid {
        return false
    }
    if inTargetCell {
        return mid.isEmpty || mid == tid
    }
    if !tid.isEmpty && mid == tid {
        return true
    }
    return frameWidth > 0
}

func findTargetMenuItemInMenuAX(_ menu: AXUIElement, needles: [String]) -> AXUIElement? {
    let items = axFindAllMatching(menu, maxDepth: 8, maxNodes: 200, pred: { _, role, _ in role == "AXMenuItem" })
    for item in items {
        let (t, d) = copyTitleAndDesc(item)
        if matchesContextMenuItem(title: t, desc: d, needles: needles) {
            return item
        }
    }
    return nil
}

func findSidebarMoreButtonAX(_ convBtn: AXUIElement) -> AXUIElement? {
    var cur: AXUIElement? = convBtn
    for _ in 0..<3 {
        guard let parent = cur.flatMap({ axParentElement($0) }) else { break }
        let pRole = str(parent, "AXRole")
        if pRole == "AXOutline" || pRole == "AXScrollArea" || pRole == "AXWindow" { break }
        let candidates = axFindAllMatching(parent, maxDepth: 4, maxNodes: 80, pred: { el, role, ident in
            if CFEqual(el, convBtn) { return false }
            if role == "AXMenuButton" { return true }
            guard role == "AXButton" else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let h = str(el, "AXHelp")
            let blob = "\(ident) \(t) \(d) \(h)".lowercased()
            return blob.contains("more") || blob.contains("menu") || blob.contains("options")
                || blob.contains("ellipsis") || blob.contains("更多") || blob.contains("选项") || blob.contains("菜单")
        })
        if let first = candidates.first {
            return first
        }
        cur = parent
    }
    return nil
}

func findOpenContextMenuItemAX(
    axApp: AXUIElement,
    window: AXUIElement,
    rowBtn: AXUIElement,
    targetSidebarId: String,
    needles: [String]
) -> (menu: AXUIElement, item: AXUIElement)? {
    // 1. 优先在目标会话行容器（同级 AXCell/AXRow）内精确查找，兼容失焦/零宽度行内 AXMenu
    var cellCursor: AXUIElement? = rowBtn
    for _ in 0..<2 {
        guard let parent = cellCursor.flatMap({ axParentElement($0) }) else { break }
        let pRole = str(parent, "AXRole")
        if pRole == "AXOutline" || pRole == "AXScrollArea" || pRole == "AXWindow" { break }
        let cellMenus = axFindAllMatching(parent, maxDepth: 5, maxNodes: 120, pred: { _, role, _ in role == "AXMenu" })
        for m in cellMenus {
            let mid = str(m, "AXIdentifier")
            let hitItem = findTargetMenuItemInMenuAX(m, needles: needles)
            let fw = Double(copyFrame(m)?.width ?? 0)
            if let it = hitItem,
               isMatchingConversationContextMenuAX(
                   menuId: mid,
                   hasTargetItem: true,
                   frameWidth: fw,
                   targetSidebarId: targetSidebarId,
                   inTargetCell: true
               ) {
                return (m, it)
            }
        }
        cellCursor = parent
    }

    // 1.5 快速直查 axApp 顶层 AXMenu（O(3) 节点，避免重走整棵窗口/侧边栏树）
    var candidateMenus: [AXUIElement] = []
    if let appKids = attr(axApp, "AXChildren") as? [AXUIElement] {
        for c in appKids where str(c, "AXRole") == "AXMenu" {
            candidateMenus.append(c)
        }
    }
    // 2. 使用已屏蔽 AXMenuBar / AXOutline / 聊天长列表的有界扫描补充兜底
    for root in [window, axApp] {
        for m in collectNonMenuBarPopupMenusAX(in: root, maxDepth: 12, maxNodes: 400, includePopovers: false) {
            if !candidateMenus.contains(where: { CFEqual($0, m) }) {
                candidateMenus.append(m)
            }
        }
    }
    for m in candidateMenus {
        let mid = str(m, "AXIdentifier")
        let hitItem = findTargetMenuItemInMenuAX(m, needles: needles)
        let fw = Double(copyFrame(m)?.width ?? 0)
        if let it = hitItem,
           isMatchingConversationContextMenuAX(
               menuId: mid,
               hasTargetItem: true,
               frameWidth: fw,
               targetSidebarId: targetSidebarId,
               inTargetCell: false
           ) {
            return (m, it)
        }
    }
    return nil
}

func triggerContextMenuItemAX(
    app: NSRunningApplication,
    axApp: AXUIElement,
    window: AXUIElement,
    rowBtn: AXUIElement,
    targetSidebarId: String,
    needles: [String],
    snapshot: inout DesktopSnapshotAX?,
    didElevateFocus: inout Bool,
    expectDialog: Bool = false
) -> Bool {
    func hasExpectedDialogNow() -> Bool {
        return expectDialog && findDialogOrSheetFastAX(in: window, axApp: axApp, allowPopover: false) != nil
    }

    func pressMenuItemNonBlocking(_ item: AXUIElement, openSem: DispatchSemaphore) -> Bool {
        if hasExpectedDialogNow() {
            return true
        }
        let itemSem = DispatchSemaphore(value: 0)
        let lock = NSLock()
        var pressErr: AXError? = nil
        DispatchQueue.global(qos: .userInteractive).async {
            AXUIElementSetMessagingTimeout(item, 1.2)
            let err = AXUIElementPerformAction(item, "AXPress" as CFString)
            lock.lock()
            pressErr = err
            lock.unlock()
            itemSem.signal()
        }

        var timedOut = true
        var resultOk = false
        let deadline = Date().addingTimeInterval(1.4)
        while Date() < deadline {
            if hasExpectedDialogNow() {
                return true
            }
            if itemSem.wait(timeout: .now()) == .success {
                timedOut = false
                lock.lock()
                let err = pressErr ?? .failure
                lock.unlock()
                if err == .success {
                    _ = openSem.wait(timeout: .now() + 0.08)
                    resultOk = true
                } else if err == .cannotComplete && hasExpectedDialogNow() {
                    resultOk = true
                } else {
                    resultOk = false
                }
                break
            }
            usleep(25_000)
        }
        if timedOut {
            return hasExpectedDialogNow()
        }
        return resultOk
    }

    func attemptTriggerSequence(on currentBtn: AXUIElement, pollTimeoutSec: Double) -> Bool {
        if hasExpectedDialogNow() {
            return true
        }
        _ = AXUIElementPerformAction(currentBtn, "AXScrollToVisible" as CFString)
        usleep(60_000)

        var foundPair: (menu: AXUIElement, item: AXUIElement)? = nil

        // 策略 A: 行内「更多/...」菜单按钮 (AXMenuButton / ellipsis AXButton)
        if let moreBtn = findSidebarMoreButtonAX(currentBtn) {
            let semMore = DispatchSemaphore(value: 0)
            DispatchQueue.global(qos: .userInteractive).async {
                AXUIElementSetMessagingTimeout(moreBtn, 2.5)
                _ = AXUIElementPerformAction(moreBtn, "AXPress" as CFString)
                semMore.signal()
            }
            _ = axWaitUntil(timeoutSec: pollTimeoutSec, intervalMs: 30) {
                foundPair = findOpenContextMenuItemAX(
                    axApp: axApp,
                    window: window,
                    rowBtn: currentBtn,
                    targetSidebarId: targetSidebarId,
                    needles: needles
                )
                return foundPair != nil
            }
            if let pair = foundPair {
                if pressMenuItemNonBlocking(pair.item, openSem: semMore) { return true }
            }
            _ = semMore.wait(timeout: .now() + 0.15)
            if hasExpectedDialogNow() { return true }
        }

        // 策略 B: 对会话按钮异步调用 AXShowMenu（即使返回 -25204，SwiftUI 同级 AXMenu 也会暴露菜单项）
        let semBtn = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInteractive).async {
            AXUIElementSetMessagingTimeout(currentBtn, 2.5)
            _ = AXUIElementPerformAction(currentBtn, "AXShowMenu" as CFString)
            semBtn.signal()
        }
        _ = axWaitUntil(timeoutSec: pollTimeoutSec, intervalMs: 30) {
            foundPair = findOpenContextMenuItemAX(
                axApp: axApp,
                window: window,
                rowBtn: currentBtn,
                targetSidebarId: targetSidebarId,
                needles: needles
            )
            return foundPair != nil
        }
        if let pair = foundPair {
            if pressMenuItemNonBlocking(pair.item, openSem: semBtn) { return true }
        }
        _ = semBtn.wait(timeout: .now() + 0.15)
        if hasExpectedDialogNow() { return true }

        // 策略 C: 对父级 AXCell / AXRow 调用 AXShowMenu
        if let parent = axParentElement(currentBtn) {
            let semParent = DispatchSemaphore(value: 0)
            DispatchQueue.global(qos: .userInteractive).async {
                AXUIElementSetMessagingTimeout(parent, 2.5)
                _ = AXUIElementPerformAction(parent, "AXShowMenu" as CFString)
                semParent.signal()
            }
            _ = axWaitUntil(timeoutSec: pollTimeoutSec, intervalMs: 30) {
                foundPair = findOpenContextMenuItemAX(
                    axApp: axApp,
                    window: window,
                    rowBtn: currentBtn,
                    targetSidebarId: targetSidebarId,
                    needles: needles
                )
                return foundPair != nil
            }
            if let pair = foundPair {
                if pressMenuItemNonBlocking(pair.item, openSem: semParent) { return true }
            }
            _ = semParent.wait(timeout: .now() + 0.15)
            if hasExpectedDialogNow() { return true }
        }

        cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
        return false
    }

    // 第一阶段：纯后台零抢焦点触发
    if attemptTriggerSequence(on: rowBtn, pollTimeoutSec: 1.1) {
        return true
    }
    if hasExpectedDialogNow() {
        return true
    }

    // 第二阶段：默认严禁抢焦点；仅允许抢焦点时才拍快照短暂唤醒窗口重试，否则纯后台刷新行句柄重试一次
    if axNoFocusStealEnabled {
        let refreshedBtn = listSidebarRowsAX(in: window).first(where: { $0.id == targetSidebarId })?.el ?? rowBtn
        return attemptTriggerSequence(on: refreshedBtn, pollTimeoutSec: 1.4)
    }
    if snapshot == nil {
        snapshot = captureDesktopSnapshotAX(app: app, window: window)
    }
    prepareWindowForModalPopupAX(app: app, axApp: axApp, window: window, activateApp: true)
    didElevateFocus = true
    let refreshedBtn = listSidebarRowsAX(in: window).first(where: { $0.id == targetSidebarId })?.el ?? rowBtn
    return attemptTriggerSequence(on: refreshedBtn, pollTimeoutSec: 1.4)
}

func isModalDialogWindowRoleAX(role: String, subrole: String) -> Bool {
    if role == "AXSheet" || role == "AXDialog" || role == "AXAlert" {
        return true
    }
    return subrole == "AXDialog" || subrole == "AXSystemDialog" || subrole == "AXSheet"
}

func findDialogOrSheetFastAX(
    in window: AXUIElement,
    axApp: AXUIElement? = nil,
    allowPopover: Bool = false
) -> AXUIElement? {
    // Priority 0: direct AXChildren of window (<1ms, skips 100+ sidebar rows)
    if let kids = attr(window, "AXChildren") as? [AXUIElement] {
        for k in kids {
            let (r, _, err) = copyRoleAndId(k)
            if err != .success { continue }
            let sr = str(k, "AXSubrole")
            if isModalDialogWindowRoleAX(role: r, subrole: sr) {
                return k
            }
        }
    }
    // Priority 1: standalone modal / alert / popover window in axApp.AXWindows
    if let appEl = axApp, let wins = attr(appEl, "AXWindows") as? [AXUIElement] {
        for w in wins where !CFEqual(w, window) {
            let (r, _, err) = copyRoleAndId(w)
            if err != .success { continue }
            let sr = str(w, "AXSubrole")
            if isModalDialogWindowRoleAX(role: r, subrole: sr)
                || (allowPopover && (r == "AXPopover" || sr == "AXPopover")) {
                return w
            }
            if allowPopover && !isGeminiChatWindowTitlePrefix(str(w, "AXTitle")) {
                let hasRenameConfirm = axFindFirst(w, maxDepth: 6, maxNodes: 80, pred: { el, role, ident in
                    guard role == "AXButton" else { return false }
                    if ident == "action-button-1" || ident == "action-button-2" || ident == "CancelButton" { return true }
                    let (t, d) = copyTitleAndDesc(el)
                    return isRenameConfirmButtonAX(id: ident, title: t, desc: d, enabled: true)
                }) != nil
                if hasRenameConfirm {
                    return w
                }
            }
        }
    }
    // Priority 2: bounded subtree search excluding sidebar & transcript
    if let sh = axFindFirst(window, maxDepth: 10, maxNodes: 400, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, _ in
        let sr = str(el, "AXSubrole")
        return isModalDialogWindowRoleAX(role: role, subrole: sr)
    }) {
        return sh
    }
    // Priority 3: optional popover fallback
    if allowPopover {
        if let pop = axFindFirst(window, maxDepth: 10, maxNodes: 400, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { _, role, _ in
            role == "AXPopover"
        }) {
            return pop
        }
    }
    return nil
}

func waitForSheetAX(in window: AXUIElement, axApp: AXUIElement? = nil, timeoutSec: Double = 3.0, allowPopover: Bool = false) -> AXUIElement? {
    var sheet: AXUIElement? = nil
    _ = axWaitUntil(timeoutSec: timeoutSec, intervalMs: 25) {
        if let sh = findDialogOrSheetFastAX(in: window, axApp: axApp, allowPopover: allowPopover) {
            sheet = sh
            return true
        }
        return false
    }
    return sheet
}

func isRenameConfirmButtonAX(id: String, title: String, desc: String, enabled: Bool?) -> Bool {
    if enabled == false { return false }
    let idTrim = id.trimmingCharacters(in: .whitespacesAndNewlines)
    let idLow = idTrim.lowercased()
    if idTrim == "tab_stop_确认" || idLow == "tab_stop_confirm" || idLow == "tab_stop_save" || idLow == "action-button-1" {
        return true
    }
    let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    let vals = Set([t, d, t.lowercased(), d.lowercased()])
    return !vals.isDisjoint(with: ["确认", "重命名", "确定", "保存", "完成", "confirm", "rename", "ok", "save", "done"])
}

func isSheetConfirmButtonMatchAX(
    ident: String,
    title: String,
    desc: String,
    childText: String,
    preferredLabels: [String]
) -> Bool {
    let cancelSet: Set<String> = ["Cancel", "取消", "Keep", "保留", "放弃", "放棄", "Discard"]
    let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    let c = childText.trimmingCharacters(in: .whitespacesAndNewlines)
    let lbl = !t.isEmpty ? t : (!d.isEmpty ? d : c)
    if cancelSet.contains(where: { lbl.caseInsensitiveCompare($0) == .orderedSame })
        || ident == "action-button-2"
        || ident == "CancelButton" {
        return false
    }
    if isRenameConfirmButtonAX(id: ident, title: t, desc: d, enabled: true) {
        return true
    }
    return preferredLabels.contains(where: { lbl.localizedCaseInsensitiveContains($0) })
}

func findSheetConfirmButton(_ sheet: AXUIElement, preferredLabels: [String]) -> AXUIElement? {
    let btns = axFindAllMatching(sheet, maxDepth: 8, maxNodes: 250, pred: { _, role, _ in role == "AXButton" })
    let cancelSet: Set<String> = ["Cancel", "取消", "Keep", "保留", "放弃", "放棄", "Discard"]
    var fallback: AXUIElement? = nil
    for b in btns {
        guard isElementEnabled(b) else { continue }
        let ident = str(b, "AXIdentifier")
        let (t, d) = copyTitleAndDesc(b)
        let tTrim = t.trimmingCharacters(in: .whitespacesAndNewlines)
        let dTrim = d.trimmingCharacters(in: .whitespacesAndNewlines)
        let childText = (tTrim.isEmpty && dTrim.isEmpty)
            ? collectDescendantStaticTextsAX(b, maxDepth: 2, maxNodes: 6).joined(separator: " ")
            : ""
        let lbl = !tTrim.isEmpty ? tTrim : (!dTrim.isEmpty ? dTrim : childText.trimmingCharacters(in: .whitespacesAndNewlines))
        if cancelSet.contains(where: { lbl.caseInsensitiveCompare($0) == .orderedSame })
            || ident == "action-button-2"
            || ident == "CancelButton" {
            continue
        }
        if isSheetConfirmButtonMatchAX(ident: ident, title: t, desc: d, childText: childText, preferredLabels: preferredLabels) {
            return b
        }
        if fallback == nil { fallback = b }
    }
    if let defObj = attr(sheet, "AXDefaultButton"), CFGetTypeID(defObj) == AXUIElementGetTypeID() {
        return (defObj as! AXUIElement)
    }
    return fallback
}

func nativeRenameConversationAX(
    app: NSRunningApplication,
    axApp: AXUIElement,
    window: AXUIElement,
    convId: String?,
    matchTitle: String?,
    newTitle: String,
    allowMgmtRename: Bool,
    allowRetireMgmt: Bool = false,
    pinAction: String? = nil
) -> [String: Any] {
    let cleanNew = newTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !cleanNew.isEmpty else {
        return ["ok": false, "status": "failed", "code": "invalid_title", "error": "empty new title"]
    }
    var activeWin = window
    dismissStaleDialogsAX(axApp: axApp, geminiPID: app.processIdentifier, window: activeWin)

    var snapshot: DesktopSnapshotAX? = nil
    var didElevateFocus = false
    defer {
        if didElevateFocus, let snap = snapshot {
            restoreDesktopSnapshotAX(snap, app: app, axApp: axApp, window: activeWin)
        }
    }

    var found: (row: NativeSidebarRow?, scrolled: Bool, scrollBefore: Double?) = (nil, false, nil)
    for candWin in candidateSidebarWindowsAX(in: axApp, preferred: window) {
        _ = ensureSidebarVisibleAX(in: candWin, axApp: CFEqual(candWin, window) ? axApp : nil)
        let probe = findSidebarRowWithScrollAX(window: candWin, convId: convId, matchTitle: matchTitle)
        if probe.row != nil {
            activeWin = candWin
            found = probe
            break
        }
        if probe.scrolled, let sb = probe.scrollBefore {
            _ = setSidebarScrollPos(in: candWin, value: sb)
        }
    }
    defer {
        if found.scrolled, let sb = found.scrollBefore {
            _ = setSidebarScrollPos(in: activeWin, value: sb)
        }
    }
    guard let row = found.row else {
        return [
            "ok": false,
            "status": "failed",
            "code": "sidebar_row_not_found",
            "error": "sidebar conversation not found: \(convId ?? matchTitle ?? "")",
        ]
    }
    let hasExplicitConvId = !(convId ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    let retireMgmtAllowed = canRetireMgmtRenameAX(
        oldTitle: row.cleanLabel,
        newTitle: cleanNew,
        hasExplicitConvId: hasExplicitConvId,
        allowRetireMgmt: allowRetireMgmt
    )
    if isProtectedMgmtTitle(row.cleanLabel) {
        if !isProtectedMgmtTitle(cleanNew) && !retireMgmtAllowed {
            return [
                "ok": false,
                "status": "failed",
                "code": "refused_protected_mgmt",
                "error": "refused_protected_mgmt: cannot rename [管理] row '\(row.cleanLabel)' to non-[管理] title",
            ]
        }
        if row.cleanLabel != cleanNew && !allowMgmtRename && !retireMgmtAllowed {
            return [
                "ok": false,
                "status": "failed",
                "code": "refused_protected_mgmt",
                "error": "refused_protected_mgmt: --allow-mgmt-rename required",
            ]
        }
    }
    func performBestEffortPinActionAX(targetConvId: String, fallbackTitle: String) -> Bool? {
        guard let act = pinAction, act == "pin" || act == "unpin" else { return nil }
        let needles = (act == "unpin") ? ["取消置顶", "Unpin"] : ["置顶", "Pin"]
        let rowsFresh = listSidebarRowsAX(in: activeWin)
        guard let freshRow = matchSidebarRow(rowsFresh, convId: targetConvId, matchTitle: fallbackTitle) else {
            return false
        }
        return triggerContextMenuItemAX(
            app: app,
            axApp: axApp,
            window: activeWin,
            rowBtn: freshRow.el,
            targetSidebarId: freshRow.id,
            needles: needles,
            snapshot: &snapshot,
            didElevateFocus: &didElevateFocus,
            expectDialog: false
        )
    }
    if row.cleanLabel == cleanNew {
        _ = performBestEffortPinActionAX(targetConvId: row.convId, fallbackTitle: cleanNew)
        return ["ok": true, "status": "renamed", "conversation_id": row.convId, "title": cleanNew, "unchanged": true]
    }
    guard triggerContextMenuItemAX(
        app: app,
        axApp: axApp,
        window: activeWin,
        rowBtn: row.el,
        targetSidebarId: row.id,
        needles: ["重命名", "Rename"],
        snapshot: &snapshot,
        didElevateFocus: &didElevateFocus,
        expectDialog: true
    ) else {
        if axNoFocusStealEnabled && !app.isActive {
            return ["ok": false, "status": "failed", "code": "needs_focus", "error": "context menu Rename/重命名 requires focus (no-focus-steal)"]
        }
        return ["ok": false, "status": "failed", "code": "menu_not_found", "error": "context menu Rename/重命名 not found"]
    }

    // 对齐 geminidock：仅在真实重命名模态弹窗（AXSheet/AXDialog/AXPopover）或侧边栏 AXOutline 行内 AXTextField 中查找（绝不读取全局 AXFocusedUIElement，杜绝误写对话输入框）
    var renameContainer: AXUIElement? = nil
    var renameField: AXUIElement? = nil
    var renameIsModal = false
    let sidebarRoot = findSidebarRootContainerAX(in: activeWin)
    let sidebarOutline = axFindFirst(sidebarRoot, maxDepth: 12, maxNodes: 600, skipLargeMessageScroll: true, pred: { _, role, _ in
        role == "AXOutline"
    })
    func findRenameTarget() -> (container: AXUIElement, field: AXUIElement, isModal: Bool)? {
        if let sheet = findDialogOrSheetFastAX(in: activeWin, axApp: axApp, allowPopover: true),
           let tf = axFindFirst(sheet, maxDepth: 12, maxNodes: 400, pred: { el, role, ident in
               isRenameTextFieldCandidateAX(
                   role: role,
                   ident: ident,
                   desc: str(el, "AXDescription"),
                   placeholder: str(el, "AXPlaceholderValue")
               )
           }) {
            return (sheet, tf, true)
        }
        if let outline = sidebarOutline,
           let tf = axFindFirst(outline, maxDepth: 10, maxNodes: 500, skipLargeMessageScroll: true, pred: { el, role, ident in
               isRenameTextFieldCandidateAX(
                   role: role,
                   ident: ident,
                   desc: str(el, "AXDescription"),
                   placeholder: str(el, "AXPlaceholderValue")
               )
           }) {
            return (outline, tf, false)
        }
        return nil
    }
    _ = axWaitUntil(timeoutSec: 2.5, intervalMs: 40) {
        if let hit = findRenameTarget() {
            renameContainer = hit.container
            renameField = hit.field
            renameIsModal = hit.isModal
            return true
        }
        return false
    }
    if renameField == nil {
        postKeyComboCGEvent(keyCode: 53, flags: [], targetPID: app.processIdentifier, useHID: false)
        usleep(80_000)
        if !axNoFocusStealEnabled {
            if snapshot == nil {
                snapshot = captureDesktopSnapshotAX(app: app, window: activeWin)
            }
            prepareWindowForModalPopupAX(app: app, axApp: axApp, window: activeWin, activateApp: true)
            didElevateFocus = true
        }
        let refreshedBtn = listSidebarRowsAX(in: activeWin).first(where: { $0.id == row.id })?.el ?? row.el
        if triggerContextMenuItemAX(
            app: app,
            axApp: axApp,
            window: activeWin,
            rowBtn: refreshedBtn,
            targetSidebarId: row.id,
            needles: ["重命名", "Rename"],
            snapshot: &snapshot,
            didElevateFocus: &didElevateFocus,
            expectDialog: true
        ) {
            _ = axWaitUntil(timeoutSec: 2.0, intervalMs: 40) {
                if let hit = findRenameTarget() {
                    renameContainer = hit.container
                    renameField = hit.field
                    renameIsModal = hit.isModal
                    return true
                }
                return false
            }
        }
    }

    guard let tf = renameField else {
        if axNoFocusStealEnabled && !app.isActive {
            return ["ok": false, "status": "failed", "code": "needs_focus", "error": "rename text field not found in background (no-focus-steal)"]
        }
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "rename text field (AXSheet/inline) not found"]
    }

    let tfRole = str(tf, "AXRole")
    let isComposerHit = (tfRole != "AXTextField") || (findComposerTextAreaAX(in: activeWin).map { CFEqual($0, tf) } ?? false)
    if isComposerHit {
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "refused_composer_target: rename field resolved to chat composer"]
    }

    _ = AXUIElementSetAttributeValue(tf, "AXFocused" as CFString, kCFBooleanTrue)
    guard AXUIElementSetAttributeValue(tf, "AXValue" as CFString, cleanNew as CFTypeRef) == .success else {
        if renameIsModal, let container = renameContainer,
           let cancelBtn = axFindFirst(container, maxDepth: 8, maxNodes: 150, pred: { el, role, ident in
               if ident == "CancelButton" || ident == "action-button-2" { return true }
               guard role == "AXButton" else { return false }
               let (t, d) = copyTitleAndDesc(el)
               let lbl = t.isEmpty ? d : t
               return lbl == "Cancel" || lbl == "取消"
           }) {
            _ = AXUIElementPerformAction(cancelBtn, "AXPress" as CFString)
        }
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "failed to write AXValue on rename field"]
    }
    usleep(120_000)

    var confirmed = false
    if renameIsModal, let container = renameContainer,
       let confirmBtn = findSheetConfirmButton(container, preferredLabels: ["重命名", "Rename", "保存", "Save", "确认", "Confirm", "确定", "完成", "Done", "OK"]) {
        if AXUIElementPerformAction(confirmBtn, "AXPress" as CFString) == .success {
            confirmed = true
            _ = axWaitUntil(timeoutSec: 0.6, intervalMs: 40) { findRenameTarget() == nil }
        }
    }
    if !confirmed || findRenameTarget() != nil {
        if AXUIElementPerformAction(tf, "AXConfirm" as CFString) == .success {
            confirmed = true
        }
        usleep(150_000)
    }
    if !confirmed || findRenameTarget() != nil {
        let allowHID = shouldAllowFocusElevationAX(noFocusSteal: axNoFocusStealEnabled, requestedActivate: didElevateFocus)
        postKeyComboCGEvent(keyCode: 36, flags: [], targetPID: app.processIdentifier, useHID: allowHID)
        confirmed = true
    }

    _ = axWaitUntil(timeoutSec: 1.5, intervalMs: 60) {
        findRenameTarget() == nil
    }

    func matchesRenamedRow(_ r: NativeSidebarRow) -> Bool {
        if r.cleanLabel == cleanNew || r.rawLabel.contains(cleanNew) { return true }
        if r.cleanLabel.count >= 16 {
            let prefix = String(r.cleanLabel.trimmingCharacters(in: CharacterSet(charactersIn: "….")))
            if !prefix.isEmpty && cleanNew.hasPrefix(prefix) { return true }
        }
        return false
    }

    var verifiedTitle = ""
    var ok = axWaitUntil(timeoutSec: 2.5, intervalMs: 100) {
        let rowsNow = listSidebarRowsAX(in: activeWin)
        if let updated = rowsNow.first(where: { $0.id == row.id }) ?? matchSidebarRow(rowsNow, convId: row.convId, matchTitle: nil) {
            verifiedTitle = updated.cleanLabel
            return matchesRenamedRow(updated)
        }
        return false
    }
    if ok {
        usleep(350_000)
        let settleRows = listSidebarRowsAX(in: activeWin)
        if let settled = settleRows.first(where: { $0.id == row.id }) ?? matchSidebarRow(settleRows, convId: row.convId, matchTitle: nil) {
            verifiedTitle = settled.cleanLabel
            if !matchesRenamedRow(settled) {
                ok = false
            }
        }
    }
    if !ok {
        return [
            "ok": false,
            "status": "failed",
            "code": "ax_failed",
            "error": "rename verification failed (observed='\(verifiedTitle)', expected='\(cleanNew)')",
        ]
    }
    _ = performBestEffortPinActionAX(targetConvId: row.convId, fallbackTitle: cleanNew)
    return ["ok": true, "status": "renamed", "conversation_id": row.convId, "title": cleanNew]
}

func nativeSendToConversationAX(
    app: NSRunningApplication,
    axApp: AXUIElement,
    window: AXUIElement,
    convId: String?,
    matchTitle: String?,
    prompt: String
) -> [String: Any] {
    let cleanPrompt = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !cleanPrompt.isEmpty else {
        return ["ok": false, "status": "failed", "code": "invalid_args", "error": "empty prompt"]
    }
    var activeWin = window
    dismissStaleDialogsAX(axApp: axApp, geminiPID: app.processIdentifier, window: activeWin)

    var found: (row: NativeSidebarRow?, scrolled: Bool, scrollBefore: Double?) = (nil, false, nil)
    for candWin in candidateSidebarWindowsAX(in: axApp, preferred: window) {
        _ = ensureSidebarVisibleAX(in: candWin, axApp: CFEqual(candWin, window) ? axApp : nil)
        let probe = findSidebarRowWithScrollAX(window: candWin, convId: convId, matchTitle: matchTitle)
        if probe.row != nil {
            activeWin = candWin
            found = probe
            break
        }
        if probe.scrolled, let sb = probe.scrollBefore {
            _ = setSidebarScrollPos(in: candWin, value: sb)
        }
    }
    defer {
        if found.scrolled, let sb = found.scrollBefore {
            _ = setSidebarScrollPos(in: activeWin, value: sb)
        }
    }
    guard let row = found.row else {
        return [
            "ok": false,
            "status": "failed",
            "code": "sidebar_row_not_found",
            "error": "sidebar conversation not found: \(convId ?? matchTitle ?? "")",
        ]
    }
    if !row.selected {
        let pressErr = AXUIElementPerformAction(row.el, "AXPress" as CFString)
        if pressErr != .success {
            return ["ok": false, "status": "failed", "code": "ax_failed", "error": "failed to select target conversation row (err=\(pressErr.rawValue))"]
        }
        _ = axWaitUntil(timeoutSec: 4.5, intervalMs: 120) {
            let sw = scanWindow(activeWin, collectFlags: false, collectSelectionOnly: true, maxNodes: 1200, timeBudgetSec: 0.7)
            let wt = str(activeWin, "AXTitle").replacingOccurrences(of: "\n", with: " ")
            let matched = isSwitchTargetMatched(
                targetCid: row.id,
                targetRk: normalizeSessionKey(row.cleanLabel),
                windowTitle: wt,
                selectedSidebarId: sw.selectedSidebarId,
                selectedSidebarTitle: sw.selectedSidebarTitle
            )
            return matched && sw.composerInput != nil
        }
    }
    let curScan = scanWindow(activeWin, collectFlags: false, collectSelectionOnly: true, maxNodes: 1600, timeBudgetSec: 1.2)
    if curScan.isStreaming {
        return ["ok": false, "status": "busy_streaming", "code": "conversation_streaming", "error": "conversation is currently streaming"]
    }
    if hasUserDraft(curScan) {
        return ["ok": false, "status": "deferred_user_draft", "code": "deferred_user_draft", "error": "unsent user draft in composer"]
    }
    guard let inputEl = curScan.composerInput, isAttributeSettable(inputEl, "AXValue") else {
        return ["ok": false, "status": "failed", "code": "composer_unavailable", "error": "composer input not ready or not settable"]
    }
    let setErr = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, cleanPrompt as CFTypeRef)
    guard setErr == .success else {
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "failed to set composer AXValue (err=\(setErr.rawValue))"]
    }
    usleep(180_000)
    var sendBtn: AXUIElement? = nil
    for delayMs in [0, 200, 300, 400] {
        if delayMs > 0 { usleep(useconds_t(delayMs * 1000)) }
        if let btn = findEnabledSendButton(in: activeWin) {
            sendBtn = btn
            break
        }
    }
    if sendBtn == nil, let sb = curScan.sendButton, isElementEnabled(sb) {
        sendBtn = sb
    }
    guard let activeSendBtn = sendBtn else {
        _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
        return ["ok": false, "status": "failed", "code": "send_button_unavailable", "error": "enabled send button not found"]
    }
    let pressSendErr = AXUIElementPerformAction(activeSendBtn, "AXPress" as CFString)
    usleep(450_000)
    let postVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
    let streamingNow = isStopButtonPresent(in: activeWin)
    let delivered = pressSendErr == .success && (postVal.isEmpty || streamingNow || postVal != cleanPrompt) && postVal != cleanPrompt
    guard delivered else {
        _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
        return ["ok": false, "status": "failed", "code": "send_not_confirmed", "error": "send press did not clear composer (err=\(pressSendErr.rawValue))"]
    }
    return [
        "ok": true,
        "status": "sent",
        "conversation_id": row.convId,
        "title": row.cleanLabel,
    ]
}

func nativeDeleteConversationAX(
    app: NSRunningApplication,
    axApp: AXUIElement,
    window: AXUIElement,
    convId: String?,
    matchTitle: String?,
    allowUntagged: Bool,
    allowRetireMgmt: Bool
) -> [String: Any] {
    var activeWin = window
    dismissStaleDialogsAX(axApp: axApp, geminiPID: app.processIdentifier, window: activeWin)

    var snapshot: DesktopSnapshotAX? = nil
    var didElevateFocus = false
    defer {
        if didElevateFocus, let snap = snapshot {
            restoreDesktopSnapshotAX(snap, app: app, axApp: axApp, window: activeWin)
        }
    }

    var found: (row: NativeSidebarRow?, scrolled: Bool, scrollBefore: Double?) = (nil, false, nil)
    for candWin in candidateSidebarWindowsAX(in: axApp, preferred: window) {
        _ = ensureSidebarVisibleAX(in: candWin, axApp: CFEqual(candWin, window) ? axApp : nil)
        let probe = findSidebarRowWithScrollAX(window: candWin, convId: convId, matchTitle: matchTitle)
        if probe.row != nil {
            activeWin = candWin
            found = probe
            break
        }
        if probe.scrolled, let sb = probe.scrollBefore {
            _ = setSidebarScrollPos(in: candWin, value: sb)
        }
    }
    defer {
        if found.scrolled, let sb = found.scrollBefore {
            _ = setSidebarScrollPos(in: activeWin, value: sb)
        }
    }
    guard let row = found.row else {
        return [
            "ok": false,
            "status": "failed",
            "code": "sidebar_row_not_found",
            "error": "sidebar conversation not found: \(convId ?? matchTitle ?? "")",
        ]
    }
    if isProtectedMgmtTitle(row.cleanLabel) && !(allowRetireMgmt && isTerminalDeletableTitle(row.cleanLabel)) {
        return [
            "ok": false,
            "status": "failed",
            "code": "refused_protected_mgmt",
            "error": "refused_protected_mgmt: '\(row.cleanLabel)' is immune",
        ]
    }
    if isActiveProtectedSidebarLabel(row.rawLabel) || isActiveProtectedSidebarLabel(row.cleanLabel) {
        return [
            "ok": false,
            "status": "failed",
            "code": "refused_active_task",
            "error": "refused_active_task: '\(row.rawLabel)' is active or pending",
        ]
    }
    let explicitConv = !(convId ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    if !isTerminalDeletableTitle(row.cleanLabel) && !(allowUntagged && explicitConv) {
        return [
            "ok": false,
            "status": "failed",
            "code": "refused_non_terminal_title",
            "error": "refused_non_terminal_title: '\(row.cleanLabel)' lacks terminal prefix",
        ]
    }
    guard triggerContextMenuItemAX(
        app: app,
        axApp: axApp,
        window: activeWin,
        rowBtn: row.el,
        targetSidebarId: row.id,
        needles: ["删除", "刪除", "Delete", "Remove"],
        snapshot: &snapshot,
        didElevateFocus: &didElevateFocus,
        expectDialog: true
    ) else {
        if axNoFocusStealEnabled && !app.isActive {
            return ["ok": false, "status": "failed", "code": "needs_focus", "error": "context menu Delete/删除 requires focus (no-focus-steal)"]
        }
        return ["ok": false, "status": "failed", "code": "menu_not_found", "error": "context menu Delete/删除 not found"]
    }
    let deletePreferredLabels = ["删除", "刪除", "Delete", "永久删除", "永久刪除", "确认", "確認", "Confirm", "确定", "確定", "OK"]
    var matchedConfirmBtn: AXUIElement? = nil
    var activeSheet: AXUIElement? = nil
    _ = axWaitUntil(timeoutSec: 2.5, intervalMs: 25) {
        guard let sh = findDialogOrSheetFastAX(in: activeWin, axApp: axApp, allowPopover: false) else {
            return false
        }
        activeSheet = sh
        if let btn = findSheetConfirmButton(sh, preferredLabels: deletePreferredLabels) {
            matchedConfirmBtn = btn
            return true
        }
        return false
    }
    func clickCenterCGEvent(_ el: AXUIElement) {
        if let frame = copyFrame(el), frame.width > 2, frame.height > 2 {
            let pt = CGPoint(x: frame.midX, y: frame.midY)
            if let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
               let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) {
                down.postToPid(app.processIdentifier)
                usleep(30_000)
                up.postToPid(app.processIdentifier)
            }
        }
    }
    var sheetClosed = false
    if let confirmBtn = matchedConfirmBtn ?? activeSheet.flatMap({ findSheetConfirmButton($0, preferredLabels: deletePreferredLabels) }) {
        AXUIElementSetMessagingTimeout(confirmBtn, 1.5)
        _ = AXUIElementPerformAction(confirmBtn, "AXPress" as CFString)
        let closed = axWaitUntil(timeoutSec: 0.45, intervalMs: 30) {
            findDialogOrSheetFastAX(in: activeWin, axApp: axApp, allowPopover: false) == nil
        }
        sheetClosed = closed
        if !closed, let stillSheet = findDialogOrSheetFastAX(in: activeWin, axApp: axApp, allowPopover: false),
           let retryBtn = findSheetConfirmButton(stillSheet, preferredLabels: deletePreferredLabels) {
            clickCenterCGEvent(retryBtn)
            let closedAfterCG = axWaitUntil(timeoutSec: 0.4, intervalMs: 30) {
                findDialogOrSheetFastAX(in: activeWin, axApp: axApp, allowPopover: false) == nil
            }
            sheetClosed = closedAfterCG
            if !closedAfterCG, !axNoFocusStealEnabled,
               let wakeSheet = findDialogOrSheetFastAX(in: activeWin, axApp: axApp, allowPopover: false) {
                if snapshot == nil {
                    snapshot = captureDesktopSnapshotAX(app: app, window: activeWin)
                }
                prepareWindowForModalPopupAX(app: app, axApp: axApp, window: activeWin, activateApp: true)
                didElevateFocus = true
                if let wakeBtn = findSheetConfirmButton(wakeSheet, preferredLabels: deletePreferredLabels) {
                    AXUIElementSetMessagingTimeout(wakeBtn, 1.5)
                    _ = AXUIElementPerformAction(wakeBtn, "AXPress" as CFString)
                    clickCenterCGEvent(wakeBtn)
                }
            }
        }
    } else if axNoFocusStealEnabled && !app.isActive {
        return ["ok": false, "status": "failed", "code": "needs_focus", "error": "delete confirmation sheet not accessible in background (no-focus-steal)"]
    }
    let gone = axWaitUntil(timeoutSec: 4.5, intervalMs: 80) {
        let rowsNow = listSidebarRowsAX(in: activeWin)
        return !rowsNow.contains(where: { $0.id == row.id })
    }
    if !gone {
        if axNoFocusStealEnabled && !app.isActive && !sheetClosed {
            dismissStaleDialogsAX(axApp: axApp, geminiPID: app.processIdentifier, window: activeWin)
            return ["ok": false, "status": "failed", "code": "needs_focus", "error": "delete confirmation requires foreground focus (no-focus-steal)"]
        }
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "delete verification timed out for \(row.convId)"]
    }
    return [
        "ok": true,
        "status": "deleted",
        "conversation_id": row.convId,
        "title": row.cleanLabel,
        "deleted_count": 1,
        "deleted": [["conversation_id": row.convId, "title": row.cleanLabel]],
    ]
}

// ---- 任务模式、ConnectedFolderNSMenu 菜单与原生 NSOpenPanel 零剪贴板挂载引擎（Gemini 1.156.8+ & 旧版双兼容） ----

func copyActionNamesAX(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    let err = AXUIElementCopyActionNames(el, &names)
    guard err == .success, let arr = names as? [String] else { return [] }
    return arr
}

func axSupportsPressAction(_ el: AXUIElement) -> Bool {
    let acts = copyActionNamesAX(el)
    return acts.contains("AXPress") || acts.contains("AXPick")
}

private let allFilesAndFoldersShortLabelsLower: Set<String> = [
    "all files & folders",
    "all files and folders",
    "所有文件和文件夹",
    "所有檔案和資料夾"
]

private let excludedRemoveFolderTargetsLower: Set<String> = [
    "attachment", "attachments",
    "all", "all folders",
    "connected folder", "connected folder?",
    "access", "this chat", "conversation",
    "skill", "skills", "filter",
    "附件", "全部", "所有", "所有文件夹",
    "关联的文件夹", "連結的資料夾",
    "技能", "对话", "對話"
]

private func unwrapFolderChipQuotes(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    let pairs: [(String, String)] = [("“", "”"), ("\"", "\""), ("'", "'"), ("「", "」"), ("『", "』")]
    var changed = true
    while changed && s.count >= 2 {
        changed = false
        for (l, r) in pairs where s.hasPrefix(l) && s.hasSuffix(r) {
            s = String(s.dropFirst(l.count).dropLast(r.count)).trimmingCharacters(in: .whitespacesAndNewlines)
            changed = true
            break
        }
    }
    return s
}

func extractRemovedConnectedFolderTargetAX(
    ident: String = "",
    title: String,
    desc: String = "",
    help: String = ""
) -> String? {
    let idTrim = ident.trimmingCharacters(in: .whitespacesAndNewlines)
    if !idTrim.isEmpty {
        let idLow = idTrim.lowercased()
        if idLow.hasPrefix("sidebar.")
            || idLow.contains("usermessage")
            || idLow.contains("attachment")
            || idLow.contains("skill")
            || idTrim == settingsSearchFieldId {
            return nil
        }
    }

    let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    let h = help.trimmingCharacters(in: .whitespacesAndNewlines)
    let primary = t.isEmpty ? d : t

    if (primary == "移除" || h == "移除") && h.contains("选择") {
        return "*"
    }

    for cand in [t, d, h] where !cand.isEmpty {
        let low = cand.lowercased()
        if low == "remove this selection" || cand == "移除此选择" || cand == "移除此選擇" {
            return "*"
        }
        if cand.contains("?") || cand.contains("？") || cand.contains("吗") || cand.contains("嗎") {
            continue
        }
        if low.hasPrefix("remove ") {
            let rawTarget = unwrapFolderChipQuotes(String(cand.dropFirst("remove ".count)))
            let targetLow = rawTarget.lowercased()
            guard !rawTarget.isEmpty,
                  !excludedRemoveFolderTargetsLower.contains(targetLow),
                  !targetLow.hasPrefix("attachment "),
                  !targetLow.hasPrefix("access to ") else {
                continue
            }
            return rawTarget
        }
        for zhPrefix in ["移除 ", "移除"] where cand.hasPrefix(zhPrefix) && cand.count > zhPrefix.count {
            let rawTarget = unwrapFolderChipQuotes(String(cand.dropFirst(zhPrefix.count)))
            let targetLow = rawTarget.lowercased()
            guard !rawTarget.isEmpty,
                  rawTarget != "此选择",
                  rawTarget != "此選擇",
                  !excludedRemoveFolderTargetsLower.contains(targetLow),
                  !rawTarget.hasPrefix("对“"),
                  !rawTarget.hasPrefix("對「") else {
                continue
            }
            return rawTarget
        }
    }
    return nil
}

func isRemoveConnectedFolderButtonAX(
    ident: String = "",
    title: String,
    desc: String = "",
    help: String = ""
) -> Bool {
    return extractRemovedConnectedFolderTargetAX(ident: ident, title: title, desc: desc, help: help) != nil
}

func isAllFilesAndFoldersChipLabelAX(label: String, help: String = "") -> Bool {
    for raw in [label, help] {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { continue }
        let low = trimmed.lowercased()
        if allFilesAndFoldersShortLabelsLower.contains(low) {
            return true
        }
        if let removedTarget = extractRemovedConnectedFolderTargetAX(title: trimmed),
           allFilesAndFoldersShortLabelsLower.contains(removedTarget.lowercased()) {
            return true
        }
    }
    return false
}

func collectDescendantStaticTextsAX(_ root: AXUIElement, maxDepth: Int = 4, maxNodes: Int = 24) -> [String] {
    var out: [String] = []
    var visited = 0
    func walk(_ el: AXUIElement, _ d: Int) {
        if d > maxDepth || visited >= maxNodes { return }
        visited += 1
        let (role, _, err) = copyRoleAndId(el)
        if err != .success { return }
        if d > 0 {
            if role == "AXStaticText" {
                let txt = copyStaticText(el).trimmingCharacters(in: .whitespacesAndNewlines)
                if !txt.isEmpty && !out.contains(txt) {
                    out.append(txt)
                }
                return
            }
            if role == "AXTextField" || role == "AXSearchField" || role == "AXScrollArea" || role == "AXMenu" {
                return
            }
        }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
        for k in kids.prefix(16) {
            if visited >= maxNodes { break }
            walk(k, d + 1)
        }
    }
    walk(root, 0)
    return out
}

private let exactZeroFoldersButtonLabels: Set<String> = [
    "Folders", "Folder", "文件夹", "資料夾",
    "Select folders", "选择文件夹", "選取資料夾"
]

struct ComposerToolbarButtonInfoAX {
    let ident: String
    let title: String
    let desc: String
    let help: String
    let childTexts: [String]

    init(
        ident: String = "",
        title: String = "",
        desc: String = "",
        help: String = "",
        childTexts: [String] = []
    ) {
        self.ident = ident
        self.title = title
        self.desc = desc
        self.help = help
        self.childTexts = childTexts
    }

    var effectiveLabel: String {
        let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
        let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
        let primary = t.isEmpty ? d : t
        if !primary.isEmpty { return primary }
        return childTexts.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

private func isComposerAttachButtonAX(_ info: ComposerToolbarButtonInfoAX) -> Bool {
    let lblLow = info.effectiveLabel.lowercased()
    let idLow = info.ident.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return lblLow == "attach" || lblLow == "添加" || lblLow == "附加" || idLow == "attach"
}

private func isRightToolbarBoundaryButtonAX(_ info: ComposerToolbarButtonInfoAX) -> Bool {
    let lbl = info.effectiveLabel
    let lblLow = lbl.lowercased()
    let idLow = info.ident.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if idLow == "tab_stop_model_selector" || idLow == sendButtonId || idLow == "chat-input-mode-assign" || idLow == "chat-input-mode-ask" {
        return true
    }
    if lblLow.contains("share screen") || lbl.contains("共享屏幕") || lbl.contains("共享螢幕")
        || lblLow.contains("choose model") || lbl.contains("选择模型") || lbl.contains("選擇模型")
        || lblLow.contains("new model") || lbl.contains("新模型")
        || lblLow.contains("loading models") || lbl.contains("正在加载模型") || lbl.contains("正在載入模型")
        || lblLow.contains("microphone") || lbl.contains("麦克风") || lbl.contains("麥克風") {
        return true
    }
    if lblLow == "chat" || lblLow == "task" || lbl == "问问 gemini" || lbl == "问问" || lbl == "分配任务"
        || lblLow == "send" || lblLow == "submit" || lbl == "发送" || lbl == "提交" {
        return true
    }
    if extractLeadingGeminiModelTokenAX(lbl) != nil {
        return true
    }
    return false
}

private func isNonFolderComposerButtonAX(_ info: ComposerToolbarButtonInfoAX) -> Bool {
    let lbl = info.effectiveLabel
    let lblLow = lbl.lowercased()
    if lbl.isEmpty { return true }
    if isComposerAttachButtonAX(info) || isRightToolbarBoundaryButtonAX(info) { return true }
    if lblLow == "new chat" || lbl == "发起新对话"
        || lblLow == "clear" || lbl == "清除"
        || lblLow == "remove" || lbl == "移除"
        || lblLow == "add folder" || lbl == "添加文件夹" || lbl == "新增資料夾"
        || lblLow.contains("account and settings") || lblLow.contains("google account") || lbl.contains("账号")
        || lblLow.contains("temporary chat") || lbl.contains("临时对话")
        || lbl.contains("@") {
        return true
    }
    return false
}

private func isBareRemoveButtonLabelAX(_ info: ComposerToolbarButtonInfoAX) -> Bool {
    let tLow = info.title.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let dLow = info.desc.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let lblLow = info.effectiveLabel.lowercased()
    return tLow == "remove" || tLow == "移除"
        || dLow == "remove" || dLow == "移除"
        || lblLow == "remove" || lblLow == "移除"
}

private func extractChipCollapsedCountAX(_ label: String) -> Int? {
    let trimmed = label.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return nil }
    if let range = trimmed.range(of: #"\+(\d+)\b"#, options: .regularExpression) {
        let digits = trimmed[range].dropFirst()
        if let extra = Int(digits) {
            return 1 + extra
        }
    }
    if let range = trimmed.range(of: #"^(\d+)\s*(?:folders?|个文件夹|個資料夾)$"#, options: [.regularExpression, .caseInsensitive]) {
        let prefix = trimmed[range]
        let digits = prefix.prefix(while: { $0.isNumber })
        if let cnt = Int(digits) {
            return cnt
        }
    }
    return nil
}

func classifyComposerFolderButtonsAX(
    _ buttons: [ComposerToolbarButtonInfoAX],
    homeBasename: String,
    expectedAttachedBasenames: [String] = []
) -> (zeroFoldersIndex: Int?, removeIndices: [Int], chipTriggerIndex: Int?, attachedChipCount: Int) {
    let filteredExpected = expectedAttachedBasenames.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
    let homeTrim = homeBasename.trimmingCharacters(in: .whitespacesAndNewlines)

    var attachIdx: Int? = nil
    for (i, b) in buttons.enumerated() where isComposerAttachButtonAX(b) {
        attachIdx = i
        break
    }
    var rightIdx = buttons.count
    if let aIdx = attachIdx {
        for i in (aIdx + 1)..<buttons.count {
            if isRightToolbarBoundaryButtonAX(buttons[i]) {
                rightIdx = i
                break
            }
        }
    }
    let inSlot: (Int) -> Bool = { idx in
        guard let aIdx = attachIdx else { return false }
        return idx > aIdx && idx < rightIdx
    }

    var allFilesChipIndex: Int? = nil
    for (i, b) in buttons.enumerated() {
        if isAllFilesAndFoldersChipLabelAX(label: b.effectiveLabel, help: b.help) {
            if extractRemovedConnectedFolderTargetAX(ident: b.ident, title: b.title, desc: b.desc, help: b.help) == nil {
                allFilesChipIndex = i
                break
            }
        }
    }

    var zeroFoldersIndex: Int? = nil
    var fallbackZeroIdx: Int? = nil
    for (i, b) in buttons.enumerated() {
        if extractRemovedConnectedFolderTargetAX(ident: b.ident, title: b.title, desc: b.desc, help: b.help) != nil {
            continue
        }
        let lbl = b.effectiveLabel
        if exactZeroFoldersButtonLabels.contains(lbl)
            || (b.ident.localizedCaseInsensitiveContains("folder") && exactZeroFoldersButtonLabels.contains(where: { lbl.caseInsensitiveCompare($0) == .orderedSame })) {
            if inSlot(i) {
                zeroFoldersIndex = i
                break
            } else if fallbackZeroIdx == nil {
                fallbackZeroIdx = i
            }
        }
    }
    if zeroFoldersIndex == nil {
        zeroFoldersIndex = fallbackZeroIdx
    }

    var removeIndices: [Int] = []
    var namedRemoveTargets: [String] = []
    for (i, b) in buttons.enumerated() {
        if i == zeroFoldersIndex { continue }
        let idLow = b.ident.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if idLow.hasPrefix("sidebar.") || idLow.contains("usermessage") || idLow.contains("attachment") || idLow.contains("skill") || idLow == settingsSearchFieldId {
            continue
        }
        let lbl = b.effectiveLabel
        if let target = extractRemovedConnectedFolderTargetAX(ident: b.ident, title: b.title, desc: b.desc, help: b.help)
            ?? extractRemovedConnectedFolderTargetAX(ident: b.ident, title: lbl, desc: b.desc, help: b.help) {
            removeIndices.append(i)
            if target != "*" {
                namedRemoveTargets.append(target)
            }
            continue
        }
        if isBareRemoveButtonLabelAX(b) && inSlot(i) {
            removeIndices.append(i)
        }
    }

    var chipTriggerIndex: Int? = nil
    if let zIdx = zeroFoldersIndex {
        chipTriggerIndex = zIdx
    } else if let allIdx = allFilesChipIndex {
        chipTriggerIndex = allIdx
    } else {
        // 1. 显式目录名 / '+N' / 'N folders' / named remove target / folder identifier 匹配
        for (i, b) in buttons.enumerated() {
            if removeIndices.contains(i) || isNonFolderComposerButtonAX(b) {
                continue
            }
            let lbl = b.effectiveLabel
            let h = b.help.trimmingCharacters(in: .whitespacesAndNewlines)
            if filteredExpected.contains(where: { lbl == $0 || lbl.hasPrefix("\($0) +") || h == $0 }) {
                chipTriggerIndex = i
                break
            }
            if !homeTrim.isEmpty && (lbl == homeTrim || lbl.hasPrefix("\(homeTrim) +")) {
                chipTriggerIndex = i
                break
            }
            if lbl == "~" || lbl.caseInsensitiveCompare("Home") == .orderedSame {
                chipTriggerIndex = i
                break
            }
            if namedRemoveTargets.contains(lbl) || namedRemoveTargets.contains(where: { lbl.hasPrefix("\($0) +") }) {
                chipTriggerIndex = i
                break
            }
            if extractChipCollapsedCountAX(lbl) != nil {
                chipTriggerIndex = i
                break
            }
            if b.ident.localizedCaseInsensitiveContains("folder") && !lbl.isEmpty {
                chipTriggerIndex = i
                break
            }
        }
        // 2. 结构槽位兜底：Gemini 1.159.4 工具栏中位于 Attach 与 Share screen / Choose model 之间的首个非 Remove 芯片按钮
        if chipTriggerIndex == nil, let aIdx = attachIdx, (aIdx + 1) < rightIdx {
            for i in (aIdx + 1)..<rightIdx {
                if removeIndices.contains(i) || isNonFolderComposerButtonAX(buttons[i]) {
                    continue
                }
                chipTriggerIndex = i
                break
            }
        }
    }

    var attachedChipCount = 0
    if let allIdx = allFilesChipIndex {
        attachedChipCount = extractChipCollapsedCountAX(buttons[allIdx].effectiveLabel) ?? 1
    } else if zeroFoldersIndex != nil {
        attachedChipCount = 0
    } else if let cIdx = chipTriggerIndex {
        if let collapsedCnt = extractChipCollapsedCountAX(buttons[cIdx].effectiveLabel) {
            attachedChipCount = collapsedCnt
        } else {
            attachedChipCount = max(namedRemoveTargets.count, 1)
        }
    } else if !removeIndices.isEmpty {
        attachedChipCount = max(namedRemoveTargets.count, 1)
    }

    return (zeroFoldersIndex, removeIndices, chipTriggerIndex, attachedChipCount)
}

private func collectWindowToolbarButtonsAX(in window: AXUIElement) -> [(el: AXUIElement, info: ComposerToolbarButtonInfoAX)] {
    let rawBtns = axFindAllMatching(window, maxDepth: 16, maxNodes: 1200, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { _, role, ident in
        (role == "AXButton" || role == "AXPopUpButton" || role == "AXMenuButton") && !ident.hasPrefix("sidebar.")
    })
    return rawBtns.map { el in
        let ident = str(el, "AXIdentifier")
        let (t, d) = copyTitleAndDesc(el)
        let h = str(el, "AXHelp").trimmingCharacters(in: .whitespacesAndNewlines)
        let childTexts = (t.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && d.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            ? collectDescendantStaticTextsAX(el, maxDepth: 3, maxNodes: 6)
            : []
        let info = ComposerToolbarButtonInfoAX(ident: ident, title: t, desc: d, help: h, childTexts: childTexts)
        return (el, info)
    }
}

func countAttachedFolderChipsAX(in window: AXUIElement, expectedAttachedBasenames: [String] = []) -> Int {
    if hasAllFilesAndFoldersChipAX(in: window) {
        return 1
    }
    let homeBase = URL(fileURLWithPath: canonicalizeMountPath(home)).lastPathComponent
    let btns = collectWindowToolbarButtonsAX(in: window)
    let cls = classifyComposerFolderButtonsAX(btns.map { $0.info }, homeBasename: homeBase, expectedAttachedBasenames: expectedAttachedBasenames)
    return cls.attachedChipCount
}

func findFoldersButtonAX(in window: AXUIElement) -> AXUIElement? {
    let homeBase = URL(fileURLWithPath: canonicalizeMountPath(home)).lastPathComponent
    let btns = collectWindowToolbarButtonsAX(in: window)
    let cls = classifyComposerFolderButtonsAX(btns.map { $0.info }, homeBasename: homeBase)
    if let zIdx = cls.zeroFoldersIndex {
        return btns[zIdx].el
    }
    return nil
}

func hasAllFilesAndFoldersChipAX(in window: AXUIElement) -> Bool {
    return axFindFirst(window, maxDepth: 16, maxNodes: 1200, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, ident in
        guard !ident.hasPrefix("sidebar."), role != "AXOutline" else { return false }
        guard role == "AXButton" || role == "AXStaticText" || role == "AXGroup" else { return false }
        if role == "AXStaticText" {
            let txt = copyStaticText(el)
            return isAllFilesAndFoldersChipLabelAX(label: txt)
        }
        let (t, d) = copyTitleAndDesc(el)
        let h = str(el, "AXHelp")
        let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
        if isAllFilesAndFoldersChipLabelAX(label: lbl, help: h) { return true }
        if role == "AXButton" && lbl.isEmpty {
            let joined = collectDescendantStaticTextsAX(el, maxDepth: 3, maxNodes: 6).joined(separator: " ")
            if isAllFilesAndFoldersChipLabelAX(label: joined, help: h) { return true }
        }
        return false
    }) != nil
}

func findRemoveFolderButtonsAX(in window: AXUIElement) -> [AXUIElement] {
    let homeBase = URL(fileURLWithPath: canonicalizeMountPath(home)).lastPathComponent
    let btns = collectWindowToolbarButtonsAX(in: window)
    let cls = classifyComposerFolderButtonsAX(btns.map { $0.info }, homeBasename: homeBase)
    return cls.removeIndices.map { btns[$0].el }
}

func findFolderChipCountAX(in window: AXUIElement, expectedBasename: String) -> (hasFoldersZero: Bool, matchesExpected: Bool) {
    if hasAllFilesAndFoldersChipAX(in: window) {
        return (false, true)
    }
    let homeBase = URL(fileURLWithPath: canonicalizeMountPath(home)).lastPathComponent
    let btns = collectWindowToolbarButtonsAX(in: window)
    let cls = classifyComposerFolderButtonsAX(
        btns.map { $0.info },
        homeBasename: homeBase,
        expectedAttachedBasenames: expectedBasename.isEmpty ? [] : [expectedBasename]
    )
    var hasZero = (cls.zeroFoldersIndex != nil)
    var matched = false
    var sawCollapsedMulti = false
    var sawLegacyUnnamedRemove = false
    var namedRemoveTargets: [String] = []

    for rIdx in cls.removeIndices {
        let b = btns[rIdx].info
        if let removedTarget = extractRemovedConnectedFolderTargetAX(ident: b.ident, title: b.effectiveLabel, desc: b.desc, help: b.help) {
            if removedTarget == "*" {
                sawLegacyUnnamedRemove = true
            } else {
                namedRemoveTargets.append(removedTarget)
                if !expectedBasename.isEmpty && removedTarget == expectedBasename {
                    matched = true
                }
            }
        } else if isBareRemoveButtonLabelAX(b) {
            sawLegacyUnnamedRemove = true
        }
    }

    for (i, pair) in btns.enumerated() {
        if cls.removeIndices.contains(i) { continue }
        let b = pair.info
        let lbl = b.effectiveLabel
        let h = b.help
        if isAllFilesAndFoldersChipLabelAX(label: lbl, help: h) {
            return (false, true)
        }
        if !expectedBasename.isEmpty && (lbl == expectedBasename || h == expectedBasename || lbl.hasPrefix("\(expectedBasename) +")) {
            matched = true
        } else if extractChipCollapsedCountAX(lbl) != nil {
            sawCollapsedMulti = true
        }
    }

    if !matched {
        if expectedBasename.isEmpty {
            matched = sawCollapsedMulti || sawLegacyUnnamedRemove || !namedRemoveTargets.isEmpty || cls.attachedChipCount > 0
        } else if sawCollapsedMulti || namedRemoveTargets.count >= 2 || cls.attachedChipCount >= 2 {
            matched = true
        } else if sawLegacyUnnamedRemove && namedRemoveTargets.isEmpty {
            matched = true
        } else if !hasZero {
            // 兼容 ConnectedFolderInputChip 将文件夹短名渲染在芯片 AXStaticText 而非 AXButton 标题的场景
            let chipTextHit = axFindFirst(window, maxDepth: 16, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, ident in
                guard role == "AXStaticText", !ident.hasPrefix("sidebar.") else { return false }
                let txt = copyStaticText(el).trimmingCharacters(in: .whitespacesAndNewlines)
                return txt == expectedBasename || txt.hasPrefix("\(expectedBasename) +")
            }) != nil
            if chipTextHit && (!namedRemoveTargets.isEmpty || sawLegacyUnnamedRemove || cls.attachedChipCount > 0) {
                matched = true
            }
        }
    }
    if matched {
        hasZero = false
    }
    return (hasZero, matched)
}

func findComposerTextAreaAX(in window: AXUIElement) -> AXUIElement? {
    if let exact = axFindFirst(window, maxDepth: 18, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { _, _, ident in
        ident == composerInputId
    }) {
        return exact
    }
    return axFindFirst(window, maxDepth: 18, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, _ in
        guard role == "AXTextArea" && isAttributeSettable(el, "AXValue") else { return false }
        let desc = str(el, "AXDescription")
        let help = str(el, "AXHelp")
        return desc.contains("分配任务") || desc.contains("接下来做什么") || desc.contains("问问")
            || desc.localizedCaseInsensitiveContains("assign")
            || desc.localizedCaseInsensitiveContains("assign a task")
            || desc.localizedCaseInsensitiveContains("ask gemini")
            || desc.localizedCaseInsensitiveContains("ask")
            || desc.localizedCaseInsensitiveContains("what's next")
            || desc.localizedCaseInsensitiveContains("what’s next")
            || help.contains("Gemini")
            || !desc.isEmpty
    }) ?? axFindFirst(window, maxDepth: 18, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, _ in
        role == "AXTextArea" && isAttributeSettable(el, "AXValue")
    })
}

func isInTaskModeAX(in window: AXUIElement) -> Bool {
    if hasAllFilesAndFoldersChipAX(in: window) { return true }
    if findFoldersButtonAX(in: window) != nil { return true }
    if !findRemoveFolderButtonsAX(in: window).isEmpty { return true }
    if let ta = findComposerTextAreaAX(in: window) {
        let d = str(ta, "AXDescription")
        if d.contains("分配任务") || d.localizedCaseInsensitiveContains("assign") || d.localizedCaseInsensitiveContains("task") {
            return true
        }
    }
    if let modeBtn = axFindFirst(window, maxDepth: 16, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { _, _, ident in
        ident == "chat-input-mode-assign"
    }) {
        let h = str(modeBtn, "AXHelp")
        if h.contains("切换到对话") || h.localizedCaseInsensitiveContains("switch to chat") {
            return true
        }
    }
    return false
}

func hasComposerDraftAX(in window: AXUIElement) -> Bool {
    guard let ta = findComposerTextAreaAX(in: window), isAttributeSettable(ta, "AXValue") else { return false }
    let val = str(ta, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
    let ph = str(ta, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
    return !val.isEmpty && val != ph
}

func hasQuotaBannerAX(in window: AXUIElement) -> Bool {
    if isIgnoreQuotaRuntimeEnabled() { return false }
    return axFindFirst(window, maxDepth: 16, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, _ in
        guard role == "AXStaticText" || role == "AXHeading" else { return false }
        let txt = copyStaticText(el)
        let desc = str(el, "AXDescription")
        return isQuotaDenyText(txt) || isQuotaDenyText(desc)
    }) != nil
}

func isFolderMenuSearchFieldAX(
    role: String,
    ident: String,
    title: String,
    desc: String,
    placeholder: String
) -> Bool {
    guard role == "AXTextField" || role == "AXSearchField" else { return false }
    if isSettingsSearchElement(ident, desc: desc, ph: placeholder) {
        return false
    }
    let blob = "\(ident) \(title) \(desc) \(placeholder)".lowercased()
    return blob.contains("search folders")
        || blob.contains("search folder")
        || blob.contains("搜索文件夹")
        || blob.contains("搜尋資料夾")
        || (role == "AXSearchField" && (blob.contains("folder") || blob.contains("文件夹") || blob.contains("資料夾") || blob.contains("search") || blob.contains("搜索") || blob.contains("搜尋")))
}

func isAddFolderMenuItemAX(
    ident: String,
    title: String,
    desc: String,
    value: String,
    childTexts: [String] = []
) -> Bool {
    let valTrim = value.trimmingCharacters(in: .whitespacesAndNewlines)
    if !valTrim.isEmpty && (valTrim.hasPrefix("/") || valTrim.hasPrefix("~/")) {
        return false
    }
    if ident == "performAction" {
        return true
    }
    let joinedChildren = childTexts.joined(separator: " ")
    let blob = "\(title) \(desc) \(joinedChildren)".lowercased()
    // 严格排除全盘授权入口（'关联所有文件夹' / 'Connect all folders'），防止误触全盘授权弹窗
    let connectAllExclusions = [
        "connect all folders", "all files & folders", "all files and folders",
        "关联所有文件夹", "連結所有資料夾", "所有文件和文件夹", "所有檔案和資料夾"
    ]
    if connectAllExclusions.contains(where: { blob.contains($0) }) {
        return false
    }
    let needles = [
        "add new folder", "add folder", "select folders", "choose folder", "connect folder", "other…", "other...",
        "添加新文件夹", "添加文件夹", "选择文件夹", "连接文件夹", "关联新文件夹",
        "新增資料夾", "選取資料夾", "其他…", "其他..."
    ]
    return needles.contains(where: { blob.contains($0) })
}

enum FolderMenuRowClassification: Equatable {
    case addNewFolder
    case exactFolder
    case parentFolder(String)
    case otherFolder
    case unknown
}

private let nonFolderMenuStatusTextsLower: Set<String> = [
    "search folders", "搜索文件夹", "搜尋資料夾",
    "nothing found", "未找到任何文件夹", "找不到任何結果",
    "no connected folders.", "no connected folders",
    "没有关联的文件夹。", "沒有連結的資料夾。", "沒有已連結的資料夾。",
    "add folders to each task", "为每项任务添加文件夹", "在各項任務中新增資料夾",
    "connect all folders", "关联所有文件夹", "連結所有資料夾"
]

private let broadSystemRootsAX: Set<String> = [
    "/", "/Users", "/Volumes", "/opt", "/private", "/tmp", "/var"
]

func isSafeAuthorizedParentCoverageAX(
    parentPath: String,
    targetFolder: String,
    authorizedFolders: Set<String>
) -> Bool {
    let parentCanon = canonicalizeMountPath(parentPath)
    let targetCanon = canonicalizeMountPath(targetFolder)
    guard !parentCanon.isEmpty,
          !targetCanon.isEmpty,
          parentCanon != targetCanon,
          !broadSystemRootsAX.contains(parentCanon) else {
        return false
    }
    let normalizedAuth = Set(authorizedFolders.map { canonicalizeMountPath($0) }.filter { !$0.isEmpty })
    guard normalizedAuth.contains(parentCanon) else {
        return false
    }
    return isMountPath(targetCanon, under: parentCanon)
}

func resolvePreferredAuthorizedMountTargetAX(
    targetFolder: String,
    authorizedFolders: Set<String>
) -> String {
    let rawCanon = canonicalizeMountPath(targetFolder)
    guard !rawCanon.isEmpty else { return rawCanon }
    let normalizedAuth = Set(authorizedFolders.map { canonicalizeMountPath($0) }.filter { !$0.isEmpty })
    if normalizedAuth.contains(rawCanon) {
        return rawCanon
    }
    if let bestParent = findBestAuthorizedMount(targetPath: rawCanon, authorizedRoots: Array(normalizedAuth)),
       isSafeAuthorizedParentCoverageAX(parentPath: bestParent, targetFolder: rawCanon, authorizedFolders: normalizedAuth) {
        return canonicalizeMountPath(bestParent)
    }
    return rawCanon
}

func deduplicateResolvedMountTargetsAX(folders: [String], authorizedFolders: Set<String>) -> [String] {
    var result: [String] = []
    var seen: Set<String> = []
    for raw in folders {
        let resolved = resolvePreferredAuthorizedMountTargetAX(targetFolder: raw, authorizedFolders: authorizedFolders)
        let canon = canonicalizeMountPath(resolved)
        guard !canon.isEmpty else { continue }
        if !seen.contains(canon) {
            seen.insert(canon)
            result.append(canon)
        }
    }
    return result
}

func matchesEllipsizedFolderPathAX(
    pattern: String,
    fullPath: String,
    parentPath: String,
    homeCanon: String
) -> Bool {
    var trimmed = pattern.trimmingCharacters(in: .whitespacesAndNewlines)
        .trimmingCharacters(in: CharacterSet(charactersIn: "\"'()[]<>"))
    if trimmed.count > 1 && trimmed.hasSuffix("/") {
        trimmed = String(trimmed.dropLast())
    }
    guard !trimmed.isEmpty else { return false }
    let ellipsisToken: String
    if trimmed.contains("…") {
        ellipsisToken = "…"
    } else if trimmed.contains("...") {
        ellipsisToken = "..."
    } else {
        return false
    }
    let rawParts = trimmed.components(separatedBy: ellipsisToken)
    guard rawParts.count >= 2 else { return false }
    var parts = rawParts
    if !homeCanon.isEmpty {
        let homeClean = homeCanon.count > 1 && homeCanon.hasSuffix("/") ? String(homeCanon.dropLast()) : homeCanon
        if parts[0] == "~" {
            parts[0] = homeClean
        } else if parts[0].hasPrefix("~/") {
            parts[0] = homeClean + "/" + String(parts[0].dropFirst(2))
        }
    }
    let nonEmpty = parts.filter { !$0.isEmpty }
    guard !nonEmpty.isEmpty else { return false }

    func matches(_ candidate: String) -> Bool {
        guard !candidate.isEmpty else { return false }
        var searchStart = candidate.startIndex
        if !parts[0].isEmpty {
            guard candidate.hasPrefix(parts[0]) else { return false }
            searchStart = candidate.index(candidate.startIndex, offsetBy: parts[0].count)
        }
        if parts.count > 2 {
            for mid in parts[1..<(parts.count - 1)] where !mid.isEmpty {
                guard let r = candidate.range(of: mid, range: searchStart..<candidate.endIndex) else {
                    return false
                }
                searchStart = r.upperBound
            }
        }
        let lastPart = parts[parts.count - 1]
        if !lastPart.isEmpty {
            guard candidate[searchStart...].hasSuffix(lastPart) else { return false }
        }
        return true
    }

    return matches(fullPath) || matches(parentPath)
}

private func expandCandidateMountPathAX(_ raw: String, homeCanon: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        .trimmingCharacters(in: CharacterSet(charactersIn: "\"'()[]<>"))
    guard !trimmed.isEmpty else { return "" }
    if trimmed == "~" {
        return homeCanon
    }
    if trimmed.hasPrefix("~/") {
        let suffix = String(trimmed.dropFirst(1))
        return canonicalizeMountPath(homeCanon + suffix)
    }
    if trimmed.hasPrefix("/") {
        return canonicalizeMountPath(trimmed)
    }
    return ""
}

func shouldDescendAsScrollDocumentContainerAX(
    parentRole: String,
    role: String,
    supportsPress: Bool,
    hasDirectTextOrImageLeaves: Bool,
    hasMultipleChildRows: Bool
) -> Bool {
    if supportsPress {
        return false
    }
    guard parentRole == "AXScrollArea" else {
        return false
    }
    if role == "AXStaticText" || role == "AXImage" || role == "AXScrollBar" {
        return false
    }
    if hasDirectTextOrImageLeaves && !hasMultipleChildRows {
        return false
    }
    return true
}

func classifyFolderMenuRowAX(
    role: String,
    ident: String,
    title: String,
    desc: String,
    rawValue: String,
    childTexts: [String],
    markChar: String = "",
    selected: Bool = false,
    hasCheckmarkChild: Bool = false,
    folderCanon: String,
    folderBase: String,
    homeCanon: String,
    authorizedFolders: Set<String>
) -> (kind: FolderMenuRowClassification, isChecked: Bool, displayLabel: String) {
    let checkmarkTokens: Set<String> = ["✓", "✔", "☑"]
    var sawTextCheck = false
    var semanticChildren: [String] = []
    for ct in childTexts {
        let trimmed = ct.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { continue }
        if checkmarkTokens.contains(trimmed) {
            sawTextCheck = true
            continue
        }
        var stripped = trimmed
        for ck in checkmarkTokens where stripped.hasPrefix(ck) {
            sawTextCheck = true
            stripped = String(stripped.dropFirst(ck.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if !stripped.isEmpty && !semanticChildren.contains(stripped) {
            semanticChildren.append(stripped)
        }
    }

    let rawValTrim = rawValue.trimmingCharacters(in: .whitespacesAndNewlines)
    let markTrim = markChar.trimmingCharacters(in: .whitespacesAndNewlines)
    let isChecked = hasCheckmarkChild
        || sawTextCheck
        || (!markTrim.isEmpty && markTrim != "\0")
        || rawValTrim == "1"
        || rawValTrim.lowercased() == "true"
        || checkmarkTokens.contains(rawValTrim)
        || (role != "AXMenuItem" && selected)

    let ownTitle = title.trimmingCharacters(in: .whitespacesAndNewlines)
    let ownDesc = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    let primaryOwn = ownTitle.isEmpty ? ownDesc : ownTitle
    let displayLabel = !primaryOwn.isEmpty ? primaryOwn : semanticChildren.joined(separator: " ")

    if isAddFolderMenuItemAX(ident: ident, title: ownTitle, desc: ownDesc, value: rawValTrim, childTexts: semanticChildren) {
        return (.addNewFolder, false, displayLabel)
    }

    var textCandidates: [String] = []
    for raw in [ownTitle, ownDesc] + semanticChildren {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        for ck in checkmarkTokens where s.hasPrefix(ck) {
            s = String(s.dropFirst(ck.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if !s.isEmpty && !textCandidates.contains(s) {
            textCandidates.append(s)
        }
    }
    if textCandidates.allSatisfy({ nonFolderMenuStatusTextsLower.contains($0.lowercased()) }) && (rawValTrim.isEmpty || rawValTrim == "0" || rawValTrim == "1") {
        return (.unknown, isChecked, displayLabel)
    }

    // 1. 拆分名称段与路径段（兼容 ClosureMenuItemView 的 title=目录名 + subtitle=父目录或省略号路径）
    var pathSegments: [String] = []
    var nameSegments: [String] = []
    for tc in textCandidates {
        if nonFolderMenuStatusTextsLower.contains(tc.lowercased()) {
            continue
        }
        let isPath = tc.hasPrefix("/")
            || tc == "~"
            || tc.hasPrefix("~/")
            || ((tc.contains("…") || tc.contains("...")) && (tc.contains("/") || tc.hasPrefix("~")))
        if isPath {
            if !pathSegments.contains(tc) { pathSegments.append(tc) }
        } else {
            if !nameSegments.contains(tc) { nameSegments.append(tc) }
        }
    }

    var resolvedRowPaths: [String] = []
    if rawValTrim.hasPrefix("/") || rawValTrim == "~" || rawValTrim.hasPrefix("~/") {
        let p = expandCandidateMountPathAX(rawValTrim, homeCanon: homeCanon)
        if !p.isEmpty { resolvedRowPaths.append(p) }
    }

    var ellipsizedPathSegments: [String] = []
    for tc in pathSegments {
        if tc.contains("…") || tc.contains("...") {
            ellipsizedPathSegments.append(tc)
            continue
        }
        let p = expandCandidateMountPathAX(tc, homeCanon: homeCanon)
        guard !p.isEmpty else { continue }
        let pLast = URL(fileURLWithPath: p).lastPathComponent
        var combinedAny = false
        for nameSeg in nameSegments where !nameSeg.isEmpty && nameSeg != pLast && !nameSeg.contains("/") && nameSeg != "~" {
            let joined = canonicalizeMountPath((p == "/" ? "" : p) + "/" + nameSeg)
            if !joined.isEmpty {
                if !resolvedRowPaths.contains(joined) {
                    resolvedRowPaths.append(joined)
                }
                combinedAny = true
            }
        }
        if !combinedAny && !resolvedRowPaths.contains(p) {
            resolvedRowPaths.append(p)
        }
    }

    let folderParent = canonicalizeMountPath(URL(fileURLWithPath: folderCanon).deletingLastPathComponent().path)
    let hasMatchingNameForEllipsis = nameSegments.contains(where: { nameSeg in
        (!folderBase.isEmpty && nameSeg == folderBase)
            || (!homeCanon.isEmpty && folderCanon == homeCanon && (nameSeg == "~" || nameSeg.caseInsensitiveCompare("Home") == .orderedSame))
    })
    for ep in ellipsizedPathSegments {
        if hasMatchingNameForEllipsis && matchesEllipsizedFolderPathAX(pattern: ep, fullPath: folderCanon, parentPath: folderParent, homeCanon: homeCanon) {
            return (.exactFolder, isChecked, displayLabel)
        }
        if matchesEllipsizedFolderPathAX(pattern: ep, fullPath: folderCanon, parentPath: "", homeCanon: homeCanon) {
            return (.exactFolder, isChecked, displayLabel)
        }
    }

    var bestExplicitParent: String? = nil
    for p in resolvedRowPaths {
        if p == folderCanon {
            return (.exactFolder, isChecked, displayLabel)
        }
        if p != "/" && isMountPath(folderCanon, under: p) {
            if bestExplicitParent == nil || p.count > bestExplicitParent!.count {
                bestExplicitParent = p
            }
        }
    }
    if let parentHit = bestExplicitParent {
        return (.parentFolder(parentHit), isChecked, displayLabel)
    }
    if !resolvedRowPaths.isEmpty || !ellipsizedPathSegments.isEmpty {
        return (.otherFolder, isChecked, displayLabel)
    }

    // 2. 单义短目录名匹配（如 ConnectedFolderNSMenu 行仅显示 'lincoln'）与最长已授权父目录反查
    let sameBaseAuthorizedCount = authorizedFolders.filter {
        URL(fileURLWithPath: $0).lastPathComponent == folderBase
    }.count

    for tc in textCandidates {
        if nonFolderMenuStatusTextsLower.contains(tc.lowercased()) { continue }
        if !folderBase.isEmpty && sameBaseAuthorizedCount <= 1 && (tc == folderBase || tc.hasSuffix("/\(folderBase)")) {
            return (.exactFolder, isChecked, displayLabel)
        }
        if !homeCanon.isEmpty && folderCanon == homeCanon && (tc == "~" || tc.caseInsensitiveCompare("Home") == .orderedSame) {
            return (.exactFolder, isChecked, displayLabel)
        }
    }

    var candidateRoots = authorizedFolders
    if !homeCanon.isEmpty {
        candidateRoots.insert(homeCanon)
    }
    var bestNamedParent: String? = nil
    for rootPath in candidateRoots where rootPath != folderCanon && rootPath != "/" && isMountPath(folderCanon, under: rootPath) {
        let rBase = URL(fileURLWithPath: rootPath).lastPathComponent
        guard !rBase.isEmpty else { continue }
        let rSameCount = candidateRoots.filter { URL(fileURLWithPath: $0).lastPathComponent == rBase }.count
        guard rSameCount <= 1 else { continue }
        if textCandidates.contains(where: { $0 == rBase || $0.hasSuffix("/\(rBase)") }) {
            if bestNamedParent == nil || rootPath.count > bestNamedParent!.count {
                bestNamedParent = rootPath
            }
        }
    }
    if let namedParent = bestNamedParent {
        return (.parentFolder(namedParent), isChecked, displayLabel)
    }

    if textCandidates.contains(where: { tc in
        candidateRoots.contains(where: { URL(fileURLWithPath: $0).lastPathComponent == tc })
    }) {
        return (.otherFolder, isChecked, displayLabel)
    }

    return (.unknown, isChecked, displayLabel)
}

func isValidOpenPanelPathReadbackAX(readBack: String, targetFolder: String, homeDir: String = home) -> Bool {
    let trimmed = readBack.trimmingCharacters(in: .whitespacesAndNewlines)
    // 铁律：路径输入框读回必须以 '/' 或 '~' 开头，彻底拦截文件列表行（如 'AGENTS.md'）被误判为 PathTextField
    guard trimmed.hasPrefix("/") || trimmed == "~" || trimmed.hasPrefix("~/") else {
        return false
    }
    let homeCanon = canonicalizeMountPath(homeDir)
    let targetCanon = expandCandidateMountPathAX(targetFolder, homeCanon: homeCanon)
    let readCanon = expandCandidateMountPathAX(trimmed, homeCanon: homeCanon)
    guard !targetCanon.isEmpty, !readCanon.isEmpty else { return false }
    if readCanon == targetCanon {
        return true
    }
    let rawTargetNorm = targetFolder.trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
    let rawReadNorm = trimmed.trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
    return !rawTargetNorm.isEmpty && rawReadNorm == rawTargetNorm
}

func postKeyComboCGEvent(keyCode: CGKeyCode, flags: CGEventFlags, targetPID: pid_t, useHID: Bool) {
    guard let src = CGEventSource(stateID: .combinedSessionState),
          let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true),
          let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false) else {
        return
    }
    down.flags = flags
    up.flags = flags
    if useHID {
        down.post(tap: .cghidEventTap)
        usleep(18_000)
        up.post(tap: .cghidEventTap)
    } else {
        down.postToPid(targetPID)
        usleep(18_000)
        up.postToPid(targetPID)
    }
}

func postUnicodeTextCGEvent(_ text: String, targetPID: pid_t, useHID: Bool) {
    guard let src = CGEventSource(stateID: .combinedSessionState) else { return }
    let utf16 = Array(text.utf16)
    let chunkSize = 16
    var offset = 0
    while offset < utf16.count {
        let end = min(offset + chunkSize, utf16.count)
        var slice = Array(utf16[offset..<end])
        if let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
           let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) {
            down.flags = []
            up.flags = []
            down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
            up.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
            if useHID {
                down.post(tap: .cghidEventTap)
                usleep(10_000)
                up.post(tap: .cghidEventTap)
            } else {
                down.postToPid(targetPID)
                usleep(10_000)
                up.postToPid(targetPID)
            }
            usleep(12_000)
        }
        offset = end
    }
}

func isOpenPanelSearchFieldAX(_ el: AXUIElement, role: String, ident: String) -> Bool {
    if role == "AXSearchField" {
        let sub = str(el, "AXSubrole").lowercased()
        if sub.contains("search") { return true }
    }
    let (t, d) = copyTitleAndDesc(el)
    let ph = str(el, "AXPlaceholderValue")
    let sub = str(el, "AXSubrole")
    let blob = "\(ident) \(sub) \(t) \(d) \(ph)".lowercased()
    return blob.contains("search") || blob.contains("搜索") || blob.contains("搜尋")
}

private let openPanelFileListContainerRoles: Set<String> = [
    "AXOutline", "AXTable", "AXBrowser", "AXList", "AXRow", "AXCell", "AXColumn"
]

func collectOpenPanelCandidateFieldsAX(
    axApp: AXUIElement,
    geminiPID: pid_t,
    mainWindow: AXUIElement
) -> [(el: AXUIElement, pid: pid_t, ident: String, val: String, focused: Bool, hasPathHint: Bool)] {
    var out: [(el: AXUIElement, pid: pid_t, ident: String, val: String, focused: Bool, hasPathHint: Bool)] = []
    var roots: [(root: AXUIElement, pid: pid_t, isGoToWin: Bool)] = []

    if let op = findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow) {
        roots.append((op.panel, op.pid, false))
    }
    for svcApp in NSWorkspace.shared.runningApplications where !svcApp.isTerminated {
        let bid = (svcApp.bundleIdentifier ?? "").lowercased()
        let name = (svcApp.localizedName ?? "").lowercased()
        guard bid.contains("openandsavepanelservice")
            || name.contains("open and save panel")
            || name.contains("打开和存储面板") else { continue }
        let svcAX = AXUIElementCreateApplication(svcApp.processIdentifier)
        AXUIElementSetMessagingTimeout(svcAX, 0.6)
        if let wins = attr(svcAX, "AXWindows") as? [AXUIElement] {
            for w in wins {
                let wt = str(w, "AXTitle")
                let isGoTo = wt.localizedCaseInsensitiveContains("Go to") || wt.contains("前往")
                roots.append((w, svcApp.processIdentifier, isGoTo))
            }
        }
    }

    for entry in roots {
        var fields: [AXUIElement] = []
        var visited = 0
        func walkPanel(_ el: AXUIElement, _ d: Int) {
            if d > 10 || visited >= 500 { return }
            visited += 1
            let (role, _, err) = copyRoleAndId(el)
            if err != .success { return }
            if d > 0 && (role == "AXApplication" || role == "AXMenuBar" || openPanelFileListContainerRoles.contains(role)) {
                // 严禁进入 Finder 文件列表 (AXOutline / AXTable / AXBrowser / AXRow / AXCell)，彻底隔离 'AGENTS.md' 等文件名单元格
                return
            }
            if role == "AXTextField" || role == "AXComboBox" {
                fields.append(el)
                return
            }
            if d > 0 && nativeAXLeafRoles.contains(role) { return }
            guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
            for k in kids.prefix(120) {
                if visited >= 500 { break }
                walkPanel(k, d + 1)
            }
        }
        walkPanel(entry.root, 0)

        for f in fields {
            let ident = str(f, "AXIdentifier")
            let role = str(f, "AXRole")
            guard role == "AXTextField" || role == "AXComboBox" else { continue }
            if isOpenPanelSearchFieldAX(f, role: role, ident: ident) { continue }
            let idLow = ident.lowercased()
            let exactId = ident == "PathTextField" || idLow.contains("pathtextfield") || idLow.contains("pathfield") || idLow.contains("gotofolder") || idLow.contains("go_to_folder")
            let writable = isAttributeSettable(f, "AXValue")
            guard writable || exactId else { continue }
            let val = str(f, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
            // 非精确 PathTextField 若已有非路径值（如文件名 'AGENTS.md'），直接剔除
            if !exactId && !val.isEmpty && !val.hasPrefix("/") && val != "~" && !val.hasPrefix("~/") {
                continue
            }
            let (t, d) = copyTitleAndDesc(f)
            let ph = str(f, "AXPlaceholderValue")
            let focused = (axBoolVal(f, "AXFocused") == true)
            let blob = "\(idLow) \(t.lowercased()) \(d.lowercased()) \(ph.lowercased())"
            let hasHint = entry.isGoToWin || exactId || blob.contains("go to") || blob.contains("goto") || blob.contains("path") || blob.contains("前往") || blob.contains("路径") || val.hasPrefix("/") || val.hasPrefix("~/") || val == "~"
            out.append((el: f, pid: entry.pid, ident: ident, val: val, focused: focused, hasPathHint: hasHint))
        }
    }
    return out
}

func findGoToFolderPathFieldAX(
    axApp: AXUIElement,
    geminiPID: pid_t,
    mainWindow: AXUIElement,
    baselineCount: Int,
    baselineHadFocusedEmpty: Bool
) -> (el: AXUIElement, pid: pid_t)? {
    let fields = collectOpenPanelCandidateFieldsAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow)
    if let exact = fields.first(where: {
        $0.ident == "PathTextField"
            || $0.ident.lowercased().contains("pathtextfield")
            || $0.ident.lowercased().contains("gotofolder")
    }) {
        return (exact.el, exact.pid)
    }
    if let hinted = fields.first(where: { $0.hasPathHint }) {
        return (hinted.el, hinted.pid)
    }
    if !baselineHadFocusedEmpty, let newlyFocused = fields.last(where: { $0.focused && $0.val.isEmpty }) {
        return (newlyFocused.el, newlyFocused.pid)
    }
    if fields.count > baselineCount, let added = fields.last(where: { $0.focused }) ?? fields.last {
        return (added.el, added.pid)
    }
    return nil
}

func findOpenPanelOKButtonAX(axApp: AXUIElement, geminiPID: pid_t, mainWindow: AXUIElement) -> (btn: AXUIElement, pid: pid_t)? {
    let okLabels: Set<String> = [
        "open", "打开",
        "choose", "选择",
        "select", "select folder",
        "选择文件夹", "選取資料夾", "選取",
        "grant access", "allow", "connect", "add",
        "授权", "允许", "关联", "添加"
    ]
    var roots: [(AXUIElement, pid_t)] = []
    if let op = findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow) {
        roots.append((op.panel, op.pid))
    }
    for svcApp in NSWorkspace.shared.runningApplications where !svcApp.isTerminated {
        let bid = (svcApp.bundleIdentifier ?? "").lowercased()
        let name = (svcApp.localizedName ?? "").lowercased()
        guard bid.contains("openandsavepanelservice")
            || name.contains("open and save panel")
            || name.contains("打开和存储面板") else { continue }
        let svcAX = AXUIElementCreateApplication(svcApp.processIdentifier)
        AXUIElementSetMessagingTimeout(svcAX, 0.6)
        if let wins = attr(svcAX, "AXWindows") as? [AXUIElement] {
            for w in wins { roots.append((w, svcApp.processIdentifier)) }
        }
    }
    for (root, pid) in roots {
        if let defObj = attr(root, "AXDefaultButton"), CFGetTypeID(defObj) == AXUIElementGetTypeID() {
            let defBtn = defObj as! AXUIElement
            let ident = str(defBtn, "AXIdentifier")
            let (t, d) = copyTitleAndDesc(defBtn)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if isElementEnabled(defBtn) && ident != "CancelButton" && (ident == "OKButton" || okLabels.contains(lbl)) {
                return (defBtn, pid)
            }
        }
        if let hit = axFindFirst(root, maxDepth: 8, maxNodes: 350, pred: { el, role, ident in
            guard role == "AXButton" && isElementEnabled(el) else { return false }
            if ident == "CancelButton" { return false }
            if ident == "OKButton" { return true }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return okLabels.contains(lbl)
        }) {
            return (hit, pid)
        }
    }
    return nil
}

func collectFolderDialogCandidatesAX(in window: AXUIElement, axApp: AXUIElement? = nil) -> [AXUIElement] {
    var dialogs: [AXUIElement] = []
    func appendUnique(_ el: AXUIElement) {
        if !dialogs.contains(where: { CFEqual($0, el) }) {
            dialogs.append(el)
        }
    }
    // 1. Standalone NSAlert / modal windows on axApp.AXWindows (Gemini 1.159.4+)
    if let appEl = axApp, let wins = attr(appEl, "AXWindows") as? [AXUIElement] {
        for w in wins where !CFEqual(w, window) {
            let (r, _, err) = copyRoleAndId(w)
            if err != .success { continue }
            let sr = str(w, "AXSubrole")
            if isModalDialogWindowRoleAX(role: r, subrole: sr) {
                appendUnique(w)
            }
        }
    }
    // 2. Direct AXSheet / AXDialog children on window
    if let kids = attr(window, "AXChildren") as? [AXUIElement] {
        for k in kids {
            let (r, _, err) = copyRoleAndId(k)
            if err != .success { continue }
            let sr = str(k, "AXSubrole")
            if isModalDialogWindowRoleAX(role: r, subrole: sr) {
                appendUnique(k)
            }
        }
    }
    // 3. Bounded subtree search excluding sidebar & transcript with generous budget
    if let sh = axFindFirst(
        window,
        maxDepth: 8,
        maxNodes: 800,
        skipLargeMessageScroll: true,
        skipSidebarOutline: true,
        pred: { el, role, _ in
            let sr = str(el, "AXSubrole")
            return isModalDialogWindowRoleAX(role: role, subrole: sr)
        }
    ) {
        appendUnique(sh)
    }
    return dialogs
}

func tryResolveFolderOrPermissionDialogAX(
    in dialogEl: AXUIElement,
    isSystemTCC: Bool = false,
    allowRejectionDismiss: Bool = false
) -> (acted: Bool, label: String?, reason: String?, rejected: String?) {
    let dialogTitle = str(dialogEl, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    let textNodes = axFindAllMatching(dialogEl, maxDepth: 7, maxNodes: 140, pred: { _, role, _ in
        role == "AXStaticText"
    })
    let bodyText = textNodes
        .map { copyStaticText($0) }
        .filter { !$0.isEmpty }
        .joined(separator: " ")

    let sheetButtons = axFindAllMatching(dialogEl, maxDepth: 8, maxNodes: 160, pred: { el, role, _ in
        role == "AXButton" && isElementEnabled(el)
    })
    guard !sheetButtons.isEmpty else {
        return (false, nil, "no_buttons", nil)
    }

    var buttonLabels: [String] = []
    var buttonHelps: [String] = []
    for btn in sheetButtons {
        let (t, d) = copyTitleAndDesc(btn)
        let label = t.isEmpty ? d : t
        buttonLabels.append(label)
        buttonHelps.append(str(btn, "AXHelp"))
    }

    let decision = evaluateFolderOrPermissionDialogAX(
        title: dialogTitle,
        body: bodyText,
        buttons: buttonLabels,
        buttonHelps: buttonHelps,
        isSystemTCC: isSystemTCC
    )

    switch decision {
    case .click(let idx, let reason):
        let chosen = sheetButtons[idx]
        let chosenLabel = buttonLabels[idx]
        let err = AXUIElementPerformAction(chosen, "AXPress" as CFString)
        if err == .success || err == .cannotComplete {
            return (true, chosenLabel, reason, nil)
        }
        return (false, chosenLabel, "press_failed:\(err.rawValue)", nil)
    case .dismiss(let idx, let reason):
        let chosen = sheetButtons[idx]
        let chosenLabel = buttonLabels[idx]
        let err = AXUIElementPerformAction(chosen, "AXPress" as CFString)
        if err == .success || err == .cannotComplete {
            return (true, chosenLabel, reason, nil)
        }
        return (false, chosenLabel, "dismiss_failed:\(err.rawValue)", nil)
    case .ignore(let reason):
        if reason.hasPrefix("blacklist_veto:") {
            return (false, nil, reason, nil)
        }
        if allowRejectionDismiss && !isSystemTCC && reason == "not_folder_permission_dialog" {
            let hasDenySibling = buttonLabels.contains { raw in
                let base = stripPermissionShortcutBadge(normalizeButtonInlineSpaces(raw)).base.lowercased()
                return exactDenyConfirmationLabelsLower.contains(base)
            }
            if !hasDenySibling,
               !bodyText.isEmpty,
               let dismissBtn = sheetButtons.first,
               axFindFirst(dialogEl, maxDepth: 6, maxNodes: 80, pred: { _, role, _ in role == "AXTextField" }) == nil {
                _ = AXUIElementPerformAction(dismissBtn, "AXPress" as CFString)
                return (true, buttonLabels.first, "reject_dismiss", "Gemini rejected folder mount: \(bodyText)")
            }
        }
        return (false, nil, reason, nil)
    }
}

func sweepSystemTCCFolderDialogAX() -> (acted: Bool, label: String?, reason: String?) {
    let tccBundleIds: Set<String> = [
        "com.apple.UserNotificationCenter",
        "com.apple.coreservices.uiagent"
    ]
    for app in NSWorkspace.shared.runningApplications {
        guard let bid = app.bundleIdentifier, tccBundleIds.contains(bid) else { continue }
        let ax = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(ax, 0.25)
        guard let wins = attr(ax, "AXWindows") as? [AXUIElement] else { continue }
        for w in wins {
            let res = tryResolveFolderOrPermissionDialogAX(in: w, isSystemTCC: true, allowRejectionDismiss: false)
            if res.acted {
                return (true, res.label, res.reason)
            }
        }
    }
    return (false, nil, nil)
}

func drainPendingFolderDialogsAX(axApp: AXUIElement, window: AXUIElement, maxPasses: Int = 3) -> Int {
    var actedCount = 0
    for _ in 0..<maxPasses {
        var didActThisPass = false
        let dialogs = collectFolderDialogCandidatesAX(in: window, axApp: axApp)
        for d in dialogs {
            let res = tryResolveFolderOrPermissionDialogAX(in: d, isSystemTCC: false, allowRejectionDismiss: false)
            if res.acted {
                actedCount += 1
                didActThisPass = true
                usleep(120_000)
            }
        }
        let tccRes = sweepSystemTCCFolderDialogAX()
        if tccRes.acted {
            actedCount += 1
            didActThisPass = true
            usleep(120_000)
        }
        if !didActThisPass {
            break
        }
    }
    return actedCount
}

func handleFolderAllowSheetAX(
    window: AXUIElement,
    axApp: AXUIElement? = nil,
    expectedBasename: String,
    minExpectedCount: Int = 0,
    alreadyAttachedBasenames: [String] = []
) -> (ok: Bool, error: String?) {
    var rejectError: String? = nil
    var expectedList = alreadyAttachedBasenames
    if !expectedBasename.isEmpty && !expectedList.contains(expectedBasename) {
        expectedList.append(expectedBasename)
    }
    func verifyChipMounted() -> Bool {
        if hasAllFilesAndFoldersChipAX(in: window) { return true }
        let st = findFolderChipCountAX(in: window, expectedBasename: expectedBasename)
        guard !st.hasFoldersZero else { return false }
        if minExpectedCount > 0 {
            let curCount = countAttachedFolderChipsAX(
                in: window,
                expectedAttachedBasenames: expectedList
            )
            if curCount >= minExpectedCount {
                return true
            }
            if minExpectedCount == 1 && st.matchesExpected {
                return true
            }
            return false
        }
        return st.matchesExpected
    }
    let attached = axWaitUntil(timeoutSec: 4.0, intervalMs: 60) {
        let dialogs = collectFolderDialogCandidatesAX(in: window, axApp: axApp)
        var actedInThisPoll = false
        for sh in dialogs {
            let res = tryResolveFolderOrPermissionDialogAX(in: sh, isSystemTCC: false, allowRejectionDismiss: true)
            if let rej = res.rejected {
                rejectError = rej
                return true
            }
            if res.acted {
                actedInThisPoll = true
                usleep(120_000)
                continue
            }
            // Fallback: legacy button matcher strictly inside sheet context (respecting blacklist)
            if res.reason == "blacklist_veto:" || (res.reason?.hasPrefix("blacklist_veto:") == true) {
                continue
            }
        }
        if !actedInThisPoll {
            let tccRes = sweepSystemTCCFolderDialogAX()
            if tccRes.acted {
                usleep(120_000)
                return false
            }
        }
        if actedInThisPoll {
            return false
        }
        return verifyChipMounted()
    }
    if let err = rejectError {
        return (false, err)
    }
    if !attached {
        if verifyChipMounted() {
            return (true, nil)
        }
        let curCount = countAttachedFolderChipsAX(in: window, expectedAttachedBasenames: expectedList)
        return (false, "folder chip '\(expectedBasename)' did not attach after selection (minExpectedCount=\(minExpectedCount), curCount=\(curCount))")
    }
    return (true, nil)
}

func completeOpenPanelFolderSelectionAX(
    app: NSRunningApplication,
    axApp: AXUIElement,
    mainWindow: AXUIElement,
    targetFolder: String,
    snapshot: inout DesktopSnapshotAX?,
    didElevateFocus: inout Bool,
    minExpectedCount: Int = 0,
    alreadyAttachedBasenames: [String] = []
) -> (ok: Bool, code: String, error: String?) {
    let geminiPID = app.processIdentifier
    var openHandle: OpenPanelHandleAX? = nil
    let panelAppeared = axWaitUntil(timeoutSec: 3.5, intervalMs: 50) {
        openHandle = findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow)
        return openHandle != nil
    }
    guard panelAppeared, let initialPanel = openHandle else {
        if axNoFocusStealEnabled && !app.isActive {
            return (false, "needs_focus", "NSOpenPanel requires foreground focus (no-focus-steal)")
        }
        return (false, "ax_failed", "NSOpenPanel did not appear after selecting Add new folder")
    }

    let preFields = collectOpenPanelCandidateFieldsAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow)
    let baselineCount = preFields.count
    let baselineFocusedEmpty = preFields.contains(where: { $0.focused && $0.val.isEmpty })

    var pathFieldHit = findGoToFolderPathFieldAX(
        axApp: axApp,
        geminiPID: geminiPID,
        mainWindow: mainWindow,
        baselineCount: baselineCount,
        baselineHadFocusedEmpty: baselineFocusedEmpty
    )

    func triggerForegroundGoToFolderShortcut() {
        guard !axNoFocusStealEnabled else { return }
        if !didElevateFocus {
            if snapshot == nil {
                snapshot = captureDesktopSnapshotAX(app: app, window: mainWindow)
            }
            prepareWindowForModalPopupAX(app: app, axApp: axApp, window: mainWindow, activateApp: true)
            didElevateFocus = true
        } else {
            if #available(macOS 14.0, *) { _ = app.activate() }
        }
        _ = axWaitUntil(timeoutSec: 0.35, intervalMs: 30) { app.isActive }
        let activePanel = findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow) ?? initialPanel
        _ = AXUIElementPerformAction(activePanel.panel, "AXRaise" as CFString)
        _ = AXUIElementSetAttributeValue(activePanel.panel, "AXMain" as CFString, kCFBooleanTrue)
        usleep(120_000)
        postKeyComboCGEvent(keyCode: 5, flags: [.maskCommand, .maskShift], targetPID: activePanel.pid, useHID: true)
    }

    // 1. 先尝试纯后台向 panelPID / geminiPID 投递 Cmd+Shift+G (keyCode 5)
    if pathFieldHit == nil {
        postKeyComboCGEvent(keyCode: 5, flags: [.maskCommand, .maskShift], targetPID: initialPanel.pid, useHID: false)
        if initialPanel.pid != geminiPID {
            postKeyComboCGEvent(keyCode: 5, flags: [.maskCommand, .maskShift], targetPID: geminiPID, useHID: false)
        }
        _ = axWaitUntil(timeoutSec: 0.55, intervalMs: 40) {
            pathFieldHit = findGoToFolderPathFieldAX(
                axApp: axApp,
                geminiPID: geminiPID,
                mainWindow: mainWindow,
                baselineCount: baselineCount,
                baselineHadFocusedEmpty: baselineFocusedEmpty
            )
            return pathFieldHit != nil
        }
    }

    // 2. 若 XPC NSRemoteOpenPanel 需前台焦点才响应 ⇧⌘G：no-focus-steal 模式下直接返回 needs_focus 延后到空闲再执行，绝不抢焦点
    if pathFieldHit == nil && !axNoFocusStealEnabled {
        triggerForegroundGoToFolderShortcut()
        _ = axWaitUntil(timeoutSec: 1.2, intervalMs: 45) {
            pathFieldHit = findGoToFolderPathFieldAX(
                axApp: axApp,
                geminiPID: geminiPID,
                mainWindow: mainWindow,
                baselineCount: baselineCount,
                baselineHadFocusedEmpty: baselineFocusedEmpty
            )
            return pathFieldHit != nil
        }
    }
    if pathFieldHit == nil && !axNoFocusStealEnabled {
        triggerForegroundGoToFolderShortcut()
        _ = axWaitUntil(timeoutSec: 1.0, intervalMs: 45) {
            pathFieldHit = findGoToFolderPathFieldAX(
                axApp: axApp,
                geminiPID: geminiPID,
                mainWindow: mainWindow,
                baselineCount: baselineCount,
                baselineHadFocusedEmpty: baselineFocusedEmpty
            )
            return pathFieldHit != nil
        }
    }

    guard var pf = pathFieldHit else {
        postKeyComboCGEvent(keyCode: 53, flags: [], targetPID: initialPanel.pid, useHID: false)
        dismissStaleDialogsAX(axApp: axApp, geminiPID: geminiPID, window: mainWindow)
        if axNoFocusStealEnabled && !app.isActive {
            return (false, "needs_focus", "NSOpenPanel requires foreground focus (no-focus-steal)")
        }
        return (false, "ax_failed", "GoToFolder PathTextField not reachable in NSOpenPanel")
    }

    func writeAndVerifyPathField(_ field: (el: AXUIElement, pid: pid_t)) -> (ok: Bool, readBack: String) {
        let role = str(field.el, "AXRole")
        guard role == "AXTextField" || role == "AXComboBox" else {
            return (false, "")
        }
        _ = AXUIElementSetAttributeValue(field.el, "AXFocused" as CFString, kCFBooleanTrue)
        let setErr = AXUIElementSetAttributeValue(field.el, "AXValue" as CFString, targetFolder as CFTypeRef)
        usleep(120_000)
        var rb = str(field.el, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if setErr == .success && isValidOpenPanelPathReadbackAX(readBack: rb, targetFolder: targetFolder) {
            return (true, rb)
        }
        guard isAttributeSettable(field.el, "AXValue") else {
            return (false, rb)
        }
        if !axNoFocusStealEnabled {
            if !didElevateFocus {
                if snapshot == nil {
                    snapshot = captureDesktopSnapshotAX(app: app, window: mainWindow)
                }
                prepareWindowForModalPopupAX(app: app, axApp: axApp, window: mainWindow, activateApp: true)
                didElevateFocus = true
            }
            _ = AXUIElementSetAttributeValue(field.el, "AXFocused" as CFString, kCFBooleanTrue)
            usleep(60_000)
            if axBoolVal(field.el, "AXFocused") == true {
                _ = AXUIElementSetAttributeValue(field.el, "AXValue" as CFString, "" as CFTypeRef)
                postKeyComboCGEvent(keyCode: 0, flags: [.maskCommand], targetPID: field.pid, useHID: true)
                usleep(40_000)
                postUnicodeTextCGEvent(targetFolder, targetPID: field.pid, useHID: true)
                usleep(130_000)
                rb = str(field.el, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
        return (isValidOpenPanelPathReadbackAX(readBack: rb, targetFolder: targetFolder), rb)
    }

    // 3. 零剪贴板写入目标路径并严格校验 AXValue 包含 '/' 或 '~' 目标前缀（绝不接受 'AGENTS.md'）
    var writeRes = writeAndVerifyPathField(pf)
    if !writeRes.ok && !axNoFocusStealEnabled {
        // GoToFolder 可能尚未真正聚焦展开，重新投递一次前台 ⇧⌘G 再重定位可写路径框
        triggerForegroundGoToFolderShortcut()
        var refreshedPf: (el: AXUIElement, pid: pid_t)? = nil
        _ = axWaitUntil(timeoutSec: 1.2, intervalMs: 45) {
            refreshedPf = findGoToFolderPathFieldAX(
                axApp: axApp,
                geminiPID: geminiPID,
                mainWindow: mainWindow,
                baselineCount: baselineCount,
                baselineHadFocusedEmpty: baselineFocusedEmpty
            )
            return refreshedPf != nil
        }
        if let rpf = refreshedPf {
            pf = rpf
            writeRes = writeAndVerifyPathField(pf)
        }
    }

    guard writeRes.ok else {
        postKeyComboCGEvent(keyCode: 53, flags: [], targetPID: initialPanel.pid, useHID: false)
        dismissStaleDialogsAX(axApp: axApp, geminiPID: geminiPID, window: mainWindow)
        if axNoFocusStealEnabled && !app.isActive {
            return (false, "needs_focus", "NSOpenPanel requires foreground focus (no-focus-steal)")
        }
        return (false, "ax_failed", "GoToFolder PathTextField readback invalid ('\(writeRes.readBack)' vs '\(targetFolder)')")
    }

    // 4. 确认前往目录（先 AXConfirm 并等待 GoToWindow 表单收起，仅未收起时才在前台补发一次 Return，避免双回车误触）
    let confirmErr = AXUIElementPerformAction(pf.el, "AXConfirm" as CFString)
    var goToDismissed = axWaitUntil(timeoutSec: 0.65, intervalMs: 45) {
        findGoToFolderPathFieldAX(
            axApp: axApp,
            geminiPID: geminiPID,
            mainWindow: mainWindow,
            baselineCount: baselineCount,
            baselineHadFocusedEmpty: baselineFocusedEmpty
        ) == nil
    }
    if !goToDismissed || confirmErr != .success {
        if let stillPf = findGoToFolderPathFieldAX(
            axApp: axApp,
            geminiPID: geminiPID,
            mainWindow: mainWindow,
            baselineCount: baselineCount,
            baselineHadFocusedEmpty: baselineFocusedEmpty
        ) {
            let curVal = str(stillPf.el, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
            if isValidOpenPanelPathReadbackAX(readBack: curVal, targetFolder: targetFolder) || curVal.hasPrefix("/") || curVal.hasPrefix("~") {
                if !axNoFocusStealEnabled && !didElevateFocus {
                    if snapshot == nil {
                        snapshot = captureDesktopSnapshotAX(app: app, window: mainWindow)
                    }
                    prepareWindowForModalPopupAX(app: app, axApp: axApp, window: mainWindow, activateApp: true)
                    didElevateFocus = true
                }
                _ = AXUIElementSetAttributeValue(stillPf.el, "AXFocused" as CFString, kCFBooleanTrue)
                usleep(50_000)
                let allowHID = shouldAllowFocusElevationAX(noFocusSteal: axNoFocusStealEnabled, requestedActivate: didElevateFocus)
                postKeyComboCGEvent(keyCode: 36, flags: [], targetPID: stillPf.pid, useHID: allowHID)
                goToDismissed = axWaitUntil(timeoutSec: 0.7, intervalMs: 45) {
                    findGoToFolderPathFieldAX(
                        axApp: axApp,
                        geminiPID: geminiPID,
                        mainWindow: mainWindow,
                        baselineCount: baselineCount,
                        baselineHadFocusedEmpty: baselineFocusedEmpty
                    ) == nil
                }
            }
        }
    }
    _ = goToDismissed

    // 5. 跨主进程与 XPC OpenAndSavePanelService 轮询点击启用的 OKButton（Select Folder / Open / Allow 等）
    var okHit: (btn: AXUIElement, pid: pid_t)? = nil
    _ = axWaitUntil(timeoutSec: 2.5, intervalMs: 60) {
        okHit = findOpenPanelOKButtonAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow)
        return okHit != nil
    }
    let allowHIDOk = shouldAllowFocusElevationAX(noFocusSteal: axNoFocusStealEnabled, requestedActivate: didElevateFocus)
    if let okBtn = okHit {
        _ = AXUIElementPerformAction(okBtn.btn, "AXPress" as CFString)
    } else {
        postKeyComboCGEvent(keyCode: 36, flags: [], targetPID: initialPanel.pid, useHID: allowHIDOk)
    }

    let closedFirst = axWaitUntil(timeoutSec: 1.0, intervalMs: 60) {
        findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow) == nil
    }
    if !closedFirst && !axNoFocusStealEnabled {
        if !didElevateFocus {
            if snapshot == nil {
                snapshot = captureDesktopSnapshotAX(app: app, window: mainWindow)
            }
            prepareWindowForModalPopupAX(app: app, axApp: axApp, window: mainWindow, activateApp: true)
            didElevateFocus = true
        }
        if let retryOk = findOpenPanelOKButtonAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow) {
            _ = AXUIElementPerformAction(retryOk.btn, "AXPress" as CFString)
        } else {
            postKeyComboCGEvent(keyCode: 36, flags: [], targetPID: initialPanel.pid, useHID: true)
        }
        _ = axWaitUntil(timeoutSec: 2.0, intervalMs: 60) {
            findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow) == nil
        }
    }

    if findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: mainWindow) != nil {
        postKeyComboCGEvent(keyCode: 53, flags: [], targetPID: initialPanel.pid, useHID: false)
        dismissStaleDialogsAX(axApp: axApp, geminiPID: geminiPID, window: mainWindow)
        if axNoFocusStealEnabled && !app.isActive {
            return (false, "needs_focus", "NSOpenPanel requires foreground focus (no-focus-steal)")
        }
        return (false, "ax_failed", "NSOpenPanel failed to confirm folder '\(targetFolder)'")
    }

    let folderBase = URL(fileURLWithPath: targetFolder).lastPathComponent
    let allowRes = handleFolderAllowSheetAX(
        window: mainWindow,
        axApp: axApp,
        expectedBasename: folderBase,
        minExpectedCount: minExpectedCount,
        alreadyAttachedBasenames: alreadyAttachedBasenames
    )
    return (allowRes.ok, allowRes.ok ? "ok" : "ax_failed", allowRes.error)
}

struct FolderMenuRowTargetAX {
    let primaryEl: AXUIElement
    let fallbackEl: AXUIElement?
    let isChecked: Bool
    let label: String
}

func performFolderMenuRowPressAX(_ target: FolderMenuRowTargetAX, targetPID: pid_t? = nil) -> AXError {
    _ = AXUIElementPerformAction(target.primaryEl, "AXScrollToVisible" as CFString)
    var candidates: [AXUIElement] = [target.primaryEl]
    if let fb = target.fallbackEl, !CFEqual(fb, target.primaryEl) {
        candidates.append(fb)
    }
    var curParent = axParentElement(target.primaryEl)
    for _ in 0..<2 {
        guard let p = curParent else { break }
        let pRole = str(p, "AXRole")
        if pRole == "AXScrollArea" || pRole == "AXMenu" || pRole == "AXPopover" || pRole == "AXWindow" || pRole == "AXApplication" {
            break
        }
        if !candidates.contains(where: { CFEqual($0, p) }) {
            candidates.append(p)
        }
        curParent = axParentElement(p)
    }

    var lastErr: AXError = .actionUnsupported
    for el in candidates {
        let pErr = AXUIElementPerformAction(el, "AXPress" as CFString)
        if pErr == .success { return .success }
        lastErr = pErr
        let acts = copyActionNamesAX(el)
        if acts.contains("AXPick") {
            let pickErr = AXUIElementPerformAction(el, "AXPick" as CFString)
            if pickErr == .success { return .success }
        }
        if acts.contains("AXConfirm") {
            let confErr = AXUIElementPerformAction(el, "AXConfirm" as CFString)
            if confErr == .success { return .success }
        }
    }
    if let pid = targetPID {
        for el in candidates {
            if let frame = copyFrame(el), frame.width > 2, frame.height > 2 {
                let pt = CGPoint(x: frame.midX, y: frame.midY)
                if let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
                   let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) {
                    down.postToPid(pid)
                    usleep(35_000)
                    up.postToPid(pid)
                    return .success
                }
            }
        }
    }
    return lastErr
}

func attachSingleFolderAX(
    app: NSRunningApplication,
    axApp: AXUIElement,
    window: AXUIElement,
    folder: String,
    authorizedFolders: Set<String>,
    snapshot: inout DesktopSnapshotAX?,
    didElevateFocus: inout Bool,
    alreadyAttachedBasenames: [String] = []
) -> (ok: Bool, code: String, error: String?) {
    // 若窗口已显示 'All files & folders' / '所有文件和文件夹' 芯片，视为已覆盖本机目录，免开 Folders 菜单
    if hasAllFilesAndFoldersChipAX(in: window) {
        return (true, "ok", nil)
    }

    let geminiPID = app.processIdentifier
    let folderCanon = resolvePreferredAuthorizedMountTargetAX(targetFolder: folder, authorizedFolders: authorizedFolders)
    let folderBase = URL(fileURLWithPath: folderCanon).lastPathComponent
    let homeCanon = canonicalizeMountPath(home)
    let homeBase = URL(fileURLWithPath: homeCanon).lastPathComponent
    let beforeChipCount = countAttachedFolderChipsAX(in: window, expectedAttachedBasenames: alreadyAttachedBasenames)
    let nextMinChipCount = beforeChipCount + 1

    if !folderBase.isEmpty && alreadyAttachedBasenames.contains(folderBase) && beforeChipCount >= 1 && !findFolderChipCountAX(in: window, expectedBasename: folderBase).hasFoldersZero {
        return (true, "ok", nil)
    }

    // 若目标单目录芯片已挂载在输入栏，直接短路返回成功
    let preChip = findFolderChipCountAX(in: window, expectedBasename: folderBase)
    if !preChip.hasFoldersZero && preChip.matchesExpected && !folderBase.isEmpty {
        // 仅当芯片明确命中该目录名（而非折叠的 '2 folders'）时免开菜单短路
        let explicitNamedChip = axFindFirst(window, maxDepth: 16, maxNodes: 1200, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, ident in
            guard !ident.hasPrefix("sidebar.") else { return false }
            if role == "AXButton" {
                let (t, d) = copyTitleAndDesc(el)
                let h = str(el, "AXHelp")
                let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
                if lbl == folderBase || lbl.hasPrefix("\(folderBase) +") { return true }
                if extractRemovedConnectedFolderTargetAX(ident: ident, title: lbl, desc: d, help: h) == folderBase { return true }
            } else if role == "AXStaticText" {
                let txt = copyStaticText(el).trimmingCharacters(in: .whitespacesAndNewlines)
                if txt == folderBase { return true }
            }
            return false
        }) != nil
        if explicitNamedChip {
            return (true, "ok", nil)
        }
    }

    func locateFolderTriggerBtn() -> (el: AXUIElement, label: String)? {
        let btns = collectWindowToolbarButtonsAX(in: window)
        var exp = alreadyAttachedBasenames
        if !folderBase.isEmpty && !exp.contains(folderBase) {
            exp.append(folderBase)
        }
        let cls = classifyComposerFolderButtonsAX(btns.map { $0.info }, homeBasename: homeBase, expectedAttachedBasenames: exp)
        if let idx = cls.chipTriggerIndex ?? cls.zeroFoldersIndex {
            return (btns[idx].el, btns[idx].info.effectiveLabel)
        }
        return nil
    }

    struct FolderMenuInspectResult {
        var menu: AXUIElement? = nil
        var searchField: AXUIElement? = nil
        var exactItem: FolderMenuRowTargetAX? = nil
        var addItem: FolderMenuRowTargetAX? = nil
        var parentCandidates: [(path: String, item: FolderMenuRowTargetAX)] = []
        var hasAnyFolderRow: Bool = false
        var directOpenPanel: Bool = false
    }

    func collectPopupFolderContainers(triggerBtn: AXUIElement? = nil) -> [AXUIElement] {
        return collectPopupContainersAX(axApp: axApp, window: window, triggerBtn: triggerBtn, maxWindowNodes: 900, maxAppNodes: 900)
    }

    func inspectSingleFolderPopupContainer(_ container: AXUIElement) -> FolderMenuInspectResult? {
        var searchFieldHit: AXUIElement? = nil
        var exactHit: FolderMenuRowTargetAX? = nil
        var addHit: FolderMenuRowTargetAX? = nil
        var parents: [(path: String, item: FolderMenuRowTargetAX)] = []
        var hasFolderSignal = false
        var sawAnyFolderRow = false
        var visited = 0
        let maxDepth = 16
        let maxNodes = 2400

        func subtreeContainsScrollOrSearch(_ node: AXUIElement, _ depth: Int) -> Bool {
            if depth > 5 { return false }
            guard let kids = attr(node, "AXChildren") as? [AXUIElement] else { return false }
            for k in kids.prefix(24) {
                let (r, kidId, err) = copyRoleAndId(k)
                if err != .success { continue }
                if r == "AXScrollArea" { return true }
                if r == "AXTextField" || r == "AXSearchField" {
                    let (kt, kd) = copyTitleAndDesc(k)
                    let kph = str(k, "AXPlaceholderValue")
                    if isFolderMenuSearchFieldAX(role: r, ident: kidId, title: kt, desc: kd, placeholder: kph) {
                        return true
                    }
                }
                if depth < 5 && (r == "AXGroup" || r == "AXMenuItem" || r == "AXUnknown" || r == "AXLayoutArea") {
                    if subtreeContainsScrollOrSearch(k, depth + 1) { return true }
                }
            }
            return false
        }

        func inspectRowSubtree(_ rowEl: AXUIElement) -> (texts: [String], hasCheckmark: Bool, innerPressable: AXUIElement?) {
            var texts: [String] = []
            var hasCheck = false
            var innerPress: AXUIElement? = nil
            var subVisited = 0

            func walkSub(_ sub: AXUIElement, _ sd: Int) {
                if sd > 5 || subVisited >= 36 { return }
                subVisited += 1
                let (sr, sid, serr) = copyRoleAndId(sub)
                if serr != .success { return }
                if sd > 0 {
                    if sr == "AXStaticText" {
                        let txt = copyStaticText(sub).trimmingCharacters(in: .whitespacesAndNewlines)
                        if !txt.isEmpty && !texts.contains(txt) {
                            texts.append(txt)
                        }
                        return
                    }
                    if sr == "AXImage" {
                        let (it, idesc) = copyTitleAndDesc(sub)
                        let iblob = "\(sid) \(it) \(idesc)".lowercased()
                        if iblob.contains("checkmark") || iblob.contains("checked") || iblob.contains("勾选") || iblob.contains("已选") {
                            hasCheck = true
                        }
                        return
                    }
                    if sr == "AXCheckBox" || sr == "AXRadioButton" || sr == "AXButton" {
                        if innerPress == nil && isElementEnabled(sub) {
                            innerPress = sub
                        }
                        if sr == "AXCheckBox" || sr == "AXRadioButton" {
                            if axBoolVal(sub, "AXValue") == true || str(sub, "AXValue") == "1" {
                                hasCheck = true
                            }
                        }
                        let (bt, bd) = copyTitleAndDesc(sub)
                        let blbl = (bt.isEmpty ? bd : bt).trimmingCharacters(in: .whitespacesAndNewlines)
                        if !blbl.isEmpty && !texts.contains(blbl) {
                            texts.append(blbl)
                        }
                    } else if innerPress == nil && isElementEnabled(sub) && axSupportsPressAction(sub) {
                        innerPress = sub
                    }
                }
                guard let skids = attr(sub, "AXChildren") as? [AXUIElement] else { return }
                for sk in skids.prefix(16) {
                    if subVisited >= 36 { break }
                    walkSub(sk, sd + 1)
                }
            }
            walkSub(rowEl, 0)
            return (texts, hasCheck, innerPress)
        }

        func hasMultipleTextBearingChildRows(_ groupEl: AXUIElement) -> Bool {
            guard let kids = attr(groupEl, "AXChildren") as? [AXUIElement], kids.count >= 2 else { return false }
            var textContainerCount = 0
            for k in kids.prefix(40) {
                let (kr, _, kerr) = copyRoleAndId(k)
                if kerr != .success || kr == "AXStaticText" || kr == "AXImage" || kr == "AXScrollBar" {
                    continue
                }
                let (kt, kd) = copyTitleAndDesc(k)
                if !kt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    || !kd.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    || !collectDescendantStaticTextsAX(k, maxDepth: 3, maxNodes: 8).isEmpty {
                    textContainerCount += 1
                    if textContainerCount >= 2 { return true }
                }
            }
            return false
        }

        func hasDirectTextOrImageLeaves(_ node: AXUIElement) -> Bool {
            guard let kids = attr(node, "AXChildren") as? [AXUIElement] else { return false }
            for k in kids.prefix(12) {
                let (kr, _, kerr) = copyRoleAndId(k)
                if kerr == .success && (kr == "AXStaticText" || kr == "AXImage") {
                    return true
                }
            }
            return false
        }

        func walkPopup(_ el: AXUIElement, _ depth: Int, parentRole: String, inScrollDoc: Bool) {
            if depth > maxDepth || visited >= maxNodes { return }
            visited += 1
            let (role, ident, err) = copyRoleAndId(el)
            if err != .success { return }
            if depth > 0 && (role == "AXApplication" || role == "AXMenuBar" || role == "AXMenuBarItem" || ident.hasPrefix("sidebar.conversation.")) {
                return
            }
            if role == "AXScrollBar" { return }

            if role == "AXTextField" || role == "AXSearchField" {
                let (t, d) = copyTitleAndDesc(el)
                let ph = str(el, "AXPlaceholderValue")
                if isFolderMenuSearchFieldAX(role: role, ident: ident, title: t, desc: d, placeholder: ph) {
                    hasFolderSignal = true
                    if searchFieldHit == nil { searchFieldHit = el }
                }
                return
            }

            let isStandardRowRole = (role == "AXMenuItem" || role == "AXButton" || role == "AXCheckBox" || role == "AXRadioButton")
            let supportsPress = isStandardRowRole || axSupportsPressAction(el)

            // 容器节点（根节点、AXScrollArea、真正在 AXScrollArea 内的 FlippedDocumentView/分组包装器，或包裹搜索框的外层容器）直接向下递归；
            // 注意：macOS AppKit 中 FlippedDocumentView 对 AX 透明时，41 条 ClosureMenuItemView 的直接父角色就是 AXScrollArea，绝不可跳过其行分类！
            let isDirectScrollDocView = (parentRole == "AXScrollArea") && shouldDescendAsScrollDocumentContainerAX(
                parentRole: parentRole,
                role: role,
                supportsPress: supportsPress,
                hasDirectTextOrImageLeaves: !supportsPress && hasDirectTextOrImageLeaves(el),
                hasMultipleChildRows: !supportsPress && hasMultipleTextBearingChildRows(el)
            )
            let nextInScrollDoc = inScrollDoc || (role == "AXScrollArea") || isDirectScrollDocView
            if depth == 0 || role == "AXScrollArea" || role == "AXMenu" || role == "AXPopover" || role == "AXWindow" || isDirectScrollDocView {
                guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
                for k in kids.prefix(300) {
                    if visited >= maxNodes { break }
                    walkPopup(k, depth + 1, parentRole: role, inScrollDoc: nextInScrollDoc)
                }
                return
            }

            if subtreeContainsScrollOrSearch(el, 1) {
                guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
                for k in kids.prefix(300) {
                    if visited >= maxNodes { break }
                    walkPopup(k, depth + 1, parentRole: role, inScrollDoc: nextInScrollDoc)
                }
                return
            }
            if !supportsPress && (role == "AXGroup" || role == "AXLayoutArea" || role == "AXUnknown" || role == "AXList" || role == "AXTable" || role == "AXOutline") {
                if hasMultipleTextBearingChildRows(el) {
                    guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
                    for k in kids.prefix(300) {
                        if visited >= maxNodes { break }
                        walkPopup(k, depth + 1, parentRole: role, inScrollDoc: nextInScrollDoc)
                    }
                    return
                }
            }

            let isCandidateRow = supportsPress || role == "AXGroup" || role == "AXRow" || role == "AXCell" || (nextInScrollDoc && role == "AXUnknown")
            guard isCandidateRow else {
                if nativeAXLeafRoles.contains(role) { return }
                guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
                for k in kids.prefix(120) {
                    if visited >= maxNodes { break }
                    walkPopup(k, depth + 1, parentRole: role, inScrollDoc: nextInScrollDoc)
                }
                return
            }

            let (t, d) = copyTitleAndDesc(el)
            var rawVal = str(el, "AXValue")
            if rawVal.isEmpty, let numVal = attr(el, "AXValue") as? NSNumber {
                rawVal = numVal.stringValue
            }
            let markChar = str(el, "AXMenuItemMarkChar")
            let selected = (axBoolVal(el, "AXSelected") == true)
            let subInfo = inspectRowSubtree(el)

            let cls = classifyFolderMenuRowAX(
                role: role,
                ident: ident,
                title: t,
                desc: d,
                rawValue: rawVal,
                childTexts: subInfo.texts,
                markChar: markChar,
                selected: selected,
                hasCheckmarkChild: subInfo.hasCheckmark,
                folderCanon: folderCanon,
                folderBase: folderBase,
                homeCanon: homeCanon,
                authorizedFolders: authorizedFolders
            )

            let primaryTarget: AXUIElement
            let fallbackTarget: AXUIElement?
            if supportsPress {
                primaryTarget = el
                fallbackTarget = subInfo.innerPressable
            } else if let inner = subInfo.innerPressable {
                primaryTarget = inner
                fallbackTarget = el
            } else {
                primaryTarget = el
                fallbackTarget = nil
            }
            let rowTarget = FolderMenuRowTargetAX(
                primaryEl: primaryTarget,
                fallbackEl: fallbackTarget,
                isChecked: cls.isChecked,
                label: cls.displayLabel
            )

            var resolvedAddTarget = rowTarget
            if cls.kind == .addNewFolder && !axSupportsPressAction(el),
               let kids = attr(el, "AXChildren") as? [AXUIElement] {
                for ck in kids.prefix(4) {
                    let kr = str(ck, "AXRole")
                    if (kr == "AXMenuItem" || kr == "AXButton") && axSupportsPressAction(ck) {
                        resolvedAddTarget = FolderMenuRowTargetAX(
                            primaryEl: ck,
                            fallbackEl: el,
                            isChecked: false,
                            label: cls.displayLabel
                        )
                        break
                    }
                }
            }

            switch cls.kind {
            case .addNewFolder:
                hasFolderSignal = true
                if addHit == nil { addHit = resolvedAddTarget }
            case .exactFolder:
                hasFolderSignal = true
                sawAnyFolderRow = true
                if exactHit == nil { exactHit = rowTarget }
            case .parentFolder(let pPath):
                hasFolderSignal = true
                sawAnyFolderRow = true
                parents.append((pPath, rowTarget))
            case .otherFolder:
                hasFolderSignal = true
                sawAnyFolderRow = true
            case .unknown:
                if !supportsPress, let kids = attr(el, "AXChildren") as? [AXUIElement], !kids.isEmpty {
                    for k in kids.prefix(40) {
                        if visited >= maxNodes { break }
                        walkPopup(k, depth + 1, parentRole: role, inScrollDoc: nextInScrollDoc)
                    }
                }
            }
        }

        walkPopup(container, 0, parentRole: "", inScrollDoc: false)
        guard hasFolderSignal else { return nil }
        return FolderMenuInspectResult(
            menu: container,
            searchField: searchFieldHit,
            exactItem: exactHit,
            addItem: addHit,
            parentCandidates: parents,
            hasAnyFolderRow: sawAnyFolderRow,
            directOpenPanel: false
        )
    }

    var activeTriggerBtn: AXUIElement? = nil
    var lastTriggerMissing = false
    var lastTriggerLabel = ""
    var lastContainerCount = 0

    func inspectOpenFolderMenu() -> FolderMenuInspectResult? {
        if findOpenPanelAX(axApp: axApp, geminiPID: geminiPID, mainWindow: window) != nil {
            return FolderMenuInspectResult(directOpenPanel: true)
        }
        let fastContainers = collectFastPopupContainersAX(axApp: axApp, window: window, triggerBtn: activeTriggerBtn)
        var inspectedCount = fastContainers.count
        for container in fastContainers {
            if let res = inspectSingleFolderPopupContainer(container) {
                lastContainerCount = inspectedCount
                return res
            }
        }
        // 若快速容器仅为占位空弹窗（如 layer=101 壳窗但实际 NSMenu 挂在 window 内），补跑有界深扫兜底
        let deepContainers = collectDeepPopupContainersAX(axApp: axApp, window: window, maxWindowNodes: 900, maxAppNodes: 900)
        for container in deepContainers where !fastContainers.contains(where: { CFEqual($0, container) }) {
            inspectedCount += 1
            if let res = inspectSingleFolderPopupContainer(container) {
                lastContainerCount = inspectedCount
                return res
            }
        }
        lastContainerCount = inspectedCount
        return nil
    }

    func openFolderMenu(activateFirst: Bool) -> (inspected: FolderMenuInspectResult?, sem: DispatchSemaphore?) {
        let effActivate = shouldAllowFocusElevationAX(noFocusSteal: axNoFocusStealEnabled, requestedActivate: activateFirst)
        if effActivate {
            if snapshot == nil {
                snapshot = captureDesktopSnapshotAX(app: app, window: window)
            }
            prepareWindowForModalPopupAX(app: app, axApp: axApp, window: window, activateApp: true)
            didElevateFocus = true
        } else if app.isHidden || axBoolVal(window, "AXMinimized") == true {
            if snapshot == nil {
                snapshot = captureDesktopSnapshotAX(app: app, window: window)
            }
            prepareWindowForModalPopupAX(app: app, axApp: axApp, window: window, activateApp: false)
            didElevateFocus = true
        }
        guard let triggerHit = locateFolderTriggerBtn() else {
            lastTriggerMissing = true
            return (nil, nil)
        }
        lastTriggerMissing = false
        let fBtn = triggerHit.el
        activeTriggerBtn = fBtn
        lastTriggerLabel = triggerHit.label
        let sem = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInteractive).async {
            AXUIElementSetMessagingTimeout(fBtn, 4.0)
            let err = AXUIElementPerformAction(fBtn, "AXPress" as CFString)
            if err != .success {
                _ = AXUIElementPerformAction(fBtn, "AXShowMenu" as CFString)
            }
            sem.signal()
        }
        var res: FolderMenuInspectResult? = nil
        var sawPopupAt: Date? = nil
        let waitSec = effActivate ? 2.0 : 1.0
        _ = axWaitUntil(timeoutSec: waitSec, intervalMs: 25) {
            res = inspectOpenFolderMenu()
            guard let cur = res else { return false }
            if cur.directOpenPanel || cur.exactItem != nil || cur.hasAnyFolderRow {
                return true
            }
            if sawPopupAt == nil {
                sawPopupAt = Date()
                return false
            }
            // 菜单壳已出现但目录滚动区尚在异步加载书签行时，短等最多 0.35s 避免过早误判 exactItem == nil
            return Date().timeIntervalSince(sawPopupAt!) >= 0.35
        }
        if res == nil && !effActivate {
            DispatchQueue.global(qos: .userInteractive).async {
                AXUIElementSetMessagingTimeout(fBtn, 4.0)
                _ = AXUIElementPerformAction(fBtn, "AXShowMenu" as CFString)
            }
            sawPopupAt = nil
            _ = axWaitUntil(timeoutSec: 1.0, intervalMs: 25) {
                res = inspectOpenFolderMenu()
                guard let cur = res else { return false }
                if cur.directOpenPanel || cur.exactItem != nil || cur.hasAnyFolderRow {
                    return true
                }
                if sawPopupAt == nil {
                    sawPopupAt = Date()
                    return false
                }
                return Date().timeIntervalSince(sawPopupAt!) >= 0.35
            }
        }
        return (res, sem)
    }

    // 第一阶段：纯后台弹出 Folders 菜单；仅在允许抢焦点时才升级激活窗口重试，否则直接返回 needs_focus
    var attempt = openFolderMenu(activateFirst: false)
    if attempt.inspected == nil && !axNoFocusStealEnabled {
        cancelAllMenus(in: [window, axApp])
        if let s = attempt.sem { _ = s.wait(timeout: .now() + 0.4) }
        attempt = openFolderMenu(activateFirst: true)
    }

    guard var inspected = attempt.inspected else {
        cancelAllMenus(in: [window, axApp])
        if let s = attempt.sem { _ = s.wait(timeout: .now() + 0.5) }
        if lastTriggerMissing {
            return (false, "menu_not_found", "folder trigger button not found for '\(folderCanon)'")
        }
        if axNoFocusStealEnabled && !app.isActive {
            return (false, "needs_focus", "Folders menu requires focus in background (no-focus-steal)")
        }
        return (false, "menu_not_found", "failed to open populated Folders AXMenu for '\(folderCanon)' (trigger='\(lastTriggerLabel)', containers=\(lastContainerCount))")
    }

    // 路径 A：点击 Folders 按钮直接弹出了 NSOpenPanel（无历史连接目录场景）
    if inspected.directOpenPanel {
        if let s = attempt.sem { _ = s.wait(timeout: .now() + 0.5) }
        let opRes = completeOpenPanelFolderSelectionAX(
            app: app,
            axApp: axApp,
            mainWindow: window,
            targetFolder: folderCanon,
            snapshot: &snapshot,
            didElevateFocus: &didElevateFocus,
            minExpectedCount: nextMinChipCount,
            alreadyAttachedBasenames: alreadyAttachedBasenames
        )
        return (opRes.ok, opRes.code, opRes.error)
    }

    // 路径 A2：ConnectedFolderNSMenu 列表较长首次可见行未命中 exactItem 时，利用内置 TransparentSearchTextField ('Search folders' / '搜索文件夹') 过滤秒选
    func tryFilterMenuWithSearch(_ query: String, initialField: AXUIElement) -> FolderMenuInspectResult? {
        var sf = initialField
        _ = AXUIElementSetAttributeValue(sf, "AXFocused" as CFString, kCFBooleanTrue)
        let sfErr = AXUIElementSetAttributeValue(sf, "AXValue" as CFString, query as CFTypeRef)
        usleep(100_000)
        var sfReadBack = str(sf, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if (sfErr != .success || sfReadBack.isEmpty) && !didElevateFocus && !axNoFocusStealEnabled {
            if snapshot == nil {
                snapshot = captureDesktopSnapshotAX(app: app, window: window)
            }
            prepareWindowForModalPopupAX(app: app, axApp: axApp, window: window, activateApp: true)
            didElevateFocus = true
            if let curMenu = inspectOpenFolderMenu() {
                if curMenu.exactItem != nil {
                    return curMenu
                }
                if let refreshed = curMenu.searchField {
                    sf = refreshed
                }
            } else {
                // 激活窗口若导致 NSMenu 自动收起，立即重开并复用新的 searchField
                cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
                let reopened = openFolderMenu(activateFirst: true)
                if let s = reopened.sem { _ = s.wait(timeout: .now() + 0.5) }
                if let rInsp = reopened.inspected {
                    if rInsp.exactItem != nil {
                        return rInsp
                    }
                    if let rSf = rInsp.searchField {
                        sf = rSf
                    }
                }
            }
            _ = AXUIElementSetAttributeValue(sf, "AXFocused" as CFString, kCFBooleanTrue)
            _ = AXUIElementSetAttributeValue(sf, "AXValue" as CFString, query as CFTypeRef)
            usleep(80_000)
            sfReadBack = str(sf, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if (sfErr != .success || sfReadBack.isEmpty) && !axNoFocusStealEnabled && didElevateFocus && axBoolVal(sf, "AXFocused") == true {
            postKeyComboCGEvent(keyCode: 0, flags: [.maskCommand], targetPID: geminiPID, useHID: true)
            usleep(30_000)
            postUnicodeTextCGEvent(query, targetPID: geminiPID, useHID: true)
            usleep(100_000)
        }
        var filteredRes: FolderMenuInspectResult? = nil
        _ = axWaitUntil(timeoutSec: 0.65, intervalMs: 40) {
            if let cur = inspectOpenFolderMenu() {
                filteredRes = cur
                return cur.exactItem != nil
            }
            return false
        }
        return filteredRes
    }

    func applySearchFilterIfNeeded(_ baseInspected: FolderMenuInspectResult) -> FolderMenuInspectResult {
        var cur = baseInspected
        let hasSafeParent = cur.parentCandidates.contains {
            isSafeAuthorizedParentCoverageAX(parentPath: $0.path, targetFolder: folderCanon, authorizedFolders: authorizedFolders)
        }
        if cur.exactItem == nil, !hasSafeParent, let sf = cur.searchField, !folderBase.isEmpty {
            var matchedSearchRes: FolderMenuInspectResult? = tryFilterMenuWithSearch(folderBase, initialField: sf)
            if (matchedSearchRes?.exactItem == nil) && !homeCanon.isEmpty && folderCanon == homeCanon {
                let activeSf = matchedSearchRes?.searchField ?? inspectOpenFolderMenu()?.searchField ?? sf
                matchedSearchRes = tryFilterMenuWithSearch("~", initialField: activeSf) ?? matchedSearchRes
            }
            if let fRes = matchedSearchRes {
                if fRes.exactItem != nil {
                    cur = fRes
                } else {
                    // 未搜索到目标目录：恢复搜索框以便正常点击底部 'Add new folder…'
                    if fRes.addItem != nil {
                        cur.addItem = fRes.addItem
                    } else {
                        let restoreSf = fRes.searchField ?? inspectOpenFolderMenu()?.searchField ?? sf
                        _ = AXUIElementSetAttributeValue(restoreSf, "AXValue" as CFString, "" as CFTypeRef)
                        usleep(80_000)
                        if let restored = inspectOpenFolderMenu() {
                            cur = restored
                        }
                    }
                }
            }
        }
        return cur
    }

    func tryResolveFromInspected(_ cur: FolderMenuInspectResult, attemptSem: DispatchSemaphore?) -> (ok: Bool, code: String, error: String?)? {
        // 路径 B：ConnectedFolderNSMenu / 最近菜单中直接命中目标目录（已勾选态免重按直接关菜单校验，未勾选 AXPress/坐标 秒选）
        if let exact = cur.exactItem {
            if exact.isChecked {
                cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
                if let s = attemptSem { _ = s.wait(timeout: .now() + 0.6) }
                usleep(100_000)
                let stChecked = findFolderChipCountAX(in: window, expectedBasename: folderBase)
                if !stChecked.hasFoldersZero && stChecked.matchesExpected {
                    return (true, "ok", nil)
                }
                // 若仅是悬停高亮而非真正勾选挂载，重开菜单执行真实点击
                let reopen = openFolderMenu(activateFirst: didElevateFocus)
                if let rInspected = reopen.inspected, let rExact = rInspected.exactItem {
                    let rErr = performFolderMenuRowPressAX(rExact, targetPID: geminiPID)
                    if let rs = reopen.sem { _ = rs.wait(timeout: .now() + 0.8) }
                    cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
                    if rErr == .success || rErr == .cannotComplete {
                        let allowRes = handleFolderAllowSheetAX(window: window, axApp: axApp, expectedBasename: folderBase, minExpectedCount: max(1, beforeChipCount), alreadyAttachedBasenames: alreadyAttachedBasenames)
                        if allowRes.ok { return (true, "ok", nil) }
                    }
                }
            } else {
                let pressErr = performFolderMenuRowPressAX(exact, targetPID: geminiPID)
                if let s = attemptSem { _ = s.wait(timeout: .now() + 0.8) }
                cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
                guard pressErr == .success || pressErr == .cannotComplete else {
                    return (false, "ax_failed", "AXPress on folder menu item '\(exact.label)' failed (\(pressErr.rawValue))")
                }
                let allowRes = handleFolderAllowSheetAX(window: window, axApp: axApp, expectedBasename: folderBase, minExpectedCount: nextMinChipCount, alreadyAttachedBasenames: alreadyAttachedBasenames)
                return (allowRes.ok, allowRes.ok ? "ok" : "ax_failed", allowRes.error)
            }
        }

        // 路径 B2：若菜单中无精确子目录项，但已有已授权且非宽泛系统根的覆盖父目录（如 /opt/homebrew），直接点选父目录免进 NSOpenPanel
        if let safeParent = cur.parentCandidates
            .filter({ isSafeAuthorizedParentCoverageAX(parentPath: $0.path, targetFolder: folderCanon, authorizedFolders: authorizedFolders) })
            .max(by: { $0.path.count < $1.path.count }) {
            let pBase = URL(fileURLWithPath: safeParent.path).lastPathComponent
            if safeParent.item.isChecked {
                cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
                if let s = attemptSem { _ = s.wait(timeout: .now() + 0.6) }
                usleep(100_000)
                let stParent = findFolderChipCountAX(in: window, expectedBasename: pBase)
                if !stParent.hasFoldersZero && stParent.matchesExpected {
                    return (true, "ok", nil)
                }
            }
            let spErr = performFolderMenuRowPressAX(safeParent.item, targetPID: geminiPID)
            if let s = attemptSem { _ = s.wait(timeout: .now() + 0.8) }
            cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
            if spErr == .success || spErr == .cannotComplete {
                let allowRes = handleFolderAllowSheetAX(window: window, axApp: axApp, expectedBasename: pBase, minExpectedCount: nextMinChipCount, alreadyAttachedBasenames: alreadyAttachedBasenames)
                if allowRes.ok {
                    return (true, "ok", nil)
                }
            }
        }

        // 路径 C：不在最近菜单中 → 点击「添加新文件夹 / Add new folder…」由 Swift 原生完成 NSOpenPanel 挂载
        let bestParentPath = cur.parentCandidates.max(by: { $0.path.count < $1.path.count })?.path
        if let addItem = cur.addItem {
            let addErr = performFolderMenuRowPressAX(addItem, targetPID: geminiPID)
            if let s = attemptSem { _ = s.wait(timeout: .now() + 0.8) }
            if addErr == .success || addErr == .cannotComplete {
                let opRes = completeOpenPanelFolderSelectionAX(
                    app: app,
                    axApp: axApp,
                    mainWindow: window,
                    targetFolder: folderCanon,
                    snapshot: &snapshot,
                    didElevateFocus: &didElevateFocus,
                    minExpectedCount: nextMinChipCount,
                    alreadyAttachedBasenames: alreadyAttachedBasenames
                )
                if opRes.ok {
                    return (true, "ok", nil)
                }
                // 若 NSOpenPanel 异常失败但菜单中已有覆盖该子目录的已授权父目录，自动降级挂载该父目录兜底
                if let parentPath = bestParentPath, parentPath != folderCanon {
                    let parentAttempt = attachSingleFolderAX(
                        app: app,
                        axApp: axApp,
                        window: window,
                        folder: parentPath,
                        authorizedFolders: authorizedFolders,
                        snapshot: &snapshot,
                        didElevateFocus: &didElevateFocus,
                        alreadyAttachedBasenames: alreadyAttachedBasenames
                    )
                    if parentAttempt.ok {
                        return (true, "ok", nil)
                    }
                }
                return (false, opRes.code, opRes.error ?? "NSOpenPanel folder mount failed for '\(folderCanon)'")
            }
        }

        // 路径 D：无添加项但菜单中存在覆盖目标路径的已授权父目录，直接点选最长前缀父目录
        if let bestParent = cur.parentCandidates.max(by: { $0.path.count < $1.path.count }) {
            let pBase = URL(fileURLWithPath: bestParent.path).lastPathComponent
            if bestParent.item.isChecked {
                cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
                if let s = attemptSem { _ = s.wait(timeout: .now() + 0.6) }
                usleep(100_000)
                let stParent = findFolderChipCountAX(in: window, expectedBasename: pBase)
                if !stParent.hasFoldersZero && stParent.matchesExpected {
                    return (true, "ok", nil)
                }
            }
            let pErr = performFolderMenuRowPressAX(bestParent.item, targetPID: geminiPID)
            if let s = attemptSem { _ = s.wait(timeout: .now() + 0.8) }
            cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
            if pErr == .success || pErr == .cannotComplete {
                let allowRes = handleFolderAllowSheetAX(window: window, axApp: axApp, expectedBasename: pBase, minExpectedCount: nextMinChipCount, alreadyAttachedBasenames: alreadyAttachedBasenames)
                return (allowRes.ok, allowRes.ok ? "ok" : "ax_failed", allowRes.error)
            }
        }

        return nil
    }

    inspected = applySearchFilterIfNeeded(inspected)
    if let resolved = tryResolveFromInspected(inspected, attemptSem: attempt.sem) {
        return resolved
    }

    if inspected.exactItem == nil && inspected.addItem == nil && !didElevateFocus && !axNoFocusStealEnabled {
        cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
        if let s = attempt.sem { _ = s.wait(timeout: .now() + 0.5) }
        let reopened = openFolderMenu(activateFirst: true)
        if let rInsp = reopened.inspected {
            if rInsp.directOpenPanel {
                if let s = reopened.sem { _ = s.wait(timeout: .now() + 0.5) }
                let opRes = completeOpenPanelFolderSelectionAX(
                    app: app,
                    axApp: axApp,
                    mainWindow: window,
                    targetFolder: folderCanon,
                    snapshot: &snapshot,
                    didElevateFocus: &didElevateFocus,
                    minExpectedCount: nextMinChipCount,
                    alreadyAttachedBasenames: alreadyAttachedBasenames
                )
                return (opRes.ok, opRes.code, opRes.error)
            }
            let filteredReopen = applySearchFilterIfNeeded(rInsp)
            inspected = filteredReopen
            if let resolved = tryResolveFromInspected(filteredReopen, attemptSem: reopened.sem) {
                return resolved
            }
        }
    }

    cancelAllMenus(in: [window, axApp], targetPID: geminiPID)
    if let s = attempt.sem { _ = s.wait(timeout: .now() + 0.5) }
    if axNoFocusStealEnabled && !app.isActive && inspected.exactItem == nil {
        return (false, "needs_focus", "Folders menu resolution requires focus (no-focus-steal; hasSearch=\(inspected.searchField != nil ? 1 : 0))")
    }
    return (false, "ax_failed", "folder '\(folderCanon)' missing in Folders menu and Add new folder item unavailable (hasSearch=\(inspected.searchField != nil ? 1 : 0), hasRows=\(inspected.hasAnyFolderRow ? 1 : 0), parents=\(inspected.parentCandidates.count), containers=\(lastContainerCount))")
}

// ---- 原生 AX 模型选择器切换（Gemini 1.156.8+ ModelSelectorView / ModelSelectorPopoverContent） ----

enum GeminiModelKindAX: String, CaseIterable {
    case neon = "neon"
    case carbon = "carbon"
    case helium = "helium"
    case hydrogen = "hydrogen"
    case auto = "auto"

    var canonicalEnglishTitle: String {
        switch self {
        case .neon: return "Neon"
        case .carbon: return "Carbon"
        case .helium: return "Helium"
        case .hydrogen: return "Hydrogen"
        case .auto: return "Auto"
        }
    }
}

func parseRequestedGeminiModelAX(_ raw: String?) -> GeminiModelKindAX? {
    guard let raw = raw else { return nil }
    let trimmed = raw
        .trimmingCharacters(in: .whitespacesAndNewlines)
        .trimmingCharacters(in: CharacterSet(charactersIn: "\"\u{201C}\u{201D}'\u{2018}\u{2019}"))
        .lowercased()
    if trimmed.isEmpty { return nil }
    switch trimmed {
    case "neon":
        return .neon
    case "carbon":
        return .carbon
    case "helium":
        return .helium
    case "hydrogen":
        return .hydrogen
    case "auto", "自动", "自動", "auto mode", "自动模式", "自動模式":
        return .auto
    default:
        return nil
    }
}

func textIndicatesModelQuotaReachedAX(_ text: String) -> Bool {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty { return false }
    let lower = trimmed.lowercased()
    if lower.contains("usage limit reached")
        || lower.contains("limit reached")
        || lower.contains("reached your usage limit")
        || lower.contains("reached your current usage limit")
        || lower.contains("get more usage")
        || lower.contains("upgrade to unlock") {
        return true
    }
    return trimmed.contains("已达到用量限额")
        || trimmed.contains("已达到上限")
        || trimmed.contains("已達到用量限額")
        || trimmed.contains("已達到上限")
        || trimmed.contains("已达用量限制")
        || trimmed.contains("已達用量限制")
        || trimmed.contains("用量已达上限")
        || trimmed.contains("达到使用上限")
        || trimmed.contains("提高用量限额")
        || trimmed.contains("提高用量上限")
        || trimmed.contains("升级即可解锁")
        || trimmed.contains("升級可解鎖")
}

private func isModelWordBoundaryTailAX(_ tail: Substring) -> Bool {
    guard let first = tail.first else { return true }
    if first.isASCII && first.isLetter {
        return false
    }
    return true
}

func extractLeadingGeminiModelTokenAX(_ raw: String) -> GeminiModelKindAX? {
    let cleaned = raw
        .trimmingCharacters(in: .whitespacesAndNewlines)
        .trimmingCharacters(in: CharacterSet(charactersIn: "\"\u{201C}\u{201D}'\u{2018}\u{2019}•·"))
        .trimmingCharacters(in: .whitespacesAndNewlines)
    if cleaned.isEmpty { return nil }
    let lower = cleaned.lowercased()
    for candidate in [GeminiModelKindAX.neon, .carbon, .helium, .hydrogen] {
        let key = candidate.rawValue
        if lower.hasPrefix(key) {
            let tail = lower.dropFirst(key.count)
            if isModelWordBoundaryTailAX(tail) {
                return candidate
            }
        }
    }
    if lower.hasPrefix("auto") {
        let tail = lower.dropFirst(4)
        if isModelWordBoundaryTailAX(tail) {
            return .auto
        }
    }
    if cleaned.hasPrefix("自动") || cleaned.hasPrefix("自動") {
        return .auto
    }
    return nil
}

func isNextModelMenuItemTitleAX(_ label: String) -> Bool {
    let trimmed = label.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return false }
    let lower = trimmed.lowercased()
    return lower == "next model" || trimmed == "下一个模型" || trimmed == "下一個模型"
}

func isModelSelectorToolbarButtonAX(
    role: String,
    ident: String,
    title: String,
    desc: String,
    help: String = "",
    childTexts: [String] = []
) -> Bool {
    guard role == "AXButton" || role == "AXPopUpButton" || role == "AXMenuButton" else {
        return false
    }
    if ident.hasPrefix("sidebar.") { return false }
    if ident == "tab_stop_model_selector" {
        return true
    }
    let idLower = ident.lowercased()
    if idLower.contains("model_selector") || idLower.contains("modelselector") {
        return true
    }
    let candidates = [title, desc, help, childTexts.joined(separator: " ")]
    for cand in candidates {
        let t = cand.trimmingCharacters(in: .whitespacesAndNewlines)
        if t.isEmpty || t.count > 120 { continue }
        let lower = t.lowercased()
        if lower.contains("choose model") || t.contains("选择模型") || t.contains("選擇模型") {
            return true
        }
    }
    return false
}

func parseActiveModelFromSelectorLabelAX(_ rawLabel: String) -> GeminiModelKindAX? {
    var s = rawLabel.trimmingCharacters(in: .whitespacesAndNewlines)
    if s.isEmpty { return nil }
    // Strip MODEL_SELECTOR_CHOOSE_MODEL suffix: '%@, Choose model' / '%@，选择模型' / '%@，選擇模型'
    if let rg = s.range(of: #"(?:[,，\s]+)?(?:choose\s+model|选择模型|選擇模型)\s*$"#, options: [.regularExpression, .caseInsensitive]) {
        s = String(s[..<rg.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
    }
    if let direct = extractLeadingGeminiModelTokenAX(s) {
        return direct
    }
    for part in s.components(separatedBy: CharacterSet(charactersIn: "\n,，|")) {
        if let hit = extractLeadingGeminiModelTokenAX(part) {
            return hit
        }
    }
    return nil
}

enum ModelPopoverNodeKindAX: Equatable {
    case none
    case listViewSwitch
    case listRow
    case periodicTile
    case switchAction
    case alreadyActive
}

struct ModelPopoverNodeClassificationAX: Equatable {
    let kind: ModelPopoverNodeKindAX
    let matchedModel: GeminiModelKindAX?
    let isQuotaLimited: Bool
}

private func isDecorativeElementBadgeTokenAX(_ token: String) -> Bool {
    let t = token.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if t.isEmpty { return true }
    if Int(t) != nil && t.count <= 3 { return true }
    return t == "h" || t == "he" || t == "c" || t == "ne" || t == "✓" || t == "✔"
}

private func parsePeriodicTableTileModelAX(_ text: String) -> GeminiModelKindAX? {
    let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if t.isEmpty { return nil }
    let lower = t.lowercased()
    let hasPeriodicSignal = (lower.contains("atomic number") && lower.contains("gemini model"))
        || ((t.contains("原子序数") || t.contains("原子序數")) && (lower.contains("gemini") && (t.contains("模型") || lower.contains("model"))))
    guard hasPeriodicSignal else { return nil }
    return extractLeadingGeminiModelTokenAX(t)
}

private func parsePeriodicTableActionButtonAX(_ text: String) -> (model: GeminiModelKindAX, isAlreadyActive: Bool)? {
    let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if t.isEmpty || t.count > 80 { return nil }
    let lower = t.lowercased()

    // Auto mode special labels: 'Switch to Auto mode' / '切换到自动模式' / 'Auto mode active' / '已启用自动模式'
    if lower == "switch to auto mode"
        || lower == "switch to auto"
        || lower == "use auto mode"
        || lower == "use auto"
        || t == "切换到自动模式"
        || t == "切換到自動模式"
        || t == "使用自动模式"
        || t == "使用“自动”"
        || t == "使用自动" {
        return (.auto, false)
    }
    if lower == "auto mode active"
        || lower == "using auto mode"
        || lower == "using auto"
        || t == "已启用自动模式"
        || t == "已啟用自動模式"
        || t == "正在使用自动模式"
        || t == "正在使用“自动”" {
        return (.auto, true)
    }

    let quoteChars = CharacterSet(charactersIn: "\"\u{201C}\u{201D}'\u{2018}\u{2019} •·-:「」")
    for prefix in ["switch to ", "use ", "try the latest • ", "try the latest, ", "try the latest - ", "try the latest "] {
        if lower.hasPrefix(prefix) {
            let rest = String(t.dropFirst(prefix.count)).trimmingCharacters(in: quoteChars)
            if let m = parseRequestedGeminiModelAX(rest) {
                return (m, false)
            }
        }
    }
    if lower.hasPrefix("using ") {
        let rest = String(t.dropFirst("using ".count)).trimmingCharacters(in: quoteChars)
        if let m = parseRequestedGeminiModelAX(rest) {
            return (m, true)
        }
    }
    for zhPrefix in ["切换到", "切換到", "切換至", "使用", "试用最新", "试着用最新", "体验最新版", "体验最新", "試試最新模型", "體驗最新"] {
        if t.hasPrefix(zhPrefix) {
            let rest = String(t.dropFirst(zhPrefix.count)).trimmingCharacters(in: quoteChars)
            if let m = parseRequestedGeminiModelAX(rest) {
                return (m, false)
            }
        }
    }
    for zhActivePrefix in ["正在使用", "已启用", "已啟用"] {
        if t.hasPrefix(zhActivePrefix) {
            let rest = String(t.dropFirst(zhActivePrefix.count)).trimmingCharacters(in: quoteChars)
            if let m = parseRequestedGeminiModelAX(rest) {
                return (m, true)
            }
        }
    }
    return nil
}

private func isExactOrHeaderModelSegmentAX(_ segment: String) -> GeminiModelKindAX? {
    let t = segment
        .trimmingCharacters(in: .whitespacesAndNewlines)
        .trimmingCharacters(in: CharacterSet(charactersIn: "\"\u{201C}\u{201D}'\u{2018}\u{2019}"))
    if t.isEmpty || isDecorativeElementBadgeTokenAX(t) { return nil }
    let lower = t.lowercased()
    if lower.contains("choose model") || t.contains("选择模型") || t.contains("選擇模型") {
        return nil
    }
    if let direct = parseRequestedGeminiModelAX(t) {
        return direct
    }
    // Match 'Neon, ...' / 'Neon — ...' / 'Carbon (Pro)' / '自动 - ...'
    // Avoid matching mid-sentence prose descriptions over 64 chars unless separated by comma/newline
    let firstLine = t.components(separatedBy: CharacterSet.newlines).first?.trimmingCharacters(in: .whitespacesAndNewlines) ?? t
    let headClause = firstLine.components(separatedBy: CharacterSet(charactersIn: ",，—–-·:：")).first?.trimmingCharacters(in: .whitespacesAndNewlines) ?? firstLine
    if let exactHead = parseRequestedGeminiModelAX(headClause) {
        return exactHead
    }
    if headClause.count <= 28, let tok = extractLeadingGeminiModelTokenAX(headClause) {
        return tok
    }
    return nil
}

func classifyModelPopoverNodeAX(
    role: String,
    ident: String,
    title: String,
    desc: String,
    help: String = "",
    rawValue: String = "",
    enabled: Bool = true,
    childTexts: [String] = [],
    targetModel: GeminiModelKindAX
) -> ModelPopoverNodeClassificationAX {
    if role == "AXApplication" || role == "AXMenuBar" || role == "AXMenuBarItem" || role == "AXScrollBar" || ident.hasPrefix("sidebar.") {
        return ModelPopoverNodeClassificationAX(kind: .none, matchedModel: nil, isQuotaLimited: false)
    }
    // Exclude toolbar trigger button itself
    if isModelSelectorToolbarButtonAX(role: role, ident: ident, title: title, desc: desc, help: help, childTexts: []) {
        return ModelPopoverNodeClassificationAX(kind: .none, matchedModel: nil, isQuotaLimited: false)
    }

    var allSegments: [String] = []
    for raw in [title, desc, help, rawValue] + childTexts {
        for line in raw.components(separatedBy: CharacterSet.newlines) {
            let s = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if !s.isEmpty && !allSegments.contains(s) {
                allSegments.append(s)
            }
        }
    }
    let fullBlob = ([ident] + allSegments).joined(separator: " ")
    let hasQuotaSignal = textIndicatesModelQuotaReachedAX(fullBlob)

    // 1. Periodic Table -> List View toggle button ('List view' / '列表视图' / 'Switch back to standard model list' / PERIODIC_TABLE_COMPACT_LIST_VIEW)
    let idLower = ident.lowercased()
    if idLower.contains("periodic_table_compact_list_view") || idLower.contains("compact_list_view") {
        return ModelPopoverNodeClassificationAX(kind: .listViewSwitch, matchedModel: nil, isQuotaLimited: false)
    }
    let hasModelSegment = allSegments.contains { isExactOrHeaderModelSegmentAX($0) != nil }
    for seg in allSegments {
        let low = seg.lowercased()
        if low == "list view"
            || seg == "列表视图"
            || seg == "清單檢視"
            || low.contains("standard model list")
            || seg.contains("标准模型列表")
            || seg.contains("標準模型清單") {
            if allSegments.count <= 6 && !hasModelSegment {
                return ModelPopoverNodeClassificationAX(kind: .listViewSwitch, matchedModel: nil, isQuotaLimited: false)
            }
        }
    }

    // 2. Periodic Table explicit action buttons ('Switch to %@' / '切换到 %@' / 'Use %@' / 'Using %@' / 'Auto mode active')
    for seg in allSegments {
        if let act = parsePeriodicTableActionButtonAX(seg) {
            guard act.model == targetModel else {
                return ModelPopoverNodeClassificationAX(kind: .none, matchedModel: act.model, isQuotaLimited: false)
            }
            if act.isAlreadyActive {
                return ModelPopoverNodeClassificationAX(kind: .alreadyActive, matchedModel: act.model, isQuotaLimited: false)
            }
            let quotaLimited = hasQuotaSignal || !enabled
            return ModelPopoverNodeClassificationAX(kind: .switchAction, matchedModel: act.model, isQuotaLimited: quotaLimited)
        }
    }

    // 3. Periodic Table element tile ('%1$@, atomic number %2$d, Gemini model' / '%1$@，原子序数 %2$d，Gemini 模型')
    for seg in [title, desc, allSegments.joined(separator: ", ")] + allSegments {
        if let tileModel = parsePeriodicTableTileModelAX(seg) {
            guard tileModel == targetModel else {
                return ModelPopoverNodeClassificationAX(kind: .none, matchedModel: tileModel, isQuotaLimited: false)
            }
            let quotaLimited = hasQuotaSignal || !enabled
            return ModelPopoverNodeClassificationAX(kind: .periodicTile, matchedModel: tileModel, isQuotaLimited: quotaLimited)
        }
    }

    // 4. Standard List View row (ServerModelRow / ModelPickerRowButtonStyle)
    // Reject outer multi-model container groups that aggregate >= 2 distinct models!
    var detectedModels: Set<GeminiModelKindAX> = []
    var firstPrimaryModel: GeminiModelKindAX? = nil
    for seg in allSegments {
        if isDecorativeElementBadgeTokenAX(seg) { continue }
        if let m = isExactOrHeaderModelSegmentAX(seg) {
            detectedModels.insert(m)
            if firstPrimaryModel == nil {
                firstPrimaryModel = m
            }
        }
    }
    if detectedModels.count >= 2 {
        return ModelPopoverNodeClassificationAX(kind: .none, matchedModel: nil, isQuotaLimited: false)
    }
    guard let rowModel = firstPrimaryModel, rowModel == targetModel else {
        return ModelPopoverNodeClassificationAX(kind: .none, matchedModel: firstPrimaryModel, isQuotaLimited: false)
    }

    let interactiveRoles: Set<String> = ["AXButton", "AXMenuItem", "AXRadioButton", "AXCheckBox", "AXCell", "AXRow", "AXGroup"]
    guard interactiveRoles.contains(role) else {
        return ModelPopoverNodeClassificationAX(kind: .none, matchedModel: rowModel, isQuotaLimited: false)
    }
    let isDisabledInteractive = !enabled && (role == "AXButton" || role == "AXMenuItem" || role == "AXRadioButton" || role == "AXCheckBox")
    let quotaLimited = hasQuotaSignal || isDisabledInteractive
    return ModelPopoverNodeClassificationAX(kind: .listRow, matchedModel: rowModel, isQuotaLimited: quotaLimited)
}

func classifyMissingModelOutcomeAX(
    targetModel: GeminiModelKindAX,
    hasTargetHit: Bool,
    isQuotaLimited: Bool,
    observedModels: Set<GeminiModelKindAX>
) -> String {
    if isQuotaLimited { return "model_quota_exhausted" }
    if hasTargetHit { return "ok" }
    if !observedModels.isEmpty && !observedModels.contains(targetModel) {
        return "model_not_found"
    }
    return "ax_failed"
}

func findModelSelectorButtonAX(in window: AXUIElement) -> (button: AXUIElement, label: String, activeModel: GeminiModelKindAX?)? {
    guard let btn = axFindFirst(
        window,
        maxDepth: 18,
        maxNodes: 1200,
        skipLargeMessageScroll: true,
        skipSidebarOutline: true,
        pred: { el, role, ident in
            guard role == "AXButton" || role == "AXPopUpButton" || role == "AXMenuButton" else { return false }
            guard !ident.hasPrefix("sidebar.") else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let h = str(el, "AXHelp")
            if isModelSelectorToolbarButtonAX(role: role, ident: ident, title: t, desc: d, help: h) {
                return true
            }
            if t.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && d.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                let kidsTxt = collectDescendantStaticTextsAX(el, maxDepth: 3, maxNodes: 8)
                return isModelSelectorToolbarButtonAX(role: role, ident: ident, title: t, desc: d, help: h, childTexts: kidsTxt)
            }
            return false
        }
    ) else {
        return nil
    }
    let (t, d) = copyTitleAndDesc(btn)
    let h = str(btn, "AXHelp").trimmingCharacters(in: .whitespacesAndNewlines)
    let kidsTxt = collectDescendantStaticTextsAX(btn, maxDepth: 3, maxNodes: 8)
    let candidates = [t, d, kidsTxt.joined(separator: " "), h]
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        .filter { !$0.isEmpty }
    for c in candidates {
        if let parsed = parseActiveModelFromSelectorLabelAX(c) {
            return (btn, c, parsed)
        }
    }
    let fallbackLabel = candidates.first ?? ""
    return (btn, fallbackLabel, nil)
}

func cycleModelViaMenuBarAX(
    in window: AXUIElement,
    axApp: AXUIElement,
    targetModel: GeminiModelKindAX,
    maxSteps: Int = 8
) -> (ok: Bool, cycledModels: [GeminiModelKindAX]) {
    if let cur = findModelSelectorButtonAX(in: window), cur.activeModel == targetModel {
        return (true, [targetModel])
    }
    guard let mbObj = attr(axApp, "AXMenuBar"), CFGetTypeID(mbObj) == AXUIElementGetTypeID() else {
        return (false, [])
    }
    let mb = mbObj as! AXUIElement
    var nextItem: AXUIElement? = nil
    if let topItems = attr(mb, "AXChildren") as? [AXUIElement] {
        for mbItem in topItems {
            let (t, d) = copyTitleAndDesc(mbItem)
            let mt = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            if mt == "Apple" || mt == "" { continue }
            if let hit = axFindFirst(mbItem, maxDepth: 5, maxNodes: 250, pred: { el, role, _ in
                guard role == "AXMenuItem" && isElementEnabled(el) else { return false }
                let (it, idesc) = copyTitleAndDesc(el)
                return isNextModelMenuItemTitleAX(it) || isNextModelMenuItemTitleAX(idesc)
            }) {
                nextItem = hit
                break
            }
        }
    }
    if nextItem == nil {
        nextItem = axFindFirst(mb, maxDepth: 6, maxNodes: 500, pred: { el, role, _ in
            guard role == "AXMenuItem" && isElementEnabled(el) else { return false }
            let (it, idesc) = copyTitleAndDesc(el)
            return isNextModelMenuItemTitleAX(it) || isNextModelMenuItemTitleAX(idesc)
        })
    }
    guard let menuItem = nextItem else {
        return (false, [])
    }

    var cycledModels: [GeminiModelKindAX] = []
    var seenLabels: Set<String> = []
    for _ in 0..<maxSteps {
        let beforeInfo = findModelSelectorButtonAX(in: window)
        let prevLabel = beforeInfo?.label ?? ""
        if !prevLabel.isEmpty {
            seenLabels.insert(prevLabel)
        }
        if let pm = beforeInfo?.activeModel, !cycledModels.contains(pm) {
            cycledModels.append(pm)
        }
        let pressErr = AXUIElementPerformAction(menuItem, "AXPress" as CFString)
        if pressErr != .success && pressErr != .cannotComplete {
            break
        }
        var changedInfo: (button: AXUIElement, label: String, activeModel: GeminiModelKindAX?)? = nil
        _ = axWaitUntil(timeoutSec: 0.7, intervalMs: 35) {
            if let cur = findModelSelectorButtonAX(in: window), cur.label != prevLabel {
                changedInfo = cur
                return true
            }
            return false
        }
        let curInfo = changedInfo ?? findModelSelectorButtonAX(in: window)
        guard let cur = curInfo, cur.label != prevLabel else {
            break
        }
        if let cm = cur.activeModel {
            if !cycledModels.contains(cm) {
                cycledModels.append(cm)
            }
            if cm == targetModel {
                return (true, cycledModels)
            }
        }
        if !cur.label.isEmpty && seenLabels.contains(cur.label) {
            break
        }
    }
    return (false, cycledModels)
}

func selectModelNativeAX(
    in window: AXUIElement,
    axApp: AXUIElement,
    app: NSRunningApplication,
    requestedModel: GeminiModelKindAX,
    snapshot: inout DesktopSnapshotAX?,
    didElevateFocus: inout Bool
) -> (ok: Bool, code: String, effectiveModel: String?, error: String?) {
    // 0) 排空可能延迟弹出的文件夹/权限授权框，避免阻塞模型选择器弹出面板
    _ = drainPendingFolderDialogsAX(axApp: axApp, window: window, maxPasses: 2)

    // a) 先读取当前工具栏模型选择按钮：若已是目标模型，零点击直接返回成功！
    guard let initialBtnInfo = findModelSelectorButtonAX(in: window) else {
        return (false, "ax_failed", nil, "model selector button not found in Task mode")
    }
    if initialBtnInfo.activeModel == requestedModel {
        return (true, "ok", requestedModel.rawValue, nil)
    }

    // a2) 优先通过菜单栏 Edit -> Next model 纯后台步进切换，彻底绕开周期表弹窗与焦点争夺
    let menuCycleRes = cycleModelViaMenuBarAX(in: window, axApp: axApp, targetModel: requestedModel)
    if menuCycleRes.ok {
        cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
        return (true, "ok", requestedModel.rawValue, nil)
    }

    struct ModelPopupRowHitAX {
        let pressEl: AXUIElement
        let classification: ModelPopoverNodeClassificationAX
        let label: String
    }

    struct ModelPopupScanAX {
        var listViewSwitchEl: AXUIElement? = nil
        var alreadyActiveHit: ModelPopupRowHitAX? = nil
        var switchActionHit: ModelPopupRowHitAX? = nil
        var listRowHit: ModelPopupRowHitAX? = nil
        var periodicTileHit: ModelPopupRowHitAX? = nil
        var observedModels: Set<GeminiModelKindAX> = []
    }

    var activeModelTriggerBtn: AXUIElement? = initialBtnInfo.button

    func collectModelPopupContainers() -> [AXUIElement] {
        return collectPopupContainersAX(
            axApp: axApp,
            window: window,
            triggerBtn: activeModelTriggerBtn,
            maxWindowNodes: 900,
            maxAppNodes: 900
        )
    }

    func scanModelPopupContainers(for targetModel: GeminiModelKindAX) -> (containers: [AXUIElement], scan: ModelPopupScanAX) {
        let fastContainers = collectFastPopupContainersAX(
            axApp: axApp,
            window: window,
            triggerBtn: activeModelTriggerBtn
        )
        var containers = fastContainers
        var scan = ModelPopupScanAX()

        func inspectRowDetails(_ rowEl: AXUIElement) -> (texts: [String], innerPress: AXUIElement?, innerDisabledButton: Bool) {
            var texts: [String] = []
            var innerPress: AXUIElement? = nil
            var sawEnabledPress = false
            var sawDisabledBtn = false
            var subVisited = 0

            func walkSub(_ sub: AXUIElement, _ sd: Int) {
                if sd > 5 || subVisited >= 42 { return }
                subVisited += 1
                let (sr, _, serr) = copyRoleAndId(sub)
                if serr != .success { return }
                if sd > 0 {
                    if sr == "AXStaticText" {
                        let txt = copyStaticText(sub).trimmingCharacters(in: .whitespacesAndNewlines)
                        if !txt.isEmpty && !texts.contains(txt) {
                            texts.append(txt)
                        }
                        return
                    }
                    if sr == "AXButton" || sr == "AXMenuItem" || sr == "AXRadioButton" || sr == "AXCheckBox" {
                        let en = isElementEnabled(sub)
                        if en {
                            sawEnabledPress = true
                            if innerPress == nil { innerPress = sub }
                        } else {
                            sawDisabledBtn = true
                        }
                        let (bt, bd) = copyTitleAndDesc(sub)
                        for piece in [bt, bd] {
                            let blbl = piece.trimmingCharacters(in: .whitespacesAndNewlines)
                            if !blbl.isEmpty && !texts.contains(blbl) {
                                texts.append(blbl)
                            }
                        }
                    } else if innerPress == nil && isElementEnabled(sub) && axSupportsPressAction(sub) {
                        sawEnabledPress = true
                        innerPress = sub
                    }
                }
                guard let skids = attr(sub, "AXChildren") as? [AXUIElement] else { return }
                for sk in skids.prefix(18) {
                    if subVisited >= 42 { break }
                    walkSub(sk, sd + 1)
                }
            }
            walkSub(rowEl, 0)
            return (texts, innerPress, sawDisabledBtn && !sawEnabledPress)
        }

        func walkOneContainer(_ container: AXUIElement) {
            var visited = 0
            func walkPopup(_ el: AXUIElement, _ depth: Int) {
                if depth > 14 || visited >= 1400 { return }
                visited += 1
                let (role, ident, err) = copyRoleAndId(el)
                if err != .success { return }
                if depth > 0 && (role == "AXApplication" || role == "AXMenuBar" || role == "AXMenuBarItem" || role == "AXOutline" || ident.hasPrefix("sidebar.")) {
                    return
                }
                if role == "AXScrollBar" { return }

                let inspectableRoles: Set<String> = ["AXButton", "AXMenuItem", "AXRadioButton", "AXCheckBox", "AXCell", "AXRow", "AXGroup"]
                if depth > 0 && inspectableRoles.contains(role) {
                    let (t, d) = copyTitleAndDesc(el)
                    let h = str(el, "AXHelp")
                    let rv = str(el, "AXValue")
                    let selfEnabled = isElementEnabled(el)
                    let sub = inspectRowDetails(el)
                    let effEnabled = selfEnabled && !sub.innerDisabledButton
                    let cls = classifyModelPopoverNodeAX(
                        role: role,
                        ident: ident,
                        title: t,
                        desc: d,
                        help: h,
                        rawValue: rv,
                        enabled: effEnabled,
                        childTexts: sub.texts,
                        targetModel: targetModel
                    )
                    if cls.kind != .none {
                        if let matchedM = cls.matchedModel {
                            scan.observedModels.insert(matchedM)
                        }
                        let targetEl: AXUIElement
                        if role == "AXButton" || role == "AXMenuItem" || role == "AXRadioButton" || role == "AXCheckBox" || axSupportsPressAction(el) {
                            targetEl = el
                        } else {
                            targetEl = sub.innerPress ?? el
                        }
                        let lbl = ([t, d] + sub.texts).first(where: { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) ?? targetModel.rawValue
                        let hit = ModelPopupRowHitAX(pressEl: targetEl, classification: cls, label: lbl)
                        switch cls.kind {
                        case .listViewSwitch:
                            if scan.listViewSwitchEl == nil { scan.listViewSwitchEl = targetEl }
                        case .alreadyActive:
                            if scan.alreadyActiveHit == nil { scan.alreadyActiveHit = hit }
                        case .switchAction:
                            if scan.switchActionHit == nil { scan.switchActionHit = hit }
                        case .listRow:
                            if scan.listRowHit == nil { scan.listRowHit = hit }
                        case .periodicTile:
                            if scan.periodicTileHit == nil { scan.periodicTileHit = hit }
                        case .none:
                            break
                        }
                        if role == "AXButton" || role == "AXMenuItem" || role == "AXRadioButton" {
                            return
                        }
                    } else if !t.isEmpty || !d.isEmpty || !h.isEmpty || !rv.isEmpty || !sub.texts.isEmpty {
                        for cand in [GeminiModelKindAX.neon, .carbon, .helium, .hydrogen, .auto] where cand != targetModel {
                            let otherCls = classifyModelPopoverNodeAX(
                                role: role,
                                ident: ident,
                                title: t,
                                desc: d,
                                help: h,
                                rawValue: rv,
                                enabled: effEnabled,
                                childTexts: sub.texts,
                                targetModel: cand
                            )
                            if otherCls.kind != .none && otherCls.kind != .listViewSwitch {
                                scan.observedModels.insert(cand)
                            }
                        }
                    }
                }

                if depth > 0 && nativeAXLeafRoles.contains(role) { return }
                guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return }
                for k in kids.prefix(120) {
                    if visited >= 1400 { break }
                    walkPopup(k, depth + 1)
                }
            }
            walkPopup(container, 0)
        }
        for c in fastContainers {
            walkOneContainer(c)
        }
        let hasHit = scan.alreadyActiveHit != nil
            || scan.switchActionHit != nil
            || scan.listRowHit != nil
            || scan.periodicTileHit != nil
            || scan.listViewSwitchEl != nil
            || !scan.observedModels.isEmpty
        if !hasHit {
            let deepContainers = collectDeepPopupContainersAX(
                axApp: axApp,
                window: window,
                maxWindowNodes: 900,
                maxAppNodes: 900
            )
            for dc in deepContainers where !containers.contains(where: { CFEqual($0, dc) }) {
                containers.append(dc)
                walkOneContainer(dc)
            }
        }
        return (containers, scan)
    }

    func postCenterClickCGEventAX(_ el: AXUIElement, targetPID: pid_t) -> Bool {
        if let frame = copyFrame(el), frame.width > 2, frame.height > 2 {
            let pt = CGPoint(x: frame.midX, y: frame.midY)
            if let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
               let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) {
                down.postToPid(targetPID)
                usleep(35_000)
                up.postToPid(targetPID)
                return true
            }
        }
        return false
    }

    func pressElementOrCenterAX(_ el: AXUIElement) -> Bool {
        if AXUIElementPerformAction(el, "AXPress" as CFString) == .success {
            return true
        }
        if AXUIElementPerformAction(el, "AXPick" as CFString) == .success {
            return true
        }
        return postCenterClickCGEventAX(el, targetPID: app.processIdentifier)
    }

    // b) 点击模型选择按钮打开弹出面板（--no-focus-steal 默认严格禁止 activateApp）
    let openModes: [(useWake: Bool, activateApp: Bool)] = axNoFocusStealEnabled
        ? [(false, false), (true, false)]
        : [(false, false), (true, false), (true, true)]

    var openedScan: ModelPopupScanAX? = nil
    var lastOpenedContainersCount = 0
    for mode in openModes {
        if let cur = findModelSelectorButtonAX(in: window), cur.activeModel == requestedModel {
            cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
            return (true, "ok", requestedModel.rawValue, nil)
        }

        var latestScan = ModelPopupScanAX()
        func checkModelPopupAppeared() -> Bool {
            let res = scanModelPopupContainers(for: requestedModel)
            lastOpenedContainersCount = res.containers.count
            latestScan = res.scan
            return !res.containers.isEmpty && (
                latestScan.alreadyActiveHit != nil
                || latestScan.switchActionHit != nil
                || latestScan.listRowHit != nil
                || latestScan.periodicTileHit != nil
                || latestScan.listViewSwitchEl != nil
                || !latestScan.observedModels.isEmpty
            )
        }

        // 若上次未能关闭的模型弹窗/周期表仍处于打开状态，直接复用，绝不再点按钮反向关掉！
        if checkModelPopupAppeared() {
            openedScan = latestScan
            break
        }

        cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
        usleep(60_000)

        if mode.useWake {
            if snapshot == nil {
                snapshot = captureDesktopSnapshotAX(app: app, window: window)
            }
            prepareWindowForModalPopupAX(app: app, axApp: axApp, window: window, activateApp: mode.activateApp)
            if mode.activateApp {
                didElevateFocus = true
            }
        }

        guard let btnInfo = findModelSelectorButtonAX(in: window) else { continue }
        activeModelTriggerBtn = btnInfo.button
        if btnInfo.activeModel == requestedModel {
            return (true, "ok", requestedModel.rawValue, nil)
        }
        if checkModelPopupAppeared() {
            openedScan = latestScan
            break
        }
        _ = pressElementOrCenterAX(btnInfo.button)

        var appeared = axWaitUntil(timeoutSec: mode.activateApp ? 1.0 : 2.2, intervalMs: 60) {
            checkModelPopupAppeared()
        }
        if !appeared && mode.activateApp {
            _ = postCenterClickCGEventAX(btnInfo.button, targetPID: app.processIdentifier)
            appeared = axWaitUntil(timeoutSec: 1.2, intervalMs: 60) {
                checkModelPopupAppeared()
            }
        }
        if appeared {
            openedScan = latestScan
            break
        }
    }

    guard var activeScan = openedScan else {
        cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
        if let cur = findModelSelectorButtonAX(in: window), cur.activeModel == requestedModel {
            return (true, "ok", requestedModel.rawValue, nil)
        }
        if axNoFocusStealEnabled && !app.isActive {
            return (false, "needs_focus", nil, "model selector popover requires focus (no-focus-steal; containers=\(lastOpenedContainersCount))")
        }
        return (false, "ax_failed", nil, "model selector popover did not open for '\(requestedModel.rawValue)' (containers=\(lastOpenedContainersCount))")
    }

    // c) 若弹出的是元素周期表视图且存在 'List view' / '列表视图' 按钮，优先切回标准列表视图以便直接检出限额与一键点选
    if activeScan.listRowHit == nil,
       activeScan.switchActionHit == nil,
       activeScan.alreadyActiveHit == nil,
       let listViewBtn = activeScan.listViewSwitchEl {
        _ = pressElementOrCenterAX(listViewBtn)
        usleep(220_000)
        var latestAfterListSwitch: ModelPopupScanAX? = nil
        _ = axWaitUntil(timeoutSec: 1.2, intervalMs: 60) {
            let refreshed = scanModelPopupContainers(for: requestedModel).scan
            if refreshed.listRowHit != nil || refreshed.switchActionHit != nil || refreshed.alreadyActiveHit != nil || refreshed.periodicTileHit != nil || !refreshed.observedModels.isEmpty {
                latestAfterListSwitch = refreshed
                return refreshed.listRowHit != nil || refreshed.switchActionHit != nil || refreshed.alreadyActiveHit != nil || !refreshed.observedModels.isEmpty
            }
            return false
        }
        if let updated = latestAfterListSwitch {
            activeScan = updated
        } else {
            activeScan.periodicTileHit = nil
            activeScan = scanModelPopupContainers(for: requestedModel).scan
        }
    }

    if activeScan.alreadyActiveHit != nil {
        cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
        return (true, "ok", requestedModel.rawValue, nil)
    }

    func attemptSelectTarget(_ targetModel: GeminiModelKindAX, scan: ModelPopupScanAX) -> (ok: Bool, code: String, err: String?) {
        if scan.alreadyActiveHit != nil {
            return (true, "ok", nil)
        }

        // 优先使用直接切换行（标准列表行 listRow 或周期表操作按钮 switchAction）
        if let directHit = scan.switchActionHit ?? scan.listRowHit {
            if directHit.classification.isQuotaLimited {
                return (false, "model_quota_exhausted", "model \(targetModel.rawValue) usage limit reached")
            }
            _ = pressElementOrCenterAX(directHit.pressEl)
            let switched = axWaitUntil(timeoutSec: 2.0, intervalMs: 60) {
                findModelSelectorButtonAX(in: window)?.activeModel == targetModel
            }
            if switched {
                return (true, "ok", nil)
            }
            let postScan = scanModelPopupContainers(for: targetModel).scan
            if let postHit = postScan.switchActionHit ?? postScan.listRowHit,
               postHit.classification.isQuotaLimited {
                return (false, "model_quota_exhausted", "model \(targetModel.rawValue) usage limit reached")
            }
            if !isElementEnabled(directHit.pressEl) {
                return (false, "model_not_found", "model '\(targetModel.rawValue)' option is disabled/unavailable in model selector")
            }
            return (false, "ax_failed", "toolbar model selector did not switch to '\(targetModel.rawValue)' after pressing '\(directHit.label)'")
        }

        // 周期表圆牌路径：先点圆牌 '%1$@, atomic number %2$d, Gemini model'，轮询等待切换或详情页出现 'Switch to %@' / 'Try the latest • %@' / 'Use %@'
        if let tileHit = scan.periodicTileHit {
            if tileHit.classification.isQuotaLimited {
                return (false, "model_quota_exhausted", "model \(targetModel.rawValue) usage limit reached")
            }
            _ = pressElementOrCenterAX(tileHit.pressEl)
            var switchedNow = false
            var detailScan: ModelPopupScanAX? = nil
            var containerCount = 0
            func pollTileTransition() -> Bool {
                if findModelSelectorButtonAX(in: window)?.activeModel == targetModel {
                    switchedNow = true
                    return true
                }
                let res = scanModelPopupContainers(for: targetModel)
                containerCount = res.containers.count
                let dScan = res.scan
                if dScan.alreadyActiveHit != nil || dScan.switchActionHit != nil || dScan.listRowHit != nil {
                    detailScan = dScan
                    return true
                }
                return false
            }
            _ = axWaitUntil(timeoutSec: 1.8, intervalMs: 70) { pollTileTransition() }
            if !switchedNow && detailScan == nil {
                if !axNoFocusStealEnabled && !didElevateFocus {
                    if snapshot == nil {
                        snapshot = captureDesktopSnapshotAX(app: app, window: window)
                    }
                    prepareWindowForModalPopupAX(app: app, axApp: axApp, window: window, activateApp: true)
                    didElevateFocus = true
                }
                if let freshTile = scanModelPopupContainers(for: targetModel).scan.periodicTileHit {
                    _ = postCenterClickCGEventAX(freshTile.pressEl, targetPID: app.processIdentifier)
                } else {
                    _ = postCenterClickCGEventAX(tileHit.pressEl, targetPID: app.processIdentifier)
                }
                _ = axWaitUntil(timeoutSec: 1.4, intervalMs: 70) { pollTileTransition() }
            }
            if switchedNow {
                return (true, "ok", nil)
            }
            if let ds = detailScan {
                if ds.alreadyActiveHit != nil {
                    return (true, "ok", nil)
                }
                if let actHit = ds.switchActionHit ?? ds.listRowHit {
                    if actHit.classification.isQuotaLimited {
                        return (false, "model_quota_exhausted", "model \(targetModel.rawValue) usage limit reached")
                    }
                    _ = pressElementOrCenterAX(actHit.pressEl)
                    let switched = axWaitUntil(timeoutSec: 2.2, intervalMs: 60) {
                        findModelSelectorButtonAX(in: window)?.activeModel == targetModel
                    }
                    if switched {
                        return (true, "ok", nil)
                    }
                    return (false, "ax_failed", "toolbar model selector did not switch to '\(targetModel.rawValue)' after clicking '\(actHit.label)' from Periodic Table tile")
                }
            }
            return (false, "ax_failed", "toolbar model selector did not switch to '\(targetModel.rawValue)' from Periodic Table tile (containers=\(containerCount), detail=\(detailScan != nil ? "1" : "0"))")
        }

        let outcomeCode = classifyMissingModelOutcomeAX(
            targetModel: targetModel,
            hasTargetHit: false,
            isQuotaLimited: false,
            observedModels: scan.observedModels
        )
        if outcomeCode == "model_not_found" {
            let avail = scan.observedModels.map(\.rawValue).sorted().joined(separator: ",")
            return (false, "model_not_found", "model '\(targetModel.rawValue)' not found in model selector (available: \(avail))")
        }
        return (false, "ax_failed", "model '\(targetModel.rawValue)' option not found in model selector popover")
    }

    let primaryOutcome = attemptSelectTarget(requestedModel, scan: activeScan)
    if primaryOutcome.code == "model_quota_exhausted" {
        cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
        return (false, "model_quota_exhausted", requestedModel.rawValue, primaryOutcome.err ?? "model \(requestedModel.rawValue) usage limit reached")
    }
    if primaryOutcome.ok {
        cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
        return (true, "ok", requestedModel.rawValue, nil)
    }

    cancelAllMenus(in: [window, axApp], targetPID: app.processIdentifier)
    if let cur = findModelSelectorButtonAX(in: window), cur.activeModel == requestedModel {
        return (true, "ok", requestedModel.rawValue, nil)
    }
    if primaryOutcome.code == "model_not_found" {
        return (false, "model_not_found", requestedModel.rawValue, primaryOutcome.err ?? "model '\(requestedModel.rawValue)' not found in model selector")
    }
    return (false, "ax_failed", findModelSelectorButtonAX(in: window)?.activeModel?.rawValue, primaryOutcome.err ?? "failed to switch model to '\(requestedModel.rawValue)'")
}

func nativeDispatchTaskAX(
    app: NSRunningApplication,
    axApp: AXUIElement,
    window: AXUIElement,
    isSecondary: Bool,
    dir: String,
    title: String,
    prompt: String,
    extraDirs: [String],
    needsHome: Bool,
    requestedModel: GeminiModelKindAX? = nil,
    pinAfterDispatch: Bool = false
) -> [String: Any] {
    let initialWindow = window
    var activeWindow = window
    dismissStaleDialogsAX(axApp: axApp, geminiPID: app.processIdentifier, window: activeWindow)

    var rowsBefore = listSidebarRowsAX(in: activeWindow)
    let parentRowId = rowsBefore.first(where: { $0.selected })?.id
    let hadInitialDraft = !isSecondary && hasComposerDraftAX(in: activeWindow)
    let frontBidDispatch = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
    let geminiFrontDispatch = (frontBidDispatch == (app.bundleIdentifier ?? "")) || targetBundleIds.contains(frontBidDispatch)
    if !isSecondary && shouldBlockCrossChatForDraft(
        hasDraft: hadInitialDraft,
        isSelectedExistingConversation: parentRowId != nil,
        isGeminiFrontmost: geminiFrontDispatch,
        userHIDIdleSec: currentUserHIDIdleSeconds()
    ) {
        return ["ok": false, "status": "deferred_user_draft", "code": "deferred_user_draft", "error": "unsent user draft in composer"]
    }
    var beforeIds = Set(rowsBefore.map { $0.id })
    for w in listChatWindowsAX(in: axApp) where !CFEqual(w, activeWindow) {
        beforeIds.formUnion(listSidebarRowsAX(in: w).map { $0.id })
    }

    var snapshot: DesktopSnapshotAX? = nil
    var didElevateFocus = false
    func restoreDesktopIfNeeded() {
        guard didElevateFocus, let snap = snapshot else { return }
        restoreDesktopSnapshotAX(snap, app: app, axApp: axApp, window: activeWindow)
        didElevateFocus = false
    }

    func restoreParentIfNeeded() {
        restoreDesktopIfNeeded()
        guard !isSecondary, let pidRow = parentRowId else { return }
        if let row = listSidebarRowsAX(in: initialWindow).first(where: { $0.id == pidRow }) {
            if !row.selected {
                _ = AXUIElementPerformAction(row.el, "AXPress" as CFString)
            }
        }
    }

    // 1. 触发新建对话（MenuBar 优先 -> 窗口按钮回退）
    func triggerNewChatViaMenuBarAX() -> Bool {
        guard let mbObj = attr(axApp, "AXMenuBar"), CFGetTypeID(mbObj) == AXUIElementGetTypeID() else {
            return false
        }
        let mb = mbObj as! AXUIElement
        if let item = axFindFirst(mb, maxDepth: 6, maxNodes: 350, pred: { el, role, _ in
            guard role == "AXMenuItem" && isElementEnabled(el) else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return lbl == "发起新对话" || lbl == "New Chat" || lbl == "New chat"
        }) {
            return AXUIElementPerformAction(item, "AXPress" as CFString) == .success
        }
        return false
    }

    func triggerNewChatViaButtonAX() -> Bool {
        if let btn = axFindFirst(activeWindow, maxDepth: 14, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, _ in
            guard role == "AXButton" else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return lbl == "发起新对话" || lbl == "New chat" || lbl == "New Chat"
        }) {
            return AXUIElementPerformAction(btn, "AXPress" as CFString) == .success
        }
        return false
    }

    // 1. 触发新建对话（窗口内按钮纯后台 AXPress 优先 -> MenuBar 回退，避免唤醒主菜单抢焦点）
    let usedButtonTrigger = triggerNewChatViaButtonAX()
    var triggeredNew = usedButtonTrigger
    if !triggeredNew {
        triggeredNew = triggerNewChatViaMenuBarAX()
    }
    guard triggeredNew else {
        restoreDesktopIfNeeded()
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "failed to trigger New chat"]
    }

    func windowHasComposerReadyAX(_ w: AXUIElement) -> Bool {
        return axFindFirst(
            w,
            maxDepth: 16,
            maxNodes: 4000,
            skipLargeMessageScroll: true,
            skipSidebarOutline: true,
            pred: { el, role, ident in
                if ident == "chat-input-mode-assign" || ident == composerInputId {
                    return true
                }
                guard role == "AXButton" else { return false }
                let (t, d) = copyTitleAndDesc(el)
                let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
                return lbl == "Task" || lbl == "分配任务" || exactZeroFoldersButtonLabels.contains(lbl)
            }
        ) != nil || findComposerTextAreaAX(in: w) != nil
    }

    func waitForComposerReadyAX(timeoutSec: Double) -> Bool {
        return axWaitUntil(timeoutSec: timeoutSec, intervalMs: 60) {
            if (!hadInitialDraft || !hasComposerDraftAX(in: activeWindow)) && windowHasComposerReadyAX(activeWindow) {
                return true
            }
            // New Chat（尤其经 AXMenuBar 触发时）可能切换或新开另一个聊天窗口，实时从 axApp 刷新窗口引用
            var candidates: [AXUIElement] = []
            for key in ["AXFocusedWindow", "AXMainWindow"] {
                if let wObj = attr(axApp, key), CFGetTypeID(wObj) == AXUIElementGetTypeID() {
                    let wEl = wObj as! AXUIElement
                    if !CFEqual(wEl, activeWindow) && windowHasNativeGeminiUI(wEl) {
                        candidates.append(wEl)
                    }
                }
            }
            for cw in listChatWindowsAX(in: axApp) where !CFEqual(cw, activeWindow) {
                if !candidates.contains(where: { CFEqual($0, cw) }) {
                    candidates.append(cw)
                }
            }
            for cand in candidates {
                if !hasComposerDraftAX(in: cand) && windowHasComposerReadyAX(cand) {
                    activeWindow = cand
                    let refreshedRows = listSidebarRowsAX(in: activeWindow)
                    if !refreshedRows.isEmpty {
                        rowsBefore = refreshedRows
                        beforeIds.formUnion(refreshedRows.map { $0.id })
                    }
                    return true
                }
            }
            return false
        }
    }

    var composerAppeared = waitForComposerReadyAX(timeoutSec: 1.8)
    if !composerAppeared {
        let retriedAlt = usedButtonTrigger ? triggerNewChatViaMenuBarAX() : triggerNewChatViaButtonAX()
        if retriedAlt {
            composerAppeared = waitForComposerReadyAX(timeoutSec: 2.5)
        }
    }
    guard composerAppeared else {
        restoreParentIfNeeded()
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "new chat composer did not appear"]
    }
    if hasComposerDraftAX(in: activeWindow) {
        restoreParentIfNeeded()
        return ["ok": false, "status": "deferred_user_draft", "code": "deferred_user_draft", "error": "unsent user draft in composer after New Chat"]
    }

    // 2. 切换到 Task 模式（对齐 geminidock startNewTask，含菜单栏兜底与残留文件夹芯片清理）
    if !isInTaskModeAX(in: activeWindow) {
        var pressedTaskSwitch = false
        if let assignBtn = axFindFirst(activeWindow, maxDepth: 16, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, ident in
            if ident == "chat-input-mode-assign" { return true }
            guard role == "AXButton" else { return false }
            let (t, d) = copyTitleAndDesc(el)
            let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
            return lbl == "Task" || lbl == "分配任务"
        }) {
            pressedTaskSwitch = (AXUIElementPerformAction(assignBtn, "AXPress" as CFString) == .success)
        }
        if !pressedTaskSwitch,
           let mbObj = attr(axApp, "AXMenuBar"),
           CFGetTypeID(mbObj) == AXUIElementGetTypeID() {
            let mb = mbObj as! AXUIElement
            if let swItem = axFindFirst(mb, maxDepth: 6, maxNodes: 350, pred: { el, role, _ in
                guard role == "AXMenuItem" else { return false }
                let (t, d) = copyTitleAndDesc(el)
                let lbl = (t.isEmpty ? d : t).trimmingCharacters(in: .whitespacesAndNewlines)
                return lbl == "切换到任务" || lbl.localizedCaseInsensitiveContains("switch to task")
            }) {
                _ = AXUIElementPerformAction(swItem, "AXPress" as CFString)
            }
        }
        _ = axWaitUntil(timeoutSec: 3.0, intervalMs: 60) {
            isInTaskModeAX(in: activeWindow) || hasQuotaBannerAX(in: activeWindow)
        }
    }

    if hasQuotaBannerAX(in: activeWindow) {
        restoreParentIfNeeded()
        return ["ok": false, "status": "quota_exhausted", "code": "quota_exhausted", "error": "Gemini Task quota limit banner detected"]
    }

    let requiredFolders = computeRequiredMountFolders(dir: dir, extraDirs: extraDirs, needsHome: needsHome, homeDir: home)

    // 若窗口已显示 'All files & folders' / '所有文件和文件夹' 全盘授权芯片，保留无需清理或重复打开 Folders 菜单
    var alreadyMountedAll = hasAllFilesAndFoldersChipAX(in: activeWindow)
    let existingRemoveBtns = alreadyMountedAll ? [] : findRemoveFolderButtonsAX(in: activeWindow)
    if !alreadyMountedAll && !existingRemoveBtns.isEmpty {
        if requiredFolders.count == 1 {
            let soleBase = URL(fileURLWithPath: requiredFolders[0]).lastPathComponent
            let st = findFolderChipCountAX(in: activeWindow, expectedBasename: soleBase)
            let hasMulti = existingRemoveBtns.count >= 2 || axFindFirst(activeWindow, maxDepth: 16, maxNodes: 4000, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, ident in
                guard role == "AXButton" && !ident.hasPrefix("sidebar.") else { return false }
                let (t, d) = copyTitleAndDesc(el)
                let lbl = t.isEmpty ? d : t
                return lbl.range(of: #"\+\d+\b"#, options: .regularExpression) != nil
                    || lbl.hasSuffix(" folders")
                    || lbl.hasSuffix(" 个文件夹")
                    || lbl.hasSuffix(" 個資料夾")
            }) != nil
            if !st.hasFoldersZero && st.matchesExpected && !hasMulti {
                alreadyMountedAll = true
            }
        }
        if !alreadyMountedAll {
            for _ in 0..<8 {
                let rmBtns = findRemoveFolderButtonsAX(in: activeWindow)
                guard let rm = rmBtns.first else { break }
                _ = AXUIElementPerformAction(rm, "AXPress" as CFString)
                usleep(150_000)
            }
            _ = axWaitUntil(timeoutSec: 0.6, intervalMs: 50) {
                findRemoveFolderButtonsAX(in: activeWindow).isEmpty
            }
        }
    }

    if !alreadyMountedAll {
        if let initialFolderBtn = findFoldersButtonAX(in: activeWindow) {
            if !isElementEnabled(initialFolderBtn) {
                restoreParentIfNeeded()
                return ["ok": false, "status": "quota_exhausted", "code": "quota_exhausted", "error": "Folders button disabled in Task mode"]
            }
        } else if findRemoveFolderButtonsAX(in: activeWindow).isEmpty && !hasAllFilesAndFoldersChipAX(in: activeWindow) {
            restoreParentIfNeeded()
            return ["ok": false, "status": "failed", "code": "ax_failed", "error": "Folders button not found in Task mode"]
        }

        // 3. 逐个挂载所需工作目录（先收敛并去重已授权安全父目录，避免重复计数/反选已挂载 chip）
        let authorizedSet = Set(readAuthorizedConnectedFolders())
        let resolvedFolders = deduplicateResolvedMountTargetsAX(folders: requiredFolders, authorizedFolders: authorizedSet)
        var mountedBasenames: [String] = []
        for folder in resolvedFolders {
            let mountRes = attachSingleFolderAX(
                app: app,
                axApp: axApp,
                window: activeWindow,
                folder: folder,
                authorizedFolders: authorizedSet,
                snapshot: &snapshot,
                didElevateFocus: &didElevateFocus,
                alreadyAttachedBasenames: mountedBasenames
            )
            if !mountRes.ok {
                restoreParentIfNeeded()
                return [
                    "ok": false,
                    "status": "failed",
                    "code": mountRes.code,
                    "missing_dir": folder,
                    "error": mountRes.error ?? "failed to attach folder '\(folder)'",
                ]
            }
            let mountedBase = URL(fileURLWithPath: folder).lastPathComponent
            if !mountedBase.isEmpty && !mountedBasenames.contains(mountedBase) {
                mountedBasenames.append(mountedBase)
            }
        }
        _ = drainPendingFolderDialogsAX(axApp: axApp, window: activeWindow, maxPasses: 3)
    }

    // 3.5 模型选择器切换（在确认 Task 模式并挂好目录后、写入并提交 Prompt 之前执行）
    var effectiveModelName: String = findModelSelectorButtonAX(in: activeWindow)?.activeModel?.rawValue ?? ""
    if let targetModel = requestedModel {
        let modelRes = selectModelNativeAX(
            in: activeWindow,
            axApp: axApp,
            app: app,
            requestedModel: targetModel,
            snapshot: &snapshot,
            didElevateFocus: &didElevateFocus
        )
        if !modelRes.ok {
            restoreParentIfNeeded()
            if modelRes.code == "model_quota_exhausted" || modelRes.code == "quota_exhausted" {
                return [
                    "ok": false,
                    "status": "quota_exhausted",
                    "code": "model_quota_exhausted",
                    "model": targetModel.rawValue,
                    "error": modelRes.error ?? "model \(targetModel.rawValue) usage limit reached",
                ]
            }
            if modelRes.code == "model_not_found" {
                return [
                    "ok": false,
                    "status": "model_unavailable",
                    "code": "model_not_found",
                    "model": targetModel.rawValue,
                    "error": modelRes.error ?? "model '\(targetModel.rawValue)' not found in model selector",
                ]
            }
            return [
                "ok": false,
                "status": "failed",
                "code": modelRes.code,
                "model": targetModel.rawValue,
                "error": modelRes.error ?? "failed to select model '\(targetModel.rawValue)'",
            ]
        }
        effectiveModelName = modelRes.effectiveModel ?? targetModel.rawValue
    } else if effectiveModelName.isEmpty {
        effectiveModelName = findModelSelectorButtonAX(in: activeWindow)?.activeModel?.rawValue ?? ""
    }

    // 目录挂载与模型切换完成后立刻归还用户桌面与键盘焦点，后续输入、提交与重命名全程纯后台执行
    restoreDesktopIfNeeded()

    // 4. 零剪贴板 AXValue 写入提示词并双阶段校验提交 + 自动点掉备份上限阻断卡片（对齐 geminidock inputAndSendPromptBackground）
    guard let composer = findComposerTextAreaAX(in: activeWindow) else {
        restoreParentIfNeeded()
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "composer textarea not found"]
    }
    var wrotePrompt = false
    for _ in 0..<2 {
        let setErr = AXUIElementSetAttributeValue(composer, "AXValue" as CFString, prompt as CFTypeRef)
        usleep(180_000)
        let rb = str(composer, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        let ph = str(composer, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if setErr == .success && !rb.isEmpty && rb != ph {
            wrotePrompt = true
            break
        }
        usleep(140_000)
    }
    guard wrotePrompt else {
        restoreParentIfNeeded()
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "failed to set composer AXValue"]
    }

    var sendBtn: AXUIElement? = nil
    let sendReady = axWaitUntil(timeoutSec: 3.0, intervalMs: 60) {
        if let sb = findEnabledSendButton(in: activeWindow, maxNodes: 1500, timeBudgetSec: 0.5) {
            sendBtn = sb
            return true
        }
        return false
    }
    guard sendReady, let sb = sendBtn else {
        restoreParentIfNeeded()
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "send_button not enabled after setting prompt"]
    }
    guard AXUIElementPerformAction(sb, "AXPress" as CFString) == .success else {
        restoreParentIfNeeded()
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "failed to press send_button"]
    }

    func verifyPromptSubmitted(timeout: Double) -> Bool {
        return axWaitUntil(timeoutSec: timeout, intervalMs: 90) {
            if let bkBtn = findBackupLimitContinueButton(in: activeWindow, maxNodes: 1200, timeBudgetSec: 0.35) {
                _ = AXUIElementPerformAction(bkBtn, "AXPress" as CFString)
            }
            if isStopButtonPresent(in: activeWindow, maxNodes: 1200, timeBudgetSec: 0.35) {
                return true
            }
            if let taNow = findComposerTextAreaAX(in: activeWindow) {
                let cur = str(taNow, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
                let ph = str(taNow, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
                return cur.isEmpty || cur == ph
            }
            return true
        }
    }

    usleep(300_000)
    if let bkBtn = findBackupLimitContinueButton(in: activeWindow, maxNodes: 1200, timeBudgetSec: 0.4) {
        _ = AXUIElementPerformAction(bkBtn, "AXPress" as CFString)
    }
    var submitted = verifyPromptSubmitted(timeout: 2.5)
    if !submitted {
        if let sbRetry = findEnabledSendButton(in: activeWindow, maxNodes: 1500, timeBudgetSec: 0.5) {
            _ = AXUIElementPerformAction(sbRetry, "AXPress" as CFString)
        }
        submitted = verifyPromptSubmitted(timeout: 2.5)
    }
    if !submitted {
        restoreParentIfNeeded()
        return ["ok": false, "status": "failed", "code": "ax_failed", "error": "composer did not clear after pressing send_button"]
    }

    func allCandidateChatWindowsAX() -> [AXUIElement] {
        var wins: [AXUIElement] = [activeWindow]
        for w in listChatWindowsAX(in: axApp) where !wins.contains(where: { CFEqual($0, w) }) {
            wins.append(w)
        }
        return wins
    }

    // 5. 等待侧边栏新会话出现（跨主副窗口扫描 + 兼容本地 UUID -> Robin c_ ID 升级）并重命名
    var newRow: NativeSidebarRow? = nil
    var sidebarWindow: AXUIElement = activeWindow
    _ = axWaitUntil(timeoutSec: 6.0, intervalMs: 200) {
        if let bkBtn = findBackupLimitContinueButton(in: activeWindow, maxNodes: 1200, timeBudgetSec: 0.3) {
            _ = AXUIElementPerformAction(bkBtn, "AXPress" as CFString)
        }
        for candWin in allCandidateChatWindowsAX() {
            let rowsNow = listSidebarRowsAX(in: candWin)
            if let cRow = rowsNow.first(where: { r in
                r.id.hasPrefix("sidebar.conversation.c_")
                    && !beforeIds.contains(r.id)
                    && !isProtectedMgmtTitle(r.cleanLabel)
                    && !isTerminalDeletableTitle(r.cleanLabel)
            }) {
                newRow = cRow
                sidebarWindow = candWin
                return true
            }
            if let anyNew = rowsNow.first(where: { r in
                r.id.hasPrefix("sidebar.conversation.")
                    && !beforeIds.contains(r.id)
                    && !isProtectedMgmtTitle(r.cleanLabel)
                    && !isTerminalDeletableTitle(r.cleanLabel)
            }) {
                newRow = anyNew
                sidebarWindow = candWin
                return true
            }
        }
        return false
    }
    guard var created = newRow else {
        restoreParentIfNeeded()
        return [
            "ok": false,
            "status": "failed",
            "code": "post_send_sidebar_missing",
            "phase": "submitted",
            "error": "dispatched prompt but new sidebar row did not appear",
        ]
    }

    // 若刚出现时为本地临时 UUID，短等最多 1.5s 让 Robin c_ ID 同步完成
    if !created.convId.hasPrefix("c_") {
        _ = axWaitUntil(timeoutSec: 1.5, intervalMs: 180) {
            for candWin in allCandidateChatWindowsAX() {
                let rowsNow = listSidebarRowsAX(in: candWin)
                if let promoted = rowsNow.first(where: { r in
                    r.id.hasPrefix("sidebar.conversation.c_")
                        && !beforeIds.contains(r.id)
                        && !isProtectedMgmtTitle(r.cleanLabel)
                        && !isTerminalDeletableTitle(r.cleanLabel)
                }) {
                    created = promoted
                    sidebarWindow = candWin
                    return true
                }
            }
            let mapped = lookupChatStoreSiblingIdsAX(created.convId)
            if let robin = mapped.first(where: { $0.hasPrefix("c_") }) {
                created = NativeSidebarRow(
                    el: created.el,
                    id: created.id,
                    convId: robin,
                    rawLabel: created.rawLabel,
                    cleanLabel: created.cleanLabel,
                    selected: created.selected
                )
                return true
            }
            return false
        }
    }

    var renRes = nativeRenameConversationAX(
        app: app,
        axApp: axApp,
        window: sidebarWindow,
        convId: created.convId,
        matchTitle: nil,
        newTitle: title,
        allowMgmtRename: false,
        pinAction: pinAfterDispatch ? "pin" : nil
    )
    if ((renRes["ok"] as? Bool) ?? false) == false {
        // 刚发送的新会话行右键菜单/标题同步可能有短暂延迟，等待 1.2s 后刷新 conversation_id 与所属窗口重试一次
        usleep(1_200_000)
        let refreshedSiblings = lookupChatStoreSiblingIdsAX(created.convId)
        let retryConvId = refreshedSiblings.first(where: { $0.hasPrefix("c_") }) ?? created.convId
        var retryWindow = sidebarWindow
        for candWin in allCandidateChatWindowsAX() {
            let rowsNow = listSidebarRowsAX(in: candWin)
            if matchSidebarRow(rowsNow, convId: retryConvId, matchTitle: nil) != nil {
                retryWindow = candWin
                break
            }
        }
        renRes = nativeRenameConversationAX(
            app: app,
            axApp: axApp,
            window: retryWindow,
            convId: retryConvId,
            matchTitle: nil,
            newTitle: title,
            allowMgmtRename: false,
            pinAction: pinAfterDispatch ? "pin" : nil
        )
    }
    restoreParentIfNeeded()
    let renamedOk = (renRes["ok"] as? Bool) ?? false
    let resolvedConvId = (renRes["conversation_id"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? created.convId
    var outPayload: [String: Any] = [
        "ok": true,
        "status": "dispatched",
        "conversation_id": resolvedConvId,
        "title": title,
        "observed_title": created.cleanLabel,
        "renamed": renamedOk,
        "rename_error": renamedOk ? "" : (renRes["error"] as? String ?? "rename failed"),
    ]
    if !effectiveModelName.isEmpty {
        outPayload["model"] = effectiveModelName
    }
    return outPayload
}
// 防重复点击：同一按钮 1 秒内只点一次。
var lastPress: [String: Date] = [:]
// 带旗会话上次尝试状态（时间和连续未命中次数，避免用量限额等无按钮会话频繁空跳）。
struct SessionAttempt {
    var lastTime: Date
    var missCount: Int
}
var sessionAttempts: [String: SessionAttempt] = [:]

func retryInterval(for missCount: Int) -> TimeInterval {
    let base = TimeInterval(sessionRetrySec)
    if missCount <= 1 { return base }
    if missCount == 2 { return base * 2 }
    return min(base * 5, 180)
}

@discardableResult
func pressButtons(_ buttons: [(AXUIElement, String)], pid: Int32, tag: String) -> Bool {
    var did = false
    for (el, t) in buttons {
        if shouldYieldToDispatchOrStop() { return did }
        let key = "\(pid)|\(t)"
        if let last = lastPress[key], Date().timeIntervalSince(last) < 1.0 { continue }
        lastPress[key] = Date()
        let err = AXUIElementPerformAction(el, "AXPress" as CFString)
        if err == .success {
            lastAnyAllowPressAt = Date()
        }
        log("PRESS[\(tag)] [\(t)] -> \(err == .success ? "ok" : "err(\(err.rawValue))")")
        did = true
    }
    return did
}

// 断连自动续命状态（按会话记录上次时间、连续尝试次数、是否已提示上限）。
struct ContinueAttempt {
    var lastTime: Date
    var count: Int
    var loggedLimit: Bool
}
var continueAttempts: [String: ContinueAttempt] = [:]
// 限额恢复续命状态
var limitStalled: [String: Date] = [:]            // 观察到「限额横幅」的 [进行中] 会话 → 首次发现时间
var limitResumePending = false                    // 本轮恢复巡检是否进行中
var limitResumeProbeOnly = false                  // 探测轮：仅检查 limitStalled 中的会话
var limitResumeEpoch = 0
var limitResumeUntil: Date = .distantPast
var limitResumeInspected: [String: Int] = [:]     // 会话 → 已巡检的 epoch
var limitResumeLoadTries: [String: Int] = [:]
var limitResumeSentThisEpoch = 0
var lastLimitProbe: Date = Date()
var limitResumeEmptyCount = 0

var axQuotaLimitedUntil: Date = .distantPast
var lastQuotaStateCheck: Date = .distantPast
var cachedExternalQuotaPaused = false
var lastQuotaPauseLog: Date = .distantPast
var lastQuotaIgnoreLog: Date = .distantPast
var lastIgnoreQuotaCheck: Date = .distantPast
var cachedIgnoreQuotaEnabled = false
var cachedIgnoreQuotaSource = "default"

func evaluateIgnoreQuotaSetting(
    envValue: String?,
    queueConfigIgnoreQuota: Bool?,
    markerExists: Bool,
    markerContent: String?,
    confDefault: Bool
) -> (enabled: Bool, source: String) {
    if let rawEnv = envValue?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(), !rawEnv.isEmpty {
        if ["1", "true", "yes", "on"].contains(rawEnv) { return (true, "env") }
        if ["0", "false", "no", "off"].contains(rawEnv) { return (false, "env") }
    }
    if let qVal = queueConfigIgnoreQuota {
        return (qVal, "queue_config")
    }
    if markerExists {
        let trimmed = (markerContent ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if ["0", "false", "no", "off"].contains(trimmed) {
            return (false, "marker_file")
        }
        return (true, "marker_file")
    }
    return (confDefault, confDefault ? "conf" : "default")
}

func resolveIgnoreQuotaRuntimeState(now: Date = Date(), force: Bool = false) -> (enabled: Bool, source: String) {
    if !force && now.timeIntervalSince(lastIgnoreQuotaCheck) < 1.5 {
        return (cachedIgnoreQuotaEnabled, cachedIgnoreQuotaSource)
    }
    lastIgnoreQuotaCheck = now
    let envVal = ProcessInfo.processInfo.environment["GEMINI_IGNORE_QUOTA"]
    var qCfgBool: Bool? = nil
    if let data = try? Data(contentsOf: URL(fileURLWithPath: queueConfigPath)),
       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
       let b = obj["ignore_quota"] as? Bool {
        qCfgBool = b
    }
    let fm = FileManager.default
    let mExists = fm.fileExists(atPath: ignoreQuotaMarkerPath)
    let mContent = mExists ? (try? String(contentsOfFile: ignoreQuotaMarkerPath, encoding: .utf8)) : nil
    let res = evaluateIgnoreQuotaSetting(
        envValue: envVal,
        queueConfigIgnoreQuota: qCfgBool,
        markerExists: mExists,
        markerContent: mContent,
        confDefault: ignoreQuotaConfigEnabled
    )
    cachedIgnoreQuotaEnabled = res.enabled
    cachedIgnoreQuotaSource = res.source
    return res
}

func isIgnoreQuotaRuntimeEnabled(now: Date = Date()) -> Bool {
    return resolveIgnoreQuotaRuntimeState(now: now).enabled
}

func logQuotaIgnoreThrottled(reason: String, now: Date = Date()) {
    if now.timeIntervalSince(lastQuotaIgnoreLog) >= 60.0 {
        lastQuotaIgnoreLog = now
        let st = resolveIgnoreQuotaRuntimeState(now: now)
        log("LIMIT_IGNORE 检测到限额信号（\(reason)），但忽略限额开关已开启（source=\(st.source)），继续自动允许与 Hydrogen 巡检")
    }
}

func quotaStateFilePaths() -> [String] {
    return [
        home + "/.local/state/gemini-dispatch/gemini-quota-state.json",
        home + "/.gemini/state/gemini-quota-state.json"
    ]
}

func isExternalQuotaExhausted(now: Date = Date()) -> Bool {
    if now.timeIntervalSince(lastQuotaStateCheck) < 2.0 {
        return cachedExternalQuotaPaused
    }
    lastQuotaStateCheck = now
    let ts = now.timeIntervalSince1970
    for path in quotaStateFilePaths() {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
        let exhausted = (obj["exhausted"] as? Bool) ?? false
        let cooldownUntil = (obj["cooldown_until"] as? Double) ?? Double((obj["cooldown_until"] as? Int) ?? 0)
        let expiresAt = (obj["expires_at"] as? Double) ?? Double((obj["expires_at"] as? Int) ?? 0)
        let until = max(cooldownUntil, expiresAt)
        if exhausted && until > ts {
            cachedExternalQuotaPaused = true
            return true
        }
    }
    cachedExternalQuotaPaused = false
    return false
}

func isQuotaPaused(now: Date = Date()) -> Bool {
    if isIgnoreQuotaRuntimeEnabled(now: now) {
        return false
    }
    return diagTailer.quotaMonitor.limited || now < axQuotaLimitedUntil || isExternalQuotaExhausted(now: now)
}

func shouldResyncExhaustedQuotaState(
    isLimitedLocally: Bool,
    ignoreQuotaEnabled: Bool,
    externalQuotaExhausted: Bool,
    now: Date,
    lastResyncAt: Date,
    minIntervalSec: TimeInterval = 30.0
) -> Bool {
    guard isLimitedLocally, !ignoreQuotaEnabled, !externalQuotaExhausted else { return false }
    return now.timeIntervalSince(lastResyncAt) >= minIntervalSec
}

func shouldTriggerPostQuotaAllowSweep(wasQuotaPaused: Bool, isQuotaPaused: Bool) -> Bool {
    return wasQuotaPaused && !isQuotaPaused
}

func logQuotaPauseThrottled(now: Date = Date()) {
    if now.timeIntervalSince(lastQuotaPauseLog) >= 60.0 {
        lastQuotaPauseLog = now
        log("LIMIT_PAUSE 限额生效中，已暂停所有自动重试与巡检（等待限额解除）")
    }
}

func parseQuotaResetDate(from text: String, now: Date = Date(), timeZone: TimeZone = .current) -> Date? {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return nil }
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = timeZone

    let monthMap: [String: Int] = [
        "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
        "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
        "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12
    ]

    func makeCandidate(month: Int?, day: Int?, hour rawHour: Int, minute: Int, meridiem: String?, dayOffset: Int = 0) -> Date? {
        guard minute >= 0 && minute <= 59 else { return nil }
        var hour = rawHour
        if let m = meridiem?.lowercased() {
            if m == "pm" || m == "下午" || m == "晚上" {
                if hour >= 1 && hour <= 11 { hour += 12 }
            } else if m == "am" || m == "上午" || m == "凌晨" {
                if hour == 12 { hour = 0 }
            }
        }
        guard hour >= 0 && hour <= 23 else { return nil }
        let baseComps = cal.dateComponents([.year, .month, .day], from: now)
        guard let curYear = baseComps.year else { return nil }
        var comps = DateComponents()
        comps.timeZone = timeZone
        comps.hour = hour
        comps.minute = minute
        comps.second = 0
        if let mo = month, let d = day {
            comps.year = curYear
            comps.month = mo
            comps.day = d
            guard var dt = cal.date(from: comps) else { return nil }
            if dt.timeIntervalSince(now) < -86400.0 * 30.0 {
                comps.year = curYear + 1
                if let nextYr = cal.date(from: comps) { dt = nextYr }
            }
            let delta = dt.timeIntervalSince(now)
            return (delta > -60.0 && delta <= 86400.0 * 30.0) ? dt : nil
        } else {
            let refDate = dayOffset != 0 ? (cal.date(byAdding: .day, value: dayOffset, to: now) ?? now) : now
            let rc = cal.dateComponents([.year, .month, .day], from: refDate)
            comps.year = rc.year
            comps.month = rc.month
            comps.day = rc.day
            guard var dt = cal.date(from: comps) else { return nil }
            if dayOffset == 0 && dt.timeIntervalSince(now) <= -60.0 {
                if let tomorrow = cal.date(byAdding: .day, value: 1, to: dt) { dt = tomorrow }
            }
            let delta = dt.timeIntervalSince(now)
            return (delta > -60.0 && delta <= 86400.0 * 7.0) ? dt : nil
        }
    }

    let nsText = trimmed as NSString
    let fullRange = NSRange(location: 0, length: nsText.length)
    func firstMatch(_ pattern: String) -> NSTextCheckingResult? {
        guard let re = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive]) else { return nil }
        return re.firstMatch(in: trimmed, options: [], range: fullRange)
    }
    func grp(_ m: NSTextCheckingResult, _ idx: Int) -> String? {
        guard idx < m.numberOfRanges else { return nil }
        let r = m.range(at: idx)
        guard r.location != NSNotFound else { return nil }
        return nsText.substring(with: r)
    }

    // 1) English: "25 December at 4:34 pm" / "25 Dec 16:34"
    if let m = firstMatch(#"\b(\d{1,2})\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(?:at\s+)?(\d{1,2}):(\d{2})(?:\s*(am|pm))?\b"#),
       let dStr = grp(m, 1), let d = Int(dStr),
       let moStr = grp(m, 2), let mo = monthMap[moStr.lowercased()],
       let hStr = grp(m, 3), let h = Int(hStr),
       let minStr = grp(m, 4), let min = Int(minStr),
       let dt = makeCandidate(month: mo, day: d, hour: h, minute: min, meridiem: grp(m, 5)) {
        return dt
    }

    // 2) English: "December 25 at 4:34 pm" / "Dec 25, 4:34 PM"
    if let m = firstMatch(#"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:,)?\s+(?:at\s+)?(\d{1,2}):(\d{2})(?:\s*(am|pm))?\b"#),
       let moStr = grp(m, 1), let mo = monthMap[moStr.lowercased()],
       let dStr = grp(m, 2), let d = Int(dStr),
       let hStr = grp(m, 3), let h = Int(hStr),
       let minStr = grp(m, 4), let min = Int(minStr),
       let dt = makeCandidate(month: mo, day: d, hour: h, minute: min, meridiem: grp(m, 5)) {
        return dt
    }

    // 3) Chinese explicit date: "12月25日 16:34" / "12月25日 下午4:34"
    if let m = firstMatch(#"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]\s*(上午|下午|晚上|凌晨)?\s*(\d{1,2}):(\d{2})"#),
       let moStr = grp(m, 1), let mo = Int(moStr),
       let dStr = grp(m, 2), let d = Int(dStr),
       let hStr = grp(m, 4), let h = Int(hStr),
       let minStr = grp(m, 5), let min = Int(minStr),
       let dt = makeCandidate(month: mo, day: d, hour: h, minute: min, meridiem: grp(m, 3)) {
        return dt
    }

    // 4) English/Chinese time-only with reset/available/恢复 context
    if let m = firstMatch(#"(?:resets?|available(?:\s+again)?|try\s+again|until|after)\s+(?:at\s+)?(\d{1,2}):(\d{2})(?:\s*(am|pm))?"#),
       let hStr = grp(m, 1), let h = Int(hStr),
       let minStr = grp(m, 2), let min = Int(minStr),
       let dt = makeCandidate(month: nil, day: nil, hour: h, minute: min, meridiem: grp(m, 3)) {
        return dt
    }
    if let m = firstMatch(#"(明天|明日|今天|今日)?\s*(上午|下午|晚上|凌晨)?\s*(\d{1,2}):(\d{2})\s*(?:恢复|重置|可用|解锁)"#),
       let hStr = grp(m, 3), let h = Int(hStr),
       let minStr = grp(m, 4), let min = Int(minStr) {
        let dayWord = grp(m, 1) ?? ""
        let offset = (dayWord == "明天" || dayWord == "明日") ? 1 : 0
        if let dt = makeCandidate(month: nil, day: nil, hour: h, minute: min, meridiem: grp(m, 2), dayOffset: offset) {
            return dt
        }
    }

    // 5) Relative duration: "in 2 hours 30 minutes" / "in 45 minutes" / "2小时30分钟后"
    if let m = firstMatch(#"\bin\s+(?:(\d+)\s*(?:hours?|hrs?|h)\s*)?(?:(\d+)\s*(?:minutes?|mins?|m))?"#) {
        let h = grp(m, 1).flatMap(Int.init) ?? 0
        let mins = grp(m, 2).flatMap(Int.init) ?? 0
        let sec = Double(h * 3600 + mins * 60)
        if sec >= 60.0 && sec <= 86400.0 * 7.0 {
            return now.addingTimeInterval(sec)
        }
    }
    if let m = firstMatch(#"(?:(\d+)\s*小时\s*)?(?:(\d+)\s*分钟)\s*后"#) {
        let h = grp(m, 1).flatMap(Int.init) ?? 0
        let mins = grp(m, 2).flatMap(Int.init) ?? 0
        let sec = Double(h * 3600 + mins * 60)
        if sec >= 60.0 && sec <= 86400.0 * 7.0 {
            return now.addingTimeInterval(sec)
        }
    }
    return nil
}

func formatLocalISO8601(_ date: Date, timeZone: TimeZone = .current) -> String {
    let fmt = ISO8601DateFormatter()
    fmt.timeZone = timeZone
    fmt.formatOptions = [.withInternetDateTime]
    return fmt.string(from: date)
}

func readExistingPreciseQuotaReset(nowTs: TimeInterval) -> (resetAt: String, expiresAt: TimeInterval)? {
    for path in quotaStateFilePaths() {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            continue
        }
        guard (obj["exhausted"] as? Bool) == true else { continue }
        let resetAt = (obj["reset_at"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let c1 = (obj["expires_at"] as? NSNumber)?.doubleValue ?? 0.0
        let c2 = (obj["cooldown_until"] as? NSNumber)?.doubleValue ?? 0.0
        let exp = max(c1, c2)
        if !resetAt.isEmpty && exp > nowTs {
            return (resetAt, exp)
        }
    }
    return nil
}

func syncDispatchQuotaState(exhausted: Bool, reason: String, resetDate: Date? = nil) {
    let now = Date()
    let nowTs = now.timeIntervalSince1970
    var untilTs = nowTs + 240.0 * 60.0
    var resetAtISO: String? = nil
    if exhausted {
        if let rd = resetDate, rd.timeIntervalSince1970 > nowTs {
            untilTs = rd.timeIntervalSince1970
            resetAtISO = formatLocalISO8601(rd)
        } else if let preserved = readExistingPreciseQuotaReset(nowTs: nowTs) {
            untilTs = preserved.expiresAt
            resetAtISO = preserved.resetAt
        }
    }
    var payload: [String: Any]
    if exhausted {
        payload = [
            "version": 1,
            "exhausted": true,
            "source": "gemini_allow",
            "reason": reason,
            "marked_at": nowTs,
            "expires_at": untilTs,
            "cooldown_until": untilTs
        ]
        if let rISO = resetAtISO {
            payload["reset_at"] = rISO
        }
    } else {
        payload = [
            "version": 1,
            "exhausted": false,
            "source": "gemini_allow",
            "reason": reason,
            "cleared_at": nowTs,
            "expires_at": 0.0,
            "cooldown_until": 0.0
        ]
    }
    if let jsonData = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted]) {
        for path in quotaStateFilePaths() {
            let dir = (path as NSString).deletingLastPathComponent
            if FileManager.default.fileExists(atPath: dir) {
                try? jsonData.write(to: URL(fileURLWithPath: path), options: .atomic)
                break
            }
        }
    }
    cachedExternalQuotaPaused = exhausted
    lastQuotaStateCheck = now

    let guardPath = home + "/.local/bin/gemini-dispatch-guard"
    guard FileManager.default.isExecutableFile(atPath: guardPath) else { return }
    let guardResetISO = resetAtISO
    DispatchQueue.global(qos: .utility).async {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: guardPath)
        if exhausted {
            var args = ["quota-mark", "--exhausted", "--source", "gemini_allow", "--reason", reason]
            if let rISO = guardResetISO {
                args += ["--reset-at", rISO]
            } else {
                args += ["--cooldown-minutes", "240"]
            }
            proc.arguments = args
        } else {
            proc.arguments = ["quota-clear"]
        }
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
            proc.waitUntilExit()
        } catch {
            // Keep gemini-allow independent if guard fails to spawn
        }
    }
}

func startLimitResumeEpoch(probe: Bool) {
    limitResumeEpoch += 1
    limitResumePending = true
    limitResumeProbeOnly = probe
    limitResumeUntil = Date().addingTimeInterval(TimeInterval(limitResumeWindowMin) * 60)
    limitResumeLoadTries.removeAll()
    limitResumeSentThisEpoch = 0
    lastLimitProbe = Date()
    if !probe {
        continueAttempts = continueAttempts.filter { !$0.key.hasPrefix("limit|") }
    }
    log("LIMIT 恢复巡检开始 epoch=\(limitResumeEpoch) probe=\(probe ? 1 : 0) stalled=\(limitStalled.count)")
}

func noteLimitStall(_ scan: WindowScan, key: String) {
    guard scan.denyIsQuota else { return }
    let now = Date()
    if isIgnoreQuotaRuntimeEnabled(now: now) {
        logQuotaIgnoreThrottled(reason: "AX quota banner [\(key.prefix(40))]", now: now)
        return
    }
    let wasPaused = now < axQuotaLimitedUntil
    axQuotaLimitedUntil = now.addingTimeInterval(300)
    let parsedReset = parseQuotaResetDate(from: scan.quotaBannerText, now: now)
    let needsResetUpgrade = (parsedReset != nil) && (readExistingPreciseQuotaReset(nowTs: now.timeIntervalSince1970) == nil)
    if !wasPaused || needsResetUpgrade {
        let resetNote = parsedReset.map { " (reset_at=\(formatLocalISO8601($0)))" } ?? ""
        log("LIMIT_PAUSE 检测到限额横幅 [\(key.prefix(50))]\(resetNote)，暂停所有自动重试与巡检")
        syncDispatchQuotaState(
            exhausted: true,
            reason: "gemini_allow: AX quota banner [\(key.prefix(40))]\(resetNote)",
            resetDate: parsedReset
        )
    }
    guard limitResumeEnabled, isLimitResumeAllowedTitle(key) else { return }
    if limitStalled[key] == nil {
        limitStalled[key] = now
        log("LIMIT 记录停滞会话 [\(key.prefix(50))]（限额横幅）")
    }
}
var lastGlobalContinueTime: Date = .distantPast
var lastDraftSkipLog: [String: Date] = [:]
var lastFailDiagLog: [String: Date] = [:]
var autoTagIdleSince: [String: Date] = [:]
var autoTagInspectedConv: [String: Date] = [:]
var autoTagUnloadedRetryCount: [String: Int] = [:]
let autoTagNegativeCooldownSec: TimeInterval = 120

enum ContinueMode {
    case error
    case limitResume
    case autoTag
}

// mode:
//   .error       = 断连/报错续命
//   .limitResume = 限额恢复后的续命（允许「限额横幅」类 deny）
//   .autoTag     = [进行中] + [Auto] 会话空闲后自动续命（即使无报错文本也继续）
@discardableResult
func tryAutoContinue(window: AXUIElement, scan: WindowScan, pid: Int32, sessionKey: String, tag: String, mode: ContinueMode = .error) -> Bool {
    guard !scan.isStreaming else { return false }
    let reason: String
    switch mode {
    case .error:
        guard autoContinueEnabled,
              let r = scan.errorReason,
              !scan.hasDenyError else { return false }
        reason = r
    case .limitResume:
        guard limitResumeEnabled else { return false }
        if scan.hasDenyError && !scan.denyIsQuota { return false }
        guard scan.denyIsQuota || scan.errorReason != nil else { return false }
        reason = scan.errorReason ?? "limit:quota-banner"
    case .autoTag:
        guard isAutoTagRuntimeEnabled(),
              !scan.hasDenyError,
              !diagTailer.quotaMonitor.limited,
              scan.textRowsChecked > 0 else { return false }
        reason = scan.errorReason ?? "auto:idle"
    }

    let liveWinTitle = str(window, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    let isGenericWinTitle = liveWinTitle.isEmpty || liveWinTitle.caseInsensitiveCompare("Gemini") == .orderedSame
    let titleAllowed: Bool
    switch mode {
    case .error:
        titleAllowed = isAutoContinueAllowedTitle(sessionKey) && (isGenericWinTitle || isAutoContinueAllowedTitle(liveWinTitle))
    case .limitResume:
        titleAllowed = isLimitResumeAllowedTitle(sessionKey) && (isGenericWinTitle || isLimitResumeAllowedTitle(liveWinTitle))
    case .autoTag:
        titleAllowed = isAutoTagAllowedTitle(sessionKey) && (isGenericWinTitle || isAutoTagAllowedTitle(liveWinTitle))
    }
    guard titleAllowed else { return false }

    let attemptKey: String
    let sendText: String
    let maxRetries: Int
    let cooldownSec: Int
    let globalGapSec: TimeInterval
    let modeLabel: String
    switch mode {
    case .error:
        attemptKey = sessionKey
        sendText = autoContinueText
        maxRetries = autoContinueMaxRetries
        cooldownSec = autoContinueCooldownSec
        globalGapSec = 10.0
        modeLabel = "断连"
    case .limitResume:
        attemptKey = "limit|" + sessionKey
        sendText = limitResumeText
        maxRetries = limitResumeMaxPerSession
        cooldownSec = 30
        globalGapSec = TimeInterval(max(limitResumeGapSec, 0))
        modeLabel = "限额恢复"
    case .autoTag:
        attemptKey = "auto|" + sessionKey
        sendText = autoTagContinueText
        maxRetries = autoTagMaxRetries
        cooldownSec = autoTagCooldownSec
        globalGapSec = 10.0
        modeLabel = "[Auto]"
    }

    let now = Date()
    if now.timeIntervalSince(lastGlobalContinueTime) < globalGapSec { return false }

    if var att = continueAttempts[attemptKey] {
        if maxRetries > 0 && att.count >= maxRetries {
            if !att.loggedLimit {
                att.loggedLimit = true
                continueAttempts[attemptKey] = att
                log("CONTINUE 达上限 [\(sessionKey.prefix(50))] (count=\(att.count))，暂停对该会话\(modeLabel)自动续命")
            }
            return false
        }
        if now.timeIntervalSince(att.lastTime) < TimeInterval(cooldownSec) {
            return false
        }
    }

    var composerBlockedByUserDraft = false
    var inputSettable = false
    var foundSend = false
    if let inputEl = scan.composerInput {
        inputSettable = isAttributeSettable(inputEl, "AXValue")
    }
    if let inputEl = scan.composerInput, inputSettable {
        let curVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        let placeholder = str(inputEl, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if !curVal.isEmpty && curVal != placeholder {
            composerBlockedByUserDraft = true
            let lastLog = lastDraftSkipLog[sessionKey] ?? .distantPast
            if now.timeIntervalSince(lastLog) >= 30.0 {
                lastDraftSkipLog[sessionKey] = now
                log("CONTINUE 跳过 [\(sessionKey.prefix(50))]：输入框非空（避免覆盖用户输入）")
            }
            return false
        }

        let setErr = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, sendText as CFTypeRef)
        if setErr == .success {
            Thread.sleep(forTimeInterval: 0.15)
            let afterVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
            if afterVal == sendText {
                var sendBtn: AXUIElement? = nil
                let pollDelays: [TimeInterval] = [0.0, 0.20, 0.30]
                for delay in pollDelays {
                    if delay > 0 { Thread.sleep(forTimeInterval: delay) }
                    if let btn = findEnabledSendButton(in: window) {
                        sendBtn = btn
                        break
                    }
                }
                if sendBtn == nil, let sb = scan.sendButton, isElementEnabled(sb) {
                    sendBtn = sb
                }
                if let sendBtn = sendBtn {
                    foundSend = true
                    let sendId = str(sendBtn, "AXIdentifier")
                    let sendDesc = str(sendBtn, "AXDescription")
                    let pressErr = AXUIElementPerformAction(sendBtn, "AXPress" as CFString)
                    Thread.sleep(forTimeInterval: 0.40)
                    let postSendVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
                    let startedStreaming = isStopButtonPresent(in: window)
                    let delivered = (postSendVal.isEmpty || postSendVal != sendText || startedStreaming) && postSendVal != sendText
                    if delivered {
                        let nextCount = (continueAttempts[attemptKey]?.count ?? 0) + 1
                        continueAttempts[attemptKey] = ContinueAttempt(lastTime: Date(), count: nextCount, loggedLimit: false)
                        lastGlobalContinueTime = Date()
                        autoTagIdleSince.removeValue(forKey: sessionKey)
                        let capStr = maxRetries > 0 ? "\(maxRetries)" : "∞"
                        log("CONTINUE[发消息][\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) text=[\(sendText)] -> ok (\(nextCount)/\(capStr))")
                        if mode == .limitResume {
                            limitResumeSentThisEpoch += 1
                            limitStalled.removeValue(forKey: sessionKey)
                            log("LIMIT_RESUME 已续命 [\(sessionKey.prefix(50))] reason=\(reason)")
                        } else if mode == .autoTag {
                            log("AUTO_CONTINUE 已继续 [\(sessionKey.prefix(50))] reason=\(reason)")
                        }
                        return true
                    }
                    log("CONTINUE 提交未生效[\(tag)] [\(sessionKey.prefix(50))] pressErr=\(pressErr.rawValue) postVal=[\(postSendVal.prefix(40))] streaming=\(startedStreaming) sendId=[\(sendId)] sendDesc=[\(sendDesc)]")
                }
            }
            _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
        }
    }

    if !composerBlockedByUserDraft, let retryBtn = scan.retryButton, isElementEnabled(retryBtn) {
        let rErr = AXUIElementPerformAction(retryBtn, "AXPress" as CFString)
        let nextCount = (continueAttempts[attemptKey]?.count ?? 0) + 1
        continueAttempts[attemptKey] = ContinueAttempt(lastTime: Date(), count: nextCount, loggedLimit: false)
        lastGlobalContinueTime = Date()
        autoTagIdleSince.removeValue(forKey: sessionKey)
        let capStr = maxRetries > 0 ? "\(maxRetries)" : "∞"
        log("CONTINUE[重试][\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) -> \(rErr == .success ? "ok" : "err(\(rErr.rawValue))") (\(nextCount)/\(capStr))")
        if mode == .limitResume && rErr == .success {
            limitResumeSentThisEpoch += 1
            limitStalled.removeValue(forKey: sessionKey)
            log("LIMIT_RESUME 已续命 [\(sessionKey.prefix(50))] reason=\(reason)(重试)")
        } else if mode == .autoTag && rErr == .success {
            log("AUTO_CONTINUE 已继续 [\(sessionKey.prefix(50))] reason=\(reason)(重试)")
        }
        return true
    }

    let lastDiag = lastFailDiagLog[sessionKey] ?? .distantPast
    if now.timeIntervalSince(lastDiag) >= 60.0 {
        lastFailDiagLog[sessionKey] = now
        log("CONTINUE 未能发送 [\(sessionKey.prefix(50))] reason=\(reason) hasInput=\(scan.composerInput != nil) settable=\(inputSettable) hasSend=\(foundSend) hasRetry=\(scan.retryButton != nil)")
    }

    return false
}

// 手机远程指令触发 [管理] Tab 客户端重连上线状态
enum ReconnectAttemptOutcome: Equatable {
    case sent
    case noTrigger
    case suppressed(String)
    case transientSendFailed(String)

    var didSend: Bool { self == .sent }
    var isTransientFailure: Bool {
        if case .transientSendFailed = self { return true }
        return false
    }
    var isCooldownSuppressed: Bool { self == .suppressed("cooldown") }
}

var lastHandledReconnectSig: [String: String] = [:]
var reconnectAttempts: [String: Date] = [:]
var seenBootReconnectBaseline: [String: String] = [:]
var pendingRemoteReconnectConvIds: Set<String> = []
var pendingRemoteReconnectSince: [String: Date] = [:]
var pendingAssistantReconnectConvIds: Set<String> = []
var pendingAssistantReconnectSince: [String: Date] = [:]
var pendingReconnectLastArmedAt: [String: Date] = [:]
var lastSidebarScrollForReconnectAt: [String: Date] = [:]
var lastDeepLinkReconnectAt: [String: Date] = [:]
var deepLinkReconnectAttempts: [String: Int] = [:]
var lastStuckReconnectRestartAt: Date = .distantPast
var stuckReconnectRestartedWatermark: [String: String] = [:]
var stuckReconnectBypassBootBaselineCids: Set<String> = []

func hasStuckReconnectBypassBootBaseline(
    for sidebarId: String?,
    aliases: Set<String>,
    bypassCids: Set<String>
) -> Bool {
    if let sid = sidebarId, !sid.isEmpty, bypassCids.contains(sid) {
        return true
    }
    return aliases.contains(where: { bypassCids.contains($0) })
}
var lastSqlActivityAtBySid: [String: Date] = [:]
var lastZombieStopClearAt: [String: Date] = [:]
var prevIgnoreQuotaLogged: Bool? = nil
var lastQuotaStateResyncAt: Date = .distantPast
var lastRemoteReconnectInspect: [String: Date] = [:]
var remoteReconnectUnloadedRetry: [String: Int] = [:]
var lastSeenReconnectSqlProgress: [String: (lastUpdatedTime: Double, maxMsgIdx: Int)] = [:]
var lastAllowPressByConvId: [String: Date] = [:]
var lastAnyAllowPressAt: Date = .distantPast
var lastReconnectDiagLog: [String: Date] = [:]

func isRecentAllowSelfEcho(
    sidebarId: String,
    byteSize: Int,
    now: Date = Date(),
    byConv: [String: Date] = lastAllowPressByConvId,
    lastAny: Date = lastAnyAllowPressAt
) -> Bool {
    if let ts = byConv[sidebarId], now.timeIntervalSince(ts) <= 25.0, (188...197).contains(byteSize) {
        return true
    }
    if now.timeIntervalSince(lastAny) <= 10.0, (188...197).contains(byteSize) {
        return true
    }
    return false
}

func shouldStopRescanOnContentLoaded(
    hasComposerInput: Bool,
    hasScrollToBottom: Bool,
    hasErrorOrReconnect: Bool,
    isStreaming: Bool,
    hasDenyError: Bool,
    textRowsChecked: Int,
    latestUserTextEmpty: Bool,
    didScrollThisPass: Bool
) -> Bool {
    guard hasComposerInput, !hasScrollToBottom else { return false }
    if hasErrorOrReconnect || isStreaming || hasDenyError { return true }
    if didScrollThisPass { return false }
    return textRowsChecked > 0 || !latestUserTextEmpty
}

func isReconnectInspectContentReady(
    matchedTarget: Bool,
    hasComposerInput: Bool,
    hasScrollToBottom: Bool,
    hasDenyError: Bool,
    latestUserText: String,
    latestAssistantText: String,
    textRowsChecked: Int,
    assistantReconnectReason: String?,
    expectsAssistantTurn: Bool
) -> Bool {
    guard matchedTarget else { return false }
    if hasDenyError { return true }
    guard hasComposerInput, !hasScrollToBottom else { return false }
    if assistantReconnectReason != nil { return true }
    if expectsAssistantTurn {
        return !latestAssistantText.isEmpty || textRowsChecked > 0
    }
    return !latestUserText.isEmpty || !latestAssistantText.isEmpty || textRowsChecked > 0
}

func computePostScrollRescanBudget(deadlineRemaining: TimeInterval) -> TimeInterval {
    return max(1.6, min(2.2, deadlineRemaining))
}

func shouldClickScrollToBottomInRescan(
    isStreaming: Bool,
    allowButtonsEmpty: Bool,
    hasErrorReason: Bool,
    hasAssistantReconnectReason: Bool,
    autoScrollCount: Int
) -> Bool {
    guard allowButtonsEmpty else { return false }
    if isStreaming {
        return autoScrollCount < 1
    }
    return !hasErrorReason && !hasAssistantReconnectReason && autoScrollCount < 2
}

func reconnectMaxUnloadedRetries(
    prio: Int,
    matchedTarget: Bool,
    textRowsChecked: Int,
    latestUserTextEmpty: Bool,
    isStreaming: Bool,
    hasDenyError: Bool
) -> Int {
    if matchedTarget && textRowsChecked == 0 && latestUserTextEmpty && !isStreaming && !hasDenyError {
        return 6
    }
    return prio == 0 ? 4 : 2
}

func resetUnloadedRetryIfWatermarkAdvanced(
    cid: String,
    lastUpdatedTime: Double,
    maxMsgIdx: Int,
    lastProgress: inout [String: (lastUpdatedTime: Double, maxMsgIdx: Int)],
    unloadedRetry: inout [String: Int]
) -> Bool {
    let cur = (lastUpdatedTime: lastUpdatedTime, maxMsgIdx: maxMsgIdx)
    defer { lastProgress[cid] = cur }
    guard let prev = lastProgress[cid] else { return false }
    if cur.lastUpdatedTime > prev.lastUpdatedTime || cur.maxMsgIdx > prev.maxMsgIdx {
        unloadedRetry.removeValue(forKey: cid)
        return true
    }
    return false
}

func selectCrossWindowReconnectPriority(
    rowInProgress: Bool,
    isTerminalChat: Bool,
    hasShortTurnEvent: Bool,
    hasAssistWakeupEvent: Bool,
    watermarkEligible: Bool,
    hasBadge: Bool,
    hasReconnectWatermark: Bool,
    recentStreamDefer: Bool,
    isProtectedMgmt: Bool = false,
    sqlIdleSec: TimeInterval? = nil,
    staleMgmtInProgressSec: TimeInterval = 45.0,
    staleShortTurnInProgressSec: TimeInterval = 20.0
) -> Int? {
    if rowInProgress {
        guard !isTerminalChat, !recentStreamDefer, let idle = sqlIdleSec else {
            return nil
        }
        if hasShortTurnEvent && idle >= staleShortTurnInProgressSec {
            return 0
        }
        if isProtectedMgmt && (hasShortTurnEvent || hasAssistWakeupEvent) && idle >= staleMgmtInProgressSec {
            return 0
        }
        return nil
    }
    if hasShortTurnEvent && !recentStreamDefer {
        return 0
    } else if hasAssistWakeupEvent && !recentStreamDefer {
        return 0
    } else if !isTerminalChat && watermarkEligible && !recentStreamDefer && (hasBadge || hasReconnectWatermark) {
        return hasBadge ? 0 : 1
    }
    return nil
}

func shouldDeferClearingCurrentWindowReconnect(
    hasPendingRec: Bool,
    armedAt: Date?,
    now: Date,
    minSettleSec: TimeInterval = 2.5
) -> Bool {
    guard hasPendingRec, let armed = armedAt else { return false }
    return now.timeIntervalSince(armed) < minSettleSec
}

func canonicalReconnectSidebarId(
    _ sid: String,
    watermarks: [String: ConversationWatermark] = [:],
    robinToSidebarId: [String: String] = [:]
) -> String {
    if let wm = watermarks[sid], !wm.chatUuid.isEmpty {
        return preferredSidebarIdForChat(uuid: wm.chatUuid, robinId: wm.robinId)
    }
    let prefix = "sidebar.conversation."
    if sid.hasPrefix(prefix) {
        let raw = String(sid.dropFirst(prefix.count))
        if let mapped = robinToSidebarId[raw], !mapped.isEmpty {
            return mapped
        }
    }
    return sid
}

func aliasReconnectSidebarIds(
    for sid: String,
    watermarks: [String: ConversationWatermark] = [:],
    robinToSidebarId: [String: String] = [:]
) -> Set<String> {
    let canon = canonicalReconnectSidebarId(sid, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
    var out: Set<String> = [sid, canon]
    for wm in [watermarks[sid], watermarks[canon]].compactMap({ $0 }) {
        if !wm.chatUuid.isEmpty { out.insert("sidebar.conversation.\(wm.chatUuid)") }
        if !wm.robinId.isEmpty { out.insert("sidebar.conversation.\(wm.robinId)") }
    }
    return out
}

func shouldScrollSidebarForPendingReconnect(
    selectedReconnectNil: Bool,
    pendingCids: Set<String>,
    visibleCids: Set<String>,
    currentSid: String?,
    lastScrollByCid: [String: Date],
    now: Date,
    cooldownSec: TimeInterval = 25.0,
    watermarks: [String: ConversationWatermark] = [:],
    robinToSidebarId: [String: String] = [:]
) -> String? {
    guard selectedReconnectNil else { return nil }
    let canonVisible = Set(visibleCids.map {
        canonicalReconnectSidebarId($0, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
    })
    let canonCurrent = currentSid.map {
        canonicalReconnectSidebarId($0, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
    }
    var seenCanon = Set<String>()
    var canonCandidates: [String] = []
    for raw in pendingCids.sorted() {
        let canon = canonicalReconnectSidebarId(raw, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
        if seenCanon.insert(canon).inserted {
            canonCandidates.append(canon)
        }
    }
    for cid in canonCandidates.sorted() {
        if let cur = canonCurrent, cid == cur { continue }
        if canonVisible.contains(cid) { continue }
        let aliases = aliasReconnectSidebarIds(for: cid, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
        if aliases.contains(where: { a in
            lastScrollByCid[a].map { now.timeIntervalSince($0) < cooldownSec } ?? false
        }) {
            continue
        }
        return cid
    }
    return nil
}

func buildGeminiConversationDeepLinkURL(sidebarId: String, stripCPrefix: Bool = false) -> URL? {
    let prefix = "sidebar.conversation."
    var convId = sidebarId.hasPrefix(prefix) ? String(sidebarId.dropFirst(prefix.count)) : sidebarId
    if stripCPrefix && convId.hasPrefix("c_") {
        convId = String(convId.dropFirst(2))
    }
    guard convId.count >= 8 && convId.count <= 64 else { return nil }
    let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
    guard convId.unicodeScalars.allSatisfy({ allowed.contains($0) }) else { return nil }
    return URL(string: "googlegemini://conversation/\(convId)")
}

func selectOffSidebarDeepLinkCandidate(
    pendingRemoteCids: Set<String>,
    pendingAssistantCids: Set<String>,
    visibleCids: Set<String>,
    currentSid: String?,
    lastAttemptByCid: [String: Date],
    attemptCountByCid: [String: Int],
    watermarks: [String: ConversationWatermark] = [:],
    robinToSidebarId: [String: String] = [:],
    now: Date,
    cooldownSec: TimeInterval = 45.0,
    maxAttempts: Int = 2,
    inProgressCids: Set<String> = []
) -> String? {
    let canonVisible = Set(visibleCids.map {
        canonicalReconnectSidebarId($0, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
    })
    let canonInProgress = Set(inProgressCids.map {
        canonicalReconnectSidebarId($0, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
    })
    let canonCurrent = currentSid.map {
        canonicalReconnectSidebarId($0, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
    }
    var ordered: [String] = []
    var seen = Set<String>()
    for raw in pendingRemoteCids.sorted() {
        let canon = canonicalReconnectSidebarId(raw, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
        if seen.insert(canon).inserted { ordered.append(canon) }
    }
    for raw in pendingAssistantCids.sorted() {
        let canon = canonicalReconnectSidebarId(raw, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
        if seen.insert(canon).inserted { ordered.append(canon) }
    }
    for cid in ordered {
        if let cur = canonCurrent, cid == cur { continue }
        if canonVisible.contains(cid) { continue }
        if canonInProgress.contains(cid) { continue }
        guard buildGeminiConversationDeepLinkURL(sidebarId: cid) != nil else { continue }
        let aliases = aliasReconnectSidebarIds(for: cid, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
        if aliases.contains(where: { (attemptCountByCid[$0] ?? 0) >= maxAttempts }) { continue }
        if aliases.contains(where: { a in
            lastAttemptByCid[a].map { now.timeIntervalSince($0) < cooldownSec } ?? false
        }) {
            continue
        }
        return cid
    }
    return nil
}

func isDeepLinkSwitchMatched(
    targetCid: String,
    prevWinTitle: String,
    prevSelSid: String?,
    newWinTitle: String,
    newSelSid: String?,
    watermarks: [String: ConversationWatermark] = [:],
    robinToSidebarId: [String: String] = [:]
) -> Bool {
    let canonTarget = canonicalReconnectSidebarId(targetCid, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
    if let ns = newSelSid, !ns.isEmpty {
        let canonNewSel = canonicalReconnectSidebarId(ns, watermarks: watermarks, robinToSidebarId: robinToSidebarId)
        if canonNewSel == canonTarget { return true }
    }
    let normNew = normalizeSessionKey(newWinTitle)
    let normPrev = normalizeSessionKey(prevWinTitle)
    if !normNew.isEmpty && normNew.caseInsensitiveCompare("Gemini") != .orderedSame && normNew != normPrev {
        return true
    }
    return false
}

func currentUserHIDIdleSeconds() -> TimeInterval {
    let anyInput = CGEventType(rawValue: UInt32.max)!
    return CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyInput)
}

func shouldBlockCrossChatForDraft(
    hasDraft: Bool,
    isSelectedExistingConversation: Bool,
    isGeminiFrontmost: Bool,
    userHIDIdleSec: TimeInterval,
    activeTypingGraceSec: TimeInterval = 20.0
) -> Bool {
    guard hasDraft else { return false }
    if !isSelectedExistingConversation { return true }
    if isGeminiFrontmost && userHIDIdleSec < activeTypingGraceSec { return true }
    return false
}

func openGeminiConversationDeepLinkInBackground(
    url: URL,
    app: NSRunningApplication,
    axApp: AXUIElement,
    window: AXUIElement
) -> Bool {
    let snapshot = captureDesktopSnapshotAX(app: app, window: window)
    let cfg = NSWorkspace.OpenConfiguration()
    cfg.activates = false
    cfg.hides = false
    cfg.addsToRecentItems = false
    let sem = DispatchSemaphore(value: 0)
    var openOk = false
    NSWorkspace.shared.open(url, configuration: cfg) { _, err in
        openOk = (err == nil)
        sem.signal()
    }
    _ = sem.wait(timeout: .now() + 2.0)
    if snapshot.prevNonGeminiApp != nil {
        usleep(80_000)
        if let frontNow = NSWorkspace.shared.frontmostApplication,
           frontNow.processIdentifier == app.processIdentifier || targetBundleIds.contains(frontNow.bundleIdentifier ?? "") {
            restoreDesktopSnapshotAX(snapshot, app: app, axApp: axApp, window: window)
        }
    }
    return openOk
}

enum StuckReconnectKind: Equatable {
    case blankZeroState
    case unreachableOffSidebar
}

func shouldAutoRestartGeminiForStuckReconnect(
    enabled: Bool,
    kind: StuckReconnectKind,
    isRemotePending: Bool,
    isAssistantPending: Bool = false,
    isTerminalTitle: Bool,
    isAllowedTitle: Bool,
    failureCount: Int,
    threshold: Int,
    watermarkToken: String,
    lastRestartedWatermark: String?,
    now: Date,
    lastGlobalRestartAt: Date,
    remoteRestartLastEpoch: Double,
    globalCooldownSec: TimeInterval = 300.0,
    dispatchBusy: Bool = false
) -> Bool {
    let hasEligiblePending = (kind == .blankZeroState) ? (isRemotePending || isAssistantPending) : isRemotePending
    guard enabled, hasEligiblePending, !isTerminalTitle, !dispatchBusy else { return false }
    if kind == .blankZeroState {
        guard isAllowedTitle else { return false }
    }
    guard failureCount >= max(2, threshold) else { return false }
    guard !watermarkToken.isEmpty, lastRestartedWatermark != watermarkToken else { return false }
    guard now.timeIntervalSince(lastGlobalRestartAt) >= globalCooldownSec else { return false }
    if remoteRestartLastEpoch > 0 && (now.timeIntervalSince1970 - remoteRestartLastEpoch) < globalCooldownSec {
        return false
    }
    return true
}

func hasZombieStreamStopCandidate(
    latestAssistantHasCompletedFooter: Bool,
    streamingAssistantReconnectReason: String?
) -> Bool {
    guard let reason = streamingAssistantReconnectReason, !reason.isEmpty else { return false }
    if latestAssistantHasCompletedFooter { return true }
    return reason.hasPrefix("assistant:standalone-reconnect |")
}

func shouldClearZombieStreamStopButton(
    isStreaming: Bool,
    hasStopButton: Bool,
    latestAssistantHasCompletedFooter: Bool,
    streamingAssistantReconnectReason: String?,
    hasUserDraft: Bool,
    allowButtonsEmpty: Bool,
    hasDenyError: Bool,
    sqlIdleSec: TimeInterval?,
    minIdleSec: TimeInterval = 30.0,
    noFooterStandaloneMinIdleSec: TimeInterval = 90.0,
    now: Date,
    lastClearAt: Date?,
    cooldownSec: TimeInterval = 45.0
) -> Bool {
    guard isStreaming,
          hasStopButton,
          hasZombieStreamStopCandidate(
              latestAssistantHasCompletedFooter: latestAssistantHasCompletedFooter,
              streamingAssistantReconnectReason: streamingAssistantReconnectReason
          ),
          !hasUserDraft,
          allowButtonsEmpty,
          !hasDenyError else {
        return false
    }
    let requiredIdle = latestAssistantHasCompletedFooter ? minIdleSec : max(minIdleSec, noFooterStandaloneMinIdleSec)
    guard let idle = sqlIdleSec, idle >= requiredIdle else {
        return false
    }
    if let prev = lastClearAt, now.timeIntervalSince(prev) < cooldownSec {
        return false
    }
    return true
}

func isReconnectTargetAlreadySelectedInWindow(
    targetCid: String,
    targetRk: String,
    selectedSidebarId: String?,
    windowTitle: String
) -> Bool {
    if !targetCid.isEmpty, let selId = selectedSidebarId, selId == targetCid {
        return true
    }
    let normWin = windowTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    let normTarget = targetRk.trimmingCharacters(in: .whitespacesAndNewlines)
    if !normTarget.isEmpty, !normWin.isEmpty, normWin != "Gemini", normWin == normTarget {
        return true
    }
    return false
}

func logReconnectDiagThrottled(sessionKey: String, tag: String, prefixLabel: String, reason: String) {
    let now = Date()
    let k = "\(prefixLabel)|\(sessionKey)|\(reason)"
    let prev = lastReconnectDiagLog[k] ?? .distantPast
    guard now.timeIntervalSince(prev) >= 30.0 else { return }
    lastReconnectDiagLog[k] = now
    log("\(prefixLabel) 跳过[\(tag)] [\(sessionKey.prefix(50))] \(reason)")
}

@discardableResult
func tryRemoteReconnect(window: AXUIElement, scan: WindowScan, pid: Int32, sessionKey: String, sidebarId: String?, tag: String, bypassBootBaseline: Bool = false) -> ReconnectAttemptOutcome {
    _ = pid
    guard remoteReconnectEnabled,
          !scan.isStreaming,
          scan.allowButtons.isEmpty,
          !scan.hasDenyError else { return .suppressed("guard") }

    let liveWinTitle = str(window, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    let isGenericAppWinTitle = liveWinTitle.caseInsensitiveCompare("Gemini") == .orderedSame
    guard isRemoteReconnectAllowedTitle(sessionKey),
          (liveWinTitle.isEmpty || isGenericAppWinTitle || isRemoteReconnectAllowedTitle(liveWinTitle)) else { return .suppressed("title") }

    let normalizedUserText = scan.latestUserText.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !normalizedUserText.isEmpty else { return .noTrigger }

    let resolvedSid = sidebarId ?? scan.selectedSidebarId ?? metaObserver.titleKeyToSidebarId[sessionKey]
    let sidAliasesForBoot: Set<String> = resolvedSid.map {
        aliasReconnectSidebarIds(
            for: $0,
            watermarks: metaObserver.watermarksBySidebarId,
            robinToSidebarId: metaObserver.robinToSidebarId
        )
    } ?? []
    let effectiveBypassBoot = bypassBootBaseline || hasStuckReconnectBypassBootBaseline(
        for: resolvedSid,
        aliases: sidAliasesForBoot,
        bypassCids: stuckReconnectBypassBootBaselineCids
    )
    let knownMsgIdx = resolvedSid.flatMap { metaObserver.latestMsgIdxBySidebarId[$0] } ?? -1
    let shortMsgIdx = resolvedSid.flatMap { metaObserver.watermarksBySidebarId[$0]?.latestShortUserTurnIdx } ?? knownMsgIdx
    let bootMaxIdx = resolvedSid.flatMap { metaObserver.bootMaxMsgIdxBySidebarId[$0] }
    let reindexEpoch = resolvedSid.flatMap { metaObserver.reindexEpochBySidebarId[$0] } ?? 0
    let reindexSuffix = reindexEpoch > 0 ? "#\(reindexEpoch)" : ""
    let curUpd = resolvedSid.flatMap { metaObserver.watermarksBySidebarId[$0]?.lastUpdatedTime }
    let bootUpd = resolvedSid.flatMap { metaObserver.bootLastUpdatedBySidebarId[$0] }
    let hasNewerLastUpdated = (curUpd != nil && bootUpd != nil && curUpd! > bootUpd! + 0.5)
    let idxPart = (shortMsgIdx == -1 && hasNewerLastUpdated)
        ? "meta:\(Int(((curUpd ?? 0) * 10.0).rounded()))"
        : "\(shortMsgIdx)\(reindexSuffix)"
    let sig = "\(scan.latestUserIdent)|\(normalizedUserText)|\(idxPart)"

    // 无 store 映射时，记录进程启动后首次看到的用户消息文本作为基线，避免重启回放历史消息
    let isFirstUnmappedSight = !effectiveBypassBoot && (bootMaxIdx == nil && knownMsgIdx == -1 && !hasNewerLastUpdated && seenBootReconnectBaseline[sessionKey] == nil)
    if isFirstUnmappedSight {
        seenBootReconnectBaseline[sessionKey] = normalizedUserText
        lastHandledReconnectSig[sessionKey] = sig
        return .suppressed("firstUnmappedSight")
    }
    if seenBootReconnectBaseline[sessionKey] == nil {
        seenBootReconnectBaseline[sessionKey] = normalizedUserText
    }

    guard let trigger = matchRemoteReconnectTrigger(latestUserText: normalizedUserText, latestUserIdent: scan.latestUserIdent) else {
        return .noTrigger
    }

    // 启动历史基线保护：若该会话在启动前已有历史消息且尚未产生新的短用户回合，记录基线不触发
    if !effectiveBypassBoot, let bootIdx = bootMaxIdx, shortMsgIdx <= bootIdx, !hasNewerLastUpdated {
        if lastHandledReconnectSig[sessionKey] != sig {
            lastHandledReconnectSig[sessionKey] = sig
        }
        logReconnectDiagThrottled(sessionKey: sessionKey, tag: tag, prefixLabel: "RECONNECT", reason: "trigger=\(trigger) reason=bootBaseline(short=\(shortMsgIdx)<=boot=\(bootIdx))")
        return .suppressed("bootBaseline")
    }

    if lastHandledReconnectSig[sessionKey] == sig {
        logReconnectDiagThrottled(sessionKey: sessionKey, tag: tag, prefixLabel: "RECONNECT", reason: "trigger=\(trigger) reason=dupSig(\(sig.prefix(40)))")
        return .suppressed("dupSig")
    }

    let now = Date()
    if let lastAt = reconnectAttempts[sessionKey], now.timeIntervalSince(lastAt) < TimeInterval(remoteReconnectCooldownSec) {
        let rem = max(1, Int(Double(remoteReconnectCooldownSec) - now.timeIntervalSince(lastAt)))
        logReconnectDiagThrottled(sessionKey: sessionKey, tag: tag, prefixLabel: "RECONNECT", reason: "trigger=\(trigger) reason=cooldown(\(rem)s)")
        return .suppressed("cooldown")
    }

    guard let inputEl = scan.composerInput, isAttributeSettable(inputEl, "AXValue") else {
        log("RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) hasInput=\(scan.composerInput != nil) settable=\(scan.composerInput != nil ? isAttributeSettable(scan.composerInput!, "AXValue") : false)")
        return .transientSendFailed("inputUnavailable")
    }
    let curVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
    let placeholder = str(inputEl, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
    if !curVal.isEmpty && curVal != placeholder {
        let lastLog = lastDraftSkipLog[sessionKey] ?? .distantPast
        if now.timeIntervalSince(lastLog) >= 30.0 {
            lastDraftSkipLog[sessionKey] = now
            log("RECONNECT 跳过 [\(sessionKey.prefix(50))]：输入框非空（避免覆盖用户输入）")
        }
        return .suppressed("draft")
    }

    let sendText = remoteReconnectText.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !sendText.isEmpty else { return .suppressed("emptySendText") }

    let setErr = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, sendText as CFTypeRef)
    if setErr == .success {
        Thread.sleep(forTimeInterval: 0.15)
        let afterVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if afterVal == sendText {
            var sendBtn: AXUIElement? = nil
            let pollDelays: [TimeInterval] = [0.0, 0.20, 0.30]
            for delay in pollDelays {
                if delay > 0 { Thread.sleep(forTimeInterval: delay) }
                if let btn = findEnabledSendButton(in: window) {
                    sendBtn = btn
                    break
                }
            }
            if sendBtn == nil, let sb = scan.sendButton, isElementEnabled(sb) {
                sendBtn = sb
            }
            if let sendBtn = sendBtn {
                let pressErr = AXUIElementPerformAction(sendBtn, "AXPress" as CFString)
                Thread.sleep(forTimeInterval: 0.40)
                let postSendVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
                let startedStreaming = isStopButtonPresent(in: window)
                let delivered = (postSendVal.isEmpty || postSendVal != sendText || startedStreaming) && postSendVal != sendText
                if delivered {
                    lastHandledReconnectSig[sessionKey] = sig
                    reconnectAttempts[sessionKey] = Date()
                    seenBootReconnectBaseline[sessionKey] = normalizedUserText
                    if let sid = resolvedSid { stuckReconnectBypassBootBaselineCids.remove(sid) }
                    for a in sidAliasesForBoot { stuckReconnectBypassBootBaselineCids.remove(a) }
                    log("RECONNECT[发消息][\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) text=[\(sendText)] -> ok")
                    return .sent
                }
                log("RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) pressErr=\(pressErr.rawValue) postVal=[\(postSendVal.prefix(40))] streaming=\(startedStreaming)")
                _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
                return .transientSendFailed("notDelivered")
            }
            log("RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) sendBtn=nil")
            _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
            return .transientSendFailed("noSendButton")
        }
        log("RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) afterVal=[\(afterVal.prefix(40))]")
        _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
        return .transientSendFailed("axValueMismatch")
    }
    log("RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) setErr=\(setErr.rawValue)")
    return .transientSendFailed("setErr(\(setErr.rawValue))")
}

struct AssistantReconnectAttempt {
    var lastTime: Date
    var count: Int
    var lastMsgIdx: Int
}
var lastHandledAssistantReconnectSig: [String: String] = [:]
var assistantReconnectAttempts: [String: AssistantReconnectAttempt] = [:]
var seenBootAssistantReconnectBaseline: [String: String] = [:]

@discardableResult
func tryAssistantReconnect(window: AXUIElement, scan: WindowScan, pid: Int32, sessionKey: String, sidebarId: String?, tag: String, bypassBootBaseline: Bool = false) -> ReconnectAttemptOutcome {
    _ = pid
    guard assistantReconnectEnabled,
          !scan.isStreaming,
          scan.allowButtons.isEmpty,
          !scan.hasDenyError else { return .suppressed("guard") }

    guard let reason = scan.assistantReconnectReason else { return .noTrigger }

    let liveWinTitle = str(window, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    let isGenericAppWinTitle = liveWinTitle.caseInsensitiveCompare("Gemini") == .orderedSame
    guard isAssistantReconnectAllowedTitle(sessionKey),
          (liveWinTitle.isEmpty || isGenericAppWinTitle || isAssistantReconnectAllowedTitle(liveWinTitle)) else { return .suppressed("title") }

    let cleanedAssistantText = stripUserStoppedResponseText(scan.latestAssistantText)
    let assistantTailRaw = cleanedAssistantText.isEmpty ? scan.latestAssistantText : cleanedAssistantText
    let assistantTail = String(
        assistantTailRaw
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: "\n", with: " ")
            .suffix(80)
    )
    guard !assistantTail.isEmpty else { return .noTrigger }

    let resolvedSid = sidebarId ?? scan.selectedSidebarId ?? metaObserver.titleKeyToSidebarId[sessionKey]
    let sidAliasesForBoot: Set<String> = resolvedSid.map {
        aliasReconnectSidebarIds(
            for: $0,
            watermarks: metaObserver.watermarksBySidebarId,
            robinToSidebarId: metaObserver.robinToSidebarId
        )
    } ?? []
    let effectiveBypassBoot = bypassBootBaseline || hasStuckReconnectBypassBootBaseline(
        for: resolvedSid,
        aliases: sidAliasesForBoot,
        bypassCids: stuckReconnectBypassBootBaselineCids
    )
    let knownMsgIdx = resolvedSid.flatMap { metaObserver.latestMsgIdxBySidebarId[$0] } ?? -1
    let bootMaxIdx = resolvedSid.flatMap { metaObserver.bootMaxMsgIdxBySidebarId[$0] }
    let reindexEpoch = resolvedSid.flatMap { metaObserver.reindexEpochBySidebarId[$0] } ?? 0
    let reindexSuffix = reindexEpoch > 0 ? "#\(reindexEpoch)" : ""
    let curUpd = resolvedSid.flatMap { metaObserver.watermarksBySidebarId[$0]?.lastUpdatedTime }
    let bootUpd = resolvedSid.flatMap { metaObserver.bootLastUpdatedBySidebarId[$0] }
    let hasNewerLastUpdated = (curUpd != nil && bootUpd != nil && curUpd! > bootUpd! + 0.5)
    let idxPart = (knownMsgIdx == -1 && hasNewerLastUpdated)
        ? "meta:\(Int(((curUpd ?? 0) * 10.0).rounded()))"
        : "\(knownMsgIdx)\(reindexSuffix)"
    let sig = "\(idxPart)|\(reason)|\(assistantTail)"

    let isFirstUnmappedSight = !effectiveBypassBoot && (bootMaxIdx == nil && knownMsgIdx == -1 && !hasNewerLastUpdated && seenBootAssistantReconnectBaseline[sessionKey] == nil)
    if isFirstUnmappedSight {
        seenBootAssistantReconnectBaseline[sessionKey] = assistantTail
        lastHandledAssistantReconnectSig[sessionKey] = sig
        return .suppressed("firstUnmappedSight")
    }
    if seenBootAssistantReconnectBaseline[sessionKey] == nil {
        seenBootAssistantReconnectBaseline[sessionKey] = assistantTail
    }

    if !effectiveBypassBoot, let bootIdx = bootMaxIdx, knownMsgIdx <= bootIdx, !hasNewerLastUpdated {
        if lastHandledAssistantReconnectSig[sessionKey] != sig {
            lastHandledAssistantReconnectSig[sessionKey] = sig
        }
        logReconnectDiagThrottled(sessionKey: sessionKey, tag: tag, prefixLabel: "ASSISTANT_RECONNECT", reason: "reason=\(reason) skip=bootBaseline(idx=\(knownMsgIdx)<=boot=\(bootIdx))")
        return .suppressed("bootBaseline")
    }

    if lastHandledAssistantReconnectSig[sessionKey] == sig {
        logReconnectDiagThrottled(sessionKey: sessionKey, tag: tag, prefixLabel: "ASSISTANT_RECONNECT", reason: "reason=\(reason) skip=dupSig(\(knownMsgIdx))")
        return .suppressed("dupSig")
    }

    let now = Date()
    var priorCount = 0
    if let att = assistantReconnectAttempts[sessionKey] {
        let hadInterveningTurns = (knownMsgIdx >= 0 && att.lastMsgIdx >= 0 && (knownMsgIdx > att.lastMsgIdx + 2 || knownMsgIdx < att.lastMsgIdx))
            || now.timeIntervalSince(att.lastTime) >= 300.0
        priorCount = hadInterveningTurns ? 0 : att.count
        if assistantReconnectMaxConsecutive > 0 && priorCount >= assistantReconnectMaxConsecutive {
            logReconnectDiagThrottled(sessionKey: sessionKey, tag: tag, prefixLabel: "ASSISTANT_RECONNECT", reason: "reason=\(reason) skip=maxConsecutive(\(priorCount)/\(assistantReconnectMaxConsecutive))")
            return .suppressed("maxConsecutive")
        }
        if now.timeIntervalSince(att.lastTime) < TimeInterval(assistantReconnectCooldownSec) {
            let rem = max(1, Int(TimeInterval(assistantReconnectCooldownSec) - now.timeIntervalSince(att.lastTime)))
            logReconnectDiagThrottled(sessionKey: sessionKey, tag: tag, prefixLabel: "ASSISTANT_RECONNECT", reason: "reason=\(reason) skip=cooldown(\(rem)s)")
            return .suppressed("cooldown")
        }
    }

    guard let inputEl = scan.composerInput, isAttributeSettable(inputEl, "AXValue") else {
        log("ASSISTANT_RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) hasInput=\(scan.composerInput != nil) settable=\(scan.composerInput != nil ? isAttributeSettable(scan.composerInput!, "AXValue") : false)")
        return .transientSendFailed("inputUnavailable")
    }
    let curVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
    let placeholder = str(inputEl, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
    if !curVal.isEmpty && curVal != placeholder {
        let lastLog = lastDraftSkipLog[sessionKey] ?? .distantPast
        if now.timeIntervalSince(lastLog) >= 30.0 {
            lastDraftSkipLog[sessionKey] = now
            log("ASSISTANT_RECONNECT 跳过 [\(sessionKey.prefix(50))]：输入框非空（避免覆盖用户输入）")
        }
        return .suppressed("draft")
    }

    let sendText = assistantReconnectText.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !sendText.isEmpty else { return .suppressed("emptySendText") }

    let setErr = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, sendText as CFTypeRef)
    if setErr == .success {
        Thread.sleep(forTimeInterval: 0.15)
        let afterVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if afterVal == sendText {
            var sendBtn: AXUIElement? = nil
            let pollDelays: [TimeInterval] = [0.0, 0.20, 0.30]
            for delay in pollDelays {
                if delay > 0 { Thread.sleep(forTimeInterval: delay) }
                if let btn = findEnabledSendButton(in: window) {
                    sendBtn = btn
                    break
                }
            }
            if sendBtn == nil, let sb = scan.sendButton, isElementEnabled(sb) {
                sendBtn = sb
            }
            if let sendBtn = sendBtn {
                let pressErr = AXUIElementPerformAction(sendBtn, "AXPress" as CFString)
                Thread.sleep(forTimeInterval: 0.40)
                let postSendVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
                let startedStreaming = isStopButtonPresent(in: window)
                let delivered = (postSendVal.isEmpty || postSendVal != sendText || startedStreaming) && postSendVal != sendText
                if delivered {
                    let nextCount = priorCount + 1
                    lastHandledAssistantReconnectSig[sessionKey] = sig
                    assistantReconnectAttempts[sessionKey] = AssistantReconnectAttempt(lastTime: Date(), count: nextCount, lastMsgIdx: knownMsgIdx)
                    seenBootAssistantReconnectBaseline[sessionKey] = assistantTail
                    if let sid = resolvedSid { stuckReconnectBypassBootBaselineCids.remove(sid) }
                    for a in sidAliasesForBoot { stuckReconnectBypassBootBaselineCids.remove(a) }
                    let capStr = assistantReconnectMaxConsecutive > 0 ? "\(assistantReconnectMaxConsecutive)" : "∞"
                    log("ASSISTANT_RECONNECT[发消息][\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) text=[\(sendText)] -> ok (\(nextCount)/\(capStr))")
                    return .sent
                }
                log("ASSISTANT_RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) pressErr=\(pressErr.rawValue) postVal=[\(postSendVal.prefix(40))] streaming=\(startedStreaming)")
                _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
                return .transientSendFailed("notDelivered")
            }
            log("ASSISTANT_RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) sendBtn=nil")
            _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
            return .transientSendFailed("noSendButton")
        }
        log("ASSISTANT_RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) afterVal=[\(afterVal.prefix(40))]")
        _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
        return .transientSendFailed("axValueMismatch")
    }
    log("ASSISTANT_RECONNECT 未能发送[\(tag)] [\(sessionKey.prefix(50))] reason=\(reason) setErr=\(setErr.rawValue)")
    return .transientSendFailed("setErr(\(setErr.rawValue))")
}

struct PendingRestartReply: Codable, Equatable {
    var sessionKey: String
    var sidebarId: String?
    var trigger: String
    var createdAtEpoch: Double
}

struct RemoteRestartState: Codable, Equatable {
    var lastRestartEpoch: Double
    var handledSignatures: [String: String]
    var pendingReply: PendingRestartReply?

    init(lastRestartEpoch: Double = 0, handledSignatures: [String: String] = [:], pendingReply: PendingRestartReply? = nil) {
        self.lastRestartEpoch = lastRestartEpoch
        self.handledSignatures = handledSignatures
        self.pendingReply = pendingReply
    }

    enum CodingKeys: String, CodingKey {
        case lastRestartEpoch, handledSignatures, pendingReply
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.lastRestartEpoch = (try? c.decode(Double.self, forKey: .lastRestartEpoch)) ?? 0
        self.handledSignatures = (try? c.decode([String: String].self, forKey: .handledSignatures)) ?? [:]
        self.pendingReply = try? c.decodeIfPresent(PendingRestartReply.self, forKey: .pendingReply)
    }
}

func loadRemoteRestartState(from path: String = restartStatePath) -> RemoteRestartState {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
          let state = try? JSONDecoder().decode(RemoteRestartState.self, from: data) else {
        return RemoteRestartState()
    }
    return state
}

func saveRemoteRestartState(_ state: RemoteRestartState, to path: String = restartStatePath) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    guard let data = try? encoder.encode(state) else { return }
    try? data.write(to: URL(fileURLWithPath: path), options: .atomic)
}

func isRestartSignatureHandled(state: RemoteRestartState, sessionKey: String, sidebarId: String?, sig: String) -> Bool {
    if state.handledSignatures[sessionKey] == sig { return true }
    if let sid = sidebarId, !sid.isEmpty, state.handledSignatures[sid] == sig { return true }
    return false
}

func isRestartInGlobalCooldown(state: RemoteRestartState, nowEpoch: Double = Date().timeIntervalSince1970, cooldownSec: Int = remoteRestartCooldownSec) -> Bool {
    guard state.lastRestartEpoch > 0, cooldownSec > 0 else { return false }
    return (nowEpoch - state.lastRestartEpoch) < Double(cooldownSec)
}

func recordRestartTriggered(
    state: inout RemoteRestartState,
    sessionKey: String,
    sidebarId: String?,
    sig: String,
    trigger: String,
    nowEpoch: Double = Date().timeIntervalSince1970,
    replyText: String = remoteRestartReplyText
) {
    state.lastRestartEpoch = nowEpoch
    state.handledSignatures[sessionKey] = sig
    if let sid = sidebarId, !sid.isEmpty {
        state.handledSignatures[sid] = sig
    }
    if state.handledSignatures.count > 50 {
        var keep: [String: String] = [:]
        keep[sessionKey] = sig
        if let sid = sidebarId, !sid.isEmpty {
            keep[sid] = sig
        }
        for (k, v) in state.handledSignatures where keep.count < 50 {
            if keep[k] == nil { keep[k] = v }
        }
        state.handledSignatures = keep
    }
    let cleanReply = replyText.trimmingCharacters(in: .whitespacesAndNewlines)
    if !cleanReply.isEmpty {
        state.pendingReply = PendingRestartReply(
            sessionKey: sessionKey,
            sidebarId: sidebarId,
            trigger: trigger,
            createdAtEpoch: nowEpoch
        )
    } else {
        state.pendingReply = nil
    }
}

var remoteRestartState: RemoteRestartState = loadRemoteRestartState()
var seenBootRestartBaseline: [String: String] = [:]
var lastRestartCooldownLog: [String: Date] = [:]
var previousInProgressConvIds: Set<String> = []
var seenBootMgmtRelayBaseline: [String: String] = [:]
var lastHandledMgmtRelaySig: [String: String] = [:]
var mgmtRelayAttempts: [String: Date] = [:]
var knownMgmtSessionsByConvId: [String: String] = [:]
var lastMgmtSnapshotWriteAt: Date = .distantPast
var lastMgmtSnapshotPayloadHash: String = ""

func targetApps() -> [NSRunningApplication] {
    var apps: [NSRunningApplication] = []
    for bid in targetBundleIds {
        apps.append(contentsOf: NSRunningApplication.runningApplications(withBundleIdentifier: bid))
    }
    return apps
}

func waitForRunningDispatchQueue(maxWaitSec: Double = 8.0) {
    let fm = FileManager.default
    let deadline = Date().addingTimeInterval(maxWaitSec)
    var logged = false
    while true {
        let runningFiles = (try? fm.contentsOfDirectory(atPath: dispatchQueueRunningDir))?.filter { $0.hasSuffix(".json") } ?? []
        if runningFiles.isEmpty { break }
        if !logged {
            log("RESTART_GEMINI[礼让] 检测到 \(runningFiles.count) 个运行中的后台派发任务，等待完成（最多 \(Int(maxWaitSec))s）")
            logged = true
        }
        if Date() >= deadline {
            log("RESTART_GEMINI[礼让超时] 仍有 \(runningFiles.count) 个任务在 running 目录，继续执行重启")
            break
        }
        Thread.sleep(forTimeInterval: 0.5)
    }
}

func computeAdaptiveDaemonSleepSec(
    baseIntervalSec: Double,
    lastScanSec: Double,
    hasActiveBurst: Bool,
    hadAction: Bool,
    windowCount: Int
) -> Double {
    let base = max(0.25, baseIntervalSec)
    if hadAction || hasActiveBurst {
        return max(0.45, min(base, 0.55))
    }
    let slowPenalty = lastScanSec > 0.15 ? min(1.2, (lastScanSec - 0.15) * 3.0) : 0.0
    let multiWinPenalty = windowCount > 1 ? 0.25 : 0.0
    return min(2.2, base + slowPenalty + multiWinPenalty)
}

func canPerformCrossChatSwitch(now: Date, lastSwitchAt: Date, minGapSec: Double) -> Bool {
    if minGapSec <= 0 { return true }
    return now.timeIntervalSince(lastSwitchAt) >= minGapSec
}

func isMacScreenLockedCG() -> Bool {
    guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any],
          let raw = dict["CGSSessionScreenIsLocked"] else {
        return false
    }
    if let b = raw as? Bool { return b }
    if let n = raw as? NSNumber { return n.boolValue }
    return false
}

func isAllowScreenLockedEnabled(
    queueCfg: [String: Any],
    env: [String: String] = ProcessInfo.processInfo.environment
) -> Bool {
    if let rawEnv = env["GEMINI_QUEUE_ALLOW_SCREEN_LOCKED"]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
       !rawEnv.isEmpty {
        if ["1", "true", "yes", "on"].contains(rawEnv) { return true }
        if ["0", "false", "no", "off"].contains(rawEnv) { return false }
    }
    if let cfgBool = queueCfg["allow_screen_locked"] as? Bool {
        return cfgBool
    }
    return true
}

func isNativeGeminiSidebarReadableWhileLockedAX() -> Bool {
    guard let app = ensureGeminiRunningAX(allowLaunch: false) else { return false }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.0)
    guard let picked = findMainChatWindowAX(in: axApp, preferSecondary: false) else {
        return false
    }
    let sidebarWin = pickWindowWithVisibleSidebarAX(in: axApp, preferred: picked.window)
    return !listSidebarRowsAX(in: sidebarWin).isEmpty
}

func defaultWatchdogScreenLockGated(queueCfg: [String: Any]) -> Bool {
    guard isMacScreenLockedCG() else { return false }
    guard isAllowScreenLockedEnabled(queueCfg: queueCfg) else { return true }
    return !isNativeGeminiSidebarReadableWhileLockedAX()
}

enum DispatchWatchdogDecision: Equatable {
    case disabled
    case empty
    case running
    case quotaPaused
    case manualStop
    case screenLocked
    case guardActive
    case guardYieldCooldown
    case fullCapacity(openCount: Int, maxOpen: Int, needsReconcile: Bool)
    case noActionablePending(pendingCount: Int)
    case kick(pendingCount: Int, actionableCount: Int, stallSec: Int, pruneZombieGuard: Bool)
    case heal(pendingCount: Int, actionableCount: Int, stallSec: Int)
    case escalate(pendingCount: Int, actionableCount: Int, stallSec: Int)
}

final class DispatchQueueWatchdog {
    private let enabled: Bool
    private let checkIntervalSec: TimeInterval
    private let kickCooldownSec: TimeInterval
    private let healSec: TimeInterval
    private let escalateSec: TimeInterval
    private let escalateCooldownSec: TimeInterval
    private let stateDir: String
    private let stopFilePath: String
    private let ignoreQuotaMarkerFile: String
    private let queueBinPath: String
    private let guardBinPath: String
    private let trackerBinPath: String
    private let repairCmd: String
    private let realHome: String
    private let screenLockGateProbe: ([String: Any]) -> Bool

    private let stateLock = NSLock()
    private var activeProcess: Process? = nil
    private var activeRepairProcess: Process? = nil
    private var lastCheckAt: Date = .distantPast
    private var lastKickAt: Date = .distantPast
    private var lastHealAt: Date = .distantPast
    private var lastEscalateAt: Date = .distantPast
    private var lastReconcileAt: Date = .distantPast
    private var lastObservedDoneMtime: Date = .distantPast
    private var wasScreenLockGated: Bool = false
    private var loggedScreenLockGate: Bool = false
    private(set) var stallSince: Date? = nil
    private var fullCapSince: Date? = nil
    private(set) var lastActionableIds: [String] = []
    private(set) var lastOpenCount: Int = 0
    private(set) var lastMaxOpen: Int = 7

    init(
        enabled: Bool = dispatchWatchdogEnabled,
        checkIntervalSec: TimeInterval = dispatchWatchdogCheckSec,
        kickCooldownSec: TimeInterval = dispatchWatchdogKickCooldownSec,
        healSec: TimeInterval = dispatchWatchdogHealSec,
        escalateSec: TimeInterval = dispatchWatchdogEscalateSec,
        escalateCooldownSec: TimeInterval = dispatchWatchdogEscalateCooldownSec,
        stateDir: String = dispatchStateDir,
        stopFilePath: String = stopPath,
        ignoreQuotaMarkerFile: String = ignoreQuotaMarkerPath,
        queueBinPath: String = dispatchQueueBinPath,
        guardBinPath: String = dispatchGuardBinPath,
        trackerBinPath: String = dispatchTrackerBinPath,
        repairCmd: String = dispatchWatchdogRepairCmd,
        realHome: String = home,
        screenLockGateProbe: @escaping ([String: Any]) -> Bool = defaultWatchdogScreenLockGated
    ) {
        self.enabled = enabled
        self.checkIntervalSec = max(1.0, checkIntervalSec)
        self.kickCooldownSec = max(5.0, kickCooldownSec)
        self.healSec = max(15.0, healSec)
        self.escalateSec = max(30.0, escalateSec)
        self.escalateCooldownSec = max(30.0, escalateCooldownSec)
        self.stateDir = stateDir
        self.stopFilePath = stopFilePath
        self.ignoreQuotaMarkerFile = ignoreQuotaMarkerFile
        self.queueBinPath = queueBinPath
        self.guardBinPath = guardBinPath
        self.trackerBinPath = trackerBinPath
        self.repairCmd = repairCmd
        self.realHome = realHome
        self.screenLockGateProbe = screenLockGateProbe
    }

    private var pendingDir: String { stateDir + "/dispatch-queue/pending" }
    private var runningDir: String { stateDir + "/dispatch-queue/running" }
    private var doneDir: String { stateDir + "/dispatch-queue/done" }
    private var failedDir: String { stateDir + "/dispatch-queue/failed" }
    private var workerLockPath: String { stateDir + "/dispatch-queue/worker.lock" }
    private var guardQueuePath: String { stateDir + "/gemini-dispatch-queue.json" }
    private var quotaStatePath: String { stateDir + "/gemini-quota-state.json" }
    private var queueConfigFilePath: String { stateDir + "/queue-config.json" }
    private var trackerLedgerPath: String { stateDir + "/gemini-dispatched-tasks.json" }
    private var modelBlocksPath: String { stateDir + "/model-quota-state.json" }
    private var guardYieldFilePath: String { stateDir + "/guard-yield.until" }
    private var alertFilePath: String { stateDir + "/dispatch-stall-alert.json" }

    static func normDirPath(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "" }
        let expanded = (trimmed as NSString).expandingTildeInPath
        return URL(fileURLWithPath: expanded).standardizedFileURL.path
    }

    static func listJsonFiles(in dir: String) -> [String] {
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dir) else { return [] }
        return entries.filter { $0.hasSuffix(".json") && !$0.hasPrefix(".") }.sorted()
    }

    static func isWorkerLockHeld(at path: String) -> Bool {
        let fd = open(path, O_RDONLY)
        if fd < 0 { return false }
        defer { close(fd) }
        if flock(fd, LOCK_EX | LOCK_NB) == 0 {
            flock(fd, LOCK_UN)
            return false
        }
        return errno == EWOULDBLOCK || errno == EAGAIN
    }

    private func hasActiveChild() -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        if let proc = activeProcess {
            if proc.isRunning { return true }
            activeProcess = nil
        }
        return false
    }

    private func hasActiveRepairChild() -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        if let proc = activeRepairProcess {
            if proc.isRunning { return true }
            activeRepairProcess = nil
        }
        return false
    }

    private func readJsonDict(at path: String) -> [String: Any]? {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        return obj
    }

    private func inspectGuardState(nowTs: TimeInterval) -> (hasActive: Bool, hasZombie: Bool, pausedByGuard: Bool) {
        let guardOwnedStop: Bool = {
            guard FileManager.default.fileExists(atPath: stopFilePath),
                  let content = try? String(contentsOfFile: stopFilePath, encoding: .utf8) else {
                return false
            }
            return isGuardOwnedStopFileContent(content)
        }()
        guard let obj = readJsonDict(at: guardQueuePath) else {
            return (false, guardOwnedStop, guardOwnedStop)
        }
        let pausedByGuard = ((obj["paused_by_guard"] as? Bool) ?? false) || guardOwnedStop
        let manualPreexisting = (obj["manual_stop_preexisting"] as? Bool) ?? false
        let tasks = (obj["tasks"] as? [[String: Any]]) ?? []
        var active = false
        var expired = false
        for t in tasks {
            let exp: Double
            if let d = t["expires_at"] as? Double {
                exp = d
            } else if let n = t["expires_at"] as? NSNumber {
                exp = n.doubleValue
            } else {
                exp = nowTs + 60.0
            }
            if exp > nowTs {
                active = true
            } else {
                expired = true
            }
        }
        let hasZombie = !active && !manualPreexisting && (expired || pausedByGuard)
        return (active, hasZombie, pausedByGuard)
    }

    private func isQuotaExhaustedInState(nowTs: TimeInterval, queueCfg: [String: Any]) -> Bool {
        if FileManager.default.fileExists(atPath: ignoreQuotaMarkerFile) { return false }
        if let iq = queueCfg["ignore_quota"] as? Bool, iq { return false }
        guard let q = readJsonDict(at: quotaStatePath) else { return false }
        guard (q["exhausted"] as? Bool) == true else { return false }
        let c1 = (q["cooldown_until"] as? NSNumber)?.doubleValue ?? 0.0
        let c2 = (q["expires_at"] as? NSNumber)?.doubleValue ?? 0.0
        return max(c1, c2) > nowTs
    }

    private func clearAlertIfPresent() {
        let fm = FileManager.default
        if fm.fileExists(atPath: alertFilePath) {
            try? fm.removeItem(atPath: alertFilePath)
        }
    }

    func evaluate(now: Date, quotaPaused: Bool, bypassCheckInterval: Bool = false) -> DispatchWatchdogDecision {
        guard enabled else { return .disabled }
        if hasActiveChild() { return .running }
        if !bypassCheckInterval && now.timeIntervalSince(lastCheckAt) < checkIntervalSec {
            return .running
        }
        lastCheckAt = now
        let nowTs = now.timeIntervalSince1970
        let fm = FileManager.default

        let pendingFiles = Self.listJsonFiles(in: pendingDir)
        if pendingFiles.isEmpty {
            stallSince = nil
            fullCapSince = nil
            lastActionableIds = []
            clearAlertIfPresent()
            return .empty
        }

        if !Self.listJsonFiles(in: runningDir).isEmpty || Self.isWorkerLockHeld(at: workerLockPath) {
            return .running
        }

        let queueCfg = readJsonDict(at: queueConfigFilePath) ?? [:]
        if quotaPaused || isQuotaExhaustedInState(nowTs: nowTs, queueCfg: queueCfg) {
            stallSince = nil
            fullCapSince = nil
            lastActionableIds = []
            clearAlertIfPresent()
            return .quotaPaused
        }

        let guardSt = inspectGuardState(nowTs: nowTs)
        if guardSt.hasActive {
            return .guardActive
        }
        let stopExists = fm.fileExists(atPath: stopFilePath)
        if stopExists && !guardSt.hasZombie {
            stallSince = nil
            fullCapSince = nil
            return .manualStop
        }

        if screenLockGateProbe(queueCfg) {
            wasScreenLockGated = true
            stallSince = nil
            fullCapSince = nil
            lastActionableIds = []
            clearAlertIfPresent()
            return .screenLocked
        }
        if wasScreenLockGated {
            wasScreenLockGated = false
            lastKickAt = .distantPast
        }

        // O(1) progress tracking via done/ directory mtime
        if let attrs = try? fm.attributesOfItem(atPath: doneDir),
           let doneMtime = attrs[.modificationDate] as? Date {
            if lastObservedDoneMtime != .distantPast && doneMtime > lastObservedDoneMtime {
                stallSince = nil
                fullCapSince = nil
                clearAlertIfPresent()
            }
            lastObservedDoneMtime = doneMtime
        }

        // Effective max_open & shared_monorepo_dirs & default_model
        let maxOpen = max(1, (queueCfg["max_open"] as? NSNumber)?.intValue ?? 7)
        let defaultModel = ((queueCfg["default_model"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        var sharedDirs = Set<String>()
        if let rawShared = queueCfg["shared_monorepo_dirs"] as? [String] {
            for s in rawShared {
                let nd = Self.normDirPath(s)
                if !nd.isEmpty { sharedDirs.insert(nd) }
            }
        }

        // Open tasks & open dirs from tracker ledger
        var openCount = 0
        var openDirs = Set<String>()
        if let ledger = readJsonDict(at: trackerLedgerPath),
           let tasks = ledger["tasks"] as? [[String: Any]] {
            for t in tasks {
                if (t["closed"] as? Bool) == true { continue }
                openCount += 1
                if let wt = t["worktree"] as? String {
                    let nd = Self.normDirPath(wt)
                    if !nd.isEmpty { openDirs.insert(nd) }
                }
            }
        }
        lastOpenCount = openCount
        lastMaxOpen = maxOpen

        // Active per-model blocks
        var blockedModels = Set<String>()
        if let mb = readJsonDict(at: modelBlocksPath),
           let models = mb["models"] as? [String: Any] {
            for (k, v) in models {
                if let dict = v as? [String: Any] {
                    let until = (dict["until"] as? NSNumber)?.doubleValue ?? 0.0
                    if until > nowTs {
                        blockedModels.insert(k.lowercased())
                    }
                }
            }
        }

        var actionableAux = 0
        var actionableNow = 0
        var deferredBackoff = 0
        var actionableIds: [String] = []
        let slotsFull = openCount >= maxOpen

        for fname in pendingFiles {
            guard let job = readJsonDict(at: pendingDir + "/" + fname) else { continue }
            let jid = (job["id"] as? String) ?? fname
            let kind = ((job["kind"] as? String) ?? "dispatch").lowercased()

            // Dependency check (O(1) file existence checks against done/ and failed aux)
            var depBlocked = false
            if let deps = job["depends_on"] as? [String] {
                for dep in deps where !dep.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    let donePath = doneDir + "/\(dep).json"
                    if fm.fileExists(atPath: donePath) { continue }
                    let failPath = failedDir + "/\(dep).json"
                    if let fj = readJsonDict(at: failPath),
                       let fk = (fj["kind"] as? String)?.lowercased(),
                       (fk == "rename" || fk == "delete") {
                        continue
                    }
                    depBlocked = true
                    break
                }
            }
            if depBlocked { continue }

            let notBefore = (job["not_before"] as? NSNumber)?.doubleValue ?? 0.0

            if kind == "rename" || kind == "delete" {
                if notBefore <= nowTs {
                    actionableAux += 1
                    actionableIds.append(jid)
                } else {
                    deferredBackoff += 1
                    actionableIds.append(jid)
                }
                continue
            }

            if slotsFull { continue }

            let jobModel = ((job["model"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let effModel = jobModel.isEmpty ? defaultModel : jobModel
            let bkey = effModel.isEmpty ? "__default__" : effModel
            if blockedModels.contains(bkey) { continue }

            let dir = Self.normDirPath((job["dir"] as? String) ?? "")
            if !dir.isEmpty && openDirs.contains(dir) && !sharedDirs.contains(dir) {
                continue
            }

            if notBefore <= nowTs {
                actionableNow += 1
                actionableIds.append(jid)
            } else {
                deferredBackoff += 1
                actionableIds.append(jid)
            }
        }

        lastActionableIds = actionableIds

        if actionableAux == 0 && slotsFull {
            stallSince = nil
            clearAlertIfPresent()
            if fullCapSince == nil { fullCapSince = now }
            let fullCapAge = now.timeIntervalSince(fullCapSince!)
            let needsReconcile = (fullCapAge >= healSec) && (now.timeIntervalSince(lastReconcileAt) >= healSec)
            return .fullCapacity(openCount: openCount, maxOpen: maxOpen, needsReconcile: needsReconcile)
        }
        fullCapSince = nil

        let totalActionable = actionableAux + actionableNow + deferredBackoff
        if totalActionable == 0 && !guardSt.hasZombie {
            stallSince = nil
            clearAlertIfPresent()
            return .noActionablePending(pendingCount: pendingFiles.count)
        }

        if stallSince == nil {
            stallSince = now
        }
        let stallAge = now.timeIntervalSince(stallSince!)

        // Respect short active guard-yield cooldown unless we already hit heal threshold
        if stallAge < healSec,
           let rawYield = try? String(contentsOfFile: guardYieldFilePath, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
           let yieldUntil = Double(rawYield),
           yieldUntil > nowTs && (yieldUntil - nowTs) <= 60.0 {
            return .guardYieldCooldown
        }

        if stallAge >= escalateSec && now.timeIntervalSince(lastEscalateAt) >= escalateCooldownSec {
            return .escalate(pendingCount: pendingFiles.count, actionableCount: totalActionable, stallSec: Int(stallAge))
        }
        if stallAge >= healSec && now.timeIntervalSince(lastHealAt) >= healSec {
            return .heal(pendingCount: pendingFiles.count, actionableCount: totalActionable, stallSec: Int(stallAge))
        }
        if (actionableNow + actionableAux > 0 || guardSt.hasZombie) && now.timeIntervalSince(lastKickAt) >= kickCooldownSec {
            return .kick(
                pendingCount: pendingFiles.count,
                actionableCount: actionableNow + actionableAux,
                stallSec: Int(stallAge),
                pruneZombieGuard: guardSt.hasZombie
            )
        }
        return .noActionablePending(pendingCount: pendingFiles.count)
    }

    private func buildSubprocessEnv() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        env["HOME"] = realHome
        env["GEMINI_DISPATCH_STATE_DIR"] = stateDir
        let basePath = env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        let localBin = realHome + "/.local/bin"
        if !basePath.contains(localBin) {
            env["PATH"] = "\(localBin):/opt/homebrew/bin:/usr/local/bin:\(basePath)"
        }
        return env
    }

    @discardableResult
    private func spawnAsync(executable: String, arguments: [String], extraEnv: [String: String] = [:], isRepair: Bool = false) -> Int32? {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = arguments
        var env = buildSubprocessEnv()
        for (k, v) in extraEnv { env[k] = v }
        proc.environment = env
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        proc.terminationHandler = { [weak self] finished in
            guard let self = self else { return }
            self.stateLock.lock()
            if isRepair {
                if self.activeRepairProcess === finished { self.activeRepairProcess = nil }
            } else {
                if self.activeProcess === finished { self.activeProcess = nil }
            }
            self.stateLock.unlock()
        }
        do {
            try proc.run()
            stateLock.lock()
            if isRepair {
                activeRepairProcess = proc
            } else {
                activeProcess = proc
            }
            stateLock.unlock()
            return proc.processIdentifier
        } catch {
            log("DISPATCH_WATCHDOG 启动子进程失败 (\(executable)): \(error.localizedDescription)")
            return nil
        }
    }

    private func writeStallAlert(now: Date, pendingCount: Int, actionableCount: Int, stallSec: Int) {
        let payload: [String: Any] = [
            "detected_at": now.timeIntervalSince1970,
            "detected_iso": ISO8601DateFormatter().string(from: now),
            "stall_sec": stallSec,
            "pending_count": pendingCount,
            "actionable_count": actionableCount,
            "actionable_ids": Array(lastActionableIds.prefix(20)),
            "open_tasks": lastOpenCount,
            "max_open": lastMaxOpen,
            "state_dir": stateDir
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) {
            let tmp = alertFilePath + ".tmp.\(getpid())"
            if (try? data.write(to: URL(fileURLWithPath: tmp))) != nil {
                _ = rename(tmp, alertFilePath)
            }
        }
    }

    @discardableResult
    func tickIfNeeded(now: Date = Date(), quotaPaused: Bool, geminiRunning: Bool = true) -> DispatchWatchdogDecision {
        let decision = evaluate(now: now, quotaPaused: quotaPaused)
        let fm = FileManager.default
        if decision == .screenLocked {
            if !loggedScreenLockGate {
                loggedScreenLockGate = true
                log("DISPATCH_WATCHDOG_LOCKED 检测到屏幕已锁定且 Gemini.app AX 树不可读，静默等待解锁（不累计停滞告警）")
            }
            return decision
        } else if loggedScreenLockGate && !wasScreenLockGated {
            loggedScreenLockGate = false
            log("DISPATCH_WATCHDOG_UNLOCKED 屏幕锁或 AX 可读性已恢复，恢复派发队列巡检")
        }
        switch decision {
        case .kick(let pendingCount, let actionableCount, let stallSec, let pruneZombieGuard):
            lastKickAt = now
            if pruneZombieGuard && fm.isExecutableFile(atPath: guardBinPath) {
                let cmd = "\"\(guardBinPath)\" prune >/dev/null 2>&1; rm -f \"\(guardYieldFilePath)\"; \"\(queueBinPath)\" drain --min-idle 0 >/dev/null 2>&1"
                if let pid = spawnAsync(executable: "/bin/sh", arguments: ["-c", cmd]) {
                    log("DISPATCH_WATCHDOG_KICK 清理僵尸守卫锁并拉起 drain (pid=\(pid), pending=\(pendingCount), actionable=\(actionableCount), stall=\(stallSec)s, open=\(lastOpenCount)/\(lastMaxOpen))")
                }
            } else if fm.isExecutableFile(atPath: queueBinPath) {
                try? fm.removeItem(atPath: guardYieldFilePath)
                if let pid = spawnAsync(executable: queueBinPath, arguments: ["drain", "--min-idle", "0"]) {
                    log("DISPATCH_WATCHDOG_KICK 检测到待派发积压且配额可用，主动拉起 drain (pid=\(pid), pending=\(pendingCount), actionable=\(actionableCount), stall=\(stallSec)s, open=\(lastOpenCount)/\(lastMaxOpen))")
                }
            }
        case .heal(let pendingCount, let actionableCount, let stallSec):
            lastHealAt = now
            lastKickAt = now
            if !geminiRunning {
                let openTask = Process()
                openTask.executableURL = URL(fileURLWithPath: "/usr/bin/open")
                openTask.arguments = ["-g", "-a", "Gemini"]
                try? openTask.run()
            }
            var parts: [String] = []
            if fm.isExecutableFile(atPath: guardBinPath) {
                parts.append("\"\(guardBinPath)\" prune >/dev/null 2>&1 || true")
            }
            parts.append("rm -f \"\(guardYieldFilePath)\"")
            if fm.isExecutableFile(atPath: trackerBinPath) {
                parts.append("\"\(trackerBinPath)\" patrol --no-ui --auto-reconcile >/dev/null 2>&1 || true")
            }
            if fm.isExecutableFile(atPath: queueBinPath) {
                parts.append("\"\(queueBinPath)\" drain --min-idle 0 >/dev/null 2>&1 || true")
            }
            if let pid = spawnAsync(executable: "/bin/sh", arguments: ["-c", parts.joined(separator: "; ")]) {
                log("DISPATCH_WATCHDOG_HEAL 持续停滞 \(stallSec)s，触发二级自愈(清锁+槽位对账+拉起drain, pid=\(pid), pending=\(pendingCount), actionable=\(actionableCount), geminiRunning=\(geminiRunning ? 1 : 0))")
            }
        case .fullCapacity(let openCount, let maxOpen, let needsReconcile):
            if needsReconcile && fm.isExecutableFile(atPath: trackerBinPath) {
                lastReconcileAt = now
                if let pid = spawnAsync(executable: trackerBinPath, arguments: ["patrol", "--no-ui", "--auto-reconcile"]) {
                    log("DISPATCH_WATCHDOG_RECONCILE 槽位满载(\(openCount)/\(maxOpen))超 \(Int(healSec))s，后台零UI回收僵尸槽位 (pid=\(pid))")
                }
            }
        case .escalate(let pendingCount, let actionableCount, let stallSec):
            lastEscalateAt = now
            lastHealAt = now
            lastKickAt = now
            writeStallAlert(now: now, pendingCount: pendingCount, actionableCount: actionableCount, stallSec: stallSec)
            let effectiveRepairCmd: String
            if !repairCmd.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                effectiveRepairCmd = repairCmd
            } else if fm.isExecutableFile(atPath: dispatchWatchdogRepairDefaultPath) {
                effectiveRepairCmd = "\"\(dispatchWatchdogRepairDefaultPath)\""
            } else {
                effectiveRepairCmd = ""
            }
            if !effectiveRepairCmd.isEmpty && !hasActiveRepairChild() {
                if let pid = spawnAsync(
                    executable: "/bin/sh",
                    arguments: ["-c", effectiveRepairCmd],
                    extraEnv: ["GEMINI_STALL_ALERT_FILE": alertFilePath],
                    isRepair: true
                ) {
                    log("DISPATCH_WATCHDOG_ESCALATE 持续停滞 \(stallSec)s，已写告警并触发自动修复脚本 (pid=\(pid), pending=\(pendingCount), actionable=\(actionableCount), alert=\(alertFilePath))")
                }
            } else {
                log("DISPATCH_WATCHDOG_ESCALATE 持续停滞 \(stallSec)s，已写入告警快照 (pending=\(pendingCount), actionable=\(actionableCount), alert=\(alertFilePath))")
            }
        default:
            break
        }
        return decision
    }
}

final class AppHealthMonitor {
    private let enabled: Bool
    private let slowMedianSec: Double
    private let windowSize: Int
    private let timeoutStreakThreshold: Int
    private let cooldownSec: TimeInterval
    private let maxUptimeSec: TimeInterval

    private var scanDurations: [Double] = []
    private(set) var consecutiveTimeouts: Int = 0
    private(set) var lastRestartAt: Date = .distantPast

    init(
        enabled: Bool = autoRestartOnSlowEnabled,
        slowMedianSec: Double = slowScanMedianSec,
        windowSize: Int = slowScanWindow,
        timeoutStreakThreshold: Int = slowTimeoutStreakThreshold,
        cooldownSec: TimeInterval = TimeInterval(autoRestartCooldownSec),
        maxUptimeSec: TimeInterval = TimeInterval(autoRestartMaxUptimeSec)
    ) {
        self.enabled = enabled
        self.slowMedianSec = max(1.0, slowMedianSec)
        self.windowSize = max(1, windowSize)
        self.timeoutStreakThreshold = max(1, timeoutStreakThreshold)
        self.cooldownSec = max(0.0, cooldownSec)
        self.maxUptimeSec = max(0.0, maxUptimeSec)
    }

    func recordScan(durationSec: Double, timedOut: Bool) {
        if timedOut {
            consecutiveTimeouts += 1
        } else {
            consecutiveTimeouts = 0
        }
        scanDurations.append(max(0.0, durationSec))
        if scanDurations.count > windowSize {
            scanDurations.removeFirst(scanDurations.count - windowSize)
        }
    }

    var currentMedianSec: Double {
        guard !scanDurations.isEmpty else { return 0.0 }
        let sorted = scanDurations.sorted()
        let mid = sorted.count / 2
        if sorted.count % 2 == 0 {
            return (sorted[mid - 1] + sorted[mid]) / 2.0
        }
        return sorted[mid]
    }

    func evaluateRestart(
        now: Date = Date(),
        appUptimeSec: Double? = nil,
        hasActiveWork: Bool,
        dispatchBusy: Bool
    ) -> (shouldRestart: Bool, reason: String) {
        guard enabled else { return (false, "") }
        if dispatchBusy { return (false, "") }
        if lastRestartAt != .distantPast && now.timeIntervalSince(lastRestartAt) < cooldownSec {
            return (false, "")
        }
        if consecutiveTimeouts >= timeoutStreakThreshold {
            return (true, "consecutive_timeouts=\(consecutiveTimeouts)")
        }
        if !hasActiveWork && scanDurations.count >= windowSize {
            let med = currentMedianSec
            if med > slowMedianSec {
                return (true, String(format: "slow_scan_median=%.2fs>%.1fs", med, slowMedianSec))
            }
        }
        if maxUptimeSec > 0, !hasActiveWork, let up = appUptimeSec, up >= maxUptimeSec {
            return (true, String(format: "max_uptime=%.0fs>=%.0fs", up, maxUptimeSec))
        }
        return (false, "")
    }

    func markRestarted(at now: Date = Date()) {
        lastRestartAt = now
        consecutiveTimeouts = 0
        scanDurations.removeAll()
    }
}

@discardableResult
func restartGeminiApplication(reason: String, backgroundLaunch: Bool = false) -> Bool {
    waitForRunningDispatchQueue(maxWaitSec: 8.0)
    let running = targetApps()
    for app in running {
        _ = app.terminate()
    }
    let gracefulDeadline = Date().addingTimeInterval(4.0)
    while !targetApps().isEmpty && Date() < gracefulDeadline {
        Thread.sleep(forTimeInterval: 0.2)
    }
    let remaining = targetApps()
    if !remaining.isEmpty {
        log("RESTART_GEMINI[强退] \(remaining.count) 个实例未在 4s 内优雅退出，执行 forceTerminate")
        for app in remaining {
            _ = app.forceTerminate()
        }
        let forceDeadline = Date().addingTimeInterval(1.5)
        while !targetApps().isEmpty && Date() < forceDeadline {
            Thread.sleep(forTimeInterval: 0.2)
        }
    }

    previousInProgressConvIds.removeAll()
    autoTagIdleSince.removeAll()

    func runOpen(_ openArgs: [String]) -> Bool {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        proc.arguments = openArgs
        do {
            try proc.run()
            proc.waitUntilExit()
            return proc.terminationStatus == 0
        } catch {
            return false
        }
    }

    let openFlags = backgroundLaunch ? ["-g", "-j"] : []
    var launched = runOpen(openFlags + ["-b", "com.google.GeminiMacOS"])
    if !launched {
        launched = runOpen(openFlags + ["-a", "/Applications/Gemini.app"])
    }
    if launched {
        log("RESTART_GEMINI[执行完成] reason=\(reason) bg=\(backgroundLaunch ? 1 : 0) -> relaunched")
    } else {
        log("RESTART_GEMINI[执行失败] reason=\(reason) bg=\(backgroundLaunch ? 1 : 0) -> launch failed")
    }
    return launched
}

@discardableResult
func tryRemoteRestart(window: AXUIElement, scan: WindowScan, pid: Int32, sessionKey: String, sidebarId: String?, tag: String) -> Bool {
    _ = pid
    guard remoteRestartEnabled,
          !scan.isStreaming,
          scan.allowButtons.isEmpty else { return false }

    let liveWinTitle = str(window, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    let isGenericWinTitle = liveWinTitle.isEmpty || liveWinTitle.caseInsensitiveCompare("Gemini") == .orderedSame
    guard isRemoteRestartAllowedTitle(sessionKey),
          (isGenericWinTitle || isRemoteRestartAllowedTitle(liveWinTitle)) else { return false }

    let normalizedUserText = scan.latestUserText.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !normalizedUserText.isEmpty else { return false }

    let resolvedSid = sidebarId ?? scan.selectedSidebarId ?? metaObserver.titleKeyToSidebarId[sessionKey]
    let knownMsgIdx = resolvedSid.flatMap { metaObserver.latestMsgIdxBySidebarId[$0] } ?? -1
    let shortMsgIdx = resolvedSid.flatMap { metaObserver.watermarksBySidebarId[$0]?.latestShortUserTurnIdx } ?? knownMsgIdx
    let bootMaxIdx = resolvedSid.flatMap { metaObserver.bootMaxMsgIdxBySidebarId[$0] }
    let reindexEpoch = resolvedSid.flatMap { metaObserver.reindexEpochBySidebarId[$0] } ?? 0
    let reindexSuffix = reindexEpoch > 0 ? "#\(reindexEpoch)" : ""
    let sig = "\(scan.latestUserIdent)|\(normalizedUserText)|\(shortMsgIdx)\(reindexSuffix)"

    let isFirstUnmappedSight = (bootMaxIdx == nil && knownMsgIdx == -1 && seenBootRestartBaseline[sessionKey] == nil)
    if isFirstUnmappedSight {
        seenBootRestartBaseline[sessionKey] = normalizedUserText
        return false
    }
    if seenBootRestartBaseline[sessionKey] == nil {
        seenBootRestartBaseline[sessionKey] = normalizedUserText
    }

    let curUpd = resolvedSid.flatMap { metaObserver.watermarksBySidebarId[$0]?.lastUpdatedTime }
    let bootUpd = resolvedSid.flatMap { metaObserver.bootLastUpdatedBySidebarId[$0] }
    let hasNewerLastUpdated = (curUpd != nil && bootUpd != nil && curUpd! > bootUpd! + 0.5)

    if let bootIdx = bootMaxIdx, shortMsgIdx <= bootIdx, !hasNewerLastUpdated {
        return false
    }

    guard let trigger = matchRemoteRestartTrigger(latestUserText: normalizedUserText, latestUserIdent: scan.latestUserIdent) else {
        return false
    }

    if isRestartSignatureHandled(state: remoteRestartState, sessionKey: sessionKey, sidebarId: resolvedSid, sig: sig) {
        return false
    }

    let now = Date()
    let nowEpoch = now.timeIntervalSince1970
    if isRestartInGlobalCooldown(state: remoteRestartState, nowEpoch: nowEpoch) {
        let lastLog = lastRestartCooldownLog[sessionKey] ?? .distantPast
        if now.timeIntervalSince(lastLog) >= 15.0 {
            lastRestartCooldownLog[sessionKey] = now
            let rem = max(1, Int(Double(remoteRestartCooldownSec) - (nowEpoch - remoteRestartState.lastRestartEpoch)))
            log("RESTART_GEMINI[冷却跳过][\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) 剩余冷却 \(rem)s")
        }
        return false
    }

    // 先原子落盘持久化状态，再执行退出重启，防止连环重启
    recordRestartTriggered(
        state: &remoteRestartState,
        sessionKey: sessionKey,
        sidebarId: resolvedSid,
        sig: sig,
        trigger: trigger,
        nowEpoch: nowEpoch
    )
    saveRemoteRestartState(remoteRestartState)
    seenBootRestartBaseline[sessionKey] = normalizedUserText
    log("RESTART_GEMINI[触发][\(tag)] [\(sessionKey.prefix(50))] trigger=\(trigger) -> restarting")
    _ = restartGeminiApplication(reason: "chat:\(tag):\(trigger)")
    return true
}

func writeMgmtSessionsSnapshotIfNeeded(sidebarTitleMap: [String: String], metaObserver: ChatStoreMetaObserver, now: Date) {
    guard !sidebarTitleMap.isEmpty else { return }
    var changed = false
    for (titleKey, rawSid) in sidebarTitleMap {
        let convId = rawSid.replacingOccurrences(of: "sidebar.conversation.", with: "")
        guard !convId.isEmpty else { continue }
        if isProtectedMgmtTitle(titleKey) {
            if knownMgmtSessionsByConvId[convId] != titleKey {
                knownMgmtSessionsByConvId[convId] = titleKey
                changed = true
            }
        } else if knownMgmtSessionsByConvId.removeValue(forKey: convId) != nil {
            changed = true
        }
    }
    guard changed || now.timeIntervalSince(lastMgmtSnapshotWriteAt) >= 15.0 else { return }
    let sessions: [[String: Any]] = knownMgmtSessionsByConvId
        .sorted(by: { $0.value < $1.value })
        .map { (cid, title) in
            let sid = cid.hasPrefix("sidebar.conversation.") ? cid : "sidebar.conversation.\(cid)"
            let maxIdx = metaObserver.latestMsgIdxBySidebarId[sid] ?? 0
            return [
                "conversation_id": cid,
                "title": title,
                "max_idx": maxIdx,
            ]
        }
    let payload: [String: Any] = [
        "updated_at": now.timeIntervalSince1970,
        "sessions": sessions,
    ]
    guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]),
          let jsonText = String(data: data, encoding: .utf8) else { return }
    let sig = sessions.map { "\($0["conversation_id"] ?? "")=\($0["title"] ?? "")#\($0["max_idx"] ?? 0)" }.joined(separator: "|")
    if sig == lastMgmtSnapshotPayloadHash && now.timeIntervalSince(lastMgmtSnapshotWriteAt) < 30.0 {
        return
    }
    let tmpPath = mgmtSessionsPath + ".tmp.\(getpid())"
    try? FileManager.default.createDirectory(atPath: dispatchStateDir, withIntermediateDirectories: true)
    do {
        try jsonText.write(toFile: tmpPath, atomically: true, encoding: .utf8)
        let fm = FileManager.default
        if fm.fileExists(atPath: mgmtSessionsPath) {
            _ = try? fm.replaceItemAt(URL(fileURLWithPath: mgmtSessionsPath), withItemAt: URL(fileURLWithPath: tmpPath))
        } else {
            try fm.moveItem(atPath: tmpPath, toPath: mgmtSessionsPath)
        }
        lastMgmtSnapshotWriteAt = now
        lastMgmtSnapshotPayloadHash = sig
    } catch {
        try? FileManager.default.removeItem(atPath: tmpPath)
    }
}

@discardableResult
func tryMgmtRelayChatTrigger(window: AXUIElement, scan: WindowScan, pid: Int32, sessionKey: String, sidebarId: String?, tag: String) -> Bool {
    _ = pid
    _ = window
    guard isProtectedMgmtTitle(sessionKey),
          !scan.isStreaming,
          scan.allowButtons.isEmpty,
          !hasUserDraft(scan) else { return false }

    let normalizedUserText = scan.latestUserText.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !normalizedUserText.isEmpty else { return false }

    let resolvedSid = sidebarId ?? scan.selectedSidebarId ?? metaObserver.titleKeyToSidebarId[sessionKey]
    let knownMsgIdx = resolvedSid.flatMap { metaObserver.latestMsgIdxBySidebarId[$0] } ?? -1
    let shortMsgIdx = resolvedSid.flatMap { metaObserver.watermarksBySidebarId[$0]?.latestShortUserTurnIdx } ?? knownMsgIdx
    let bootMaxIdx = resolvedSid.flatMap { metaObserver.bootMaxMsgIdxBySidebarId[$0] }
    let reindexEpoch = resolvedSid.flatMap { metaObserver.reindexEpochBySidebarId[$0] } ?? 0
    let reindexSuffix = reindexEpoch > 0 ? "#\(reindexEpoch)" : ""
    let sig = "\(scan.latestUserIdent)|\(normalizedUserText)|\(shortMsgIdx)\(reindexSuffix)"

    if bootMaxIdx == nil && knownMsgIdx == -1 && seenBootMgmtRelayBaseline[sessionKey] == nil {
        seenBootMgmtRelayBaseline[sessionKey] = normalizedUserText
        lastHandledMgmtRelaySig[sessionKey] = sig
        return false
    }
    if seenBootMgmtRelayBaseline[sessionKey] == nil {
        seenBootMgmtRelayBaseline[sessionKey] = normalizedUserText
    }
    let curUpd = resolvedSid.flatMap { metaObserver.watermarksBySidebarId[$0]?.lastUpdatedTime }
    let bootUpd = resolvedSid.flatMap { metaObserver.bootLastUpdatedBySidebarId[$0] }
    let hasNewerLastUpdated = (curUpd != nil && bootUpd != nil && curUpd! > bootUpd! + 0.5)
    if let bootIdx = bootMaxIdx, shortMsgIdx <= bootIdx, !hasNewerLastUpdated {
        return false
    }
    guard let trigger = matchMgmtRelayTrigger(latestUserText: normalizedUserText) else { return false }
    if lastHandledMgmtRelaySig[sessionKey] == sig { return false }
    let now = Date()
    if let lastAt = mgmtRelayAttempts[sessionKey], now.timeIntervalSince(lastAt) < 120.0 {
        return false
    }
    let rawCid = (resolvedSid ?? "").replacingOccurrences(of: "sidebar.conversation.", with: "")
    guard rawCid.hasPrefix("c_") || !rawCid.isEmpty else { return false }
    lastHandledMgmtRelaySig[sessionKey] = sig
    mgmtRelayAttempts[sessionKey] = now
    seenBootMgmtRelayBaseline[sessionKey] = normalizedUserText

    DispatchQueue.global(qos: .utility).async {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: dispatchQueueBinPath)
        p.arguments = ["mgmt-relay", "trigger", "--conv-id", rawCid, "--title", sessionKey, "--source", "chat"]
        var env = ProcessInfo.processInfo.environment
        env["GEMINI_DISPATCH_STATE_DIR"] = dispatchStateDir
        p.environment = env
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? p.run()
        p.waitUntilExit()
    }
    log("MGMT_RELAY_CHAT_TRIGGER[\(tag)] [\(sessionKey.prefix(40))] trigger=\(trigger) conv=\(rawCid) -> enqueued")
    return true
}

@discardableResult
func tryDeliverPendingRestartReply(ax: AXUIElement, window: AXUIElement, scan: WindowScan, pid: Int32, curKey: String, curSid: String?) -> Bool {
    guard let pending = remoteRestartState.pendingReply else { return false }
    let nowEpoch = Date().timeIntervalSince1970
    let age = nowEpoch - pending.createdAtEpoch
    if age > 45.0 {
        remoteRestartState.pendingReply = nil
        saveRemoteRestartState(remoteRestartState)
        log("RESTART_GEMINI[回报过期] [\(pending.sessionKey.prefix(50))] age=\(Int(age))s")
        return false
    }

    let sendText = remoteRestartReplyText.trimmingCharacters(in: .whitespacesAndNewlines)
    if sendText.isEmpty {
        remoteRestartState.pendingReply = nil
        saveRemoteRestartState(remoteRestartState)
        return false
    }

    var targetWin = window
    var targetScan = scan
    let isOnTarget = (curKey == pending.sessionKey) || (pending.sidebarId != nil && curSid == pending.sidebarId)
    if !isOnTarget {
        guard let match = scan.remoteReconnectSessions.first(where: { (_, cid, name, _) in
            (pending.sidebarId != nil && cid == pending.sidebarId) || normalizeSessionKey(name) == pending.sessionKey
        }) else {
            return false
        }
        if shouldYieldToDispatchOrStop() { return false }
        _ = AXUIElementPerformAction(match.0, "AXPress" as CFString)
        let (swWin, swScan, _, swAborted) = rescanAfterSwitch(
            ax: ax,
            fallbackWindow: window,
            pid: pid,
            tag: "重启回报",
            delaysMs: [max(switchWaitMs, 450), 700, 1000],
            deadline: Date().addingTimeInterval(3.5),
            isRemoteSynced: false,
            allowEarlyContinue: false,
            stopOnContentLoaded: true
        )
        guard !swAborted, let ww = swWin, let wr = swScan else { return false }
        targetWin = ww
        targetScan = wr
    }

    guard !targetScan.isStreaming,
          let inputEl = targetScan.composerInput,
          isAttributeSettable(inputEl, "AXValue") else {
        return false
    }
    let curVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
    let placeholder = str(inputEl, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
    if !curVal.isEmpty && curVal != placeholder {
        return false
    }

    let setErr = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, sendText as CFTypeRef)
    if setErr == .success {
        Thread.sleep(forTimeInterval: 0.15)
        let afterVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if afterVal == sendText {
            var sendBtn: AXUIElement? = nil
            for delay in [0.0, 0.20, 0.30] {
                if delay > 0 { Thread.sleep(forTimeInterval: delay) }
                if let btn = findEnabledSendButton(in: targetWin) {
                    sendBtn = btn
                    break
                }
            }
            if sendBtn == nil, let sb = targetScan.sendButton, isElementEnabled(sb) {
                sendBtn = sb
            }
            if let sendBtn = sendBtn {
                _ = AXUIElementPerformAction(sendBtn, "AXPress" as CFString)
                Thread.sleep(forTimeInterval: 0.40)
                let postSendVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
                let startedStreaming = isStopButtonPresent(in: targetWin)
                let delivered = (postSendVal.isEmpty || postSendVal != sendText || startedStreaming) && postSendVal != sendText
                if delivered {
                    remoteRestartState.pendingReply = nil
                    saveRemoteRestartState(remoteRestartState)
                    seenBootRestartBaseline[pending.sessionKey] = sendText
                    log("RESTART_GEMINI[回报发送] [\(pending.sessionKey.prefix(50))] text=[\(sendText)] -> ok")
                    return true
                }
            }
        }
        _ = AXUIElementSetAttributeValue(inputEl, "AXValue" as CFString, "" as CFTypeRef)
    }
    return false
}

// 离线自检：模拟 diagnostic 日志中的额度心跳，验证「限额→恢复」判定与防抖，无需等待真实限额。
func runQuotaSelfTest() -> Bool {
    var failures: [String] = []
    var checks = 0
    func check(_ cond: Bool, _ msg: String) {
        checks += 1
        if !cond { failures.append(msg) }
    }
    let t0 = Date(timeIntervalSince1970: 1_800_000_000)
    func info(_ n: Int) -> String {
        return "20261208-154311.587 [com.apple.main-thread] [QuotaEnforcementServiceImpl.swift fetchQuotaInfo():710] Quota info updated, \(n) modes over quota"
    }
    let featHead = "20261208-154452.406 [com.apple.main-thread] [QuotaEnforcementServiceImpl.swift fetchModeFeatureQuota():748] CheckModeFeatureQuota:"
    func feat(_ m: Int, _ a: Int) -> [String] {
        return [featHead, "    \(m) modes disabled,", "    \(a) actions disabled"]
    }
    let noise = "20261208-154455.312 [com.apple.root.user-initiated-qos.cooperative] [ChatQueryHandler.swift x():1] some unrelated line"
    func feed(_ mon: QuotaLimitMonitor, _ lines: [String], at t: Date) -> [QuotaLimitMonitor.Event] {
        return lines.flatMap { mon.consume(line: $0, now: t) }
    }

    do {  // A. 单行 info 路径 + 防抖
        let mon = QuotaLimitMonitor()
        check(feed(mon, [info(0)], at: t0).isEmpty, "A1 启动即正常不应触发事件")
        check(feed(mon, [info(2)], at: t0.addingTimeInterval(30)) == [.limited], "A2 over quota>0 应触发 limited")
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(60)).isEmpty, "A3 首个正常样本仅进入防抖")
        check(mon.limited, "A4 防抖期间仍视为限额")
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(90)) == [.recovered(60)], "A5 持续正常≥20s 应触发 recovered(60s)")
        check(!mon.limited, "A6 恢复后 limited=false")
    }
    do {  // B. 多行 CheckModeFeatureQuota 路径（含夹杂无关行）
        let mon = QuotaLimitMonitor()
        check(feed(mon, feat(0, 0), at: t0).isEmpty, "B1 全 0 不触发")
        check(feed(mon, feat(1, 0), at: t0.addingTimeInterval(30)) == [.limited], "B2 modes disabled>0 应触发 limited")
        check(feed(mon, feat(0, 0), at: t0.addingTimeInterval(60)).isEmpty, "B3 首个正常样本仅防抖")
        check(feed(mon, [noise] + feat(0, 0), at: t0.addingTimeInterval(90)) == [.recovered(60)], "B4 夹杂无关行仍应 recovered")
        let mon2 = QuotaLimitMonitor()
        check(feed(mon2, feat(0, 3), at: t0) == [.limited], "B5 actions disabled>0 应触发 limited")
        let monInline = QuotaLimitMonitor()
        let inlineLimited = "20261225-104632.209 [com.apple.main-thread] [QuotaEnforcementServiceImpl.swift applyInlineQuotaEnforcement(_:chatId:):919] Inline CheckModeFeatureQuota:     2 modes disabled,     7 actions disabled"
        let inlineClear = "20261225-104633.000 [com.apple.main-thread] [QuotaEnforcementServiceImpl.swift applyInlineQuotaEnforcement(_:chatId:):919] Inline CheckModeFeatureQuota:     0 modes disabled,     0 actions disabled"
        check(feed(monInline, [inlineLimited], at: t0) == [.limited], "B6 单行 Inline CheckModeFeatureQuota>0 应触发 limited")
        check(feed(monInline, [inlineClear], at: t0.addingTimeInterval(5)).isEmpty, "B7 Inline 清零首样本防抖")
        check(feed(monInline, [inlineClear], at: t0.addingTimeInterval(35)) == [.recovered(35)], "B8 Inline 清零持续>=20s 应恢复")
    }
    do {  // C. 抖动：正常→限额反复不应误报恢复
        let mon = QuotaLimitMonitor()
        _ = feed(mon, [info(1)], at: t0)
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(10)).isEmpty, "C1")
        check(feed(mon, [info(1)], at: t0.addingTimeInterval(20)).isEmpty, "C2 再次限额不应重复 limited")
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(25)).isEmpty, "C3")
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(40)).isEmpty, "C4 距首个正常样本仅 15s 不应恢复")
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(50)) == [.recovered(50)], "C5 满 20s 后 recovered")
    }
    do {  // D. 两类信号并存：必须两类都恢复
        let mon = QuotaLimitMonitor()
        _ = feed(mon, [info(1)], at: t0)
        check(feed(mon, feat(0, 0), at: t0.addingTimeInterval(5)).isEmpty, "D1 feature 正常但 info 仍限额")
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(30)).isEmpty, "D2 info 恢复，进入防抖")
        check(feed(mon, feat(0, 0), at: t0.addingTimeInterval(31)).isEmpty, "D3")
        check(feed(mon, [info(0)], at: t0.addingTimeInterval(60)) == [.recovered(60)], "D4 两类都正常且满防抖后恢复")
    }
    do {  // E. 头部行后出现新日志条目（详情缺失）不应误判
        let mon = QuotaLimitMonitor()
        _ = feed(mon, [info(1)], at: t0)
        check(feed(mon, [featHead, noise], at: t0.addingTimeInterval(10)).isEmpty, "E1 缺详情的块应被丢弃")
        check(mon.limited, "E2 仍处于限额")
    }
    do {  // F. 文本辅助判定
        check(isQuotaDenyText("You've reached your current usage limit"), "F1")
        check(isQuotaDenyText("Tasks will be available again at 8:00 PM"), "F2")
        check(isQuotaDenyText("已达到用量上限"), "F3")
        check(!isQuotaDenyText("需要重新登录"), "F4 登录类不应视为限额")
        check(!isQuotaDenyText("Something went wrong"), "F5")
        check(normalizeSessionKey("Gemini – [进行中][X]abc, Needs attention") == "[进行中][X]abc", "F6 标题归一化")
        check(normalizeSessionKey("[管理] BitDance, Pinned, Ready") == "[管理] BitDance", "F7 置顶+Ready复合后缀归一化")
        check(normalizeSessionKey("Gemini — [管理] BitDance，已固定，需要注意") == "[管理] BitDance", "F8 中文已固定+需要注意复合后缀归一化")
        check(evaluateIgnoreQuotaSetting(envValue: "1", queueConfigIgnoreQuota: false, markerExists: false, markerContent: nil, confDefault: false).enabled, "F9 环境变量优先开启 IGNORE_QUOTA")
        check(!evaluateIgnoreQuotaSetting(envValue: "0", queueConfigIgnoreQuota: true, markerExists: true, markerContent: "1", confDefault: true).enabled, "F10 环境变量优先关闭 IGNORE_QUOTA")
        check(evaluateIgnoreQuotaSetting(envValue: nil, queueConfigIgnoreQuota: true, markerExists: false, markerContent: nil, confDefault: false).enabled, "F11 queue-config.json 开启 IGNORE_QUOTA")
        check(evaluateIgnoreQuotaSetting(envValue: nil, queueConfigIgnoreQuota: nil, markerExists: true, markerContent: "1", confDefault: false).enabled, "F12 热开关文件开启 IGNORE_QUOTA")
        check(!evaluateIgnoreQuotaSetting(envValue: nil, queueConfigIgnoreQuota: nil, markerExists: false, markerContent: nil, confDefault: false).enabled, "F13 默认关闭 IGNORE_QUOTA")
    }
    do {  // G. [Auto] 标签自动续命标题匹配
        check(isAutoTagAllowedTitle("[进行中][Auto][EndlessInvok]素材工坊B", filePaused: false), "G1 标准 [进行中][Auto] 匹配")
        check(isAutoTagAllowedTitle("“[进行中][Auto][EndlessInvok]素材工坊B”，未读", filePaused: false), "G2 带未读后缀匹配")
        check(isAutoTagAllowedTitle("[进行中][auto][BitDance]自动探索", filePaused: false), "G3 大小写不敏感匹配")
        check(!isAutoTagAllowedTitle("[已完成][Auto][EndlessInvok]素材工坊B", filePaused: false), "G4 非进行中不匹配")
        check(!isAutoTagAllowedTitle("[进行中][BitDance]R44B 常规任务", filePaused: false), "G5 无 [Auto] 不匹配")
        check(isSidebarInProgress("[进行中][Auto][X]abc, In progress"), "G6 进行中后缀判定")
    }
    do {  // H. 手机远程重连任意对话判定（默认 * 通配全部对话，亦支持指定前缀）
        check(isRemoteReconnectAllowedTitle("[管理] BitDance", prefixes: ["*"]), "H1 通配 * 匹配 [管理] BitDance")
        check(isRemoteReconnectAllowedTitle("“[管理] 键匠App”，未读", prefixes: ["*"]), "H2 通配 * 匹配带未读后缀会话")
        check(isRemoteReconnectAllowedTitle("[进行中][BitDance]R44B 常规任务", prefixes: ["*"]), "H3 通配 * 匹配 [进行中] 会话")
        check(isRemoteReconnectAllowedTitle("日常随手问答无前缀对话", prefixes: ["*"]), "H3b 通配 * 匹配无前缀普通对话")
        check(!isRemoteReconnectAllowedTitle("[进行中][BitDance]R44B 常规任务", prefixes: ["[管理]"]), "H4 显式配置 [管理] 前缀时过滤非管理会话")
        check(!isAutoContinueAllowedTitle("[管理] BitDance"), "H5 [管理] 会话绝不走自动续命通道")
        check(matchRemoteReconnectTrigger(latestUserText: "客户端重新连接上线", latestUserIdent: "userMessage.1") != nil, "H6 客户端重新连接上线 命中")
        check(matchRemoteReconnectTrigger(latestUserText: "重连上线", latestUserIdent: "userMessage.2") != nil, "H7 重连上线 命中")
        check(matchRemoteReconnectTrigger(latestUserText: "请先连上本机", latestUserIdent: "userMessage.3") != nil, "H8 请先连上本机 命中")
        check(matchRemoteReconnectTrigger(latestUserText: "连接上了", latestUserIdent: "userMessage.4") == nil, "H9 自身回复 连接上了 不触发")
        check(matchRemoteReconnectTrigger(latestUserText: "现在连上了", latestUserIdent: "userMessage.5") == nil, "H10 现在连上了 不触发")
        let longMsg = String(repeating: "这是一段很长的背景说明文字", count: 12) + "重连上线"
        check(longMsg.count > 120 && matchRemoteReconnectTrigger(latestUserText: longMsg, latestUserIdent: "userMessage.6") == nil, "H11 超长文本(>120字)不触发")
        let metaMsg = "如果我发一个消息要求客户端重新连接上线，这个需要Gemini allow检测到这个关键字"
        check(matchRemoteReconnectTrigger(latestUserText: metaMsg, latestUserIdent: "userMessage.7") == nil, "H12 元讨论文本不触发")
        check(matchRemoteReconnectTrigger(latestUserText: "重新上线", latestUserIdent: "userMessage.8") != nil, "H13 四字简写 重新上线 命中")
        check(matchRemoteReconnectTrigger(latestUserText: "重新连接", latestUserIdent: "userMessage.8b") != nil, "H13b 四字简写 重新连接 命中")
        check(matchRemoteReconnectTrigger(latestUserText: "如果我发重新上线，检测到这个关键字", latestUserIdent: "userMessage.9") == nil, "H14 重新上线 元讨论文本不触发")
    }
    do {  // I. [Auto] 独立暂停开关判定
        let autoTitle = "[进行中][Auto][EndlessInvok]素材工坊A"
        let normalTitle = "[进行中][BitDance]R44"
        check(hasAutoTagMarker(autoTitle), "I1 [Auto] 会话标记识别")
        check(!hasAutoTagMarker(normalTitle), "I2 普通 [进行中] 会话无 [Auto] 标记")
        check(!isAutoTagAllowedTitle(autoTitle, filePaused: true), "I3 暂停时 isAutoTagAllowedTitle 返回 false")
        check(!isAutoContinueAllowedTitle(autoTitle, filePaused: true), "I4 暂停时 [Auto] 会话禁止进入普通 autoContinue")
        check(!isLimitResumeAllowedTitle(autoTitle, filePaused: true), "I5 暂停时 [Auto] 会话禁止进入 limitResume")
        check(isAutoContinueAllowedTitle(normalTitle, filePaused: true), "I6 暂停时普通 [进行中] 会话照常允许 autoContinue")
        check(isAutoTagAllowedTitle(autoTitle, filePaused: false), "I7 恢复后 isAutoTagAllowedTitle 恢复匹配")
        check(isAutoContinueAllowedTitle(autoTitle, filePaused: false), "I8 恢复后 [Auto] 会话恢复 autoContinue")
    }

    // J. 对话关键词触发重启 Gemini 判定
    do {
        check(isRemoteRestartAllowedTitle("[管理] BitDance 总控"), "J1 标题前缀 [管理] 匹配")
        check(!isRemoteRestartAllowedTitle("[进行中] 开发任务"), "J2 非 [管理] 标题被拒绝")
        check(isRemoteRestartAllowedTitle("[进行中] 开发任务", prefixes: ["*"]), "J3 通配符 * 允许任意标题")

        check(matchRemoteRestartTrigger(latestUserText: "重启 Gemini", latestUserIdent: "u1") != nil, "J4 短令「重启 Gemini」命中")
        check(matchRemoteRestartTrigger(latestUserText: "重启客户端", latestUserIdent: "u2") != nil, "J5 短令「重启客户端」命中")
        check(matchRemoteRestartTrigger(latestUserText: "Please restart gemini", latestUserIdent: "u3") != nil, "J6 英文短令大小写不敏感命中")

        check(matchRemoteRestartTrigger(latestUserText: "Gemini 已重启并连接上了", latestUserIdent: "u4") == nil, "J7 自身回复排除")
        check(matchRemoteRestartTrigger(latestUserText: "已重启", latestUserIdent: "u5") == nil, "J8 短自身回复排除")
        check(matchRemoteRestartTrigger(latestUserText: "连接上了", latestUserIdent: "u6") == nil, "J9 重连回复排除")
        check(matchRemoteRestartTrigger(latestUserText: "继续", latestUserIdent: "u7") == nil, "J10 继续回复排除")

        let longMsg = String(repeating: "啊", count: 61) + "重启 Gemini"
        check(matchRemoteRestartTrigger(latestUserText: longMsg, latestUserIdent: "u8") == nil, "J11 超长文本(>60字)排除")

        let userReqMsg = "需要在 Gemini Allow 这个工具加一个重启 Gemini 的命令，就是通过对话，我可以直接通过关键词让 Gemini Allow 帮我重启 Gemini 这个应用。"
        check(matchRemoteRestartTrigger(latestUserText: userReqMsg, latestUserIdent: "u9") == nil, "J12 用户需求原话排除")
        check(matchRemoteRestartTrigger(latestUserText: "帮我加一个重启 Gemini 功能", latestUserIdent: "u10") == nil, "J13 短元讨论文本排除")
        check(matchRemoteRestartTrigger(latestUserText: "测试重启 Gemini", latestUserIdent: "u11") == nil, "J14 测试元讨论文本排除")

        let tmpStatePath = "/tmp/gemini-allow-selftest-restart-\(getpid()).json"
        defer { try? FileManager.default.removeItem(atPath: tmpStatePath) }
        var st = RemoteRestartState()
        let baseEpoch: Double = 1_700_000_000
        let testSig = "u1|重启 Gemini|42"
        recordRestartTriggered(
            state: &st,
            sessionKey: "[管理] 总控",
            sidebarId: "sidebar.conversation.abc",
            sig: testSig,
            trigger: "重启 Gemini",
            nowEpoch: baseEpoch,
            replyText: "Gemini 已重启并连接上了"
        )
        saveRemoteRestartState(st, to: tmpStatePath)
        let loaded = loadRemoteRestartState(from: tmpStatePath)
        check(isRestartSignatureHandled(state: loaded, sessionKey: "[管理] 总控", sidebarId: nil, sig: testSig), "J15 持久化签名按 sessionKey 去重")
        check(isRestartSignatureHandled(state: loaded, sessionKey: "其他标题", sidebarId: "sidebar.conversation.abc", sig: testSig), "J16 持久化签名按 sidebarId 去重")
        check(!isRestartSignatureHandled(state: loaded, sessionKey: "[管理] 总控", sidebarId: "sidebar.conversation.abc", sig: "u2|重启 Gemini|43"), "J17 新消息签名不被旧记录拦截")
        check(isRestartInGlobalCooldown(state: loaded, nowEpoch: baseEpoch + 10, cooldownSec: 60), "J18 60s 全局冷却期内拦截")
        check(!isRestartInGlobalCooldown(state: loaded, nowEpoch: baseEpoch + 65, cooldownSec: 60), "J19 超过 60s 全局冷却后放行")
        check(loaded.pendingReply?.sessionKey == "[管理] 总控" && loaded.pendingReply?.sidebarId == "sidebar.conversation.abc", "J20 pendingReply 持久化读写正确")
    }

    // ---- K) Gemini 1.156.8.1774+ 与旧版双兼容确认按钮识别 & 零误触单测 ----
    do {
        // 模拟旧版 ~/.gemini-allow.conf 写死 Command Return ALLOW_NEEDLE 的场景，确保新版 1.156.8+ 依然原生生效
        let legacyOnlyNeedles = [
            "允许，键盘快捷键为 Command Return",
            "Allow, keyboard shortcut Command Return",
            "允许一次，键盘快捷键为 Command Return",
            "Allow once, keyboard shortcut Command Return",
            "继续，键盘快捷键为 Command Return",
            "Continue, keyboard shortcut Command Return"
        ]

        // K1: 新版 1.156.8+ 允许文案（简繁英 + 快捷键角标变体）
        let newAllowTitles = [
            "允许", "允許", "Allow",
            "允许 ⌘↩", "允许 ⌘↵", "允许 ⌘⏎", "允许 ⌘Return", "允许 ⏎", "允许\n⌘↩", "允许, ⌘↩",
            "Allow ⌘↩", "Allow ⌘↵", "Allow ⏎", "Allow\n⌘↩",
            "允许一次", "允許一次", "Allow once", "允许一次 ⌘↩", "Allow once ⌘↵",
            "始终允许", "一律允許", "Always allow", "始终允许 ⌘↩", "Always allow ⌘↩",
            "在此对话中允许", "在這個對話中允許", "允許此對話使用", "Allow for this chat", "Allow for this chat ⌘↩"
        ]
        for t in newAllowTitles {
            let inp = ButtonEvalInput(title: t)
            check(isAllowConfirmationButton(inp, customAllowNeedles: legacyOnlyNeedles), "K1 新版允许按钮命中: \(t.replacingOccurrences(of: "\n", with: "\\n"))")
            check(!isDenyConfirmationButton(inp), "K1b 新版允许按钮不被误判为拒绝: \(t.replacingOccurrences(of: "\n", with: "\\n"))")
        }

        // K2: 配对拒绝按钮的 '继续'/'繼續'/'Continue' 命中，无配对无角标孤立 '继续'/'Continue' 不误触
        for cont in ["继续", "繼續", "Continue"] {
            let paired = ButtonEvalInput(title: cont, hasPairedDenySibling: true)
            check(isAllowConfirmationButton(paired, customAllowNeedles: legacyOnlyNeedles), "K2 配对拒绝按钮时命中: \(cont)")
            let badged = ButtonEvalInput(title: "\(cont) ⌘↩", hasPairedDenySibling: false)
            check(isAllowConfirmationButton(badged, customAllowNeedles: legacyOnlyNeedles), "K2b 带快捷键角标时命中: \(cont) ⌘↩")
            let standalone = ButtonEvalInput(title: cont, hasPairedDenySibling: false)
            check(!isAllowConfirmationButton(standalone, customAllowNeedles: legacyOnlyNeedles), "K2c 无角标无配对孤立按钮防误触: \(cont)")
        }

        // K3: 子级 AXStaticText 组合（按钮 AXTitle 为空，标题与快捷键徽章拆分在 AXChildren 中）
        let childAllow1 = ButtonEvalInput(title: "", desc: "", childTexts: ["允许", "⌘↩"])
        let resChild1 = evaluateAllowConfirmationButton(childAllow1, customAllowNeedles: legacyOnlyNeedles)
        check(resChild1.matched && resChild1.displayLabel == "允许 ⌘↩", "K3a 子级 AXStaticText ['允许', '⌘↩'] 组合命中")
        let childAllow2 = ButtonEvalInput(title: "", desc: "", childTexts: ["Allow once", "⌘", "↩"])
        check(isAllowConfirmationButton(childAllow2, customAllowNeedles: legacyOnlyNeedles), "K3b 子级 AXStaticText ['Allow once', '⌘', '↩'] 拆分键帽命中")
        let childContBadged = ButtonEvalInput(title: "", desc: "", childTexts: ["Continue", "⌘↩"])
        check(isAllowConfirmationButton(childContBadged, customAllowNeedles: legacyOnlyNeedles), "K3c 子级 AXStaticText ['Continue', '⌘↩'] 命中")
        let childDeny = ButtonEvalInput(title: "", desc: "", childTexts: ["不允许", "Esc"])
        check(isDenyConfirmationButton(childDeny) && !isAllowConfirmationButton(childDeny, customAllowNeedles: legacyOnlyNeedles), "K3d 子级 AXStaticText ['不允许', 'Esc'] 拒绝拦截")

        // K4: 明确确认允许 AXIdentifier 直接放行 + AXSheet action-button-1
        for aid in ["agentBrowser.allow", "SensitiveSiteConfirmationCardAllowButton", "drive.approvals.approve"] {
            let idOnly = ButtonEvalInput(ident: aid, title: "")
            check(isAllowConfirmationButton(idOnly, customAllowNeedles: legacyOnlyNeedles), "K4a 明确允许 AXIdentifier 命中: \(aid)")
        }
        let sheetBtn = ButtonEvalInput(ident: "action-button-1", title: "Allow", inMessagesContext: false, inSheetContext: true)
        check(isAllowConfirmationButton(sheetBtn, customAllowNeedles: legacyOnlyNeedles), "K4b AXSheet action-button-1 命中")
        let sheetConnect = ButtonEvalInput(ident: "action-button-1", title: "Connect", inMessagesContext: false, inSheetContext: true)
        check(isAllowConfirmationButton(sheetConnect, customAllowNeedles: legacyOnlyNeedles, allowFolderVerbs: true), "K4c 文件夹弹窗 Connect 命中")

        // K5: 旧版 Gemini Command Return 后缀 100% 向下兼容
        let legacyAllowTitles = [
            "允许，键盘快捷键为 Command Return",
            "允许, keyboard shortcut Command Return",
            "允许一次，键盘快捷键为 Command Return",
            "继续，键盘快捷键为 Command Return",
            "Allow, keyboard shortcut Command Return",
            "Allow，键盘快捷键为 Command Return",
            "Allow once, keyboard shortcut Command Return",
            "Continue, keyboard shortcut Command Return"
        ]
        for lt in legacyAllowTitles {
            check(isAllowConfirmationButton(ButtonEvalInput(title: lt), customAllowNeedles: legacyOnlyNeedles), "K5 旧版 Command Return 100% 兼容命中: \(lt)")
        }

        // K6: 新旧版拒绝/取消文案、Esc 角标与拒绝 AXIdentifier 100% 拒绝拦截
        let denyTitles = [
            "不允许", "不允許", "不允许 Esc", "不允許 Esc",
            "拒绝", "拒絕", "拒绝 Esc", "拒絕 Esc",
            "Don’t allow", "Don't allow", "Don’t Allow", "Don't Allow", "Don’t allow Esc", "Don't allow Esc",
            "Deny", "Deny Esc",
            "取消", "Cancel", "取消 Esc", "Cancel Esc",
            "以后再说", "暫時不要", "Not now", "Not now Esc",
            "取消，键盘快捷键为 Escape", "Cancel, keyboard shortcut Escape"
        ]
        for dt in denyTitles {
            let din = ButtonEvalInput(title: dt)
            check(isDenyConfirmationButton(din), "K6a 拒绝按钮识别命中: \(dt)")
            check(!isAllowConfirmationButton(din, customAllowNeedles: legacyOnlyNeedles), "K6b 拒绝按钮绝不误点: \(dt)")
        }
        for did in ["agentBrowser.deny", "agentBrowser.card.cancel", "SensitiveSiteConfirmationCardDenyButton", "action-button-2", "CancelButton", "drive.approvals.cancel"] {
            let din = ButtonEvalInput(ident: did, title: "Allow")
            check(isDenyConfirmationButton(din) && !isAllowConfirmationButton(din, customAllowNeedles: legacyOnlyNeedles), "K6c 拒绝 AXIdentifier 优先拦截: \(did)")
        }

        // K7: 已拒绝墓碑状态 (MCP_INLINE_CONSENT_DECLINED) 绝不误触且不误作配对拒绝按钮
        for tomb in ["Declined", "已拒绝", "已拒絕"] {
            let tin = ButtonEvalInput(title: tomb)
            check(!isAllowConfirmationButton(tin, customAllowNeedles: legacyOnlyNeedles) && !isDenyConfirmationButton(tin), "K7 墓碑状态零误触: \(tomb)")
        }

        // K8: 侧边栏会话行、用户消息气泡、设置窗口、工具栏/输入框与正文段落 100% 零误触
        let sidebarRow = ButtonEvalInput(ident: "sidebar.conversation.c_12345", title: "允许")
        check(!isAllowConfirmationButton(sidebarRow, customAllowNeedles: legacyOnlyNeedles), "K8a 侧边栏会话行含'允许'零误触")
        let userMsg1 = ButtonEvalInput(ident: "userMessage.bubble.1", title: "允许")
        check(!isAllowConfirmationButton(userMsg1, customAllowNeedles: legacyOnlyNeedles), "K8b userMessage ident 文本为'允许'零误触")
        let userMsg2 = ButtonEvalInput(title: "Allow", insideUserMessage: true)
        check(!isAllowConfirmationButton(userMsg2, customAllowNeedles: legacyOnlyNeedles), "K8c 用户消息子节点文本为'Allow'零误触")
        let settingsBtn1 = ButtonEvalInput(title: "Allow all apps", isSettingsWindow: true)
        let settingsBtn2 = ButtonEvalInput(title: "Allow", isSettingsWindow: true)
        let nonSettingsSubstr = ButtonEvalInput(title: "Allow all apps", isSettingsWindow: false)
        check(!isAllowConfirmationButton(settingsBtn1, customAllowNeedles: legacyOnlyNeedles) && !isAllowConfirmationButton(settingsBtn2, customAllowNeedles: legacyOnlyNeedles) && !isAllowConfirmationButton(nonSettingsSubstr, customAllowNeedles: legacyOnlyNeedles), "K8d 设置窗口及 'Allow all apps' 零误触")
        let proseParagraph = ButtonEvalInput(title: "此方案允许你在本地安全运行自动化测试，无需每次重复修改配置。")
        check(!isAllowConfirmationButton(proseParagraph, customAllowNeedles: ["允许"]), "K8e 即使 ALLOW_NEEDLE 含短词'允许'也绝不误点正文段落")
        let codeCopyBtn = ButtonEvalInput(ident: "copy-button-code-widget-0", title: "允许")
        let sendWithReturn = ButtonEvalInput(ident: "send_button", title: "Send (Return)")
        let disabledAllow = ButtonEvalInput(enabled: false, title: "允许 ⌘↩")
        check(!isAllowConfirmationButton(codeCopyBtn, customAllowNeedles: legacyOnlyNeedles) && !isAllowConfirmationButton(sendWithReturn, customAllowNeedles: legacyOnlyNeedles) && !isAllowConfirmationButton(disabledAllow, customAllowNeedles: legacyOnlyNeedles), "K8f 工具栏/复制/发送/禁用按钮零误触")
    }

    check(
        parseNoFocusStealPolicyAX(args: [], envVal: nil) == true
            && parseNoFocusStealPolicyAX(args: ["--allow-focus-steal"], envVal: nil) == false
            && parseNoFocusStealPolicyAX(args: ["--no-focus-steal"], envVal: "0") == true
            && parseNoFocusStealPolicyAX(args: [], envVal: "0") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "false") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "1") == true
            && shouldAllowFocusElevationAX(noFocusSteal: true, requestedActivate: true) == false
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: true) == true
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: false) == false,
        "H84 默认 --no-focus-steal 策略与 --allow-focus-steal / 环境变量覆盖及 focus elevation 硬门禁判定精确"
    )
    check(
        isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Rename this chat", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What’s next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What's next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "接下来做什么？", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Describe a task", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: composerInputId, desc: "Rename this chat", placeholder: ""),
        "H85 重命名候选框严格拒绝 AXTextArea 与 What’s next 等对话输入框文案，绝不误写入聊天框"
    )
    check(
        parseKeepAwakeMode("off") == .off
            && parseKeepAwakeMode("0") == .off
            && parseKeepAwakeMode(nil) == .off
            && parseKeepAwakeMode("system") == .system
            && parseKeepAwakeMode("idle") == .system
            && parseKeepAwakeMode("display") == .display
            && parseKeepAwakeMode("on") == .display
            && parseKeepAwakeMode("1") == .display
            && !shouldHoldKeepAwakeAssertion(mode: .off, acOnly: false, onACPower: true, isStopped: false)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: true)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: false, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .system, acOnly: true, onACPower: true, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: false),
        "H86 KEEP_AWAKE_MODE 解析与 AC/STOP 防休眠断言条件判定精确"
    )
    check(
        preferredSidebarIdForChat(uuid: "c_3c066c9958776141", robinId: "c_33aa0c83442a2948") == "sidebar.conversation.c_3c066c9958776141"
            && preferredSidebarIdForChat(uuid: "uuid-any-1", robinId: "c_1234567890abcdef") == "sidebar.conversation.c_1234567890abcdef",
        "E48 preferredSidebarIdForChat 优先使用 Gemini 1.159 真实 c_* 会话 UUID 并兼容旧 uuid-*"
    )

    if failures.isEmpty {
        print("selftest-quota: \(checks) checks PASSED")
        return true
    }
    for f in failures { print("selftest-quota FAIL: \(f)") }
    print("selftest-quota: \(failures.count)/\(checks) FAILED")
    return false
}

if CommandLine.arguments.contains("--selftest-quota") {
    exit(runQuotaSelfTest() ? 0 : 1)
}

func runEventsSelfTest() -> Bool {
    var failures: [String] = []
    var checks = 0
    func check(_ cond: Bool, _ msg: String) {
        checks += 1
        if !cond { failures.append(msg) }
    }

    let fm = FileManager.default
    let tmpDir = "/tmp/gemini-allow-selftest-events-\(getpid())"
    let userDir = tmpDir + "/user0"
    let dbPath = userDir + "/ChatInfo2.store"
    try? fm.removeItem(atPath: tmpDir)
    try? fm.createDirectory(atPath: userDir, withIntermediateDirectories: true)
    defer { try? fm.removeItem(atPath: tmpDir) }

    var db: OpaquePointer?
    guard sqlite3_open(dbPath, &db) == SQLITE_OK, let handle = db else {
        print("selftest-events FAIL: cannot create temp sqlite db")
        return false
    }
    func execSql(_ sql: String) {
        _ = sqlite3_exec(handle, sql, nil, nil, nil)
    }
    execSql("CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL);")
    execSql("CREATE TABLE ZCHATMESSAGESTOREDMODEL (ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER);")
    execSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-any-1', 'c_1234567890abcdef', 100.0);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 1, 1, 98.0, 20);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 2, 0, 100.0, 180);")

    let obs = ChatStoreMetaObserver(cacheBase: tmpDir, refreshIntervalSec: 0.0)
    let robinSid = "sidebar.conversation.c_1234567890abcdef"
    let uuidSid = "sidebar.conversation.uuid-any-1"
    let t0 = Date(timeIntervalSince1970: 1_800_000_000)

    // 1. 启动基线：不触发短消息事件，且启动基线消息不触发重连切屏
    _ = obs.refreshIfNeeded(now: t0, seedOnly: true)
    check(obs.takeRemoteUserShortTurnConvIds().isEmpty, "E1 启动基线不应触发短消息重连事件")
    check(obs.bootMaxMsgIdxBySidebarId[robinSid] == 2, "E2 robinConversationId 基线索引映射为 2")
    check(obs.bootMaxMsgIdxBySidebarId[uuidSid] == 2, "E3 chatUuid 基线索引映射为 2")
    check(!obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: true, lastInspectedWatermark: nil), "E4 启动前历史未读会话不应触发盲切")

    // 2. 新增长用户提示词（ZBYTESIZE=2048 > 512）：不应触发重连短消息切屏
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 120.0 WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 3, 1, 120.0, 2048);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(5))
    check(obs.takeRemoteUserShortTurnConvIds().isEmpty, "E5 长任务提示词(>512B)不应触发重连切屏")
    check(!obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: true, lastInspectedWatermark: nil), "E6 长提示词即使带未读角标也不走重连切屏")

    // 3. 新增助手回复（ZISUSERTURN=0）：不应触发重连短消息切屏
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 135.0 WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 4, 0, 135.0, 64);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(10))
    check(obs.takeRemoteUserShortTurnConvIds().isEmpty, "E7 助手回合(isUserTurn=0)不应触发重连切屏")
    check(!obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: true, lastInspectedWatermark: nil), "E8 助手未读回复不应触发重连切屏")

    // 4. 用户在任意对话发短指令（如「重新上线」，ZISUSERTURN=1, ZBYTESIZE=24）：精确触发一次并支持水位线去重
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 150.0 WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 5, 1, 150.0, 24);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(15))
    let shortHits = obs.takeRemoteUserShortTurnConvIds()
    check(shortHits.contains(robinSid) && shortHits.contains(uuidSid), "E9 短用户回合同时命中 robinSid 与 uuidSid")
    check(obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: false, lastInspectedWatermark: nil), "E10 水位线未巡检时允许精确跳转一次")
    let wm5 = obs.reconnectWatermarkToken(for: robinSid)
    check(wm5 == "short:5", "E11 重连水位线 token 为 short:5")
    check(!obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: true, lastInspectedWatermark: wm5), "E12 同一水位线巡检后彻底静默不重复切屏")

    // 5. 再次发送下一条新短指令（idx=6）：水位线推进后重新放行一次
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 180.0 WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 6, 1, 180.0, 18);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(20))
    _ = obs.takeRemoteUserShortTurnConvIds()
    check(obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: false, lastInspectedWatermark: wm5), "E13 水位线推进(idx=6)后再次精确放行")
    let wm6 = obs.reconnectWatermarkToken(for: robinSid)

    // 6. 关键真实场景回归：用户发「重新上线」(idx=7, isUser=1, 12B) 后云端立即秒回助手消息 (idx=8, isUser=0, 220B)，
    //    SQLite 轮询时最新行已是助手消息 (isUser=0)，仍必须准确识别 idx=7 短用户回合并保持待重连直到巡检完成！
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 210.0 WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 7, 1, 209.0, 12);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 8, 0, 210.0, 220);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(25))
    let fastReplyHits = obs.takeRemoteUserShortTurnConvIds()
    check(fastReplyHits.contains(robinSid), "E14 助手秒回覆盖最新行后仍能捕获 idx=7 短用户重连事件")
    check(obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: true, lastInspectedWatermark: wm6), "E15 助手秒回后重连水位线(short:7)仍保持可巡检")
    let wm7 = obs.reconnectWatermarkToken(for: robinSid)
    check(!obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: true, lastInspectedWatermark: wm7), "E16 标记 short:7 已巡检后不再重复触发")

    // 7. 默认配置校验：零盲扫 + 任意对话重连 + 专用副窗口
    check(isRemoteReconnectAllowedTitle("任意未加标签的普通对话", prefixes: ["*"]), "E17 任意普通对话支持重新上线")
    check(isRemoteReconnectAllowedTitle("[进行中][BitDance]子任务对话", prefixes: ["*"]), "E18 子任务对话支持重新上线")

    // 8. Allow 自回声过滤校验：避免 Allow 点击写入的 192B 短消息误触发 RECONNECT 事件巡检
    check(isRecentAllowSelfEcho(sidebarId: robinSid, byteSize: 192, now: t0.addingTimeInterval(5), byConv: [robinSid: t0], lastAny: .distantPast), "E19 同会话 25s 内 192B Allow 回声应被过滤")
    check(!isRecentAllowSelfEcho(sidebarId: robinSid, byteSize: 600, now: t0.addingTimeInterval(5), byConv: [robinSid: t0], lastAny: .distantPast), "E20 同会话 >320B 消息不应被当作 Allow 回声")
    check(!isRecentAllowSelfEcho(sidebarId: robinSid, byteSize: 192, now: t0.addingTimeInterval(30), byConv: [robinSid: t0], lastAny: .distantPast), "E21 超过 25s 窗口后不再过滤")
    check(isRecentAllowSelfEcho(sidebarId: uuidSid, byteSize: 192, now: t0.addingTimeInterval(4), byConv: [:], lastAny: t0), "E22 全局 10s 内 192B 精确匹配应过滤")
    check(!isRecentAllowSelfEcho(sidebarId: uuidSid, byteSize: 24, now: t0.addingTimeInterval(4), byConv: [:], lastAny: t0), "E23 非 192B 真实短指令不应被全局回声误杀")

    // 9. 切窗目标校验：防止串窗发送或误写水位线
    check(isSwitchTargetMatched(targetCid: "cid-bd", targetRk: "[管理] BitDance", windowTitle: "Gemini — [管理] BitDance", selectedSidebarId: "cid-other", selectedSidebarTitle: "[管理] Other"), "E24 窗口标题精确命中目标")
    check(!isSwitchTargetMatched(targetCid: "cid-bd", targetRk: "[管理] BitDance", windowTitle: "Gemini — [管理] PondHeist", selectedSidebarId: "cid-bd", selectedSidebarTitle: "[管理] BitDance"), "E25 窗口标题停留在另一会话时必须判定不匹配")
    check(isSwitchTargetMatched(targetCid: "cid-bd", targetRk: "[管理] BitDance", windowTitle: "Gemini", selectedSidebarId: "cid-bd", selectedSidebarTitle: ""), "E26 通用 Gemini 标题可通过侧边栏选中 ID 校验命中")
    check(!isSwitchTargetMatched(targetCid: "cid-bd", targetRk: "[管理] BitDance", windowTitle: "Gemini", selectedSidebarId: nil, selectedSidebarTitle: ""), "E27 通用标题且无侧边栏选中信息时必须拒绝")

    // 10. Relay 开关双向暂停标记校验
    let relayTmpDir = NSTemporaryDirectory() + "gemini_allow_relay_selftest_\(UUID().uuidString)"
    try? fm.createDirectory(atPath: relayTmpDir, withIntermediateDirectories: true)
    let tmpNoRelay = relayTmpDir + "/.gemini-allow.NORELAY"
    let tmpPause = relayTmpDir + "/PAUSE"
    check(!isRelayFilePaused(fm: fm, paths: [tmpNoRelay, tmpPause]), "E28 无暂停标记时 Relay 为开启")
    fm.createFile(atPath: tmpNoRelay, contents: Data("1\n".utf8))
    check(isRelayFilePaused(fm: fm, paths: [tmpNoRelay, tmpPause]), "E29 NORELAY 存在时 Relay 为暂停")
    try? fm.removeItem(atPath: tmpNoRelay)
    fm.createFile(atPath: tmpPause, contents: Data())
    check(isRelayFilePaused(fm: fm, paths: [tmpNoRelay, tmpPause]), "E30 PAUSE 存在时 Relay 同样为暂停")
    try? fm.removeItem(atPath: relayTmpDir)

    // 11. 缓存重排 (reindex)、静默重索引、陈旧归档首见与终态会话屏蔽回归校验
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 250.0 WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("UPDATE ZCHATMESSAGESTOREDMODEL SET ZMESSAGEINDEX = ZMESSAGEINDEX + 260 WHERE ZCHATUUID = 'uuid-any-1';")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(30))
    _ = obs.takeRemoteUserShortTurnConvIds()
    let wmPreReindex = obs.reconnectWatermarkToken(for: robinSid)
    // Case B (with newer lastUpdatedTime): idx 268 -> reindexed 0..13 with new short turn idx=12 & reply idx=13
    execSql("DELETE FROM ZCHATMESSAGESTOREDMODEL WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 12, 1, 280.0, 24);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 13, 0, 281.0, 220);")
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 281.0 WHERE ZCHATUUID = 'uuid-any-1';")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(35))
    let reindexShortHits = obs.takeRemoteUserShortTurnConvIds()
    let wmReindex12 = obs.reconnectWatermarkToken(for: robinSid)
    check(reindexShortHits.contains(robinSid), "E31 缓存重排索引回退(268->13)且时间戳推进时必须触发短用户重连事件")
    check((obs.bootMaxMsgIdxBySidebarId[robinSid] ?? Int.max) < 12, "E31b 缓存重排后 bootMax 必须重新锚定低于新短回合 idx=12")
    check(wmReindex12 == "short:12#1", "E31c 缓存重排后的水位线 token 应包含 #1 epoch (\(wmReindex12 ?? "nil"))")
    check(obs.shouldInspectForReconnect(sidebarId: robinSid, hasUnreadBadge: false, lastInspectedWatermark: wmPreReindex), "E31d 重排新短回合应通过 shouldInspectForReconnect")

    // E32: Follow-up short turn idx=14 after reindex fires cleanly
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 300.0 WHERE ZCHATUUID = 'uuid-any-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-any-1', 14, 1, 300.0, 24);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(40))
    let followUpHits = obs.takeRemoteUserShortTurnConvIds()
    check(followUpHits.contains(robinSid) && obs.reconnectWatermarkToken(for: robinSid) == "short:14#1", "E32 缓存重排后的后续短指令(idx=14)应持续正常触发")

    // E33: Silent reindex (idx drops from 267 to 9, unchanged ZLASTUPDATEDTIME) -> 0 events, then next turn fires
    execSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-silent-1', 'c_silentreindex01', 500.0);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-silent-1', 267, 0, 500.0, 300);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(45))
    _ = obs.takeRemoteUserShortTurnConvIds()
    let silentSid = "sidebar.conversation.c_silentreindex01"
    execSql("DELETE FROM ZCHATMESSAGESTOREDMODEL WHERE ZCHATUUID = 'uuid-silent-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-silent-1', 8, 1, 498.0, 24);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-silent-1', 9, 0, 500.0, 300);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(50))
    let silentHits = obs.takeRemoteUserShortTurnConvIds()
    check(silentHits.isEmpty && obs.bootMaxMsgIdxBySidebarId[silentSid] == 9, "E33 时间戳未推进的静默重索引(267->9)不应误触发且重锚定 bootMax=9")
    execSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 520.0 WHERE ZCHATUUID = 'uuid-silent-1';")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-silent-1', 10, 1, 520.0, 24);")
    _ = obs.refreshIfNeeded(now: t0.addingTimeInterval(55))
    check(obs.takeRemoteUserShortTurnConvIds().contains(silentSid), "E33b 静默重索引重锚定后下一个真实短指令(idx=10)应正常触发")

    // E34: First-sight stale archived chat (> 600s old in real CoreData epoch) seeds silently
    let realNow = t0.addingTimeInterval(60)
    let staleCdTime = realNow.addingTimeInterval(-7200.0).timeIntervalSinceReferenceDate
    execSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-stale-1', 'c_stalearchived01', \(staleCdTime));")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-stale-1', 20, 1, \(staleCdTime - 1.0), 24);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-stale-1', 21, 0, \(staleCdTime), 300);")
    _ = obs.refreshIfNeeded(now: realNow)
    let staleHits = obs.takeRemoteUserShortTurnConvIds()
    let staleSid = "sidebar.conversation.c_stalearchived01"
    check(!staleHits.contains(staleSid) && obs.bootMaxMsgIdxBySidebarId[staleSid] == 21, "E34 首次进入列表的陈旧归档会话(2小时前)应静默建基线不误触发")

    // E35 & E36: Terminal title exclusion
    check(
        isTerminalArchivedSessionTitle("[已完成][PocketFun]Wave26")
            && isTerminalArchivedSessionTitle("[已废弃][Elu3D]V12")
            && isTerminalArchivedSessionTitle("[已归档]旧任务")
            && isTerminalArchivedSessionTitle("[已取消]旧任务")
            && !isTerminalArchivedSessionTitle("[管理] Gemini Allow")
            && !isTerminalArchivedSessionTitle("[进行中][BitDance]R44B")
            && !isTerminalArchivedSessionTitle("日常随手问答"),
        "E35 终态标签识别准确区分归档与活跃/管理会话"
    )
    check(
        !isAssistantReconnectAllowedTitle("[已完成][PocketFun]Wave26", prefixes: ["*"])
            && !isAssistantReconnectAllowedTitle("[已废弃][Elu3D]V12", prefixes: ["*"])
            && isAssistantReconnectAllowedTitle("[管理] Gemini Allow", prefixes: ["*"])
            && isAssistantReconnectAllowedTitle("[进行中][TypewriterKeyboard]V504", prefixes: ["*"]),
        "E36 assistantReconnect 通配作用域自动屏蔽 [已完成]/[已废弃] 等终态会话"
    )

    // 12. E37 & E38: In-place assistant growth & short Allow-ack noise filter
    _ = obs.takeRemoteActivityConvIds()
    _ = obs.takeCompletedAssistantTurnConvIds()
    execSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-grow-1', 'c_growtest000001', 600.0);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-grow-1', 1, 1, 598.0, 2000);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-grow-1', 2, 0, 600.0, 284);")
    _ = obs.refreshIfNeeded(now: realNow.addingTimeInterval(5))
    let growSid = "sidebar.conversation.c_growtest000001"
    _ = obs.takeRemoteActivityConvIds()
    _ = obs.takeCompletedAssistantTurnConvIds()
    execSql("UPDATE ZCHATMESSAGESTOREDMODEL SET ZBYTESIZE = 5416 WHERE ZCHATUUID = 'uuid-grow-1' AND ZMESSAGEINDEX = 2;")
    _ = obs.refreshIfNeeded(now: realNow.addingTimeInterval(10))
    let growAct = obs.takeRemoteActivityConvIds()
    let growDone = obs.takeCompletedAssistantTurnConvIds()
    check(
        growAct.contains(growSid)
            && growDone.contains(growSid)
            && (obs.reindexEpochBySidebarId[growSid] ?? 0) == 0,
        "E37 同索引助手流式文本增量落盘(284->5416)应唤醒完成回调且不误增 reindexEpoch"
    )
    execSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-ack-1', 'c_allowack000001', 610.0);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-ack-1', 1, 1, 609.0, 193);")
    execSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-ack-1', 2, 0, 610.0, 226);")
    _ = obs.refreshIfNeeded(now: realNow.addingTimeInterval(15))
    let ackDone = obs.takeCompletedAssistantTurnConvIds()
    check(!ackDone.contains("sidebar.conversation.c_allowack000001"), "E38 小字节 Allow 确认回执(226B<240B)不应触发 completedAssistantTurn")

    // 13. E39 & E40: Real-time kqueue WAL & diagnostic log wakeup (<0.8s against 3.0s timeout)
    let fsDir = NSTemporaryDirectory() + "gemini_allow_fswatch_\(getpid())"
    try? fm.createDirectory(atPath: fsDir, withIntermediateDirectories: true)
    let testStore = fsDir + "/ChatInfo2.store"
    let testWal = testStore + "-wal"
    let testDiag = fsDir + "/diagnostic_01.log"
    fm.createFile(atPath: testStore, contents: Data())
    fm.createFile(atPath: testWal, contents: Data())
    fm.createFile(atPath: testDiag, contents: Data())
    let fsMon = FileEventWakeupMonitor()
    defer {
        fsMon.stop()
        try? fm.removeItem(atPath: fsDir)
    }
    _ = fsMon.waitForEvents(timeoutSec: 0.05, coalesceSec: 0.0, dbFilesProvider: { [testStore] }, diagFilesProvider: { [fsDir, testDiag] })
    DispatchQueue.global().asyncAfter(deadline: .now() + 0.05) {
        if let fh = FileHandle(forWritingAtPath: testWal) {
            fh.seekToEndOfFile()
            fh.write(Data("wal-write\n".utf8))
            fh.closeFile()
        }
    }
    let tWalStart = Date()
    let walWake = fsMon.waitForEvents(timeoutSec: 3.0, coalesceSec: 0.04, dbFilesProvider: { [testStore] }, diagFilesProvider: { [fsDir, testDiag] })
    let walElapsed = Date().timeIntervalSince(tWalStart)
    check(walWake.wokenByEvent && walWake.dbDirty && walElapsed < 0.8, String(format: "E39 kqueue WAL 写入实时唤醒 (%.3fs)", walElapsed))

    DispatchQueue.global().asyncAfter(deadline: .now() + 0.05) {
        if let fh = FileHandle(forWritingAtPath: testDiag) {
            fh.seekToEndOfFile()
            fh.write(Data("diag-append\n".utf8))
            fh.closeFile()
        }
    }
    let tDiagStart = Date()
    let diagWake = fsMon.waitForEvents(timeoutSec: 3.0, coalesceSec: 0.04, dbFilesProvider: { [testStore] }, diagFilesProvider: { [fsDir, testDiag] })
    let diagElapsed = Date().timeIntervalSince(tDiagStart)
    check(diagWake.wokenByEvent && diagWake.diagDirty && diagElapsed < 0.8, String(format: "E40 kqueue diagnostic 日志写入实时唤醒 (%.3fs)", diagElapsed))

    sqlite3_close(handle)
    check(
        parseNoFocusStealPolicyAX(args: [], envVal: nil) == true
            && parseNoFocusStealPolicyAX(args: ["--allow-focus-steal"], envVal: nil) == false
            && parseNoFocusStealPolicyAX(args: ["--no-focus-steal"], envVal: "0") == true
            && parseNoFocusStealPolicyAX(args: [], envVal: "0") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "false") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "1") == true
            && shouldAllowFocusElevationAX(noFocusSteal: true, requestedActivate: true) == false
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: true) == true
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: false) == false,
        "H84 默认 --no-focus-steal 策略与 --allow-focus-steal / 环境变量覆盖及 focus elevation 硬门禁判定精确"
    )
    check(
        isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Rename this chat", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What’s next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What's next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "接下来做什么？", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Describe a task", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: composerInputId, desc: "Rename this chat", placeholder: ""),
        "H85 重命名候选框严格拒绝 AXTextArea 与 What’s next 等对话输入框文案，绝不误写入聊天框"
    )
    check(
        parseKeepAwakeMode("off") == .off
            && parseKeepAwakeMode("0") == .off
            && parseKeepAwakeMode(nil) == .off
            && parseKeepAwakeMode("system") == .system
            && parseKeepAwakeMode("idle") == .system
            && parseKeepAwakeMode("display") == .display
            && parseKeepAwakeMode("on") == .display
            && parseKeepAwakeMode("1") == .display
            && !shouldHoldKeepAwakeAssertion(mode: .off, acOnly: false, onACPower: true, isStopped: false)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: true)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: false, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .system, acOnly: true, onACPower: true, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: false),
        "H86 KEEP_AWAKE_MODE 解析与 AC/STOP 防休眠断言条件判定精确"
    )
    check(
        preferredSidebarIdForChat(uuid: "c_3c066c9958776141", robinId: "c_33aa0c83442a2948") == "sidebar.conversation.c_3c066c9958776141"
            && preferredSidebarIdForChat(uuid: "uuid-any-1", robinId: "c_1234567890abcdef") == "sidebar.conversation.c_1234567890abcdef",
        "E48 preferredSidebarIdForChat 优先使用 Gemini 1.159 真实 c_* 会话 UUID 并兼容旧 uuid-*"
    )
    check(
        normalizeSessionKey("[管理] PocketFun 底层, pinned") == "[管理] PocketFun 底层"
            && normalizeSessionKey("Gemini – [管理] PocketFun 底层, in progress") == "[管理] PocketFun 底层"
            && isRecentAllowSelfEcho(sidebarId: uuidSid, byteSize: 193, now: t0.addingTimeInterval(4), byConv: [:], lastAny: t0)
            && !isRecentAllowSelfEcho(sidebarId: uuidSid, byteSize: 24, now: t0.addingTimeInterval(4), byConv: [:], lastAny: t0),
        "E49 兼容 Gemini 1.159.5 小写 ', pinned' / ', in progress' 后缀及 188..197B Allow 自回声过滤"
    )
    check(
        isRecentAllowSelfEcho(sidebarId: robinSid, byteSize: 192, now: t0.addingTimeInterval(2), byConv: [robinSid: t0], lastAny: t0)
            && isRecentAllowSelfEcho(sidebarId: robinSid, byteSize: 193, now: t0.addingTimeInterval(2), byConv: [robinSid: t0], lastAny: t0)
            && isRecentAllowSelfEcho(sidebarId: robinSid, byteSize: 194, now: t0.addingTimeInterval(2), byConv: [robinSid: t0], lastAny: t0)
            && !isRecentAllowSelfEcho(sidebarId: robinSid, byteSize: 200, now: t0.addingTimeInterval(2), byConv: [robinSid: t0], lastAny: .distantPast)
            && !isRecentAllowSelfEcho(sidebarId: uuidSid, byteSize: 200, now: t0.addingTimeInterval(2), byConv: [:], lastAny: t0),
        "E50 精确收敛 Allow 自回声区间到 188..197B，绝不吞掉 200B 的「重新上线」与「连接上了」短指令"
    )
    check(
        shouldResyncExhaustedQuotaState(isLimitedLocally: true, ignoreQuotaEnabled: false, externalQuotaExhausted: false, now: t0.addingTimeInterval(40), lastResyncAt: t0)
            && !shouldResyncExhaustedQuotaState(isLimitedLocally: true, ignoreQuotaEnabled: true, externalQuotaExhausted: false, now: t0.addingTimeInterval(40), lastResyncAt: t0)
            && !shouldResyncExhaustedQuotaState(isLimitedLocally: true, ignoreQuotaEnabled: false, externalQuotaExhausted: true, now: t0.addingTimeInterval(40), lastResyncAt: t0)
            && !shouldResyncExhaustedQuotaState(isLimitedLocally: true, ignoreQuotaEnabled: false, externalQuotaExhausted: false, now: t0.addingTimeInterval(10), lastResyncAt: t0)
            && !shouldResyncExhaustedQuotaState(isLimitedLocally: false, ignoreQuotaEnabled: false, externalQuotaExhausted: false, now: t0.addingTimeInterval(40), lastResyncAt: t0),
        "E52 shouldResyncExhaustedQuotaState 严格覆盖 ignore_quota OFF 补写与防抖"
    )
    check(
        !shouldStopRescanOnContentLoaded(hasComposerInput: true, hasScrollToBottom: true, hasErrorOrReconnect: false, isStreaming: false, hasDenyError: false, textRowsChecked: 3, latestUserTextEmpty: false, didScrollThisPass: false)
            && !shouldStopRescanOnContentLoaded(hasComposerInput: true, hasScrollToBottom: false, hasErrorOrReconnect: false, isStreaming: false, hasDenyError: false, textRowsChecked: 3, latestUserTextEmpty: false, didScrollThisPass: true)
            && shouldStopRescanOnContentLoaded(hasComposerInput: true, hasScrollToBottom: false, hasErrorOrReconnect: false, isStreaming: false, hasDenyError: false, textRowsChecked: 1, latestUserTextEmpty: false, didScrollThisPass: false)
            && !isReconnectInspectContentReady(matchedTarget: true, hasComposerInput: true, hasScrollToBottom: true, hasDenyError: false, latestUserText: "连接上了", latestAssistantText: "请继续", textRowsChecked: 1, assistantReconnectReason: nil, expectsAssistantTurn: true)
            && !isReconnectInspectContentReady(matchedTarget: true, hasComposerInput: true, hasScrollToBottom: false, hasDenyError: false, latestUserText: "连接上了，请继续", latestAssistantText: "", textRowsChecked: 0, assistantReconnectReason: nil, expectsAssistantTurn: true)
            && isReconnectInspectContentReady(matchedTarget: true, hasComposerInput: true, hasScrollToBottom: false, hasDenyError: false, latestUserText: "连接上了，请继续", latestAssistantText: "Mac 客户端离线", textRowsChecked: 1, assistantReconnectReason: nil, expectsAssistantTurn: true),
        "E51 存在回到底部按钮或刚滚底未稳定或期望助手回合未出正文时绝不提前放行或清空 pending 重连状态"
    )

    let standaloneHit1 = matchAssistantReconnectCue("已完成本轮巡检并推进已过审轨道的归档与合流。\n\n重新上线", isRemoteSynced: false)
    let standaloneHit2 = matchAssistantReconnectCue("当前状态已记录。\n**重新上线**\n", isRemoteSynced: false)
    let standaloneHit3 = matchAssistantReconnectCue("请恢复连接\n`reconnect client`", isRemoteSynced: false)
    let standaloneMetaBlock = matchAssistantReconnectCue("需求讨论：如果我发如下示例：\n\n重新上线", isRemoteSynced: false)
    let standaloneQuotaBlock = matchAssistantReconnectCue("您已达到用量上限，请 2 小时后再试。\n\n重新上线", isRemoteSynced: false)
    check(
        (standaloneHit1.reason?.hasPrefix("assistant:standalone-reconnect |") ?? false) && !standaloneHit1.blockedByQuota
            && (standaloneHit2.reason?.hasPrefix("assistant:standalone-reconnect |") ?? false)
            && (standaloneHit3.reason?.hasPrefix("assistant:standalone-reconnect |") ?? false)
            && standaloneMetaBlock.reason == nil && !standaloneMetaBlock.blockedByQuota
            && standaloneQuotaBlock.reason == nil && standaloneQuotaBlock.blockedByQuota,
        "E53 助手回复末尾独立行「重新上线」含 Markdown 修饰可命中，且元讨论与配额拦截生效"
    )

    let streamDiscHit1 = matchAssistantReconnectCue("实跑审查后段本地设备连接出现流断开（REMOTE_TOOL_DEVICE_UNREACHABLE）", isRemoteSynced: false)
    let streamDiscHit2 = matchAssistantReconnectCue("Tool execution failed: Client stream disconnected during command", isRemoteSynced: false)
    let streamDiscHit3 = matchAssistantReconnectCue("本地工具执行过程中出现连接断开，请恢复后继续。", isRemoteSynced: false)
    let streamDiscMeta = matchAssistantReconnectCue("测试关键字：模拟日志里出现 REMOTE_TOOL_DEVICE_UNREACHABLE", isRemoteSynced: false)
    check(
        (streamDiscHit1.reason?.hasPrefix("assistant:local-disconnect |") ?? false)
            && (streamDiscHit2.reason?.hasPrefix("assistant:local-disconnect |") ?? false)
            && (streamDiscHit3.reason?.hasPrefix("assistant:local-disconnect |") ?? false)
            && streamDiscMeta.reason == nil,
        "E54 REMOTE_TOOL_DEVICE_UNREACHABLE / Client stream disconnected / 出现流断开准确识别并遵守元讨论排除"
    )

    check(
        selectCrossWindowReconnectPriority(
            rowInProgress: true,
            isTerminalChat: false,
            hasShortTurnEvent: true,
            hasAssistWakeupEvent: true,
            watermarkEligible: true,
            hasBadge: true,
            hasReconnectWatermark: true,
            recentStreamDefer: false
        ) == nil
            && selectCrossWindowReconnectPriority(
                rowInProgress: false,
                isTerminalChat: false,
                hasShortTurnEvent: true,
                hasAssistWakeupEvent: false,
                watermarkEligible: false,
                hasBadge: false,
                hasReconnectWatermark: false,
                recentStreamDefer: false
            ) == 0,
        "E55 侧边栏处于 In progress 流式态时暂缓跨窗重连巡检，退出流式态后恢复 prio=0"
    )

    check(
        isReconnectTargetAlreadySelectedInWindow(
            targetCid: "cid-123",
            targetRk: "[管理] Demo",
            selectedSidebarId: "cid-123",
            windowTitle: "Gemini"
        )
            && isReconnectTargetAlreadySelectedInWindow(
                targetCid: "cid-123",
                targetRk: "[管理] Demo",
                selectedSidebarId: "cid-other",
                windowTitle: "[管理] Demo"
            )
            && !isReconnectTargetAlreadySelectedInWindow(
                targetCid: "cid-123",
                targetRk: "[管理] Demo",
                selectedSidebarId: "cid-other",
                windowTitle: "Gemini"
            ),
        "E56 目标会话已在当前窗口选中时跳过冗余侧边栏 AXPress"
    )

    var testProgress: [String: (lastUpdatedTime: Double, maxMsgIdx: Int)] = [:]
    var testUnloaded: [String: Int] = ["cid-long": 5]
    let firstInit = resetUnloadedRetryIfWatermarkAdvanced(cid: "cid-long", lastUpdatedTime: 100, maxMsgIdx: 200, lastProgress: &testProgress, unloadedRetry: &testUnloaded)
    let noAdv = resetUnloadedRetryIfWatermarkAdvanced(cid: "cid-long", lastUpdatedTime: 100, maxMsgIdx: 200, lastProgress: &testProgress, unloadedRetry: &testUnloaded)
    let didAdv = resetUnloadedRetryIfWatermarkAdvanced(cid: "cid-long", lastUpdatedTime: 105, maxMsgIdx: 201, lastProgress: &testProgress, unloadedRetry: &testUnloaded)
    check(
        abs(computePostScrollRescanBudget(deadlineRemaining: -2.0) - 1.6) < 0.001
            && abs(computePostScrollRescanBudget(deadlineRemaining: 0.2) - 1.6) < 0.001
            && abs(computePostScrollRescanBudget(deadlineRemaining: 1.9) - 1.9) < 0.001
            && abs(computePostScrollRescanBudget(deadlineRemaining: 5.0) - 2.2) < 0.001
            && reconnectMaxUnloadedRetries(prio: 1, matchedTarget: true, textRowsChecked: 0, latestUserTextEmpty: true, isStreaming: false, hasDenyError: false) == 6
            && reconnectMaxUnloadedRetries(prio: 1, matchedTarget: true, textRowsChecked: 2, latestUserTextEmpty: false, isStreaming: false, hasDenyError: false) == 2
            && !firstInit && !noAdv && didAdv && testUnloaded["cid-long"] == nil,
        "E57 SCROLL_BOTTOM 独立保底 postBudget(1.6..2.2s)、空文本至少 6 次重试及 SQLite 水位推进自动清零"
    )

    // E58: Metadata-only remote sync (cnt=0 rows in ZCHATMESSAGESTOREDMODEL, ZLASTUPDATEDTIME advances)
    let metaTmpDir = NSTemporaryDirectory() + "gemini_allow_meta_reconnect_\(getpid())_\(UUID().uuidString)"
    let metaUserDir = metaTmpDir + "/user2"
    let metaDbPath = metaUserDir + "/ChatInfo2.store"
    try? fm.createDirectory(atPath: metaUserDir, withIntermediateDirectories: true)
    defer { try? fm.removeItem(atPath: metaTmpDir) }
    var metaDb: OpaquePointer?
    if sqlite3_open(metaDbPath, &metaDb) == SQLITE_OK, let metaHandle = metaDb {
        defer { sqlite3_close(metaHandle) }
        func execMetaSql(_ sql: String) { _ = sqlite3_exec(metaHandle, sql, nil, nil, nil) }
        execMetaSql("CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL);")
        execMetaSql("CREATE TABLE ZCHATMESSAGESTOREDMODEL (ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER);")
        let metaNow = Date()
        let baseUpd = metaNow.addingTimeInterval(-30.0).timeIntervalSinceReferenceDate
        execMetaSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-meta-cloud', 'c_metacloud00001', \(baseUpd));")
        execMetaSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-meta-draft', '', \(baseUpd));")
        let metaObs = ChatStoreMetaObserver(cacheBase: metaTmpDir, refreshIntervalSec: 0.0)
        let metaCloudSid = "sidebar.conversation.c_metacloud00001"
        let metaDraftSid = "sidebar.conversation.uuid-meta-draft"
        _ = metaObs.refreshIfNeeded(now: metaNow, seedOnly: true)
        let seedEmpty = metaObs.takeRemoteUserShortTurnConvIds().isEmpty
            && !metaObs.shouldInspectForReconnect(sidebarId: metaCloudSid, hasUnreadBadge: false, lastInspectedWatermark: nil)

        execMetaSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = \(baseUpd + 40.0) WHERE ZCHATUUID IN ('uuid-meta-cloud', 'uuid-meta-draft');")
        _ = metaObs.refreshIfNeeded(now: metaNow.addingTimeInterval(5))
        let metaHits1 = metaObs.takeRemoteUserShortTurnConvIds()
        let wmMeta1 = metaObs.reconnectWatermarkToken(for: metaCloudSid)
        let inspectBefore = metaObs.shouldInspectForReconnect(sidebarId: metaCloudSid, hasUnreadBadge: false, lastInspectedWatermark: nil)
        let inspectDedup = !metaObs.shouldInspectForReconnect(sidebarId: metaCloudSid, hasUnreadBadge: true, lastInspectedWatermark: wmMeta1)

        execMetaSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = \(baseUpd + 80.0) WHERE ZCHATUUID = 'uuid-meta-cloud';")
        _ = metaObs.refreshIfNeeded(now: metaNow.addingTimeInterval(10))
        let metaHits2 = metaObs.takeRemoteUserShortTurnConvIds()
        let inspectNext = metaObs.shouldInspectForReconnect(sidebarId: metaCloudSid, hasUnreadBadge: false, lastInspectedWatermark: wmMeta1)

        check(
            seedEmpty
                && metaHits1.contains(metaCloudSid)
                && !metaHits1.contains(metaDraftSid)
                && inspectBefore
                && (wmMeta1?.hasPrefix("meta:") ?? false)
                && inspectDedup
                && metaHits2.contains(metaCloudSid)
                && inspectNext,
            "E58 仅元信息更新 (cnt=0) 云端会话随 ZLASTUPDATEDTIME 推进触发重连与水位去重，空白草稿忽略"
        )
    } else {
        check(false, "E58 无法创建临时 sqlite db")
    }

    // E59: English & Chinese backup/disclaimer & scheduled-action footer metadata filtering
    let enBackupRow = ["info Files in your connected folders are backed up for this task. Backups are available for up to 24 hours or until you send your next prompt. View backups"]
    let zhBackupRow = ["此任务的关联文件夹已备份，24 小时内有效。"]
    let enDisclaimerRow = ["Gemini is AI and can make mistakes."]
    let schedFooterRow = ["巡检推进3D互动场迭代 ran on 28 December at 15:05"]
    let schedFooterObjRow = ["循环优化 PondHeist 锦池物语 ran on December 29 at 14:28\u{00a0}\u{fffc}"]
    let realDisconnectRow = ["Mac 客户端处于离线状态，ran on 28 December at 15:05，请重新上线"]
    let longAssistantRow = [String(repeating: "详情说明 ", count: 80) + "Files in your connected folders are backed up for this task."]
    check(
        isMessageFooterOrMetadataRow(rowTexts: enBackupRow, hasAllowOrDenyButton: false)
            && isMessageFooterOrMetadataRow(rowTexts: zhBackupRow, hasAllowOrDenyButton: false)
            && isMessageFooterOrMetadataRow(rowTexts: enDisclaimerRow, hasAllowOrDenyButton: false)
            && isMessageFooterOrMetadataRow(rowTexts: schedFooterRow, hasAllowOrDenyButton: false)
            && isMessageFooterOrMetadataRow(rowTexts: schedFooterObjRow, hasAllowOrDenyButton: false)
            && !isMessageFooterOrMetadataRow(rowTexts: enBackupRow, hasAllowOrDenyButton: true)
            && !isMessageFooterOrMetadataRow(rowTexts: realDisconnectRow, hasAllowOrDenyButton: false)
            && !isMessageFooterOrMetadataRow(rowTexts: longAssistantRow, hasAllowOrDenyButton: false),
        "E59 中英文备份横幅/免责声明/定时任务足迹精准过滤且绝不误伤含 Allow 按钮或真实断连正文行"
    )

    // E60 & E61: Streaming byte growth preserves FLAG backoff, emits newTurn on actual turn change, and throttles logs
    let streamTmpDir = NSTemporaryDirectory() + "gemini_allow_stream_backoff_\(getpid())_\(UUID().uuidString)"
    let streamUserDir = streamTmpDir + "/user2"
    let streamDbPath = streamUserDir + "/ChatInfo2.store"
    try? fm.createDirectory(atPath: streamUserDir, withIntermediateDirectories: true)
    defer { try? fm.removeItem(atPath: streamTmpDir) }
    var streamDb: OpaquePointer?
    if sqlite3_open(streamDbPath, &streamDb) == SQLITE_OK, let streamHandle = streamDb {
        defer { sqlite3_close(streamHandle) }
        func execStreamSql(_ sql: String) { _ = sqlite3_exec(streamHandle, sql, nil, nil, nil) }
        execStreamSql("CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL);")
        execStreamSql("CREATE TABLE ZCHATMESSAGESTOREDMODEL (ZCHATUUID TEXT, ZMESSAGEINDEX INTEGER, ZISUSERTURN INTEGER, ZCREATEDTIME REAL, ZBYTESIZE INTEGER);")
        execStreamSql("INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('uuid-stream-1', 'c_stream00000001', 700.0);")
        execStreamSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-stream-1', 1, 1, 699.0, 2000);")
        execStreamSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-stream-1', 2, 0, 700.0, 284);")
        let streamObs = ChatStoreMetaObserver(cacheBase: streamTmpDir, refreshIntervalSec: 0.0)
        let streamSid = "sidebar.conversation.c_stream00000001"
        _ = streamObs.refreshIfNeeded(now: t0, seedOnly: true)
        _ = streamObs.takeRemoteActivityConvIds()
        _ = streamObs.takeRemoteNewTurnConvIds()

        execStreamSql("UPDATE ZCHATMESSAGESTOREDMODEL SET ZBYTESIZE = 5416 WHERE ZCHATUUID = 'uuid-stream-1' AND ZMESSAGEINDEX = 2;")
        _ = streamObs.refreshIfNeeded(now: t0.addingTimeInterval(2))
        let actOnBytes = streamObs.takeRemoteActivityConvIds()
        let newTurnOnBytes = streamObs.takeRemoteNewTurnConvIds()

        execStreamSql("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES ('uuid-stream-1', 3, 1, 705.0, 24);")
        execStreamSql("UPDATE ZCHATINFOSTOREDMODEL SET ZLASTUPDATEDTIME = 705.0 WHERE ZCHATUUID = 'uuid-stream-1';")
        _ = streamObs.refreshIfNeeded(now: t0.addingTimeInterval(5))
        let actOnTurn = streamObs.takeRemoteActivityConvIds()
        let newTurnOnIdx3 = streamObs.takeRemoteNewTurnConvIds()
        check(
            actOnBytes.contains(streamSid)
                && !newTurnOnBytes.contains(streamSid)
                && actOnTurn.contains(streamSid)
                && newTurnOnIdx3.contains(streamSid),
            "E60 同索引流式字节增长仅触发 remoteActivity 而不清空 FLAG 冷却，新消息索引推进时触发 remoteNewTurn"
        )
    } else {
        check(false, "E60 无法创建临时 sqlite db")
    }

    let logPrev = (idx: 40, bytes: 3809, time: t0)
    check(
        shouldLogRemoteActivityEvent(prev: nil, idx: 40, isUserTurn: false, bytes: 3809, hasShortTurn: false, now: t0)
            && !shouldLogRemoteActivityEvent(prev: logPrev, idx: 40, isUserTurn: false, bytes: 4404, hasShortTurn: false, now: t0.addingTimeInterval(2))
            && shouldLogRemoteActivityEvent(prev: logPrev, idx: 40, isUserTurn: false, bytes: 12002, hasShortTurn: false, now: t0.addingTimeInterval(2))
            && shouldLogRemoteActivityEvent(prev: logPrev, idx: 40, isUserTurn: false, bytes: 4404, hasShortTurn: false, now: t0.addingTimeInterval(11))
            && shouldLogRemoteActivityEvent(prev: logPrev, idx: 41, isUserTurn: false, bytes: 100, hasShortTurn: false, now: t0.addingTimeInterval(1))
            && shouldLogRemoteActivityEvent(prev: logPrev, idx: 40, isUserTurn: true, bytes: 193, hasShortTurn: false, now: t0.addingTimeInterval(1)),
        "E61 META_EVENT remoteActivity 对 10s 内 <8KB 的流式递增自动节流，新 idx/用户回合/大增量/超 10s 立即打点"
    )

    check(
        shouldClickScrollToBottomInRescan(isStreaming: false, allowButtonsEmpty: true, hasErrorReason: false, hasAssistantReconnectReason: false, autoScrollCount: 0)
            && shouldClickScrollToBottomInRescan(isStreaming: false, allowButtonsEmpty: true, hasErrorReason: false, hasAssistantReconnectReason: false, autoScrollCount: 1)
            && !shouldClickScrollToBottomInRescan(isStreaming: false, allowButtonsEmpty: true, hasErrorReason: false, hasAssistantReconnectReason: false, autoScrollCount: 2)
            && shouldClickScrollToBottomInRescan(isStreaming: true, allowButtonsEmpty: true, hasErrorReason: false, hasAssistantReconnectReason: false, autoScrollCount: 0)
            && !shouldClickScrollToBottomInRescan(isStreaming: true, allowButtonsEmpty: true, hasErrorReason: false, hasAssistantReconnectReason: false, autoScrollCount: 1)
            && !shouldClickScrollToBottomInRescan(isStreaming: true, allowButtonsEmpty: false, hasErrorReason: false, hasAssistantReconnectReason: false, autoScrollCount: 0),
        "E62 rescanAfterSwitch 在假 streaming 仅保留 1 次触底补检，已见 Allow 按钮或达到次数上限时不再滚动"
    )

    check(
        matchMgmtRelayTrigger(latestUserText: "一键relay") != nil
            && matchMgmtRelayTrigger(latestUserText: "一键 relay！") != nil
            && matchMgmtRelayTrigger(latestUserText: "管理接力。") != nil
            && matchMgmtRelayTrigger(latestUserText: "/relay") != nil
            && matchMgmtRelayTrigger(latestUserText: "请帮我检查一下今天为什么一键relay有点慢，能不能优化一下呢？需要超过三十六个字符") == nil
            && matchMgmtRelayTrigger(latestUserText: "继续") == nil,
        "E63 matchMgmtRelayTrigger 精准识别短口令且严格拦截长讨论文本"
    )

    let schedFooterLine = "巡检推进 BitDance 自动循环优化 ran on December 30 at 21:28\u{00a0}\u{fffc}"
    let filteredRows = filterSubstantiveRowTexts([
        schedFooterLine,
        "此任务的关联文件夹已备份，24 小时内有效。",
        "已完成只读核查。\n\n重新上线",
    ])
    let cueMultiLine = matchAssistantReconnectCue("已完成只读核查。\n\n重新上线\n\(schedFooterLine)", isRemoteSynced: false)
    let cueInlineJoined = matchAssistantReconnectCue("已完成只读核查。\n重新上线 \(schedFooterLine)", isRemoteSynced: false)
    let cueTempDisconnect = matchAssistantReconnectCue("本机这轮刚暂时断开连接，请重连继续。", isRemoteSynced: false)
    let cuePlainFooter = matchAssistantReconnectCue(schedFooterLine, isRemoteSynced: false)
    check(
        filteredRows.count == 1
            && filteredRows.first == "已完成只读核查。\n\n重新上线"
            && cueMultiLine.reason?.hasPrefix("assistant:standalone-reconnect") == true
            && cueInlineJoined.reason?.hasPrefix("assistant:standalone-reconnect") == true
            && cueTempDisconnect.reason?.hasPrefix("assistant:local-disconnect") == true
            && cuePlainFooter.reason == nil,
        "E64 过滤定时任务页脚污染后精准命中重新上线与暂时断开连接，且不对纯定时页脚误触发"
    )

    check(
        shouldDeferClearingCurrentWindowReconnect(hasPendingRec: true, armedAt: t0, now: t0.addingTimeInterval(0.8))
            && !shouldDeferClearingCurrentWindowReconnect(hasPendingRec: true, armedAt: t0, now: t0.addingTimeInterval(3.0))
            && !shouldDeferClearingCurrentWindowReconnect(hasPendingRec: false, armedAt: t0, now: t0.addingTimeInterval(0.5))
            && !shouldDeferClearingCurrentWindowReconnect(hasPendingRec: true, armedAt: nil, now: t0),
        "E65 当前窗口在 2.5s 渲染宽限期内不提前清除 pending 重连事件，超时后正常放行"
    )

    let offPicked = shouldScrollSidebarForPendingReconnect(
        selectedReconnectNil: true,
        pendingCids: ["sidebar.conversation.c_cur", "sidebar.conversation.c_vis", "sidebar.conversation.c_off"],
        visibleCids: ["sidebar.conversation.c_vis"],
        currentSid: "sidebar.conversation.c_cur",
        lastScrollByCid: [:],
        now: t0
    )
    let offCooldown = shouldScrollSidebarForPendingReconnect(
        selectedReconnectNil: true,
        pendingCids: ["sidebar.conversation.c_off"],
        visibleCids: [],
        currentSid: nil,
        lastScrollByCid: ["sidebar.conversation.c_off": t0],
        now: t0.addingTimeInterval(5.0)
    )
    let offAfterCd = shouldScrollSidebarForPendingReconnect(
        selectedReconnectNil: true,
        pendingCids: ["sidebar.conversation.c_off"],
        visibleCids: [],
        currentSid: nil,
        lastScrollByCid: ["sidebar.conversation.c_off": t0],
        now: t0.addingTimeInterval(26.0)
    )
    check(
        offPicked == "sidebar.conversation.c_off"
            && offCooldown == nil
            && offAfterCd == "sidebar.conversation.c_off",
        "E66 离屏 pending 重连事件能识别被滚动隐藏的会话并严格遵守冷却"
    )

    let wmAliasTest: [String: ConversationWatermark] = [
        "sidebar.conversation.c_chat1": ConversationWatermark(
            chatUuid: "c_chat1",
            robinId: "c_robin1",
            lastUpdatedTime: 820332000,
            maxMsgIdx: 2,
            latestIsUserTurn: true,
            latestByteSize: 120,
            latestCreatedTime: 820332000,
            latestShortUserTurnIdx: 2,
            latestShortUserByteSize: 120
        ),
        "sidebar.conversation.c_robin1": ConversationWatermark(
            chatUuid: "c_chat1",
            robinId: "c_robin1",
            lastUpdatedTime: 820332000,
            maxMsgIdx: 2,
            latestIsUserTurn: true,
            latestByteSize: 120,
            latestCreatedTime: 820332000,
            latestShortUserTurnIdx: 2,
            latestShortUserByteSize: 120
        )
    ]
    let robinMapTest = ["c_robin1": "sidebar.conversation.c_chat1"]
    let canonFromRobin = canonicalReconnectSidebarId(
        "sidebar.conversation.c_robin1",
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest
    )
    let aliasSet = aliasReconnectSidebarIds(
        for: "sidebar.conversation.c_robin1",
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest
    )
    let scrollSuppressedVisibleAlias = shouldScrollSidebarForPendingReconnect(
        selectedReconnectNil: true,
        pendingCids: ["sidebar.conversation.c_robin1"],
        visibleCids: ["sidebar.conversation.c_chat1"],
        currentSid: nil,
        lastScrollByCid: [:],
        now: t0,
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest
    )
    let scrollSuppressedCurrentAlias = shouldScrollSidebarForPendingReconnect(
        selectedReconnectNil: true,
        pendingCids: ["sidebar.conversation.c_robin1"],
        visibleCids: [],
        currentSid: "sidebar.conversation.c_chat1",
        lastScrollByCid: [:],
        now: t0,
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest
    )
    let scrollStillPicksTrueOff = shouldScrollSidebarForPendingReconnect(
        selectedReconnectNil: true,
        pendingCids: ["sidebar.conversation.c_robin1", "sidebar.conversation.c_trueoff"],
        visibleCids: ["sidebar.conversation.c_chat1"],
        currentSid: nil,
        lastScrollByCid: [:],
        now: t0,
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest
    )
    check(
        canonFromRobin == "sidebar.conversation.c_chat1"
            && aliasSet == Set(["sidebar.conversation.c_chat1", "sidebar.conversation.c_robin1"])
            && scrollSuppressedVisibleAlias == nil
            && scrollSuppressedCurrentAlias == nil
            && scrollStillPicksTrueOff == "sidebar.conversation.c_trueoff",
        "E67 重连别名映射与等效集合能彻底消除 robinId 对可见/当前会话的无效 RECONNECT_SCROLL 干扰"
    )

    let validDlUrl = buildGeminiConversationDeepLinkURL(sidebarId: "sidebar.conversation.c_75c95b7d305aacab")
    let invalidDlTraversal = buildGeminiConversationDeepLinkURL(sidebarId: "sidebar.conversation.../bad")
    let invalidDlShort = buildGeminiConversationDeepLinkURL(sidebarId: "sidebar.conversation.abc")
    let dlRemoteFirst = selectOffSidebarDeepLinkCandidate(
        pendingRemoteCids: ["sidebar.conversation.c_offremote"],
        pendingAssistantCids: ["sidebar.conversation.c_offassist", "sidebar.conversation.c_robin1"],
        visibleCids: ["sidebar.conversation.c_chat1"],
        currentSid: nil,
        lastAttemptByCid: [:],
        attemptCountByCid: [:],
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest,
        now: t0
    )
    let dlFallbackAssistAfterCooldown = selectOffSidebarDeepLinkCandidate(
        pendingRemoteCids: ["sidebar.conversation.c_offremote"],
        pendingAssistantCids: ["sidebar.conversation.c_offassist", "sidebar.conversation.c_robin1"],
        visibleCids: ["sidebar.conversation.c_chat1"],
        currentSid: nil,
        lastAttemptByCid: ["sidebar.conversation.c_offremote": t0],
        attemptCountByCid: ["sidebar.conversation.c_offremote": 1],
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest,
        now: t0.addingTimeInterval(10.0)
    )
    let dlExhaustedRemoteSkipped = selectOffSidebarDeepLinkCandidate(
        pendingRemoteCids: ["sidebar.conversation.c_offremote"],
        pendingAssistantCids: [],
        visibleCids: [],
        currentSid: nil,
        lastAttemptByCid: ["sidebar.conversation.c_offremote": t0],
        attemptCountByCid: ["sidebar.conversation.c_offremote": 2],
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest,
        now: t0.addingTimeInterval(60.0)
    )
    let dlTitleMatched = isDeepLinkSwitchMatched(
        targetCid: "sidebar.conversation.c_75c95b7d305aacab",
        prevWinTitle: "Gemini — [管理] 加特林杯",
        prevSelSid: "sidebar.conversation.c_88b2668ce7f57c56",
        newWinTitle: "Gemini — [管理] Dota 2 饰品上架指南",
        newSelSid: nil,
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest
    )
    let dlUnchangedNotMatched = isDeepLinkSwitchMatched(
        targetCid: "sidebar.conversation.c_75c95b7d305aacab",
        prevWinTitle: "Gemini — [管理] 加特林杯",
        prevSelSid: "sidebar.conversation.c_88b2668ce7f57c56",
        newWinTitle: "Gemini — [管理] 加特林杯",
        newSelSid: nil,
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest
    )
    check(
        validDlUrl?.absoluteString == "googlegemini://conversation/c_75c95b7d305aacab"
            && invalidDlTraversal == nil
            && invalidDlShort == nil
            && dlRemoteFirst == "sidebar.conversation.c_offremote"
            && dlFallbackAssistAfterCooldown == "sidebar.conversation.c_offassist"
            && dlExhaustedRemoteSkipped == nil
            && dlTitleMatched
            && !dlUnchangedNotMatched,
        "E68 离屏会话后台 Deep-Link URL 构造、优先级/冷却/重试门禁与切窗命中判定精确可靠"
    )

    let srOkBlank = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "meta:8203336850",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: t0.addingTimeInterval(-600),
        remoteRestartLastEpoch: t0.addingTimeInterval(-600).timeIntervalSince1970
    )
    let srBelowThr = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 1,
        threshold: 2,
        watermarkToken: "meta:8203336850",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    )
    let srSameWm = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "meta:8203336850",
        lastRestartedWatermark: "meta:8203336850",
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    )
    let srCooldownGlobal = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "meta:8203336860",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: t0.addingTimeInterval(-60),
        remoteRestartLastEpoch: 0
    )
    let srCooldownRemoteState = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "meta:8203336860",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: t0.addingTimeInterval(-120).timeIntervalSince1970
    )
    let srNotRemoteOrTerminalOrBusy = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: false,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 3,
        threshold: 2,
        watermarkToken: "meta:1",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    ) || shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: true,
        isTerminalTitle: true,
        isAllowedTitle: true,
        failureCount: 3,
        threshold: 2,
        watermarkToken: "meta:1",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    ) || shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 3,
        threshold: 2,
        watermarkToken: "meta:1",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0,
        dispatchBusy: true
    )
    let srUnreachableOk = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .unreachableOffSidebar,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: false,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "dl:1",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    )
    let srUnreachableCd = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .unreachableOffSidebar,
        isRemotePending: true,
        isTerminalTitle: false,
        isAllowedTitle: false,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "dl:1",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: t0.addingTimeInterval(-30),
        remoteRestartLastEpoch: 0
    )
    check(
        srOkBlank
            && !srBelowThr
            && !srSameWm
            && !srCooldownGlobal
            && !srCooldownRemoteState
            && !srNotRemoteOrTerminalOrBusy
            && srUnreachableOk
            && !srUnreachableCd,
        "E69 重连卡死/无法加载自动重启防抖与同水印/冷却/忙时门禁准确"
    )

    let dlSkippedInProgress = selectOffSidebarDeepLinkCandidate(
        pendingRemoteCids: ["sidebar.conversation.c_robin1", "sidebar.conversation.c_trueidle"],
        pendingAssistantCids: [],
        visibleCids: [],
        currentSid: nil,
        lastAttemptByCid: [:],
        attemptCountByCid: [:],
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest,
        now: t0,
        inProgressCids: ["sidebar.conversation.c_chat1"]
    )
    let dlOnlyInProgress = selectOffSidebarDeepLinkCandidate(
        pendingRemoteCids: ["sidebar.conversation.c_robin1"],
        pendingAssistantCids: [],
        visibleCids: [],
        currentSid: nil,
        lastAttemptByCid: [:],
        attemptCountByCid: [:],
        watermarks: wmAliasTest,
        robinToSidebarId: robinMapTest,
        now: t0,
        inProgressCids: ["sidebar.conversation.c_chat1"]
    )
    check(
        dlSkippedInProgress == "sidebar.conversation.c_trueidle" && dlOnlyInProgress == nil,
        "E70 离屏 Deep-Link 候选选择跳过正在运行 (inProgressCids) 的会话及其别名"
    )

    let longTextWithStopWords = String(repeating: "详情说明内容 ", count: 6) + "可以停止任务继续执行"
    check(
        isStopButton("", ident: stopButtonId)
            && isStopButton("Stop response", ident: "")
            && isStopButton("停止回答", ident: "")
            && !isStopButton(longTextWithStopWords, ident: ""),
        "E71 isStopButton 准确识别停止按钮且忽略超过 40 字符的消息正文误匹配"
    )

    check(
        shouldClearZombieStreamStopButton(
            isStreaming: true,
            hasStopButton: true,
            latestAssistantHasCompletedFooter: true,
            streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线",
            hasUserDraft: false,
            allowButtonsEmpty: true,
            hasDenyError: false,
            sqlIdleSec: 35.0,
            now: t0,
            lastClearAt: nil
        )
            && !shouldClearZombieStreamStopButton(
                isStreaming: true,
                hasStopButton: true,
                latestAssistantHasCompletedFooter: false,
                streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线",
                hasUserDraft: false,
                allowButtonsEmpty: true,
                hasDenyError: false,
                sqlIdleSec: 35.0,
                now: t0,
                lastClearAt: nil
            )
            && !shouldClearZombieStreamStopButton(
                isStreaming: true,
                hasStopButton: true,
                latestAssistantHasCompletedFooter: true,
                streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线",
                hasUserDraft: false,
                allowButtonsEmpty: true,
                hasDenyError: false,
                sqlIdleSec: 15.0,
                now: t0,
                lastClearAt: nil
            )
            && !shouldClearZombieStreamStopButton(
                isStreaming: true,
                hasStopButton: true,
                latestAssistantHasCompletedFooter: true,
                streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线",
                hasUserDraft: true,
                allowButtonsEmpty: true,
                hasDenyError: false,
                sqlIdleSec: 60.0,
                now: t0,
                lastClearAt: nil
            )
            && !shouldClearZombieStreamStopButton(
                isStreaming: true,
                hasStopButton: true,
                latestAssistantHasCompletedFooter: true,
                streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线",
                hasUserDraft: false,
                allowButtonsEmpty: true,
                hasDenyError: false,
                sqlIdleSec: 60.0,
                now: t0,
                lastClearAt: t0.addingTimeInterval(-10.0)
            ),
        "E72 已完成助手消息滞留 stop_button 判定严格校验完成页脚/重连触发/SQL空闲时长/草稿与冷却"
    )

    let staleNonMgmtAssist = selectCrossWindowReconnectPriority(
        rowInProgress: true,
        isTerminalChat: false,
        hasShortTurnEvent: false,
        hasAssistWakeupEvent: true,
        watermarkEligible: true,
        hasBadge: false,
        hasReconnectWatermark: true,
        recentStreamDefer: false,
        isProtectedMgmt: false,
        sqlIdleSec: 90.0
    )
    let freshMgmtInProg = selectCrossWindowReconnectPriority(
        rowInProgress: true,
        isTerminalChat: false,
        hasShortTurnEvent: false,
        hasAssistWakeupEvent: true,
        watermarkEligible: true,
        hasBadge: false,
        hasReconnectWatermark: true,
        recentStreamDefer: false,
        isProtectedMgmt: true,
        sqlIdleSec: 15.0
    )
    let staleMgmtAssist = selectCrossWindowReconnectPriority(
        rowInProgress: true,
        isTerminalChat: false,
        hasShortTurnEvent: false,
        hasAssistWakeupEvent: true,
        watermarkEligible: true,
        hasBadge: false,
        hasReconnectWatermark: true,
        recentStreamDefer: false,
        isProtectedMgmt: true,
        sqlIdleSec: 50.0
    )
    let staleShortTurnInProg = selectCrossWindowReconnectPriority(
        rowInProgress: true,
        isTerminalChat: false,
        hasShortTurnEvent: true,
        hasAssistWakeupEvent: false,
        watermarkEligible: true,
        hasBadge: false,
        hasReconnectWatermark: true,
        recentStreamDefer: false,
        isProtectedMgmt: false,
        sqlIdleSec: 25.0
    )
    check(
        staleNonMgmtAssist == nil
            && freshMgmtInProg == nil
            && staleMgmtAssist == 0
            && staleShortTurnInProg == 0,
        "E73 侧栏滞留 In progress 仅在 SQL 空闲超时后放行 [管理] 助手重连与远端短指令复检，非管理会话不越界"
    )

    let stoppedInlineCue = matchAssistantReconnectCue("轨临时工作树及上一波次残留合并工作树。 重新上线 You stopped this response", isRemoteSynced: false, allowUserStopped: false)
    let stoppedInlineBypass = matchAssistantReconnectCue("轨临时工作树及上一波次残留合并工作树。 重新上线 You stopped this response", isRemoteSynced: false, allowUserStopped: true)
    let stoppedCnBypass = matchAssistantReconnectCue("已完成检查。\n重新上线\n你已让系统停止回答", isRemoteSynced: false, allowUserStopped: true)
    let stoppedQuotaCombo = matchAssistantReconnectCue("重新上线\nYou’ve reached your usage limit\nYou stopped this response", isRemoteSynced: false, allowUserStopped: true)
    check(
        stoppedInlineCue.blockedByQuota
            && stoppedInlineCue.reason == nil
            && !stoppedInlineBypass.blockedByQuota
            && stoppedInlineBypass.reason == "assistant:standalone-reconnect | 重新上线"
            && !stoppedCnBypass.blockedByQuota
            && stoppedCnBypass.reason == "assistant:standalone-reconnect | 重新上线"
            && stoppedQuotaCombo.blockedByQuota
            && stoppedQuotaCombo.reason == nil,
        "E74 停止应答后缀仅在 allowUserStopped 时剥离并识别重新上线，叠加用量上限仍强制拦截"
    )

    check(
        isUserStoppedStandaloneReconnect("请继续。\n重新上线\nYou stopped this response", isRemoteSynced: false) == "assistant:standalone-reconnect | 重新上线"
            && isUserStoppedStandaloneReconnect("请继续。\n重新上线\n你已让系统停止回答", isRemoteSynced: false) == "assistant:standalone-reconnect | 重新上线"
            && isUserStoppedStandaloneReconnect("已完成修改。\nYou stopped this response", isRemoteSynced: false) == nil
            && isUserStoppedStandaloneReconnect("重新上线\n已达到用量上限\nYou stopped this response", isRemoteSynced: false) == nil,
        "E75 isUserStoppedStandaloneReconnect 仅放行独立重新上线+停止提示，普通停止与配额错误继续拦截"
    )

    check(
        hasZombieStreamStopCandidate(latestAssistantHasCompletedFooter: false, streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线")
            && !hasZombieStreamStopCandidate(latestAssistantHasCompletedFooter: false, streamingAssistantReconnectReason: "assistant:cta-reconnect | 请在桌面端回复重新上线")
            && hasZombieStreamStopCandidate(latestAssistantHasCompletedFooter: true, streamingAssistantReconnectReason: "assistant:cta-reconnect | 请在桌面端回复重新上线")
            && !shouldClearZombieStreamStopButton(
                isStreaming: true,
                hasStopButton: true,
                latestAssistantHasCompletedFooter: false,
                streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线",
                hasUserDraft: false,
                allowButtonsEmpty: true,
                hasDenyError: false,
                sqlIdleSec: 60.0,
                now: t0,
                lastClearAt: nil
            )
            && shouldClearZombieStreamStopButton(
                isStreaming: true,
                hasStopButton: true,
                latestAssistantHasCompletedFooter: false,
                streamingAssistantReconnectReason: "assistant:standalone-reconnect | 重新上线",
                hasUserDraft: false,
                allowButtonsEmpty: true,
                hasDenyError: false,
                sqlIdleSec: 95.0,
                now: t0,
                lastClearAt: nil
            ),
        "E76 无完成页脚的独立重新上线在 90s SQL 空闲后允许触发僵尸 Stop 解除，普通 CTA 无页脚仍禁止"
    )

    let stoppedAutoContinue = matchStructuralError("本地连接断开，请继续\nYou stopped this response", isRemoteSynced: true)
    check(
        stoppedAutoContinue.blockedByQuota && stoppedAutoContinue.reason == nil,
        "E77 普通手动停止应答继续阻断 autoContinue 结构规则"
    )

    check(
        !shouldBlockCrossChatForDraft(hasDraft: false, isSelectedExistingConversation: false, isGeminiFrontmost: true, userHIDIdleSec: 1.0)
            && shouldBlockCrossChatForDraft(hasDraft: true, isSelectedExistingConversation: false, isGeminiFrontmost: false, userHIDIdleSec: 600.0)
            && shouldBlockCrossChatForDraft(hasDraft: true, isSelectedExistingConversation: true, isGeminiFrontmost: true, userHIDIdleSec: 5.0)
            && !shouldBlockCrossChatForDraft(hasDraft: true, isSelectedExistingConversation: true, isGeminiFrontmost: true, userHIDIdleSec: 25.0)
            && !shouldBlockCrossChatForDraft(hasDraft: true, isSelectedExistingConversation: true, isGeminiFrontmost: false, userHIDIdleSec: 0.5),
        "E78 已保存会话闲置草稿仅在前台正在输入时或未保存新对话时阻塞跨会话重连与派发"
    )

    check(
        ReconnectAttemptOutcome.suppressed("cooldown").isCooldownSuppressed
            && !ReconnectAttemptOutcome.sent.isCooldownSuppressed
            && !ReconnectAttemptOutcome.noTrigger.isCooldownSuppressed
            && !ReconnectAttemptOutcome.suppressed("dupSig").isCooldownSuppressed
            && !ReconnectAttemptOutcome.suppressed("maxConsecutive").isCooldownSuppressed
            && !ReconnectAttemptOutcome.transientSendFailed("noSendButton").isCooldownSuppressed,
        "E79 ReconnectAttemptOutcome 仅 suppressed(cooldown) 识别为冷却保持，其余终态或瞬态失败精确区分"
    )

    let srAssistBlank = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: false,
        isAssistantPending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "meta:8203336870",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    )
    let srAssistOffSidebarBlocked = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .unreachableOffSidebar,
        isRemotePending: false,
        isAssistantPending: true,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "meta:8203336870",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    )
    let srBothFalseBlocked = shouldAutoRestartGeminiForStuckReconnect(
        enabled: true,
        kind: .blankZeroState,
        isRemotePending: false,
        isAssistantPending: false,
        isTerminalTitle: false,
        isAllowedTitle: true,
        failureCount: 2,
        threshold: 2,
        watermarkToken: "meta:8203336870",
        lastRestartedWatermark: nil,
        now: t0,
        lastGlobalRestartAt: .distantPast,
        remoteRestartLastEpoch: 0
    )
    check(
        srAssistBlank && !srAssistOffSidebarBlocked && !srBothFalseBlocked,
        "E80 空白零状态在仅有 pendingAssistantReconnectConvIds 时也允许触发自动重启，离屏不可达仍限定远端触发"
    )

    let bypassSet: Set<String> = ["sidebar.conversation.c_canon", "sidebar.conversation.c_robin"]
    check(
        hasStuckReconnectBypassBootBaseline(for: "sidebar.conversation.c_canon", aliases: [], bypassCids: bypassSet)
            && hasStuckReconnectBypassBootBaseline(for: "sidebar.conversation.c_other", aliases: ["sidebar.conversation.c_robin"], bypassCids: bypassSet)
            && !hasStuckReconnectBypassBootBaseline(for: "sidebar.conversation.c_other", aliases: ["sidebar.conversation.c_none"], bypassCids: bypassSet)
            && !hasStuckReconnectBypassBootBaseline(for: nil, aliases: [], bypassCids: bypassSet)
            && !hasStuckReconnectBypassBootBaseline(for: "sidebar.conversation.c_canon", aliases: bypassSet, bypassCids: []),
        "E81 卡死重启恢复后通过规范ID或别名精确命中一次性 bootBaseline 放行集合"
    )

    if failures.isEmpty {
        print("selftest-events: \(checks) checks PASSED")
        return true
    }
    for f in failures { print("selftest-events FAIL: \(f)") }
    print("selftest-events: \(failures.count)/\(checks) FAILED")
    return false
}

if CommandLine.arguments.contains("--selftest-events") {
    exit(runEventsSelfTest() ? 0 : 1)
}

func handleQuotaToggleCLI() {
    let args = Array(CommandLine.arguments.dropFirst())
    enum QuotaAction { case ignore, enforce, toggle, status }
    let action: QuotaAction?
    if args.contains("--ignore-quota") || (args.count >= 2 && args[0] == "quota" && ["ignore", "on"].contains(args[1].lowercased())) {
        action = .ignore
    } else if args.contains("--enforce-quota") || (args.count >= 2 && args[0] == "quota" && ["enforce", "off"].contains(args[1].lowercased())) {
        action = .enforce
    } else if args.contains("--toggle-ignore-quota") || args.contains("--toggle-quota") || (args.count >= 2 && args[0] == "quota" && args[1].lowercased() == "toggle") {
        action = .toggle
    } else if args.contains("--quota-status") || (args.count >= 2 && args[0] == "quota" && args[1].lowercased() == "status") || (args.count == 1 && args[0] == "quota") {
        action = .status
    } else {
        action = nil
    }
    guard let act = action else { return }

    let fm = FileManager.default
    func writeQueueConfigIgnore(_ flag: Bool) {
        let dir = (queueConfigPath as NSString).deletingLastPathComponent
        try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
        var obj: [String: Any] = [:]
        if let data = try? Data(contentsOf: URL(fileURLWithPath: queueConfigPath)),
           let existing = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            obj = existing
        }
        obj["ignore_quota"] = flag
        if let out = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted]) {
            try? out.write(to: URL(fileURLWithPath: queueConfigPath), options: .atomic)
        }
    }
    func setIgnoreQuota(_ enable: Bool) {
        if enable {
            let stamp = "1\n"
            try? stamp.write(toFile: ignoreQuotaMarkerPath, atomically: true, encoding: .utf8)
            writeQueueConfigIgnore(true)
            syncDispatchQuotaState(exhausted: false, reason: "gemini_allow: ignore_quota enabled")
            print("[Quota] IGNORE_QUOTA: ON（已忽略限额暂停，继续自动允许与 Hydrogen 运行）")
        } else {
            try? fm.removeItem(atPath: ignoreQuotaMarkerPath)
            writeQueueConfigIgnore(false)
            print("[Quota] IGNORE_QUOTA: OFF（已恢复正常限额暂停保护）")
        }
    }
    switch act {
    case .ignore:
        setIgnoreQuota(true)
    case .enforce:
        setIgnoreQuota(false)
    case .toggle:
        let cur = resolveIgnoreQuotaRuntimeState(force: true).enabled
        setIgnoreQuota(!cur)
    case .status:
        let st = resolveIgnoreQuotaRuntimeState(force: true)
        print("[Quota] IGNORE_QUOTA: \(st.enabled ? "ON" : "OFF") (source=\(st.source), conf_default=\(ignoreQuotaConfigEnabled ? "1" : "0"))")
    }
    exit(0)
}

func runHealthAndMountSelfTest() -> Bool {
    var failures: [String] = []
    var checks = 0
    func check(_ cond: Bool, _ msg: String) {
        checks += 1
        if !cond { failures.append(msg) }
    }

    // 1. Protobuf account_config 解析
    let validAliasBytes: [UInt8] = [0x08, 0x01, 0x22, 0x05] + Array("user2".utf8)
    check(parseActiveUserAliasFromAccountConfigData(Data(validAliasBytes)) == "user2", "H1 解析 field 4 user2")
    let emptyAliasBytes: [UInt8] = [0x08, 0x01, 0x22, 0x00]
    check(parseActiveUserAliasFromAccountConfigData(Data(emptyAliasBytes)) == nil, "H2 空 field 4 返回 nil")
    let truncatedBytes: [UInt8] = [0x22, 0x05, 0x75]
    check(parseActiveUserAliasFromAccountConfigData(Data(truncatedBytes)) == nil, "H3 截断 protobuf 返回 nil")
    let badUtf8Bytes: [UInt8] = [0x22, 0x02, 0xFF, 0xFE]
    check(parseActiveUserAliasFromAccountConfigData(Data(badUtf8Bytes)) == nil, "H4 非法 UTF-8 返回 nil")

    // 2. plist 已授权目录与最长前缀边界匹配
    let fm = FileManager.default
    let tmpDir = "/tmp/gemini-allow-selftest-health-\(getpid())"
    let workDir = tmpDir + "/work"
    let workSubDir = workDir + "/sub"
    let workSubRepo = workSubDir + "/repo"
    let work2Repo = tmpDir + "/work2/repo"
    try? fm.removeItem(atPath: tmpDir)
    try? fm.createDirectory(atPath: workSubRepo, withIntermediateDirectories: true)
    try? fm.createDirectory(atPath: work2Repo, withIntermediateDirectories: true)
    defer { try? fm.removeItem(atPath: tmpDir) }

    let plistFile = tmpDir + "/test.plist"
    let plistDict: NSDictionary = ["test_connected_folders": [workDir, workSubDir]]
    check(plistDict.write(toFile: plistFile, atomically: true), "H5 写入测试 plist")
    let roots = readAuthorizedConnectedFolders(plistPathOverride: plistFile, activeUserAlias: nil)
    check(roots.count == 2, "H6 读取 2 个 test_connected_folders")
    check(findBestAuthorizedMount(targetPath: workSubRepo, authorizedRoots: roots) == canonicalizeMountPath(workSubDir), "H7 最长前缀匹配子目录")
    check(findBestAuthorizedMount(targetPath: work2Repo, authorizedRoots: [workDir]) == nil, "H8 严格路径边界拒绝 /work2 匹配 /work")

    // 3. 备份上限阻断卡片识别
    check(textIndicatesBackupLimit("此任务无法完成备份"), "H9 中文备份上限文本识别")
    check(textIndicatesBackupLimit("Backup can’t be completed"), "H10 英文备份上限文本识别")
    check(!textIndicatesBackupLimit("普通对话文本"), "H11 非备份文本不误报")
    check(isBackupLimitContinueButton(role: "AXButton", ident: "tab_stop_继续", title: "继续", desc: ""), "H12 中文继续按钮匹配")
    check(isBackupLimitContinueButton(role: "AXButton", ident: "", title: "Continue, keyboard shortcut Command Return", desc: ""), "H13 英文继续按钮匹配")
    check(!isBackupLimitContinueButton(role: "AXButton", ident: "", title: "取消", desc: ""), "H14 拒绝词按钮拦截")
    check(!isBackupLimitContinueButton(role: "AXStaticText", ident: "", title: "继续", desc: ""), "H15 非 AXButton 拦截")

    // 4. AppHealthMonitor 延迟退化与冷却状态机
    let mon = AppHealthMonitor(
        enabled: true,
        slowMedianSec: 10.0,
        windowSize: 5,
        timeoutStreakThreshold: 3,
        cooldownSec: 600,
        maxUptimeSec: 3600
    )
    for d in [11.0, 12.0, 15.0, 9.0, 14.0] {
        mon.recordScan(durationSec: d, timedOut: false)
    }
    let t0 = Date(timeIntervalSince1970: 1_800_000_000)
    check(!mon.evaluateRestart(now: t0, appUptimeSec: 100, hasActiveWork: true, dispatchBusy: false).shouldRestart, "H16 活跃会话期间不因慢扫描重启")
    check(!mon.evaluateRestart(now: t0, appUptimeSec: 100, hasActiveWork: false, dispatchBusy: true).shouldRestart, "H17 派发队列忙碌时不重启")
    let rSlow = mon.evaluateRestart(now: t0, appUptimeSec: 100, hasActiveWork: false, dispatchBusy: false)
    check(rSlow.shouldRestart && rSlow.reason.contains("slow_scan_median"), "H18 空闲且中位数超阈值触发重启")

    mon.markRestarted(at: t0)
    for _ in 0..<3 { mon.recordScan(durationSec: 2.0, timedOut: true) }
    check(!mon.evaluateRestart(now: t0.addingTimeInterval(10), appUptimeSec: 10, hasActiveWork: true, dispatchBusy: false).shouldRestart, "H19 冷却期内禁止重复重启")
    check(!mon.evaluateRestart(now: t0.addingTimeInterval(601), appUptimeSec: 601, hasActiveWork: true, dispatchBusy: true).shouldRestart, "H20 连续超时但派发忙碌时礼让")
    let rTout = mon.evaluateRestart(now: t0.addingTimeInterval(601), appUptimeSec: 601, hasActiveWork: true, dispatchBusy: false)
    check(rTout.shouldRestart && rTout.reason.contains("consecutive_timeouts=3"), "H21 冷却外连续 3 次超时触发重启")

    let monUptime = AppHealthMonitor(enabled: true, slowMedianSec: 12.0, windowSize: 5, timeoutStreakThreshold: 3, cooldownSec: 600, maxUptimeSec: 3600)
    let rUp = monUptime.evaluateRestart(now: t0, appUptimeSec: 3700, hasActiveWork: false, dispatchBusy: false)
    check(rUp.shouldRestart && rUp.reason.contains("max_uptime="), "H22 预防性最大运行时长触发重启")

    // 5. 原生 AX 防火墙、菜单匹配、桌面恢复与挂载目录计算纯函数
    check(isProtectedMgmtTitle("[管理] BitDance"), "H23 识别 [管理] 免疫标题")
    check(!isProtectedMgmtTitle("[进行中][BitDance]任务"), "H24 非 [管理] 标题放行")
    check(isTerminalDeletableTitle("[已完成][Demo]A") && isTerminalDeletableTitle("[已废弃][Demo]B") && isTerminalDeletableTitle("[完结] 山海"), "H25 终态可删前缀识别")
    check(!isTerminalDeletableTitle("[进行中][Demo]C"), "H26 进行中不可删")
    check(isActiveProtectedSidebarLabel("任意任务, In progress") && isActiveProtectedSidebarLabel("[阻塞][Demo]卡住"), "H27 活跃/阻塞态保护")
    let mountsUnderHome = computeRequiredMountFolders(dir: "/Users/test/repo", extraDirs: ["/Users/test/other", "/Volumes/SSD/data"], needsHome: true, homeDir: "/Users/test")
    check(mountsUnderHome == ["/Users/test", "/Volumes/SSD/data"], "H28 needs_home 时自动合并 ~ 子路径并保留外置盘")
    check(matchesContextMenuItem(title: "重命名", desc: "", needles: ["重命名", "Rename"]), "H29 右键菜单项匹配")
    check(!nativeAXLeafRoles.contains("AXMenu") && !nativeAXLeafRoles.contains("AXMenuBar") && !nativeAXLeafRoles.contains("AXToolbar") && !nativeAXLeafRoles.contains("AXPopUpButton"), "H30 nativeAXLeafRoles 绝不阻断菜单与工具栏子树遍历")
    check(isMatchingConversationContextMenuAX(menuId: "sidebar.conversation.c_target", hasTargetItem: true, frameWidth: 0, targetSidebarId: "sidebar.conversation.c_target", inTargetCell: true), "H31 同行菜单零宽度匹配")
    check(!isMatchingConversationContextMenuAX(menuId: "sidebar.conversation.c_other", hasTargetItem: true, frameWidth: 180, targetSidebarId: "sidebar.conversation.c_target", inTargetCell: false), "H32 严格拒绝其他会话的 AXMenu 防串行误点")
    check(isMatchingConversationContextMenuAX(menuId: "", hasTargetItem: true, frameWidth: 160, targetSidebarId: "sidebar.conversation.c_target", inTargetCell: false), "H33 无 ID 弹出式右键菜单按可见宽度匹配")
    check(isRenameConfirmButtonAX(id: "tab_stop_确认", title: "", desc: "", enabled: true) && !isRenameConfirmButtonAX(id: "tab_stop_确认", title: "", desc: "", enabled: false), "H34 重命名确认按钮识别与禁用态过滤")
    check(isAddFolderMenuItemAX(ident: "performAction", title: "", desc: "", value: ""), "H35 Folders 菜单 performAction 识别为添加文件夹项")
    check(isAddFolderMenuItemAX(ident: "", title: "Add new folder…", desc: "", value: "") && isAddFolderMenuItemAX(ident: "", title: "添加新文件夹...", desc: "", value: ""), "H36 中英文添加新文件夹菜单项识别")
    check(!isAddFolderMenuItemAX(ident: "", title: "lincoln", desc: "", value: "/Users/lincoln"), "H37 带路径值的最近目录项不误判为添加按钮")
    check(computeDesktopRestoreStepsAX(geminiPrevState: "minimized", hasPrevNonGeminiApp: true, hasPrevFocus: true) == ["minimize_gemini", "reactivate_prev_app", "restore_prev_focus"], "H38 最小化原态桌面恢复步骤")
    check(computeDesktopRestoreStepsAX(geminiPrevState: "hidden", hasPrevNonGeminiApp: true, hasPrevFocus: false) == ["hide_gemini", "reactivate_prev_app"], "H39 隐藏原态桌面恢复步骤")
    check(computeDesktopRestoreStepsAX(geminiPrevState: "front", hasPrevNonGeminiApp: false, hasPrevFocus: false).isEmpty, "H40 前台原态无需额外恢复步骤")
    check(unwrapSeatbeltHome("/Users/lincoln/.gemini/users/user2") == "/Users/lincoln" && unwrapSeatbeltHome("/tmp/fake_home") == "/tmp/fake_home", "H41 Seatbelt 沙盒 HOME 解包还原真实用户主目录")

    // 6. Gemini 1.156.8.1774+ ConnectedFolderNSMenu / ClosureMenuItemView / 搜索框 / 'Remove %@' / 'All files & folders' / NSOpenPanel 路径框自测
    check(isAddFolderMenuItemAX(ident: "", title: "", desc: "", value: "", childTexts: ["Add new folder…"]), "H42 ClosureMenuItemView 空标题聚合子节点 'Add new folder…' 识别")
    check(isAddFolderMenuItemAX(ident: "", title: "", desc: "", value: "", childTexts: ["添加新文件夹…"]) && isAddFolderMenuItemAX(ident: "", title: "", desc: "", value: "", childTexts: ["新增資料夾…"]), "H43 简繁体 ClosureMenuItemView 子节点添加文件夹识别")
    check(!isAddFolderMenuItemAX(ident: "", title: "关联所有文件夹", desc: "", value: "") && !isAddFolderMenuItemAX(ident: "", title: "Connect all folders", desc: "", value: ""), "H44 排除 '关联所有文件夹' / 'Connect all folders' 避免误触全盘授权弹窗")
    check(isFolderMenuSearchFieldAX(role: "AXTextField", ident: "", title: "", desc: "", placeholder: "Search folders") && isFolderMenuSearchFieldAX(role: "AXTextField", ident: "", title: "", desc: "", placeholder: "搜索文件夹") && isFolderMenuSearchFieldAX(role: "AXSearchField", ident: "", title: "", desc: "", placeholder: "搜尋資料夾"), "H45 ConnectedFolderNSMenu 搜索框 TransparentSearchTextField 多语言识别")
    check(!isFolderMenuSearchFieldAX(role: "AXTextField", ident: settingsSearchFieldId, title: "", desc: "搜索设置", placeholder: "搜索"), "H46 设置窗口搜索框绝不误判为目录菜单搜索框")

    let clsExactChild = classifyFolderMenuRowAX(
        role: "AXGroup",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["lincoln"],
        folderCanon: "/Users/lincoln",
        folderBase: "lincoln",
        homeCanon: "/Users/lincoln",
        authorizedFolders: ["/Users/lincoln"]
    )
    check(clsExactChild.kind == .exactFolder && !clsExactChild.isChecked && clsExactChild.displayLabel == "lincoln", "H47 ClosureMenuItemView 空标题聚合子节点 'lincoln' 精确命中")

    let clsCheckedChild = classifyFolderMenuRowAX(
        role: "AXCheckBox",
        ident: "",
        title: "",
        desc: "",
        rawValue: "1",
        childTexts: ["✓", "lincoln"],
        hasCheckmarkChild: true,
        folderCanon: "/Users/lincoln",
        folderBase: "lincoln",
        homeCanon: "/Users/lincoln",
        authorizedFolders: []
    )
    check(clsCheckedChild.kind == .exactFolder && clsCheckedChild.isChecked, "H48 ClosureMenuItemView 已勾选态 (✓ / AXValue=1) 精确识别")

    let clsParentRow = classifyFolderMenuRowAX(
        role: "AXGroup",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["Develop", "/Users/mockuser/Develop"],
        folderCanon: "/Users/mockuser/Develop/GitHub/gemini-allow",
        folderBase: "gemini-allow",
        homeCanon: "/Users/mockuser",
        authorizedFolders: ["/Users/mockuser", "/Users/mockuser/Develop"]
    )
    check(clsParentRow.kind == .parentFolder("/Users/mockuser/Develop"), "H49 ClosureMenuItemView 子节点路径匹配最长已授权父目录")

    let clsAddChild = classifyFolderMenuRowAX(
        role: "AXGroup",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["Add new folder…"],
        folderCanon: "/Volumes/ORICO/repo",
        folderBase: "repo",
        homeCanon: "/Users/lincoln",
        authorizedFolders: ["/Users/lincoln"]
    )
    check(clsAddChild.kind == .addNewFolder, "H50 ClosureMenuItemView 子节点聚合识别 addNewFolder")

    check(isRemoveConnectedFolderButtonAX(title: "Remove lincoln") && extractRemovedConnectedFolderTargetAX(title: "Remove lincoln") == "lincoln", "H51 1.156.8+ 'Remove lincoln' 芯片移除按钮识别与目录名提取")
    check(isRemoveConnectedFolderButtonAX(title: "", desc: "移除 lincoln") && isRemoveConnectedFolderButtonAX(title: "移除“gemini-allow”"), "H52 中文 '移除 <name>' 芯片移除按钮识别")
    check(isRemoveConnectedFolderButtonAX(title: "", help: "Remove this selection") && isRemoveConnectedFolderButtonAX(title: "移除此选择"), "H53 旧版 'Remove this selection' / '移除此选择' 向下兼容")
    check(!isRemoveConnectedFolderButtonAX(title: "Remove attachment") && !isRemoveConnectedFolderButtonAX(title: "移除附件") && !isRemoveConnectedFolderButtonAX(title: "Remove All") && !isRemoveConnectedFolderButtonAX(ident: "sidebar.conversation.c_1", title: "Remove lincoln"), "H54 严格排除 'Remove attachment' / '移除附件' / 'Remove All' 与侧边栏按钮")
    check(isAllFilesAndFoldersChipLabelAX(label: "All files & folders") && isAllFilesAndFoldersChipLabelAX(label: "All files and folders") && isAllFilesAndFoldersChipLabelAX(label: "所有文件和文件夹") && isAllFilesAndFoldersChipLabelAX(label: "所有檔案和資料夾") && isAllFilesAndFoldersChipLabelAX(label: "Remove All files & folders"), "H55 全盘授权短标签 'All files & folders' / '所有文件和文件夹' 识别")
    check(!isAllFilesAndFoldersChipLabelAX(label: "关联所有文件夹") && !isAllFilesAndFoldersChipLabelAX(label: "Allow access to all files and folders"), "H56 菜单动作与设置项不误判为已挂载全盘芯片")
    check(isValidOpenPanelPathReadbackAX(readBack: "/Users/lincoln", targetFolder: "/Users/lincoln", homeDir: "/Users/lincoln") && isValidOpenPanelPathReadbackAX(readBack: "~/gemini-allow/", targetFolder: "/Users/lincoln/gemini-allow", homeDir: "/Users/lincoln"), "H57 NSOpenPanel PathTextField 合法路径读回校验通过")
    check(!isValidOpenPanelPathReadbackAX(readBack: "AGENTS.md", targetFolder: "/Users/lincoln", homeDir: "/Users/lincoln") && !isValidOpenPanelPathReadbackAX(readBack: "README.md", targetFolder: "/Users/lincoln/gemini-allow", homeDir: "/Users/lincoln") && !isValidOpenPanelPathReadbackAX(readBack: "/Users/other", targetFolder: "/Users/lincoln", homeDir: "/Users/lincoln"), "H58 NSOpenPanel 严格拒绝文件列表行 'AGENTS.md' 与错误路径读回")

    let clsZero = classifyComposerFolderButtonsAX([
        ComposerToolbarButtonInfoAX(title: "Attach"),
        ComposerToolbarButtonInfoAX(title: "Folders"),
        ComposerToolbarButtonInfoAX(ident: "tab_stop_model_selector", title: "Carbon, Choose model"),
        ComposerToolbarButtonInfoAX(ident: "chat-input-mode-assign", title: "Task")
    ], homeBasename: "lincoln.law")
    check(clsZero.zeroFoldersIndex == 1 && clsZero.removeIndices.isEmpty && clsZero.chipTriggerIndex == 1 && clsZero.attachedChipCount == 0, "H59 0 目录 Folders 工具栏分类")

    let clsSingle1159 = classifyComposerFolderButtonsAX([
        ComposerToolbarButtonInfoAX(title: "Attach"),
        ComposerToolbarButtonInfoAX(title: "Remove"),
        ComposerToolbarButtonInfoAX(title: "lincoln.law"),
        ComposerToolbarButtonInfoAX(ident: "tab_stop_model_selector", title: "Carbon, Choose model"),
        ComposerToolbarButtonInfoAX(ident: "chat-input-mode-assign", title: "Task")
    ], homeBasename: "lincoln.law")
    check(clsSingle1159.removeIndices == [1] && clsSingle1159.chipTriggerIndex == 2 && clsSingle1159.attachedChipCount == 1, "H60 Gemini 1.159.4 单目录裸 Remove 与芯片触发器识别")

    let clsMulti1159 = classifyComposerFolderButtonsAX([
        ComposerToolbarButtonInfoAX(title: "Attach"),
        ComposerToolbarButtonInfoAX(title: "Remove"),
        ComposerToolbarButtonInfoAX(title: "lincoln.law +2"),
        ComposerToolbarButtonInfoAX(ident: "tab_stop_model_selector", title: "Carbon, Choose model"),
        ComposerToolbarButtonInfoAX(ident: "chat-input-mode-assign", title: "Task")
    ], homeBasename: "lincoln.law")
    check(clsMulti1159.removeIndices == [1] && clsMulti1159.chipTriggerIndex == 2 && clsMulti1159.attachedChipCount == 3, "H61 Gemini 1.159.4 多目录 '+2' 折叠芯片计数与移除识别")

    let clsNewModelBanner = classifyComposerFolderButtonsAX([
        ComposerToolbarButtonInfoAX(title: "Attach"),
        ComposerToolbarButtonInfoAX(title: "New model available"),
        ComposerToolbarButtonInfoAX(ident: "chat-input-mode-assign", title: "Task")
    ], homeBasename: "lincoln.law")
    check(clsNewModelBanner.chipTriggerIndex == nil && clsNewModelBanner.removeIndices.isEmpty && clsNewModelBanner.attachedChipCount == 0, "H62 'New model available' 横幅按钮绝不误判为目录芯片")

    let clsOutsideRemove = classifyComposerFolderButtonsAX([
        ComposerToolbarButtonInfoAX(title: "Remove"),
        ComposerToolbarButtonInfoAX(title: "Attach"),
        ComposerToolbarButtonInfoAX(title: "Folders"),
        ComposerToolbarButtonInfoAX(ident: "tab_stop_model_selector", title: "Carbon, Choose model"),
        ComposerToolbarButtonInfoAX(title: "Remove")
    ], homeBasename: "lincoln.law")
    check(clsOutsideRemove.removeIndices.isEmpty && clsOutsideRemove.zeroFoldersIndex == 2 && clsOutsideRemove.attachedChipCount == 0, "H63 Attach..Model 槽位外的裸 Remove 按钮严格忽略")
    check(
        isRenameConfirmButtonAX(id: "", title: "Confirm", desc: "", enabled: true)
            && isRenameConfirmButtonAX(id: "", title: "Save", desc: "", enabled: true)
            && isRenameConfirmButtonAX(id: "", title: "Rename", desc: "", enabled: true)
            && isRenameConfirmButtonAX(id: "", title: "确认", desc: "", enabled: true)
            && isRenameConfirmButtonAX(id: "", title: "重命名", desc: "", enabled: true)
            && !isRenameConfirmButtonAX(id: "", title: "Confirm", desc: "", enabled: false)
            && !isRenameConfirmButtonAX(id: "", title: "Cancel", desc: "", enabled: true),
        "H64 Gemini 1.159.4 重命名确认按钮匹配与禁用/取消排除"
    )

    let sleepBurst = computeAdaptiveDaemonSleepSec(baseIntervalSec: 0.9, lastScanSec: 0.25, hasActiveBurst: true, hadAction: false, windowCount: 2)
    let sleepAction = computeAdaptiveDaemonSleepSec(baseIntervalSec: 0.9, lastScanSec: 0.05, hasActiveBurst: false, hadAction: true, windowCount: 1)
    let sleepIdleFast = computeAdaptiveDaemonSleepSec(baseIntervalSec: 0.9, lastScanSec: 0.05, hasActiveBurst: false, hadAction: false, windowCount: 1)
    let sleepIdleSlowMulti = computeAdaptiveDaemonSleepSec(baseIntervalSec: 0.9, lastScanSec: 0.28, hasActiveBurst: false, hadAction: false, windowCount: 2)
    check(sleepBurst >= 0.45 && sleepBurst <= 0.56 && sleepAction >= 0.45 && sleepAction <= 0.56, "H65 自适应休眠在 Allow 动作/突发期保持快速响应")
    check(abs(sleepIdleFast - 0.9) < 0.001 && sleepIdleSlowMulti > 1.2 && sleepIdleSlowMulti <= 2.2, "H66 自适应休眠在空闲慢扫描与多窗场景自动降频节流")

    let tSwitch0 = Date(timeIntervalSince1970: 2_000_000)
    check(
        !canPerformCrossChatSwitch(now: tSwitch0.addingTimeInterval(2.5), lastSwitchAt: tSwitch0, minGapSec: 4.0)
            && canPerformCrossChatSwitch(now: tSwitch0.addingTimeInterval(4.0), lastSwitchAt: tSwitch0, minGapSec: 4.0)
            && canPerformCrossChatSwitch(now: tSwitch0.addingTimeInterval(0.1), lastSwitchAt: tSwitch0, minGapSec: 0.0),
        "H67 跨会话切换节流门控 (minCrossChatSwitchGapSec) 精准生效"
    )

    let clsParentSubtitleHome = classifyFolderMenuRowAX(
        role: "AXUnknown",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["lincoln.law", "/Users"],
        folderCanon: "/Users/lincoln.law",
        folderBase: "lincoln.law",
        homeCanon: "/Users/lincoln.law",
        authorizedFolders: ["/Users/lincoln.law"]
    )
    let clsParentSubtitleWorktree = classifyFolderMenuRowAX(
        role: "AXUnknown",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["dev-dx-polish", "/Volumes/ORICO/Development/Github/pocket-platform/worktrees"],
        folderCanon: "/Volumes/ORICO/Development/Github/pocket-platform/worktrees/dev-dx-polish",
        folderBase: "dev-dx-polish",
        homeCanon: "/Users/lincoln.law",
        authorizedFolders: ["/Users/lincoln.law"]
    )
    let clsTildeParentSubdir = classifyFolderMenuRowAX(
        role: "AXUnknown",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["gemini-allow", "~"],
        folderCanon: "/Users/mockuser/gemini-allow",
        folderBase: "gemini-allow",
        homeCanon: "/Users/mockuser",
        authorizedFolders: ["/Users/mockuser"]
    )
    let clsEllipsizedSubdir = classifyFolderMenuRowAX(
        role: "AXUnknown",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["dev-dx-polish", "/Volumes/ORICO/…/worktrees"],
        folderCanon: "/Volumes/ORICO/Development/Github/pocket-platform/worktrees/dev-dx-polish",
        folderBase: "dev-dx-polish",
        homeCanon: "/Users/lincoln.law",
        authorizedFolders: []
    )
    let clsAmbiguousBinMatch = classifyFolderMenuRowAX(
        role: "AXUnknown",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["bin", "/opt/homebrew/Cellar/ffmpeg/8.0.1_4"],
        folderCanon: "/opt/homebrew/Cellar/ffmpeg/8.0.1_4/bin",
        folderBase: "bin",
        homeCanon: "/Users/lincoln.law",
        authorizedFolders: ["/opt/homebrew/Cellar/ffmpeg/8.0.1_4/bin", "/opt/homebrew/Cellar/uv/0.12.10/bin"]
    )
    let clsAmbiguousBinOther = classifyFolderMenuRowAX(
        role: "AXUnknown",
        ident: "",
        title: "",
        desc: "",
        rawValue: "",
        childTexts: ["bin", "/opt/homebrew/Cellar/uv/0.12.10"],
        folderCanon: "/opt/homebrew/Cellar/ffmpeg/8.0.1_4/bin",
        folderBase: "bin",
        homeCanon: "/Users/lincoln.law",
        authorizedFolders: ["/opt/homebrew/Cellar/ffmpeg/8.0.1_4/bin", "/opt/homebrew/Cellar/uv/0.12.10/bin"]
    )
    check(clsParentSubtitleHome.kind == .exactFolder && clsParentSubtitleWorktree.kind == .exactFolder, "H68 Gemini 1.159.4 ClosureMenuItemView title+父目录副标题 (['lincoln.law','/Users'] 等) 精准识别为 exactFolder")
    check(clsTildeParentSubdir.kind == .exactFolder, "H69 ClosureMenuItemView ['gemini-allow', '~'] 组合拼接精确识别")
    check(clsEllipsizedSubdir.kind == .exactFolder, "H70 ClosureMenuItemView 带省略号父路径 ['/Volumes/ORICO/…/worktrees'] 精准识别")
    check(clsAmbiguousBinMatch.kind == .exactFolder && clsAmbiguousBinOther.kind == .otherFolder, "H71 多重同名 'bin' 靠父路径精确消歧且绝不误判")
    let authCoverSet: Set<String> = ["/Users/lincoln.law", "/opt/homebrew", "/"]
    check(
        isSafeAuthorizedParentCoverageAX(parentPath: "/opt/homebrew", targetFolder: "/opt/homebrew/Cellar/ffmpeg/8.0.1_4/bin", authorizedFolders: authCoverSet)
            && !isSafeAuthorizedParentCoverageAX(parentPath: "/", targetFolder: "/opt/homebrew/Cellar/ffmpeg/8.0.1_4/bin", authorizedFolders: authCoverSet)
            && !isSafeAuthorizedParentCoverageAX(parentPath: "/Users", targetFolder: "/Users/lincoln.law", authorizedFolders: ["/", "/Users"])
            && !isSafeAuthorizedParentCoverageAX(parentPath: "/Volumes", targetFolder: "/Volumes/ORICO/repo", authorizedFolders: ["/Volumes"])
            && !isSafeAuthorizedParentCoverageAX(parentPath: "/Volumes/ORICO", targetFolder: "/Volumes/ORICO/repo", authorizedFolders: authCoverSet),
        "H72 安全已授权覆盖父目录判定（放行 /opt/homebrew，严格排除 / /Users /Volumes 与未授权目录）"
    )
    let dedupMount = computeRequiredMountFolders(
        dir: "/Volumes/ORICO/repo",
        extraDirs: ["/opt/homebrew", "/opt/homebrew/Cellar/ffmpeg/8.0.1_4/bin"],
        needsHome: true,
        homeDir: "/Users/lincoln.law"
    )
    check(dedupMount == ["/Users/lincoln.law", "/Volumes/ORICO/repo", "/opt/homebrew"], "H73 computeRequiredMountFolders 自动去重已被先序目录覆盖的 extraDirs 子目录")
    check(
        !shouldDescendAsScrollDocumentContainerAX(
            parentRole: "AXScrollArea",
            role: "AXGroup",
            supportsPress: true,
            hasDirectTextOrImageLeaves: false,
            hasMultipleChildRows: true
        )
            && !shouldDescendAsScrollDocumentContainerAX(
                parentRole: "AXScrollArea",
                role: "AXGroup",
                supportsPress: false,
                hasDirectTextOrImageLeaves: true,
                hasMultipleChildRows: false
            )
            && shouldDescendAsScrollDocumentContainerAX(
                parentRole: "AXScrollArea",
                role: "AXGroup",
                supportsPress: false,
                hasDirectTextOrImageLeaves: false,
                hasMultipleChildRows: true
            )
            && !shouldDescendAsScrollDocumentContainerAX(
                parentRole: "AXScrollArea",
                role: "AXStaticText",
                supportsPress: false,
                hasDirectTextOrImageLeaves: false,
                hasMultipleChildRows: false
            )
            && !shouldDescendAsScrollDocumentContainerAX(
                parentRole: "AXScrollArea",
                role: "AXScrollBar",
                supportsPress: false,
                hasDirectTextOrImageLeaves: false,
                hasMultipleChildRows: false
            ),
        "H74 AXScrollArea 下透明 FlippedDocumentView 时 ClosureMenuItemView 行绝不当作容器跳过"
    )
    check(
        isModalDialogWindowRoleAX(role: "AXSheet", subrole: "")
            && isModalDialogWindowRoleAX(role: "AXDialog", subrole: "")
            && isModalDialogWindowRoleAX(role: "AXAlert", subrole: "")
            && isModalDialogWindowRoleAX(role: "AXWindow", subrole: "AXDialog")
            && isModalDialogWindowRoleAX(role: "AXWindow", subrole: "AXSystemDialog")
            && isModalDialogWindowRoleAX(role: "AXWindow", subrole: "AXSheet")
            && !isModalDialogWindowRoleAX(role: "AXWindow", subrole: "AXStandardWindow")
            && !isModalDialogWindowRoleAX(role: "AXPopover", subrole: "")
            && isSheetConfirmButtonMatchAX(ident: "", title: "Delete", desc: "", childText: "", preferredLabels: ["删除", "Delete"])
            && isSheetConfirmButtonMatchAX(ident: "", title: "删除", desc: "", childText: "", preferredLabels: ["删除", "Delete"])
            && isSheetConfirmButtonMatchAX(ident: "", title: "刪除", desc: "", childText: "", preferredLabels: ["刪除", "Delete"])
            && isSheetConfirmButtonMatchAX(ident: "", title: "", desc: "", childText: "Delete", preferredLabels: ["Delete"])
            && isSheetConfirmButtonMatchAX(ident: "action-button-1", title: "", desc: "", childText: "", preferredLabels: ["Delete"])
            && !isSheetConfirmButtonMatchAX(ident: "", title: "Cancel", desc: "", childText: "", preferredLabels: ["Cancel", "Delete"])
            && !isSheetConfirmButtonMatchAX(ident: "", title: "取消", desc: "", childText: "", preferredLabels: ["取消", "删除"])
            && !isSheetConfirmButtonMatchAX(ident: "", title: "Keep", desc: "", childText: "", preferredLabels: ["Keep", "Delete"])
            && !isSheetConfirmButtonMatchAX(ident: "", title: "保留", desc: "", childText: "", preferredLabels: ["保留", "删除"])
            && !isSheetConfirmButtonMatchAX(ident: "action-button-2", title: "Delete", desc: "", childText: "", preferredLabels: ["Delete"])
            && !isSheetConfirmButtonMatchAX(ident: "CancelButton", title: "Delete", desc: "", childText: "", preferredLabels: ["Delete"]),
        "H75 删除确认弹窗角色识别与 Delete/删除/SwiftUI子文本按钮精准匹配（严防误触 Cancel/Keep）"
    )
    let cueCta1 = matchAssistantReconnectCue("当前处于云端模式，请发送「重新上线」让桌面端连上", isRemoteSynced: false)
    let cueCta2 = matchAssistantReconnectCue("请回复「重新上线」", isRemoteSynced: false)
    let cueCta3 = matchAssistantReconnectCue("发一句「重连上线」即可恢复连接", isRemoteSynced: false)
    let cueDisc1 = matchAssistantReconnectCue("当前未挂载本机 Mac 工作区，恢复本地连接后告诉我", isRemoteSynced: false)
    let cueDisc2 = matchAssistantReconnectCue("本机文件与终端通道离线", isRemoteSynced: true)
    check(
        cueCta1.reason != nil && !cueCta1.blockedByQuota
            && cueCta2.reason != nil && !cueCta2.blockedByQuota
            && cueCta3.reason != nil && !cueCta3.blockedByQuota
            && cueDisc1.reason != nil && !cueDisc1.blockedByQuota
            && cueDisc2.reason != nil && !cueDisc2.blockedByQuota,
        "H76 matchAssistantReconnectCue 命中助手「重新上线」CTA 与本地断连提示"
    )

    let negIgnore = matchAssistantReconnectCue("无需发送「重新上线」，我已经在本地继续了", isRemoteSynced: false)
    let metaIgnore = matchAssistantReconnectCue("如果我发重新上线，检测到这个关键字怎么办", isRemoteSynced: false)
    let humanDec = matchAssistantReconnectCue("当前处于断连状态，请你确认选方案1还是方案2", isRemoteSynced: false)
    let quotaHit = matchAssistantReconnectCue("已达到用量上限，请稍后再试", isRemoteSynced: false)
    let plainCont = matchAssistantReconnectCue("工具已就绪，请回复「继续」", isRemoteSynced: false)
    let stepLim = matchAssistantReconnectCue("达到单轮工具调用步数上限，回复「继续」推进下一步", isRemoteSynced: false)
    check(
        negIgnore.reason == nil && !negIgnore.blockedByQuota
            && metaIgnore.reason == nil && !metaIgnore.blockedByQuota
            && humanDec.reason == nil && !humanDec.blockedByQuota
            && quotaHit.reason == nil && quotaHit.blockedByQuota
            && plainCont.reason == nil && !plainCont.blockedByQuota
            && stepLim.reason == nil && !stepLim.blockedByQuota,
        "H77 matchAssistantReconnectCue 严格排除否定句、元讨论、人工决策、限额与普通「继续」"
    )

    check(
        matchRemoteReconnectTrigger(latestUserText: "连接上了，请继续", latestUserIdent: "userMessage.99") == nil
            && matchRemoteReconnectTrigger(latestUserText: "连接上了,请继续", latestUserIdent: "userMessage.100") == nil
            && matchRemoteRestartTrigger(latestUserText: "连接上了，请继续", latestUserIdent: "userMessage.101") == nil
            && isAssistantReconnectAllowedTitle("[管理] BitDance", prefixes: ["*"])
            && isAssistantReconnectAllowedTitle("[进行中][PocketFun]Wave26", prefixes: ["*"])
            && !isAssistantReconnectAllowedTitle("[进行中][PocketFun]Wave26", prefixes: ["[管理]"]),
        "H78 assistantReconnectText 严格排除自触发回声且作用域支持 * / 前缀过滤"
    )

    let ctaWithDecision = matchAssistantReconnectCue("本地工具已离线，请回复「重新上线」。恢复后是否需要我继续推送？", isRemoteSynced: false)
    let desktopMsgCue = matchAssistantReconnectCue("连接断开，请在桌面端发一条消息以恢复连接。", isRemoteSynced: false)
    let enDisconnectCue = matchAssistantReconnectCue("local tools offline, please reply to reconnect.", isRemoteSynced: false)
    let pureHumanDecision = matchAssistantReconnectCue("当前处于断连状态，请你确认选方案1还是方案2", isRemoteSynced: false)
    check(
        ctaWithDecision.reason != nil && !ctaWithDecision.blockedByQuota
            && desktopMsgCue.reason != nil && !desktopMsgCue.blockedByQuota
            && enDisconnectCue.reason != nil && !enDisconnectCue.blockedByQuota,
        "H79 显式重连 CTA 与桌面端/英文断连提示不受尾随决策问句屏蔽"
    )
    check(
        pureHumanDecision.reason == nil && !pureHumanDecision.blockedByQuota,
        "H80 纯人工方案选择断连提示仍保持拒绝自动发送"
    )
    check(
        isSettingsWindowTitle("Usage limits")
            && isSettingsWindowTitle("用量限额")
            && isSettingsWindowTitle("Settings")
            && isSettingsWindowTitle("设置")
            && isSettingsWindowTitle("Gemini Sign In")
            && isSettingsWindowTitle("Connected folders")
            && !isSettingsWindowTitle("Gemini – Usage limits debug")
            && !isSettingsWindowTitle("Gemini — [进行中]Settings修复")
            && isSettingsSearchElement("", desc: "Search settings", ph: ""),
        "H81 Usage limits 等非聊天设置/登录窗口精确识别为非聊天窗且绝不误判含关键词真实对话"
    )
    check(
        isGeminiChatWindowTitlePrefix("Gemini")
            && isGeminiChatWindowTitlePrefix("Gemini – [管理] BitDance")
            && isGeminiChatWindowTitlePrefix("Gemini — New chat")
            && isGeminiChatWindowTitlePrefix("Gemini - Test")
            && !isGeminiChatWindowTitlePrefix("Usage limits")
            && !isGeminiChatWindowTitlePrefix("General")
            && !isGeminiChatWindowTitlePrefix("Account")
            && !isGeminiChatWindowTitlePrefix("用量限额")
            && !isGeminiChatWindowTitlePrefix(""),
        "H82 聊天窗口标题前缀判定精确区分 Gemini 对话窗与独立设置子面板"
    )
    check(
        isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Conversation title", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: composerInputId, desc: "", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: composerInputId, desc: "", placeholder: "Ask Gemini")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: settingsSearchFieldId, desc: "Search settings", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Search", placeholder: "搜索")
            && !isRenameTextFieldCandidateAX(role: "AXButton", ident: "", desc: "Rename", placeholder: ""),
        "H83 重命名输入框候选过滤精确放行命名框并排除搜索框与主输入框"
    )

    check(
        parseNoFocusStealPolicyAX(args: [], envVal: nil) == true
            && parseNoFocusStealPolicyAX(args: ["--allow-focus-steal"], envVal: nil) == false
            && parseNoFocusStealPolicyAX(args: ["--no-focus-steal"], envVal: "0") == true
            && parseNoFocusStealPolicyAX(args: [], envVal: "0") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "false") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "1") == true
            && shouldAllowFocusElevationAX(noFocusSteal: true, requestedActivate: true) == false
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: true) == true
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: false) == false,
        "H84 默认 --no-focus-steal 策略与 --allow-focus-steal / 环境变量覆盖及 focus elevation 硬门禁判定精确"
    )
    check(
        isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Rename this chat", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What’s next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What's next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "接下来做什么？", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Describe a task", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: composerInputId, desc: "Rename this chat", placeholder: ""),
        "H85 重命名候选框严格拒绝 AXTextArea 与 What’s next 等对话输入框文案，绝不误写入聊天框"
    )
    check(
        parseKeepAwakeMode("off") == .off
            && parseKeepAwakeMode("0") == .off
            && parseKeepAwakeMode(nil) == .off
            && parseKeepAwakeMode("system") == .system
            && parseKeepAwakeMode("idle") == .system
            && parseKeepAwakeMode("display") == .display
            && parseKeepAwakeMode("on") == .display
            && parseKeepAwakeMode("1") == .display
            && !shouldHoldKeepAwakeAssertion(mode: .off, acOnly: false, onACPower: true, isStopped: false)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: true)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: false, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .system, acOnly: true, onACPower: true, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: false),
        "H86 KEEP_AWAKE_MODE 解析与 AC/STOP 防休眠断言条件判定精确"
    )
    check(
        preferredSidebarIdForChat(uuid: "c_3c066c9958776141", robinId: "c_33aa0c83442a2948") == "sidebar.conversation.c_3c066c9958776141"
            && preferredSidebarIdForChat(uuid: "uuid-any-1", robinId: "c_1234567890abcdef") == "sidebar.conversation.c_1234567890abcdef",
        "E48 preferredSidebarIdForChat 优先使用 Gemini 1.159 真实 c_* 会话 UUID 并兼容旧 uuid-*"
    )
    check(
        shouldAutoRelaunchAfterCrash(enabled: true, hasSeenRunning: true, latestCrashAgeSec: 12.0, recentRelaunchCount: 0, timeSinceLastRelaunch: 999.0)
            && !shouldAutoRelaunchAfterCrash(enabled: true, hasSeenRunning: true, latestCrashAgeSec: nil, recentRelaunchCount: 0, timeSinceLastRelaunch: 999.0)
            && !shouldAutoRelaunchAfterCrash(enabled: true, hasSeenRunning: true, latestCrashAgeSec: 120.0, recentRelaunchCount: 0, timeSinceLastRelaunch: 999.0)
            && !shouldAutoRelaunchAfterCrash(enabled: true, hasSeenRunning: true, latestCrashAgeSec: 10.0, recentRelaunchCount: 3, timeSinceLastRelaunch: 999.0)
            && !shouldAutoRelaunchAfterCrash(enabled: true, hasSeenRunning: true, latestCrashAgeSec: 10.0, recentRelaunchCount: 1, timeSinceLastRelaunch: 30.0)
            && !shouldAutoRelaunchAfterCrash(enabled: true, hasSeenRunning: false, latestCrashAgeSec: 10.0, recentRelaunchCount: 0, timeSinceLastRelaunch: 999.0)
            && !shouldAutoRelaunchAfterCrash(enabled: false, hasSeenRunning: true, latestCrashAgeSec: 10.0, recentRelaunchCount: 0, timeSinceLastRelaunch: 999.0),
        "H88 Gemini 崩溃自动拉起严格校验真实崩溃转储时效(<90s)、手动退出放行与 30 分钟熔断上限"
    )
    let h89Hit1 = matchAssistantReconnectCue("当前本机离线，请重新上线", isRemoteSynced: false)
    let h89Hit2 = matchAssistantReconnectCue("请发「重新上线」恢复", isRemoteSynced: false)
    let h89Neg1 = matchAssistantReconnectCue("无需重新上线", isRemoteSynced: false)
    let h89Neg2 = matchAssistantReconnectCue("不要重新上线", isRemoteSynced: false)
    let h89Neg3 = matchAssistantReconnectCue("不需要重新上线", isRemoteSynced: false)
    let h89Neg4 = matchAssistantReconnectCue("请不要重新上线", isRemoteSynced: false)
    check(
        h89Hit1.reason != nil && !h89Hit1.blockedByQuota
            && h89Hit2.reason != nil && !h89Hit2.blockedByQuota
            && h89Neg1.reason == nil && !h89Neg1.blockedByQuota
            && h89Neg2.reason == nil && !h89Neg2.blockedByQuota
            && h89Neg3.reason == nil && !h89Neg3.blockedByQuota
            && h89Neg4.reason == nil && !h89Neg4.blockedByQuota,
        "H89 直接「请重新上线」与「发『重新上线』」CTA 精确命中且严格拒绝否定句"
    )

    let h90LockFile = NSTemporaryDirectory() + "gemini-allow-daemon-lock-selftest-\(getpid())-\(UUID().uuidString).lock"
    defer { try? FileManager.default.removeItem(atPath: h90LockFile) }
    var h90Fd1 = tryAcquireDaemonSingleInstanceLock(at: h90LockFile) ?? -1
    let h90FirstAcquired = (h90Fd1 >= 0)
    let h90SecondBlocked = (tryAcquireDaemonSingleInstanceLock(at: h90LockFile) == nil)
    releaseDaemonSingleInstanceLock(&h90Fd1)
    var h90Fd3 = tryAcquireDaemonSingleInstanceLock(at: h90LockFile) ?? -1
    let h90ReacquiredAfterRelease = (h90Fd3 >= 0)
    releaseDaemonSingleInstanceLock(&h90Fd3)
    check(
        h90FirstAcquired && h90SecondBlocked && h90ReacquiredAfterRelease,
        "H90 常驻守护单实例 flock(LOCK_EX|LOCK_NB) 排他互斥与释放后重获锁"
    )

    // H91-H93: DispatchQueueWatchdog 停滞监控、限额放行、僵尸守卫锁自愈与分级升级判定
    let wdTmpDir = NSTemporaryDirectory() + "gemini-allow-watchdog-selftest-\(getpid())-\(UUID().uuidString)"
    let wdFM = FileManager.default
    let wdPending = wdTmpDir + "/dispatch-queue/pending"
    let wdRunning = wdTmpDir + "/dispatch-queue/running"
    let wdDone = wdTmpDir + "/dispatch-queue/done"
    let wdFailed = wdTmpDir + "/dispatch-queue/failed"
    let wdStop = wdTmpDir + "/STOP"
    let wdIgnoreQuota = wdTmpDir + "/IGNORE_QUOTA"
    defer { try? wdFM.removeItem(atPath: wdTmpDir) }
    try? wdFM.createDirectory(atPath: wdPending, withIntermediateDirectories: true)
    try? wdFM.createDirectory(atPath: wdRunning, withIntermediateDirectories: true)
    try? wdFM.createDirectory(atPath: wdDone, withIntermediateDirectories: true)
    try? wdFM.createDirectory(atPath: wdFailed, withIntermediateDirectories: true)
    let wdNow = Date(timeIntervalSince1970: 1_800_000_000)
    let wdJobJson = "{\"id\":\"q_wd_1\",\"kind\":\"dispatch\",\"dir\":\"/tmp/wd_repo\",\"model\":\"neon\",\"not_before\":0,\"depends_on\":[]}"
    try? wdJobJson.write(toFile: wdPending + "/q_wd_1.json", atomically: true, encoding: .utf8)
    try? "{\"max_open\":4,\"shared_monorepo_dirs\":[\"/tmp/wd_repo\"]}".write(toFile: wdTmpDir + "/queue-config.json", atomically: true, encoding: .utf8)
    let wd = DispatchQueueWatchdog(
        enabled: true,
        checkIntervalSec: 1.0,
        kickCooldownSec: 30.0,
        healSec: 300.0,
        escalateSec: 600.0,
        escalateCooldownSec: 600.0,
        stateDir: wdTmpDir,
        stopFilePath: wdStop,
        ignoreQuotaMarkerFile: wdIgnoreQuota,
        queueBinPath: "/nonexistent/queue",
        guardBinPath: "/nonexistent/guard",
        trackerBinPath: "/nonexistent/tracker",
        repairCmd: "",
        realHome: wdTmpDir,
        screenLockGateProbe: { _ in false }
    )
    let wdD1 = wd.evaluate(now: wdNow, quotaPaused: true, bypassCheckInterval: true)
    let wdD2 = wd.evaluate(now: wdNow.addingTimeInterval(2), quotaPaused: false, bypassCheckInterval: true)
    let wdD3 = wd.evaluate(now: wdNow.addingTimeInterval(310), quotaPaused: false, bypassCheckInterval: true)
    let wdD4 = wd.evaluate(now: wdNow.addingTimeInterval(620), quotaPaused: false, bypassCheckInterval: true)
    check(
        wdD1 == .quotaPaused
            && wdD2 == .kick(pendingCount: 1, actionableCount: 1, stallSec: 0, pruneZombieGuard: false)
            && wdD3 == .heal(pendingCount: 1, actionableCount: 1, stallSec: 308)
            && wdD4 == .escalate(pendingCount: 1, actionableCount: 1, stallSec: 618),
        "H91 DispatchQueueWatchdog 限额期间静默放行，非限额停滞按 0s Kick -> 300s Heal -> 600s Escalate 分级触发"
    )
    // H92: 手动 STOP 静默 vs 僵尸 guard STOP 自动触发 pruneZombieGuard
    try? "manual".write(toFile: wdStop, atomically: true, encoding: .utf8)
    let wdManual = wd.evaluate(now: wdNow.addingTimeInterval(650), quotaPaused: false, bypassCheckInterval: true)
    try? "{\"paused_by_guard\":true,\"tasks\":[{\"id\":\"z1\",\"expires_at\":1799999000}]}".write(toFile: wdTmpDir + "/gemini-dispatch-queue.json", atomically: true, encoding: .utf8)
    let wdZombie = wd.evaluate(now: wdNow.addingTimeInterval(660), quotaPaused: false, bypassCheckInterval: true)
    try? wdFM.removeItem(atPath: wdStop)
    try? wdFM.removeItem(atPath: wdTmpDir + "/gemini-dispatch-queue.json")
    check(
        wdManual == .manualStop
            && wdZombie == .kick(pendingCount: 1, actionableCount: 1, stallSec: 0, pruneZombieGuard: true),
        "H92 DispatchQueueWatchdog 尊重人工 STOP 且能精确识别并自愈僵尸 guard STOP 锁"
    )
    // H93: 槽位满载进入 fullCapacity（不误报停滞），超 300s 触发零 UI 槽位对账
    let fullLedger = "{\"tasks\":[" + (1...4).map { "{\"conversation_id\":\"c_\($0)\",\"closed\":false,\"worktree\":\"/tmp/other_\($0)\"}" }.joined(separator: ",") + "]}"
    try? fullLedger.write(toFile: wdTmpDir + "/gemini-dispatched-tasks.json", atomically: true, encoding: .utf8)
    let wdFull1 = wd.evaluate(now: wdNow.addingTimeInterval(700), quotaPaused: false, bypassCheckInterval: true)
    let wdFull2 = wd.evaluate(now: wdNow.addingTimeInterval(1010), quotaPaused: false, bypassCheckInterval: true)
    check(
        wdFull1 == .fullCapacity(openCount: 4, maxOpen: 4, needsReconcile: false)
            && wdFull2 == .fullCapacity(openCount: 4, maxOpen: 4, needsReconcile: true),
        "H93 DispatchQueueWatchdog 满载槽位不误报停滞，超 300s 触发零 UI 槽位对账"
    )

    // H94: parseQuotaResetDate 精确提取中英文限额横幅解封时间
    let tzSH = TimeZone(secondsFromGMT: 8 * 3600)!
    var calSH = Calendar(identifier: .gregorian)
    calSH.timeZone = tzSH
    let refNow = calSH.date(from: DateComponents(timeZone: tzSH, year: 2026, month: 12, day: 25, hour: 13, minute: 20, second: 0))!
    let expected1634 = calSH.date(from: DateComponents(timeZone: tzSH, year: 2026, month: 12, day: 25, hour: 16, minute: 34, second: 0))!
    let rEn1 = parseQuotaResetDate(from: "Limit resets 25 December at 4:34 pm", now: refNow, timeZone: tzSH)
    let rEn2 = parseQuotaResetDate(from: "You've reached your usage limit. Tasks will be available again at 16:34.", now: refNow, timeZone: tzSH)
    let rZh1 = parseQuotaResetDate(from: "已达到用量上限，将于 12月25日 16:34 恢复", now: refNow, timeZone: tzSH)
    let rZh2 = parseQuotaResetDate(from: "限额将于 下午4:34 恢复", now: refNow, timeZone: tzSH)
    let rRel = parseQuotaResetDate(from: "Try again in 2 hours 30 minutes", now: refNow, timeZone: tzSH)
    let rNil = parseQuotaResetDate(from: "Something went wrong, please retry", now: refNow, timeZone: tzSH)
    check(
        rEn1 == expected1634
            && rEn2 == expected1634
            && rZh1 == expected1634
            && rZh2 == expected1634
            && rRel == refNow.addingTimeInterval(2.5 * 3600)
            && rNil == nil,
        "H94 parseQuotaResetDate 精确解析中英文限额横幅与相对冷却时间"
    )

    // H95: resolvePreferredAuthorizedMountTargetAX 对未注册子 worktree 自动收敛到最长已授权安全父目录，避免无效搜索与 -25202/needs_focus 卡死
    let authSetH95: Set<String> = [
        "/Users/lincoln.law",
        "/Volumes/ORICO",
        "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono"
    ]
    let mExact = resolvePreferredAuthorizedMountTargetAX(targetFolder: "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono", authorizedFolders: authSetH95)
    let mWorktree = resolvePreferredAuthorizedMountTargetAX(targetFolder: "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono/.codex-worktrees/pocketfun-parity-controller-wave", authorizedFolders: authSetH95)
    let mUnrelated = resolvePreferredAuthorizedMountTargetAX(targetFolder: "/Volumes/OtherDisk/SomeRepo", authorizedFolders: authSetH95)
    check(
        mExact == "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono"
            && mWorktree == "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono"
            && mUnrelated == "/Volumes/OtherDisk/SomeRepo",
        "H95 未注册子 worktree 自动收敛到已授权安全父目录，精确目录与未覆盖目录保持不变"
    )
    check(
        shouldTriggerPostQuotaAllowSweep(wasQuotaPaused: true, isQuotaPaused: false)
            && !shouldTriggerPostQuotaAllowSweep(wasQuotaPaused: false, isQuotaPaused: false)
            && !shouldTriggerPostQuotaAllowSweep(wasQuotaPaused: true, isQuotaPaused: true)
            && !shouldTriggerPostQuotaAllowSweep(wasQuotaPaused: false, isQuotaPaused: true),
        "H96 限额状态从暂停恢复为可用时精确触发一次待允许会话补扫"
    )

    // H97: KEEP_AWAKE 不被派发守卫临时 STOP 误释放 + 锁屏 AX 不可读时 Watchdog 静默清告警并在解锁后立即恢复 Kick
    let guardStopFile = wdTmpDir + "/STOP_GUARD"
    let guardQueueFile = wdTmpDir + "/guard-state-test.json"
    try? "paused_by=gemini-dispatch-guard\n".write(toFile: guardStopFile, atomically: true, encoding: .utf8)
    try? "{\"paused_by_guard\":true,\"manual_stop_preexisting\":false,\"tasks\":[{\"id\":\"g1\",\"expires_at\":1999999999}]}".write(toFile: guardQueueFile, atomically: true, encoding: .utf8)
    let guardStopIsManual = isManualUserStopFile(at: guardStopFile, guardQueueFilePath: guardQueueFile)
    try? "manual_user_pause\n".write(toFile: guardStopFile, atomically: true, encoding: .utf8)
    try? "{\"paused_by_guard\":false,\"manual_stop_preexisting\":false,\"tasks\":[]}".write(toFile: guardQueueFile, atomically: true, encoding: .utf8)
    let manualStopIsManual = isManualUserStopFile(at: guardStopFile, guardQueueFilePath: guardQueueFile)
    try? wdFM.removeItem(atPath: guardStopFile)
    try? wdFM.removeItem(atPath: guardQueueFile)
    try? wdFM.removeItem(atPath: wdTmpDir + "/gemini-dispatched-tasks.json")

    var simulatedLocked = true
    let wdLock = DispatchQueueWatchdog(
        enabled: true,
        checkIntervalSec: 1.0,
        kickCooldownSec: 60.0,
        healSec: 300.0,
        escalateSec: 600.0,
        escalateCooldownSec: 600.0,
        stateDir: wdTmpDir,
        stopFilePath: wdStop,
        ignoreQuotaMarkerFile: wdIgnoreQuota,
        queueBinPath: "/nonexistent/queue",
        guardBinPath: "/nonexistent/guard",
        trackerBinPath: "/nonexistent/tracker",
        repairCmd: "",
        realHome: wdTmpDir,
        screenLockGateProbe: { _ in simulatedLocked }
    )
    let staleAlertPath = wdTmpDir + "/dispatch-stall-alert.json"
    try? "{\"stall_sec\":612}".write(toFile: staleAlertPath, atomically: true, encoding: .utf8)
    let wdLocked1 = wdLock.evaluate(now: wdNow, quotaPaused: false, bypassCheckInterval: true)
    let wdLocked2 = wdLock.evaluate(now: wdNow.addingTimeInterval(700), quotaPaused: false, bypassCheckInterval: true)
    let alertClearedOnLock = !wdFM.fileExists(atPath: staleAlertPath)
    let stallNilWhileLocked = (wdLock.stallSince == nil)
    simulatedLocked = false
    let wdUnlockedKick = wdLock.evaluate(now: wdNow.addingTimeInterval(705), quotaPaused: false, bypassCheckInterval: true)
    check(
        !guardStopIsManual
            && manualStopIsManual
            && wdLocked1 == .screenLocked
            && wdLocked2 == .screenLocked
            && alertClearedOnLock
            && stallNilWhileLocked
            && wdUnlockedKick == .kick(pendingCount: 1, actionableCount: 1, stallSec: 0, pruneZombieGuard: false),
        "H97 派发守卫临时 STOP 不误释放 KEEP_AWAKE，且锁屏 AX 不可读时看门狗静默清告警、解锁后立即恢复 Kick"
    )

    let h98HitQuoted = matchAssistantReconnectCue("当前连接状态已同步。\n「重新上线」", isRemoteSynced: false)
    let h98HitPunct = matchAssistantReconnectCue("已记录状态。\n重新上线。", isRemoteSynced: false)
    let h98HitThird = matchAssistantReconnectCue("状态已同步\n重新上线\n详细日志如下\n请在完成后继续", isRemoteSynced: false)
    let h98Meta = matchAssistantReconnectCue("规则说明：如果我发如下示例：\n「重新上线」", isRemoteSynced: false)
    let h98Quota = matchAssistantReconnectCue("已达到用量上限，请稍后再试。\n「重新上线」", isRemoteSynced: false)
    check(
        (h98HitQuoted.reason?.hasPrefix("assistant:standalone-reconnect |") ?? false) && !h98HitQuoted.blockedByQuota
            && (h98HitPunct.reason?.hasPrefix("assistant:standalone-reconnect |") ?? false) && !h98HitPunct.blockedByQuota
            && (h98HitThird.reason?.hasPrefix("assistant:standalone-reconnect |") ?? false) && !h98HitThird.blockedByQuota
            && h98Meta.reason == nil && !h98Meta.blockedByQuota
            && h98Quota.reason == nil && h98Quota.blockedByQuota,
        "H98 助手回复末尾引号/标点及倒数第3行独立「重新上线」命中，同时严格遵守元讨论与配额拦截"
    )

    let authSetH99: Set<String> = [
        "/Users/lincoln.law",
        "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono"
    ]
    let dedupedH99 = deduplicateResolvedMountTargetsAX(
        folders: [
            "/Users/lincoln.law",
            "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono",
            "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono/.codex-worktrees/pocketfun-web-tapp-deploy"
        ],
        authorizedFolders: authSetH99
    )
    check(
        dedupedH99 == ["/Users/lincoln.law", "/Volumes/ORICO/Development/TryJoy.c/TryJoyMono"],
        "H99 deduplicateResolvedMountTargetsAX 将已授权父目录及其子 worktree 折叠去重为唯一挂载集合"
    )

    check(
        !canRetireMgmtRenameAX(oldTitle: "[管理] BitDance", newTitle: "[已完成][管理归档] BitDance (Gen 1)", hasExplicitConvId: false, allowRetireMgmt: true)
            && !canRetireMgmtRenameAX(oldTitle: "[管理] BitDance", newTitle: "[已完成][管理归档] BitDance (Gen 1)", hasExplicitConvId: true, allowRetireMgmt: false)
            && !canRetireMgmtRenameAX(oldTitle: "[管理] BitDance", newTitle: "[进行中][管理归档] BitDance", hasExplicitConvId: true, allowRetireMgmt: true)
            && !canRetireMgmtRenameAX(oldTitle: "[进行中][BitDance] 测试", newTitle: "[已完成][BitDance] 测试", hasExplicitConvId: true, allowRetireMgmt: true)
            && canRetireMgmtRenameAX(oldTitle: "[管理] BitDance", newTitle: "[已完成][管理归档] BitDance (Gen 1)", hasExplicitConvId: true, allowRetireMgmt: true),
        "H100 canRetireMgmtRenameAX 仅在显式 conv_id + --allow-retire-mgmt + 终态标题三条件齐备时允许归档老 [管理] 会话"
    )

    if failures.isEmpty {
        print("selftest-health: \(checks) checks PASSED")
        return true
    }
    for f in failures { print("selftest-health FAIL: \(f)") }
    print("selftest-health: \(failures.count)/\(checks) FAILED")
    return false
}

if CommandLine.arguments.contains("--selftest-health") {
    exit(runHealthAndMountSelfTest() ? 0 : 1)
}

func runModelSelectorSelfTest() -> Bool {
    var failures: [String] = []
    var checks = 0
    func check(_ cond: Bool, _ msg: String) {
        checks += 1
        if !cond { failures.append(msg) }
    }

    // M1..M5: CLI --model request parsing (case-insensitive + Chinese aliases)
    check(parseRequestedGeminiModelAX("neon") == .neon && parseRequestedGeminiModelAX("NEON") == .neon && parseRequestedGeminiModelAX(" Neon ") == .neon, "M1 Neon 模型参数大小写与空白容错解析")
    check(parseRequestedGeminiModelAX("carbon") == .carbon && parseRequestedGeminiModelAX("Carbon") == .carbon, "M2 Carbon 模型参数解析")
    check(parseRequestedGeminiModelAX("hydrogen") == .hydrogen && parseRequestedGeminiModelAX("HYDROGEN") == .hydrogen && parseRequestedGeminiModelAX("helium") == .helium && parseRequestedGeminiModelAX("Helium") == .helium, "M3 Hydrogen 与 Helium 模型参数解析")
    check(parseRequestedGeminiModelAX("auto") == .auto && parseRequestedGeminiModelAX("自动") == .auto && parseRequestedGeminiModelAX("自動") == .auto && parseRequestedGeminiModelAX("自动模式") == .auto && parseRequestedGeminiModelAX("Auto mode") == .auto, "M4 Auto / 自动 中英文别名解析")
    check(parseRequestedGeminiModelAX("") == nil && parseRequestedGeminiModelAX(nil) == nil && parseRequestedGeminiModelAX("gpt-4") == nil, "M5 非法或空模型参数严格拒绝")

    // M6..M10: Toolbar button identification & active model parsing ('%@, Choose model' / '%@，选择模型' / thinking tier '%1$@ %2$@')
    check(isModelSelectorToolbarButtonAX(role: "AXButton", ident: "tab_stop_model_selector", title: "", desc: "Carbon, Choose model"), "M6 tab_stop_model_selector 标识符命中工具栏模型按钮")
    check(isModelSelectorToolbarButtonAX(role: "AXButton", ident: "", title: "Neon，选择模型", desc: "") && !isModelSelectorToolbarButtonAX(role: "AXButton", ident: "sidebar.conversation.c_1", title: "Neon, Choose model", desc: ""), "M7 中英文 'Choose model' / '选择模型' 命中且严格排除侧边栏行")
    check(
        parseActiveModelFromSelectorLabelAX("Carbon, Choose model") == .carbon
            && parseActiveModelFromSelectorLabelAX("Neon, Choose model") == .neon
            && parseActiveModelFromSelectorLabelAX("Hydrogen, Choose model") == .hydrogen
            && parseActiveModelFromSelectorLabelAX("Auto, Choose model") == .auto,
        "M8 英文 '%@, Choose model' 当前模型提取"
    )
    check(
        parseActiveModelFromSelectorLabelAX("Carbon，选择模型") == .carbon
            && parseActiveModelFromSelectorLabelAX("Neon，选择模型") == .neon
            && parseActiveModelFromSelectorLabelAX("Hydrogen，选择模型") == .hydrogen
            && parseActiveModelFromSelectorLabelAX("自动，选择模型") == .auto
            && parseActiveModelFromSelectorLabelAX("自動，選擇模型") == .auto,
        "M9 中文 '%@，选择模型' 当前模型提取"
    )
    check(
        parseActiveModelFromSelectorLabelAX("Carbon High, Choose model") == .carbon
            && parseActiveModelFromSelectorLabelAX("Neon Thinking，选择模型") == .neon
            && parseActiveModelFromSelectorLabelAX("Carbon 深度思考，选择模型") == .carbon
            && parseActiveModelFromSelectorLabelAX("自动 高级，选择模型") == .auto,
        "M10 带思考等级 '%1$@ %2$@' 的工具栏模型标签提取"
    )

    // M11..M15: Standard List View (ServerModelRow / ModelPickerRowButtonStyle) & Quota Limit detection
    let listNeonOk = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "",
        desc: "",
        enabled: true,
        childTexts: ["10", "Ne", "Neon", "Fast everyday coding and execution"],
        targetModel: .neon
    )
    check(listNeonOk.kind == .listRow && listNeonOk.matchedModel == .neon && !listNeonOk.isQuotaLimited, "M11 标准列表行 ServerModelRow (含原子序数/符号徽章子节点) 精准匹配 Neon")

    let listCarbonQuotaEn = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Carbon",
        desc: "Usage limit reached",
        enabled: true,
        childTexts: ["Carbon", "Limit reached"],
        targetModel: .carbon
    )
    check(listCarbonQuotaEn.kind == .listRow && listCarbonQuotaEn.isQuotaLimited, "M12 标准列表行英文 'Limit reached' / 'Usage limit reached' 限额检出")

    let listNeonQuotaZh = classifyModelPopoverNodeAX(
        role: "AXGroup",
        ident: "",
        title: "",
        desc: "",
        enabled: true,
        childTexts: ["Neon", "已达到用量限额"],
        targetModel: .neon
    )
    check(listNeonQuotaZh.kind == .listRow && listNeonQuotaZh.isQuotaLimited && textIndicatesModelQuotaReachedAX("已达到上限"), "M13 标准列表行中文 '已达到用量限额' / '已达到上限' 限额检出")

    let listDisabledBtn = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Neon",
        desc: "Deep reasoning",
        enabled: false,
        childTexts: [],
        targetModel: .neon
    )
    check(listDisabledBtn.kind == .listRow && listDisabledBtn.isQuotaLimited, "M14 标准列表行 disabled 状态自动识别为限额不可用")

    let multiModelOuterGroup = classifyModelPopoverNodeAX(
        role: "AXGroup",
        ident: "",
        title: "",
        desc: "",
        enabled: true,
        childTexts: ["Auto", "Neon", "Carbon", "Hydrogen"],
        targetModel: .neon
    )
    check(multiModelOuterGroup.kind == .none, "M15 包含多模型的外层 VStack/AXGroup 容器严格拒绝误点")

    // M16..M20: Periodic Table View ('List view' / '列表视图', element tiles, 'Switch to %@' / 'Using %@' / Auto mode)
    let switchListEn = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "PERIODIC_TABLE_COMPACT_LIST_VIEW",
        title: "List view",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    let switchListZh = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "列表视图",
        desc: "",
        enabled: true,
        targetModel: .carbon
    )
    check(switchListEn.kind == .listViewSwitch && switchListZh.kind == .listViewSwitch, "M16 元素周期表 'List view' / '列表视图' 视图切换按钮识别")

    let tileNeonEn = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Neon, atomic number 10, Gemini model",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    let tileCarbonZh = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Carbon，原子序数 6，Gemini 模型",
        desc: "",
        enabled: true,
        targetModel: .carbon
    )
    let tileMismatch = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Hydrogen, atomic number 1, Gemini model",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    check(tileNeonEn.kind == .periodicTile && tileCarbonZh.kind == .periodicTile && tileMismatch.kind == .none, "M17 元素周期表圆牌中英文精准匹配且异模型严格排除")

    let actSwitchEn = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Switch to Neon",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    let actUseZh = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "使用“Carbon”",
        desc: "",
        enabled: true,
        targetModel: .carbon
    )
    check(actSwitchEn.kind == .switchAction && !actSwitchEn.isQuotaLimited && actUseZh.kind == .switchAction, "M18 周期表 'Switch to %@' / '使用“%@”' 切换动作识别")

    let actAlreadyUsingDisabled = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "正在使用“Neon”",
        desc: "",
        enabled: false,
        targetModel: .neon
    )
    check(actAlreadyUsingDisabled.kind == .alreadyActive && !actAlreadyUsingDisabled.isQuotaLimited, "M19 周期表 disabled 态 'Using %@' / '正在使用“%@”' 识别为已激活而非限额")

    let actAutoSwitch = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "切换到自动模式",
        desc: "",
        enabled: true,
        targetModel: .auto
    )
    let actAutoActive = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Auto mode active",
        desc: "",
        enabled: false,
        targetModel: .auto
    )
    check(actAutoSwitch.kind == .switchAction && actAutoActive.kind == .alreadyActive && !actAutoActive.isQuotaLimited, "M20 周期表 Auto 模式 '切换到自动模式' / 'Auto mode active' 识别")

    let listHeliumOk = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "",
        desc: "",
        enabled: true,
        childTexts: ["2", "He", "Helium", "Balanced performance"],
        targetModel: .helium
    )
    let tileHeliumEn = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Helium, atomic number 2, Gemini model",
        desc: "",
        enabled: true,
        targetModel: .helium
    )
    check(
        parseActiveModelFromSelectorLabelAX("Helium, Choose model") == .helium
            && listHeliumOk.kind == .listRow
            && listHeliumOk.matchedModel == .helium
            && tileHeliumEn.kind == .periodicTile,
        "M21 Gemini 1.159.4 Helium 工具栏标签、He 徽章列表行与周期表圆牌识别"
    )

    let ctaTryBullet = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Try the latest • Carbon",
        desc: "",
        enabled: true,
        targetModel: .carbon
    )
    let ctaTryComma = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Try the latest, Neon",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    check(
        ctaTryBullet.kind == .switchAction && ctaTryBullet.matchedModel == .carbon && !ctaTryBullet.isQuotaLimited
            && ctaTryComma.kind == .switchAction && ctaTryComma.matchedModel == .neon && !ctaTryComma.isQuotaLimited,
        "M22 PERIODIC_TABLE_CTA_TRY_LATEST ('Try the latest • Carbon' / 'Try the latest, Neon') 动作按钮识别"
    )

    check(
        isNextModelMenuItemTitleAX("Next model")
            && isNextModelMenuItemTitleAX("Next Model")
            && isNextModelMenuItemTitleAX("下一个模型")
            && isNextModelMenuItemTitleAX("下一個模型")
            && !isNextModelMenuItemTitleAX("Previous model")
            && !isNextModelMenuItemTitleAX("New chat"),
        "M23 AXMenuBar 'Edit -> Next model' 多语言菜单项识别"
    )

    let listSwitchWithHelp = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "List view",
        desc: "",
        help: "Switch back to standard model list",
        enabled: true,
        childTexts: ["List view", "Compact", "Switch back to standard model list", "Icon"],
        targetModel: .neon
    )
    let listSwitchZhHelp = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "",
        desc: "列表视图",
        help: "切换回标准模型列表",
        enabled: true,
        childTexts: ["列表视图", "标准视图", "切换回标准模型列表", "Button"],
        targetModel: .neon
    )
    check(
        listSwitchWithHelp.kind == .listViewSwitch && listSwitchZhHelp.kind == .listViewSwitch,
        "M24 超过 3 段文本且含 AXHelp 的 'List view' 切换按钮准确识别"
    )

    let ctaZhCnTry = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "体验最新版 • Neon",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    let ctaZhTwTry = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "試試最新模型 • Carbon",
        desc: "",
        enabled: true,
        targetModel: .carbon
    )
    let ctaZhTwSwitch = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "切換至「Neon」",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    let upsellTile = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Neon, atomic number 10, Gemini model, upgrade to unlock",
        desc: "",
        enabled: true,
        targetModel: .neon
    )
    let quotaGetMore = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "Switch to Neon",
        desc: "Get more usage",
        enabled: true,
        targetModel: .neon
    )
    let quotaZhTw = classifyModelPopoverNodeAX(
        role: "AXButton",
        ident: "",
        title: "切換至「Neon」",
        desc: "已達用量限制",
        enabled: true,
        targetModel: .neon
    )
    check(
        ctaZhCnTry.kind == .switchAction && ctaZhCnTry.matchedModel == .neon && !ctaZhCnTry.isQuotaLimited
            && ctaZhTwTry.kind == .switchAction && ctaZhTwTry.matchedModel == .carbon && !ctaZhTwTry.isQuotaLimited
            && ctaZhTwSwitch.kind == .switchAction && ctaZhTwSwitch.matchedModel == .neon && !ctaZhTwSwitch.isQuotaLimited
            && upsellTile.kind == .periodicTile && upsellTile.isQuotaLimited
            && quotaGetMore.kind == .switchAction && quotaGetMore.isQuotaLimited
            && quotaZhTw.kind == .switchAction && quotaZhTw.isQuotaLimited,
        "M25 简繁 Periodic Table CTA 与限额/解锁提示识别"
    )
    check(
        classifyMissingModelOutcomeAX(targetModel: .carbon, hasTargetHit: false, isQuotaLimited: true, observedModels: [.carbon, .neon]) == "model_quota_exhausted"
            && classifyMissingModelOutcomeAX(targetModel: .neon, hasTargetHit: true, isQuotaLimited: false, observedModels: [.neon]) == "ok"
            && classifyMissingModelOutcomeAX(targetModel: .helium, hasTargetHit: false, isQuotaLimited: false, observedModels: [.neon, .carbon]) == "model_not_found"
            && classifyMissingModelOutcomeAX(targetModel: .helium, hasTargetHit: false, isQuotaLimited: false, observedModels: []) == "ax_failed",
        "M26 显式模型限额(model_quota_exhausted)、缺失(model_not_found)与空弹窗(ax_failed)严格区分且不静默降级"
    )

    check(
        parseNoFocusStealPolicyAX(args: [], envVal: nil) == true
            && parseNoFocusStealPolicyAX(args: ["--allow-focus-steal"], envVal: nil) == false
            && parseNoFocusStealPolicyAX(args: ["--no-focus-steal"], envVal: "0") == true
            && parseNoFocusStealPolicyAX(args: [], envVal: "0") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "false") == false
            && parseNoFocusStealPolicyAX(args: [], envVal: "1") == true
            && shouldAllowFocusElevationAX(noFocusSteal: true, requestedActivate: true) == false
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: true) == true
            && shouldAllowFocusElevationAX(noFocusSteal: false, requestedActivate: false) == false,
        "H84 默认 --no-focus-steal 策略与 --allow-focus-steal / 环境变量覆盖及 focus elevation 硬门禁判定精确"
    )
    check(
        isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Rename this chat", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What’s next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "What's next?", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextArea", ident: "", desc: "", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "接下来做什么？", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: "", desc: "Describe a task", placeholder: "")
            && !isRenameTextFieldCandidateAX(role: "AXTextField", ident: composerInputId, desc: "Rename this chat", placeholder: ""),
        "H85 重命名候选框严格拒绝 AXTextArea 与 What’s next 等对话输入框文案，绝不误写入聊天框"
    )
    check(
        parseKeepAwakeMode("off") == .off
            && parseKeepAwakeMode("0") == .off
            && parseKeepAwakeMode(nil) == .off
            && parseKeepAwakeMode("system") == .system
            && parseKeepAwakeMode("idle") == .system
            && parseKeepAwakeMode("display") == .display
            && parseKeepAwakeMode("on") == .display
            && parseKeepAwakeMode("1") == .display
            && !shouldHoldKeepAwakeAssertion(mode: .off, acOnly: false, onACPower: true, isStopped: false)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: true)
            && !shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: false, onACPower: false, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .system, acOnly: true, onACPower: true, isStopped: false)
            && shouldHoldKeepAwakeAssertion(mode: .display, acOnly: true, onACPower: true, isStopped: false),
        "H86 KEEP_AWAKE_MODE 解析与 AC/STOP 防休眠断言条件判定精确"
    )
    check(
        preferredSidebarIdForChat(uuid: "c_3c066c9958776141", robinId: "c_33aa0c83442a2948") == "sidebar.conversation.c_3c066c9958776141"
            && preferredSidebarIdForChat(uuid: "uuid-any-1", robinId: "c_1234567890abcdef") == "sidebar.conversation.c_1234567890abcdef",
        "E48 preferredSidebarIdForChat 优先使用 Gemini 1.159 真实 c_* 会话 UUID 并兼容旧 uuid-*"
    )

    if failures.isEmpty {
        print("selftest-model: \(checks) checks PASSED")
        return true
    }
    for f in failures { print("selftest-model FAIL: \(f)") }
    print("selftest-model: \(failures.count)/\(checks) FAILED")
    return false
}

if CommandLine.arguments.contains("--selftest-model") {
    exit(runModelSelectorSelfTest() ? 0 : 1)
}

func runFolderDialogSelfTest() -> Bool {
    var passed = 0
    var failed = 0
    func expect(_ cond: Bool, _ msg: String) {
        if cond {
            passed += 1
        } else {
            failed += 1
            fputs("FAIL: \(msg)\n", stderr)
        }
    }

    // 1. 1.159.4 normal folder access dialog (EN & ZH_CN, U+2019 curly apostrophe)
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Allow Gemini to access files in my-repo?",
            body: "Gemini will be able to read and work on tasks with this folder.",
            buttons: ["Don’t allow", "Allow"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "EN normal folder dialog with U+2019 Don’t allow"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "要允许 Gemini 访问“my-repo”中的文件吗？",
            body: "Gemini 将能够读取此文件夹并处理与此文件夹相关的任务。",
            buttons: ["不允许", "允许"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "ZH normal folder dialog"
    )

    // 2. Important system folder warning (~)
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Allow Gemini to access files in an important System folder?",
            body: "This folder is important to macOS.",
            buttons: ["Don't allow", "Allow"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "EN system folder warning"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "要允许 Gemini 访问重要系统文件夹中的文件吗？",
            body: "此文件夹对 macOS 很重要。",
            buttons: ["不允许", "允许"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "ZH system folder warning"
    )

    // 3. Public cloud drive warning
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "",
            body: "This folder may be connected to a public cloud drive.",
            buttons: ["Cancel", "Allow"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "EN cloud drive warning"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "",
            body: "此文件夹可能会关联到公有云端硬盘。",
            buttons: ["取消", "允许"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "ZH cloud drive warning"
    )

    // 4. Full-file-system access disclaimer -> Continue / 继续
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Let Gemini use all files and folders on this Mac?",
            body: "You can manage access in Settings.",
            buttons: ["Cancel", "Continue"],
            buttonHelps: ["", "Allow Gemini to use all files and folders on this Mac"]
        ) == .click(buttonIndex: 1, reason: "folder_context_confirm:continue"),
        "EN full disk access disclaimer -> Continue"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "要允许 Gemini 使用此 Mac 上的所有文件和文件夹吗？",
            body: "您可以随时在设置中管理权限。",
            buttons: ["取消", "继续"]
        ) == .click(buttonIndex: 1, reason: "folder_context_confirm:继续"),
        "ZH full disk access disclaimer -> 继续"
    )

    // 5. PERMISSION_MODAL_FILES_AND_FOLDERS_TITLE
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Allow access to folders",
            body: "Let Gemini access folders to complete tasks.",
            buttons: ["Not now", "Turn on"]
        ) == .click(buttonIndex: 1, reason: "folder_context_confirm:turn on"),
        "EN permission modal -> Turn on"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "允许访问文件夹",
            body: "允许 Gemini 访问文件夹以完成任务。",
            buttons: ["以后再说", "开启"]
        ) == .click(buttonIndex: 1, reason: "folder_context_confirm:开启"),
        "ZH permission modal -> 开启"
    )

    // 6. FOLDER_DROP_SWITCH_TO_TASK: never click Start new Task / 开始新任务
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Allow Gemini to access files in this folder?",
            body: "Add folder to this chat or start a new task.",
            buttons: ["Start new Task", "Add folder"]
        ) == .click(buttonIndex: 1, reason: "folder_context_confirm:add folder"),
        "EN folder drop picks Add folder, never Start new Task"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Allow Gemini to access files in this folder?",
            body: "Start a new task with this folder.",
            buttons: ["开始新任务", "添加文件夹"]
        ) == .click(buttonIndex: 1, reason: "folder_context_confirm:添加文件夹"),
        "ZH folder drop picks 添加文件夹, never 开始新任务"
    )

    // 7. In-thread confirmation buttons: Allow for thread / ⌘↩ / 在此会话中允许
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Allow access to repo?",
            body: "Allow Gemini to see and control files.",
            buttons: ["Don’t allow", "Allow for thread"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "In-thread Allow for thread"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Allow access to repo?",
            body: "Allow Gemini to see and control files.",
            buttons: ["Don’t allow", "Allow for this thread ⌘↩"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "In-thread Allow for this thread ⌘↩"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "要授予对“repo”的访问权限吗？",
            body: "要允许 Gemini 为完成任务而查看和控制此文件夹中的文件吗？",
            buttons: ["不允许", "在此会话中允许"]
        ) == .click(buttonIndex: 1, reason: "dialog_allow"),
        "ZH in-thread 在此会话中允许"
    )

    // 8. Onboarding bubble safe dismiss
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Try connecting a folder",
            body: "Work with your local files.",
            buttons: ["Not now", "Add folder"]
        ) == .dismiss(buttonIndex: 0, reason: "onboarding_connect_folder"),
        "Onboarding bubble dismiss"
    )

    // 9. System TCC dialog mentioning Gemini + folder
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "“Gemini” would like to access files in your Documents folder.",
            body: "This app needs access to perform tasks.",
            buttons: ["Don’t Allow", "OK"],
            isSystemTCC: true
        ) == .click(buttonIndex: 1, reason: "tcc_ok:ok"),
        "TCC Gemini Documents OK"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "“SomeOtherApp” would like to access files in your Documents folder.",
            body: "Other app request.",
            buttons: ["Don’t Allow", "Allow"],
            isSystemTCC: true
        ) == .ignore(reason: "not_folder_permission_dialog"),
        "TCC non-Gemini ignored"
    )

    // 10. Context gate: generic Continue / Turn on / Add folder without folder semantics MUST be ignored
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Update available",
            body: "Restart to install the latest version.",
            buttons: ["Cancel", "Continue"]
        ) == .ignore(reason: "not_folder_permission_dialog"),
        "Context gate blocks generic Continue"
    )
    expect(
        evaluateFolderOrPermissionDialogAX(
            title: "Enable telemetry?",
            body: "Help improve diagnostics.",
            buttons: ["Not now", "Turn on"]
        ) == .ignore(reason: "not_folder_permission_dialog"),
        "Context gate blocks generic Turn on"
    )

    // 11. Negative blacklist veto on destructive dialogs
    let destructiveCases: [(String, String, [String])] = [
        ("删除此对话？", "此操作无法撤销。", ["取消", "删除"]),
        ("Delete this chat?", "This cannot be undone.", ["Cancel", "Delete"]),
        ("Remove connected folder?", "Gemini will no longer access files in this folder.", ["Cancel", "Remove"]),
        ("Disconnect folder?", "Remove access to this folder.", ["Cancel", "Continue"]),
        ("Quit Gemini?", "Unsaved work may be lost.", ["Cancel", "Quit"]),
        ("Reset settings?", "All preferences will be cleared.", ["Cancel", "Reset"]),
        ("Sign out?", "You will be logged out.", ["Cancel", "Continue"]),
        ("清除历史记录？", "清除后无法恢复。", ["取消", "继续"]),
        ("要允许 Gemini 访问并删除旧文件吗？", "包含危险操作。", ["不允许", "允许"]),
    ]
    for (t, b, btns) in destructiveCases {
        let dec = evaluateFolderOrPermissionDialogAX(title: t, body: b, buttons: btns)
        if case .ignore(let r) = dec, r.hasPrefix("blacklist_veto:") {
            passed += 1
        } else {
            failed += 1
            fputs("FAIL: destructive veto failed for '\(t)' -> \(dec)\n", stderr)
        }
    }

    print("selftest-folder-dialog: passed=\(passed) failed=\(failed)")
    return failed == 0
}

if CommandLine.arguments.contains("--selftest-folder-dialog") {
    exit(runFolderDialogSelfTest() ? 0 : 1)
}

func emitJSONAndExit(_ obj: [String: Any], code: Int32 = 0) -> Never {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"ok\":false,\"error\":\"json_encode_failed\"}")
    }
    fflush(stdout)
    exit(code)
}

func handleMountQueryCLI() {
    let cliArgs = Array(CommandLine.arguments.dropFirst())
    guard let first = cliArgs.first else { return }
    if first == "--window-ids" || first == "window-ids" {
        let wins = listGeminiAndPanelCGWindows()
        emitJSONAndExit([
            "ok": true,
            "count": wins.count,
            "windows": wins,
        ])
    }
    if first == "--authorized-folders" || first == "authorized-folders" {
        let alias = resolveActiveUserAlias()
        let folders = readAuthorizedConnectedFolders(activeUserAlias: alias)
        emitJSONAndExit([
            "ok": true,
            "active_user_alias": alias ?? "",
            "plist_path": geminiPreferencesPlistPath(),
            "authorized_folders": folders,
        ])
    }
    if first == "--resolve-mount" || first == "resolve-mount" {
        guard cliArgs.count >= 2 else {
            emitJSONAndExit(["ok": false, "error": "missing directory argument"], code: 2)
        }
        let targetRaw = cliArgs[1]
        let targetCanon = canonicalizeMountPath(targetRaw)
        let alias = resolveActiveUserAlias()
        let folders = readAuthorizedConnectedFolders(activeUserAlias: alias)
        let mountDir = findBestAuthorizedMount(targetPath: targetCanon, authorizedRoots: folders)
        emitJSONAndExit([
            "ok": true,
            "target": targetCanon,
            "active_user_alias": alias ?? "",
            "mounted": mountDir != nil,
            "mount_dir": mountDir ?? "",
            "authorized_folders": folders,
        ])
    }
}
handleMountQueryCLI()
func handleAutoToggleCLI() {
    let args = Array(CommandLine.arguments.dropFirst())
    enum AutoAction { case pause, resume, toggle, status }
    let action: AutoAction?
    if args.contains("--pause-auto") || (args.count >= 2 && args[0] == "auto" && args[1] == "off") {
        action = .pause
    } else if args.contains("--resume-auto") || (args.count >= 2 && args[0] == "auto" && args[1] == "on") {
        action = .resume
    } else if args.contains("--toggle-auto") || (args.count >= 2 && args[0] == "auto" && args[1] == "toggle") {
        action = .toggle
    } else if args.contains("--auto-status") || (args.count >= 2 && args[0] == "auto" && args[1] == "status") {
        action = .status
    } else {
        action = nil
    }
    guard let act = action else { return }

    let fm = FileManager.default
    func doPause() {
        let stamp = ISO8601DateFormatter().string(from: Date()) + "\n"
        do {
            try stamp.write(toFile: autoStopPath, atomically: true, encoding: .utf8)
        } catch {
            if !fm.createFile(atPath: autoStopPath, contents: stamp.data(using: .utf8), attributes: nil) {
                fputs("[Auto] 无法写入 \(autoStopPath): \(error.localizedDescription)\n", stderr)
                exit(1)
            }
        }
        print("[Auto] 自动续命已暂停 (~/.gemini-allow.NOAUTO)")
    }
    func doResume() {
        if fm.fileExists(atPath: autoStopPath) {
            do {
                try fm.removeItem(atPath: autoStopPath)
            } catch {
                fputs("[Auto] 无法删除 \(autoStopPath): \(error.localizedDescription)\n", stderr)
                exit(1)
            }
        }
        if autoTagContinueEnabled {
            print("[Auto] 自动续命已开启")
        } else {
            print("[Auto] 自动续命已开启（注意：~/.gemini-allow.conf 中 AUTO_TAG_CONTINUE_ENABLED=0，需改为 1 并重启服务后生效）")
        }
    }

    switch act {
    case .pause:
        doPause()
    case .resume:
        doResume()
    case .toggle:
        if fm.fileExists(atPath: autoStopPath) {
            doResume()
        } else {
            doPause()
        }
    case .status:
        if !autoTagContinueEnabled {
            print("DISABLED (conf: AUTO_TAG_CONTINUE_ENABLED=0)")
        } else if fm.fileExists(atPath: autoStopPath) {
            print("PAUSED (file: ~/.gemini-allow.NOAUTO)")
        } else {
            print("ON")
        }
    }
    exit(0)
}

func handleRelayToggleCLI() {
    let args = Array(CommandLine.arguments.dropFirst())
    enum RelayAction { case pause, resume, toggle, status }
    let action: RelayAction?
    if args.contains("--pause-relay") || (args.count >= 2 && args[0] == "relay" && args[1] == "off") {
        action = .pause
    } else if args.contains("--resume-relay") || (args.count >= 2 && args[0] == "relay" && args[1] == "on") {
        action = .resume
    } else if args.contains("--toggle-relay") || (args.count >= 2 && args[0] == "relay" && args[1] == "toggle") {
        action = .toggle
    } else if args.contains("--relay-status") || (args.count >= 2 && args[0] == "relay" && args[1] == "status") {
        action = .status
    } else {
        action = nil
    }
    guard let act = action else { return }

    let fm = FileManager.default
    func doPause() {
        let stamp = ISO8601DateFormatter().string(from: Date()) + "\n"
        do {
            try stamp.write(toFile: relayStopPath, atomically: true, encoding: .utf8)
        } catch {
            if !fm.createFile(atPath: relayStopPath, contents: stamp.data(using: .utf8), attributes: nil) {
                fputs("[Relay] 无法写入 \(relayStopPath): \(error.localizedDescription)\n", stderr)
                exit(1)
            }
        }
        print("[Relay] Relay 自动接力已暂停 (~/.gemini-allow.NORELAY)")
    }
    func doResume() {
        for p in [relayStopPath, endlessRelayPausePath, autoStopPath] where fm.fileExists(atPath: p) {
            do {
                try fm.removeItem(atPath: p)
            } catch {
                fputs("[Relay] 无法删除 \(p): \(error.localizedDescription)\n", stderr)
                exit(1)
            }
        }
        if autoTagContinueEnabled {
            print("[Relay] Relay 自动接力已开启")
        } else {
            print("[Relay] Relay 自动接力已开启（注意：~/.gemini-allow.conf 中 AUTO_TAG_CONTINUE_ENABLED=0，需改为 1 并重启服务后生效）")
        }
    }

    switch act {
    case .pause:
        doPause()
    case .resume:
        doResume()
    case .toggle:
        if isRelayFilePaused(fm: fm) {
            doResume()
        } else {
            doPause()
        }
    case .status:
        if !autoTagContinueEnabled {
            print("DISABLED (conf: AUTO_TAG_CONTINUE_ENABLED=0)")
        } else {
            var reasons: [String] = []
            if fm.fileExists(atPath: relayStopPath) { reasons.append("~/.gemini-allow.NORELAY") }
            if fm.fileExists(atPath: endlessRelayPausePath) { reasons.append("~/tasks/endless_relay/PAUSE") }
            if fm.fileExists(atPath: autoStopPath) { reasons.append("~/.gemini-allow.NOAUTO") }
            if !reasons.isEmpty {
                print("PAUSED (file: \(reasons.joined(separator: ", ")))")
            } else {
                print("ON")
            }
        }
    }
    exit(0)
}
handleRelayToggleCLI()
handleAutoToggleCLI()
handleQuotaToggleCLI()

func handleRestartGeminiCLI() {
    let cliArgs = CommandLine.arguments
    let wantsRestart = cliArgs.contains("--restart-gemini") || cliArgs.dropFirst().first == "restart-gemini"
    guard wantsRestart else { return }
    rotateLogIfNeeded()
    let ok = restartGeminiApplication(reason: "cli")
    print(ok ? "Gemini.app restarted" : "Failed to restart Gemini.app")
    exit(ok ? 0 : 1)
}
handleRestartGeminiCLI()

let isResidentDaemonMode = !hasNativeAXSubcommand && !probe && (probeChatId == nil)
if isResidentDaemonMode {
    let envDaemonLock = (ProcessInfo.processInfo.environment["GEMINI_ALLOW_DAEMON_LOCK_PATH"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let resolvedDaemonLockPath = envDaemonLock.isEmpty ? daemonLockPath : envDaemonLock
    guard let acquiredFD = tryAcquireDaemonSingleInstanceLock(at: resolvedDaemonLockPath) else {
        print("[gemini-allow] resident daemon already running (lock held at \(resolvedDaemonLockPath)); exiting.")
        fflush(stdout)
        exit(0)
    }
    daemonLockFD = acquiredFD
}

rotateLogIfNeeded()

// macOS 启动/登录瞬间 TCC 可能尚未就绪，AXIsProcessTrusted() 一旦在同进程返回 false 会被缓存。
// 因此首次遇到 false 时不弹窗、等待 15s 后重启进程重检；二次仍 false 才弹一次系统授权提示。
if !AXIsProcessTrusted() {
    if hasNativeAXSubcommand {
        emitJSONAndExit(["ok": false, "code": "accessibility_not_trusted", "error": "accessibility_not_trusted"], code: 1)
    }
    if probe || probeChatId != nil {
        _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
        log("WAIT 辅助功能未授权，无法执行 --probe；请在系统设置 > 隐私与安全性 > 辅助功能中勾选")
        exit(1)
    }

    let fm = FileManager.default
    if fm.fileExists(atPath: waitMarkerPath) {
        if !fm.fileExists(atPath: promptMarkerPath) {
            _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
            fm.createFile(atPath: promptMarkerPath, contents: nil)
        }
        log("WAIT 辅助功能授权：系统设置 > 隐私与安全性 > 辅助功能，勾选 gemini-allow（将于 30s 后重启重检）")
        restartSelf(after: 30)
    } else {
        fm.createFile(atPath: waitMarkerPath, contents: nil)
        log("WAIT 辅助功能授权尚未就绪（可能是开机 TCC 初始化竞态，将于 15s 后重启进程重检）")
        restartSelf(after: 15)
    }
} else {
    try? FileManager.default.removeItem(atPath: waitMarkerPath)
    try? FileManager.default.removeItem(atPath: promptMarkerPath)
}

var pendingIdleWatchConvIds: Set<String> = []
var inspectedIdleConv: [String: Date] = [:]
var inspectedReconnectWatermark: [String: String] = [:]
var inspectedFlagWatermark: [String: String] = [:]
var inspectedWatchWatermark: [String: String] = [:]
var unloadedRetryCount: [String: Int] = [:]
let idleInspectCooldownSec: TimeInterval = 600
var lastWorkerWindowSpawnAttempt: Date = .distantPast

func hasSettingsSearchFieldAX(_ win: AXUIElement) -> Bool {
    return axFindFirst(win, maxDepth: 8, maxNodes: 80, skipLargeMessageScroll: true, skipSidebarOutline: true, pred: { el, role, elId in
        if elId == settingsSearchFieldId { return true }
        if role == "AXTextField" || role == "AXTextArea" {
            return isSettingsSearchElement(elId, desc: str(el, "AXDescription"), ph: str(el, "AXPlaceholderValue"))
        }
        return false
    }) != nil
}

func isDispatchQueueBusy() -> Bool {
    let files = (try? FileManager.default.contentsOfDirectory(atPath: dispatchQueueRunningDir))?.filter { $0.hasSuffix(".json") } ?? []
    return !files.isEmpty
}

func shouldYieldToDispatchOrStop() -> Bool {
    return FileManager.default.fileExists(atPath: stopPath) || isDispatchQueueBusy()
}

func writePausedAck() {
    let dir = (pausedAckPath as NSString).deletingLastPathComponent
    try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
    let payload = String(format: "%.6f\n", Date().timeIntervalSince1970)
    try? payload.write(toFile: pausedAckPath, atomically: true, encoding: .utf8)
}

func clearPausedAck() {
    try? FileManager.default.removeItem(atPath: pausedAckPath)
}

@discardableResult
func tryOpenDedicatedWorkerWindow(axApp: AXUIElement, pid: Int32) -> Bool {
    guard let menuBarVal = attr(axApp, "AXMenuBar") else { return false }
    let menuBar = menuBarVal as! AXUIElement
    guard let barItems = attr(menuBar, "AXChildren") as? [AXUIElement] else { return false }
    let fileTitles: Set<String> = ["File", "文件"]
    let newWinTitles: Set<String> = ["New Window", "新建窗口"]
    for barItem in barItems {
        let (t, d) = copyTitleAndDesc(barItem)
        let name = t.isEmpty ? d : t
        guard fileTitles.contains(name) else { continue }
        guard let menus = attr(barItem, "AXChildren") as? [AXUIElement] else { continue }
        for menu in menus {
            guard let items = attr(menu, "AXChildren") as? [AXUIElement] else { continue }
            for item in items {
                let (it, idesc) = copyTitleAndDesc(item)
                let iname = (it.isEmpty ? idesc : it).trimmingCharacters(in: .whitespacesAndNewlines)
                if newWinTitles.contains(iname) && isElementEnabled(item) {
                    let err = AXUIElementPerformAction(item, "AXPress" as CFString)
                    if err == .success {
                        Thread.sleep(forTimeInterval: 0.35)
                        let afterCount = ((attr(axApp, "AXWindows") as? [AXUIElement]) ?? []).filter {
                            isRealGeminiChatWindow($0)
                        }.count
                        log("WORKER_WIN 静默创建后台专用副窗口 pid=\(pid) -> \(afterCount >= 2 ? "ok" : "pending")")
                        return afterCount >= 2
                    }
                }
            }
        }
    }
    return false
}

func isRealGeminiChatWindow(_ win: AXUIElement) -> Bool {
    let title = str(win, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    if isSettingsWindowTitle(title) || title == "Open" || title == "打开" {
        return false
    }
    if (attr(win, "AXMinimized") as? Bool) == true {
        return false
    }
    let subrole = str(win, "AXSubrole")
    if subrole == "AXDialog" || subrole == "AXSystemDialog" || subrole == "AXFloatingWindow" {
        return false
    }
    if let frame = copyFrame(win), (frame.width < 320 || frame.height < 240) {
        return false
    }
    guard let kids = attr(win, "AXChildren") as? [AXUIElement], !kids.isEmpty else {
        return false
    }
    if hasSettingsSearchFieldAX(win) {
        return false
    }
    if !title.isEmpty && !isGeminiChatWindowTitlePrefix(title) {
        let hasChatUI = axFindFirst(win, maxDepth: 10, maxNodes: 150, skipLargeMessageScroll: true, skipSidebarOutline: false, pred: { _, _, elId in
            return elId == composerInputId
                || elId == sendButtonId
                || elId == stopButtonId
                || elId == "chat-input-mode-assign"
                || elId.hasPrefix("sidebar.conversation.")
        }) != nil
        if !hasChatUI {
            return false
        }
    }
    return true
}

func hasUserDraft(_ scan: WindowScan) -> Bool {
    guard let inputEl = scan.composerInput, isAttributeSettable(inputEl, "AXValue") else { return false }
    let curVal = str(inputEl, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
    let ph = str(inputEl, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
    return !curVal.isEmpty && curVal != ph
}

func dumpBottomRows(in window: AXUIElement, maxRows: Int = 3) {
    func findScrollGroup(_ el: AXUIElement, _ depth: Int) -> AXUIElement? {
        if depth > 8 { return nil }
        let role = str(el, "AXRole")
        if role == "AXScrollArea", let rect = copyFrame(el), rect.width > 400, rect.height > 200 {
            if let kids = attr(el, "AXChildren") as? [AXUIElement] {
                for c in kids where str(c, "AXRole") == "AXGroup" { return c }
            }
            return nil
        }
        guard let kids = attr(el, "AXChildren") as? [AXUIElement] else { return nil }
        for k in kids.prefix(20) {
            if let hit = findScrollGroup(k, depth + 1) { return hit }
        }
        return nil
    }
    guard let rg = findScrollGroup(window, 0), let kids = attr(rg, "AXChildren") as? [AXUIElement] else {
        print("  [dumpBottomRows] message row group not found")
        return
    }
    print("  [dumpBottomRows] totalChildren=\(kids.count)")
    var dumped = 0
    var invalidStreak = 0
    for idx in stride(from: kids.count - 1, through: 0, by: -1) {
        if dumped >= maxRows || invalidStreak >= 6 { break }
        let row = kids[idx]
        let (rRole, _, rErr) = copyRoleAndId(row)
        if rErr == .invalidUIElement {
            invalidStreak += 1
            print("  row[\(idx)] <invalidUIElement>")
            continue
        }
        if rErr != .success || rRole == "AXColumn" || rRole == "AXScrollBar" || rRole.isEmpty { continue }
        invalidStreak = 0

        var lines: [String] = []
        var nodes = 0
        func walk(_ el: AXUIElement, _ d: Int) {
            if d > 25 || nodes >= 350 { return }
            nodes += 1
            let (role, ident, err) = copyRoleAndId(el)
            if err != .success || role == "AXScrollBar" || role == "AXColumn" || (d > 0 && role == "AXApplication") { return }
            let (t, desc) = copyTitleAndDesc(el)
            if role == "AXTextArea" || role == "AXStaticText" || role == "AXHeading" {
                let txt = copyStaticText(el)
                let body = txt.isEmpty ? (desc.isEmpty ? t : desc) : txt
                if !body.isEmpty {
                    lines.append("    \(role)(id=\(ident),len=\(body.count)): \(String(body.prefix(2500)))")
                }
                return
            }
            if role == "AXButton" {
                if !desc.isEmpty && desc.count >= 12 {
                    lines.append("    AXButton(id=\(ident),len=\(desc.count)): \(String(desc.prefix(2500)))")
                } else if !ident.isEmpty || !t.isEmpty || !desc.isEmpty {
                    lines.append("    BTN(id=\(ident),title=\(t),desc=\(desc))")
                }
                return
            }
            if !desc.isEmpty && desc.count >= 12 {
                lines.append("    \(role)(id=\(ident),descLen=\(desc.count)): \(String(desc.prefix(600)))")
            }
            guard let ck = attr(el, "AXChildren") as? [AXUIElement] else { return }
            for k in ck.prefix(80) { walk(k, d + 1) }
        }
        walk(row, 0)
        let rf = copyFrame(row).map { "(\(Int($0.origin.x)),\(Int($0.origin.y)),\(Int($0.width)),\(Int($0.height)))" } ?? "nil"
        if !lines.isEmpty {
            dumped += 1
            print("  --- row[\(idx)] frame=\(rf) ---")
            for l in lines { print(l) }
        } else {
            print("  (spacer/empty row[\(idx)] frame=\(rf))")
        }
    }
}

func formatScanSummary(_ w: AXUIElement, _ scan: WindowScan) -> String {
    let wt = str(w, "AXTitle").replacingOccurrences(of: "\n", with: " ")
    let lu = scan.latestUserText.replacingOccurrences(of: "\n", with: " ")
    return "📊 title=[\(wt.prefix(50))] visited=\(scan.visited) visibleRows=\(scan.usedVisibleRows) timedOut=\(scan.timedOut) isStreaming=\(scan.isStreaming) remoteSync=\(scan.isRemoteSynced) scrollBtn=\(scan.scrollToBottomButton != nil) rowsChecked=\(scan.rowsChecked) textRowsChecked=\(scan.textRowsChecked) invalidRows=\(scan.invalidRowsHit) error=\(scan.errorReason ?? "none") deny=\(scan.hasDenyError) input=\(scan.composerInput != nil) send=\(scan.sendButton != nil) retry=\(scan.retryButton != nil) latestUser=[\(lu.prefix(40))] sample=[\(scan.latestTextSample)]"
}

let metaObserver = ChatStoreMetaObserver()
let diagTailer = DiagnosticLogTailer()

func pruneStaleState(now: Date = Date()) {
    let maxAge: TimeInterval = 86400
    lastPress = lastPress.filter { now.timeIntervalSince($0.value) <= maxAge }
    sessionAttempts = sessionAttempts.filter { now.timeIntervalSince($0.value.lastTime) <= maxAge }
    continueAttempts = continueAttempts.filter { now.timeIntervalSince($0.value.lastTime) <= maxAge }
    limitStalled = limitStalled.filter { now.timeIntervalSince($0.value) <= maxAge }
    lastDraftSkipLog = lastDraftSkipLog.filter { now.timeIntervalSince($0.value) <= maxAge }
    lastFailDiagLog = lastFailDiagLog.filter { now.timeIntervalSince($0.value) <= maxAge }
    autoTagIdleSince = autoTagIdleSince.filter { now.timeIntervalSince($0.value) <= maxAge }
    autoTagInspectedConv = autoTagInspectedConv.filter { now.timeIntervalSince($0.value) <= maxAge }
    reconnectAttempts = reconnectAttempts.filter { now.timeIntervalSince($0.value) <= maxAge }
    lastSidebarScrollForReconnectAt = lastSidebarScrollForReconnectAt.filter { now.timeIntervalSince($0.value) <= maxAge }
    lastDeepLinkReconnectAt = lastDeepLinkReconnectAt.filter { now.timeIntervalSince($0.value) <= maxAge }
    deepLinkReconnectAttempts = deepLinkReconnectAttempts.filter { lastDeepLinkReconnectAt[$0.key] != nil }
    lastSqlActivityAtBySid = lastSqlActivityAtBySid.filter { now.timeIntervalSince($0.value) <= maxAge }
    lastZombieStopClearAt = lastZombieStopClearAt.filter { now.timeIntervalSince($0.value) <= maxAge }
    assistantReconnectAttempts = assistantReconnectAttempts.filter { now.timeIntervalSince($0.value.lastTime) <= maxAge }
    lastRemoteReconnectInspect = lastRemoteReconnectInspect.filter { now.timeIntervalSince($0.value) <= maxAge }
    lastReconnectDiagLog = lastReconnectDiagLog.filter { now.timeIntervalSince($0.value) <= maxAge }
    lastRestartCooldownLog = lastRestartCooldownLog.filter { now.timeIntervalSince($0.value) <= maxAge }
    inspectedIdleConv = inspectedIdleConv.filter { now.timeIntervalSince($0.value) <= maxAge }
    let expiredPending = pendingRemoteReconnectSince.filter { now.timeIntervalSince($0.value) > maxAge }.keys
    for k in expiredPending {
        pendingRemoteReconnectSince.removeValue(forKey: k)
        pendingRemoteReconnectConvIds.remove(k)
    }
    let expiredAssistPending = pendingAssistantReconnectSince.filter { now.timeIntervalSince($0.value) > maxAge }.keys
    for k in expiredAssistPending {
        pendingAssistantReconnectSince.removeValue(forKey: k)
        pendingAssistantReconnectConvIds.remove(k)
    }
    metaObserver.pruneOldSessions(maxKeep: 200)
    diagTailer.pruneStaleEvents(now: now, maxAge: maxAge)
    let activeIds = Set(metaObserver.watermarksBySidebarId.keys)
    if !activeIds.isEmpty {
        if inspectedReconnectWatermark.count > 200 { inspectedReconnectWatermark = inspectedReconnectWatermark.filter { activeIds.contains($0.key) } }
        if inspectedFlagWatermark.count > 200 { inspectedFlagWatermark = inspectedFlagWatermark.filter { activeIds.contains($0.key) } }
        if inspectedWatchWatermark.count > 200 { inspectedWatchWatermark = inspectedWatchWatermark.filter { activeIds.contains($0.key) } }
        if unloadedRetryCount.count > 200 { unloadedRetryCount = unloadedRetryCount.filter { activeIds.contains($0.key) } }
        if autoTagUnloadedRetryCount.count > 200 { autoTagUnloadedRetryCount = autoTagUnloadedRetryCount.filter { activeIds.contains($0.key) } }
        if remoteReconnectUnloadedRetry.count > 200 { remoteReconnectUnloadedRetry = remoteReconnectUnloadedRetry.filter { activeIds.contains($0.key) } }
        if stuckReconnectRestartedWatermark.count > 200 { stuckReconnectRestartedWatermark = stuckReconnectRestartedWatermark.filter { activeIds.contains($0.key) } }
    }
    let activeTitleKeys = Set(metaObserver.titleKeyToSidebarId.keys)
    if !activeTitleKeys.isEmpty {
        if lastHandledReconnectSig.count > 200 { lastHandledReconnectSig = lastHandledReconnectSig.filter { activeTitleKeys.contains($0.key) } }
        if seenBootReconnectBaseline.count > 200 { seenBootReconnectBaseline = seenBootReconnectBaseline.filter { activeTitleKeys.contains($0.key) } }
        if lastHandledAssistantReconnectSig.count > 200 { lastHandledAssistantReconnectSig = lastHandledAssistantReconnectSig.filter { activeTitleKeys.contains($0.key) } }
        if seenBootAssistantReconnectBaseline.count > 200 { seenBootAssistantReconnectBaseline = seenBootAssistantReconnectBaseline.filter { activeTitleKeys.contains($0.key) } }
        if seenBootRestartBaseline.count > 200 { seenBootRestartBaseline = seenBootRestartBaseline.filter { activeTitleKeys.contains($0.key) } }
        if limitResumeInspected.count > 200 { limitResumeInspected = limitResumeInspected.filter { activeTitleKeys.contains($0.key) } }
        if limitResumeLoadTries.count > 200 { limitResumeLoadTries = limitResumeLoadTries.filter { activeTitleKeys.contains($0.key) } }
    }
}
if robinEventsEnabled || remoteReconnectEnabled || assistantReconnectEnabled || remoteRestartEnabled || autoContinueEnabled || autoTagContinueEnabled {
    _ = metaObserver.refreshIfNeeded(seedOnly: true)
}
if robinEventsEnabled || limitResumeEnabled {
    _ = diagTailer.poll(metaObserver: metaObserver)
}

if let scrollMode = sidebarScrollArg {
    let apps = targetApps()
    guard !apps.isEmpty else {
        emitJSONAndExit(["ok": false, "error": "gemini_not_running"], code: 1)
    }
    var setCount = 0
    var lastPosAfter: Double = 0.0
    for app in apps {
        let ax = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(ax, 0.5)
        guard let wins = attr(ax, "AXWindows") as? [AXUIElement] else { continue }
        let orderedWins: [AXUIElement]
        if dedicatedWorkerWindowEnabled, wins.count > 1 {
            orderedWins = Array(wins.dropFirst()) + [wins[0]]
        } else {
            orderedWins = wins
        }
        for w in orderedWins where !isSettingsWindowTitle(str(w, "AXTitle")) {
            if scrollMode == "read" {
                if let pos = readSidebarScrollPos(in: w) {
                    emitJSONAndExit(["ok": true, "mode": "read", "pos": pos])
                }
            } else if let targetVal = Double(scrollMode) {
                let clamped = min(1.0, max(0.0, targetVal))
                if setSidebarScrollPos(in: w, value: clamped) {
                    setCount += 1
                    lastPosAfter = readSidebarScrollPos(in: w) ?? clamped
                }
            } else {
                emitJSONAndExit(["ok": false, "error": "invalid_scroll_value:\(scrollMode)"], code: 2)
            }
        }
    }
    if setCount > 0 {
        emitJSONAndExit(["ok": true, "mode": "set", "pos": lastPosAfter, "windows": setCount])
    }
    emitJSONAndExit(["ok": false, "error": "sidebar_scrollbar_not_found"], code: 1)
}

func cliFlagValue(_ flag: String) -> String? {
    let args = CommandLine.arguments
    if let idx = args.firstIndex(of: flag), idx + 1 < args.count {
        return args[idx + 1]
    }
    return nil
}

func cliFlagValues(_ flag: String) -> [String] {
    let args = CommandLine.arguments
    var out: [String] = []
    var i = 0
    while i < args.count {
        if args[i] == flag && i + 1 < args.count {
            out.append(args[i + 1])
            i += 2
        } else {
            i += 1
        }
    }
    return out
}

if listSidebarFlag || ensureWindowFlag || axRenameFlag || axDeleteFlag || axSendFlag || axDispatchFlag {
    let isMutatingOp = axRenameFlag || axDeleteFlag || axSendFlag || axDispatchFlag
    let allowEnsureWin = isMutatingOp || ensureWindowFlag

    let runSubcommand: () -> Never = {
        if axDispatchFlag {
            let dir = cliFlagValue("--dir") ?? ""
            let title = cliFlagValue("--title") ?? ""
            let promptFile = cliFlagValue("--prompt-file") ?? ""
            let rawModel = cliFlagValue("--model")?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let extraDirs = cliFlagValues("--extra-dir")
            let needsHome = !CommandLine.arguments.contains("--no-home")
            var requestedModel: GeminiModelKindAX? = nil
            if !rawModel.isEmpty {
                guard let parsedModel = parseRequestedGeminiModelAX(rawModel) else {
                    emitJSONAndExit([
                        "ok": false,
                        "code": "invalid_args",
                        "error": "invalid --model '\(rawModel)'; expected neon, carbon, helium, hydrogen, or auto",
                    ], code: 2)
                }
                requestedModel = parsedModel
            }
            guard !dir.isEmpty, !title.isEmpty, !promptFile.isEmpty,
                  let prompt = try? String(contentsOfFile: promptFile, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
                  !prompt.isEmpty else {
                emitJSONAndExit(["ok": false, "code": "invalid_args", "error": "--ax-dispatch requires --dir, --title, and readable --prompt-file"], code: 2)
            }
            var isDirObj: ObjCBool = false
            let canonDir = canonicalizeMountPath(dir)
            guard !canonDir.isEmpty, FileManager.default.fileExists(atPath: canonDir, isDirectory: &isDirObj), isDirObj.boolValue else {
                emitJSONAndExit(["ok": false, "code": "invalid_args", "error": "target directory does not exist: \(dir)"], code: 2)
            }

            let resolved = ensureGeminiChatWindowAX(
                allowLaunch: true,
                allowCreateWindow: true,
                preferSecondary: true,
                avoidDraftOnPrimary: true
            )
            guard let app = resolved.app, let axApp = resolved.axApp, let picked = resolved.picked else {
                let errCode = resolved.errorCode ?? "no_chat_window"
                emitJSONAndExit(["ok": false, "code": errCode, "error": resolved.errorDetail ?? "no readable Gemini.app chat window"], code: 1)
            }
            let pinAfterDispatch = CommandLine.arguments.contains("--pin")
            let res = nativeDispatchTaskAX(
                app: app,
                axApp: axApp,
                window: picked.window,
                isSecondary: picked.isSecondary,
                dir: canonDir,
                title: title,
                prompt: prompt,
                extraDirs: extraDirs,
                needsHome: needsHome,
                requestedModel: requestedModel,
                pinAfterDispatch: pinAfterDispatch
            )
            let ok = (res["ok"] as? Bool) ?? false
            emitJSONAndExit(res, code: ok ? 0 : 1)
        }

        let resolved = ensureGeminiChatWindowAX(
            allowLaunch: allowEnsureWin,
            allowCreateWindow: allowEnsureWin,
            preferSecondary: !listSidebarFlag,
            avoidDraftOnPrimary: false
        )
        guard let app = resolved.app, let axApp = resolved.axApp, let picked = resolved.picked else {
            let errCode = resolved.errorCode ?? "no_chat_window"
            emitJSONAndExit(["ok": false, "code": errCode, "error": resolved.errorDetail ?? "no readable Gemini.app chat window"], code: 1)
        }

        if listSidebarFlag {
            let sidebarWin = pickWindowWithVisibleSidebarAX(in: axApp, preferred: picked.window)
            let rows = listSidebarRowsAX(in: sidebarWin).map { r -> [String: Any] in
                [
                    "id": r.id,
                    "conversation_id": r.convId,
                    "raw_label": r.rawLabel,
                    "title": r.cleanLabel,
                    "selected": r.selected,
                ]
            }
            emitJSONAndExit([
                "ok": true,
                "pid": app.processIdentifier,
                "count": rows.count,
                "rows": rows,
            ])
        }

        if ensureWindowFlag && !axRenameFlag && !axDeleteFlag && !axSendFlag && !axDispatchFlag {
            emitJSONAndExit([
                "ok": true,
                "pid": app.processIdentifier,
                "ensured_window": true,
            ])
        }

        if axSendFlag {
            let convId = cliFlagValue("--conv-id")
            let matchTitle = cliFlagValue("--match-title")
            let promptFile = cliFlagValue("--prompt-file") ?? ""
            guard !promptFile.isEmpty,
                  let prompt = try? String(contentsOfFile: promptFile, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
                  !prompt.isEmpty,
                  !(convId ?? "").isEmpty || !(matchTitle ?? "").isEmpty else {
                emitJSONAndExit(["ok": false, "code": "invalid_args", "error": "--ax-send requires readable --prompt-file and --conv-id or --match-title"], code: 2)
            }
            let res = nativeSendToConversationAX(
                app: app,
                axApp: axApp,
                window: picked.window,
                convId: convId,
                matchTitle: matchTitle,
                prompt: prompt
            )
            let ok = (res["ok"] as? Bool) ?? false
            emitJSONAndExit(res, code: ok ? 0 : 1)
        }

        if axRenameFlag {
            let convId = cliFlagValue("--conv-id")
            let matchTitle = cliFlagValue("--match-title")
            let newTitle = cliFlagValue("--title") ?? ""
            let allowMgmt = CommandLine.arguments.contains("--allow-mgmt-rename")
            let allowRetireMgmt = CommandLine.arguments.contains("--allow-retire-mgmt")
            let pinAction: String? = CommandLine.arguments.contains("--unpin") ? "unpin" : (CommandLine.arguments.contains("--pin") ? "pin" : nil)
            let res = nativeRenameConversationAX(
                app: app,
                axApp: axApp,
                window: picked.window,
                convId: convId,
                matchTitle: matchTitle,
                newTitle: newTitle,
                allowMgmtRename: allowMgmt,
                allowRetireMgmt: allowRetireMgmt,
                pinAction: pinAction
            )
            let ok = (res["ok"] as? Bool) ?? false
            emitJSONAndExit(res, code: ok ? 0 : 1)
        }

        if axDeleteFlag {
            let convId = cliFlagValue("--conv-id")
            let matchTitle = cliFlagValue("--match-title")
            let allowUntagged = CommandLine.arguments.contains("--allow-untagged")
            let allowRetireMgmt = CommandLine.arguments.contains("--allow-retire-mgmt")
            let res = nativeDeleteConversationAX(
                app: app,
                axApp: axApp,
                window: picked.window,
                convId: convId,
                matchTitle: matchTitle,
                allowUntagged: allowUntagged,
                allowRetireMgmt: allowRetireMgmt
            )
            let ok = (res["ok"] as? Bool) ?? false
            emitJSONAndExit(res, code: ok ? 0 : 1)
        }

        emitJSONAndExit(["ok": false, "code": "invalid_args", "error": "unknown native AX command"], code: 2)
    }

    if isMutatingOp {
        let locked = withNativeAXOperationLock(timeoutSec: 30.0) {
            runSubcommand()
        }
        if !locked {
            emitJSONAndExit(["ok": false, "code": "native_ax_timeout", "error": "timed out waiting for native-ax operation lock"], code: 1)
        }
    } else {
        runSubcommand()
    }
}

if let targetChatId = probeChatId {
    if !autoContinueDiagWatchEnabled {
        _ = metaObserver.refreshIfNeeded(seedOnly: true)
    }
    print("PROBE_CHAT target=\(targetChatId)"); fflush(stdout)
    for app in targetApps() {
        let pid = app.processIdentifier
        let bid = app.bundleIdentifier ?? "?"
        let ax = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(ax, 0.8)
        let (winsVal, winErr) = attrWithError(ax, "AXWindows")
        let wins = (winsVal as? [AXUIElement]) ?? []
        print("  app=\(bid) pid=\(pid) winErr=\(winErr.rawValue) wins=\(wins.count)"); fflush(stdout)
        for (wi, w) in wins.enumerated() {
            let initScan = scanWindow(w, collectFlags: true, maxNodes: 2000, timeBudgetSec: 2.0, stopOnFirstAllow: false)
            print("  win[\(wi)] settings=\(initScan.isSettingsWindow) visibleRows=\(initScan.usedVisibleRows)"); fflush(stdout)
            if initScan.isSettingsWindow { continue }
            var foundBtn: AXUIElement? = nil
            func findOutlineBtn(_ el: AXUIElement, _ d: Int) {
                if foundBtn != nil || d > 12 { return }
                let role = str(el, "AXRole")
                if role == "AXOutline" {
                    let rows = (attr(el, "AXVisibleRows") as? [AXUIElement]) ?? (attr(el, "AXChildren") as? [AXUIElement]) ?? []
                    func searchRow(_ r: AXUIElement, _ rd: Int) {
                        if foundBtn != nil || rd > 6 { return }
                        if str(r, "AXRole") == "AXButton" && str(r, "AXIdentifier") == targetChatId {
                            foundBtn = r
                            return
                        }
                        if let rk = attr(r, "AXChildren") as? [AXUIElement] {
                            for c in rk.prefix(10) { searchRow(c, rd + 1) }
                        }
                    }
                    for r in rows { searchRow(r, 0) }
                    return
                }
                if (d > 0 && role == "AXApplication") || leafRoles.contains(role) { return }
                if let kids = attr(el, "AXChildren") as? [AXUIElement] {
                    for k in kids.prefix(30) { findOutlineBtn(k, d + 1) }
                }
            }
            findOutlineBtn(w, 0)
            guard let btn = foundBtn else {
                print("ERROR: sidebar button \(targetChatId) not found"); fflush(stdout)
                continue
            }
            let pr = AXUIElementPerformAction(btn, "AXPress" as CFString)
            print("SWITCH \(targetChatId) AXPress=\(pr.rawValue)"); fflush(stdout)
            Thread.sleep(forTimeInterval: 1.8)
            var nw: AXUIElement = w
            if let winsNow = attr(ax, "AXWindows") as? [AXUIElement], !winsNow.isEmpty {
                for cand in winsNow {
                    let s = scanWindow(cand, collectFlags: false, maxNodes: 300, timeBudgetSec: 0.6)
                    if !s.isSettingsWindow { nw = cand; break }
                }
            } else {
                print("NOTE: AXWindows unavailable after switch, reusing window handle"); fflush(stdout)
            }
            let targetIsRemoteSynced = metaObserver.remoteSyncedSidebarIds.contains(targetChatId)
            var scan = scanWindow(nw, collectFlags: true, isRemoteSynced: targetIsRemoteSynced, maxNodes: 3000, timeBudgetSec: 3.0, stopOnFirstAllow: false)
            if scan.textRowsChecked == 0, let sb = scan.scrollToBottomButton {
                print("SCROLLING_TO_BOTTOM"); fflush(stdout)
                _ = AXUIElementPerformAction(sb, "AXPress" as CFString)
                Thread.sleep(forTimeInterval: 0.6)
                scan = scanWindow(nw, collectFlags: true, isRemoteSynced: targetIsRemoteSynced, maxNodes: 3000, timeBudgetSec: 3.0, stopOnFirstAllow: false)
            }
            print("  " + formatScanSummary(nw, scan)); fflush(stdout)
            dumpBottomRows(in: nw, maxRows: 3)
            fflush(stdout)
            exit(0)
        }
    }
    exit(1)
}

if probe {
    log("PROBE：会话项状态 + 允许按钮")
    let t0 = Date()
    for app in targetApps() {
        let ax = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(ax, 0.35)
        guard let wins = attr(ax, "AXWindows") as? [AXUIElement] else { continue }
        for w in wins {
            let wt = normalizeSessionKey(str(w, "AXTitle"))
            let curSid = wt.isEmpty ? nil : metaObserver.titleKeyToSidebarId[wt]
            let isCurRemote = curSid.map { metaObserver.remoteSyncedSidebarIds.contains($0) } ?? false
            let scan = scanWindow(w, collectFlags: true, watchedPrevInProgress: pendingIdleWatchConvIds, isRemoteSynced: isCurRemote, maxNodes: 3000, timeBudgetSec: 3.0, stopOnFirstAllow: false)
            if scan.isSettingsWindow { continue }
            log("  " + formatScanSummary(w, scan))
            for (_, _, name, p) in scan.flaggedSessions {
                log("  🚩 \(name.prefix(50)) @(\(Int(p.x)),\(Int(p.y)))")
            }
            for (_, _, name, p) in scan.continueWatchSessions {
                log("  👀 \(name.prefix(50)) @(\(Int(p.x)),\(Int(p.y)))")
            }
            for (_, t) in scan.allowButtons {
                log("  ✅ 允许按钮: \(t.prefix(50))")
            }
        }
    }
    log(String(format: "PROBE 结束 (%.2fs)", Date().timeIntervalSince(t0)))
    exit(0)
}

func findSidebarButtonByIdentifier(in window: AXUIElement, sidebarId: String) -> AXUIElement? {
    guard !sidebarId.isEmpty else { return nil }
    let deadline = Date().addingTimeInterval(0.45)
    var outlines: [AXUIElement] = []
    var finderVisited = 0
    var timeouts = 0

    func findOutline(_ el: AXUIElement, _ depth: Int) {
        if !outlines.isEmpty || finderVisited >= 350 || timeouts >= 3 || Date() >= deadline || depth > 14 { return }
        finderVisited += 1
        let (role, _, err) = copyRoleAndId(el)
        if err == .cannotComplete {
            timeouts += 1
            return
        }
        timeouts = 0
        if role == "AXOutline" {
            outlines.append(el)
            return
        }
        if (depth > 0 && role == "AXApplication") || role == "AXButton" || leafRoles.contains(role) {
            return
        }
        guard let kids = attrWithError(el, "AXChildren").0 as? [AXUIElement] else { return }
        for k in kids.prefix(2500) {
            if !outlines.isEmpty || finderVisited >= 350 || timeouts >= 3 || Date() >= deadline { break }
            findOutline(k, depth + 1)
        }
    }
    findOutline(window, 0)
    guard !outlines.isEmpty else { return nil }

    var visited = 0
    func searchButton(_ el: AXUIElement, _ depth: Int) -> AXUIElement? {
        if depth > 12 || visited >= 1500 || timeouts >= 3 || Date() >= deadline { return nil }
        visited += 1
        let (role, ident, err) = copyRoleAndId(el)
        if err == .cannotComplete {
            timeouts += 1
            return nil
        }
        timeouts = 0
        if role == "AXButton" {
            return ident == sidebarId ? el : nil
        }
        if leafRoles.contains(role) { return nil }
        guard let kids = attrWithError(el, "AXChildren").0 as? [AXUIElement] else { return nil }
        for k in kids {
            if let hit = searchButton(k, depth + 1) {
                return hit
            }
        }
        return nil
    }
    for ol in outlines {
        if let hit = searchButton(ol, 0) {
            return hit
        }
    }
    return nil
}

func pressSidebarRowWithRelocate(_ el: AXUIElement, sidebarId: String, in window: AXUIElement, logLabel: String) -> AXError {
    var err = AXUIElementPerformAction(el, "AXPress" as CFString)
    log("  \(logLabel) AXPress -> \(err == .success ? "ok" : "err(\(err.rawValue))")")
    if err == .invalidUIElement && !sidebarId.isEmpty {
        if let freshEl = findSidebarButtonByIdentifier(in: window, sidebarId: sidebarId) {
            err = AXUIElementPerformAction(freshEl, "AXPress" as CFString)
            log("  \(logLabel) 重定位 AXPress -> \(err == .success ? "ok" : "err(\(err.rawValue))")")
        } else {
            log("  \(logLabel) 重定位未找到目标行 (\(sidebarId))")
        }
    }
    return err
}

func rescanAfterSwitch(
    ax: AXUIElement,
    fallbackWindow: AXUIElement,
    pid: Int32,
    tag: String,
    delaysMs: [Int],
    deadline: Date,
    isRemoteSynced: Bool = false,
    allowUserStoppedReconnect: Bool = false,
    allowEarlyContinue: Bool,
    stopOnContentLoaded: Bool
) -> (window: AXUIElement?, scan: WindowScan?, hitAllow: Bool, abortedByYield: Bool) {
    AXUIElementSetMessagingTimeout(ax, 0.6)
    defer { AXUIElementSetMessagingTimeout(ax, 0.35) }
    var lastScan: WindowScan? = nil
    var lastWin: AXUIElement? = nil
    var autoScrollCount = 0

    for (passIdx, delayMs) in delaysMs.enumerated() {
        if shouldYieldToDispatchOrStop() { return (nil, nil, false, true) }
        let remaining = deadline.timeIntervalSinceNow
        if remaining <= 0 { break }
        Thread.sleep(forTimeInterval: min(TimeInterval(delayMs) / 1000.0, remaining))
        if shouldYieldToDispatchOrStop() { return (nil, nil, false, true) }
        if Date() >= deadline { break }

        var scrolledThisPass = false
        var candidateWins: [AXUIElement] = [fallbackWindow]
        if let winsNow = attr(ax, "AXWindows") as? [AXUIElement] {
            for cand in winsNow where !CFEqual(cand, fallbackWindow) {
                candidateWins.append(cand)
            }
        }
        for (winIdx, nw) in candidateWins.enumerated() {
            if shouldYieldToDispatchOrStop() { return (nil, nil, false, true) }
            let budget = min(1.5, max(0.35, deadline.timeIntervalSinceNow))
            var rescan = scanWindow(nw, collectFlags: false, collectSelectionOnly: true, isRemoteSynced: isRemoteSynced, allowUserStoppedReconnect: allowUserStoppedReconnect, maxNodes: 2000, timeBudgetSec: budget, stopOnFirstAllow: true)
            if rescan.isSettingsWindow { continue }
            if winIdx > 0 && lastWin != nil { break }

            if shouldClickScrollToBottomInRescan(
                isStreaming: rescan.isStreaming,
                allowButtonsEmpty: rescan.allowButtons.isEmpty,
                hasErrorReason: rescan.errorReason != nil,
                hasAssistantReconnectReason: rescan.assistantReconnectReason != nil,
                autoScrollCount: autoScrollCount
            ), let sb = rescan.scrollToBottomButton {
                if shouldYieldToDispatchOrStop() { return (nil, nil, false, true) }
                autoScrollCount += 1
                scrolledThisPass = true
                let sErr = AXUIElementPerformAction(sb, "AXPress" as CFString)
                log("  SCROLL_BOTTOM[\(tag)] -> \(sErr == .success ? "ok" : "err(\(sErr.rawValue))")")
                Thread.sleep(forTimeInterval: 0.85)
                if shouldYieldToDispatchOrStop() { return (nil, nil, false, true) }
                let postBudget = computePostScrollRescanBudget(deadlineRemaining: deadline.timeIntervalSinceNow)
                rescan = scanWindow(nw, collectFlags: false, collectSelectionOnly: true, isRemoteSynced: isRemoteSynced, allowUserStoppedReconnect: allowUserStoppedReconnect, maxNodes: 2000, timeBudgetSec: postBudget, stopOnFirstAllow: true)
            }

            if rescan.visited > 2 {
                lastScan = rescan
                lastWin = nw
            }
            if shouldYieldToDispatchOrStop() { return (nil, nil, false, true) }
            if pressButtons(rescan.allowButtons, pid: pid, tag: tag) {
                return (nw, rescan, true, false)
            }
            if winIdx == 0 && rescan.visited > 2 {
                break
            }
        }

        if let lr = lastScan {
            if allowEarlyContinue && passIdx >= 1 && lr.errorReason != nil && !lr.isStreaming && !lr.hasDenyError {
                return (lastWin, lr, false, false)
            }
            if stopOnContentLoaded && shouldStopRescanOnContentLoaded(
                hasComposerInput: lr.composerInput != nil,
                hasScrollToBottom: lr.scrollToBottomButton != nil,
                hasErrorOrReconnect: lr.errorReason != nil || lr.assistantReconnectReason != nil,
                isStreaming: lr.isStreaming,
                hasDenyError: lr.hasDenyError,
                textRowsChecked: lr.textRowsChecked,
                latestUserTextEmpty: lr.latestUserText.isEmpty,
                didScrollThisPass: scrolledThisPass
            ) {
                return (lastWin, lr, false, false)
            }
        }
    }
    return (lastWin, lastScan, false, false)
}

var lastSweepTime: Date = .distantPast
let minSweepGapSec: TimeInterval = 2.0

log("START targets=\(targetBundleIds.joined(separator: ",")) workerWin=\(dedicatedWorkerWindowEnabled ? 1 : 0) fsWatch=1 allow=\(allowNeedleRaw) flag=\(flagNeedleRaw) retry=\(sessionRetrySec)s wait=\(switchWaitMs)ms autoContinue=\(autoContinueEnabled ? 1 : 0)(text=\(autoContinueText),prefix=\(autoContinueTitlePrefixRaw.isEmpty ? "*" : autoContinueTitlePrefixRaw),cd=\(autoContinueCooldownSec)s,max=\(autoContinueMaxRetries),sweepTop=\(autoContinueSweepTopN)/\(autoContinueSweepCooldownSec)s,diag=\(autoContinueDiagWatchEnabled ? 1 : 0),struct=\(autoContinueStructuralEnabled ? 1 : 0)) limitResume=\(limitResumeEnabled ? 1 : 0)(prefix=\(limitResumeTitlePrefixRaw.isEmpty ? "-" : limitResumeTitlePrefixRaw),max=\(limitResumeMaxPerSession),gap=\(limitResumeGapSec)s,win=\(limitResumeWindowMin)m,probe=\(limitResumeProbeSec)s) autoTag=\(autoTagContinueEnabled ? 1 : 0)(prefix=\(autoTagTitlePrefixRaw),tag=\(autoTagNeedleRaw),settle=\(autoTagSettleSec)s,cd=\(autoTagCooldownSec)s,max=\(autoTagMaxRetries)) remoteReconnect=\(remoteReconnectEnabled ? 1 : 0)(prefix=\(remoteReconnectTitlePrefixRaw),text=\(remoteReconnectText),cd=\(remoteReconnectCooldownSec)s,eventDriven=1) assistantReconnect=\(assistantReconnectEnabled ? 1 : 0)(prefix=\(assistantReconnectTitlePrefixRaw),text=\(assistantReconnectText),cd=\(assistantReconnectCooldownSec)s,max=\(assistantReconnectMaxConsecutive)) remoteRestart=\(remoteRestartEnabled ? 1 : 0)(prefix=\(remoteRestartTitlePrefixRaw),reply=\(remoteRestartReplyText),maxLen=\(remoteRestartMaxMsgLen),cd=\(remoteRestartCooldownSec)s) keepAwake=\(parseKeepAwakeMode(keepAwakeModeRaw).rawValue)(acOnly=\(keepAwakeAcOnlyEnabled ? 1 : 0))")
var ticks = 0
var paused = false
var pausedStartedAt: Date? = nil
var autoPaused = false
var scanTimeSum: TimeInterval = 0
var scanNodesSum = 0
var scanCount = 0
var lastBackupDismissByPid: [Int32: Date] = [:]
var lastCrossChatSwitchAt: Date = .distantPast
var postResumeSettleUntil: Date = .distantPast
var wasQuotaPausedInDaemon = false
var postQuotaAllowSweepUntil: Date = .distantPast
func triggerPostQuotaAllowSweep(now: Date, reason: String) {
    sessionAttempts.removeAll()
    inspectedFlagWatermark.removeAll()
    inspectedIdleConv.removeAll()
    lastPress.removeAll()
    lastAllowPressByConvId.removeAll()
    lastCrossChatSwitchAt = .distantPast
    postResumeSettleUntil = .distantPast
    postQuotaAllowSweepUntil = now.addingTimeInterval(90.0)
    if lastBurstUntil < now.addingTimeInterval(30.0) {
        lastBurstUntil = now.addingTimeInterval(30.0)
    }
    log("LIMIT_ALLOW_SWEEP 限额已恢复(\(reason))，清空待允许冷却并立即扫点等待允许会话")
}

func clearPendingReconnectAliases(
    for sid: String,
    clearRemote: Bool = true,
    clearAssistant: Bool = true,
    markWatermark: String? = nil,
    markInspectNow: Date? = nil
) {
    let aliases = aliasReconnectSidebarIds(
        for: sid,
        watermarks: metaObserver.watermarksBySidebarId,
        robinToSidebarId: metaObserver.robinToSidebarId
    )
    for a in aliases {
        if clearRemote {
            pendingRemoteReconnectConvIds.remove(a)
            pendingRemoteReconnectSince.removeValue(forKey: a)
        }
        if clearAssistant {
            pendingAssistantReconnectConvIds.remove(a)
            pendingAssistantReconnectSince.removeValue(forKey: a)
        }
        if clearRemote && clearAssistant {
            pendingReconnectLastArmedAt.removeValue(forKey: a)
            remoteReconnectUnloadedRetry.removeValue(forKey: a)
            lastSidebarScrollForReconnectAt.removeValue(forKey: a)
            deepLinkReconnectAttempts.removeValue(forKey: a)
            stuckReconnectBypassBootBaselineCids.remove(a)
        }
        if let wm = markWatermark {
            inspectedReconnectWatermark[a] = wm
        }
        if let ts = markInspectNow {
            lastRemoteReconnectInspect[a] = ts
        }
    }
}

@discardableResult
func triggerStuckReconnectRestart(
    cid: String,
    title: String,
    reason: String,
    watermarkToken: String,
    now: Date
) -> Bool {
    let canonCid = canonicalReconnectSidebarId(
        cid,
        watermarks: metaObserver.watermarksBySidebarId,
        robinToSidebarId: metaObserver.robinToSidebarId
    )
    let aliases = aliasReconnectSidebarIds(
        for: canonCid,
        watermarks: metaObserver.watermarksBySidebarId,
        robinToSidebarId: metaObserver.robinToSidebarId
    )
    let hadRemote = aliases.contains(where: { pendingRemoteReconnectConvIds.contains($0) })
    let hadAssist = aliases.contains(where: { pendingAssistantReconnectConvIds.contains($0) })
    lastStuckReconnectRestartAt = now
    for a in aliases {
        stuckReconnectRestartedWatermark[a] = watermarkToken
    }
    remoteRestartState.lastRestartEpoch = now.timeIntervalSince1970
    saveRemoteRestartState(remoteRestartState)
    let label = title.isEmpty ? canonCid : String(title.prefix(40))
    log("RECONNECT_STUCK_RESTART 检测到会话卡死/无法加载 [\(label)] cid=\(canonCid) reason=\(reason) wm=\(watermarkToken) -> 后台重启 Gemini.app 并保留待重连复检")
    let launched = restartGeminiApplication(reason: "stuck_reconnect:\(reason):\(canonCid)", backgroundLaunch: true)
    let afterNow = Date()
    for a in aliases {
        pendingRemoteReconnectConvIds.remove(a)
        pendingRemoteReconnectSince.removeValue(forKey: a)
        pendingAssistantReconnectConvIds.remove(a)
        pendingAssistantReconnectSince.removeValue(forKey: a)
        pendingReconnectLastArmedAt.removeValue(forKey: a)
        remoteReconnectUnloadedRetry.removeValue(forKey: a)
        lastSidebarScrollForReconnectAt.removeValue(forKey: a)
        lastDeepLinkReconnectAt.removeValue(forKey: a)
        deepLinkReconnectAttempts.removeValue(forKey: a)
        inspectedReconnectWatermark.removeValue(forKey: a)
        lastRemoteReconnectInspect.removeValue(forKey: a)
    }
    if hadRemote || !hadAssist {
        pendingRemoteReconnectConvIds.insert(canonCid)
        pendingRemoteReconnectSince[canonCid] = afterNow
    }
    if hadAssist {
        pendingAssistantReconnectConvIds.insert(canonCid)
        pendingAssistantReconnectSince[canonCid] = afterNow
    }
    pendingReconnectLastArmedAt[canonCid] = afterNow
    stuckReconnectBypassBootBaselineCids.insert(canonCid)
    for a in aliases {
        stuckReconnectBypassBootBaselineCids.insert(a)
    }
    postResumeSettleUntil = afterNow.addingTimeInterval(6.0)
    return launched
}

func sqlIdleSecondsForSidebarId(_ sid: String?, now: Date = Date()) -> TimeInterval? {
    guard let raw = sid, !raw.isEmpty else { return nil }
    let aliases = aliasReconnectSidebarIds(
        for: raw,
        watermarks: metaObserver.watermarksBySidebarId,
        robinToSidebarId: metaObserver.robinToSidebarId
    )
    var latestTs: Date? = nil
    for a in aliases {
        if let ts = lastSqlActivityAtBySid[a] {
            if latestTs == nil || ts > latestTs! { latestTs = ts }
        }
        if let wm = metaObserver.watermarksBySidebarId[a] {
            let appleTs = max(wm.lastUpdatedTime, wm.latestCreatedTime)
            if appleTs > 100_000_000 {
                let d = Date(timeIntervalSinceReferenceDate: appleTs)
                if latestTs == nil || d > latestTs! { latestTs = d }
            }
        }
    }
    return latestTs.map { max(0, now.timeIntervalSince($0)) }
}

func hasRecentZombieStopClear(for sidebarId: String?, now: Date = Date(), windowSec: TimeInterval = 600.0) -> Bool {
    guard let sid = sidebarId, !sid.isEmpty else { return false }
    let aliases = aliasReconnectSidebarIds(
        for: sid,
        watermarks: metaObserver.watermarksBySidebarId,
        robinToSidebarId: metaObserver.robinToSidebarId
    )
    for a in aliases {
        if let ts = lastZombieStopClearAt[a], now.timeIntervalSince(ts) <= windowSec {
            return true
        }
    }
    return false
}

func tryClearZombieStreamAndReconnect(
    window: AXUIElement,
    scan: WindowScan,
    pid: Int32,
    sessionKey: String,
    sidebarId: String?,
    tag: String,
    now: Date = Date()
) -> (attempted: Bool, sent: Bool) {
    guard (assistantReconnectEnabled && isAssistantReconnectAllowedTitle(sessionKey))
        || (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(sessionKey)),
        !isTerminalArchivedSessionTitle(sessionKey) else {
        return (false, false)
    }
    let resolvedSid = sidebarId ?? scan.selectedSidebarId ?? metaObserver.titleKeyToSidebarId[sessionKey]
    let canonSid = resolvedSid.map {
        canonicalReconnectSidebarId($0, watermarks: metaObserver.watermarksBySidebarId, robinToSidebarId: metaObserver.robinToSidebarId)
    }
    let idleSec = sqlIdleSecondsForSidebarId(canonSid, now: now)
    let lastClear = canonSid.flatMap { lastZombieStopClearAt[$0] }
    guard shouldClearZombieStreamStopButton(
        isStreaming: scan.isStreaming,
        hasStopButton: scan.stopButton != nil,
        latestAssistantHasCompletedFooter: scan.latestAssistantHasCompletedFooter,
        streamingAssistantReconnectReason: scan.streamingAssistantReconnectReason,
        hasUserDraft: hasUserDraft(scan),
        allowButtonsEmpty: scan.allowButtons.isEmpty,
        hasDenyError: scan.hasDenyError,
        sqlIdleSec: idleSec,
        now: now,
        lastClearAt: lastClear
    ), let stopBtn = scan.stopButton else {
        return (false, false)
    }
    if let sid = canonSid {
        for a in aliasReconnectSidebarIds(for: sid, watermarks: metaObserver.watermarksBySidebarId, robinToSidebarId: metaObserver.robinToSidebarId) {
            lastZombieStopClearAt[a] = now
        }
    }
    log("ZOMBIE_STREAM_STOP[\(tag)] 检测到已完成回复滞留 Stop 按钮 [\(sessionKey.prefix(40))] idle=\(Int(idleSec ?? 0))s cue=[\(scan.streamingAssistantReconnectReason ?? "none")] -> 点击 stop_button 解除卡死")
    _ = AXUIElementPerformAction(stopBtn, "AXPress" as CFString)
    let stopDeadline = Date().addingTimeInterval(2.0)
    while Date() < stopDeadline {
        Thread.sleep(forTimeInterval: 0.25)
        if !isStopButtonPresent(in: window) {
            break
        }
    }
    Thread.sleep(forTimeInterval: 0.25)
    var freshScan = scanWindow(
        window,
        collectFlags: false,
        collectSelectionOnly: true,
        isRemoteSynced: scan.isRemoteSynced,
        allowUserStoppedReconnect: true,
        checkErrorText: true
    )
    if !freshScan.isStreaming && !freshScan.hasDenyError {
        if freshScan.assistantReconnectReason == nil {
            freshScan.assistantReconnectReason = scan.streamingAssistantReconnectReason
        }
        if freshScan.latestAssistantText.isEmpty {
            freshScan.latestAssistantText = scan.latestAssistantText
        }
        let userOut: ReconnectAttemptOutcome = (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(sessionKey))
            ? tryRemoteReconnect(window: window, scan: freshScan, pid: pid, sessionKey: sessionKey, sidebarId: canonSid, tag: tag)
            : .noTrigger
        if userOut.didSend {
            return (true, true)
        }
        var assistOut: ReconnectAttemptOutcome = .noTrigger
        if assistantReconnectEnabled && isAssistantReconnectAllowedTitle(sessionKey) {
            assistOut = tryAssistantReconnect(
                window: window,
                scan: freshScan,
                pid: pid,
                sessionKey: sessionKey,
                sidebarId: canonSid,
                tag: tag,
                bypassBootBaseline: true
            )
            if assistOut.didSend {
                return (true, true)
            }
        }
        log("ZOMBIE_STREAM_STOP[\(tag)] 解除后未发送 [\(sessionKey.prefix(40))] streaming=\(freshScan.isStreaming) deny=\(freshScan.hasDenyError) denyQuota=\(freshScan.denyIsQuota) assistCue=[\(freshScan.assistantReconnectReason ?? "none")] userOut=\(userOut) assistOut=\(assistOut)")
    } else {
        log("ZOMBIE_STREAM_STOP[\(tag)] 解除后状态未就绪 [\(sessionKey.prefix(40))] streaming=\(freshScan.isStreaming) deny=\(freshScan.hasDenyError) denyQuota=\(freshScan.denyIsQuota)")
    }
    return (true, false)
}
var hasSeenGeminiRunning = false
var lastCrashRelaunchHandledMtime: Date = Date()
var lastCrashRelaunchAttemptAt: Date = .distantPast
var recentCrashRelaunches: [Date] = []
var lastBurstUntil: Date = .distantPast
var lastTickScanMaxSec: Double = 0
var lastTickHadAction = false
var lastTickChatWinCount = 0
let appHealthMonitor = AppHealthMonitor()
let dispatchWatchdog = DispatchQueueWatchdog()
let fileEventMonitor = FileEventWakeupMonitor()
let guardQueueStatePath = dispatchStateDir + "/gemini-dispatch-queue.json"
let powerAssertionManager = PowerAssertionManager()
let configuredKeepAwakeMode = parseKeepAwakeMode(keepAwakeModeRaw)
powerAssertionManager.sync(
    mode: configuredKeepAwakeMode,
    acOnly: keepAwakeAcOnlyEnabled,
    isStopped: isManualUserStopFile(at: stopPath, guardQueueFilePath: guardQueueStatePath)
)
var nextTickDbDirty = false
var nextTickDiagDirty = false

while true {
    lastTickScanMaxSec = 0
    lastTickHadAction = false
    lastTickChatWinCount = 0
    if shouldYieldToDispatchOrStop() {
        powerAssertionManager.sync(
            mode: configuredKeepAwakeMode,
            acOnly: keepAwakeAcOnlyEnabled,
            isStopped: isManualUserStopFile(at: stopPath, guardQueueFilePath: guardQueueStatePath)
        )
        writePausedAck()
        if !paused {
            log("PAUSED：STOP 文件或派发队列运行中，完全静默礼让")
            paused = true
            if pausedStartedAt == nil { pausedStartedAt = Date() }
        }
        _ = dispatchWatchdog.tickIfNeeded(
            now: Date(),
            quotaPaused: isQuotaPaused(now: Date()),
            geminiRunning: true
        )
        Thread.sleep(forTimeInterval: 0.5)
        continue
    }
    if paused {
        clearPausedAck()
        let resumeNow = Date()
        if let pStart = pausedStartedAt {
            let pausedDuration = max(0, resumeNow.timeIntervalSince(pStart))
            if pausedDuration > 0 {
                for cid in Array(pendingRemoteReconnectSince.keys) {
                    if let oldTs = pendingRemoteReconnectSince[cid] {
                        pendingRemoteReconnectSince[cid] = oldTs.addingTimeInterval(pausedDuration)
                    }
                }
                for cid in Array(pendingAssistantReconnectSince.keys) {
                    if let oldTs = pendingAssistantReconnectSince[cid] {
                        pendingAssistantReconnectSince[cid] = oldTs.addingTimeInterval(pausedDuration)
                    }
                }
            }
            pausedStartedAt = nil
        }
        log("RESUME：STOP 文件已删除且派发队列空闲")
        powerAssertionManager.sync(
            mode: configuredKeepAwakeMode,
            acOnly: keepAwakeAcOnlyEnabled,
            isStopped: isManualUserStopFile(at: stopPath, guardQueueFilePath: guardQueueStatePath)
        )
        postResumeSettleUntil = resumeNow.addingTimeInterval(2.5)
        paused = false
    }
    let nowAutoPaused = isRelayFilePaused()
    if nowAutoPaused && !autoPaused {
        var pauseFiles: [String] = []
        let fmLoop = FileManager.default
        if fmLoop.fileExists(atPath: relayStopPath) { pauseFiles.append("~/.gemini-allow.NORELAY") }
        if fmLoop.fileExists(atPath: endlessRelayPausePath) { pauseFiles.append("~/tasks/endless_relay/PAUSE") }
        if fmLoop.fileExists(atPath: autoStopPath) { pauseFiles.append("~/.gemini-allow.NOAUTO") }
        log("RELAY_PAUSED：Relay 自动接力开关已关闭（检测到 \(pauseFiles.joined(separator: ", "))，普通允许按钮点击照常运行）")
        autoPaused = true
        autoTagIdleSince.removeAll()
    } else if !nowAutoPaused && autoPaused {
        log("RELAY_RESUME：Relay 自动接力开关已打开（暂停标记已全部移除）")
        autoPaused = false
        autoTagIdleSince.removeAll()
    }
    autoreleasepool {
        let loopNow = Date()
        let metaEnabled = robinEventsEnabled || remoteReconnectEnabled || assistantReconnectEnabled || remoteRestartEnabled || autoContinueEnabled || autoTagContinueEnabled
        let metaTriggers: Set<String> = {
            guard metaEnabled else { return [] }
            return nextTickDbDirty ? metaObserver.forceRefresh(now: loopNow) : metaObserver.refreshIfNeeded(now: loopNow)
        }()
        nextTickDbDirty = false
        let remoteActivityIds = metaObserver.takeRemoteActivityConvIds()
        let remoteNewTurnIds = metaObserver.takeRemoteNewTurnConvIds()
        let completedAssistantIds = metaObserver.takeCompletedAssistantTurnConvIds()
        let shortUserTurnIds = metaObserver.takeRemoteUserShortTurnConvIds()
        if !remoteNewTurnIds.isEmpty {
            for cid in remoteNewTurnIds {
                inspectedFlagWatermark.removeValue(forKey: cid)
                sessionAttempts.removeValue(forKey: cid)
            }
        }
        if !remoteActivityIds.isEmpty {
            lastBurstUntil = max(lastBurstUntil, loopNow.addingTimeInterval(6.0))
            for rawCid in remoteActivityIds {
                let canonCid = canonicalReconnectSidebarId(
                    rawCid,
                    watermarks: metaObserver.watermarksBySidebarId,
                    robinToSidebarId: metaObserver.robinToSidebarId
                )
                lastSqlActivityAtBySid[canonCid] = loopNow
            }
        }
        if remoteReconnectEnabled || assistantReconnectEnabled || remoteRestartEnabled {
            for (cid, wm) in metaObserver.watermarksBySidebarId {
                _ = resetUnloadedRetryIfWatermarkAdvanced(
                    cid: cid,
                    lastUpdatedTime: wm.lastUpdatedTime,
                    maxMsgIdx: wm.maxMsgIdx,
                    lastProgress: &lastSeenReconnectSqlProgress,
                    unloadedRetry: &remoteReconnectUnloadedRetry
                )
            }
            var canonShortIds = Set<String>()
            for rawCid in shortUserTurnIds {
                let cid = canonicalReconnectSidebarId(
                    rawCid,
                    watermarks: metaObserver.watermarksBySidebarId,
                    robinToSidebarId: metaObserver.robinToSidebarId
                )
                guard canonShortIds.insert(cid).inserted else { continue }
                let aliases = aliasReconnectSidebarIds(
                    for: cid,
                    watermarks: metaObserver.watermarksBySidebarId,
                    robinToSidebarId: metaObserver.robinToSidebarId
                )
                let byteSize = metaObserver.watermarksBySidebarId[cid]?.latestShortUserByteSize
                    ?? metaObserver.watermarksBySidebarId[rawCid]?.latestShortUserByteSize
                    ?? metaObserver.watermarksBySidebarId[cid]?.latestByteSize
                    ?? metaObserver.watermarksBySidebarId[rawCid]?.latestByteSize ?? 0
                if aliases.contains(where: { isRecentAllowSelfEcho(sidebarId: $0, byteSize: byteSize, now: loopNow) }) {
                    if let wm = metaObserver.reconnectWatermarkToken(for: cid)
                        ?? metaObserver.watermarkToken(for: cid)
                        ?? metaObserver.reconnectWatermarkToken(for: rawCid)
                        ?? metaObserver.watermarkToken(for: rawCid) {
                        for a in aliases {
                            inspectedReconnectWatermark[a] = wm
                        }
                    }
                    continue
                }
                pendingRemoteReconnectConvIds.insert(cid)
                pendingReconnectLastArmedAt[cid] = loopNow
                for a in aliases {
                    inspectedReconnectWatermark.removeValue(forKey: a)
                    lastRemoteReconnectInspect.removeValue(forKey: a)
                    remoteReconnectUnloadedRetry.removeValue(forKey: a)
                    deepLinkReconnectAttempts.removeValue(forKey: a)
                }
            }
            if assistantReconnectEnabled {
                var seenAssistCanon = Set<String>()
                for rawCid in metaTriggers.union(completedAssistantIds) {
                    let cid = canonicalReconnectSidebarId(
                        rawCid,
                        watermarks: metaObserver.watermarksBySidebarId,
                        robinToSidebarId: metaObserver.robinToSidebarId
                    )
                    guard !canonShortIds.contains(cid), seenAssistCanon.insert(cid).inserted else { continue }
                    let aliases = aliasReconnectSidebarIds(
                        for: cid,
                        watermarks: metaObserver.watermarksBySidebarId,
                        robinToSidebarId: metaObserver.robinToSidebarId
                    )
                    let byteSize = metaObserver.watermarksBySidebarId[cid]?.latestByteSize
                        ?? metaObserver.watermarksBySidebarId[rawCid]?.latestByteSize ?? 0
                    if !aliases.contains(where: { isRecentAllowSelfEcho(sidebarId: $0, byteSize: byteSize, now: loopNow) }) {
                        pendingAssistantReconnectConvIds.insert(cid)
                        pendingReconnectLastArmedAt[cid] = loopNow
                        for a in aliases {
                            lastRemoteReconnectInspect.removeValue(forKey: a)
                            deepLinkReconnectAttempts.removeValue(forKey: a)
                        }
                    }
                }
            }
        }
        let diagTriggers = diagTailer.poll(metaObserver: metaObserver, now: loopNow, force: nextTickDiagDirty)
        nextTickDiagDirty = false
        for cid in metaTriggers.union(diagTriggers) {
            pendingIdleWatchConvIds.insert(cid)
            inspectedIdleConv.removeValue(forKey: cid)
            inspectedFlagWatermark.removeValue(forKey: cid)
            inspectedWatchWatermark.removeValue(forKey: cid)
            unloadedRetryCount.removeValue(forKey: cid)
        }
        let curIgnoreSt = resolveIgnoreQuotaRuntimeState(now: loopNow)
        if prevIgnoreQuotaLogged != curIgnoreSt.enabled {
            if let wasIgnoring = prevIgnoreQuotaLogged {
                log("QUOTA_SWITCH 忽略限额热开关已切换为 \(curIgnoreSt.enabled ? "ON" : "OFF") (source=\(curIgnoreSt.source))")
                if wasIgnoring && !curIgnoreSt.enabled && (diagTailer.quotaMonitor.limited || loopNow < axQuotaLimitedUntil) {
                    log("LIMIT_PAUSE 忽略限额已关闭，立即补同步限额状态至派发队列")
                    syncDispatchQuotaState(exhausted: true, reason: "gemini_allow: ignore_quota turned off while over quota")
                    lastQuotaStateResyncAt = loopNow
                }
            }
            prevIgnoreQuotaLogged = curIgnoreSt.enabled
        }
        for (cid, ts) in pendingRemoteReconnectSince where loopNow.timeIntervalSince(ts) > 300.0 {
            pendingRemoteReconnectConvIds.remove(cid)
            pendingRemoteReconnectSince.removeValue(forKey: cid)
            if !pendingAssistantReconnectConvIds.contains(cid) {
                pendingReconnectLastArmedAt.removeValue(forKey: cid)
            }
        }
        for cid in pendingRemoteReconnectConvIds where pendingRemoteReconnectSince[cid] == nil {
            pendingRemoteReconnectSince[cid] = loopNow
        }
        for (cid, ts) in pendingAssistantReconnectSince where loopNow.timeIntervalSince(ts) > 300.0 {
            pendingAssistantReconnectConvIds.remove(cid)
            pendingAssistantReconnectSince.removeValue(forKey: cid)
            if !pendingRemoteReconnectConvIds.contains(cid) {
                pendingReconnectLastArmedAt.removeValue(forKey: cid)
            }
        }
        for cid in pendingAssistantReconnectConvIds where pendingAssistantReconnectSince[cid] == nil {
            pendingAssistantReconnectSince[cid] = loopNow
        }
        for ev in diagTailer.takeQuotaEvents() {
            switch ev {
            case .limited:
                if curIgnoreSt.enabled {
                    logQuotaIgnoreThrottled(reason: "over quota / modes disabled", now: loopNow)
                } else {
                    log("LIMIT_PAUSE 检测到限额（over quota / modes disabled），暂停所有自动重试与巡检")
                    syncDispatchQuotaState(exhausted: true, reason: "gemini_allow: over quota / modes disabled")
                    lastQuotaStateResyncAt = loopNow
                }
            case .recovered(let dur):
                axQuotaLimitedUntil = .distantPast
                lastQuotaStateResyncAt = .distantPast
                log(String(format: "LIMIT 限额已解除（持续约 %.0f 分钟），恢复自动重试与巡检", dur / 60.0))
                syncDispatchQuotaState(exhausted: false, reason: String(format: "gemini_allow: recovered after %.0fm", dur / 60.0))
                triggerPostQuotaAllowSweep(now: loopNow, reason: String(format: "diag_recovered_%.0fm", dur / 60.0))
                if limitResumeEnabled {
                    startLimitResumeEpoch(probe: false)
                }
            }
        }
        let curQuotaPausedForSweep = isQuotaPaused(now: loopNow)
        if shouldTriggerPostQuotaAllowSweep(wasQuotaPaused: wasQuotaPausedInDaemon, isQuotaPaused: curQuotaPausedForSweep) {
            triggerPostQuotaAllowSweep(now: loopNow, reason: "quota_state_cleared")
        }
        wasQuotaPausedInDaemon = curQuotaPausedForSweep
        if shouldResyncExhaustedQuotaState(
            isLimitedLocally: diagTailer.quotaMonitor.limited || loopNow < axQuotaLimitedUntil,
            ignoreQuotaEnabled: curIgnoreSt.enabled,
            externalQuotaExhausted: isExternalQuotaExhausted(now: loopNow),
            now: loopNow,
            lastResyncAt: lastQuotaStateResyncAt
        ) {
            log("LIMIT_PAUSE 检测到队列 quota 状态未锁定，补同步限额状态至派发队列")
            syncDispatchQuotaState(exhausted: true, reason: "gemini_allow: active over quota / modes disabled")
            lastQuotaStateResyncAt = loopNow
        }
        if limitResumeEnabled {
            if limitResumePending && loopNow > limitResumeUntil {
                limitResumePending = false
                log("LIMIT 恢复窗口结束 epoch=\(limitResumeEpoch) 续命=\(limitResumeSentThisEpoch)")
            }
            // 兜底：日志格式未命中时，按停滞会话定时探测（监控显示仍在限额时不探测）
            if !limitResumePending, !isQuotaPaused(now: loopNow),
               let oldest = limitStalled.values.min(),
               loopNow.timeIntervalSince(oldest) >= TimeInterval(limitResumeProbeSec),
               loopNow.timeIntervalSince(lastLimitProbe) >= TimeInterval(limitResumeProbeSec) {
                log("LIMIT probe：停滞会话超过 \(limitResumeProbeSec)s 未见恢复信号，执行一次探测")
                startLimitResumeEpoch(probe: true)
            }
        }
        let liveApps = targetApps()
        if !liveApps.isEmpty {
            hasSeenGeminiRunning = true
        } else if hasSeenGeminiRunning, !shouldYieldToDispatchOrStop() {
            if let crash = findLatestGeminiCrashReport(homeDir: home),
               crash.mtime > lastCrashRelaunchHandledMtime {
                recentCrashRelaunches = recentCrashRelaunches.filter { loopNow.timeIntervalSince($0) <= 1800.0 }
                let crashAge = loopNow.timeIntervalSince(crash.mtime)
                let sinceLastRelaunch = loopNow.timeIntervalSince(lastCrashRelaunchAttemptAt)
                if shouldAutoRelaunchAfterCrash(
                    enabled: autoRelaunchOnCrashEnabled,
                    hasSeenRunning: hasSeenGeminiRunning,
                    latestCrashAgeSec: crashAge,
                    recentRelaunchCount: recentCrashRelaunches.count,
                    timeSinceLastRelaunch: sinceLastRelaunch
                ) {
                    lastCrashRelaunchHandledMtime = crash.mtime
                    lastCrashRelaunchAttemptAt = loopNow
                    recentCrashRelaunches.append(loopNow)
                    let cname = URL(fileURLWithPath: crash.path).lastPathComponent
                    log("CRASH_RECOVERY：检测到 Gemini.app 崩溃 (\(cname))，后台自动重启恢复")
                    let openTask = Process()
                    openTask.executableURL = URL(fileURLWithPath: "/usr/bin/open")
                    openTask.arguments = ["-g", "-a", "Gemini"]
                    try? openTask.run()
                }
            }
        }
        for app in liveApps {
            let pid = app.processIdentifier
            let ax = AXUIElementCreateApplication(pid)
            AXUIElementSetMessagingTimeout(ax, 0.35)
            let (winsVal, winErr) = attrWithError(ax, "AXWindows")
            if winErr == .apiDisabled {
                log("WAIT 运行期间辅助功能权限失效（kAXErrorAPIDisabled），将于 15s 后重启进程重检")
                restartSelf(after: 15)
            }
            guard let wins = winsVal as? [AXUIElement] else { continue }
            let chatWins = wins.filter { isRealGeminiChatWindow($0) }
            // Fast modal sweep across ALL standalone AXDialog/AXSystemDialog windows and ALL chat windows' AXSheets
            if !shouldYieldToDispatchOrStop() {
                for mw in wins {
                    let mr = str(mw, "AXRole")
                    let msr = str(mw, "AXSubrole")
                    if isModalDialogWindowRoleAX(role: mr, subrole: msr) {
                        let dRes = tryResolveFolderOrPermissionDialogAX(in: mw, isSystemTCC: false, allowRejectionDismiss: false)
                        if dRes.acted {
                            log("PRESS[弹窗] [\(dRes.reason ?? "dialog")] -> \(dRes.label ?? "?")")
                        }
                    }
                }
                for cw in chatWins {
                    let sheets = collectFolderDialogCandidatesAX(in: cw, axApp: nil)
                    for sh in sheets {
                        let sRes = tryResolveFolderOrPermissionDialogAX(in: sh, isSystemTCC: false, allowRejectionDismiss: false)
                        if sRes.acted {
                            log("PRESS[弹窗] [\(sRes.reason ?? "sheet")] -> \(sRes.label ?? "?")")
                        }
                    }
                }
                let tccRes = sweepSystemTCCFolderDialogAX()
                if tccRes.acted {
                    log("PRESS[弹窗] [\(tccRes.reason ?? "tcc")] -> \(tccRes.label ?? "?")")
                }
            }
            let hasDedicatedSecondaryWin = dedicatedWorkerWindowEnabled && chatWins.count >= 2
            let daemonWins: [AXUIElement]
            if dedicatedWorkerWindowEnabled && chatWins.count > 2 {
                daemonWins = [chatWins[0], chatWins[chatWins.count - 1]]
            } else {
                daemonWins = chatWins
            }
            lastTickChatWinCount += daemonWins.count
            var didHealthRestart = false
            for (chatWinIdx, w) in daemonWins.enumerated() {
                if shouldYieldToDispatchOrStop() {
                    writePausedAck()
                    if !paused {
                        log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                        paused = true
                        if pausedStartedAt == nil { pausedStartedAt = Date() }
                    }
                    break
                }
                let isPrimaryProtectedWin = hasDedicatedSecondaryWin && (chatWinIdx == 0)
                let winTitlePre = normalizeSessionKey(str(w, "AXTitle"))
                let isGenericPre = winTitlePre.isEmpty || winTitlePre.caseInsensitiveCompare("Gemini") == .orderedSame
                let curSidPre = isGenericPre ? nil : metaObserver.titleKeyToSidebarId[winTitlePre]
                let isCurRemote = curSidPre.map { metaObserver.remoteSyncedSidebarIds.contains($0) } ?? false
                let periodicTextScan = (ticks % 5 == 0)
                    && (isGenericPre
                        || (autoContinueEnabled && isAutoContinueAllowedTitle(winTitlePre))
                        || (limitResumeEnabled && isLimitResumeAllowedTitle(winTitlePre))
                        || (isAutoTagRuntimeEnabled() && isAutoTagAllowedTitle(winTitlePre))
                        || (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(winTitlePre))
                        || (assistantReconnectEnabled && isAssistantReconnectAllowedTitle(winTitlePre))
                        || (remoteRestartEnabled && isRemoteRestartAllowedTitle(winTitlePre)))
                let resumeTextScan = limitResumeEnabled && limitResumePending && (isGenericPre || isLimitResumeAllowedTitle(winTitlePre))
                let allPendingReconnectIds = pendingRemoteReconnectConvIds.union(pendingAssistantReconnectConvIds)
                let curHadRemoteActivity = curSidPre.map { remoteActivityIds.contains($0) || completedAssistantIds.contains($0) } ?? false
                let reconnectActivityNow = (remoteReconnectEnabled || assistantReconnectEnabled || remoteRestartEnabled)
                    && (!allPendingReconnectIds.isEmpty && (isGenericPre || (curSidPre.map { allPendingReconnectIds.contains($0) } ?? false)))
                let pendingRestartReplyNow = (remoteRestartState.pendingReply != nil)
                let curRecentZombieClear = hasRecentZombieStopClear(for: curSidPre)
                let checkCurrentErrorText = periodicTextScan || resumeTextScan || reconnectActivityNow || pendingRestartReplyNow || curHadRemoteActivity || curRecentZombieClear
                let tScan0 = Date()
                let scan = scanWindow(
                    w,
                    collectFlags: !isPrimaryProtectedWin,
                    collectSelectionOnly: isPrimaryProtectedWin,
                    priorityConvIds: allPendingReconnectIds,
                    watchedPrevInProgress: pendingIdleWatchConvIds,
                    isRemoteSynced: isCurRemote,
                    allowUserStoppedReconnect: curRecentZombieClear,
                    checkErrorText: checkCurrentErrorText
                )
                if shouldYieldToDispatchOrStop() {
                    writePausedAck()
                    if !paused {
                        log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                        paused = true
                        if pausedStartedAt == nil { pausedStartedAt = Date() }
                    }
                    break
                }
                if scan.isSettingsWindow { continue }
                for (tk, cid) in scan.sidebarTitleMap {
                    metaObserver.titleKeyToSidebarId[tk] = cid
                    if scan.inProgressConvIds.contains(cid) {
                        autoTagIdleSince.removeValue(forKey: tk)
                    }
                }
                let nowLoop = Date()
                writeMgmtSessionsSnapshotIfNeeded(sidebarTitleMap: scan.sidebarTitleMap, metaObserver: metaObserver, now: nowLoop)
                for (_, _, name, _) in scan.autoTagIdleSessions {
                    let ak = normalizeSessionKey(name)
                    if !ak.isEmpty && autoTagIdleSince[ak] == nil {
                        autoTagIdleSince[ak] = nowLoop
                    }
                }

                let scanElapsed = Date().timeIntervalSince(tScan0)
                lastTickScanMaxSec = max(lastTickScanMaxSec, scanElapsed)
                scanTimeSum += scanElapsed
                scanNodesSum += scan.visited
                scanCount += 1
                appHealthMonitor.recordScan(durationSec: scanElapsed, timedOut: scan.timedOut)

                let now = Date()
                if !isPrimaryProtectedWin && (scan.usedVisibleRows || !scan.inProgressConvIds.isEmpty) {
                    let newlyIdle = previousInProgressConvIds.subtracting(scan.inProgressConvIds)
                    for cid in newlyIdle {
                        inspectedWatchWatermark.removeValue(forKey: cid)
                        if assistantReconnectEnabled {
                            pendingAssistantReconnectConvIds.insert(cid)
                            lastRemoteReconnectInspect.removeValue(forKey: cid)
                        }
                        if let lastInsp = inspectedIdleConv[cid], now.timeIntervalSince(lastInsp) < idleInspectCooldownSec {
                            continue
                        }
                        pendingIdleWatchConvIds.insert(cid)
                    }
                    for cid in scan.inProgressConvIds {
                        inspectedIdleConv.removeValue(forKey: cid)
                        inspectedFlagWatermark.removeValue(forKey: cid)
                        inspectedWatchWatermark.removeValue(forKey: cid)
                        unloadedRetryCount.removeValue(forKey: cid)
                        pendingIdleWatchConvIds.remove(cid)
                    }
                    previousInProgressConvIds = scan.inProgressConvIds
                }

                let winTitle = str(w, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
                let rawNormTitle = normalizeSessionKey(winTitle)
                let normTitle = (rawNormTitle.isEmpty || rawNormTitle.caseInsensitiveCompare("Gemini") == .orderedSame)
                    ? scan.selectedSidebarTitle
                    : rawNormTitle
                let curKey = normTitle.isEmpty ? "window:\(pid)" : normTitle
                let curSid = scan.selectedSidebarId ?? (normTitle.isEmpty ? nil : metaObserver.titleKeyToSidebarId[normTitle])

                // 0.5) 若存在重启后的待发送回报消息，优先切回触发会话并发送确认
                if remoteRestartState.pendingReply != nil {
                    if shouldYieldToDispatchOrStop() {
                        writePausedAck()
                        if !paused {
                            log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                            paused = true
                            if pausedStartedAt == nil { pausedStartedAt = Date() }
                        }
                        break
                    }
                    if tryDeliverPendingRestartReply(ax: ax, window: w, scan: scan, pid: pid, curKey: curKey, curSid: curSid) {
                        continue
                    }
                }

                if checkCurrentErrorText { noteLimitStall(scan, key: curKey) }

                // 1) 当前会话先找允许按钮。
                if !scan.allowButtons.isEmpty {
                    if shouldYieldToDispatchOrStop() {
                        writePausedAck()
                        if !paused {
                            log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                            paused = true
                            if pausedStartedAt == nil { pausedStartedAt = Date() }
                        }
                        break
                    }
                    if pressButtons(scan.allowButtons, pid: pid, tag: "当前") {
                        let pressedAt = Date()
                        lastTickHadAction = true
                        lastBurstUntil = pressedAt.addingTimeInterval(10.0)
                        if let sid = curSid, !sid.isEmpty {
                            lastAllowPressByConvId[sid] = pressedAt
                        } else {
                            lastAnyAllowPressAt = pressedAt
                        }
                        continueAttempts.removeValue(forKey: curKey)
                        assistantReconnectAttempts.removeValue(forKey: curKey)
                        autoTagIdleSince.removeValue(forKey: curKey)
                        continue
                    }
                }

                // 1.1) 备份上限阻断卡片自动放行（仅点击包含备份上限或 settings/tasks 特征的卡片内「继续」按钮）。
                if autoDismissBackupLimitEnabled, !shouldYieldToDispatchOrStop(),
                   (lastBackupDismissByPid[pid].map { now.timeIntervalSince($0) >= 10.0 } ?? true),
                   let backupBtn = findBackupLimitContinueButton(in: w) {
                    lastBackupDismissByPid[pid] = now
                    let bErr = AXUIElementPerformAction(backupBtn, "AXPress" as CFString)
                    log("BACKUP_LIMIT_DISMISS [pid=\(pid)] [\(curKey.prefix(40))] -> \(bErr == .success ? "ok" : "err(\(bErr.rawValue))")")
                    if bErr == .success {
                        continue
                    }
                }

                // 1.2) 性能退化 / 连续 AX 超时自愈后台重启（仅在无派发任务且冷却期外触发）。
                let appUptimeSec = app.launchDate.map { now.timeIntervalSince($0) }
                let hasActiveWork = scan.isStreaming || !scan.inProgressConvIds.isEmpty || hasUserDraft(scan) || !scan.allowButtons.isEmpty || !pendingRemoteReconnectConvIds.isEmpty || !pendingAssistantReconnectConvIds.isEmpty || remoteRestartState.pendingReply != nil
                let (shouldHealthRestart, healthReason) = appHealthMonitor.evaluateRestart(
                    now: now,
                    appUptimeSec: appUptimeSec,
                    hasActiveWork: hasActiveWork,
                    dispatchBusy: isDispatchQueueBusy() || shouldYieldToDispatchOrStop()
                )
                if shouldHealthRestart {
                    log("HEALTH_RESTART [pid=\(pid)] \(healthReason) -> background relaunch")
                    appHealthMonitor.markRestarted(at: now)
                    _ = restartGeminiApplication(reason: "health:\(healthReason)", backgroundLaunch: true)
                    didHealthRestart = true
                    break
                }

                // 1.5) 当前会话无允许按钮：优先查对话触发重启 Gemini，再查手机远程重连 [管理] Tab，最后查断连/报错与 [Auto] 标签空闲自动恢复。
                if scan.isStreaming {
                    autoTagIdleSince.removeValue(forKey: curKey)
                    if let att = continueAttempts[curKey], Date().timeIntervalSince(att.lastTime) > 120 {
                        continueAttempts.removeValue(forKey: curKey)
                    }
                    if checkCurrentErrorText,
                       hasZombieStreamStopCandidate(
                           latestAssistantHasCompletedFooter: scan.latestAssistantHasCompletedFooter,
                           streamingAssistantReconnectReason: scan.streamingAssistantReconnectReason
                       ),
                       !hasUserDraft(scan) {
                        let zRes = tryClearZombieStreamAndReconnect(
                            window: w,
                            scan: scan,
                            pid: pid,
                            sessionKey: curKey,
                            sidebarId: curSid,
                            tag: "当前",
                            now: now
                        )
                        if zRes.sent {
                            if let sid = curSid {
                                let wm = metaObserver.reconnectWatermarkToken(for: sid) ?? metaObserver.watermarkToken(for: sid) ?? "zombie_cleared"
                                clearPendingReconnectAliases(for: sid, markWatermark: wm, markInspectNow: Date())
                            }
                            continue
                        }
                    }
                } else {
                    if checkCurrentErrorText, remoteRestartEnabled, isRemoteRestartAllowedTitle(curKey),
                       !hasUserDraft(scan) {
                        if tryRemoteRestart(window: w, scan: scan, pid: pid, sessionKey: curKey, sidebarId: curSid, tag: "当前") {
                            break
                        }
                    }
                    if checkCurrentErrorText, !hasUserDraft(scan), isProtectedMgmtTitle(curKey) {
                        if tryMgmtRelayChatTrigger(window: w, scan: scan, pid: pid, sessionKey: curKey, sidebarId: curSid, tag: "当前") {
                            continue
                        }
                    }
                    if checkCurrentErrorText, (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(curKey)) || (assistantReconnectEnabled && isAssistantReconnectAllowedTitle(curKey)),
                       !scan.hasDenyError, !hasUserDraft(scan) {
                        let canonCurSid = curSid.map {
                            canonicalReconnectSidebarId($0, watermarks: metaObserver.watermarksBySidebarId, robinToSidebarId: metaObserver.robinToSidebarId)
                        }
                        let curAliases = canonCurSid.map {
                            aliasReconnectSidebarIds(for: $0, watermarks: metaObserver.watermarksBySidebarId, robinToSidebarId: metaObserver.robinToSidebarId)
                        } ?? []
                        let hasPendingRec = canonCurSid.map { sid in
                            curAliases.contains(where: {
                                pendingRemoteReconnectConvIds.contains($0) || pendingAssistantReconnectConvIds.contains($0)
                            }) || metaObserver.shouldInspectForReconnect(sidebarId: sid, hasUnreadBadge: false, lastInspectedWatermark: inspectedReconnectWatermark[sid])
                        } ?? false
                        if hasPendingRec, let sb = scan.scrollToBottomButton {
                            let sErr = AXUIElementPerformAction(sb, "AXPress" as CFString)
                            log("  SCROLL_BOTTOM[当前重连] -> \(sErr == .success ? "ok" : "err(\(sErr.rawValue))")")
                            if let sid = canonCurSid {
                                let nextUnloaded = (remoteReconnectUnloadedRetry[sid] ?? 0) + 1
                                remoteReconnectUnloadedRetry[sid] = nextUnloaded
                                lastRemoteReconnectInspect[sid] = now
                                if nextUnloaded >= 5 {
                                    let wm = metaObserver.reconnectWatermarkToken(for: sid) ?? metaObserver.watermarkToken(for: sid) ?? "cur_inspected"
                                    clearPendingReconnectAliases(for: sid, markWatermark: wm, markInspectNow: now)
                                }
                            }
                            Thread.sleep(forTimeInterval: 0.65)
                            continue
                        }
                        let userRecOutcome: ReconnectAttemptOutcome = (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(curKey))
                            ? tryRemoteReconnect(window: w, scan: scan, pid: pid, sessionKey: curKey, sidebarId: canonCurSid, tag: "当前")
                            : .noTrigger
                        let assistRecOutcome: ReconnectAttemptOutcome = (!userRecOutcome.didSend && assistantReconnectEnabled && isAssistantReconnectAllowedTitle(curKey))
                            ? tryAssistantReconnect(window: w, scan: scan, pid: pid, sessionKey: curKey, sidebarId: canonCurSid, tag: "当前")
                            : .noTrigger
                        let didReconnectNow = userRecOutcome.didSend || assistRecOutcome.didSend
                        let hadTransientFail = userRecOutcome.isTransientFailure || assistRecOutcome.isTransientFailure
                        let hadCooldownHold = userRecOutcome.isCooldownSuppressed || assistRecOutcome.isCooldownSuppressed
                        if let sid = canonCurSid {
                            let expectsAssist = curAliases.contains(where: { pendingAssistantReconnectConvIds.contains($0) })
                                && !curAliases.contains(where: { pendingRemoteReconnectConvIds.contains($0) })
                            let curReady = isReconnectInspectContentReady(
                                matchedTarget: true,
                                hasComposerInput: scan.composerInput != nil,
                                hasScrollToBottom: scan.scrollToBottomButton != nil,
                                hasDenyError: scan.hasDenyError,
                                latestUserText: scan.latestUserText,
                                latestAssistantText: scan.latestAssistantText,
                                textRowsChecked: scan.textRowsChecked,
                                assistantReconnectReason: scan.assistantReconnectReason,
                                expectsAssistantTurn: expectsAssist
                            )
                            let armedAtCur = curAliases.compactMap { pendingReconnectLastArmedAt[$0] }.max()
                            let deferClear = !didReconnectNow
                                && !hadTransientFail
                                && scan.assistantReconnectReason == nil
                                && shouldDeferClearingCurrentWindowReconnect(
                                    hasPendingRec: hasPendingRec,
                                    armedAt: armedAtCur,
                                    now: now
                                )
                            if hadCooldownHold {
                                lastRemoteReconnectInspect[sid] = now
                            } else if !hadTransientFail && !deferClear && (didReconnectNow || curReady) {
                                if hasPendingRec && !didReconnectNow {
                                    let curAssistTailDbg = (scan.assistantReconnectReason == nil && !scan.latestAssistantText.isEmpty)
                                        ? " assistTail=[\(scan.latestAssistantText.replacingOccurrences(of: "\n", with: " ").suffix(50))]"
                                        : ""
                                    log("  重连巡检结果[当前] [\(curKey.prefix(40))] streaming=\(scan.isStreaming) deny=\(scan.hasDenyError) latestUser=[\(scan.latestUserText.replacingOccurrences(of: "\n", with: " ").prefix(40))] assistCue=[\(scan.assistantReconnectReason ?? "none")] scrollBtn=\(scan.scrollToBottomButton != nil) textRows=\(scan.textRowsChecked)\(curAssistTailDbg)")
                                }
                                let wm = metaObserver.reconnectWatermarkToken(for: sid) ?? metaObserver.watermarkToken(for: sid) ?? "cur_inspected"
                                clearPendingReconnectAliases(for: sid, markWatermark: wm, markInspectNow: now)
                            } else if hasPendingRec || hadTransientFail {
                                let nextUnloaded = (remoteReconnectUnloadedRetry[sid] ?? 0) + 1
                                remoteReconnectUnloadedRetry[sid] = nextUnloaded
                                lastRemoteReconnectInspect[sid] = now
                                if scan.composerInput == nil
                                    && scan.textRowsChecked == 0
                                    && scan.latestUserText.isEmpty
                                    && !scan.isStreaming
                                    && !scan.hasDenyError {
                                    let isRemotePend = curAliases.contains(where: { pendingRemoteReconnectConvIds.contains($0) })
                                    let isAssistPend = curAliases.contains(where: { pendingAssistantReconnectConvIds.contains($0) })
                                    let wmTok = metaObserver.reconnectWatermarkToken(for: sid)
                                        ?? metaObserver.watermarkToken(for: sid)
                                        ?? "blank:\(Int(now.timeIntervalSince1970 / 300))"
                                    if shouldAutoRestartGeminiForStuckReconnect(
                                        enabled: (remoteReconnectEnabled || assistantReconnectEnabled) && stuckReconnectAutoRestartEnabled,
                                        kind: .blankZeroState,
                                        isRemotePending: isRemotePend,
                                        isAssistantPending: isAssistPend,
                                        isTerminalTitle: isTerminalArchivedSessionTitle(curKey),
                                        isAllowedTitle: isRemoteReconnectAllowedTitle(curKey) || isAssistantReconnectAllowedTitle(curKey),
                                        failureCount: nextUnloaded,
                                        threshold: stuckReconnectBlankThreshold,
                                        watermarkToken: wmTok,
                                        lastRestartedWatermark: stuckReconnectRestartedWatermark[sid],
                                        now: now,
                                        lastGlobalRestartAt: lastStuckReconnectRestartAt,
                                        remoteRestartLastEpoch: remoteRestartState.lastRestartEpoch,
                                        globalCooldownSec: TimeInterval(stuckReconnectRestartCooldownSec),
                                        dispatchBusy: isDispatchQueueBusy() || shouldYieldToDispatchOrStop()
                                    ) {
                                        _ = triggerStuckReconnectRestart(
                                            cid: sid,
                                            title: curKey,
                                            reason: "cur_blank_zerostate",
                                            watermarkToken: wmTok,
                                            now: now
                                        )
                                        didHealthRestart = true
                                        break
                                    }
                                }
                                if nextUnloaded >= 5 {
                                    let wm = metaObserver.reconnectWatermarkToken(for: sid) ?? metaObserver.watermarkToken(for: sid) ?? "cur_inspected"
                                    clearPendingReconnectAliases(for: sid, markWatermark: wm, markInspectNow: now)
                                }
                            }
                        }
                        if didReconnectNow {
                            continue
                        }
                    }
                    let recentlyAssistantReconnected = assistantReconnectAttempts[curKey].map { now.timeIntervalSince($0.lastTime) < TimeInterval(assistantReconnectCooldownSec) } ?? false
                    if checkCurrentErrorText && scan.errorReason == nil {
                        if let att = continueAttempts[curKey], Date().timeIntervalSince(att.lastTime) > 120 {
                            continueAttempts.removeValue(forKey: curKey)
                        }
                    } else if checkCurrentErrorText, !recentlyAssistantReconnected, !isQuotaPaused(now: now), tryAutoContinue(window: w, scan: scan, pid: pid, sessionKey: curKey, tag: "当前") {
                        autoTagIdleSince.removeValue(forKey: curKey)
                        continue
                    }
                    if checkCurrentErrorText, isAutoTagRuntimeEnabled(), !scan.hasDenyError, !isQuotaPaused(now: now),
                       !hasUserDraft(scan), isAutoTagAllowedTitle(curKey) {
                        if autoTagIdleSince[curKey] == nil { autoTagIdleSince[curKey] = now }
                        if now.timeIntervalSince(autoTagIdleSince[curKey]!) >= TimeInterval(autoTagSettleSec),
                           scan.composerInput != nil, scan.textRowsChecked > 0,
                           tryAutoContinue(window: w, scan: scan, pid: pid, sessionKey: curKey, tag: "当前", mode: .autoTag) {
                            continue
                        }
                    }
                }

                // 主窗口（Window #0）保护红线：当已有常驻后台副窗口时，主窗口严禁执行任何跨会话侧边栏切换！
                if isPrimaryProtectedWin {
                    continue
                }

                func ensureSecondaryWorkerBeforeCrossChatJump() -> Bool {
                    guard dedicatedWorkerWindowEnabled,
                          chatWins.count == 1,
                          !isDispatchQueueBusy(),
                          now.timeIntervalSince(lastWorkerWindowSpawnAttempt) >= 60.0 else {
                        return false
                    }
                    lastWorkerWindowSpawnAttempt = now
                    return tryOpenDedicatedWorkerWindow(axApp: ax, pid: pid)
                }

                // 1.8) 后台侧边栏事件驱动远程重启与任意对话远程重连（彻底废除 45s 定时盲扫，仅由 SQLite 新短用户回合、云端同步回复或未巡检新角标驱动）。
                let frontBidCross = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
                let geminiFrontCross = (frontBidCross == (app.bundleIdentifier ?? "")) || targetBundleIds.contains(frontBidCross)
                let blockCrossChatByDraft = shouldBlockCrossChatForDraft(
                    hasDraft: hasUserDraft(scan),
                    isSelectedExistingConversation: curSid != nil,
                    isGeminiFrontmost: geminiFrontCross,
                    userHIDIdleSec: currentUserHIDIdleSeconds()
                )
                if (remoteReconnectEnabled || assistantReconnectEnabled || remoteRestartEnabled), !blockCrossChatByDraft {
                    var selectedReconnect: (prio: Int, oldest: Date, el: AXUIElement, cid: String, name: String, rk: String, hasBadge: Bool)? = nil
                    for (el, cid, name, _) in scan.remoteReconnectSessions {
                        let rk = normalizeSessionKey(name)
                        guard !rk.isEmpty, rk != curKey else {
                            continue
                        }
                        let isTerminalChat = isTerminalArchivedSessionTitle(name)
                        if isTerminalChat {
                            clearPendingReconnectAliases(for: cid, clearRemote: false, clearAssistant: true)
                        }
                        let canRestartHere = remoteRestartEnabled
                            && isRemoteRestartAllowedTitle(name)
                            && !isRestartInGlobalCooldown(state: remoteRestartState, nowEpoch: now.timeIntervalSince1970)
                        let canReconnectHere = (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(name)
                            && (reconnectAttempts[rk].map { now.timeIntervalSince($0) >= TimeInterval(remoteReconnectCooldownSec) } ?? true))
                            || (assistantReconnectEnabled && isAssistantReconnectAllowedTitle(name)
                                && (assistantReconnectAttempts[rk].map { now.timeIntervalSince($0.lastTime) >= TimeInterval(assistantReconnectCooldownSec) } ?? true))
                        guard canRestartHere || canReconnectHere else {
                            continue
                        }
                        let aliases = aliasReconnectSidebarIds(
                            for: cid,
                            watermarks: metaObserver.watermarksBySidebarId,
                            robinToSidebarId: metaObserver.robinToSidebarId
                        )
                        let byteSize = metaObserver.watermarksBySidebarId[cid]?.latestShortUserByteSize
                            ?? metaObserver.watermarksBySidebarId[cid]?.latestByteSize ?? 0
                        if aliases.contains(where: { isRecentAllowSelfEcho(sidebarId: $0, byteSize: byteSize, now: now) }) {
                            let wm = metaObserver.reconnectWatermarkToken(for: cid) ?? metaObserver.watermarkToken(for: cid)
                            clearPendingReconnectAliases(for: cid, clearRemote: true, clearAssistant: false, markWatermark: wm)
                            continue
                        }
                        let rowInProgress = isSidebarInProgress(name)
                        let rowSqlIdle = sqlIdleSecondsForSidebarId(cid, now: now)
                        let isMgmtRow = isProtectedMgmtTitle(name)
                        let hasShortTurnEvent = aliases.contains(where: { pendingRemoteReconnectConvIds.contains($0) })
                        let allowInProgAssist = !rowInProgress || (isMgmtRow && (rowSqlIdle ?? 0) >= 45.0)
                        let hasAssistWakeupEvent = assistantReconnectEnabled && !isTerminalChat && allowInProgAssist && isAssistantReconnectAllowedTitle(name)
                            && aliases.contains(where: { pendingAssistantReconnectConvIds.contains($0) })
                        let hasBadge = continueWatchBadges.contains(where: { name.contains($0) })
                        let watermarkEligible = metaObserver.shouldInspectForReconnect(
                            sidebarId: cid,
                            hasUnreadBadge: hasBadge,
                            lastInspectedWatermark: inspectedReconnectWatermark[cid]
                        )
                        let lastInsp = lastRemoteReconnectInspect[cid]

                        let unloadCount = remoteReconnectUnloadedRetry[cid] ?? 0
                        let deferSec: TimeInterval = rowInProgress ? 30.0 : (unloadCount > 0 ? (hasShortTurnEvent ? 10.0 : 20.0) : 2.5)
                        let recentStreamDefer = lastInsp.map { now.timeIntervalSince($0) < deferSec } ?? false
                        let prio = selectCrossWindowReconnectPriority(
                            rowInProgress: rowInProgress,
                            isTerminalChat: isTerminalChat,
                            hasShortTurnEvent: hasShortTurnEvent,
                            hasAssistWakeupEvent: hasAssistWakeupEvent,
                            watermarkEligible: watermarkEligible,
                            hasBadge: hasBadge,
                            hasReconnectWatermark: metaObserver.reconnectWatermarkToken(for: cid) != nil,
                            recentStreamDefer: recentStreamDefer,
                            isProtectedMgmt: isMgmtRow,
                            sqlIdleSec: rowSqlIdle
                        )
                        guard let p = prio else { continue }
                        let ts = lastInsp ?? .distantPast
                        if let cur = selectedReconnect {
                            if p < cur.prio || (p == cur.prio && ts < cur.oldest) {
                                selectedReconnect = (p, ts, el, cid, name, rk, hasBadge)
                            }
                        } else {
                            selectedReconnect = (p, ts, el, cid, name, rk, hasBadge)
                        }
                    }

                    if let target = selectedReconnect,
                       now >= postResumeSettleUntil,
                       canPerformCrossChatSwitch(now: now, lastSwitchAt: lastCrossChatSwitchAt, minGapSec: target.prio == 0 ? max(minCrossChatSwitchGapSec, 3.0) : max(minCrossChatSwitchGapSec, 4.0)) {
                        if shouldYieldToDispatchOrStop() {
                            writePausedAck()
                            if !paused {
                                log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                                paused = true
                                if pausedStartedAt == nil { pausedStartedAt = Date() }
                            }
                            break
                        }
                        if ensureSecondaryWorkerBeforeCrossChatJump() {
                            break
                        }
                        lastCrossChatSwitchAt = Date()
                        lastTickHadAction = true
                        let curWinTitle = str(w, "AXTitle").replacingOccurrences(of: "\n", with: " ")
                        let alreadySelected = isReconnectTargetAlreadySelectedInWindow(
                            targetCid: target.cid,
                            targetRk: target.rk,
                            selectedSidebarId: scan.selectedSidebarId,
                            windowTitle: curWinTitle
                        )
                        if alreadySelected {
                            log("RECONNECT 事件巡检 [\(target.name.prefix(50))] prio=\(target.prio)（当前窗口已选中目标，跳过侧边栏 AXPress）")
                        } else {
                            log("RECONNECT 事件巡检 [\(target.name.prefix(50))] prio=\(target.prio)")
                            let rjr = pressSidebarRowWithRelocate(target.el, sidebarId: target.cid, in: w, logLabel: "巡检")
                            if rjr == .invalidUIElement {
                                continue
                            }
                        }
                        let (recWin, recRescan, recHitAllow, recAborted) = rescanAfterSwitch(
                            ax: ax,
                            fallbackWindow: w,
                            pid: pid,
                            tag: "重连巡检",
                            delaysMs: alreadySelected ? [150, 500, 900] : [max(switchWaitMs, 650), 750, 1000, 1250],
                            deadline: Date().addingTimeInterval(7.5),
                            isRemoteSynced: metaObserver.remoteSyncedSidebarIds.contains(target.cid),
                            allowUserStoppedReconnect: hasRecentZombieStopClear(for: target.cid),
                            allowEarlyContinue: false,
                            stopOnContentLoaded: true
                        )
                        if recAborted {
                            break
                        }
                        var loadedRec = recHitAllow
                        if recHitAllow {
                            let pressedAt = Date()
                            lastBurstUntil = pressedAt.addingTimeInterval(10.0)
                            if !target.cid.isEmpty {
                                lastAllowPressByConvId[target.cid] = pressedAt
                            } else {
                                lastAnyAllowPressAt = pressedAt
                            }
                        }
                        var stillStreamingRec = false
                        var zombieStreamingPending = false
                        var streamingUserTriggeredReconnect = false
                        var didRestartApp = false
                        var hadTransientSendFail = false
                        var hadCooldownHold = false
                        var recMatchedTarget = false
                        var recComposerInputNil = false
                        var recTextRowsChecked = 0
                        var recLatestUserTextEmpty = true
                        var recHasDenyError = false
                        let targetAliasesRec = aliasReconnectSidebarIds(
                            for: target.cid,
                            watermarks: metaObserver.watermarksBySidebarId,
                            robinToSidebarId: metaObserver.robinToSidebarId
                        )
                        let targetHasRemotePending = targetAliasesRec.contains(where: { pendingRemoteReconnectConvIds.contains($0) })
                        let targetHasAssistPending = targetAliasesRec.contains(where: { pendingAssistantReconnectConvIds.contains($0) })
                        if !recHitAllow, let wr = recRescan, let ww = recWin {
                            stillStreamingRec = wr.isStreaming
                            if wr.isStreaming {
                                streamingUserTriggeredReconnect = matchRemoteReconnectTrigger(
                                    latestUserText: wr.latestUserText,
                                    latestUserIdent: wr.latestUserIdent
                                ) != nil
                            }
                            let wt = str(ww, "AXTitle").replacingOccurrences(of: "\n", with: " ")
                            let matchedTarget = isSwitchTargetMatched(
                                targetCid: target.cid,
                                targetRk: target.rk,
                                windowTitle: wt,
                                selectedSidebarId: wr.selectedSidebarId,
                                selectedSidebarTitle: wr.selectedSidebarTitle
                            )
                            recMatchedTarget = matchedTarget
                            recComposerInputNil = (wr.composerInput == nil)
                            recTextRowsChecked = wr.textRowsChecked
                            recLatestUserTextEmpty = wr.latestUserText.isEmpty
                            recHasDenyError = wr.hasDenyError
                            let expectsAssist = pendingAssistantReconnectConvIds.contains(target.cid) && !pendingRemoteReconnectConvIds.contains(target.cid)
                            loadedRec = isReconnectInspectContentReady(
                                matchedTarget: matchedTarget,
                                hasComposerInput: wr.composerInput != nil,
                                hasScrollToBottom: wr.scrollToBottomButton != nil,
                                hasDenyError: wr.hasDenyError,
                                latestUserText: wr.latestUserText,
                                latestAssistantText: wr.latestAssistantText,
                                textRowsChecked: wr.textRowsChecked,
                                assistantReconnectReason: wr.assistantReconnectReason,
                                expectsAssistantTurn: expectsAssist
                            )
                            let assistTailDbg = (wr.assistantReconnectReason == nil && !wr.latestAssistantText.isEmpty)
                                ? " assistTail=[\(wr.latestAssistantText.replacingOccurrences(of: "\n", with: " ").suffix(50))]"
                                : ""
                            log("  重连巡检结果 [\(wt.prefix(40))] matched=\(matchedTarget) streaming=\(wr.isStreaming) deny=\(wr.hasDenyError) latestUser=[\(wr.latestUserText.replacingOccurrences(of: "\n", with: " ").prefix(40))] assistCue=[\(wr.assistantReconnectReason ?? "none")] input=\(wr.composerInput != nil) scrollBtn=\(wr.scrollToBottomButton != nil) textRows=\(wr.textRowsChecked)\(assistTailDbg)")
                            if !matchedTarget {
                                log("  重连巡检切窗未命中目标：当前=[\(wt.prefix(40))] selSid=\(wr.selectedSidebarId ?? "nil") 目标=[\(target.name.prefix(40))] cid=\(target.cid.prefix(24))，跳过发送并保留 pending 重试")
                            } else if wr.isStreaming {
                                if hasZombieStreamStopCandidate(
                                    latestAssistantHasCompletedFooter: wr.latestAssistantHasCompletedFooter,
                                    streamingAssistantReconnectReason: wr.streamingAssistantReconnectReason
                                ) {
                                    let zRes = tryClearZombieStreamAndReconnect(
                                        window: ww,
                                        scan: wr,
                                        pid: pid,
                                        sessionKey: target.rk,
                                        sidebarId: target.cid,
                                        tag: "巡检后",
                                        now: Date()
                                    )
                                    if zRes.sent {
                                        stillStreamingRec = false
                                        loadedRec = true
                                    } else {
                                        zombieStreamingPending = true
                                    }
                                }
                            } else {
                                if remoteRestartEnabled && isRemoteRestartAllowedTitle(target.rk),
                                   tryRemoteRestart(window: ww, scan: wr, pid: pid, sessionKey: target.rk, sidebarId: target.cid, tag: "巡检后") {
                                    didRestartApp = true
                                } else if isProtectedMgmtTitle(target.rk),
                                          tryMgmtRelayChatTrigger(window: ww, scan: wr, pid: pid, sessionKey: target.rk, sidebarId: target.cid, tag: "巡检后") {
                                    continue
                                } else {
                                    let userOutcome: ReconnectAttemptOutcome = (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(target.rk) && !wr.hasDenyError)
                                        ? tryRemoteReconnect(window: ww, scan: wr, pid: pid, sessionKey: target.rk, sidebarId: target.cid, tag: "巡检后")
                                        : .noTrigger
                                    if userOutcome.isCooldownSuppressed {
                                        hadCooldownHold = true
                                    }
                                    if !userOutcome.didSend && assistantReconnectEnabled && isAssistantReconnectAllowedTitle(target.rk) && !wr.hasDenyError {
                                        let assistOutcome = tryAssistantReconnect(window: ww, scan: wr, pid: pid, sessionKey: target.rk, sidebarId: target.cid, tag: "巡检后")
                                        if assistOutcome.isCooldownSuppressed {
                                            hadCooldownHold = true
                                        }
                                        if userOutcome.isTransientFailure || assistOutcome.isTransientFailure {
                                            hadTransientSendFail = true
                                        }
                                    } else if userOutcome.isTransientFailure {
                                        hadTransientSendFail = true
                                    }
                                }
                            }
                        } else if !recHitAllow {
                            log("  重连巡检结果 [\(target.name.prefix(40))] rescan=nil")
                        }
                        if hadTransientSendFail {
                            loadedRec = false
                        }
                        if didRestartApp {
                            clearPendingReconnectAliases(for: target.cid, clearRemote: true, clearAssistant: true)
                            break
                        }
                        if stillStreamingRec {
                            if zombieStreamingPending {
                                let canonCid = canonicalReconnectSidebarId(
                                    target.cid,
                                    watermarks: metaObserver.watermarksBySidebarId,
                                    robinToSidebarId: metaObserver.robinToSidebarId
                                )
                                lastRemoteReconnectInspect[canonCid] = Date()
                            } else {
                                // 正在流式输出的会话绝不滞留助手重连待办，避免高频乒乓巡检
                                clearPendingReconnectAliases(for: target.cid, clearRemote: false, clearAssistant: true, markInspectNow: Date())
                                if !streamingUserTriggeredReconnect {
                                    let wm = metaObserver.reconnectWatermarkToken(for: target.cid) ?? metaObserver.watermarkToken(for: target.cid) ?? (target.hasBadge ? "badge_unmapped" : "inspected")
                                    clearPendingReconnectAliases(for: target.cid, clearRemote: true, clearAssistant: false, markWatermark: wm)
                                }
                            }
                        } else if hadCooldownHold {
                            lastRemoteReconnectInspect[target.cid] = Date()
                        } else if loadedRec {
                            let wm = metaObserver.reconnectWatermarkToken(for: target.cid) ?? metaObserver.watermarkToken(for: target.cid) ?? (target.hasBadge ? "badge_unmapped" : "inspected")
                            clearPendingReconnectAliases(for: target.cid, markWatermark: wm, markInspectNow: Date())
                        } else {
                            let nextUnloaded = (remoteReconnectUnloadedRetry[target.cid] ?? 0) + 1
                            remoteReconnectUnloadedRetry[target.cid] = nextUnloaded
                            lastRemoteReconnectInspect[target.cid] = Date()
                            if recMatchedTarget
                                && recComposerInputNil
                                && recTextRowsChecked == 0
                                && recLatestUserTextEmpty
                                && !stillStreamingRec
                                && !recHasDenyError {
                                let canonCid = canonicalReconnectSidebarId(
                                    target.cid,
                                    watermarks: metaObserver.watermarksBySidebarId,
                                    robinToSidebarId: metaObserver.robinToSidebarId
                                )
                                let wmTok = metaObserver.reconnectWatermarkToken(for: canonCid)
                                    ?? metaObserver.watermarkToken(for: canonCid)
                                    ?? "blank:\(Int(Date().timeIntervalSince1970 / 300))"
                                if shouldAutoRestartGeminiForStuckReconnect(
                                    enabled: (remoteReconnectEnabled || assistantReconnectEnabled) && stuckReconnectAutoRestartEnabled,
                                    kind: .blankZeroState,
                                    isRemotePending: targetHasRemotePending,
                                    isAssistantPending: targetHasAssistPending,
                                    isTerminalTitle: isTerminalArchivedSessionTitle(target.rk),
                                    isAllowedTitle: isRemoteReconnectAllowedTitle(target.rk) || isAssistantReconnectAllowedTitle(target.rk),
                                    failureCount: nextUnloaded,
                                    threshold: stuckReconnectBlankThreshold,
                                    watermarkToken: wmTok,
                                    lastRestartedWatermark: stuckReconnectRestartedWatermark[canonCid],
                                    now: Date(),
                                    lastGlobalRestartAt: lastStuckReconnectRestartAt,
                                    remoteRestartLastEpoch: remoteRestartState.lastRestartEpoch,
                                    globalCooldownSec: TimeInterval(stuckReconnectRestartCooldownSec),
                                    dispatchBusy: isDispatchQueueBusy() || shouldYieldToDispatchOrStop()
                                ) {
                                    _ = triggerStuckReconnectRestart(
                                        cid: canonCid,
                                        title: target.rk,
                                        reason: "blank_zerostate",
                                        watermarkToken: wmTok,
                                        now: Date()
                                    )
                                    didHealthRestart = true
                                    break
                                }
                            }
                            let maxUnloaded = reconnectMaxUnloadedRetries(
                                prio: target.prio,
                                matchedTarget: recMatchedTarget,
                                textRowsChecked: recTextRowsChecked,
                                latestUserTextEmpty: recLatestUserTextEmpty,
                                isStreaming: stillStreamingRec,
                                hasDenyError: recHasDenyError
                            )
                            if nextUnloaded >= maxUnloaded {
                                let wm = metaObserver.reconnectWatermarkToken(for: target.cid) ?? metaObserver.watermarkToken(for: target.cid) ?? (target.hasBadge ? "badge_unmapped" : "inspected")
                                clearPendingReconnectAliases(for: target.cid, markWatermark: wm)
                            }
                        }
                        continue
                    } else if selectedReconnect == nil,
                              now >= postResumeSettleUntil,
                              canPerformCrossChatSwitch(now: now, lastSwitchAt: lastCrossChatSwitchAt, minGapSec: max(minCrossChatSwitchGapSec, 4.0)),
                              !shouldYieldToDispatchOrStop() {
                        let pendingAll = pendingRemoteReconnectConvIds.union(pendingAssistantReconnectConvIds)
                        let visibleCids = Set(scan.remoteReconnectSessions.map { $0.1 })
                        let curPos = readSidebarScrollPos(in: w) ?? 0.0
                        if curPos > 0.02,
                           let offscreenCid = shouldScrollSidebarForPendingReconnect(
                               selectedReconnectNil: true,
                               pendingCids: pendingAll,
                               visibleCids: visibleCids,
                               currentSid: curSid,
                               lastScrollByCid: lastSidebarScrollForReconnectAt,
                               now: now,
                               watermarks: metaObserver.watermarksBySidebarId,
                               robinToSidebarId: metaObserver.robinToSidebarId
                           ) {
                            lastSidebarScrollForReconnectAt[offscreenCid] = now
                            if setSidebarScrollPos(in: w, value: 0.0) {
                                log("RECONNECT_SCROLL 侧栏顶部回卷寻回离屏会话 [\(offscreenCid)] (pos=\(String(format: "%.2f", curPos)) -> 0.00)")
                                lastCrossChatSwitchAt = Date()
                                Thread.sleep(forTimeInterval: 0.25)
                                continue
                            }
                        } else if curPos <= 0.02,
                                  !scan.isStreaming,
                                  let dlCid = selectOffSidebarDeepLinkCandidate(
                                      pendingRemoteCids: pendingRemoteReconnectConvIds,
                                      pendingAssistantCids: pendingAssistantReconnectConvIds,
                                      visibleCids: visibleCids,
                                      currentSid: curSid,
                                      lastAttemptByCid: lastDeepLinkReconnectAt,
                                      attemptCountByCid: deepLinkReconnectAttempts,
                                      watermarks: metaObserver.watermarksBySidebarId,
                                      robinToSidebarId: metaObserver.robinToSidebarId,
                                      now: now,
                                      inProgressCids: scan.inProgressConvIds
                                  ),
                                  let dlUrl = buildGeminiConversationDeepLinkURL(sidebarId: dlCid) {
                            if ensureSecondaryWorkerBeforeCrossChatJump() {
                                break
                            }
                            let frontBid = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
                            let geminiFront = (frontBid == (app.bundleIdentifier ?? "")) || targetBundleIds.contains(frontBid)
                            if !geminiFront && currentUserHIDIdleSeconds() < 2.0 {
                                continue
                            }
                            let dlAliases = aliasReconnectSidebarIds(
                                for: dlCid,
                                watermarks: metaObserver.watermarksBySidebarId,
                                robinToSidebarId: metaObserver.robinToSidebarId
                            )
                            let dlHasRemotePending = dlAliases.contains(where: { pendingRemoteReconnectConvIds.contains($0) })
                            let dlHasAssistPending = dlAliases.contains(where: { pendingAssistantReconnectConvIds.contains($0) })
                            let prevWinTitle = str(w, "AXTitle")
                            let prevSelSid = scan.selectedSidebarId
                            lastDeepLinkReconnectAt[dlCid] = now
                            let nextAttempt = (deepLinkReconnectAttempts[dlCid] ?? 0) + 1
                            deepLinkReconnectAttempts[dlCid] = nextAttempt
                            lastCrossChatSwitchAt = Date()
                            lastTickHadAction = true
                            log("RECONNECT_DEEPLINK 后台直达离屏会话 [\(dlCid)] attempt=\(nextAttempt)/2 url=\(dlUrl.absoluteString)")
                            guard openGeminiConversationDeepLinkInBackground(url: dlUrl, app: app, axApp: ax, window: w) else {
                                continue
                            }
                            let (recWin, recRescan, recHitAllow, recAborted) = rescanAfterSwitch(
                                ax: ax,
                                fallbackWindow: w,
                                pid: pid,
                                tag: "离屏直达",
                                delaysMs: [900, 1000, 1200, 1500],
                                deadline: Date().addingTimeInterval(8.0),
                                isRemoteSynced: true,
                                allowUserStoppedReconnect: hasRecentZombieStopClear(for: dlCid),
                                allowEarlyContinue: false,
                                stopOnContentLoaded: true
                            )
                            if recAborted {
                                break
                            }
                            if recHitAllow {
                                let pressedAt = Date()
                                lastBurstUntil = pressedAt.addingTimeInterval(10.0)
                                lastAllowPressByConvId[dlCid] = pressedAt
                                continue
                            }
                            if let wr = recRescan, let ww = recWin {
                                let wt = str(ww, "AXTitle").replacingOccurrences(of: "\n", with: " ")
                                let rawLiveNorm = normalizeSessionKey(wt)
                                let liveNormTitle = (rawLiveNorm.isEmpty || rawLiveNorm.caseInsensitiveCompare("Gemini") == .orderedSame)
                                    ? wr.selectedSidebarTitle
                                    : rawLiveNorm
                                let matched = isDeepLinkSwitchMatched(
                                    targetCid: dlCid,
                                    prevWinTitle: prevWinTitle,
                                    prevSelSid: prevSelSid,
                                    newWinTitle: wt,
                                    newSelSid: wr.selectedSidebarId,
                                    watermarks: metaObserver.watermarksBySidebarId,
                                    robinToSidebarId: metaObserver.robinToSidebarId
                                )
                                let assistTailDbg = (wr.assistantReconnectReason == nil && !wr.latestAssistantText.isEmpty)
                                    ? " assistTail=[\(wr.latestAssistantText.replacingOccurrences(of: "\n", with: " ").suffix(50))]"
                                    : ""
                                log("  离屏直达巡检结果 [\(wt.prefix(40))] cid=\(dlCid.prefix(24)) matched=\(matched) streaming=\(wr.isStreaming) deny=\(wr.hasDenyError) latestUser=[\(wr.latestUserText.replacingOccurrences(of: "\n", with: " ").prefix(40))] assistCue=[\(wr.assistantReconnectReason ?? "none")] input=\(wr.composerInput != nil) scrollBtn=\(wr.scrollToBottomButton != nil) textRows=\(wr.textRowsChecked)\(assistTailDbg)")
                                if matched {
                                    if !liveNormTitle.isEmpty {
                                        metaObserver.titleKeyToSidebarId[liveNormTitle] = dlCid
                                    }
                                    let wm = metaObserver.reconnectWatermarkToken(for: dlCid) ?? metaObserver.watermarkToken(for: dlCid) ?? "deeplink_inspected"
                                    if isTerminalArchivedSessionTitle(liveNormTitle) {
                                        clearPendingReconnectAliases(for: dlCid, markWatermark: metaObserver.reconnectWatermarkToken(for: dlCid) ?? metaObserver.watermarkToken(for: dlCid) ?? "deeplink_terminal", markInspectNow: Date())
                                    } else if wr.hasDenyError {
                                        clearPendingReconnectAliases(for: dlCid, markWatermark: metaObserver.reconnectWatermarkToken(for: dlCid) ?? metaObserver.watermarkToken(for: dlCid) ?? "deeplink_deny", markInspectNow: Date())
                                    } else if wr.isStreaming {
                                        if hasZombieStreamStopCandidate(
                                            latestAssistantHasCompletedFooter: wr.latestAssistantHasCompletedFooter,
                                            streamingAssistantReconnectReason: wr.streamingAssistantReconnectReason
                                        ) {
                                            let zRes = tryClearZombieStreamAndReconnect(
                                                window: ww,
                                                scan: wr,
                                                pid: pid,
                                                sessionKey: liveNormTitle,
                                                sidebarId: dlCid,
                                                tag: "离屏直达",
                                                now: Date()
                                            )
                                            if zRes.sent {
                                                clearPendingReconnectAliases(for: dlCid, markWatermark: wm, markInspectNow: Date())
                                            } else {
                                                lastRemoteReconnectInspect[dlCid] = Date()
                                            }
                                        } else {
                                            let streamingUserTrig = matchRemoteReconnectTrigger(latestUserText: wr.latestUserText, latestUserIdent: wr.latestUserIdent) != nil
                                            clearPendingReconnectAliases(for: dlCid, clearRemote: false, clearAssistant: true, markInspectNow: Date())
                                            if !streamingUserTrig {
                                                clearPendingReconnectAliases(for: dlCid, clearRemote: true, clearAssistant: false, markWatermark: wm)
                                            }
                                        }
                                    } else {
                                        var didRestartDl = false
                                        var didSendDl = false
                                        var hadTransientDl = false
                                        var hadCooldownDl = false
                                        if remoteRestartEnabled && isRemoteRestartAllowedTitle(liveNormTitle),
                                           tryRemoteRestart(window: ww, scan: wr, pid: pid, sessionKey: liveNormTitle, sidebarId: dlCid, tag: "离屏直达") {
                                            didRestartDl = true
                                        } else if isProtectedMgmtTitle(liveNormTitle),
                                                  tryMgmtRelayChatTrigger(window: ww, scan: wr, pid: pid, sessionKey: liveNormTitle, sidebarId: dlCid, tag: "离屏直达") {
                                            didSendDl = true
                                        } else {
                                            let userOutcome: ReconnectAttemptOutcome = (remoteReconnectEnabled && isRemoteReconnectAllowedTitle(liveNormTitle))
                                                ? tryRemoteReconnect(window: ww, scan: wr, pid: pid, sessionKey: liveNormTitle, sidebarId: dlCid, tag: "离屏直达")
                                                : .noTrigger
                                            if userOutcome.isCooldownSuppressed {
                                                hadCooldownDl = true
                                            }
                                            if userOutcome.didSend {
                                                didSendDl = true
                                            } else if assistantReconnectEnabled && isAssistantReconnectAllowedTitle(liveNormTitle) {
                                                let assistOutcome = tryAssistantReconnect(window: ww, scan: wr, pid: pid, sessionKey: liveNormTitle, sidebarId: dlCid, tag: "离屏直达")
                                                if assistOutcome.isCooldownSuppressed {
                                                    hadCooldownDl = true
                                                }
                                                if assistOutcome.didSend {
                                                    didSendDl = true
                                                }
                                                if userOutcome.isTransientFailure || assistOutcome.isTransientFailure {
                                                    hadTransientDl = true
                                                }
                                            } else if userOutcome.isTransientFailure {
                                                hadTransientDl = true
                                            }
                                        }
                                        if didRestartDl {
                                            clearPendingReconnectAliases(for: dlCid)
                                            break
                                        }
                                        if hadCooldownDl && !didSendDl {
                                            deepLinkReconnectAttempts[dlCid] = max(0, nextAttempt - 1)
                                            lastRemoteReconnectInspect[dlCid] = Date()
                                            continue
                                        }
                                        let expectsAssistDl = dlHasAssistPending && !dlHasRemotePending
                                        var loadedDl = isReconnectInspectContentReady(
                                            matchedTarget: true,
                                            hasComposerInput: wr.composerInput != nil,
                                            hasScrollToBottom: wr.scrollToBottomButton != nil,
                                            hasDenyError: wr.hasDenyError,
                                            latestUserText: wr.latestUserText,
                                            latestAssistantText: wr.latestAssistantText,
                                            textRowsChecked: wr.textRowsChecked,
                                            assistantReconnectReason: wr.assistantReconnectReason,
                                            expectsAssistantTurn: expectsAssistDl
                                        )
                                        if hadTransientDl { loadedDl = false }
                                        if !didSendDl
                                            && !loadedDl
                                            && wr.composerInput == nil
                                            && wr.textRowsChecked == 0
                                            && wr.latestUserText.isEmpty
                                            && nextAttempt >= stuckReconnectBlankThreshold {
                                            let dlBlankWm = metaObserver.reconnectWatermarkToken(for: dlCid)
                                                ?? metaObserver.watermarkToken(for: dlCid)
                                                ?? "dl_blank:\(Int(Date().timeIntervalSince1970 / 300))"
                                            if shouldAutoRestartGeminiForStuckReconnect(
                                                enabled: (remoteReconnectEnabled || assistantReconnectEnabled) && stuckReconnectAutoRestartEnabled,
                                                kind: .blankZeroState,
                                                isRemotePending: dlHasRemotePending,
                                                isAssistantPending: dlHasAssistPending,
                                                isTerminalTitle: isTerminalArchivedSessionTitle(liveNormTitle),
                                                isAllowedTitle: isRemoteReconnectAllowedTitle(liveNormTitle) || isAssistantReconnectAllowedTitle(liveNormTitle),
                                                failureCount: nextAttempt,
                                                threshold: stuckReconnectBlankThreshold,
                                                watermarkToken: dlBlankWm,
                                                lastRestartedWatermark: stuckReconnectRestartedWatermark[dlCid],
                                                now: Date(),
                                                lastGlobalRestartAt: lastStuckReconnectRestartAt,
                                                remoteRestartLastEpoch: remoteRestartState.lastRestartEpoch,
                                                globalCooldownSec: TimeInterval(stuckReconnectRestartCooldownSec),
                                                dispatchBusy: isDispatchQueueBusy() || shouldYieldToDispatchOrStop()
                                            ) {
                                                _ = triggerStuckReconnectRestart(
                                                    cid: dlCid,
                                                    title: liveNormTitle,
                                                    reason: "deeplink_blank_zerostate",
                                                    watermarkToken: dlBlankWm,
                                                    now: Date()
                                                )
                                                didHealthRestart = true
                                                break
                                            }
                                        }
                                        if didSendDl || loadedDl || nextAttempt >= 2 {
                                            clearPendingReconnectAliases(for: dlCid, markWatermark: wm, markInspectNow: Date())
                                        }
                                    }
                                } else if nextAttempt >= 2 {
                                    let dlUnmatchedWm = metaObserver.reconnectWatermarkToken(for: dlCid)
                                        ?? metaObserver.watermarkToken(for: dlCid)
                                        ?? "dl_unmatched:\(Int(Date().timeIntervalSince1970 / 300))"
                                    if shouldAutoRestartGeminiForStuckReconnect(
                                        enabled: remoteReconnectEnabled && stuckReconnectAutoRestartEnabled,
                                        kind: .unreachableOffSidebar,
                                        isRemotePending: dlHasRemotePending,
                                        isTerminalTitle: false,
                                        isAllowedTitle: true,
                                        failureCount: nextAttempt,
                                        threshold: 2,
                                        watermarkToken: dlUnmatchedWm,
                                        lastRestartedWatermark: stuckReconnectRestartedWatermark[dlCid],
                                        now: Date(),
                                        lastGlobalRestartAt: lastStuckReconnectRestartAt,
                                        remoteRestartLastEpoch: remoteRestartState.lastRestartEpoch,
                                        globalCooldownSec: TimeInterval(stuckReconnectRestartCooldownSec),
                                        dispatchBusy: isDispatchQueueBusy() || shouldYieldToDispatchOrStop()
                                    ) {
                                        _ = triggerStuckReconnectRestart(
                                            cid: dlCid,
                                            title: dlCid,
                                            reason: "deeplink_unreachable",
                                            watermarkToken: dlUnmatchedWm,
                                            now: Date()
                                        )
                                        didHealthRestart = true
                                        break
                                    }
                                    let wm = metaObserver.reconnectWatermarkToken(for: dlCid) ?? metaObserver.watermarkToken(for: dlCid) ?? "deeplink_unmatched"
                                    clearPendingReconnectAliases(for: dlCid, markWatermark: wm, markInspectNow: Date())
                                }
                            } else if nextAttempt >= 2 {
                                let dlNilWm = metaObserver.reconnectWatermarkToken(for: dlCid)
                                    ?? metaObserver.watermarkToken(for: dlCid)
                                    ?? "dl_unmatched:\(Int(Date().timeIntervalSince1970 / 300))"
                                if shouldAutoRestartGeminiForStuckReconnect(
                                    enabled: remoteReconnectEnabled && stuckReconnectAutoRestartEnabled,
                                    kind: .unreachableOffSidebar,
                                    isRemotePending: dlHasRemotePending,
                                    isTerminalTitle: false,
                                    isAllowedTitle: true,
                                    failureCount: nextAttempt,
                                    threshold: 2,
                                    watermarkToken: dlNilWm,
                                    lastRestartedWatermark: stuckReconnectRestartedWatermark[dlCid],
                                    now: Date(),
                                    lastGlobalRestartAt: lastStuckReconnectRestartAt,
                                    remoteRestartLastEpoch: remoteRestartState.lastRestartEpoch,
                                    globalCooldownSec: TimeInterval(stuckReconnectRestartCooldownSec),
                                    dispatchBusy: isDispatchQueueBusy() || shouldYieldToDispatchOrStop()
                                ) {
                                    _ = triggerStuckReconnectRestart(
                                        cid: dlCid,
                                        title: dlCid,
                                        reason: "deeplink_unreachable",
                                        watermarkToken: dlNilWm,
                                        now: Date()
                                    )
                                    didHealthRestart = true
                                    break
                                }
                                let wm = metaObserver.reconnectWatermarkToken(for: dlCid) ?? metaObserver.watermarkToken(for: dlCid) ?? "deeplink_nil"
                                clearPendingReconnectAliases(for: dlCid, markWatermark: wm, markInspectNow: Date())
                            }
                            continue
                        }
                    }
                }

                if isQuotaPaused(now: now) {
                    logQuotaPauseThrottled(now: now)
                    continue
                }

                // 2) 当前没有 → 先检查带红旗/失败会话（需要注意/Needs attention/失败/Failed），挑最久未尝试的一个跳进去。
                for (_, cid, _, _) in scan.flaggedSessions {
                    inspectedIdleConv.removeValue(forKey: cid)
                    pendingIdleWatchConvIds.remove(cid)
                }

                var chosenFlag: (AXUIElement, String, String)?
                var oldest = now
                for (el, cid, name, _) in scan.flaggedSessions {
                    if let att = sessionAttempts[cid] {
                        if let curWm = metaObserver.watermarkToken(for: cid),
                           inspectedFlagWatermark[cid] == curWm,
                           now.timeIntervalSince(att.lastTime) < 300.0 {
                            continue
                        }
                        let cooldown = retryInterval(for: att.missCount)
                        if now.timeIntervalSince(att.lastTime) < cooldown { continue }
                        if att.lastTime < oldest { oldest = att.lastTime; chosenFlag = (el, cid, name) }
                    } else {
                        oldest = Date.distantPast
                        chosenFlag = (el, cid, name)
                        break
                    }
                }

                let flagSwitchGap = (now < postQuotaAllowSweepUntil) ? 1.0 : max(minCrossChatSwitchGapSec, 2.5)
                if let (sessionEl, sessionId, sessionName) = chosenFlag,
                   now >= postResumeSettleUntil,
                   canPerformCrossChatSwitch(now: now, lastSwitchAt: lastCrossChatSwitchAt, minGapSec: flagSwitchGap) {
                    if shouldYieldToDispatchOrStop() {
                        writePausedAck()
                        if !paused {
                            log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                            paused = true
                            if pausedStartedAt == nil { pausedStartedAt = Date() }
                        }
                        break
                    }
                    if ensureSecondaryWorkerBeforeCrossChatJump() {
                        break
                    }
                    let normKey = normalizeSessionKey(sessionName)
                    let contKey = normKey.isEmpty ? sessionId : normKey

                    lastCrossChatSwitchAt = Date()
                    lastTickHadAction = true
                    log("FLAG 跳转 [\(sessionName.prefix(50))]")
                    let jr = pressSidebarRowWithRelocate(sessionEl, sidebarId: sessionId, in: w, logLabel: "跳转")
                    if jr == .invalidUIElement {
                        continue
                    }

                    let jumpStart = Date()
                    let jumpDeadline = jumpStart.addingTimeInterval(4.2)
                    let waitDelaysMs: [Int] = [max(switchWaitMs, 450), 500, 750, 950]
                    let (lastWin, lastScan, hitAfterJump, jumpAborted) = rescanAfterSwitch(
                        ax: ax,
                        fallbackWindow: w,
                        pid: pid,
                        tag: "跳转后",
                        delaysMs: waitDelaysMs,
                        deadline: jumpDeadline,
                        isRemoteSynced: metaObserver.remoteSyncedSidebarIds.contains(sessionId),
                        allowEarlyContinue: true,
                        stopOnContentLoaded: false
                    )
                    if jumpAborted {
                        break
                    }

                    if hitAfterJump {
                        let pressedAt = Date()
                        lastTickHadAction = true
                        lastBurstUntil = pressedAt.addingTimeInterval(10.0)
                        if !sessionId.isEmpty {
                            lastAllowPressByConvId[sessionId] = pressedAt
                        } else {
                            lastAnyAllowPressAt = pressedAt
                        }
                        sessionAttempts.removeValue(forKey: sessionId)
                        inspectedFlagWatermark.removeValue(forKey: sessionId)
                        continueAttempts.removeValue(forKey: contKey)
                        assistantReconnectAttempts.removeValue(forKey: contKey)
                    } else {
                        var continuedAfterJump = false
                        if let lr = lastScan, let lw = lastWin, !lr.isStreaming, !lr.hasDenyError {
                            if remoteReconnectEnabled && isRemoteReconnectAllowedTitle(contKey),
                               tryRemoteReconnect(window: lw, scan: lr, pid: pid, sessionKey: contKey, sidebarId: sessionId, tag: "跳转后").didSend {
                                continuedAfterJump = true
                            } else if assistantReconnectEnabled && isAssistantReconnectAllowedTitle(contKey),
                                      tryAssistantReconnect(window: lw, scan: lr, pid: pid, sessionKey: contKey, sidebarId: sessionId, tag: "跳转后").didSend {
                                continuedAfterJump = true
                            } else if autoContinueEnabled, lr.errorReason != nil {
                                continuedAfterJump = tryAutoContinue(window: lw, scan: lr, pid: pid, sessionKey: contKey, tag: "跳转后")
                            }
                            if continuedAfterJump {
                                clearPendingReconnectAliases(for: sessionId)
                            }
                        }
                        if continuedAfterJump {
                            sessionAttempts[sessionId] = SessionAttempt(lastTime: Date(), missCount: 1)
                            inspectedFlagWatermark.removeValue(forKey: sessionId)
                        } else {
                            let prevMiss = sessionAttempts[sessionId]?.missCount ?? 0
                            let nextMiss = prevMiss + 1
                            sessionAttempts[sessionId] = SessionAttempt(lastTime: Date(), missCount: nextMiss)
                            if let curWm = metaObserver.watermarkToken(for: sessionId) {
                                inspectedFlagWatermark[sessionId] = curWm
                            }
                            log(String(format: "  跳转后未命中 [\(sessionName.prefix(50))] (%.2fs, cooldown=%ds)", Date().timeIntervalSince(jumpStart), Int(retryInterval(for: nextMiss))))
                        }
                    }
                    continue
                }

                // 2.5) 限额恢复后的续命巡检：仅 [进行中] 前缀会话，且必须有停滞证据（限额横幅/报错）才发送。
                if limitResumeEnabled && limitResumePending && !blockCrossChatByDraft {
                    if !hasUserDraft(scan),
                       isLimitResumeAllowedTitle(curKey),
                       limitResumeInspected[curKey] != limitResumeEpoch,
                       !limitResumeProbeOnly || limitStalled[curKey] != nil,
                       scan.composerInput != nil,
                       scan.textRowsChecked > 0 || scan.denyIsQuota || scan.errorReason != nil || scan.isStreaming {
                        limitResumeInspected[curKey] = limitResumeEpoch
                        if tryAutoContinue(window: w, scan: scan, pid: pid, sessionKey: curKey, tag: "限额恢复", mode: .limitResume) {
                            continue
                        }
                    }

                    var seenResumeIds = Set<String>()
                    var resumePool: [(el: AXUIElement, cid: String, name: String, ck: String)] = []
                    for (el, cid, name, _) in scan.resumeCandidates {
                        guard seenResumeIds.insert(cid).inserted else { continue }
                        let nk = normalizeSessionKey(name)
                        let ck = nk.isEmpty ? cid : nk
                        if ck == curKey { continue }
                        if limitResumeInspected[ck] == limitResumeEpoch { continue }
                        if limitResumeProbeOnly && limitStalled[ck] == nil { continue }
                        if let att = continueAttempts["limit|" + ck], att.count >= limitResumeMaxPerSession { continue }
                        resumePool.append((el, cid, name, ck))
                    }
                    resumePool.sort { (limitStalled[$0.ck] != nil ? 0 : 1) < (limitStalled[$1.ck] != nil ? 0 : 1) }

                    if let t = resumePool.first {
                        if !canPerformCrossChatSwitch(now: now, lastSwitchAt: lastCrossChatSwitchAt, minGapSec: minCrossChatSwitchGapSec) {
                            continue
                        }
                        if shouldYieldToDispatchOrStop() {
                            writePausedAck()
                            if !paused {
                                log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                                paused = true
                                if pausedStartedAt == nil { pausedStartedAt = Date() }
                            }
                            break
                        }
                        limitResumeEmptyCount = 0
                        lastCrossChatSwitchAt = Date()
                        lastTickHadAction = true
                        log("LIMIT 恢复巡检 [\(t.name.prefix(50))]\(limitStalled[t.ck] != nil ? "（停滞）" : "")")
                        let rjr = AXUIElementPerformAction(t.el, "AXPress" as CFString)
                        log("  巡检 AXPress -> \(rjr == .success ? "ok" : "err(\(rjr.rawValue))")")
                        let (rw, rr, rHitAllow, rAborted) = rescanAfterSwitch(
                            ax: ax,
                            fallbackWindow: w,
                            pid: pid,
                            tag: "限额恢复",
                            delaysMs: [max(switchWaitMs, 450), 650, 950, 1200],
                            deadline: Date().addingTimeInterval(4.5),
                            isRemoteSynced: metaObserver.remoteSyncedSidebarIds.contains(t.cid),
                            allowEarlyContinue: false,
                            stopOnContentLoaded: true
                        )
                        if rAborted {
                            break
                        }
                        var loaded = rHitAllow
                        if !rHitAllow, let wr = rr, let ww = rw {
                            loaded = (wr.composerInput != nil && wr.textRowsChecked > 0) || wr.isStreaming || wr.errorReason != nil || wr.hasDenyError
                            noteLimitStall(wr, key: t.ck)
                            log("  限额恢复巡检结果 streaming=\(wr.isStreaming) error=\(wr.errorReason ?? "none") quotaBanner=\(wr.denyIsQuota) deny=\(wr.hasDenyError) input=\(wr.composerInput != nil)")
                            if loaded {
                                _ = tryAutoContinue(window: ww, scan: wr, pid: pid, sessionKey: t.ck, tag: "限额恢复", mode: .limitResume)
                            }
                        }
                        let tries = (limitResumeLoadTries[t.ck] ?? 0) + 1
                        if loaded || tries >= 3 {
                            limitResumeInspected[t.ck] = limitResumeEpoch
                            limitResumeLoadTries.removeValue(forKey: t.ck)
                        } else {
                            limitResumeLoadTries[t.ck] = tries
                        }
                        continue
                    } else if scan.usedVisibleRows || limitResumeEmptyCount >= 5 {
                        limitResumePending = false
                        limitResumeEmptyCount = 0
                        log("LIMIT 恢复巡检完成 epoch=\(limitResumeEpoch) 续命=\(limitResumeSentThisEpoch)")
                    } else {
                        limitResumeEmptyCount += 1
                    }
                }

                // 2.8) 后台 [Auto] 标签空闲会话巡检：无需报错/红旗，停下并满足 settle 后自动跳进去继续。
                if isAutoTagRuntimeEnabled(), !isQuotaPaused(now: now), !blockCrossChatByDraft {
                    var selectedAuto: (el: AXUIElement, cid: String, name: String, ak: String)? = nil
                    var oldestAuto = Date.distantFuture
                    for (el, cid, name, _) in scan.autoTagIdleSessions {
                        let ak = normalizeSessionKey(name)
                        guard !ak.isEmpty, ak != curKey else { continue }
                        let idleStart = autoTagIdleSince[ak] ?? now
                        guard now.timeIntervalSince(idleStart) >= TimeInterval(autoTagSettleSec) else { continue }
                        if let att = continueAttempts["auto|" + ak] {
                            if autoTagMaxRetries > 0 && att.count >= autoTagMaxRetries { continue }
                            if now.timeIntervalSince(att.lastTime) < TimeInterval(autoTagCooldownSec) { continue }
                        }
                        if let lastInsp = autoTagInspectedConv[cid] {
                            if now.timeIntervalSince(lastInsp) < autoTagNegativeCooldownSec { continue }
                            if lastInsp < oldestAuto { oldestAuto = lastInsp; selectedAuto = (el, cid, name, ak) }
                        } else {
                            selectedAuto = (el, cid, name, ak)
                            break
                        }
                    }
                    if let target = selectedAuto,
                       now >= postResumeSettleUntil,
                       canPerformCrossChatSwitch(now: now, lastSwitchAt: lastCrossChatSwitchAt, minGapSec: max(minCrossChatSwitchGapSec, 3.0)) {
                        if shouldYieldToDispatchOrStop() {
                            writePausedAck()
                            if !paused {
                                log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                                paused = true
                                if pausedStartedAt == nil { pausedStartedAt = Date() }
                            }
                            break
                        }
                        if ensureSecondaryWorkerBeforeCrossChatJump() {
                            break
                        }
                        lastCrossChatSwitchAt = Date()
                        lastTickHadAction = true
                        log("AUTO 巡检 [\(target.name.prefix(50))]")
                        let ajr = AXUIElementPerformAction(target.el, "AXPress" as CFString)
                        log("  巡检 AXPress -> \(ajr == .success ? "ok" : "err(\(ajr.rawValue))")")
                        let (autoWin, autoRescan, autoHitAllow, autoAborted) = rescanAfterSwitch(
                            ax: ax,
                            fallbackWindow: w,
                            pid: pid,
                            tag: "Auto巡检",
                            delaysMs: [max(switchWaitMs, 450), 650, 950, 1200],
                            deadline: Date().addingTimeInterval(4.5),
                            isRemoteSynced: metaObserver.remoteSyncedSidebarIds.contains(target.cid),
                            allowUserStoppedReconnect: hasRecentZombieStopClear(for: target.cid),
                            allowEarlyContinue: false,
                            stopOnContentLoaded: true
                        )
                        if autoAborted {
                            break
                        }
                        var loadedAuto = autoHitAllow
                        if autoHitAllow {
                            continueAttempts.removeValue(forKey: "auto|" + target.ak)
                            autoTagIdleSince.removeValue(forKey: target.ak)
                        } else if let wr = autoRescan, let ww = autoWin {
                            loadedAuto = (wr.composerInput != nil && wr.textRowsChecked > 0) || wr.isStreaming || wr.errorReason != nil || wr.hasDenyError
                            let wt = str(ww, "AXTitle").replacingOccurrences(of: "\n", with: " ")
                            noteLimitStall(wr, key: target.ak)
                            log("  Auto巡检结果 [\(wt.prefix(40))] streaming=\(wr.isStreaming) error=\(wr.errorReason ?? "none") deny=\(wr.hasDenyError) textRows=\(wr.textRowsChecked) input=\(wr.composerInput != nil)")
                            if wr.isStreaming {
                                autoTagIdleSince.removeValue(forKey: target.ak)
                            } else if !wr.hasDenyError && wr.composerInput != nil && wr.textRowsChecked > 0 {
                                _ = tryAutoContinue(window: ww, scan: wr, pid: pid, sessionKey: target.ak, tag: "Auto巡检", mode: .autoTag)
                            }
                        } else {
                            log("  Auto巡检结果 [\(target.name.prefix(40))] rescan=nil")
                        }
                        if loadedAuto {
                            autoTagUnloadedRetryCount.removeValue(forKey: target.cid)
                            autoTagInspectedConv[target.cid] = Date()
                        } else {
                            let nextUnloaded = (autoTagUnloadedRetryCount[target.cid] ?? 0) + 1
                            autoTagUnloadedRetryCount[target.cid] = nextUnloaded
                            if nextUnloaded >= 3 {
                                autoTagUnloadedRetryCount.removeValue(forKey: target.cid)
                                autoTagInspectedConv[target.cid] = Date()
                            } else {
                                let retryCooldown = max(0, autoTagNegativeCooldownSec - 30.0)
                                autoTagInspectedConv[target.cid] = Date().addingTimeInterval(-retryCooldown)
                            }
                        }
                        continue
                    }
                }

                // 3) 若当前窗口无用户草稿（或仅已保存会话闲置草稿），依次巡检 WATCH（转空闲/未读/准备就绪/watch-sessions）和 SWEEP（最近前 N 个普通空闲会话）。
                guard autoContinueEnabled, !isQuotaPaused(now: now), !blockCrossChatByDraft else { continue }

                func pickNextCandidate(
                    from candidates: [(AXUIElement, String, String, CGPoint)],
                    cooldownSec: TimeInterval
                ) -> (el: AXUIElement, cid: String, name: String, contKey: String)? {
                    var chosen: (AXUIElement, String, String, String)? = nil
                    var oldestSeen = now
                    for (el, cid, name, _) in candidates {
                        let normKey = normalizeSessionKey(name)
                        let contKey = normKey.isEmpty ? cid : normKey
                        if contKey == curKey {
                            pendingIdleWatchConvIds.remove(cid)
                            inspectedIdleConv[cid] = now
                            continue
                        }
                        if let curWm = metaObserver.watermarkToken(for: cid),
                           inspectedWatchWatermark[cid] == curWm,
                           !pendingIdleWatchConvIds.contains(cid) {
                            continue
                        }
                        if let att = continueAttempts[contKey] {
                            if att.count >= autoContinueMaxRetries { continue }
                            if now.timeIntervalSince(att.lastTime) < TimeInterval(autoContinueCooldownSec) { continue }
                        }
                        if let lastInsp = inspectedIdleConv[cid] {
                            if now.timeIntervalSince(lastInsp) < cooldownSec { continue }
                            if lastInsp < oldestSeen { oldestSeen = lastInsp; chosen = (el, cid, name, contKey) }
                        } else {
                            return (el, cid, name, contKey)
                        }
                    }
                    return chosen
                }

                let selectedWatch = pickNextCandidate(from: scan.continueWatchSessions, cooldownSec: idleInspectCooldownSec)
                let selectedSweep: (el: AXUIElement, cid: String, name: String, contKey: String)? = {
                    guard selectedWatch == nil,
                          autoContinueSweepTopN > 0,
                          now.timeIntervalSince(lastSweepTime) >= minSweepGapSec else { return nil }
                    return pickNextCandidate(from: scan.sweepCandidateSessions, cooldownSec: TimeInterval(autoContinueSweepCooldownSec))
                }()

                guard let target = selectedWatch ?? selectedSweep,
                      now >= postResumeSettleUntil,
                      canPerformCrossChatSwitch(now: now, lastSwitchAt: lastCrossChatSwitchAt, minGapSec: max(minCrossChatSwitchGapSec, 3.0)) else { continue }
                if shouldYieldToDispatchOrStop() {
                    writePausedAck()
                    if !paused {
                        log("PAUSED：检测到派发队列接管，立即中止本轮 UI 操作并礼让")
                        paused = true
                        if pausedStartedAt == nil { pausedStartedAt = Date() }
                    }
                    break
                }
                if ensureSecondaryWorkerBeforeCrossChatJump() {
                    break
                }
                let isWatchMode = (selectedWatch != nil)
                let logPrefix = isWatchMode ? "WATCH 巡检" : "SWEEP 巡检"

                lastCrossChatSwitchAt = Date()
                lastTickHadAction = true
                log("\(logPrefix) [\(target.name.prefix(50))]")
                let wjr = AXUIElementPerformAction(target.el, "AXPress" as CFString)
                log("  巡检 AXPress -> \(wjr == .success ? "ok" : "err(\(wjr.rawValue))")")

                let watchDeadline = Date().addingTimeInterval(5.0)
                let watchDelays: [Int] = [max(switchWaitMs, 650), 750, 1000, 1250]
                let (watchWin, watchRescan, watchHitAllow, watchAborted) = rescanAfterSwitch(
                    ax: ax,
                    fallbackWindow: w,
                    pid: pid,
                    tag: "巡检后",
                    delaysMs: watchDelays,
                    deadline: watchDeadline,
                    isRemoteSynced: metaObserver.remoteSyncedSidebarIds.contains(target.cid),
                    allowEarlyContinue: false,
                    stopOnContentLoaded: true
                )
                if watchAborted {
                    break
                }

                var loadedEnough = watchHitAllow
                if watchHitAllow {
                    let pressedAt = Date()
                    if !target.cid.isEmpty {
                        lastAllowPressByConvId[target.cid] = pressedAt
                    } else {
                        lastAnyAllowPressAt = pressedAt
                    }
                    continueAttempts.removeValue(forKey: target.contKey)
                } else if let wr = watchRescan, let ww = watchWin {
                    loadedEnough = (wr.composerInput != nil && wr.textRowsChecked > 0) || wr.isStreaming || wr.errorReason != nil || wr.hasDenyError
                    let wt = str(ww, "AXTitle").replacingOccurrences(of: "\n", with: " ")
                    noteLimitStall(wr, key: target.contKey)
                    log("  巡检结果 [\(wt.prefix(40))] streaming=\(wr.isStreaming) error=\(wr.errorReason ?? "none") assistCue=[\(wr.assistantReconnectReason ?? "none")] deny=\(wr.hasDenyError) rows=\(wr.rowsChecked) textRows=\(wr.textRowsChecked) input=\(wr.composerInput != nil)")
                    if !wr.isStreaming && !wr.hasDenyError {
                        var reconnectedWatch = false
                        if remoteReconnectEnabled && isRemoteReconnectAllowedTitle(target.contKey),
                           tryRemoteReconnect(window: ww, scan: wr, pid: pid, sessionKey: target.contKey, sidebarId: target.cid, tag: "巡检后").didSend {
                            reconnectedWatch = true
                        } else if assistantReconnectEnabled && isAssistantReconnectAllowedTitle(target.contKey),
                                  tryAssistantReconnect(window: ww, scan: wr, pid: pid, sessionKey: target.contKey, sidebarId: target.cid, tag: "巡检后").didSend {
                            reconnectedWatch = true
                        }
                        if reconnectedWatch {
                            clearPendingReconnectAliases(for: target.cid)
                        } else if wr.errorReason != nil {
                            _ = tryAutoContinue(window: ww, scan: wr, pid: pid, sessionKey: target.contKey, tag: "巡检后")
                        }
                    }
                } else {
                    log("  巡检结果 [\(target.name.prefix(40))] rescan=nil")
                }

                pendingIdleWatchConvIds.remove(target.cid)
                if loadedEnough {
                    unloadedRetryCount.removeValue(forKey: target.cid)
                    inspectedIdleConv[target.cid] = Date()
                    if let curWm = metaObserver.watermarkToken(for: target.cid) {
                        inspectedWatchWatermark[target.cid] = curWm
                    }
                } else {
                    let nextUnloaded = (unloadedRetryCount[target.cid] ?? 0) + 1
                    unloadedRetryCount[target.cid] = nextUnloaded
                    if nextUnloaded >= 3 {
                        unloadedRetryCount.removeValue(forKey: target.cid)
                        inspectedIdleConv[target.cid] = Date()
                    } else {
                        // 未完成渲染/超时时最多短退避 30s 重试 2 次，之后回落完整冷却，防止死循环空扫
                        let baseCooldown = isWatchMode ? idleInspectCooldownSec : TimeInterval(autoContinueSweepCooldownSec)
                        let retryCooldown = max(0, baseCooldown - 30.0)
                        inspectedIdleConv[target.cid] = Date().addingTimeInterval(-retryCooldown)
                    }
                }
                if !isWatchMode {
                    lastSweepTime = Date()
                }
            }
            if didHealthRestart { break }
        }
    }
    ticks += 1
    _ = dispatchWatchdog.tickIfNeeded(
        now: Date(),
        quotaPaused: isQuotaPaused(now: Date()),
        geminiRunning: !targetApps().isEmpty
    )
    if ticks % 30 == 0 {
        powerAssertionManager.sync(
            mode: configuredKeepAwakeMode,
            acOnly: keepAwakeAcOnlyEnabled,
            isStopped: isManualUserStopFile(at: stopPath, guardQueueFilePath: guardQueueStatePath)
        )
    }
    if ticks % 120 == 0 {
        rotateLogIfNeeded()
    }
    if ticks % 1500 == 0 {
        pruneStaleState(now: Date())
    }
    if ticks % heartbeatTicks == 0 {
        let avgMs = scanCount > 0 ? Int((scanTimeSum / Double(scanCount)) * 1000.0) : 0
        let avgNodes = scanCount > 0 ? (scanNodesSum / scanCount) : 0
        log("HEARTBEAT 运行中 (avg_scan=\(avgMs)ms, avg_nodes=\(avgNodes))")
        scanTimeSum = 0
        scanNodesSum = 0
        scanCount = 0
    }
    let sleepSec = computeAdaptiveDaemonSleepSec(
        baseIntervalSec: Double(daemonPollIntervalMs) / 1000.0,
        lastScanSec: lastTickScanMaxSec,
        hasActiveBurst: Date() < lastBurstUntil,
        hadAction: lastTickHadAction,
        windowCount: lastTickChatWinCount
    )
    let wake = fileEventMonitor.waitForEvents(
        timeoutSec: sleepSec,
        coalesceSec: 0.08,
        dbFilesProvider: { metaObserver.discoverWatchedStorePaths() },
        diagFilesProvider: {
            let info = diagTailer.watchedLogPaths()
            return info.latestLog.map { [info.dir, $0] } ?? [info.dir]
        }
    )
    nextTickDbDirty = wake.dbDirty
    nextTickDiagDirty = wake.diagDirty
}
