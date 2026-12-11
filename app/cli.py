from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from .config import ProviderSettings
from .db import Database
from .demo import run_fake_e2e
from .factory import create_engine
from .integrations.email import SMTPTestEmailProvider
from .integrations.inbox import IMAPTestInboxProvider
from .tracking_server import serve_tracking
from .tracking_gateway import serve_tracking_gateway
from .web import serve_web
from .importer import load_research
from .models import CampaignConfig, InboundMessage
from .openai_provider import OpenAIProviderError
from .wizard import create_campaign_wizard
from .workflow import demo_config


def _db() -> Database:
    return Database(os.getenv("DATABASE_PATH", "data/outreach.db"))


def _json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app", description="Reusable AI Sales Outreach Agent (local Production Pilot with fail-closed safety)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="initialize SQLite and show local safe environment")
    sub.add_parser("validate", help="validate local settings and Production Pilot defaults")
    sub.add_parser("demo-e2e", help="run a complete local Fake Provider E2E demo")
    sub.add_parser("demo-ai-research", help="run OpenAI web research through draft preview only; never sends")
    web = sub.add_parser("web", help="start the local browser dashboard and background reply monitor")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", default=8787, type=int)
    web.add_argument("--no-browser", action="store_true")
    web.add_argument("--with-tracking", action="store_true")
    web.add_argument("--tracking-port", type=int, default=8080)
    e = sub.add_parser("email-add"); e.add_argument("name"); e.add_argument("email"); e.add_argument("--provider", default="fake"); e.add_argument("--credential-reference", default="")
    n = sub.add_parser("notification-add"); n.add_argument("name"); n.add_argument("target"); n.add_argument("--provider", default="fake"); n.add_argument("--credential-reference", default="")
    t = sub.add_parser("template-create"); t.add_argument("name"); t.add_argument("subject"); t.add_argument("body"); t.add_argument("--mode", default="user_template")

    # Compatibility commands from Phase 1.
    c = sub.add_parser("campaign-create"); c.add_argument("config", type=Path); c.add_argument("--live-send", action="store_true", help="accepted for compatibility but never authorizes Production sending")
    for name in ("discover", "research", "contacts", "generate", "preview", "send-test", "approve", "start", "status", "analytics", "followups-create", "followups-run"):
        x = sub.add_parser(f"campaign-{name}"); x.add_argument("campaign_id")

    campaign = sub.add_parser("campaign", help="interactive and grouped campaign commands")
    campaign_sub = campaign.add_subparsers(dest="campaign_command", required=True)
    create = campaign_sub.add_parser("create", help="start interactive Campaign wizard or create from JSON")
    create.add_argument("--config", type=Path, help="non-interactive JSON CampaignConfig")
    create.add_argument("--live-send", action="store_true", help="ignored: Production sending is manual-only in the local Web App")
    imp = campaign_sub.add_parser("import-research", help="import CSV/XLSX existing research and optionally selectively enrich missing fields")
    imp.add_argument("campaign_id")
    imp.add_argument("file", type=Path)
    imp.add_argument("--mode", choices=("upload-only", "upload-and-enrich"), default="upload-only")
    imp.add_argument("--mapping-json", default="", help='JSON mapping, e.g. {"company_name":"Company"}')
    imp.add_argument("--yes", action="store_true", help="accept proposed mapping without interactive confirmation")
    for name in ("discover", "research", "contacts", "generate", "preview", "status", "analytics"):
        x = campaign_sub.add_parser(name); x.add_argument("campaign_id")
    draft_edit = campaign_sub.add_parser("draft-edit", help="edit a local unsent AI draft")
    draft_edit.add_argument("campaign_id"); draft_edit.add_argument("message_id"); draft_edit.add_argument("--subject", required=True); draft_edit.add_argument("--body", required=True)
    draft_save = campaign_sub.add_parser("draft-save-template", help="save a local unsent draft as a reusable template")
    draft_save.add_argument("campaign_id"); draft_save.add_argument("message_id"); draft_save.add_argument("name")
    for name in ("send-test",):
        x = campaign_sub.add_parser(name); x.add_argument("campaign_id")
    i = sub.add_parser("inbox-process"); i.add_argument("campaign_id"); i.add_argument("message_json", type=Path)
    research = sub.add_parser("research", help="view or edit imported/manual research")
    research_sub = research.add_subparsers(dest="research_command", required=True)
    rl = research_sub.add_parser("list"); rl.add_argument("campaign_id")
    rs = research_sub.add_parser("show"); rs.add_argument("campaign_id"); rs.add_argument("company")
    redit = research_sub.add_parser("edit"); redit.add_argument("campaign_id"); redit.add_argument("company"); redit.add_argument("--field", required=True); redit.add_argument("--value", default=""); redit.add_argument("--status", default="PROVIDED"); redit.add_argument("--source-url", default=""); redit.add_argument("--note", default="")
    contact = sub.add_parser("contact", help="manage manual contacts")
    contact_sub = contact.add_subparsers(dest="contact_command", required=True)
    ca = contact_sub.add_parser("add"); ca.add_argument("campaign_id"); ca.add_argument("company"); ca.add_argument("--name", default=""); ca.add_argument("--role", default=""); ca.add_argument("--email", default=""); ca.add_argument("--source", default="USER_PROVIDED"); ca.add_argument("--note", default="")
    ce = contact_sub.add_parser("edit"); ce.add_argument("campaign_id"); ce.add_argument("contact_id"); ce.add_argument("--name"); ce.add_argument("--role"); ce.add_argument("--email"); ce.add_argument("--status"); ce.add_argument("--source"); ce.add_argument("--note")
    provider = sub.add_parser("provider", help="safe test-only integration checks")
    provider_sub = provider.add_subparsers(dest="provider_command", required=True)
    pet = provider_sub.add_parser("email-test"); pet.add_argument("email_account_id")
    pit = provider_sub.add_parser("inbox-test")
    inbox = sub.add_parser("inbox", help="read only matching replies for a test campaign")
    inbox_sub = inbox.add_subparsers(dest="inbox_command", required=True)
    im = inbox_sub.add_parser("monitor"); im.add_argument("campaign_id")
    tracking = sub.add_parser("tracking", help="run local tracking redirect")
    tracking_sub = tracking.add_subparsers(dest="tracking_command", required=True)
    ts = tracking_sub.add_parser("serve"); ts.add_argument("--host", default="127.0.0.1"); ts.add_argument("--port", type=int, default=8080)
    gateway = sub.add_parser("tracking-gateway", help="run the minimal public tracking redirect gateway")
    gateway.add_argument("--host", default="0.0.0.0"); gateway.add_argument("--port", type=int, default=int(os.getenv("PORT", "8080")))
    gateway.add_argument("--database-path", default=os.getenv("TRACKING_GATEWAY_DATABASE_PATH", "data/tracking-gateway.db"))
    return p


