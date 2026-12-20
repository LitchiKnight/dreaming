# 部署指南：nightly 定时任务 + 注入 memory 索引到 Claude Code

本文档说明如何把 dreaming 部署到本机 Claude Code 的日常使用中：每晚定时运行 `nightly`，成功后刷新
`~/.claude/dreaming_memory_context.txt`，并通过 `~/.claude/CLAUDE.md` 的 `@import` 把它注入每个 Claude Code
会话。示例以 macOS 为主，Linux/cron 同样适用。

> 想先了解功能与命令，见 [README](../README.md)；配置项见 [configuration.md](configuration.md)；
> 完整行为、记录格式与安全边界见 [implementation.md](implementation.md)。

## 1. 前置条件

- Python ≥ 3.11、Node.js ≥ 22；仓库与 `.env` 已配置好必填的 `DREAMING_API_KEY`、`DREAMING_BASE_URL` 和四个角色模型
  （`DREAMING_LEAD_MODEL` / `DREAMING_ANALYZER_MODEL` / `DREAMING_ORGANIZER_MODEL` / `DREAMING_READER_MODEL`）。
  `.env` 必须权限 0600 且不要提交到 git。
- 先手动验证一次：`python3 run_dream.py nightly --dry-run --from claude-code --source ~/.claude/projects`，
  确认时间窗口与候选会话；首次正式运行前先手动跑一晚并审阅记忆（见第 4、6 节）。
- **确认输入源范围**：`--source ~/.claude/projects` 会递归读取该目录下所有 `.jsonl`（包括 bot、其他 agent 的会话）。
  transcript 原文会发送给你配置的 LLM API 端点；部署前请审阅/限定来源（见第 7 节安全与隐私）。
- 固定使用 Python 与 Node 的**绝对路径**（cron/LaunchAgent 的 PATH 很有限），例如
  `which python3`、`which node`；Node 路径也可写进 `.env` 的 `DREAMING_NODE_BIN`。

## 2. wrapper 脚本（推荐：nightly 成功后才刷新 context）

创建一个可执行脚本（例如 `~/.local/bin/dreaming-nightly.sh`，权限 0755）：

```sh
#!/bin/zsh
# dreaming nightly wrapper: nightly -> (成功时) usage -> (成功时) 刷新 memory context
set -u

PY="/absolute/path/to/python3"          # 改成 which python3 的绝对路径
PROJECT="/path/to/dreaming"              # 改成 dreaming 仓库绝对路径
SOURCE="$HOME/.claude/projects"          # 需要更小范围时可改为某个项目目录
CONTEXT_OUT="$HOME/.claude/dreaming_memory_context.txt"
LOG_DIR="$HOME/.cache/dreaming/nightly"
LOG_FILE="$LOG_DIR/cron.log"
BUDGET_USD="15"                          # 按实际需要调整（见第 4 节两阶段预检）

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# 可选：显式指定 Node；也可以写进 $PROJECT/.env 的 DREAMING_NODE_BIN
# export DREAMING_NODE_BIN="/opt/homebrew/bin/node"

mkdir -p "$LOG_DIR"
chmod 700 "$LOG_DIR" 2>/dev/null || true

{
  echo "----- [$(date -u +%Y-%m-%dT%H:%M:%SZ)] dreaming nightly start (budget \$$BUDGET_USD) -----"
  cd "$PROJECT" || { echo "ERROR: cannot cd to $PROJECT"; exit 1; }
  "$PY" run_dream.py nightly --from claude-code --source "$SOURCE" --budget-usd "$BUDGET_USD"
  nightly_rc=$?
  echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] nightly exit=$nightly_rc"
  if [ "$nightly_rc" -eq 0 ]; then
    "$PY" run_dream.py usage
    usage_rc=$?
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] usage refresh exit=$usage_rc (failure does not block context)"
    "$PY" run_dream.py context --out "$CONTEXT_OUT"
    ctx_rc=$?
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] context refresh exit=$ctx_rc -> $CONTEXT_OUT"
    exit "$ctx_rc"
  fi
  echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] context refresh SKIPPED (nightly failed, exit=$nightly_rc); previous context kept"
  exit "$nightly_rc"
} >> "$LOG_FILE" 2>&1
```

要点：

