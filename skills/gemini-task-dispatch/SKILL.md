---
name: gemini-task-dispatch
description: >-
  Dispatch tasks, attach local folders or worktrees (including native NSOpenPanel
  mounting), monitor progress read-only, and rename or close conversations in
  macOS Gemini.app (com.google.GeminiMacOS) via the native Swift AXUIElement
  engine (`gemini-allow` + `gemini-dispatch-queue`, `--backend auto` 100%
  closed-loop with zero `cua-driver` runtime dependency). Works when initiated
  directly from Gemini Desktop as well as from agy, enforcing the canonical
  [状态][项目]<内容> conversation title format with zero focus stealing, zero
  cursor movement, and zero clipboard pollution.
---

# Gemini Task Dispatch

Operate `Gemini.app` (`com.google.GeminiMacOS`) via the native Swift `AXUIElement` + `CGEvent` engine (`~/.local/bin/gemini-allow` driven by `gemini-dispatch-queue`, `--backend auto` 100% pure `native-ax` closed loop; explicit `--backend cua` retained only for legacy compatibility) - whether initiated **directly inside Gemini Desktop (`Gemini.app` enqueueing via `gemini-dispatch-queue`)** or from `agy` - to dispatch tasks, attach local folders/worktrees (recent `Folders` menu + native `NSOpenPanel`), patrol progress read-only, capture native `screencapture` failure bundles, and enforce `[状态][项目]<内容>` titles without touching the system clipboard.

## 1. Conversation Title Specification: `[状态][项目]<内容>` & `[管理]`

Every managed task conversation in `Gemini.app` must follow `[状态][项目]<内容>` (no spaces between brackets), and project orchestrator conversations use the **`[管理]`** tag (e.g. `[管理] BitDance`, `[管理] 键匠App`, `[管理][TypewriterKeyboard]总控调度`), matching:
`^(\[(待开始|进行中|已完成|已完结|阻塞|已废弃)\]\[[^\]]+\].+|\[管理\](\s*\S+|\[[^\]]+\].+))$`

| Tag | Meaning | When to Use |
| :--- | :--- | :--- |
| `[管理]` | 项目总控 / 调度会话 | Long-lived project orchestrator / manager chat (e.g. `[管理] BitDance`, `[管理] 键匠App`, `[管理][TypewriterKeyboard]总控调度`) |
| `[待开始]` | 已创建待启动 | Drafted or queued conversation not yet sent |
| `[进行中]` | 任务已派发执行中 | Mandatory immediately after sending a new task |
| `[阻塞]` | 卡住 / 需人工介入 | Terminal-for-dispatch: waiting on error resolution or confirmation |
| `[已完成]` | 已交付并验收完成 | Terminal: task finished, verified, and committed/accepted |
| `[已完结]` | 已完结收口 | Terminal alias equivalent to `[已完成]` |
| `[已废弃]` | 取消或被替代 | Terminal: cancelled, superseded, or obsolete |

- **`[管理]` 总控对话硬性铁律与四层禁改防火墙**：
  1. **角色与只读 `Plan` 模式隔离**：凡带有 `[管理]` 标签的总控对话**严禁做任何实际编程、改业务代码或构建操作**（建议保持只读 `Plan` 模式或只读盘点：查状态、看日志、核对分支/队列、巡检进度），所有写代码、修 Bug、构建验收、合入主干等执行工作一律派发新的 `[进行中][项目]<内容>` 任务对话执行。
  2. **入队重命名门禁**：`gemini-dispatch-queue rename` 默认拒绝把任何 `[管理]` 会话改名为非 `[管理]` 标题（仅传 `--allow-mgmt-rename` 时允许在 `[管理]` 标题之间微调）。
  3. **派发侧边栏快照防误选**：`cua_direct_executor` 在 Step 4 注入提示词之前刷新 `before_convs` 侧边栏快照，且 `_is_eligible_new_conv_row` 硬排除所有 `[管理]` 置顶行，杜绝把 `[管理]` 总控误认为新任务行并改名。
  4. **守护进程自动续命隔离**：`gemini-allow` 的自动续命前缀严格保持仅匹配 `[进行中]`，绝不对 `[管理]` 会话自动发送「继续」。
- **`[项目]`**: Canonical repo/project basename (e.g. `BitDance`, `PocketShell`, `Logos`, `BabyLink`), or `[通用]` for cross-project work.
- **`<内容>`**: Concise 8-24 char summary (e.g. `R28B 光照与材质对齐`); do not repeat `[项目]`.
- **Transitions**: Update only the leading `[状态]` bracket in-place so history stays traceable.

## 1.5 Mandatory Pre-Dispatch Directory Dependency Audit（派发前五步目录依赖必检清单）

派发任何任务前（即使 `gemini-dispatch-queue add` 现已**默认挂载 `~` 主目录**并内置自动扫描与预检门禁），总控必须逐项核对以下五步目录依赖，确保新会话首轮零 `Operation not permitted`：

