# Outreach Agent — Autonomous AI Agent (v1.0.0)

一个可本地运行的自主 AI Agent：由模型根据**用户目标 + 工具清单 + 历史观察结果**逐轮动态规划下一步动作，通过受权限约束的 ToolRegistry 调用真实业务工具，并在每一步持久化状态、预算与调用轨迹。

> 本版本不是固定顺序的配置驱动工作流。业务能力（研究、草稿、入站回复、测试发送、通知、追踪）仍完整可用，但执行顺序由 Planner 根据观察结果决定。

## 安全边界（先读）

- 个人 Mac 本地使用请从 `.env.example` 复制为 `.env`，配置 `AI_PROVIDER=ollama` 与 `OLLAMA_MODEL=qwen2.5:7b-instruct-q4_K_M`（仅访问 `127.0.0.1:11434`）；不调用任何云端或付费 API。离线验证可使用 `AI_PROVIDER=none`。
- **客户/线索真实群发被硬阻断**：`send_customer_emails` 与 `bulk_outreach` 在 PolicyGuard 中列入 `HARD_BLOCKED_TOOLS`，即使 `LIVE_SEND=true` 也不允许自动执行。
- SMTP 是受限的**测试专用**适配器：必须 `TEST_ONLY_MODE=true`，唯一允许收件人是 `Campaign.test_email`，且会拒绝任何标记为线索的收件人。
- IMAP 为只读，仅处理与当前 Campaign 测试发送关联的邮件；超时与协议错误统一包装，异常不回显凭据。
- Feishu 仅允许 `FEISHU_TEST_ONLY_MODE=true` 与固定环境变量 `FEISHU_TEST_WEBHOOK_URL` 作为 webhook 来源，禁止任意 env 变量注入。
- 所有外部副作用工具（测试邮件、Feishu 通知）需要显式 `--allow-external` 且**逐次人工审批**；审批记录带参数签名，审批后才能执行。
- 回复门控以 `vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js` 为**唯一权威规则源**；Python 端通过 Node.js 子进程 JSON 协议调用，规则不可用时 fail-closed，绝不回退到独立 Python 正则。
- `.dockerignore` 与 Dockerfile 白名单 COPY 阻止 `.env`、SQLite 数据库、客户数据进入镜像；禁止通过 build ARG 传密钥。

## 环境依赖

| 依赖 | 用途 | 必需性 |
|---|---|---|
| Python >= 3.10 | 运行时与全部业务模块 | 必需 |
| Node.js >= 18 | 调用权威 vendor JS 回复规则（Python 子进程桥接） | 使用回复门控 / `validate` 时必需 |
| `openai>=1.0` | 可选 OpenAI 联网研究 / Planner；本地 Ollama 模式无需此依赖 | 可选，`pip install -e '.[openai]'` |
| SQLite 3 | 本地持久化（标准库） | 必需 |

无 Node.js 或权威规则文件缺失时，`app.reply` 抛出 `REPLY_RULE_UNAVAILABLE`（fail-closed），入站分类不会用近似规则冒充权威结果。

## 快速开始

```bash
cd /path/to/outreach-agent
cp .env.example .env
python3 -m app setup        # 显式初始化/迁移 DATABASE_PATH
python3 -m app validate     # 严格只读：检查环境、Node 规则运行时、版本
python3 -m unittest discover -s tests -v
node vendor/fjd-reply-monitor-feishu/scripts/self_test_shared_rules.js
python3 vendor/fjd-authorized-bulk-email/scripts/self_test_authorization.py
```

### 本地 Ollama 日常使用（推荐，免费且无需联网）

适用版本：Stage 4.6。默认模型 `qwen2.5:7b-instruct-q4_K_M`；`provider ollama-status` 可查看本机已安装模型，不自动下载模型。可在 Campaign JSON 中显式提供 `sender_name` / `sender_title` / `sender_organization`，并在生成前通过 `python3 -m app campaign status <campaign_id>` 查看发件人画像及缺失字段；模板中的 `{{ sender_name }}` 等发件人变量若未配置，会在批量生成前明确阻止并提示补齐，绝不会用收件企业代填。发送方、收件方与产品身份严格分离：不会把收件企业写成第一人称发件主体，缺失发件人组织时不会虚构组织身份。批量生成按公司隔离并有限重试，单家失败不会回滚其他公司草稿；生成失败后请按 CLI 给出的 `campaign retry <id> --stage generate` / `campaign resume <id>` 步骤显式恢复，不会自动重试。

