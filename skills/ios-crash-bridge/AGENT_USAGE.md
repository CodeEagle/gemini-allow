# `ios-crash-bridge` Agent 使用指南

任何运行在 Gemini Desktop Seatbelt 沙盒内的 Agent，均可通过 `/tmp/ios-crash-bridge/` 或 `~/.local/bin/ios-crash-bridge` 触发宿主机拉取 iPhone 真机崩溃与 Jetsam 日志。

## 1. 一行触发拉取并打印诊断摘要

```bash
ios-crash-bridge trigger \
  --process Typewriter \
  --since-hours 24 \
  --binary-hint /tmp/twk-remote-ci-build- \
  --timeout 30 \
  --print
```

如环境中 `PATH` 未包含 `~/.local/bin`，可直接执行：

```bash
/Users/lincoln/.local/bin/ios-crash-bridge trigger --process Typewriter --since-hours 24 --print
```

## 2. 纯文件契约触发（零 CLI 依赖）

```bash
REQ_ID="req_$(date +%s)"
cat > "/tmp/ios-crash-bridge/requests/.${REQ_ID}.tmp" <<EOF
{
  "id": "${REQ_ID}",
  "process_filter": "Typewriter",
  "since_hours": 24,
  "binary_hint": "/tmp/twk-remote-ci-build-"
}
EOF
mv "/tmp/ios-crash-bridge/requests/.${REQ_ID}.tmp" "/tmp/ios-crash-bridge/requests/${REQ_ID}.json"
```

等待 `/tmp/ios-crash-bridge/responses/${REQ_ID}.json` 生成后，直接读取 `/tmp/ios-crash-bridge/latest/summary.md`。

## 3. 请求字段说明

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string | 请求唯一标识（对应 `responses/<id>.json`） |
| `process_filter` | string \| null | 进程名 / Bundle ID / 文件名子串过滤（如 `"Typewriter"`；省略或 `null` 表示不过滤） |
| `since_hours` | number \| null | 仅保留最近 N 小时内的 `.ips`（默认 `24`；`0` 或 `null` 表示不限时间） |
| `binary_hint` | string \| null | `.dSYM` / `.app` 路径或前缀通配（如 `"/tmp/twk-remote-ci-build-"`），与 `~/Library/Developer/Xcode/DerivedData` 一起经 `dwarfdump --uuid` 严格校验后调用 `xcrun atos` |

## 4. 排障

- **等待响应超时**：确认宿主机已执行 `bash /Users/lincoln/gemini-allow/scripts/install-crash-bridge.sh` 并启动 `local.ios-crash-bridge` LaunchAgent（`launchctl list | grep ios-crash-bridge`）。
- **无 USB 真机日志**：在宿主机安装 `pipx install pymobiledevice3` 或 `brew install libimobiledevice`，确保 iPhone 已通过 USB 连线、解锁并点击「信任此电脑」。
- **查看宿主机守护日志**：`tail -n 50 ~/Library/Logs/ios-crash-bridge.log`。
