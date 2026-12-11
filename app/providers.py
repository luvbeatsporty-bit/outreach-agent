from __future__ import annotations

import re
import uuid
from dataclasses import asdict
from typing import Any, Protocol

from .models import InboundMessage, Lead


class SearchProvider(Protocol):
    def discover(self, config: dict[str, Any]) -> list[Lead]: ...


class ResearchProvider(Protocol):
    def research_company(self, lead: Lead, fields: list[str], notes: str) -> dict[str, Any]: ...
    def research_contact(self, lead: Lead, role: str) -> dict[str, Any]: ...


class EmailProvider(Protocol):
    def test_connection(self, account: dict[str, Any]) -> dict[str, Any]: ...
    def send_email(self, *, sender: str, recipient: str, subject: str, body: str, live: bool, metadata: dict[str, Any], html_body: str | None = None, inline_assets: list[dict[str, Any]] | None = None) -> dict[str, Any]: ...


class NotificationProvider(Protocol):
    def send(self, channel: dict[str, Any], event_type: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class ReplyClassifier(Protocol):
    def classify(self, text: str) -> dict[str, Any]: ...


class FakeSearchProvider:
    def __init__(self, leads: list[Lead] | None = None):
        self.leads = leads or [
            Lead("golf-001", "Pine Valley Resort", "https://pine.example", "US", "California", "San Diego", "Golf Course", "Private 18-hole Golf Course resort with on-site hotel", ["https://pine.example/about"]),
            Lead("golf-002", "Ocean Links Club", "https://ocean.example", "US", "California", "Monterey", "Golf Course", "Private Golf Course club", ["https://ocean.example"]),
            Lead("golf-003", "City Mini Golf", "https://mini.example", "US", "California", "San Diego", "Golf Course", "Family mini golf entertainment center", ["https://mini.example"]),
            Lead("golf-004", "Pine Valley Resort Duplicate", "https://pine.example", "US", "California", "San Diego", "Golf Course", "Duplicate directory result", ["https://directory.example/pine"]),
        ]
        self.queries: list[dict[str, Any]] = []

    def discover(self, config: dict[str, Any]) -> list[Lead]:
        regions = config.get("admin_level_1") or ["entire country"]
        queries = [
            f"{config.get('customer_type', '')} {config.get('country', '')}",
            *[f"{config.get('customer_type', '')} {r}" for r in regions],
            f"{config.get('customer_type', '')} industry directory {config.get('country', '')}",
        ]
        for q in queries:
            self.queries.append({"query": q, "region": ", ".join(regions), "source": "fake-search"})
        # Candidate providers deliberately do not decide campaign membership.
        # Every candidate, including wrong-country/region examples, is routed to
        # the shared deterministic Geography Boundary Validator in workflow.
        return list(self.leads)


class FakeResearchProvider:
    def research_company(self, lead: Lead, fields: list[str], notes: str) -> dict[str, Any]:
        values: dict[str, Any] = {
            "Company Name": lead.company_name,
            "Official Website": lead.website,
            "Country": lead.country,
            "State / Province / Region": lead.admin_level_1,
            "City": lead.city,
            "Customer Type": lead.customer_type,
            "Company Description": lead.description,
            "Research Sources": lead.source_urls,
            "research_notes_applied": notes,
        }
        if "Private / Public" in fields:
            values["Private / Public"] = "Private" if "private" in lead.description.lower() else "Unknown"
        if "Number of Holes" in fields:
            values["Number of Holes"] = 18 if "18-hole" in lead.description.lower() else None
        for field in fields:
            values.setdefault(field, lead.custom_fields.get(field, "Unknown"))
        return values

    def research_contact(self, lead: Lead, role: str) -> dict[str, Any]:
        if lead.business_email:
            return {"name": lead.contact_name, "role": lead.contact_role or role, "business_email": lead.business_email, "confidence": 1.0, "verification_status": "FAKE_TEST_ONLY"}
        slug = re.sub(r"[^a-z0-9]+", "", lead.company_name.lower()) or "contact"
        return {"name": "Alex Morgan", "role": role or "General Manager", "business_email": f"alex@{slug}.example", "confidence": 1.0, "verification_status": "FAKE_TEST_ONLY"}


class FakeEmailProvider:
    def __init__(self):
        self.sent: list[dict[str, Any]] = []
        self.connections: list[str] = []

    def test_connection(self, account: dict[str, Any]) -> dict[str, Any]:
        self.connections.append(account["email_address"])
        return {"ok": True, "provider": account.get("provider", "fake"), "email_address": account["email_address"]}

    def send_email(self, *, sender: str, recipient: str, subject: str, body: str, live: bool, metadata: dict[str, Any], html_body: str | None = None, inline_assets: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if live and not metadata.get("approved"):
            raise PermissionError("live send requires approved campaign")
        message = {"provider_message_id": f"fake-{uuid.uuid4().hex[:12]}", "sender": sender, "recipient": recipient, "subject": subject, "body": body, "html_body": html_body, "inline_assets": inline_assets or [], "live": live, "metadata": metadata}
        self.sent.append(message)
        return {"ok": True, "status": "sent", **message}


class FakeNotificationProvider:
    def __init__(self):
        self.sent: list[dict[str, Any]] = []

    def send(self, channel: dict[str, Any], event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        item = {"provider_message_id": f"fake-notify-{uuid.uuid4().hex[:12]}", "channel": channel, "event_type": event_type, "payload": payload}
        self.sent.append(item)
        return {"ok": True, **item}


class FakeReplyClassifier:
    def classify(self, text: str) -> dict[str, Any]:
        lower = text.lower()
        if any(x in lower for x in ("interested", "let's talk", "schedule", "send more", "book a call")):
            return {"intent": "INTERESTED", "confidence": 0.97, "rationale": "Positive buying signal"}
        if any(x in lower for x in ("unsubscribe", "do not contact", "stop emailing", "remove me", "this is spam")):
            return {"intent": "DO_NOT_CONTACT", "confidence": 0.99, "rationale": "Explicit opt-out"}
        if any(x in lower for x in ("wrong person", "contact our", "please speak to", "try our")):
            return {"intent": "REDIRECT_CONTACT", "confidence": 0.9, "rationale": "Contact redirect signal"}
        return {"intent": "OTHER_HUMAN_REPLY", "confidence": 0.78, "rationale": "Human reply requiring review"}


class FakeTrackingProvider:
    pass
