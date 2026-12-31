"""Stage 2 CLI: unified structured errors, read-only validate, isolated demo."""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from . import VERSION, PROJECT_STAGE
from .agent.policy import signature_diagnostics
from .config import ProviderSettings
from .db import Database
from .demo import run_fake_e2e
from .errors import OutreachError, to_error
from .factory import create_engine
from .importer import load_research
from .integrations.email import SMTPTestEmailProvider
from .integrations.inbox import IMAPTestInboxProvider
from .models import CampaignConfig, InboundMessage
from .reply import check_node_runtime
from .tracking_server import assert_schema_ready, serve_tracking
from .wizard import create_campaign_wizard
from .workflow import demo_config


READ_ONLY_COMMANDS = frozenset({
    "agent-status", "agent-trace", "agent-tools", "recovery-check",
    "campaign-status", "campaign-analytics", "campaign-preview", "campaign-send-status",
})


def _db(*, readonly: bool = False) -> Database:
    return Database(os.getenv("DATABASE_PATH", "data/outreach.db"), readonly=readonly)


def _is_readonly_command(args) -> bool:
    if args.command in READ_ONLY_COMMANDS:
        return True
    if args.command == "campaign" and getattr(args, "campaign_command", "") in {"status", "analytics", "preview", "send-status", "draft-review"}:
        return True
    if args.command == "research" and getattr(args, "research_command", "") in {"list", "show", "summary"}:
        return True
    return False