def _demo_ai_research(db: Database) -> dict[str, Any]:
    settings = ProviderSettings.from_env()
    settings.validate()
    if settings.provider_mode != "openai":
        raise OpenAIProviderError("demo-ai-research requires PROVIDER_MODE=openai; no real research was attempted.")
    if not os.getenv("OPENAI_API_KEY"):
        raise OpenAIProviderError("OPENAI_API_KEY is required for demo-ai-research; no real research was attempted.")
    engine = create_engine(db)
    # Local resource record only. It is deliberately never passed to send_test/start.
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
        "ok": True,
        "campaign_id": campaign_id,
        "provider_mode": settings.provider_mode,
        "coverage": coverage,
        "research": research,
        "contacts": contacts,
        "drafts": engine.preview(campaign_id),
        "usage": usage,
        "safety": {"stopped_after": "draft_preview", "send_test_called": False, "approve_called": False, "start_called": False, "notifications_called": False, "followups_called": False, "production_send": "not attempted; manual Web UI confirmation is required"},
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "web":
        # Keep normal-user Web startup independent from any legacy .env provider
        # setting. The browser owns its optional AI/email setup.
        serve_web(os.getenv("DATABASE_PATH", "data/outreach.db"), args.host, args.port, open_browser=not args.no_browser, with_tracking=args.with_tracking, tracking_port=args.tracking_port)
        return 0
    db = _db()
    try:
        settings = ProviderSettings.from_env()
        settings.validate()
        if args.command == "setup":
            _json({"ok": True, **db.health(), "ai_provider": settings.provider_mode, "ai_research_available": settings.openai_available, "production_pilot": "disabled by default; enable manually in the local Web App"})
            return 0
        if args.command == "validate":
            _json({"ok": True, **db.health(), "ai_provider": settings.provider_mode, "openai_api_key_configured": bool(os.getenv("OPENAI_API_KEY")), "ai_research_available": settings.openai_available, "models": {"research": settings.research_model, "email": settings.email_model, "reply": settings.reply_model, "schema": settings.schema_model}, "email_provider": os.getenv("EMAIL_PROVIDER", "fake"), "email_credentials_configured": all(bool(os.getenv(x)) for x in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD")), "imap_credentials_configured": all(bool(os.getenv(x)) for x in ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD")), "notification_provider": os.getenv("NOTIFICATION_PROVIDER", "fake"), "feishu_test_webhook_configured": bool(os.getenv("FEISHU_TEST_WEBHOOK_URL")), "production_pilot": "manual Web UI enablement, campaign approval, recipient review, tracking readiness, and confirmation are required; LIVE_SEND does not authorize sending"})
            return 0
        if args.command == "demo-e2e":
            _json(run_fake_e2e(db)); return 0
        if args.command == "demo-ai-research":
            try:
                _json(_demo_ai_research(db)); return 0
            except OpenAIProviderError as exc:
                _json({"ok": False, "blocked": True, "error": str(exc), "safety": "No email, Gmail, Feishu, notification, follow-up, or live-send action was attempted."})
                return 2

        engine = create_engine(db)
        if args.command == "email-add": print(engine.add_email_account(args.name, args.provider, args.email, args.credential_reference)); return 0
        if args.command == "notification-add": print(engine.add_notification_channel(args.name, args.provider, args.target, args.credential_reference)); return 0
        if args.command == "template-create": _json(dict(zip(("template_id", "version"), engine.add_template(args.name, args.subject, args.body, args.mode)))); return 0
        if args.command == "campaign-create":
            config = CampaignConfig.from_dict(json.loads(args.config.read_text(encoding="utf-8")))
            campaign_id = engine.create_campaign(config, live_send=False)
            _json({"campaign_id": campaign_id, "live_send_requested": args.live_send, "live_send": False, "warning": "--live-send never authorizes Production delivery. Use the manually confirmed Production Pilot in the local Web App."})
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
                if config.research_import_path:
                    mode = "UPLOAD_AND_ENRICH" if "enrich" in config.research_mode.lower() else "UPLOAD_ONLY"
                    try:
                        imported = engine.import_existing_research(campaign_id, config.research_import_path, mapping=config.research_import_mapping, mode=mode)
                    except Exception as exc:
                        # Saving the campaign is valuable even when a no-AI enrich request is unavailable.
                        imported = {"ok": False, "saved_campaign": True, "error": str(exc), "next": "Use campaign import-research upload-only or configure an AI Provider for enrichment."}
                _json({"campaign_id": campaign_id, "import": imported, "live_send_requested": args.live_send, "live_send": False, "warning": "This compatibility CLI command cannot send Production email. Use the manually confirmed Production Pilot in the local Web App."})
                return 0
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
            if args.campaign_command == "draft-edit":
                engine.update_draft(args.campaign_id, args.message_id, subject=args.subject, body=args.body)
                _json({"ok": True, "message_id": args.message_id, "status": "draft_updated"}); return 0
            if args.campaign_command == "draft-save-template":
                template_id, version = engine.save_draft_as_template(args.campaign_id, args.message_id, args.name)
                _json({"template_id": template_id, "version": version}); return 0
            methods = {"discover": "discover", "research": "research_campaign", "contacts": "research_contacts", "generate": "generate", "preview": "preview", "status": "status", "analytics": "analytics", "send-test": "send_test"}
            _json(getattr(engine, methods[args.campaign_command])(args.campaign_id)); return 0
        if args.command == "research":
            if args.research_command == "list": _json(engine.list_research(args.campaign_id)); return 0
            if args.research_command == "show": _json(engine.show_research(args.campaign_id, args.company)); return 0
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
        if args.command == "tracking":
            serve_tracking(str(db.path), args.host, args.port); return 0
        if args.command == "tracking-gateway":
            serve_tracking_gateway(args.host, args.port, database_path=args.database_path); return 0
        method_map = {"campaign-discover": "discover", "campaign-research": "research_campaign", "campaign-contacts": "research_contacts", "campaign-generate": "generate", "campaign-preview": "preview", "campaign-send-test": "send_test", "campaign-approve": "approve", "campaign-start": "start", "campaign-status": "status", "campaign-analytics": "analytics", "campaign-followups-create": "create_followups", "campaign-followups-run": "run_followups"}
        if args.command.startswith("campaign-"):
            result = getattr(engine, method_map[args.command])(args.campaign_id)
            if result is not None: _json(result)
            return 0
        if args.command == "inbox-process":
            message = InboundMessage(**json.loads(args.message_json.read_text(encoding="utf-8")))
            _json(engine.process_inbound(args.campaign_id, message)); return 0
    except (ValueError, KeyError, OpenAIProviderError) as exc:
        _json({"ok": False, "error": str(exc)})
        return 2
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