- **不要把 `--since` 写进定时命令**（否则每晚都从同一时间重跑）。
- `nightly` 失败时保留旧 `dreaming_memory_context.txt`，不要用失败窗口的未完成结果刷新注入。
- `context` 不再有字符上限参数：默认按 A+C 排序取前 5 条完整条目（`--max-entries N` /
  `DREAMING_CONTEXT_MAX_ENTRIES` 可调，1–500）；`--out` 写入文件权限 0600，并在每次成功/失败退出时原子写入
  context 刷新状态文件 `~/.cache/dreaming/context_refresh.json`（`DREAMING_CONTEXT_STATE_FILE` 可改；无需改 wrapper 参数），
  `status`/`status --json`/看板可看到最近刷新状态与 `alerts.latest_context_failed`。
- `usage` 刷新使用统计（`~/.cache/dreaming/memory_usage.json`），失败不会阻断 `context`（会回退纯结构排序）。
- 先 `zsh -n ~/.local/bin/dreaming-nightly.sh` 检查语法，再**手动运行一次该脚本**确认全流程（注意会真实调用 LLM 并计费）
  或先按第 4 节单步验证预算与输出。

## 3. 调度：cron 或 macOS LaunchAgent

### 3.1 cron

```cron
0 1 * * * /bin/zsh $HOME/.local/bin/dreaming-nightly.sh
```

- cron 使用本地时区；睡眠/关机错过的任务**不会补跑**。
- macOS 上 cron 读取 `~/.claude/projects` 可能需要给 `cron`（或 `/usr/sbin/cron`）授予「完全磁盘访问权限」，
  否则可能读不到受 TCC 保护的目录。
- 输出已由 wrapper 自己写入 `~/.cache/dreaming/nightly/cron.log`，crontab 行无需再重定向。

### 3.2 macOS LaunchAgent

创建 `~/Library/LaunchAgents/com.example.dreaming.nightly.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.dreaming.nightly</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>/Users/you/.local/bin/dreaming-nightly.sh</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>1</integer>
    <key>Minute</key><integer>0</integer>
  </dict>
  <key>RunAtLoad</key><false/>
</dict>
</plist>
```

加载与卸载：

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.dreaming.nightly.plist
launchctl bootout gui/$(id -u)/com.example.dreaming.nightly
```

- `StartCalendarInterval` 在机器睡眠错过时间后，会在唤醒后补跑一次；这与 cron 不同。
- `launchctl kickstart` 会**立即真实执行**一次 wrapper（会调用 LLM 并产生费用），只在确认要跑时使用。
- 修改 plist 后需 `bootout` 再 `bootstrap` 重新加载。

## 4. 首次运行与两阶段预算预检

内置导出模式 `nightly --from claude-code --source ...` 的预算闸门分两步，预检口径与导出后一致：

1. **导出前投影预估**：在创建任何导出/记录目录之前，使用与真实导出相同的 adapter 解析 + renderer 渲染逻辑，
   在**内存中**把每个将导出的 session 渲染成规范纯文本 transcript 并取其字节数（不落盘、不建目录），用这些
   投影大小套用 `estimate` 同一公式、价目与 `--budget-usd`。输出带 `Estimate basis: projected exported
   transcripts` 标注。超过 `--budget-usd` 时以 exit 4 停止（此时**不会创建** `records/`、导出文件或记忆目录），
   打印 `stopping before export and dream`。不再使用原始 `.jsonl` 文件大小（原始 JSONL 含大量 JSON 结构、元数据
   和不会被导出的内容，过去会把正常首跑误拦，例如原始 43.8MB 曾估 $12.22 而导出文本仅约 $2.00 量级）。
2. **导出后复算**：导出为规范纯文本 transcript 后，再按实际导出文件大小复算一次；若这次超过预算，同样在调用 LLM
   前 exit 4（此时 `records/<ts>/` 里只有导出文件与 `nightly.json`）。

- 想先看与下次 nightly 预检一致的口径（离线、只读、不创建任何文件/目录、不需要 key）：
  ```bash
  python3 run_dream.py estimate --from claude-code --source ~/.claude/projects --budget-usd 5
  # 可选：--since 仅当次生效；未给时用 nightly_state 的 last_run，否则启动时间 - 24h
  python3 run_dream.py estimate --from claude-code --source ~/.claude/projects \
    --since 2026-12-19T00:00:00Z --settle-seconds 30 --budget-usd 5
  ```
  输出标有 projected exported transcripts 预估；超预算同样 exit 4，但不写任何文件。预估为近似值，以实际 API usage 为准
  （公式本身偏保守，通常高于实际花费；运行中另有 `UsageLedger` 预算保护）。
- 旧的 `export` 到临时目录再 `estimate --transcripts` 的做法已不再需要（临时导出含 transcript 原文）；如仍需
  导出目录本身，请自行清理。
- 首次手动运行建议不加 `--since`（处理最近 24 小时），确认 `report.json`、`report.md`、`memory_store/` 与
  `nightly.json` 后再交给定时任务。

## 5. 把 memory 索引注入 Claude Code

`context` 生成的 `~/.claude/dreaming_memory_context.txt` 包含固定头部（记忆目录绝对路径、只读、如何按
`[[slug]]` 读文件、dated notes 提醒）+ 排序后的 memory 索引条目（默认前 5 条完整条目；超过时末尾有截断说明
和完整 `_index.md` 路径）。它只含索引目录，不含完整记忆正文；agent 需要细节时读 `memory_store/<slug>.md`。

在 `~/.claude/CLAUDE.md` 中加入导入（路径用绝对路径）：

```markdown
## Long-term memory (dreaming)

