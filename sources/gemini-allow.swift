import Cocoa
import ApplicationServices
import Darwin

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

    Options:
      --probe       Probe Gemini UI elements, list flagged sessions and allow buttons, then exit.
      -h, --help    Show this help message.

    Control:
      Pause:   touch ~/.gemini-allow.STOP
      Resume:  rm ~/.gemini-allow.STOP
      Logs:    tail -f ~/Library/Logs/gemini-allow.log
      Config:  ~/.gemini-allow.conf
    """)
    exit(0)
}

let targetBundleIds = ["com.google.GeminiMacOS", "com.google.GeminiMacOS.launcher"]
let home = NSHomeDirectory()
let stopPath = home + "/.gemini-allow.STOP"
let logPath = home + "/Library/Logs/gemini-allow.log"
let waitMarkerPath = "/tmp/gemini-allow.wait"
let promptMarkerPath = "/tmp/gemini-allow.prompted"
let isLaunchd = (ProcessInfo.processInfo.environment["XPC_SERVICE_NAME"] != nil) || (getppid() == 1)
let probe = CommandLine.arguments.contains("--probe")

// 默认值，实际从 ~/.gemini-allow.conf 读取；改配置不必重编译。支持用 `|` 分隔多个匹配特征。
var allowNeedleRaw = "允许，键盘快捷键为 Command Return|允许, keyboard shortcut Command Return|允许，keyboard shortcut Command Return|允许一次，键盘快捷键为 Command Return|允许一次, keyboard shortcut Command Return|允许一次，keyboard shortcut Command Return|继续，键盘快捷键为 Command Return|继续, keyboard shortcut Command Return|继续，keyboard shortcut Command Return|Allow，键盘快捷键为 Command Return|Allow, keyboard shortcut Command Return|Allow once, keyboard shortcut Command Return|Allow once，键盘快捷键为 Command Return|Continue, keyboard shortcut Command Return|Continue，键盘快捷键为 Command Return"
var flagNeedleRaw = "需要注意|Needs attention"
var sessionRetrySec = 60
var switchWaitMs = 800
var heartbeatTicks = 25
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
            default: break
        }
    }
}

let allowNeedles = allowNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
let flagNeedles = flagNeedleRaw.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }

// 这些词一律不点，优先级高于 allowNeedles。
let denyWords = [
    "拒绝", "不允许", "取消", "删除", "安装", "以后再说",
    "Don't Allow", "Don’t Allow", "Deny", "Cancel", "Delete", "Install", "Not now",
    "密码", "Password", "Keychain", "钥匙串", "设置", "Settings"
]

let fmt = ISO8601DateFormatter()
func rotateLogIfNeeded() {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: logPath),
          let size = attrs[.size] as? NSNumber,
          size.int64Value > 5_000_000 else { return }
    let backupPath = logPath + ".1"
    try? FileManager.default.removeItem(atPath: backupPath)
    try? FileManager.default.moveItem(atPath: logPath, toPath: backupPath)
}

func log(_ msg: String) {
    let line = "\(fmt.string(from: Date())) \(msg)\n"
    print(line, terminator: "")
    fflush(stdout)
    guard let d = line.data(using: .utf8) else { return }
    if FileManager.default.fileExists(atPath: logPath), let fh = FileHandle(forWritingAtPath: logPath) {
        fh.seekToEndOfFile()
        fh.write(d)
        fh.closeFile()
    } else {
        try? d.write(to: URL(fileURLWithPath: logPath))
    }
}

func restartSelf(after seconds: TimeInterval) -> Never {
    Thread.sleep(forTimeInterval: seconds)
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

struct WindowScan {
    var allowButtons: [(AXUIElement, String)] = []
    var flaggedSessions: [(AXUIElement, String, CGPoint)] = []
}

// 单次遍历收集「允许」按钮与「带旗」会话：
// 1. 仅对 AXButton 读取文本属性，大幅减少 AX IPC 次数。
// 2. 遇到侧栏 AXOutline 时：若不采集红旗则直接跳过；采集红旗时跳过视口外的离屏 AXRow，避免每轮遍历数百个历史行拖慢响应。
func scanWindow(_ root: AXUIElement, collectFlags: Bool) -> WindowScan {
    var result = WindowScan()
    var visited = 0

    func visit(_ el: AXUIElement, _ depth: Int, _ outlineBounds: CGRect?) {
        if depth > 50 || visited >= 8000 { return }
        visited += 1
        let role = str(el, "AXRole")

        if role == "AXOutline" {
            if !collectFlags { return }
            let bounds: CGRect?
            if let op = point(el), let os = size(el), os.width > 0, os.height > 0 {
                bounds = CGRect(origin: op, size: os)
            } else {
                bounds = nil
            }
            if let kids = attr(el, "AXChildren") as? [AXUIElement] {
                for k in kids.prefix(2500) {
                    if visited >= 8000 { break }
                    visit(k, depth + 1, bounds)
                }
            }
            return
        }

        if role == "AXRow", let bounds = outlineBounds {
            if let rp = point(el), let rs = size(el) {
                if rs.height <= 0 || (rp.y + rs.height) < (bounds.minY - 4) || rp.y > (bounds.maxY + 4) {
                    return
                }
            }
        }

        if role == "AXButton" {
            let title = str(el, "AXTitle")
            let name = title.isEmpty ? str(el, "AXDescription") : title
            let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                if allowNeedles.contains(where: { trimmed.contains($0) }),
                   !denyWords.contains(where: { trimmed.localizedCaseInsensitiveContains($0) }) {
                    result.allowButtons.append((el, trimmed))
                } else if collectFlags, flagNeedles.contains(where: { name.contains($0) }) {
                    if let p = point(el), let s = size(el), s.width > 0, s.height > 0 {
                        result.flaggedSessions.append((el, name, p))
                    }
                }
            }
        }

        if let kids = attr(el, "AXChildren") as? [AXUIElement] {
            for k in kids.prefix(2500) {
                if visited >= 8000 { break }
                visit(k, depth + 1, outlineBounds)
            }
        }
    }

    visit(root, 0, nil)
    return result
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
    return min(base * 5, 300)
}

@discardableResult
func pressButtons(_ buttons: [(AXUIElement, String)], pid: Int32, tag: String) -> Bool {
    var did = false
    for (el, t) in buttons {
        let key = "\(pid)|\(t)"
        if let last = lastPress[key], Date().timeIntervalSince(last) < 1.0 { continue }
        lastPress[key] = Date()
        let err = AXUIElementPerformAction(el, "AXPress" as CFString)
        log("PRESS[\(tag)] [\(t)] -> \(err == .success ? "ok" : "err(\(err.rawValue))")")
        did = true
    }
    return did
}

rotateLogIfNeeded()

// macOS 启动/登录瞬间 TCC 可能尚未就绪，AXIsProcessTrusted() 一旦在同进程返回 false 会被缓存。
// 因此首次遇到 false 时不弹窗、等待 15s 后重启进程重检；二次仍 false 才弹一次系统授权提示。
if !AXIsProcessTrusted() {
    if probe {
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

func targetApps() -> [NSRunningApplication] {
    var apps: [NSRunningApplication] = []
    for bid in targetBundleIds {
        apps.append(contentsOf: NSRunningApplication.runningApplications(withBundleIdentifier: bid))
    }
    return apps
}

if probe {
    log("PROBE：会话项状态 + 允许按钮")
    let t0 = Date()
    for app in targetApps() {
        let ax = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(ax, 2.0)
        guard let wins = attr(ax, "AXWindows") as? [AXUIElement] else { continue }
        for w in wins {
            let scan = scanWindow(w, collectFlags: true)
            for (_, name, p) in scan.flaggedSessions {
                log("  🚩 \(name.prefix(50)) @(\(Int(p.x)),\(Int(p.y)))")
            }
            for (_, t) in scan.allowButtons {
                log("  ✅ 允许按钮: \(t.prefix(50))")
            }
        }
    }
    log(String(format: "PROBE 结束 (%.2fs)", Date().timeIntervalSince(t0)))
    exit(0)
}

log("START targets=\(targetBundleIds.joined(separator: ",")) allow=\(allowNeedleRaw) flag=\(flagNeedleRaw) retry=\(sessionRetrySec)s wait=\(switchWaitMs)ms")
var ticks = 0
var paused = false

while true {
    if FileManager.default.fileExists(atPath: stopPath) {
        if !paused { log("PAUSED：STOP 文件存在（删除后自动恢复）"); paused = true }
        Thread.sleep(forTimeInterval: 2)
        continue
    }
    if paused { log("RESUME：STOP 文件已删除"); paused = false }
    autoreleasepool {
        for app in targetApps() {
            let pid = app.processIdentifier
            let ax = AXUIElementCreateApplication(pid)
            AXUIElementSetMessagingTimeout(ax, 2.0)
            let (winsVal, winErr) = attrWithError(ax, "AXWindows")
            if winErr == .apiDisabled {
                log("WAIT 运行期间辅助功能权限失效（kAXErrorAPIDisabled），将于 15s 后重启进程重检")
                restartSelf(after: 15)
            }
            guard let wins = winsVal as? [AXUIElement] else { continue }
            for w in wins {
                let scan = scanWindow(w, collectFlags: true)

                // 1) 当前会话先找允许按钮。
                if pressButtons(scan.allowButtons, pid: pid, tag: "当前") { continue }

                // 2) 当前没有 → 找带旗会话，挑最久未尝试的一个跳进去。
                guard !scan.flaggedSessions.isEmpty else { continue }
                let now = Date()
                var chosen: (AXUIElement, String)?
                var oldest = now
                for (el, name, _) in scan.flaggedSessions {
                    if let att = sessionAttempts[name] {
                        let cooldown = retryInterval(for: att.missCount)
                        if now.timeIntervalSince(att.lastTime) < cooldown { continue }
                        if att.lastTime < oldest { oldest = att.lastTime; chosen = (el, name) }
                    } else {
                        oldest = Date.distantPast
                        chosen = (el, name)
                        break
                    }
                }
                guard let (sessionEl, sessionName) = chosen else { continue }

                log("FLAG 跳转 [\(sessionName.prefix(50))]")
                let jr = AXUIElementPerformAction(sessionEl, "AXPress" as CFString)
                log("  跳转 AXPress -> \(jr == .success ? "ok" : "err(\(jr.rawValue))")")

                // 3) 渐进等待并多次快速扫描正文区（跳过侧栏），应对长会话 ListConversationTurns 渲染延迟（1-3s）。
                let waitDelaysMs: [Int] = [max(switchWaitMs, 400), 700, 900, 1100]
                var hitAfterJump = false
                for delayMs in waitDelaysMs {
                    Thread.sleep(forTimeInterval: TimeInterval(delayMs) / 1000.0)
                    if let newWins = attr(ax, "AXWindows") as? [AXUIElement] {
                        for nw in newWins {
                            let rescan = scanWindow(nw, collectFlags: false)
                            if pressButtons(rescan.allowButtons, pid: pid, tag: "跳转后") {
                                hitAfterJump = true
                            }
                        }
                    }
                    if hitAfterJump { break }
                }

                if hitAfterJump {
                    sessionAttempts.removeValue(forKey: sessionName)
                } else {
                    let prevMiss = sessionAttempts[sessionName]?.missCount ?? 0
                    sessionAttempts[sessionName] = SessionAttempt(lastTime: Date(), missCount: prevMiss + 1)
                }
            }
        }
    }
    ticks += 1
    if ticks % heartbeatTicks == 0 { log("HEARTBEAT 运行中") }
    Thread.sleep(forTimeInterval: 0.4)
}
