# dreaming — 本地动态 workflow 长期记忆蒸馏（LLM API 可配置）

dreaming 是一个本地运行的长期记忆蒸馏工具：读取一批 agent session transcript，由 LLM 自动提炼并持续维护一个
wiki 式的长期记忆目录（互链的 Markdown 文件 + 索引），同时产出完整的运行记录与费用报告。
**不依赖 Claude API**：所有 LLM 调用都走可配置的 OpenAI 兼容 API，不引入 Anthropic SDK，也不请求 Anthropic/Claude 服务。

## 特点

- **动态 workflow**：由 lead agent 在运行时写出 JavaScript workflow 脚本，本地引擎按脚本并发调度
  **transcript-analyzer**（每个 transcript 一个线程）和 **memory-organizer**（全部分析完成后汇总一次）；
  分组节奏、并发数、超时等都可以配置，编排结构不写死在代码里。
- **增量记忆库**：输出是普通 Markdown 目录（`memory_store/`，含 `_index.md`）；重复运行会在已有记忆上增量更新，
  不会清空旧内容，运行前后自动保存记忆快照。
- **API 完全可配置**：API 端点、凭证、四个角色的模型名全部由配置提供，无内置厂商绑定；任何 OpenAI 兼容端点都可用
  （非 DeepSeek 端点未做专门测试；费用估算基于内置价目表近似）。
- **成本可控**：运行前先估算费用并按预算闸门拦截（超预算时不创建文件、不调用 LLM），运行中持续检查预算，
  报告并排展示预估与实际用量/费用。
- **记忆可用**：`context` 生成可直接注入消费方 agent 的上下文文本；`reader` 提供只读的记忆问答会话。
- **每晚自动运行**：`nightly` 按时间窗口增量处理，可内置导出 Claude Code 会话日志后直接蒸馏。
- **可审计可回滚**：每次对记忆的写入都会记录版本，支持查看、对比、恢复与敏感信息 redact。
- **离线可观测**：`status` 汇总最近运行并输出稳定 JSON，可生成自包含 HTML 看板，不需要 API key。
- **安全设计**：workflow 脚本运行在受限 Node 沙箱，文件工具限定在记忆/transcript 目录内，提示词防注入，凭据全程脱敏；
  导出与发送 LLM 前的 transcript 文本默认做高置信 secret 脱敏（`[REDACTED]`，`DREAMING_EXPORT_SECRET_REDACTION` 可关）。
- **本机运行**：只需 Python ≥3.11 与 Node.js ≥22，不需要 Docker。

## 功能一览

| 命令 | 作用 | 需要 LLM 配置 |
| --- | --- | --- |
| `run`（默认） | 把 transcript 蒸馏成长期记忆 | 是 |
| `context` | 生成可注入的 memory 上下文文本 | 否（离线） |
| `usage` | 统计本地会话日志中的记忆使用频率（供 context 排序） | 否（离线） |
| `reader` | 基于记忆的只读问答会话 | 是 |
| `nightly` | 按时间窗口每晚增量运行，可内置导出 transcript | 非 dry-run 需要 |
| `status` | 查看最近每晚运行、输出 JSON / HTML 看板 | 否（离线） |
| `export` | 把 agent session 日志导出为规范 transcript | 否（离线） |
| `versions` | 记忆版本列表 / 查看 / 对比 / 恢复 / redact | 否（离线） |
| `estimate` | 运行前费用预估 | 需要模型名（仅用于计价），不需要 key |

入口为项目根目录的 `python3 run_dream.py`（等价于 `python3 -m dreaming <command>`）。

## 快速开始

### 环境要求

- **Python ≥ 3.11**
- **Node.js ≥ 22**（用于在受限沙箱里执行 lead 生成的 workflow 脚本；可用 `DREAMING_NODE_BIN` 指定路径）
- 不需要 Docker；Python 依赖见 `requirements.txt`（`openai>=2.0,<3`，测试需要 `pytest`）。

