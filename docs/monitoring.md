# dreaming 每晚监测（`status` / HTML 看板 / nightly 历史 / Orca 自动化）

本页说明如何查看每晚 dreaming 的运行情况：

1. `python3 run_dream.py status` 汇总命令（人读、`--json`、`--html`）；
2. 每次 `nightly` 自动追加的历史文件与自动重建的 HTML 看板；
3. Orca 自动化（每日摘要 + 失败提醒）可直接复制的 prompt 模板与创建命令。

所有时间统一为 **UTC** 并在输出中标注（如 `2026-12-19T01:00:00Z`）。本地 `crontab` 的
`0 1 * * *` 是**本地时间** 01:00，与 UTC 记录时间不同；看板/状态表里的时间都是 UTC。
`status`、`--json` 与 `--html` 看板生成均为**离线**操作：不需要 `DREAMING_API_KEY`、不联网、
不调用 LLM、不产生费用。

## 1. 数据在哪

| 数据 | 位置 | 说明 |
| --- | --- | --- |
| 每次运行记录 | `records/<UTC 时间戳>/report.json`、`report.md` | 每次真实 `run` / `nightly`（有候选）一个目录；`report.md` 为人读报告，`report.json` 为结构化数据（`dreaming.report/v1`，本页下文列关键字段）。 |
| nightly 窗口信息 | `records/<UTC 时间戳>/nightly.json` | 仅 `nightly` 有候选时写入（`dreaming.nightly/v1`）；目录中存在该文件即视为 `kind=nightly`，否则为手动 `kind=run`。 |
| nightly 状态 | `~/.cache/dreaming/nightly.json` | `dreaming.nightly_state/v1`：`last_run`、`last_status`（`ok\|nothing\|failed`）、`last_finished_at`、`last_attempt_at`、`last_exit_code`、`last_records_dir`。默认路径可用 `--nightly-state-file` / `DREAMING_NIGHTLY_STATE_FILE` 修改。 |
| nightly 历史 | `~/.cache/dreaming/nightly_history.jsonl` | 新增（`dreaming.nightly_history/v1`）：每次**非 dry-run** `nightly` 结束追加一行 JSON（`ok` / `nothing` / `failed` 都写），用于展示没有 records 目录的 `nothing` 与失败夜。只增不改、不自动清理（每晚一行，增长很小）。默认路径可用 `--nightly-history-file` / `DREAMING_NIGHTLY_HISTORY_FILE` 修改。 |
| nightly 日志 | `~/.cache/dreaming/nightly/<UTC 时间戳>.log` | 人读日志（不参与解析），可能含 transcript/记忆摘录，不自动清理。 |
| 记忆目录 | `memory_store/`（`--memory-dir`） | 只读统计：Markdown 文件数、`_index.md` 条目数、索引一致性。 |
| 记忆版本 | `memory_versions/`（`--versions-dir`） | 只读读取 `versions.jsonl` 得到版本总数与最新版本 id；`status` **不会**触发 prune、不会创建/改写锁文件。 |
| context 刷新状态 | `~/.cache/dreaming/context_refresh.json`（`DREAMING_CONTEXT_STATE_FILE`） | 由 `context --out FILE` 在每次成功/失败退出时原子写入（0600，schema `dreaming.context_refresh/v1`）；`status`/看板只读展示最近一次刷新状态。缺失/损坏不崩溃（见 `issues`）。 |
| HTML 看板 | `records/dashboard.html`（`--dashboard-html`） | 单文件自包含看板；每次非 dry-run `nightly` 结束自动重建，也可用 `status --html` 按需重建。 |

### `report.json` 关键字段（`status` 使用）

