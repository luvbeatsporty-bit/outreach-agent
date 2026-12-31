# Outreach Agent

**本地 AI 外贸客户开发 Agent / 自主 AI Agent（Stage 4.6）** —— 一个免费、可在本机运行、以人工审核为核心的 Outreach（客户开发）工作台，用于研究潜在客户、生成个性化开发信、分类回复并复核触达结果。它借助本地 [Ollama](https://ollama.com/) 模型（默认 `qwen2.5:7b-instruct-q4_K_M`，仅监听本机回环地址）规划基于工具的任务步骤，把每一次决策持久化到 SQLite，并且**绝不无人值守地向客户发送邮件**。

> 本分支发布的是本地 CLI / Agent 产品；早期 Web App 产品完整保留在 `main` 分支，不属于本工作流。

## 项目截图

以下截图均来自 Stage 4.6 在隔离临时 SQLite 数据库、Fake Provider 与合成演示数据下的真实 CLI 运行输出逐字摘录。画面中不包含真实 Ollama 推理、真实邮箱连接、真实客户数据或真实邮件投递；`...` 表示省略了较长 JSON 输出中的部分行。

**CLI 主界面与 Agent 工作流**

![CLI 主界面与 Agent ToolRegistry](docs/screenshots/01-cli-overview.png)

CLI 覆盖完整的 Campaign 生命周期；`agent-tools` 列出 17 个按权限分层管理的工具，其中 `send_customer_emails` 属于 `SENSITIVE_OPERATION` 并被硬阻断。

**Campaign / ICP 线索管理**

![Campaign 状态、发件人画像前置校验与 ICP 导入](docs/screenshots/02-campaign-icp.png)

Campaign 状态展示 ICP（理想客户画像）包含/排除规则与发件人画像前置校验；导入的研究资料会按确定性 ICP 规则逐条核对。

**Company Research（企业研究）**

![企业研究证据](docs/screenshots/03-company-research.png)

每家公司均保留带来源的研究字段、资质判定状态、联系人记录以及明确标注的证据缺口。

**Email Draft Generation（开发信草稿生成）**

![按公司隔离的草稿生成](docs/screenshots/04-draft-generation.png)

草稿按公司逐家独立生成，并带有次数受限的安全重试；单家公司失败不会回滚其他已生成的草稿。

**人工审核与风险检查**

![人工审核与事实接地检查](docs/screenshots/05-draft-review.png)

每封草稿都附带质量状态、缺失信息、高风险宣称检查与事实接地证据。即便状态为 `HUMAN_REVIEWED_WITH_WARNINGS`，仍然意味着 `NOT_AUTHORIZED`。

**Reply Classification（回复分类）**

![由权威 Vendor JS 驱动的回复分类](docs/screenshots/06-reply-classification.png)

回复意图判定与权威退订抑制来自 Vendor JS 规则源（`v2026-08-04.7-human-reply-register`），通过 Node.js 子进程调用。

**Follow-up（跟进）与 Analytics（数据分析）**

![跟进门禁与 Campaign 统计](docs/screenshots/07-followups-analytics.png)

跟进必须重新走审批与发送流程，绝不自动发送；统计仅汇总权威记录的发送、回复、兴趣与抑制数量。

## 项目背景与设计目标

外贸客户开发场景中，研究人员往往需要重复完成「收集公开企业资料 → 判断是否符合 ICP → 撰写个性化开发信 → 核对事实与身份 → 人工审核 → 分类回复 → 安排跟进」这一长链路。市面上的自动化工具要么依赖付费云端 API，要么把「AI 生成内容」直接等同于「可以发送」，既带来成本与数据外泄顾虑，也容易触发误发、虚构事实和合规风险。

Outreach Agent 的设计目标是把这条链路收敛为**本机可运行、过程可追溯、权限可约束、发送必须由人把关**的工程化工作流：

- **零付费 API 依赖**：日常使用只需本机 Ollama，不调用任何外部付费模型服务。
- **Agent 自主规划，但不越权**：Planner 自主决定工具调用，PolicyGuard 统一鉴权，所有高风险动作被显式收口。
- **证据驱动**：研究事实必须带来源，开发信宣称按风险分层校验，发件人 / 收件人 / 产品三类身份严格隔离。
- **全链路可审计**：任务、步骤、工具调用、预算、审批与发送尝试均落库，便于复盘和面试展示。
- **Fail-closed（失败即拒绝）**：规则源不可用、邮件状态 `UNKNOWN`、身份或事实不确定时一律保守拒绝，不做近似猜测或盲目重试。

## 核心功能

| 能力 | 说明 |
|---|---|
| 自主 Agent 规划 | 由本地模型驱动 Planner，输出 `call_tool` / `clarify` / `finish` 决策；`LoopDetector` 与 `BudgetManager` 约束循环与预算 |
| Campaign 与 ICP 线索管理 | 创建 Campaign、配置 ICP 包含/排除规则、导入 CSV/XLSX 研究资料、按确定性规则校验资质 |
| 企业研究与证据管理 | 保存带来源的研究字段、联系人、资质状态与显式证据缺口；7B 摘要标注为非权威参考 |
| 开发信草稿生成 | 按公司独立生成、有界安全重试、单公司失败隔离；支持人工编辑后重新复核 |
| 分层质量与风险检查 | `VERIFIED` / `NEEDS_REVIEW` / `INSUFFICIENT_EVIDENCE` / `REJECTED` 四档质量状态；一般价值主张与具体收益/量化成果/自动化宣称分层处理 |
| 身份边界校验 | 阻止把收件企业写成发件人、臆测发件人组织、模型人格落款及发件人被当作收件人称呼 |
| 人工审核门禁 | `draft-review` / `draft-review-save` 审核工作台，记录审核结论；`HUMAN_REVIEWED != SEND_AUTHORIZED` |
| 回复分类与退订抑制 | 由 Vendor JS 权威规则通过 Node.js 桥接判定，规则不可用时 fail-closed |
| 跟进与数据分析 | 跟进需重新审批与发送，统计仅汇总权威发送/回复/兴趣/抑制计数 |
| 受限测试通道 | SMTP 仅支持 `TEST_ONLY_MODE=true` 且仅能发往 `Campaign.test_email`；IMAP 只读；飞书通知需 `FEISHU_TEST_ONLY_MODE=true` |

## Agent 工作流

```text
目标 + 上下文 + campaign_id
        |
        v
Planner.decide(goal, tools, budget, history)  ->  call_tool | clarify | finish
        |
        v
ResultEvaluator.evaluate(decision, observations, budget)
        |
        v
Executor.execute -> PolicyGuard.authorize -> ToolRegistry.invoke (timeout)
        |
        v
StateStore.append_step / record_tool_call / update_budget
        |
        +---> 观察结果反馈给下一轮 Planner.decide，直到满足终止条件
```

- **动态规划与有界预算**：`LoopDetector` 短路无进展的重复调用；`BudgetManager` 强制执行 `deadline`、`max_steps`、`max_tool_calls`、`max_model_calls`、`token_budget` 与 `cost_budget`。任务、步骤、工具调用、预算和审批分别持久化在 `agent_tasks`、`agent_steps`、`agent_tool_calls`、`agent_budgets`、`agent_approvals` 表中。
- **工具调用闭环**：Planner 产出决策后由 `ResultEvaluator` 结合历史观察与预算评估，再经 `Executor` 调用 `PolicyGuard` 鉴权，最后通过 `ToolRegistry` 带超时执行；结果写回状态存储并进入下一轮规划。

## 技术架构

- **17 个分层工具**：`READ_ONLY`（7 个）、`LOCAL_WRITE`（7 个）、`EXTERNAL_SIDE_EFFECT`（2 个，需逐次人工审批）、`SENSITIVE_OPERATION`（1 个，即 `send_customer_emails`，硬阻断）。
- **质量与宣称接地**：四档草稿状态（`VERIFIED`、`NEEDS_REVIEW`、`INSUFFICIENT_EVIDENCE`、`REJECTED`）；一般价值主张可以保留，但具体收益、量化成果、自动化/替代人工宣称与已完成案例宣称必须具备 `VERIFIED_FACTS`；`email_notes` 仅视为指令，永不作为证据。
- **批量隔离**：每家公司独立生成、保存并记录失败，最多执行 2 次受限的安全重试；确定性的事实/身份拒绝不重试。
- **状态机与发送可靠性**：两阶段 `send_attempts` 配合稳定的 `idempotency_key`；`UNKNOWN` 状态 fail-closed（不盲目重试）；`per_day` 只统计真实发送尝试；`notification_outbox` 支持幂等重试。
- **权威规则单一来源**：回复分类与退订抑制统一由 `vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js` 通过 Node.js 子进程 JSON 桥接提供，不使用 Python 近似正则兜底。

## 技术栈

| 依赖 | 用途 | 是否必需 |
|---|---|---|
| Python >= 3.10 | 运行时与全部业务模块 | 是 |
| Node.js >= 18 | 权威 Vendor JS 回复规则（子进程桥接） | 回复分类 / `validate` 必需 |
| SQLite 3 | 本地持久化（标准库） | 是 |
| Ollama + `qwen2.5:7b-instruct-q4_K_M` | 免费的本地 Planner、研究摘要与草稿个性化 | 推荐（不会自动下载模型） |
| `openai>=1.0` | 可选的 OpenAI 联网研究 / Planner | 可选，`pip install -e '.[openai]'` |

Ollama 仅访问 `http://127.0.0.1:11434`（`/api/tags`、`/api/generate`，`think: False`）。本地日常工作流无需任何付费 API Key。

## 本地部署与快速启动

```bash
cd outreach-agent
cp .env.example .env
# 使用免费本地模型时，在 .env 中设置 AI_PROVIDER=ollama 与
# OLLAMA_MODEL=qwen2.5:7b-instruct-q4_K_M
python3 -m app setup        # 显式初始化/迁移 DATABASE_PATH
python3 -m app validate     # 只读：检查环境、Node 规则与版本
python3 -m app provider ollama-status   # 只读：检查本机模型
python3 -m app provider ollama-test     # 最小结构化输出检查
python3 -W error::ResourceWarning -m unittest discover -s tests -v
node vendor/fjd-reply-monitor-feishu/scripts/self_test_shared_rules.js
python3 vendor/fjd-authorized-bulk-email/scripts/self_test_authorization.py
```

`validate` 不会创建数据库；`provider ollama-*` 不会下载模型，也不会使用客户数据。

### 环境变量配置

将 `.env.example` 复制为 `.env`，真实凭据仅保留在本机。

| 变量 | 默认值 / 示例 | 说明 |
|---|---|---|
| `AI_PROVIDER` | `none`（日常使用设为 `ollama`） | `none` / `ollama` / `fake` / `openai` |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | 仅本机回环地址 |
| `OLLAMA_MODEL` | `qwen2.5:7b-instruct-q4_K_M` | Stage 4.6 默认模型，不自动下载 |
| `DATABASE_PATH` | `data/outreach.db` | 本地 SQLite，永不提交到仓库 |
| `LIVE_SEND` | `false` | 无法解锁客户发送 |
| `EMAIL_PROVIDER` / `NOTIFICATION_PROVIDER` | `fake` / `fake` | 默认离线隔离 Provider |
| `TEST_ONLY_MODE` / `FEISHU_TEST_ONLY_MODE` | `false` / `false` | 受限测试集成门禁 |
| `OUTREACH_POLICY_SIGNING_KEY` | 空 | 可选，用于审批签名的 HMAC Key |

Campaign JSON 可选声明 `sender_name`、`sender_title` 与 `sender_organization`；完整字段结构见 `data/campaign.config.example.json`。

## 日常使用流程

```bash
# 1. 配置本地 Fake 发件通道、通知渠道与可复用模板（不连接真实邮箱）
python3 -m app email-add "Local Sender" "sender@example.invalid" --provider fake
python3 -m app notification-add "Local Sales" "group://local-sales" --provider fake
python3 -m app template-create "Local Template" "Idea for {company_name}" \
  "Hi {contact_name},\n\nWe have a practical idea for {company_name}.\n\nBest,\nLocal Team"

# 2. 创建 Campaign（交互式向导：python3 -m app campaign create）
python3 -m app campaign create --config my-campaign.json

# 3. 导入已有的企业研究 CSV/XLSX（本地 Ollama 模式下的主要线索入口）
python3 -m app campaign import-research <campaign_id> leads.csv --yes

# 4. 查看带来源的研究资料、证据缺口与非权威的 7B 摘要
python3 -m app research list <campaign_id>
python3 -m app research show <campaign_id> "Club Azul"
python3 -m app research summary <campaign_id> "Club Azul"

# 5. 运行自主 Agent 任务（只读分析）
python3 -m app agent-run --goal "分析 Club Azul 公司的已有研究资料" --campaign-id <campaign_id>
python3 -m app agent-status <task_id>
python3 -m app agent-trace <task_id>

# 6. 生成草稿并进行人工审核
python3 -m app campaign status <campaign_id>
python3 -m app campaign generate <campaign_id>
python3 -m app campaign draft-review <campaign_id>
python3 -m app campaign draft-review <campaign_id> <message_id>
python3 -m app campaign draft-review-save <campaign_id> <message_id> \
  --sender-name "Alex Rivera" --sender-position "Sales Lead" \
  --sender-organization "Your Company" --mark-reviewed

# 7. 受限测试发送与人工审批（Fake Provider；客户发送被硬阻断）
python3 -m app campaign send-test <campaign_id>
python3 -m app campaign approve <campaign_id>
python3 -m app campaign start <campaign_id>
python3 -m app campaign send-status <campaign_id>

# 8. 合成回复处理、跟进与数据分析
python3 -m app inbox-process <campaign_id> reply.json
python3 -m app campaign followups-create <campaign_id>
python3 -m app campaign followups-run <campaign_id>
python3 -m app campaign analytics <campaign_id>
python3 -m app campaign status <campaign_id>
```

**本地 Ollama 模式边界**：不提供自动网络线索挖掘或在线企业研究（`campaign discover` / `campaign research` / `campaign contacts` 需要 OpenAI 联网研究 Provider）。线索通过 `import-research` 或 `contact add` 进入；研究事实必须携带来源，证据缺口显式呈现。`campaign status` 会展示发件人画像（`sender_name`、`sender_title`、`sender_organization`），并在模板发件人变量缺失时阻断批量生成。生成失败时返回 `recovery_steps`（`campaign retry <id> --stage generate` / `campaign resume <id>`），不会无人值守自动重试。

### 离线 Agent 契约检查（不调用外部 API）

```bash
python3 -m app agent-tools
python3 -m app agent-run --goal "检查活动状态与草稿" --planner deterministic-test
python3 -m app agent-status <task_id>
python3 -m app agent-trace <task_id>
```

`--planner deterministic-test` 会明确标识为 `deterministic_test_planner_NOT_A_REAL_MODEL`，仅用于离线运行时契约验证。真实规划需要本地 Ollama（`AI_PROVIDER=ollama`）或显式配置的 OpenAI Provider。

## 模型配置（Ollama）

默认模型固定为 `qwen2.5:7b-instruct-q4_K_M`，通过 `.env` 中的 `AI_PROVIDER=ollama` 启用：

```bash
# 安装 Ollama 并拉取模型后，在 .env 中设置：
# AI_PROVIDER=ollama
# OLLAMA_BASE_URL=http://127.0.0.1:11434
# OLLAMA_MODEL=qwen2.5:7b-instruct-q4_K_M
python3 -m app provider ollama-status
python3 -m app provider ollama-test
```

- 仅访问本机回环地址 `http://127.0.0.1:11434`，使用 `/api/tags` 与 `/api/generate` 两个接口，并设置 `think: False` 与严格输出 Schema。
- 程序不会自动执行 `ollama pull`，也不向任何云端或付费 API 发送客户数据。
- 模型仅用于 Planner 决策、研究摘要与草稿个性化；生成结果一律视为非权威建议，需经过事实接地、身份边界与人工审核。

## 安全机制与权限边界

- `send_customer_emails` 与 `bulk_outreach` 位于 `app/agent/policy.py` 的 `HARD_BLOCKED_TOOLS` 中。即使设置 `LIVE_SEND=true`，也绝不可能自动授权向客户/线索发送邮件。
- SMTP 是受约束的**仅限测试**适配器：必须 `TEST_ONLY_MODE=true`，且只接受 `Campaign.test_email`，拒绝任何线索收件人；IMAP 为只读且仅覆盖测试发送线程；飞书通知需要 `FEISHU_TEST_ONLY_MODE=true` 与固定的 `FEISHU_TEST_WEBHOOK_URL` 环境变量。
- 外部副作用工具需要显式传入 `--allow-external`，并附带绑定到 `task_id + tool_name + arguments` 签名的**逐次人工审批**。
- 回复门禁以 `vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js` 作为**唯一权威规则源**，通过 Node.js 子进程 JSON 桥接调用；不可用时 fail-closed（`REPLY_RULE_UNAVAILABLE`），绝不回退到近似 Python 正则。
- `HUMAN_REVIEWED != SEND_AUTHORIZED`。人工编辑后在进入下游步骤前会重新执行事实接地、身份边界与分层宣称风险检查。
- 发件人、收件人与产品身份严格分离：禁止以收件企业第一人称署名发件人语句、禁止臆测发件人组织、禁止模型人格落款。
- `.dockerignore` 与 Dockerfile 的 COPY 白名单阻止 `.env`、SQLite 数据库与客户数据进入镜像；不会通过 Docker build args 传递任何密钥。

## 数据库与数据管理

`Database` 执行追加式、单事务的 v2 SQLite 迁移（不 DROP 用户表、不删除行），并回填 `normalized_domain` / `company_identity` 以支持跨运行去重。程序化回退为 `migrate(conn, 1)`；完整列级回退需要 Stage 2 之前的备份。迁移前请备份 `DATABASE_PATH`。

```bash
docker compose up --build
```

Dockerfile 使用白名单 COPY，并安装 Node.js 以运行权威回复规则；数据库由挂载卷提供，密钥仅在运行时注入。

## 测试与验证结果

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
node vendor/fjd-reply-monitor-feishu/scripts/self_test_shared_rules.js
python3 vendor/fjd-authorized-bulk-email/scripts/self_test_authorization.py
python3 -m app validate
python3 scripts/build_distribution.py
```

| 测试层 | 状态 | 结果 |
|---|---|---|
| Python unittest（Stage 2–4.6 离线回归） | 已执行 | **351 项通过，0 失败** |
| Vendor JS 权威规则自测 | 已执行 | **18 项检查通过**（`v2026-08-04.7-human-reply-register`） |
| Vendor Python 授权自测 | 已执行 | **6 项检查通过** |
| 真实 Ollama 推理 / OpenAI / Tavily | 未执行 | 离线测试中标记为 `NOT_VERIFIED`（`tests/offline_isolation.py` 固定注入 Fake/NoAI Provider） |
| 真实 SMTP / IMAP / 飞书 | 未执行 | `NOT_VERIFIED` |
| 真实客户触达 | 未执行 | 硬阻断且未授权 |

`scripts/build_distribution.py` 会构建不含密钥的 `dist/outreach-agent.zip`，并在干净的临时目录中执行完整回归。

> 说明：上述截图与离线测试使用的是合成演示数据与 Fake Provider，不代表真实客户业务结果；真实 Ollama 推理与受限测试通道需由使用者在本机按上述命令自行验证。

## 常见问题与故障排查

| 现象 | 原因 / 处理方式 |
|---|---|
| `REPLY_RULE_UNAVAILABLE` | 缺少 Node.js >= 18 或 `vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js`；安装 Node.js 并确认文件存在。 |
| `Model planner requires AI_PROVIDER=ollama with OLLAMA_MODEL, or AI_PROVIDER=openai with OPENAI_API_KEY` | 启动 Ollama 并设置 `AI_PROVIDER=ollama` 与 `OLLAMA_MODEL`；若仅做离线契约检查，追加 `--planner deterministic-test`。 |
| `TOOL_TIMEOUT` | 工具或本地模型超时；检查服务响应，或适当提高工具的 `timeout_seconds`。 |
| `LOOP_DETECTED` / `budget_stopped` | 出现重复无进展调用或预算耗尽；查看 `agent-trace <task_id>` 并用 `agent-resume --max-steps` 恢复。 |
| `PERMISSION_DENIED`（`approval_required`） | 外部副作用工具需先传 `--allow-external`，再执行 `agent-approve` 与 `agent-resume`。 |
| `per_day sending limit reached` | 达到每日真实发送尝试上限；等待或调整配置（切勿对 `UNKNOWN` 结果盲目重试）。 |

## 项目当前限制与后续优化方向

- 上述 7 张截图来自 Stage 4.6 隔离演示运行的**真实 CLI 输出**，以仓库相对路径存放在 `docs/screenshots/`，可在 GitHub 直接加载。
- `main` 分支原有截图展示的是早期 Web App 界面（`app/web.py`），本分支不包含该模块，因此有意不复用，避免展示 Stage 4.6 中并不存在的界面。
- **缺失素材**：Stage 4.6 没有 GUI / Dashboard，因此未发布 Web UI 截图、GIF 演示或真实 Ollama 模型输出截图。如需补充真实模型可视化证据，可在自己机器上以 `AI_PROVIDER=ollama` 运行 `python3 -m app provider ollama-test` 与 `python3 -m app campaign generate`，并截取终端输出。
- **功能边界**：本地 Ollama 模式不支持自动联网挖掘线索；客户发送始终保持硬阻断，项目定位是「人工审核驱动的研究与草稿工作台」，而非无人值守自动触达系统。
- **后续方向**：在保持人工审核与硬阻断边界的前提下，完善本地知识库检索、更细粒度的证据来源追溯、以及面向真实 7B/9B 模型的长期质量基准与回归集。
