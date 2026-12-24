# gemini-allow

macOS 后台守护进程与 SwiftBar 插件，用于自动确认与批准 Google Gemini.app 中的执行权限弹窗（支持多会话自动跳转与免重复授权自签名）。

---

## 痛点与背景

在 macOS 原生 Google Gemini 应用（`com.google.GeminiMacOS`）中执行自动化任务或代码编写时，涉及本地文件读写、网络连接或终端命令等操作都会触发「允许」权限确认卡片。

若长时间运行复杂任务，用户必须守在屏幕前频繁手动点击。不仅如此：
1. **误点风险**：Gemini 会话正文的 Markdown 段落被 AppKit 渲染为 `AXButton`。若仅按包含「允许」文本进行匹配，会导致把正文中的"允许"当成按钮点掉，误将文本发入新会话，而真正的确认卡片却未被批准。
2. **多会话待办**：后台会话遇到权限确认时会出现红色旗帜标记，常规前台监控无法处理后台未激活会话。
3. **macOS TCC 授权失效陷阱**：macOS 辅助功能授权默认绑定二进制的 `cdhash`（代码哈希）。每次重新编译代码，哈希改变，TCC 授权即刻失效，必须手动去「系统设置」重新勾选。

`gemini-allow` 针对上述痛点提供了完整的自动化解决方案。

---

## 核心特性