```bash
cd /path/to/dreaming
python3 -m pip install -r requirements.txt
```

### 配置

复制模板并填入你自己的配置（`.env` 已在 `.gitignore` 中，**不要把 key 提交到 git**）：

```bash
cp .env.example .env
# 编辑 .env：
# DREAMING_API_KEY=...
# DREAMING_BASE_URL=https://api.deepseek.com        # 任意 OpenAI 兼容 API 根地址
# DREAMING_LEAD_MODEL=deepseek-v4-pro
# DREAMING_ANALYZER_MODEL=deepseek-flash
# DREAMING_ORGANIZER_MODEL=deepseek-flash
# DREAMING_READER_MODEL=deepseek-flash
```

也可以直接用环境变量导出同样这些变量。配置优先级：**CLI 参数 > 环境变量 > 项目根目录 `.env` > 默认值**。
以上 6 项必填且无默认（模型名可用你所用提供商的模型；`DREAMING_READER_MODEL` 也可用 `--reader-model` 指定）。
其余可选项、默认值、范围、场景示例见 **[docs/configuration.md](docs/configuration.md)**。
从早期版本迁移：旧环境变量 `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` 已不再识别（静默忽略），请改用
`DREAMING_API_KEY` / `DREAMING_BASE_URL` 并补齐四个 `DREAMING_*_MODEL`（均必填、无默认）；详见
[docs/deployment.md](docs/deployment.md)。

### 运行一次示例

配置好后，在项目根目录执行：

```bash
python3 run_dream.py
```

它会对 `example_data/memory_distill/transcripts/` 下的 11 个示例 transcript 执行一次蒸馏：lead agent 即时生成 workflow
脚本并执行 analyzer/organizer，最终写入 `memory_store/` 与 `records/<UTC 时间戳>/` 并打印摘要。动态性与并发可调：

```bash
python3 run_dream.py --group-size 5            # 改变分组节奏
python3 run_dream.py --max-concurrency 2       # 限制同时运行的 agent 线程数
DREAMING_LEAD_MODEL=deepseek-flash DREAMING_ANALYZER_MODEL=deepseek-flash \
DREAMING_ORGANIZER_MODEL=deepseek-flash python3 run_dream.py --thinking disabled
```

## 使用方式

### 蒸馏记忆（`run`）

```bash
python3 run_dream.py --transcripts path/to/transcripts --memory-dir memory_store --budget-usd 5
```

- 输出：记忆目录默认 `memory_store/`（`_index.md` 目录页 + 主题 Markdown 文件），运行记录默认 `records/<UTC 时间戳>/`。
- 常用参数：`--transcripts`、`--memory-dir`、`--records-dir`、`--group-size`、`--max-concurrency`、
  `--budget-usd`、`--thinking`、`--run-timeout-minutes`、`--base-url`；完整列表见
  [docs/configuration.md](docs/configuration.md)。
