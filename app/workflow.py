from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import unicodedata
import uuid
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from typing import Any, Iterable

from .config import test_recipient_limit, test_send_daily_limit, tracking_gateway_api_key, tracking_gateway_url, trash_retention_days
from .db import Database, json_dumps, utc_now
from . import geography
from .geography_boundary import (GEOGRAPHY_UNVERIFIED, IN_SCOPE, OUTSIDE_GEOGRAPHY, annotate_lead, effective_geography_scopes, validate_lead_geography)
from .importer import load_research
from .models import CampaignConfig, InboundMessage, Lead
from .email_connector import (AccountEmailRouter, EmailConnectorError, ReplySyncStageError, is_user_supported_email_provider, resolve_reply_sync_readiness)
from .providers import FakeEmailProvider, FakeNotificationProvider, FakeReplyClassifier, FakeResearchProvider, FakeSearchProvider
from .production import ProductionPilot, ProductionSafetyError
from .tracking_gateway import TrackingGatewayClient
from .reply import VERSION, canonical_reply_category, gate_message
from .states import CampaignState, assert_transition
from .suppression import SuppressionService, normalize_domain, normalize_email
from .tracking import TrackingService
from .url_utils import normalize_website_url
from .research_fetch import ResearchFetchPolicy, ResearchWebFetcher
from .search_provider import WebSearchRequest