- 🎯 **双版本结构化精准识别 & `ConnectedFolderNSMenu` 原生派发（Gemini 1.156.8.1774+ & 旧版 100% 兼容）**：原生适配 1.156.8+ `ConnectedFolderNSMenu`（排除顶栏 `AXMenuBar`、穿透 `ConnectedFolderScrollContainerView -> FlippedDocumentView -> ClosureMenuItemView` 聚合子级 `AXStaticText`、利用 `TransparentSearchTextField` 搜索框过滤长列表秒选、兼容 `Remove <name>` / `All files & folders` 全盘芯片与 `NSOpenPanel` `Select Folder` 路径框回读防呆），同时支持新版 `InlineConfirmationCardView` / `PermissionShortcutBadge` 与旧版 `Command Return` 长后缀确认卡片，实现 `dispatch / rename / delete` 100% 纯 `native-ax` 零弹窗闭环。
- 🚩 **多会话自动跳转**：扫描 UI 树中带有「需要注意」标记的红色旗帜会话，优先处理当前会话，当前会话无待办时自动跳转至带旗会话并完成批准（具备冷却防抖，避免因用量限额导致的无效空跳）。
- 🔕 **非侵入式执行**：纯通过 macOS Accessibility API 执行 `AXPress`，不移动鼠标指针、不抢夺系统焦点、不模拟键盘全局击键。
- 🛡️ **固定单证书 `.p12` 与 SHA-1 指纹强锁定签名**：仓库内置固定代码签名包 `config/gemini-allow-local-code-sign.p12`（绝不动态重新生成随机证书），`scripts/build.sh` 自动提取并强锁定已安装二进制的持久证书 `certificate leaf` SHA-1 指纹，编译后经 `--selftest-quota` / `--selftest-events` / `--selftest-health` 全套自检与 leaf hash 一致性校验才原子替换，彻底杜绝多证书漂移或沙盒 ad-hoc 覆盖导致 macOS TCC 辅助功能掉权。
- 📊 **SwiftBar 菜单栏插件**：实时显示监控状态（运行/暂停/离线）、今日自动点击/续命/远程重连上线/远程重启次数与派发队列状态，支持菜单一键暂停、恢复、重启 Gemini 客户端、重启服务与快速查阅日志。
- 📱 **手机远程指令触发任意对话重新连接上线 (`REMOTE_RECONNECT_TITLE_PREFIX=*`) & 助手断连提示自动一步回连 (`ASSISTANT_RECONNECT_ENABLED=1`)**：在手机端向任意会话（默认 `*` 全会话，亦可按前缀限定）发送包含重连关键字（如 `重新上线`、`重连上线`、`连上本机`）的短消息时，Mac 端通过只读监听 `ChatInfo2.store` SQLite 新用户短回合水位线与未读角标事件，自动在对应会话发送 `连接上了`；当助手自身回复指出本机连接断开或引导发送「重新上线」时，Mac 端也通过独立通道 `ASSISTANT_RECONNECT_TEXT="连接上了，请继续"` 一步自动回连（支持 `ASSISTANT_RECONNECT_COOLDOWN_SEC=60` / `ASSISTANT_RECONNECT_MAX_CONSECUTIVE=2` 四层防循环与自回声排除），无需人工再手动敲 `重新上线`。
- ⚡ **SQLite + 诊断日志事件驱动（零定时盲扫切屏）与专用后台副窗口路由 (`DEDICATED_WORKER_WINDOW=1`)**：默认 `AUTO_CONTINUE_SWEEP_TOP_N=0` 彻底废除定时切 Tab 盲扫，后台跨会话巡检严格由 `ChatInfo2.store` 消息水位线（`ZMESSAGEINDEX` / `ZISUSERTURN` / `ZBYTESIZE` / `ZLASTUPDATEDTIME`）与 `diagnostic*.log` 协议事件驱动；所有后台派发、重命名与跨会话巡检自动路由至常驻后台副窗口，主窗口（Window #0）仅原地点击当前对话「允许」按钮，彻底零打扰。
- 🔄 **对话关键词远程重启 Gemini 客户端 (`REMOTE_RESTART`) + CLI / SwiftBar 一键重启**：在 `[管理]` 会话发送短令（如 `重启 Gemini`、`重启客户端`、`restart gemini`）时，守护进程礼让运行中的派发队列后优雅退出并重新拉起 `Gemini.app`，窗口就绪后自动切回触发会话回复 `Gemini 已重启并连接上了`；内置落盘持久化签名去重与全局冷却（`~/.gemini-allow.restart-state.json`）、启动历史基线保护与严格元讨论/长度过滤三层防连环重启机制，同时支持 `gemini-allow --restart-gemini` 与 SwiftBar 菜单一键重启。
- 🩺 **iOS 真机崩溃与 Jetsam 沙盒外桥接 (`ios-crash-bridge`)**：通过宿主机 LaunchAgent (`local.ios-crash-bridge`) 监听 `/tmp/ios-crash-bridge/requests/`，支持 `pymobiledevice3` / `idevicecrashreport -k` / `xcrun devicectl` / `CrashReporter/MobileDevice` 多后端增量拉取，同时解析 `bug_type 309` Crash 与 `bug_type 298` Jetsam 内存强杀，并经 `dwarfdump --uuid` 严格校验后调用 `xcrun atos` 输出 LLM 友好的 `/tmp/ios-crash-bridge/latest/summary.md`。
- 🎬 **跨端无缝动态资产与实况壁纸管线 (`ambient-asset-loop`)**：内置 Google Flow 单首帧只读回环喂图桥接（`flow_upload_bridge.py` + `flow_dom_injector.js`）、FFmpeg 帧精确静音无缝循环与 `3x2` 六宫格质检门禁（`make-seamless-loop`：支持 `9:16` `720x1280` / `16:9` `1280x720` `<= 2.0 MB` 移动游戏轻量 MP4、`<= 1.8 MB` VP9 WebM、App Preview 与 4K Lo-Fi 流）及 macOS 原生 Swift Live Photo 导出器（`make-live-photo`：`.heic MakerApple[17]` + `.mov still-image-time`），随附四大产品线 22 景成对锁镜提示词清单。
- 🔐 **Seatbelt 沙盒 Git 远程同步工作流 (`sandbox-git-workflow`)**：针对 Gemini Desktop macOS Seatbelt 沙盒拦截 `~/.gitconfig`、`osxkeychain (-50)` 与 `~/.ssh/config` 的限制，沉淀 `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1` 全局配置隔离与 `ssh.github.com:443` 按组织显式密钥路由规范，确保沙盒内 `fetch` / `pull` / `merge` / `rebase` / `commit` / `push` 可靠执行。
- 📂 **静默多账号授权目录解析与入队预检**：通过读取 `account_config`（protobuf field 4）与 `com.google.GeminiMacOS.plist` Security-Scoped Bookmarks，零 UI 探测当前活跃账号已挂载目录（`gemini-allow --authorized-folders` / `--resolve-mount <dir>`），并在 `gemini-dispatch-queue add` 阶段提前预警或按需拦截未授权目录（`--require-authorized`）。
- 🛡️ **备份上限卡片自动放行 & 性能退化自愈重启**：自动识别「无法完成备份 / Backup can’t be completed」阻断卡片并点击「继续」（`AUTO_DISMISS_BACKUP_LIMIT=1`）；新增 `AppHealthMonitor` 监控窗口扫描中位数延迟与连续 AX 超时，空闲且异常变慢时礼让队列后后台静默重启恢复（`AUTO_RESTART_ON_SLOW=1`）；支持原生 `AXVerticalScrollBar` 精确侧边栏滚动（`--sidebar-scroll`）。
- 🧪 **原生 AX 模型选择器切换 &「Neon 执行 ⇄ Carbon 自动 Code Review」打回闭环**：原生适配 Gemini 1.156.8+ `ModelSelectorView`（标准列表视图 `ServerModelRow` + 元素周期表视图 + 用量限额精准检出，已命中目标模型时零点击直通，右侧控件扫描跳过左侧长 `AXOutline` 杜绝 30~50+ 会话节点预算截断）；支持 `--model neon --review-model carbon` 一键开启「Neon 开发自测送审 → Carbon 独立实跑审查 → 不通过自动携带逐条反馈打回给 Neon 修复（超最大轮次自动转 `[阻塞][Review]` 熔断）→ 通过自动归档收口」，审查元数据与打回意见全程落盘于 `<state_dir>/review-chains/`，零污染业务 Git 工作区。
- 🔌 **零依赖 Stdio MCP 服务与一键多宿主接入**：内置纯标准库 `gemini_dispatch_mcp.py`（Python 3.9+，提供 `dispatch` / `review_task` / `status` / `patrol` / `rename` / `delete` / `resolve_mount`），配合 `scripts/setup-agent.sh` 一键接入 Antigravity、Codex、Claude Code 与 Cursor，以及 `scripts/doctor.sh` 全链路体检与 macOS CI 校验。
- ⚙️ **外部配置解耦**：匹配规则、会话重试间隔、心跳频率与远程重连策略均保存在 `~/.gemini-allow.conf`，热修改免重编译。