def _json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app", description=f"Outreach Agent {VERSION} ({PROJECT_STAGE})")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="initialize SQLite and show local safe environment")
    mg = sub.add_parser("migrate", help="explicitly migrate DATABASE_PATH after operator authorization")
    mg.add_argument("--confirm", action="store_true", help="required explicit authorization to modify schema")
    mg.add_argument("--target", type=int, default=None, help="target schema version (default: latest)")
    sub.add_parser("recover-startup", help="reconcile orphaned in-flight states (local writes only, no external calls)")
    sub.add_parser("recovery-check", help="read-only preview of orphan recovery candidates (no writes, no external calls)")
    sub.add_parser("validate", help="validate settings and hard live-send block (read-only, never creates a database)")
    sub.add_parser("demo-e2e", help="run a complete local Fake Provider E2E demo in an isolated temporary database")
    sub.add_parser("demo-ai-research", help="run OpenAI web research through draft preview only; never sends")
    e = sub.add_parser("email-add"); e.add_argument("name"); e.add_argument("email"); e.add_argument("--provider", default="fake"); e.add_argument("--credential-reference", default="")
    n = sub.add_parser("notification-add"); n.add_argument("name"); n.add_argument("target"); n.add_argument("--provider", default="fake"); n.add_argument("--credential-reference", default="")
    t = sub.add_parser("template-create"); t.add_argument("name"); t.add_argument("subject"); t.add_argument("body"); t.add_argument("--mode", default="user_template")

    c = sub.add_parser("campaign-create"); c.add_argument("config", type=Path); c.add_argument("--live-send", action="store_true", help="accepted for compatibility but always ignored; real live send is hard-blocked")
    for name in ("discover", "research", "contacts", "generate", "preview", "send-test", "approve", "start", "status", "analytics", "followups-create", "followups-run", "retry", "resume", "cancel", "notifications-retry", "send-status"):
        x = sub.add_parser(f"campaign-{name}"); x.add_argument("campaign_id")
    cf = sub.add_parser("campaign-fail"); cf.add_argument("campaign_id"); cf.add_argument("--reason", required=True)
    sr = sub.add_parser("campaign-send-resolve", help="record a human determination for an UNKNOWN send result")
    sr.add_argument("campaign_id"); sr.add_argument("--attempt-id", required=True)
    sr.add_argument("--verdict", choices=("CONFIRMED_SENT", "CONFIRMED_NOT_SENT", "UNKNOWN"), required=True)
    sr.add_argument("--operator", required=True); sr.add_argument("--basis", required=True)

    campaign = sub.add_parser("campaign", help="interactive and grouped campaign commands")
    campaign_sub = campaign.add_subparsers(dest="campaign_command", required=True)
    create = campaign_sub.add_parser("create", help="start interactive Campaign wizard or create from JSON")
    create.add_argument("--config", type=Path, help="non-interactive JSON CampaignConfig")
    create.add_argument("--live-send", action="store_true", help="ignored: real live send is hard-blocked")
    imp = campaign_sub.add_parser("import-research", help="import CSV/XLSX existing research and optionally selectively enrich missing fields")
    imp.add_argument("campaign_id"); imp.add_argument("file", type=Path)
    imp.add_argument("--mode", choices=("upload-only", "upload-and-enrich"), default="upload-only")
    imp.add_argument("--mapping-json", default="", help='JSON mapping, e.g. {"company_name":"Company"}')
    imp.add_argument("--yes", action="store_true", help="accept proposed mapping without interactive confirmation")
    for name in ("discover", "research", "contacts", "generate", "preview", "status", "analytics", "send-status", "notifications-retry"):
        x = campaign_sub.add_parser(name); x.add_argument("campaign_id")
    draft_review = campaign_sub.add_parser("draft-review", help="view Draft quality status, missing information and evidence summary")
    draft_review.add_argument("campaign_id"); draft_review.add_argument("message_id", nargs="?")
    draft_review_save = campaign_sub.add_parser("draft-review-save", help="supplement sender info, edit Draft and re-run grounding check (never authorizes sending)")
    draft_review_save.add_argument("campaign_id"); draft_review_save.add_argument("message_id")
    draft_review_save.add_argument("--sender-name", default=None); draft_review_save.add_argument("--sender-position", default=None)
    draft_review_save.add_argument("--sender-organization", default=None)
    draft_review_save.add_argument("--subject", default=None); draft_review_save.add_argument("--body", default=None)
    draft_review_save.add_argument("--mark-reviewed", action="store_true"); draft_review_save.add_argument("--operator", default="human")
    draft_edit = campaign_sub.add_parser("draft-edit", help="edit a local unsent AI draft")
    draft_edit.add_argument("campaign_id"); draft_edit.add_argument("message_id"); draft_edit.add_argument("--subject", required=True); draft_edit.add_argument("--body", required=True)
    draft_save = campaign_sub.add_parser("draft-save-template", help="save a local unsent draft as a reusable template")
    draft_save.add_argument("campaign_id"); draft_save.add_argument("message_id"); draft_save.add_argument("name")
    x = campaign_sub.add_parser("send-test"); x.add_argument("campaign_id")
    x = campaign_sub.add_parser("approve"); x.add_argument("campaign_id")
    x = campaign_sub.add_parser("start"); x.add_argument("campaign_id")
    x = campaign_sub.add_parser("retry"); x.add_argument("campaign_id"); x.add_argument("--stage", default="")
    x = campaign_sub.add_parser("resume"); x.add_argument("campaign_id")
    x = campaign_sub.add_parser("cancel"); x.add_argument("campaign_id")
    x = campaign_sub.add_parser("fail"); x.add_argument("campaign_id"); x.add_argument("--reason", required=True)
    for name in ("followups-create", "followups-run"):
        x = campaign_sub.add_parser(name, help="create or review pending follow-ups (never auto-sends)")
        x.add_argument("campaign_id")
    sr_group = campaign_sub.add_parser("send-resolve", help="record a human determination for an UNKNOWN send result")
    sr_group.add_argument("campaign_id"); sr_group.add_argument("--attempt-id", required=True)
    sr_group.add_argument("--verdict", choices=("CONFIRMED_SENT", "CONFIRMED_NOT_SENT", "UNKNOWN"), required=True)
    sr_group.add_argument("--operator", required=True); sr_group.add_argument("--basis", required=True)

    i = sub.add_parser("inbox-process"); i.add_argument("campaign_id"); i.add_argument("message_json", type=Path)
    research = sub.add_parser("research", help="view or edit imported/manual research")
    research_sub = research.add_subparsers(dest="research_command", required=True)
    rl = research_sub.add_parser("list"); rl.add_argument("campaign_id")
    rs = research_sub.add_parser("show"); rs.add_argument("campaign_id"); rs.add_argument("company")
    rsum = research_sub.add_parser("summary", help="model-assisted summary of existing sourced research (read-only, non-authoritative)")
    rsum.add_argument("campaign_id"); rsum.add_argument("company")
    redit = research_sub.add_parser("edit"); redit.add_argument("campaign_id"); redit.add_argument("company"); redit.add_argument("--field", required=True); redit.add_argument("--value", default=""); redit.add_argument("--status", default="PROVIDED"); redit.add_argument("--source-url", default=""); redit.add_argument("--note", default="")
    contact = sub.add_parser("contact", help="manage manual contacts")
    contact_sub = contact.add_subparsers(dest="contact_command", required=True)
    ca = contact_sub.add_parser("add"); ca.add_argument("campaign_id"); ca.add_argument("company"); ca.add_argument("--name", default=""); ca.add_argument("--role", default=""); ca.add_argument("--email", default=""); ca.add_argument("--source", default="USER_PROVIDED"); ca.add_argument("--note", default="")
    ce = contact_sub.add_parser("edit"); ce.add_argument("campaign_id"); ce.add_argument("contact_id"); ce.add_argument("--name"); ce.add_argument("--role"); ce.add_argument("--email"); ce.add_argument("--status"); ce.add_argument("--source"); ce.add_argument("--note")
    provider = sub.add_parser("provider", help="safe test-only integration checks")
    provider_sub = provider.add_subparsers(dest="provider_command", required=True)
    pet = provider_sub.add_parser("email-test"); pet.add_argument("email_account_id")
    pit = provider_sub.add_parser("inbox-test")
    provider_sub.add_parser("ollama-status", help="read-only localhost Ollama availability check (no database access)")
    provider_sub.add_parser("ollama-test", help="minimal localhost Ollama structured-output test (no customer data)")
    inbox = sub.add_parser("inbox", help="read only matching replies for a test campaign")
    inbox_sub = inbox.add_subparsers(dest="inbox_command", required=True)
    im = inbox_sub.add_parser("monitor"); im.add_argument("campaign_id")
    tracking = sub.add_parser("tracking", help="run local tracking redirect")
    tracking_sub = tracking.add_subparsers(dest="tracking_command", required=True)
    ts = tracking_sub.add_parser("serve"); ts.add_argument("--host", default="127.0.0.1"); ts.add_argument("--port", type=int, default=8080)

    ar = sub.add_parser("agent-run", help="run an autonomous Agent task from a natural-language goal")
    ar.add_argument("--goal", required=True); ar.add_argument("--campaign-id", default=None)
    ar.add_argument("--planner", choices=("model", "deterministic-test"), default="model")
    ar.add_argument("--max-steps", type=int, default=12); ar.add_argument("--max-tool-calls", type=int, default=20)
    ar.add_argument("--max-model-calls", type=int, default=12); ar.add_argument("--timeout-seconds", type=int, default=120)
    ar.add_argument("--token-budget", type=int, default=40000); ar.add_argument("--cost-budget", type=float, default=1.0)
    ar.add_argument("--allow-external", action="store_true", help="enable approval-gated external tools (still requires per-call human approval)")
    ar.add_argument("--context-json", default="{}", help="JSON context for tool arguments")
    sub.add_parser("agent-tools", help="list registered Agent tools and permission tiers")
    a_status = sub.add_parser("agent-status"); a_status.add_argument("task_id")
    a_trace = sub.add_parser("agent-trace"); a_trace.add_argument("task_id")
    a_resume = sub.add_parser("agent-resume"); a_resume.add_argument("task_id")
    a_resume.add_argument("--max-steps", type=int, default=None); a_resume.add_argument("--max-tool-calls", type=int, default=None)
    a_resume.add_argument("--allow-external", action="store_true", help="enable approval-gated external tools (still requires per-call human approval)")
    a_approve = sub.add_parser("agent-approve"); a_approve.add_argument("approval_id"); a_approve.add_argument("--approver", required=True)
    a_cancel = sub.add_parser("agent-cancel"); a_cancel.add_argument("task_id")
    return p