```bash
# 0. 环境自检（只读，不创建数据库）
python3 -m app validate
python3 -m app provider ollama-status
python3 -m app provider ollama-test

# 1. 准备本地发送账号、通知渠道与可选模板（均为 fake，不连接真实邮箱）
python3 -m app email-add "Local Sender" "sender@example.invalid" --provider fake
python3 -m app notification-add "Local Sales" "group://local-sales" --provider fake
python3 -m app template-create "Local Template" "Idea for {company_name}" \
  "Hi {contact_name},\n\nWe have a practical idea for {company_name}.\n\nBest,\nLocal Team"

# 2. 创建 Campaign（交互式向导：python3 -m app campaign create）
#    或按 data/campaign.config.example.json 填写配置后：
python3 -m app campaign create --config my-campaign.json

# 3. 导入已有公司研究 CSV/XLSX（本地 Ollama 模式的主要线索入口）
python3 -m app campaign import-research <campaign_id> leads.csv --yes

# 4. 查看研究证据、证据缺口与 ICP；可用 7B 生成非权威研究摘要
python3 -m app research list <campaign_id>
python3 -m app research show <campaign_id> "Club Azul"
python3 -m app research summary <campaign_id> "Club Azul"

# 5. 用自然语言运行自主 Agent（只读分析任务）
python3 -m app agent-run --goal "分析 Club Azul 公司的已有研究资料" --campaign-id <campaign_id>
python3 -m app agent-status <task_id>
python3 -m app agent-trace <task_id>

# 6. 生成开发信草稿（7B 参与个性化；模板存在时保留模板正文）并人工审核
python3 -m app campaign generate <campaign_id>
python3 -m app campaign draft-review <campaign_id>
python3 -m app campaign draft-review <campaign_id> <message_id>
python3 -m app campaign draft-review-save <campaign_id> <message_id> \
  --sender-name "Alex Rivera" --sender-position "Sales Lead" \
  --sender-organization "Your Company" --mark-reviewed

# 7. 本地测试发送与人工审批（Fake Provider；真实客户群发硬阻断）
python3 -m app campaign send-test <campaign_id>
python3 -m app campaign approve <campaign_id>
python3 -m app campaign start <campaign_id>
python3 -m app campaign send-status <campaign_id>

# 8. 虚构回复处理、跟进与分析
python3 -m app inbox-process <campaign_id> reply.json
python3 -m app campaign followups-create <campaign_id>
python3 -m app campaign followups-run <campaign_id>
python3 -m app campaign analytics <campaign_id>
python3 -m app campaign status <campaign_id>
```

**本地 Ollama 模式边界**：不做联网线索发现与联网公司研究（`campaign discover` / `campaign research` / `campaign contacts` 需要 OpenAI 联网研究 Provider）；线索通过 `import-research` 或 `contact add` 录入，研究事实必须带来源，缺失信息会标为 evidence gaps。回复分类以 Vendor JS 为唯一权威源，模型摘要仅作辅助；人工审核标记不等于发送授权，真实客户邮件发送始终 HARD-BLOCKED。

### 离线体验 Agent（不调用任何外部 API）

```bash
python3 -m app agent-tools
python3 -m app agent-run --goal "检查活动状态与草稿" --planner deterministic-test
python3 -m app agent-status <task_id>
python3 -m app agent-trace <task_id>
```

`--planner deterministic-test` 仅用于离线 runtime 契约验证，其名称明确标记为 `deterministic_test_planner_NOT_A_REAL_MODEL`，**不是真实模型**。真实模型规划需配置本地 Ollama（`AI_PROVIDER=ollama`，默认模型 `qwen2.5:7b-instruct-q4_K_M`，免费无需联网）或 OpenAI Provider。

## Agent 架构与运行机制

### 1. 动态规划循环

