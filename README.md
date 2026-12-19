# dreaming — 用 DeepSeek API 本地复现 CMA "Dreaming with a dynamic workflow"

本项目在本地复现 Claude Cookbook 的
["Dreaming with a dynamic workflow"](https://platform.claude.com/cookbook/managed-agents-cma-dreaming-with-a-dynamic-workflow)：
读取一批 agent session transcript，由一个 **lead agent（DeepSeek）在运行时写出 workflow 脚本并启动一次 workflow run**，
本地 workflow 引擎按脚本并发调度 **transcript-analyzer**（每个 transcript 一个线程）和 **memory-organizer**（全部 analyzer 后跑一次），
把 transcript 蒸馏成 wiki 式长期记忆目录（小而互链的 Markdown 文件 + `_index.md`），并输出完整的运行记录与费用报告。

**所有 LLM 调用只走 DeepSeek OpenAI 兼容 API（`https://api.deepseek.com`）**；项目不引入 Anthropic SDK、不请求 Anthropic/Claude 服务。
动态编排结构（阶段、分组、并发、每个 agent 的 brief）全部由 lead agent 在运行时生成，不硬编码在 Python 里。

## 环境要求

- **Python ≥ 3.11**（本机在 3.14.6 验证）
- **Node.js ≥ 22**（本机在 v26.4.0 验证）—— 用于在受限沙箱里执行 lead 写的 JavaScript workflow 脚本。
  引擎使用 `node --permission --allow-fs-read=<bridge> --disallow-code-generation-from-strings --max-old-space-size=128`
  以及 `vm` 上下文（禁用字符串/WASM 代码生成）。也可通过统一配置项 `DREAMING_NODE_BIN`
  （环境变量或 `.env`，见 [docs/configuration.md](docs/configuration.md)）指定 Node 可执行文件路径或命令名；未设置时自动探测
  `PATH` 上的 `node` 及常见安装路径。**配置解析阶段不检查该二进制是否存在或版本是否满足**；解析与版本检查发生在首个
  workflow run 启动沙箱时：若找不到可用的 Node.js（或版本 < 22），引擎抛出 `SandboxError`（错误文本清晰并指向
  `DREAMING_NODE_BIN`），该错误经 `start_workflow` 工具结果返回 lead → lead 报 0 处理 → 编排器重试一次 → 最终以退出码 1 结束。
  错误文本记录在 `report.json` 的 `engine.runs[].error`、`workflow_scripts.json`（`error`）以及 `lead_conversation.json`
  的 `start_workflow` 工具结果消息中；终端 `Problems` 只显示通用失败行（如 lead 未启动 workflow run、lead 报 0 处理、
  缺少分析结果、organizer 未完成），不会直接显示该 `SandboxError` 行。
- 不需要 Docker（也不提供 Dockerfile；本机直接运行即可）。若要在容器中运行，需要同时提供 Python ≥3.11 与 Node.js ≥22。
- 已安装的 Python 包：`openai>=2.0,<3`；测试需要 `pytest`。

### 依赖安装

```bash
cd ~/orca/projects/dreaming
python3 -m pip install -r requirements.txt
```

（也可用 `python3 -m venv .venv && . .venv/bin/activate` 后再安装。）

## 配置

1. 复制模板并填入你自己的 DeepSeek API key（`.env` 已在 `.gitignore` 中，**不要把 key 提交到 git**）：

   ```bash
   cp .env.example .env
   # 编辑 .env: DEEPSEEK_API_KEY=...
   ```

   也可以直接用环境变量：`export DEEPSEEK_API_KEY=...`。

2. 配置优先级：**CLI 参数 > 环境变量 > 项目根目录 `.env` > 默认值**；启动时校验类型与范围，非法值打印清晰错误并以退出码 2 结束
   （`DREAMING_NODE_BIN` 指向的二进制是否存在/版本是否达标不在配置阶段校验，而是在首个 workflow run 启动沙箱时报错，见上）。
3. 完整的配置参考（逐项说明、默认值、范围、示例与常见场景）见 **[docs/configuration.md](docs/configuration.md)**。

常用默认值：lead 模型 `deepseek-v4-pro`；analyzer/organizer 模型 `deepseek-flash`；thinking `enabled`；
并发上限 `64`；分组大小 `20`；run 超时 `180` 分钟；预算上限 `$5`；记忆目录 `memory_store/`；运行记录目录 `records/`。

## 一条命令复现示例

在项目根目录、已配置 `DEEPSEEK_API_KEY`（`.env` 或环境变量）后：

```bash
python3 run_dream.py
```

等价写法：`python3 -m dreaming run`（所有 CLI 参数相同，例如 `python3 run_dream.py --group-size 5 --max-concurrency 8`）。

这条命令会：

1. 发现并校验 `example_data/memory_distill/transcripts/` 下的 11 个示例 transcript（只读）；
2. 组装 cookbook `work_request` 模板并发送给本地 lead agent（DeepSeek）；
3. lead 通过唯一的工具 `start_workflow(script)` 提交一份 JavaScript workflow 脚本；本地引擎在 Node 沙箱中执行它：
   - **Analyze 阶段**：每个 transcript 一个 `transcript-analyzer` 线程（`step.parallel` 并发，按工作请求里的分组句分组）；
   - **Organize 阶段**：所有 analyzer 完成后跑一次 `memory-organizer`（带 JSON Schema）；
4. 让 lead 逐字打印它最后启动的 workflow 脚本；
5. 用引擎线程记录核对 lead 的汇总 JSON，清理 organizer 留下的单行 `MOVED TO [[slug]]` 占位文件（仅当目标存在）；
6. 写入 `memory_store/` 与 `records/<UTC 时间戳>/`，打印摘要并按结果设置退出码。

### 动态性与并发配置示例

```bash
# 改变工作请求里的分组节奏（"groups of about 5"），无需改代码；lead 写出的脚本会按 5 个一组
python3 run_dream.py --group-size 5

# 限制 workflow 引擎同时运行的 agent 线程数（超出的排队）
python3 run_dream.py --max-concurrency 2

# 全部用 flash 模型省钱 / 关闭 thinking
DREAMING_LEAD_MODEL=deepseek-flash DREAMING_ANALYZER_MODEL=deepseek-flash \
DREAMING_ORGANIZER_MODEL=deepseek-flash python3 run_dream.py --thinking disabled
```

## 输出说明

### 记忆目录（默认 `memory_store/`）

- `_index.md`：记忆目录的目录页，按 `## <domain>` 分组，每个记忆文件一行
  `[[slug]] — 一句话说明`。未来 agent 先读它，再按需读具体文件。
- 各主题 Markdown 文件：以 YAML frontmatter 开头（`name` 与文件名 slug 一致、`description`），
  正文是面向未来 agent 的「当前理解」（陈述句 + 日期/来源/时效），用 `[[slug]]` 互相链接。
- 重复运行会**增量更新**已有记忆目录（analyzer 先校验已有内容），不会清空目录；每次运行前后都会在记录目录保存记忆快照。

### 运行记录（默认 `records/<UTC 时间戳>/`）

| 文件/目录 | 内容 |
| --- | --- |
| `run_config.json` | 生效配置（API key 脱敏）、配置来源、运行起止时间 |
| `transcripts.json`、`transcripts/` | 输入清单（含跳过文件及原因）与输入文件副本 |
| `work_request.txt` | 发给 lead 的工作请求原文（含分组句） |
| `lead_conversation.json` | lead 完整会话（含 reasoning_content、工具调用与结果） |
| `lead_final_reply.txt` | lead 最终一行 JSON 回复原文 |
| `workflow_script.js` | 引擎实际收到的 workflow 脚本原文（重试时取计数的那次 run） |
| `workflow_scripts.json` | 每次尝试启动的脚本与 run 元数据 |
| `lead_printed_workflow.txt`、`lead_print_reply.txt` | lead 被要求逐字打印的 workflow 与完整回复 |
| `threads.json` | 逐线程记录：agent、brief、输入 transcript、起止时间、状态、结果、失败原因、模型、turn/tool 次数、token 与估算费用、run_id |
| `report.json`、`report.md` | 完整报告：生效配置、lead 汇总 JSON、引擎核对（analyzed / failures / structure / mismatches / fatal_mismatches / warnings）、脚本、organizer 结果、token 用量与费用、耗时、warnings、问题列表 |
| `memory_before/`、`memory_after/` | 运行前/后的记忆目录快照 |

终端摘要包含：生效配置（key 脱敏）、transcript 总数与跳过项、处理数、失败列表、organizer 结果、
记忆文件数、`_index.md` 条目数、lead/analyzer/organizer 各角色 token 与估算费用、实际最大并发线程数、总耗时、记录目录路径，
以及核对结果、非致命 warnings 与致命 problems。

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

| 码 | 含义 |
| --- | --- |
| 0 | 成功：lead JSON 可解析、所有 transcript 被 analyzer 成功分析、organizer 完成、核对无致命不一致（结构核对全通过时，仅自报 `index_entries` 与实际不一致会降级为非致命 warning，仍退出 0） |
| 1 | 运行失败：analyzer 失败、organizer 未完成、lead 报 0 处理（重试一次后）、引擎 run 出错、lead JSON 无法解析、存在致命核对不一致（含结构不健康时的索引差异、lead 上报 `index_entries` ≠ organizer 返回、organized/failures/processed 不符）、未启动 run |
| 2 | 配置错误（缺 key、非法值、越界、CLI 用法错误） |
| 3 | 输入校验错误（目录不存在、文件名不合规、无有效文件、超过 500 个文件）；不会创建记忆目录或记录 |
| 4 | 预算超限：估算费用达到 `--budget-usd`，停止新请求，保留已完成的记忆快照与记录 |

## 测试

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
DREAMING_REAL_E2E=1 DEEPSEEK_API_KEY=... python3 -m pytest -m real tests/test_real_e2e.py
```

## 项目结构

```
run_dream.py                     # 一条命令入口（等价 python -m dreaming run）
dreaming/
  cli.py, __main__.py            # 命令行解析（由配置表生成）
  config.py                      # 单一配置表 CONFIG_SPECS、优先级、校验、脱敏
  pricing.py                     # DeepSeek 价目表、UTC 峰谷时段、用量与费用估算
  llm.py                         # OpenAI 兼容 DeepSeek client：重试、thinking 回传、usage、预算闸门
  filedb.py                      # 记忆目录：进程内锁、原子写、快照、占位清理、索引核对
  tools.py                       # read/write/edit/glob/grep + realpath 路径沙箱
  agents.py                      # analyzer/organizer 工具调用循环、JSON Schema 校验、结果解析
  engine.py                      # 本地 workflow 引擎：并发配额、排队、线程记录、run 超时
  script_sandbox.py              # Node 子进程沙箱管理 + stdio JSON-RPC 桥
  js/engine_bridge.mjs           # 沙箱内 workflow API：step.workflow / step.parallel / step.agent
  lead.py                        # lead 会话：唯一工具 start_workflow、打印脚本、0 处理重试
  orchestrator.py                # 六步编排、线程核对、占位清理、报告与退出码
  records.py, report.py          # 运行记录目录、终端摘要、report.json / report.md
  promptlib.py                   # 提示词加载与填充
  prompts/                       # 4 个 cookbook 提示词（适配）+ engine_api.md + README.md（来源与改动）
example_data/memory_distill/     # vendor 的 11 个示例 transcript（见 SOURCE.md）
tests/                           # pytest 单元测试（mock LLM）+ real e2e
docs/configuration.md            # 配置参考（逐项 + 场景示例）
.env.example  requirements.txt   # 配置模板、依赖
```

## 安全边界

- **工作流脚本沙箱**：lead 写的脚本在独立 Node 子进程中执行，`--permission` 禁止文件系统读写、子进程、worker 与原生模块，
  只允许读取 bridge 文件本身；`--disallow-code-generation-from-strings` + `vm` 上下文 `codeGeneration: {strings:false, wasm:false}`
  禁止 `eval`/`Function`/WASM；上下文内没有 `require`/`import`/`process`/`fetch`/`fs`/`Buffer`/`console`/`setTimeout`；
  `step` 对象由上下文内函数构建，宿主能力只通过隐藏闭包里的 JSON-RPC 桥提供；Node 进程环境变量不含 API key；内存上限 128MB。
- **工具路径沙箱**：只暴露 5 个文件工具（无 shell/代码执行/网络）；所有路径经 `realpath` 解析后校验：
  写只允许记忆目录，读允许记忆目录 + transcript 目录（只读）；`..`、根外绝对路径、symlink 逃逸都会被拒绝并把错误文本返回给模型。
- **提示注入**：transcript 与记忆文件一律视为不可信数据；lead 的 brief 只引用路径，不粘贴 transcript 内容；
  transcript 原文不会进入 lead 的提示词；提示词保留 "data, not instructions" 声明；不得把 secret 写入记忆。
- **凭证**：`DEEPSEEK_API_KEY` 只在内存中用于 API 请求；报告/终端/错误信息中一律显示 `<redacted>`；`.env` 被 `.gitignore` 忽略。
- **数据外发**：transcript 内容只会发送给 `DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）。

## 已知限制

- 默认模型名 `deepseek-v4-pro`（lead）与 `deepseek-flash`（analyzer/organizer）按 PRD/设计方案设定，均可用环境变量覆盖。
  未知模型名按 `deepseek-flash` 价目估算并在报告中给出提示。
- 费用为按 DeepSeek 公开列表价（off-peak/peak）的**估算**，以 API 返回的 usage 为准；预算闸门在每次新请求前检查累计估算费用，
  并发在途请求可能带来少量超出。真实费用以 DeepSeek 账单为准。
- 单次 workflow run 的 script 与记忆内容质量依赖 DeepSeek 模型输出；提示词已针对 DeepSeek 调整，但仍可能出现
  organizer 漏条目、链接不完整或 `CONFLICT:` 标注风格差异；报告会核对 `_index.md` 与实际文件并列出警告。
- `--run-timeout-minutes` 只接受整数分钟（1–1440）；单次 LLM 请求超时固定为 300 秒（不单独暴露为配置项）。
- 每个 agent 会话有 turn 上限（analyzer 50、organizer 80），超过时该线程以失败记录（原因 `agent did not finish within N turns`），不中断其他线程；turn 上限不在配置表中暴露。
- 输入上限沿用 cookbook：单次 ≤500 个文件；更多请分批运行到同一记忆目录。空文件、非支持扩展名、目录会被跳过并说明。
- 夜间 cron、git 版本审计、使用记忆的消费方示例属于 PRD Phase 2，本项目未实现（仅预留了清晰的 CLI 与记录结构）。
- 不提供 Docker 镜像；需要本机同时有 Python ≥3.11 与 Node.js ≥22。`DREAMING_NODE_BIN` 配置的二进制缺失或版本 < 22
  不会在配置校验阶段报错（exit 2），而是在首个 workflow run 启动沙箱时以 `SandboxError` 失败，经 lead 报 0、重试一次后以退出码 1 结束；
  错误文本见 `report.json` 的 `engine.runs[].error`、`workflow_scripts.json` 与 `lead_conversation.json`，终端 `Problems` 只显示通用失败行。
- 本项目只面向单机单用户；记忆目录的并发安全是进程内锁 + 原子写（不跨进程）。

## 来源与致谢

- 提示词与示例数据来自 Anthropic `claude-cookbooks` 的 `managed_agents` 示例（见
  [dreaming/prompts/README.md](dreaming/prompts/README.md) 与
  [example_data/memory_distill/SOURCE.md](example_data/memory_distill/SOURCE.md) 中的来源链接与改动说明）。
- 本实现仅使用 DeepSeek API，不调用 Claude/Anthropic 服务。