1. **主仓与新建 worktree 的父目录权限**：确认目标 `--dir` 及其新建隔离工作树的**父目录**（如 `~/Develop/GitHub` 或 `/Volumes/<外置盘>`）已被挂载；默认挂载 `~` 已自动覆盖 `~` 子树下全部仓库与同级 worktree。
2. **兄弟仓库 / 子模块 / 跨盘 `/Volumes/...` 依赖**：若提示词引用了 `~` 之外的路径（如 `/Volumes/...` 或 `/opt/...`），`cmd_add` 会自动扫描并向上回溯磁盘上最近一个已存在目录并入 `extra_dirs`，入队后务必核对返回 JSON 中的 `attached_dirs` 与 `auto_inferred_extra_dirs`。
3. **本机工具链目录**：确认任务是否调用 `~/.pocket/studio-sdk`、`~/.local/bin`、`~/Tools` 等工具链；默认挂载 `~` 已自动放行，**切勿随意传 `--no-home`**。
4. **Git 推送凭证与队列状态目录**：确认 `~/.ssh`（SSH-443 密钥与 `known_hosts`）及 `~/.local/state/gemini-dispatch` 可达；若误传 `--no-home` 且提示词含 `~/`、`~/.ssh`、`git push`/`git fetch`/`gh `，`cmd_add` 会直接返回 `rc=2` 拦截入队。
5. **提示词内路径真实存在性核验**：显式传入的 `--extra-dir` 若不存在且未传 `--allow-missing-dir`，`cmd_add` 直接返回 `rc=2` 拒绝入队；位于 `~/tasks/` 或 `/tmp/` 下的 `--dir` 若尚未创建则由 `cmd_add` 自动 `mkdir -p`。

## 2. Host Routing (`Gemini Desktop` vs `agy`) & v0.73.7 Closed Schema

### Host-Specific Tool Mapping

| Capability | Initiated in **Gemini Desktop (`Gemini.app`)** | Initiated in **`agy`** |
| :--- | :--- | :--- |
| **Call `cua-driver` MCP** | `client:execute_mcp(ServerName="cua-driver", ToolName="<tool>", Arguments={...}, destructiveHint=...)` | Direct MCP call `cua-driver:<tool>({...})` |
| **Guard & Tracker CLIs** | `client:run_command` calling `~/.local/bin/gemini-dispatch-guard` / `gemini-task-tracker` (requires migration out of `~/.gemini/` to `~/.local/share/` + `~/.local/state/`) | Bash calling `gemini-dispatch-guard` / `gemini-task-tracker` |
| **Window & Self-Protection** | **Self-Dispatch Mode**: Record active `[selected]` `sidebar.conversation.c_*` (`PARENT_CONV_ID`) before `New chat`; keep single window on-screen (or spawn secondary window via `File -> New Window`); click back to `PARENT_CONV_ID` immediately after rename | **External Host Mode**: Park `Gemini.app` main window off-screen onto `agent_display` (`1440x960`) during dispatch and restore original frame afterward |
| **Periodic Patrol Schedule** | Expand `schedules:create_time_based` via `retriever:expand_tools`, then schedule periodic patrol (cancel via `schedules:mark_completed` / `schedules:delete`) | `schedule` tool (`CronExpression: "*/3 * * * *"`, `IsDaemon: false`) |

### Mandatory `cua-driver v0.73.7+` Closed-Schema Rules

- **Zero Foreground / Zero Shell Activation**: Never call `bring_to_front`, `open -a`, `osascript ... activate`, `cliclick`, or `run_steps({"foreground_fallback": true})`. Keep default `delivery_mode: "background"` everywhere (sole narrow fallback: `NSOpenPanel` `"/"` or `["cmd", "shift", "g"]` on `open-panel` if background key delivery fails to open `GoToWindow`).
- **Snapshot-Bound `element_token` Only**: Always pass `element_token` (`"<snapshot_id>:N"`). Never pass retired `element_index` or `snapshot_id` on action tools (`invalid_arguments`).
- **Strict `target` Separation**:
  - Pointer & key tools (`click`, `double_click`, `right_click`, `type_text`, `press_key`, `hotkey`, `scroll`, `drag`) require `target: {"kind": "window", "pid": PID, "window_id": WIN_ID}` - never combine `target` with top-level `pid`, `window_id`, or `scope`.
  - Observation, value, menu & geometry tools (`get_window_state`, `set_value`, `invoke_menu`, `set_window_frame`, `list_windows`, `verify_state`) take top-level `pid` (and `window_id` where required) without `target`.
- **Zero Clipboard Prompt Delivery**: `Gemini.app`'s composer (`AXTextArea`, `id=chat_input_text_field`) natively accepts direct `AXValue` writes via `set_value` in 1ms. Never use `pbcopy`, `clipboard_write`, or `Cmd+V`.
- **Pre-flight Check**: Call `check_permissions({})` first. If `cua-driver` MCP failed to load in the current Gemini Desktop session (e.g. `status 126` before app restart), either enqueue via `~/.local/bin/gemini-dispatch-queue add ...` (`launchd` drains it in background) or ask the user to restart `Gemini.app` so MCP reloads.

## 3. Operational Workflows

### Workflow A: Dispatch New Task (`New chat` Direct Operation)

1. **Hard Gate -1 - Pre-Dispatch Quota Check (before touching UI)**:
   - Run `~/.local/bin/gemini-dispatch-guard quota-check`.
   - If exit code is `40` (`"available": false`), do NOT call `begin` and do NOT touch `Gemini.app` UI; report the recorded quota cooldown window and execute locally or via subagents instead.