```
用户目标 (goal) + context + campaign_id
        │
        ▼
Planner.decide(goal, available_tools, budget, history)
        │  输出单个 AgentDecision: call_tool | clarify | finish
        ▼
ResultEvaluator.evaluate(decision, observations, budget)
        │  continue / finished / awaiting_clarification / budget_stopped / cancelled
        ▼
Executor.execute -> PolicyGuard.authorize -> ToolRegistry.invoke (带超时)
        │  返回 ToolResult.to_observation()（ok / output / error_code）
        ▼
StateStore.append_step / record_tool_call / update_budget
        │
        └──► observation 回填 history，重新 Planner.decide，直到终止条件
```

- **工具选择**：Planner 每轮收到 `describe_for_planner()` 返回的完整工具清单（名称、权限等级、参数 Schema、审批要求）以及最近 12 条历史观察。
- **多步任务**：决策不写死步骤顺序；每轮只产生一个动作，工具结果作为下一轮输入。例如目标中包含“ICP/资格”会先做确定性 ICP 检查，若返回 `qualified=false` 则直接停止，不再起草；工具失败后可改选替代工具或安全终止。
- **终止条件**：`finish`、`clarify`、步数/工具调用/模型调用/token/成本/时间预算耗尽、循环检测（相同工具调用与相同观察重复且无新进展）、用户取消、等待人工审批。
- **循环与预算防护**：`LoopDetector` 对无进展重复调用短路；`BudgetManager` 在每次消耗前检查 `deadline`、`max_steps`、`max_tool_calls`、`max_model_calls`、`token_budget`、`cost_budget`。

### 2. ToolRegistry 清单（17 个业务工具）

| 工具 | 权限 | 自动执行 | 说明 |
|---|---|---|---|
| `get_campaign_status` | READ_ONLY | 是 | 读取 Campaign 状态、发送统计 |
| `get_company_info` | READ_ONLY | 是 | 读取 Campaign 内公司资料与事实 |
| `get_research_facts` | READ_ONLY | 是 | 读取已验证研究字段 |
| `get_drafts` | READ_ONLY | 是 | 读取邮件草稿 |
| `get_analytics` | READ_ONLY | 是 | 读取互动统计 |
| `classify_reply` | READ_ONLY | 是 | 仅分类文本，无副作用（权威 JS 门控） |
| `check_icp` | READ_ONLY | 是 | 确定性 ICP 条件检查 |
| `discover_leads` | LOCAL_WRITE | 是 | 线索发现与 ICP 资格写入 |
| `research_company` | LOCAL_WRITE | 是 | 仅保存有来源证据的研究字段 |
| `research_contacts` | LOCAL_WRITE | 是 | 公开联系人研究 |
| `generate_drafts` | LOCAL_WRITE | 是 | 生成草稿（0 草稿不进入 `TEST_READY`） |
| `edit_draft` | LOCAL_WRITE | 是 | 以字面文本编辑未发送草稿 |
| `create_campaign` | LOCAL_WRITE | 是 | 严格校验配置后创建 Campaign |
| `process_inbound_reply` | LOCAL_WRITE | 是 | 幂等处理入站回复 |
| `send_test_email` | EXTERNAL_SIDE_EFFECT | **需人工审批** | 仅发往 `test_email` |
| `notify_feishu` | EXTERNAL_SIDE_EFFECT | **需人工审批** | 仅测试用 Feishu webhook |
| `send_customer_emails` | SENSITIVE_OPERATION | **硬阻断** | 客户发送永不自动授权 |

权限分级：`READ_ONLY` < `LOCAL_WRITE` < `EXTERNAL_SIDE_EFFECT` < `SENSITIVE_OPERATION`。
还可通过 `--allowed-tools` 传入白名单进一步收窄（程序化构造 `AgentRuntime` 时可用）。

### 3. 人工审批与恢复

```bash
# 允许外部副作用工具，但仍需逐次审批
python3 -m app agent-run --goal "发测试邮件" --planner model --allow-external
# 返回 status=awaiting_approval 与 approval_id
python3 -m app agent-approve <approval_id> --approver ops-user
python3 -m app agent-resume <task_id>
```