| 字段 | 含义 |
| --- | --- |
| `schema` / `run_id` | `dreaming.report/v1`；记录目录名。 |
| `status` | `success` / `failed` / `budget_exceeded`（`status` 把非 `success` 统一显示为 `failed`）。 |
| `exit_code` | 运行退出码（0 成功；1 运行失败；4 预算超限等）。 |
| `started_at`、`ended_at`、`duration_s` | UTC 起止时间与耗时（秒）。 |
| `records_dir` | 本次记录目录绝对路径。 |
| `transcripts` | 输入清单：`dir`、`count`、`total_bytes`、`files`、`skipped`。 |
| `reconciliation` | 引擎核对：`expected_inputs`、`analyzed_count`、`engine_failures`、`missing_inputs`、`warnings`、`fatal_mismatches` 等。 |
| `lead` | lead 汇总 JSON（`report`）、重试信息、错误等。 |
| `engine` | workflow 运行信息（`started_runs`、`error`、线程等）。 |
| `organizer` | `ok`、`index_entries`、`changes`、`reason`。 |
| `memory` | 记忆快照统计：`dir`、`files_before`、`files_after`、`memory_files`、`index_entries_actual`、`missing_from_index`、`dangling_index_entries`。 |
| `usage` | token 与估算费用：`total.prompt_tokens`、`total.completion_tokens`、`total.estimated_cost_usd`、`by_role`、`budget_usd` 等。 |
| `estimate` | 运行前预估：`cost_usd.total` 等。 |
| `versions` | 本次版本捕获：`captured`、`first_id`、`last_id`、`pruned_versions`、`pruned_blobs`。 |
| `warnings` / `problems` | 非致命警告 / 致命问题列表（字符串）。 |
| `config` | 生效配置（API key 已脱敏为 `<redacted>`）。 |

### `nightly.json`（`dreaming.nightly/v1`）

`started_at`、`since`、`since_source`（`cli\|state\|default_24h`）、`window_end`、候选
`candidates[]`、`skipped[]`、`export`（`--from` 模式下的来源/导出目录/会话/跳过）、
`result`（`run_ok\|over_budget\|run_failed\|nothing`）、`run_exit_code`、`state_file`。

### `nightly_history.jsonl`（`dreaming.nightly_history/v1`）

每行一个紧凑 JSON 对象：

```json
{"schema":"dreaming.nightly_history/v1","ts":"2026-12-19T01:00:00Z","finished_at":"2026-12-19T01:00:12Z","since":"2026-12-18T01:00:00Z","since_source":"state","status":"ok","exit_code":0,"records_dir":"/path/records/20261219T010000Z","candidates":3,"exported":null,"duration_s":12.3,"reason":null}
```

- `ts` 为 nightly 启动时间，`finished_at` 为结束时间，均为 UTC ISO；
- `status` 为 `ok` / `nothing` / `failed`；
- `candidates` 为候选 transcript（或导出会话）数，`exported` 仅在 `--from` 导出模式下为整数（否则 `null`）；
- `duration_s` 为耗时秒数，`reason` 为失败短摘要（成功/`nothing` 为 `null`，≤200 字符，已脱敏）；
- 文件权限 0600、父目录 0700；追加在文件锁内完成，只增不改；
- `--dry-run` 不写历史；历史写入失败只记日志与警告，**不改变 nightly 退出码**。

### `context_refresh.json`（`dreaming.context_refresh/v1`）

`context --out FILE` 在每次运行结束时无论成功或失败（`ContextError`、写入失败等）都会原子写入（0600）该状态文件；
纯 stdout 的 `context` 不写状态文件。字段：

```json
{
  "schema": "dreaming.context_refresh/v1",
  "updated_at": "2026-12-19T01:00:20Z",
  "status": "ok",
  "exit_code": 0,
  "output_path": "/Users/you/.claude/dreaming_memory_context.txt",
  "entries_shown": 5,
  "entries_total": 33,
  "context_max_entries": 5,
  "context_ranking": "enabled",
  "error": ""
}
```

- `status` 为 `ok` 或 `failed`；`error` 成功时为空串，失败时为原因摘要（不含 secret；状态文件写入失败本身
  只在 stderr 打警告，不改变 `context` 原退出码）。
- `entries_shown`/`entries_total` 是条目计数（成功时 `shown = min(max_entries, total)`；失败时为 0 / 可读到的总数）。
- 默认路径 `~/.cache/dreaming/context_refresh.json`，可用 `DREAMING_CONTEXT_STATE_FILE` 覆盖；wrapper 无需额外参数，
  `context --out` 会自动写入。
- `status` 读取时：文件缺失按“未记录”处理（不报错）；损坏/非对象/错误 schema/非法 status 跳过并在 `issues` 注明。

### 状态文件、日志与版本库