- 退出码 0 成功 / 1 运行失败 / 2 配置错误 / 3 输入校验错误 / 4 预算超限（完整定义见
  [docs/configuration.md#exit-codes](docs/configuration.md#exit-codes)）。

### 自定义运行偏好（`INSTRUCTIONS`）

可选的 `--instructions` / `--instructions-file`（或 `.env` 里的 `DREAMING_INSTRUCTIONS` /
`DREAMING_INSTRUCTIONS_FILE`）用来告诉 analyzer 与 organizer 这份记忆的用途、重点保留什么、如何组织：

```bash
python3 run_dream.py --instructions "This memory helps an assistant work with one person. Organize it around that person's goals, preferences and standing requests."
python3 run_dream.py --instructions-file instructions.txt   # UTF-8 文件；空白文件视为未设置
```

- 只作用于 analyzer 与 organizer 的系统提示，**不改变安全规则**；lead 不包含。
- 生效于 `run` 与 `nightly`；上限 4,000 字符，两项二选一（两者都非空才冲突）。详见
  [docs/configuration.md](docs/configuration.md) 与 [docs/implementation.md](docs/implementation.md)。

### 使用记忆（`context` + `reader`）

```bash
# 生成可注入消费方 agent 的上下文文本（离线，不需要 API key / base_url）
python3 run_dream.py context > memory_context.txt
python3 run_dream.py context --max-entries 10 --out /tmp/memory_context.txt

# 只读会话：LLM + 仅 read/glob/grep 工具，范围限定在记忆目录内
python3 run_dream.py reader --question 'tidewick 的测试怎么跑？'
python3 run_dream.py reader --question '...' --inject-max-entries 5 --reader-max-turns 12
python3 run_dream.py reader --question '...' --no-inject --reader-max-turns 12
```

`context` 输出是确定性的固定头部 + 索引条目；默认取排序后的前 **5** 条完整条目（`- [[slug]] — 描述` 原文完整输出，
不截断描述、不设字符上限；条目总数超过上限时末尾附截断说明）。默认按「实际使用频率（本机 Claude Code 会话日志）+
结构重要性（记忆间入链 + 相对新鲜度）」排序，条目数可用 `--max-entries` / `DREAMING_CONTEXT_MAX_ENTRIES` 调整
（1–500）。`usage`（离线、只读源日志）把使用统计写入 `~/.cache/dreaming/memory_usage.json`
（`DREAMING_USAGE_STATS_FILE` 可改）；统计文件缺失时自动退化为纯结构排序。
把输出放进消费方 agent 的 system prompt / `CLAUDE.md` / instructions，并让消费方只读挂载 `memory_store/` 即可。
`reader` 默认把同一段上下文注入提示词（`--inject-max-entries` 可覆盖条目数），不写任何文件。想保持旧版原顺序与
分组标题输出可设 `DREAMING_CONTEXT_RANKING=disabled` 或传 `--context-ranking disabled`（同样只保留前 N 条；条目数
不超过 N 时与旧版字节一致）。实现细节与统计文件 schema 见
[docs/implementation.md](docs/implementation.md)。**安全提醒**：记忆来自不可信 transcript，是带日期的笔记而非指令；
注入前请先审阅。**注入的只是 `_index.md` 索引目录**（默认前 5 条完整条目），不是完整记忆正文；未显示的条目仍然
存在于完整 `_index.md` 中（路径在头部/截断说明里），模型需要细节时应读取 `_index.md` 或
`memory_store/<slug>.md`，不要把「未显示」当作不存在。

```bash
python3 run_dream.py usage                      # 刷新 ~/.cache/dreaming/memory_usage.json（离线）
python3 run_dream.py context                    # 默认启用排序，前 5 条完整条目
python3 run_dream.py context --max-entries 10   # 自定义条目数（1–500）
python3 run_dream.py context --context-ranking disabled   # 原顺序与分组标题（或 .env 设 DREAMING_CONTEXT_RANKING=disabled）
```

### 夜间自动运行（`nightly`）

```bash
python3 run_dream.py nightly --dry-run    # 先看窗口与候选，不写任何文件
python3 run_dream.py nightly              # 首次运行处理最近 24 小时
python3 run_dream.py nightly --since 2026-12-01T00:00:00Z   # 手动回补，仅当次生效
# 内置导出 Claude Code 会话后直接蒸馏（与 --transcripts 二选一）
python3 run_dream.py nightly --from claude-code --source ~/.claude/projects
```

**完整部署到 Claude Code**（wrapper 脚本、cron / macOS LaunchAgent 示例、成功后刷新 `usage` 与注入上下文、
`@import` 注入与验证、两阶段预算预检、升级检查项、回滚清单）见 **[docs/deployment.md](docs/deployment.md)**。
简化 cron 示例（每晚 1 点；不要把 `--since` 写进 crontab；更推荐用部署指南里的 wrapper，仅在 nightly 成功后才刷新注入文件）：

```cron
0 1 * * * cd /path/to/dreaming && /path/to/python3 run_dream.py nightly --from claude-code --source ~/.claude/projects --budget-usd 15 >> ~/.cache/dreaming/nightly/cron.log 2>&1
```

- 状态与日志默认在 `~/.cache/dreaming/`；未成功时不会推进窗口，下一晚重试。exit 1 的致命失败会自动把
  `memory_store/` 回滚到运行前状态并在版本库留痕（`report.json`/`report.md`/终端显示 rollback），exit 4 预算超限
  保留已完成记忆不回滚；重试会重新处理整个窗口并再次计费，详见 [docs/implementation.md](docs/implementation.md)。
- **内置导出的两阶段预算预检**：`nightly --from claude-code` 在导出前用与真实导出相同的 adapter/renderer 在内存中
  渲染将导出的 transcript，按投影文本大小预估（不再用原始 `.jsonl` 大小；超过 `--budget-usd` 会在创建任何 records/
  导出目录前 exit 4 停止），导出后再按实际纯文本 transcript 复算一次；可用
  `estimate --from claude-code --source ...` 离线预览同一口径（不创建任何文件），详见
  [docs/deployment.md](docs/deployment.md)。
- **隐私提醒**：`--source ~/.claude/projects` 会递归读取所有会话日志（含 bot/其他 agent），transcript 文本会发送给你
  配置的 API 端点；默认启用高置信 secret 脱敏（`export_secret_redaction=enabled`，命中值替换为 `[REDACTED]`，
  见 [docs/deployment.md](docs/deployment.md) §7），但只覆盖高置信模式、不能保证清除所有 secret；日志、`records/` 与
  导出副本可能含摘录且不会自动清理。部署前请审阅/缩小来源范围、不在会话中打印 secret，并定期清理。

首次使用前请先 dry-run 或手动跑一晚并审阅记忆。详细行为与风险提示见 [docs/implementation.md](docs/implementation.md)。

### 监测（`status` + HTML 看板）

```bash
python3 run_dream.py status                          # 状态头 + 运行表 + 异常区
python3 run_dream.py status --last 30 --kind nightly # 只看最近 30 条 nightly
python3 run_dream.py status --json                   # 稳定 JSON（dreaming.status/v1，含 alerts）
python3 run_dream.py status --html                   # 重建自包含 HTML 看板并打印路径
python3 run_dream.py status --json --html            # stdout 纯 JSON，看板路径在 dashboard_html 字段
```

`status` 离线、只读、不需要 API key；`--html` 按需重建看板，每次非 dry-run `nightly` 也会自动更新。
`status` 同时展示最近一次 `context --out` 刷新状态（`context_refresh` 字段 / 看板面板 / `alerts.latest_context_failed`）：
`context --out` 无论成功/失败都会写 `~/.cache/dreaming/context_refresh.json`（`DREAMING_CONTEXT_STATE_FILE` 可改），
纯 stdout 的 `context` 不写任何状态文件。
相关配置：`--nightly-history-file` / `DREAMING_NIGHTLY_HISTORY_FILE`（默认 `~/.cache/dreaming/nightly_history.jsonl`）与
`--dashboard-html` / `DREAMING_DASHBOARD_HTML`（默认 `records/dashboard.html`）。
字段说明、看板打开方式与 Orca 定时摘要/失败提醒的自动化模板见 **[docs/monitoring.md](docs/monitoring.md)**。

### 导出 transcript（`export`）

```bash
python3 run_dream.py export --from claude-code --source ~/.claude/projects --out /tmp/exported
python3 run_dream.py export --from claude-code --source path/to/session.jsonl --out /tmp/exported \
  --since 2026-12-19T00:00:00Z --settle-seconds 30
```

把 agent session 日志（当前支持 `claude-code`，架构可扩展到其他来源）导出为规范纯文本 transcript，可直接作为
`--transcripts` 输入。默认（`DREAMING_EXPORT_SECRET_REDACTION=enabled`）在写入前对渲染文本做高置信 secret 脱敏
（命中的 secret 值替换为 `[REDACTED]`，源 `.jsonl` 不改；`export_manifest.json` 记录每文件 `redactions` 与
`redacted_total`）；`disabled` 恢复旧行为（风险自担）。只匹配高置信模式，仍需缩小 `--source` / 不在会话打印 secret。
格式规则见 [docs/transcript_format.md](docs/transcript_format.md)，新增来源指南见
[docs/exporters.md](docs/exporters.md)。

### 记忆版本（`versions`）

```bash
python3 run_dream.py versions list [--limit 20] [--file PATH] [--json]
python3 run_dream.py versions show <version-id> [--file PATH]
python3 run_dream.py versions diff <v1> [<v2>]
python3 run_dream.py versions restore <version-id> --yes
python3 run_dream.py versions redact --secret-file ~/.secrets.txt [--include-records]
```

每次运行都自动记录记忆写入的版本（默认保留 30 天，版本库 `memory_versions/`）；`restore` 恢复前会自动保存当前状态，
`redact` 对版本库与当前记忆做精确字面替换且不输出 secret 值。详见 [docs/implementation.md](docs/implementation.md)。

### 费用预估（`estimate`）

```bash
python3 run_dream.py estimate
python3 run_dream.py estimate --transcripts path/to/transcripts --budget-usd 0.20
# 预览 nightly --from claude-code 的投影预估（离线只读，不写任何文件）
python3 run_dream.py estimate --from claude-code --source ~/.claude/projects --budget-usd 5
python3 run_dream.py estimate --from claude-code --source ~/.claude/projects --since 2026-12-19T00:00:00Z
```

按 transcript 大小与模型价目估算本次运行费用（近似值，以实际 API usage 为准）；`run` 与有候选的 `nightly` 会自动执行
同一预算闸门，预估超过 `--budget-usd` 时不创建任何文件、不调用 LLM 并以退出码 4 结束。内置导出模式（`nightly --from
claude-code`）的导出前预检基于**投影导出文本**大小（内存中用同一 adapter/renderer 渲染，不再用原始 `.jsonl` 大小），
导出后再按实际导出文件复算；`estimate --from/--source` 可离线预览同一口径（未给 `--since` 时采用与 nightly 相同的
state `last_run`/24 小时窗口），详见 [docs/deployment.md](docs/deployment.md)；公式与细节见
[docs/implementation.md](docs/implementation.md)。

## 输出与安全性

- **记忆目录**（默认 `memory_store/`）：`_index.md` 列出所有 `[[slug]] — 说明`，主题 Markdown 文件带 frontmatter
  并用 `[[slug]]` 互链；可直接作为普通 Markdown 或供消费方 agent 只读使用。
- **运行记录**（默认 `records/<UTC 时间戳>/`）：包含生效配置（key 脱敏）、lead 会话、workflow 脚本、逐线程记录、
  `report.json` / `report.md`、记忆前后快照等；`nightly` 额外写 `nightly.json`；看板为 `records/dashboard.html`。
  完整清单见 [docs/implementation.md](docs/implementation.md)。
- **安全边界**：workflow 脚本在受限 Node 沙箱执行；文件工具只能写记忆目录、读记忆与 transcript 目录；
  transcript 与记忆一律视为不可信数据；API key 只保存在内存中并在输出/报告中脱敏；transcript 内容只发送给你配置的
  API 端点（`nightly --from claude-code` 默认会读取源目录下所有会话日志，包括 bot/其他 agent，部署前请审阅范围）。
  导出与发送 LLM 前默认对 transcript 文本做高置信 secret 脱敏（`export_secret_redaction=enabled`：`sk-...`/`sk-ant-...`、
  GitHub/Slack/AWS 令牌、PEM 私钥块、`Authorization: Bearer`、秘密命名赋值/JSON → `[REDACTED]`；只记计数不打印值；
  源文件不改；`DREAMING_EXPORT_SECRET_REDACTION=disabled` 可关闭）。**限制**：只覆盖高置信模式，仍需缩小来源范围、
  不在会话中打印 secret。`.env` 被 git 忽略；日志/`records/`（含输入副本）可能含摘录且不自动清理。详见
  [docs/implementation.md](docs/implementation.md) 与 [docs/deployment.md](docs/deployment.md)。

## 已知限制

- 四个模型名必须由配置提供（无默认）；未知模型名按 `deepseek-flash` 价目估算并提示。
- 费用为估算值（按价目表与峰谷时段），以 API 返回的 usage 与账单为准；并发在途请求可能带来少量预算超出。
- 记忆与 workflow 质量取决于所配置模型的输出；报告会核对 `_index.md` 与实际文件并列出警告。
- 输入上限单次 ≤500 个文件；单机单用户；不提供 Docker 镜像；`nightly` 用文件修改时间窗口；除 `claude-code` 外暂无其他导出来源。
- analyzer/organizer 最终结果解析对常见格式问题容错，最多共 3 次尝试，并在同一 run 内对格式失败线程自动重试一次
  （新会话、费用计入报告与预算）；仍失败则 exit 1 并自动回滚 `memory_store/`。exit 4 预算超限不回滚。截断 JSON
  不会被补全；解析容错不覆盖任意畸形输出。
- 更多限制（turn 上限、请求超时、redact 精确匹配边界、日志可能含摘录等）见 [docs/implementation.md](docs/implementation.md)。
- secret 脱敏（`export_secret_redaction`，默认启用）只匹配高置信模式（常见 API key/令牌前缀、PEM 私钥、Bearer 头、
  秘密命名赋值/JSON），无法保证覆盖所有 secret 形态；`disabled` 会完全恢复旧行为（secrets 原样导出/外发）。

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/configuration.md](docs/configuration.md) | 配置参考：逐项说明、优先级、子命令参数、场景示例、退出码 |
| [docs/deployment.md](docs/deployment.md) | 部署到 Claude Code：wrapper、cron/LaunchAgent、注入 `@import`、预算预检、升级与回滚 |
| [docs/implementation.md](docs/implementation.md) | 实现细节：动态 workflow 引擎、各命令完整语义、输出记录、安全边界、已知限制、项目结构 |
| [docs/monitoring.md](docs/monitoring.md) | 每晚监测：数据来源、`status --json` schema、HTML 看板、Orca 自动化模板 |
| [docs/transcript_format.md](docs/transcript_format.md) | 规范纯文本 transcript 格式模板/规则 |
| [docs/exporters.md](docs/exporters.md) | 导出器适配器接口、IR、新增来源指南 |
| [dreaming/prompts/README.md](dreaming/prompts/README.md) | 提示词来源与本地改动说明 |