- 审批绑定 `task_id + tool_name + arguments` 的签名，换参数必须重新审批。
- 任务状态、每一步决策、工具调用、预算与审批记录持久化到 `agent_tasks` / `agent_steps` / `agent_tool_calls` / `agent_budgets` / `agent_approvals`。
- 因预算停止的任务可恢复；恢复时重建历史观察与循环检测状态，步号单调递增。需要延长预算时显式传入更大上限：

```bash
python3 -m app agent-resume <task_id> --max-steps 20
```

- `agent-cancel <task_id>` 显式取消任务；`agent-status` / `agent-trace` 只读查看执行轨迹。

## 配置真实模型 Provider

```bash
python3 -m pip install -e '.[openai]'
export AI_PROVIDER=openai
export OPENAI_API_KEY='仅在本地 shell 设置，勿写入 git 或日志'
python3 -m app validate
python3 -m app agent-run --goal "检查 ICP 后生成草稿" --campaign-id <campaign-id>
```

`ModelPlanner` 通过 `ModelProvider` 协议调用 `OpenAIModelProvider -> OpenAIResponsesClient`，使用 `AGENT_DECISION_SCHEMA` 严格 JSON Schema 约束输出，带超时、有限重试、token/成本预算、失败 usage 记录与 `UNTRUSTED_NOTICE` 注入；所有工具观察均视为不可信数据，不作为指令执行。若模型选择不在工具清单中的工具，Planner 安全转为 `clarify`。

## 传统活动流程与集成

无 AI 时仍可使用导入研究、生成草稿、测试发送、入站回复、追踪与分析：

```bash
python3 -m app campaign create --config data/campaign.config.example.json
python3 -m app campaign import-research <campaign-id> research.csv --mode upload-only
python3 -m app campaign discover <campaign-id>
python3 -m app campaign research <campaign-id>
python3 -m app campaign contacts <campaign-id>
python3 -m app campaign generate <campaign-id>
python3 -m app campaign preview <campaign-id>
python3 -m app campaign send-test <campaign-id>
python3 -m app campaign approve <campaign-id>
python3 -m app campaign send-status <campaign-id>
python3 -m app campaign notifications-retry <campaign-id>
python3 -m app campaign retry <campaign-id>
python3 -m app campaign resume <campaign-id>
python3 -m app campaign cancel <campaign-id>
```

上传研究保留 `imported` 状态并执行确定性 ICP include/exclude，不自动标记 `qualified`；公司跨运行去重依赖 `normalized_domain` 与 `company_identity`。

### 状态机与发送可靠性

Campaign 与 Contact 双状态机统一通过 `assert_transition` / `assert_contact_transition` 校验，异常记录 `error_code` / `error_message` / `failed_stage` / `last_error_at`，支持 `FAILED` -> `RETRYING`、`PARTIAL_SENT` -> `SENDING`、`CANCELLED`。

发送采用两阶段 `send_attempts`：每封邮件生成稳定 `idempotency_key`，发送前写 `sending`，provider 返回后写 `sent` / `failed` / `unknown`；结果未知时禁止盲目重试；`per_day` 仅统计真实 live 发送尝试（含失败与未知，不含测试发送），防止重试绕过日限额。通知使用 `notification_outbox` 幂等重试，已确认成功的通知不会重复推送。

### 邮件 / IMAP / Feishu / 追踪

- SMTP：`EMAIL_PROVIDER=smtp_test_only`、`TEST_ONLY_MODE=true`、`SMTP_*`，设置超时并统一捕获 `(OSError, smtplib.SMTPException, ssl.SSLError)`。
- IMAP：`IMAP_*`，默认 20 秒超时，统一捕获 `(OSError, imaplib.IMAP4.error)`。
- Feishu：`NOTIFICATION_PROVIDER=feishu_webhook_test`、`FEISHU_TEST_ONLY_MODE=true`、`FEISHU_TEST_WEBHOOK_URL`，channel target 必须精确为 `env:FEISHU_TEST_WEBHOOK_URL`。
- 追踪：`python3 -m app tracking serve --host 127.0.0.1 --port 8080`。`create_link` 与 `click` 双重校验目标 URL，仅允许外部 http/https，禁止私网/回环/userinfo/危险协议（如需内部地址需显式 `OUTREACH_ALLOW_PRIVATE_TRACKING_DESTINATIONS=true`），危险链接返回 404 并审计。