- `~/.cache/dreaming/nightly.json`：见上表；损坏的状态文件仍是 nightly 的配置错误（exit 2），
  但 `status` 读取时将其视为空并在 `issues` / 数据读取提示中说明，不会崩溃。
- `~/.cache/dreaming/nightly/<UTC>.log`：每晚一个人读日志（窗口、脱敏配置、stdout/stderr 摘要、退出码、记录目录）。
- `memory_versions/`：`versions.jsonl` 每行一条版本/快照记录（`id`、`ts`、`kind`、`action` 等）；
  `status` 只读统计合法记录总数与最后一条记录的 `id`，损坏行跳过并记入 `issues`。

## 2. `status` 汇总命令

```bash
python3 run_dream.py status [--last N] [--kind all|nightly|run] [--json] [--html]
```

| 参数 | 说明 |
| --- | --- |
| `--last N` | 显示/列出最近 N 条运行（默认 10，范围 1–1000；越界或非整数为用法错误 exit 2）。只影响 `runs` 列表与运行表，不影响 7/30 天汇总与 `alerts`。 |
| `--kind all\|nightly\|run` | 过滤运行列表/表：`nightly` 只保留有 `nightly.json` 的记录；`run` 只保留非 nightly 记录；默认 `all`。同样只影响 `runs` 列表与运行表。 |
| `--json` | stdout 只输出 `dreaming.status/v1` 合法 JSON（任何失败记录都只是数据，退出码仍为 0；用法错误 exit 2）。 |
| `--html` | 重新生成 HTML 看板到 `dashboard_html` 并打印路径（人读模式打印 `Dashboard HTML written: <path>`；与 `--json` 同用时 stdout 仍为纯 JSON，路径在 `dashboard_html` 字段）。看板生成失败只打印警告到 stderr，退出码保持 0。 |

复用的配置项（均可用 CLI 参数 / 环境变量 / `.env` 指定）：

- `--records-dir` / `DREAMING_RECORDS_DIR`（默认 `records/`）
- `--memory-dir` / `DREAMING_MEMORY_DIR`（默认 `memory_store/`）
- `--versions-dir` / `DREAMING_VERSIONS_DIR`（默认 `memory_versions/`）
- `--nightly-state-file` / `DREAMING_NIGHTLY_STATE_FILE`（默认 `~/.cache/dreaming/nightly.json`）
- `--nightly-log-dir` / `DREAMING_NIGHTLY_LOG_DIR`（默认 `~/.cache/dreaming/nightly`）
- `--nightly-history-file` / `DREAMING_NIGHTLY_HISTORY_FILE`（默认 `~/.cache/dreaming/nightly_history.jsonl`）
- `--dashboard-html` / `DREAMING_DASHBOARD_HTML`（默认 `records/dashboard.html`，相对路径按项目根解析）
- context 刷新状态文件通过 `DREAMING_CONTEXT_STATE_FILE`（env/`.env`，默认 `~/.cache/dreaming/context_refresh.json`）指定，`status` 无专用 CLI 参数。

### 数据合并与容错

- 运行列表来自 `records_dir` 下所有含 `report.json` 的子目录（按时间倒序；有 `nightly.json` 为
  `kind=nightly`，否则为 `kind=run`），以及 nightly 历史中的 `nothing` / `failed` 行。
- **去重**：同一次 nightly 以 records 为准；历史行若 `records_dir` 指向已读取的记录目录，或启动时间
  `ts` 与某个 nightly 记录相同，则跳过，不重复计数。历史中的 `ok` 行不补充（成功运行以 records 为准）。
- **容错**（全部 exit 0、不崩溃）：
  - 缺 state / records / versions / history 文件或目录 → 当作空数据；
  - 损坏的 `report.json`（非法 JSON、非对象、缺少 `status`/`exit_code`）→ 跳过该行，并在 `issues`
    与输出的「Data issues / 数据读取提示」里注明；
  - 损坏的 `nightly.json`、坏 history 行、坏 `versions.jsonl` 行、损坏或错误 schema 的 state 文件 →
    跳过/忽略该部分并记入 `issues`；`--json` 同样稳定输出合法 JSON。
  - 缺失的字段按 0 / `null` 处理，不误报为失败。

### 人读输出（stdout）

