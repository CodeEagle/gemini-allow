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

- 🎯 **精确过滤机制**：严格匹配 `允许，键盘快捷键为 Command Return` 后缀，并内置排除词列表（`拒绝`、`取消`、`删除`、`密码`、`Keychain` 等），彻底杜绝正文误触与高危操作。
- 🚩 **多会话自动跳转**：扫描 UI 树中带有「需要注意」标记的红色旗帜会话，优先处理当前会话，当前会话无待办时自动跳转至带旗会话并完成批准（具备冷却防抖，避免因用量限额导致的无效空跳）。
- 🔕 **非侵入式执行**：纯通过 macOS Accessibility API 执行 `AXPress`，不移动鼠标指针、不抢夺系统焦点、不模拟键盘全局击键。
- 🛡️ **持久化代码签名**：自动在本地登录钥匙串创建并配置专属自签名代码签名证书，固定 Designated Requirement。无论后续如何重编译或更新代码，辅助功能授权永久生效，绝不掉权。
- 📊 **SwiftBar 菜单栏插件**：实时显示监控状态（运行/暂停/离线）、今日自动点击与自动续命次数，支持菜单一键暂停、恢复、重启服务与快速查阅日志。
- 🔄 **断连自动续命（可选开启 `AUTO_CONTINUE_ENABLED=1`）**：检测到流式中断、连接管道关闭或本地工作区通道断开时，自动回复「继续」或点击「重试」恢复任务（默认关闭，开启后受草稿保护、冷却间隔、连续上限及可选标题前缀约束）。
- ⚙️ **外部配置解耦**：匹配规则、会话重试间隔、心跳频率等均保存在 `~/.gemini-allow.conf`，热修改免重编译。

---

## 目录结构

```text
gemini-allow/
├── config/
│   └── gemini-allow.conf.example    # 配置文件模板 (~/.gemini-allow.conf)
├── launchagent/
│   └── local.gemini-allow.plist.template # LaunchAgent 描述模板
├── scripts/
│   ├── build.sh                     # 编译并签名 Swift 源码
│   ├── install.sh                   # 一键安装部署服务与插件
│   ├── setup-cert.sh                # 本地持久化自签名证书初始化
│   └── uninstall.sh                 # 一键卸载清理
├── sources/
│   └── gemini-allow.swift           # 核心守护进程源码
└── swiftbar/
    └── gemini-allow.5s.sh           # SwiftBar 菜单栏状态监控插件
```

---

## 快速安装

### 1. 克隆仓库
```bash
git clone https://github.com/HibernalGlow/gemini-allow.git
cd gemini-allow
```

### 2. 执行一键安装
```bash
./scripts/install.sh
```

脚本将自动完成：
1. 生成专属代码签名证书并导入钥匙串。
2. 编译并使用固定标识符签名 `gemini-allow` 二进制至 `~/.local/bin/gemini-allow`。
3. 初始化配置文件 `~/.gemini-allow.conf`。
4. 注册并启动 LaunchAgent 守护进程（开机自启、奔溃自动拉起）。
5. 自动检测并挂载 SwiftBar 菜单栏插件。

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
- **暂停监控**：
  ```bash
  touch ~/.gemini-allow.STOP
  ```
- **恢复监控**：
  ```bash
  rm -f ~/.gemini-allow.STOP
  ```
- **查看实时日志**：
  ```bash
  tail -f ~/Library/Logs/gemini-allow.log
  ```
- **重启服务**：
  ```bash
  launchctl kickstart -k gui/$(id -u)/local.gemini-allow
  ```

### 自定义配置 (`~/.gemini-allow.conf`)

```ini
# 目标按钮匹配特征（支持 | 分隔多条，保留快捷键后缀避免误点正文）
ALLOW_NEEDLE=允许，键盘快捷键为 Command Return|允许一次，键盘快捷键为 Command Return|继续，键盘快捷键为 Command Return|Allow，键盘快捷键为 Command Return|Allow, keyboard shortcut Command Return|Allow once, keyboard shortcut Command Return|Continue, keyboard shortcut Command Return

# 待办/异常会话标记
FLAG_NEEDLE=需要注意|Needs attention

# 带旗会话起始冷却时间（秒，连续未命中会指数退避至上限 300s）
SESSION_RETRY_SEC=60

# 切换会话后首次等待界面渲染耗时（毫秒，随后渐进重扫最多 ~3.5s）
SWITCH_WAIT_MS=800

# 日志心跳频率
HEARTBEAT_TICKS=25

# === 可选：断连自动续命（默认关闭 0，设为 1 开启） ===
AUTO_CONTINUE_ENABLED=0
AUTO_CONTINUE_TEXT=继续
# 可选前缀过滤（如仅自动恢复 [进行中] 开头的任务会话；留空不限制）
AUTO_CONTINUE_TITLE_PREFIX=
AUTO_CONTINUE_COOLDOWN_SEC=90
AUTO_CONTINUE_MAX_RETRIES=3
```

### 断连自动续命与安全机制（可选功能）
- **默认关闭**：`AUTO_CONTINUE_ENABLED=0`，升级后原有「只点允许」行为零变化；在 `~/.gemini-allow.conf` 设为 `1` 并重启服务即可启用。
- **多信号探测**：结合 UI 报错视图、`diagnostic*.log` 协议断连事件、`ChatInfo2.store` 非加密元数据回合对比及正交语义规则，减少误触发。
- **安全护栏**：输入框已有用户草稿时不覆盖；遇到用量上限（`usage limit`）、需重新登录或人工停止时不发送；支持 `AUTO_CONTINUE_TITLE_PREFIX`（如 `[进行中]`）限定作用域。
- **编译依赖**：源码链接系统自带的 `-lsqlite3`（随 Xcode Command Line Tools 提供，`build.sh` 已自动传入）。

---

## 卸载

如需彻底移除服务与插件：
```bash
./scripts/uninstall.sh
```

---

## 开源协议

本项目基于 [MIT 协议](LICENSE) 开源。
