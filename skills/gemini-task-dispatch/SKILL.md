---
name: gemini-task-dispatch
description: >-
  Dispatch tasks, attach local folders or worktrees, monitor progress read-only,
  and rename or close conversations in macOS Gemini.app (com.google.GeminiMacOS)
  using cua-driver v0.73.7+ pure-background Computer Use MCP. Works when
  initiated directly from Gemini Desktop (Gemini.app self-dispatch via
  client:execute_mcp) as well as from agy, enforcing the canonical
  [状态][项目]<内容> conversation title format with zero focus stealing, zero
  cursor movement, and zero clipboard pollution.
---

# Gemini Task Dispatch

Operate `Gemini.app` (`com.google.GeminiMacOS`) via `cua-driver` v0.73.7+ Computer Use MCP in pure background mode - whether initiated **directly inside Gemini Desktop (`Gemini.app` driving itself to open a `New chat`)** or from `agy` - to dispatch tasks, attach local folders/worktrees, patrol progress read-only, and enforce `[状态][项目]<内容>` titles without moving the hardware cursor, stealing focus, or touching the system clipboard.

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

- **`[管理]` 总控对话硬性铁律**：凡带有 `[管理]` 标签的总控对话**严禁做任何实际编程、改业务代码或构建操作**，只允许只读盘点（查状态、看日志、核对分支/队列、巡检进度），所有写代码、修 Bug、构建验收、合入主干等执行工作一律通过派发新的 `[进行中][项目]<内容>` 任务对话出去执行。同时，`gemini-allow` 的自动续命前缀严格保持仅匹配 `[进行中]`，绝不对 `[管理]` 会话自动发送「继续」。
- **`[项目]`**: Canonical repo/project basename (e.g. `BitDance`, `PocketShell`, `Logos`, `BabyLink`), or `[通用]` for cross-project work.
- **`<内容>`**: Concise 8-24 char summary (e.g. `R28B 光照与材质对齐`); do not repeat `[项目]`.
- **Transitions**: Update only the leading `[状态]` bracket in-place so history stays traceable.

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

### Workflow D: Local FIFO Dispatch Queue (Batch / Multi-Task Fan-Out)

When fanning out multiple tasks from either Gemini Desktop or `agy` (or when open tasks hit `--max-open 3` / worktree is busy), enqueue via `~/.local/bin/gemini-dispatch-queue add`:
```bash
~/.local/bin/gemini-dispatch-queue add \
  --title "[进行中][项目]<内容>" \
  --dir "/abs/path/to/worktree" \
  --prompt-file /tmp/task-prompt.txt \
  --needs-home
```
`launchd` (`local.gemini-dispatch-queue`) wakes immediately on `WatchPaths`, protects any unsent draft or active parent chat in `Gemini.app`, dispatches in pure background (`--backend cua` native Python or `agy`), registers the `c_*` conversation, and moves jobs after `submitted` failure to `review/` (never auto-retrying post-send jobs).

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
