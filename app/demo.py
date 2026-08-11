from __future__ import annotations

import uuid

from .db import Database
from .models import InboundMessage
from .workflow import CampaignEngine, demo_config


def run_fake_e2e(db: Database) -> dict:
    """Run a fully local, safe Campaign lifecycle using only Fake Providers."""
    engine = CampaignEngine(db)
    suffix = uuid.uuid4().hex[:10]
    sender_id = engine.add_email_account("Demo Sender", "fake", f"sender-{suffix}@example.com", "env:DEMO_ONLY")
    channel_id = engine.add_notification_channel("Demo Sales", "fake", f"group://demo-sales/{suffix}")
    template = engine.add_template("Demo template", "Hello {company_name}", "Hi {contact_name},\n\nSee {tracking_url}.\n\nBest,\nDemo Team")
    campaign_id = engine.create_campaign(demo_config(sender_id, channel_id, template), live_send=False)
    coverage = engine.discover(campaign_id)
    research = engine.research_campaign(campaign_id)
    contacts = engine.research_contacts(campaign_id)
    drafts = engine.generate(campaign_id)
    test = engine.send_test(campaign_id)
    # Production delivery remains locked even in the local Demo workflow.
    send = {"blocked": True, "reason": "production customer/lead sending disabled"}
    replies = [
        engine.process_inbound(campaign_id, InboundMessage("demo-auto", "alex@pinevalleyresort.example", "Automatic reply", "Out of office")),
        engine.process_inbound(campaign_id, InboundMessage("demo-bounce", "alex@oceanlinksclub.example", "Delivery failure", "550 user unknown")),
        engine.process_inbound(campaign_id, InboundMessage("demo-interest", "alex@pinevalleyresort.example", "Re: Hello", "We are interested, let's schedule a call.")),
        engine.process_inbound(campaign_id, InboundMessage("demo-optout", "alex@oceanlinksclub.example", "Re: Hello", "Please unsubscribe and do not contact me.")),
        engine.process_inbound(campaign_id, InboundMessage("demo-redirect", "alex@pinevalleyresort.example", "Re: Hello", "Please speak to our facilities manager.")),
        engine.process_inbound(campaign_id, InboundMessage("demo-other", "alex@pinevalleyresort.example", "Re: Hello", "Thanks for reaching out; maybe later.")),
    ]
    followups = engine.create_followups(campaign_id)
    followup_run = engine.run_followups(campaign_id)
    return {"campaign_id": campaign_id, "coverage": coverage, "research": research, "contacts": contacts, "drafts": drafts, "test": test, "send": send, "replies": replies, "followups_created": followups, "followups": followup_run, "analytics": engine.analytics(campaign_id), "status": engine.status(campaign_id)}
