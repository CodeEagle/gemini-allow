# Gemini.app UI Map & Computer Use MCP Reference (Pure-Background v0.73.7+)

Target application: `Gemini.app` (`com.google.GeminiMacOS`)

---

## 1. Verified `Gemini.app` Accessibility Identifiers & Labels

Observed directly from `Gemini.app` (`com.google.GeminiMacOS`, verified through `1.153.4.1690` EN/ZH and `gemini-allow` native AX probes) on macOS:

### Window & Sidebar
| Element | `AXRole` | `AXIdentifier` | `AXDescription` / `AXTitle` (EN / ZH) | Shortcut / Notes |
| :--- | :--- | :--- | :--- | :--- |
| Main Window | `AXWindow/AXStandardWindow` | — | `title="Gemini – <conversation title>"` | Exclude Settings window (`title` `设置`/`Settings` or containing `settings_search_field`) |
| Settings search (exclude) | `AXTextField` | `settings_search_field` | `Search settings` / `搜索设置` (`placeholder="搜索"`) | Presence identifies Settings window — never dispatch here |
| Search button | `AXButton` | `sidebar_header_search` | `Search` / `搜索` | `⇧⌘F` |
| Toggle sidebar | `AXButton` | `sidebar_toggle` | `Toggle sidebar` / `打开/关闭边栏` | `⌃⌘S` |
| New chat | `AXButton` | — | `New chat` (`help="New chat (⇧⌘O)"`) / `发起新对话` / `新对话` | `⇧⌘O` (prefer background `click` on `element_token`) |
| Filter menu | `AXHeading` | `sidebar.taskFilterMenu` | `All` / `全部` | Task filter dropdown |
| Conversation row | `AXButton` | `sidebar.conversation.c_<hex>` | `<title>` (`In progress` / `Needs attention` / `，进行中` / `，需要注意`) | `[selected]` when active; **pure-background** `right_click` (`element_token`) opens context menu (`Rename` / `重命名`, `Delete`) |