---

## 目录结构

```text
gemini-allow/
├── config/
│   ├── gemini-allow.conf.example         # 配置文件模板 (~/.gemini-allow.conf)
│   ├── gemini-allow-local-code-sign.p12  # 内置固定本地代码签名 PKCS#12 包
│   └── gemini-allow-local-code-sign.sha1 # 内置固定证书 40 位 SHA-1 指纹
├── docs/
│   └── RELAY.md                          # 单轮零历史原子接力 [Relay] 使用指南与提示词模板
├── launchagent/
│   ├── local.gemini-allow.plist.template     # gemini-allow LaunchAgent 描述模板
│   └── local.ios-crash-bridge.plist.template # ios-crash-bridge WatchPaths 守护模板
├── scripts/
│   ├── build.sh                          # 编译并签名 Swift 源码
│   ├── doctor.sh                         # 一键全链路体检（签名/TCC/队列/MCP）
│   ├── install.sh                        # 一键安装 gemini-allow + dispatch + crash-bridge + ambient-loop
│   ├── install-dispatch.sh               # 独立安装/迁移 dispatch（校验 cua-driver >= 0.73.7）
│   ├── install-crash-bridge.sh           # 独立安装并启动 iOS 真机崩溃日志桥接守护
│   ├── install-ambient-loop.sh           # 独立同步 ambient-asset-loop 资源与 CLI 软链
│   ├── setup-agent.sh                    # 一键接入 Antigravity/Codex/Claude/Cursor MCP
│   ├── setup-cert.sh                     # 本地持久化自签名证书初始化
│   └── uninstall.sh                      # 一键卸载清理
├── skills/
│   ├── ambient-asset-loop/               # 跨端无缝动态循环、Flow 首帧桥接与 Live Photo 管线
│   │   ├── SKILL.md
│   │   ├── assets/batch_manifest.json
│   │   ├── references/project_ambient_cookbook.md
│   │   └── scripts/
│   ├── gemini-task-dispatch/             # Gemini Desktop + agy + MCP 纯后台派发套件
│   │   ├── SKILL.md
│   │   ├── references/gemini-ui-map.md
│   │   └── scripts/
│   │       ├── gemini_dispatch_queue.py
│   │       ├── gemini_dispatch_mcp.py    # 零依赖 Stdio MCP Server
│   │       └── gemini_task_tracker.py
│   ├── ios-crash-bridge/                 # iOS 真机崩溃与 Jetsam 沙盒外桥接工具
│   │   ├── SKILL.md
│   │   ├── AGENT_USAGE.md
│   │   ├── scripts/
│   │   └── tests/test_ios_crash_bridge.py
│   └── sandbox-git-workflow/             # Gemini Desktop Seatbelt 沙盒 Git 远程同步技能
│       └── SKILL.md
├── .github/workflows/ci.yml              # macOS CI（Swift 0 警告编译 + 自测 + 单测）
├── sources/
│   └── gemini-allow.swift                # 核心守护进程源码
└── swiftbar/
    └── gemini-allow.5s.sh                # SwiftBar 菜单栏状态监控插件
```