1. **状态头**：生成时间（UTC）；nightly state（`last_status`、`last_run`、`last_finished_at`、
   `last_attempt_at`、`last_exit_code`、`last_records_dir`）；记忆概览（`memory_dir`、文件数、
   `_index.md` 条目数、索引一致性）；版本总数/最新版本 id；最近 context 刷新（`Context refresh: status=... updated_at=... exit_code=... entries=shown/total output=...` 或 `not recorded`）；最近 7 天、最近 30 天与全量的汇总
   （run 次数、成功/失败/nothing 次数、处理数、失败数、总 tokens、总预估/实际费用、最近成功时间）。
2. **运行表**（最近 N 条，按时间倒序，UTC 标注）：时间、kind、status、exit code、窗口 since、
   候选/预期/处理/失败数（`Cand/Exp/Proc/Fail`）、耗时、tokens、预估费用、实际费用、记忆变化
   （files before→after、index entries before→after）、versions 捕获数、warnings/problems 数、
   records 目录。
3. **异常区**：最新 nightly 失败提示、最近 context 刷新失败提示（`latest_context_failed`）、上次失败
   （时间/退出码/原因摘要/记录目录）、最近 7 天失败列表、
   最近 7 天 warnings 或 problems 非零的 run 列表、数据读取问题（`issues`）。
4. **路径**：最新存在的 `report.md` 与看板 HTML 路径（存在时）。

### `--json` schema（`dreaming.status/v1`）

stdout 只输出一个 JSON 对象：

```json
{
  "schema": "dreaming.status/v1",
  "generated_at": "2026-12-19T08:30:00Z",
  "nightly_state": {
    "last_run": "2026-12-19T01:00:00Z",
    "last_status": "ok",
    "last_finished_at": "2026-12-19T01:00:12Z",
    "last_attempt_at": "2026-12-19T01:00:00Z",
    "last_exit_code": 0,
    "last_records_dir": "/path/records/20261219T010000Z"
  },
  "context_refresh": {
    "recorded": true,
    "path": "/Users/you/.cache/dreaming/context_refresh.json",
    "status": "ok",
    "updated_at": "2026-12-19T01:00:20Z",
    "exit_code": 0,
    "output_path": "/Users/you/.claude/dreaming_memory_context.txt",
    "entries_shown": 5,
    "entries_total": 33,
    "context_max_entries": 5,
    "context_ranking": "enabled",
    "error": null
  },
  "memory": {"dir": "/path/memory_store", "files": 17, "index_entries": 17, "index_consistent": true},
  "versions": {"total": 162, "latest_id": "v-20261219T010001000000Z-0001"},
  "summary": {
    "runs_total": 12, "ok": 8, "failed": 1, "nothing": 3,
    "processed_total": 24, "failures_total": 1,
    "tokens_total": 123456, "cost_estimate_usd": 0.12, "cost_actual_usd": 0.09,
    "last_success_at": "2026-12-19T01:00:00Z",
    "last_7d": {"runs_total": 7, "ok": 5, "failed": 0, "nothing": 2, "processed_total": 14, "failures_total": 0, "tokens_total": 70000, "cost_estimate_usd": 0.07, "cost_actual_usd": 0.05, "last_success_at": "2026-12-19T01:00:00Z"},
    "last_30d": {"runs_total": 12, "ok": 8, "failed": 1, "nothing": 3, "processed_total": 24, "failures_total": 1, "tokens_total": 123456, "cost_estimate_usd": 0.12, "cost_actual_usd": 0.09, "last_success_at": "2026-12-19T01:00:00Z"}
  },
  "runs": [{
    "ts": "2026-12-19T01:00:00Z", "kind": "nightly", "status": "success", "exit_code": 0,
    "records_dir": "/path/records/20261219T010000Z",
    "started_at": "2026-12-19T01:00:00Z", "ended_at": "2026-12-19T01:00:12Z", "duration_s": 12.3,
    "window_since": "2026-12-18T01:00:00Z", "since_source": "state",
    "candidates": 3, "expected_inputs": 3, "processed": 3, "failures": 0,
    "tokens_total": 12345, "cost_estimate_usd": 0.03, "cost_actual_usd": 0.02,
    "memory_files_before": 16, "memory_files_after": 17,
    "index_entries_before": 16, "index_entries_after": 17,
    "versions_captured": 2, "warnings_count": 0, "problems_count": 0,
    "failure_summary": null,
    "warnings": [], "problems": [], "source": "records"
  }],
  "alerts": {
    "latest_status": "ok",
    "latest_failed": false,
    "latest_context_failed": false,
    "recent_failures": [],
    "recent_warnings_or_problems": [],
    "has_issue": false
  },
  "issues": []
}
```