### Composer & Input Bar
| Element | `AXRole` | `AXIdentifier` | `AXDescription` / `AXTitle` (EN / ZH) | Shortcut / Notes |
| :--- | :--- | :--- | :--- | :--- |
| Task mode toggle | `AXButton` / `AXRadioButton` | `chat-input-mode-assign` | `Task` / `分配任务` | **Mandatory for execution/coding dispatches**; verify composer switches to `Assign a task` / `分配任务` |
| Ask mode toggle | `AXButton` / `AXRadioButton` | `chat-input-mode-ask` | `Chat` / `问问 Gemini` | Analysis/Q&A only |
| Composer input | `AXTextArea` | `chat_input_text_field` (or fallback `AXTextArea` outside scroll area) | `Assign a task` / `分配任务` (Task) / `Ask Gemini` / `问问 Gemini` (Ask) / `What's next?` / `接下来做什么？` | **`AXValue` is directly writable in background via `set_value`** (or `gemini-dispatch-queue inject-prompt`). **NEVER** use `pbcopy`/`clipboard_write` + `Cmd+V` or raw `\n` keystrokes |
| Attach button | `AXButton` | — | `Attach` / `附加` | `⌘U` (`enabled=false` in Task mode indicates quota exhaustion) |
| Folder button | `AXButton` | — | `Folders` / `文件夹` / `資料夾` | Opens `ConnectedFolderNSMenu` (`AXMenu` / `AXPopover` / `layer=101` popup; strictly exclude top `AXMenuBar`) in **pure background**. Attach **before** injecting long prompt |
| Folder menu search (1.156.8+) | `AXTextField` (`TransparentSearchTextField`) | — | placeholder `Search folders` / `搜索文件夹` / `搜尋資料夾` | Inside `ConnectedFolderNSMenu`; direct `AXValue` write of `<basename>` filters long `ConnectedFolderScrollContainerView` lists so off-viewport `ClosureMenuItemView` rows can be `AXPress`ed immediately |
| Folder menu row (1.156.8+) | `ClosureMenuItemView` (`AXGroup` / `AXButton` / `AXCheckBox` / `AXMenuItem`) | — | Child `AXStaticText`s (`<basename>`, path, optional `✓`) | Recursively traverse `AXMenuItem -> AXScrollArea -> FlippedDocumentView -> ClosureMenuItemView` (depth <= 14) and aggregate child `AXStaticText`s when row title is empty |
| Add new folder | `AXMenuItem` / `ClosureMenuItemView` | `performAction` (legacy) or child `AXStaticText` | `Add new folder…` / `添加新文件夹…` / `新增資料夾…` | Triggers `"Open"` (`id=open-panel`); exclude `Connect all folders` / `关联所有文件夹` |
| Attached folder chip | `AXButton` | — | `<folder basename>`, `<name> +N`, or `All files & folders` / `所有文件和文件夹` | When `All files & folders` / `所有文件和文件夹` chip is active, all local paths are already covered (skip reopening `Folders` menu and never clear chip) |
| Remove chip | `AXButton` | — | `Remove <name>` / `移除 <name>` (1.156.8+) or `Remove this selection` / `移除此选择` (legacy) | Exclude `Remove attachment` / `移除附件` / `Remove All` |
| Model selector | `AXButton` | `tab_stop_model_selector` | `<Model>, Choose model` / `<Model>，选择模型` (optional thinking tier `%1$@ %2$@`) | `⇧⌘]`; zero-click fast path when active label already matches `neon` / `carbon` / `hydrogen` / `auto` (`自动`) |
| Model popover (List View) | `AXPopover` / `AXMenu` / `layer=101` `AXWindow` | — | `ServerModelRow` (`Neon`, `Carbon`, `Hydrogen`, `Auto` / `自动`) | Quota-exhausted rows include `Limit reached` / `Usage limit reached` / `已达到上限` / `已达到用量限额` or `enabled=false` |
| Model popover (Periodic Table) | `AXButton` | `PERIODIC_TABLE_COMPACT_LIST_VIEW` / tile | `List view` / `列表视图`; tile `%1$@, atomic number %2$d, Gemini model` / `%1$@，原子序数 %2$d，Gemini 模型`; action `Switch to %@` / `切换到 %@` / `Use %@` / `Using %@` (`Switch to Auto mode` / `Auto mode active`) | Switch back via `List view` / `列表视图` or press element tile + `Switch to %@` |
| Mic button | `AXButton` | `mic_button` | `Use microphone (⌘D)` / `使用麦克风 (⌘D)` | `⌘D` (never mistake for `send_button`) |
| Send button | `AXButton` | `send_button` | `Submit` / `提交` / `Send` / `发送` | Becomes `enabled=true` ~150–250ms after `set_value` populates `AXTextArea`; trigger via background `click` (`element_token`) |
| Stop button | `AXButton` | `stop_button` | `Stop` / `停止` / `Stop response` / `停止回答` | Appears while streaming; confirms submission landed |
| Retry button | `AXButton` | `chat.interruptedTurnRetryButton` | `Retry` / `Try again` / `重试` | Appears on interrupted/failed turns |
| Scroll to bottom | `AXButton` | `chat.scrollToBottomButton` | `Scroll to bottom` | Optional helper in long threads |