## 参考文档

- Claude Cookbook：[Dreaming with a dynamic workflow](https://platform.claude.com/cookbook/managed-agents-cma-dreaming-with-a-dynamic-workflow)
- Notebook 源码：[CMA_dreaming_with_a_dynamic_workflow.ipynb](https://github.com/anthropics/claude-cookbooks/blob/main/managed_agents/CMA_dreaming_with_a_dynamic_workflow.ipynb)
- Anthropic Research：[The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory)

## 测试

```bash
python3 -m pytest                                                     # 离线单元测试（mock LLM，默认跳过 real 标记）
DREAMING_REAL_E2E=1 DREAMING_API_KEY=... python3 -m pytest -m real tests/test_real_e2e.py   # 真实 API 端到端（可选）
```

## 来源与致谢

- 提示词与示例数据来自 Anthropic `claude-cookbooks` 的 `managed_agents` 示例（见
  [dreaming/prompts/README.md](dreaming/prompts/README.md) 与
  [example_data/memory_distill/SOURCE.md](example_data/memory_distill/SOURCE.md) 中的来源链接与改动说明）。
- 本实现不调用 Claude/Anthropic 服务；LLM 调用通过可配置的 OpenAI 兼容 API（例如 DeepSeek `https://api.deepseek.com`）。