字段说明：

| 字段 | 说明 |
| --- | --- |
| `schema` | 固定 `dreaming.status/v1`。 |
| `generated_at` | 生成时间（UTC ISO）。 |
| `nightly_state` | 读取 nightly 状态文件；缺失/损坏时为全 `null`（损坏时在 `issues` 说明）。 |
| `context_refresh` | 只读读取 `context_state_file`（默认 `~/.cache/dreaming/context_refresh.json`）：`recorded`（文件存在且合法）、`path`、`status`（`ok\|failed\|null`）、`updated_at`、`exit_code`、`output_path`、`entries_shown`、`entries_total`、`context_max_entries`、`context_ranking`、`error`。缺失时 `recorded=false` 其余为 `null`（不报错）；损坏/错误 schema/非法 status 跳过并记入 `issues`。 |
| `memory` | 记忆目录只读概览：`dir`、Markdown 文件数 `files`、`_index.md` 条目数 `index_entries`、`index_consistent`（`_index.md` 存在、无缺失/悬空条目且记忆文件数 == 条目数时为 `true`）。 |
| `versions` | 版本库只读概览：合法版本记录总数 `total`、最后一条记录的 `id`（`latest_id`，无则 `null`）。 |
| `summary` | 全量合并运行（去重后）的汇总：`runs_total`、`ok`（status=success）、`failed`、`nothing`、`processed_total`、`failures_total`、`tokens_total`（prompt + completion tokens）、`cost_estimate_usd`（`estimate.cost_usd.total` 之和）、`cost_actual_usd`（`usage.total.estimated_cost_usd` 之和）、`last_success_at`；`last_7d` / `last_30d` 为按 `generated_at` 往前 7 / 30 天（UTC）的同结构汇总。 |
| `runs[]` | 最近运行（按时间倒序，受 `--kind`/`--last` 过滤）。字段与 `report.json` 对齐：`ts`、`kind`、`status`（`success\|failed\|nothing`）、`exit_code`、`records_dir`、`started_at`、`ended_at`、`duration_s`、`window_since`、`since_source`（`cli\|state\|default_24h\|null`）、`candidates`、`expected_inputs`、`processed`、`failures`、`tokens_total`、`cost_estimate_usd`、`cost_actual_usd`、`memory_files_before/after`、`index_entries_before/after`、`versions_captured`、`warnings_count`、`problems_count`、`failure_summary`（失败短摘要，≤200 字符，不泄漏 key，成功/`nothing` 为 `null`）。附加字段：`warnings` / `problems`（最多 20 条，每条截断 ≤500 字符，已脱敏）、`source`（`records\|history`）。历史补充行（`nothing`/失败夜无 records）除 `ts/status/exit_code/window_since/since_source/candidates/duration_s/failure_summary/records_dir` 外数值字段为 0 / `null`。 |
| `alerts.latest_status` | 最新一次 nightly 的状态：`ok` / `nothing` / `failed` / `unknown`（来自最新 nightly 运行行；无运行行时回退到状态文件的 `last_status`）。 |
| `alerts.latest_failed` | `latest_status == "failed"`。 |
| `alerts.latest_context_failed` | 最近一次 context 刷新状态为 `failed` 时为 `true`；状态文件缺失、`ok` 或损坏（未记录）时为 `false`（不误报）。 |
| `alerts.recent_failures` | 最近 **7 天（UTC，与 `--last` 无关）** 内 `status=failed` 的运行（含手动 run）：`ts`、`exit_code`、`records_dir`、`reason`（≤200 字符短摘要，来自 problems/engine failures/exit code，已脱敏）。 |
| `alerts.recent_warnings_or_problems` | 最近 7 天（UTC）内 `warnings_count > 0` 或 `problems_count > 0` 的运行：`ts`、`warnings_count`、`problems_count`、`records_dir`。 |
| `alerts.has_issue` | `latest_failed`、`latest_context_failed`、`recent_failures` 或 `recent_warnings_or_problems` 任一为真/非空。 |
| `issues`（附加） | 数据读取问题列表（损坏的 report.json / nightly.json / history 行 / versions 行 / state 文件等），字符串数组。 |
| `dashboard_html` 等（仅 `--html --json`） | `dashboard_html` 为看板路径；`dashboard_html_written` 为是否写成功；失败时附加 `dashboard_error`。 |