### Dialogs & `NSOpenPanel` (`id=open-panel` / XPC `openAndSavePanelService`)
| Element | `AXIdentifier` | Pure-Background v0.73.7+ Notes |
| :--- | :--- | :--- |
| Open panel window | `open-panel` | Title `"Open"` under `pid` (`list_windows({"pid": PID})`) or `openAndSavePanelService`. Try background `press_key` `"/"` on `OPEN_WIN_ID` first; escalate **only** that `"/"` (or `["cmd", "shift", "g"]`) shortcut on `OPEN_WIN_ID` to `delivery_mode: "foreground"` if `GoToWindow` (`PathTextField`) does not open in background |
| Go-to-folder sheet/field | `GoToWindow` / `PathTextField` | Revealed after `Cmd+Shift+G` inside `NSOpenPanel`; verify writable `AXTextField`/`AXComboBox` outside `AXOutline`/`AXTable`/`AXRow`/`AXCell` and confirm readback starts with `/` or `~` (never mistake file-list cells like `AGENTS.md` for `PathTextField`) |
| Confirm open folder | `OKButton` | Label `Select Folder` / `Select` / `选择文件夹` / `选择` / `選取資料夾` / `Open`; confirm `NSOpenPanel` selection |
| Cancel open folder | `CancelButton` | Presence indicates `NSOpenPanel` is open |
| Gemini modal confirm | `action-button-1` | Label `Allow` / `允许` / `Delete`; background `click` (`element_token`) confirms folder permission prompt |
| Rename menu item | `menuAction:` (`title="Rename"` / `"重命名"`) | Appears in `AXMenu` after **pure-background** `right_click` (`element_token`) on `sidebar.conversation.c_*` (**NEVER** pass `delivery_mode: "foreground"`) |
| Rename text field | `AXTextField` inside `AXSheet` (`Rename this chat`) | Resolve `element_token` dynamically from fresh snapshot; batch `set_value` + window-targeted `press_key("return")` via `run_steps` in background; never hardcode `(x, y)` or use clipboard |

---

## 2. Verified `cua-driver` MCP Tools (`cua-driver 0.73.7+` Closed Schema)

Binary: `/Users/lincoln.law/.local/bin/cua-driver` (`mcp` stdio server, managed by LaunchAgent `com.trycua.cua-driver` with `serve --no-automation-prompts`).

### Closed-Schema Invariants (Mandatory in `v0.73.7+`)
1. **No retired arguments**: Tools enforce closed input schemas and reject unknown fields with `invalid_arguments`. Never pass `element_index`, `snapshot_id`, or `from_zoom` (on key tools); always pass `element_token` (`"<snapshot_id>:<row>"`, e.g., `"s0000002a:14"`).
2. **Strict `target` separation**:
   - Pointer & key tools (`click`, `double_click`, `right_click`, `type_text`, `press_key`, `hotkey`, `scroll`, `drag`) MUST pass `target: {"kind": "window", "pid": PID, "window_id": WIN_ID}` — **do NOT combine `target` with flat `pid`, `window_id`, or `scope`**.
   - Observation, value, menu & geometry tools (`get_window_state`, `set_value`, `invoke_menu`, `set_window_frame`, `list_windows`, `verify_state`) take top-level `pid` (and `window_id` where required) **without** `target`.
3. **Zero Foreground / Zero Clipboard for `Gemini.app`**:
   - **Forbidden**: `bring_to_front`, `delivery_mode: "foreground"` (except the `NSOpenPanel` `"/"` last-resort carve-out), `run_steps` with `foreground_fallback: true`, `clipboard_write` + `Cmd+V`, `pbcopy`, `open -a`, `osascript ... activate`.

### Off-Screen Workspace & Lifecycle
- `agent_display`: `{action: "create" | "list" | "remove", width?: 1440, height?: 960, display_id?, session?}`
  - Session-owned virtual display (`CGVirtualDisplay`). Guard against single-display `(0, 0)` mirroring (`#9185`): only park windows when `abs(x) >= 1` or `abs(y) >= 1`; if `(0, 0)` is returned, immediately `remove` it and stay in-place in background.
- `set_window_frame`: `{pid, window_id, x, y, width, height, session?}` — parks `Gemini.app` onto `agent_display` and restores its original geometry before cleanup.
- `end_session`: `{session}` — ends the named session and automatically destroys any session-owned `agent_display`.

### Discovery & Read-Only Inspection
- `check_permissions`: `{}` (omitted `prompt` defaults to `false`; explicit `prompt: true` is refused in every mode).
- `list_apps`: `{}` (lists installed & running apps with `pid`, `bundle_id`, `running`, `active`).
- `launch_app`: `{bundle_id: "com.google.GeminiMacOS", session?}` (idempotent hidden/background launch & PID lookup with `FocusRestoreGuard`; returns `{pid, windows}`).
- `list_windows`: `{pid, session?}` (omit `pid` only when scanning for cross-process `openAndSavePanelService` XPC panels).
- `get_window_state`: `{pid, window_id, include_screenshot?: false, include_accessibility_tree?, query?, max_elements?, max_depth?, since?, tree_format?: "markdown" | "elements", session?}`
  - Pass `include_screenshot: false`, `tree_format: "elements"`, and `query: "a|b"` for fast (~200–400ms) structured token lookup.
  - Pass `since: "latest"` on follow-up reads with matching scope for compact diffs (`+`, `~`, `-`).
