# 单轮零历史原子接力（`[Relay]` / `gemini-dispatch-queue relay`）使用指南

`gemini-dispatch-queue relay` 提供**单波次、零历史上下文、双层无损拼装**的多轮自动演进机制，用于替代单个 `[Auto]` 会话连续跑 20+ 轮导致上下文膨胀、规则遗忘与首字延迟升高的问题。

## 一、核心设计原理

1. **一轮一窗口，零历史包袱**：每一波（Wave）都在独立的全新桌面会话中启动，标题统一为 `[进行中][Relay][项目]<轨道与波次主题>`。
2. **与 `gemini-allow` 守护进程的协同分工**：
   - 标题含 `[进行中]`：`gemini-allow` 照常自动点击「允许」权限确认卡片、响应断网报错重试与手机端「重新上线」；
   - 标题含 `[Relay]`（不含 `[Auto]`）：`gemini-allow` **不会在会话空闲时自动注入“继续”**，避免当前波次完工等待归档时被误触发重跑。
3. **双层无损提示词拼装（防止多轮迭代丢失原始规范）**：
   下一波新窗口的提示词由 `relay` 在入队时静态拼装，固定由三段组成：
   - **顶层只读铁律（`base_contract.md`）**：由 `[管理]` 会话初始化后只读锁定，写明隔离 Worktree、独占目录范围、必跑门禁测试、Git 推送方式与收尾调用的 `relay` 标准命令模板；
   - **中段结构化基线（`handoff.json`，可选）**：上一波落盘的已完成波次号、最新 Commit SHA、核心量化指标与起始状态，自动包装为 JSON 代码块注入；
   - **底层本波增量规格（`next_wave_spec.md`，至少 80 字符）**：上一波完工后为下一波撰写的具体实施目标、文件清单与验收指标。
4. **原子五步交接与非阻塞自洁**：
   子会话在本波测试全绿并完成 `git commit` / `git push` 后调用一次 `gemini-dispatch-queue relay`，在单次队列锁内依次完成：
   - **步骤 1（脏工作树硬门禁）**：校验 `git -C <dir> status --porcelain` 必须为空，未提交干净直接拒绝交接（除非紧急传 `--allow-dirty`）；
   - **步骤 2（双层拼装与目录预检）**：读取并校验 `base_contract.md`、`handoff.json`、`next_wave_spec.md`，自动推导所需挂载目录；
   - **步骤 3（提前释放账本锁并补全会话标识）**：立即关闭 `gemini-task-tracker` 中当前波次的活跃条目（释放 `worktree_busy` 与并发槽位），并在未显式传 `--current-conv-id` 时自动从账本回填会话 ID，防止客户端自动改写标题后找不到重命名目标；
   - **步骤 4（`PAUSE` 与 `--max-wave` 无损熔断检查）**：若检测到全局/单轨 `PAUSE` 文件或达到 `--max-wave` 上限，仅入队当前窗口的延迟归档改名并写入 `"paused": true`，不再拉起下一波；
   - **步骤 5（延迟归档 + 旧窗淘汰 + 下一波入队）**：
     - 入队当前会话延迟 `--delay-sec`（默认 `20s`，留给当前会话输出最终收尾总结）改名为 `--completed-title`；
     - 按 `--keep-history`（默认 `1`，侧边栏仅保留最近 1 个已完成窗口备查）为更早的已完成窗口入队后台 `delete` 清理任务；
     - 入队下一波 `[进行中][Relay][项目]...` 派发任务（前置 `rename`/`delete` 若因界面异常进入 `failed` 终态，采用软依赖自动放行，绝不死锁下一波发车）。

## 二、推荐目录与四件套结构

建议按项目统一放在 `~/tasks/<project>_relay/<track>/`（默认 `--state-file` 为 `~/tasks/endless_relay/<track>/relay_state.json`，其他项目显式传 `--state-file` 即可独立隔离）：