---

## 快速安装

### 1. 克隆仓库
```bash
git clone https://github.com/HibernalGlow/gemini-allow.git
cd gemini-allow
```

### 2. 前置依赖
- **macOS 辅助功能权限**（`gemini-allow` 首次安装需授权一次，持久自签名保证重编不掉权）
- **可选兜底：`cua-driver >= 0.73.7`**（`--backend auto` 下默认全部走原生 `gemini-allow` Swift AX 引擎完成巡检、派发、重命名与删除，仅首次挂载全新未授权目录需打开 `NSOpenPanel` 时按需可选回退）

### 3. 执行一键安装
```bash
# 完整安装 gemini-allow + gemini-task-dispatch + ios-crash-bridge + ambient-asset-loop
./scripts/install.sh

# 按需单独安装：
./scripts/install.sh --allow-only
./scripts/install.sh --dispatch-only
./scripts/install.sh --crash-bridge-only
./scripts/install.sh --ambient-loop-only
```

脚本将自动完成：
1. 生成专属代码签名证书并导入钥匙串。
2. 编译并使用固定标识符签名 `gemini-allow` 二进制至 `~/.local/bin/gemini-allow`。
3. 初始化配置文件 `~/.gemini-allow.conf`。
4. 注册并启动 `local.gemini-allow` LaunchAgent 守护进程（开机自启、崩溃自动拉起）。
5. 自动检测并挂载 SwiftBar 菜单栏插件。
6. 迁移并安装 `gemini-task-dispatch` 至 `~/.local/share/gemini-task-dispatch` 与 `~/.local/state/gemini-dispatch`（建立 `~/.gemini/...` 反向软链兼容 `agy`，默认 `--backend auto` 优先使用原生 `gemini-allow` AX 引擎，可选接入 `gemini-dispatch-mcp`，并启动 `local.gemini-dispatch-queue` LaunchAgent）。
7. 安装 `ios-crash-bridge` 至 `~/.local/share/gemini-ios-crash-bridge` 与 `~/.local/bin/ios-crash-bridge`，初始化 `/tmp/ios-crash-bridge/` 并启动 `local.ios-crash-bridge` WatchPaths LaunchAgent（沙盒内任意 Agent 可直接执行 `ios-crash-bridge trigger --process <关键词> --print` 拉取已符号化的 iPhone 真机崩溃与 Jetsam 报告）。
8. 同步 `ambient-asset-loop` 至 `~/.local/share/ambient-asset-loop/`，并在 `~/.local/bin/` 下建立 `make-seamless-loop` 与 `make-live-photo` 快捷入口。

### 3. 授予系统辅助功能权限（仅首次需操作）
安装脚本会自动拉起 macOS「系统设置 > 隐私与安全性 > 辅助功能」面板：
1. 在列表中找到并开启 **`gemini-allow`**。
2. 若列表中未显示，点击下方 **`+`** 按钮，按 `Shift + Command + G` 粘贴：
   ```text
   ~/.local/bin/gemini-allow
   ```
   选中并添加，保持开关打开。