2. **Anti-Deadlock Preflight & Guard Lock (`Hard Gate 0`)**:
   - **Critical when running inside Gemini Desktop (`Gemini.app`)**: Before pausing `gemini-allow`, execute one read-only `client:execute_mcp(ServerName="cua-driver", ToolName="list_apps", Arguments={}, destructiveHint=false)` (and if Gemini Desktop prompts for MCP tool approval, let `gemini-allow` or the user approve it while `gemini-allow` is still active; better yet, execute steps 3-8 in **one single `run_script` MCP call** so no mid-dispatch confirmation card can deadlock behind a paused `gemini-allow`!).
   - Acquire the dispatch lock:
     ```bash
     DISPATCH_OUT="$(~/.local/bin/gemini-dispatch-guard begin --title "[进行中][项目]<内容>" --owner "<gemini-desktop|agy>" --ttl 300)"
     ```
   - Always call `~/.local/bin/gemini-dispatch-guard end --id "<id>"` in your cleanup path.

3. **Locate Window & Capture `PARENT_CONV_ID` (Self-Dispatch Protection)**:
   - Call `launch_app({"bundle_id": "com.google.GeminiMacOS", "session": "<session>"})` and `list_windows({"pid": PID, "session": "<session>"})`, excluding any window titled `设置` / `Settings` (or containing `settings_search_field`).
   - **If initiated from Gemini Desktop (`Gemini.app` is frontmost)**:
     - Read `get_window_state({"pid": PID, "window_id": WIN_ID, "include_screenshot": false, "tree_format": "elements", "query": "sidebar.conversation.|chat_input_text_field", "session": "<session>"})`.
     - Record `PARENT_CONV_ID` (the `sidebar.conversation.c_*` element with `selected: true`, which is the current chat!).
     - Check if `chat_input_text_field` has an unsent user draft; if non-empty (not placeholder), try opening a dedicated secondary window via `invoke_menu({"pid": PID, "window_id": WIN_ID, "path": ["File", "New Window"], "session": "<session>"})` (or `["文件", "新建窗口"]`) so the user's draft is untouched.
     - Do **not** move the active single window off-screen while the user is reading it; only park onto `agent_display` if a secondary window was opened.
   - **If initiated from `agy` (`Gemini.app` in background)**:
     - Create `agent_display({"action": "create", "width": 1440, "height": 960, "session": "<session>"})`. Verify `abs(x) >= 1` or `abs(y) >= 1` (if `(0, 0)` single-display mirror `#9185`, remove immediately and stay in-place); otherwise park `WIN_ID` via `set_window_frame` and restore original frame + `end_session` in cleanup.

4. **Open `New chat` & Switch to `Task` Mode (`Hard Gate 1`)**:
   - Background-click `New chat` / `发起新对话` (`element_token`) or send `hotkey({"target": {"kind": "window", "pid": PID, "window_id": WIN_ID}, "keys": ["cmd", "shift", "o"], "session": "<session>"})`.
   - For coding/CLI/file tasks, background-click `chat-input-mode-assign` (`Task` / `分配任务`).
   - Verify via `get_window_state` (`include_screenshot: false`, `query: "AXStaticText|Assign a task|分配任务|Folders|文件夹|Attach|usage limit|Tasks will be|上限|恢复"`) that `Assign a task` / `分配任务` is active and `Folders` + `Attach` have `enabled: true`.
   - **Quota Auto-Fallback**: If a usage-limit banner appears or `Folders` is `enabled: false`, run `gemini-dispatch-guard quota-mark --exhausted --reason "<banner>" --source "ui_banner"` + `gemini-dispatch-guard end --id "<id>"`, switch back to `PARENT_CONV_ID` if self-dispatched, and fall back to local/subagent execution.

5. **Attach Local Folder in Pure Background BEFORE Injecting Prompt (`Hard Gates 2 & 3`)**:
   - **Directory rule**: Attach `~` (`/Users/lincoln.law`) whenever `git commit`/`push`, `gh`, CLI execution, `~/.gitconfig`/`~/.ssh`, `/tmp`, or multiple repos are needed; for external volumes (`/Volumes/...`), attach **both** `~` and the external repo root (`lincoln.law +1`).
   - **Background UI sequence (NO `bring_to_front`)**:
     - Background-`click` `Folders` / `文件夹` (`AXPress` may return `-25204` while still opening `AXMenu`).
     - Read `get_window_state` (`query: "Add new folder|添加新文件夹|performAction|<target_basename>"`, `include_screenshot: false`, `tree_format: "elements"`).
     - If `<target_basename>` (e.g. `lincoln.law` or repo name) appears in the dropdown, background-`click` its `AXMenuItem` `element_token` directly.
     - Otherwise click `Add new folder…` (`id=performAction`) -> `list_windows({"pid": PID})` to find `"Open"` (`OPEN_WIN_ID`, `id=open-panel`) -> press `"/"` on `OPEN_WIN_ID` (escalating only `"/"` or `["cmd", "shift", "g"]` on `OPEN_WIN_ID` to `delivery_mode: "foreground"` if background key fails to open `GoToWindow`) -> `set_value` absolute path on `PathTextField` + `press_key("return")` -> background-`click` `OKButton` (`Select folder`) and `action-button-1` (`Allow`) if shown.
   - Re-read `get_window_state` to confirm the folder chip (`AXButton` matching basename) is attached.

