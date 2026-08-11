from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import unicodedata
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, Iterable

from .config import test_recipient_limit, test_send_daily_limit
from .db import Database, json_dumps, utc_now
from .geography_boundary import (GEOGRAPHY_UNVERIFIED, IN_SCOPE, OUTSIDE_GEOGRAPHY, annotate_lead, effective_geography_scopes, validate_lead_geography)
from .importer import load_research
from .models import CampaignConfig, InboundMessage, Lead
from .providers import FakeEmailProvider, FakeNotificationProvider, FakeReplyClassifier, FakeResearchProvider, FakeSearchProvider
from .reply import VERSION, gate_message
from .states import CampaignState, assert_transition
from .suppression import SuppressionService, normalize_domain, normalize_email
from .tracking import TrackingService
from .url_utils import normalize_website_url
from .template_renderer import render_template, normalize_variable_name


class CampaignEngine:
    def __init__(self, db: Database, *, search=None, research=None, email=None, notifications=None, classifier=None, tracking=None):
        self.db = db
        self.search = search or FakeSearchProvider()
        self.research = research or FakeResearchProvider()
        self.email = email or FakeEmailProvider()
        self.notifications = notifications or FakeNotificationProvider()
        self.classifier = classifier or FakeReplyClassifier()
        self.tracking = tracking or TrackingService(db)
        self.suppression = SuppressionService(db)

    # ----- resource library -----
    def add_email_account(self, name: str, provider: str, email_address: str, credential_reference: str = "", *, capabilities: dict[str, Any] | None = None, connection_config: dict[str, Any] | None = None, connection_status: dict[str, Any] | None = None) -> str:
        """Save a sender resource without ever persisting credential material."""
        account_id = f"email-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        self.db.execute("INSERT INTO email_accounts(id,name,provider,email_address,credential_reference,capabilities_json,connection_config_json,connection_status_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (account_id, name, provider, email_address.strip().lower(), credential_reference, json_dumps(capabilities or {}), json_dumps(connection_config or {}), json_dumps(connection_status or {}), now, now))
        self.db.audit("Email Account Added", None, "email_account", account_id, {"name": name, "provider": provider, "email_address": email_address.strip().lower(), "credential_reference": bool(credential_reference)})
        return account_id

    def list_email_accounts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM email_accounts ORDER BY active DESC, created_at DESC")]

    def email_account(self, account_id: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT * FROM email_accounts WHERE id=?", (account_id,))
        if not row:
            raise KeyError(account_id)
        return dict(row)

    def update_email_account(self, account_id: str, *, name: str | None = None, active: bool | None = None, connection_config: dict[str, Any] | None = None, capabilities: dict[str, Any] | None = None, connection_status: dict[str, Any] | None = None) -> None:
        account = self.email_account(account_id)
        values = {
            "name": name if name is not None else account["name"],
            "active": int(active) if active is not None else account["active"],
            "connection_config_json": json_dumps(connection_config) if connection_config is not None else account.get("connection_config_json") or "{}",
            "capabilities_json": json_dumps(capabilities) if capabilities is not None else account.get("capabilities_json") or "{}",
            "connection_status_json": json_dumps(connection_status) if connection_status is not None else account.get("connection_status_json") or "{}",
        }
        self.db.execute("UPDATE email_accounts SET name=?,active=?,connection_config_json=?,capabilities_json=?,connection_status_json=?,updated_at=? WHERE id=?", (values["name"], values["active"], values["connection_config_json"], values["capabilities_json"], values["connection_status_json"], utc_now(), account_id))

    def delete_email_account(self, account_id: str) -> None:
        """Remove an unused sender resource; never deletes outbound history."""
        self.email_account(account_id)
        if self.db.fetchone("SELECT id FROM outbound_messages WHERE sender_account_id=? LIMIT 1", (account_id,)):
            raise ValueError("This Email Account has outbound history. Disable it instead of deleting it.")
        self.db.execute("DELETE FROM email_accounts WHERE id=?", (account_id,))
        self.db.audit("Email Account Deleted", None, "email_account", account_id, {})

    # ----- verified Test Recipient library -----
    def add_test_recipient(self, display_name: str, email_address: str) -> str:
        email = normalize_email(email_address)
        if not email or "@" not in email:
            raise ValueError("Enter a valid Test Recipient email address.")
        existing = self.db.fetchone("SELECT id FROM test_recipients WHERE email_address=?", (email,))
        if existing:
            return str(existing["id"])
        active = self.db.fetchone("SELECT COUNT(*) AS n FROM test_recipients WHERE active=1", ())["n"]
        if int(active) >= test_recipient_limit():
            raise ValueError("TEST_RECIPIENT_LIMIT_REACHED: disable an unused Test Recipient before adding another.")
        recipient_id, now = f"testr-{uuid.uuid4().hex[:12]}", utc_now()
        self.db.execute("INSERT INTO test_recipients(id,display_name,email_address,verification_status,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (recipient_id, display_name.strip() or email, email, "UNVERIFIED", 1, now, now))
        self.db.audit("Test Recipient Added", None, "test_recipient", recipient_id, {"email": email})
        return recipient_id

    def list_test_recipients(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        where = "" if include_disabled else "WHERE active=1"
        return [dict(row) for row in self.db.fetchall(f"SELECT * FROM test_recipients {where} ORDER BY active DESC, created_at DESC")]

    def test_recipient(self, recipient_id: str, *, verified: bool = False) -> dict[str, Any]:
        sql = "SELECT * FROM test_recipients WHERE id=?" + (" AND active=1 AND verification_status='VERIFIED'" if verified else "")
        row = self.db.fetchone(sql, (recipient_id,))
        if not row:
            raise ValueError("VERIFICATION_REQUIRED: choose an active, verified Test Recipient.")
        return dict(row)

    def request_test_recipient_verification(self, recipient_id: str, sender_account_id: str, verification_base_url: str) -> None:
        recipient = self.test_recipient(recipient_id)
        # Ownership verification is itself a real email operation.  A Fake /
        # Demo account must never be allowed to make an unverified address look
        # like a real user-controlled Test Recipient.  The universal router
        # still performs the final capability/connection checks at send time.
        sender = self.email_account(sender_account_id)
        if not bool(sender.get("active")) or str(sender.get("provider") or "").lower() == "fake":
            raise ValueError("A connected real Sender Account is required to verify a Test Recipient.")
        capabilities = getattr(self.email, "get_capabilities", None)
        if capabilities and not capabilities(sender_account_id).get("send", False):
            raise ValueError("The selected Sender Account does not support sending.")
        attempts = int(recipient.get("verification_attempts") or 0)
        if attempts >= 5:
            raise ValueError("VERIFICATION_RESEND_LIMIT_REACHED")
        sent_at = recipient.get("verification_sent_at") or ""
        if sent_at:
            try:
                last_sent = datetime.fromisoformat(sent_at)
                if last_sent.tzinfo is None:
                    last_sent = last_sent.replace(tzinfo=UTC)
                if datetime.now(UTC) - last_sent < timedelta(seconds=60):
                    raise ValueError("VERIFICATION_RESEND_COOLDOWN")
            except ValueError as exc:
                if str(exc) == "VERIFICATION_RESEND_COOLDOWN":
                    raise
                # A malformed legacy timestamp must not weaken token handling;
                # safely allow a fresh one-time verification request instead.
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        expires = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
        url = verification_base_url.rstrip("/") + f"/settings/test-recipients/{recipient_id}/verify?token={token}"
        self.db.execute("UPDATE test_recipients SET verification_status='PENDING',verification_token_hash=?,verification_expires_at=?,verification_sent_at=?,verification_attempts=?,updated_at=? WHERE id=?", (token_hash, expires, utc_now(), attempts + 1, utc_now(), recipient_id))
        try:
            self.email.send_verification_email(sender_account_id=sender_account_id, recipient=recipient["email_address"], verification_url=url)
        except Exception:
            # Preserve the expiring hashed record for troubleshooting, never the token.
            self.db.audit("Test Recipient Verification Failed", None, "test_recipient", recipient_id, {"attempt": attempts + 1})
            raise
        self.db.audit("Test Recipient Verification Sent", None, "test_recipient", recipient_id, {"attempt": attempts + 1, "sender_account_id": sender_account_id})

    def verify_test_recipient(self, recipient_id: str, token: str) -> dict[str, Any]:
        recipient = self.test_recipient(recipient_id)
        if recipient["verification_status"] == "VERIFIED":
            return recipient
        expires = recipient.get("verification_expires_at") or ""
        supplied = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
        if not expires or datetime.fromisoformat(expires) < datetime.now(UTC) or not secrets.compare_digest(supplied, recipient.get("verification_token_hash") or ""):
            raise ValueError("VERIFICATION_INVALID_OR_EXPIRED")
        now = utc_now()
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verification_token_hash=NULL,verification_expires_at=NULL,verified_at=?,updated_at=? WHERE id=?", (now, now, recipient_id))
        self.db.audit("Test Recipient Verified", None, "test_recipient", recipient_id, {})
        return self.test_recipient(recipient_id, verified=True)

    def update_test_recipient(self, recipient_id: str, *, active: bool) -> None:
        recipient = self.test_recipient(recipient_id)
        now = utc_now()
        self.db.execute("UPDATE test_recipients SET active=?,disabled_at=?,updated_at=? WHERE id=?", (int(active), None if active else now, now, recipient_id))
        self.db.audit("Test Recipient " + ("Enabled" if active else "Disabled"), None, "test_recipient", recipient_id, {})

    def delete_test_recipient(self, recipient_id: str) -> None:
        self.test_recipient(recipient_id)
        if self.db.fetchone("SELECT id FROM test_send_audits WHERE test_recipient_id=? LIMIT 1", (recipient_id,)):
            raise ValueError("This Test Recipient has historical test activity. Disable it instead of deleting it.")
        self.db.execute("DELETE FROM test_recipients WHERE id=?", (recipient_id,))
        self.db.audit("Test Recipient Deleted", None, "test_recipient", recipient_id, {})

    def list_templates(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT t.*,tv.version,tv.subject_template,tv.body_template FROM templates t JOIN template_versions tv ON tv.template_id=t.id WHERE tv.version=(SELECT MAX(version) FROM template_versions WHERE template_id=t.id) ORDER BY t.active DESC,t.updated_at DESC")]

    def add_website(self, name: str, default_url: str, country_urls: dict[str, str] | None = None) -> str:
        if not name.strip():
            raise ValueError("Website name is required")
        normalized_url = normalize_website_url(default_url)
        website_id = f"site-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        # country_urls is accepted only for legacy imports/API compatibility.
        # New Web UI forms never expose or create country-specific mappings.
        legacy_urls = {str(k).strip().upper(): normalize_website_url(str(v)) for k, v in (country_urls or {}).items() if str(v).strip()}
        self.db.execute("INSERT INTO websites(id,name,default_url,country_urls_json,created_at,updated_at) VALUES(?,?,?,?,?,?)", (website_id, name.strip(), normalized_url, json_dumps(legacy_urls), now, now))
        self.db.audit("Website Resource Added", None, "website", website_id, {"name": name.strip(), "url": normalized_url})
        return website_id

    def list_websites(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM websites ORDER BY active DESC, name")]

    @staticmethod
    def _country_url_keys(country: str) -> list[str]:
        """Return stable country-map keys without guessing a mail provider."""
        value = country.strip().upper()
        aliases = {
            "UNITED STATES": ("UNITED STATES", "US", "USA"),
            "USA": ("USA", "US", "UNITED STATES"),
            "US": ("US", "USA", "UNITED STATES"),
            "UNITED KINGDOM": ("UNITED KINGDOM", "UK", "GB", "GREAT BRITAIN"),
            "UK": ("UK", "GB", "UNITED KINGDOM", "GREAT BRITAIN"),
            "GERMANY": ("GERMANY", "DE", "DEU"),
            "DE": ("DE", "DEU", "GERMANY"),
        }
        return list(aliases.get(value, (value,)))

    def resolve_destination_url(self, config: CampaignConfig, country: str = "") -> str:
        """Resolve the user's base Website only; never use the lead's website.

        Legacy country mappings remain readable in storage, but destination
        resolution is intentionally campaign-wide and no longer varies by lead
        geography.
        """
        if config.destination_website_id:
            row = self.db.fetchone("SELECT default_url FROM websites WHERE id=? AND active=1", (config.destination_website_id,))
            if row:
                return normalize_website_url(str(row["default_url"] or ""))
        # Compatibility for existing CLI/config-file campaigns.
        return normalize_website_url(config.website_url) if config.website_url.strip() else ""

    def destination_website(self, config: CampaignConfig) -> dict[str, Any] | None:
        if not config.destination_website_id:
            return None
        row = self.db.fetchone("SELECT * FROM websites WHERE id=?", (config.destination_website_id,))
        return dict(row) if row else None

    def set_app_setting(self, key: str, value: Any) -> None:
        self.db.execute("INSERT INTO app_settings(key,value_json,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at", (key, json_dumps(value), utc_now()))

    def app_setting(self, key: str, default: Any = None) -> Any:
        row = self.db.fetchone("SELECT value_json FROM app_settings WHERE key=?", (key,))
        return json.loads(row["value_json"]) if row else default

    def add_notification_channel(self, name: str, provider: str, target: str, credential_reference: str = "") -> str:
        channel_id = f"notify-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        self.db.execute("INSERT INTO notification_channels(id,name,provider,target,credential_reference,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (channel_id, name, provider, target, credential_reference, now, now))
        return channel_id

    def list_notification_channels(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM notification_channels ORDER BY active DESC, created_at DESC")]

    def update_notification_channel(self, channel_id: str, *, active: bool | None = None) -> None:
        row = self.db.fetchone("SELECT id,active FROM notification_channels WHERE id=?", (channel_id,))
        if not row:
            raise KeyError(channel_id)
        self.db.execute("UPDATE notification_channels SET active=?,updated_at=? WHERE id=?", (int(active) if active is not None else row["active"], utc_now(), channel_id))

    def update_website(self, website_id: str, *, name: str | None = None, default_url: str | None = None, country_urls: dict[str, str] | None = None, active: bool | None = None) -> None:
        row = self.db.fetchone("SELECT * FROM websites WHERE id=?", (website_id,))
        if not row:
            raise KeyError(website_id)
        normalized_url = normalize_website_url(default_url) if default_url is not None else row["default_url"]
        legacy_urls = ({str(k).strip().upper(): normalize_website_url(str(v)) for k, v in country_urls.items() if str(v).strip()}
                       if country_urls is not None else row["country_urls_json"])
        self.db.execute(
            "UPDATE websites SET name=?,default_url=?,country_urls_json=?,active=?,updated_at=? WHERE id=?",
            (name if name is not None else row["name"], normalized_url, json_dumps(legacy_urls) if isinstance(legacy_urls, dict) else legacy_urls, int(active) if active is not None else row["active"], utc_now(), website_id),
        )

    def website_usage(self, website_id: str) -> dict[str, Any]:
        """Return durable references that make Website deletion unsafe.

        Website Resources are intentionally not cascaded into campaigns or tracking:
        those rows are historical audit evidence and must remain readable.
        """
        row = self.db.fetchone("SELECT id,name FROM websites WHERE id=?", (website_id,))
        if not row:
            raise KeyError(website_id)
        campaign_ids: list[str] = []
        for campaign in self.db.fetchall("SELECT id,config_json FROM campaigns"):
            try:
                config = json.loads(campaign["config_json"] or "{}")
            except json.JSONDecodeError:
                config = {}
            if config.get("destination_website_id") == website_id:
                campaign_ids.append(str(campaign["id"]))
        tracking_count = int(self.db.fetchone("SELECT COUNT(*) AS n FROM tracking_links WHERE website_resource_id=?", (website_id,))["n"])
        click_event_count = int(self.db.fetchone("SELECT COUNT(*) AS n FROM tracking_click_events WHERE website_resource_id=?", (website_id,))["n"])
        return {
            "website_id": website_id,
            "campaign_ids": campaign_ids,
            "campaign_count": len(campaign_ids),
            "tracking_count": tracking_count,
            "click_event_count": click_event_count,
            "in_use": bool(campaign_ids or tracking_count or click_event_count),
        }

    def delete_website(self, website_id: str) -> None:
        """Permanently delete only an unused Website Resource.

        Campaign configuration and tracking/event attribution are never modified
        here. Callers can deactivate an in-use Website while retaining history.
        """
        usage = self.website_usage(website_id)
        if usage["in_use"]:
            raise ValueError("This website is used by existing Campaign or tracking history and cannot be permanently deleted.")
        self.db.execute("DELETE FROM websites WHERE id=?", (website_id,))
        self.db.audit("Website Resource Deleted", None, "website", website_id, {})

    def list_no_go_lists(self) -> list[dict[str, Any]]:
        rows = self.db.fetchall("SELECT l.*, COUNT(e.id) AS entry_count FROM no_go_lists l LEFT JOIN no_go_entries e ON e.list_id=l.id AND e.active=1 GROUP BY l.id ORDER BY l.active DESC,l.created_at DESC")
        return [dict(row) for row in rows]

    def list_no_go_entries(self, list_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM no_go_entries WHERE list_id=? AND active=1 ORDER BY id DESC", (list_id,))]

    def update_no_go_list(self, list_id: str, *, active: bool | None = None) -> None:
        row = self.db.fetchone("SELECT id,active FROM no_go_lists WHERE id=?", (list_id,))
        if not row:
            raise KeyError(list_id)
        self.db.execute("UPDATE no_go_lists SET active=?,updated_at=? WHERE id=?", (int(active) if active is not None else row["active"], utc_now(), list_id))

    def deactivate_template(self, template_id: str) -> None:
        row = self.db.fetchone("SELECT id FROM templates WHERE id=?", (template_id,))
        if not row:
            raise KeyError(template_id)
        self.db.execute("UPDATE templates SET active=0,updated_at=? WHERE id=?", (utc_now(), template_id))

    def add_template(self, name: str, subject_template: str, body_template: str, mode: str = "user_template") -> tuple[str, int]:
        template_id = f"tpl-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        self.db.execute("INSERT INTO templates(id,name,mode,body,created_at,updated_at) VALUES(?,?,?,?,?,?)", (template_id, name, mode, body_template, now, now))
        self.db.execute("INSERT INTO template_versions(id,template_id,version,subject_template,body_template,created_at) VALUES(?,?,?,?,?,?)", (f"{template_id}-v1", template_id, 1, subject_template, body_template, now))
        return template_id, 1

    def add_no_go_list(self, name: str, scope: str = "campaign") -> str:
        list_id = f"nogolist-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        self.db.execute("INSERT INTO no_go_lists(id,name,scope,created_at,updated_at) VALUES(?,?,?,?,?)", (list_id, name, scope, now, now))
        return list_id

    def add_no_go_entry(self, list_id: str, entry_type: str, value: str, reason: str = "") -> None:
        normalized = normalize_email(value) if entry_type.upper() == "EMAIL" else normalize_domain(value) if entry_type.upper() == "DOMAIN" else value.strip().lower()
        self.db.execute("INSERT OR IGNORE INTO no_go_entries(list_id,entry_type,value,reason,created_at) VALUES(?,?,?,?,?)", (list_id, entry_type.upper(), normalized, reason, utc_now()))

    # ----- campaign builder -----
    @staticmethod
    def _slug_piece(value: str) -> str:
        value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii").lower()
        return re.sub(r"[^a-z0-9]+", "-", value).strip("-")

    @classmethod
    def campaign_slug_for(cls, config: CampaignConfig) -> str:
        """Generate stable, human-readable campaign metadata without user input."""
        country = {"GB": "uk", "UK": "uk", "US": "us", "CA": "ca"}.get(config.country_code.upper(), cls._slug_piece(config.country_code or config.country))
        scopes = effective_geography_scopes(config.to_dict())
        # The URL metadata should be concise and describe the effective research
        # boundary.  A typed selection such as England → Greater London → London
        # therefore becomes ``london`` rather than repeating every ancestor.
        area_names = [str(scope.get("name", "")) for scope in scopes if scope.get("name")]
        if not area_names and config.geography_scope != "entire_country":
            legacy_levels = [*config.cities, *config.admin_level_2, *config.admin_level_1]
            area_names = [legacy_levels[0]] if legacy_levels else []
        geography = "-".join(cls._slug_piece(name) for name in area_names if cls._slug_piece(name))
        customer = cls._slug_piece(config.customer_type)
        parts = [item for item in (country, geography, customer) if item]
        return "-".join(parts) or "campaign"

    def create_campaign(self, config: CampaignConfig, *, live_send: bool = False) -> str:
        if not config.name.strip() or not config.customer_type.strip() or not config.country.strip():
            raise ValueError("Campaign name, customer_type, and country are required")
        config.campaign_slug = self.campaign_slug_for(config)
        campaign_id = f"cmp-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        self.db.execute("INSERT INTO campaigns(id,name,status,config_json,live_send,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (campaign_id, config.name, CampaignState.NEW, json_dumps(config.to_dict()), int(live_send), now, now))
        self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign_id, json_dumps(config.to_dict()), now))
        for region in config.admin_level_1 or [""]:
            for admin_level_2 in config.admin_level_2 or [""]:
                for city in config.cities or [""]:
                    self.db.execute("INSERT INTO geographies(campaign_id,country,admin_level_1,admin_level_2,city,scope) VALUES(?,?,?,?,?,?)", (campaign_id, config.country, region, admin_level_2, city, config.geography_scope))
        self.db.audit("Campaign Created", campaign_id, "campaign", campaign_id, {"name": config.name, "live_send": live_send})
        return campaign_id

    def campaign(self, campaign_id: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not row:
            raise KeyError(campaign_id)
        result = dict(row)
        result["config"] = json.loads(result.pop("config_json"))
        result["live_send"] = bool(result["live_send"])
        return result

    def _config(self, campaign_id: str) -> CampaignConfig:
        return CampaignConfig.from_dict(self.campaign(campaign_id)["config"])

    def _set_campaign_state(self, campaign_id: str, target: str, details: dict[str, Any] | None = None) -> None:
        current = self.campaign(campaign_id)["status"]
        assert_transition(current, target)
        self.db.execute("UPDATE campaigns SET status=?,updated_at=? WHERE id=?", (target, utc_now(), campaign_id))
        self.db.audit(target.title().replace("_", " "), campaign_id, "campaign", campaign_id, details or {})

    # ----- discovery and research -----
    def _set_provider_scope(self, provider: Any, campaign_id: str, company_id: str | None = None) -> None:
        setter = getattr(provider, "set_scope", None)
        if setter:
            setter(campaign_id, company_id)

    def discover(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        config = campaign["config"]
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERING, {"mode": config.get("research_mode")})
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        self.db.execute("INSERT INTO lead_discovery_runs(id,campaign_id,status,started_at,coverage_json) VALUES(?,?,?,?,?)", (run_id, campaign_id, "running", utc_now(), json_dumps({})))
        self._set_provider_scope(self.search, campaign_id)
        leads = self.search.discover(config)
        seen: set[tuple[str, ...]] = set()
        counts = Counter()
        for lead in leads:
            counts["candidate"] += 1
            # The deterministic boundary is deliberately before deduplication and
            # ICP qualification. Provider locations are only candidate inputs.
            geography_result = validate_lead_geography(config, lead)
            annotate_lead(lead, geography_result)
            canonical_domain = self._canonical_domain(lead.website)
            key = ("domain", canonical_domain, lead.country.lower(), lead.admin_level_1.lower(), lead.admin_level_2.lower(), lead.city.lower()) if canonical_domain else ("name", self._normalize_name(lead.company_name), lead.country.lower(), lead.admin_level_1.lower(), lead.admin_level_2.lower(), lead.city.lower())
            if key in seen:
                counts["duplicate"] += 1
                continue
            seen.add(key)
            query = next((str(item.get("query", "")) for item in getattr(self.search, "queries", []) if item.get("region") in {lead.admin_level_1, lead.admin_level_2, lead.city}), "lead discovery")
            if geography_result.status == OUTSIDE_GEOGRAPHY:
                status, reason, confidence, stored_status = "EXCLUDED", geography_result.reason, 1.0, "excluded"
            elif geography_result.status == GEOGRAPHY_UNVERIFIED:
                status, reason, confidence, stored_status = "UNCERTAIN", geography_result.reason, 0.0, "uncertain"
            else:
                status, reason, confidence = self._qualify(lead, config)
                stored_status = "qualified" if status == "QUALIFIED" else "excluded" if status == "EXCLUDED" else "uncertain"
            company_id = self._upsert_company_contact(campaign_id, lead, stored_status, reason, confidence)
            self._persist_research_result(campaign_id, company_id, "Geography Boundary", geography_result.to_dict(), confidence=1.0 if geography_result.status != GEOGRAPHY_UNVERIFIED else 0.0, status="complete" if geography_result.status == IN_SCOPE else "ambiguous", sources=[{"url": url, "title": "Discovery evidence", "query": query} for url in lead.source_urls], query=query)
            self._persist_research_result(campaign_id, company_id, "Qualification Evidence", {"status": status, "reason": reason}, confidence=confidence, status="complete" if status == "QUALIFIED" else "ambiguous", sources=[{"url": url, "title": "Discovery evidence", "query": query} for url in lead.source_urls], query=query)
            if geography_result.status == GEOGRAPHY_UNVERIFIED or status == "UNCERTAIN":
                counts["needs_review"] += 1
                self.db.audit("Lead Needs Review", campaign_id, "company", company_id, {"reason": reason, "confidence": confidence, "geography_status": geography_result.status})
                continue
            if status != "QUALIFIED":
                counts["excluded"] += 1
                self.db.audit("Lead Excluded Geography" if geography_result.status == OUTSIDE_GEOGRAPHY else "Lead Excluded", campaign_id, "company", company_id, {"reason": reason, "geography_status": geography_result.status})
                continue
            counts["qualified"] += 1
            self.db.audit("Lead Qualified", campaign_id, "company", company_id, {"company": lead.company_name, "reason": reason, "confidence": confidence, "geography_status": geography_result.status})
        for source in getattr(self.search, "queries", []):
            self.db.execute("INSERT INTO lead_discovery_sources(run_id,search_query,search_region,source,result_count) VALUES(?,?,?,?,?)", (run_id, source["query"], source.get("region"), source.get("source"), counts["candidate"]))
        provider_coverage = getattr(self.search, "last_coverage", {})
        coverage = {"regions": config.get("admin_level_1") or ["entire country"], "queries": getattr(self.search, "queries", []), "candidate": counts["candidate"], "qualified": counts["qualified"], "excluded": counts["excluded"], "duplicate": counts["duplicate"], "needs_review": counts["needs_review"], "coverage_note": "Coverage is source- and query-dependent; the system does not claim complete market coverage.", **provider_coverage}
        self.db.execute("UPDATE lead_discovery_runs SET status='completed',finished_at=?,candidate_count=?,qualified_count=?,excluded_count=?,duplicate_count=?,needs_review_count=?,coverage_json=? WHERE id=?", (utc_now(), counts["candidate"], counts["qualified"], counts["excluded"], counts["duplicate"], counts["needs_review"], json_dumps(coverage), run_id))
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERED, coverage)
        return {"run_id": run_id, **coverage}

    @staticmethod
    def _normalize_name(value: str) -> str:
        return "".join(ch for ch in value.lower() if ch.isalnum())

    @staticmethod
    def _canonical_domain(url: str) -> str:
        value = (url or "").lower().strip()
        value = value.removeprefix("https://").removeprefix("http://").split("/", 1)[0]
        return value.removeprefix("www.")

    def _qualify(self, lead: Lead, config: dict[str, Any]) -> tuple[str, str, float]:
        # Real discovery returns a structured qualification based on web evidence.
        if lead.qualification_status:
            return lead.qualification_status, lead.qualification_reason, lead.qualification_confidence
        haystack = f"{lead.company_name} {lead.description} {lead.customer_type}".lower()
        include = [str(x).lower().strip() for x in config.get("include_conditions", []) if str(x).strip()]
        exclude = [str(x).lower().strip() for x in config.get("exclude_conditions", []) if str(x).strip()]
        if any(term in haystack for term in exclude):
            return "EXCLUDED", "Matched campaign exclude condition", 0.95
        if include and not all(term in haystack for term in include):
            return "EXCLUDED", "Did not satisfy all campaign include conditions", 0.75
        return "QUALIFIED", "Matched deterministic Phase 1 ICP conditions", 0.8

    def _upsert_company_contact(self, campaign_id: str, lead: Lead, status: str, qualification_reason: str | None, qualification_confidence: float = 0.0) -> str:
        existing = self.db.fetchone("SELECT id FROM companies WHERE company_name=? AND website=?", (lead.company_name, lead.website))
        company_id = existing["id"] if existing else f"co-{uuid.uuid4().hex[:12]}"
        geo_status = lead.geography_status or GEOGRAPHY_UNVERIFIED
        geo_reason = lead.geography_validation_reason or "GEOGRAPHY_NOT_VALIDATED"
        geo_scope = json_dumps(lead.geography_matched_scope or {})
        normalized = lead.normalized_geography or {}
        if not existing:
            self.db.execute("INSERT INTO companies(id,external_id,company_name,website,country,admin_level_1,city,customer_type,description,custom_fields_json,source_urls_json,country_code,admin_level_1_code,admin_level_2,admin_level_2_code,city_code,geography_entity_id,geography_status,geography_validation_reason,geography_failed_level,geography_matched_scope_json,normalized_geography_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (company_id, lead.external_id, lead.company_name, lead.website, lead.country, lead.admin_level_1, lead.city, lead.customer_type, lead.description, json_dumps(lead.custom_fields), json_dumps(lead.source_urls), lead.country_code, lead.admin_level_1_code, lead.admin_level_2, lead.admin_level_2_code, lead.city_code, lead.geography_entity_id, geo_status, geo_reason, lead.geography_failed_level, geo_scope, json_dumps(normalized), utc_now()))
            self.db.audit("Lead Discovered", campaign_id, "company", company_id, {"company": lead.company_name, "source_urls": lead.source_urls, "geography_status": geo_status})
        else:
            self.db.execute("UPDATE companies SET country=?,admin_level_1=?,admin_level_2=?,city=?,country_code=?,admin_level_1_code=?,admin_level_2_code=?,city_code=?,geography_entity_id=?,geography_status=?,geography_validation_reason=?,geography_failed_level=?,geography_matched_scope_json=?,normalized_geography_json=? WHERE id=?", (lead.country, lead.admin_level_1, lead.admin_level_2, lead.city, lead.country_code, lead.admin_level_1_code, lead.admin_level_2_code, lead.city_code, lead.geography_entity_id, geo_status, geo_reason, lead.geography_failed_level, geo_scope, json_dumps(normalized), company_id))
        current_state = CampaignState.HUMAN_REVIEW if geo_status == GEOGRAPHY_UNVERIFIED else CampaignState.DISCOVERED
        cc = self.db.fetchone("SELECT company_id FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if cc:
            self.db.execute("UPDATE campaign_contacts SET qualification_status=?,exclusion_reason=?,qualification_reason=?,qualification_confidence=?,geography_status=?,geography_reason=?,geography_matched_scope_json=?,geography_failed_level=?,current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (status, qualification_reason, qualification_reason, qualification_confidence, geo_status, geo_reason, geo_scope, lead.geography_failed_level, current_state, utc_now(), campaign_id, company_id))
        else:
            self.db.execute("INSERT INTO campaign_contacts(campaign_id,company_id,qualification_status,exclusion_reason,qualification_reason,qualification_confidence,current_state,first_seen_at,geography_status,geography_reason,geography_matched_scope_json,geography_failed_level,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (campaign_id, company_id, status, qualification_reason, qualification_reason, qualification_confidence, current_state, utc_now(), geo_status, geo_reason, geo_scope, lead.geography_failed_level, utc_now()))
        return company_id

    def _assert_company_in_scope(self, campaign_id: str, company_id: str) -> None:
        row = self.db.fetchone("SELECT geography_status,geography_validation_reason FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND c.id=?", (campaign_id, company_id))
        if not row or row["geography_status"] != IN_SCOPE:
            raise ValueError(f"Geography boundary blocks outreach eligibility: {row['geography_status'] if row else 'UNKNOWN'}")

    def _persist_research_result(self, campaign_id: str, company_id: str, field_name: str, value: Any, *, confidence: float = 0.0, status: str = "complete", sources: list[dict[str, str]] | None = None, query: str = "") -> int:
        """Upsert one traceable research fact without fabricating a source."""
        self.db.execute(
            "INSERT INTO research_results(campaign_id,company_id,field_name,value_json,confidence,status,researched_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(campaign_id,company_id,field_name) DO UPDATE SET value_json=excluded.value_json,confidence=excluded.confidence,status=excluded.status,researched_at=excluded.researched_at",
            (campaign_id, company_id, field_name, json_dumps(value), confidence, status, utc_now()),
        )
        result = self.db.fetchone("SELECT id FROM research_results WHERE campaign_id=? AND company_id=? AND field_name=?", (campaign_id, company_id, field_name))
        result_id = int(result["id"])
        if sources:
            for source in sources:
                url = str(source.get("url", "")).strip()
                if url.startswith(("https://", "http://")):
                    self.db.execute("INSERT INTO research_sources(research_result_id,url,source_title,query,retrieved_at) VALUES(?,?,?,?,?)", (result_id, url, source.get("title") or "", source.get("query") or query, utc_now()))
        return result_id

    def _upsert_uploaded_contact(self, campaign_id: str, company_id: str, lead: Lead) -> str | None:
        if not lead.business_email and not lead.contact_name:
            return None
        existing = self.db.fetchone("SELECT id FROM contacts WHERE company_id=? AND business_email=?", (company_id, normalize_email(lead.business_email))) if lead.business_email else None
        contact_id = existing["id"] if existing else f"ct-{uuid.uuid4().hex[:12]}"
        metadata = {"source": "existing_research_upload"}
        if existing:
            self.db.execute("UPDATE contacts SET name=?,role=?,business_email=?,custom_fields_json=? WHERE id=?", (lead.contact_name, lead.contact_role, normalize_email(lead.business_email), json_dumps(metadata), contact_id))
        else:
            self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,created_at) VALUES(?,?,?,?,?,?,?)", (contact_id, company_id, lead.contact_name, lead.contact_role, normalize_email(lead.business_email), json_dumps(metadata), utc_now()))
        self.db.execute("UPDATE campaign_contacts SET contact_id=?,updated_at=? WHERE campaign_id=? AND company_id=?", (contact_id, utc_now(), campaign_id, company_id))
        return contact_id

    def import_existing_research(self, campaign_id: str, path: str, *, mapping: dict[str, str] | None = None, mode: str = "UPLOAD_ONLY") -> dict[str, Any]:
        """Import a CSV/XLSX file. Upload-only never calls a provider; enrich only fills missing requested fields."""
        mode = mode.upper()
        if mode not in {"UPLOAD_ONLY", "UPLOAD_AND_ENRICH"}:
            raise ValueError("mode must be UPLOAD_ONLY or UPLOAD_AND_ENRICH")
        rows, proposal = load_research(path)
        selected = {**proposal, **(mapping or {})}
        if "company_name" not in selected:
            raise ValueError("A company_name column mapping is required")
        campaign = self.campaign(campaign_id)
        if campaign["status"] != CampaignState.NEW:
            raise ValueError("existing research can only be imported before discovery begins")
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERING, {"source": "existing_research_upload", "mode": mode})
        config = self._config(campaign_id)
        reverse = {column: canonical for canonical, column in selected.items()}
        imported = skipped = 0
        company_ids: list[str] = []
        for index, row in enumerate(rows, start=2):
            def get(canonical: str, fallback: str = "") -> str:
                return str(row.get(selected.get(canonical, ""), fallback) or "").strip()
            name = get("company_name")
            if not name:
                skipped += 1
                continue
            website = get("official_website")
            custom = {header: value for header, value in row.items() if header not in reverse and str(value or "").strip()}
            uploaded_country, uploaded_admin1, uploaded_admin2, uploaded_city = get("country"), get("admin_level_1"), get("admin_level_2"), get("city")
            # Preserve pre-Phase-3 upload compatibility only for entirely
            # geography-empty legacy rows at a country/state-wide scope. A city
            # scope never receives this default, and explicit UNKNOWN is never
            # promoted to in-scope.
            legacy_scope_default = False
            scopes = effective_geography_scopes(config.to_dict())
            if not any((uploaded_country, uploaded_admin1, uploaded_admin2, uploaded_city)):
                # A country-wide campaign is the only scope represented by an
                # empty effective-scope list.  Preserve legacy uploads there,
                # and for one verified Admin-Level-1 scope only.  Never fill
                # a City/Level-2 campaign from its parents: the location must
                # remain unverified until the row supplies enough evidence.
                if not scopes:
                    uploaded_country = config.country
                    legacy_scope_default = True
                elif len(scopes) == 1 and scopes[0].get("level") == "admin_level_1":
                    uploaded_country = config.country
                    uploaded_admin1 = scopes[0].get("name", "")
                    legacy_scope_default = True
            lead = Lead(
                external_id=f"upload-{index}", company_name=name, website=website,
                country=uploaded_country,
                admin_level_1=uploaded_admin1, city=uploaded_city, customer_type=config.customer_type,
                description=str(custom.get("Description") or custom.get("Company Description") or ""),
                source_urls=[website] if website.startswith(("https://", "http://")) else [],
                contact_name=get("contact_name"), contact_role=get("contact_role"), business_email=get("business_email"),
                custom_fields=custom, country_code=get("country_code") or custom.get("Country Code", ""),
                admin_level_1_code=get("admin_level_1_code") or custom.get("Admin Level 1 Code", ""),
                admin_level_2=uploaded_admin2 or custom.get("Admin Level 2", ""),
                admin_level_2_code=get("admin_level_2_code") or custom.get("Admin Level 2 Code", ""),
                city_code=get("city_code") or custom.get("City Code", ""),
            )
            geography_result = validate_lead_geography(config.to_dict(), lead)
            annotate_lead(lead, geography_result)
            if legacy_scope_default:
                lead.custom_fields = {**lead.custom_fields, "geography_input_policy": "LEGACY_SCOPE_DEFAULT"}
            if geography_result.status == IN_SCOPE:
                status, reason, confidence = "QUALIFIED", "Imported research is within campaign geography", 0.75
            elif geography_result.status == OUTSIDE_GEOGRAPHY:
                status, reason, confidence = "EXCLUDED", geography_result.reason, 1.0
            else:
                status, reason, confidence = "UNCERTAIN", geography_result.reason, 0.0
            company_id = self._upsert_company_contact(campaign_id, lead, "qualified" if status == "QUALIFIED" else "excluded" if status == "EXCLUDED" else "uncertain", reason, confidence)
            self._upsert_uploaded_contact(campaign_id, company_id, lead)
            self._persist_research_result(campaign_id, company_id, "Geography Boundary", geography_result.to_dict(), confidence=confidence, status="complete" if geography_result.status == IN_SCOPE else "ambiguous", query="existing research upload")
            if status == "QUALIFIED":
                company_ids.append(company_id)
            for header, value in row.items():
                if not str(value or "").strip():
                    continue
                canonical = reverse.get(header)
                field_name = {
                    "company_name": "Company Name", "official_website": "Official Website", "country": "Country",
                    "admin_level_1": "State / Province / Region", "city": "City", "contact_name": "Contact Name",
                    "contact_role": "Contact Role", "business_email": "Business Email",
                }.get(canonical, header)
                self.db.execute("INSERT OR IGNORE INTO research_fields(campaign_id,field_name,source) VALUES(?,?,?)", (campaign_id, field_name, "existing_research_upload"))
                sources = [{"url": website, "title": "User-uploaded row", "query": "existing research upload"}] if website.startswith(("https://", "http://")) else []
                self._persist_research_result(campaign_id, company_id, field_name, value, confidence=0.7, status="uploaded", sources=sources, query="existing research upload")
            imported += 1
        coverage = {"provider": "user_upload", "file": str(path), "mode": mode, "rows": len(rows), "imported": imported, "skipped": skipped, "mapping": selected, "coverage_note": "User-provided research was imported; this is not a claim that it was independently verified."}
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERED, coverage)
        self.db.audit("Existing Research Imported", campaign_id, "campaign", campaign_id, coverage)
        result: dict[str, Any] = {**coverage, "mapping_proposal": proposal}
        if mode == "UPLOAD_AND_ENRICH":
            result["enrichment"] = self.enrich_imported_research(campaign_id, company_ids)
        else:
            # Upload-only treats supplied facts as imported research and never invokes
            # a provider. Advancing state keeps the normal draft workflow available.
            self._set_campaign_state(campaign_id, CampaignState.RESEARCHING, {"mode": "UPLOAD_ONLY", "provider_called": False})
            self._set_campaign_state(campaign_id, CampaignState.RESEARCHED, {"mode": "UPLOAD_ONLY", "provider_called": False})
        return result

    def add_manual_lead(self, campaign_id: str, lead: Lead) -> dict[str, Any]:
        """Add one operator-supplied lead through the same hard geography boundary.

        This path is intentionally provider-free: manual data is still only a
        candidate until the local typed Geography Registry validates it.
        """
        campaign = self.campaign(campaign_id)
        if campaign["status"] != CampaignState.NEW:
            raise ValueError("manual leads can only be added before discovery begins")
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERING, {"source": "manual_add"})
        config = self._config(campaign_id)
        result = validate_lead_geography(config.to_dict(), lead)
        annotate_lead(lead, result)
        if result.status == IN_SCOPE:
            status, reason, confidence = "QUALIFIED", "Manual lead is within campaign geography", 0.75
            stored_status = "qualified"
        elif result.status == OUTSIDE_GEOGRAPHY:
            status, reason, confidence = "EXCLUDED", result.reason, 1.0
            stored_status = "excluded"
        else:
            status, reason, confidence = "UNCERTAIN", result.reason, 0.0
            stored_status = "uncertain"
        company_id = self._upsert_company_contact(campaign_id, lead, stored_status, reason, confidence)
        self._upsert_uploaded_contact(campaign_id, company_id, lead)
        self._persist_research_result(
            campaign_id, company_id, "Geography Boundary", result.to_dict(),
            confidence=confidence, status="complete" if result.status == IN_SCOPE else "ambiguous",
            query="manual add",
        )
        if result.status == GEOGRAPHY_UNVERIFIED:
            self.db.audit("Manual Lead Needs Geography Review", campaign_id, "company", company_id, {"reason": reason, "geography_status": result.status})
        elif result.status == OUTSIDE_GEOGRAPHY:
            self.db.audit("Manual Lead Excluded Geography", campaign_id, "company", company_id, {"reason": reason, "geography_status": result.status})
        else:
            self.db.audit("Manual Lead Qualified", campaign_id, "company", company_id, {"reason": reason, "geography_status": result.status})
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERED, {"source": "manual_add", "geography_status": result.status})
        return {"company_id": company_id, "status": status, "geography": result.to_dict()}

    # ----- manual no-AI research and contact maintenance -----
    def _resolve_company(self, campaign_id: str, company: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND (c.id=? OR lower(c.company_name)=lower(?))", (campaign_id, company, company))
        if not row:
            raise KeyError(f"Company not found in campaign: {company}")
        return dict(row)

    def list_research(self, campaign_id: str) -> list[dict[str, Any]]:
        rows = self.db.fetchall("SELECT c.id,c.company_name,c.website,c.country,c.admin_level_1,c.city,cc.qualification_status,cc.current_state,ct.id contact_id,ct.name contact_name,ct.role contact_role,ct.business_email,ct.status contact_status FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? ORDER BY c.company_name", (campaign_id,))
        return [dict(row) for row in rows]

    def show_research(self, campaign_id: str, company: str) -> dict[str, Any]:
        item = self._resolve_company(campaign_id, company)
        facts = []
        for row in self.db.fetchall("SELECT * FROM research_results WHERE campaign_id=? AND company_id=? ORDER BY field_name", (campaign_id, item["id"])):
            fact = dict(row); fact["value"] = json.loads(fact.pop("value_json"))
            fact["sources"] = [dict(x) for x in self.db.fetchall("SELECT url,source_title,query,retrieved_at FROM research_sources WHERE research_result_id=?", (row["id"],))]
            facts.append(fact)
        contacts = [dict(x) for x in self.db.fetchall("SELECT id,name,role,business_email,status,custom_fields_json FROM contacts WHERE company_id=?", (item["id"],))]
        return {"company": item, "research": facts, "contacts": contacts}

    def edit_research(self, campaign_id: str, company: str, *, field_name: str, value: Any, status: str = "PROVIDED", source_url: str = "", note: str = "") -> dict[str, Any]:
        status = status.upper()
        if status not in {"PROVIDED", "MISSING", "UNKNOWN", "VERIFIED_PUBLIC", "SUPPORTED", "INFERRED"}:
            raise ValueError("research status must be PROVIDED, MISSING, UNKNOWN, VERIFIED_PUBLIC, SUPPORTED, or INFERRED")
        item = self._resolve_company(campaign_id, company)
        value = "" if status in {"MISSING", "UNKNOWN"} and value is None else value
        sources = [{"url": source_url, "title": "Manual user-provided source", "query": "manual edit"}] if source_url else None
        self.db.execute("INSERT OR IGNORE INTO research_fields(campaign_id,field_name,source) VALUES(?,?,?)", (campaign_id, field_name, "manual"))
        self._persist_research_result(campaign_id, item["id"], field_name, value, confidence=1.0 if status == "VERIFIED_PUBLIC" else 0.7 if status in {"PROVIDED", "SUPPORTED"} else 0.0, status=status, sources=sources, query="manual edit")
        self.db.audit("Research Edited", campaign_id, "company", item["id"], {"field": field_name, "status": status, "note": note})
        return {"company_id": item["id"], "field_name": field_name, "status": status}

    def add_contact(self, campaign_id: str, company: str, *, name: str = "", role: str = "", email: str = "", source: str = "USER_PROVIDED", note: str = "") -> str:
        item = self._resolve_company(campaign_id, company)
        contact_id = f"ct-{uuid.uuid4().hex[:12]}"
        metadata = {"source": source, "note": note, "verification_status": "USER_PROVIDED" if source == "USER_PROVIDED" else "UNVERIFIED_PUBLIC"}
        self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (contact_id, item["id"], name, role, normalize_email(email), json_dumps(metadata), "active", utc_now()))
        self.db.execute("UPDATE campaign_contacts SET contact_id=?,updated_at=? WHERE campaign_id=? AND company_id=?", (contact_id, utc_now(), campaign_id, item["id"]))
        self.db.audit("Contact Added", campaign_id, "contact", contact_id, {"source": source, "email_present": bool(email)})
        return contact_id

    def edit_contact(self, campaign_id: str, contact_id: str, *, name: str | None = None, role: str | None = None, email: str | None = None, status: str | None = None, source: str | None = None, note: str | None = None) -> None:
        row = self.db.fetchone("SELECT ct.* FROM contacts ct JOIN campaign_contacts cc ON cc.company_id=ct.company_id WHERE cc.campaign_id=? AND ct.id=?", (campaign_id, contact_id))
        if not row:
            raise KeyError(contact_id)
        metadata = json.loads(row["custom_fields_json"] or "{}")
        if source is not None: metadata["source"] = source
        if note is not None: metadata["note"] = note
        self.db.execute("UPDATE contacts SET name=?,role=?,business_email=?,status=?,custom_fields_json=? WHERE id=?", (name if name is not None else row["name"], role if role is not None else row["role"], normalize_email(email) if email is not None else row["business_email"], status if status is not None else row["status"], json_dumps(metadata), contact_id))
        self.db.audit("Contact Edited", campaign_id, "contact", contact_id, {"email_changed": email is not None})

    def monitor_inbox(self, campaign_id: str, inbox: Any | None = None) -> dict[str, Any]:
        """Read only replies that can be tied to an existing Test send.

        The application never treats a sender address or an arbitrary inbox
        message as sufficient proof.  A reply must reference a stored outbound
        test Message-ID, and real accounts use their saved receive configuration
        through the account router rather than process-wide IMAP environment
        variables.
        """
        config = self._config(campaign_id)
        mode, test_email, _recipient = self._test_target(config)
        known = {str(row["provider_message_id"]) for row in self.db.fetchall(
            "SELECT provider_message_id FROM outbound_messages WHERE campaign_id=? AND status='test_sent' AND provider_message_id IS NOT NULL",
            (campaign_id,),
        )}
        seen = {str(row["provider_uid"]) for row in self.db.fetchall(
            "SELECT provider_uid FROM inbound_messages WHERE campaign_id=? AND provider_uid IS NOT NULL", (campaign_id,)
        )}
        if not known:
            return {"matched": 0, "processed": [], "scope": "matching test threads only", "read_only": True, "mode": mode}
        if inbox is None:
            fetcher = getattr(self.email, "fetch_test_replies", None)
            if not fetcher:
                raise ValueError("Reply monitoring is unavailable for this sender account.")
            messages = fetcher(
                sender_account_id=config.sender_account_id or "", campaign_id=campaign_id,
                known_message_ids=known, test_email=test_email, seen_uids=seen,
            )
        else:
            messages = inbox.fetch_campaign_replies(
                campaign_id=campaign_id, known_message_ids=known, test_email=test_email, seen_uids=seen,
            )
        for message in messages:
            message.headers["X-Outreach-Agent-Test-Matched"] = "true"
            message.headers["X-Outreach-Agent-Mode"] = mode.lower()
        processed = [self.process_inbound(campaign_id, message) for message in messages]
        return {"matched": len(messages), "processed": processed, "scope": "matching test threads only", "read_only": True, "mode": mode}

    def enrich_imported_research(self, campaign_id: str, company_ids: list[str] | None = None) -> dict[str, Any]:
        if self.campaign(campaign_id)["status"] != CampaignState.DISCOVERED:
            raise ValueError("uploaded enrichment requires a discovered campaign")
        self._set_campaign_state(campaign_id, CampaignState.RESEARCHING, {"mode": "UPLOAD_AND_ENRICH"})
        config = self._config(campaign_id)
        requested = list(dict.fromkeys(config.research_fields + config.custom_research_fields))
        if not requested:
            requested = ["Company Name", "Official Website", "Country", "Admin Level 1", "Admin Level 2", "City", "Customer Type", "Company Summary"]
        context_setter = getattr(self.research, "set_campaign_context", None)
        if context_setter:
            context_setter({"customer_type": config.customer_type, "icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "include": config.include_conditions, "exclude": config.exclude_conditions, "research_fields": requested, "custom_fields": config.custom_research_fields, "additional_notes": config.additional_target_notes, "research_notes": config.research_notes})
        combined_notes = json_dumps({"icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "include": config.include_conditions, "exclude": config.exclude_conditions, "research_fields": requested, "custom_fields": config.custom_research_fields, "additional_notes": config.additional_target_notes, "research_notes": config.research_notes})
        sql = "SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.qualification_status='qualified' AND c.geography_status='IN_SCOPE'"
        rows = self.db.fetchall(sql, (campaign_id,))
        if company_ids is not None:
            allowed = set(company_ids)
            rows = [row for row in rows if row["id"] in allowed]
        companies_enriched = 0
        fields_requested = 0
        for row in rows:
            existing = {item["field_name"]: json.loads(item["value_json"]) for item in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, row["id"]))}
            missing = [field for field in requested if existing.get(field) in (None, "", "Unknown")]
            if not missing:
                continue
            fields_requested += len(missing)
            lead = Lead(row["external_id"], row["company_name"], row["website"], row["country"], row["admin_level_1"], row["city"], row["customer_type"], row["description"], json.loads(row["source_urls_json"] or "[]"))
            self._set_provider_scope(self.research, campaign_id, row["id"])
            values = self.research.research_company(lead, missing, combined_notes)
            sources_by_field = getattr(self.research, "last_sources", {})
            for field, value in values.items():
                complete = value not in (None, "", "Unknown")
                self._persist_research_result(campaign_id, row["id"], field, value, confidence=0.9 if complete else 0.4, status="complete" if complete else "ambiguous", sources=sources_by_field.get(field), query=f"enrich imported research: {lead.company_name}")
            companies_enriched += 1
        self._set_campaign_state(campaign_id, CampaignState.RESEARCHED, {"companies_enriched": companies_enriched, "fields_requested": fields_requested, "selective": True})
        return {"companies_enriched": companies_enriched, "fields_requested": fields_requested, "selective": True}

    def research_campaign(self, campaign_id: str) -> dict[str, Any]:
        current = self.campaign(campaign_id)["status"]
        if current not in (CampaignState.DISCOVERED, CampaignState.QUALIFYING, CampaignState.RESEARCH_AMBIGUOUS):
            raise ValueError(f"research requires discovered campaign, got {current}")
        self._set_campaign_state(campaign_id, CampaignState.RESEARCHING)
        config = self._config(campaign_id)
        fields = list(dict.fromkeys(config.research_fields + config.custom_research_fields))
        if not fields:
            fields = ["Company Name", "Official Website", "Country", "Admin Level 1", "Admin Level 2", "City", "Customer Type", "Company Summary", "Contact Name", "Contact Role", "Business Email", "Sources", "Confidence"]
        context_setter = getattr(self.research, "set_campaign_context", None)
        if context_setter:
            context_setter({"customer_type": config.customer_type, "icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "include": config.include_conditions, "exclude": config.exclude_conditions, "research_fields": fields, "custom_fields": config.custom_research_fields, "additional_notes": config.additional_target_notes, "research_notes": config.research_notes})
        combined_notes = json_dumps({"icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "include": config.include_conditions, "exclude": config.exclude_conditions, "research_fields": fields, "custom_fields": config.custom_research_fields, "additional_notes": config.additional_target_notes, "research_notes": config.research_notes})
        for field in fields:
            self.db.execute("INSERT OR IGNORE INTO research_fields(campaign_id,field_name,source) VALUES(?,?,?)", (campaign_id, field, "campaign_config"))
        rows = self.db.fetchall("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.qualification_status='qualified' AND c.geography_status='IN_SCOPE'", (campaign_id,))
        for row in rows:
            lead = Lead(row["external_id"], row["company_name"], row["website"], row["country"], row["admin_level_1"], row["city"], row["customer_type"], row["description"], json.loads(row["source_urls_json"]))
            self._set_provider_scope(self.research, campaign_id, row["id"])
            result = self.research.research_company(lead, fields, combined_notes)
            provider_sources = getattr(self.research, "last_sources", {})
            for field, value in result.items():
                complete = value not in (None, "", "Unknown")
                sources = provider_sources.get(field) or [{"url": url, "title": "Discovery source", "query": f"company research: {lead.company_name}"} for url in lead.source_urls]
                self._persist_research_result(campaign_id, row["id"], field, value, confidence=0.9 if complete else 0.4, status="complete" if complete else "ambiguous", sources=sources, query=f"company research: {lead.company_name}")
            self.db.audit("Research Completed", campaign_id, "company", row["id"], {"fields": list(result), "source_count": sum(len(x) for x in provider_sources.values())})
        self._set_campaign_state(campaign_id, CampaignState.RESEARCHED, {"companies": len(rows), "fields": fields})
        return {"companies": len(rows), "fields": fields}

    def research_contacts(self, campaign_id: str) -> dict[str, Any]:
        if self.campaign(campaign_id)["status"] not in (CampaignState.RESEARCHED, CampaignState.CONTACT_NOT_FOUND):
            raise ValueError("contact research requires researched campaign")
        self._set_campaign_state(campaign_id, CampaignState.CONTACT_RESEARCH)
        config = self._config(campaign_id)
        context_setter = getattr(self.research, "set_campaign_context", None)
        if context_setter:
            context_setter({"customer_type": config.customer_type, "icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "target_recipient_role": config.target_recipient_role, "research_fields": config.research_fields + config.custom_research_fields, "research_notes": config.research_notes})
        rows = self.db.fetchall("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.qualification_status='qualified' AND c.geography_status='IN_SCOPE'", (campaign_id,))
        found = low_confidence = not_found = ambiguous = 0
        for row in rows:
            lead = Lead(row["external_id"], row["company_name"], row["website"], row["country"], row["admin_level_1"], row["city"], row["customer_type"], row["description"], json.loads(row["source_urls_json"] or "[]"))
            self._set_provider_scope(self.research, campaign_id, row["id"])
            contact = self.research.research_contact(lead, config.target_recipient_role)
            confidence = float(contact.get("confidence", 1.0))
            sources = getattr(self.research, "last_contact_sources", [])
            email = normalize_email(contact.get("business_email", ""))
            explicit_verification = contact.get("verification_status", "")
            verification = explicit_verification or ("VERIFIED_PUBLIC" if email and sources and confidence >= 0.7 else "UNVERIFIED_PUBLIC" if email else "NOT_FOUND")
            contact_meta = {"confidence": confidence, "evidence_summary": contact.get("evidence_summary", ""), "source_urls": [source.get("url") for source in sources], "source_type": "public_web" if sources else "not_available", "verification_status": verification}
            if email:
                contact_id = f"ct-{uuid.uuid4().hex[:12]}"
                usable = verification in {"VERIFIED_PUBLIC", "USER_PROVIDED", "FAKE_TEST_ONLY"} and confidence >= 0.7
                status = "active" if usable else "low_confidence"
                self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (contact_id, row["id"], contact.get("name", ""), contact.get("role", ""), email, json_dumps(contact_meta), status, utc_now()))
                self.db.execute("UPDATE campaign_contacts SET contact_id=?,current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (contact_id, CampaignState.CONTACT_FOUND if usable else CampaignState.HUMAN_REVIEW, utc_now(), campaign_id, row["id"]))
                if usable:
                    found += 1
                else:
                    low_confidence += 1
            else:
                contact_id = None
                if contact.get("name") or contact.get("role"):
                    ambiguous += 1
                    self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (CampaignState.HUMAN_REVIEW, utc_now(), campaign_id, row["id"]))
                else:
                    not_found += 1
                    self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (CampaignState.CONTACT_NOT_FOUND, utc_now(), campaign_id, row["id"]))
            for field, value in {"Contact Name": contact.get("name", ""), "Contact Role": contact.get("role", ""), "Business Email": email, "Confidence": confidence}.items():
                self._persist_research_result(campaign_id, row["id"], field, value, confidence=confidence, status="complete" if value not in (None, "") else "ambiguous", sources=sources, query=f"public contact research: {lead.company_name}")
            self.db.audit("Contact Research Completed", campaign_id, "company", row["id"], {"email_found": bool(email), "confidence": confidence, "verification_status": verification, "sources": len(sources)})
        self._set_campaign_state(campaign_id, CampaignState.CONTACT_FOUND if found else CampaignState.CONTACT_NOT_FOUND, {"found": found, "low_confidence": low_confidence, "not_found": not_found, "ambiguous": ambiguous})
        return {"found": found, "low_confidence": low_confidence, "not_found": not_found, "ambiguous": ambiguous, "total": len(rows)}

    # ----- generation, approval, sending -----
    def generate(self, campaign_id: str) -> dict[str, Any]:
        # Uploaded research may already include contacts, so no-AI users can
        # draft directly after import without requiring a pointless enrichment step.
        if self.campaign(campaign_id)["status"] not in (CampaignState.RESEARCHED, CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND):
            raise ValueError("generate requires researched data or contact research")
        config = self._config(campaign_id)
        template_row = self.db.fetchone("SELECT * FROM template_versions WHERE template_id=? AND version=?", (config.template_id, config.template_version or 1)) if config.template_id else None
        template = dict(template_row) if template_row else None
        rows = self.db.fetchall("SELECT c.*,ct.id AS contact_id,ct.name AS contact_name,ct.role AS contact_role,ct.business_email,ct.custom_fields_json AS contact_custom_fields FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? AND cc.qualification_status='qualified' AND c.geography_status='IN_SCOPE' AND (ct.status='active' OR ct.status IS NULL)", (campaign_id,))
        template_requires_tracking = bool(template and any(
            marker in (template.get("subject_template", "") + template.get("body_template", ""))
            for marker in ("{tracking_url}", "{{tracking_url}}", "{tracked_website_url}", "{{tracked_website_url}}")
        ))
        generated = incomplete = 0
        for row in rows:
            if not row["business_email"]:
                continue
            destination_url = self.resolve_destination_url(config)
            facts = {r["field_name"]: json.loads(r["value_json"]) for r in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, row["id"]))}
            research_snapshot = {
                "official_website": row["website"] or "",
                "contact_name": row["contact_name"] or "",
                "contact_role": row["contact_role"] or "",
                "research_facts": facts,
            }
            tracking = self.tracking.create_link(
                campaign_id, destination_url, company_id=row["id"], contact_id=row["contact_id"],
                country=row["country"], admin_level_1=row["admin_level_1"], admin_level_2=row["admin_level_2"],
                city=row["city"], customer_type=row["customer_type"], template_id=config.template_id,
                template_version=config.template_version, sender_account_id=config.sender_account_id,
                campaign_name=config.name, campaign_slug=config.campaign_slug, company_name=row["company_name"],
                website_resource_id=config.destination_website_id, research_snapshot=research_snapshot,
                test_or_production="PRODUCTION",
            ) if config.tracking_enabled and destination_url else None
            tracking_url = tracking["tracking_url"] if tracking else ""
            company_custom = json.loads(row["custom_fields_json"] or "{}")
            contact_custom = json.loads(row["contact_custom_fields"] or "{}")
            contact_name = row["contact_name"] or ""
            first_name = contact_name.split()[0] if contact_name.strip() else ""
            values: dict[str, Any] = {"first_name": first_name, "contact_name": contact_name, "company_name": row["company_name"], "country": row["country"], "state": row["admin_level_1"], "admin_level_1": row["admin_level_1"], "city": row["city"], "customer_type": row["customer_type"], "website": row["website"], "website_url": row["website"], "official_website": row["website"], "lead_website": row["website"], "destination_website_url": destination_url, "tracked_website_url": tracking_url, "tracking_url": tracking_url}
            for source in (facts, company_custom, contact_custom):
                for key, value in source.items():
                    values.setdefault(normalize_variable_name(key), value)
            ai_generator = getattr(self.research, "generate_email", None)
            personalization: list[str] = []
            if ai_generator and config.email_mode.lower() in {"ai_generate", "ai_generate_and_edit"}:
                self._set_provider_scope(self.research, campaign_id, row["id"])
                generated_email = ai_generator(config=config.to_dict(), company={"name": row["company_name"], "website": row["website"], "country": row["country"], "region": row["admin_level_1"], "city": row["city"]}, contact={"name": contact_name, "role": row["contact_role"], "email": row["business_email"]}, facts=facts, tracking_url=tracking_url, template=template)
                subject, body = generated_email["subject"], generated_email["body"]
                personalization = generated_email.get("personalization_fact_fields", [])
                subject_result, body_result = render_template(subject, values), render_template(body, values)
            elif template:
                subject_result, body_result = render_template(template["subject_template"], values), render_template(template["body_template"], values)
                subject, body = subject_result.text, body_result.text
            else:
                subject = f"A practical idea for {row['company_name']}"
                body = (f"Hi {contact_name or 'there'},\n\nI’m reaching out because {row['company_name']} looks like a strong fit for {config.product_or_service or config.customer_type}. "
                        f"{config.value_proposition or 'We help teams improve outcomes with a practical, low-friction approach.'}\n\n{config.cta}\n\nBest,\n{config.sender_account_id or 'Sales Team'}")
                subject_result, body_result = render_template(subject, values), render_template(body, values)
            subject, body = subject_result.text, body_result.text
            missing = sorted(set(subject_result.missing + body_result.missing + (["tracking_url"] if template_requires_tracking and not tracking_url else [])))
            status = "DRAFT_INCOMPLETE" if missing else "draft"
            self.db.execute("INSERT INTO outbound_messages(id,campaign_id,company_id,contact_id,sender_account_id,recipient_email,subject,body,template_id,template_version,message_kind,status,tracking_url,missing_variables_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (f"out-{uuid.uuid4().hex[:12]}", campaign_id, row["id"], row["contact_id"], config.sender_account_id, row["business_email"], subject, body, config.template_id, config.template_version, "first_touch", status, tracking_url or None, json_dumps(missing), utc_now()))
            self.db.audit("Draft Generated", campaign_id, "company", row["id"], {"recipient": row["business_email"], "template_id": config.template_id, "personalization_fact_fields": personalization, "missing_variables": missing})
            generated += 1; incomplete += int(bool(missing))
        self._set_campaign_state(campaign_id, CampaignState.DRAFTED, {"drafted": generated, "incomplete": incomplete})
        self._set_campaign_state(campaign_id, CampaignState.TEST_READY)
        return {"drafted": generated, "draft_incomplete": incomplete}

    def update_draft(self, campaign_id: str, message_id: str, *, subject: str, body: str) -> None:
        row = self.db.fetchone("SELECT id,status FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        if not row:
            raise KeyError(message_id)
        if row["status"] not in {"draft", "DRAFT_INCOMPLETE"}:
            raise ValueError("only unsent draft messages can be edited")
        result_subject, result_body = render_template(subject, {}), render_template(body, {})
        missing = sorted(set(result_subject.missing + result_body.missing))
        status = "DRAFT_INCOMPLETE" if missing else "draft"
        self.db.execute("UPDATE outbound_messages SET subject=?,body=?,status=?,missing_variables_json=? WHERE id=?", (result_subject.text, result_body.text, status, json_dumps(missing), message_id))
        self.db.audit("Draft Edited", campaign_id, "outbound_message", message_id, {"missing_variables": missing})

    def save_draft_as_template(self, campaign_id: str, message_id: str, name: str) -> tuple[str, int]:
        row = self.db.fetchone("SELECT subject,body,status FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        if not row:
            raise KeyError(message_id)
        if row["status"] != "draft":
            raise ValueError("only unsent draft messages can be saved as a template")
        template = self.add_template(name, row["subject"], row["body"], mode="saved_draft")
        self.db.audit("Draft Saved As Template", campaign_id, "outbound_message", message_id, {"template_id": template[0], "version": template[1]})
        return template

    def _sender_email(self, config: CampaignConfig) -> str:
        if not config.sender_account_id:
            raise ValueError("sender_account_id is required")
        row = self.db.fetchone("SELECT email_address FROM email_accounts WHERE id=? AND active=1", (config.sender_account_id,))
        if not row:
            raise ValueError("sender account is missing or inactive")
        return row["email_address"]

    def _channel(self, channel_id: str | None) -> dict[str, Any] | None:
        if not channel_id:
            return None
        row = self.db.fetchone("SELECT * FROM notification_channels WHERE id=? AND active=1", (channel_id,))
        return dict(row) if row else None

    def _notify(self, campaign_id: str, channel_id: str | None, event_type: str, payload: dict[str, Any]) -> None:
        channel = self._channel(channel_id)
        if not channel:
            return
        if getattr(self.notifications, "is_real_provider", False):
            if not str(channel.get("target", "")).startswith("env:FEISHU_TEST_WEBHOOK_URL"):
                raise RuntimeError("Real Feishu notifications are limited to env:FEISHU_TEST_WEBHOOK_URL test channels.")
            payload = {**payload, "summary": "Test-only campaign event; no customer outreach was sent."}
        result = self.notifications.send(channel, event_type, payload)
        self.db.execute("INSERT INTO notifications(id,campaign_id,channel_id,event_type,payload_json,provider_message_id,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (f"nt-{uuid.uuid4().hex[:12]}", campaign_id, channel_id, event_type, json_dumps(payload), result.get("provider_message_id"), "sent" if result.get("ok") else "failed", utc_now()))

    def _test_target(self, config: CampaignConfig) -> tuple[str, str, dict[str, Any] | None]:
        """Resolve an isolated delivery target. Lead/contact email is never used."""
        account = self.email_account(config.sender_account_id or "")
        if account["provider"] == "fake":
            # Legacy Fake campaigns predate the explicit mode selector. They are
            # safely interpreted as local Demo Mode, never as real Test Mode.
            if config.email_test_mode.upper() not in {"DEMO", "TEST"}:
                raise ValueError("Developer / Demo Email requires Demo Mode.")
            email = normalize_email(config.test_email)
            if not email.endswith(".test"):
                raise ValueError("Developer / Demo Email only supports a .test Demo recipient.")
            return "DEMO", email, None
        if config.email_test_mode.upper() != "TEST" or not config.test_recipient_id:
            raise ValueError("VERIFICATION_REQUIRED: select a verified Test Recipient for Real Test Mode.")
        recipient = self.test_recipient(config.test_recipient_id, verified=True)
        return "TEST", str(recipient["email_address"]), recipient

    def _real_test_limit_ok(self, sender_account_id: str) -> None:
        today = datetime.now(UTC).date().isoformat()
        used = int(self.db.fetchone("SELECT COUNT(*) AS n FROM test_send_audits WHERE sender_account_id=? AND substr(sent_at,1,10)=? AND mode='TEST' AND status='sent'", (sender_account_id, today))["n"])
        if used >= test_send_daily_limit():
            raise ValueError("TEST_LIMIT_REACHED")

    def send_test(self, campaign_id: str, draft_id: str | None = None) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        if campaign["status"] != CampaignState.TEST_READY:
            raise ValueError("campaign is not ready for test")
        config = self._config(campaign_id)
        sender = self._sender_email(config)
        mode, recipient_email, recipient = self._test_target(config)
        # A legacy hermetic Fake campaign may carry live_send=True for older
        # workflow simulations. A real Test Email never may.
        if bool(campaign.get("live_send")) and mode == "TEST":
            raise RuntimeError("Production sending remains disabled for Real Test Mode.")
        incomplete = self.db.fetchall("SELECT id,missing_variables_json FROM outbound_messages WHERE campaign_id=? AND status='DRAFT_INCOMPLETE'", (campaign_id,))
        if any(name in {"tracking_url", "tracked_website_url", "destination_website_url"} for row in incomplete for name in json.loads(row["missing_variables_json"] or "[]")):
            raise ValueError("WEBSITE_REQUIRED: Add your Website before Test Send.")
        if incomplete:
            raise ValueError("DRAFT_INCOMPLETE messages must be fixed before test send.")
        where = " AND om.id=?" if draft_id else ""
        params: tuple[Any, ...] = (campaign_id, draft_id) if draft_id else (campaign_id,)
        drafts = self.db.fetchall("SELECT om.* FROM outbound_messages om JOIN companies c ON c.id=om.company_id WHERE om.campaign_id=? AND om.status='draft' AND c.geography_status='IN_SCOPE'" + where + " ORDER BY om.created_at", params)
        if not drafts:
            raise ValueError("no complete draft selected")
        # Real Internet Test Mode is strictly one draft per request. Demo mode
        # retains the old multi-draft local simulation for regression fixtures.
        if mode == "TEST" and len(drafts) != 1:
            raise ValueError("Select exactly one draft for a Test Email. Bulk Test Send is blocked.")
        if mode == "TEST":
            self._real_test_limit_ok(config.sender_account_id or "")
        sent = 0
        test_tracking_urls: list[str] = []
        last_token = None
        for draft in drafts:
            body, tracking_token = draft["body"], None
            if draft["tracking_url"]:
                production_link = self.db.fetchone("SELECT * FROM tracking_links WHERE tracking_url=?", (draft["tracking_url"],))
                if production_link:
                    link = dict(production_link)
                    test_tracking = self.tracking.create_link(campaign_id, link["base_destination_url"] or link["destination_url"], company_id=link.get("company_id"), contact_id=link.get("contact_id"), country=link.get("country") or "", admin_level_1=link.get("admin_level_1") or "", admin_level_2=link.get("admin_level_2") or "", city=link.get("city") or "", customer_type=link.get("customer_type") or "", template_id=link.get("template_id"), template_version=link.get("template_version"), sender_account_id=link.get("sender_account_id"), campaign_name=config.name, campaign_slug=config.campaign_slug, company_name=link.get("company_name") or "", website_resource_id=config.destination_website_id, research_snapshot=json.loads(link.get("research_snapshot_json") or "{}"), test_or_production="TEST")
                    body = body.replace(str(draft["tracking_url"]), test_tracking["tracking_url"])
                    tracking_token, last_token = test_tracking["id"], test_tracking["id"]
                    test_tracking_urls.append(test_tracking["tracking_url"])
            result = self.email.send_email(sender=sender, recipient=recipient_email, subject=draft["subject"], body=body, live=False, metadata={"campaign_id": campaign_id, "sender_account_id": config.sender_account_id, "mode": mode, "test_recipient_id": recipient["id"] if recipient else None, "recipient_source": "verified_test_recipient" if recipient else "demo_test_recipient", "campaign_recipient": False, "original_lead_recipient": draft["recipient_email"], "test_only": True})
            now = utc_now()
            self.db.execute("UPDATE outbound_messages SET status='test_sent',provider_message_id=?,sent_at=?,delivery_mode=?,test_recipient_id=? WHERE id=?", (result["provider_message_id"], now, mode, recipient["id"] if recipient else None, draft["id"]))
            if mode == "TEST" and recipient:
                audit_id = f"testsend-{uuid.uuid4().hex[:12]}"
                self.db.execute("INSERT INTO test_send_audits(id,campaign_id,sender_account_id,test_recipient_id,test_message_id,provider_message_id,tracking_token_id,mode,status,sent_at,recipient_snapshot) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (audit_id, campaign_id, config.sender_account_id, recipient["id"], draft["id"], result.get("provider_message_id"), tracking_token, "TEST", "sent", now, recipient_email))
                self.db.audit("Real Test Sent", campaign_id, "test_send", audit_id, {"sender_account_id": config.sender_account_id, "test_recipient_id": recipient["id"], "tracking_token_id": tracking_token})
            else:
                self.db.audit("Demo Test Sent", campaign_id, "outbound_message", draft["id"], {"recipient": recipient_email, "mode": "DEMO"})
            sent += 1
        self._notify(campaign_id, config.test_notification_channel_id, "test_send", {"campaign": campaign_id, "count": sent, "test_recipient": recipient_email, "mode": mode})
        self._set_campaign_state(campaign_id, CampaignState.TEST_SENT, {"count": sent, "recipient": recipient_email, "mode": mode, "test_tracking_urls": test_tracking_urls, "test_tracking_token": last_token})
        # This state remains an approval/production lock, not an authorization to send leads.
        self._set_campaign_state(campaign_id, CampaignState.AWAITING_APPROVAL)
        return {"sent": sent, "recipient": recipient_email, "mode": mode, "live": False, "test_tracking_urls": test_tracking_urls, "test_tracking_token": last_token}

    def approve(self, campaign_id: str) -> None:
        if self.campaign(campaign_id)["status"] != CampaignState.AWAITING_APPROVAL:
            raise ValueError("campaign is not awaiting approval")
        self.db.execute("UPDATE campaigns SET approved_at=?,updated_at=? WHERE id=?", (utc_now(), utc_now(), campaign_id))
        self._set_campaign_state(campaign_id, CampaignState.APPROVED)
        self.db.audit("Campaign Approved", campaign_id, "campaign", campaign_id, {})

    def start(self, campaign_id: str) -> dict[str, Any]:
        """Run only the hermetic Fake/Demo workflow; credentialed lead sends stay blocked."""
        campaign = self.campaign(campaign_id)
        if campaign["status"] != CampaignState.APPROVED:
            raise ValueError("campaign must be APPROVED")
        config = self._config(campaign_id)
        if getattr(self.email, "is_real_provider", False) or self.email.__class__.__name__ == "AccountEmailRouter":
            raise RuntimeError("Phase 2B hard-blocks customer/lead sends. Only send_test() may use a test-only real provider.")
        if config.email_test_mode.upper() != "DEMO":
            raise RuntimeError("Production customer/lead sending is disabled; Real Test Mode never authorizes lead sends.")
        if bool(campaign.get("live_send")) and os.getenv("LIVE_SEND", "false").lower() == "true":
            raise RuntimeError("Phase 2A hard-blocks real live send; no real email provider is connected")
        self._set_campaign_state(campaign_id, CampaignState.SENDING, {"live": False, "demo_only": True})
        rows = self.db.fetchall("SELECT om.*,c.company_name FROM outbound_messages om LEFT JOIN companies c ON c.id=om.company_id WHERE om.campaign_id=? AND om.status='test_sent'", (campaign_id,))
        sent = blocked = 0
        limit = int(config.sending_limits.get("per_run", 50))
        for draft in rows[:limit]:
            is_blocked, _reason = self.suppression.blocked(campaign_id, draft["recipient_email"], draft["company_name"] or "", config.no_go_list_ids)
            if is_blocked:
                self.db.execute("UPDATE outbound_messages SET status='suppressed' WHERE id=?", (draft["id"],)); blocked += 1; continue
            result = self.email.send_email(sender=self._sender_email(config), recipient=draft["recipient_email"], subject=draft["subject"], body=draft["body"], live=False, metadata={"campaign_id": campaign_id, "mode": "DEMO_WORKFLOW", "campaign_recipient": True, "approved": True, "test_only": True})
            self.db.execute("UPDATE outbound_messages SET status='sent',provider_message_id=?,sent_at=? WHERE id=?", (result["provider_message_id"], utc_now(), draft["id"]))
            self.db.audit("Demo Workflow Simulated", campaign_id, "outbound_message", draft["id"], {"recipient": draft["recipient_email"], "no_network": True})
            sent += 1
        self._set_campaign_state(campaign_id, CampaignState.SENT, {"sent": sent, "suppressed": blocked, "live": False, "demo_only": True})
        self._set_campaign_state(campaign_id, CampaignState.WAITING_REPLY)
        return {"sent": sent, "suppressed": blocked, "live": False, "provider": "fake", "demo_only": True}

    # ----- replies and follow-up -----
    def process_inbound(self, campaign_id: str, message: InboundMessage) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        config = self._config(campaign_id)
        headers = message.headers or {}
        account = self.email_account(config.sender_account_id or "")
        test_mode = account["provider"] != "fake"
        recipient = self.test_recipient(config.test_recipient_id, verified=True) if test_mode and config.test_recipient_id else None
        if test_mode and (not recipient or normalize_email(message.sender_email) != recipient["email_address"] or headers.get("X-Outreach-Agent-Test-Matched") != "true"):
            # Never classify arbitrary/private inbox mail as a test reply.
            self.db.audit("Unrelated Inbox Message Ignored", campaign_id, "inbound_message", message.message_id, {})
            return {"status": "ignored_unrelated", "mode": "TEST"}
        row = None if test_mode else self.db.fetchone("SELECT id,company_id FROM contacts WHERE business_email=?", (normalize_email(message.sender_email),))
        company_id = row["company_id"] if row else None
        contact_id = row["id"] if row else message.contact_id
        inbound_id = message.message_id
        self.db.execute("INSERT OR IGNORE INTO inbound_messages(id,campaign_id,company_id,contact_id,sender_email,subject,body,headers_json,in_reply_to,references_json,provider_uid,delivery_mode,test_recipient_id,received_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (inbound_id, campaign_id, company_id, contact_id, normalize_email(message.sender_email), message.subject, message.body, json_dumps(headers), headers.get("In-Reply-To", ""), json_dumps(headers.get("References", "").split()), headers.get("X-Provider-UID", ""), "TEST" if test_mode else "DEMO", recipient["id"] if recipient else None, utc_now()))
        gate = gate_message(message.subject, message.sender_email, message.body)
        if gate:
            self.db.execute("INSERT OR REPLACE INTO message_types(inbound_message_id,category,effective_reply,details_json) VALUES(?,?,?,?)", (inbound_id, gate["category"], int(gate["effective_reply"]), json_dumps(gate)))
            if gate["kind"] == "suppression":
                if test_mode:
                    self.db.execute("INSERT INTO test_suppressions(campaign_id,test_recipient_id,email_address,reason,created_at) VALUES(?,?,?,?,?)", (campaign_id, recipient["id"] if recipient else None, normalize_email(message.sender_email), "explicit opt-out", utc_now()))
                    self.db.audit("Test Suppression Added", campaign_id, "test_recipient", recipient["id"] if recipient else None, {})
                    return {"status": "TEST_SUPPRESSED", "mode": "TEST", **gate}
                self.suppression.add("global", "EMAIL", message.sender_email, "explicit opt-out", "reply_gate")
                if company_id:
                    self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (CampaignState.SUPPRESSED, utc_now(), campaign_id, company_id))
                self.db.audit("Suppression Added", campaign_id, "contact", contact_id, {"email": message.sender_email, "reason": gate["category"]})
                return {"status": "suppressed", **gate}
            target = CampaignState.BOUNCED if gate["category"] == "bounce_or_delivery_failure" else CampaignState.AUTO_REPLY_IGNORED
            if company_id:
                self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (target, utc_now(), campaign_id, company_id))
            self.db.audit("Bounce Processed" if target == CampaignState.BOUNCED else "Auto Reply Ignored", campaign_id, "inbound_message", inbound_id, gate)
            return {"status": target, **gate}
        self.db.execute("UPDATE inbound_messages SET message_type='human',processed_at=? WHERE id=?", (utc_now(), inbound_id))
        self.db.execute("INSERT OR REPLACE INTO message_types(inbound_message_id,category,effective_reply,details_json) VALUES(?,?,?,?)", (inbound_id, "human_reply", 1, json_dumps({"version": VERSION})))
        self.db.execute("INSERT OR REPLACE INTO reply_classifications(inbound_message_id,intent,confidence,rationale,created_at) VALUES(?,?,?,?,?)", (inbound_id, "pending", 0, "waiting for classifier", utc_now()))
        self._set_provider_scope(self.classifier, campaign_id, company_id)
        classification = self.classifier.classify(message.body)
        intent = classification.get("intent") or classification.get("category")
        self.db.execute("UPDATE reply_classifications SET intent=?,confidence=?,rationale=? WHERE inbound_message_id=?", (intent, classification.get("confidence"), classification.get("rationale"), inbound_id))
        self.db.audit("Human Reply Classified", campaign_id, "inbound_message", inbound_id, classification)
        # The deterministic supplied-Skill gate already suppresses known explicit
        # opt-outs before the model runs. An AI DNC label after that gate can be an
        # ordinary rejection (for example, "not interested"). Preserve the Skill's
        # Human Reply First policy by reviewing it unless the campaign explicitly
        # opts into broader suppression.
        if test_mode:
            if intent == "DO_NOT_CONTACT":
                self.db.execute("INSERT INTO test_suppressions(campaign_id,test_recipient_id,email_address,reason,created_at) VALUES(?,?,?,?,?)", (campaign_id, recipient["id"] if recipient else None, normalize_email(message.sender_email), "classified test do-not-contact", utc_now()))
            self.db.audit("Test Reply Classified", campaign_id, "inbound_message", inbound_id, {"intent": intent, "mode": "TEST"})
            return {"status": "classified", "mode": "TEST", **classification}
        ordinary_dnc = intent == "DO_NOT_CONTACT"
        suppress_classified_dnc = ordinary_dnc and config.ordinary_rejection_policy.lower() == "suppress"
        if company_id:
            state = {"INTERESTED": CampaignState.ROUTED_TO_SALES, "DO_NOT_CONTACT": CampaignState.SUPPRESSED if suppress_classified_dnc else CampaignState.HUMAN_REVIEW, "REDIRECT_CONTACT": CampaignState.REDIRECTED, "OTHER_HUMAN_REPLY": CampaignState.HUMAN_REVIEW, "HUMAN_REVIEW": CampaignState.HUMAN_REVIEW}.get(intent, CampaignState.HUMAN_REVIEW)
            self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (state, utc_now(), campaign_id, company_id))
        if intent == "DO_NOT_CONTACT" and suppress_classified_dnc:
            self.suppression.add("global", "EMAIL", message.sender_email, "classified do-not-contact under campaign policy", "reply_classifier")
        elif intent == "DO_NOT_CONTACT":
            self.db.audit("Ordinary Rejection Needs Review", campaign_id, "inbound_message", inbound_id, {"intent": intent, "policy": config.ordinary_rejection_policy})
        elif intent == "INTERESTED":
            channel_id = self._route_channel(config, company_id)
            self._notify(campaign_id, channel_id, "interested_reply", {"campaign_id": campaign_id, "intent": intent, "sender": message.sender_email, "subject": message.subject, "body": message.body})
            self.db.audit("Lead Routed", campaign_id, "inbound_message", inbound_id, {"channel_id": channel_id, "intent": intent})
        elif intent == "REDIRECT_CONTACT":
            replacement_email = classification.get("extracted_contact_email", "")
            replacement_name = classification.get("extracted_contact_name", "")
            replacement_role = classification.get("extracted_contact_role", "")
            if company_id and replacement_email:
                replacement_id = f"ct-{uuid.uuid4().hex[:12]}"
                self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,created_at) VALUES(?,?,?,?,?,?,?)", (replacement_id, company_id, replacement_name, replacement_role, normalize_email(replacement_email), json_dumps({"source": "reply_redirect"}), utc_now()))
                self.db.audit("Contact Redirected", campaign_id, "contact", replacement_id, {"source_message": inbound_id, "email": replacement_email})
            else:
                self.db.audit("Contact Redirected", campaign_id, "inbound_message", inbound_id, {"next_action": "collect replacement contact"})
        else:
            self.db.audit("Human Review Created", campaign_id, "inbound_message", inbound_id, {"intent": intent})
        return {"status": "classified", **classification}

    def _route_channel(self, config: CampaignConfig, company_id: str | None) -> str | None:
        if not company_id:
            return config.production_routing.get("Other") or config.test_notification_channel_id
        row = self.db.fetchone("SELECT country,admin_level_1 FROM companies WHERE id=?", (company_id,))
        if not row:
            return config.production_routing.get("Other") or config.test_notification_channel_id
        return (config.production_routing.get(row["admin_level_1"]) or config.production_routing.get(row["country"]) or config.production_routing.get("Other") or config.test_notification_channel_id)

    def create_followups(self, campaign_id: str) -> int:
        config = self._config(campaign_id)
        rules = config.follow_up_rules
        if not rules.get("enabled"):
            return 0
        rows = self.db.fetchall("SELECT om.company_id,om.contact_id FROM outbound_messages om JOIN companies c ON c.id=om.company_id WHERE om.campaign_id=? AND om.status='sent' AND c.geography_status='IN_SCOPE'", (campaign_id,))
        created = 0
        for row in rows:
            exists = self.db.fetchone("SELECT id FROM followups WHERE campaign_id=? AND company_id=? AND status='pending'", (campaign_id, row["company_id"]))
            if exists:
                continue
            due = (datetime.now(UTC) + timedelta(days=int(rules.get("delay_days", 5)))).isoformat()
            self.db.execute("INSERT INTO followups(id,campaign_id,company_id,contact_id,step,due_at,status,body,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (f"fu-{uuid.uuid4().hex[:12]}", campaign_id, row["company_id"], row["contact_id"], 1, due, "pending", "Follow-up draft pending a fresh No-Go check.", utc_now()))
            self.db.audit("Follow-up Created", campaign_id, "company", row["company_id"], {"due_at": due})
            created += 1
        return created

    def run_followups(self, campaign_id: str) -> dict[str, Any]:
        config = self._config(campaign_id)
        pending = self.db.fetchall("SELECT f.*,c.company_name,ct.business_email FROM followups f LEFT JOIN companies c ON c.id=f.company_id LEFT JOIN contacts ct ON ct.id=f.contact_id WHERE f.campaign_id=? AND f.status='pending'", (campaign_id,))
        skipped = sent = 0
        for row in pending:
            blocked, reason = self.suppression.blocked(campaign_id, row["business_email"] or "", row["company_name"] or "", config.no_go_list_ids)
            if blocked:
                self.db.execute("UPDATE followups SET status='suppressed' WHERE id=?", (row["id"],)); skipped += 1; continue
            self.db.execute("UPDATE followups SET status='held_for_approval' WHERE id=?", (row["id"],)); skipped += 1
        return {"sent": sent, "held_or_suppressed": skipped, "note": "Follow-ups require a new approval/send run in Phase 1."}

    # ----- analytics and views -----
    def preview(self, campaign_id: str) -> list[dict[str, Any]]:
        # Include the immutable outbound message id so the UI can bind a Test
        # Send to exactly one selected draft.  The id is the source of truth;
        # callers must not reconstruct it from company/contact data.
        return [dict(x) for x in self.db.fetchall("SELECT id,company_id,contact_id,recipient_email,subject,body,tracking_url,status,missing_variables_json FROM outbound_messages WHERE campaign_id=? ORDER BY created_at", (campaign_id,))]

    def status(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        counts = {row["status"]: row["n"] for row in self.db.fetchall("SELECT status,COUNT(*) AS n FROM outbound_messages WHERE campaign_id=? GROUP BY status", (campaign_id,))}
        contacts = {row["current_state"]: row["n"] for row in self.db.fetchall("SELECT current_state,COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=? GROUP BY current_state", (campaign_id,))}
        return {"campaign": campaign, "outbound": counts, "contacts": contacts}

    def analytics(self, campaign_id: str) -> dict[str, Any]:
        """Return campaign analytics from immutable click-event attribution.

        Production and test clicks are intentionally separate: a test recipient
        can validate the redirect without inflating production engagement.
        """
        # Legacy local Demo workflow remains visible in the existing primary metrics,
        # while real TEST delivery is strictly excluded from it.
        sent = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status='sent' AND COALESCE(delivery_mode,'PRODUCTION')!='TEST'", (campaign_id,))["n"]
        replies = self.db.fetchone("SELECT COUNT(*) n FROM inbound_messages WHERE campaign_id=? AND COALESCE(delivery_mode,'PRODUCTION')!='TEST'", (campaign_id,))["n"]
        human = self.db.fetchone("SELECT COUNT(*) n FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=? AND mt.effective_reply=1 AND COALESCE(im.delivery_mode,'PRODUCTION')!='TEST'", (campaign_id,))["n"]
        interested = self.db.fetchone("SELECT COUNT(*) n FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id WHERE im.campaign_id=? AND rc.intent='INTERESTED' AND COALESCE(im.delivery_mode,'PRODUCTION')!='TEST'", (campaign_id,))["n"]
        test_replies = self.db.fetchone("SELECT COUNT(*) n FROM inbound_messages WHERE campaign_id=? AND delivery_mode='TEST'", (campaign_id,))["n"]
        test_interested = self.db.fetchone("SELECT COUNT(*) n FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id WHERE im.campaign_id=? AND im.delivery_mode='TEST' AND rc.intent='INTERESTED'", (campaign_id,))["n"]
        click_metrics = {row["event_type"]: dict(row) for row in self.db.fetchall(
            "SELECT event_type,COUNT(*) AS clicks,COUNT(DISTINCT tracking_token_id) AS unique_clickers,MIN(clicked_at) AS first_clicked_at,MAX(clicked_at) AS last_clicked_at "
            "FROM tracking_click_events WHERE campaign_id=? GROUP BY event_type", (campaign_id,)
        )}
        production = click_metrics.get("PRODUCTION_CLICK", {})
        test = click_metrics.get("TEST_CLICK", {})
        production_clicks = int(production.get("clicks", 0))
        production_unique = int(production.get("unique_clickers", 0))
        test_clicks = int(test.get("clicks", 0))
        test_unique = int(test.get("unique_clickers", 0))
        def rate(n: int, d: int) -> float: return round(n / d, 4) if d else 0.0
        breakdown = [dict(row) for row in self.db.fetchall(
            "SELECT country,admin_level_1,admin_level_2,city,customer_type,company_name,template_id,template_version,sender_account_id,"
            "test_or_production,COUNT(*) AS tracking_links,COALESCE(SUM(click_count),0) AS total_clicks,"
            "MIN(first_clicked_at) AS first_clicked_at,MAX(last_clicked_at) AS last_clicked_at "
            "FROM tracking_links WHERE campaign_id=? GROUP BY country,admin_level_1,admin_level_2,city,customer_type,company_name,template_id,template_version,sender_account_id,test_or_production "
            "ORDER BY test_or_production, country,admin_level_1,admin_level_2,city,company_name", (campaign_id,)
        )]
        auto = self.db.fetchone("SELECT COUNT(*) n FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=? AND mt.category IN ('auto_reply','out_of_office','system_message','unknown_system_message','automatic_reply_or_ooo')", (campaign_id,))["n"]
        bounces = self.db.fetchone("SELECT COUNT(*) n FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=? AND mt.category='bounce_or_delivery_failure'", (campaign_id,))["n"]
        review = self._count_intent(campaign_id, "HUMAN_REVIEW") + self._count_intent(campaign_id, "OTHER_HUMAN_REPLY")
        test_sent = self.db.fetchone("SELECT COUNT(*) n FROM audit_logs WHERE campaign_id=? AND event_type='Test Sent'", (campaign_id,))["n"]
        if not test_sent:
            test_sent = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status IN ('test_sent','sent')", (campaign_id,))["n"]
        return {
            "campaign_id": campaign_id, "sent": sent, "sent_tests": test_sent, "delivered": None,
            "replies": replies, "human_replies": human, "auto_replies": auto, "bounces": bounces,
            "interested_replies": interested, "do_not_contact": self._count_intent(campaign_id, "DO_NOT_CONTACT"),
            "redirected_contacts": self._count_intent(campaign_id, "REDIRECT_CONTACT"), "human_review": review,
            "invalid_or_bounced": self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND current_state=?", (campaign_id, CampaignState.BOUNCED))["n"],
            # Legacy alias retains existing callers, but is production-only.
            "website_clicks": production_clicks, "production_clicks": production_clicks,
            "production_unique_clickers": production_unique, "test_clicks": test_clicks,
            "test_unique_clickers": test_unique,
            "production_first_clicked_at": production.get("first_clicked_at"),
            "production_last_clicked_at": production.get("last_clicked_at"),
            "test_first_clicked_at": test.get("first_clicked_at"), "test_last_clicked_at": test.get("last_clicked_at"),
            "reply_rate": rate(replies, sent), "interested_rate": rate(interested, human),
            "click_rate": rate(production_unique, sent), "test_replies": int(test_replies),
            "test_interested": int(test_interested),
            "test_emails_sent": self.db.fetchone("SELECT COUNT(*) n FROM test_send_audits WHERE campaign_id=? AND status='sent'", (campaign_id,))["n"],
            "breakdown": breakdown,
        }

    def _count_intent(self, campaign_id: str, intent: str) -> int:
        return self.db.fetchone("SELECT COUNT(*) n FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id WHERE im.campaign_id=? AND rc.intent=?", (campaign_id, intent))["n"]


def demo_config(sender_account_id: str, test_channel_id: str, template: tuple[str, int] | None = None) -> CampaignConfig:
    return CampaignConfig(name="Demo California Golf Outreach", customer_type="Golf Course", icp_description="Commercial golf courses with official websites", include_conditions=["private"], exclude_conditions=["mini golf", "golf shop"], country="US", admin_level_1=["California"], research_fields=["Company Name", "Official Website", "Private / Public", "Number of Holes"], custom_research_fields=["Recent Renovation"], research_notes="Prioritize real commercial facilities.", target_recipient_role="General Manager", product_or_service="course maintenance support", value_proposition="We help commercial facilities reduce maintenance friction.", cta="Would you be open to a short conversation?", website_url="https://example.com/landing", sender_account_id=sender_account_id, email_test_mode="DEMO", test_email="qa@example.test", test_notification_channel_id=test_channel_id, follow_up_rules={"enabled": True, "delay_days": 5, "max_steps": 1}, sending_limits={"per_run": 10, "per_day": 10}, template_id=template[0] if template else None, template_version=template[1] if template else None)