> 💡 **提示**：由于本项目已内置专属代码签名机制，完成上述授权后，即使未来拉取更新并重新编译，系统也不会要求再次授权！

---

## 常用操作与配置

### 状态控制
- **暂停 / 恢复全部监控**（含普通「允许」按钮点击与自动续命）：
  ```bash
  touch ~/.gemini-allow.STOP      # 暂停全部监控
  rm -f ~/.gemini-allow.STOP      # 恢复全部监控
  ```
- **仅暂停 / 开启 Relay 自动接力（免重启热开关，不影响普通「允许」按钮点击，与 `~/tasks/endless_relay/PAUSE` 双向兼容）**：
  - **SwiftBar 菜单栏**：点击顶栏图标，选择「暂停 Relay 自动接力 / 开启 Relay 自动接力」；暂停时顶栏会显示 ` · Relay关`。
  - **命令行 / 状态文件**：
    ```bash
    gemini-allow --pause-relay      # 或: gemini-allow relay off    / touch ~/.gemini-allow.NORELAY
    gemini-allow --resume-relay     # 或: gemini-allow relay on     / rm -f ~/.gemini-allow.NORELAY ~/tasks/endless_relay/PAUSE
    gemini-allow --toggle-relay     # 或: gemini-allow relay toggle
    gemini-allow --relay-status     # 或: gemini-allow relay status
    gemini-dispatch-queue relay-switch toggle   # 或: gemini-dispatch-queue config --relay toggle
    ```
- **查看实时日志与派发失败取证**：
  ```bash
  tail -f ~/.local/state/gemini-dispatch/gemini-allow.log
  tail -f ~/.local/state/gemini-dispatch/dispatch-queue.log
  ~/.local/share/gemini-task-dispatch/scripts/gemini_dispatch_queue.py failures --limit 10
  ```
- **重启 Gemini 客户端**（CLI / SwiftBar 一键重启）：
  ```bash
  gemini-allow --restart-gemini   # 或: gemini-allow restart-gemini
  ```
- **授权目录静默探测 & 纯 `native-ax` 零弹窗锁定 & 多宿主 MCP 接入**：
  ```bash
  gemini-allow --authorized-folders        # 输出活跃账号已授权挂载目录 JSON
  gemini-allow --resolve-mount ~/Develop   # 校验目录是否在已授权树内
  # 宿主机重编新版 gemini-allow 后，清除 queue-config.json 中的 allow_cua_fallback 以彻底锁定 100% 纯 native-ax 模式：
  ~/.local/bin/gemini-allow-rebuild && ~/.local/bin/gemini-dispatch-queue config --clear-allow-cua-fallback
  bash scripts/doctor.sh                   # 一键环境、签名、TCC、LaunchAgent 与 MCP 握手体检
  bash scripts/setup-agent.sh --agent all  # 一键接入 Antigravity / Codex / Claude Code / Cursor
  ```
- **重启服务**：
  ```bash
  launchctl kickstart -k gui/$(id -u)/local.gemini-allow
  ```

### 自定义配置 (`~/.gemini-allow.conf`)

```ini
# 权限确认卡片允许按钮附加匹配特征（新版 1.156.8+ 与旧版已原生结构化兼容，短词按剥离角标后的完整标题精确匹配）
ALLOW_NEEDLE=允许，键盘快捷键为 Command Return|允许一次，键盘快捷键为 Command Return|继续，键盘快捷键为 Command Return|Allow，键盘快捷键为 Command Return|Allow, keyboard shortcut Command Return|Allow once, keyboard shortcut Command Return|Continue, keyboard shortcut Command Return|允许|允許|Allow|允许一次|允許一次|Allow once|始终允许|一律允許|Always allow|在此对话中允许|在這個對話中允許|允許此對話使用|Allow for this chat

# 待办/异常会话标记
FLAG_NEEDLE=需要注意|Needs attention

# 带旗会话起始冷却时间（秒，连续未命中会指数退避至上限 300s）
SESSION_RETRY_SEC=60

# 切换会话后首次等待界面渲染耗时（毫秒，随后渐进重扫最多 ~3.5s）
SWITCH_WAIT_MS=800

# 日志心跳频率
HEARTBEAT_TICKS=25
```