def _demo_ai_research(db: Database) -> dict[str, Any]:
    settings = ProviderSettings.from_env()
    settings.validate()
    if settings.provider_mode != "openai":
        raise OutreachError("demo-ai-research requires PROVIDER_MODE=openai; no real research was attempted.", details={"code": "CONFIGURATION_ERROR"})
    if not os.getenv("OPENAI_API_KEY"):
        raise OutreachError("OPENAI_API_KEY is required for demo-ai-research; no real research was attempted.", details={"code": "CONFIGURATION_ERROR"})
    engine = create_engine(db)
    sender_id = engine.add_email_account("AI demo sender (draft only)", "fake", "draft-only@example.invalid", "")
    config = demo_config(sender_id, "")
    config.name = "AI Web Research Draft Preview (No Send)"
    config.test_email = ""
    config.test_notification_channel_id = None
    config.follow_up_rules = {"enabled": False}
    campaign_id = engine.create_campaign(config, live_send=False)
    coverage = engine.discover(campaign_id)
    research = engine.research_campaign(campaign_id)
    contacts = engine.research_contacts(campaign_id)
    drafts = engine.generate(campaign_id)
    usage = [dict(row) for row in db.fetchall("SELECT provider,model,operation,SUM(request_count) AS requests,SUM(search_count) AS searches,SUM(COALESCE(input_tokens,0)) AS input_tokens,SUM(COALESCE(output_tokens,0)) AS output_tokens,SUM(COALESCE(total_tokens,0)) AS total_tokens FROM usage_logs WHERE campaign_id=? GROUP BY provider,model,operation ORDER BY operation", (campaign_id,))]
    return {
        "ok": True, "campaign_id": campaign_id, "provider_mode": settings.provider_mode,
        "coverage": coverage, "research": research, "contacts": contacts, "drafts": drafts,
        "preview": engine.preview(campaign_id), "usage": usage,
        "safety": {"stopped_after": "draft_preview", "send_test_called": False, "approve_called": False, "start_called": False, "notifications_called": False, "followups_called": False, "real_live_send": "hard blocked"},
    }