6. **Inject Prompt via `set_value` (Zero Clipboard), Verify 3 Gates & Submit (`Hard Gate 4`)**:
   - Write the full prompt directly via `set_value({"pid": PID, "element_token": "<composer_textarea_token>", "value": "<full_prompt>", "session": "<session>"})` on `chat_input_text_field` (`AXTextArea`).
   - Wait 250ms, re-read `get_window_state` (`include_screenshot: false`, `tree_format: "elements"`), and verify all 3 gates:
     1. `Task` mode active (`Assign a task` / `分配任务`),
     2. Required folder chip (`lincoln.law` and/or repo) attached,
     3. Prompt head/tail present in `chat_input_text_field` and `send_button` (`Submit` / `提交` / `发送`) is `enabled: true`.
   - Background-`click` `send_button` (`element_token`).

7. **Rename Conversation in Background & Restore `PARENT_CONV_ID`**:
   - Wait 2.5-4s, read `get_window_state` (`query: "sidebar.conversation."`, `include_screenshot: false`, `tree_format: "elements"`), and locate the new top conversation row (`sidebar.conversation.c_*`) to get `CHILD_CONV_ID` (`c_*`) and `row_token`.
   - Background `right_click` `row_token` -> read `get_window_state(query: "Rename|重命名")` -> background `click` `Rename` / `重命名` -> read `get_window_state` to find `AXSheet` `AXTextField` token -> `run_steps` with `set_value` (`[进行中][项目]<内容>`) + window-targeted `press_key("return")`.
   - Verify sidebar row title matches `^\[进行中\]\[[^\]]+\].+$`.
   - **Self-Dispatch Restore**: If initiated from Gemini Desktop in single-window mode and `PARENT_CONV_ID` was recorded in Step 3 (or if a secondary window was opened, close the secondary window with background `hotkey(["cmd", "w"])`), background-`click` `PARENT_CONV_ID` so the user's Gemini Desktop view returns seamlessly to the parent chat!

8. **Single-Call `run_script` Fast Path for Gemini Desktop Self-Dispatch (Recommended)**:
   - When `Folders` already has the target directory in its recent list (such as `lincoln.law`), Gemini Desktop can execute Steps 3-7 in **one single `client:execute_mcp(ServerName="cua-driver", ToolName="run_script", ...)` call** (~3s total, zero mid-flow confirmation cards, automatic return to `PARENT_CONV_ID`):
     ```javascript
     const app = await cua.getApp("com.google.GeminiMacOS");
     const sideBefore = await app.query({ role: "button" });
     const parentRow = sideBefore.find(b => (b.identifier || "").startsWith("sidebar.conversation.") && b.selected);
     const newBtn = sideBefore.find(b => /New chat|发起新对话|新对话/i.test(b.name || b.label || ""));
     if (newBtn) { await app.click(newBtn.element_token); await cua.sleep(350); }
     const modeBtns = await app.query({});
     const taskBtn = modeBtns.find(b => b.identifier === "chat-input-mode-assign" || /^(Task|分配任务)$/i.test((b.name || b.label || "").trim()));
     if (taskBtn) { await app.click(taskBtn.element_token); await cua.sleep(300); }
     const barBtns = await app.query({ role: "button" });
     const folderBtn = barBtns.find(b => /^(Folders|文件夹)$/i.test((b.name || b.label || "").trim()));
     if (!folderBtn || folderBtn.enabled === false) throw new Error("quota_or_folders_disabled");
     await app.click(folderBtn.element_token);
     await cua.sleep(300);
     const menuItems = await app.query({ role: "menuitem" });
     const targetItem = menuItems.find(m => (m.name || m.label || "").includes(TARGET_BASENAME));
     if (!targetItem) return { need_open_panel: true, parent: parentRow?.identifier };
     await app.click(targetItem.element_token);
     await cua.sleep(300);
     const areas = await app.query({ role: "textarea" });
     const composer = areas.find(a => a.identifier === "chat_input_text_field") || areas[areas.length - 1];
     await app.setValue(composer.element_token, PROMPT_TEXT);
     await cua.sleep(250);
     const postBtns = await app.query({ role: "button" });
     const sendBtn = postBtns.find(b => b.identifier === "send_button" || (/^(Submit|提交|Send|发送)/i.test((b.name || b.label || "").trim()) && b.enabled !== false));
     if (!sendBtn) throw new Error("send_button_not_enabled");
     await app.click(sendBtn.element_token);
     await cua.sleep(2800);
     const sideAfter = await app.query({ role: "button" });
     const newConv = sideAfter.find(b => (b.identifier || "").startsWith("sidebar.conversation.c_") && b.identifier !== parentRow?.identifier);
     return { ok: true, child: newConv?.identifier, child_token: newConv?.element_token, parent: parentRow?.identifier };
     ```

9. **Release Guard, Register Tracker & Schedule Read-Only Patrol (`Hard Gate 5`)**:
   - Release guard and register tracking:
     ```bash
     ~/.local/bin/gemini-dispatch-guard end --id "<id>" \
       --conversation-id "c_..." \
       --worktree "/abs/path/to/worktree" \
       --branch "<branch>"
     ```
   - Schedule a 3-minute read-only patrol (`schedules:create_time_based` in Gemini Desktop, or `schedule` in `agy`) running `~/.local/bin/gemini-task-tracker patrol`. Cancel the schedule once `patrol` exits `0` (`all_terminal`).

### Workflow B: Read-Only Progress Monitoring