**退出码**：`status` 始终返回 **0**（无论有无运行记录、是否存在失败；失败信息在数据与 `alerts`
里），只有用法/配置错误（如 `--last` 越界、非法配置值）返回 **2**。

## 3. 看板打开方式

- 默认路径：`records/dashboard.html`（相对路径按项目根解析；可用 `--dashboard-html` /
  `DREAMING_DASHBOARD_HTML` 修改）。
- 打开方式：用任意浏览器打开该本地文件（例如 `open records/dashboard.html` 或
  `xdg-open records/dashboard.html`，也可在浏览器地址栏输入 `file://` 本地路径）。看板是静态
  单文件，不需要本地服务器。
- 刷新时机：每次**非 dry-run** `nightly` 结束（state/历史更新后）自动重建，包括 `nothing` 与
  失败夜（因此最新状态总会反映出来）；`nightly --dry-run` 不写；运行
  `python3 run_dream.py status --html` 可随时按需重建同一看板。
- 权限与原子写：先写同目录临时文件再 `rename`，最终文件权限 0600，父目录不存在时自动创建。
  看板生成失败只记录日志/警告（stderr），不改变 `nightly` 退出码。
- 内容：
  1. 头部：生成时间、最新 nightly 状态（时间/status/exit code/records 目录）、记忆与版本概览、
     最近 context 刷新（状态徽标、更新时间、退出码、显示/总条目数、输出路径、错误；缺失显示「未记录」）；
  2. 汇总卡：最近 7 天 / 30 天（运行次数、成功/失败/nothing、处理 transcript 总数、失败总数、
     总 tokens、总预估费用、总实际费用、最近成功时间）；
  3. 内联 SVG 图表：最近 30 天每日 tokens、每日费用（预估 vs 实际）、每日处理 vs 失败数
     （无数据时显示空状态）；
  4. 运行表：最近 30 天或最近 50 条取较小者，含来自历史的 `nothing`/失败行；`failed`、`exit ≠ 0`
     或 `problems > 0` 的行高亮；每行可展开查看 warnings/problems 与失败原因（摘要截断 ≤500 字符）；
  5. 无数据时显示引导文案（「还没有运行记录」及运行提示）。
- **安全**：单文件自包含，**没有任何外部请求或资源**（无 CDN、无远程字体/脚本/图片、无
  `fetch`/XHR；内联 CSS/JS/SVG 全部由标准库生成）。页面带 CSP：
  `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:">`。
  所有来自记录/transcript 的字符串（路径、文件名、warnings、problems、失败原因、organizer
  changes 等）在写入 HTML 前均由服务端用严格 HTML 转义（`& < > " '`→实体）处理；内联 JS 只做
  展开/收起，不含任何不可信文本，也不把数据拼进 `innerHTML`。不显示 API key（报告/摘要沿用现有
  脱敏）。每行明细每条截断 ≤500 字符、最多 20 条，仅展示最近 50 行，控制文件体积。

## 4. Orca 自动化模板

`status --json` 的 `alerts` 是自动化判断依据。以下两个 Orca 自动化建议由 **owner / 产品经理**在
Orca 侧创建（**自动化本体的创建不在研发代码交付范围内**；名字、时间与目标 bot 可由 owner 调整）：

- **每日摘要**：默认每天 **08:30（本地时间）**，`--trigger daily --time 08:30`；
- **失败提醒**：默认每天 **01:30（本地时间，nightly 01:00 之后）**，`--trigger daily --time 01:30`。

两个自动化都是**只读**的：只运行 `status --json` 与读取输出，不修改任何文件、不运行 `nightly`、
不调用 LLM 命令。`--runs-in chat` 表示在 bot 的 Home Chat 中继续该会话，结果发到该聊天。