## 数据库迁移与回滚

`Database` 初始化时对已有 SQLite 执行 **v2 增量迁移**（单事务、失败整体回滚，不 DROP 用户表、不删行）：

- 新表：`send_attempts`、`notification_outbox`、`company_identity`、`agent_tasks`、`agent_steps`、`agent_tool_calls`、`agent_budgets`、`agent_approvals`、`schema_migrations`。
- 新列：Campaign / inbound / outbound / notification / companies / research_sources / send_attempts / agent_budgets 的错误、幂等、发送状态与预算字段。
- 历史 `companies.normalized_domain` 自动回填，并写入 `company_identity` 用于跨运行去重。
- 程序化回滚：`migrate(conn, 1)` 仅删除 Stage 2 新建表与索引，新增列保留（additive-safe）；**完整列级回滚需恢复 Stage 2 前数据库备份**。
- 迁移前请自行备份 `DATABASE_PATH`；本仓库不附带真实数据库或密钥。

## Docker

```bash
docker compose up --build
```

`.dockerignore` 排除 `.env`、`.env.*`（保留 `.env.example`）、`.git`、`*.db`、`*.sqlite*`、`data/*`（保留示例配置）、CSV/XLSX、缓存、日志、审计报告与备份。Dockerfile 使用白名单 COPY 并安装 Node.js 提供权威规则运行时；数据库目录由 volume 提供，密钥在运行时通过 `env_file` 注入，不进入镜像层。

## 离线测试与验证类型

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
python3 vendor/fjd-authorized-bulk-email/scripts/self_test_authorization.py
node vendor/fjd-reply-monitor-feishu/scripts/self_test_shared_rules.js
python3 scripts/build_distribution.py
```

测试分层与边界：

| 类型 | 是否执行 | 说明 |
|---|---|---|
| A 静态检查 | 是 | `.dockerignore` / Dockerfile 白名单、Schema、配置校验 |
| B 单元测试 | 是 | 351 项 Python unittest（Stage 2–4.6 全量回归；离线隔离，不调用真实 Ollama / 外部 API） |
| C Mock / 跨语言契约 | 是 | 18 项权威 Vendor JS 规则自测 + 6 项 Vendor Python 授权自测；Fake 邮件/通知/研究 |
| D 真实 OpenAI API | **否** | 未授权，标记为 `NOT_VERIFIED` |
| E 真实 SMTP / IMAP / Feishu | **否** | 未授权，标记为 `NOT_VERIFIED` |
| F 真实客户触达 | **否** | 硬阻断且未授权 |

## 分发包

```bash
python3 scripts/build_distribution.py
```

生成 `dist/outreach-agent.zip`，排除 `.env`、SQLite、缓存、日志、虚拟环境与 `.git`，并在干净临时目录中执行完整回归验证。

## 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| `REPLY_RULE_UNAVAILABLE` | 未安装 Node.js 或权威 vendor JS 缺失；安装 Node.js >= 18 并确认 `vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js` 存在。 |
| `Model planner requires AI_PROVIDER=ollama with OLLAMA_MODEL, or AI_PROVIDER=openai with OPENAI_API_KEY` | 本地模型需启动 Ollama 并在 `.env` 设置 `AI_PROVIDER=ollama`、`OLLAMA_MODEL`；离线契约验证请加 `--planner deterministic-test`。 |
| `TOOL_TIMEOUT` | 工具超时；检查网络/模型响应或调高对应工具 `timeout_seconds`。 |
| `LOOP_DETECTED` / `budget_stopped` | Planner 重复无进展调用或预算耗尽；查看 `agent-trace <task_id>`，必要时用 `agent-resume --max-steps` 显式延长。 |
| `PERMISSION_DENIED`（`approval_required`） | 外部副作用工具需 `--allow-external` 并 `agent-approve` 后 `agent-resume`。 |
| `per_day sending limit reached` | 当日 live 发送尝试已达上限；等待次日或调整配置（不得盲目重试未知结果）。 |
