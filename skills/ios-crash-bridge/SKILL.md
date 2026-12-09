---
name: ios-crash-bridge
description: Pull, parse, and UUID-strictly symbolicate real-device iPhone crash logs (bug_type 309) and Jetsam memory kills (bug_type 298) from inside the Gemini Desktop Seatbelt sandbox via the /tmp/ios-crash-bridge host bridge.
---

# iOS Real-Device Crash & Jetsam Bridge (`ios-crash-bridge`)

在 Gemini Desktop Seatbelt 沙盒内，子进程无法直接访问 `/var/run/usbmuxd`、`com.apple.CoreDevice` XPC 或 `~/Library/Logs/CrashReporter/MobileDevice`。本工具通过宿主机 LaunchAgent (`local.ios-crash-bridge`) 监听 `/tmp/ios-crash-bridge/requests/`，让任意沙盒内 Agent 只需读写 `/tmp/ios-crash-bridge/` 即可拉取并查看已符号化的 iPhone 真机崩溃日志与输入法扩展 Jetsam 内存强杀报告。

## 目录契约 (`/tmp/ios-crash-bridge/`)

- `requests/<id>.json`：沙盒内 Agent 原子写入拉取请求（`launchd` `WatchPaths` 秒级唤醒宿主机拉取）。
- `responses/<id>.json`：宿主机返回执行状态、已连接 iPhone 设备信息、匹配到的崩溃条目清单与诊断信息。
- `latest/summary.md`：按时间倒序渲染的 LLM 友好诊断报告（含 `bug_type 309` 异常/断言/`asi`/前 30 帧已符号化调用栈，及 `bug_type 298` Jetsam 扩展内存强杀表）。
- `latest/raw/`：增量复制的原始 `.ips` 备份（不清空手机原日志）。

## 沙盒内一键触发与读取

```bash
# 推荐：使用统一 CLI 触发拉取并直接输出 summary.md
ios-crash-bridge trigger --process Typewriter --since-hours 24 --binary-hint /tmp/twk-remote-ci-build- --print

# 或直接读取最近一次摘要
ios-crash-bridge summary
cat /tmp/ios-crash-bridge/latest/summary.md
```

## 宿主机安装

在宿主机系统终端执行：

```bash
bash /Users/lincoln/gemini-allow/scripts/install-crash-bridge.sh
# 或随 gemini-allow 一键完整安装：
bash /Users/lincoln/gemini-allow/scripts/install.sh
```

> 若需通过 USB Lockdown 通道直接拉取连线 iPhone 日志，请在宿主机安装其一：`pipx install pymobiledevice3` 或 `brew install libimobiledevice`。
