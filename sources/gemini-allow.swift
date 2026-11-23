import Cocoa
import ApplicationServices

// gemini-allow:
//   1. 当前会话有「允许」确认按钮 → 直接点掉
//   2. 当前没有，但会话列表里有带红旗（"需要注意"）的会话 → 自动跳进去找允许按钮点掉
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

let bundleId = "com.google.GeminiMacOS"
let home = NSHomeDirectory()
let stopPath = home + "/.gemini-allow.STOP"
let logPath = home + "/Library/Logs/gemini-allow.log"

// 默认值，实际从 ~/.gemini-allow.conf 读取；改配置不必重编译。
var allowNeedle = "允许，键盘快捷键为 Command Return"
var flagNeedle = "需要注意"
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
            case "ALLOW_NEEDLE" where !val.isEmpty: allowNeedle = val
            case "FLAG_NEEDLE" where !val.isEmpty: flagNeedle = val
            case "SESSION_RETRY_SEC": if let n = Int(val), n > 0 { sessionRetrySec = n }
            case "SWITCH_WAIT_MS": if let n = Int(val), n >= 0 { switchWaitMs = n }
            case "HEARTBEAT_TICKS": if let n = Int(val), n > 0 { heartbeatTicks = n }
            default: break
        }
    }
}
// 这些词一律不点，优先级高于 allowNeedle。
let denyWords = ["拒绝", "不允许", "取消", "删除", "安装", "Don't Allow", "Deny", "Cancel", "Delete",
                 "Install", "密码", "Password", "Keychain", "钥匙串", "设置", "Settings"]

let fmt = ISO8601DateFormatter()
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

func attr(_ el: AXUIElement, _ key: String) -> CFTypeRef? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &v) == .success else { return nil }
    return v
}
func str(_ el: AXUIElement, _ key: String) -> String { (attr(el, key) as? String) ?? "" }
func point(_ el: AXUIElement) -> CGPoint? {
    guard let v = attr(el, "AXPosition"), CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var p = CGPoint.zero
    AXValueGetValue(v as! AXValue, .cgPoint, &p)
    return p
}

func walk(_ el: AXUIElement, _ depth: Int, _ visit: (AXUIElement, String, String) -> Void) {
    if depth > 40 { return }
    let role = str(el, "AXRole")
    let title = str(el, "AXTitle")
    let desc = str(el, "AXDescription")
    let name = title.isEmpty ? desc : title
    visit(el, role, name)
    if let kids = attr(el, "AXChildren") as? [AXUIElement] {
        for k in kids.prefix(400) { walk(k, depth + 1, visit) }
    }
}

// 防重复点击：同一按钮 1 秒内只点一次。
var lastPress: [String: Date] = [:]
// 带旗会话上次尝试时间，避免用量限额等状态反复跳转。
var sessionTried: [String: Date] = [:]

// 在给定根元素里找并点掉「允许」按钮，返回是否点到。
func pressAllow(in root: AXUIElement, pid: Int32, tag: String) -> Bool {
    var did = false
    walk(root, 0) { el, role, name in
        guard role == "AXButton" else { return }
        let t = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard t.contains(allowNeedle) else { return }
        guard !denyWords.contains(where: { t.localizedCaseInsensitiveContains($0) }) else { return }
        let key = "\(pid)|\(t)"
        if let last = lastPress[key], Date().timeIntervalSince(last) < 1.0 { return }
        lastPress[key] = Date()
        let err = AXUIElementPerformAction(el, "AXPress" as CFString)
        log("PRESS[\(tag)] [\(t)] -> \(err == .success ? "ok" : "err(\(err.rawValue))")")
        did = true
    }
    return did
}

// 找会话列表里所有带旗（"需要注意"）且可见的会话项。
func flaggedSessions(in root: AXUIElement) -> [(AXUIElement, String)] {
    var out: [(AXUIElement, String)] = []
    walk(root, 0) { el, role, name in
        guard role == "AXButton", name.contains(flagNeedle) else { return }
        // 只处理真正在屏幕上的项（有些历史项 pos=(0,900) size=0，是虚拟节点）。
        if let p = point(el), p.x > 100, p.y >= 0 { out.append((el, name)) }
    }
    return out
}

if !AXIsProcessTrusted() {
    _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
}
while !AXIsProcessTrusted() {
    log("WAIT 辅助功能授权：系统设置 > 隐私与安全性 > 辅助功能，勾选 gemini-allow")
    Thread.sleep(forTimeInterval: 30)
}

let probe = CommandLine.arguments.contains("--probe")
if probe {
    log("PROBE：会话项状态 + 允许按钮")
    for app in NSRunningApplication.runningApplications(withBundleIdentifier: bundleId) {
        let ax = AXUIElementCreateApplication(app.processIdentifier)
        guard let wins = attr(ax, "AXWindows") as? [AXUIElement] else { continue }
        for w in wins {
            for (el, name) in flaggedSessions(in: w) {
                let p = point(el) ?? .zero
                log("  🚩 \(name.prefix(50)) @(\(Int(p.x)),\(Int(p.y)))")
            }
            walk(w, 0) { el, role, name in
                guard role == "AXButton", name.contains(allowNeedle) else { return }
                log("  ✅ 允许按钮: \(name.prefix(50))")
            }
        }
    }
    log("PROBE 结束")
    exit(0)
}

log("START target=\(bundleId) allow=\(allowNeedle) flag=\(flagNeedle) retry=\(sessionRetrySec)s wait=\(switchWaitMs)ms")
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
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: bundleId) {
            let pid = app.processIdentifier
            let ax = AXUIElementCreateApplication(pid)
            guard let wins = attr(ax, "AXWindows") as? [AXUIElement] else { continue }
            for w in wins {
                // 1) 当前会话先找允许按钮。
                if pressAllow(in: w, pid: pid, tag: "当前") { continue }

                // 2) 当前没有 → 找带旗会话，挑最久未尝试的一个跳进去。
                let flagged = flaggedSessions(in: w)
                guard !flagged.isEmpty else { continue }
                let now = Date()
                var chosen: (AXUIElement, String)?
                var oldest = now
                for (el, name) in flagged {
                    let t = sessionTried[name] ?? Date.distantPast
                    if t < oldest { oldest = t; chosen = (el, name) }
                }
                guard let (sessionEl, sessionName) = chosen else { continue }
                if now.timeIntervalSince(oldest) < TimeInterval(sessionRetrySec) { continue }

                sessionTried[sessionName] = now
                log("FLAG 跳转 [\(sessionName.prefix(50))]")
                let jr = AXUIElementPerformAction(sessionEl, "AXPress" as CFString)
                log("  跳转 AXPress -> \(jr == .success ? "ok" : "err(\(jr.rawValue))")")

                // 3) 等渲染后再找允许按钮（窗口引用可能重建，重新取）。
                Thread.sleep(forTimeInterval: TimeInterval(switchWaitMs) / 1000.0)
                if let newWins = attr(ax, "AXWindows") as? [AXUIElement] {
                    for nw in newWins { _ = pressAllow(in: nw, pid: pid, tag: "跳转后") }
                }
            }
        }
    }
    ticks += 1
    if ticks % heartbeatTicks == 0 { log("HEARTBEAT 运行中") }
    Thread.sleep(forTimeInterval: 0.4)
}