@/Users/you/.claude/dreaming_memory_context.txt
```

- 这是 Claude Code 的 `@文件` 导入语法：每次启动会话时把该文件内容带进上下文；文件由每晚 wrapper 刷新。
- `~/.claude/CLAUDE.md` 适合放硬性规则与身份；dreaming 注入的只是带日期的笔记索引，不是硬约束。
- 调整注入条数：在 `dreaming/.env` 设 `DREAMING_CONTEXT_MAX_ENTRIES=N`（默认 5，1–500），再手动运行一次
  `run_dream.py context --out ~/.claude/dreaming_memory_context.txt`；想恢复原 `_index.md` 顺序与分组标题（同样只取前 N 条），
  设 `DREAMING_CONTEXT_RANKING=disabled`。
- 验证：
  1. 检查文件：`wc -m ~/.claude/dreaming_memory_context.txt`，确认头部、条目与截断说明（如 `5 of 33`）；
  2. 启动一个全新的 Claude Code 会话，确认它能看到记忆索引（例如运行无工具的一次性会话让它复述索引里的第一个 slug；
     注意可能消耗极少量的会话额度）。

## 6. 失败、重试与回滚

- `nightly` 任何非 0 退出都不会推进 `last_run`；状态文件记录 `last_attempt_at`、`last_status="failed"`、
  `last_exit_code`，日志仍写入 `~/.cache/dreaming/nightly/<UTC>.log`，下一次从同一 `since` 重试（期间新改的文件也会纳入）。
- **exit 1（致命失败）自动回滚**：运行以致命失败结束（analyzer/organizer 失败、lead/引擎失败、核对致命不一致、
  lead JSON 无法解析等）时，`memory_store/` 自动恢复为本次运行开始前的状态（与 `records/<ts>/memory_before/` 快照
  等价，包括文件增删与 `_index.md`），不会留下部分/不一致的记忆更新。版本库会记录 `pre-rollback` 与 `rollback`
  快照（`versions list` 可见并带原因）；`records/<ts>/report.json` 的 `rollback` 字段、`report.md` 与终端摘要
  明确显示已回滚到运行前状态；失败原因与 records 仍保留，便于排查。
- **exit 4（预算超限）不回滚**：运行中达到预算而停止新请求时，已完成的分析记忆与快照保留（`rollback.performed=false`），
  可按需手动 `versions restore`。因此预算超限偏保守但不会丢失已达到预算内的成果。
- **重试会重新计费**：`nightly` 失败不推进 `last_run`，下一晚（或手动重试）会重新处理同一窗口并再次调用 LLM 计费；
  自动回滚保证重试的记忆起点与失败前一致。同一 run 内，单个 analyzer/organizer 因最终 JSON 格式失败会先获得
  纠错机会（共 3 次尝试），仍失败则自动以新会话重试该线程一次（只重跑失败线程，不重跑其他线程/lead，费用计入
  报告与预算）；仍失败才 exit 1。失败原因、逐线程尝试记录见 `records/<ts>/report.json`、`threads.json` 与
  `nightly/<UTC>.log`。
- 首次窗口与候选按启动时刻向前 24 小时（首次）及文件 mtime 计算；`--dry-run` 与正式运行启动时间不同，
  候选会随窗口滑动而变化（例如某个刚滑出窗口的会话不再出现），这是预期行为。
- `--since` 仅当次生效；回补更早时间时手动传入并在完成后确认状态已推进。

## 7. 安全与隐私

- **transcript 文本会发送给你配置的 LLM API 端点**（`DREAMING_BASE_URL`）。`nightly --from claude-code --source ~/.claude/projects`
  会递归读取该目录下所有 `.jsonl` 会话日志，包括 bot、其他 agent 的会话；任何曾出现在这些会话里的内容
  （打印过的 key/token、个人数据、工具输出）都可能被导出并随 transcript 发给 API。
  - 部署前先检查/限定 `--source`（可以只指向需要蒸馏的项目目录）；**不要在会话里打印 secret / `~/.claude/settings.json` 的 env**。
  - **导出与发送 LLM 前的 secret 脱敏（默认启用）**：`export_secret_redaction` 默认 `enabled`
    （`DREAMING_EXPORT_SECRET_REDACTION=disabled` 可关闭，恢复旧行为、风险自担）。导出（`export` / `nightly --from`）
    在写入 transcript 文件前、以及所有发给模型的 transcript 文本在进入模型消息前，会对渲染后纯文本做高置信检测，
    把命中的 secret **值**替换为 `[REDACTED]`（尽量保留键名/上下文；不改源 `.jsonl`；格式契约不变）。匹配范围包括
    `sk-...`/`sk-ant-...` API key、GitHub `gh[pousr]_...`/`github_pat_...`、Slack `xox?-...`、AWS `AKIA...`、
    PEM 私钥块、`Authorization: Bearer <token>`、以及键名以 `API_KEY`/`AUTH_TOKEN`/`TOKEN`/`SECRET`/`PASSWORD`
    结尾的赋值/JSON（例如 `ANTHROPIC_AUTH_TOKEN=...`）。命中计数写入 `export_manifest.json`（每文件 `redactions`、
    `redacted_total`）、`nightly.json` 的 `export` 段、`report.json` 的 `redaction` 段与终端摘要；**不会打印 secret 值**。
  - **限制**：只匹配高置信模式，无法保证覆盖所有 secret 形态（变形、拆分、编码或自定义格式可能漏检）；**仍需缩小
    `--source` 范围、不要在会话中打印 secret，并定期审阅 `records/` 与日志**。不要因为默认启用脱敏而放松操作习惯。
- 导出目录 `records/<ts>/transcripts_exported/`、运行记录（含 `transcripts/` 审计副本）、记忆快照与 nightly 日志都可能含
  memory/transcript 摘录，**不会自动清理**；请定期清理不再需要的 `records/<旧时间戳>/` 与 `~/.cache/dreaming/nightly/`，
  并确保 `records/`、`memory_store/`、`memory_versions/` 在 `.gitignore` 中（仓库默认已忽略）。
  `records/transcripts/` 副本与源输入文件保持原样（不做脱敏改写）。
- 权限：`.env` 0600；`dreaming_memory_context.txt` 0600；`context_refresh.json` 0600；nightly 日志目录 0700 / 日志 0600；
  导出目录 0700 / 文件 0600。

## 8. 升级与版本变更检查项

- 定时任务直接运行 `PROJECT` 目录**当时磁盘上的代码**。部署/拉取更新前确认 `git rev-parse HEAD` 是预期 commit 且
  `git status --short` 为空；不要在定时任务可能触发时修改工作树（或使用独立的 clone/worktree 部署）。
  配套核对：每次 `run`/`nightly` 开始时会在 `records/<ts>/run_config.json` 与 `report.json` 记录
  `git: {head, dirty}`（`report.md` 与终端摘要显示代码版本；非 git 仓库或 git 失败记为 `null`，不影响运行）。
  可据此事后发现某次调度是否运行了未提交的工作树；`dirty=true` 时应检查当时工作树状态或改用独立干净 checkout。
- 升级后按顺序手动验证（不跑真实 nightly 也可以）：
  1. `python3 run_dream.py --help` / 各子命令 `--help`，检查 CLI/配置是否有不兼容变化（例如曾经移除 `--max-chars`）；
  2. 更新 wrapper 中受影响的参数，`zsh -n` 检查语法；
  3. 手动运行 `run_dream.py usage` 与 `run_dream.py context --out ~/.claude/dreaming_memory_context.txt`，确认退出码 0、
     注入文件长度/条目/截断说明符合预期，并检查 `~/.cache/dreaming/context_refresh.json` 已写入（`status=ok`、
     `entries_shown`/`entries_total`、`exit_code=0`）且 `python3 run_dream.py status --json` 的 `context_refresh`
     显示该次刷新、`alerts.latest_context_failed=false`；
  4. 查看 `~/.cache/dreaming/nightly/cron.log` 中 `nightly exit=`、`usage refresh exit=`、`context refresh exit=`。
- **context 刷新失败可观测**：`context --out` 失败时也会写入状态文件（`status=failed`、`exit_code`、`error`，不含
  secret；状态文件写入失败不改变 context 退出码），`status` / `status --json` / 看板显示最近刷新状态，
  `alerts.latest_context_failed=true`。wrapper 无需新增参数；如使用自定义 `DREAMING_CONTEXT_STATE_FILE`，在 wrapper
  环境或 `.env` 中保持一致。仍建议同时检查 `cron.log` 中的 `context refresh exit=`（非 0 时 wrapper 以该码退出）。
- 建议每次升级记录部署的 commit hash、部署日期与验证结果；回滚时同步回滚代码与 wrapper。

## 9. 环境变量改名迁移（旧版 → 当前）

早期版本使用 `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL`，模型有内置默认。当前版本：

| 旧名 / 旧行为 | 当前 |
| --- | --- |
| `DEEPSEEK_API_KEY` | `DREAMING_API_KEY`（必填） |
| `DEEPSEEK_BASE_URL`（默认 DeepSeek） | `DREAMING_BASE_URL`（必填、无默认；如 `https://api.deepseek.com`） |
| `DREAMING_LEAD_MODEL` 等有内置默认 | 四个模型 `DREAMING_LEAD_MODEL` / `DREAMING_ANALYZER_MODEL` / `DREAMING_ORGANIZER_MODEL` / `DREAMING_READER_MODEL` 全部必填、无默认 |

