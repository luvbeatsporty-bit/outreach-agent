# Outreach Agent

**Local AI Outreach Agent / Autonomous AI Agent (Stage 4.6)** — a free, locally runnable, human-in-the-loop outreach workspace for researching prospects, drafting personalized emails, classifying replies, and reviewing results. It plans tool-driven steps with a local [Ollama](https://ollama.com/) model (default: `qwen2.5:7b-instruct-q4_K_M`, loopback only), persists every decision in SQLite, and **never sends unattended customer email**.

> This branch publishes the local CLI/Agent product. The earlier Web App product remains intact on `main` and is not part of this workflow.

## Screenshots

The captures below are verbatim excerpts of real Stage 4.6 CLI runs against an isolated temporary SQLite database with Fake providers and synthetic demo data. No real Ollama inference, real mailbox connection, real customer data, or real email delivery is depicted. `...` marks omitted lines from longer JSON output.

**CLI main interface and Agent workflow**

![CLI main interface and Agent ToolRegistry](docs/screenshots/01-cli-overview.png)

The CLI exposes the full campaign lifecycle and `agent-tools` lists 17 permission-tiered tools; `send_customer_emails` is `SENSITIVE_OPERATION` and hard-blocked.

**Campaign / ICP lead management**

![Campaign status, sender profile preflight and ICP import](docs/screenshots/02-campaign-icp.png)

Campaign status displays ICP include/exclude rules and the sender profile preflight; imported research is checked against deterministic ICP rules.

**Company Research**

![Company research evidence](docs/screenshots/03-company-research.png)

Each company keeps sourced research fields, qualification status, contact records, and explicit evidence gaps.

**Email Draft Generation**

![Per-company isolated draft generation](docs/screenshots/04-draft-generation.png)

Draft generation runs per company with bounded safe retries; a single company failure does not roll back other drafts.

**Human review and risk checks**

![Human review and grounding checks](docs/screenshots/05-draft-review.png)

Every draft carries quality status, missing information, high-risk claim checks, and grounding evidence. `HUMAN_REVIEWED_WITH_WARNINGS` still means `NOT_AUTHORIZED`.

**Reply Classification**

![Reply classification via authoritative Vendor JS](docs/screenshots/06-reply-classification.png)

Reply intent and authoritative suppression come from the Vendor JS rule source (`v2026-08-04.7-human-reply-register`), invoked through Node.js.

**Follow-ups and Analytics**

![Follow-up gating and campaign analytics](docs/screenshots/07-followups-analytics.png)

Follow-ups require a new approval/send run and never auto-send; analytics reports only authoritative send, reply, interest, and suppression counts.

## Safety Boundaries (Read First)

- `send_customer_emails` and `bulk_outreach` are in `HARD_BLOCKED_TOOLS` inside `app/agent/policy.py`. Even with `LIVE_SEND=true`, customer/lead sending can never be auto-authorized.
- SMTP is a constrained **test-only** adapter: requires `TEST_ONLY_MODE=true`, accepts only `Campaign.test_email`, and rejects any lead recipient. IMAP is read-only and scoped to test-send threads. Feishu notifications require `FEISHU_TEST_ONLY_MODE=true` and the fixed `FEISHU_TEST_WEBHOOK_URL` env variable.
- External side-effect tools require explicit `--allow-external` plus **per-call human approval** bound to a signature of `task_id + tool_name + arguments`.
- Reply gating uses `vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js` as the **single authoritative rule source** via a Node.js subprocess JSON bridge. If unavailable, classification fails closed (`REPLY_RULE_UNAVAILABLE`) — never falling back to approximate Python regexes.
- `HUMAN_REVIEWED != SEND_AUTHORIZED`. Human edits re-run grounding, identity-boundary, and tiered claim-risk checks before any downstream step.
- Sender, recipient, and product identities are strictly separated: no recipient-company first-person sender statements, no inferred sender organization, and no model persona signatures.
- `.dockerignore` and the Dockerfile COPY whitelist prevent `.env`, SQLite databases, and customer data from entering images; no secrets are passed as Docker build args.

## Requirements

| Dependency | Purpose | Required |
|---|---|---|
| Python >= 3.10 | Runtime and all business modules | Yes |
| Node.js >= 18 | Authoritative Vendor JS reply rules (subprocess bridge) | Yes for reply gating / `validate` |
| SQLite 3 | Local persistence (standard library) | Yes |
| Ollama + `qwen2.5:7b-instruct-q4_K_M` | Free local Planner, research summary, and draft personalization | Recommended (no auto-download) |
| `openai>=1.0` | Optional OpenAI web research / Planner | Optional (`pip install -e '.[openai]'`) |

Ollama is contacted only at `http://127.0.0.1:11434` (`/api/tags`, `/api/generate`, `think: False`). No paid API key is required for the local daily workflow.

## Quick Start

```bash
cd outreach-agent
cp .env.example .env
# For the free local model, set AI_PROVIDER=ollama and
# OLLAMA_MODEL=qwen2.5:7b-instruct-q4_K_M in .env
python3 -m app setup        # explicit initialization/migration of DATABASE_PATH
python3 -m app validate     # read-only: environment, Node rules, version
python3 -m app provider ollama-status   # read-only localhost model check
python3 -m app provider ollama-test     # minimal structured-output check
python3 -W error::ResourceWarning -m unittest discover -s tests -v
node vendor/fjd-reply-monitor-feishu/scripts/self_test_shared_rules.js
python3 vendor/fjd-authorized-bulk-email/scripts/self_test_authorization.py
```

`validate` never creates a database. `provider ollama-*` never downloads models and never uses customer data.

## Daily Local Workflow (Ollama)

```bash
# 1. Fake local sender, notification channel, and reusable template (no real mailbox)
python3 -m app email-add "Local Sender" "sender@example.invalid" --provider fake
python3 -m app notification-add "Local Sales" "group://local-sales" --provider fake
python3 -m app template-create "Local Template" "Idea for {company_name}" \
  "Hi {contact_name},\n\nWe have a practical idea for {company_name}.\n\nBest,\nLocal Team"

# 2. Create a Campaign (interactive wizard: python3 -m app campaign create)
python3 -m app campaign create --config my-campaign.json

# 3. Import existing company research CSV/XLSX (primary lead entry in local Ollama mode)
python3 -m app campaign import-research <campaign_id> leads.csv --yes

# 4. Inspect sourced research, evidence gaps, and non-authoritative 7B summaries
python3 -m app research list <campaign_id>
python3 -m app research show <campaign_id> "Club Azul"
python3 -m app research summary <campaign_id> "Club Azul"

# 5. Run an autonomous Agent task (read-only analysis)
python3 -m app agent-run --goal "分析 Club Azul 公司的已有研究资料" --campaign-id <campaign_id>
python3 -m app agent-status <task_id>
python3 -m app agent-trace <task_id>

# 6. Generate drafts and perform human review
python3 -m app campaign status <campaign_id>
python3 -m app campaign generate <campaign_id>
python3 -m app campaign draft-review <campaign_id>
python3 -m app campaign draft-review <campaign_id> <message_id>
python3 -m app campaign draft-review-save <campaign_id> <message_id> \
  --sender-name "Alex Rivera" --sender-position "Sales Lead" \
  --sender-organization "Your Company" --mark-reviewed

# 7. Constrained test send and human approval (Fake provider; customer sending hard-blocked)
python3 -m app campaign send-test <campaign_id>
python3 -m app campaign approve <campaign_id>
python3 -m app campaign start <campaign_id>
python3 -m app campaign send-status <campaign_id>

# 8. Synthetic reply handling, follow-ups, and analytics
python3 -m app inbox-process <campaign_id> reply.json
python3 -m app campaign followups-create <campaign_id>
python3 -m app campaign followups-run <campaign_id>
python3 -m app campaign analytics <campaign_id>
python3 -m app campaign status <campaign_id>
```

**Local Ollama mode boundary**: no automatic web lead discovery or online company research (`campaign discover` / `campaign research` / `campaign contacts` require an OpenAI web-research provider). Leads enter via `import-research` or `contact add`; research facts must carry sources and gaps are explicit. `campaign status` shows the sender profile (`sender_name`, `sender_title`, `sender_organization`) and blocks batch generation when template sender variables are missing. Failed generation returns `recovery_steps` (`campaign retry <id> --stage generate` / `campaign resume <id>`); no unattended auto-retry.

### Offline Agent contract check (no external API)

```bash
python3 -m app agent-tools
python3 -m app agent-run --goal "检查活动状态与草稿" --planner deterministic-test
python3 -m app agent-status <task_id>
python3 -m app agent-trace <task_id>
```

`--planner deterministic-test` identifies itself as `deterministic_test_planner_NOT_A_REAL_MODEL` and is only for offline runtime contract verification. Real planning requires local Ollama (`AI_PROVIDER=ollama`) or an explicitly configured OpenAI provider.

## Architecture and Core Capabilities

```text
Goal + context + campaign_id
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
        +---> observation feeds next Planner.decide until a termination condition
```

- **Dynamic planning & bounded budgets**: `LoopDetector` short-circuits no-progress repetition; `BudgetManager` enforces `deadline`, `max_steps`, `max_tool_calls`, `max_model_calls`, `token_budget`, and `cost_budget`. Tasks and approvals persist in `agent_tasks`, `agent_steps`, `agent_tool_calls`, `agent_budgets`, and `agent_approvals`.
- **17 tool tiers**: `READ_ONLY` (7), `LOCAL_WRITE` (7), `EXTERNAL_SIDE_EFFECT` (2) requiring per-call approval, and `SENSITIVE_OPERATION` (1: `send_customer_emails`) hard-blocked.
- **Quality & claim grounding**: four draft states (`VERIFIED`, `NEEDS_REVIEW`, `INSUFFICIENT_EVIDENCE`, `REJECTED`); general value propositions are allowed, while specific benefits, quantified outcomes, automation claims, and completed-case claims require `VERIFIED_FACTS`. `email_notes` is treated as instruction, never evidence.
- **Batch isolation**: each company is generated, saved, and failure-recorded independently with at most two bounded safe retries; deterministic fact/identity rejections are not retried.
- **State machine & send reliability**: two-phase `send_attempts` with stable `idempotency_key`, `UNKNOWN` fail-closed (no blind retry), `per_day` counting real live attempts only, and idempotent `notification_outbox` retries.

## Configuration

Copy `.env.example` to `.env` and keep real credentials local only.

| Variable | Default / example | Notes |
|---|---|---|
| `AI_PROVIDER` | `none` (set `ollama` for daily use) | `none` / `ollama` / `fake` / `openai` |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Loopback only |
| `OLLAMA_MODEL` | `qwen2.5:7b-instruct-q4_K_M` | Default Stage 4.6 model; no auto-download |
| `DATABASE_PATH` | `data/outreach.db` | Local SQLite; never committed |
| `LIVE_SEND` | `false` | Cannot unlock customer sending |
| `EMAIL_PROVIDER` / `NOTIFICATION_PROVIDER` | `fake` / `fake` | Hermetic defaults |
| `TEST_ONLY_MODE` / `FEISHU_TEST_ONLY_MODE` | `false` / `false` | Gate constrained test integrations |
| `OUTREACH_POLICY_SIGNING_KEY` | empty | Optional HMAC key for approval signatures |

Campaign JSON can optionally declare `sender_name`, `sender_title`, and `sender_organization`. See `data/campaign.config.example.json` for the full schema.

## Data, Migration and Docker

`Database` performs an additive, single-transaction v2 SQLite migration (no DROP of user tables, no row deletion) and backfills `normalized_domain` / `company_identity` for cross-run deduplication. Programmatic rollback is `migrate(conn, 1)`; full column rollback requires a pre-Stage-2 backup. Back up `DATABASE_PATH` before migrating.

```bash
docker compose up --build
```

Dockerfile uses a whitelist COPY and installs Node.js for the authoritative reply rules; the database is supplied by a mounted volume and secrets are injected only at runtime.

## Verification and Test Results

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
node vendor/fjd-reply-monitor-feishu/scripts/self_test_shared_rules.js
python3 vendor/fjd-authorized-bulk-email/scripts/self_test_authorization.py
python3 -m app validate
python3 scripts/build_distribution.py
```

| Layer | Status | Result |
|---|---|---|
| Python unittest (Stage 2–4.6 offline regression) | Executed | **351 passed, 0 failed** |
| Vendor JS authoritative rule self-test | Executed | **18 checks passed** (`v2026-08-04.7-human-reply-register`) |
| Vendor Python authorization self-test | Executed | **6 checks passed** |
| Real Ollama inference / OpenAI / Tavily | Not executed | `NOT_VERIFIED` in offline tests (`tests/offline_isolation.py` pins Fake/NoAI providers) |
| Real SMTP / IMAP / Feishu | Not executed | `NOT_VERIFIED` |
| Real customer outreach | Not executed | Hard-blocked and unauthorized |

`scripts/build_distribution.py` builds a secret-free `dist/outreach-agent.zip` and runs a complete regression inside a clean temporary directory.

## Visual Assets and Documentation Notes

- The 7 screenshots above are the **real CLI captures** generated from an isolated Stage 4.6 demo run. They are stored as repository-relative PNGs under `docs/screenshots/` and load directly on GitHub.
- The original `main` branch screenshots depict the earlier Web App UI (`app/web.py`), which is not part of this branch; they are intentionally not reused here to avoid showing an interface that does not exist in Stage 4.6.
- **Missing assets**: there is no GUI/dashboard in Stage 4.6, so no Web UI screenshots, GIF walkthroughs, or live Ollama model-output captures are published. To add live-model visual evidence later, run `python3 -m app provider ollama-test` and the `python3 -m app campaign generate` workflow with `AI_PROVIDER=ollama` on your own machine and capture the terminal output.

## Troubleshooting

| Symptom | Cause / Remedy |
|---|---|
| `REPLY_RULE_UNAVAILABLE` | Node.js >= 18 or `vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js` missing; install Node.js and confirm the file exists. |
| `Model planner requires AI_PROVIDER=ollama with OLLAMA_MODEL, or AI_PROVIDER=openai with OPENAI_API_KEY` | Start Ollama and set `AI_PROVIDER=ollama` + `OLLAMA_MODEL`; for offline contract checks add `--planner deterministic-test`. |
| `TOOL_TIMEOUT` | Tool or local model timed out; check service response or raise the tool `timeout_seconds`. |
| `LOOP_DETECTED` / `budget_stopped` | Repeated no-progress calls or exhausted budget; inspect `agent-trace <task_id>` and resume with `agent-resume --max-steps`. |
| `PERMISSION_DENIED` (`approval_required`) | External side-effect tools require `--allow-external`, then `agent-approve` and `agent-resume`. |
| `per_day sending limit reached` | Daily live attempt cap reached; wait or adjust configuration (never blindly retry an `UNKNOWN` result). |