```text
~/tasks/<project>_relay/
├── PAUSE                         # 可选：全局无损刹车文件（存在时所有轨道本波收尾后停稳）
└── <track-slug>/
    ├── PAUSE                     # 可选：单轨无损刹车文件（仅当前轨道本波收尾后停稳）
    ├── base_contract.md          # [只读铁律] 轨道边界、测试门禁、SSH推送与relay命令模板
    ├── handoff.json              # [每波更新] 最新已完成波次号、commit SHA与关键指标
    ├── next_wave_spec.md         # [每波更新] 下一波增量开发规格书（>= 80 字符）
    └── relay_state.json          # [自动维护] 历史波次会话记录、rename/delete/next 队列状态
```

## 三、命令行参考（`gemini-dispatch-queue relay`）

```bash
HOME="/Users/<user>" \
GEMINI_DISPATCH_STATE_DIR="/Users/<user>/.local/state/gemini-dispatch" \
~/.local/bin/gemini-dispatch-queue relay \
  --track "<track-slug>" \
  --wave 1 \
  --state-file "/Users/<user>/tasks/<project>_relay/<track-slug>/relay_state.json" \
  --current-match-title "[进行中][Relay][项目]<轨道> W1 <本波主题>" \
  --completed-title "[已完成][Relay][项目]<轨道> W1 <本波主题>" \
  --next-title "[进行中][Relay][项目]<轨道> W2 <下一波主题>" \
  --dir "/abs/path/to/isolated-worktree" \
  --branch "feat/relay-<track-slug>" \
  --base-contract "/Users/<user>/tasks/<project>_relay/<track-slug>/base_contract.md" \
  --handoff-json "/Users/<user>/tasks/<project>_relay/<track-slug>/handoff.json" \
  --next-spec "/Users/<user>/tasks/<project>_relay/<track-slug>/next_wave_spec.md" \
  --keep-history 1 \
  --delay-sec 20 \
  --priority 20
```

| 参数 | 必填 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `--track` | 是 | 无 | 轨道唯一英文标识（允许字母、数字、`.`、`_`、`-`） |
| `--wave` | 是 | 无 | **刚完成**的整数波次号（如刚跑完 W1 准备交接 W2，传 `--wave 1`） |
| `--state-file` | 否 | `~/tasks/endless_relay/<track>/relay_state.json` | 轨道状态账本路径；多项目并行时建议显式指定 `~/tasks/<proj>_relay/<track>/relay_state.json` |
| `--current-conv-id` | 二选一 | `""` | 当前会话 ID（如未传且账本已登记对应 worktree，会自动从账本补全） |
| `--current-match-title` | 二选一 | `""` | 当前会话侧边栏标题或前缀，用于延迟归档匹配 |
| `--completed-title` | 是 | 无 | 当前会话归档后的终态标题，必须以 `[已完成]` 或 `[已完结]` 开头 |
| `--next-title` | 是 | 无 | 下一波新窗口标题，必须匹配 `^\[进行中\]\[Relay\]\[[^\]]+\].+$` |
| `--dir` | 是 | 无 | 该轨道独占的 Git Worktree 绝对路径 |
| `--branch` | 否 | `""` | 该轨道对应的 Git 分支名 |
| `--base-contract` | 是 | 无 | 只读固定铁律 Markdown 文件路径 |
| `--next-spec` | 是 | 无 | 下一波增量规格 Markdown 文件路径（内容不少于 80 字符） |
| `--handoff-json` | 否 | `""` | 结构化交接 JSON 文件路径（自动格式化嵌入提示词中段） |
| `--max-wave` | 否 | `0` | 最大波次硬上限（`>0` 时，当 `--wave >= --max-wave` 自动停表归档，不再排下一波） |
| `--keep-history` | 否 | `1` | 侧边栏最多保留最近几个已完成窗口（`1` 表示跑完 W2 自动删 W1；`0` 表示本波改名后也自动清理） |
| `--delay-sec` | 否 | `20.0` | 当前会话延迟归档秒数（下一波派发自动顺延 `+4s`，旧窗删除顺延 `+10s`） |
| `--priority` | 否 | `20` | 下一波派发任务的队列优先级 |

## 四、`base_contract.md` 标准骨架模板

初始化新轨道时，`base_contract.md` 可直接套用以下四段式结构：