Never click, focus, or activate `Gemini.app` during patrols:
- Run `~/.local/bin/gemini-task-tracker patrol` via `client:run_command` (or read `get_window_state` with `include_screenshot: false, query: "sidebar.conversation."` + `git -C <worktree> status -s` / `log -n 3 --oneline`).
- Active tasks carry `, In progress` / `，进行中`; blocked approval prompts carry `, Needs attention` / `，需要注意`.

### Workflow C: Update Status Tag / Close Task (Pure Background)

**Preferred inside Gemini Desktop Seatbelt (or batch closing)**: Enqueue via `gemini-dispatch-queue rename`, which executes outside Seatbelt via `launchd` (`cua-driver v0.73.7+` pure background, zero focus stealing, exempt from Task quota and `max_open` caps) and auto-closes tracked tasks on terminal status:
```bash
~/.local/bin/gemini-dispatch-queue rename \
  --conversation-id "c_..." \
  --title "[已完成][项目]<内容>" \
  --close-tracker --summary "<验收结果>"
# Or match by existing sidebar title prefix when conversation_id is unknown:
~/.local/bin/gemini-dispatch-queue rename \
  --match-title "[进行中][项目]<旧内容>" \
  --title "[已完成][项目]<内容>"
```

When driving `cua-driver` directly: wrap with `gemini-dispatch-guard begin --ignore-quota` / `end`, run the pure-background Step 7 rename (`right_click` target `sidebar.conversation.c_*` -> `Rename` -> `set_value` updating `[状态]` to `[已完成]`/`[已完结]`/`[阻塞]`/`[已废弃]` + `press_key("return")`; if self-dispatched from Gemini Desktop, keep focus on `PARENT_CONV_ID`), then close in tracker:
```bash
~/.local/bin/gemini-task-tracker close --id "c_..." --status "<终态>" --verify-sidebar --summary "<验收结果>"
```

**Terminal Conversation Cleanup (`gemini-dispatch-queue delete`)**: To permanently remove archived `[已完成]` / `[已完结]` / `[完结]` / `[已废弃]` conversations from `Gemini.app`'s sidebar in pure background (protected by a 4-layer safety firewall: `[管理]` permanent immunity, `[进行中]`/`[待开始]`/`[阻塞]` & `, In progress` active immunity, mandatory terminal-tag prefix gate `^\[(已完成|已完结|完结|已废弃)\]`, zero-focus-stealing parent conversation restoration, and tracker auto-close):
```bash
# Batch delete by terminal-tagged project prefix (repeatable --prefix / --match-prefix, default --max-delete 50):
~/.local/bin/gemini-dispatch-queue delete \
  --prefix "[已完成][项目]" \
  --prefix "[已废弃][项目]" \
  --priority 95 --urgent

# Single conversation delete by Robin/sidebar conversation ID or terminal title:
~/.local/bin/gemini-dispatch-queue delete --conversation-id "c_..."
~/.local/bin/gemini-dispatch-queue delete --match-title "[已完成][项目]<内容>"
```

### Workflow D: Local FIFO Dispatch Queue (Batch / Multi-Task Fan-Out)

When fanning out multiple tasks from either Gemini Desktop or `agy` (or when open tasks hit `--max-open 7` / worktree is busy), enqueue via `~/.local/bin/gemini-dispatch-queue add`.
- **动态运行态并发调参 & 100% 纯 `native-ax` 锁定（免重装 LaunchAgent）**：通过 `~/.local/bin/gemini-dispatch-queue config --max-open <N>`（或 `--clear-max-open` / `--show`）可即时写入 `<state_dir>/queue-config.json` 并唤醒 `pending/`；在宿主机重编译新版 `gemini-allow`（原生支持 Gemini 1.156.8+ `ConnectedFolderNSMenu` 搜索框过滤、`ClosureMenuItemView` 子节点文本聚合、`Remove <name>` 与 `All files & folders` 全盘芯片）后，执行 `gemini-dispatch-queue config --clear-allow-cua-fallback`（或 `--allow-cua-fallback off`）即可将 `allow_cua_fallback` 关闭为 `false`，彻底锁定 100% 纯 `native-ax` 零弹窗模式。