---

## 卸载

如需彻底移除服务与插件：
```bash
./scripts/uninstall.sh
```

---

## 开源协议

本项目基于 [MIT 协议](LICENSE) 开源。

## 指定模型派发与「Neon 执行 ⇄ Carbon Review」自动打回闭环

支持在派发或接力时显式指定执行模型（`--model {neon,carbon,hydrogen,auto}`，兼容中文 `自动`），并可一键开启 **Neon 执行 → Carbon 自动 Code Review → 不通过自动打回给 Neon 重修** 全自动闭环（状态与反馈文件全部保存在 `~/.local/state/gemini-dispatch/review-chains/`，绝不污染业务 Git 仓库）：

```bash
# 1) 一键派发：Neon 负责编码与自测，完成后自动唤起 Carbon 进行独立 Code Review（最多打回 3 轮，侧边栏仅保留最近 1 条归档记录）
PROMPT_B64="$(python3 -c 'import base64,sys; print(base64.b64encode(sys.stdin.read().encode()).decode())' <<'EOF'
请完成目标模块重构、补充单元测试并确保全部通过。
EOF
)"
~/.local/bin/gemini-dispatch-queue add \
  --title "[进行中][MyProj]核心状态机重构" \
  --dir "/abs/path/to/MyProj" \
  --branch "feat/state-machine" \
  --model neon \
  --review-model carbon \
  --max-review-rounds 3 \
  --keep-review-history 1 \
  --prompt-b64 "$PROMPT_B64"

# 2) 可选配置全局默认执行模型 / 默认审查模型（写入 queue-config.json，热生效）
~/.local/bin/gemini-dispatch-queue config --default-model neon --default-review-model carbon
~/.local/bin/gemini-dispatch-queue config --clear-default-review-model

# 3) 查看所有审查链或单条审查链进度（执行端与审查端会自动调用 --phase submit / rework / approve 完成交接）
~/.local/bin/gemini-dispatch-queue review --list
~/.local/bin/gemini-dispatch-queue review --chain-id "<chain_id>" --phase status
```

- **闭环状态流转**：
  1. **送审（`--phase submit`）**：`Neon` 完成编码与本地 `git commit`（校验工作区干净）后调用 `submit`，自动归档为 `[已完成][项目]<标题> (R1提交送审)` 释放目录锁，并自动派发 `[进行中][Review][项目]<标题> (R1)`（`--model carbon`）。
  2. **打回重修（`--phase rework`）**：若 `Carbon` 实跑测试或代码审查发现问题，将具体文件行号与修复要求写入 `<state_dir>/review-chains/<chain_id>-R1-feedback.md`，自动归档当前审查窗为 `[已完成][Review][项目]<标题> (R1打回)` 并派发 `[进行中][Fix-R2][项目]<标题>`（`--model neon`）；若达到 `--max-review-rounds` 仍未通过，自动重命名为 `[阻塞][Review][项目]<标题> (达到最大打回轮次R<N>)` 熔断保留现场。
  3. **验收通过（`--phase approve`）**：`Carbon` 审查全绿通过后自动归档为 `[已完成][Review][项目]<标题> (R<N>通过)` 并清理更早轮次已完成旧会话。

## 单轮零历史原子接力（`gemini-dispatch-queue relay`）

针对需要连续多轮迭代的大型专项工程，使用 `[进行中][Relay][项目]<轨道与波次>` 配合 `gemini-dispatch-queue relay` 实现**一轮一新窗、零历史上下文膨胀、双层无损规则拼装与旧完成窗自动清理**（完整目录约定、参数表、`base_contract.md` 骨架与给任意 `[管理]` 会话复制即用的提示词模板见 **[`docs/RELAY.md`](docs/RELAY.md)**）：