```markdown
# [项目名] · <轨道名称> 单轮零历史接力规范（只读文件）

## 1. 单轮单波次边界
- 当前会话仅负责完成下方增量规格书指定的**单个波次（Single Wave）**，不跨波次提前改动后续内容。
- 保持本文件 `base_contract.md` 只读不变。

## 2. 独占工作区与目录范围
- 独占 Git Worktree：`/abs/path/to/<repo>-wt-<track>`（分支：`feat/relay-<track>`）。
- 允许修改的目录与路线图台账：`<允许修改的目录列表>`，不触碰其他并行轨道文件或主仓库工作树。

## 3. 必跑门禁与推送要求
- 提交前必须跑通：`<测试/类型检查/构建门禁命令>`，确保全部通过。
- 使用 `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1` 提交代码并通过 SSH-443 推送至远端分支 `origin/feat/relay-<track>`，确认 `git status --porcelain` 为空。

## 4. 原子交接闭环（本波收尾步骤）
1. 更新 `/Users/<user>/tasks/<project>_relay/<track>/handoff.json`（写入本波 `last_completed_wave`、`last_commit` 与核心量化指标）。
2. 覆写 `/Users/<user>/tasks/<project>_relay/<track>/next_wave_spec.md`（不少于 150 字，写明下一波 `W<N+1>` 的目标、文件清单与验收标准）。
3. 执行以下单条原子接力命令（将 `<N>` 与 `<N+1>` 替换为实际波次号），执行成功后直接输出本波简明汇报并结束回复，不再写入其他文件：

HOME="/Users/<user>" \
GEMINI_DISPATCH_STATE_DIR="/Users/<user>/.local/state/gemini-dispatch" \
/Users/<user>/.local/bin/gemini-dispatch-queue relay \
  --track "<track>" \
  --wave <N> \
  --state-file "/Users/<user>/tasks/<project>_relay/<track>/relay_state.json" \
  --current-match-title "[进行中][Relay][项目名]<轨道简称> W<N>" \
  --completed-title "[已完成][Relay][项目名]<轨道简称> W<N> <本波主题>" \
  --next-title "[进行中][Relay][项目名]<轨道简称> W<N+1> <下一波主题>" \
  --dir "/abs/path/to/<repo>-wt-<track>" \
  --branch "feat/relay-<track>" \
  --base-contract "/Users/<user>/tasks/<project>_relay/<track>/base_contract.md" \
  --handoff-json "/Users/<user>/tasks/<project>_relay/<track>/handoff.json" \
  --next-spec "/Users/<user>/tasks/<project>_relay/<track>/next_wave_spec.md" \
  --keep-history 1 \
  --delay-sec 20 \
  --priority 20
```

## 五、给任意 `[管理]` 会话直接复制的提示词模板

### 1. 启动新轨道（在对应项目的 `[管理]` 会话发送）

```text
请按 gemini-task-dispatch 的 Workflow E（单轮零历史原子接力 `gemini-dispatch-queue relay`）为【项目名】建立并启动一条新的 `[Relay]` 自动演进轨道（遵守 `[管理]` 零编码规则，不要在主工作区直接改业务代码）：

1. 轨道名称与标识：`--track "<track-slug>"`（中文简称：【轨道简称】）
2. 隔离工作树：在 `/Users/lincoln/Develop/GitHub/<仓库名>-wt-<track-slug>` 创建独立 git worktree（分支 `feat/relay-<track-slug>`），避免与主工作区或其他并行分支冲突。
3. 接力控制目录：在 `/Users/lincoln/tasks/<项目英文>_relay/<track-slug>/` 下初始化四件套：
   - `base_contract.md`（固定规范：单轮单波次边界、独占文件范围、必跑单测/编译门禁、SSH-443 git push 规范、以及收尾调用 `~/.local/bin/gemini-dispatch-queue relay --state-file /Users/lincoln/tasks/<项目英文>_relay/<track-slug>/relay_state.json --keep-history 1 --delay-sec 20` 的原子交接命令模板）
   - `handoff.json`（初始波次基线指标与 `last_completed_wave: 0`）
   - `next_wave_spec.md`（Wave 1 的具体目标、修改范围与量化验收标准，不少于 150 字）
4. 波次上限 / 刹车约定：【填“不设上限，直到我发 PAUSE 停表”或“先跑 5 波（--max-wave 5）自动停表”】。
5. 完成目录预检后，用 `gemini-dispatch-queue add`（带 `--prompt-b64`）将 `base_contract.md + handoff.json + next_wave_spec.md` 拼装派发出首轮窗口 `[进行中][Relay][项目名]<轨道简称> W1 <首波主题>`。
```