旧环境变量名不再被识别（静默忽略，不会自动转换）；`.env` 与部署脚本请改用新名并补齐四个模型。

## 10. macOS / 时区注意

- **时区与费用时段**：`status`/记录时间是 UTC，而 cron/LaunchAgent 按**本地时间**调度。DeepSeek 的 peak 时段为
  UTC 01:00–04:00 与 06:00–10:00 的工作日（以官方文档为准）；例如 UTC+8 的本地 01:00 落在 off-peak，但其他时区的
  本地 01:00 可能落在 peak，费用估算口径不同。安排调度时请按目标时段换算。
- **macOS 调度**：LaunchAgent 睡眠错过会在唤醒后补跑；cron 不补跑且可能受 TCC 限制；`launchctl kickstart` 会真实花钱。
- `nightly` 默认预算上限 $5（`--budget-usd`）；定时任务通常显式传更大的 `--budget-usd`（见第 2、4 节）。

## 11. 回滚清单

1. 恢复注入顺序/旧格式：在 `.env` 设 `DREAMING_CONTEXT_RANKING=disabled`，手动重跑 `context --out ...`。
2. 回退纯结构排序：删除 `~/.cache/dreaming/memory_usage.json`（下一晚 `usage` 会重建；长期停用则去掉 wrapper 里的 `usage` 步骤）。
3. 恢复旧 wrapper：把 `~/.local/bin/dreaming-nightly.sh` 还原为上一版本并 `zsh -n` 检查。
4. 取消调度：`crontab -e` 删除对应行，或 `launchctl bootout gui/$(id -u)/com.example.dreaming.nightly` 并删除 plist。
5. 停止注入：删除 `~/.claude/CLAUDE.md` 中的 `dreaming` 导入块与 `~/.claude/dreaming_memory_context.txt`。
6. 回滚记忆内容：用 `run_dream.py versions list` 找到目标版本，`versions restore <version-id> --yes`。