```bash
# 当前波次测试通过并 git push 干净后，单条命令完成：释放账本锁 + 20s 后归档当前窗 + 自动淘汰旧完成窗 + 拼装派发下一波
HOME="$HOME" \
GEMINI_DISPATCH_STATE_DIR="$HOME/.local/state/gemini-dispatch" \
~/.local/bin/gemini-dispatch-queue relay \
  --track "engine-core" \
  --wave 1 \
  --state-file "$HOME/tasks/myproj_relay/engine-core/relay_state.json" \
  --current-match-title "[进行中][Relay][MyProj]引擎专项 W1" \
  --completed-title "[已完成][Relay][MyProj]引擎专项 W1 核心骨骼焊接" \
  --next-title "[进行中][Relay][MyProj]引擎专项 W2 步态缓冲与碰撞门禁" \
  --dir "/abs/path/to/MyProj-wt-engine-core" \
  --branch "feat/relay-engine-core" \
  --base-contract "$HOME/tasks/myproj_relay/engine-core/base_contract.md" \
  --handoff-json "$HOME/tasks/myproj_relay/engine-core/handoff.json" \
  --next-spec "$HOME/tasks/myproj_relay/engine-core/next_wave_spec.md" \
  --keep-history 1 \
  --delay-sec 20
```

- **无损停表刹车阀**：`touch ~/tasks/<proj>_relay/<track>/PAUSE`（单轨）或 `touch ~/tasks/<proj>_relay/PAUSE`（全轨），当前波次完整提交归档后自动停稳，不强杀运行中任务；删除 `PAUSE` 后按现有 `base_contract.md + handoff.json + next_wave_spec.md` 重新 `add` 即可无缝续跑。

## 忽略限额开关（Hydrogen 兜底模式）

针对部分账号在 Pro / Task 额度耗尽后仍可使用 **Hydrogen** 继续运行并触发「允许」确认按钮的场景，提供双端互通热开关（`<= 1.5s` 热生效，无需重编译）：

```bash
# 开启忽略限额（继续自动点击「允许」、跨会话红旗跳转、断连续命，并在派发新对话时自动尝试切换至 Hydrogen）
~/.local/bin/gemini-allow quota ignore
# 或通过队列 CLI 同步切换
~/.local/bin/gemini-dispatch-queue config --ignore-quota on

# 查看当前状态 / 恢复默认限额暂停保护
~/.local/bin/gemini-allow quota status
~/.local/bin/gemini-allow quota enforce
```

也可在 `~/.gemini-allow.conf` 中设置 `IGNORE_QUOTA=1` 作为常驻默认值。开启后仅忽略用量限额提示，「需要重新登录」「你已让系统停止回答」等非限额硬停止依然正常拦截；P0 最高优先级的远程「重新上线 / 重新连接」在任何限额状态下均无条件响应。

## 锁屏纯后台 AX 派发与无人值守防休眠

- **锁屏后台纯 AX 派发（默认开启）**：当运行 `--backend auto|native-ax` 时，`gemini-dispatch-queue` 会在锁屏期间先调用 `gemini-allow --list-sidebar` 校验 `Gemini.app` 的 Accessibility 树是否仍然可读；若可读则允许以纯后台 `--no-focus-steal` 模式继续派发（使用已授权目录芯片 / 主目录）、重命名与清理，并严禁在锁屏态提权焦点或回退 `cua`。若某个新目录必须弹出需要前台交互的 `NSOpenPanel` 或显示器已休眠导致 AX 不可读，任务会无损退回 `pending/`（不消耗 `attempts`），待解锁后继续。可通过 `gemini-dispatch-queue config --allow-screen-locked off|on` 随时开关。
- **Mac mini 无人值守防休眠（可选 `IOKit.pwr_mgt` 断言）**：在 `~/.gemini-allow.conf` 设置 `KEEP_AWAKE_MODE=display`（或仅防系统休眠的 `system`，默认 `off`、`KEEP_AWAKE_AC_ONLY=1`）并重启守护进程，可在插电状态下通过 macOS 官方 `IOPMAssertionCreateWithName` 阻止闲置息屏/锁屏；无外接显示器的 Mac mini 建议同时关闭“关闭显示器后锁定屏幕”或搭配 HDMI EDID 欺骗器。
