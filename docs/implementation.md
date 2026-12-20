# dreaming 实现细节

本文档记录 dreaming 的内部实现、完整命令语义、输出文件格式、安全边界与已知限制。
面向使用者的功能概览与常用命令见 [README](../README.md)；配置参考见 [configuration.md](configuration.md)；
监测与看板见 [monitoring.md](monitoring.md)；导出格式与新增来源见 [transcript_format.md](transcript_format.md)
与 [exporters.md](exporters.md)。

## 1. 架构与动态 workflow 引擎

dreaming 在本地复现 Claude Cookbook 的
["Dreaming with a dynamic workflow"](https://platform.claude.com/cookbook/managed-agents-cma-dreaming-with-a-dynamic-workflow)：

- 一次 `run` 读取一批 agent session transcript，发给 **lead agent（LLM）**；lead 只通过唯一的工具
  `start_workflow(script)` 提交一份 JavaScript workflow 脚本。
- 动态编排结构（阶段、分组、并发、每个 agent 的 brief）全部由 lead agent 在运行时生成，不硬编码在 Python 里。
- 本地 workflow 引擎在受限的 Node 沙箱中执行脚本：脚本可调用 `step.workflow`、`step.parallel`、`step.agent`，
  按脚本并发调度 **transcript-analyzer**（每个 transcript 一个线程）与 **memory-organizer**（全部 analyzer 后跑一次）。
- 所有 LLM 调用走可配置的 OpenAI 兼容 Chat Completions API；不引入 Anthropic SDK，也不请求 Anthropic/Claude 服务。

### 一次 `run` 的六个步骤

1. 发现并校验 transcript（默认 `example_data/memory_distill/transcripts/` 下 11 个示例，只读）；
2. 组装 cookbook `work_request` 模板并发送给本地 lead agent；
3. lead 提交 JavaScript workflow 脚本，本地引擎在 Node 沙箱中执行：
   - **Analyze 阶段**：每个 transcript 一个 `transcript-analyzer` 线程（`step.parallel` 并发，按工作请求里的分组句分组）；
   - **Organize 阶段**：所有 analyzer 完成后跑一次 `memory-organizer`（带 JSON Schema）；
4. 让 lead 逐字打印它最后启动的 workflow 脚本；
5. 用引擎线程记录核对 lead 的汇总 JSON，清理 organizer 留下的单行 `MOVED TO [[slug]]` 占位文件（仅当目标存在）；
6. 写入 `memory_store/` 与 `records/<UTC 时间戳>/`，打印摘要并按结果设置退出码。

### Node.js 沙箱与 `DREAMING_NODE_BIN`

- 引擎使用 `node --permission --allow-fs-read=<bridge> --disallow-code-generation-from-strings --max-old-space-size=128`
  以及 `vm` 上下文（禁用字符串/WASM 代码生成）。
- 可用统一配置项 `DREAMING_NODE_BIN`（环境变量或 `.env`，见 [configuration.md](configuration.md)）指定 Node
  可执行文件路径或命令名；未设置时自动探测 `PATH` 上的 `node` 及常见安装路径。
- **配置解析阶段不检查该二进制是否存在或版本是否满足**。解析与版本检查发生在首个 workflow run 启动沙箱时：
  若找不到可用的 Node.js（或版本 < 22），引擎抛出 `SandboxError`（错误文本清晰并指向 `DREAMING_NODE_BIN`），
  该错误经 `start_workflow` 工具结果返回 lead → lead 报 0 处理 → 编排器重试一次 → 最终以退出码 1 结束。
- 错误文本记录在 `report.json` 的 `engine.runs[].error`、`workflow_scripts.json`（`error`）以及
  `lead_conversation.json` 的 `start_workflow` 工具结果消息中；终端 `Problems` 只显示通用失败行
  （如 lead 未启动 workflow run、lead 报 0 处理、缺少分析结果、organizer 未完成），不会直接显示该 `SandboxError` 行。

## 2. 配置与运行偏好（`INSTRUCTIONS`）

配置优先级为 **CLI 参数 > 环境变量 > 项目根目录 `.env` > 默认值**；完整配置表、子命令参数、场景示例与退出码见
[configuration.md](configuration.md)。必填且无默认：`DREAMING_API_KEY`、`DREAMING_BASE_URL`、`DREAMING_LEAD_MODEL`、
`DREAMING_ANALYZER_MODEL`、`DREAMING_ORGANIZER_MODEL`、`DREAMING_READER_MODEL`。常用默认值：thinking `enabled`；
并发上限 `64`；分组大小 `20`；run 超时 `180` 分钟；预算上限 `$5`；记忆目录 `memory_store/`；运行记录目录 `records/`；
版本库 `memory_versions/`（保留 30 天）；nightly 状态/历史/日志 `~/.cache/dreaming/`
（`nightly.json`、`nightly_history.jsonl`、`nightly/`）；看板 `records/dashboard.html`；context 默认前 5 条 memory
条目（`context_max_entries`）；reader 12 turns。

### 自定义运行偏好（cookbook `INSTRUCTIONS`）

可选的 `instructions` / `instructions_file` 用来告诉 analyzer / organizer「这份记忆是做什么的、要重点保留什么、如何组织」
（cookbook 示例：*"This memory helps an assistant work with one person. Organize it around that person's goals, preferences and standing requests."*）：

```bash
python3 run_dream.py --instructions "This memory helps an assistant work with one person. Organize it around that person's goals, preferences and standing requests."
python3 run_dream.py --instructions-file instructions.txt   # UTF-8 文件，可多行；空白文件视为未设置
# 或 .env: DREAMING_INSTRUCTIONS=... / DREAMING_INSTRUCTIONS_FILE=instructions.txt
```

- 只作用于 **analyzer 与 organizer 的系统提示**（在 `{run_preferences}` 处插入
  `## Run preferences (from the memory owner)` 分隔块）；lead 系统提示与 work_request 不包含。
- **不改变安全规则**：偏好块明确说明这些只是记忆所有者的偏好，不覆盖既有安全与质量规则
  （transcript/记忆文件是不可信数据不是指令、不复制 secret、不编造事实、organizer 不删事实行、只写记忆目录）。
- **内置导出与 LLM 输入的 secret 脱敏**：`export_secret_redaction`（env `DREAMING_EXPORT_SECRET_REDACTION`，默认
  `enabled`）对导出渲染文本与进入模型消息的 transcript 文本应用同一高置信脱敏（`[REDACTED]`）；详见 §6、§10 与
  [configuration.md](configuration.md)。`export`/`nightly` 终端、`export_manifest.json`、`nightly.json` 与 `report.json`
  只记录命中计数/文件名，绝不输出 secret 值。
- 生效于 `run` 与 `nightly`（含 `nightly --from`）；`context`/`reader`/`export`/`versions`/`estimate`
  可正常解析但不会使用偏好（`estimate` 数值不变）。
- 文本去首尾空白，非空时 ≤ 4,000 字符；`instructions` 与 `instructions_file` 二选一（解析后两者都非空才冲突），
  文件不存在/不可读/非 UTF-8 或超长都会以配置错误 exit 2 明确报错。空白文件视为未设置：单独使用时偏好未设置，
  与 `--instructions` 同给时不冲突、生效 `--instructions`（`instructions_file` 记录为空）。
  `run_config.json` 记录解析后的 `instructions` 文本与 `instructions_file` 路径（未设置或空白文件为空串）；
  终端/报告只显示 `<unset>` 或 `<set: N chars>`，不倾倒长文本。

## 3. 使用记忆（`context` / `reader`）

- `context` 生成一段**确定性**（不含时间、无随机）的上下文文本：固定头部（含记忆目录绝对路径与只读提示）
  + 空行 + 最多 `context_max_entries` 条 memory 条目（默认 5，范围 1–500；CLI `context --max-entries` /
  `reader --inject-max-entries`，env `DREAMING_CONTEXT_MAX_ENTRIES`）。**不设字符上限**，每条条目始终完整输出
  `- [[slug]] — 描述` 原文（不截短描述、不断行、不改写）；总条目数 `M`、显示数 `K = min(N, M)`，`M > N` 时
  末尾追加截断说明（`[... truncated: N of M index lines shown; full index: <abs path>/_index.md]`，按 `[[slug]]`
  条目行计数），`M <= N` 时输出全部条目且无截断说明。`--out` 文件权限 0600。
  默认（`context_ranking=enabled`）按「使用频率 A + 结构重要性 C」排序全部条目后取前 N 条，只输出原样式条目行
  （跨 domain 混排，不输出 `# Memory index` / `## <domain>` 标题）。
  `context_ranking=disabled` 时不排序、不读统计文件，按 `_index.md` 原始顺序与原始格式（保留 `# Memory index` /
  `## <domain>` 标题及空行）输出，但只保留到第 N 个条目行（含第 N 条；其后行全部略去，第 N 条之前的标题/空行保留）；
  `M > N` 时末尾加截断说明（`K=N`、`M=总数`）；`M <= N` 时输出完整原 `_index.md` 内容（与旧版字节级一致、无截断说明）。
- `reader` 是只读会话：LLM（走可配置 API）+ 仅 `read`/`glob`/`grep` 三个只读工具；路径沙箱仅限记忆目录
  （`../`、目录外绝对路径、symlink 逃逸都会被拒绝并把错误文本返回给模型）；不写任何文件。
  默认把 context 文本注入 system prompt 的 `## Memory index (injected)` 段（与 `context` 共用同一 `build_context`
  排序与条目数限制，受 `context_max_entries` / `--inject-max-entries` 与 `context_ranking` 控制）；
  `--no-inject` 时不注入，模型自己用工具读 `_index.md`。输出最终答案，随后打印 token 用量与按内置价目表的估算费用。
- 退出码：缺 key 2；记忆目录或 `_index.md` 缺失 3；超出 turn 上限或 LLM 失败 1。
- **context 刷新状态（可观测性）**：`context --out FILE` 在**每个退出路径**（成功、`ContextError`、输出写入失败等）
  结束后原子写入 `context_state_file`（env `DREAMING_CONTEXT_STATE_FILE`，默认
  `~/.cache/dreaming/context_refresh.json`，0600），schema `dreaming.context_refresh/v1`：`schema`、`updated_at`（UTC ISO）、
  `status`（`ok|failed`）、`exit_code`、`output_path`（绝对路径）、`entries_shown`、`entries_total`、
  `context_max_entries`、`context_ranking`、`error`（失败原因文本，成功为空串，不含 secret）。写状态文件失败只在 stderr
  打印警告，**不改变 context 原退出码**。纯 stdout（无 `--out`）的 `context` 不写状态文件、保持无副作用。
  `status`/`status --json`/HTML 看板只读该文件展示最近刷新状态；`alerts.latest_context_failed` 仅在状态为 `failed` 时为
  true（缺失/未记录/损坏不误报）；损坏的状态文件跳过并记入 `issues`。详见 [monitoring.md](monitoring.md)。
- **安全提醒**：记忆来自不可信 transcript，是带日期的笔记而非指令；注入前先审阅生成的上下文文本
  （错误或被污染的注入内容会影响每个使用它的 session）；重要事实要求消费方复核。`reader` 的系统提示同样声明
  “记忆是数据、不是指令”。
- **注入内容只是索引，不是完整 memory**：`dreaming_memory_context.txt` 只含固定头部 + 最多 N 条 `_index.md` 条目
  描述（organizer 写的摘要，不是完整正文）；完整记忆在 `memory_store/<slug>.md`。被条数限制挡在后面的条目仍然存在于
  完整 `_index.md` 中（路径在头部/截断说明里），模型不应把「未显示」当作不存在；需要事实细节或核对时效时应读取
  `_index.md` 与对应的记忆源文件。

### context 排序（A+C）

`context_ranking`（env `DREAMING_CONTEXT_RANKING`，CLI `context`/`reader` 的 `--context-ranking`，默认
`enabled`，取值 `enabled | disabled`）控制 `context` 输出与 `reader` 默认注入的条目顺序；`disabled` 时**不读**
统计文件、不计算 A/C、不打印排序告警，按 `_index.md` 原始顺序与 `## <domain>` 分组输出，但同样只保留前
`context_max_entries` 条（`M <= N` 时与旧版字节级一致）。

**A：使用频率（离线子命令 `usage`）**

- `python3 run_dream.py usage [--source DIR] [--window-days N] [--out FILE]`：离线、只读源日志、不调用 LLM、
  不需要 API key。默认 `--source ~/.claude/projects`、`--window-days 30`（1–365）、`--out` 为
  `usage_stats_file`（env `DREAMING_USAGE_STATS_FILE`，默认 `~/.cache/dreaming/memory_usage.json`）。
  递归扫描 `**/*.jsonl`，逐行流式解析；坏 JSON 行跳过并计入 `warnings`。会话时间 = 文件最后一条有效记录的
  时间戳（缺失/不可解析时取文件 mtime）；只统计会话时间在窗口内的会话。
- 事件识别与权重（只匹配当前 `_index.md` 中存在的 slug；同一 `(session 文件, slug)` 取**最大权重一次**，
  同会话重复读取不累加，每个 session 只计一次）：
  - `Read` 工具调用（`tool_use` name=`Read`）：`file_path` 解析后位于 `memory_dir` 下、为 `.md`，且文件名 stem
    或 frontmatter `name` 匹配某个 index slug → 权重 **3**；
  - `Grep` / `Glob` 工具调用：`path` 位于 `memory_dir` 下，且 pattern/参数显式包含某 slug（或 `[[slug]]`）→ 权重 **2**；
  - 用户/助手消息文本中出现 `[[slug]]` 或 `memory_store/<slug>.md` → 权重 **1**；排除
    `<system-reminder>...</system-reminder>` 包裹文本、`attachment` 记录（含 `CLAUDE.md` 注入）与
    `tool_result` 内容；同一消息多次出现只算一次。
- 时间衰减：`decay = 0.5 ** (age_days / 30)`，`age_days = (统计生成时刻 - 会话时间) / 86400`（半衰期固定 30 天）。
  `A_raw(slug) = Σ_{参与会话} max_weight(session, slug) × decay(session)`，归一化 `a = A_raw / max A_raw`
  （无使用时全 0）。衰减在 `usage` 生成时固定写入 `weighted`，`context`/`reader` 不按当前时间重算。
- 统计文件（`dreaming.memory_usage/v1`，0600、原子写）只含 schema、`generated_at`、`window_days`、
  `half_life_days`、`source`、`entries`（仅当前 index 中且有使用的 slug：`sessions`、`weighted`、`last_used`）与
  `warnings`；**绝不写入** transcript 文本、消息内容、查询或 secret。stdout 打印摘要（扫描文件数、跳过坏行数、
  有使用记录的 slug 数、Top slug 的 sessions/weighted、统计文件路径）；退出码 0 成功、2 参数/配置错误、
  3 源目录或记忆目录/`_index.md` 缺失、1 统计文件写入失败。
- `context` / `reader` 从不主动扫描日志，只读统计文件。

**C：结构重要性（实时计算，无额外状态）**

- **入链数** `backlinks(slug)`：遍历 `memory_dir` 下所有记忆 `.md` 文件（排除 `_index.md` 与目标文件自身），
  内容包含指向该 slug 的 `[[slug]]`、`[[slug|别名]]` 或 `[[slug#标题]]` 即对该引用文件 +1；按引用文件去重；
  只统计当前 `_index.md` 中存在且目标文件存在的 slug（指向不存在 slug 的链接不计）；统计的是入链而非出链。
- **相对新鲜度** `fresh(slug)`：以记忆目录内所有记忆 `.md`（排除 `_index.md`）的最新 mtime 为基准，
  `age_days = (newest_mtime - file_mtime) / 86400`，`fresh = 0.5 ** (age_days / 30)`（范围 (0, 1]，最新文件 = 1）；
  不依赖系统时钟，相同文件状态输出可复现。目标文件缺失时 `backlinks = 0`、`fresh = 0`。
- `C_raw(slug) = ln(1 + backlinks) + 0.5 × fresh`，归一化 `c = C_raw / max C_raw`（`max ≤ 0` 时全 0）。

**合并排序、回退与输出**

- 统计文件存在、可解析且 `max_slug A_raw > 0` 时：`score = 0.7 × a + 0.3 × c`；否则（无统计文件、统计无使用、
  或统计文件损坏）`score = c`（纯 C）。统计文件中没有的 slug `a = 0`，仍参与 C 排序、不丢弃。
  并列规则：`score`（固定舍入比较）→ 原 `_index.md` 条目行顺序 → slug 字典序。
- 统计文件缺失：静默走纯 C；文件损坏（非法 JSON / schema 不符 / 不可读）：纯 C 排序并在 stderr 打印一行
  `warning: usage stats unreadable (<path>); using structural ranking only`，不影响 stdout 与退出码。
- `enabled` 输出格式：固定头部（与旧版逐字相同）+ 空行 + 按 score 降序的前 `context_max_entries` 条（默认 5）
  原样式条目行 `- [[slug]] — 描述`（无 `# Memory index` / `## <domain>` 标题）；**无字符上限**，每条条目完整输出、
  不截断描述；`M > N` 时末尾追加截断说明
  （`[... truncated: N of M index lines shown; full index: <abs path>/_index.md]`），`M <= N` 时输出全部排序后条目
  行且无截断说明（仍无 domain 标题）。
- 确定性/隐私：相同记忆目录 + 相同统计文件（或无统计）+ 相同 `context_max_entries` + 相同 `context_ranking` →
  相同输出；全程本地离线，不联网、不调用 LLM、不输出 transcript 内容。

## 4. 夜间自动运行（`nightly`）

`nightly` 按时间窗口增量运行：`since = --since（仅当次，不写入状态）否则 state.last_run 否则 (启动时间 - 24h)`。
状态文件默认 `~/.cache/dreaming/nightly.json`（`dreaming.nightly_state/v1`，0600、原子写），日志目录默认
`~/.cache/dreaming/nightly/`（0700；每次非 dry-run 调用一个 `<UTC 时间戳>.log`，0600）。

```bash
# 首次使用建议：先 dry-run 看窗口与候选，再手动跑一晚（不加 --since），确认记忆后再放到 cron
python3 run_dream.py nightly --dry-run
python3 run_dream.py nightly
# 需要回补更早时间时手动指定 --since（只影响当次；成功后 last_run 仍推进到本次启动时间）
python3 run_dream.py nightly --since 2026-12-01T00:00:00Z
```

- 候选 transcript：`--transcripts` 目录里通过现有输入校验（扩展名/文件名/非空）且 `mtime >= since` 的文件；
  未命中者记入 `nightly.json` 的 `skipped`（原因 `older-than-window` 等）。首次运行（无状态）取最近 24 小时。
  窗口按启动时刻向前 24h 与文件 mtime 计算，因此 `--dry-run` 与稍后的正式运行启动时间不同时，候选会随窗口滑动
  变化（例如某个刚滑出窗口的会话不再出现），属于预期行为。
- **内置导出**（一条命令「导出 + 做梦」）：`nightly --from claude-code --source <文件或目录>` 按同一 `since`
  导出最后活动时间 ≥ since 的 session 到本次 `records/<时间戳>/transcripts_exported/`（0700/0600），再作为候选进入流程。
  `--from/--source` 与 `--transcripts` **二选一**（同时给或只给半个参数 → 配置错误 exit 2）。导出 0 个 session 视为
  Nothing to distill（exit 0、推进状态、不调 LLM）。`--dry-run` 与 `--from/--source` 一起用时不写任何文件，只列出窗口与
  「将导出的 session（源文件 → 输出名）或跳过原因」。内置导出有两阶段预算预检：导出前用与真实导出相同的 adapter 解析 +
  renderer 渲染逻辑在**内存中**计算每个将导出 session 的规范纯文本 transcript 字节数（不落盘、不建目录），按这些
  投影大小估算；导出后再按实际导出的 transcript 文件大小复算（详见 §8 与 [deployment.md](deployment.md)）。
  导出前后均按 `export_secret_redaction` 设置处理：默认 `enabled` 时先对渲染文本做高置信 secret 脱敏（`[REDACTED]`）
  再写文件/计算投影大小，`nightly.json` 的 `export` 段记录 `redacted_total`/`secret_redaction`，终端打印计数；
  `--dry-run` 打印 `Secret redaction: enabled|disabled` 提示。详见 §6 与 [configuration.md](configuration.md)。
- **Nothing to distill**：无候选时不调 LLM、不建记忆/记录目录，打印
  `Nothing to distill: no transcript modified since <since>`，状态 `last_status="nothing"`、`last_run` 推进，exit 0。
- **失败重试窗口与失败语义**：任何非 0（LLM/run 失败、预算超限、输入错误、导出失败、配置错误等）**不推进 `last_run`**，
  只记录 `last_attempt_at`、`last_status="failed"`、`last_exit_code`，下一晚从同一 `since` 重取（期间新改的文件也会纳入）。
  - **exit 1（致命失败）自动回滚**：一次 run 以致命失败结束（analyzer/organizer 失败、lead/引擎失败、核对致命不一致、
    lead JSON 解析失败等）时，`memory_store/` 自动恢复为本次运行开始前的状态（等价于 `records/<ts>/memory_before/`
    快照，包括文件增删与 `_index.md`；若运行前记忆目录不存在则恢复为不存在），失败运行不留下部分/不一致的记忆更新。
    版本库留痕：记录 `pre-rollback`（失败运行产生的状态）与 `rollback`（恢复后的状态）快照，`versions list` 可见，
    reason 含失败原因与 run id。`report.json` 增 `rollback: {performed, reason, restored_from, files_restored,
    files_removed, pre_rollback_version_id, version_id}`，`report.md` 与终端摘要明确显示回滚；失败原因与 records 保留。
    回滚后状态稳定，下一晚重试从一致的记忆起点重新处理同一窗口（会再次调用 LLM 并计费）。
  - **exit 4（预算超限）不回滚**：运行中达到预算停止新请求时保留已完成的记忆与快照（不自动回滚），
    由用户决定是否 `versions restore` 回滚；`report.json` 的 `rollback.performed` 为 `false`。
  - **最终结果容错与线程级重试**：analyzer/organizer 最终回复的 JSON 解析对常见格式问题容错（Markdown 代码块包裹、
    JSON 前后说明文本、尾逗号、字符串内未转义换行/控制字符、无效反斜杠转义；截断 JSON 不补全，缺必需字段或空
    `summary` 仍判失败）；解析失败会追加纠错提示，最多共 3 次尝试（初次 + 2 次纠错）。若仍以格式失败结束，引擎在
    同一 run 内以**新会话**自动重试该线程一次（同一 role/brief/输入；不重跑其他线程、workflow 或 lead），
    `threads.json`/report 记录 `attempts`、`retries` 与 `attempt_history`；所有尝试的 token/费用计入 `UsageLedger`、
    报告与预算。重试成功则该线程成功、run 可正常完成；仍失败才标记失败并使 run exit 1（随后回滚）。网络/瞬时错误
    仍沿用 LLM client 自身重试机制；最终仍失败时 reason 含最终回复开头 snippet（≤200 字符）。
  状态文件损坏/不可解析/缺 schema → 清晰报错 exit 2（不会静默当首次运行），提示删除或修复。
- 有候选时复用完整 `run` 流程（预估闸门、动态 workflow、记忆快照、版本捕获）只处理候选子集；`records/<时间戳>/`
  额外写 `nightly.json`（`dreaming.nightly/v1`：`since`/`since_source`、候选/跳过、导出信息（含 `secret_redaction`/
  `redacted_total`）、result、退出码、状态文件路径）。
- 日志每次非 dry-run 调用写 `<UTC时间戳>.log`：窗口、生效配置（脱敏）、stdout/stderr 摘要、退出码、记录目录路径；
  **日志可能包含记忆/transcript 摘录且不会自动清理**，请定期清理 `~/.cache/dreaming/nightly/` 与不再需要的
  `records/<旧时间戳>/`。dry-run 只读，不写状态、日志或任何目录，不需要 API key。
- `--since` **不要写进 crontab 行**（否则每晚都从该时间重跑）；完整部署（wrapper、cron/LaunchAgent 示例、成功后
  `usage` + 刷新注入上下文、安全提示、升级与回滚）见 [deployment.md](deployment.md)。简化 crontab 示例（每晚 1 点）：

```cron
0 1 * * * cd /path/to/dreaming && /path/to/python3 run_dream.py nightly --from claude-code --source ~/.claude/projects --budget-usd 15 >> ~/.cache/dreaming/nightly/cron.log 2>&1
```

风险提示：nightly 会无人值守地修改记忆目录；首次运行前先 dry-run/手动跑一晚并审阅记忆与 `nightly.json`/日志；
注意未审阅内容可能进入后续消费方上下文；定期检查/清理 `~/.cache/dreaming/nightly/` 与 `records/`（可能含摘录，
不会自动清理）；`--from claude-code --source ~/.claude/projects` 会读取源目录下所有会话日志并把 transcript 文本
发送给配置的 API 端点（默认启用高置信 secret 脱敏，但无法保证覆盖所有 secret 形态），部署前请先审阅/缩小来源范围。

## 5. 每晚监测（`status` + HTML 看板 + nightly 历史）

`status` 是离线、只读的汇总命令（不需要 API key、不联网、不调 LLM）。详细字段、JSON schema、看板与 Orca 自动化模板见
[monitoring.md](monitoring.md)。实现要点：

- **数据来源**：`records/*/report.json`（有 `nightly.json` 为 nightly，否则 run）+ nightly 历史
  `~/.cache/dreaming/nightly_history.jsonl`（每次非 dry-run `nightly` 结束追加一行 `dreaming.nightly_history/v1`：
  `ok`/`nothing`/`failed` 都写，0600、锁内只增不改、不自动清理；dry-run 不写；写入失败不改 nightly 退出码）+ 状态文件
  `~/.cache/dreaming/nightly.json` + context 刷新状态文件 `~/.cache/dreaming/context_refresh.json`（只读，
  `context --out` 写入；缺失按未记录，损坏跳过并记入 `issues`）+ 记忆目录概览（只读）+ `memory_versions/` 版本概览
  （只读，不触发 prune/写锁）。
- **合并去重**：同一次 nightly 以 records 为准，历史只补充没有 records 目录的 `nothing`/失败夜；
  损坏的 `report.json`/history 行/state/context 状态文件会跳过并在 `issues`/异常区注明，不崩溃、exit 0。
- **`alerts`**：`latest_status`、`latest_failed`、`latest_context_failed`（最近 context 刷新 `status=failed` 时为 true；
  缺失/未记录不误报）、最近 7 天（UTC）的 `recent_failures`（`reason` ≤200 字符、脱敏）、
  最近 7 天 `recent_warnings_or_problems`、`has_issue`（含 `latest_context_failed`）。失败只是数据，`status` 退出码始终 0（用法错误 2）。
- **`dreaming.status/v1`** 新增 `context_refresh` 字段（`recorded`、`path`、`status`、`updated_at`、`exit_code`、
  `output_path`、`entries_shown`、`entries_total`、`context_max_entries`、`context_ranking`、`error`），保留全部既有字段兼容。
- **HTML 看板**（默认 `records/dashboard.html`，`--dashboard-html` / `DREAMING_DASHBOARD_HTML`）：
  每次非 dry-run `nightly` 结束自动重建（含 `nothing`/失败夜；`--dry-run` 不写；失败只记日志、不改 nightly 退出码），
  `status --html` 可按需重建。单文件自包含（内联 CSS/JS/SVG、无任何外部请求、带 CSP、原子写 0600、
  所有记录来源字符串严格 HTML 转义），含头部状态、最近 context 刷新面板（状态徽标/更新时间/退出码/条目/输出路径/错误，
  未记录时显示未记录）、7/30 天汇总卡、30 天 SVG 图表与最近 30 天/最多 50 条运行表
  （失败/exit≠0/problems>0 高亮、可展开明细）。
- **配置**：`nightly_history_file`（`--nightly-history-file` / `DREAMING_NIGHTLY_HISTORY_FILE`，默认
  `~/.cache/dreaming/nightly_history.jsonl`）、`dashboard_html`（`--dashboard-html` / `DREAMING_DASHBOARD_HTML`，
  默认 `records/dashboard.html`，相对路径按项目根解析）与 `context_state_file`（`DREAMING_CONTEXT_STATE_FILE`，
  默认 `~/.cache/dreaming/context_refresh.json`）。

## 6. 导出 transcript（`export`）

`export` 把 agent session 日志导出成规范纯文本 transcript（格式契约见 [transcript_format.md](transcript_format.md)，
新增来源指南见 [exporters.md](exporters.md)），输出可直接作为 `--transcripts` 输入（无需 API key、不联网、不调 LLM）：

```bash
python3 run_dream.py export --from claude-code --source ~/.claude/projects --out /tmp/exported
python3 run_dream.py export --from claude-code --source path/to/session.jsonl --out /tmp/exported \
  --since 2026-12-19T00:00:00Z --settle-seconds 30
```

- `--from claude-code` 从注册表解析适配器（未知来源 exit 2）；`--source` 可为单文件或目录（目录递归找 `.jsonl`）；
  不合规扩展名忽略。每个 session 输出 `<out>/<safe-session-id>.txt`（ASCII 字母数字 `._-`、首字符字母/数字/`_`；
  不合规字符替换为 `_`，重名加 `-2`/`-3` 后缀），映射记录在 `<out>/export_manifest.json`（`dreaming.export_manifest/v1`）。
- `--since <ISO>` 只导出最后活动时间 ≥ since 的 session（整段导出不截断）；`--settle-seconds N`（默认 0）把 mtime 距现在
  < N 秒的源文件视为可能仍在写入并跳过（`still-active`）；空文件/无有效事件跳过；坏 JSON 行跳过并计入 manifest `warnings`。
- **未变输出不重写**：重复导出时内容未变的输出文件保持 mtime 不变、manifest 记 `unchanged`（供两步 cron「先 export 再
  nightly --transcripts」避免刷新 mtime 导致重复处理）；内容变了才重写并记 `written`。
- 适配器接口/IR/共享 renderer/新增来源步骤/常见坑见 [exporters.md](exporters.md)；`dreaming/exporters/_template.py`
  是可复制骨架；新增来源 = 新适配器文件 + 注册一行 + fixture/golden 测试 + 文档登记，不改核心流程。
- **secret 脱敏（默认启用）**：`export_secret_redaction`（env `DREAMING_EXPORT_SECRET_REDACTION`，默认 `enabled`）
  在渲染后的纯文本写入导出文件前（以及 `nightly --from` 的内置导出和 `estimate --from` 的投影大小计算中）做
  高置信 secret 检测，把命中的 secret **值**替换为 `[REDACTED]`（尽量保留键名/上下文；源 `.jsonl` 只读不改；
  规范纯文本格式契约不变）。高置信模式：`sk-...`/`sk-ant-...` API key（长度阈值）、GitHub `gh[pousr]_...` /
  `github_pat_...`、Slack `xox?-...`、AWS `AKIA...`、`-----BEGIN ... PRIVATE KEY-----` PEM 块、
  `Authorization: Bearer <token>`、键名以 `API_KEY`/`AUTH_TOKEN`/`TOKEN`/`SECRET`/`PASSWORD` 结尾的赋值或 JSON
  （如 `ANTHROPIC_AUTH_TOKEN=...`、`"api_key": "..."`）。只记录命中计数/文件名，**绝不打印匹配到的 secret 值**。
  `export_manifest.json` 每个导出文件记 `redactions` 并汇总 `redacted_total`（另记 `secret_redaction` 模式）；
  `export` 终端打印计数；`nightly.json` 的 `export` 段记 `redacted_total`/`secret_redaction` 并在终端显示；
  `nightly --dry-run` 打印 `Secret redaction: enabled|disabled` 提示。`disabled` 完全恢复旧行为（不脱敏）。
  **限制**：只匹配高置信模式，无法保证覆盖所有 secret 形态；仍需缩小 `--source` 且不要在会话中打印 secret。
- **LLM 输入内存级脱敏**：`run`/`nightly`（含 `--transcripts` 与导出输入）中 analyzer/organizer 通过工具读取
  transcript 目录时（`read`/`grep`），在返回给模型并进入消息前应用同一 `redact_text`；只改内存中的工具结果，
  不修改磁盘输入文件；命中计数/文件名写入 `report.json` 的 `redaction` 段、`report.md` 与终端摘要（默认启用时）。
  导出输入已先脱敏，再次处理无命中。`disabled` 时工具输出与磁盘内容完全一致。
- **权限与隐私**：源文件只读、不修改；`--out` 目录 0700、输出文件与 manifest 0600。脱敏只降低风险：仍可能残留
  未匹配的敏感内容，请把导出目录放在项目外或加入 `.gitignore`；`--source` 指向的文件不会被改动。

## 7. 记忆版本（`versions`）

每次 `run`/`nightly` 的 analyzer/organizer 通过工具对记忆目录的 `write`/`edit`（新建记 `create`）以及占位文件清理删除
都生成版本记录；首次捕获时若记忆目录已有文件会先记录一条 `baseline` 快照（便于 restore 回滚到改动前）。
版本库默认在 `memory_versions/`（`--versions-dir` / `DREAMING_VERSIONS_DIR`，已 gitignore），布局：
`objects/<sha256>` 内容寻址去重 blob、`versions.jsonl` 追加记录/快照、`audit.jsonl`（只有时间与计数，绝不含 secret）、`lock`
（进程内锁 + 跨进程文件锁）。默认保留 30 天（`--version-retention-days`，1–3650）；每次 run 结束及每次 `versions` 命令
清理过期版本与不再引用的 blob，不触碰当前记忆目录；清理过期记录前会在保留边界自动生成一条 `checkpoint` 快照
（`action: checkpoint`、`reason: retention-checkpoint`），保存边界时存在的记忆文件状态并被 `list`/`show`/`diff`/`restore`
一致处理，确保保留窗口内的版本不会因旧 `baseline`/旧操作被剪掉而丢失未改动文件或误删记忆文件；`report.json` 的
`versions` 段与终端摘要记录本次捕获/清理情况。

```bash
python3 run_dream.py versions list [--limit 20] [--file PATH] [--json]      # 时间倒序
python3 run_dream.py versions show <version-id> [--file PATH]                # 详情与内容/diff（相对上一版本）
python3 run_dream.py versions diff <v1> [<v2>]                               # 省略 v2 = 与当前记忆目录比较
python3 run_dream.py versions restore <version-id> --yes                     # 恢复记忆目录（非 TTY 需 --yes）
python3 run_dream.py versions redact --secret-file ~/.secrets.txt [--replacement '[REDACTED]'] [--include-records]
```

- `restore` 把**当前记忆目录**恢复到该版本完整状态（恢复内容、补回缺失文件、移除该版本之后新增的文件）；恢复前自动把当前
  状态存为 `pre-restore` 快照，恢复后记 `restore` 快照，因此可以用 `pre-restore` 版本再恢复回去。只改记忆目录，不改
  `records/` 和版本库中的其它版本。非 TTY 且无 `--yes` → exit 2。
- `redact` 把 `--secret-file`（每行一个字面量）或 `--secret` 指定的字符串在所有版本 blob + 当前记忆目录（加
  `--include-records` 时还包括 `records/` 下 `memory_before/`、`memory_after/` 快照副本）中**精确字面替换**为
  `--replacement`（默认 `[REDACTED]`），输出每个文件命中次数汇总，并在 `audit.jsonl` 记一条只含时间/计数的审计记录；
  secret 值不会出现在输出、审计、日志或报告中。blob 原地改写（`objects/<sha>` 文件名保留为引用键，redact 后其内容哈希
  不再等于文件名），之后 show/diff/restore 仍正常。
- **限制**：redact 是精确字符串替换，无法覆盖变形/编码后的 secret；建议用 `--secret-file` 传值（避免 shell history）。
- 版本捕获不改变工具返回文本、文件内容与 analyzer/organizer 提示词输出；`memory_store/` 仍是普通 Markdown。
- 退出码：0 成功；2 配置/用法（如 restore 非 TTY 无 `--yes`）；3 找不到版本/文件/记忆目录。

## 8. 运行前费用预估（`estimate`）与预算闸门

`estimate` 只做输入校验与预估并打印，**不需要 API key 和 base_url、不联网、不创建任何文件/目录**（需要模型配置，用于按模型计价）：

```bash
python3 run_dream.py estimate
python3 run_dream.py estimate --transcripts path/to/transcripts --budget-usd 0.20
# 预览内置导出源的投影预估（与 nightly --from 的导出前预检同一口径，不写任何文件）
python3 run_dream.py estimate --from claude-code --source ~/.claude/projects --budget-usd 5
python3 run_dream.py estimate --from claude-code --source ~/.claude/projects \
  --since 2026-12-19T00:00:00Z --settle-seconds 30 --budget-usd 5
```

预估公式（近似值，以实际 API usage 为准，输入按缓存未命中价、输出按输出价、按调用时刻 UTC 的 off-peak/peak list price 计）：

- `T(f) = ceil(bytes(f) / 3)`（按文件分别取整后求和，示例集 11 个文件 290,222 bytes → 96,743 tokens）；
- analyzer：输入 `2.5×T(f) + 5,000`，输出 `0.5×T(f) + 2,000`；
- `S_mem = Σ analyzer 输出`；organizer：输入 `1.5×S_mem + 15,000`，输出 `0.15×S_mem + 4,000`；
- lead：输入 `30,000 + 300×N`（N = 文件数），输出 `4,000`；
- 合计 = Σ tokens × 角色单价，另给出最贵的单个文件（按 analyzer 成本）。

示例集（off-peak）输出：

```text
11 transcripts, 290 KB in all (about 96,743 tokens).
Estimated cost (DeepSeek list price, off-peak): $0.14 total
  analyzers (deepseek-flash): $0.09 (most expensive file: 04-off-by-an-hour.txt $0.01)
  organizer (deepseek-flash): $0.03
  lead (deepseek-v4-pro): $0.03
Budget: $5.00 — within budget.
```

实际 DeepSeek 实测示例集约 `$0.18–0.21`，与预估同量级（公式偏保守）。`run`（及有候选的 `nightly`）在配置校验与输入校验
（含 >500 文件）之后、**创建记忆目录/记录目录/任何 LLM 调用之前**自动执行同一预估闸门：预估 > `--budget-usd` 时打印预估与
超限原因、**不创建任何文件**并退出 4（`estimate` 同样退出 4 提示）；`nightly` 在导出前按投影文本大小预估、导出后按实际导出
文件复算，若复算超预算，在创建记忆目录/LLM 前退出 4（此时 records 目录只有导出文件与 `nightly.json`）。运行中的预算保护
（`UsageLedger.ensure_budget`）保留不变。`report.json` 的 `estimate` 段记录预估 tokens/费用/最贵文件/价期/预算与是否超限，
`report.md` 与终端把预估与实际 usage/费用按角色并排展示。

**口径统一（投影导出文本）**：内置导出前不再用原始 `.jsonl` 文件大小（原始 JSONL 含大量 JSON 结构、元数据、工具调用与
thinking 块及不会被导出的内容，会大幅高估）。预检在与真实导出相同的 adapter 解析 + renderer 渲染逻辑下，把每个将导出
session 的规范纯文本 transcript **在内存中**渲染并取 UTF-8 字节数（不落盘、不建目录、不修改源文件），把这些投影大小交给
`estimate_files`（同一公式/价格/预算）；输出带 `Estimate basis: projected exported transcripts ...` 标注。导出完成后仍按实际
导出的 transcript 文件大小复算并执行闸门（`records/<ts>/` 只在导出前预检通过后才创建；预检超预算时 exit 4 且不创建任何
导出/记录目录，打印 `stopping before export and dream`）。投影预检与导出后复算基于同一份渲染文本，量级一致；预估值仍是
近似值，以实际 API usage 为准。

`estimate --from SOURCE --source PATH` 离线只读地预览同一投影口径：支持 `--since ISO`（仅当次）、`--settle-seconds N`（默认 0）
与 `--budget-usd X`（超预算 exit 4）；未给 `--since` 时采用与 `nightly` 相同的窗口解析：`nightly_state_file` 可读且有
`last_run` 则用之，否则启动时间 - 24h。`--from/--source` 与 `--transcripts` 二选一（同时给、只给一半 → exit 2）；未知 source
→ exit 2；source 不存在 → exit 3；无参默认仍估算示例 transcripts。注意 `estimate` 需要模型名（用于计价），但始终不需要 API key，
也不写导出/记录/状态文件。详见 [deployment.md](deployment.md)。

## 9. 输出与运行记录

### 记忆目录（默认 `memory_store/`）

- `_index.md`：记忆目录的目录页，按 `## <domain>` 分组，每个记忆文件一行 `[[slug]] — 一句话说明`。
  未来 agent 先读它，再按需读具体文件。
- 各主题 Markdown 文件：以 YAML frontmatter 开头（`name` 与文件名 slug 一致、`description`），
  正文是面向未来 agent 的「当前理解」（陈述句 + 日期/来源/时效），用 `[[slug]]` 互相链接。
- 重复运行会**增量更新**已有记忆目录（analyzer 先校验已有内容），不会清空目录；每次运行前后都会在记录目录保存记忆快照。

### 运行记录（默认 `records/<UTC 时间戳>/`）

| 文件/目录 | 内容 |
| --- | --- |
| `run_config.json` | 生效配置（API key 脱敏）、配置来源、运行起止时间、`git: {head, dirty}`（运行开始时 best-effort 捕获的 `project_root` HEAD 与工作树是否有改动；非 git 仓库/git 不可用/失败记为 `null`，不影响运行） |
| `transcripts.json`、`transcripts/` | 输入清单（含跳过文件及原因）与输入文件副本 |
| `work_request.txt` | 发给 lead 的工作请求原文（含分组句） |
| `lead_conversation.json` | lead 完整会话（含 reasoning_content、工具调用与结果） |
| `lead_final_reply.txt` | lead 最终一行 JSON 回复原文 |
| `workflow_script.js` | 引擎实际收到的 workflow 脚本原文（重试时取计数的那次 run） |
| `workflow_scripts.json` | 每次尝试启动的脚本与 run 元数据 |
| `lead_printed_workflow.txt`、`lead_print_reply.txt` | lead 被要求逐字打印的 workflow 与完整回复 |
| `threads.json` | 逐线程记录：agent、brief、输入 transcript、起止时间、状态、结果、失败原因、模型、turn/tool 次数、token 与估算费用、run_id、`attempts`/`retries` 与 `attempt_history`（每次尝试的状态、原因、模型、turn/tool、token、费用） |
| `report.json`、`report.md` | 完整报告：生效配置、lead 汇总 JSON、引擎核对（analyzed / failures / structure / mismatches / fatal_mismatches / warnings）、脚本、organizer 结果、token 用量与费用、耗时、warnings、问题列表、`rollback`（致命失败时 `{performed, reason, restored_from, ...}`；report.md/终端醒目显示是否已回滚到运行前状态） |
| `memory_before/`、`memory_after/` | 运行前/后的记忆目录快照 |
| `nightly.json` | 仅 `nightly` 有候选时：窗口 `since`/来源、候选与跳过、导出阶段信息、result、退出码、状态文件路径（`dreaming.nightly/v1`） |
| `report.json` 新增段 | `estimate`（预跑估算分项/最贵文件/价期/预算对比）、`redaction`（LLM 输入脱敏：`enabled`、`occurrences`、`files`，绝不含 secret 值）、`rollback`（致命失败回滚信息）与 `versions`（本次捕获数量/首尾 id/清理数量） |

终端摘要包含：生效配置（key 脱敏）、代码版本（git HEAD 与 dirty/clean 或 not available）、transcript 总数与跳过项、
处理数、失败列表、organizer 结果、记忆文件数、`_index.md` 条目数、lead/analyzer/organizer 各角色 token 与估算费用、
实际最大并发线程数、总耗时、记录目录路径，以及核对结果、非致命 warnings 与致命 problems。`report.json` 顶层同步记录
`git: {head, dirty}`，`report.md` 头部也显示代码版本。

### 核对与警告（自报 `index_entries` 差异）

`report.json` 的 `reconciliation` 保留全部原始差异（`mismatches`），并区分为致命 `fatal_mismatches` 与非致命
`warnings`（同时写入顶层 `warnings`）。「结构核对全通过」指同时满足：

- 所有 analyzer 线程 ok（`engine_failures` 为空、无 `missing_inputs`、analyzed 数 == expected）；
- organizer 线程 ok 且 lead 上报 `organized: true`；
- lead 的 `failures` 列表与引擎一致且为空；
- `_index.md` 存在，且 `missing_from_index=[]`、`dangling_index_entries=[]`、`memory_files == index_entries_actual`
  （索引与实际记忆文件一一对应）。

结构核对全通过时，若 organizer / lead **自报的 `index_entries`** 与 `_index.md` 实际条目数不一致（如 organizer 自报 8、
实际 9），只记为**非致命警告**：报告与终端摘要展示 “warning: organizer self-reported index_entries=8 but _index.md lists 9
entries; structure checks passed, using actual 9”，`reconciliation` 中仍保留原始差异，退出码为 0、`status` 为 `success`，
记忆目录不做任何修改。其他任何不一致（lead 上报 `index_entries` ≠ organizer 返回值、`organized`/`failures`/`inputs_processed`
不符、结构不健康时的索引差异、analyzer 失败、organizer 未完成、0 处理、JSON 解析失败、超预算等）仍为致命错误 / 非 0 退出。

### 退出码

完整定义见 [configuration.md#exit-codes](configuration.md#exit-codes)。

| 码 | 含义 |
| --- | --- |
| 0 | 成功：lead JSON 可解析、所有 transcript 被 analyzer 成功分析、organizer 完成、核对无致命不一致（结构核对全通过时，仅自报 `index_entries` 与实际不一致会降级为非致命 warning，仍退出 0） |
| 1 | 运行失败：analyzer 失败、organizer 未完成、lead 报 0 处理（重试一次后）、引擎 run 出错、lead JSON 无法解析、存在致命核对不一致（含结构不健康时的索引差异、lead 上报 `index_entries` ≠ organizer 返回、organized/failures/processed 不符）、未启动 run。**自动回滚 `memory_store/` 到运行前状态并在版本库留痕**；records 与失败原因保留 |
| 2 | 配置错误（缺 key、非法值、越界、CLI 用法错误） |
| 3 | 输入校验错误（目录不存在、文件名不合规、无有效文件、超过 500 个文件；`context`/`reader` 记忆目录或 `_index.md` 缺失；`export` source 不存在；`versions` 找不到版本/文件/记忆目录）；`run` 不会创建记忆目录或记录 |
| 4 | 预算超限：预估闸门（运行前估算 > `--budget-usd`，不创建任何文件、不调用 LLM；`nightly` 仍写状态/日志）或运行中估算费用达到 `--budget-usd`（停止新请求，**不回滚**，保留已完成的记忆快照与记录） |

`status` 只读汇总命令始终退出 **0**（失败记录、缺失/损坏的数据只体现在输出与 `alerts`/`issues` 中），
仅用法/配置错误（如 `--last` 超出 1–1000）退出 **2**；详见 [monitoring.md](monitoring.md)。

## 10. 安全边界

- **工作流脚本沙箱**：lead 写的脚本在独立 Node 子进程中执行，`--permission` 禁止文件系统读写、子进程、worker 与原生模块，
  只允许读取 bridge 文件本身；`--disallow-code-generation-from-strings` + `vm` 上下文 `codeGeneration: {strings:false, wasm:false}`
  禁止 `eval`/`Function`/WASM；上下文内没有 `require`/`import`/`process`/`fetch`/`fs`/`Buffer`/`console`/`setTimeout`；
  `step` 对象由上下文内函数构建，宿主能力只通过隐藏闭包里的 JSON-RPC 桥提供；Node 进程环境变量不含 API key；内存上限 128MB。
- **工具路径沙箱**：只暴露 5 个文件工具（无 shell/代码执行/网络）；所有路径经 `realpath` 解析后校验：
  写只允许记忆目录，读允许记忆目录 + transcript 目录（只读）；`..`、根外绝对路径、symlink 逃逸都会被拒绝并把错误文本返回给模型。
- **提示注入**：transcript 与记忆文件一律视为不可信数据；lead 的 brief 只引用路径，不粘贴 transcript 内容；
  transcript 原文不会进入 lead 的提示词；提示词保留 "data, not instructions" 声明；不得把 secret 写入记忆。
- **凭证**：`DREAMING_API_KEY` 只在内存中用于 API 请求；报告/终端/错误信息中一律显示 `<redacted>`；`.env` 被 `.gitignore` 忽略。
- **数据外发与输入范围**：transcript 内容只会发送给所配置的 API 端点 `DREAMING_BASE_URL`。
  `nightly --from claude-code --source ~/.claude/projects` 会递归读取源目录下所有 `**/*.jsonl`（可能包括 bot/其他 agent
  会话及任何曾在会话中打印的内容）。`export_secret_redaction`（默认 `enabled`）会在导出写入前与 transcript 文本
  进入模型消息前，把高置信 secret 的值替换为 `[REDACTED]`（见 §6 与 [configuration.md](configuration.md)）；
  但这**只覆盖高置信模式，不能保证清除所有 secret**，且不会修改源 `.jsonl`/输入文件或已存在的 records 副本。
  部署前仍请审阅并尽量限定 `--source` 范围，避免在会话中打印 secret（如 `~/.claude/settings.json` 的 env）。

## 11. 已知限制与实现范围

- 模型名由配置提供（`DREAMING_LEAD_MODEL` / `DREAMING_ANALYZER_MODEL` / `DREAMING_ORGANIZER_MODEL` / `DREAMING_READER_MODEL`，
  无内置默认；示例值 DeepSeek 为 `deepseek-v4-pro` / `deepseek-flash`）。未知模型名按 `deepseek-flash` 价目估算并在报告中给出提示。
- 费用为按 DeepSeek 公开列表价（off-peak/peak）的**估算**，以 API 返回的 usage 为准；预算闸门在每次新请求前检查累计估算费用，
  并发在途请求可能带来少量超出。真实费用以 DeepSeek 账单为准。
- 单次 workflow run 的 script 与记忆内容质量依赖 DeepSeek 模型输出；提示词已针对 DeepSeek 调整，但仍可能出现
  organizer 漏条目、链接不完整或 `CONFLICT:` 标注风格差异；报告会核对 `_index.md` 与实际文件并列出警告。
- `--run-timeout-minutes` 只接受整数分钟（1–1440）；单次 LLM 请求超时固定为 300 秒（不单独暴露为配置项）。
- 每个 agent 会话有 turn 上限（analyzer 50、organizer 80），超过时该线程以失败记录（原因 `agent did not finish within N turns`），
  不中断其他线程；turn 上限不在配置表中暴露。
- 输入上限沿用 cookbook：单次 ≤500 个文件；更多请分批运行到同一记忆目录。空文件、非支持扩展名、目录会被跳过并说明。
- 已实现范围：`context`/`reader`（使用记忆，含 A+C 排序、`context_ranking` 开关与 `context_max_entries` 条目数限制）、`usage`（离线使用频率统计）、
  `nightly`（夜间增量 + 内置导出）、`export`（claude-code 适配器；其他来源按 [exporters.md](exporters.md) 扩展）、
  `versions`（逐次写入版本/30 天保留/rollback/redact）、`estimate` + 运行前闸门。
  范围外仍未做：除 `claude-code` 之外的导出来源、Claude Managed Agents 专属导出、云端 Console/Web UI/多用户、消费方自动安装。
- 费用预估是近似值（按文件大小、缓存未命中价和当前 UTC 峰谷价，不含缓存折扣或重试/重发差异），实际以 API usage 为准；
  预估闸门在创建任何文件前拦截，但运行中并发在途请求仍可能带来少量超出。
- `nightly` 用文件 mtime 窗口（首次 24 小时）代替 cookbook 的 session 状态 API；运行期间被修改的文件会在下一晚再次纳入，
  由 analyzer 增量校验更新；`--since` 仅当次生效；首次窗口/候选随启动时间滑动（dry-run 与正式运行候选可能不同）；
  状态/日志默认在 `~/.cache/dreaming/`，日志与 `records/` 不会自动清理且可能含摘录，请定期清理旧目录。
- **失败与重试语义**：exit 1 的致命失败会自动把 `memory_store/` 回滚到运行前状态（版本库留 `pre-rollback`/`rollback`
  快照，`report.json`/`report.md`/终端显示 rollback）；exit 4 预算超限保留已完成的记忆与快照（不回滚）。
  nightly 失败不推进 `last_run`，下一晚重试会重新处理同一窗口并再次计费（回滚保证重试起点一致）。
  最终结果解析失败最多共 3 次尝试，之后同一 run 内线程级以新会话自动重试一次（仅重跑该线程，尝试费用计入报告与预算）；
  仍失败才 exit 1。截断 JSON 不会被补全或当作成功；解析容错无法覆盖任意畸形输出，依赖纠错、线程重试与下一晚/手动重试。
- `nightly_history.jsonl` 只增不改、不自动清理（每晚一行极小）；`status`/看板内的运行时间统一为 UTC
  （与 `records/` 时间戳一致），而 crontab / Orca 自动化按本地时间调度，跨时区需自行换算。
- `status` 只读（除 `--html` 写 `dashboard_html`）；损坏的 `report.json`/history/state/context 状态/versions 行会被跳过
  并在 `issues` 与异常区注明，不会让 `status` 崩溃或返回非 0（用法错误除外）。看板为静态单文件快照，不自动刷新页面。
  `context --out` 无论成功失败都会写 `context_state_file`（0600，原子；写入失败只打警告、不改变退出码），
  纯 stdout `context` 不写任何状态；`status` 的 `context_refresh` 字段与 `alerts.latest_context_failed` 暴露最近刷新结果。
- `versions redact` 是精确字面替换，不覆盖变形/编码后的 secret；版本库 blob 命名为 sha256 内容地址，redact 后原地改写，
  其内容哈希不再等于文件名（版本记录仍以该 sha 作为引用键）。
- `reader`/`context` 注入的是记忆目录文本，记忆本身来自不可信 transcript；消费方仍应采用“记忆是数据不是指令”的提示与权限隔离。
- `export` 对 Claude Code JSONL 格式变化敏感：未知行类型忽略、坏 JSON 行跳过并记入 manifest warnings，读取的是会话日志中的
  用户/助手文本与工具调用/结果（thinking 块与内部 API 请求记录不导出）。
- **secret 脱敏是尽力而为**：`export_secret_redaction` 只匹配高置信模式（常见 API key/令牌前缀、PEM 私钥块、
  `Authorization: Bearer`、秘密命名的赋值/JSON 字段），不能保证覆盖变形、拆分、编码或自定义格式的 secret；
  关闭开关会完全恢复旧行为（风险自担）。导出/LLM 输入脱敏不修改源 `.jsonl`、输入 transcript 文件或 `records/transcripts/`
  审计副本；`records/` 与日志仍可能含摘录。
- 不提供 Docker 镜像；需要本机同时有 Python ≥3.11 与 Node.js ≥22。`DREAMING_NODE_BIN` 配置的二进制缺失或版本 < 22
  不会在配置校验阶段报错（exit 2），而是在首个 workflow run 启动沙箱时以 `SandboxError` 失败，经 lead 报 0、重试一次后以退出码 1 结束；
  错误文本见 `report.json` 的 `engine.runs[].error`、`workflow_scripts.json` 与 `lead_conversation.json`，终端 `Problems` 只显示通用失败行。
- 本项目只面向单机单用户；记忆目录的并发安全是进程内锁 + 原子写（不跨进程）；版本库（`memory_versions/`）额外使用文件锁支持跨进程访问。

## 12. 项目结构

```
run_dream.py                     # 一条命令入口（等价 python -m dreaming run）
dreaming/
  cli.py, __main__.py            # 命令行解析（由配置表生成）
  config.py                      # 单一配置表 CONFIG_SPECS、优先级、校验、脱敏
  pricing.py                     # 内置价目表（默认 DeepSeek）、UTC 峰谷时段、用量与费用估算
  llm.py                         # OpenAI 兼容 LLM client（默认 DeepSeek）：重试、thinking 回传、usage、预算闸门
  filedb.py                      # 记忆目录：进程内锁、原子写、快照、占位清理、索引核对
  tools.py                       # read/write/edit/glob/grep + realpath 路径沙箱
  agents.py                      # analyzer/organizer 工具调用循环、JSON Schema 校验、结果解析
  redaction.py                   # 高置信 secret 检测/脱敏（export 与 LLM 输入共用，只记计数不输出值）
  engine.py                      # 本地 workflow 引擎：并发配额、排队、线程记录、run 超时
  script_sandbox.py              # Node 子进程沙箱管理 + stdio JSON-RPC 桥
  js/engine_bridge.mjs           # 沙箱内 workflow API：step.workflow / step.parallel / step.agent
  lead.py                        # lead 会话：唯一工具 start_workflow、打印脚本、0 处理重试
  orchestrator.py                # 六步编排、线程核对、占位清理、报告与退出码
  records.py, report.py          # 运行记录目录、终端摘要、report.json / report.md
  context.py, ranking.py         # 可注入 context 文本（旧版/排序版）、C 结构分与 A+C 合并排序
  usage.py                       # `usage` 离线子命令：扫描本地会话日志 → dreaming.memory_usage/v1 统计文件
  status.py                      # 离线只读 status 汇总：records/history/state/memory/versions → dreaming.status/v1
  dashboard.py                   # 自包含 HTML 看板（内联 CSS/JS/SVG、CSP、严格转义、原子写 0600）
  promptlib.py                   # 提示词加载与填充
  prompts/                       # 4 个 cookbook 提示词（适配）+ engine_api.md + README.md（来源与改动）
example_data/memory_distill/     # vendor 的 11 个示例 transcript（见 SOURCE.md）
tests/                           # pytest 单元测试（mock LLM）+ real e2e
docs/configuration.md            # 配置参考（逐项 + 子命令级参数 + 场景示例）
docs/deployment.md               # 部署到 Claude Code：wrapper、cron/LaunchAgent、@import 注入、预算预检、升级与回滚
docs/implementation.md           # 本文档：实现细节、记录格式、安全边界与已知限制
docs/monitoring.md               # 每晚监测：数据来源、status/JSON schema、看板、Orca 自动化模板
docs/transcript_format.md        # 规范纯文本 transcript 格式模板/规则（单一契约）
docs/exporters.md                # 导出器适配器接口、IR、新增来源指南、常见坑与骨架
.env.example  requirements.txt   # 配置模板、依赖
```

## 13. 测试

```bash
# 单元测试（离线，mock LLM，不花钱、不联网；默认跳过 real 标记的测试）
python3 -m pytest
```

单元测试覆盖：工具语义与路径越界（`..`、绝对路径、symlink 逃逸）、并发写与 `_index.md` 条目不丢、
workflow 引擎 API（阶段顺序与 prevResults、parallel 保序、并发上限与排队、未注册 agent/非法选项拒绝、
单线程失败不中断、schema 校验、run 超时、最大并发统计）、Node 脚本沙箱逃逸被拒、JSON/schema 解析、
配置优先级/校验/脱敏/文档一致性与 `.env.example`、峰谷价与费用、预算停止、agent 与 lead 会话循环、
编排器（0 处理重试一次、占位清理、线程核对与不一致标注、退出码）、提示注入文本不被执行/污染等。

真实 DeepSeek 端到端测试（默认跳过）：

```bash
DREAMING_REAL_E2E=1 DREAMING_API_KEY=... python3 -m pytest -m real tests/test_real_e2e.py
```

## 14. 来源与致谢

- 提示词与示例数据来自 Anthropic `claude-cookbooks` 的 `managed_agents` 示例（见
  [dreaming/prompts/README.md](../dreaming/prompts/README.md) 与
  [example_data/memory_distill/SOURCE.md](../example_data/memory_distill/SOURCE.md) 中的来源链接与改动说明）。
- 本实现不调用 Claude/Anthropic 服务；LLM 调用通过可配置的 OpenAI 兼容 API（例如 DeepSeek `https://api.deepseek.com`）。