> 时间提示：crontab 的 nightly 与 Orca 自动化时间按**本地时间**设定，而 `status --json` 里的
> `ts` / `generated_at` 与看板时间都是 **UTC**；跨时区时请按本地时间换算。

### 4.1 每日摘要（默认 08:30）

可直接复制的示例命令（`--prompt` 为单行模板，把 `<bot名>` 换成实际 bot 名称；换行可用 `\n`
或在 Orca 编辑器中粘贴多行模板）：

```bash
orca automations create --bot <bot名> --name 'dreaming 每晚摘要' --trigger daily --time 08:30 --prompt '你在只读模式下工作：不要修改任何文件，不要运行 nightly 或其它会写文件的命令。运行：cd ~/orca/projects/dreaming && python3 run_dream.py status --json --last 7。根据输出里最新的一条 kind=="nightly" 的 runs 记录（没有则看 nightly_state / alerts.latest_status）以及 alerts、summary.last_7d，向 owner 发一段简短中文摘要：1) 仅当 alerts.latest_failed 为 true，或最新一条 kind=="nightly" 的 runs 记录 status 为 "failed" 或 exit_code != 0 时，才走失败分支：标题醒目写「⚠️ dreaming 昨晚失败」，列出退出码、原因摘要（latest_nightly.failure_summary 或 alerts.recent_failures[].reason）、记录目录（records_dir），并说明窗口未推进、下一晚会自动重试同一窗口。2) 否则走正常分支：说明昨晚状态（ok/nothing）、处理数/失败数、耗时、tokens、预估费用 vs 实际费用、记忆 files/index 变化、versions 捕获数。3) 若 alerts.recent_failures 非空但最近一次 nightly 本身成功（没有走失败分支）：只在摘要末尾附注「最近 7 天另有 N 次失败记录」，列出时间（ts）、退出码（exit_code）、原因摘要（reason）、记录目录（records_dir），不要写成「昨晚失败」。4) 若最近 7 天有 warnings 或 problems（alerts.recent_warnings_or_problems 非空，或最新运行 warnings_count/problems_count > 0），再提一句。只读，不要修改任何文件。' --runs-in chat --json
```

完整中文 prompt 模板（可直接粘贴到 Orca 自动化的 prompt 编辑框）：

```text
你在只读模式下工作：不要修改任何文件，不要运行 nightly 或其他会写文件的命令。

1. 运行：cd ~/orca/projects/dreaming && python3 run_dream.py status --json --last 7
2. 解析 JSON 输出（schema dreaming.status/v1）：
   - latest_nightly = runs 中最新一条 kind=="nightly" 的记录（runs 按时间倒序，取第一个 kind=="nightly"；没有则看 nightly_state / alerts.latest_status）；
   - 同时取 alerts、summary.last_7d、nightly_state；注意 alerts.recent_failures 是最近 7 天窗口，不代表最新一次 nightly 失败。
3. 向 owner 发一段简短中文摘要（不要贴原始 JSON）：
   - 失败分支（仅当 alerts.latest_failed 为 true，或 latest_nightly 存在且其 status == "failed" 或 exit_code != 0）：
     标题醒目写「⚠️ dreaming 昨晚失败」，列出退出码、原因摘要（latest_nightly.failure_summary 或 alerts.recent_failures[].reason）、记录目录（latest_nightly.records_dir 或 alerts.recent_failures[].records_dir），并说明窗口未推进、下一晚会自动重试同一窗口。
   - 正常分支（不满足失败分支条件；最近一次 nightly 为 ok/nothing，或没有 nightly 记录）：
     说明昨晚状态（ok 或 nothing）、处理/失败数（processed/failures）、耗时（duration_s）、tokens（tokens_total）、预估费用 vs 实际费用（cost_estimate_usd / cost_actual_usd）、记忆 files/index 变化（memory_files_before→after、index_entries_before→after）、versions 捕获数（versions_captured）。
   - 若 alerts.recent_failures 非空且没有走失败分支（最近一次 nightly 本身成功）：
     只在摘要末尾附注「最近 7 天另有 N 次失败记录」，列出每条的时间（ts）、exit_code、原因摘要（reason）、记录目录（records_dir）；不要写成「昨晚失败」。
   - 若最近有 warnings/problems（alerts.recent_warnings_or_problems 非空，或最新运行 warnings_count/problems_count > 0），在摘要末尾提一句。
4. 只读：不要修改任何文件，不要运行除 status 以外的 dreaming 命令。
```