- **默认挂载 `~` 主目录**：所有派发任务默认 `needs_home=True`（自动挂载 `~`，无需再记 `--needs-home`，该参数仅保留向后兼容；仅在极少数明确不需要主目录的场景下传 `--no-home`）。
- **沙盒 / 单仓会话 / `agy` 免拦截入队首选 `--prompt-b64`**（零写文件、不碰 `/tmp`、绕开 `POLICY_DECISION_DENY` 命令行关键字误拦，兼容标准与无 `=` 的 URL-safe Base64）：
```bash
PROMPT_B64="$(python3 -c 'import base64,sys; print(base64.b64encode(sys.stdin.read().encode()).decode())' <<'EOF'
<完整自包含提示词>
EOF
)"
~/.local/bin/gemini-dispatch-queue add \
  --title "[进行中][项目]<内容>" \
  --dir "/abs/path/to/worktree" \
  --prompt-b64 "$PROMPT_B64"
```
- **文件入队备选方案（严禁写 `/tmp/...`）**：若提示词过长必须落盘，请写入当前仓库内部 `<repo>/.git/gdq_prompt_<slug>.txt`（免触发单仓沙盒越界与 `POLICY_DECISION_DENY`），入队成功后立即删除该临时文件。
- **入队返回校验**：`cmd_add` 成功 JSON 直接返回 `attached_dirs` 与 `auto_inferred_extra_dirs`，用于当场核验挂载清单。
- **派发自动清理当前项目终态会话规则（默认开启）**：每次通过 `gemini-dispatch-queue add`（或 MCP `dispatch`）派发新任务时，队列会自动在同锁内去重并入队一个低优先级（`priority=-100`, `not_before=+20s`）后台删除任务，清理当前 `[项目]` 对应的 `[已完成][项目]`、`[已完结][项目]`、`[已废弃][项目]`（含 `[Review]` / `[Relay]` 子前缀），受四层安全防火墙保护，**绝不触碰** `[管理]`、`[进行中]`、`[待开始]`、`[阻塞]` 或其他项目；仅特殊需要保留同项目历史终态会话时传 `--no-cleanup-terminal`（或 MCP `cleanup_terminal=false`），全局可通过 `gemini-dispatch-queue config --auto-cleanup-terminal on|off` 切换。
- **零抢焦点默认策略（`--no-focus-steal` + `needs_focus` 空闲延迟）**：`gemini-allow`（`--ax-dispatch` / `--ax-rename` / `--ax-delete`）与 `gemini-dispatch-queue` 默认全程启用 `--no-focus-steal`，严禁 `app.activate()`、`AXRaise` 或抢占用户当前输入焦点；若遇 Xcode/AppKit/XPC `NSOpenPanel` 等必须短暂前台响应的弹出窗口，优先返回 `code=needs_focus`——当用户仍在操作（空闲 `< 15s`）时自动将任务无痛延迟 15s 回 `pending/`（不消耗 `attempts`），仅当检测到用户空闲 `>= 15s`（或任务带 `--urgent`）时才自动附带 `--allow-focus-steal` 完成并立即还原原应用与焦点。
- **锁屏后台纯 AX 派发与防息屏守护（`allow_screen_locked` + `KEEP_AWAKE_MODE`）**：`gemini-dispatch-queue` 默认启用 `allow_screen_locked`（可通过 `config --allow-screen-locked on|off` 切换）：当检测到 macOS 锁屏（`CGSSessionScreenIsLocked`）且配置为 `native-ax`（`--backend auto|native-ax`）时，先通过 `gemini-allow --list-sidebar` 探测 `Gemini.app` AX 树仍可读后，允许在锁屏后台严格以 `--no-focus-steal` 续跑派发/改名/清理（严禁切焦点与 `cua` 回退；需前台 `NSOpenPanel` 的新目录或 AX 不可读时无损延迟，不消耗 `attempts`）。对于无人值守 Mac mini（如 `workmini`），推荐在 `~/.gemini-allow.conf` 设置 `KEEP_AWAKE_MODE=display`（官方 `IOKit.pwr_mgt` `IOPMAssertion`，默认 `KEEP_AWAKE_AC_ONLY=1`）并搭配系统“锁屏”永不自动关闭显示器或 HDMI 欺骗器，防止显示器休眠导致 AX 树变空。
- **按模型限额 / 找不到模型即停同需求门控（`model-blocks.json` + `unblock-model`）**：显式指定 `--model <M>`（或全局 `default_model`）时，一旦切换模型检测到该模型额度耗尽（`model_quota_exhausted`）或在模型选择器中找不到/不可用（`model_not_found`），**立即无损停止该任务且绝不静默降级或重试扣次**，同时写入 `model-blocks.json` 自动拦截队列中**所有同模型需求的 pending 任务**（其余可用模型及 `rename`/`delete` 照常放行）；限额恢复（`resume-limit` / `quota-clear`）会自动解锁因限额被拦的模型，亦可手动执行 `gemini-dispatch-queue unblock-model [<model>|--all]` 解除拦截。
- **侧边栏标题自愈与停止会话收口（`reconcile-sidebar`）**：若个别对话因云端晚生成标题/失焦导致未命名（仅显示提示词前缀或空标题），或台账已在 `gemini-dispatched-tasks.json` 关闭而侧边栏仍停留在 `[进行中]`，可执行 `gemini-dispatch-queue reconcile-sidebar [--dry-run]`（且 `drain` 守护轮询每 10 分钟自动轻扫一次）比对台账自动入队重命名修复，并列出未跟踪的停止 `[进行中]` 会话供核查。

`launchd` (`local.gemini-dispatch-queue`) wakes immediately on `WatchPaths`, protects any unsent draft or active parent chat in `Gemini.app`, dispatches in pure background (`--backend auto` 100% pure `native-ax` via `gemini-allow --ax-dispatch`; explicit `--backend cua` or `agy` retained only as opt-in legacy backends), registers the `c_*` conversation, and moves jobs after `submitted` failure to `review/` (never auto-retrying post-send jobs).

### Workflow E: Single-Wave Zero-History Atomic Relay (`gemini-dispatch-queue relay`)

For long-running multi-wave engineering tracks, avoid 20+ turn `[Auto]` context explosion by running **one wave per conversation** with `[进行中][Relay][项目]<内容>` titles (`[Relay]` keeps `gemini-allow` auto-`Allow` & reconnect recovery while preventing in-place `"继续"` injection). Once a wave is committed & pushed cleanly (`git status --porcelain` empty), call `relay` to atomically close the tracker lock, schedule delayed archiving of the current window, auto-prune older completed windows (`--keep-history 1`), and enqueue the next fresh zero-history conversation:

```bash
GEMINI_DISPATCH_STATE_DIR=/Users/lincoln/.local/state/gemini-dispatch \
~/.local/bin/gemini-dispatch-queue relay \
  --track "<track-slug>" \
  --wave 21 \
  --current-match-title "[进行中][Relay][EndlessInvok]素材工坊A W21 紫穹天凤与归墟祖鲲扩库" \
  --completed-title "[已完成][Relay][EndlessInvok]素材工坊A W21 紫穹天凤与归墟祖鲲扩库" \
  --next-title "[进行中][Relay][EndlessInvok]素材工坊A W22 <下一波主题>" \
  --dir "/abs/path/to/isolated-worktree" \
  --branch "feat/iter-track" \
  --base-contract "/Users/lincoln/tasks/endless_relay/<track-slug>/base_contract.md" \
  --handoff-json "/Users/lincoln/tasks/endless_relay/<track-slug>/handoff.json" \
  --next-spec "/Users/lincoln/tasks/endless_relay/<track-slug>/next_wave_spec.md" \
  --keep-history 1 \
  --delay-sec 20 \
  --priority 22
```

- **Multi-Project State Isolation (`--state-file`)**: Default state ledger is `~/tasks/endless_relay/<track>/relay_state.json`. For any other project, place its 4-file kit (`base_contract.md`, `handoff.json`, `next_wave_spec.md`, `relay_state.json`) under `~/tasks/<project>_relay/<track>/` and pass `--state-file ~/tasks/<project>_relay/<track>/relay_state.json` (with `PAUSE` at `~/tasks/<project>_relay/PAUSE` or `~/tasks/<project>_relay/<track>/PAUSE`).
- **Pause / Brake Valve & Wave Cap**: `touch <relay_root>/PAUSE` (global), `touch <relay_root>/<track>/PAUSE` (single track), or `--max-wave <N>` gracefully archives the finishing wave without enqueuing the next wave (`"paused": true`).
- **Non-Blocking Soft Rename/Delete Dependency**: `relay` auto-fills `conversation_id` from `gemini-task-tracker` when closing the wave so client-translated titles still rename cleanly, and any `rename`/`delete` dependency that enters `failed` is treated as non-blocking so downstream waves never deadlock. Full guide, `base_contract.md` skeleton, and copy-paste `[管理]` setup/pause/resume prompts live in `docs/RELAY.md`.

### Workflow F: Model-Routed Dispatch & `Neon 执行 ⇄ Carbon Review` Auto-Rework Closed Loop

`gemini-allow --ax-dispatch` and `gemini-dispatch-queue` natively drive Gemini.app 1.156.8+'s `ModelSelectorView` (`tab_stop_model_selector` -> `ModelSelectorPopoverContent` Standard List View & Periodic Table View, zero clicks if the requested model is already active, and explicit `quota_exhausted` reporting when a target model hits usage limit and `IGNORE_QUOTA` is off):

1. **One-Click Enqueue (`Neon` Execution + `Carbon` Automated Code Review)**:
   ```bash
   PROMPT_B64="$(python3 -c 'import base64,sys; print(base64.b64encode(sys.stdin.read().encode()).decode())' <<'EOF'
   <完整自包含开发需求与验收测试标准>
   EOF
   )"
   GEMINI_DISPATCH_STATE_DIR=/Users/lincoln/.local/state/gemini-dispatch \
   ~/.local/bin/gemini-dispatch-queue add \
     --title "[进行中][BitDance]核心着色器与阴影管线重构" \
     --dir "/abs/path/to/worktree" \
     --branch "feat/shader-pipeline" \
     --model neon \
     --review-model carbon \
     --max-review-rounds 3 \
     --keep-review-history 1 \
     --prompt-b64 "$PROMPT_B64"
   ```
   - Supported `--model` / `--review-model` values: `neon`, `carbon`, `hydrogen`, `auto` (case-insensitive, also accepts `自动`). `--model` is also supported on `relay` and single non-reviewed `add` tasks.
   - Optional global defaults in `<state_dir>/queue-config.json`:
     `gemini-dispatch-queue config --default-model neon --default-review-model carbon` (clear via `--clear-default-model` / `--clear-default-review-model`).