def _ollama_diagnostics(settings) -> dict[str, Any]:
    """Offline configuration diagnostics only; never performs a network request."""
    return {
        "base_url": settings.ollama_base_url,
        "model": settings.ollama_model,
        "configured": settings.provider_mode == "ollama" and bool(settings.ollama_model),
        "local_only": True,
        "test_connection_command": "python3 -m app provider ollama-status",
        "inference_test_command": "python3 -m app provider ollama-test",
    }


def _generation_recovery_hint(args, exc: BaseException) -> dict[str, Any] | None:
    """Stage 4.5 P3-02: show the exact recovery commands after a failed generation."""
    is_generate = (args.command == "campaign-generate" or
                   (args.command == "campaign" and getattr(args, "campaign_command", "") == "generate"))
    if not is_generate:
        return None
    campaign_id = getattr(args, "campaign_id", None)
    if not campaign_id:
        return None
    if getattr(exc, "code", "") == "CONFIGURATION_ERROR" and "sender" in str(exc).lower():
        return {
            "message": "Sender profile preflight failed before batch generation; no drafts were created.",
            "commands": [
                f"python3 -m app campaign status {campaign_id}",
                "Set sender_name / sender_title / sender_organization in the Campaign JSON config and re-run "
                f"'python3 -m app campaign create --config <updated.json>' or update the campaign config, "
                f"then run 'python3 -m app campaign generate {campaign_id}'",
                f"python3 -m app campaign draft-review {campaign_id}",
            ],
            "note": "Recipient company facts are never substituted into sender fields. "
                    "No automatic recovery, retry, or duplicate draft/email creation is performed.",
        }
    details = getattr(exc, "details", {}) or {}
    current = details.get("current") or ""
    if not current:
        try:
            row = _db(readonly=True).fetchone("SELECT status FROM campaigns WHERE id=?", (campaign_id,))
            current = row["status"] if row else ""
        except Exception:
            current = ""
    if current not in {"FAILED", "RETRYING"}:
        return None
    return {
        "current_status": current,
        "message": "Campaign generation is in a failed/recovery state; do not re-run 'campaign generate' directly.",
        "commands": [
            f"python3 -m app campaign status {campaign_id}",
            f"python3 -m app campaign draft-review {campaign_id}",
            f"python3 -m app campaign retry {campaign_id} --stage generate",
        ],
        "alternative": f"python3 -m app campaign resume {campaign_id}",
        "note": "Resolve the underlying cause first (supplement research/sender profile or review incomplete drafts). "
                "No automatic recovery, automatic retry, or duplicate draft/email creation is performed.",
    }