def _json_value(value: Any, default: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        return default
from .template_renderer import render_template, normalize_variable_name
from .template_binding import resolve_active_campaign_template, resolve_template_version
from .email_assets import create_asset, get_asset, list_assets
from .rich_email import blocks_from_template, normalize_blocks, plain_text_from_blocks, render_blocks, validate_blocks_assets
from .template_variables import (mapped_blocks, mappings_complete, reconcile_variable_mappings, render_mapped_template, stored_or_inferred_mappings)


class CampaignEngine:
    def __init__(self, db: Database, *, search=None, research=None, email=None, notifications=None, classifier=None, tracking=None, web_search=None, web_fetcher=None):
        self.db = db
        self.search = search or FakeSearchProvider()
        self.research = research or FakeResearchProvider()
        # Phase 7B-3 is deliberately parallel to the legacy AI contracts.
        # Search snippets never enter the lead projection; the web pipeline
        # requires an injected provider plus the bounded safe fetcher.
        self.web_search = web_search
        self.web_fetcher = web_fetcher
        self.email = email or FakeEmailProvider()
        self.notifications = notifications or FakeNotificationProvider()
        self.classifier = classifier or FakeReplyClassifier()
        self.tracking = tracking or TrackingService(db)
        self.suppression = SuppressionService(db)
        # Production Pilot remains disabled until the user explicitly enables
        # it from Settings. The client is intentionally not configured unless
        # a public HTTPS gateway and runtime API key are supplied.
        self.production = ProductionPilot(db, self.email, TrackingGatewayClient(tracking_gateway_url(), tracking_gateway_api_key()))
        # A local foreground sync must never run two mailbox scans at once.
        # The lock is intentionally process-local: it prevents accidental
        # double-clicks without adding a background queue or cross-user state.
        self._reply_sync_lock = threading.Lock()

    # ----- reversible lifecycle / Trash retention -----
    @staticmethod
    def _as_utc(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None

    @staticmethod
    def _retention_deadline(removed_at: str | None) -> str:
        base = CampaignEngine._as_utc(removed_at) or datetime.now(UTC)
        return (base + timedelta(days=trash_retention_days())).isoformat()

    @staticmethod
    def _is_expired(deadline: str | None, now: datetime) -> bool:
        parsed = CampaignEngine._as_utc(deadline)
        return bool(parsed and parsed <= now)

    def _record_purge_tombstone(self, entity_type: str, entity_id: str, *, campaign_id: str | None = None, protected_history: bool = False, details: dict[str, Any] | None = None) -> None:
        self.db.execute("""INSERT INTO lifecycle_purge_tombstones(entity_type,entity_id,campaign_id,event_type,protected_history,purged_at,details_json)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(entity_type,entity_id,event_type) DO UPDATE SET
            protected_history=excluded.protected_history,purged_at=excluded.purged_at,details_json=excluded.details_json""",
            (entity_type, entity_id, campaign_id, "PERMANENT_PURGE", int(protected_history), utc_now(), json_dumps(details or {})))

    def _company_has_protected_history(self, campaign_id: str, company_id: str) -> bool:
        checks = (
            ("production_send_audits", "campaign_id=? AND company_id=?"),
            ("production_queue", "campaign_id=? AND company_id=?"),
            ("outbound_messages", "campaign_id=? AND company_id=?"),
            ("inbound_messages", "campaign_id=? AND company_id=?"),
            ("tracking_links", "campaign_id=? AND company_id=?"),
            ("tracking_click_events", "campaign_id=? AND company_id=?"),
            ("followups", "campaign_id=? AND company_id=?"),
        )
        return any(self.db.fetchone(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1", (campaign_id, company_id)) for table, where in checks)

    def _resource_has_protected_history(self, table: str, resource_id: str) -> bool:
        if table == "email_accounts":
            return bool(self.db.fetchone("SELECT 1 FROM test_send_audits WHERE sender_account_id=? LIMIT 1", (resource_id,)) or self.db.fetchone("SELECT 1 FROM production_send_audits WHERE sender_account_id=? LIMIT 1", (resource_id,)))
        if table == "test_recipients":
            return bool(self.db.fetchone("SELECT 1 FROM test_send_audits WHERE test_recipient_id=? LIMIT 1", (resource_id,)))
        if table == "websites":
            return bool(self.db.fetchone("SELECT 1 FROM tracking_links WHERE website_resource_id=? LIMIT 1", (resource_id,)))
        if table == "email_assets":
            # Email Assets are referenced from immutable Draft snapshots, not
            # through a relational foreign key. Parse snapshots so formatting
            # changes cannot break retention protection and an ID cannot match
            # an unrelated JSON fragment.
            for item in self.db.fetchall(
                "SELECT asset_snapshot_json FROM outbound_messages WHERE asset_snapshot_json IS NOT NULL"
            ):
                try:
                    snapshots = json.loads(item["asset_snapshot_json"] or "[]")
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if any(isinstance(snapshot, dict) and str(snapshot.get("asset_id") or "") == resource_id for snapshot in snapshots):
                    return True
            return False
        if table == "campaigns":
            checks = ("production_send_audits", "outbound_messages", "inbound_messages", "tracking_links", "tracking_click_events")
            return any(self.db.fetchone(f"SELECT 1 FROM {name} WHERE campaign_id=? LIMIT 1", (resource_id,)) for name in checks)
        return False

    def _purge_expired_resource(self, table: str, row: Any, now_text: str) -> bool:
        resource_id = str(row["id"])
        protected = self._resource_has_protected_history(table, resource_id)
        if protected:
            # Campaign and referenced resources retain only a minimal durable
            # reference: audits/history can still resolve their foreign key, but
            # deleted payload can no longer be restored or shown in Trash.
            if table == "email_assets":
                # Asset bytes never live in SQLite.  A protected history row
                # therefore becomes a metadata-only tombstone: historic Draft
                # records remain intact, but a purged image cannot be restored,
                # previewed, or embedded in a new TEST message.
                asset = get_asset(self.db, resource_id, include_deleted=True)
                if asset and asset["path"].is_file():
                    asset["path"].unlink(missing_ok=True)
                self.db.execute("UPDATE email_assets SET display_name='[Purged Email Asset]',original_filename='[purged]',storage_path='',active=0,restorable=0,purged_at=?,updated_at=? WHERE id=?", (now_text, now_text, resource_id))
            elif table == "campaigns":
                self.db.execute("UPDATE campaigns SET name=?,config_json='{}',restorable=0,purged_at=?,updated_at=? WHERE id=?", ("[Purged Campaign]", now_text, now_text, resource_id))
            elif table == "email_accounts":
                self.db.execute("UPDATE email_accounts SET name='[Purged Account]',email_address=?,credential_reference=NULL,connection_config_json='{}',connection_status_json='{}',restorable=0,purged_at=?,updated_at=? WHERE id=?", (f"purged-{resource_id}@invalid.local", now_text, now_text, resource_id))
            elif table == "test_recipients":
                self.db.execute("UPDATE test_recipients SET display_name='[Purged Test Recipient]',email_address=?,verification_token_hash=NULL,restorable=0,purged_at=?,updated_at=? WHERE id=?", (f"purged-{resource_id}@invalid.local", now_text, now_text, resource_id))
            elif table == "websites":
                self.db.execute("UPDATE websites SET name='[Purged Website]',default_url='https://invalid.local/',country_urls_json='{}',restorable=0,purged_at=?,updated_at=? WHERE id=?", (now_text, now_text, resource_id))
            else:
                self.db.execute(f"UPDATE {table} SET restorable=0,purged_at=?,updated_at=? WHERE id=?", (now_text, now_text, resource_id))
            self._record_purge_tombstone(table, resource_id, campaign_id=resource_id if table == "campaigns" else None, protected_history=True)
            return True
        if table == "email_assets":
            # Unreferenced expired assets can be removed completely, including
            # their local bytes.  Only the lifecycle tombstone remains.
            asset = get_asset(self.db, resource_id, include_deleted=True)
            if asset and asset["path"].is_file():
                asset["path"].unlink(missing_ok=True)
        if table == "campaigns":
            # A campaign with no durable send/reply/tracking history is ordinary
            # user-managed data. Delete its recoverable children in foreign-key
            # order so a 30-day expiry actually releases the workspace instead
            # of leaving an inert Campaign row forever.
            orphaned_company_ids = [str(item["company_id"]) for item in self.db.fetchall(
                "SELECT company_id FROM campaign_contacts WHERE campaign_id=?", (resource_id,)
            ) if not self.db.fetchone(
                "SELECT 1 FROM campaign_contacts WHERE company_id=? AND campaign_id<>? LIMIT 1",
                (item["company_id"], resource_id),
            )]
            self.db.execute("DELETE FROM research_sources WHERE research_result_id IN (SELECT id FROM research_results WHERE campaign_id=?)", (resource_id,))
            self.db.execute("DELETE FROM research_results WHERE campaign_id=?", (resource_id,))
            self.db.execute("DELETE FROM research_observations WHERE campaign_id=?", (resource_id,))
            self.db.execute("DELETE FROM research_job_companies WHERE campaign_id=?", (resource_id,))
            self.db.execute("DELETE FROM company_research_sources WHERE campaign_id=?", (resource_id,))
            self.db.execute("DELETE FROM research_jobs WHERE campaign_id=?", (resource_id,))
            self.db.execute("DELETE FROM lead_discovery_sources WHERE run_id IN (SELECT id FROM lead_discovery_runs WHERE campaign_id=?)", (resource_id,))
            self.db.execute("DELETE FROM lead_discovery_runs WHERE campaign_id=?", (resource_id,))
            self.db.execute("DELETE FROM campaign_contacts WHERE campaign_id=?", (resource_id,))
            if orphaned_company_ids:
                placeholders = ",".join("?" for _ in orphaned_company_ids)
                self.db.execute(f"DELETE FROM contacts WHERE company_id IN ({placeholders})", tuple(orphaned_company_ids))
                self.db.execute(f"DELETE FROM companies WHERE id IN ({placeholders})", tuple(orphaned_company_ids))
            self.db.execute("DELETE FROM campaign_config_snapshots WHERE campaign_id=?", (resource_id,))
            self.db.execute("DELETE FROM geographies WHERE campaign_id=?", (resource_id,))
        if table == "templates":
            self.db.execute("DELETE FROM template_versions WHERE template_id=?", (resource_id,))
        if table == "no_go_lists":
            self.db.execute("DELETE FROM no_go_entries WHERE list_id=?", (resource_id,))
        self.db.execute(f"DELETE FROM {table} WHERE id=?", (resource_id,))
        self._record_purge_tombstone(table, resource_id)
        return False

    def purge_expired_user_data(self, *, now: datetime | None = None) -> dict[str, int]:
        """Permanently purge expired recoverable data without touching safety history.

        The operation is transactionally idempotent.  It only runs against rows
        already in Trash, and protected production/reply/tracking references are
        converted to a minimal non-restorable tombstone instead of being deleted.
        """
        current = now or datetime.now(UTC)
        now_text = current.isoformat()
        result = {"resources": 0, "companies": 0, "imports": 0, "tombstones": 0}
        resource_tables = ("templates", "websites", "email_accounts", "test_recipients", "notification_channels", "no_go_lists", "email_assets", "campaigns")
        with self.db.transaction():
            for table in resource_tables:
                rows = self.db.fetchall(f"SELECT * FROM {table} WHERE deleted_at IS NOT NULL AND COALESCE(restorable,1)=1")
                for row in rows:
                    deadline = row["purge_at"] or self._retention_deadline(row["deleted_at"])
                    if not row["purge_at"]:
                        self.db.execute(f"UPDATE {table} SET purge_at=? WHERE id=?", (deadline, row["id"]))
                    if self._is_expired(deadline, current):
                        protected = self._purge_expired_resource(table, row, now_text)
                        result["resources"] += 1
                        result["tombstones"] += int(protected)

            contacts = self.db.fetchall("SELECT * FROM campaign_contacts WHERE removed_at IS NOT NULL AND purged_at IS NULL")
            for row in contacts:
                deadline = row["purge_at"] or self._retention_deadline(row["removed_at"])
                if not row["purge_at"]:
                    self.db.execute("UPDATE campaign_contacts SET purge_at=? WHERE campaign_id=? AND company_id=?", (deadline, row["campaign_id"], row["company_id"]))
                if not self._is_expired(deadline, current):
                    continue
                campaign_id, company_id = str(row["campaign_id"]), str(row["company_id"])
                protected = self._company_has_protected_history(campaign_id, company_id)
                other_membership = self.db.fetchone("SELECT 1 FROM campaign_contacts WHERE company_id=? AND campaign_id<>? LIMIT 1", (company_id, campaign_id))
                if other_membership:
                    self.db.execute("UPDATE campaign_contacts SET purged_at=?,purge_at=?,removed_reason='PERMANENTLY_PURGED',removed_source='PURGE' WHERE campaign_id=? AND company_id=?", (now_text, deadline, campaign_id, company_id))
                    self._record_purge_tombstone("campaign_company", f"{campaign_id}:{company_id}", campaign_id=campaign_id, protected_history=False, details={"retained_by_other_campaign": True})
                    result["tombstones"] += 1
                elif protected:
                    # Historic production/reply/tracking records keep opaque
                    # company/contact IDs, so retain a deliberately minimal
                    # company and membership tombstone rather than a complete
                    # user-editable lead profile.
                    self.db.execute("DELETE FROM research_sources WHERE research_result_id IN (SELECT id FROM research_results WHERE campaign_id=? AND company_id=?)", (campaign_id, company_id))
                    self.db.execute("DELETE FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM research_observations WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM research_job_companies WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM company_research_sources WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("UPDATE campaign_contacts SET contact_id=NULL,purged_at=?,purge_at=?,removed_reason='PERMANENTLY_PURGED',removed_source='PURGE' WHERE campaign_id=? AND company_id=?", (now_text, deadline, campaign_id, company_id))
                    self.db.execute("DELETE FROM contacts WHERE company_id=?", (company_id,))
                    self.db.execute("UPDATE companies SET external_id=NULL,company_name=?,website=NULL,country=NULL,admin_level_1=NULL,admin_level_2=NULL,city=NULL,customer_type=NULL,description=NULL,custom_fields_json='{}',source_urls_json='[]',country_code=NULL,admin_level_1_code=NULL,admin_level_2_code=NULL,city_code=NULL,geography_entity_id=NULL,geography_status='GEOGRAPHY_UNVERIFIED',geography_validation_reason='PERMANENTLY_PURGED',geography_failed_level=NULL,geography_matched_scope_json='[]',normalized_geography_json='{}' WHERE id=?", (f"[Purged Company {company_id[:8]}]", company_id))
                    self._record_purge_tombstone("campaign_company", f"{campaign_id}:{company_id}", campaign_id=campaign_id, protected_history=True)
                    result["tombstones"] += 1
                else:
                    # No protected history references this company.  Remove only
                    # ordinary editable/provenance records in foreign-key order.
                    self.db.execute("DELETE FROM research_sources WHERE research_result_id IN (SELECT id FROM research_results WHERE campaign_id=? AND company_id=?)", (campaign_id, company_id))
                    self.db.execute("DELETE FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM research_observations WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM research_job_companies WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM company_research_sources WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
                    self.db.execute("DELETE FROM contacts WHERE company_id=?", (company_id,))
                    self.db.execute("DELETE FROM companies WHERE id=?", (company_id,))
                    self._record_purge_tombstone("campaign_company", f"{campaign_id}:{company_id}", campaign_id=campaign_id)
                result["companies"] += 1

            jobs = self.db.fetchall("SELECT * FROM research_jobs WHERE retracted_at IS NOT NULL AND purged_at IS NULL")
            for job in jobs:
                deadline = job["purge_at"] or self._retention_deadline(job["retracted_at"])
                if not job["purge_at"]:
                    self.db.execute("UPDATE research_jobs SET purge_at=? WHERE id=?", (deadline, job["id"]))
                if not self._is_expired(deadline, current):
                    continue
                job_id, campaign_id = str(job["id"]), str(job["campaign_id"])
                links = self.db.fetchall("SELECT company_id FROM research_job_companies WHERE job_id=?", (job_id,))
                protected = any(self._company_has_protected_history(campaign_id, str(link["company_id"])) for link in links)
                self.db.execute("DELETE FROM research_observations WHERE job_id=?", (job_id,))
                self.db.execute("DELETE FROM research_job_companies WHERE job_id=?", (job_id,))
                if protected:
                    self.db.execute("UPDATE research_jobs SET details_json='{}',error=NULL,purged_at=?,purge_at=?,retracted_reason='PERMANENTLY_PURGED' WHERE id=?", (now_text, deadline, job_id))
                    self._record_purge_tombstone("research_job", job_id, campaign_id=campaign_id, protected_history=True)
                    result["tombstones"] += 1
                else:
                    self.db.execute("DELETE FROM research_jobs WHERE id=?", (job_id,))
                    self._record_purge_tombstone("research_job", job_id, campaign_id=campaign_id)
                result["imports"] += 1
            self.db.execute("INSERT INTO app_settings(key,value_json,updated_at) VALUES('trash_cleanup_last_run',?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at", (json_dumps({"ran_at": now_text}), now_text))
        return result

    def maybe_purge_expired_user_data(self, *, force: bool = False, now: datetime | None = None) -> dict[str, int]:
        current = now or datetime.now(UTC)
        row = self.db.fetchone("SELECT value_json FROM app_settings WHERE key='trash_cleanup_last_run'")
        last_value = json.loads(row["value_json"] or "{}") if row else {}
        last = self._as_utc(last_value.get("ran_at") if isinstance(last_value, dict) else None)
        if not force and last and current - last < timedelta(hours=24):
            return {"resources": 0, "companies": 0, "imports": 0, "tombstones": 0}
        return self.purge_expired_user_data(now=current)

    # ----- Local Production Pilot -----
    def production_pilot_enabled(self) -> bool:
        return self.production.enabled()

    def set_production_pilot(self, enabled: bool, *, acknowledged: bool = False) -> bool:
        return self.production.set_enabled(enabled, acknowledged=acknowledged)

    def production_readiness(self, campaign_id: str) -> dict[str, Any]:
        return self.production.readiness(campaign_id)

    def mark_contact_email_verified(self, contact_id: str, *, source: str = "public business website") -> None:
        self.production.mark_contact_email_verified(contact_id, source=source)

    def build_production_queue(self, campaign_id: str, *, selected_draft_ids: list[str] | None = None) -> list[dict[str, Any]]:
        return self.production.build_queue(campaign_id, selected_draft_ids=selected_draft_ids)

    def production_recipients(self, campaign_id: str) -> list[dict[str, Any]]:
        return self.production.recipients(campaign_id)

    def production_progress(self, campaign_id: str) -> dict[str, int]:
        return self.production.progress(campaign_id)

    def select_production_recipient(self, queue_id: str, selected: bool) -> None:
        self.production.select_recipient(queue_id, selected)

    def approve_production(self, campaign_id: str, *, acknowledged: bool = False) -> dict[str, Any]:
        return self.production.approve(campaign_id, acknowledged=acknowledged)

    def pause_production(self, campaign_id: str, paused: bool = True) -> None:
        self.production.pause(campaign_id, paused)

    def send_production(self, campaign_id: str, *, confirmation: str, queue_ids: list[str] | None = None) -> dict[str, Any]:
        return self.production.send(campaign_id, confirmation=confirmation, queue_ids=queue_ids)

    def sync_tracking_gateway(self) -> dict[str, Any]:
        return self.production.sync_clicks()

    # ----- resource library -----
    def add_email_account(self, name: str, provider: str, email_address: str, credential_reference: str = "", *, capabilities: dict[str, Any] | None = None, connection_config: dict[str, Any] | None = None, connection_status: dict[str, Any] | None = None) -> str:
        """Save a sender resource without ever persisting credential material."""
        account_id = f"email-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        self.db.execute("INSERT INTO email_accounts(id,name,provider,email_address,credential_reference,capabilities_json,connection_config_json,connection_status_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (account_id, name, provider, email_address.strip().lower(), credential_reference, json_dumps(capabilities or {}), json_dumps(connection_config or {}), json_dumps(connection_status or {}), now, now))
        self.db.audit("Email Account Added", None, "email_account", account_id, {"name": name, "provider": provider, "email_address": email_address.strip().lower(), "credential_reference": bool(credential_reference)})
        return account_id

    def list_email_accounts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM email_accounts WHERE deleted_at IS NULL ORDER BY active DESC, created_at DESC")]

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
        changed = any((
            values["name"] != account["name"],
            int(values["active"]) != int(account["active"]),
            values["connection_config_json"] != (account.get("connection_config_json") or "{}"),
            values["capabilities_json"] != (account.get("capabilities_json") or "{}"),
        ))
        self.db.execute("UPDATE email_accounts SET name=?,active=?,connection_config_json=?,capabilities_json=?,connection_status_json=?,updated_at=? WHERE id=?", (values["name"], values["active"], values["connection_config_json"], values["capabilities_json"], values["connection_status_json"], utc_now(), account_id))
        if changed:
            self._invalidate_resource_campaigns("sender_account_id", account_id, "sender_account_updated")

    def delete_email_account(self, account_id: str) -> None:
        """Soft-delete a sender resource while preserving every sent-message audit."""
        account = self.email_account(account_id)
        now = utc_now()
        self.db.execute("UPDATE email_accounts SET active=0,deleted_at=?,deleted_reason=?,deleted_source='USER',restorable=1,purge_at=?,purged_at=NULL,updated_at=? WHERE id=?", (now, "Deleted by user", self._retention_deadline(now), now, account_id))
        self._invalidate_resource_campaigns("sender_account_id", account_id, "sender_account_deleted")
        self.db.audit("Email Account Deleted", None, "email_account", account_id, {"credential_reference_present": bool(account.get("credential_reference")), "history_preserved": True})

    def restore_email_account(self, account_id: str) -> None:
        self._restore_resource("email_accounts", account_id, entity_type="email_account")
        self._invalidate_resource_campaigns("sender_account_id", account_id, "sender_account_restored")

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
        where = "WHERE deleted_at IS NULL" if include_disabled else "WHERE active=1 AND deleted_at IS NULL"
        return [dict(row) for row in self.db.fetchall(f"SELECT * FROM test_recipients {where} ORDER BY active DESC, created_at DESC")]

    def test_recipient(self, recipient_id: str, *, verified: bool = False) -> dict[str, Any]:
        # A soft-deleted Test Recipient must never be projected as available,
        # including through an old Campaign binding or a manually crafted POST.
        sql = "SELECT * FROM test_recipients WHERE id=? AND deleted_at IS NULL AND purged_at IS NULL" + (" AND active=1 AND verification_status='VERIFIED'" if verified else "")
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
        if not bool(sender.get("active")) or not is_user_supported_email_provider(sender.get("provider")):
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
        changed = int(active) != int(recipient["active"])
        self.db.execute("UPDATE test_recipients SET active=?,disabled_at=?,updated_at=? WHERE id=?", (int(active), None if active else now, now, recipient_id))
        if changed:
            self._invalidate_resource_campaigns("test_recipient_id", recipient_id, "test_recipient_updated")
        self.db.audit("Test Recipient " + ("Enabled" if active else "Disabled"), None, "test_recipient", recipient_id, {})

    def delete_test_recipient(self, recipient_id: str) -> None:
        # Test send audit remains immutable. Clear live verification material so
        # a deleted recipient cannot be used until it is explicitly restored.
        self.test_recipient(recipient_id)
        now = utc_now()
        self.db.execute("UPDATE test_recipients SET active=0,deleted_at=?,deleted_reason=?,deleted_source='USER',restorable=1,purge_at=?,purged_at=NULL,verification_token_hash=NULL,verification_expires_at=NULL,updated_at=? WHERE id=?", (now, "Deleted by user", self._retention_deadline(now), now, recipient_id))
        self._invalidate_resource_campaigns("test_recipient_id", recipient_id, "test_recipient_deleted")
        self.db.audit("Test Recipient Deleted", None, "test_recipient", recipient_id, {"history_preserved": True})

    def restore_test_recipient(self, recipient_id: str) -> None:
        self._restore_resource("test_recipients", recipient_id, entity_type="test_recipient")
        self._invalidate_resource_campaigns("test_recipient_id", recipient_id, "test_recipient_restored")


    def list_templates(self, *, usable_only: bool = False, include_deleted: bool = False, include_archived: bool = True, search: str = "") -> list[dict[str, Any]]:
        where = "WHERE t.purged_at IS NULL" if include_deleted else "WHERE t.deleted_at IS NULL AND t.purged_at IS NULL"
        params: list[Any] = []
        if not include_archived:
            where += " AND COALESCE(t.archived_at, '') = '' AND t.active=1"
        if str(search or "").strip():
            where += " AND (lower(t.name) LIKE ? OR lower(COALESCE(t.description,'')) LIKE ? OR lower(COALESCE(t.customer_type,'')) LIKE ?)"
            needle = "%" + str(search).strip().casefold() + "%"
            params.extend([needle, needle, needle])
        rows = [dict(row) for row in self.db.fetchall(f"SELECT t.*,tv.version,tv.subject_template,tv.body_template,tv.rich_content_json,tv.variable_mappings_json FROM templates t JOIN template_versions tv ON tv.template_id=t.id {where} AND tv.version=(SELECT MAX(version) FROM template_versions WHERE template_id=t.id) ORDER BY t.active DESC,t.updated_at DESC", params)]
        for row in rows:
            mappings = stored_or_inferred_mappings(row.get("subject_template"), blocks_from_template(row), row.get("variable_mappings_json"))
            row["variable_mappings"] = mappings
            row["variable_mapping_status"] = "ready" if mappings_complete(mappings) else "needs_mapping"
        if usable_only:
            rows = [row for row in rows if resolve_template_version(self.db, row["id"], row["version"])]
        return rows

    def resolve_active_campaign_template(self, campaign_id: str) -> dict[str, Any] | None:
        return resolve_active_campaign_template(self.db, campaign_id)

    def assign_campaign_template(self, campaign_id: str, template_id: str, template_version: int | str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            raise ValueError("archived or purged Campaign cannot assign a template")
        template = resolve_template_version(self.db, template_id, template_version)
        if not template:
            raise ValueError("template assignment requires an active, non-deleted, usable template version")
        config = CampaignConfig.from_dict(campaign["config"])
        previous = (config.template_id, config.template_version)
        next_assignment = (template["template_id"], template["template_version"])
        if previous == next_assignment:
            return {"campaign_id": campaign_id, "changed": False, **template}
        config.template_id, config.template_version = next_assignment
        config_json = json_dumps(config.to_dict())
        now = utc_now()
        self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (config_json, now, campaign_id))
        self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign_id, config_json, now))
        self._invalidate_production_approval(campaign_id, "campaign_template_assignment_changed")
        self.db.audit("Campaign Template Assigned", campaign_id, "campaign", campaign_id, {"previous_template_id": previous[0], "previous_template_version": previous[1], "template_id": next_assignment[0], "template_version": next_assignment[1]})
        return {"campaign_id": campaign_id, "changed": True, **template}

    def assign_campaign_sender(self, campaign_id: str, sender_account_id: str | None) -> dict[str, Any] | None:
        """Bind an explicit, send-ready sender to a Campaign.

        Sender selection is Campaign-scoped.  We deliberately do not infer a
        sender from the account list: a missing or ineligible selection remains
        a visible setup problem instead of silently choosing the first account.
        """
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            raise ValueError("archived or purged Campaign cannot change its Sender Account")
        account = None
        if sender_account_id:
            account = self.email_account(str(sender_account_id).strip())
            if not bool(account.get("active")):
                raise ValueError("Choose an active Sender Account.")
            provider = str(account.get("provider") or "").lower()
            if provider != "fake" and not is_user_supported_email_provider(provider):
                raise ValueError("Unsupported email provider in this version. Only Gmail / Google Workspace is currently supported.")
            if provider != "fake":
                try:
                    status = json.loads(account.get("connection_status_json") or "{}")
                except (TypeError, json.JSONDecodeError):
                    status = {}
                if not status.get("send", {}).get("ok"):
                    raise ValueError("Choose a Sender Account with Sending ready.")
                if not str(account.get("credential_reference") or "").strip():
                    raise ValueError("The selected Sender Account has no secure credential. Reconnect it in Settings.")
        config = CampaignConfig.from_dict(campaign["config"])
        previous = config.sender_account_id
        next_id = str(account["id"]) if account else None
        if previous == next_id:
            return account
        config.sender_account_id = next_id
        # Changing sender invalidates the mode projection used by the wizard,
        # but keeps the existing Test Recipient and draft content untouched.
        if account and str(account.get("provider") or "").lower() == "fake":
            config.email_test_mode = "DEMO"
        elif account:
            config.email_test_mode = "TEST"
            config.test_email = ""
        config_json = json_dumps(config.to_dict())
        now = utc_now()
        self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (config_json, now, campaign_id))
        self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign_id, config_json, now))
        self._invalidate_production_approval(campaign_id, "campaign_sender_assignment_changed")
        self.db.audit("Campaign Sender Assigned", campaign_id, "campaign", campaign_id, {"previous_sender_account_id": previous, "sender_account_id": next_id})
        return account

    def assign_campaign_test_recipient(self, campaign_id: str, recipient_id: str | None) -> dict[str, Any] | None:
        """Bind one explicit, verified Test Recipient to a Campaign.

        The binding is Campaign-scoped and intentionally never derives a
        recipient from the global library.  A TEST request later resolves its
        destination solely from this persisted resource after revalidation.
        """
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            raise ValueError("archived or purged Campaign cannot change its Test Recipient")
        recipient = None
        if recipient_id:
            recipient = self.test_recipient(str(recipient_id).strip(), verified=True)
        config = CampaignConfig.from_dict(campaign["config"])
        previous = config.test_recipient_id
        next_id = str(recipient["id"]) if recipient else None
        if previous == next_id:
            return recipient
        config.test_recipient_id = next_id
        config_json = json_dumps(config.to_dict())
        now = utc_now()
        self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (config_json, now, campaign_id))
        self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign_id, config_json, now))
        self._invalidate_production_approval(campaign_id, "campaign_test_recipient_assignment_changed")
        self.db.audit("Campaign Test Recipient Assigned", campaign_id, "campaign", campaign_id, {"previous_test_recipient_id": previous, "test_recipient_id": next_id})
        return recipient

    def assign_campaign_destination_website(self, campaign_id: str, website_id: str | None) -> dict[str, Any] | None:
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            raise ValueError("archived or purged Campaign cannot change its Destination Website")
        website = None
        if website_id:
            website = self.db.fetchone("SELECT * FROM websites WHERE id=? AND active=1 AND deleted_at IS NULL AND purged_at IS NULL", (website_id,))
            if not website:
                raise ValueError("choose an active Destination Website")
        config = CampaignConfig.from_dict(campaign["config"])
        previous = config.destination_website_id
        next_id = str(website["id"]) if website else None
        if previous == next_id:
            return dict(website) if website else None
        config.destination_website_id = next_id
        config_json = json_dumps(config.to_dict())
        now = utc_now()
        self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (config_json, now, campaign_id))
        self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign_id, config_json, now))
        self._invalidate_production_approval(campaign_id, "campaign_destination_website_changed")
        self.db.audit("Campaign Destination Website Assigned", campaign_id, "campaign", campaign_id, {"previous_website_id": previous, "website_id": next_id})
        return dict(website) if website else None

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
        return [dict(row) for row in self.db.fetchall("SELECT * FROM websites WHERE deleted_at IS NULL ORDER BY active DESC, name")]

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
        return [dict(row) for row in self.db.fetchall("SELECT * FROM notification_channels WHERE deleted_at IS NULL ORDER BY active DESC, created_at DESC")]

    def update_notification_channel(self, channel_id: str, *, active: bool | None = None) -> None:
        row = self.db.fetchone("SELECT id,active FROM notification_channels WHERE id=?", (channel_id,))
        if not row:
            raise KeyError(channel_id)
        self.db.execute("UPDATE notification_channels SET active=?,updated_at=? WHERE id=?", (int(active) if active is not None else row["active"], utc_now(), channel_id))

    def delete_notification_channel(self, channel_id: str) -> None:
        """Soft-delete a user-managed test-notification resource only.

        This changes no Sales Group or Feishu routing: it merely removes the
        local configuration from future selection while keeping audit history.
        """
        self._soft_delete_resource("notification_channels", channel_id, entity_type="notification_channel")

    def restore_notification_channel(self, channel_id: str) -> None:
        self._restore_resource("notification_channels", channel_id, entity_type="notification_channel")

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
        self._invalidate_resource_campaigns("destination_website_id", website_id, "website_updated")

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
        """Remove a Website Resource from future use without breaking history."""
        self._soft_delete_resource("websites", website_id, entity_type="website")
        self._invalidate_resource_campaigns("destination_website_id", website_id, "website_deleted")


    def list_no_go_lists(self) -> list[dict[str, Any]]:
        rows = self.db.fetchall("SELECT l.*, COUNT(e.id) AS entry_count FROM no_go_lists l LEFT JOIN no_go_entries e ON e.list_id=l.id AND e.active=1 WHERE l.deleted_at IS NULL GROUP BY l.id ORDER BY l.active DESC,l.created_at DESC")
        return [dict(row) for row in rows]

    def list_no_go_entries(self, list_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM no_go_entries WHERE list_id=? AND active=1 ORDER BY id DESC", (list_id,))]

    def update_no_go_list(self, list_id: str, *, active: bool | None = None) -> None:
        row = self.db.fetchone("SELECT id,active FROM no_go_lists WHERE id=?", (list_id,))
        if not row:
            raise KeyError(list_id)
        next_active = int(active) if active is not None else int(row["active"])
        self.db.execute("UPDATE no_go_lists SET active=?,updated_at=? WHERE id=?", (next_active, utc_now(), list_id))
        if next_active != int(row["active"]):
            self._invalidate_resource_campaigns("no_go_list_ids", list_id, "no_go_list_updated")

    def deactivate_template(self, template_id: str) -> None:
        row = self.db.fetchone("SELECT id FROM templates WHERE id=?", (template_id,))
        if not row:
            raise KeyError(template_id)
        self.db.execute("UPDATE templates SET active=0,updated_at=? WHERE id=?", (utc_now(), template_id))
        self._invalidate_resource_campaigns("template_id", template_id, "template_deactivated")

    def archive_template(self, template_id: str) -> None:
        row = self.db.fetchone("SELECT id FROM templates WHERE id=? AND deleted_at IS NULL", (template_id,))
        if not row:
            raise KeyError(template_id)
        now = utc_now()
        self.db.execute("UPDATE templates SET active=0,archived_at=?,updated_at=? WHERE id=?", (now, now, template_id))
        self._invalidate_resource_campaigns("template_id", template_id, "template_archived")
        self.db.audit("Template Archived", None, "template", template_id, {"history_preserved": True})

    def restore_archived_template(self, template_id: str) -> None:
        row = self.db.fetchone("SELECT id,deleted_at,purged_at FROM templates WHERE id=?", (template_id,))
        if not row or row["deleted_at"] or row["purged_at"]:
            raise KeyError(template_id)
        self.db.execute("UPDATE templates SET active=1,archived_at=NULL,updated_at=? WHERE id=?", (utc_now(), template_id))
        self.db.audit("Template Restored", None, "template", template_id, {})

    def add_template(self, name: str, subject_template: str, body_template: str, mode: str = "user_template", rich_content: Any | None = None, *, customer_type: str = "", language: str = "", description: str = "", variable_mappings: Any = None) -> tuple[str, int]:
        if not str(name or "").strip():
            raise ValueError("template name is required")
        blocks = normalize_blocks(rich_content) if rich_content not in (None, "", []) else []
        if blocks:
            validate_blocks_assets(self.db, blocks)
        canonical_body = plain_text_from_blocks(blocks) if blocks else str(body_template or "")
        mapping_blocks = blocks or [{"type": "text", "content": canonical_body}]
        mappings = reconcile_variable_mappings(subject_template, mapping_blocks, submitted_mappings=variable_mappings)
        template_id = f"tpl-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        self.db.execute("INSERT INTO templates(id,name,mode,body,active,customer_type,language,description,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (template_id, str(name).strip(), mode, canonical_body, 1, str(customer_type or "").strip(), str(language or "").strip(), str(description or "").strip(), now, now))
        self.db.execute("INSERT INTO template_versions(id,template_id,version,subject_template,body_template,rich_content_json,variable_mappings_json,created_at) VALUES(?,?,?,?,?,?,?,?)", (f"{template_id}-v1", template_id, 1, subject_template.strip(), canonical_body, json_dumps(blocks) if blocks else None, json_dumps(mappings), now))
        return template_id, 1

    def update_template_metadata(self, template_id: str, *, name: str, customer_type: str = "", language: str = "", description: str = "") -> None:
        if not str(name or "").strip():
            raise ValueError("template name is required")
        row = self.db.fetchone("SELECT id,deleted_at,purged_at FROM templates WHERE id=?", (template_id,))
        if not row or row["deleted_at"] or row["purged_at"]:
            raise KeyError(template_id)
        self.db.execute("UPDATE templates SET name=?,customer_type=?,language=?,description=?,updated_at=? WHERE id=?", (str(name).strip(), str(customer_type or "").strip(), str(language or "").strip(), str(description or "").strip(), utc_now(), template_id))

    def create_template_version(self, template_id: str, subject_template: str, body_template: str, rich_content: Any | None = None, *, variable_mappings: Any = None) -> tuple[str, int]:
        template = self.db.fetchone("SELECT id,name,active,deleted_at,purged_at FROM templates WHERE id=?", (template_id,))
        if not template or not template["active"] or template["deleted_at"] or template["purged_at"]:
            raise ValueError("template is not active")
        blocks = normalize_blocks(rich_content) if rich_content not in (None, "", []) else []
        if blocks:
            validate_blocks_assets(self.db, blocks)
        current = self.db.fetchone("SELECT COALESCE(MAX(version),0) AS version FROM template_versions WHERE template_id=?", (template_id,))
        version = int(current["version"] or 0) + 1
        previous = self.db.fetchone("SELECT variable_mappings_json FROM template_versions WHERE template_id=? AND version=?", (template_id, version - 1))
        body = plain_text_from_blocks(blocks) if blocks else str(body_template or "")
        mapping_blocks = blocks or [{"type": "text", "content": body}]
        mappings = reconcile_variable_mappings(subject_template, mapping_blocks, submitted_mappings=variable_mappings, existing_mappings=previous["variable_mappings_json"] if previous else None)
        now = utc_now()
        self.db.execute("INSERT INTO template_versions(id,template_id,version,subject_template,body_template,rich_content_json,variable_mappings_json,created_at) VALUES(?,?,?,?,?,?,?,?)", (f"{template_id}-v{version}", template_id, version, subject_template.strip(), body, json_dumps(blocks) if blocks else None, json_dumps(mappings), now))
        self.db.execute("UPDATE templates SET body=?,updated_at=? WHERE id=?", (body, now, template_id))
        return template_id, version

    def template(self, template_id: str, *, include_deleted: bool = False) -> dict[str, Any]:
        """Return a Template with its latest immutable version for editor/library use."""
        where = "t.id=?" if include_deleted else "t.id=? AND t.deleted_at IS NULL AND t.purged_at IS NULL"
        row = self.db.fetchone(
            f"""SELECT t.*,tv.version,tv.subject_template,tv.body_template,tv.rich_content_json,tv.variable_mappings_json
                  FROM templates t JOIN template_versions tv ON tv.template_id=t.id
                 WHERE {where} AND tv.version=(SELECT MAX(version) FROM template_versions WHERE template_id=t.id)""",
            (template_id,),
        )
        if not row:
            raise KeyError(template_id)
        result = dict(row)
        mappings = stored_or_inferred_mappings(result.get("subject_template"), blocks_from_template(result), result.get("variable_mappings_json"))
        result["variable_mappings"] = mappings
        result["variable_mapping_status"] = "ready" if mappings_complete(mappings) else "needs_mapping"
        return result

    def duplicate_template(self, template_id: str) -> tuple[str, int]:
        source = self.template(template_id)
        result = self.add_template(
            f"Copy of {source['name']}", source["subject_template"], source["body_template"],
            mode=source.get("mode") or "user_template", rich_content=source.get("rich_content_json") or "",
            customer_type=source.get("customer_type") or "", language=source.get("language") or "",
            description=source.get("description") or "", variable_mappings=source.get("variable_mappings"),
        )
        self.db.audit("Template Duplicated", None, "template", result[0], {"source_template_id": template_id})
        return result

    def save_template_edit(self, template_id: str, *, name: str, customer_type: str = "", language: str = "", description: str = "", subject: str, rich_content: Any, body: str = "", variable_mappings: Any = None) -> tuple[str, int]:
        """Save editor content as a new Template version without rewriting history."""
        self.update_template_metadata(template_id, name=name, customer_type=customer_type, language=language, description=description)
        result = self.create_template_version(template_id, subject, body, rich_content=rich_content, variable_mappings=variable_mappings)
        self.db.audit("Template Version Saved", None, "template", template_id, {"version": result[1]})
        return result

    def apply_template_version_to_unsent_drafts(self, template_id: str, template_version: int | str) -> dict[str, int]:
        """Explicitly refresh only unsent Drafts from a new version.

        TEST/Production snapshots are deliberately excluded.  Campaign assignments
        move to the selected version first so future Drafts and the refreshed
        unsent snapshots share the same source of truth.
        """
        template = resolve_template_version(self.db, template_id, template_version)
        if not template:
            raise ValueError("template is not active")
        version = int(template["template_version"])
        campaigns = [dict(row) for row in self.db.fetchall("SELECT id,config_json FROM campaigns WHERE deleted_at IS NULL")]
        affected_campaigns: list[str] = []
        now = utc_now()
        for campaign in campaigns:
            config = CampaignConfig.from_dict(campaign["config_json"])
            if config.template_id != template_id:
                continue
            if int(config.template_version or 0) == version:
                affected_campaigns.append(campaign["id"])
                continue
            config.template_version = version
            config_json = json_dumps(config.to_dict())
            self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (config_json, now, campaign["id"]))
            self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign["id"], config_json, now))
            self._invalidate_production_approval(campaign["id"], "template_version_applied_to_unsent_drafts")
            self.db.audit("Campaign Template Version Applied", campaign["id"], "campaign", campaign["id"], {"template_id": template_id, "template_version": version})
            affected_campaigns.append(campaign["id"])
        refreshed = skipped = 0
        for campaign_id in affected_campaigns:
            rows = self.db.fetchall(
                "SELECT id FROM outbound_messages WHERE campaign_id=? AND template_id=? AND status IN ('draft','DRAFT_INCOMPLETE') ORDER BY created_at",
                (campaign_id, template_id),
            )
            for row in rows:
                try:
                    self.reset_draft_to_template(campaign_id, row["id"])
                    refreshed += 1
                except ValueError:
                    # Applying a Template is explicit, but it must remain
                    # fail-closed if a lead was removed or disqualified after
                    # its Draft was created. Keep that historical Draft intact.
                    skipped += 1
        self.db.audit("Template Applied To Unsent Drafts", None, "template", template_id, {"template_version": version, "drafts_refreshed": refreshed, "drafts_skipped": skipped, "campaigns": len(affected_campaigns)})
        return {"drafts_refreshed": refreshed, "drafts_skipped": skipped, "campaigns_updated": len(affected_campaigns)}

    def upload_email_asset(self, display_name: str, filename: str, payload: bytes, mime_type: str = "", *, import_session_id: str = "") -> dict[str, Any]:
        asset = create_asset(self.db, display_name=display_name, filename=filename, payload=payload, mime_type=mime_type, import_session_id=import_session_id)
        self.db.audit("Email Asset Added", None, "email_asset", asset["id"], {"display_name": asset["display_name"], "mime_type": asset["mime_type"], "size_bytes": asset["size_bytes"]})
        return asset

    def list_email_assets(self, *, include_deleted: bool = False, include_temporary: bool = False) -> list[dict[str, Any]]:
        return list_assets(self.db, include_deleted=include_deleted, include_temporary=include_temporary)

    def cleanup_expired_template_imports(self) -> int:
        """Remove temporary review sessions and assets that were never saved.

        Imported files are deliberately not reusable until explicit Save.  This
        opportunistic cleanup runs when the upload flow is opened again, so an
        abandoned browser review cannot leave local temporary media indefinitely.
        """
        expired = self.db.fetchall(
            "SELECT id FROM template_import_sessions WHERE expires_at<=?",
            (utc_now(),),
        )
        for session in expired:
            self.discard_template_import(str(session["id"]))
        return len(expired)

    def finalize_template_import(self, session_id: str, asset_ids: Iterable[str]) -> None:
        """Promote only assets still referenced by the reviewed Template.

        Images removed in the shared visual editor are safely cleaned up instead
        of becoming invisible orphan assets after Save.
        """
        session = self.db.fetchone("SELECT id FROM template_import_sessions WHERE id=?", (str(session_id or ""),))
        if not session:
            return
        ids = {str(value) for value in asset_ids if str(value).strip()}
        rows = self.db.fetchall("SELECT id,storage_path FROM email_assets WHERE import_session_id=?", (session_id,))
        root = (Path(self.db.path).parent / "email_assets").resolve()
        for row in rows:
            asset_id = str(row["id"])
            if asset_id in ids:
                continue
            path = (root / str(row["storage_path"] or "")).resolve()
            if root in path.parents:
                path.unlink(missing_ok=True)
            self.db.execute("DELETE FROM email_assets WHERE id=?", (asset_id,))
        if ids:
            placeholders = ",".join("?" for _ in ids)
            self.db.execute(f"UPDATE email_assets SET import_session_id=NULL,updated_at=? WHERE import_session_id=? AND id IN ({placeholders})", (utc_now(), session_id, *ids))
        self.db.execute("DELETE FROM template_import_sessions WHERE id=?", (session_id,))

    def discard_template_import(self, session_id: str) -> None:
        session = self.db.fetchone("SELECT id FROM template_import_sessions WHERE id=?", (str(session_id or ""),))
        if not session:
            return
        rows = self.db.fetchall("SELECT id,storage_path FROM email_assets WHERE import_session_id=?", (session_id,))
        root = (Path(self.db.path).parent / "email_assets").resolve()
        for row in rows:
            path = (root / str(row["storage_path"] or "")).resolve()
            if root in path.parents:
                path.unlink(missing_ok=True)
        self.db.execute("DELETE FROM email_assets WHERE import_session_id=?", (session_id,))
        self.db.execute("DELETE FROM template_import_sessions WHERE id=?", (session_id,))

    def rename_email_asset(self, asset_id: str, display_name: str) -> None:
        asset = get_asset(self.db, asset_id, include_deleted=True)
        if not asset or asset.get("deleted_at") or asset.get("purged_at") or not asset.get("active"):
            raise ValueError("Email Asset is not active and cannot be renamed.")
        name = str(display_name or "").strip()[:200]
        if not name:
            raise ValueError("Asset name is required.")
        self.db.execute("UPDATE email_assets SET display_name=?,updated_at=? WHERE id=?", (name, utc_now(), asset_id))
        self.db.audit("Email Asset Renamed", None, "email_asset", asset_id, {"display_name": name})

    def delete_email_asset(self, asset_id: str) -> None:
        asset = get_asset(self.db, asset_id, include_deleted=True)
        if not asset:
            raise KeyError(asset_id)
        now = utc_now()
        self.db.execute("UPDATE email_assets SET active=0,deleted_at=?,deleted_reason=?,deleted_source='USER',restorable=1,purge_at=?,updated_at=? WHERE id=?", (now, "Deleted by user", self._retention_deadline(now), now, asset_id))
        self._invalidate_asset_campaigns(asset_id, "email_asset_deleted")
        self.db.audit("Email Asset Deleted", None, "email_asset", asset_id, {"history_preserved": True})

    def restore_email_asset(self, asset_id: str) -> None:
        row = self.db.fetchone("SELECT * FROM email_assets WHERE id=?", (asset_id,))
        if not row:
            raise KeyError(asset_id)
        deadline = row["purge_at"] or self._retention_deadline(row["deleted_at"])
        if row["purged_at"] or not row["restorable"] or self._is_expired(deadline, datetime.now(UTC)):
            raise ValueError("This Email Asset has been permanently purged and cannot be restored.")
        self.db.execute("UPDATE email_assets SET active=1,deleted_at=NULL,deleted_reason=NULL,deleted_source=NULL,purge_at=NULL,purged_at=NULL,updated_at=? WHERE id=?", (utc_now(), asset_id))
        self._invalidate_asset_campaigns(asset_id, "email_asset_restored")
        self.db.audit("Email Asset Restored", None, "email_asset", asset_id, {"restored": True})

    def add_no_go_list(self, name: str, scope: str = "campaign") -> str:
        list_id = f"nogolist-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        self.db.execute("INSERT INTO no_go_lists(id,name,scope,created_at,updated_at) VALUES(?,?,?,?,?)", (list_id, name, scope, now, now))
        return list_id

    def add_no_go_entry(self, list_id: str, entry_type: str, value: str, reason: str = "") -> None:
        normalized = normalize_email(value) if entry_type.upper() == "EMAIL" else normalize_domain(value) if entry_type.upper() == "DOMAIN" else value.strip().lower()
        self.db.execute("INSERT OR IGNORE INTO no_go_entries(list_id,entry_type,value,reason,created_at) VALUES(?,?,?,?,?)", (list_id, entry_type.upper(), normalized, reason, utc_now()))

    def archive_campaign(self, campaign_id: str, *, reason: str = "Archived by user") -> None:
        self.campaign(campaign_id)
        now = utc_now()
        self.db.execute("UPDATE campaigns SET deleted_at=?,deleted_reason=?,deleted_source='USER',restorable=1,purge_at=?,purged_at=NULL,updated_at=? WHERE id=?", (now, reason, self._retention_deadline(now), now, campaign_id))
        self._invalidate_production_approval(campaign_id, "campaign_archived")
        self.db.audit("Campaign Archived", campaign_id, "campaign", campaign_id, {"history_preserved": True})

    def restore_campaign(self, campaign_id: str) -> None:
        campaign = self.campaign(campaign_id)
        deadline = campaign.get("purge_at") or self._retention_deadline(campaign.get("deleted_at"))
        if campaign.get("purged_at") or not campaign.get("restorable", 1) or self._is_expired(deadline, datetime.now(UTC)):
            raise ValueError("This Campaign has been permanently purged and cannot be restored.")
        result = self.db.execute("UPDATE campaigns SET deleted_at=NULL,deleted_reason=NULL,deleted_source=NULL,purge_at=NULL,purged_at=NULL,updated_at=? WHERE id=? AND COALESCE(restorable,1)=1", (utc_now(), campaign_id))
        if result.rowcount != 1:
            raise ValueError("This Campaign is no longer restorable.")
        self._invalidate_production_approval(campaign_id, "campaign_restored")
        self.db.audit("Campaign Restored", campaign_id, "campaign", campaign_id, {"restored": True})

    def _soft_delete_resource(self, table: str, resource_id: str, *, entity_type: str, reason: str = "Deleted by user") -> None:
        row = self.db.fetchone(f"SELECT id FROM {table} WHERE id=?", (resource_id,))
        if not row:
            raise KeyError(resource_id)
        now = utc_now()
        self.db.execute(f"UPDATE {table} SET active=0,deleted_at=?,deleted_reason=?,deleted_source='USER',restorable=1,purge_at=?,purged_at=NULL,updated_at=? WHERE id=?", (now, reason, self._retention_deadline(now), now, resource_id))
        self.db.audit(entity_type.title().replace("_", " ") + " Deleted", None, entity_type, resource_id, {"history_preserved": True})

    def _restore_resource(self, table: str, resource_id: str, *, entity_type: str) -> None:
        row = self.db.fetchone(f"SELECT id,deleted_at,purge_at,purged_at,restorable FROM {table} WHERE id=?", (resource_id,))
        if not row:
            raise KeyError(resource_id)
        deadline = row["purge_at"] or self._retention_deadline(row["deleted_at"])
        if row["purged_at"] or not row["restorable"] or self._is_expired(deadline, datetime.now(UTC)):
            raise ValueError(f"This {entity_type.replace('_', ' ')} has been permanently purged and cannot be restored.")
        result = self.db.execute(f"UPDATE {table} SET active=1,deleted_at=NULL,deleted_reason=NULL,deleted_source=NULL,purge_at=NULL,purged_at=NULL,updated_at=? WHERE id=? AND COALESCE(restorable,1)=1", (utc_now(), resource_id))
        if result.rowcount != 1:
            raise ValueError(f"This {entity_type.replace('_', ' ')} is no longer restorable.")
        self.db.audit(entity_type.title().replace("_", " ") + " Restored", None, entity_type, resource_id, {"restored": True})

    def delete_template(self, template_id: str) -> None:
        self._soft_delete_resource("templates", template_id, entity_type="template")
        self._invalidate_resource_campaigns("template_id", template_id, "template_deleted")

    def restore_template(self, template_id: str) -> None:
        self._restore_resource("templates", template_id, entity_type="template")
        self._invalidate_resource_campaigns("template_id", template_id, "template_restored")

    def restore_website(self, website_id: str) -> None:
        self._restore_resource("websites", website_id, entity_type="website")
        self._invalidate_resource_campaigns("destination_website_id", website_id, "website_restored")

    def delete_no_go_list(self, list_id: str) -> None:
        # Mandatory DNC/unsubscribe suppression lives in suppression_list, not
        # no_go_lists, and is therefore never touched by this operation.
        self._soft_delete_resource("no_go_lists", list_id, entity_type="no_go_list")
        self._invalidate_resource_campaigns("no_go_list_ids", list_id, "no_go_list_deleted")

    def restore_no_go_list(self, list_id: str) -> None:
        self._restore_resource("no_go_lists", list_id, entity_type="no_go_list")
        self._invalidate_resource_campaigns("no_go_list_ids", list_id, "no_go_list_restored")

    def _invalidate_asset_campaigns(self, asset_id: str, reason: str) -> None:
        """Invalidate Production approvals for campaigns using a rich asset.

        Asset references live in immutable Template Version JSON rather than in
        CampaignConfig, so the generic config-key invalidator cannot see them.
        This scan is intentionally narrow and reuses the existing invalidation
        mechanism; it does not introduce a second Production state machine.
        """
        for row in self.db.fetchall("SELECT id,config_json FROM campaigns WHERE deleted_at IS NULL"):
            try:
                config = json.loads(row["config_json"] or "{}")
                template_id = str(config.get("template_id") or "")
                version = int(config.get("template_version") or 0)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not template_id or version <= 0:
                continue
            tv = self.db.fetchone("SELECT rich_content_json FROM template_versions WHERE template_id=? AND version=?", (template_id, version))
            if not tv or not tv["rich_content_json"]:
                continue
            try:
                blocks = normalize_blocks(tv["rich_content_json"])
            except (TypeError, ValueError):
                continue
            if any(block.get("type") == "image" and block.get("asset_id") == asset_id for block in blocks):
                self._invalidate_production_approval(str(row["id"]), reason)

    def _invalidate_resource_campaigns(self, config_key: str, resource_id: str, reason: str) -> None:
        """Invalidate approvals when a production dependency changes.

        Resource rows remain reversible and all immutable send/audit history is
        retained.  Only active campaigns whose current configuration points at
        the changed resource are re-opened for review.
        """
        for row in self.db.fetchall("SELECT id,config_json FROM campaigns WHERE deleted_at IS NULL"):
            try:
                config = json.loads(row["config_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                config = {}
            value = config.get(config_key)
            matches = resource_id in value if isinstance(value, list) else value == resource_id
            if matches:
                self._invalidate_production_approval(str(row["id"]), reason)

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

    def update_campaign_geography(self, campaign_id: str, *, country_code: str, geography_scope: str, selected_locations: list[dict[str, Any]]) -> dict[str, Any]:
        """Replace only a campaign's Geography scope and re-evaluate stored leads.

        Navigation never calls this method.  It is the single persisted mutation
        used by the Geography editor, so boundary decisions and production
        readiness are invalidated together without sending anything.
        """
        if geography_scope not in {"entire_country", "selected_regions"}:
            raise ValueError("Invalid geography scope")
        if geography_scope == "selected_regions" and not selected_locations:
            raise ValueError("Select at least one research area, or choose Use Entire Country.")
        campaign = self.campaign(campaign_id)
        old_config = CampaignConfig.from_dict(campaign["config"])
        from .geography import metadata_for_code
        country_meta = metadata_for_code(country_code)
        new_config = CampaignConfig.from_dict(campaign["config"])
        new_config.country_code = country_code
        new_config.country = country_meta["name"]
        new_config.geography_scope = geography_scope
        new_config.selected_locations = [] if geography_scope == "entire_country" else selected_locations
        new_config.admin_level_1 = [item["name"] for item in new_config.selected_locations if item.get("level") == "admin_level_1"]
        new_config.admin_level_2 = [item["name"] for item in new_config.selected_locations if item.get("level") == "admin_level_2"]
        new_config.cities = [item["name"] for item in new_config.selected_locations if item.get("level") in {"city", "locality", "custom_area"}]
        new_config.campaign_slug = self.campaign_slug_for(new_config)
        old_scope = (old_config.country_code, old_config.geography_scope, old_config.selected_locations)
        new_scope = (new_config.country_code, new_config.geography_scope, new_config.selected_locations)
        if old_scope == new_scope:
            return {"campaign_id": campaign_id, "changed": False, "revalidated": 0, "invalidated_queue": 0}
        now = utc_now()
        config_json = json_dumps(new_config.to_dict())
        self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (config_json, now, campaign_id))
        self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign_id, config_json, now))
        self.db.execute("DELETE FROM geographies WHERE campaign_id=?", (campaign_id,))
        for region in new_config.admin_level_1 or [""]:
            for admin_level_2 in new_config.admin_level_2 or [""]:
                for city in new_config.cities or [""]:
                    self.db.execute("INSERT INTO geographies(campaign_id,country,admin_level_1,admin_level_2,city,scope) VALUES(?,?,?,?,?,?)", (campaign_id, new_config.country, region, admin_level_2, city, new_config.geography_scope))

        revalidated = 0
        for row in self.db.fetchall("""SELECT c.*,cc.qualification_status,cc.qualification_reason,cc.qualification_confidence,cc.geography_status AS old_geography_status,
            cc.projected_country,cc.projected_admin_level_1,cc.projected_admin_level_2,cc.projected_city,
            cc.projected_country_code,cc.projected_admin_level_1_code,cc.projected_admin_level_2_code,cc.projected_city_code
            FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=?""", (campaign_id,)):
            lead = Lead(
                external_id=str(row["external_id"] or row["id"]), company_name=row["company_name"], website=row["website"] or "",
                country=row["projected_country"] or row["country"] or "", admin_level_1=row["projected_admin_level_1"] or row["admin_level_1"] or "", city=row["projected_city"] or row["city"] or "",
                customer_type=row["customer_type"] or "", description=row["description"] or "",
                country_code=row["projected_country_code"] or row["country_code"] or "", admin_level_1_code=row["projected_admin_level_1_code"] or row["admin_level_1_code"] or "",
                admin_level_2=row["projected_admin_level_2"] or row["admin_level_2"] or "", admin_level_2_code=row["projected_admin_level_2_code"] or row["admin_level_2_code"] or "", city_code=row["projected_city_code"] or row["city_code"] or "",
            )
            result = validate_lead_geography(new_config.to_dict(), lead)
            annotate_lead(lead, result)
            scope_json = json_dumps(lead.geography_matched_scope or {})
            normalized_json = json_dumps(lead.normalized_geography or {})
            self.db.execute("""UPDATE campaign_contacts SET geography_status=?,geography_reason=?,geography_matched_scope_json=?,geography_failed_level=?,
                projected_country=?,projected_admin_level_1=?,projected_admin_level_2=?,projected_city=?,
                projected_country_code=?,projected_admin_level_1_code=?,projected_admin_level_2_code=?,projected_city_code=?,
                projected_geography_entity_id=?,projected_normalized_geography_json=?,current_state=?,updated_at=?
                WHERE campaign_id=? AND company_id=?""", (result.status, result.reason, scope_json, result.failed_level,
                lead.country, lead.admin_level_1, lead.admin_level_2, lead.city, lead.country_code, lead.admin_level_1_code,
                lead.admin_level_2_code, lead.city_code, lead.geography_entity_id, normalized_json,
                CampaignState.HUMAN_REVIEW if result.status == GEOGRAPHY_UNVERIFIED else CampaignState.DISCOVERED, now, campaign_id, row["id"]))
            # A boundary edit never promotes an in-scope record. Recompute the
            # independent Qualification Gate from its active evidence instead.
            self._requalify_company(campaign_id, str(row["id"]))
            revalidated += 1

        # Unsent queues and approval snapshots describe the old hard boundary.
        # Remove only those records; sent history is immutable and retained.
        queued = self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=? AND status<>'SENT'", (campaign_id,))["n"]
        self.db.execute("DELETE FROM production_queue WHERE campaign_id=? AND status<>'SENT'", (campaign_id,))
        self.db.execute("UPDATE campaigns SET production_approved_at=NULL,production_approval_snapshot_json=NULL,updated_at=? WHERE id=?", (now, campaign_id))
        self.db.audit("Campaign Geography Updated", campaign_id, "campaign", campaign_id, {"old_scope": old_scope, "new_scope": new_scope, "revalidated": revalidated, "invalidated_queue": queued, "production_reapproval_required": True})
        return {"campaign_id": campaign_id, "changed": True, "revalidated": revalidated, "invalidated_queue": queued, "production_reapproval_required": True}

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

    def resolve_draft_eligibility(self, campaign_id: str, company_id: str) -> dict[str, Any]:
        """Resolve the single Draft eligibility contract used by UI and writes.

        Drafting depends on the current Campaign/Lead projection, not on whether
        an automatic AI research provider is configured.  Provenance remains
        available for audit and analytics, but it is deliberately not a gate.
        """
        reasons: list[str] = []
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            reasons.append("CAMPAIGN_ARCHIVED")
        if campaign.get("production_paused_at"):
            reasons.append("CAMPAIGN_PAUSED")
        template = self.resolve_active_campaign_template(campaign_id)
        if not template:
            reasons.append("NO_ACTIVE_TEMPLATE")
        row = self.db.fetchone(
            """SELECT c.id AS company_id,c.company_name,cc.campaign_id AS membership_campaign_id,
                      cc.contact_id,cc.removed_at,cc.purged_at,cc.qualification_status,
                      cc.geography_status,cc.current_state,ct.name AS contact_name,
                      ct.business_email,ct.status AS contact_status
                 FROM companies c LEFT JOIN campaign_contacts cc
                   ON cc.company_id=c.id AND cc.campaign_id=?
                 LEFT JOIN contacts ct ON ct.id=cc.contact_id
                WHERE c.id=?""",
            (campaign_id, company_id),
        )
        row = dict(row) if row else None
        if not row or row.get("membership_campaign_id") is None:
            reasons.append("NOT_IN_CAMPAIGN")
        else:
            if row.get("removed_at") or row.get("purged_at"):
                reasons.append("REMOVED_OR_DELETED")
            if str(row.get("geography_status") or "").upper() != "IN_SCOPE":
                reasons.append("NOT_IN_SCOPE")
            if self._qualification_status_key(row.get("qualification_status")) != "qualified":
                reasons.append("NOT_QUALIFIED")
            if str(row.get("contact_status") or "").lower() != "active":
                reasons.append("NO_ACTIVE_CONTACT")
            if not normalize_email(str(row.get("business_email") or "")):
                reasons.append("NO_USABLE_EMAIL")
            conflict = self.db.fetchone(
                "SELECT id FROM identity_conflicts WHERE campaign_id=? AND status='OPEN' AND existing_company_id=? LIMIT 1",
                (campaign_id, company_id),
            )
            if conflict:
                reasons.append("IDENTITY_CONFLICT")
            config = campaign["config"]
            blocked, _block_reason = self.suppression.blocked(
                campaign_id, str(row.get("business_email") or ""), str(row.get("company_name") or ""),
                list(config.get("no_go_list_ids") or []),
            )
            if blocked:
                reasons.append("NO_GO_OR_SUPPRESSED")
        friendly = {
            "CAMPAIGN_ARCHIVED": "Campaign is archived or unavailable.",
            "CAMPAIGN_PAUSED": "Campaign is paused; resume it before creating a draft.",
            "NO_ACTIVE_TEMPLATE": "No usable active Campaign template is assigned.",
            "NOT_IN_CAMPAIGN": "This lead is not an active member of the Campaign.",
            "REMOVED_OR_DELETED": "This lead has been removed or deleted from the Campaign.",
            "NOT_IN_SCOPE": "This lead is outside the Campaign geography.",
            "NOT_QUALIFIED": "This lead still requires qualification review.",
            "NO_ACTIVE_CONTACT": "This lead has no active contact.",
            "NO_USABLE_EMAIL": "This lead has no usable business email.",
            "IDENTITY_CONFLICT": "This lead has an unresolved identity conflict.",
            "NO_GO_OR_SUPPRESSED": "This lead is blocked by a Do Not Contact or suppression rule.",
        }
        return {
            "campaign_id": campaign_id, "company_id": company_id,
            "eligible": not reasons, "reasons": reasons,
            "friendly_reasons": [friendly.get(reason, "This lead is not ready for drafting.") for reason in reasons],
            "template": dict(template) if template else None,
            "lead": dict(row) if row else None,
        }

    @staticmethod
    def draft_eligibility_message(result: dict[str, Any]) -> str:
        messages = list(result.get("friendly_reasons") or [])
        if not messages:
            return "This lead is no longer ready for drafting."
        return "This lead is not eligible for drafting. Reason: " + " ".join(messages)

    def _set_campaign_state(self, campaign_id: str, target: str, details: dict[str, Any] | None = None) -> None:
        current = self.campaign(campaign_id)["status"]
        assert_transition(current, target)
        self.db.execute("UPDATE campaigns SET status=?,updated_at=? WHERE id=?", (target, utc_now(), campaign_id))
        self.db.audit(target.title().replace("_", " "), campaign_id, "campaign", campaign_id, details or {})

    # ----- discovery and research -----
    def _start_research_job(self, campaign_id: str, job_type: str, details: dict[str, Any] | None = None,
                            *, status: str = "RUNNING") -> str:
        """Create one durable research job for an action.

        ``QUEUED`` jobs are intentionally persisted before browser-driven work
        starts, so a local worker can resume them after an application restart.
        Direct CLI/API calls keep the historical synchronous ``RUNNING`` path.
        """
        job_id = f"rjob-{uuid.uuid4().hex[:12]}"
        self.db.execute(
            "INSERT INTO research_jobs(id,campaign_id,job_type,status,started_at,details_json) VALUES(?,?,?,?,?,?)",
            (job_id, campaign_id, job_type, status, utc_now(), json_dumps(details or {})),
        )
        return job_id

    def queue_research_job(self, campaign_id: str, job_type: str, *, company_ids: list[str] | None = None) -> str:
        """Persist a web research request without holding the browser request open."""
        if job_type not in {"AGENT_DISCOVERY", "AGENT_ENRICHMENT", "WEB_RESEARCH"}:
            raise ValueError("Unsupported research job")
        if job_type == "WEB_RESEARCH":
            capability = self.automatic_research_capability()
            if not capability.get("ready"):
                raise ValueError("Automatic Research Setup Required — connect a search provider and safe web research pipeline before starting research.")
        elif not self.agent_research_available():
            raise ValueError("Automatic Research Setup Required — configure an AI Research Provider before starting Agent Research or Enrichment.")
        details = {"queued": True, "selected_company_ids": list(company_ids or [])}
        if job_type == "AGENT_DISCOVERY":
            details["continue"] = self.campaign(campaign_id)["status"] != CampaignState.NEW
        if job_type == "WEB_RESEARCH":
            details["pipeline"] = "search_safe_fetch_evidence"
        job_id = self._start_research_job(campaign_id, job_type, details, status="QUEUED")
        self.db.audit("Research Job Queued", campaign_id, "research_job", job_id, {"job_type": job_type, **details})
        return job_id

    def resume_incomplete_research_jobs(self) -> int:
        """Make interrupted local-worker jobs eligible for safe additive retry."""
        cur = self.db.execute(
            "UPDATE research_jobs SET status='QUEUED',error=NULL WHERE status='RUNNING' AND job_type IN ('AGENT_DISCOVERY','AGENT_ENRICHMENT','WEB_RESEARCH')"
        )
        return int(cur.rowcount)

    def _finish_research_job(self, job_id: str, *, status: str = "COMPLETED", processed: int = 0,
                             imported: int = 0, duplicates: int = 0, error: str | None = None,
                             details: dict[str, Any] | None = None) -> None:
        self.db.execute(
            "UPDATE research_jobs SET status=?,finished_at=?,processed_count=?,imported_count=?,duplicate_count=?,error=?,details_json=? WHERE id=?",
            (status, utc_now(), processed, imported, duplicates, error, json_dumps(details or {}), job_id),
        )

    def research_jobs(self, campaign_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall(
            "SELECT * FROM research_jobs WHERE campaign_id=? AND purged_at IS NULL ORDER BY started_at DESC", (campaign_id,)
        )]

    def agent_research_available(self) -> bool:
        """Whether the injected providers can execute a research job.

        This deliberately remains true for the hermetic Fake providers so
        local demos and tests can exercise the pipeline without network calls.
        Product-facing readiness must use :meth:`automatic_research_capability`
        instead: a Fake provider is not real Automatic Research.
        """
        return self.search.__class__.__name__ != "NoAISearchProvider" and self.research.__class__.__name__ != "NoAIResearchProvider"

    def automatic_research_capability(self) -> dict[str, str | bool]:
        """Return truthful product readiness without invoking any provider.

        The workflow has two distinct concepts: an executable injected test
        double and a configured real research capability.  Keeping that
        distinction here prevents the UI from calling Fake / Demo discovery
        "Ready" merely because it implements the same Protocol.
        """
        search_name = self.search.__class__.__name__
        research_name = self.research.__class__.__name__
        web_ready = (
            self.web_search is not None
            and callable(getattr(self.web_search, "search", None))
            and self.web_fetcher is not None
            and callable(getattr(self.web_fetcher, "fetch", None))
            and isinstance(getattr(self.web_fetcher, "policy", None), ResearchFetchPolicy)
        )
        if web_ready and self.web_search.__class__.__name__ not in {"FakeSearchProvider", "NoAISearchProvider"}:
            return {"status": "READY", "label": "Ready", "ready": True,
                    "reason": "Search, safe fetch, bounded extraction, suppression, geography, and qualification are wired."}
        if search_name == "NoAISearchProvider" or research_name == "NoAIResearchProvider":
            return {"status": "SETUP_REQUIRED", "label": "Setup Required", "ready": False,
                    "reason": "No real AI/web-search research provider is configured."}
        if search_name == "FakeSearchProvider" or research_name == "FakeResearchProvider":
            return {"status": "MOCK_ONLY", "label": "Demo Only", "ready": False,
                    "reason": "Fake / Demo providers return local test data and never research the public internet."}
        if callable(getattr(self.search, "discover", None)) and callable(getattr(self.research, "research_company", None)) and callable(getattr(self.research, "research_contact", None)):
            return {"status": "READY", "label": "Ready", "ready": True,
                    "reason": "A real configured legacy research provider is available."}
        return {"status": "NEEDS_ATTENTION", "label": "Needs Attention", "ready": False,
                "reason": "Research provider wiring is incomplete."}

    def research_workspace(self, campaign_id: str) -> dict[str, Any]:
        """Return one additive view for Agent, Upload, Manual and enrichment work."""
        companies = self.db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (campaign_id,))["n"]
        counts = self.db.fetchone("""SELECT
            SUM(CASE WHEN cc.geography_status='IN_SCOPE' THEN 1 ELSE 0 END) AS in_scope,
            SUM(CASE WHEN cc.geography_status='OUTSIDE_GEOGRAPHY' THEN 1 ELSE 0 END) AS outside_geography,
            SUM(CASE WHEN cc.geography_status='GEOGRAPHY_UNVERIFIED' THEN 1 ELSE 0 END) AS geography_review,
            SUM(CASE WHEN lower(cc.qualification_status)='qualified' THEN 1 ELSE 0 END) AS qualified,
            SUM(CASE WHEN lower(cc.qualification_status) IN ('disqualified','excluded') THEN 1 ELSE 0 END) AS disqualified,
            SUM(CASE WHEN lower(cc.qualification_status) IN ('needs_review','uncertain') THEN 1 ELSE 0 END) AS qualification_review
            FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id WHERE cc.campaign_id=? AND cc.removed_at IS NULL""", (campaign_id,))
        source_rows = self.db.fetchall("SELECT source_type,COUNT(*) AS n FROM company_research_sources WHERE campaign_id=? AND active=1 GROUP BY source_type", (campaign_id,))
        sources = {str(row["source_type"]): int(row["n"]) for row in source_rows}
        contacts = self.db.fetchone("""SELECT COUNT(*) AS n FROM campaign_contacts cc JOIN contacts ct ON ct.id=cc.contact_id
            WHERE cc.campaign_id=? AND cc.removed_at IS NULL AND COALESCE(ct.business_email,'')<>''""", (campaign_id,))["n"]
        return {"companies": int(companies), "sources": sources, "in_scope": int(counts["in_scope"] or 0),
                "outside_geography": int(counts["outside_geography"] or 0), "geography_review": int(counts["geography_review"] or 0),
                "qualified": int(counts["qualified"] or 0), "disqualified": int(counts["disqualified"] or 0),
                "qualification_review": int(counts["qualification_review"] or 0), "contacts_found": int(contacts),
                "jobs": self.research_jobs(campaign_id)}

    # ----- reversible user data -------------------------------------------------
    def _invalidate_production_approval(self, campaign_id: str, reason: str) -> None:
        """Fail closed after an active campaign dependency changes.

        We retain immutable send/audit rows and terminal queue rows; only unsent
        candidates are blocked until a fresh review/approval takes place.
        """
        now = utc_now()
        self.db.execute("UPDATE campaigns SET production_approved_at=NULL,production_approval_snapshot_json=NULL,updated_at=? WHERE id=?", (now, campaign_id))
        self.db.execute("UPDATE production_queue SET status='BLOCKED',last_error=?,updated_at=? WHERE campaign_id=? AND status IN ('PENDING','READY','WAITING_FOR_CONNECTION')", ("DEPENDENCY_CHANGED_REAPPROVAL_REQUIRED", now, campaign_id))
        self.db.audit("Production Approval Invalidated", campaign_id, "campaign", campaign_id, {"reason": reason})

    def _revalidate_company_geography(self, campaign_id: str, company_id: str) -> None:
        """Re-run strict geography validation from this campaign's projection.

        The shared company row is identity/compatibility data only. Geography is
        evaluated per campaign and therefore must never be read from or written
        through another campaign's current projection.
        """
        row = self.db.fetchone("""SELECT c.*,cc.projected_country,cc.projected_admin_level_1,cc.projected_admin_level_2,cc.projected_city,
            cc.projected_country_code,cc.projected_admin_level_1_code,cc.projected_admin_level_2_code,cc.projected_city_code,
            cc.projected_geography_entity_id,cc.projected_normalized_geography_json
            FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id
            WHERE cc.campaign_id=? AND cc.company_id=?""", (campaign_id, company_id))
        if not row:
            return
        config = self._config(campaign_id)
        lead = Lead(
            external_id=str(row["external_id"] or ""), company_name=str(row["company_name"] or ""), website=str(row["website"] or ""),
            country=str(row["projected_country"] or row["country"] or ""), admin_level_1=str(row["projected_admin_level_1"] or row["admin_level_1"] or ""),
            admin_level_2=str(row["projected_admin_level_2"] or row["admin_level_2"] or ""), city=str(row["projected_city"] or row["city"] or ""), customer_type=str(row["customer_type"] or ""),
            country_code=str(row["projected_country_code"] or row["country_code"] or ""), admin_level_1_code=str(row["projected_admin_level_1_code"] or row["admin_level_1_code"] or ""),
            admin_level_2_code=str(row["projected_admin_level_2_code"] or row["admin_level_2_code"] or ""), city_code=str(row["projected_city_code"] or row["city_code"] or ""),
        )
        result = validate_lead_geography(config.to_dict(), lead)
        annotate_lead(lead, result)
        self.db.execute("""UPDATE campaign_contacts SET geography_status=?,geography_reason=?,geography_matched_scope_json=?,geography_failed_level=?,
            projected_country=?,projected_admin_level_1=?,projected_admin_level_2=?,projected_city=?,
            projected_country_code=?,projected_admin_level_1_code=?,projected_admin_level_2_code=?,projected_city_code=?,
            projected_geography_entity_id=?,projected_normalized_geography_json=?,current_state=?,updated_at=?
            WHERE campaign_id=? AND company_id=?""", (
            result.status, result.reason, json_dumps(result.matched_scope or {}), result.failed_level,
            lead.country, lead.admin_level_1, lead.admin_level_2, lead.city,
            lead.country_code, lead.admin_level_1_code, lead.admin_level_2_code, lead.city_code,
            lead.geography_entity_id, json_dumps(lead.normalized_geography or {}),
            CampaignState.HUMAN_REVIEW if result.status == GEOGRAPHY_UNVERIFIED else CampaignState.DISCOVERED,
            utc_now(), campaign_id, company_id,
        ))
        self._requalify_company(campaign_id, company_id)

    def remove_companies_from_campaign(self, campaign_id: str, company_ids: Iterable[str] | None = None, *, remove_all: bool = False, reason: str = "BULK_REMOVED_BY_USER") -> dict[str, Any]:
        """Atomically remove selected/all active Campaign companies and invalidate once."""
        requested = {str(value) for value in (company_ids or []) if str(value)}
        with self.db.transaction():
            if remove_all:
                rows = self.db.fetchall("SELECT company_id FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (campaign_id,))
            elif requested:
                placeholders = ",".join("?" for _ in requested)
                rows = self.db.fetchall(f"SELECT company_id FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL AND company_id IN ({placeholders})", (campaign_id, *sorted(requested)))
            else:
                rows = []
            company_ids_to_remove = [str(row["company_id"]) for row in rows]
            if not company_ids_to_remove:
                return {"removed": 0, "company_ids": []}
            now = utc_now()
            deadline = self._retention_deadline(now)
            placeholders = ",".join("?" for _ in company_ids_to_remove)
            self.db.execute(f"UPDATE campaign_contacts SET removed_at=?,removed_reason=?,removed_source='USER',purge_at=?,purged_at=NULL,updated_at=? WHERE campaign_id=? AND company_id IN ({placeholders})", (now, reason, deadline, now, campaign_id, *company_ids_to_remove))
            self._invalidate_production_approval(campaign_id, "campaign_companies_bulk_removed" if len(company_ids_to_remove) > 1 else "campaign_company_removed")
            self.db.audit("Companies Removed From Campaign" if len(company_ids_to_remove) > 1 else "Company Removed From Campaign", campaign_id, "campaign_company_batch" if len(company_ids_to_remove) > 1 else "company", campaign_id if len(company_ids_to_remove) > 1 else company_ids_to_remove[0], {"reason": reason, "count": len(company_ids_to_remove), "company_ids": company_ids_to_remove, "history_preserved": True, "permanent_delete_at": deadline})
        return {"removed": len(company_ids_to_remove), "company_ids": company_ids_to_remove, "permanent_delete_at": deadline}

    def remove_company_from_campaign(self, campaign_id: str, company_id: str, *, reason: str = "Removed by user") -> None:
        row = self.db.fetchone("SELECT * FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if not row:
            raise KeyError(company_id)
        if row["removed_at"]:
            return
        self.remove_companies_from_campaign(campaign_id, [company_id], reason=reason)

    def restore_companies_to_campaign(self, campaign_id: str, company_ids: Iterable[str] | None = None, *, restore_all: bool = False) -> dict[str, Any]:
        requested = {str(value) for value in (company_ids or []) if str(value)}
        with self.db.transaction():
            if restore_all:
                rows = self.db.fetchall("SELECT company_id, removed_at, purge_at FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NOT NULL AND purged_at IS NULL", (campaign_id,))
            elif requested:
                placeholders = ",".join("?" for _ in requested)
                rows = self.db.fetchall(f"SELECT company_id, removed_at, purge_at FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NOT NULL AND purged_at IS NULL AND company_id IN ({placeholders})", (campaign_id, *sorted(requested)))
            else:
                rows = []
            ids = [str(row["company_id"]) for row in rows]
            if not ids:
                return {"restored": 0, "company_ids": []}
            now_dt = datetime.now(UTC)
            for row in rows:
                deadline = row["purge_at"] or self._retention_deadline(row["removed_at"])
                if self._is_expired(deadline, now_dt):
                    raise ValueError("One or more selected companies have been permanently purged and cannot be restored.")
            placeholders = ",".join("?" for _ in ids)
            now = utc_now()
            self.db.execute(f"UPDATE campaign_contacts SET removed_at=NULL,removed_reason=NULL,removed_source=NULL,purge_at=NULL,purged_at=NULL,updated_at=? WHERE campaign_id=? AND company_id IN ({placeholders})", (now, campaign_id, *ids))
            for company_id in ids:
                self._revalidate_company_geography(campaign_id, company_id)
            # Restoring only makes the existing research workspace visible again.
            # It never promotes historic delivery or reconstructs a send queue.
            self._invalidate_production_approval(campaign_id, "campaign_companies_bulk_restored" if len(ids) > 1 else "campaign_company_restored")
            self.db.audit("Companies Restored To Campaign" if len(ids) > 1 else "Company Restored To Campaign", campaign_id, "campaign_company_batch" if len(ids) > 1 else "company", campaign_id if len(ids) > 1 else ids[0], {"count": len(ids), "company_ids": ids, "restored": True, "no_send": True})
        return {"restored": len(ids), "company_ids": ids}

    def restore_company_to_campaign(self, campaign_id: str, company_id: str) -> None:
        row = self.db.fetchone("SELECT * FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if not row:
            raise KeyError(company_id)
        if row["purged_at"] or (row["purge_at"] and self._is_expired(row["purge_at"], datetime.now(UTC))):
            raise ValueError("This company has been permanently purged and cannot be restored.")
        self.restore_companies_to_campaign(campaign_id, [company_id])

    def removed_companies(self, campaign_id: str) -> list[dict[str, Any]]:
        now = datetime.now(UTC)
        rows = self.db.fetchall("""SELECT c.*,cc.removed_at,cc.removed_reason,cc.purge_at
            FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id
            WHERE cc.campaign_id=? AND cc.removed_at IS NOT NULL AND cc.purged_at IS NULL ORDER BY cc.removed_at DESC""", (campaign_id,))
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            deadline = item.get("purge_at") or self._retention_deadline(item.get("removed_at"))
            item["permanent_delete_at"] = deadline
            remaining = max(0, (self._as_utc(deadline) - now).days if self._as_utc(deadline) else 0)
            item["days_remaining"] = remaining
            result.append(item)
        return result

    def import_undo_preview(self, campaign_id: str, job_id: str) -> dict[str, int | str]:
        job = self.db.fetchone("SELECT * FROM research_jobs WHERE id=? AND campaign_id=?", (job_id, campaign_id))
        if not job or job["job_type"] not in {"USER_UPLOAD", "MANUAL_ADD"}:
            raise ValueError("Only user upload or manual-add results can be undone.")
        links = self.db.fetchall("SELECT DISTINCT company_id FROM research_job_companies WHERE job_id=? AND active=1", (job_id,))
        disappeared = 0
        for link in links:
            company_id = str(link["company_id"])
            # A company remains in the active projection iff it has another
            # active job/source contribution after this job is retracted.
            other_job = self.db.fetchone("SELECT 1 FROM research_job_companies WHERE campaign_id=? AND company_id=? AND active=1 AND job_id<>? LIMIT 1", (campaign_id, company_id, job_id))
            other_observation = self.db.fetchone("SELECT 1 FROM research_observations WHERE campaign_id=? AND company_id=? AND retracted_at IS NULL AND (job_id IS NULL OR job_id<>?) LIMIT 1", (campaign_id, company_id, job_id))
            if not other_job and not other_observation:
                disappeared += 1
        details = json.loads(job["details_json"] or "{}")
        return {
            "job_id": job_id,
            "file": str(details.get("file") or "Uploaded research"),
            "records": int(job["imported_count"] or 0),
            "linked_companies": len(links),
            "will_leave_active_workspace": disappeared,
            "merged_companies_preserved": len(links) - disappeared,
            "history_preserved": True,
        }

    def _refresh_source_activity(self, campaign_id: str, company_id: str) -> None:
        rows = self.db.fetchall("SELECT source_type FROM company_research_sources WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        for row in rows:
            source_type = str(row["source_type"])
            active_job = self.db.fetchone("SELECT 1 FROM research_job_companies WHERE campaign_id=? AND company_id=? AND source_type=? AND active=1 LIMIT 1", (campaign_id, company_id, source_type))
            active_observation = self.db.fetchone("SELECT 1 FROM research_observations WHERE campaign_id=? AND company_id=? AND source_type=? AND retracted_at IS NULL LIMIT 1", (campaign_id, company_id, source_type))
            active = bool(active_job or active_observation)
            self.db.execute("UPDATE company_research_sources SET active=?,retracted_at=?,retracted_reason=? WHERE campaign_id=? AND company_id=? AND source_type=?", (int(active), None if active else utc_now(), None if active else "No active source contribution", campaign_id, company_id, source_type))

    USER_SOURCE_TYPES = frozenset({"USER_UPLOAD", "MANUAL_ADD", "MANUAL_CORRECTION", "MANUAL_EDIT"})

    @classmethod
    def _is_user_source(cls, source_type: Any) -> bool:
        return str(source_type or "").upper() in cls.USER_SOURCE_TYPES

    def _active_observations_for_projection(self, campaign_id: str, company_id: str, field_name: str, *, prefer_user: bool = False) -> list[Any]:
        """Return active provenance in deterministic projection order.

        A later user contribution is a correction of earlier user data.  It wins
        over earlier user observations; independent provider facts are retained
        and surfaced as conflicts rather than overwriting the user projection.
        """
        order = "CASE WHEN source_type IN ('USER_UPLOAD','MANUAL_ADD','MANUAL_CORRECTION','MANUAL_EDIT') THEN 0 ELSE 1 END," if prefer_user else ""
        return self.db.fetchall(f"""SELECT * FROM research_observations
            WHERE campaign_id=? AND company_id=? AND field_name=? AND retracted_at IS NULL
            ORDER BY {order} observed_at DESC,id DESC""", (campaign_id, company_id, field_name))

    @staticmethod
    def _projection_value(row: Any) -> Any:
        try:
            return json.loads(row["value_json"] or "null")
        except (TypeError, json.JSONDecodeError):
            return row["value_json"]

    @staticmethod
    def _projection_field_alias(field_name: str) -> str | None:
        key = re.sub(r"[^a-z0-9]+", " ", str(field_name or "").lower()).strip()
        return {
            "company name": "company_name",
            "official website": "website",
            "website": "website",
            "country": "country",
            "state province region": "admin_level_1",
            "admin level 1": "admin_level_1",
            "admin level 2": "admin_level_2",
            "city": "city",
            "customer type": "customer_type",
            "company description": "description",
            "description": "description",
        }.get(key)

    def _apply_company_identity_projection(self, campaign_id: str, company_id: str) -> None:
        """Materialize current identity fields from active observations only.

        This deliberately does not use arbitrary mutation-time values: Undo and
        Restore must reconstruct the same projection deterministically.
        """
        company = self.db.fetchone("SELECT * FROM companies WHERE id=?", (company_id,))
        if not company:
            return
        updates: dict[str, Any] = {}
        fields = self.db.fetchall("SELECT DISTINCT field_name FROM research_observations WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        for item in fields:
            field = str(item["field_name"])
            column = self._projection_field_alias(field)
            if not column:
                continue
            observations = self._active_observations_for_projection(campaign_id, company_id, field, prefer_user=True)
            if observations:
                value = self._projection_value(observations[0])
                if value not in (None, ""):
                    projected = str(value)
                    # Store the canonical official URL in the compatibility
                    # projection as well.  Observations keep the exact entered
                    # value, while identity/dedupe must not distinguish a bare
                    # domain from its HTTPS form.
                    if column == "website":
                        try:
                            projected = normalize_website_url(projected)
                        except ValueError:
                            # Preserve an invalid/legacy entered value for
                            # review; normalization must not make an upload
                            # mutation fail after it has been recorded.
                            pass
                        if projected.endswith("/") and projected.count("/") == 3:
                            projected = projected[:-1]
                    updates[column] = projected
        if updates:
            clauses = ",".join(f"{column}=?" for column in updates)
            self.db.execute(f"UPDATE companies SET {clauses} WHERE id=?", (*updates.values(), company_id))


    @staticmethod
    def _combined_upload_location(country: str, value: str) -> tuple[str, str, str, str]:
        """Parse the legacy ``Region / City`` upload column conservatively.

        Only names present in the packaged geography registry are promoted to
        typed fields.  Unknown fragments are returned as raw evidence rather
        than being guessed into a verified geography level.
        """
        raw = str(value or "").strip()
        if not raw:
            return "", "", "", ""
        code = geography.normalize_country_code(country)
        if not code or not geography.country_entity(code):
            code = geography.code_for_name(country)
        parts = [part.strip() for part in re.split(r"\s*(?:/|>|\||→)\s*", raw) if part.strip()]
        admin1 = admin2 = city = ""
        unresolved: list[str] = []
        for part in parts:
            matches = geography.find_verified_entities(part, code)
            if not matches:
                unresolved.append(part)
                continue
            # Prefer the most specific exact registry match, but preserve the
            # first value at each level so a path cannot overwrite itself.
            entity = sorted(matches, key=lambda item: (item.level not in {"city", "locality", "admin_level_2", "admin_level_1"}, item.level, item.name))[0]
            if entity.level == "admin_level_1" and not admin1:
                admin1 = entity.name
            elif entity.level == "admin_level_2" and not admin2:
                admin2 = entity.name
            elif entity.level in {"city", "locality"} and not city:
                city = entity.name
            else:
                unresolved.append(part)
        return admin1, admin2, city, " / ".join(unresolved)

    @staticmethod
    def _geography_observation_payload(lead: Lead, result: Any) -> dict[str, Any]:
        """Persist submitted geography together with the derived boundary result."""
        return {
            **result.to_dict(),
            "input": {
                "country": lead.country,
                "country_code": lead.country_code,
                "admin_level_1": lead.admin_level_1,
                "admin_level_1_code": lead.admin_level_1_code,
                "admin_level_2": lead.admin_level_2,
                "admin_level_2_code": lead.admin_level_2_code,
                "city": lead.city,
                "city_code": lead.city_code,
            },
        }

    def _lead_from_geography_projection(self, company: Any, payload: dict[str, Any]) -> Lead:
        supplied = payload.get("input") if isinstance(payload.get("input"), dict) else {}
        normalized = payload.get("normalized_location") if isinstance(payload.get("normalized_location"), dict) else {}
        values = {
            "country": str(supplied.get("country") or company["country"] or ""),
            "admin_level_1": str(supplied.get("admin_level_1") or company["admin_level_1"] or ""),
            "admin_level_2": str(supplied.get("admin_level_2") or company["admin_level_2"] or ""),
            "city": str(supplied.get("city") or company["city"] or ""),
            "country_code": str(supplied.get("country_code") or company["country_code"] or ""),
            "admin_level_1_code": str(supplied.get("admin_level_1_code") or company["admin_level_1_code"] or ""),
            "admin_level_2_code": str(supplied.get("admin_level_2_code") or company["admin_level_2_code"] or ""),
            "city_code": str(supplied.get("city_code") or company["city_code"] or ""),
        }
        entity = geography.entity_for_id(str(normalized.get("id") or "")) if normalized else None
        if entity:
            values["country_code"] = entity.country_code
            country = geography.country_entity(entity.country_code)
            if country:
                values["country"] = country.name
            cursor = entity
            while cursor:
                if cursor.level == "admin_level_1":
                    values["admin_level_1"], values["admin_level_1_code"] = cursor.name, cursor.external_code
                elif cursor.level == "admin_level_2":
                    values["admin_level_2"], values["admin_level_2_code"] = cursor.name, cursor.external_code
                elif cursor.level in {"city", "locality"}:
                    values["city"], values["city_code"] = cursor.name, cursor.external_code
                cursor = geography.entity_for_id(cursor.parent_id or "")
        return Lead(external_id=str(company["external_id"] or ""), company_name=str(company["company_name"] or ""), website=str(company["website"] or ""), customer_type=str(company["customer_type"] or ""), **values)

    def _ensure_campaign_contact_isolated(self, campaign_id: str, company_id: str, contact_id: str) -> str:
        """Give a campaign its own contact projection before mutating it.

        Contact observations and recipient selection are campaign-scoped.  Older
        imports could link the same mutable ``contacts`` row to two campaigns;
        copying that row on first campaign-specific mutation prevents a later
        correction in one workspace from silently changing the other.  Email
        suppression remains global and is intentionally not copied or cleared.
        """
        other = self.db.fetchone(
            "SELECT 1 FROM campaign_contacts WHERE contact_id=? AND campaign_id<>? LIMIT 1",
            (contact_id, campaign_id),
        )
        if not other:
            return contact_id
        contact = self.db.fetchone("SELECT * FROM contacts WHERE id=?", (contact_id,))
        if not contact:
            return contact_id
        isolated_id = f"ct-{uuid.uuid4().hex[:12]}"
        self.db.execute(
            """INSERT INTO contacts(id,company_id,name,role,business_email,phone,custom_fields_json,status,email_confidence,email_source,email_status,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (isolated_id, contact["company_id"], contact["name"], contact["role"],
             contact["business_email"], contact["phone"], contact["custom_fields_json"],
             contact["status"], contact["email_confidence"], contact["email_source"],
             contact["email_status"], utc_now()),
        )
        self.db.execute(
            """INSERT INTO contact_observations(campaign_id,contact_id,field_name,value_json,source_type,source_url,source_note,job_id,retracted_at,retracted_reason,observed_at)
               SELECT campaign_id,?,field_name,value_json,source_type,source_url,source_note,job_id,retracted_at,retracted_reason,observed_at
               FROM contact_observations WHERE campaign_id=? AND contact_id=?""",
            (isolated_id, campaign_id, contact_id),
        )
        self.db.execute(
            "UPDATE campaign_contacts SET contact_id=?,updated_at=? WHERE campaign_id=? AND company_id=? AND contact_id=?",
            (isolated_id, utc_now(), campaign_id, company_id, contact_id),
        )
        self.db.audit("Campaign Contact Projection Isolated", campaign_id, "contact", isolated_id,
                      {"from_contact_id": contact_id, "company_id": company_id})
        return isolated_id

    def _rebuild_contact_projection(self, campaign_id: str, company_id: str) -> None:
        """Rebuild the campaign's active contact projection from contact facts.

        Contact observations are campaign-scoped and append-only.  Operational
        safety state (bounce/DNC/suppression) is never overwritten by a data
        correction; only the active identity fields are projected.
        """
        cc = self.db.fetchone("SELECT contact_id FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if not cc or not cc["contact_id"]:
            return
        contact_id = self._ensure_campaign_contact_isolated(campaign_id, company_id, str(cc["contact_id"]))
        contact = self.db.fetchone("SELECT * FROM contacts WHERE id=?", (contact_id,))
        if not contact:
            return
        values: dict[str, Any] = {}
        aliases = {"Contact Name": "name", "Contact Role": "role", "Business Email": "business_email"}
        for field, column in aliases.items():
            rows = self.db.fetchall("""SELECT * FROM contact_observations
                WHERE campaign_id=? AND contact_id=? AND field_name=? AND retracted_at IS NULL
                ORDER BY CASE WHEN source_type IN ('USER_UPLOAD','MANUAL_ADD','MANUAL_CORRECTION','MANUAL_EDIT','USER_PROVIDED') THEN 0 ELSE 1 END, observed_at DESC,id DESC""", (campaign_id, contact["id"], field))
            if rows:
                value = self._projection_value(rows[0])
                if value not in (None, ""):
                    values[column] = normalize_email(str(value)) if column == "business_email" else str(value)
        if not values:
            return
        old_email = normalize_email(str(contact["business_email"] or ""))
        new_email = values.get("business_email", old_email)
        # Preserve exact-email operational safety history. A correction changes
        # the recipient identity, but cannot erase a prior bounce/DNC state.
        safety_status = str(contact["status"] or "active")
        safety_email_status = str(contact["email_status"] or "UNKNOWN")
        if safety_status.upper() in {"BOUNCED", "DO_NOT_CONTACT", "SUPPRESSED", "INVALID"}:
            projected_status = safety_status
        else:
            projected_status = safety_status
        projected_email_status = safety_email_status if safety_email_status.upper() in {"BOUNCED", "INVALID", "DO_NOT_CONTACT", "SUPPRESSED"} and new_email == old_email else ("VALID" if new_email else "UNKNOWN")
        metadata = json.loads(contact["custom_fields_json"] or "{}")
        metadata["projection_source"] = "contact_observations"
        self.db.execute("UPDATE contacts SET name=?,role=?,business_email=?,custom_fields_json=?,status=?,email_status=? WHERE id=?", (
            values.get("name", contact["name"]), values.get("role", contact["role"]), new_email,
            json_dumps(metadata), projected_status, projected_email_status, contact["id"],
        ))
        if new_email != old_email:
            self.db.audit("Contact Email Projection Corrected", campaign_id, "contact", contact["id"], {"old_email": old_email, "new_email": new_email})

    def _rebuild_research_projection(self, campaign_id: str, company_id: str) -> None:
        """Rebuild one Campaign Company current projection from active provenance.

        Identity, observations, campaign projection, and immutable audit are
        deliberately separate.  User source chains are corrections, while a
        disagreement with an independent source is retained as ``CONFLICT``
        without preserving a stale previous value as the active projection.
        """
        fields = self.db.fetchall("SELECT DISTINCT field_name FROM research_observations WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        for item in fields:
            field = str(item["field_name"])
            observations = self._active_observations_for_projection(campaign_id, company_id, field, prefer_user=True)
            if not observations:
                self.db.execute("UPDATE research_results SET value_json=NULL,confidence=0,status='RETRACTED',researched_at=? WHERE campaign_id=? AND company_id=? AND field_name=?", (utc_now(), campaign_id, company_id, field))
                continue
            chosen = observations[0]
            user_values = {str(row["value_json"] or "") for row in observations if self._is_user_source(row["source_type"])}
            provider_values = {str(row["value_json"] or "") for row in observations if not self._is_user_source(row["source_type"])}
            # Successive user facts are a correction chain, not a conflict. Any
            # incompatible independent fact remains reviewable.
            conflict = (bool(user_values and provider_values and any(value not in user_values for value in provider_values))
                        or (not user_values and len(provider_values) > 1))
            if conflict:
                status = "CONFLICT"
                # An independent/provider fact remains the visible current
                # evidence for ordinary research fields while the conflicting
                # user assertion remains active, auditable, and blocks silent
                # use via CONFLICT. Geography is a user correction chain and
                # must continue to use the latest user boundary observation.
                if field != "Geography Boundary":
                    provider = next((row for row in observations if not self._is_user_source(row["source_type"])), None)
                    if provider is not None:
                        chosen = provider
            elif field not in {"Geography Boundary", "Qualification Evidence"} and self._is_user_source(chosen["source_type"]):
                status = "uploaded" if str(chosen["source_type"]) == "USER_UPLOAD" else str(chosen["status"] or "PROVIDED")
            else:
                status = str(chosen["status"] or "complete")
            self.db.execute("""INSERT INTO research_results(campaign_id,company_id,field_name,value_json,confidence,status,researched_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(campaign_id,company_id,field_name) DO UPDATE SET
                value_json=excluded.value_json,confidence=excluded.confidence,status=excluded.status,researched_at=excluded.researched_at""",
                (campaign_id, company_id, field, chosen["value_json"], chosen["confidence"], status, utc_now()))

        cc = self.db.fetchone("SELECT * FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        company = self.db.fetchone("SELECT * FROM companies WHERE id=?", (company_id,))
        boundary_rows = self._active_observations_for_projection(campaign_id, company_id, "Geography Boundary", prefer_user=True)
        if not cc or not company:
            return
        if not boundary_rows:
            geo, reason, matched, failed = GEOGRAPHY_UNVERIFIED, "GEOGRAPHY_UNVERIFIED_AFTER_SOURCE_REMOVAL", {}, ""
            lead = self._lead_from_geography_projection(company, {})
        else:
            payload = self._projection_value(boundary_rows[0])
            lead = self._lead_from_geography_projection(company, payload if isinstance(payload, dict) else {})
            result = validate_lead_geography(self._config(campaign_id).to_dict(), lead)
            annotate_lead(lead, result)
            geo, reason, matched, failed = result.status, result.reason, result.matched_scope or {}, result.failed_level

        state = CampaignState.DISCOVERED if geo != GEOGRAPHY_UNVERIFIED else CampaignState.HUMAN_REVIEW
        # Geography is a campaign-scoped projection: never overwrite another
        # campaign's validated location through the shared company identity row.
        self.db.execute("""UPDATE campaign_contacts SET
            geography_status=?,geography_reason=?,geography_matched_scope_json=?,geography_failed_level=?,
            projected_country=?,projected_admin_level_1=?,projected_admin_level_2=?,projected_city=?,
            projected_country_code=?,projected_admin_level_1_code=?,projected_admin_level_2_code=?,projected_city_code=?,
            projected_geography_entity_id=?,projected_normalized_geography_json=?,current_state=?,updated_at=?
            WHERE campaign_id=? AND company_id=?""", (
            geo, reason, json_dumps(matched), failed, lead.country, lead.admin_level_1, lead.admin_level_2, lead.city,
            lead.country_code, lead.admin_level_1_code, lead.admin_level_2_code, lead.city_code,
            lead.geography_entity_id, json_dumps(lead.normalized_geography or {}), state, utc_now(), campaign_id, company_id,
        ))
        # Legacy company columns are retained as a compatibility cache only when
        # this identity belongs to one campaign; shared identities must not leak
        # a campaign-specific correction into another campaign.
        memberships = self.db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE company_id=?", (company_id,))
        if int(memberships["n"] or 0) <= 1:
            self._apply_company_identity_projection(campaign_id, company_id)
            self.db.execute("UPDATE companies SET country=?,admin_level_1=?,admin_level_2=?,city=?,country_code=?,admin_level_1_code=?,admin_level_2_code=?,city_code=?,geography_entity_id=?,geography_status=?,geography_validation_reason=?,geography_matched_scope_json=?,geography_failed_level=?,normalized_geography_json=? WHERE id=?", (
                lead.country, lead.admin_level_1, lead.admin_level_2, lead.city, lead.country_code, lead.admin_level_1_code,
                lead.admin_level_2_code, lead.city_code, lead.geography_entity_id, geo, reason, json_dumps(matched), failed,
                json_dumps(lead.normalized_geography or {}), company_id,
            ))
        self._rebuild_contact_projection(campaign_id, company_id)
        self._requalify_company(campaign_id, company_id)
        self._invalidate_production_approval(campaign_id, "research_projection_rebuilt")

    def undo_research_import(self, campaign_id: str, job_id: str, *, reason: str = "Undo import") -> dict[str, Any]:
        """Atomically retract one user import and rebuild every affected projection."""
        with self.db.transaction():
            return self._undo_research_import(campaign_id, job_id, reason=reason)

    def _undo_research_import(self, campaign_id: str, job_id: str, *, reason: str = "Undo import") -> dict[str, Any]:
        job = self.db.fetchone("SELECT * FROM research_jobs WHERE id=? AND campaign_id=?", (job_id, campaign_id))
        if not job or job["job_type"] not in {"USER_UPLOAD", "MANUAL_ADD"}:
            raise ValueError("Only user upload or manual-add results can be undone.")
        if job["retracted_at"]:
            return {"job_id": job_id, "undone": 0, "already_undone": True}
        links = self.db.fetchall("SELECT company_id,source_type FROM research_job_companies WHERE job_id=? AND active=1", (job_id,))
        now = utc_now()
        self.db.execute("UPDATE research_observations SET retracted_at=?,retracted_reason=?,status='RETRACTED_BY_USER' WHERE job_id=? AND retracted_at IS NULL", (now, reason, job_id))
        self.db.execute("UPDATE contact_observations SET retracted_at=?,retracted_reason=? WHERE job_id=? AND retracted_at IS NULL", (now, reason, job_id))
        self.db.execute("UPDATE research_job_companies SET active=0,retracted_at=?,retracted_reason=? WHERE job_id=?", (now, reason, job_id))
        removed_company_ids: list[str] = []
        for link in links:
            company_id = str(link["company_id"])
            self._refresh_source_activity(campaign_id, company_id)
            self._rebuild_research_projection(campaign_id, company_id)
            remaining = self.db.fetchone("SELECT 1 FROM company_research_sources WHERE campaign_id=? AND company_id=? AND active=1 LIMIT 1", (campaign_id, company_id))
            if not remaining:
                removed_company_ids.append(company_id)
        removed = len(removed_company_ids)
        # Remove companies that no longer have active source contributions in
        # one set-based update.  Undoing one import therefore produces only one
        # production-approval invalidation, even if many rows leave the table.
        if removed_company_ids:
            placeholders = ",".join("?" for _ in removed_company_ids)
            self.db.execute(f"UPDATE campaign_contacts SET removed_at=?,removed_reason=?,removed_source='USER',purge_at=?,purged_at=NULL,updated_at=? WHERE campaign_id=? AND removed_at IS NULL AND company_id IN ({placeholders})", (now, "All source contributions were undone", self._retention_deadline(now), now, campaign_id, *removed_company_ids))
        self.db.execute("UPDATE research_jobs SET status='RETRACTED_BY_USER',retracted_at=?,retracted_reason=?,purge_at=?,purged_at=NULL,finished_at=? WHERE id=?", (now, reason, self._retention_deadline(now), now, job_id))
        self._invalidate_production_approval(campaign_id, "research_import_undone")
        self.db.audit("Research Import Undone", campaign_id, "research_job", job_id, {"companies_removed_from_active_workspace": removed, "history_preserved": True})
        return {"job_id": job_id, "undone": len(links), "removed": removed, "history_preserved": True}

    def restore_research_import(self, campaign_id: str, job_id: str) -> dict[str, Any]:
        """Atomically restore one retained import and its derived projections."""
        with self.db.transaction():
            return self._restore_research_import(campaign_id, job_id)

    def _restore_research_import(self, campaign_id: str, job_id: str) -> dict[str, Any]:
        job = self.db.fetchone("SELECT * FROM research_jobs WHERE id=? AND campaign_id=?", (job_id, campaign_id))
        if not job or not job["retracted_at"]:
            raise ValueError("This import is not in Trash.")
        deadline = job["purge_at"] or self._retention_deadline(job["retracted_at"])
        if job["purged_at"] or self._is_expired(deadline, datetime.now(UTC)):
            raise ValueError("This import has been permanently purged and cannot be restored.")
        now = utc_now()
        self.db.execute("UPDATE research_observations SET retracted_at=NULL,retracted_reason=NULL,status=CASE WHEN source_type IN ('USER_UPLOAD','MANUAL_ADD','MANUAL_CORRECTION','MANUAL_EDIT') THEN 'PROVIDED' ELSE status END WHERE job_id=?", (job_id,))
        self.db.execute("UPDATE contact_observations SET retracted_at=NULL,retracted_reason=NULL WHERE job_id=?", (job_id,))
        self.db.execute("UPDATE research_job_companies SET active=1,retracted_at=NULL,retracted_reason=NULL WHERE job_id=?", (job_id,))
        links = self.db.fetchall("SELECT company_id FROM research_job_companies WHERE job_id=?", (job_id,))
        for link in links:
            company_id = str(link["company_id"])
            self._refresh_source_activity(campaign_id, company_id)
            self._rebuild_research_projection(campaign_id, company_id)
            self.db.execute("UPDATE campaign_contacts SET removed_at=NULL,removed_reason=NULL,removed_source=NULL,purge_at=NULL,purged_at=NULL,updated_at=? WHERE campaign_id=? AND company_id=? AND purged_at IS NULL", (now, campaign_id, company_id))
        self.db.execute("UPDATE research_jobs SET status='COMPLETED',retracted_at=NULL,retracted_reason=NULL,purge_at=NULL,purged_at=NULL,finished_at=? WHERE id=?", (now, job_id))
        self._invalidate_production_approval(campaign_id, "research_import_restored")
        self.db.audit("Research Import Restored", campaign_id, "research_job", job_id, {"companies": len(links)})
        return {"job_id": job_id, "restored": len(links)}

    def _record_company_source(self, campaign_id: str, company_id: str, source_type: str, source_file: str = "", job_id: str | None = None) -> None:
        now = utc_now()
        self.db.execute("""INSERT INTO company_research_sources(campaign_id,company_id,source_type,first_seen_at,last_seen_at,source_file,active)
            VALUES(?,?,?,?,?,?,1) ON CONFLICT(campaign_id,company_id,source_type) DO UPDATE SET last_seen_at=excluded.last_seen_at,
            source_file=COALESCE(excluded.source_file,company_research_sources.source_file), active=1, retracted_at=NULL, retracted_reason=NULL""",
            (campaign_id, company_id, source_type, now, now, source_file or None))
        if job_id:
            self.db.execute("""INSERT INTO research_job_companies(job_id,campaign_id,company_id,source_type,active,created_at)
                VALUES(?,?,?,?,1,?) ON CONFLICT(job_id,company_id,source_type) DO UPDATE SET active=1,retracted_at=NULL,retracted_reason=NULL""",
                (job_id, campaign_id, company_id, source_type, now))

    def _begin_research_state(self, campaign_id: str, target: str, details: dict[str, Any] | None = None) -> str:
        current = self.campaign(campaign_id)["status"]
        if current == CampaignState.NEW and target == CampaignState.DISCOVERING:
            self._set_campaign_state(campaign_id, target, details)
        elif current in {CampaignState.DISCOVERED, CampaignState.QUALIFYING, CampaignState.RESEARCH_AMBIGUOUS} and target == CampaignState.RESEARCHING:
            self._set_campaign_state(campaign_id, target, details)
        return current

    def _finish_research_state(self, campaign_id: str, target: str, details: dict[str, Any] | None = None) -> None:
        current = self.campaign(campaign_id)["status"]
        if current == CampaignState.DISCOVERING and target == CampaignState.DISCOVERED:
            self._set_campaign_state(campaign_id, target, details)
        elif current == CampaignState.RESEARCHING and target == CampaignState.RESEARCHED:
            self._set_campaign_state(campaign_id, target, details)

    def _set_provider_scope(self, provider: Any, campaign_id: str, company_id: str | None = None) -> None:
        setter = getattr(provider, "set_scope", None)
        if setter:
            setter(campaign_id, company_id)

    # ----- bounded deterministic public-web research (Phase 7B-3) -----
    _WEB_MAX_QUERIES = 3
    _WEB_MAX_RESULTS_PER_QUERY = 5
    _WEB_MAX_PAGES_PER_COMPANY = 3  # homepage plus two explicit relevant links
    _WEB_RELEVANT_LINK = re.compile(r"(?:contact|about|team|staff|leadership|management|our[-_ ]?people)", re.IGNORECASE)
    _WEB_PERSON = re.compile(r"\b([A-Z][a-z]+(?:[-'][A-Z][a-z]+)?\s+[A-Z][a-z]+(?:[-'][A-Z][a-z]+)?)\b")

    @staticmethod
    def _web_text(value: Any, limit: int = 220) -> str:
        return " ".join(str(value or "").split())[:limit].strip()

    def _automatic_web_queries(self, config: dict[str, Any]) -> list[WebSearchRequest]:
        """Build a small stable query set from the saved Campaign target brief.

        This never asks for a second target form, never expands by pagination, and
        deliberately limits scope to three queries with five results each.
        """
        customer = self._web_text(config.get("customer_type") or config.get("icp_description"), 120)
        if not customer:
            customer = "business"
        role = self._web_text(config.get("target_recipient_role"), 80)
        locations = [self._web_text(value, 80) for value in [*(config.get("cities") or []), *(config.get("admin_level_2") or []), *(config.get("admin_level_1") or []), config.get("country")] if self._web_text(value, 80)]
        # Preserve first-seen target hierarchy while suppressing duplicate text.
        locations = list(dict.fromkeys(locations))[:2] or [""]
        queries: list[WebSearchRequest] = []
        for location in locations:
            phrase = " ".join(part for part in (customer, location, role) if part)
            queries.append(WebSearchRequest(query=phrase, country=self._web_text(config.get("country"), 80), location=location, max_results=self._WEB_MAX_RESULTS_PER_QUERY))
            if len(queries) >= self._WEB_MAX_QUERIES:
                break
        include = next((self._web_text(item, 70) for item in config.get("include_conditions", []) if self._web_text(item, 70)), "")
        if include and len(queries) < self._WEB_MAX_QUERIES:
            phrase = " ".join(part for part in (customer, include, self._web_text(config.get("country"), 80), role) if part)
            if phrase and phrase not in {item.query for item in queries}:
                queries.append(WebSearchRequest(query=phrase, country=self._web_text(config.get("country"), 80), location=self._web_text(config.get("country"), 80), max_results=self._WEB_MAX_RESULTS_PER_QUERY))
        return queries

    @staticmethod
    def _web_homepage(url: str) -> str:
        parts = urlsplit(str(url or ""))
        if not parts.scheme or not parts.netloc:
            return ""
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), "/", "", ""))

    def _web_relevant_links(self, homepage: str, page: Any) -> list[str]:
        """Return at most two explicit same-site contact/about/team pages."""
        home = urlsplit(homepage)
        hostname = (home.hostname or "").lower().removeprefix("www.")
        selected: list[str] = []
        for link in getattr(page, "links", ()):
            raw = str(getattr(link, "url", "") or "")
            try:
                parts = urlsplit(raw)
            except ValueError:
                continue
            link_host = (parts.hostname or "").lower().removeprefix("www.")
            evidence = f"{getattr(link, 'text', '')} {parts.path}"
            if parts.scheme.lower() not in {"http", "https"} or not link_host or link_host != hostname:
                continue
            if not self._WEB_RELEVANT_LINK.search(evidence):
                continue
            normalized = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))
            if normalized != homepage and normalized not in selected:
                selected.append(normalized)
            if len(selected) >= self._WEB_MAX_PAGES_PER_COMPANY - 1:
                break
        return selected

    @staticmethod
    def _company_name_from_page(page: Any, homepage: str) -> str:
        title = " ".join(str(getattr(page, "title", "") or "").split())
        if title:
            # Titles normally use a first segment for the organisation name. Do
            # not interpret arbitrary page prose as a legal identity.
            candidate = re.split(r"\s+(?:\||—|–|-)\s+", title, maxsplit=1)[0].strip()
            if len(candidate) >= 2 and len(candidate) <= 120:
                return candidate
        host = (urlsplit(homepage).hostname or "").lower().removeprefix("www.").split(".", 1)[0]
        return host.replace("-", " ").title() if host else ""

    def _web_location_from_evidence(self, config: dict[str, Any], text: str) -> dict[str, str]:
        """Extract only explicit campaign-location terms; validation stays offline."""
        haystack = str(text or "").casefold()
        result = {"country": "", "admin_level_1": "", "admin_level_2": "", "city": ""}
        for field in ("country", "admin_level_1", "admin_level_2", "city"):
            values = [config.get("country")] if field == "country" else []
            # Legacy field names: admin level selections and cities are lists.
            if field == "admin_level_1":
                values = list(config.get("admin_level_1", []) or [])
            elif field == "admin_level_2":
                values = list(config.get("admin_level_2", []) or [])
            elif field == "city":
                values = list(config.get("cities", []) or [])
            for value in values:
                clean = self._web_text(value, 100)
                aliases = [clean]
                if field == "country" and clean.casefold() == "united states":
                    aliases.extend(["united states", "usa", "u.s.", "u.s.a."])
                if clean and any(alias.casefold() in haystack for alias in aliases if alias):
                    result[field] = clean
                    break
        return result

    def _web_contact_from_evidence(self, pages: list[Any], target_role: str) -> tuple[str, str, str]:
        """Use public email evidence; name/role require a strict nearby statement.

        A public address is eligible only when extracted by the safe fetcher
        (visible text or ``mailto``).  When a target role is requested, inspect
        every such address rather than stopping at the first generic inbox: a
        later Team/Contact page can contain the only clear person/role evidence.
        """
        candidates: list[tuple[str, Any, Any]] = []
        seen: set[str] = set()
        for page in pages:
            for evidence in tuple(getattr(page, "emails", ()) or ()):
                email = normalize_email(str(getattr(evidence, "email", "") or ""))
                if email and email not in seen:
                    seen.add(email)
                    candidates.append((email, page, evidence))
        if not candidates:
            return "", "", ""
        fallback_email = candidates[0][0]
        if not target_role:
            return "", "", fallback_email
        role_key = target_role.casefold()
        for email, page, evidence in candidates:
            text = str(getattr(page, "visible_text", "") or "")
            nearby_parts: list[str] = []
            for match in re.finditer(re.escape(email), text, flags=re.IGNORECASE):
                nearby_parts.append(text[max(0, match.start() - 220):match.end() + 120])
            # A mailto URL may not be rendered as visible text. Its parsed
            # evidence snippet is still an extracted public page statement, not
            # an inferred/guessed address, and can support a strict role match.
            snippet = str(getattr(evidence, "snippet", "") or "")
            if snippet:
                nearby_parts.append(snippet)
            for nearby in nearby_parts:
                if role_key not in nearby.casefold():
                    continue
                person = self._WEB_PERSON.search(nearby)
                if person:
                    return person.group(1), target_role, email
        return "", "", fallback_email

    def _web_suppression_reason(self, campaign_id: str, config: dict[str, Any], company_name: str, homepage: str, email: str) -> str | None:
        lists = list(config.get("no_go_list_ids") or [])
        blocked, reason = self.suppression.blocked(campaign_id, "", company_name, lists)
        if blocked:
            return reason
        domain = self._canonical_domain(homepage)
        if domain:
            blocked, reason = self.suppression.blocked(campaign_id, f"x@{domain}", company_name, lists)
            if blocked:
                return reason
        if email:
            blocked, reason = self.suppression.blocked(campaign_id, email, company_name, lists)
            if blocked:
                return reason
        return None

    def automatic_web_research(self, campaign_id: str, *, job_id: str | None = None) -> dict[str, Any]:
        """Run the non-AI, bounded public-web research pipeline.

        Search responses are evidence only. A company is added only after a
        safe fetch successfully produces a deterministic webpage observation.
        This method does not draft, route, or send email.
        """
        capability = self.automatic_research_capability()
        if not capability.get("ready") or self.web_search is None or self.web_fetcher is None:
            raise ValueError("Automatic Research Setup Required — safe search/fetch orchestration is unavailable.")
        campaign = self.campaign(campaign_id)
        config = campaign["config"]
        original_state = self._begin_research_state(campaign_id, CampaignState.DISCOVERING, {"source": "WEB_RESEARCH"})
        if job_id is None:
            job_id = self._start_research_job(campaign_id, "WEB_RESEARCH", {"continue": original_state != CampaignState.NEW})
        else:
            queued = self.db.fetchone("SELECT job_type FROM research_jobs WHERE id=? AND campaign_id=?", (job_id, campaign_id))
            if not queued or queued["job_type"] != "WEB_RESEARCH":
                raise ValueError("Invalid Automatic Research job")
            self.db.execute("UPDATE research_jobs SET status='RUNNING',error=NULL WHERE id=?", (job_id,))

        counts: Counter[str] = Counter()
        queries = self._automatic_web_queries(config)
        search_evidence: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        seen_domains: set[str] = set()
        try:
            for request in queries:
                response = self.web_search.search(request)
                if not getattr(response, "ok", False):
                    counts["search_failures"] += 1
                    continue
                for result in tuple(getattr(response, "results", ()) or ()):
                    url = self._web_homepage(str(getattr(result, "url", "") or ""))
                    if not url or url in seen_urls:
                        counts["duplicates"] += 1
                        continue
                    seen_urls.add(url)
                    counts["search_results"] += 1
                    search_evidence.append({"url": url, "title": self._web_text(getattr(result, "title", ""), 160), "query": request.query})

            for source in search_evidence:
                homepage = source["url"]
                domain = self._canonical_domain(homepage)
                if domain in seen_domains:
                    counts["duplicates"] += 1
                    continue
                primary = self.web_fetcher.fetch(homepage)
                if not getattr(primary, "ok", False) or not getattr(primary, "parsed_page", None):
                    counts["fetch_failures"] += 1
                    continue
                pages = [primary.parsed_page]
                for link in self._web_relevant_links(homepage, primary.parsed_page):
                    if len(pages) >= self._WEB_MAX_PAGES_PER_COMPANY:
                        break
                    fetched = self.web_fetcher.fetch(link)
                    if getattr(fetched, "ok", False) and getattr(fetched, "parsed_page", None):
                        pages.append(fetched.parsed_page)
                    else:
                        counts["fetch_failures"] += 1
                counts["pages_fetched"] += len(pages)
                name = self._company_name_from_page(pages[0], homepage)
                if not name:
                    counts["insufficient_evidence"] += 1
                    continue
                text = " ".join(str(getattr(page, "visible_text", "") or "") for page in pages)
                location = self._web_location_from_evidence(config, text)
                contact_name, contact_role, email = self._web_contact_from_evidence(pages, self._web_text(config.get("target_recipient_role"), 80))
                suppression_reason = self._web_suppression_reason(campaign_id, config, name, homepage, email)
                if suppression_reason:
                    counts["suppressed"] += 1
                    continue
                lead = Lead(
                    external_id=f"web-{hashlib.sha256(homepage.encode('utf-8')).hexdigest()[:16]}", company_name=name,
                    website=homepage, country=location["country"], admin_level_1=location["admin_level_1"],
                    admin_level_2=location["admin_level_2"], city=location["city"], customer_type=self._web_text(config.get("customer_type"), 120),
                    description=self._web_text(text, 1200), source_urls=[homepage, *[str(getattr(page, "source_url", "")) for page in pages[1:]]],
                    contact_name=contact_name, contact_role=contact_role, business_email=email,
                )
                geography_result = validate_lead_geography(config, lead)
                annotate_lead(lead, geography_result)
                qualification, reason, confidence = self._qualify(lead, config)
                # Missing public address or a requested role without unambiguous
                # page evidence is a review condition, never a qualified lead.
                review_reason = ""
                if not email:
                    review_reason = "NO_PUBLIC_EMAIL_EVIDENCE"
                    counts["no_public_email"] += 1
                elif config.get("target_recipient_role") and not contact_name:
                    review_reason = "TARGET_ROLE_CONTACT_AMBIGUOUS"
                    counts["ambiguous_contact"] += 1
                if geography_result.status == OUTSIDE_GEOGRAPHY:
                    stored_status, final_reason, final_confidence = "excluded", geography_result.reason, 1.0
                    counts["excluded"] += 1
                elif geography_result.status == GEOGRAPHY_UNVERIFIED:
                    stored_status, final_reason, final_confidence = "needs_review", geography_result.reason, 0.0
                    counts["needs_review"] += 1
                elif review_reason:
                    stored_status, final_reason, final_confidence = "needs_review", review_reason, 0.0
                    counts["needs_review"] += 1
                else:
                    stored_status, final_reason, final_confidence = self._stored_qualification_status(qualification), reason, confidence
                    counts["qualified" if stored_status == "qualified" else "needs_review" if stored_status == "needs_review" else "excluded"] += 1
                identity = self.resolve_company_identity(lead)
                if identity.get("decision") in {"CONFLICT", "POSSIBLE_MATCH"}:
                    self._record_identity_conflict(campaign_id, lead, identity, job_id=job_id, source_type="WEB_RESEARCH")
                    counts["identity_conflicts"] += 1
                    counts["needs_review"] += 1
                    continue
                prior = identity.get("company") if identity.get("decision") == "MATCH" else None
                company_id = self._upsert_company_contact(campaign_id, lead, stored_status, final_reason, final_confidence, source_type="WEB_RESEARCH", job_id=job_id)
                self._upsert_uploaded_contact(campaign_id, company_id, lead, source_type="WEB_RESEARCH", job_id=job_id)
                seen_domains.add(domain)
                counts["companies_found"] += 1
                if prior:
                    counts["duplicates"] += 1
                if email:
                    counts["contacts_found"] += 1
                page_sources = [{"url": str(getattr(page, "source_url", "")), "title": self._web_text(getattr(page, "title", ""), 160), "query": source["query"]} for page in pages]
                self._persist_research_result(campaign_id, company_id, "Search Result", {"url": homepage, "title": source["title"], "query": source["query"]}, confidence=0.7, status="evidence", sources=[source], query=source["query"], source_type="WEB_RESEARCH", job_id=job_id)
                self._persist_research_result(campaign_id, company_id, "Web Page Evidence", {"pages_fetched": len(pages), "urls": [item["url"] for item in page_sources]}, confidence=0.8, status="verified_public", sources=page_sources, query=source["query"], source_type="WEB_RESEARCH", job_id=job_id)
                self._persist_research_result(campaign_id, company_id, "Company Description", lead.description, confidence=0.7, status="verified_public", sources=page_sources, query=source["query"], source_type="WEB_RESEARCH", job_id=job_id)
                self._persist_research_result(campaign_id, company_id, "Public Email Evidence", {"email": email or None, "outcome": "PUBLIC_EMAIL_FOUND" if email else "NO_PUBLIC_EMAIL"}, confidence=0.8 if email else 0.0, status="verified_public" if email else "ambiguous", sources=page_sources, query=source["query"], source_type="WEB_RESEARCH", job_id=job_id)
                self._persist_research_result(campaign_id, company_id, "Geography Boundary", geography_result.to_dict(), confidence=1.0 if geography_result.status != GEOGRAPHY_UNVERIFIED else 0.0, status="complete" if geography_result.status == IN_SCOPE else "ambiguous", sources=page_sources, query=source["query"], source_type="WEB_RESEARCH", job_id=job_id)
                self._persist_research_result(campaign_id, company_id, "Qualification Evidence", {"status": qualification, "reason": reason, "final_status": stored_status, "final_reason": final_reason}, confidence=final_confidence, status="complete" if stored_status == "qualified" else "ambiguous", sources=page_sources, query=source["query"], source_type="WEB_RESEARCH", job_id=job_id)
                # This pipeline has already calculated its final gate above.
                # In particular, lack of a public address or an ambiguous
                # requested-role contact is a durable Needs Review condition.
                # _requalify_company intentionally evaluates only business and
                # geography evidence, so calling it here would incorrectly
                # overwrite either contact-evidence gate with Qualified.

            coverage = {"provider": getattr(self.web_search, "provider_name", self.web_search.__class__.__name__), "pipeline": "search_safe_fetch_evidence", "queries": [request.query for request in queries], "candidate": counts["search_results"], "search_results": counts["search_results"], "pages_fetched": counts["pages_fetched"], "companies_found": counts["companies_found"], "contacts_found": counts["contacts_found"], "qualified": counts["qualified"], "needs_review": counts["needs_review"], "excluded": counts["excluded"], "no_public_email": counts["no_public_email"], "duplicates": counts["duplicates"], "suppressed": counts["suppressed"], "identity_conflicts": counts["identity_conflicts"], "fetch_failures": counts["fetch_failures"], "search_failures": counts["search_failures"], "coverage_note": "Bounded public-web research fetches only a homepage plus explicit contact/about/team links. Search snippets never create leads."}
            self._finish_research_job(job_id, processed=counts["search_results"], imported=counts["companies_found"], duplicates=counts["duplicates"], details=coverage)
            self._finish_research_state(campaign_id, CampaignState.DISCOVERED, coverage)
            self.db.audit("Automatic Web Research Completed", campaign_id, "research_job", job_id, coverage)
            return {"job_id": job_id, **coverage}
        except Exception as exc:
            friendly = self._web_text(str(exc), 300) or "Automatic Research could not complete."
            self._finish_research_job(job_id, status="FAILED", processed=counts["search_results"], imported=counts["companies_found"], duplicates=counts["duplicates"], error=friendly, details={"action": "WEB_RESEARCH", "fetch_failures": counts["fetch_failures"], "search_failures": counts["search_failures"]})
            raise

    def discover(self, campaign_id: str, *, job_id: str | None = None) -> dict[str, Any]:
        """Run additive Agent discovery.  A later run never clears earlier leads."""
        campaign = self.campaign(campaign_id)
        config = campaign["config"]
        original_state = self._begin_research_state(campaign_id, CampaignState.DISCOVERING, {"source": "AGENT_DISCOVERY"})
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        if job_id is None:
            job_id = self._start_research_job(campaign_id, "AGENT_DISCOVERY", {"continue": original_state != CampaignState.NEW})
        else:
            queued = self.db.fetchone("SELECT job_type FROM research_jobs WHERE id=? AND campaign_id=?", (job_id, campaign_id))
            if not queued or queued["job_type"] != "AGENT_DISCOVERY":
                raise ValueError("Invalid Agent discovery job")
            self.db.execute("UPDATE research_jobs SET status='RUNNING',error=NULL WHERE id=?", (job_id,))
        self.db.execute("INSERT INTO lead_discovery_runs(id,campaign_id,status,started_at,coverage_json) VALUES(?,?,?,?,?)", (run_id, campaign_id, "running", utc_now(), json_dumps({"job_id": job_id})))
        counts = Counter()
        try:
            self._set_provider_scope(self.search, campaign_id)
            leads = self.search.discover(config)
            seen: set[tuple[str, ...]] = set()
            for lead in leads:
                counts["candidate"] += 1
                geography_result = validate_lead_geography(config, lead)
                annotate_lead(lead, geography_result)
                canonical_domain = self._canonical_domain(lead.website)
                geography_key = (lead.country.lower(), lead.admin_level_1.lower(), lead.admin_level_2.lower(), lead.city.lower())
                key = ("domain", canonical_domain, *geography_key) if canonical_domain else ("name", self._normalize_name(lead.company_name), *geography_key)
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
                    stored_status = self._stored_qualification_status(status)
                identity = self.resolve_company_identity(lead)
                prior = identity.get("company") if identity.get("decision") == "MATCH" else None
                allow_distinct = False
                if identity.get("decision") in {"CONFLICT", "POSSIBLE_MATCH"}:
                    # Discovery results can legitimately share a franchise or
                    # umbrella-domain while representing distinct locations.
                    # Keep the records separate when their verified location
                    # differs; same-location ambiguity is retained for review
                    # rather than causing the whole discovery job to fail.
                    existing = identity.get("company")
                    if identity.get("decision") == "CONFLICT" and existing is not None and not self._same_geography(existing, lead):
                        allow_distinct = True
                    else:
                        self._record_identity_conflict(campaign_id, lead, identity, job_id=job_id, source_type="AGENT_DISCOVERY")
                        counts["needs_review"] += 1
                        continue
                company_id = self._upsert_company_contact(
                    campaign_id, lead, stored_status, reason, confidence,
                    source_type="AGENT_DISCOVERY", job_id=job_id,
                    allow_distinct=allow_distinct,
                )
                if prior:
                    counts["duplicate"] += 1
                evidence = [{"url": url, "title": "Discovery evidence", "query": query} for url in lead.source_urls]
                self._persist_research_result(campaign_id, company_id, "Geography Boundary", geography_result.to_dict(), confidence=1.0 if geography_result.status != GEOGRAPHY_UNVERIFIED else 0.0, status="complete" if geography_result.status == IN_SCOPE else "ambiguous", sources=evidence, query=query, source_type="AGENT_DISCOVERY", job_id=job_id)
                self._persist_research_result(campaign_id, company_id, "Qualification Evidence", {"status": status, "reason": reason}, confidence=confidence, status="complete" if status == "QUALIFIED" else "ambiguous", sources=evidence, query=query, source_type="AGENT_DISCOVERY", job_id=job_id)
                self._rebuild_research_projection(campaign_id, company_id)
                if geography_result.status == GEOGRAPHY_UNVERIFIED or status in {"UNCERTAIN", "NEEDS_REVIEW"}:
                    counts["needs_review"] += 1
                    self.db.audit("Lead Needs Review", campaign_id, "company", company_id, {"reason": reason, "confidence": confidence, "geography_status": geography_result.status})
                elif status != "QUALIFIED":
                    counts["excluded"] += 1
                    self.db.audit("Lead Excluded Geography" if geography_result.status == OUTSIDE_GEOGRAPHY else "Lead Excluded", campaign_id, "company", company_id, {"reason": reason, "geography_status": geography_result.status})
                else:
                    counts["qualified"] += 1
                    self.db.audit("Lead Qualified", campaign_id, "company", company_id, {"company": lead.company_name, "reason": reason, "confidence": confidence, "geography_status": geography_result.status})
            for source in getattr(self.search, "queries", []):
                self.db.execute("INSERT INTO lead_discovery_sources(run_id,search_query,search_region,source,result_count) VALUES(?,?,?,?,?)", (run_id, source["query"], source.get("region"), source.get("source"), counts["candidate"]))
            provider_coverage = getattr(self.search, "last_coverage", {})
            coverage = {"regions": config.get("admin_level_1") or ["entire country"], "queries": getattr(self.search, "queries", []), "candidate": counts["candidate"], "qualified": counts["qualified"], "excluded": counts["excluded"], "duplicate": counts["duplicate"], "needs_review": counts["needs_review"], "coverage_note": "Coverage is source- and query-dependent; the system does not claim complete market coverage.", **provider_coverage}
            self.db.execute("UPDATE lead_discovery_runs SET status='completed',finished_at=?,candidate_count=?,qualified_count=?,excluded_count=?,duplicate_count=?,needs_review_count=?,coverage_json=? WHERE id=?", (utc_now(), counts["candidate"], counts["qualified"], counts["excluded"], counts["duplicate"], counts["needs_review"], json_dumps(coverage), run_id))
            self._finish_research_job(job_id, processed=counts["candidate"], imported=counts["candidate"] - counts["duplicate"], duplicates=counts["duplicate"], details=coverage)
            self._finish_research_state(campaign_id, CampaignState.DISCOVERED, coverage)
            return {"run_id": run_id, "job_id": job_id, **coverage}
        except Exception as exc:
            self.db.execute("UPDATE lead_discovery_runs SET status='failed',finished_at=? WHERE id=?", (utc_now(), run_id))
            self._finish_research_job(job_id, status="FAILED", processed=counts["candidate"], duplicates=counts["duplicate"], error=str(exc), details={"action": "AGENT_DISCOVERY"})
            raise

    @staticmethod
    def _normalize_name(value: str) -> str:
        """Normalize a legal business name without treating a domain as identity."""
        folded = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii").lower()
        tokens = re.findall(r"[a-z0-9]+", folded)
        legal_suffixes = {
            "ltd", "limited", "llc", "inc", "incorporated", "corp", "corporation", "co", "company",
            "plc", "lp", "llp", "gmbh", "sarl", "sa", "bv", "pte", "oy", "ab", "ag",
        }
        while tokens and tokens[-1] in legal_suffixes:
            tokens.pop()
        return "".join(tokens)

    @staticmethod
    def _canonical_domain(url: str) -> str:
        value = (url or "").lower().strip()
        value = value.removeprefix("https://").removeprefix("http://").split("/", 1)[0]
        return value.removeprefix("www.")

    @staticmethod
    def _same_geography(row: Any, lead: Lead) -> bool:
        return all(
            str(row[key] or "").strip().casefold() == str(value or "").strip().casefold()
            for key, value in (
                ("country", lead.country), ("admin_level_1", lead.admin_level_1),
                ("admin_level_2", lead.admin_level_2), ("city", lead.city),
            )
        )

    def resolve_company_identity(self, lead: Lead) -> dict[str, Any]:
        """Make the only allowed company auto-merge decision.

        ``MATCH`` is safe to upsert.  ``POSSIBLE_MATCH`` and ``CONFLICT`` are
        deliberately non-merging review states; a shared domain with materially
        different legal names is an explicit ``IDENTITY_CONFLICT``.
        """
        normalized_name = self._normalize_name(lead.company_name)
        domain = self._canonical_domain(lead.website)
        external_id = str(lead.external_id or "").strip()
        # Import row numbers are source-local bookkeeping, not a stable global
        # identity key.  Treating ``upload-2`` as cross-campaign identity was
        # a false-conflict path between unrelated files.
        stable_external_id = external_id if external_id and not re.fullmatch(r"upload-\d+", external_id, flags=re.IGNORECASE) else ""
        all_rows = self.db.fetchall("SELECT * FROM companies")
        domain_rows = [row for row in all_rows if domain and self._canonical_domain(str(row["website"] or "")) == domain]
        if stable_external_id:
            external_rows = [row for row in all_rows if str(row["external_id"] or "").strip() == stable_external_id]
            if len(external_rows) == 1:
                candidate = external_rows[0]
                candidate_name = self._normalize_name(str(candidate["company_name"] or ""))
                if normalized_name and candidate_name and candidate_name != normalized_name:
                    return {"decision": "CONFLICT", "company": candidate, "reason": "EXTERNAL_ID_NAME_CONFLICT"}
                return {"decision": "MATCH", "company": candidate, "reason": "EXTERNAL_ID_MATCH"}
        if domain_rows:
            same_name = next((row for row in domain_rows if normalized_name and self._normalize_name(str(row["company_name"] or "")) == normalized_name), None)
            if same_name:
                return {"decision": "MATCH", "company": same_name, "reason": "NAME_AND_DOMAIN_MATCH"}
            if normalized_name and any(self._normalize_name(str(row["company_name"] or "")) for row in domain_rows):
                return {"decision": "CONFLICT", "company": domain_rows[0], "reason": "DOMAIN_NAME_CONFLICT"}
            return {"decision": "POSSIBLE_MATCH", "company": domain_rows[0], "reason": "DOMAIN_ONLY_MATCH"}
        if normalized_name:
            name_rows = [row for row in all_rows if self._normalize_name(str(row["company_name"] or "")) == normalized_name]
            same_geo = next((row for row in name_rows if self._same_geography(row, lead)), None)
            if same_geo:
                return {"decision": "MATCH", "company": same_geo, "reason": "NAME_AND_GEOGRAPHY_MATCH"}
            if name_rows:
                return {"decision": "POSSIBLE_MATCH", "company": name_rows[0], "reason": "NAME_ONLY_MATCH"}
        return {"decision": "DISTINCT", "company": None, "reason": "NO_COMPATIBLE_IDENTITY"}

    def _record_identity_conflict(self, campaign_id: str, lead: Lead, decision: dict[str, Any], *, job_id: str | None = None, source_type: str = "USER_UPLOAD") -> str:
        existing = decision.get("company")
        conflict_id = f"ic-{uuid.uuid4().hex[:12]}"
        payload = {
            "source_type": source_type, "incoming": {
                "external_id": lead.external_id, "company_name": lead.company_name, "website": lead.website,
                "country": lead.country, "admin_level_1": lead.admin_level_1, "admin_level_2": lead.admin_level_2, "city": lead.city,
            },
            "existing_company_id": str(existing["id"]) if existing else None,
            "reason": decision.get("reason"),
        }
        self.db.execute("INSERT INTO identity_conflicts(id,campaign_id,job_id,existing_company_id,incoming_company_name,incoming_website,incoming_external_id,decision,reason,payload_json,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            conflict_id, campaign_id, job_id, existing["id"] if existing else None, lead.company_name, lead.website,
            lead.external_id, "IDENTITY_CONFLICT", str(decision.get("reason") or "IDENTITY_CONFLICT"), json_dumps(payload), "OPEN", utc_now(),
        ))
        self.db.audit("Company Identity Conflict", campaign_id, "identity_conflict", conflict_id, payload)
        return conflict_id

    @staticmethod
    def _qualification_status_key(value: Any) -> str:
        """Normalize legacy and current qualification values for gate checks."""
        raw = str(value or "").strip().upper().replace(" ", "_")
        return {
            "QUALIFIED": "qualified",
            "EXCLUDED": "disqualified",
            "DISQUALIFIED": "disqualified",
            "UNCERTAIN": "needs_review",
            "NEEDS_REVIEW": "needs_review",
        }.get(raw, "needs_review")

    @classmethod
    def _stored_qualification_status(cls, value: Any) -> str:
        """Persist canonical new decisions while retaining old explicit states."""
        raw = str(value or "").strip().upper().replace(" ", "_")
        if raw == "QUALIFIED":
            return "qualified"
        if raw == "DISQUALIFIED":
            return "disqualified"
        if raw == "NEEDS_REVIEW":
            return "needs_review"
        # Old provider fixtures and historic databases still use these values.
        return {"EXCLUDED": "excluded", "UNCERTAIN": "uncertain"}.get(raw, "needs_review")

    @staticmethod
    def _qualification_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, dict):
            return " ".join(CampaignEngine._qualification_text(item) for item in value.values())
        if isinstance(value, (list, tuple, set)):
            return " ".join(CampaignEngine._qualification_text(item) for item in value)
        return str(value)

    @staticmethod
    def _qualification_field_key(field_name: Any) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(field_name or "").lower()).strip()

    def _qualification_decision(self, config: dict[str, Any], evidence_rows: list[dict[str, Any]]) -> tuple[str, str, float, dict[str, Any]]:
        """Evaluate fit from explicit business facts, never from geography/contact data.

        Only business-type / ICP evidence is considered.  Company names, websites,
        contacts and email addresses are deliberately absent from this evaluator so
        an uploaded record cannot become qualified merely because it is reachable.
        """
        customer_type = str(config.get("customer_type") or "").strip()
        customer_key = customer_type.lower()
        include = [str(item).strip().lower() for item in config.get("include_conditions", []) if str(item).strip()]
        exclude = [str(item).strip().lower() for item in config.get("exclude_conditions", []) if str(item).strip()]
        business_fields = {
            "business type", "company type", "business category", "primary business",
            "industry classification", "customer type",
        }
        relevant_fields = business_fields | {
            "industry", "company summary", "company description", "description",
            "icp fit", "qualification evidence", "target customer evidence",
        }
        relevant: list[dict[str, Any]] = []
        declared: list[dict[str, Any]] = []
        for row in evidence_rows:
            field = self._qualification_field_key(row.get("field_name"))
            if field not in relevant_fields:
                continue
            value = row.get("value")
            if field == "qualification evidence" and isinstance(value, dict):
                declared.append(row)
                continue
            text = self._qualification_text(value).strip()
            if text and text.lower() not in {"unknown", "n a", "na", "none"}:
                relevant.append({**row, "field_key": field, "text": text})

        evidence_summary = {
            "customer_type": customer_type,
            "icp_description": str(config.get("icp_description") or ""),
            "include_conditions": include,
            "exclude_conditions": exclude,
            "facts": [
                {"field": str(row.get("field_name") or ""), "value": row.get("text", ""),
                 "source_type": str(row.get("source_type") or ""), "source_url": str(row.get("source_url") or ""),
                 "status": str(row.get("status") or ""), "confidence": float(row.get("confidence") or 0.0)}
                for row in relevant[:12]
            ],
        }
        searchable = " ".join(row["text"].lower() for row in relevant)
        for term in exclude:
            if term and term in searchable:
                evidence_summary["decision_basis"] = "exclude_condition"
                return "DISQUALIFIED", f"EXCLUDE_CONDITION_MATCH: {term}", 0.95, evidence_summary

        # A direct business-category statement which differs from the campaign's
        # Customer Type is a real mismatch, unlike a missing/ambiguous field.
        for row in relevant:
            if row["field_key"] in business_fields and customer_key and customer_key not in row["text"].lower():
                evidence_summary["decision_basis"] = "customer_type_mismatch"
                evidence_summary["mismatch_fact"] = {"field": row.get("field_name"), "value": row["text"]}
                return "DISQUALIFIED", "CUSTOMER_TYPE_MISMATCH", 0.98, evidence_summary

        # A discovery provider can explicitly mark an otherwise plausible
        # candidate as uncertain; preserve that review gate instead of turning
        # descriptive text into an implicit qualification.
        for row in declared:
            payload = row.get("value") if isinstance(row.get("value"), dict) else {}
            raw = str(payload.get("status") or "").upper().replace(" ", "_")
            source_type = str(row.get("source_type") or "")
            source_status = str(row.get("status") or "").upper()
            credible = source_type in {"AGENT_DISCOVERY", "AGENT_ENRICHMENT", "MANUAL_EDIT"} or source_status in {"VERIFIED_PUBLIC", "SUPPORTED"} or bool(row.get("source_url"))
            if raw in {"UNCERTAIN", "NEEDS_REVIEW"} and credible:
                evidence_summary["decision_basis"] = "structured_review_required"
                return "NEEDS_REVIEW", str(payload.get("reason") or "QUALIFICATION_REQUIRES_REVIEW"), float(row.get("confidence") or 0.0), evidence_summary

        positive = bool(customer_key and customer_key in searchable)
        include_missing = [term for term in include if term not in searchable]
        if positive and not include_missing:
            evidence_summary["decision_basis"] = "explicit_business_type_evidence"
            return "QUALIFIED", f"Explicit evidence matches Customer Type: {customer_type}.", 0.9, evidence_summary

        # A provider/manual structured qualification may supplement explicit facts,
        # but user uploads never manufacture one.  Its own provenance must be
        # visible and the campaign's exclude/mismatch checks above still win.
        for row in declared:
            payload = row.get("value") if isinstance(row.get("value"), dict) else {}
            raw = str(payload.get("status") or "").upper().replace(" ", "_")
            reason = str(payload.get("reason") or "").strip()
            source_type = str(row.get("source_type") or "")
            source_status = str(row.get("status") or "").upper()
            credible = source_type in {"AGENT_DISCOVERY", "AGENT_ENRICHMENT", "MANUAL_EDIT"} or source_status in {"VERIFIED_PUBLIC", "SUPPORTED"} or bool(row.get("source_url"))
            if raw in {"DISQUALIFIED", "EXCLUDED"} and credible:
                evidence_summary["decision_basis"] = "structured_disqualification"
                return "DISQUALIFIED", reason or "QUALIFICATION_EVIDENCE_DISQUALIFIED", float(row.get("confidence") or 0.9), evidence_summary
            if raw == "QUALIFIED" and credible and not include_missing:
                evidence_summary["decision_basis"] = "structured_qualification_evidence"
                return "QUALIFIED", reason or f"Verified evidence matches Customer Type: {customer_type}.", float(row.get("confidence") or 0.9), evidence_summary

        if include_missing and positive:
            reason = "Insufficient evidence that this company satisfies include criteria: " + ", ".join(include_missing) + "."
        else:
            reason = f"Insufficient evidence that this company matches Customer Type: {customer_type}."
        evidence_summary["decision_basis"] = "insufficient_evidence"
        return "NEEDS_REVIEW", reason, 0.0, evidence_summary

    def _lead_qualification_evidence(self, lead: Lead) -> list[dict[str, Any]]:
        """Convert only business facts supplied with a lead into evaluation facts."""
        rows: list[dict[str, Any]] = []
        if str(lead.description or "").strip():
            rows.append({"field_name": "Company Description", "value": lead.description, "source_type": "LEAD_INPUT", "status": "PROVIDED", "confidence": 0.7})
        for field_name, value in (lead.custom_fields or {}).items():
            rows.append({"field_name": str(field_name), "value": value, "source_type": "LEAD_INPUT", "status": "PROVIDED", "confidence": 0.7})
        return rows

    def _qualify(self, lead: Lead, config: dict[str, Any]) -> tuple[str, str, float]:
        """Return an evidence-based discovery decision; geography is not evidence."""
        status, reason, confidence, _evidence = self._qualification_decision(config, self._lead_qualification_evidence(lead))
        raw = str(lead.qualification_status or "").upper().replace(" ", "_")
        if raw:
            # Explicit structured provider output can qualify only after campaign
            # mismatch/exclude checks above have passed.
            if status == "DISQUALIFIED":
                return status, reason, confidence
            if raw == "QUALIFIED":
                return "QUALIFIED", lead.qualification_reason or reason, float(lead.qualification_confidence or confidence or 0.8)
            if raw in {"EXCLUDED", "DISQUALIFIED"}:
                return raw, lead.qualification_reason or "QUALIFICATION_EVIDENCE_DISQUALIFIED", float(lead.qualification_confidence or 0.95)
            if raw in {"UNCERTAIN", "NEEDS_REVIEW"}:
                return raw, lead.qualification_reason or reason, float(lead.qualification_confidence or 0.0)
        return status, reason, confidence

    def _requalify_company(self, campaign_id: str, company_id: str) -> tuple[str, str, float]:
        """Recalculate a company's independent Qualification Gate from active facts."""
        company = self.db.fetchone("SELECT * FROM companies WHERE id=?", (company_id,))
        contact = self.db.fetchone("SELECT * FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if not company or not contact:
            return "needs_review", "Company is not in this Campaign.", 0.0
        geo = str(contact["geography_status"] or company["geography_status"] or GEOGRAPHY_UNVERIFIED)
        geo_reason = str(contact["geography_reason"] or company["geography_validation_reason"] or "GEOGRAPHY_NOT_VALIDATED")
        observations: list[dict[str, Any]] = []
        for row in self.db.fetchall("SELECT * FROM research_observations WHERE campaign_id=? AND company_id=? AND retracted_at IS NULL ORDER BY observed_at DESC,id DESC", (campaign_id, company_id)):
            try:
                value = json.loads(row["value_json"] or "null")
            except json.JSONDecodeError:
                value = row["value_json"]
            observations.append({**dict(row), "value": value})
        if geo == OUTSIDE_GEOGRAPHY:
            status, reason, confidence = "excluded", geo_reason, 1.0
            evidence = {"decision_basis": "geography_boundary", "geography_status": geo, "geography_reason": geo_reason, "facts": []}
        elif geo != IN_SCOPE:
            status, reason, confidence = "needs_review", geo_reason, 0.0
            evidence = {"decision_basis": "geography_unverified", "geography_status": geo, "geography_reason": geo_reason, "facts": []}
        else:
            decision, reason, confidence, evidence = self._qualification_decision(self._config(campaign_id).to_dict(), observations)
            status = self._stored_qualification_status(decision)
        now = utc_now()
        state = CampaignState.HUMAN_REVIEW if self._qualification_status_key(status) == "needs_review" or geo == GEOGRAPHY_UNVERIFIED else CampaignState.DISCOVERED
        self.db.execute("UPDATE campaign_contacts SET qualification_status=?,exclusion_reason=?,qualification_reason=?,qualification_confidence=?,qualification_evidence_json=?,qualification_updated_at=?,current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (
            status, reason if self._qualification_status_key(status) == "disqualified" else None, reason, confidence,
            json_dumps(evidence), now, state, now, campaign_id, company_id,
        ))
        return status, reason, confidence

    def requalify_campaign(self, campaign_id: str, *, reason: str = "campaign_qualification_updated") -> int:
        """Recalculate active Company Qualification after target/rule changes."""
        rows = self.db.fetchall("SELECT company_id FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (campaign_id,))
        for row in rows:
            self._requalify_company(campaign_id, str(row["company_id"]))
        if rows:
            self._invalidate_production_approval(campaign_id, reason)
        return len(rows)

    def update_campaign_qualification_config(self, campaign_id: str, **changes: Any) -> dict[str, Any]:
        """Persist Customer Type/ICP/include/exclude edits and requalify all leads."""
        allowed = {"customer_type", "icp_description", "include_conditions", "exclude_conditions"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError("Unsupported qualification config fields: " + ", ".join(sorted(unknown)))
        campaign = self.campaign(campaign_id)
        config = CampaignConfig.from_dict(campaign["config"])
        changed = False
        for field, value in changes.items():
            if field in {"include_conditions", "exclude_conditions"}:
                value = [str(item).strip() for item in (value or []) if str(item).strip()]
            else:
                value = str(value or "").strip()
            if getattr(config, field) != value:
                setattr(config, field, value)
                changed = True
        if not changed:
            return {"campaign_id": campaign_id, "changed": False, "requalified": 0}
        config_json = json_dumps(config.to_dict())
        now = utc_now()
        self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (config_json, now, campaign_id))
        self.db.execute("INSERT INTO campaign_config_snapshots(campaign_id,config_json,created_at) VALUES(?,?,?)", (campaign_id, config_json, now))
        requalified = self.requalify_campaign(campaign_id, reason="campaign_qualification_config_changed")
        self.db.audit("Campaign Qualification Config Updated", campaign_id, "campaign", campaign_id, {"fields": sorted(changes), "requalified": requalified})
        return {"campaign_id": campaign_id, "changed": True, "requalified": requalified}

    def _find_existing_company(self, lead: Lead):
        """Backward-compatible safe-match accessor used by legacy callers."""
        decision = self.resolve_company_identity(lead)
        return decision.get("company") if decision["decision"] == "MATCH" else None

    @staticmethod
    def _prefer(existing: str | None, incoming: str | None) -> str | None:
        return existing if str(existing or "").strip() else incoming

    def _upsert_company_contact(self, campaign_id: str, lead: Lead, status: str, qualification_reason: str | None,
                                qualification_confidence: float = 0.0, *, source_type: str = "AGENT_DISCOVERY",
                                source_file: str = "", job_id: str | None = None,
                                allow_distinct: bool = False) -> str:
        decision = self.resolve_company_identity(lead)
        if allow_distinct and decision["decision"] in {"CONFLICT", "POSSIBLE_MATCH"}:
            # Explicitly limited to discovery's different-location branch.
            # Never use this escape hatch for user upload/manual mutations.
            decision = {"decision": "DISTINCT", "company": None, "reason": "DISCOVERY_DISTINCT_LOCATION"}
        if decision["decision"] not in {"MATCH", "DISTINCT"}:
            raise ValueError(f"Unsafe company upsert requires an explicit identity resolution: {decision['decision']}")
        existing = decision.get("company")
        company_id = existing["id"] if existing else f"co-{uuid.uuid4().hex[:12]}"
        geo_status = lead.geography_status or GEOGRAPHY_UNVERIFIED
        geo_reason = lead.geography_validation_reason or "GEOGRAPHY_NOT_VALIDATED"
        geo_scope = json_dumps(lead.geography_matched_scope or {})
        normalized = lead.normalized_geography or {}
        shared_identity = bool(existing and self.db.fetchone("SELECT 1 FROM campaign_contacts WHERE company_id=? AND campaign_id<>? LIMIT 1", (existing["id"], campaign_id)))
        if not existing:
            self.db.execute("INSERT INTO companies(id,external_id,company_name,website,country,admin_level_1,city,customer_type,description,custom_fields_json,source_urls_json,country_code,admin_level_1_code,admin_level_2,admin_level_2_code,city_code,geography_entity_id,geography_status,geography_validation_reason,geography_failed_level,geography_matched_scope_json,normalized_geography_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (company_id, lead.external_id, lead.company_name, lead.website, lead.country, lead.admin_level_1, lead.city, lead.customer_type, lead.description, json_dumps(lead.custom_fields), json_dumps(lead.source_urls), lead.country_code, lead.admin_level_1_code, lead.admin_level_2, lead.admin_level_2_code, lead.city_code, lead.geography_entity_id, geo_status, geo_reason, lead.geography_failed_level, geo_scope, json_dumps(normalized), utc_now()))
            self.db.audit("Lead Discovered", campaign_id, "company", company_id, {"company": lead.company_name, "source_urls": lead.source_urls, "geography_status": geo_status, "source_type": source_type})
        else:
            existing_urls = json.loads(existing["source_urls_json"] or "[]")
            merged_urls = list(dict.fromkeys([*existing_urls, *lead.source_urls]))
            user_source = self._is_user_source(source_type)
            # Explicit operator corrections replace the old mutable projection.
            # Provider facts supplement blank fields, but never silently replace a
            # newer user-supplied geography correction.
            incoming_values = {
                "website": lead.website, "country": lead.country, "admin_level_1": lead.admin_level_1,
                "admin_level_2": lead.admin_level_2, "city": lead.city, "country_code": lead.country_code,
                "admin_level_1_code": lead.admin_level_1_code, "admin_level_2_code": lead.admin_level_2_code,
                "city_code": lead.city_code, "geography_entity_id": lead.geography_entity_id,
                "geography_status": geo_status, "geography_validation_reason": geo_reason,
                "geography_failed_level": lead.geography_failed_level, "geography_matched_scope_json": geo_scope,
                "normalized_geography_json": json_dumps(normalized),
            }
            def value(name: str) -> Any:
                incoming = incoming_values.get(name)
                old = existing[name]
                if user_source and not shared_identity and name in {"country", "admin_level_1", "admin_level_2", "city", "country_code", "admin_level_1_code", "admin_level_2_code", "city_code", "geography_entity_id", "geography_status", "geography_validation_reason", "geography_failed_level", "geography_matched_scope_json", "normalized_geography_json"}:
                    return incoming
                return self._prefer(old, incoming)
            old_custom = json.loads(existing["custom_fields_json"] or "{}")
            merged_custom = {**old_custom, **{k: v for k, v in lead.custom_fields.items() if k not in old_custom or user_source}}
            self.db.execute("UPDATE companies SET website=?,country=?,admin_level_1=?,admin_level_2=?,city=?,customer_type=?,description=?,custom_fields_json=?,source_urls_json=?,country_code=?,admin_level_1_code=?,admin_level_2_code=?,city_code=?,geography_entity_id=?,geography_status=?,geography_validation_reason=?,geography_failed_level=?,geography_matched_scope_json=?,normalized_geography_json=? WHERE id=?", (
                value("website"), value("country"), value("admin_level_1"), value("admin_level_2"), value("city"),
                self._prefer(existing["customer_type"], lead.customer_type), self._prefer(existing["description"], lead.description),
                json_dumps(merged_custom), json_dumps(merged_urls), value("country_code"), value("admin_level_1_code"),
                value("admin_level_2_code"), value("city_code"), value("geography_entity_id"), value("geography_status"),
                value("geography_validation_reason"), value("geography_failed_level"), value("geography_matched_scope_json"),
                value("normalized_geography_json"), company_id))
            # Derivative geography is campaign-scoped.  Keep the incoming
            # decision for this membership even when the global compatibility
            # cache belongs to another campaign.
            geo_status, geo_reason, geo_scope = lead.geography_status or GEOGRAPHY_UNVERIFIED, lead.geography_validation_reason or "GEOGRAPHY_NOT_VALIDATED", json_dumps(lead.geography_matched_scope or {})
        self._record_company_source(campaign_id, company_id, source_type, source_file, job_id)
        # Agent identity facts need provenance too; otherwise a later user
        # correction could never fall back to the prior value after Undo.
        if source_type in {"AGENT_DISCOVERY", "AGENT_ENRICHMENT", "WEB_RESEARCH"}:
            for field_name, value in (("Company Name", lead.company_name), ("Official Website", lead.website), ("Customer Type", lead.customer_type), ("Company Description", lead.description)):
                if str(value or "").strip() and not self.db.fetchone("SELECT 1 FROM research_observations WHERE campaign_id=? AND company_id=? AND field_name=? AND source_type=? AND retracted_at IS NULL LIMIT 1", (campaign_id, company_id, field_name, source_type)):
                    self._persist_research_result(campaign_id, company_id, field_name, value, confidence=0.8, status="complete", sources=None, query="company identity", source_type=source_type, source_file=source_file, job_id=job_id)
        current_state = CampaignState.HUMAN_REVIEW if geo_status == GEOGRAPHY_UNVERIFIED else CampaignState.DISCOVERED
        stored_status = self._stored_qualification_status(status)
        cc = self.db.fetchone("SELECT * FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if cc:
            # New facts always require a fresh qualification calculation.  Keeping
            # an old `qualified` value here was the stale-decision path that let
            # enrichment/import merges bypass the independent qualification gate.
            self.db.execute("""UPDATE campaign_contacts SET qualification_status=?,exclusion_reason=?,qualification_reason=?,qualification_confidence=?,
                geography_status=?,geography_reason=?,geography_matched_scope_json=?,geography_failed_level=?,
                projected_country=?,projected_admin_level_1=?,projected_admin_level_2=?,projected_city=?,
                projected_country_code=?,projected_admin_level_1_code=?,projected_admin_level_2_code=?,projected_city_code=?,
                projected_geography_entity_id=?,projected_normalized_geography_json=?,current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?""", (
                stored_status, qualification_reason if self._qualification_status_key(stored_status) == "disqualified" else None,
                qualification_reason, qualification_confidence, geo_status, geo_reason, geo_scope, lead.geography_failed_level,
                lead.country, lead.admin_level_1, lead.admin_level_2, lead.city, lead.country_code, lead.admin_level_1_code,
                lead.admin_level_2_code, lead.city_code, lead.geography_entity_id, json_dumps(lead.normalized_geography or {}),
                current_state, utc_now(), campaign_id, company_id))
        else:
            self.db.execute("""INSERT INTO campaign_contacts(campaign_id,company_id,qualification_status,exclusion_reason,qualification_reason,
                qualification_confidence,current_state,first_seen_at,geography_status,geography_reason,geography_matched_scope_json,
                geography_failed_level,projected_country,projected_admin_level_1,projected_admin_level_2,projected_city,
                projected_country_code,projected_admin_level_1_code,projected_admin_level_2_code,projected_city_code,
                projected_geography_entity_id,projected_normalized_geography_json,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                campaign_id, company_id, stored_status, qualification_reason if self._qualification_status_key(stored_status) == "disqualified" else None,
                qualification_reason, qualification_confidence, current_state, utc_now(), geo_status, geo_reason, geo_scope,
                lead.geography_failed_level, lead.country, lead.admin_level_1, lead.admin_level_2, lead.city, lead.country_code,
                lead.admin_level_1_code, lead.admin_level_2_code, lead.city_code, lead.geography_entity_id,
                json_dumps(lead.normalized_geography or {}), utc_now()))
        return company_id

    def _assert_company_in_scope(self, campaign_id: str, company_id: str) -> None:
        row = self.db.fetchone("SELECT cc.geography_status,cc.geography_reason AS geography_validation_reason FROM campaign_contacts cc WHERE cc.campaign_id=? AND cc.company_id=?", (campaign_id, company_id))
        if not row or row["geography_status"] != IN_SCOPE:
            raise ValueError(f"Geography boundary blocks outreach eligibility: {row['geography_status'] if row else 'UNKNOWN'}")

    def _persist_research_result(self, campaign_id: str, company_id: str, field_name: str, value: Any, *,
                                 confidence: float = 0.0, status: str = "complete", sources: list[dict[str, str]] | None = None,
                                 query: str = "", source_type: str = "AGENT_ENRICHMENT", source_file: str = "",
                                 job_id: str | None = None) -> int:
        """Store immutable provenance observations and a backward-compatible current projection.

        Different values never silently replace an existing projection: both are
        retained in ``research_observations`` and the projection becomes CONFLICT.
        """
        value_json = json_dumps(value)
        existing = self.db.fetchone("SELECT * FROM research_results WHERE campaign_id=? AND company_id=? AND field_name=?", (campaign_id, company_id, field_name))
        conflict = bool(existing and existing["value_json"] != value_json and value not in (None, "", "Unknown"))
        observation_status = "PROVIDED" if source_type in {"USER_UPLOAD", "MANUAL_ADD", "MANUAL_EDIT"} else status
        for source in sources or [{}]:
            url = str(source.get("url", "")).strip()
            self.db.execute("INSERT INTO research_observations(campaign_id,company_id,field_name,value_json,source_type,source_url,source_file,source_title,query,confidence,status,job_id,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (campaign_id, company_id, field_name, value_json, source_type, url or None, source_file or None, source.get("title") or None, source.get("query") or query, confidence, observation_status, job_id, utc_now()))
        if not existing:
            self.db.execute("INSERT INTO research_results(campaign_id,company_id,field_name,value_json,confidence,status,researched_at) VALUES(?,?,?,?,?,?,?)", (campaign_id, company_id, field_name, value_json, confidence, status, utc_now()))
        elif conflict:
            self.db.execute("UPDATE research_results SET status=?,researched_at=? WHERE id=?", ("CONFLICT", utc_now(), existing["id"]))
        else:
            self.db.execute("UPDATE research_results SET value_json=?,confidence=?,status=?,researched_at=? WHERE id=?", (value_json, confidence, status, utc_now(), existing["id"]))
        result = self.db.fetchone("SELECT id FROM research_results WHERE campaign_id=? AND company_id=? AND field_name=?", (campaign_id, company_id, field_name))
        result_id = int(result["id"])
        for source in sources or []:
            url = str(source.get("url", "")).strip()
            if url.startswith(("https://", "http://")):
                self.db.execute("INSERT INTO research_sources(research_result_id,url,source_title,query,retrieved_at) VALUES(?,?,?,?,?)", (result_id, url, source.get("title") or "", source.get("query") or query, utc_now()))
        return result_id

    def _record_contact_observation(self, campaign_id: str, contact_id: str, field_name: str, value: Any, *, source_type: str, job_id: str | None = None, note: str = "") -> None:
        self.db.execute("INSERT INTO contact_observations(campaign_id,contact_id,field_name,value_json,source_type,source_note,job_id,observed_at) VALUES(?,?,?,?,?,?,?,?)", (
            campaign_id, contact_id, field_name, json_dumps(value), source_type, note or None, job_id, utc_now(),
        ))

    def _upsert_uploaded_contact(self, campaign_id: str, company_id: str, lead: Lead, *, source_type: str = "USER_UPLOAD", job_id: str | None = None) -> str | None:
        """Create/update contact identity while recording source-specific facts."""
        if not lead.business_email and not lead.contact_name:
            return None
        scoped_contact = "FROM contacts ct JOIN campaign_contacts cc ON cc.contact_id=ct.id WHERE cc.campaign_id=? AND cc.company_id=?"
        existing = self.db.fetchone(
            f"SELECT ct.* {scoped_contact} AND ct.business_email=?",
            (campaign_id, company_id, normalize_email(lead.business_email)),
        ) if lead.business_email else self.db.fetchone(
            f"SELECT ct.* {scoped_contact} AND lower(COALESCE(ct.name,''))=lower(?)",
            (campaign_id, company_id, lead.contact_name),
        )
        # A same-campaign name match is a correction chain. Do not preserve its
        # old address as an active recipient merely because the email changed.
        if not existing and lead.contact_name:
            existing = self.db.fetchone(
                f"SELECT ct.* {scoped_contact} AND lower(COALESCE(ct.name,''))=lower(?)",
                (campaign_id, company_id, lead.contact_name),
            )
        if existing:
            contact_id = self._ensure_campaign_contact_isolated(campaign_id, company_id, str(existing["id"]))
            existing = self.db.fetchone("SELECT * FROM contacts WHERE id=?", (contact_id,))
        else:
            contact_id = f"ct-{uuid.uuid4().hex[:12]}"
        metadata = json.loads(existing["custom_fields_json"] or "{}") if existing else {}
        metadata["sources"] = list(dict.fromkeys([*(metadata.get("sources") or []), source_type]))
        metadata["source"] = metadata.get("source") or source_type
        email = normalize_email(lead.business_email)
        if existing:
            self.db.execute("UPDATE contacts SET name=?,role=?,business_email=?,custom_fields_json=?,email_status=? WHERE id=?", (
                lead.contact_name or existing["name"], lead.contact_role or existing["role"], email or existing["business_email"],
                json_dumps(metadata), "VALID" if (email or existing["business_email"]) else "UNKNOWN", contact_id,
            ))
        else:
            self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,email_confidence,email_source,email_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                contact_id, company_id, lead.contact_name, lead.contact_role, email, json_dumps(metadata), "active", "UNKNOWN", source_type,
                "VALID" if email else "UNKNOWN", utc_now(),
            ))
        for field_name, value in (("Contact Name", lead.contact_name), ("Contact Role", lead.contact_role), ("Business Email", email)):
            if str(value or "").strip():
                self._record_contact_observation(campaign_id, contact_id, field_name, value, source_type=source_type, job_id=job_id)
        self.db.execute("UPDATE campaign_contacts SET contact_id=?,updated_at=? WHERE campaign_id=? AND company_id=?", (contact_id, utc_now(), campaign_id, company_id))
        return contact_id


    def import_existing_research(self, campaign_id: str, path: str, *, mapping: dict[str, str] | None = None, mode: str = "UPLOAD_ONLY", source_file: str | None = None) -> dict[str, Any]:
        """Add/merge a CSV/XLSX source without replacing any prior source."""
        mode = mode.upper()
        source_file = source_file or os.path.basename(path)
        if mode not in {"UPLOAD_ONLY", "UPLOAD_AND_ENRICH"}:
            raise ValueError("mode must be UPLOAD_ONLY or UPLOAD_AND_ENRICH")
        rows, proposal = load_research(path)
        selected = {**proposal, **(mapping or {})}
        if "company_name" not in selected:
            raise ValueError("A company_name column mapping is required")
        campaign = self.campaign(campaign_id)
        blocked = {CampaignState.DRAFTED, CampaignState.TEST_READY, CampaignState.TEST_SENT, CampaignState.AWAITING_APPROVAL, CampaignState.APPROVED, CampaignState.SENDING, CampaignState.SENT}
        if campaign["status"] in blocked:
            raise ValueError("research sources cannot be changed after outreach drafting or sending begins")
        if not any(str(row.get(selected["company_name"], "") or "").strip() for row in rows):
            raise ValueError("This file has no rows with a company name.")
        original_state = campaign["status"]
        imported = skipped = duplicates = identity_conflicts = new_companies = merged_companies = removed_matches = 0
        # Keep concise, durable reasons for rows that did not enter the active
        # workspace. This makes upload outcomes reviewable instead of silently
        # losing a blank or blocked row.
        row_outcomes: list[dict[str, Any]] = []
        company_ids: list[str] = []
        job_id = ""
        try:
            # Upload imports change many related records (company identity,
            # workspace membership, provenance, job links and campaign state).
            # Keep them in one SQLite transaction so a bad row cannot leave a
            # partial active workspace or a fake completed job.
            with self.db.transaction():
                if original_state == CampaignState.NEW:
                    self._set_campaign_state(campaign_id, CampaignState.DISCOVERING, {"source": "USER_UPLOAD", "mode": mode})
                job_id = self._start_research_job(campaign_id, "USER_UPLOAD", {"file": source_file, "mode": mode})
                config = self._config(campaign_id)
                reverse = {column: canonical for canonical, column in selected.items()}
                for index, row in enumerate(rows, start=2):
                    def get(canonical: str, fallback: str = "") -> str:
                        return str(row.get(selected.get(canonical, ""), fallback) or "").strip()
                    name = get("company_name")
                    if not name:
                        skipped += 1
                        row_outcomes.append({"row": index, "outcome": "SKIPPED", "reason": "Missing Company Name"})
                        continue
                    website = get("official_website")
                    custom = {header: value for header, value in row.items() if header not in reverse and str(value or "").strip()}
                    # Recognized optional research columns are deliberately
                    # retained as existing custom facts. They remain visible in
                    # the research projection while avoiding duplicate columns.
                    for canonical, label in (
                        ("customer_type", "Customer Type"),
                        ("linkedin_contact_page", "LinkedIn / Contact Page"),
                        ("research_evidence", "Research Evidence"),
                        ("source_title", "Source Title"),
                        ("qualification_notes", "Qualification Notes"),
                        ("notes", "Notes"),
                    ):
                        value = get(canonical)
                        if value:
                            custom[label] = value
                    source_urls = [
                        value for value in (website, get("source_url"), get("linkedin_contact_page"))
                        if value.startswith(("https://", "http://"))
                    ]
                    source_urls = list(dict.fromkeys(source_urls))
                    evidence_url = get("source_url") or (source_urls[0] if source_urls else "")
                    source_title = get("source_title") or "User-uploaded row"
                    country, admin1, admin2, city = get("country"), get("admin_level_1"), get("admin_level_2"), get("city")
                    combined_location = get("combined_location")
                    if combined_location:
                        parsed_admin1, parsed_admin2, parsed_city, raw_locality = self._combined_upload_location(country or config.country, combined_location)
                        admin1 = admin1 or parsed_admin1
                        admin2 = admin2 or parsed_admin2
                        city = city or parsed_city
                        # Preserve a non-registry locality string as user evidence
                        # without falsely claiming it is a verified city entity.
                        if raw_locality and not parsed_city:
                            # Preserve a non-registry second path fragment as
                            # evidence.  Once a verified parent geography was
                            # supplied (for example Greater London / Westminster),
                            # it is locality detail rather than an asserted typed
                            # city.  With no verified location at all, retain it
                            # as city input so validation remains unverified.
                            if not any((admin1, admin2, city)):
                                city = raw_locality
                            custom["Uploaded locality detail"] = raw_locality
                    legacy_scope_default = False
                    scopes = effective_geography_scopes(config.to_dict())
                    if not any((country, admin1, admin2, city)):
                        if not scopes:
                            country, legacy_scope_default = config.country, True
                        elif len(scopes) == 1 and scopes[0].get("level") == "admin_level_1":
                            country, admin1, legacy_scope_default = config.country, scopes[0].get("name", ""), True
                    lead = Lead(
                        external_id=f"upload-{index}", company_name=name, website=website, country=country,
                        admin_level_1=admin1, admin_level_2=admin2, city=city, customer_type=config.customer_type,
                        description=get("notes") or str(custom.get("Description") or custom.get("Company Description") or ""),
                        source_urls=source_urls,
                        contact_name=get("contact_name") or get("contact_first_name"), contact_role=get("contact_role"), business_email=get("business_email"),
                        custom_fields=custom, country_code=get("country_code") or custom.get("Country Code", ""),
                        admin_level_1_code=get("admin_level_1_code") or custom.get("Admin Level 1 Code", ""),
                        admin_level_2_code=get("admin_level_2_code") or custom.get("Admin Level 2 Code", ""),
                        city_code=get("city_code") or custom.get("City Code", ""),
                    )
                    geography_result = validate_lead_geography(config.to_dict(), lead)
                    annotate_lead(lead, geography_result)
                    if legacy_scope_default:
                        lead.custom_fields = {**lead.custom_fields, "geography_input_policy": "LEGACY_SCOPE_DEFAULT"}
                    if geography_result.status == IN_SCOPE:
                        status, reason, confidence = self._qualify(lead, config.to_dict())
                    elif geography_result.status == OUTSIDE_GEOGRAPHY:
                        status, reason, confidence = "EXCLUDED", geography_result.reason, 1.0
                    else:
                        status, reason, confidence = "UNCERTAIN", geography_result.reason, 0.0
                    identity = self.resolve_company_identity(lead)
                    if identity["decision"] in {"CONFLICT", "POSSIBLE_MATCH"}:
                        # Identity conflicts are a terminal, separately visible
                        # outcome.  They are not also counted as generic skips,
                        # so every processed row has exactly one result class.
                        self._record_identity_conflict(campaign_id, lead, identity, job_id=job_id, source_type="USER_UPLOAD")
                        identity_conflicts += 1
                        row_outcomes.append({"row": index, "outcome": "NEEDS REVIEW", "reason": str(identity.get("reason") or "Possible duplicate or identity conflict")})
                        continue
                    if identity["decision"] == "MATCH":
                        # A Campaign membership is distinct from global Company
                        # identity.  A user-removal must never be undone merely
                        # because the same identity appears in a later upload.
                        membership = self.db.fetchone(
                            "SELECT removed_at,purged_at FROM campaign_contacts WHERE campaign_id=? AND company_id=?",
                            (campaign_id, identity["company"]["id"]),
                        )
                        if membership and membership["removed_at"] and not membership["purged_at"]:
                            removed_matches += 1
                            row_outcomes.append({"row": index, "outcome": "NOT RESTORED", "reason": "Matches a company in Recently Deleted; restore it explicitly before re-adding."})
                            continue
                    company_id = self._upsert_company_contact(campaign_id, lead, self._stored_qualification_status(status), reason, confidence, source_type="USER_UPLOAD", source_file=source_file, job_id=job_id)
                    if identity["decision"] == "MATCH":
                        duplicates += 1
                        merged_companies += 1
                    else:
                        new_companies += 1
                    self._upsert_uploaded_contact(campaign_id, company_id, lead, source_type="USER_UPLOAD", job_id=job_id)
                    boundary_sources = [{"url": evidence_url, "title": source_title, "query": "existing research upload"}] if evidence_url.startswith(("https://", "http://")) else [{}]
                    self._persist_research_result(campaign_id, company_id, "Geography Boundary", self._geography_observation_payload(lead, geography_result), confidence=confidence, status="complete" if geography_result.status == IN_SCOPE else "ambiguous", sources=boundary_sources, query="existing research upload", source_type="USER_UPLOAD", source_file=source_file, job_id=job_id)
                    # Upload provenance records the actual supplied business facts
                    # below.  Do not manufacture a `qualified` evidence fact merely
                    # because geography is in scope.
                    if geography_result.status == IN_SCOPE:
                        # Needs-review records are valid enrichment candidates;
                        # qualification determines later outreach eligibility, not
                        # whether the Agent may collect missing business evidence.
                        company_ids.append(company_id)
                    for header, value in row.items():
                        if not str(value or "").strip():
                            continue
                        canonical = reverse.get(header)
                        field_name = {"company_name": "Company Name", "official_website": "Official Website", "country": "Country", "admin_level_1": "State / Province / Region", "admin_level_2": "Admin Level 2", "city": "City", "contact_name": "Contact Name", "contact_first_name": "Contact First Name", "contact_role": "Contact Role", "business_email": "Business Email", "source_url": "Source URL", "notes": "Notes", "customer_type": "Customer Type", "linkedin_contact_page": "LinkedIn / Contact Page", "research_evidence": "Research Evidence", "source_title": "Source Title", "qualification_notes": "Qualification Notes"}.get(canonical, header)
                        self.db.execute("INSERT OR IGNORE INTO research_fields(campaign_id,field_name,source) VALUES(?,?,?)", (campaign_id, field_name, "USER_UPLOAD"))
                        sources = [{"url": evidence_url, "title": source_title, "query": "existing research upload"}] if evidence_url.startswith(("https://", "http://")) else [{}]
                        self._persist_research_result(campaign_id, company_id, field_name, value, confidence=0.7, status="uploaded", sources=sources, query="existing research upload", source_type="USER_UPLOAD", source_file=source_file, job_id=job_id)
                    self._rebuild_research_projection(campaign_id, company_id)
                    imported += 1
                    review_reason = reason if status in {"UNCERTAIN", "NEEDS_REVIEW", "EXCLUDED"} else "Imported"
                    row_outcomes.append({"row": index, "outcome": "IMPORTED" if review_reason == "Imported" else "NEEDS REVIEW", "reason": review_reason})
                outcome_counts = {
                    "new_companies": new_companies,
                    "merged_existing": merged_companies,
                    "removed_matches": removed_matches,
                    "identity_conflicts": identity_conflicts,
                    "skipped": skipped,
                    "failed": 0,
                }
                outcome_total = sum(outcome_counts.values())
                if outcome_total != len(rows):
                    raise AssertionError(f"Upload result accounting mismatch: processed={len(rows)}, outcomes={outcome_total}")
                coverage = {"provider": "user_upload", "file": source_file, "mode": mode, "rows": len(rows), "processed": len(rows), "imported": imported,
                    "duplicate": duplicates, "new_companies": new_companies, "merged_existing": merged_companies, "updated_facts": imported,
                    "removed_matches": removed_matches, "identity_conflicts": identity_conflicts, "failed": 0,
                    "facts_updated": imported, "geography_revalidated": imported,
                    "needs_review": sum(1 for cid in company_ids if (self.db.fetchone("SELECT qualification_status FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, cid)) or {"qualification_status": ""})["qualification_status"] in {"needs_review", "uncertain"}),
                    "skipped": skipped, "outcomes": outcome_counts, "outcome_total": outcome_total,
                    "outcomes_reconciled": True, "row_outcomes": row_outcomes, "mapping": selected, "job_id": job_id,
                    "coverage_note": "User-provided research was imported; this is not a claim that it was independently verified."}
                self._finish_research_job(job_id, processed=len(rows), imported=imported, duplicates=duplicates, details=coverage)
                if original_state == CampaignState.NEW:
                    self._set_campaign_state(campaign_id, CampaignState.DISCOVERED, coverage)
                    if mode == "UPLOAD_ONLY":
                        self._set_campaign_state(campaign_id, CampaignState.RESEARCHING, {"mode": "UPLOAD_ONLY", "provider_called": False})
                        self._set_campaign_state(campaign_id, CampaignState.RESEARCHED, {"mode": "UPLOAD_ONLY", "provider_called": False})
                self.db.audit("Existing Research Imported", campaign_id, "campaign", campaign_id, coverage)
                result: dict[str, Any] = {**coverage, "mapping_proposal": proposal}
                if mode == "UPLOAD_AND_ENRICH":
                    result["enrichment"] = self.enrich_imported_research(campaign_id, company_ids)
                return result
        except Exception as exc:
            # The transactional job and all of its contributions were rolled
            # back. Keep only a terminal, empty audit job so retries begin from
            # a clean workspace and never inherit ghost records.
            failed_job_id = self._start_research_job(campaign_id, "USER_UPLOAD", {"file": source_file, "mode": mode})
            self._finish_research_job(failed_job_id, status="FAILED", error=str(exc), details={"file": source_file, "mode": mode, "rolled_back": True})
            raise

    def add_manual_lead(self, campaign_id: str, lead: Lead) -> dict[str, Any]:
        """Add one operator-supplied lead through the shared Geography boundary."""
        campaign = self.campaign(campaign_id)
        blocked = {CampaignState.DRAFTED, CampaignState.TEST_READY, CampaignState.TEST_SENT, CampaignState.AWAITING_APPROVAL, CampaignState.APPROVED, CampaignState.SENDING, CampaignState.SENT}
        if campaign["status"] in blocked:
            raise ValueError("manual leads cannot be added after outreach drafting or sending begins")
        original_state = campaign["status"]
        if original_state == CampaignState.NEW:
            self._set_campaign_state(campaign_id, CampaignState.DISCOVERING, {"source": "MANUAL_ADD"})
        job_id = self._start_research_job(campaign_id, "MANUAL_ADD")
        try:
            config = self._config(campaign_id)
            result = validate_lead_geography(config.to_dict(), lead)
            annotate_lead(lead, result)
            if result.status == IN_SCOPE:
                status, reason, confidence = self._qualify(lead, config.to_dict())
            elif result.status == OUTSIDE_GEOGRAPHY:
                status, reason, confidence = "EXCLUDED", result.reason, 1.0
            else:
                status, reason, confidence = "NEEDS_REVIEW", result.reason, 0.0
            company_id = self._upsert_company_contact(campaign_id, lead, self._stored_qualification_status(status), reason, confidence, source_type="MANUAL_ADD", job_id=job_id)
            self._upsert_uploaded_contact(campaign_id, company_id, lead, source_type="MANUAL_ADD", job_id=job_id)
            self._persist_research_result(campaign_id, company_id, "Geography Boundary", self._geography_observation_payload(lead, result), confidence=confidence, status="complete" if result.status == IN_SCOPE else "ambiguous", query="manual add", source_type="MANUAL_ADD", job_id=job_id)
            if str(lead.description or "").strip():
                self._persist_research_result(campaign_id, company_id, "Company Description", lead.description, confidence=0.7, status="PROVIDED", query="manual add", source_type="MANUAL_ADD", job_id=job_id)
            for field_name, value in (lead.custom_fields or {}).items():
                if str(value or "").strip():
                    self._persist_research_result(campaign_id, company_id, str(field_name), value, confidence=0.7, status="PROVIDED", query="manual add", source_type="MANUAL_ADD", job_id=job_id)
            self._rebuild_research_projection(campaign_id, company_id)
            final = self.db.fetchone("SELECT qualification_status,qualification_reason FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
            stored_status = str(final["qualification_status"] if final else self._stored_qualification_status(status))
            self._finish_research_job(job_id, processed=1, imported=1, details={"company_id": company_id, "geography_status": result.status, "qualification_status": stored_status})
            if original_state == CampaignState.NEW:
                self._set_campaign_state(campaign_id, CampaignState.DISCOVERED, {"source": "MANUAL_ADD", "geography_status": result.status})
            self.db.audit("Manual Lead Added", campaign_id, "company", company_id, {"reason": final["qualification_reason"] if final else reason, "geography_status": result.status, "qualification_status": stored_status})
            return {"company_id": company_id, "status": stored_status, "geography": result.to_dict(), "job_id": job_id}
        except Exception as exc:
            self._finish_research_job(job_id, status="FAILED", processed=0, error=str(exc), details={"source": "MANUAL_ADD"})
            raise

    # ----- manual no-AI research and contact maintenance -----
    def _resolve_company(self, campaign_id: str, company: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.removed_at IS NULL AND (c.id=? OR lower(c.company_name)=lower(?))", (campaign_id, company, company))
        if not row:
            raise KeyError(f"Company not found in campaign: {company}")
        return dict(row)

    def list_research(self, campaign_id: str) -> list[dict[str, Any]]:
        rows = self.db.fetchall("SELECT c.id,c.company_name,c.website,COALESCE(cc.projected_country,c.country) AS country,COALESCE(cc.projected_admin_level_1,c.admin_level_1) AS admin_level_1,COALESCE(cc.projected_city,c.city) AS city,cc.geography_status,cc.geography_reason AS geography_validation_reason,cc.qualification_status,cc.current_state,ct.id contact_id,ct.name contact_name,ct.role contact_role,ct.business_email,ct.status contact_status FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? AND cc.removed_at IS NULL ORDER BY c.company_name", (campaign_id,))
        return [dict(row) for row in rows]

    def show_research(self, campaign_id: str, company: str) -> dict[str, Any]:
        """Return the current fact projection together with immutable provenance."""
        item = self._resolve_company(campaign_id, company)
        facts = []
        for row in self.db.fetchall("SELECT * FROM research_results WHERE campaign_id=? AND company_id=? ORDER BY field_name", (campaign_id, item["id"])):
            fact = dict(row)
            fact["value"] = json.loads(fact.pop("value_json"))
            fact["sources"] = [dict(x) for x in self.db.fetchall("SELECT url,source_title,query,retrieved_at FROM research_sources WHERE research_result_id=?", (row["id"],))]
            observations = []
            for observed in self.db.fetchall("SELECT * FROM research_observations WHERE campaign_id=? AND company_id=? AND field_name=? ORDER BY observed_at DESC,id DESC", (campaign_id, item["id"], row["field_name"])):
                observation = dict(observed)
                observation["value"] = json.loads(observation.pop("value_json"))
                observations.append(observation)
            fact["observations"] = observations
            fact["needs_review"] = fact["status"] == "CONFLICT"
            facts.append(fact)
        contacts = [dict(x) for x in self.db.fetchall("SELECT id,name,role,business_email,status,custom_fields_json FROM contacts WHERE company_id=?", (item["id"],))]
        company_sources = [dict(x) for x in self.db.fetchall("SELECT source_type,source_file,first_seen_at,last_seen_at FROM company_research_sources WHERE campaign_id=? AND company_id=? ORDER BY source_type", (campaign_id, item["id"]))]
        return {"company": item, "research": facts, "contacts": contacts, "company_sources": company_sources}

    def edit_research(self, campaign_id: str, company: str, *, field_name: str, value: Any, status: str = "PROVIDED", source_url: str = "", note: str = "") -> dict[str, Any]:
        status = status.upper()
        if status not in {"PROVIDED", "MISSING", "UNKNOWN", "VERIFIED_PUBLIC", "SUPPORTED", "INFERRED"}:
            raise ValueError("research status must be PROVIDED, MISSING, UNKNOWN, VERIFIED_PUBLIC, SUPPORTED, or INFERRED")
        item = self._resolve_company(campaign_id, company)
        value = "" if status in {"MISSING", "UNKNOWN"} and value is None else value
        sources = [{"url": source_url, "title": "Manual user-provided source", "query": "manual edit"}] if source_url else None
        self.db.execute("INSERT OR IGNORE INTO research_fields(campaign_id,field_name,source) VALUES(?,?,?)", (campaign_id, field_name, "manual"))
        self._persist_research_result(campaign_id, item["id"], field_name, value, confidence=1.0 if status == "VERIFIED_PUBLIC" else 0.7 if status in {"PROVIDED", "SUPPORTED"} else 0.0, status=status, sources=sources, query="manual edit", source_type="MANUAL_CORRECTION")
        self._rebuild_research_projection(campaign_id, item["id"])
        self.db.audit("Research Edited", campaign_id, "company", item["id"], {"field": field_name, "status": status, "note": note})
        return {"company_id": item["id"], "field_name": field_name, "status": status}

    def add_contact(self, campaign_id: str, company: str, *, name: str = "", role: str = "", email: str = "", source: str = "USER_PROVIDED", note: str = "") -> str:
        item = self._resolve_company(campaign_id, company)
        contact_id = f"ct-{uuid.uuid4().hex[:12]}"
        metadata = {"source": source, "note": note, "verification_status": "USER_PROVIDED" if source == "USER_PROVIDED" else "UNVERIFIED_PUBLIC"}
        confidence = "VERIFIED_PUBLIC" if source.upper() in {"VERIFIED_PUBLIC", "PUBLIC_BUSINESS_VERIFIED"} else "UNKNOWN"
        self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,email_confidence,email_source,email_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (contact_id, item["id"], name, role, normalize_email(email), json_dumps(metadata), "active", confidence, source, "VALID" if email else "UNKNOWN", utc_now()))
        self.db.execute("UPDATE campaign_contacts SET contact_id=?,updated_at=? WHERE campaign_id=? AND company_id=?", (contact_id, utc_now(), campaign_id, item["id"]))
        observation_source = "MANUAL_CORRECTION" if source.upper() in {"USER_PROVIDED", "MANUAL_ADD", "MANUAL_EDIT", "MANUAL_CORRECTION"} else source.upper()
        for field_name, value in (("Contact Name", name), ("Contact Role", role), ("Business Email", normalize_email(email))):
            if str(value or "").strip():
                self._record_contact_observation(campaign_id, contact_id, field_name, value, source_type=observation_source, note=note)
        self._rebuild_contact_projection(campaign_id, item["id"])
        self._invalidate_production_approval(campaign_id, "contact_added")
        self.db.audit("Contact Added", campaign_id, "contact", contact_id, {"source": source, "email_present": bool(email)})
        return contact_id

    def edit_contact(self, campaign_id: str, contact_id: str, *, name: str | None = None, role: str | None = None, email: str | None = None, status: str | None = None, source: str | None = None, note: str | None = None) -> None:
        row = self.db.fetchone("SELECT ct.*,cc.company_id FROM contacts ct JOIN campaign_contacts cc ON cc.contact_id=ct.id WHERE cc.campaign_id=? AND ct.id=? AND cc.removed_at IS NULL", (campaign_id, contact_id))
        if not row:
            raise KeyError(contact_id)
        contact_id = self._ensure_campaign_contact_isolated(campaign_id, str(row["company_id"]), contact_id)
        row = self.db.fetchone("SELECT * FROM contacts WHERE id=?", (contact_id,))
        if not row:
            raise KeyError(contact_id)
        metadata = json.loads(row["custom_fields_json"] or "{}")
        if source is not None:
            metadata["source"] = source
        if note is not None:
            metadata["note"] = note
        # Safety status is operational state, not a correctable observation.
        if status is not None:
            self.db.execute("UPDATE contacts SET status=? WHERE id=?", (status, contact_id))
        observation_source = "MANUAL_CORRECTION" if not source or source.upper() in {"USER_PROVIDED", "MANUAL_ADD", "MANUAL_EDIT", "MANUAL_CORRECTION"} else source.upper()
        for field_name, value in (("Contact Name", name), ("Contact Role", role), ("Business Email", normalize_email(email) if email is not None else None)):
            if value is not None:
                self._record_contact_observation(campaign_id, contact_id, field_name, value, source_type=observation_source, note=note or "manual contact correction")
        self.db.execute("UPDATE contacts SET custom_fields_json=? WHERE id=?", (json_dumps(metadata), contact_id))
        company = self.db.fetchone("SELECT company_id FROM campaign_contacts WHERE campaign_id=? AND contact_id=?", (campaign_id, contact_id))
        if company:
            self._rebuild_contact_projection(campaign_id, company["company_id"])
        self._invalidate_production_approval(campaign_id, "contact_edited")
        self.db.audit("Contact Edited", campaign_id, "contact", contact_id, {"email_changed": email is not None, "status_changed": status is not None})

    @staticmethod
    def _thread_header_matches(headers: dict[str, Any], known_message_ids: set[str]) -> bool:
        """Match only RFC threading headers; Subject is never a reply identity."""
        def tokens(value: Any) -> set[str]:
            raw = str(value or "")
            found = re.findall(r"<[^<>\s]+>", raw) or raw.split()
            return {item.strip().strip("<>") for item in found if item.strip("<>")}

        known = {item for value in known_message_ids for item in tokens(value)}
        return bool(tokens(headers.get("In-Reply-To")) & known or tokens(headers.get("References")) & known)

    def monitor_inbox(self, campaign_id: str, inbox: Any | None = None, *,
                      checkpoint_uid: str | None = None,
                      persist_checkpoint: bool = True) -> dict[str, Any]:
        """Read only reply threads tied to existing TEST send Message-IDs."""
        config = self._config(campaign_id)
        sender = self.email_account(config.sender_account_id or "") if config.sender_account_id else None
        if not sender or (sender.get("provider") != "fake" and not is_user_supported_email_provider(sender.get("provider"))):
            return {"matched": 0, "processed": [], "scope": "matching test threads only", "read_only": True, "status": "sender_provider_unsupported"}
        mode, test_email, _recipient = self._test_target(config)
        known = {str(row["provider_message_id"]) for row in self.db.fetchall(
            "SELECT provider_message_id FROM outbound_messages WHERE campaign_id=? AND status='test_sent' AND provider_message_id IS NOT NULL",
            (campaign_id,),
        )}
        seen = {str(row["provider_uid"]) for row in self.db.fetchall(
            "SELECT provider_uid FROM inbound_messages WHERE campaign_id=? AND delivery_mode='TEST' AND provider_uid IS NOT NULL", (campaign_id,)
        )}
        if not known:
            return {"matched": 0, "processed": [], "scope": "matching test threads only", "read_only": True, "mode": mode,
                    "checked_successfully": True, "stage_results": {"checkpoint": "PASS", "uid_search": "NOT_TESTED"}}
        stored_checkpoint = self.db.fetchone("SELECT last_processed_uid,provider_cursor FROM mailbox_checkpoints WHERE sender_account_id=?", (config.sender_account_id or "",))
        last_uid = checkpoint_uid if checkpoint_uid is not None else (str(stored_checkpoint["last_processed_uid"]) if stored_checkpoint and stored_checkpoint["last_processed_uid"] else None)
        checkpoint_uidvalidity = str(stored_checkpoint["provider_cursor"]) if stored_checkpoint and stored_checkpoint["provider_cursor"] else None
        if inbox is None:
            fetcher = getattr(self.email, "fetch_test_replies", None)
            if not fetcher:
                raise ReplySyncStageError({"category": "IMAP_CONNECT_FAILED", "reason": "Reply monitoring is unavailable for this sender account.", "stage_results": {}})
            try:
                fetched = fetcher(
                    sender_account_id=config.sender_account_id or "", campaign_id=campaign_id,
                    known_message_ids=known, test_email=test_email, seen_uids=seen,
                    last_uid=last_uid, checkpoint_uidvalidity=checkpoint_uidvalidity,
                )
            except TypeError as exc:
                # Keep hermetic/legacy router fixtures compatible while the
                # authoritative Gmail router receives both cursor values.
                if "checkpoint_uidvalidity" in str(exc):
                    try:
                        fetched = fetcher(
                            sender_account_id=config.sender_account_id or "", campaign_id=campaign_id,
                            known_message_ids=known, test_email=test_email, seen_uids=seen,
                            last_uid=last_uid,
                        )
                    except TypeError as retry_exc:
                        if "last_uid" not in str(retry_exc):
                            raise
                        fetched = fetcher(
                            sender_account_id=config.sender_account_id or "", campaign_id=campaign_id,
                            known_message_ids=known, test_email=test_email, seen_uids=seen,
                        )
                elif "last_uid" in str(exc):
                    fetched = fetcher(
                        sender_account_id=config.sender_account_id or "", campaign_id=campaign_id,
                        known_message_ids=known, test_email=test_email, seen_uids=seen,
                    )
                else:
                    raise
        else:
            fetched = inbox.fetch_campaign_replies(
                campaign_id=campaign_id, known_message_ids=known, test_email=test_email, seen_uids=seen,
            )
        messages = list(fetched)
        processed: list[dict[str, Any]] = []
        for message in messages:
            headers = message.headers or {}
            if normalize_email(message.sender_email) != normalize_email(test_email) or not self._thread_header_matches(headers, known):
                self.db.audit("Unrelated Inbox Message Ignored", campaign_id, "inbound_message", message.message_id, {"mode": "TEST"})
                continue
            headers["X-Outreach-Agent-Test-Matched"] = "true"
            headers["X-Outreach-Agent-Mode"] = mode.lower()
            message.headers = headers
            try:
                result = self.process_inbound(campaign_id, message)
            except Exception as exc:
                raise ReplySyncStageError({
                    "category": "PERSISTENCE_FAILED", "reason": "The matching reply could not be saved safely.",
                    "stage_results": dict(getattr(fetched, "stage_results", {}) or {}) | {"persistence": "FAIL"},
                }) from exc
            if result.get("status") not in {"ignored_unrelated", "duplicate"}:
                processed.append(result)
        scanned_uid = getattr(fetched, "last_scanned_uid", None)
        stage_results = dict(getattr(fetched, "stage_results", {}) or {})
        stage_results.setdefault("persistence", "PASS")
        if persist_checkpoint:
            self._save_reply_checkpoint(
                config.sender_account_id or "", scanned_uid, messages[-1].message_id if messages else None,
                provider_cursor=getattr(fetched, "mailbox_uidvalidity", None),
                replace_uid=bool(getattr(fetched, "checkpoint_reset", False)),
            )
        return {
            "matched": len(processed), "scanned": len(messages), "processed": processed,
            "scope": "matching test threads only", "read_only": True, "mode": mode,
            "last_scanned_uid": scanned_uid,
            "mailbox_uidvalidity": getattr(fetched, "mailbox_uidvalidity", None),
            "checkpoint_reset": bool(getattr(fetched, "checkpoint_reset", False)),
            "checked_successfully": True,
            "stage_results": stage_results,
            "diagnostics": {
                "scanned_headers": int(getattr(fetched, "scanned_headers", 0)),
                "matched_threads": int(getattr(fetched, "matched_threads", 0)),
                "full_message_fetches": int(getattr(fetched, "full_message_fetches", 0)),
                "timings_ms": dict(getattr(fetched, "timings_ms", {}) or {}),
            },
        }

    def _save_reply_checkpoint(self, sender_account_id: str, last_uid: str | None, last_message_id: str | None,
                               *, provider_cursor: str | None = None, replace_uid: bool = False) -> None:
        self.db.execute(
            "INSERT INTO mailbox_checkpoints(sender_account_id,last_checked_at,last_processed_uid,last_processed_message_id,provider_cursor,updated_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(sender_account_id) DO UPDATE SET last_checked_at=excluded.last_checked_at,last_processed_uid=CASE WHEN ? THEN excluded.last_processed_uid ELSE COALESCE(excluded.last_processed_uid,mailbox_checkpoints.last_processed_uid) END,last_processed_message_id=excluded.last_processed_message_id,provider_cursor=COALESCE(excluded.provider_cursor,mailbox_checkpoints.provider_cursor),updated_at=excluded.updated_at",
            (sender_account_id, utc_now(), last_uid, last_message_id, provider_cursor, utc_now(), int(replace_uid)),
        )

    def sync_test_replies(self) -> dict[str, Any]:
        """Run one explicit, bounded TEST reply scan per ready Gmail account."""
        if not self._reply_sync_lock.acquire(blocking=False):
            return {"busy": True, "accounts_checked": 0, "campaigns_checked": 0, "matched": 0, "warnings": 0, "account_results": []}
        try:
            accounts_checked = campaigns_checked = matched = 0
            warnings: list[str] = []
            account_results: list[dict[str, Any]] = []
            campaigns_by_sender: dict[str, list[str]] = {}
            for row in self.db.fetchall("SELECT id,config_json FROM campaigns WHERE deleted_at IS NULL"):
                try:
                    config = CampaignConfig(**json.loads(row["config_json"] or "{}"))
                except (TypeError, json.JSONDecodeError):
                    continue
                if config.sender_account_id and config.test_recipient_id:
                    campaigns_by_sender.setdefault(str(config.sender_account_id), []).append(str(row["id"]))
            for account in self.db.fetchall("SELECT * FROM email_accounts WHERE active=1 AND deleted_at IS NULL AND lower(provider)='gmail'"):
                account_id = str(account["id"])
                campaign_ids = campaigns_by_sender.get(account_id, [])
                if not campaign_ids:
                    continue
                account_data = dict(account)
                display = f'{account_data.get("name") or account_data.get("email_address")} <{account_data.get("email_address")}>'
                before_row = self.db.fetchone("SELECT last_processed_uid,provider_cursor FROM mailbox_checkpoints WHERE sender_account_id=?", (account_id,))
                before_uid = str(before_row["last_processed_uid"]) if before_row and before_row["last_processed_uid"] else None
                before_uidvalidity = str(before_row["provider_cursor"]) if before_row and before_row["provider_cursor"] else None
                account_status = account_data.get("connection_status_json")
                if isinstance(account_status, dict):
                    health = account_status
                else:
                    try:
                        health = json.loads(account_status or "{}")
                    except (TypeError, json.JSONDecodeError):
                        health = {}
                provider = str(account_data.get("provider") or "").strip().lower()
                provider_supported = provider == "fake" or is_user_supported_email_provider(provider)
                account_active = bool(account_data.get("active")) and not bool(account_data.get("deleted_at"))
                result_record: dict[str, Any] = {
                    "account_id": account_id, "account_display": display,
                    "checked_successfully": False, "new_matching_replies": 0,
                    "diagnostic_code": None, "stage_results": {},
                    "last_processed_uid_before": before_uid, "last_processed_uid_after": before_uid,
                    "mailbox_uidvalidity_before": before_uidvalidity, "mailbox_uidvalidity_after": before_uidvalidity,
                    "checkpoint_reset": False,
                    # Safe evidence for distinguishing a readiness preflight
                    # failure from a mailbox-scan failure.  Never include the
                    # credential reference itself or any provider response.
                    "preflight": {
                        "account_selected": True,
                        "provider_supported": provider_supported,
                        "account_active": account_active,
                        "credential_reference_present": bool(str(account_data.get("credential_reference") or "").strip()),
                        "last_imap_health_receive_ok": health.get("receive", {}).get("ok") is True if isinstance(health.get("receive"), dict) else False,
                        "authoritative_readiness": "NOT_READY",
                        "imap_opener_attempted": False,
                    },
                }
                # Sync Replies Now owns its bounded receive preflight.  A saved
                # NOT_CHECKED or earlier failure is not a reason to make the user
                # visit Settings first; the explicit sync action rechecks Gmail
                # and persists the result in the same authoritative health store.
                try:
                    retry_health = getattr(self.email, "retry_reply_sync_readiness", None)
                    if callable(retry_health):
                        health = retry_health(account_id)
                    else:
                        # Compatibility for hermetic legacy connector spies. Their
                        # monitor path remains the bounded source of receive truth.
                        health = {"receive": {"ok": True, "category": "LEGACY_CONNECTOR", "reason": ""}}
                except (ReplySyncStageError, EmailConnectorError) as exc:
                    health = dict(getattr(exc, "diagnostics", {}) or {})
                receive = health.get("receive") if isinstance(health, dict) else health
                receive = dict(receive or {}) if isinstance(receive, dict) else {}
                preflight_stages = {key: str(receive.get(key) or "NOT_TESTED") for key in (
                    "imap_connect", "imap_ssl", "imap_auth", "mailbox_select"
                )}
                result_record["preflight"].update({
                    "last_imap_health_receive_ok": receive.get("ok") is True,
                    "authoritative_readiness": "READY" if receive.get("ok") is True else "NEEDS_ATTENTION",
                    "imap_opener_attempted": any(value != "NOT_TESTED" for value in preflight_stages.values()),
                })
                if receive.get("ok") is not True:
                    result_record.update({
                        "diagnostic_code": str(receive.get("category") or "IMAP_CHECK_FAILED"),
                        "reason": str(receive.get("reason") or "Reply Sync could not complete its Gmail receive check."),
                        "stage_results": preflight_stages | {
                            "checkpoint": "NOT_TESTED", "uid_search": "NOT_TESTED",
                            "header_fetch": "NOT_TESTED", "thread_matching": "NOT_TESTED",
                            "message_fetch": "NOT_TESTED", "message_parse": "NOT_TESTED",
                            "persistence": "NOT_TESTED",
                        },
                    })
                    account_results.append(result_record)
                    warnings.append(account_id)
                    continue
                # retry_reply_sync_readiness persists the success. Reload the
                # row so fetch_test_replies sees the same READY state rather
                # than the stale value from the initial account query.
                refreshed = self.db.fetchone("SELECT * FROM email_accounts WHERE id=?", (account_id,))
                if refreshed:
                    account = refreshed
                accounts_checked += 1
                account_last_uid = before_uid
                account_last_message_id = None
                account_uidvalidity = before_uidvalidity
                account_failed = False
                for campaign_id in campaign_ids:
                    try:
                        result = self.monitor_inbox(campaign_id, checkpoint_uid=before_uid, persist_checkpoint=False)
                        # A scan that returns before the connector is called
                        # (for example, no recorded TEST Message-ID) has not
                        # attempted the IMAP opener.  Stage PASS/FAIL is the
                        # authoritative safe signal for this diagnostic.
                        scan_stages = result.get("stage_results") or {}
                        result_record["preflight"]["imap_opener_attempted"] = any(
                            scan_stages.get(key) not in {None, "NOT_TESTED"}
                            for key in ("imap_connect", "imap_ssl", "imap_auth", "mailbox_select")
                        )
                        matched += int(result.get("matched", 0))
                        campaigns_checked += 1
                        candidate_uid = str(result.get("last_scanned_uid") or "")
                        try:
                            if candidate_uid and int(candidate_uid) > int(account_last_uid or 0):
                                account_last_uid = candidate_uid
                        except (TypeError, ValueError):
                            raise ReplySyncStageError({
                                "category": "CHECKPOINT_INVALID", "reason": "The Gmail mailbox checkpoint is invalid.",
                                "stage_results": dict(result.get("stage_results") or {}) | {"checkpoint": "FAIL"},
                            })
                        processed = result.get("processed") or []
                        if processed:
                            account_last_message_id = str(processed[-1].get("message_id") or "") or account_last_message_id
                        if result.get("mailbox_uidvalidity"):
                            account_uidvalidity = str(result["mailbox_uidvalidity"])
                        if result.get("checkpoint_reset"):
                            account_last_uid = None
                        result_record["checkpoint_reset"] = bool(result_record.get("checkpoint_reset") or result.get("checkpoint_reset"))
                        result_record["stage_results"] = dict(result.get("stage_results") or {})
                        result_record["new_matching_replies"] = int(result.get("matched", 0)) + int(result_record.get("new_matching_replies", 0))
                        diagnostic = result.get("diagnostics") or {}
                        result_record["timings_ms"] = diagnostic.get("timings_ms") or {}
                    except (ReplySyncStageError, EmailConnectorError) as exc:
                        diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
                        failed_stages = dict(diagnostics.get("stage_results") or {})
                        result_record["preflight"]["imap_opener_attempted"] = bool(
                            result_record["preflight"].get("imap_opener_attempted") or any(
                                failed_stages.get(key) not in {None, "NOT_TESTED"}
                                for key in ("imap_connect", "imap_ssl", "imap_auth", "mailbox_select")
                            )
                        )
                        result_record.update({
                            "diagnostic_code": str(diagnostics.get("category") or "UNKNOWN_REPLY_SYNC_ERROR"),
                            "stage_results": failed_stages,
                            "reason": str(diagnostics.get("reason") or "The Gmail mailbox could not be checked."),
                        })
                        if any(failed_stages.get(key) not in {None, "NOT_TESTED"} for key in ("imap_connect", "imap_ssl", "imap_auth", "mailbox_select", "uid_search", "header_fetch", "message_fetch")):
                            try:
                                self.email.record_reply_sync_failure(account_id, diagnostics)
                            except Exception:
                                pass
                        account_failed = True
                        break
                    except Exception as exc:
                        result_record.update({"diagnostic_code": "UNKNOWN_REPLY_SYNC_ERROR", "stage_results": {"persistence": "FAIL"}, "reason": "The Gmail mailbox could not be checked safely."})
                        # A generic local exception is not automatically an IMAP
                        # failure.  Only the connector's explicit stage evidence
                        # may mark shared receive health as Needs Attention.
                        account_failed = True
                        break
                if account_failed:
                    warnings.append(account_id)
                    # Do not advance the cursor after any failed stage. This
                    # intentionally retries safe work rather than skipping a UID.
                    account_results.append(result_record)
                    continue
                try:
                    self._save_reply_checkpoint(
                        account_id, account_last_uid, account_last_message_id,
                        provider_cursor=account_uidvalidity,
                        replace_uid=bool(result_record.get("checkpoint_reset")),
                    )
                except Exception:
                    result_record.update({
                        "diagnostic_code": "PERSISTENCE_FAILED",
                        "stage_results": dict(result_record.get("stage_results") or {}) | {"persistence": "FAIL"},
                        "reason": "The reply sync checkpoint could not be saved safely.",
                    })
                    warnings.append(account_id)
                    account_results.append(result_record)
                    continue
                result_record.update({"checked_successfully": True, "last_processed_uid_after": account_last_uid,
                                      "mailbox_uidvalidity_after": account_uidvalidity, "diagnostic_code": None})
                account_results.append(result_record)
            return {
                "accounts_checked": accounts_checked, "campaigns_checked": campaigns_checked,
                "matched": matched, "warnings": len(set(warnings)),
                "scope": "matching test threads only", "read_only": True,
                "account_results": account_results,
            }
        finally:
            self._reply_sync_lock.release()

    def enrich_imported_research(self, campaign_id: str, company_ids: list[str] | None = None, *, job_id: str | None = None) -> dict[str, Any]:
        """Enrich any in-scope source: upload, manual or prior Agent discovery."""
        current = self.campaign(campaign_id)["status"]
        blocked = {CampaignState.DRAFTED, CampaignState.TEST_READY, CampaignState.TEST_SENT, CampaignState.AWAITING_APPROVAL, CampaignState.APPROVED, CampaignState.SENDING, CampaignState.SENT}
        if current in blocked:
            raise ValueError("research enrichment cannot run after outreach drafting or sending begins")
        if current in {CampaignState.DISCOVERED, CampaignState.QUALIFYING, CampaignState.RESEARCH_AMBIGUOUS}:
            self._set_campaign_state(campaign_id, CampaignState.RESEARCHING, {"source": "AGENT_ENRICHMENT"})
        if job_id is None:
            job_id = self._start_research_job(campaign_id, "AGENT_ENRICHMENT", {"selected_company_ids": company_ids or []})
        else:
            queued = self.db.fetchone("SELECT job_type FROM research_jobs WHERE id=? AND campaign_id=?", (job_id, campaign_id))
            if not queued or queued["job_type"] != "AGENT_ENRICHMENT":
                raise ValueError("Invalid Agent enrichment job")
            self.db.execute("UPDATE research_jobs SET status='RUNNING',error=NULL WHERE id=?", (job_id,))
        config = self._config(campaign_id)
        requested = list(dict.fromkeys(config.research_fields + config.custom_research_fields)) or ["Company Name", "Official Website", "Country", "Admin Level 1", "Admin Level 2", "City", "Customer Type", "Company Summary"]
        context_setter = getattr(self.research, "set_campaign_context", None)
        if context_setter:
            context_setter({"customer_type": config.customer_type, "icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "include": config.include_conditions, "exclude": config.exclude_conditions, "research_fields": requested, "custom_fields": config.custom_research_fields, "additional_notes": config.additional_target_notes, "research_notes": config.research_notes})
        combined_notes = json_dumps({"icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "include": config.include_conditions, "exclude": config.exclude_conditions, "research_fields": requested, "custom_fields": config.custom_research_fields, "additional_notes": config.additional_target_notes, "research_notes": config.research_notes})
        # Enrichment gathers missing fit evidence for every in-scope company;
        # qualification remains the separate gate for contacts, drafts, and sends.
        rows = self.db.fetchall("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.removed_at IS NULL AND cc.geography_status='IN_SCOPE'", (campaign_id,))
        if company_ids is not None:
            allowed = set(company_ids); rows = [row for row in rows if row["id"] in allowed]
        companies_enriched = fields_requested = 0
        try:
            for row in rows:
                existing = {item["field_name"]: json.loads(item["value_json"]) for item in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, row["id"]))}
                # Discovery identity provenance establishes where the lead came
                # from, but is not enrichment evidence.  A field contributed
                # only by AGENT_DISCOVERY remains eligible for the first actual
                # research pass.
                enriched_fields = {str(item["field_name"]) for item in self.db.fetchall(
                    "SELECT DISTINCT field_name FROM research_observations WHERE campaign_id=? AND company_id=? AND retracted_at IS NULL AND source_type<>'AGENT_DISCOVERY'",
                    (campaign_id, row["id"]),
                )}
                missing = [field for field in requested if existing.get(field) in (None, "", "Unknown") or field not in enriched_fields]
                if not missing:
                    continue
                fields_requested += len(missing)
                lead = Lead(row["external_id"], row["company_name"], row["website"], row["country"], row["admin_level_1"], row["city"], row["customer_type"], row["description"], json.loads(row["source_urls_json"] or "[]"), admin_level_2=row["admin_level_2"] or "")
                self._set_provider_scope(self.research, campaign_id, row["id"])
                values = self.research.research_company(lead, missing, combined_notes)
                sources_by_field = getattr(self.research, "last_sources", {})
                for field, value in values.items():
                    complete = value not in (None, "", "Unknown")
                    self._persist_research_result(campaign_id, row["id"], field, value, confidence=0.9 if complete else 0.4, status="complete" if complete else "ambiguous", sources=sources_by_field.get(field), query=f"enrich existing research: {lead.company_name}", source_type="AGENT_ENRICHMENT", job_id=job_id)
                self._record_company_source(campaign_id, row["id"], "AGENT_ENRICHMENT", job_id=job_id)
                self._rebuild_research_projection(campaign_id, row["id"])
                companies_enriched += 1
            result = {"companies_enriched": companies_enriched, "fields_requested": fields_requested, "selective": company_ids is not None, "job_id": job_id}
            self._finish_research_job(job_id, processed=len(rows), imported=companies_enriched, details=result)
            self._finish_research_state(campaign_id, CampaignState.RESEARCHED, result)
            return result
        except Exception as exc:
            self._finish_research_job(job_id, status="FAILED", processed=companies_enriched, error=str(exc), details={"action": "AGENT_ENRICHMENT"})
            raise

    def research_campaign(self, campaign_id: str) -> dict[str, Any]:
        """Backward-compatible name for unified Agent Enrichment.

        Legacy CLI/API callers still invoke ``research_campaign`` after
        discovery.  The underlying operation is now additive and can enrich
        qualifying records from Agent, Upload, or Manual sources alike.
        """
        current = self.campaign(campaign_id)["status"]
        if current not in {CampaignState.DISCOVERED, CampaignState.QUALIFYING, CampaignState.RESEARCH_AMBIGUOUS, CampaignState.RESEARCHED, CampaignState.CONTACT_NOT_FOUND, CampaignState.CONTACT_FOUND}:
            raise ValueError(f"research requires an eligible research campaign, got {current}")
        config = self._config(campaign_id)
        fields = list(dict.fromkeys(config.research_fields + config.custom_research_fields))
        result = self.enrich_imported_research(campaign_id)
        return {"companies": result["companies_enriched"], "fields": fields, "job_id": result["job_id"]}

    def research_contacts(self, campaign_id: str) -> dict[str, Any]:
        """Research contacts without silently replacing user-provided contacts."""
        if self.campaign(campaign_id)["status"] not in (CampaignState.RESEARCHED, CampaignState.CONTACT_NOT_FOUND):
            raise ValueError("contact research requires researched campaign")
        self._set_campaign_state(campaign_id, CampaignState.CONTACT_RESEARCH)
        job_id = self._start_research_job(campaign_id, "AGENT_ENRICHMENT", {"operation": "CONTACT_RESEARCH"})
        config = self._config(campaign_id)
        context_setter = getattr(self.research, "set_campaign_context", None)
        if context_setter:
            context_setter({"customer_type": config.customer_type, "icp": config.icp_description, "country": config.country, "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities, "selected_locations": config.selected_locations, "target_recipient_role": config.target_recipient_role, "research_fields": config.research_fields + config.custom_research_fields, "research_notes": config.research_notes})
        # Contact discovery feeds outreach and is therefore fail-closed on the
        # independent Qualification Gate; IN_SCOPE alone is insufficient.
        rows = self.db.fetchall("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.removed_at IS NULL AND cc.qualification_status='qualified' AND cc.geography_status='IN_SCOPE'", (campaign_id,))
        found = low_confidence = not_found = ambiguous = 0
        try:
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
                existing = self.db.fetchone("SELECT ct.* FROM campaign_contacts cc JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? AND cc.company_id=?", (campaign_id, row["id"]))
                existing_meta = json.loads(existing["custom_fields_json"] or "{}") if existing else {}
                existing_sources = set(existing_meta.get("sources") or []) | ({existing_meta.get("source")} if existing_meta.get("source") else set())
                user_provided_contact = bool(existing_sources & {"USER_UPLOAD", "MANUAL_ADD", "MANUAL_EDIT", "USER_PROVIDED"})
                if email and existing and user_provided_contact:
                    # Preserve the original user contact snapshot.  The Agent's
                    # candidate values are stored as observations below, so an
                    # operator can review differences rather than losing data.
                    metadata = {**existing_meta, "sources": list(dict.fromkeys([*(existing_meta.get("sources") or []), "AGENT_ENRICHMENT"]))}
                    metadata["agent_candidate"] = {"name": contact.get("name", ""), "role": contact.get("role", ""), "business_email": email, "verification_status": verification}
                    self.db.execute("UPDATE contacts SET custom_fields_json=? WHERE id=?", (json_dumps(metadata), existing["id"]))
                    self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (CampaignState.CONTACT_FOUND, utc_now(), campaign_id, row["id"]))
                    contact_id = existing["id"]
                    found += 1
                elif email:
                    contact_id = f"ct-{uuid.uuid4().hex[:12]}"
                    usable = verification in {"VERIFIED_PUBLIC", "USER_PROVIDED", "FAKE_TEST_ONLY"} and confidence >= 0.7
                    contact_status = "active" if usable else "low_confidence"
                    self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (contact_id, row["id"], contact.get("name", ""), contact.get("role", ""), email, json_dumps(contact_meta), contact_status, utc_now()))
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
                    self._persist_research_result(campaign_id, row["id"], field, value, confidence=confidence, status="complete" if value not in (None, "") else "ambiguous", sources=sources, query=f"public contact research: {lead.company_name}", source_type="AGENT_ENRICHMENT", job_id=job_id)
                self._record_company_source(campaign_id, row["id"], "AGENT_ENRICHMENT", job_id=job_id)
                self.db.audit("Contact Research Completed", campaign_id, "company", row["id"], {"email_found": bool(email), "confidence": confidence, "verification_status": verification, "sources": len(sources), "preserved_user_contact": bool(existing and user_provided_contact)})
            result = {"found": found, "low_confidence": low_confidence, "not_found": not_found, "ambiguous": ambiguous, "total": len(rows), "job_id": job_id}
            self._finish_research_job(job_id, processed=len(rows), imported=found, details=result)
            self._set_campaign_state(campaign_id, CampaignState.CONTACT_FOUND if found else CampaignState.CONTACT_NOT_FOUND, result)
            return result
        except Exception as exc:
            self._finish_research_job(job_id, status="FAILED", processed=found + low_confidence + not_found + ambiguous, error=str(exc), details={"operation": "CONTACT_RESEARCH"})
            raise

    # ----- generation, approval, sending -----
    def _draft_source_row(self, campaign_id: str, company_id: str) -> Any:
        """Return the current campaign/contact projection used to render a Draft."""
        return self.db.fetchone(
            """SELECT c.*,cc.removed_at,cc.purged_at,cc.qualification_status,cc.geography_status,
                      ct.id AS contact_id,ct.name AS contact_name,ct.role AS contact_role,
                      ct.business_email,ct.custom_fields_json AS contact_custom_fields,ct.status AS contact_status
                 FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id
                 JOIN contacts ct ON ct.id=cc.contact_id
                WHERE cc.campaign_id=? AND cc.company_id=?""",
            (campaign_id, company_id),
        )

    def _draft_render_context(self, campaign_id: str, row: Any, config: CampaignConfig) -> dict[str, Any]:
        """Build the non-mutating values shared by Draft preflight and rendering."""
        destination_url = self.resolve_destination_url(config)
        facts = {item["field_name"]: json.loads(item["value_json"]) for item in self.db.fetchall(
            "SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?",
            (campaign_id, row["id"]),
        )}
        company_custom = json.loads(row["custom_fields_json"] or "{}")
        contact_custom = json.loads(row["contact_custom_fields"] or "{}")
        contact_name = row["contact_name"] or ""
        first_name = contact_name.split()[0] if contact_name.strip() else ""
        values: dict[str, Any] = {
            "first_name": first_name, "contact_name": contact_name, "contact_role": row["contact_role"] or "",
            "email": row["business_email"] or "", "company_name": row["company_name"],
            "country": row["country"], "state": row["admin_level_1"], "admin_level_1": row["admin_level_1"],
            "city": row["city"], "region_city": row["city"] or row["admin_level_1"] or "",
            "customer_type": row["customer_type"], "website": row["website"],
            "website_url": row["website"], "official_website": row["website"], "lead_website": row["website"],
            "destination_website_url": destination_url, "tracked_website_url": destination_url, "tracking_url": destination_url,
        }
        for source in (facts, company_custom, contact_custom):
            for key, value in source.items():
                values.setdefault(normalize_variable_name(key), value)
        return {
            "destination_url": destination_url,
            "facts": facts,
            "values": values,
            "contact_name": contact_name,
            "company_custom": company_custom,
            "contact_custom": contact_custom,
        }

    def _draft_preflight_missing(self, campaign_id: str, row: Any, config: CampaignConfig, template: dict[str, Any]) -> list[str]:
        """Return required per-lead values missing before a bulk Draft is written.

        This deliberately performs no tracking-link creation or Draft insert.  It
        lets the bulk action skip an incomplete recipient rather than persisting
        a broken placeholder or an incomplete Draft record.
        """
        mappings = stored_or_inferred_mappings(
            template.get("subject_template"), blocks_from_template(template), template.get("variable_mappings_json"),
        )
        if not mappings_complete(mappings):
            return ["template_variable_mapping"]
        context = self._draft_render_context(campaign_id, row, config)
        values = context["values"]
        subject_result = render_mapped_template(template.get("subject_template", ""), values, mappings)
        if template.get("rich_content_json"):
            rich_result = render_blocks(
                self.db, mapped_blocks(blocks_from_template(template), mappings), values,
                destination_url=context["destination_url"],
            )
            missing = list(subject_result.missing) + list(rich_result["missing"])
        else:
            body_result = render_mapped_template(template.get("body_template", ""), values, mappings)
            missing = list(subject_result.missing) + list(body_result.missing)
        template_text = (
            str(template.get("subject_template") or "") + str(template.get("body_template") or "")
            + str(template.get("rich_content_json") or "")
        )
        tracking_markers = ("{tracking_url}", "{{tracking_url}}", "{tracked_website_url}", "{{tracked_website_url}}")
        if any(marker in template_text for marker in tracking_markers) and not context["destination_url"]:
            missing.append("destination_url")
        return sorted(set(missing))

    @staticmethod
    def _draft_missing_message(name: str) -> str:
        messages = {
            "first_name": "Missing contact first name.",
            "contact_name": "Missing contact name.",
            "contact_role": "Missing contact role.",
            "company_name": "Missing company name.",
            "website": "Missing website.",
            "email": "Missing usable email.",
            "destination_url": "A destination website is required for this email.",
            "tracking_url": "A destination website is required for this email.",
            "template_variable_mapping": "Template needs variable mapping before emails can be prepared.",
        }
        return messages.get(name, "Missing information required by the selected template.")

    def _render_draft_payload(
        self, campaign_id: str, row: Any, config: CampaignConfig, template: dict[str, Any], *, allow_ai: bool = True,
    ) -> dict[str, Any]:
        """Render a customer-specific Draft snapshot without inserting it.

        Keeping rendering separate from persistence lets explicit Reset/Apply
        refresh an existing unsent Draft in place, preserving its identity and
        all historical relationships.
        """
        context = self._draft_render_context(campaign_id, row, config)
        destination_url = context["destination_url"]
        facts = context["facts"]
        values = context["values"]
        contact_name = context["contact_name"]
        research_snapshot = {
            "official_website": row["website"] or "",
            "contact_name": contact_name,
            "contact_role": row["contact_role"] or "",
            "research_facts": facts,
        }
        # New Drafts use the actual destination URL. Historical tracking links
        # remain stored for past messages and are never rewritten.
        tracking_url = destination_url
        values["tracked_website_url"] = destination_url
        values["tracking_url"] = destination_url
        ai_generator = getattr(self.research, "generate_email", None) if allow_ai else None
        personalization: list[str] = []
        if ai_generator and config.email_mode.lower() in {"ai_generate", "ai_generate_and_edit"}:
            self._set_provider_scope(self.research, campaign_id, row["id"])
            generated_email = ai_generator(
                config=config.to_dict(),
                company={"name": row["company_name"], "website": row["website"], "country": row["country"], "region": row["admin_level_1"], "city": row["city"]},
                contact={"name": contact_name, "role": row["contact_role"], "email": row["business_email"]},
                facts=facts, tracking_url=tracking_url, template=template,
            )
            subject_result = render_template(generated_email["subject"], values)
            body_result = render_template(generated_email["body"], values)
            personalization = generated_email.get("personalization_fact_fields", [])
        rich_result: dict[str, Any] | None = None
        if not (ai_generator and config.email_mode.lower() in {"ai_generate", "ai_generate_and_edit"}) and template.get("rich_content_json"):
            mappings = stored_or_inferred_mappings(template.get("subject_template"), blocks_from_template(template), template.get("variable_mappings_json"))
            subject_result = render_mapped_template(template["subject_template"], values, mappings)
            rich_result = render_blocks(self.db, mapped_blocks(blocks_from_template(template), mappings), values, destination_url=tracking_url or destination_url)
            body_result = type("RenderResult", (), {"text": rich_result["plain"], "missing": rich_result["missing"]})()
        else:
            mappings = stored_or_inferred_mappings(template.get("subject_template"), blocks_from_template(template), template.get("variable_mappings_json"))
            subject_result = render_mapped_template(template["subject_template"], values, mappings)
            body_result = render_mapped_template(template["body_template"], values, mappings)
        missing = sorted(set(subject_result.missing + body_result.missing))
        template_text = template.get("subject_template", "") + template.get("body_template", "") + str(template.get("rich_content_json") or "")
        if any(marker in template_text for marker in ("{tracking_url}", "{{tracking_url}}", "{tracked_website_url}", "{{tracked_website_url}}")) and not destination_url:
            missing = sorted(set(missing + ["destination_url"]))
        return {
            "sender_account_id": config.sender_account_id,
            "recipient_email": normalize_email(row["business_email"]),
            "contact_id": row["contact_id"],
            "subject": subject_result.text,
            "body": body_result.text,
            "plain_body": body_result.text,
            "html_body": rich_result["html"] if rich_result else None,
            "rich_content_snapshot_json": json_dumps(rich_result["blocks"]) if rich_result else None,
            "asset_snapshot_json": json_dumps(rich_result["assets"]) if rich_result else None,
            "destination_website_snapshot_json": json_dumps(self.destination_website(config) or {}) if self.destination_website(config) else None,
            "template_id": config.template_id,
            "template_version": config.template_version,
            "tracking_url": tracking_url or None,
            "missing_variables_json": json_dumps(missing),
            "status": "DRAFT_INCOMPLETE" if missing else "draft",
            "missing_variables": missing,
            "personalization": personalization,
            "asset_snapshot": rich_result["assets"] if rich_result else [],
        }

    def _create_draft_for_row(
        self, campaign_id: str, row: Any, config: CampaignConfig, template: dict[str, Any], *, allow_ai: bool = True,
    ) -> dict[str, Any]:
        """Render and persist exactly one campaign-scoped Draft."""
        payload = self._render_draft_payload(campaign_id, row, config, template, allow_ai=allow_ai)
        message_id = f"out-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        self.db.execute(
            """INSERT INTO outbound_messages(
                id,campaign_id,company_id,contact_id,sender_account_id,recipient_email,
                subject,body,plain_body,html_body,rich_content_snapshot_json,asset_snapshot_json,destination_website_snapshot_json,
                template_id,template_version,template_name_snapshot,outreach_round,message_kind,status,tracking_url,
                missing_variables_json,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (message_id, campaign_id, row["id"], payload["contact_id"], payload["sender_account_id"], payload["recipient_email"],
             payload["subject"], payload["body"], payload["plain_body"], payload["html_body"],
             payload["rich_content_snapshot_json"], payload["asset_snapshot_json"], payload["destination_website_snapshot_json"],
             payload["template_id"], payload["template_version"], template.get("name") if template else None, int(config.to_dict().get("outreach_round") or 1), "first_touch", payload["status"], payload["tracking_url"],
             payload["missing_variables_json"], now, now),
        )
        self.db.audit(
            "Draft Generated", campaign_id, "company", row["id"],
            {"recipient": payload["recipient_email"], "template_id": payload["template_id"],
             "template_version": payload["template_version"], "personalization_fact_fields": payload["personalization"],
             "missing_variables": payload["missing_variables"]},
        )
        return {"id": message_id, **{key: payload[key] for key in ("status", "missing_variables", "subject", "body", "plain_body", "html_body", "asset_snapshot")}}

    def create_draft(self, campaign_id: str, company_id: str) -> dict[str, Any]:
        """Create one draft after rechecking every current eligibility gate."""
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            raise ValueError("archived or purged Campaign cannot create drafts")
        if campaign.get("production_paused_at"):
            raise ValueError("Campaign is paused; resume it before creating a draft")
        eligibility = self.resolve_draft_eligibility(campaign_id, company_id)
        if not eligibility["eligible"]:
            raise ValueError(self.draft_eligibility_message(eligibility))
        config = self._config(campaign_id)
        template_row = eligibility["template"]
        existing = self.db.fetchone(
            """SELECT * FROM outbound_messages
               WHERE campaign_id=? AND company_id=? AND status IN ('draft','DRAFT_INCOMPLETE')
               ORDER BY created_at LIMIT 1""",
            (campaign_id, company_id),
        )
        if existing:
            return {"created": False, "existing": True, **dict(existing)}
        row = self.db.fetchone(
            """SELECT c.*,cc.removed_at,cc.purged_at,cc.qualification_status,cc.geography_status,
                      ct.id AS contact_id,ct.name AS contact_name,ct.role AS contact_role,
                      ct.business_email,ct.custom_fields_json AS contact_custom_fields,ct.status AS contact_status
                 FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id
                 JOIN contacts ct ON ct.id=cc.contact_id
                WHERE cc.campaign_id=? AND cc.company_id=?""",
            (campaign_id, company_id),
        )
        # The resolver above is authoritative; this row is only the immutable
        # renderer input and is intentionally re-read inside the same request.
        if not row:
            raise ValueError("This lead is no longer ready for drafting.")
        draft = self._create_draft_for_row(campaign_id, row, config, dict(template_row))
        current = campaign["status"]
        if current in {CampaignState.RESEARCHED, CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND}:
            self._set_campaign_state(campaign_id, CampaignState.DRAFTED, {"drafted": 1, "company_id": company_id})
            self._set_campaign_state(campaign_id, CampaignState.TEST_READY)
        return {"created": True, **draft}

    def bulk_draft_preparation(self, campaign_id: str) -> dict[str, Any]:
        """Read-only readiness projection for the ordinary bulk Draft action."""
        campaign = self.campaign(campaign_id)
        rows = self.db.fetchall(
            """SELECT c.*,ct.id AS contact_id,ct.name AS contact_name,ct.role AS contact_role,
                      ct.business_email,ct.custom_fields_json AS contact_custom_fields,ct.status AS contact_status
                 FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id
                 LEFT JOIN contacts ct ON ct.id=cc.contact_id
                WHERE cc.campaign_id=? ORDER BY lower(c.company_name),c.id""",
            (campaign_id,),
        )
        result: dict[str, Any] = {
            "campaign_id": campaign_id, "requested": len(rows), "eligible": 0,
            "ready": 0, "already_existing": [], "blocked": [], "failed": [],
            "template_blocked": False,
        }
        template = self.resolve_active_campaign_template(campaign_id)
        if not template:
            result["template_blocked"] = True
            result["blocked"] = [{
                "company_id": None,
                "reasons": ["Template needs variable mapping or an active usable Template before emails can be prepared."],
            }]
            return result
        template_data = dict(template)
        config = self._config(campaign_id)
        for row in rows:
            company_id = str(row["id"])
            eligibility = self.resolve_draft_eligibility(campaign_id, company_id)
            if not eligibility["eligible"]:
                result["blocked"].append({"company_id": company_id, "reasons": eligibility["friendly_reasons"]})
                continue
            result["eligible"] += 1
            existing = self.db.fetchone(
                "SELECT id,status FROM outbound_messages WHERE campaign_id=? AND company_id=? ORDER BY created_at LIMIT 1",
                (campaign_id, company_id),
            )
            if existing:
                result["already_existing"].append({"company_id": company_id, "draft_id": existing["id"], "status": existing["status"]})
                continue
            try:
                missing = self._draft_preflight_missing(campaign_id, row, config, template_data)
            except Exception:
                result["failed"].append({"company_id": company_id, "reason": "This draft could not be prepared."})
                continue
            if missing:
                result["blocked"].append({
                    "company_id": company_id,
                    "reasons": [self._draft_missing_message(name) for name in missing],
                    "missing": missing,
                })
                continue
            result["ready"] += 1
        return result

    @staticmethod
    def draft_blocker_summary(blocked: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Group safe, ordinary-language Draft blockers for the Campaign UI."""
        counts: Counter[str] = Counter()
        for item in blocked:
            for reason in item.get("reasons") or []:
                counts[str(reason)] += 1
        return [{"reason": reason, "count": count} for reason, count in sorted(counts.items())]

    def generate_missing_drafts_for_campaign(self, campaign_id: str) -> dict[str, Any]:
        """Explicit, partial-safe, no-AI bulk preparation of missing Drafts.

        Each recipient is resolved through ``resolve_draft_eligibility`` and
        rendered through the same snapshot pipeline as the individual Draft
        action. Existing unsent, TEST, and production history is immutable.
        """
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            raise ValueError("archived or purged Campaign cannot create drafts")
        if campaign.get("production_paused_at"):
            raise ValueError("Campaign is paused; resume it before creating a draft")
        preparation = self.bulk_draft_preparation(campaign_id)
        result: dict[str, Any] = {
            **preparation,
            "created": [],
            "created_count": 0,
            "already_existing_count": len(preparation["already_existing"]),
            "blocked_count": len(preparation["blocked"]),
            "failed_count": len(preparation["failed"]),
        }
        if preparation["template_blocked"]:
            return result
        config = self._config(campaign_id)
        template = self.resolve_active_campaign_template(campaign_id)
        if not template:
            result["template_blocked"] = True
            return result
        for company_id in [
            str(row["id"]) for row in self.db.fetchall(
                "SELECT c.id FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id "
                "WHERE cc.campaign_id=? ORDER BY lower(c.company_name),c.id", (campaign_id,)
            )
        ]:
            if any(item.get("company_id") == company_id for item in preparation["blocked"]):
                continue
            if any(item.get("company_id") == company_id for item in preparation["already_existing"]):
                continue
            if any(item.get("company_id") == company_id for item in preparation["failed"]):
                continue
            # Recheck all mutable gates immediately before writing; the resolver
            # remains the sole eligibility authority for individual and bulk Drafts.
            eligibility = self.resolve_draft_eligibility(campaign_id, company_id)
            if not eligibility["eligible"]:
                item = {"company_id": company_id, "reasons": eligibility["friendly_reasons"]}
                result["blocked"].append(item)
                continue
            existing = self.db.fetchone(
                "SELECT id,status FROM outbound_messages WHERE campaign_id=? AND company_id=? ORDER BY created_at LIMIT 1",
                (campaign_id, company_id),
            )
            if existing:
                result["already_existing"].append({"company_id": company_id, "draft_id": existing["id"], "status": existing["status"]})
                continue
            row = self._draft_source_row(campaign_id, company_id)
            if not row:
                result["blocked"].append({"company_id": company_id, "reasons": ["This lead is no longer ready for drafting."]})
                continue
            try:
                missing = self._draft_preflight_missing(campaign_id, row, config, dict(template))
                if missing:
                    result["blocked"].append({
                        "company_id": company_id,
                        "reasons": [self._draft_missing_message(name) for name in missing],
                        "missing": missing,
                    })
                    continue
                with self.db.transaction():
                    draft = self._create_draft_for_row(campaign_id, row, config, dict(template), allow_ai=False)
                    if draft.get("status") != "draft":
                        raise ValueError("Draft requires review before it can be prepared.")
                result["created"].append({"company_id": company_id, **draft})
            except Exception:
                result["failed"].append({"company_id": company_id, "reason": "This draft could not be prepared."})
        result["created_count"] = len(result["created"])
        result["already_existing_count"] = len(result["already_existing"])
        result["blocked_count"] = len(result["blocked"])
        result["failed_count"] = len(result["failed"])
        result["ready"] = result["created_count"] + result["already_existing_count"]
        if result["created_count"]:
            current = self.campaign(campaign_id)["status"]
            if current in {CampaignState.RESEARCHED, CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND}:
                self._set_campaign_state(campaign_id, CampaignState.DRAFTED, {"drafted": result["created_count"], "bulk": True})
                self._set_campaign_state(campaign_id, CampaignState.TEST_READY)
        self.db.audit(
            "Drafts Prepared in Bulk", campaign_id, "campaign", campaign_id,
            {"created": result["created_count"], "already_existing": result["already_existing_count"],
             "blocked": result["blocked_count"], "failed": result["failed_count"]},
        )
        return result

    def delete_draft(self, campaign_id: str, message_id: str) -> None:
        row = self.db.fetchone(
            "SELECT id,status,production_queue_id FROM outbound_messages WHERE id=? AND campaign_id=?",
            (message_id, campaign_id),
        )
        if not row:
            raise KeyError(message_id)
        if row["status"] not in {"draft", "DRAFT_INCOMPLETE"}:
            raise ValueError("only unsent drafts can be reset")
        if row["production_queue_id"]:
            raise ValueError("draft is already referenced by Production and cannot be reset here")
        self.db.execute("DELETE FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        self.db.audit("Draft Reset", campaign_id, "outbound_message", message_id, {})

    def generate(self, campaign_id: str) -> dict[str, Any]:
        # Uploaded research may already include contacts, so no-AI users can
        # draft directly after import without requiring a pointless enrichment step.
        campaign = self.campaign(campaign_id)
        if campaign.get("deleted_at") or not campaign.get("restorable", 1):
            raise ValueError("archived or purged Campaign cannot create drafts")
        if campaign.get("production_paused_at"):
            raise ValueError("Campaign is paused; resume it before creating a draft")
        config = self._config(campaign_id)
        template_row = self.resolve_active_campaign_template(campaign_id)
        # Drafting is template-backed and fail-closed. Existing historical
        # drafts remain readable, but no new fallback copy is fabricated.
        if not template_row:
            return {"drafted": 0, "draft_incomplete": 0}
        template = dict(template_row)
        template_mappings = stored_or_inferred_mappings(
            template.get("subject_template"),
            blocks_from_template(template),
            template.get("variable_mappings_json"),
        )
        candidate_rows = self.db.fetchall("""SELECT c.*,ct.id AS contact_id,ct.name AS contact_name,ct.role AS contact_role,ct.business_email,ct.custom_fields_json AS contact_custom_fields
            FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id JOIN contacts ct ON ct.id=cc.contact_id
            WHERE cc.campaign_id=?""", (campaign_id,))
        rows = [row for row in candidate_rows
                if self.resolve_draft_eligibility(campaign_id, str(row["id"]))["eligible"]
                and not self.db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=? AND company_id=? AND status IN ('draft','DRAFT_INCOMPLETE')", (campaign_id, row["id"]))]
        template_requires_tracking = bool(template and any(
            marker in (template.get("subject_template", "") + template.get("body_template", ""))
            for marker in ("{tracking_url}", "{{tracking_url}}", "{tracked_website_url}", "{{tracked_website_url}}")
        ))
        generated = incomplete = 0
        for row in rows:
            if not row["business_email"]:
                continue
            # Keep bulk generation on the exact same rich renderer/snapshot path
            # as single-lead Draft creation. This avoids a plain-text-only
            # second implementation of rich content.
            if not (getattr(self.research, "generate_email", None) and config.email_mode.lower() in {"ai_generate", "ai_generate_and_edit"}) and template.get("rich_content_json"):
                created = self._create_draft_for_row(campaign_id, row, config, template)
                generated += 1
                incomplete += int(created.get("status") == "DRAFT_INCOMPLETE")
                continue
            destination_url = self.resolve_destination_url(config)
            facts = {r["field_name"]: json.loads(r["value_json"]) for r in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, row["id"]))}
            research_snapshot = {
                "official_website": row["website"] or "",
                "contact_name": row["contact_name"] or "",
                "contact_role": row["contact_role"] or "",
                "research_facts": facts,
            }
            # Direct destination links are the current product behavior.
            tracking_url = destination_url
            company_custom = json.loads(row["custom_fields_json"] or "{}")
            contact_custom = json.loads(row["contact_custom_fields"] or "{}")
            contact_name = row["contact_name"] or ""
            first_name = contact_name.split()[0] if contact_name.strip() else ""
            values: dict[str, Any] = {"first_name": first_name, "contact_name": contact_name, "contact_role": row["contact_role"] or "", "email": row["business_email"] or "", "company_name": row["company_name"], "country": row["country"], "state": row["admin_level_1"], "admin_level_1": row["admin_level_1"], "city": row["city"], "region_city": row["city"] or row["admin_level_1"] or "", "customer_type": row["customer_type"], "website": row["website"], "website_url": row["website"], "official_website": row["website"], "lead_website": row["website"], "destination_website_url": destination_url, "tracked_website_url": destination_url, "tracking_url": destination_url}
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
                subject_result = render_mapped_template(template["subject_template"], values, template_mappings)
                body_result = render_mapped_template(template["body_template"], values, template_mappings)
                subject, body = subject_result.text, body_result.text
            else:
                subject = f"A practical idea for {row['company_name']}"
                body = (f"Hi {contact_name or 'there'},\n\nI’m reaching out because {row['company_name']} looks like a strong fit for {config.product_or_service or config.customer_type}. "
                        f"{config.value_proposition or 'We help teams improve outcomes with a practical, low-friction approach.'}\n\n{config.cta}\n\nBest,\n{config.sender_account_id or 'Sales Team'}")
                subject_result, body_result = render_template(subject, values), render_template(body, values)
            subject, body = subject_result.text, body_result.text
            missing = sorted(set(subject_result.missing + body_result.missing + (["tracking_url"] if template_requires_tracking and not tracking_url else [])))
            status = "DRAFT_INCOMPLETE" if missing else "draft"
            self.db.execute("INSERT INTO outbound_messages(id,campaign_id,company_id,contact_id,sender_account_id,recipient_email,subject,body,template_id,template_version,template_name_snapshot,outreach_round,message_kind,status,tracking_url,missing_variables_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (f"out-{uuid.uuid4().hex[:12]}", campaign_id, row["id"], row["contact_id"], config.sender_account_id, row["business_email"], subject, body, config.template_id, config.template_version, template.get("name") if template else None, int(config.to_dict().get("outreach_round") or 1), "first_touch", status, tracking_url or None, json_dumps(missing), utc_now(), utc_now()))
            self.db.audit("Draft Generated", campaign_id, "company", row["id"], {"recipient": row["business_email"], "template_id": config.template_id, "personalization_fact_fields": personalization, "missing_variables": missing})
            generated += 1; incomplete += int(bool(missing))
        # Uploaded, manual, and agent-derived leads can be generated without an
        # automatic research provider.  Preserve post-TEST / approval lifecycle
        # states: this write creates snapshots but must never silently rewind a
        # Campaign from its current approval path.
        current = str(campaign["status"] or "")
        if current in {CampaignState.RESEARCHED, CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND}:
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
        # Rich Draft structure, inline-asset snapshot, and rendered HTML are immutable
        # delivery snapshots. The editor controls the subject and plain-text body only;
        # keep the plain alternative in sync without re-rendering current template data.
        self.db.execute("UPDATE outbound_messages SET subject=?,body=?,plain_body=?,status=?,missing_variables_json=?,updated_at=? WHERE id=?", (result_subject.text, result_body.text, result_body.text, status, json_dumps(missing), utc_now(), message_id))
        self.db.audit("Draft Edited", campaign_id, "outbound_message", message_id, {"missing_variables": missing})

    def _draft_render_values(self, row: Any) -> dict[str, Any]:
        """Rebuild the same safe merge values used when this Draft was created.

        Rich Draft edits re-render only the Draft's current blocks, never a
        mutable Template.  This lookup restores all normal customer, campaign,
        research, custom-field and tracking variables so a save cannot erase
        personalization that was present in the original snapshot.
        """
        company = self.db.fetchone("SELECT * FROM companies WHERE id=?", (row["company_id"],)) if row["company_id"] else None
        contact = self.db.fetchone("SELECT * FROM contacts WHERE id=?", (row["contact_id"],)) if row["contact_id"] else None
        campaign = self.campaign(str(row["campaign_id"]))
        config = CampaignConfig.from_dict(campaign["config"])
        company_data = dict(company) if company else {}
        contact_data = dict(contact) if contact else {}
        facts = {item["field_name"]: json.loads(item["value_json"]) for item in self.db.fetchall(
            "SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?",
            (row["campaign_id"], row["company_id"]),
        )}
        company_custom = _json_value(company_data.get("custom_fields_json"), {}) or {}
        contact_custom = _json_value(contact_data.get("custom_fields_json"), {}) or {}
        contact_name = str(contact_data.get("name") or "")
        destination_url = self.resolve_destination_url(config)
        values: dict[str, Any] = {
            "first_name": contact_name.split()[0] if contact_name.strip() else "",
            "contact_name": contact_name,
            "contact_role": str(contact_data.get("role") or ""),
            "email": str(contact_data.get("business_email") or ""),
            "company_name": str(company_data.get("company_name") or ""),
            "country": str(company_data.get("country") or ""),
            "state": str(company_data.get("admin_level_1") or ""),
            "admin_level_1": str(company_data.get("admin_level_1") or ""),
            "city": str(company_data.get("city") or ""),
            "region_city": str(company_data.get("city") or company_data.get("admin_level_1") or ""),
            "customer_type": str(company_data.get("customer_type") or ""),
            "website": str(company_data.get("website") or ""),
            "website_url": str(company_data.get("website") or ""),
            "official_website": str(company_data.get("website") or ""),
            "lead_website": str(company_data.get("website") or ""),
            "destination_website_url": destination_url,
            "tracked_website_url": str(row["tracking_url"] or ""),
            "tracking_url": str(row["tracking_url"] or ""),
        }
        for source in (facts, company_custom, contact_custom):
            if isinstance(source, dict):
                for key, value in source.items():
                    values.setdefault(normalize_variable_name(key), value)
        return values

    def update_draft_rich(self, campaign_id: str, message_id: str, *, subject: str, rich_content: Any) -> None:
        row = self.db.fetchone("SELECT * FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        if not row:
            raise KeyError(message_id)
        if row["status"] not in {"draft", "DRAFT_INCOMPLETE"}:
            raise ValueError("only unsent draft messages can be edited")
        blocks = normalize_blocks(rich_content)
        validate_blocks_assets(self.db, blocks)
        destination = _json_value(row["destination_website_snapshot_json"], {})
        destination_url = str((destination or {}).get("default_url") or "")
        rendered = render_blocks(self.db, blocks, self._draft_render_values(row), destination_url=row["tracking_url"] or destination_url, cid_prefix="draft")
        subject_result = render_template(str(subject or ""), self._draft_render_values(row))
        missing = sorted(set(subject_result.missing + rendered["missing"]))
        status = "DRAFT_INCOMPLETE" if missing else "draft"
        self.db.execute("""UPDATE outbound_messages SET subject=?,body=?,plain_body=?,html_body=?,rich_content_snapshot_json=?,asset_snapshot_json=?,status=?,missing_variables_json=?,updated_at=? WHERE id=?""", (subject_result.text, rendered["plain"], rendered["plain"], rendered["html"], json_dumps(rendered["blocks"]), json_dumps(rendered["assets"]), status, json_dumps(missing), utc_now(), message_id))
        self.db.audit("Draft Rich Content Edited", campaign_id, "outbound_message", message_id, {"block_count": len(blocks), "missing_variables": missing})

    def reset_draft_to_template(self, campaign_id: str, message_id: str) -> dict[str, Any]:
        """Explicitly re-render one editable Draft in place from its Campaign Template.

        A reset replaces only the unsent snapshot fields.  It deliberately keeps
        the same outbound message ID so audit history, links, and any future
        relationships remain stable.  TEST/Production records are immutable.
        """
        existing = self.db.fetchone(
            "SELECT * FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id)
        )
        if not existing:
            raise KeyError(message_id)
        if existing["status"] not in {"draft", "DRAFT_INCOMPLETE"}:
            raise ValueError("only unsent drafts can be reset")
        if existing["production_queue_id"]:
            raise ValueError("draft is already referenced by Production and cannot be reset here")
        eligibility = self.resolve_draft_eligibility(campaign_id, str(existing["company_id"]))
        if not eligibility["eligible"]:
            raise ValueError(self.draft_eligibility_message(eligibility))
        row = self._draft_source_row(campaign_id, str(existing["company_id"]))
        if not row:
            raise ValueError("This lead is no longer ready for drafting.")
        config = self._config(campaign_id)
        template = eligibility["template"]
        payload = self._render_draft_payload(campaign_id, row, config, dict(template))
        self.db.execute(
            """UPDATE outbound_messages SET
                contact_id=?,sender_account_id=?,recipient_email=?,subject=?,body=?,plain_body=?,html_body=?,
                rich_content_snapshot_json=?,asset_snapshot_json=?,destination_website_snapshot_json=?,
                template_id=?,template_version=?,status=?,tracking_url=?,missing_variables_json=?,updated_at=?
                WHERE id=? AND campaign_id=?""",
            (payload["contact_id"], payload["sender_account_id"], payload["recipient_email"], payload["subject"],
             payload["body"], payload["plain_body"], payload["html_body"], payload["rich_content_snapshot_json"],
             payload["asset_snapshot_json"], payload["destination_website_snapshot_json"], payload["template_id"],
             payload["template_version"], payload["status"], payload["tracking_url"], payload["missing_variables_json"],
             utc_now(), message_id, campaign_id),
        )
        self.db.audit(
            "Draft Reset to Template", campaign_id, "outbound_message", message_id,
            {"company_id": existing["company_id"], "template_id": payload["template_id"],
             "template_version": payload["template_version"], "same_draft_id": True},
        )
        return {"id": message_id, **{key: payload[key] for key in ("status", "missing_variables", "subject", "body", "plain_body", "html_body", "asset_snapshot")}}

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
        """Resolve the Campaign-bound sender and revalidate TEST eligibility."""
        if not config.sender_account_id:
            raise ValueError("Choose a Gmail sender before sending this TEST email.")
        row = self.db.fetchone(
            "SELECT email_address,provider,credential_reference,connection_status_json FROM email_accounts WHERE id=? AND active=1",
            (config.sender_account_id,),
        )
        if not row:
            raise ValueError("The Campaign Sender Account is missing or inactive.")
        provider = str(row["provider"] or "").lower()
        if provider != "fake" and not is_user_supported_email_provider(provider):
            raise ValueError("The Campaign Sender Account is unsupported in this version.")
        if provider != "fake":
            try:
                status = json.loads(row["connection_status_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                status = {}
            if not status.get("send", {}).get("ok"):
                raise ValueError("The Campaign Sender Account is not ready for sending. Test Sending in Settings first.")
            if not str(row["credential_reference"] or "").strip():
                raise ValueError("The Campaign Sender Account needs to be reconnected in Settings.")
        return str(row["email_address"])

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

    def send_test(
        self,
        campaign_id: str,
        draft_id: str | None = None,
        sender_account_id: str | None = None,
        test_recipient_id: str | None = None,
    ) -> dict[str, Any]:
        # Test delivery is also dependent on the current Campaign template
        # assignment.  Existing drafts remain visible for audit, but an
        # inactive/deleted/reassigned-away template must not pass TEST.
        if not self.resolve_active_campaign_template(campaign_id):
            raise ValueError("a usable active Campaign template is required")
        campaign = self.campaign(campaign_id)
        if campaign["status"] != CampaignState.TEST_READY:
            raise ValueError("campaign is not ready for test")
        config = self._config(campaign_id)
        if not config.sender_account_id:
            raise ValueError("Choose a Gmail sender before sending this TEST email.")
        if sender_account_id is not None and str(sender_account_id).strip() != str(config.sender_account_id):
            raise ValueError("The selected Sender Account does not match this Campaign.")
        sender_account = self.email_account(config.sender_account_id)
        is_real_test = str(sender_account.get("provider") or "").lower() != "fake"
        if is_real_test:
            if not config.test_recipient_id:
                raise ValueError("Choose a verified Test Recipient before sending this TEST email.")
            if test_recipient_id is not None and str(test_recipient_id).strip() != str(config.test_recipient_id):
                raise ValueError("The selected Test Recipient does not match this Campaign.")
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
        # Test sends always go only to the verified test recipient; they may
        # exercise a standalone draft fixture and are not customer outreach.
        drafts = self.db.fetchall("SELECT om.* FROM outbound_messages om WHERE om.campaign_id=? AND om.status='draft'" + where + " ORDER BY om.created_at", params)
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
        for draft_row in drafts:
            draft = dict(draft_row)
            body, tracking_token = draft["body"], None
            html_body = draft.get("html_body") or ""
            # A real TEST is the exact customer-facing Draft delivered only to
            # the Campaign-bound verified Test Recipient. Do not substitute a
            # visible TEST tracking URL: subject, plain body, HTML body, images,
            # and links must remain production-identical. Legacy local DEMO
            # fixtures retain their isolated test tracking behavior below.
            if mode == "DEMO" and draft["tracking_url"]:
                production_link = self.db.fetchone("SELECT * FROM tracking_links WHERE tracking_url=?", (draft["tracking_url"],))
                if production_link:
                    link = dict(production_link)
                    test_tracking = self.tracking.create_link(campaign_id, link["base_destination_url"] or link["destination_url"], company_id=link.get("company_id"), contact_id=link.get("contact_id"), country=link.get("country") or "", admin_level_1=link.get("admin_level_1") or "", admin_level_2=link.get("admin_level_2") or "", city=link.get("city") or "", customer_type=link.get("customer_type") or "", template_id=link.get("template_id"), template_version=link.get("template_version"), sender_account_id=link.get("sender_account_id"), campaign_name=config.name, campaign_slug=config.campaign_slug, company_name=link.get("company_name") or "", website_resource_id=config.destination_website_id, research_snapshot=json.loads(link.get("research_snapshot_json") or "{}"), test_or_production="TEST")
                    body = body.replace(str(draft["tracking_url"]), test_tracking["tracking_url"])
                    tracking_token, last_token = test_tracking["id"], test_tracking["id"]
                    test_tracking_urls.append(test_tracking["tracking_url"])
                    if html_body:
                        html_body = html_body.replace(str(draft["tracking_url"]), test_tracking["tracking_url"])
            inline_assets: list[dict[str, Any]] = []
            if html_body and draft.get("asset_snapshot_json"):
                for snapshot in json.loads(draft["asset_snapshot_json"] or "[]"):
                    asset = get_asset(self.db, snapshot.get("asset_id"), include_deleted=True)
                    if not asset or not asset["path"].is_file() or asset.get("sha256") != snapshot.get("sha256"):
                        raise ValueError("historical rich Draft asset snapshot is unavailable")
                    inline_assets.append({**snapshot, "bytes": asset["path"].read_bytes()})
            result = self.email.send_email(sender=sender, recipient=recipient_email, subject=draft["subject"], body=body, html_body=html_body or None, inline_assets=inline_assets or None, live=False, metadata={"campaign_id": campaign_id, "sender_account_id": config.sender_account_id, "mode": mode, "test_recipient_id": recipient["id"] if recipient else None, "recipient_source": "verified_test_recipient" if recipient else "demo_test_recipient", "campaign_recipient": False, "original_lead_recipient": draft["recipient_email"], "test_only": True})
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
    def monitor_production_inbox(self, campaign_id: str, inbox: Any | None = None) -> dict[str, Any]:
        """Checkpointed, thread-matched Production reply monitoring."""
        cfg = self._config(campaign_id); sender_id = str(cfg.sender_account_id or "")
        sender = self.email_account(sender_id) if sender_id else None
        if not sender or (sender.get("provider") != "fake" and not is_user_supported_email_provider(sender.get("provider"))):
            return {"matched": 0, "mode": "PRODUCTION", "status": "sender_provider_unsupported"}
        rows = self.db.fetchall("SELECT q.provider_message_id,q.recipient_email_snapshot FROM production_queue q WHERE q.campaign_id=? AND q.status='SENT' AND q.provider_message_id IS NOT NULL", (campaign_id,))
        known = {str(r["provider_message_id"]) for r in rows}; allowed = {str(r["recipient_email_snapshot"]) for r in rows}
        checkpoint = self.db.fetchone("SELECT last_processed_uid FROM mailbox_checkpoints WHERE sender_account_id=?", (sender_id,))
        seen = {str(r["provider_uid"]) for r in self.db.fetchall("SELECT provider_uid FROM inbound_messages WHERE campaign_id=? AND delivery_mode='PRODUCTION' AND provider_uid IS NOT NULL", (campaign_id,))}
        if checkpoint and checkpoint["last_processed_uid"]: seen.add(str(checkpoint["last_processed_uid"]))
        reader = inbox or self.email
        fetch = getattr(reader, "fetch_production_replies", None)
        if not fetch: return {"matched": 0, "mode": "PRODUCTION", "status": "monitor_not_available"}
        messages = fetch(sender_account_id=sender_id, campaign_id=campaign_id, known_message_ids=known, allowed_senders=allowed, seen_uids=seen)
        processed = 0; last_uid = None
        for message in messages:
            # Defense in depth: a connector must already return only matching
            # threads, but never hand arbitrary inbox content to the reply gate
            # if an adapter is buggy, mocked, or broadened in a future change.
            headers = message.headers or {}
            sender = normalize_email(message.sender_email)
            if (headers.get("X-Outreach-Agent-Production-Matched") != "true"
                    or sender not in {normalize_email(value) for value in allowed}
                    or not self._thread_header_matches(headers, known)):
                self.db.audit("Unrelated Inbox Message Ignored", campaign_id, "inbound_message", message.message_id, {"mode": "PRODUCTION"})
                continue
            result = self.process_inbound(campaign_id, message)
            if result.get("status") != "ignored_unrelated":
                processed += 1
                last_uid = headers.get("X-Provider-UID") or last_uid
        self.db.execute("INSERT INTO mailbox_checkpoints(sender_account_id,last_checked_at,last_processed_uid,last_processed_message_id,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(sender_account_id) DO UPDATE SET last_checked_at=excluded.last_checked_at,last_processed_uid=COALESCE(excluded.last_processed_uid,mailbox_checkpoints.last_processed_uid),last_processed_message_id=excluded.last_processed_message_id,updated_at=excluded.updated_at", (sender_id, utc_now(), last_uid, messages[-1].message_id if messages else None, utc_now()))
        return {"matched": processed, "scanned": len(messages), "mode": "PRODUCTION"}

    def _outbound_for_reply(self, campaign_id: str, headers: dict[str, Any]) -> str | None:
        """Resolve only RFC threading IDs to the immutable outbound snapshot."""
        candidates = [str(headers.get("In-Reply-To") or "").strip()]
        refs = headers.get("References") or ""
        candidates.extend(str(refs).split())
        for value in candidates:
            if not value:
                continue
            row = self.db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=? AND provider_message_id=?", (campaign_id, value))
            if row:
                return str(row["id"])
        return None

    def _reply_rule_matches(self, rule: dict[str, Any], *, campaign_id: str, outbound_id: str | None, clean_reply_text: str) -> bool:
        """Evaluate one stored deterministic rule against clean inbound text."""
        outbound = self.db.fetchone(
            "SELECT template_id,template_version,outreach_round FROM outbound_messages WHERE id=?", (outbound_id,)
        ) if outbound_id else None
        if rule.get("scope_campaign_id") and rule["scope_campaign_id"] != campaign_id:
            return False
        if rule.get("scope_template_id") and (not outbound or rule["scope_template_id"] != outbound["template_id"]):
            return False
        if rule.get("scope_template_version") is not None and (not outbound or int(rule["scope_template_version"]) != int(outbound["template_version"] or 0)):
            return False
        if rule.get("scope_outreach_round") is not None and (not outbound or int(rule["scope_outreach_round"]) != int(outbound["outreach_round"] or 1)):
            return False
        text = str(clean_reply_text or "").casefold()
        match_any = [str(v).casefold() for v in _json_value(rule.get("match_any_json"), []) if str(v).strip()]
        match_all = [str(v).casefold() for v in _json_value(rule.get("match_all_json"), []) if str(v).strip()]
        excludes = [str(v).casefold() for v in _json_value(rule.get("exclude_json"), []) if str(v).strip()]
        return not ((match_any and not any(value in text for value in match_any))
                    or (match_all and not all(value in text for value in match_all))
                    or any(value in text for value in excludes))

    def _matching_reply_rules(self, *, campaign_id: str, outbound_id: str | None, clean_reply_text: str) -> list[dict[str, Any]]:
        """Return all matching business rules in an explicit stable order."""
        rows = self.db.fetchall(
            "SELECT * FROM reply_classification_rules WHERE active=1 ORDER BY priority ASC, created_at ASC, id ASC"
        )
        return [dict(raw) for raw in rows if self._reply_rule_matches(dict(raw), campaign_id=campaign_id, outbound_id=outbound_id, clean_reply_text=clean_reply_text)]

    def _matching_reply_rule(self, *, campaign_id: str, outbound_id: str | None, clean_reply_text: str) -> dict[str, Any] | None:
        """Find the first explicit, active business rule in stable priority order."""
        matches = self._matching_reply_rules(campaign_id=campaign_id, outbound_id=outbound_id, clean_reply_text=clean_reply_text)
        return matches[0] if matches else None

    def preview_reply_rule(self, rule_id: str) -> list[str]:
        """Read-only historical match preview; it never changes classifications."""
        row = self.db.fetchone("SELECT * FROM reply_classification_rules WHERE id=?", (rule_id,))
        if not row:
            raise ValueError("Classification rule is unavailable.")
        rule = dict(row)
        inbound_rows = self.db.fetchall("SELECT id,campaign_id,outbound_message_id,clean_reply_text,body FROM inbound_messages ORDER BY received_at DESC,id DESC")
        return [str(item["id"]) for item in inbound_rows if self._reply_rule_matches(
            rule, campaign_id=str(item["campaign_id"]), outbound_id=item["outbound_message_id"],
            clean_reply_text=str(item["clean_reply_text"] or item["body"] or ""),
        )]

    def apply_reply_rule_to_matching(self, rule_id: str, *, actor: str = "user") -> int:
        """Explicitly reclassify eligible historical matches with an audit trail.

        Manual decisions and deterministic safety outcomes remain authoritative;
        editing a rule cannot silently overwrite either type of historical fact.
        """
        rule_row = self.db.fetchone("SELECT * FROM reply_classification_rules WHERE id=? AND active=1", (rule_id,))
        if not rule_row:
            raise ValueError("Classification rule is unavailable or disabled.")
        rule = dict(rule_row)
        changed = 0
        for inbound_id in self.preview_reply_rule(rule_id):
            current = self.db.fetchone("SELECT source FROM reply_classifications WHERE inbound_message_id=?", (inbound_id,))
            if current and str(current["source"] or "") in {"manual", "system_safety_rule"}:
                continue
            self.set_reply_category(inbound_id, str(rule["category_key"]), actor=actor, source="custom_rule_historical", rule_id=rule_id)
            changed += 1
        return changed

    def set_reply_category(self, inbound_id: str, category: str, *, actor: str = "user", source: str = "manual", rule_id: str | None = None) -> None:
        """Persist a user/reclassification decision without changing raw evidence."""
        category = str(category or "").upper()
        inbound = self.db.fetchone("SELECT id,campaign_id,sender_email,contact_id FROM inbound_messages WHERE id=?", (inbound_id,))
        allowed = self.db.fetchone("SELECT key FROM reply_categories WHERE key=? AND active=1", (category,))
        current = self.db.fetchone("SELECT category,details_json,source FROM reply_classifications WHERE inbound_message_id=?", (inbound_id,))
        if not inbound or not allowed:
            raise ValueError("Reply category is unavailable.")
        stored_current = str(current["category"] or "").upper() if current else ""
        # Keep user-defined category keys intact.  Canonicalization is only for
        # legacy/provider intent labels that do not correspond to a persisted
        # Reply category; otherwise a custom category would be mistakenly
        # reduced to the Needs Review fallback on every manual update.
        current_category = self.db.fetchone("SELECT key FROM reply_categories WHERE key=?", (stored_current,)) if stored_current else None
        old = stored_current if current_category else canonical_reply_category(stored_current)
        details = json.loads((current["details_json"] if current else "") or "{}")
        gate = details.get("gate") if isinstance(details, dict) else None
        current_source = str(current["source"] if current and "source" in current.keys() else "") if current else ""
        if (
            (gate and old in {"UNSUBSCRIBE", "INVALID_MAILBOX"})
            or (current_source == "system_safety_rule" and old in {"UNSUBSCRIBE", "INVALID_MAILBOX"})
        ) and category != old:
            raise ValueError("A mandatory safety classification cannot be weakened.")
        now = utc_now()
        self.db.execute("INSERT INTO reply_classification_history(inbound_message_id,previous_category,new_category,source,rule_id,changed_at,actor,details_json) VALUES(?,?,?,?,?,?,?,?)", (inbound_id, old, category, source, rule_id, now, actor, json_dumps({"preserved_previous": old})))
        self.db.execute("INSERT INTO reply_classifications(inbound_message_id,intent,category,confidence,rationale,details_json,source,rule_id,created_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(inbound_message_id) DO UPDATE SET intent=excluded.intent,category=excluded.category,rationale=excluded.rationale,source=excluded.source,rule_id=excluded.rule_id,details_json=excluded.details_json", (inbound_id, category, category, 1.0 if source == "manual" else None, "Changed manually" if source == "manual" else "Applied classification rule", json_dumps({"previous_category": old, "source": source}), source, rule_id, now))
        if category == "UNSUBSCRIBE":
            self.suppression.add("global", "EMAIL", inbound["sender_email"], "reply unsubscribe", "reply_manual_classification")
        elif category == "INVALID_MAILBOX" and inbound["contact_id"]:
            self.db.execute("UPDATE contacts SET status='INVALID',email_status='INVALID' WHERE id=?", (inbound["contact_id"],))
        self.db.audit("Reply Classification Changed", inbound["campaign_id"], "inbound_message", inbound_id, {"previous_category": old, "category": category, "source": source})

    def process_inbound(self, campaign_id: str, message: InboundMessage) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        config = self._config(campaign_id)
        headers = message.headers or {}
        account = self.email_account(config.sender_account_id or "")
        production_mode = headers.get("X-Outreach-Agent-Production-Matched") == "true"
        test_mode = not production_mode and account["provider"] != "fake"
        recipient = self.test_recipient(config.test_recipient_id, verified=True) if test_mode and config.test_recipient_id else None
        if production_mode and headers.get("X-Outreach-Agent-Production-Matched") != "true":
            self.db.audit("Unrelated Inbox Message Ignored", campaign_id, "inbound_message", message.message_id, {})
            return {"status": "ignored_unrelated", "mode": "PRODUCTION"}
        if test_mode and (not recipient or normalize_email(message.sender_email) != recipient["email_address"] or headers.get("X-Outreach-Agent-Test-Matched") != "true"):
            # Never classify arbitrary/private inbox mail as a test reply.
            self.db.audit("Unrelated Inbox Message Ignored", campaign_id, "inbound_message", message.message_id, {})
            return {"status": "ignored_unrelated", "mode": "TEST"}
        row = None if test_mode else self.db.fetchone("SELECT id,company_id FROM contacts WHERE business_email=?", (normalize_email(message.sender_email),))
        company_id = row["company_id"] if row else None
        contact_id = row["id"] if row else message.contact_id
        inbound_id = message.message_id
        if self.db.fetchone("SELECT id FROM inbound_messages WHERE id=?", (inbound_id,)):
            return {"status": "duplicate", "mode": "TEST" if test_mode else "PRODUCTION" if production_mode else "DEMO"}
        clean_reply_text = message.clean_reply_text or AccountEmailRouter.extract_clean_reply_text(message.body)
        outbound_id = self._outbound_for_reply(campaign_id, headers)
        self.db.execute("INSERT OR IGNORE INTO inbound_messages(id,campaign_id,company_id,contact_id,outbound_message_id,sender_email,subject,body,clean_reply_text,headers_json,in_reply_to,references_json,provider_uid,delivery_mode,test_recipient_id,received_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (inbound_id, campaign_id, company_id, contact_id, outbound_id, normalize_email(message.sender_email), message.subject, message.body, clean_reply_text, json_dumps(headers), headers.get("In-Reply-To", ""), json_dumps(headers.get("References", "").split()), headers.get("X-Provider-UID", ""), "TEST" if test_mode else "PRODUCTION" if production_mode else "DEMO", recipient["id"] if recipient else None, utc_now()))
        gate = gate_message(message.subject, message.sender_email, clean_reply_text)
        if gate:
            category = canonical_reply_category(gate=gate)
            self.db.execute("INSERT OR REPLACE INTO message_types(inbound_message_id,category,effective_reply,details_json) VALUES(?,?,?,?)", (inbound_id, gate["category"], int(gate["effective_reply"]), json_dumps(gate)))
            if not test_mode:
                self.db.execute("INSERT OR REPLACE INTO reply_classifications(inbound_message_id,intent,category,confidence,rationale,details_json,source,rule_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (inbound_id, category, category, 1.0, "Deterministic reply safety rule", json_dumps({"gate": gate}), "system_safety_rule", None, utc_now()))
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
            return {"status": target, "mode": "TEST" if test_mode else "PRODUCTION" if production_mode else "DEMO", **gate}
        self.db.execute("UPDATE inbound_messages SET message_type='human',processed_at=? WHERE id=?", (utc_now(), inbound_id))
        self.db.execute("INSERT OR REPLACE INTO message_types(inbound_message_id,category,effective_reply,details_json) VALUES(?,?,?,?)", (inbound_id, "human_reply", 1, json_dumps({"version": VERSION})))
        self.db.execute("INSERT OR REPLACE INTO reply_classifications(inbound_message_id,intent,category,confidence,rationale,details_json,source,rule_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (inbound_id, "pending", "NEEDS_REVIEW", 0, "waiting for classifier", "{}", "automatic", None, utc_now()))
        self._set_provider_scope(self.classifier, campaign_id, company_id)
        classification = self.classifier.classify(clean_reply_text)
        intent = str(classification.get("intent") or classification.get("category") or "NEEDS_REVIEW").upper()
        category = canonical_reply_category(intent)
        custom_rule = self._matching_reply_rule(campaign_id=campaign_id, outbound_id=outbound_id, clean_reply_text=clean_reply_text)
        source = "automatic"
        if custom_rule:
            category = str(custom_rule["category_key"])
            source = "custom_rule"
        self.db.execute("UPDATE reply_classifications SET intent=?,category=?,confidence=?,rationale=?,details_json=?,source=?,rule_id=? WHERE inbound_message_id=?", (intent, category, classification.get("confidence"), "Matched custom classification rule" if custom_rule else classification.get("rationale"), json_dumps({"classifier": classification, "category": category, "rule_id": custom_rule.get("id") if custom_rule else None}), source, custom_rule.get("id") if custom_rule else None, inbound_id))
        self.db.audit("Human Reply Classified", campaign_id, "inbound_message", inbound_id, {**classification, "category": category, "source": source})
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
            state = {"INTERESTED": CampaignState.HUMAN_REVIEW, "DO_NOT_CONTACT": CampaignState.SUPPRESSED if suppress_classified_dnc else CampaignState.HUMAN_REVIEW, "NOT_INTERESTED": CampaignState.HUMAN_REVIEW, "REDIRECT_CONTACT": CampaignState.HUMAN_REVIEW, "FORWARDED_NEW_CONTACT": CampaignState.HUMAN_REVIEW, "OTHER_HUMAN_REPLY": CampaignState.HUMAN_REVIEW, "HUMAN_REVIEW": CampaignState.HUMAN_REVIEW, "NEEDS_REVIEW": CampaignState.HUMAN_REVIEW}.get(intent, CampaignState.HUMAN_REVIEW)
            self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (state, utc_now(), campaign_id, company_id))
        if intent == "DO_NOT_CONTACT" and suppress_classified_dnc:
            self.suppression.add("global", "EMAIL", message.sender_email, "classified do-not-contact under campaign policy", "reply_classifier")
        elif intent == "DO_NOT_CONTACT":
            self.db.audit("Ordinary Rejection Needs Review", campaign_id, "inbound_message", inbound_id, {"intent": intent, "policy": config.ordinary_rejection_policy})
        elif category == "INTERESTED":
            # Replies is the single result center.  Keep legacy channel code dormant;
            # classified replies are never forwarded to an external group/channel.
            self.db.audit("Interested Reply Available in Replies", campaign_id, "inbound_message", inbound_id, {"category": category, "source": source})
        elif intent in {"REDIRECT_CONTACT", "FORWARDED_NEW_CONTACT"}:
            # A reply can nominate a new contact, but it is evidence for a human
            # reviewer—not permission to enroll or email that address.
            candidate = {key: classification.get(key, "") for key in ("extracted_contact_email", "extracted_contact_name", "extracted_contact_role")}
            self.db.audit("New Contact Candidate Needs Review", campaign_id, "inbound_message", inbound_id, {"candidate": candidate, "next_action": "review before adding or contacting"})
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

    def create_followup_campaign(self, campaign_id: str, *, template_id: str | None = None,
                                 template_version: int | None = None) -> dict[str, Any]:
        """Create a new, manually reviewed follow-up round; never send it.

        The round is a normal Campaign so it reuses Template selection, variable
        mapping, Draft snapshots, TEST safety and Production gates rather than
        introducing a second send engine.
        """
        source = self.campaign(campaign_id)
        source_config = self._config(campaign_id)
        next_round = int(source_config.to_dict().get("outreach_round") or 1) + 1
        template_id = template_id or None
        if template_id:
            template = self.template(template_id, include_deleted=False)
            if not template or template.get("archived_at") or template.get("deleted_at"):
                raise ValueError("Follow-up template is unavailable")
            template_version = int(template_version or template.get("current_version") or 0) or None
        config = CampaignConfig.from_dict(source_config.to_dict())
        config.name = f"{source['name']} — Follow-up {next_round}"
        config.template_id, config.template_version = template_id, template_version
        config.follow_up_rules = {"enabled": False, "delay_days": source_config.follow_up_rules.get("delay_days", 5), "max_steps": 1}
        payload = config.to_dict()
        payload["parent_campaign_id"] = campaign_id
        payload["outreach_round"] = next_round
        config = CampaignConfig.from_dict(payload)
        followup_id = self.create_campaign(config, live_send=False)
        # `create_campaign` intentionally stores only declared dataclass fields;
        # retain round lineage as non-technical campaign metadata in config_json.
        row = self.campaign(followup_id)
        stored = dict(row["config"]); stored["parent_campaign_id"] = campaign_id; stored["outreach_round"] = next_round
        self.db.execute("UPDATE campaigns SET config_json=?,updated_at=? WHERE id=?", (json_dumps(stored), utc_now(), followup_id))
        excluded = {"INTERESTED", "NOT_INTERESTED", "UNSUBSCRIBE", "INVALID_MAILBOX", "AUTO_REPLY", "FORWARDED_NEW_CONTACT", "NEEDS_REVIEW"}
        candidates = self.db.fetchall("""
            SELECT DISTINCT om.company_id,om.contact_id,c.company_name,ct.business_email,ct.status AS contact_status,
                   cc.qualification_status,cc.geography_status
            FROM outbound_messages om
            JOIN campaign_contacts cc ON cc.campaign_id=om.campaign_id AND cc.company_id=om.company_id
            JOIN companies c ON c.id=om.company_id
            LEFT JOIN contacts ct ON ct.id=om.contact_id
            WHERE om.campaign_id=? AND om.status='sent' AND COALESCE(om.delivery_mode,'PRODUCTION')!='TEST'
              AND cc.removed_at IS NULL
        """, (campaign_id,))
        copied = blocked_count = 0
        for row in candidates:
            data = dict(row)
            category_rows = self.db.fetchall("""
                SELECT rc.category,rc.intent FROM reply_classifications rc
                JOIN inbound_messages im ON im.id=rc.inbound_message_id
                WHERE im.campaign_id=? AND im.company_id=?
            """, (campaign_id, data["company_id"]))
            categories = {canonical_reply_category(item["intent"]) if not item["category"] else str(item["category"]).upper() for item in category_rows}
            suppression_blocked, _ = self.suppression.blocked(campaign_id, data.get("business_email") or "", data.get("company_name") or "", source_config.no_go_list_ids)
            # User-created exclusion sets are campaign-scoped follow-up decisions,
            # not a replacement for global suppression. Match stable source
            # identity (company/contact/email) so fresh eligibility still runs.
            custom_exclusion = self.db.fetchone(
                "SELECT id FROM followup_exclusion_entries WHERE campaign_id=? AND "
                "(company_id=? OR (contact_id IS NOT NULL AND contact_id=?) "
                "OR (email IS NOT NULL AND lower(email)=lower(?))) "
                "AND (exclude_until IS NULL OR exclude_until>?) LIMIT 1",
                (campaign_id, data.get("company_id"), data.get("contact_id"), data.get("business_email") or "", utc_now()),
            )
            invalid = str(data.get("contact_status") or "active").upper() in {"BOUNCED", "INVALID", "DO_NOT_CONTACT"}
            eligible = (self.production._is_qualified(data.get("qualification_status")) and data.get("geography_status") == "IN_SCOPE"
                        and bool(data.get("business_email")) and not invalid and not suppression_blocked
                        and not custom_exclusion and not (categories & excluded))
            if not eligible:
                blocked_count += 1
                continue
            now = utc_now()
            self.db.execute("INSERT OR IGNORE INTO campaign_contacts(campaign_id,company_id,contact_id,qualification_status,exclusion_reason,qualification_reason,qualification_confidence,current_state,first_seen_at,geography_status,geography_reason,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (followup_id, data["company_id"], data.get("contact_id"), "qualified", "", "Fresh follow-up eligibility check passed", 1.0, CampaignState.CONTACT_FOUND, now, "IN_SCOPE", "Inherited only after fresh safety check", now))
            copied += 1
        self.db.audit("Follow-up Campaign Created", followup_id, "campaign", followup_id,
                      {"parent_campaign_id": campaign_id, "round": next_round, "eligible_leads": copied, "blocked_leads": blocked_count})
        return {"campaign_id": followup_id, "parent_campaign_id": campaign_id, "round": next_round,
                "eligible_leads": copied, "blocked_leads": blocked_count}

    def create_followups(self, campaign_id: str) -> int:
        """Legacy DEMO/TEST scheduler projection; never sends production email.

        Ordinary follow-up is created through ``create_followup_campaign`` and
        performs stricter fresh eligibility checks before copying any leads.
        """
        config = self._config(campaign_id)
        rules = config.follow_up_rules
        if not rules.get("enabled"):
            return 0
        rows = self.db.fetchall("SELECT om.company_id,om.contact_id FROM outbound_messages om JOIN campaign_contacts cc ON cc.campaign_id=om.campaign_id AND cc.company_id=om.company_id WHERE om.campaign_id=? AND om.status='sent' AND cc.removed_at IS NULL AND cc.geography_status='IN_SCOPE' AND COALESCE(om.delivery_mode,'DEMO') != 'PRODUCTION'", (campaign_id,))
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
    def draft_snapshot_asset(self, campaign_id: str, draft_id: str, asset_id: str) -> dict[str, Any] | None:
        """Return one image only when it is pinned by this immutable Draft.

        The normal Asset Library route intentionally hides soft-deleted files.
        Draft Preview is different: it may render a historical snapshot while
        the Asset is still recoverable in Trash.  This method makes that narrow
        exception explicit and verifies campaign ownership, draft ownership,
        snapshot membership, and immutable SHA-256 before exposing local bytes.
        """
        draft = self.db.fetchone(
            "SELECT asset_snapshot_json FROM outbound_messages WHERE id=? AND campaign_id=?",
            (draft_id, campaign_id),
        )
        if not draft:
            return None
        try:
            snapshots = json.loads(draft["asset_snapshot_json"] or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        snapshot = next((item for item in snapshots if isinstance(item, dict) and str(item.get("asset_id") or "") == str(asset_id)), None)
        if not snapshot:
            return None
        asset = get_asset(self.db, asset_id, include_deleted=True)
        if not asset or asset.get("purged_at") or not asset["path"].is_file():
            return None
        if str(asset.get("sha256") or "") != str(snapshot.get("sha256") or ""):
            return None
        return asset

    def preview(self, campaign_id: str) -> list[dict[str, Any]]:
        # Preview is a read-only projection of immutable Draft snapshots. Keep
        # rich fields here so the UI never needs to re-render a mutable Template.
        return [dict(x) for x in self.db.fetchall(
            "SELECT id,company_id,contact_id,recipient_email,subject,body,html_body,plain_body,rich_content_snapshot_json,asset_snapshot_json,destination_website_snapshot_json,tracking_url,status,missing_variables_json,template_id,template_version,created_at,updated_at FROM outbound_messages WHERE campaign_id=? ORDER BY created_at,id",
            (campaign_id,),
        )]

    def status(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        counts = {row["status"]: row["n"] for row in self.db.fetchall("SELECT status,COUNT(*) AS n FROM outbound_messages WHERE campaign_id=? GROUP BY status", (campaign_id,))}
        contacts = {row["current_state"]: row["n"] for row in self.db.fetchall("SELECT current_state,COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=? GROUP BY current_state", (campaign_id,))}
        return {"campaign": campaign, "outbound": counts, "contacts": contacts}

    def analytics(self, campaign_id: str) -> dict[str, Any]:
        """Actionable metrics derived only from durable send, reply and tracking records."""
        sent = int(self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status='sent' AND COALESCE(delivery_mode,'PRODUCTION')!='TEST'", (campaign_id,))["n"])
        replies = int(self.db.fetchone("SELECT COUNT(*) n FROM inbound_messages WHERE campaign_id=? AND COALESCE(delivery_mode,'PRODUCTION')!='TEST'", (campaign_id,))["n"])
        human = int(self.db.fetchone("SELECT COUNT(*) n FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=? AND mt.effective_reply=1 AND COALESCE(im.delivery_mode,'PRODUCTION')!='TEST'", (campaign_id,))["n"])
        categories = {str(row["category"]): int(row["n"]) for row in self.db.fetchall("""
            SELECT COALESCE(NULLIF(rc.category,''), rc.intent) AS category,COUNT(*) AS n
            FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id
            WHERE im.campaign_id=? AND COALESCE(im.delivery_mode,'PRODUCTION')!='TEST'
            GROUP BY COALESCE(NULLIF(rc.category,''), rc.intent)
        """, (campaign_id,))}
        def cat(*values: str) -> int:
            return sum(categories.get(value, 0) for value in values)
        click_metrics = {row["event_type"]: dict(row) for row in self.db.fetchall(
            "SELECT event_type,COUNT(*) AS clicks,COUNT(DISTINCT tracking_token_id) AS unique_clickers,MIN(clicked_at) AS first_clicked_at,MAX(clicked_at) AS last_clicked_at FROM tracking_click_events WHERE campaign_id=? GROUP BY event_type", (campaign_id,)
        )}
        production = click_metrics.get("PRODUCTION_CLICK", {})
        test = click_metrics.get("TEST_CLICK", {})
        production_clicks, production_unique = int(production.get("clicks", 0)), int(production.get("unique_clickers", 0))
        test_clicks, test_unique = int(test.get("clicks", 0)), int(test.get("unique_clickers", 0))
        def rate(n: int, d: int) -> float: return round(n / d, 4) if d else 0.0
        breakdown = [dict(row) for row in self.db.fetchall(
            "SELECT country,admin_level_1,admin_level_2,city,customer_type,company_name,template_id,template_version,sender_account_id,test_or_production,COUNT(*) AS tracking_links,COALESCE(SUM(click_count),0) AS total_clicks,MIN(first_clicked_at) AS first_clicked_at,MAX(last_clicked_at) AS last_clicked_at FROM tracking_links WHERE campaign_id=? GROUP BY country,admin_level_1,admin_level_2,city,customer_type,company_name,template_id,template_version,sender_account_id,test_or_production ORDER BY test_or_production,country,admin_level_1,admin_level_2,city,company_name", (campaign_id,)
        )]
        followup = self.db.fetchone("SELECT COUNT(*) AS total,SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) AS sent,SUM(CASE WHEN status IN ('suppressed','held_for_approval') THEN 1 ELSE 0 END) AS held FROM followups WHERE campaign_id=?", (campaign_id,))
        test_sent = int(self.db.fetchone("SELECT COUNT(*) n FROM test_send_audits WHERE campaign_id=? AND status='sent'", (campaign_id,))["n"])
        test_replies = int(self.db.fetchone("SELECT COUNT(*) n FROM inbound_messages WHERE campaign_id=? AND COALESCE(delivery_mode,'PRODUCTION')='TEST'", (campaign_id,))["n"])
        test_interested = int(self.db.fetchone("SELECT COUNT(*) n FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id WHERE im.campaign_id=? AND COALESCE(im.delivery_mode,'PRODUCTION')='TEST' AND COALESCE(NULLIF(rc.category,''),rc.intent)='INTERESTED'", (campaign_id,))["n"])
        return {"campaign_id": campaign_id, "sent": sent, "sent_tests": test_sent, "delivered": None,
                "replies": replies, "human_replies": human, "auto_replies": cat("AUTO_REPLY"), "bounces": cat("INVALID_MAILBOX"),
                "interested_replies": cat("INTERESTED"), "do_not_contact": cat("UNSUBSCRIBE"), "not_interested": cat("NOT_INTERESTED"),
                "unsubscribes": cat("UNSUBSCRIBE"), "redirected_contacts": cat("FORWARDED_NEW_CONTACT"), "human_review": cat("NEEDS_REVIEW"),
                "invalid_or_bounced": cat("INVALID_MAILBOX"), "website_clicks": production_clicks, "production_clicks": production_clicks,
                "production_unique_clickers": production_unique, "test_clicks": test_clicks, "test_unique_clickers": test_unique,
                "production_first_clicked_at": production.get("first_clicked_at"), "production_last_clicked_at": production.get("last_clicked_at"),
                "test_first_clicked_at": test.get("first_clicked_at"), "test_last_clicked_at": test.get("last_clicked_at"),
                "reply_rate": rate(replies, sent), "interested_rate": rate(cat("INTERESTED"), human), "click_rate": rate(production_unique, sent),
                "test_replies": test_replies, "test_interested": test_interested, "test_emails_sent": test_sent,
                "followup_total": int(followup["total"] or 0), "followup_sent": int(followup["sent"] or 0), "followup_held": int(followup["held"] or 0), "breakdown": breakdown}

    def _count_intent(self, campaign_id: str, intent: str) -> int:
        return self.db.fetchone("SELECT COUNT(*) n FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id WHERE im.campaign_id=? AND rc.intent=?", (campaign_id, intent))["n"]


def demo_config(sender_account_id: str, test_channel_id: str, template: tuple[str, int] | None = None) -> CampaignConfig:
    return CampaignConfig(name="Demo California Golf Outreach", customer_type="Golf Course", icp_description="Commercial golf courses with official websites", include_conditions=["private"], exclude_conditions=["mini golf", "golf shop"], country="US", admin_level_1=["California"], research_fields=["Company Name", "Official Website", "Private / Public", "Number of Holes"], custom_research_fields=["Recent Renovation"], research_notes="Prioritize real commercial facilities.", target_recipient_role="General Manager", product_or_service="course maintenance support", value_proposition="We help commercial facilities reduce maintenance friction.", cta="Would you be open to a short conversation?", website_url="https://example.com/landing", sender_account_id=sender_account_id, email_test_mode="DEMO", test_email="qa@example.test", test_notification_channel_id=test_channel_id, follow_up_rules={"enabled": True, "delay_days": 5, "max_steps": 1}, sending_limits={"per_run": 10, "per_day": 10}, template_id=template[0] if template else None, template_version=template[1] if template else None)