说明：`alerts.recent_failures` 是最近 7 天（UTC）窗口，可能仍包含已经重试成功的失败尝试；是否「昨晚失败」只看 `alerts.latest_failed` 或最新一条 `kind=="nightly"` 的 `runs` 记录。最近一次 nightly 成功但 7 天内有失败时，只在正常摘要末尾附注，不写成「昨晚失败」。

（若自动化平台会按新会话启动 bot，可在 prompt 开头加一行“不要回复本说明以外的确认消息”。）

### 4.2 失败提醒（默认 01:30，仅失败时发送，否则静默）

可直接复制的示例命令：

```bash
orca automations create --bot <bot名> --name 'dreaming 失败提醒' --trigger daily --time 01:30 --prompt '你在只读模式下工作：不要修改任何文件，不要运行 nightly 或其它会写文件的命令。运行：cd ~/orca/projects/dreaming && python3 run_dream.py status --json --last 3。仅当 alerts.latest_failed 为 true 或最新一条 kind=nightly 的记录 status 为 failed（或 alerts.recent_failures 包含最新一次 nightly 失败）时，发一条简短中文失败提醒：标题「⚠️ dreaming 昨晚失败」，列出退出码（exit_code）、原因摘要（failure_summary 或 alerts.recent_failures[].reason，≤200 字符）、记录目录（records_dir），并说明窗口未推进、下一晚自动重试同一窗口。否则（最新 nightly 为 ok 或 nothing，或没有任何 nightly 记录）不要发送任何内容，只回复 NO_REPLY（不要添加其它文字）。只读，不要修改任何文件。' --runs-in chat --json
```

完整中文 prompt 模板：

```text
你在只读模式下工作：不要修改任何文件，不要运行 nightly 或其他会写文件的命令。

1. 运行：cd ~/orca/projects/dreaming && python3 run_dream.py status --json --last 3
2. 解析 JSON 输出（schema dreaming.status/v1）：
   - 检查 alerts.latest_failed；
   - 检查最新一条 kind=nightly 的 runs 记录（runs 中第一个 kind=="nightly"）的 status 与 exit_code；
   - 参考 alerts.recent_failures。
3. 仅当 alerts.latest_failed 为 true，或最新一次 nightly 运行失败（status == "failed" / exit_code != 0）时，向 owner 发一条简短中文失败提醒：
   - 标题：⚠️ dreaming 昨晚失败
   - 退出码、原因摘要（failure_summary 或 alerts.recent_failures[].reason，≤200 字符）、记录目录（records_dir）
   - 说明窗口未推进，下一晚会自动重试同一窗口
4. 否则（最新 nightly 为 ok 或 nothing，或没有任何 nightly 记录）：不要发送任何内容，只回复 NO_REPLY（整条回复只有 NO_REPLY，不要添加解释或其它文字）。
5. 只读：不要修改任何文件，不要运行除 status 以外的 dreaming 命令。
```

说明：

- `--runs-in chat` 让自动化在 bot 的 Home Chat 继续，结果发送到该聊天；`--json` 让
  `orca automations create` 输出机器可读结果。具体字段以 `orca automations --help` 为准；示例中
  `<bot名>`、名称与时间均可由 owner 修改。
- 若 `nightly` 在创建 records 之前就失败（如配置/预算/输入错误、导出失败），数据来自
  `nightly_history.jsonl` + 状态文件：`status` 仍会把它列为 `kind=nightly` 的失败行并使
  `alerts.latest_failed=true`。
- 失败提醒只依赖 `status --json` 的稳定字段；自动化不得修改任何 dreaming 数据。
- 可选：模板/自动化也可检查 `alerts.latest_context_failed` 与 `context_refresh`（`status`、`updated_at`、
  `output_path`、`entries_shown`/`entries_total`、`error`），在 context 刷新失败时给出提示；`latest_context_failed`
  只在最近一次 `context --out` 以失败退出并写入状态文件时为 `true`（缺失或损坏的状态文件不会误报）。