- `verify_state`: `{pid, window_id, expect, include_screenshot?: false, session?}`

### Pure-Background Actions & Batching
- `set_value`: `{pid, element_token, value, session?}` — **primary route** for injecting multi-KB prompts into `chat_input_text_field` and setting rename `AXTextField` values in 1ms with zero clipboard or focus side effects.
- `click`: `{target: {kind: "window", pid, window_id}, element_token, session?}` (or window-local pixel `{target: {kind: "window", pid, window_id}, x, y, session?}` when no AX token exists; default `delivery_mode: "background"`).
- `right_click`: `{target: {kind: "window", pid, window_id}, element_token, session?}` — triggers `AXShowMenu` in background on `sidebar.conversation.c_*` without raising the window or stealing focus.
- `press_key`: `{target: {kind: "window", pid, window_id}, key: "return", modifiers?, session?}` — posts key to the target window via in-app SLPS key-window records without raising.
- `hotkey`: `{target: {kind: "window", pid, window_id}, keys: ["cmd", "shift", "o"], session?}` — background window/menu shortcut (never use `["cmd", "v"]` for prompts).
- `type_text`: `{target: {kind: "window", pid, window_id}, element_token, text, session?}` or `{target: {kind: "window", pid, window_id}, x, y, text, session?}` (background pixel-focus + type; avoid raw `\n` in `Gemini.app` composer).
- `invoke_menu`: `{pid, window_id, path: ["File", "New Chat"], session?}` — in `v0.73.7+`, resolves and presses native menu items in the background via in-app key-window records without bringing the app to the front.
- `run_steps`: `{session?, delay_ms?: 150, steps: [{tool, args}, ...], observe?: {since: "latest", include_screenshot: false}}` — batches sequential background mutations + trailing observation in one MCP round-trip (**never set `foreground_fallback: true`**).
- `run_script`: `{session?, timeout_ms?: 20000, script}` — sandboxed QuickJS flow over `cua` API for single-call conditional loops/waits.

---

## 3. Verified `peekaboo` MCP Tools (`peekaboo 4.5.0` — Fallback Only)

Binary: `/opt/homebrew/bin/peekaboo` (`mcp` stdio server, 24 tools). Use only when `cua-driver` lacks TCC grants.

- `permissions`: `{}` — check Screen Recording / Accessibility / Event Synthesizing grants.
- `app`: `{action: "list" | "launch" | ..., bundleId?: "com.google.GeminiMacOS", waitForWindow?: true}`
- `window`: `{action: "list", app: "com.google.GeminiMacOS"}`
- `inspect_ui`: `{app_target: "com.google.GeminiMacOS", max_elements?, max_depth?, window_id?}` — AX tree without screenshot (returns `snapshot` + element IDs like `elem_4`).
- `see`: `{app_target: "com.google.GeminiMacOS", annotate?, ocr?, max_elements?, window_id?}` — AX map + screenshot.
- `image`: `{app_target: "com.google.GeminiMacOS", window_id?}` — window screenshot.
- `click`: `{on?: "elem_...", snapshot?, right?: true, background?: true, foreground?: false}`
- `type`: `{on?: "elem_...", snapshot?, text, clear?}`
- `paste`: `{app: "com.google.GeminiMacOS", text, window_id?}` — direct text delivery without mutating shared clipboard.
- `press`: `{key? | keys?, modifiers?, snapshot?}`
- `dialog`: `{action, app: "com.google.GeminiMacOS", button?, field?, text?, window_id?}` — native system dialog / OpenPanel interactions.
- `action`: `{action, on, snapshot}` / `set_value`: `{on, snapshot, value}`
- `verify_state`: `{app: "com.google.GeminiMacOS", predicates, window_id?}`