### 2. 无损暂停接力（当前波次跑完提交后自动停稳，不丢进度）

- **在 `[管理]` 会话发送**：
  ```text
  给 `<track-slug>` 轨道（或全部轨道）挂上 PAUSE 无损刹车文件，让当前正在跑的这一波正常提交推送并归档后停稳，不要拉起下一波。
  ```
- **或在终端直接执行**：
  ```bash
  touch ~/tasks/<项目英文>_relay/<track-slug>/PAUSE   # 单轨停表
  touch ~/tasks/<项目英文>_relay/PAUSE                # 该项目全轨停表
  ```

### 3. 无损恢复接力（在 `[管理]` 会话发送）

```text
移除 `<track-slug>` 轨道的 PAUSE 文件，读取它最新的 `base_contract.md`、`handoff.md` 和 `next_wave_spec.md`（如需调整下一波方向：先按【你的新要求】更新 `next_wave_spec.md`），用 `gemini-dispatch-queue add` 重新派发续跑下一波 `[进行中][Relay]` 会话。
```

## 六、`[管理]` 会话本身的一键无损 Relay（防止主控/管理对话过长）

除工程 `[Relay]` 轨道外，置顶 `[管理]` 主控会话本身也支持两阶段无损自动换代（状态落盘于 `~/tasks/mgmt_relay/<slug>/`）：

1. **四种触发入口**
   - **SwiftBar 菜单栏一键触发**：点击菜单内 `🔄 [管理] 一键接力`（显示各 `[管理]` 会话消息条数、体积与 `⏳定时待迁移(N)` 状态，超长自动标红/黄）直接入队 Stage-1 交接。
   - **聊天短口令触发**：直接在对应 `[管理]` 会话发送 `一键relay`、`管理接力` 或 `/relay`（<=36 字，`gemini-allow` 守护即时识别并触发）。
   - **CLI / MCP**：运行 `gemini-dispatch-queue mgmt-relay list --no-ui`、`trigger --conv-id <c_...> --title "[管理] ..."`、`mark-schedules-migrated`（或调用 `gemini-dispatch` MCP 的 `mgmt_relay` 工具）。
2. **两阶段无缝交接流程（含定时任务硬门禁迁移）**
   - **Stage-1（发送交接与定时导出指令给老会话）**：后台 `send` 任务唤醒老 `[管理]` 会话，要求其整理长期边界到 `base_contract.md`、把最新现场写到 `handoff.md`，并加载 `system:scheduled-actions`（`schedules:*`）仅筛选本会话绑定的定时任务，原样导出至 `schedules.json`（含 `"checked": true` 与原始 `cron`/`condition`/`query`，若无绑定任务亦须写入 `"schedules": []`）并暂停旧任务（严禁在 Stage-1 删除），最后调用 `gemini-dispatch-queue mgmt-relay commit`。
   - **Stage-2（硬门禁校验 + 归档老窗 + 新窗优先重建并删旧定时任务）**：`commit` 严格校验 `handoff.md` 与 `schedules.json`（仅 `--allow-missing-schedules` 可显式豁免）并落盘不可变快照 `schedules.gen<N>.json`，随后在单锁内入队延迟重命名老会话为 `[已完成][管理归档] <名称> (Gen N)` 并尝试取消置顶（按 `--keep-history 1` 自动清理更早归档代次），并拉起携带完整规范、现场快照、**Priority #0 定时任务清单**与 `tracker` 活跃任务的全新 `[管理] <名称>`（Gen `N+1`）并尝试置顶。Gen `N+1` 接手后须最优先按清单逐条重建 `schedules:create_time_based`、确认拿到 `<NEW_ID>` 后再 `schedules:delete` 清理旧任务，最后执行 `mgmt-relay mark-schedules-migrated --mapping OLD=NEW` 回执闭环。新窗免受工作区 `open_cap` 与 `worktree_busy` 限制，也不会被全局 worker 的 `--model neon` 强制覆盖。