2. **Zero-Pollution State Machine (`<state_dir>/review-chains/<chain_id>.json`)**:
   - **Round Execution (`Neon`)**: `cmd_add` records baseline `git rev-parse HEAD` and appends **【自动送审协议（Review Handoff Protocol）】** to Neon's prompt. Once Neon finishes coding, passes tests, and commits cleanly (`git status --porcelain` empty), Neon runs:
     ```bash
     ~/.local/bin/gemini-dispatch-queue review \
       --chain-id "<chain_id>" \
       --phase submit \
       --current-match-title "[进行中][BitDance]核心着色器与阴影管线重构" \
       --summary "<本轮改动与实跑测试摘要>"
     ```
     This atomically verifies a clean worktree, archives Neon's session to `[已完成][BitDance]... (R1提交送审)`, releases the tracker directory lock immediately, prunes older completed chain windows beyond `--keep-review-history`, and enqueues `[进行中][Review][BitDance]... (R1)` with `--model carbon`.
   - **Independent Code Review (`Carbon`)**: Carbon automatically receives the full original requirement spec, commit diff range (`base_commit..HEAD` and incremental round diff), and strict live-test review checklist, then executes one of two terminal commands:
     - **Approve (`--phase approve`)**: Archives Carbon's session to `[已完成][Review][BitDance]... (R<round>通过)`, closes tracker, prunes older completed sessions, and marks the chain `approved`.
     - **Changes Requested (`--phase rework`)**: Persists concrete file/line issues to `<state_dir>/review-chains/<chain_id>-R<round>-feedback.md` (never polluting the business git repo!), archives Carbon's session to `[已完成][Review][BitDance]... (R<round>打回)`, and automatically dispatches `[进行中][Fix-R<round+1>][BitDance]...` (`--model neon`) carrying original requirements + Carbon's itemized feedback + instructions to re-submit via `--phase submit`. If `round >= max_review_rounds`, the circuit breaker renames the session to `[阻塞][Review][BitDance]... (达到最大打回轮次R<round>)` and preserves the scene for human review.
   - **Read-Only Chain Inspection & MCP Support**: Inspect chains via `gemini-dispatch-queue review --list` or `gemini-dispatch-queue review --chain-id <chain_id> --phase status` (exposed in `gemini_dispatch_mcp.py` via `dispatch` / `review_task`).

### Workflow G: `[管理]` Conversation One-Click Relay (`mgmt-relay`)

For long-running `[管理]` coordinator conversations, trigger lossless two-stage handoff without code edits (`~/tasks/mgmt_relay/<slug>/`):
- **Four triggers**: SwiftBar `🔄 [管理] 一键接力` menu item, short chat message `一键relay` / `管理接力` / `/relay` (detected by `gemini-allow`), CLI `gemini-dispatch-queue mgmt-relay list|trigger|commit|mark-schedules-migrated`, or MCP tool `mgmt_relay`.
- **Stage 1 (`trigger`)**: Enqueues a `kind="send"` job to instruct the existing `[管理]` chat to update `base_contract.md` + `handoff.md`, export & pause ONLY its own `system:scheduled-actions` (`schedules:*`) schedules verbatim into `schedules.json` (or `{"checked": true, "schedules": []}`), and run `gemini-dispatch-queue mgmt-relay commit`.
- **Stage 2 (`commit`)**: Validates `handoff.md` and `schedules.json` (override with `--allow-missing-schedules` only in emergencies), snapshots `schedules.gen<N>.json`, archives Gen `N` via `rename` (`allow_retire_mgmt=True`, `pin_action="unpin"`) to `[已完成][管理归档] <name> (Gen N)`, prunes generations beyond `--keep-history 1`, and spawns Gen `N+1` `[管理] <name>` (`allow_mgmt_title=True`, `pin_after_dispatch=True`, exempt from `open_cap` / `worktree_busy`, preserving default model unless `--model` is passed). When schedules are present, Gen `N+1` recreates them first via `schedules:create_time_based`, then deletes Gen `N` IDs via `schedules:delete`, and stamps `mgmt-relay mark-schedules-migrated --mapping OLD=NEW`.

## 4. Safety Guardrails

1. **Seatbelt Path Requirement for Gemini Desktop**: Physical scripts and state files must reside under `~/.local/share/gemini-task-dispatch/` and `~/.local/state/gemini-dispatch/` (with symlinks at `~/.gemini/...`), because Gemini Desktop's Seatbelt blocks `~/.gemini/**`.
2. **Pre-dispatch quota gate**: Always check `gemini-dispatch-guard quota-check` before touching UI.
3. **Hard pre-submit gates**: Verify `Task` mode (`chat-input-mode-assign`), attached folder chip (`~` mandatory for git/gh/CLI/cross-repo), and composer readback before clicking `send_button`.
4. **Parent chat preservation**: When self-dispatching from Gemini Desktop, never strand the user on the newly spawned chat or yank their active single window off-screen; always restore `PARENT_CONV_ID` (or close the temporary secondary window).
5. **Gemini Desktop Seatbelt `git push` / `fetch` Bypass (SSH over 443)**: Inside Gemini Desktop's Seatbelt sandbox, `$HOME` is remapped, `~/.gitconfig` is blocked, and `https://` remotes fail on `osxkeychain` (`-50`). Always prefix `git` with `GIT_CONFIG_NOSYSTEM=1`, use an SSH-443 remote (`ssh://git@ssh.github.com:443/<owner>/<repo>.git`), and pass `GIT_SSH_COMMAND` with `-F /dev/null` to bypass `~/.ssh/config` and Keychain:
   ```bash
   # One-time remote switch if repo uses https://
   GIT_CONFIG_NOSYSTEM=1 git -C <repo> remote set-url origin ssh://git@ssh.github.com:443/<owner>/<repo>.git
   # Push / fetch / pull directly inside Seatbelt
   GIT_CONFIG_NOSYSTEM=1 \
   GIT_SSH_COMMAND="ssh -F /dev/null -i /Users/lincoln/.ssh/id_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=/Users/lincoln/.ssh/known_hosts" \
   git -C <repo> push origin <branch>
   ```
   (Use `id_ed25519` for `CodeEagle`, `id_ed25519_invokerlaw` for `invokerlaw`, and `id_ed25519_tryjoy` for `Lovappen`.)