def _agent_runtime(db: Database, engine, args):
    from .agent import AgentRuntime, BudgetConfig, DeterministicTestPlanner, ModelPlanner
    from .model_provider import OpenAIModelProvider
    from .openai_provider import OpenAIResponsesClient

    planner_mode = getattr(args, "planner", "model")
    # Read-only/state-only commands never need a live model planner.
    if args.command in {"agent-status", "agent-trace", "agent-approve", "agent-cancel"}:
        planner_mode = "deterministic-test"
    elif args.command == "agent-resume":
        row = db.fetchone("SELECT planner FROM agent_tasks WHERE id=?", (args.task_id,))
        if row and "NOT_A_REAL_MODEL" in (row["planner"] or ""):
            planner_mode = "deterministic-test"
    if planner_mode == "model":
        settings = ProviderSettings.from_env()
        if settings.provider_mode == "ollama":
            from .ollama_provider import OllamaClient, OllamaModelProvider
            if not settings.ollama_model:
                raise OutreachError(
                    "Ollama model planner requires OLLAMA_MODEL to be set; install a local model or use --planner deterministic-test.",
                    details={"code": "CONFIGURATION_ERROR"},
                )
            planner = ModelPlanner(OllamaModelProvider(settings, client=OllamaClient(settings, db=None)))
        elif settings.openai_available:
            planner = ModelPlanner(OpenAIModelProvider(OpenAIResponsesClient(db, settings), settings))
        else:
            raise OutreachError("Model planner requires AI_PROVIDER=ollama with OLLAMA_MODEL, or AI_PROVIDER=openai with OPENAI_API_KEY; use --planner deterministic-test for offline runtime validation.", details={"code": "CONFIGURATION_ERROR"})
    else:
        planner = DeterministicTestPlanner()
    budget = BudgetConfig(max_steps=getattr(args, "max_steps", 12) or 12, max_tool_calls=getattr(args, "max_tool_calls", 20) or 20,
                          max_model_calls=getattr(args, "max_model_calls", 12) or 12, timeout_seconds=getattr(args, "timeout_seconds", 120) or 120,
                          token_budget=getattr(args, "token_budget", 40000) or 40000, cost_budget=getattr(args, "cost_budget", 1.0) or 1.0)
    return AgentRuntime(db, engine, planner=planner, budget_config=budget, allow_external=getattr(args, "allow_external", False))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db: Database | None = None
    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        settings = ProviderSettings.from_env()
        settings.validate()
        if args.command == "validate":
            # AUD-P3-05: strictly read-only; never touches or creates a SQLite database.
            rules = check_node_runtime()
            _json({
                "ok": True, "version": VERSION, "stage": PROJECT_STAGE,
                "ai_provider": settings.provider_mode, "openai_api_key_configured": bool(os.getenv("OPENAI_API_KEY")),
                "ai_research_available": settings.openai_available,
                "test_mode": settings.test_mode,
                "ollama": _ollama_diagnostics(settings),
                "models": {"research": settings.research_model, "email": settings.email_model, "reply": settings.reply_model, "schema": settings.schema_model},
                "email_provider": os.getenv("EMAIL_PROVIDER", "fake"),
                "email_credentials_configured": all(bool(os.getenv(x)) for x in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD")),
                "imap_credentials_configured": all(bool(os.getenv(x)) for x in ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD")),
                "notification_provider": os.getenv("NOTIFICATION_PROVIDER", "fake"),
                "feishu_test_webhook_configured": bool(os.getenv("FEISHU_TEST_WEBHOOK_URL")),
                "reply_rules": rules,
                "signing": signature_diagnostics(),
                "live_send_block": "hard-blocked for customer/lead recipients; only constrained test recipients may be used",
            })
            return 0
        if args.command == "provider" and args.provider_command in {"ollama-status", "ollama-test"}:
            # Stage 4.0: loopback-only local model diagnostics; no database access.
            from .ollama_provider import OllamaClient, OllamaProviderError
            try:
                settings.validate()
                client = OllamaClient(settings)
                if args.provider_command == "ollama-status":
                    _json(client.health())
                    return 0
                if not client.model:
                    raise OutreachError("OLLAMA_MODEL is not configured; set it in .env before running ollama-test.", details={"code": "CONFIGURATION_ERROR"})
                schema = {"type": "object", "additionalProperties": False,
                          "properties": {"ok": {"type": "boolean"}, "echo": {"type": "string"}},
                          "required": ["ok", "echo"]}
                data, meta = client.structured(
                    operation="local_connection_test",
                    instructions='Return a JSON object with "ok" true and "echo" set to "local-test".',
                    input_text="{}", schema_name="local_connection_test", schema=schema,
                )
                _json({"ok": bool(data.get("ok")) and data.get("echo") == "local-test",
                       "real_local_inference": "PASS", "provider": "ollama", "model": client.model,
                       "base_url": client.base_url, "usage": meta.get("usage"), "external_calls": 0})
                return 0
            except OllamaProviderError as exc:
                _json(exc.to_dict())
                return exc.exit_code
        if args.command == "demo-e2e":
            # AUD-P2-09 / P3-05: use an isolated temporary DB by default; never pollute production DB.
            explicit = os.getenv("OUTREACH_DEMO_DB", "").strip()
            if explicit:
                db = Database(explicit)
                result = run_fake_e2e(db)
            else:
                temp_ctx = tempfile.TemporaryDirectory(prefix="outreach-demo-")
                db = Database(Path(temp_ctx.name) / "demo.sqlite3")
                result = run_fake_e2e(db)
            _json({**result, "database_isolation": "explicit" if explicit else "temporary"})
            return 0
        if args.command == "migrate":
            if not args.confirm:
                raise OutreachError("Explicit --confirm is required to migrate DATABASE_PATH; "
                                    "starting services never migrates implicitly.",
                                    details={"code": "MIGRATION_CONFIRMATION_REQUIRED"})
            db = Database(os.getenv("DATABASE_PATH", "data/outreach.db"),
                          ensure_schema=True, migrate_to=args.target)
            _json({"ok": True, "migration": "explicit", **db.health(),
                   "permissions": db.permissions_report()})
            return 0
        if args.command == "tracking":
            # Stage 3.9 P3-03: start without schema creation or implicit migration.
            db = Database(os.getenv("DATABASE_PATH", "data/outreach.db"), ensure_schema=False)
            assert_schema_ready(db)
            serve_tracking(str(db.path), args.host, args.port)
            return 0
        readonly_cmd = _is_readonly_command(args)
        if args.command == "agent-tools":
            # Tool listing needs no persistent database at all; in-memory only.
            db = Database(":memory:", ensure_schema=False)
            from .agent import AgentRuntime, DeterministicTestPlanner
            runtime = AgentRuntime(db, create_engine(db), planner=DeterministicTestPlanner())
            _json({"planner": runtime.planner.name, "signing": signature_diagnostics(),
                   "tools": runtime.registry.describe_for_planner()})
            return 0
        db = _db(readonly=readonly_cmd)
        if args.command == "setup":
            _json({"ok": True, **db.health(), "permissions": db.permissions_report(),
                   "signing": signature_diagnostics(),
                   "ai_provider": settings.provider_mode, "ai_research_available": settings.openai_available,
                   "test_mode": settings.test_mode, "ollama": _ollama_diagnostics(settings),
                   "version": VERSION, "stage": PROJECT_STAGE, "live_send_block": "hard-blocked for customer/lead recipients",
                   "note": "setup intentionally initializes/migrates DATABASE_PATH."})
            return 0
        if args.command == "recovery-check":
            from .recovery import recovery_status
            _json({"ok": True, "read_only": True, "candidates": recovery_status(db),
                   "trigger": "explicit_operator", "automatic_resend": False})
            return 0
        if args.command == "recover-startup":
            from .recovery import recover_startup
            counts = recover_startup(db)
            db.audit("Recovery Check Completed", None, "recovery", "startup",
                     {"counts": counts, "external_calls": 0, "automatic_resend": False})
            _json({"ok": True, **counts, "external_calls": 0, "automatic_resend": False})
            return 0
        if args.command == "demo-ai-research":
            _json(_demo_ai_research(db)); return 0

        engine = create_engine(db)
        if args.command.startswith("agent-"):
            runtime = _agent_runtime(db, engine, args)
            if args.command == "agent-status":
                task = runtime.state.load_task(args.task_id)
                if not task: raise KeyError(args.task_id)
                _json({"task": task, "steps": runtime.state.get_steps(args.task_id), "budget": runtime.state.get_budget(args.task_id)})
                return 0
            if args.command == "agent-trace":
                _json(runtime.trace(args.task_id)); return 0
            if args.command == "agent-resume":
                from .agent import BudgetConfig
                extension = None
                if args.max_steps is not None or args.max_tool_calls is not None:
                    saved = runtime.state.get_budget(args.task_id) or {}
                    if not saved:
                        raise KeyError(args.task_id)
                    extension = BudgetConfig(
                        max_steps=args.max_steps or int(saved["max_steps"]),
                        max_tool_calls=args.max_tool_calls or int(saved["max_tool_calls"]),
                        max_model_calls=int(saved["max_model_calls"]),
                        timeout_seconds=int(saved["timeout_seconds"]),
                        token_budget=int(saved.get("token_budget") or 40000),
                        cost_budget=float(saved.get("cost_budget") or 1.0),
                    )
                _json(runtime.resume(args.task_id, budget_config=extension)); return 0
            if args.command == "agent-approve":
                _json(runtime.approve(args.approval_id, approver=args.approver)); return 0
            if args.command == "agent-cancel":
                _json(runtime.cancel(args.task_id)); return 0
            if args.command == "agent-run":
                context = json.loads(args.context_json)
                _json(runtime.run(args.goal, campaign_id=args.campaign_id, context=context))
                return 0
        if args.command == "email-add": print(engine.add_email_account(args.name, args.provider, args.email, args.credential_reference)); return 0
        if args.command == "notification-add": print(engine.add_notification_channel(args.name, args.provider, args.target, args.credential_reference)); return 0
        if args.command == "template-create": _json(dict(zip(("template_id", "version"), engine.add_template(args.name, args.subject, args.body, args.mode)))); return 0
        if args.command == "campaign-create":
            config = CampaignConfig.from_dict(json.loads(args.config.read_text(encoding="utf-8")))
            campaign_id = engine.create_campaign(config, live_send=False)
            _json({"campaign_id": campaign_id, "live_send_requested": args.live_send, "live_send": False, "warning": "Real live send is hard-blocked."})
            return 0
        if args.command == "campaign":
            if args.campaign_command == "create":
                if args.config:
                    config = CampaignConfig.from_dict(json.loads(args.config.read_text(encoding="utf-8")))
                else:
                    suggester = getattr(engine.research, "suggest_schema", None) if settings.provider_mode == "openai" and os.getenv("OPENAI_API_KEY") else None
                    config = create_campaign_wizard(schema_suggester=suggester)
                campaign_id = engine.create_campaign(config, live_send=False)
                imported = None
                import_failed = False
                if config.research_import_path:
                    mode = "UPLOAD_AND_ENRICH" if "enrich" in config.research_mode.lower() else "UPLOAD_ONLY"
                    try:
                        imported = engine.import_existing_research(campaign_id, config.research_import_path, mapping=config.research_import_mapping, mode=mode)
                        import_failed = bool(imported.get("ok") is False)
                    except Exception as exc:
                        import_failed = True
                        imported = to_error(exc).to_dict()
                _json({"ok": not import_failed, "campaign_id": campaign_id, "import": imported,
                       "live_send_requested": args.live_send, "live_send": False,
                       "warning": "Customer/lead sending remains hard-blocked; only constrained test send may use a configured provider."})
                return 2 if import_failed else 0
            if args.campaign_command == "import-research":
                _, proposal = load_research(args.file)
                mapping = json.loads(args.mapping_json) if args.mapping_json else proposal
                if not args.yes:
                    _json({"mapping_proposal": proposal, "selected_mapping": mapping})
                    if input("Import using this mapping? (yes/no): ").strip().lower() not in {"yes", "y"}:
                        _json({"ok": False, "cancelled": True, "message": "No research was imported."})
                        return 0
                _json(engine.import_existing_research(args.campaign_id, str(args.file), mapping=mapping, mode=args.mode.replace("-", "_").upper()))
                return 0
            if args.campaign_command == "draft-review":
                _json(engine.draft_review(args.campaign_id, args.message_id) if args.message_id
                      else engine.list_draft_reviews(args.campaign_id))
                return 0
            if args.campaign_command == "draft-review-save":
                _json(engine.review_draft(
                    args.campaign_id, args.message_id,
                    sender_name=args.sender_name, sender_position=args.sender_position,
                    sender_organization=args.sender_organization,
                    subject=args.subject, body=args.body,
                    mark_reviewed=args.mark_reviewed, operator=args.operator,
                ))
                return 0
            if args.campaign_command == "draft-edit":
                engine.update_draft(args.campaign_id, args.message_id, subject=args.subject, body=args.body)
                _json({"ok": True, "message_id": args.message_id, "status": "draft_updated"}); return 0
            if args.campaign_command == "draft-save-template":
                template_id, version = engine.save_draft_as_template(args.campaign_id, args.message_id, args.name)
                _json({"template_id": template_id, "version": version}); return 0
            if args.campaign_command == "followups-create":
                _json({"created": engine.create_followups(args.campaign_id)}); return 0
            if args.campaign_command == "followups-run":
                _json(engine.run_followups(args.campaign_id)); return 0
            if args.campaign_command == "send-resolve":
                _json(engine.resolve_send_unknown(
                    args.campaign_id, attempt_id=args.attempt_id, verdict=args.verdict,
                    operator=args.operator, basis=args.basis,
                )); return 0
            if args.campaign_command == "retry":
                _json(engine.retry(args.campaign_id, stage=args.stage or None)); return 0
            if args.campaign_command in {"fail", "cancel", "resume"}:
                fn = {"fail": lambda: engine.fail(args.campaign_id, reason=args.reason),
                      "cancel": lambda: engine.cancel(args.campaign_id),
                      "resume": lambda: engine.resume(args.campaign_id)}[args.campaign_command]
                _json(fn()); return 0
            methods = {"discover": "discover", "research": "research_campaign", "contacts": "research_contacts", "generate": "generate", "preview": "preview", "status": "status", "analytics": "analytics", "send-test": "send_test", "approve": "approve", "start": "start", "send-status": "send_status", "notifications-retry": "retry_notifications"}
            result = getattr(engine, methods[args.campaign_command])(args.campaign_id)
            if result is not None: _json(result)
            return 0
        if args.command == "research":
            if args.research_command == "list": _json(engine.list_research(args.campaign_id)); return 0
            if args.research_command == "show": _json(engine.show_research(args.campaign_id, args.company)); return 0
            if args.research_command == "summary": _json(engine.summarize_company_research(args.campaign_id, args.company)); return 0
            _json(engine.edit_research(args.campaign_id, args.company, field_name=args.field, value=args.value, status=args.status, source_url=args.source_url, note=args.note)); return 0
        if args.command == "contact":
            if args.contact_command == "add": _json({"contact_id": engine.add_contact(args.campaign_id, args.company, name=args.name, role=args.role, email=args.email, source=args.source, note=args.note)}); return 0
            engine.edit_contact(args.campaign_id, args.contact_id, name=args.name, role=args.role, email=args.email, status=args.status, source=args.source, note=args.note); _json({"ok": True, "contact_id": args.contact_id}); return 0
        if args.command == "provider":
            if args.provider_command == "email-test":
                account = db.fetchone("SELECT * FROM email_accounts WHERE id=?", (args.email_account_id,))
                if not account: raise KeyError(args.email_account_id)
                _json(SMTPTestEmailProvider().test_connection(dict(account))); return 0
            _json(IMAPTestInboxProvider().test_connection()); return 0
        if args.command == "inbox":
            _json(engine.monitor_inbox(args.campaign_id, IMAPTestInboxProvider())); return 0
        method_map = {"campaign-discover": "discover", "campaign-research": "research_campaign", "campaign-contacts": "research_contacts",
                      "campaign-generate": "generate", "campaign-preview": "preview", "campaign-send-test": "send_test",
                      "campaign-approve": "approve", "campaign-start": "start", "campaign-status": "status",
                      "campaign-analytics": "analytics", "campaign-followups-create": "create_followups",
                      "campaign-followups-run": "run_followups", "campaign-retry": "retry", "campaign-resume": "resume",
                      "campaign-cancel": "cancel", "campaign-notifications-retry": "retry_notifications", "campaign-send-status": "send_status"}
        if args.command.startswith("campaign-"):
            if args.command == "campaign-send-resolve":
                result = engine.resolve_send_unknown(
                    args.campaign_id, attempt_id=args.attempt_id, verdict=args.verdict,
                    operator=args.operator, basis=args.basis,
                )
            elif args.command == "campaign-fail":
                result = engine.fail(args.campaign_id, reason=args.reason)
            else:
                result = getattr(engine, method_map[args.command])(args.campaign_id)
            if result is not None: _json(result)
            return 0
        if args.command == "inbox-process":
            message = InboundMessage(**json.loads(args.message_json.read_text(encoding="utf-8")))
            _json(engine.process_inbound(args.campaign_id, message)); return 0
    except OutreachError as exc:
        hint = _generation_recovery_hint(args, exc)
        if hint:
            exc.details["recovery_steps"] = hint
        _json(exc.to_dict())
        return exc.exit_code
    except Exception as exc:
        err = to_error(exc)
        hint = _generation_recovery_hint(args, exc)
        if hint:
            err.details["recovery_steps"] = hint
        _json(err.to_dict())
        return 2
    finally:
        if db is not None:
            db.close()
        if temp_ctx is not None:
            temp_ctx.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
