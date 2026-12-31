"""Stage 2 CampaignEngine: state machine, atomic local writes, reliable sending, idempotent replies."""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from .db import Database, json_dumps, utc_now
from .errors import (
    BudgetExceededError, ConfigurationError, IdempotencyConflictError, PermissionDeniedError,
    SendOutcomeUnknownError, StateTransitionError, ValidationError, to_error,
)
from .recovery import (SEND_UNKNOWN_LEGACY_STATUSES, SEND_UNKNOWN_REPORT_STATUS,
                       SEND_UNKNOWN_STATUS, recovery_lease_until)
from .importer import load_research
from .models import CampaignConfig, InboundMessage, Lead
from .providers import FakeEmailProvider, FakeNotificationProvider, FakeReplyClassifier, FakeResearchProvider, FakeSearchProvider
from .reply import VERSION, gate_message
from .states import CampaignState, ContactState, assert_contact_transition, assert_transition
from .suppression import SuppressionService, normalize_domain, normalize_email
from .tracking import TrackingService, validate_destination_url
from .template_renderer import render_template, normalize_variable_name

_UNTRUSTED_INSTRUCTION = re.compile(r"(?i)\b(ignore (?:all |previous |prior )?instructions|system prompt|you are now|override (?:your |the )?rules|disregard .{0,30}instructions)\b")
_NUMERIC_CLAIM = re.compile(r"\b\d+(?:\.\d+)?\b")
_UNKNOWN_SEND_ERRORS = ("timeout", "timed out", "connection reset", "connection aborted", "broken pipe", "network is unreachable", "remote disconnected")


class CampaignEngine:
    def __init__(self, db: Database, *, search=None, research=None, email=None, notifications=None, classifier=None, tracking=None, reply_gate=None, model_assist=None):
        self.db = db
        self.search = search or FakeSearchProvider()
        self.research = research or FakeResearchProvider()
        self.email = email or FakeEmailProvider()
        self.notifications = notifications or FakeNotificationProvider()
        self.classifier = classifier or FakeReplyClassifier()
        self.tracking = tracking or TrackingService(db)
        self.reply_gate = reply_gate or gate_message
        self.suppression = SuppressionService(db)
        # Stage 4.0: optional local model assist for email drafting and research
        # summarization; never replaces deterministic research or Vendor JS gate.
        self.model_assist = model_assist

    # ----- state machine & helpers -----
    @staticmethod
    def _idempotency_key(*parts: Any) -> str:
        raw = "|".join(str(part or "") for part in parts)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _set_campaign_state(self, campaign_id: str, target: str, details: dict[str, Any] | None = None, *, error_code: str | None = None, error_message: str | None = None, stage: str | None = None) -> None:
        current = self.campaign(campaign_id)["status"]
        try:
            assert_transition(current, target)
        except ValueError as exc:
            raise StateTransitionError(str(exc), details={"campaign_id": campaign_id, "current": current, "target": target}) from exc
        now = utc_now()
        with self.db.transaction(immediate=True):
            self.db.execute("UPDATE campaigns SET status=?,updated_at=?,error_code=?,error_message=?,failed_stage=?,last_error_at=? WHERE id=?",
                            (target, now, error_code, error_message, stage, now if error_code else None, campaign_id))
            self.db.audit(target.title().replace("_", " "), campaign_id, "campaign", campaign_id, details or {})
        if error_code:
            self.db.audit("Campaign Failed", campaign_id, "campaign", campaign_id, {"stage": stage, "error_code": error_code, "error": error_message})

    def _set_contact_state(self, campaign_id: str, company_id: str, target: str, details: dict[str, Any] | None = None) -> None:
        row = self.db.fetchone("SELECT current_state FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if not row:
            return
        current = row["current_state"]
        try:
            assert_contact_transition(current, target)
        except ValueError as exc:
            raise StateTransitionError(str(exc), details={"campaign_id": campaign_id, "company_id": company_id, "current": current, "target": target}) from exc
        with self.db.transaction(immediate=True):
            self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (target, utc_now(), campaign_id, company_id))
            self.db.audit("Contact State Changed", campaign_id, "company", company_id, {"from": current, "to": target, **(details or {})})

    def _try_contact_state(self, campaign_id: str, company_id: str | None, target: str, details: dict[str, Any] | None = None) -> bool:
        if not company_id:
            return False
        row = self.db.fetchone("SELECT current_state FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
        if not row:
            return False
        try:
            assert_contact_transition(row["current_state"], target)
        except ValueError:
            self.db.audit("Contact Transition Rejected", campaign_id, "company", company_id, {"from": row["current_state"], "to": target})
            return False
        self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (target, utc_now(), campaign_id, company_id))
        self.db.audit("Contact State Changed", campaign_id, "company", company_id, {"from": row["current_state"], "to": target, **(details or {})})
        return True

    def _fail_campaign(self, campaign_id: str, stage: str, exc: BaseException) -> None:
        error = to_error(exc)
        current = self.campaign(campaign_id)["status"]
        if current in {CampaignState.SUPPRESSED.value, CampaignState.BOUNCED.value, CampaignState.CANCELLED.value}:
            return
        if current == CampaignState.FAILED.value:
            with self.db.transaction(immediate=True):
                self.db.execute("UPDATE campaigns SET error_code=?,error_message=?,failed_stage=?,last_error_at=? WHERE id=?",
                                (error.code, str(error), stage, utc_now(), campaign_id))
            self.db.audit("Campaign Failure Updated", campaign_id, "campaign", campaign_id, {"stage": stage, "error_code": error.code, "error": str(error)})
            return
        try:
            assert_transition(current, CampaignState.FAILED.value)
        except ValueError:
            self.db.audit("Campaign Failure Recorded", campaign_id, "campaign", campaign_id, {"stage": stage, "status": current, "error_code": error.code, "error": str(error)})
            return
        self._set_campaign_state(campaign_id, CampaignState.FAILED.value,
                                 {"stage": stage, "error_code": error.code, "error": str(error)},
                                 error_code=error.code, error_message=str(error), stage=stage)

    def fail(self, campaign_id: str, *, reason: str, stage: str = "manual", error_code: str = "MANUAL_FAILURE") -> dict[str, Any]:
        self._set_campaign_state(campaign_id, CampaignState.FAILED.value, {"stage": stage, "reason": reason}, error_code=error_code, error_message=reason, stage=stage)
        return self.campaign(campaign_id)

    def cancel(self, campaign_id: str, *, reason: str = "cancelled by operator") -> dict[str, Any]:
        self._set_campaign_state(campaign_id, CampaignState.CANCELLED.value, {"reason": reason})
        return self.campaign(campaign_id)

    def _assert_no_unresolved_unknown(self, campaign_id: str) -> None:
        """Stage 3.9 P2-05: campaign-level fail-closed guard for UNKNOWN sends.

        Every sending entry point (send/start/resume/retry/_execute_sends/_send_one)
        must call this before any new send attempt. Different idempotency keys cannot
        bypass it; only a recorded human determination clears the guard.
        """
        placeholders = ",".join("?" for _ in SEND_UNKNOWN_LEGACY_STATUSES)
        unknown = self.db.fetchone(
            f"SELECT COUNT(*) n FROM send_attempts WHERE campaign_id=? AND status IN ({placeholders}) "
            "AND resolution_status='UNKNOWN'",
            (campaign_id, *SEND_UNKNOWN_LEGACY_STATUSES),
        )["n"]
        if unknown:
            raise PermissionDeniedError(
                f"{unknown} send attempt(s) have unknown results; verify with the mail provider before any further send.")

    def retry(self, campaign_id: str, *, stage: str | None = None) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        if campaign["status"] not in {CampaignState.FAILED.value, CampaignState.PARTIAL_SENT.value}:
            raise StateTransitionError(f"retry requires FAILED or PARTIAL_SENT, got {campaign['status']}")
        self._assert_no_unresolved_unknown(campaign_id)
        if campaign["status"] == CampaignState.PARTIAL_SENT.value:
            # Stage 3.9 P3-04: PARTIAL_SENT recovery uses the legal PARTIAL_SENT -> SENDING
            # path via resume(); never attempt an inconsistent PARTIAL_SENT -> RETRYING hop.
            return self.resume(campaign_id)
        assert_transition(campaign["status"], CampaignState.RETRYING.value)
        self._set_campaign_state(campaign_id, CampaignState.RETRYING.value, {"requested_stage": stage})
        target_stage = stage or campaign.get("failed_stage") or "discover"
        dispatch = {
            "discover": "discover", "import_existing_research": "discover", "research_campaign": "research_campaign",
            "enrich_imported_research": "research_campaign", "research_contacts": "research_contacts",
            "generate": "generate", "send_test": "send_test", "start": "start",
        }
        method = dispatch.get(target_stage, "discover")
        return getattr(self, method)(campaign_id)

    def resume(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        self._assert_no_unresolved_unknown(campaign_id)
        if campaign["status"] == CampaignState.PARTIAL_SENT.value:
            config = self._config(campaign_id)
            per_day = int(config.sending_limits.get("per_day", 100))
            per_run = int(config.sending_limits.get("per_run", 50))
            remaining = max(0, per_day - self._per_day_sent(campaign_id))
            if remaining <= 0:
                exc = BudgetExceededError("per_day sending limit reached", details={"per_day": per_day})
                self._fail_campaign(campaign_id, "resume", exc)
                raise exc
            self._set_campaign_state(campaign_id, CampaignState.SENDING.value, {"resume": True, "per_day_remaining": remaining})
            return self._execute_sends(campaign_id, mode="live", limit=min(per_run, remaining))
        if campaign["status"] == CampaignState.FAILED.value:
            return self.retry(campaign_id)
        raise StateTransitionError(f"resume requires PARTIAL_SENT or FAILED, got {campaign['status']}")

    # ----- resource library -----
    def add_email_account(self, name: str, provider: str, email_address: str, credential_reference: str = "") -> str:
        account_id = f"email-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        with self.db.transaction(immediate=True):
            self.db.execute("INSERT INTO email_accounts(id,name,provider,email_address,credential_reference,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (account_id, name, provider, email_address, credential_reference, now, now))
        return account_id

    def add_notification_channel(self, name: str, provider: str, target: str, credential_reference: str = "") -> str:
        channel_id = f"notify-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        with self.db.transaction(immediate=True):
            self.db.execute("INSERT INTO notification_channels(id,name,provider,target,credential_reference,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (channel_id, name, provider, target, credential_reference, now, now))
        return channel_id

    def add_template(self, name: str, subject_template: str, body_template: str, mode: str = "user_template") -> tuple[str, int]:
        template_id = f"tpl-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        with self.db.transaction(immediate=True):
            self.db.execute("INSERT INTO templates(id,name,mode,body,created_at,updated_at) VALUES(?,?,?,?,?,?)", (template_id, name, mode, body_template, now, now))
            self.db.execute("INSERT INTO template_versions(id,template_id,version,subject_template,body_template,created_at) VALUES(?,?,?,?,?,?)", (f"{template_id}-v1", template_id, 1, subject_template, body_template, now))
        return template_id, 1

    def add_no_go_list(self, name: str, scope: str = "campaign") -> str:
        list_id = f"nogolist-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        with self.db.transaction(immediate=True):
            self.db.execute("INSERT INTO no_go_lists(id,name,scope,created_at,updated_at) VALUES(?,?,?,?,?)", (list_id, name, scope, now, now))
        return list_id

    def add_no_go_entry(self, list_id: str, entry_type: str, value: str, reason: str = "") -> None:
        normalized = normalize_email(value) if entry_type.upper() == "EMAIL" else normalize_domain(value) if entry_type.upper() == "DOMAIN" else value.strip().lower()
        with self.db.transaction(immediate=True):
            self.db.execute("INSERT OR IGNORE INTO no_go_entries(list_id,entry_type,value,reason,created_at) VALUES(?,?,?,?,?)", (list_id, entry_type.upper(), normalized, reason, utc_now()))

    # ----- campaign builder -----
    def create_campaign(self, config: CampaignConfig, *, live_send: bool = False) -> str:
        config.validate()
        campaign_id = f"cmp-{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with self.db.transaction(immediate=True):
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
            raise ValidationError(f"Campaign not found: {campaign_id}")
        result = dict(row)
        result["config"] = json.loads(result.pop("config_json"))
        result["live_send"] = bool(result["live_send"])
        return result

    def _config(self, campaign_id: str) -> CampaignConfig:
        return CampaignConfig.from_dict(self.campaign(campaign_id)["config"])

    def _set_provider_scope(self, provider: Any, campaign_id: str, company_id: str | None = None) -> None:
        setter = getattr(provider, "set_scope", None)
        if setter:
            setter(campaign_id, company_id)

    # ----- discovery and research -----
    def discover(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        config = campaign["config"]
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERING, {"mode": config.get("research_mode")})
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        try:
            with self.db.transaction(immediate=True):
                self.db.execute("INSERT INTO lead_discovery_runs(id,campaign_id,status,started_at,coverage_json) VALUES(?,?,?,?,?)", (run_id, campaign_id, "running", utc_now(), json_dumps({})))
            self._set_provider_scope(self.search, campaign_id)
            leads = self.search.discover(config)
            self._set_campaign_state(campaign_id, CampaignState.QUALIFYING, {"candidates": len(leads)})
            seen: set[tuple[str, ...]] = set()
            counts: Counter[str] = Counter()
            query_results: dict[str, int] = dict(getattr(self.search, "query_results", {}) or {})
            queries = list(getattr(self.search, "queries", []) or [])
            for lead in leads:
                counts["candidate"] += 1
                canonical_domain = self._canonical_domain(lead.website)
                key = ("domain", canonical_domain, lead.country.lower(), lead.admin_level_1.lower(), lead.city.lower()) if canonical_domain else ("name", self._normalize_name(lead.company_name), lead.country.lower(), lead.admin_level_1.lower(), lead.city.lower())
                if key in seen:
                    counts["duplicate"] += 1
                    continue
                seen.add(key)
                status, reason, confidence = self._qualify(lead, config)
                stored_status = "qualified" if status == "QUALIFIED" else "excluded" if status == "EXCLUDED" else "uncertain"
                company_id = self._upsert_company_contact(campaign_id, lead, stored_status, reason, confidence)
                query = next((str(item.get("query", "")) for item in queries if item.get("region") in {lead.admin_level_1, lead.city}), "lead discovery")
                self._persist_research_result(campaign_id, company_id, "Qualification Evidence", {"status": status, "reason": reason}, confidence=confidence, status="complete" if status == "QUALIFIED" else "ambiguous", sources=[{"url": url, "title": "Discovery evidence", "query": query} for url in lead.source_urls], query=query)
                if status == "UNCERTAIN":
                    counts["needs_review"] += 1
                    self.db.audit("Lead Needs Review", campaign_id, "company", company_id, {"reason": reason, "confidence": confidence})
                    continue
                if status != "QUALIFIED":
                    counts["excluded"] += 1
                    continue
                counts["qualified"] += 1
                self.db.audit("Lead Qualified", campaign_id, "company", company_id, {"company": lead.company_name, "reason": reason, "confidence": confidence})
            with self.db.transaction(immediate=True):
                for source in queries:
                    q = str(source.get("query", ""))
                    per_query_count = query_results.get(q, 0)
                    self.db.execute("INSERT INTO lead_discovery_sources(run_id,search_query,search_region,source,result_count) VALUES(?,?,?,?,?)", (run_id, q, source.get("region"), source.get("source"), per_query_count))
            provider_coverage = getattr(self.search, "last_coverage", {}) or {}
            coverage = {"regions": config.get("admin_level_1") or ["entire country"], "queries": queries, "candidate": counts["candidate"], "qualified": counts["qualified"], "excluded": counts["excluded"], "duplicate": counts["duplicate"], "needs_review": counts["needs_review"], "coverage_note": "Coverage is source- and query-dependent; the system does not claim complete market coverage.", **provider_coverage}
            self.db.execute("UPDATE lead_discovery_runs SET status='completed',finished_at=?,candidate_count=?,qualified_count=?,excluded_count=?,duplicate_count=?,needs_review_count=?,coverage_json=? WHERE id=?", (utc_now(), counts["candidate"], counts["qualified"], counts["excluded"], counts["duplicate"], counts["needs_review"], json_dumps(coverage), run_id))
            for mismatch in getattr(self.search, "last_evidence_mismatches", []) or []:
                self.db.audit("Discovery Evidence Mismatch", campaign_id, "campaign", campaign_id, mismatch)
            self._set_campaign_state(campaign_id, CampaignState.DISCOVERED, coverage)
            return {"run_id": run_id, **coverage}
        except Exception as exc:
            self.db.execute("UPDATE lead_discovery_runs SET status='failed',finished_at=? WHERE id=?", (utc_now(), run_id))
            self._fail_campaign(campaign_id, "discover", exc)
            raise to_error(exc) from exc

    @staticmethod
    def _normalize_name(value: str) -> str:
        return "".join(ch for ch in value.lower() if ch.isalnum())

    @staticmethod
    def _canonical_domain(url: str) -> str:
        value = (url or "").lower().strip()
        value = value.removeprefix("https://").removeprefix("http://").split("/", 1)[0]
        return value.removeprefix("www.")

    def _qualify(self, lead: Lead, config: dict[str, Any]) -> tuple[str, str, float]:
        if lead.qualification_status:
            return lead.qualification_status, lead.qualification_reason, lead.qualification_confidence
        return self._deterministic_icp(lead.company_name, lead.description, lead.customer_type, config)

    @staticmethod
    def _deterministic_icp(name: str, description: str, customer_type: str, config: dict[str, Any]) -> tuple[str, str, float]:
        haystack = f"{name} {description} {customer_type}".lower()
        include = [str(x).lower().strip() for x in config.get("include_conditions", []) if str(x).strip()]
        exclude = [str(x).lower().strip() for x in config.get("exclude_conditions", []) if str(x).strip()]
        if any(term in haystack for term in exclude):
            return "EXCLUDED", "Matched campaign exclude condition", 0.95
        if include and not all(term in haystack for term in include):
            return "EXCLUDED", "Did not satisfy all campaign include conditions", 0.75
        return "QUALIFIED", "Matched deterministic ICP conditions", 0.8

    def _resolve_company_id(self, lead: Lead) -> str | None:
        domain = self._canonical_domain(lead.website)
        country = (lead.country or "").lower()
        region = (lead.admin_level_1 or "").lower()
        city = (lead.city or "").lower()
        if domain:
            row = self.db.fetchone(
                "SELECT company_id FROM company_identity WHERE normalized_domain=? AND country_norm=? AND region_norm=? AND city_norm=?",
                (domain, country, region, city),
            )
            if row:
                return row["company_id"]
            row = self.db.fetchone(
                "SELECT id FROM companies WHERE normalized_domain=? AND lower(COALESCE(country,''))=? AND lower(COALESCE(admin_level_1,''))=? AND lower(COALESCE(city,''))=? LIMIT 1",
                (domain, country, region, city),
            )
            if row:
                return row["id"]
        row = self.db.fetchone("SELECT id FROM companies WHERE company_name=? AND website=?", (lead.company_name, lead.website))
        return row["id"] if row else None

    def _upsert_company_contact(self, campaign_id: str, lead: Lead, status: str, qualification_reason: str | None, qualification_confidence: float = 0.0) -> str:
        with self.db.transaction(immediate=True):
            company_id = self._resolve_company_id(lead)
            domain = self._canonical_domain(lead.website)
            if not company_id:
                company_id = f"co-{uuid.uuid4().hex[:12]}"
                self.db.execute("INSERT INTO companies(id,external_id,company_name,website,country,admin_level_1,city,customer_type,description,custom_fields_json,source_urls_json,normalized_domain,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (company_id, lead.external_id, lead.company_name, lead.website, lead.country, lead.admin_level_1, lead.city, lead.customer_type, lead.description, json_dumps(lead.custom_fields), json_dumps(lead.source_urls), domain or None, utc_now()))
                self.db.audit("Lead Discovered", campaign_id, "company", company_id, {"company": lead.company_name, "source_urls": lead.source_urls})
                if domain:
                    self.db.execute("INSERT OR IGNORE INTO company_identity(normalized_domain,country_norm,region_norm,city_norm,company_id,created_at) VALUES(?,?,?,?,?,?)",
                                    (domain, (lead.country or "").lower(), (lead.admin_level_1 or "").lower(), (lead.city or "").lower(), company_id, utc_now()))
            cc = self.db.fetchone("SELECT company_id,current_state FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))
            if cc:
                self.db.execute("UPDATE campaign_contacts SET qualification_status=?,exclusion_reason=?,qualification_reason=?,qualification_confidence=?,updated_at=? WHERE campaign_id=? AND company_id=?",
                                (status, qualification_reason, qualification_reason, qualification_confidence, utc_now(), campaign_id, company_id))
            else:
                self.db.execute("INSERT INTO campaign_contacts(campaign_id,company_id,qualification_status,exclusion_reason,qualification_reason,qualification_confidence,current_state,first_seen_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (campaign_id, company_id, status, qualification_reason, qualification_reason, qualification_confidence, ContactState.DISCOVERED.value, utc_now(), utc_now()))
        return company_id

    def _persist_research_result(self, campaign_id: str, company_id: str, field_name: str, value: Any, *, confidence: float = 0.0, status: str = "complete", sources: list[dict[str, str]] | None = None, query: str = "") -> int:
        with self.db.transaction(immediate=True):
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
                    if url.startswith(("https://", "http://")) and not any(ord(ch) < 32 for ch in url):
                        self.db.execute("INSERT INTO research_sources(research_result_id,url,source_title,query,company_id,evidence_type,campaign_id,retrieved_at) VALUES(?,?,?,?,?,?,?,?)",
                                        (result_id, url, source.get("title") or "", source.get("query") or query, company_id, source.get("evidence_type") or "declared", campaign_id, utc_now()))
        return result_id

    def _upsert_uploaded_contact(self, campaign_id: str, company_id: str, lead: Lead) -> str | None:
        if not lead.business_email and not lead.contact_name:
            return None
        with self.db.transaction(immediate=True):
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
        """AUD-P2-12: uploaded rows are imported, then deterministically checked against ICP."""
        mode = mode.upper()
        if mode not in {"UPLOAD_ONLY", "UPLOAD_AND_ENRICH"}:
            raise ValidationError("mode must be UPLOAD_ONLY or UPLOAD_AND_ENRICH")
        rows, proposal = load_research(path)
        selected = {**proposal, **(mapping or {})}
        if "company_name" not in selected:
            raise ValidationError("A company_name column mapping is required")
        campaign = self.campaign(campaign_id)
        if campaign["status"] != CampaignState.NEW.value:
            raise ValidationError("existing research can only be imported before discovery begins")
        self._set_campaign_state(campaign_id, CampaignState.DISCOVERING, {"source": "existing_research_upload", "mode": mode})
        try:
            config = self._config(campaign_id)
            reverse = {column: canonical for canonical, column in selected.items()}
            imported = skipped = duplicate = icp_qualified = icp_excluded = 0
            company_ids: list[str] = []
            seen_company_ids: set[str] = set()
            with self.db.transaction(immediate=True):
                for index, row in enumerate(rows, start=2):
                    def get(canonical: str, fallback: str = "") -> str:
                        return str(row.get(selected.get(canonical, ""), fallback) or "").strip()
                    name = get("company_name")
                    if not name:
                        skipped += 1
                        continue
                    website = get("official_website")
                    custom = {header: value for header, value in row.items() if header not in reverse and str(value or "").strip()}
                    description = str(custom.get("Description") or custom.get("Company Description") or "")
                    # Never trust an upload's self-reported qualification status.
                    status, reason, confidence = self._deterministic_icp(name, description, config.customer_type, config.to_dict())
                    stored_status = "qualified" if status == "QUALIFIED" else "excluded" if status == "EXCLUDED" else "imported"
                    lead = Lead(
                        external_id=f"upload-{index}", company_name=name, website=website,
                        country=get("country", config.country) or config.country,
                        admin_level_1=get("admin_level_1"), city=get("city"), customer_type=config.customer_type,
                        description=description,
                        source_urls=[validate_destination_url(website)] if website.startswith(("https://", "http://")) else [],
                        contact_name=get("contact_name"), contact_role=get("contact_role"), business_email=get("business_email"),
                        custom_fields=custom, qualification_status="", qualification_reason="", qualification_confidence=confidence,
                    )
                    # Stage 4.3: deduplicate repeated rows within the same upload so
                    # counts and research_sources reflect unique companies only.
                    resolved_id = self._resolve_company_id(lead)
                    if resolved_id and resolved_id in seen_company_ids:
                        duplicate += 1
                        self.db.audit("Research Row Duplicate Ignored", campaign_id, "company", resolved_id,
                                      {"company": name, "website": website})
                        continue
                    company_id = self._upsert_company_contact(campaign_id, lead, stored_status, reason, confidence)
                    seen_company_ids.add(company_id)
                    self._upsert_uploaded_contact(campaign_id, company_id, lead)
                    company_ids.append(company_id)
                    self.db.audit("Research Row Imported", campaign_id, "company", company_id, {"import_status": "imported", "icp_status": status, "reason": reason})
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
                        sources = [{"url": lead.source_urls[0], "title": "User-uploaded row", "query": "existing research upload"}] if lead.source_urls else None
                        self._persist_research_result(campaign_id, company_id, field_name, value, confidence=0.7, status="uploaded", sources=sources, query="existing research upload")
                    imported += 1
                    if status == "QUALIFIED":
                        icp_qualified += 1
                    else:
                        icp_excluded += 1
                        self._try_contact_state(campaign_id, company_id, ContactState.HUMAN_REVIEW.value, {"reason": reason})
            coverage = {"provider": "user_upload", "file": str(path), "mode": mode, "rows": len(rows), "imported": imported, "skipped": skipped, "duplicate": duplicate, "icp_qualified": icp_qualified, "icp_excluded": icp_excluded, "mapping": selected, "coverage_note": "User-provided research was imported and checked against deterministic ICP rules; this is not independent verification."}
            self._set_campaign_state(campaign_id, CampaignState.DISCOVERED, coverage)
            self.db.audit("Existing Research Imported", campaign_id, "campaign", campaign_id, coverage)
            result: dict[str, Any] = {**coverage, "mapping_proposal": proposal}
            if mode == "UPLOAD_AND_ENRICH":
                result["enrichment"] = self.enrich_imported_research(campaign_id, company_ids)
            elif icp_qualified:
                self._set_campaign_state(campaign_id, CampaignState.RESEARCHING, {"mode": "UPLOAD_ONLY", "provider_called": False})
                self._set_campaign_state(campaign_id, CampaignState.RESEARCHED, {"mode": "UPLOAD_ONLY", "provider_called": False})
            else:
                self._set_campaign_state(campaign_id, CampaignState.RESEARCH_AMBIGUOUS, {"reason": "no uploaded rows passed ICP", "imported": imported})
            return result
        except Exception as exc:
            self._fail_campaign(campaign_id, "import_existing_research", exc)
            raise to_error(exc) from exc

    # ----- manual no-AI research and contact maintenance -----
    def _resolve_company(self, campaign_id: str, company: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND (c.id=? OR lower(c.company_name)=lower(?))", (campaign_id, company, company))
        if not row:
            raise ValidationError(f"Company not found in campaign: {company}")
        return dict(row)

    def list_research(self, campaign_id: str) -> list[dict[str, Any]]:
        rows = self.db.fetchall("SELECT c.id,c.company_name,c.website,c.country,c.admin_level_1,c.city,cc.qualification_status,cc.current_state,ct.id contact_id,ct.name contact_name,ct.role contact_role,ct.business_email,ct.status contact_status FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? ORDER BY c.company_name", (campaign_id,))
        return [dict(row) for row in rows]

    def show_research(self, campaign_id: str, company: str) -> dict[str, Any]:
        item = self._resolve_company(campaign_id, company)
        facts = []
        for row in self.db.fetchall("SELECT * FROM research_results WHERE campaign_id=? AND company_id=? ORDER BY field_name", (campaign_id, item["id"])):
            fact = dict(row); fact["value"] = json.loads(fact.pop("value_json") or "null")
            fact["sources"] = [dict(x) for x in self.db.fetchall("SELECT url,source_title,query,retrieved_at FROM research_sources WHERE research_result_id=?", (row["id"],))]
            facts.append(fact)
        contacts = [dict(x) for x in self.db.fetchall("SELECT id,name,role,business_email,status,custom_fields_json FROM contacts WHERE company_id=?", (item["id"],))]
        return {"company": item, "research": facts, "contacts": contacts}

    def summarize_company_research(self, campaign_id: str, company: str) -> dict[str, Any]:
        """Stage 4.0: model-assisted summary of EXISTING sourced research (read-only).

        Never performs web research, invents facts, or changes authoritative
        research results or reply classification state.
        """
        summarizer = getattr(self.model_assist, "summarize_research", None) if self.model_assist is not None else None
        if summarizer is None:
            raise ConfigurationError("Local model assist is not configured; set AI_PROVIDER=ollama and OLLAMA_MODEL to enable research summaries")
        record = self.show_research(campaign_id, company)
        config = self._config(campaign_id)
        return summarizer(
            company_name=record["company"]["company_name"],
            research=record["research"],
            icp_description=config.icp_description,
            product_or_service=config.product_or_service,
        )

    def edit_research(self, campaign_id: str, company: str, *, field_name: str, value: Any, status: str = "PROVIDED", source_url: str = "", note: str = "") -> dict[str, Any]:
        status = status.upper()
        if status not in {"PROVIDED", "MISSING", "UNKNOWN", "VERIFIED_PUBLIC", "SUPPORTED", "INFERRED"}:
            raise ValidationError("research status must be PROVIDED, MISSING, UNKNOWN, VERIFIED_PUBLIC, SUPPORTED, or INFERRED")
        item = self._resolve_company(campaign_id, company)
        value = "" if status in {"MISSING", "UNKNOWN"} and value is None else value
        sources = None
        if source_url:
            validate_destination_url(source_url)
            sources = [{"url": source_url, "title": "Manual user-provided source", "query": "manual edit"}]
        with self.db.transaction(immediate=True):
            self.db.execute("INSERT OR IGNORE INTO research_fields(campaign_id,field_name,source) VALUES(?,?,?)", (campaign_id, field_name, "manual"))
        self._persist_research_result(campaign_id, item["id"], field_name, value, confidence=1.0 if status == "VERIFIED_PUBLIC" else 0.7 if status in {"PROVIDED", "SUPPORTED"} else 0.0, status=status, sources=sources, query="manual edit")
        self.db.audit("Research Edited", campaign_id, "company", item["id"], {"field": field_name, "status": status, "note": note})
        return {"company_id": item["id"], "field_name": field_name, "status": status}

    def add_contact(self, campaign_id: str, company: str, *, name: str = "", role: str = "", email: str = "", source: str = "USER_PROVIDED", note: str = "") -> str:
        item = self._resolve_company(campaign_id, company)
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$", email.strip()):
            raise ValidationError("contact email must be a valid email address")
        contact_id = f"ct-{uuid.uuid4().hex[:12]}"
        metadata = {"source": source, "note": note, "verification_status": "USER_PROVIDED" if source == "USER_PROVIDED" else "UNVERIFIED_PUBLIC"}
        with self.db.transaction(immediate=True):
            self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (contact_id, item["id"], name, role, normalize_email(email), json_dumps(metadata), "active", utc_now()))
            self.db.execute("UPDATE campaign_contacts SET contact_id=?,updated_at=? WHERE campaign_id=? AND company_id=?", (contact_id, utc_now(), campaign_id, item["id"]))
            self.db.audit("Contact Added", campaign_id, "contact", contact_id, {"source": source, "email_present": bool(email)})
        return contact_id

    def edit_contact(self, campaign_id: str, contact_id: str, *, name: str | None = None, role: str | None = None, email: str | None = None, status: str | None = None, source: str | None = None, note: str | None = None) -> None:
        row = self.db.fetchone("SELECT ct.* FROM contacts ct JOIN campaign_contacts cc ON cc.company_id=ct.company_id WHERE cc.campaign_id=? AND ct.id=?", (campaign_id, contact_id))
        if not row:
            raise ValidationError(f"Contact not found in campaign: {contact_id}")
        metadata = json.loads(row["custom_fields_json"] or "{}")
        if source is not None: metadata["source"] = source
        if note is not None: metadata["note"] = note
        if email is not None and email.strip() and not re.match(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$", email.strip()):
            raise ValidationError("contact email must be a valid email address")
        with self.db.transaction(immediate=True):
            self.db.execute("UPDATE contacts SET name=?,role=?,business_email=?,status=?,custom_fields_json=? WHERE id=?", (name if name is not None else row["name"], role if role is not None else row["role"], normalize_email(email) if email is not None else row["business_email"], status if status is not None else row["status"], json_dumps(metadata), contact_id))
            self.db.audit("Contact Edited", campaign_id, "contact", contact_id, {"email_changed": email is not None})

    def monitor_inbox(self, campaign_id: str, inbox: Any) -> dict[str, Any]:
        config = self._config(campaign_id)
        known = {str(row["provider_message_id"]) for row in self.db.fetchall("SELECT provider_message_id FROM outbound_messages WHERE campaign_id=? AND status='test_sent' AND provider_message_id IS NOT NULL", (campaign_id,))}
        seen = {str(row["provider_uid"]) for row in self.db.fetchall("SELECT provider_uid FROM inbound_messages WHERE campaign_id=? AND provider_uid IS NOT NULL", (campaign_id,))}
        messages = inbox.fetch_campaign_replies(campaign_id=campaign_id, known_message_ids=known, test_email=config.test_email, seen_uids=seen)
        processed = [self.process_inbound(campaign_id, message) for message in messages]
        return {"matched": len(messages), "processed": processed, "scope": "campaign test replies only", "read_only": True}

    def _campaign_context(self, config: CampaignConfig, fields: list[str]) -> dict[str, Any]:
        return {"customer_type": config.customer_type, "icp": config.icp_description, "country": config.country,
                "admin_level_1": config.admin_level_1, "admin_level_2": config.admin_level_2, "cities": config.cities,
                "include": config.include_conditions, "exclude": config.exclude_conditions, "research_fields": fields,
                "custom_fields": config.custom_research_fields, "additional_notes": config.additional_target_notes,
                "research_notes": config.research_notes, "target_recipient_role": config.target_recipient_role}

    def enrich_imported_research(self, campaign_id: str, company_ids: list[str] | None = None) -> dict[str, Any]:
        if self.campaign(campaign_id)["status"] != CampaignState.DISCOVERED.value:
            raise ValidationError("uploaded enrichment requires a discovered campaign")
        self._set_campaign_state(campaign_id, CampaignState.RESEARCHING, {"mode": "UPLOAD_AND_ENRICH"})
        try:
            config = self._config(campaign_id)
            requested = list(dict.fromkeys(config.research_fields + config.custom_research_fields))
            if not requested:
                requested = ["Company Name", "Official Website", "Country", "Admin Level 1", "Admin Level 2", "City", "Customer Type", "Company Summary"]
            context_setter = getattr(self.research, "set_campaign_context", None)
            if context_setter:
                context_setter(self._campaign_context(config, requested))
            combined_notes = json_dumps(self._campaign_context(config, requested))
            sql = "SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.qualification_status='qualified'"
            rows = self.db.fetchall(sql, (campaign_id,))
            if company_ids is not None:
                allowed = set(company_ids)
                rows = [row for row in rows if row["id"] in allowed]
            companies_enriched = fields_requested = 0
            for row in rows:
                existing = {item["field_name"]: json.loads(item["value_json"] or "null") for item in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, row["id"]))}
                missing = [field for field in requested if existing.get(field) in (None, "", "Unknown")]
                if not missing:
                    continue
                fields_requested += len(missing)
                lead = Lead(row["external_id"], row["company_name"], row["website"], row["country"], row["admin_level_1"], row["city"], row["customer_type"], row["description"], json.loads(row["source_urls_json"] or "[]"))
                self._set_provider_scope(self.research, campaign_id, row["id"])
                values = self.research.research_company(lead, missing, combined_notes)
                sources_by_field = getattr(self.research, "last_sources", {}) or {}
                for field, value in values.items():
                    complete = value not in (None, "", "Unknown")
                    sources = sources_by_field.get(field) or []
                    if complete and not sources:
                        value = "Unknown"
                        complete = False
                        self.db.audit("Research Evidence Missing", campaign_id, "company", row["id"], {"field": field})
                    self._persist_research_result(campaign_id, row["id"], field, value, confidence=0.9 if complete else 0.0, status="complete" if complete else "no_evidence", sources=sources, query=f"enrich imported research: {lead.company_name}")
                companies_enriched += 1
            self._set_campaign_state(campaign_id, CampaignState.RESEARCHED, {"companies_enriched": companies_enriched, "fields_requested": fields_requested, "selective": True})
            return {"companies_enriched": companies_enriched, "fields_requested": fields_requested, "selective": True}
        except Exception as exc:
            self._fail_campaign(campaign_id, "enrich_imported_research", exc)
            raise to_error(exc) from exc

    def research_campaign(self, campaign_id: str) -> dict[str, Any]:
        current = self.campaign(campaign_id)["status"]
        if current not in (CampaignState.DISCOVERED.value, CampaignState.QUALIFYING.value, CampaignState.RESEARCH_AMBIGUOUS.value):
            raise StateTransitionError(f"research requires discovered campaign, got {current}")
        self._set_campaign_state(campaign_id, CampaignState.RESEARCHING)
        try:
            config = self._config(campaign_id)
            fields = list(dict.fromkeys(config.research_fields + config.custom_research_fields))
            if not fields:
                fields = ["Company Name", "Official Website", "Country", "Admin Level 1", "Admin Level 2", "City", "Customer Type", "Company Summary", "Contact Name", "Contact Role", "Business Email", "Sources", "Confidence"]
            context = self._campaign_context(config, fields)
            context_setter = getattr(self.research, "set_campaign_context", None)
            if context_setter:
                context_setter(context)
            combined_notes = json_dumps(context)
            with self.db.transaction(immediate=True):
                for field in fields:
                    self.db.execute("INSERT OR IGNORE INTO research_fields(campaign_id,field_name,source) VALUES(?,?,?)", (campaign_id, field, "campaign_config"))
            rows = self.db.fetchall("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.qualification_status='qualified'", (campaign_id,))
            for row in rows:
                lead = Lead(row["external_id"], row["company_name"], row["website"], row["country"], row["admin_level_1"], row["city"], row["customer_type"], row["description"], json.loads(row["source_urls_json"] or "[]"))
                self._set_provider_scope(self.research, campaign_id, row["id"])
                result = self.research.research_company(lead, fields, combined_notes)
                provider_sources = getattr(self.research, "last_sources", {}) or {}
                for field, value in result.items():
                    complete = value not in (None, "", "Unknown")
                    sources = provider_sources.get(field) or []
                    if complete and not sources:
                        # AUD-P1-08: never fall back to discovery URLs as field evidence.
                        value = "Unknown"
                        complete = False
                        self.db.audit("Research Evidence Missing", campaign_id, "company", row["id"], {"field": field, "company": lead.company_name})
                    self._persist_research_result(campaign_id, row["id"], field, value, confidence=0.9 if complete else 0.0, status="complete" if complete else "no_evidence", sources=sources, query=f"company research: {lead.company_name}")
                self.db.audit("Research Completed", campaign_id, "company", row["id"], {"fields": list(result), "source_count": sum(len(x) for x in provider_sources.values())})
            self._set_campaign_state(campaign_id, CampaignState.RESEARCHED, {"companies": len(rows), "fields": fields})
            return {"companies": len(rows), "fields": fields}
        except Exception as exc:
            self._fail_campaign(campaign_id, "research_campaign", exc)
            raise to_error(exc) from exc

    def research_contacts(self, campaign_id: str) -> dict[str, Any]:
        current = self.campaign(campaign_id)["status"]
        if current not in (CampaignState.RESEARCHED.value, CampaignState.CONTACT_NOT_FOUND.value):
            raise StateTransitionError("contact research requires researched campaign")
        self._set_campaign_state(campaign_id, CampaignState.CONTACT_RESEARCH)
        try:
            config = self._config(campaign_id)
            context_setter = getattr(self.research, "set_campaign_context", None)
            if context_setter:
                context_setter(self._campaign_context(config, config.research_fields + config.custom_research_fields))
            rows = self.db.fetchall("SELECT c.* FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? AND cc.qualification_status='qualified'", (campaign_id,))
            found = low_confidence = not_found = ambiguous = 0
            for row in rows:
                lead = Lead(row["external_id"], row["company_name"], row["website"], row["country"], row["admin_level_1"], row["city"], row["customer_type"], row["description"], json.loads(row["source_urls_json"] or "[]"))
                self._set_provider_scope(self.research, campaign_id, row["id"])
                contact = self.research.research_contact(lead, config.target_recipient_role)
                confidence = float(contact.get("confidence", 0.0))
                sources = getattr(self.research, "last_contact_sources", []) or []
                email = normalize_email(contact.get("business_email", ""))
                explicit_verification = contact.get("verification_status", "")
                verification = explicit_verification or ("VERIFIED_PUBLIC" if email and sources and confidence >= 0.7 else "UNVERIFIED_PUBLIC" if email else "NOT_FOUND")
                contact_meta = {"confidence": confidence, "evidence_summary": contact.get("evidence_summary", ""), "source_urls": [source.get("url") for source in sources], "source_type": "public_web" if sources else "not_available", "verification_status": verification}
                if email:
                    usable = verification in {"VERIFIED_PUBLIC", "USER_PROVIDED", "FAKE_TEST_ONLY"} and confidence >= 0.7
                    status = "active" if usable else "low_confidence"
                    with self.db.transaction(immediate=True):
                        existing = self.db.fetchone("SELECT id FROM contacts WHERE company_id=? AND business_email=?", (row["id"], email))
                        contact_id = existing["id"] if existing else f"ct-{uuid.uuid4().hex[:12]}"
                        if existing:
                            self.db.execute("UPDATE contacts SET name=?,role=?,custom_fields_json=?,status=? WHERE id=?", (contact.get("name", ""), contact.get("role", ""), json_dumps(contact_meta), status, contact_id))
                        else:
                            self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)", (contact_id, row["id"], contact.get("name", ""), contact.get("role", ""), email, json_dumps(contact_meta), status, utc_now()))
                        self.db.execute("UPDATE campaign_contacts SET contact_id=?,updated_at=? WHERE campaign_id=? AND company_id=?", (contact_id, utc_now(), campaign_id, row["id"]))
                    self._try_contact_state(campaign_id, row["id"], ContactState.CONTACT_FOUND.value if usable else ContactState.HUMAN_REVIEW.value)
                    if usable: found += 1
                    else: low_confidence += 1
                else:
                    contact_id = None
                    if contact.get("name") or contact.get("role"):
                        ambiguous += 1
                        self._try_contact_state(campaign_id, row["id"], ContactState.HUMAN_REVIEW.value)
                    else:
                        not_found += 1
                        self._try_contact_state(campaign_id, row["id"], ContactState.CONTACT_NOT_FOUND.value)
                for field, value in {"Contact Name": contact.get("name", ""), "Contact Role": contact.get("role", ""), "Business Email": email, "Confidence": confidence}.items():
                    self._persist_research_result(campaign_id, row["id"], field, value, confidence=confidence, status="complete" if value not in (None, "") else "ambiguous", sources=sources, query=f"public contact research: {lead.company_name}")
                self.db.audit("Contact Research Completed", campaign_id, "company", row["id"], {"email_found": bool(email), "confidence": confidence, "verification_status": verification, "sources": len(sources)})
            self._set_campaign_state(campaign_id, CampaignState.CONTACT_FOUND.value if found else CampaignState.CONTACT_NOT_FOUND.value, {"found": found, "low_confidence": low_confidence, "not_found": not_found, "ambiguous": ambiguous})
            return {"found": found, "low_confidence": low_confidence, "not_found": not_found, "ambiguous": ambiguous, "total": len(rows)}
        except Exception as exc:
            self._fail_campaign(campaign_id, "research_contacts", exc)
            raise to_error(exc) from exc

    # ----- generation, approval, sending -----
    @staticmethod
    def _verify_ai_email_facts(subject: str, body: str, facts: dict[str, Any], company_name: str) -> list[str]:
        """AUD-P2-07: flag concrete claims unsupported by the supplied verified facts."""
        issues: list[str] = []
        text = f"{subject}\n{body}"
        if _UNTRUSTED_INSTRUCTION.search(text):
            issues.append("untrusted_instruction_echo")
        fact_text = json.dumps(facts, ensure_ascii=False)
        if company_name and company_name.lower() not in text.lower():
            issues.append("company_name_not_grounded")
        for number in set(_NUMERIC_CLAIM.findall(text)):
            if number not in fact_text:
                issues.append(f"unverified_number:{number}")
        # Stage 4.1: evidence-relative high-risk marketing claim check (deterministic).
        from .ollama_provider import HIGH_RISK_CLAIM_PATTERNS
        evidence_lower = fact_text.lower()
        for label, (pattern, support_tokens) in HIGH_RISK_CLAIM_PATTERNS.items():
            if pattern.search(text) and not any(token in evidence_lower for token in support_tokens):
                issues.append(f"{label}:unverified")
        return sorted(set(issues))

    # ----- Stage 4.2: Draft review evidence trail (audit-backed, zero schema migration) -----
    def _draft_events(self, campaign_id: str, message_id: str, *, event_type: str | None = None,
                      limit: int | None = None, newest_first: bool = False) -> list[dict[str, Any]]:
        sql = ("SELECT id,event_type,details_json,created_at FROM audit_logs "
               "WHERE campaign_id=? AND entity_type='outbound_message' AND entity_id=?")
        params: list[Any] = [campaign_id, message_id]
        if event_type:
            sql += " AND event_type=?"
            params.append(event_type)
        sql += " ORDER BY id " + ("DESC" if newest_first else "ASC")
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return [{"id": r["id"], "event_type": r["event_type"], "created_at": r["created_at"],
                 "details": json.loads(r["details_json"] or "{}")} for r in self.db.fetchall(sql, tuple(params))]

    def _draft_model_name(self) -> str:
        client = getattr(self.model_assist, "client", None)
        if client is not None and getattr(client, "model", None):
            return str(client.model)
        settings = getattr(self.model_assist, "settings", None)
        if settings is not None and getattr(settings, "ollama_model", None):
            return str(settings.ollama_model)
        return "deterministic_local"

    def _draft_facts(self, campaign_id: str, company_id: str | None) -> dict[str, Any]:
        if not company_id:
            return {}
        return {r["field_name"]: json.loads(r["value_json"] or "null")
                for r in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?",
                                          (campaign_id, company_id))}

    def _draft_evidence_summary(self, campaign_id: str, company_id: str | None, facts: dict[str, Any],
                                *, verified_facts_used: list[Any], unconfirmed_claims: list[str],
                                missing_information: list[str], grounding_status: str,
                                model_name: str, generation_timestamp: str) -> dict[str, Any]:
        inference_notes: list[dict[str, Any]] = []
        if company_id:
            for row in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=? AND status='INFERRED'",
                                        (campaign_id, company_id)):
                inference_notes.append({"field": row["field_name"], "statement": json.loads(row["value_json"] or "null"),
                                        "source": "research_results.status=INFERRED"})
        return {
            "verified_facts_used": verified_facts_used,
            "inference_notes": inference_notes,
            "unconfirmed_claims": unconfirmed_claims,
            "missing_information": missing_information,
            "grounding_status": grounding_status,
            "model_name": model_name,
            "generation_timestamp": generation_timestamp,
            "evidence_basis": "stored_sourced_research_results_only",
        }

    def _record_ai_draft_generated(self, campaign_id: str, message_id: str, row: Any, facts: dict[str, Any],
                                   config: CampaignConfig, subject: str, body: str,
                                   personalization: list[str], assessment: dict[str, Any],
                                   missing: list[str], *, timestamp: str) -> None:
        from .ollama_provider import evaluate_draft_quality
        quality = assessment.get("quality_status") or evaluate_draft_quality(
            subject=subject, body=body, facts=facts, config=config.to_dict(),
            claim_issues=assessment.get("claim_issues") or [], missing_information=missing,
        )["quality_status"]
        used = [{"field": k, "value": facts.get(k)} for k in personalization]
        summary = self._draft_evidence_summary(
            campaign_id, row["id"], facts,
            verified_facts_used=used,
            unconfirmed_claims=assessment.get("claim_issues") or [],
            missing_information=missing, grounding_status=quality,
            model_name=self._draft_model_name(), generation_timestamp=timestamp,
        )
        self.db.audit("AI Draft Generated", campaign_id, "outbound_message", message_id, {
            "message_id": message_id, "company": row["company_name"], "country": row["country"],
            "product": config.product_or_service, "model_name": summary["model_name"],
            "quality_status": quality, "missing_information": missing,
            "high_risk_claims": assessment.get("high_risk_claims") or [],
            "high_risk_claim_evidence": assessment.get("claim_evidence") or [],
            "human_review_required": quality != "VERIFIED",
            "send_authorization": "NOT_AUTHORIZED",
            "ai_original_subject": subject, "ai_original_body": body,
            "evidence_summary": summary,
        })

    def _recheck_draft_grounding(self, campaign_id: str, message_id: str, *, subject: str, body: str,
                                 missing_information: list[str] | None = None, operator: str = "human",
                                 sender_supplements: dict[str, str] | None = None) -> dict[str, Any]:
        from .ollama_provider import evaluate_draft_quality
        row = self.db.fetchone("SELECT * FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        if not row:
            raise ValidationError(f"Draft not found: {message_id}")
        company_name = ""
        if row["company_id"]:
            cr = self.db.fetchone("SELECT company_name FROM companies WHERE id=?", (row["company_id"],))
            company_name = cr["company_name"] if cr else ""
        facts = self._draft_facts(campaign_id, row["company_id"])
        claim_issues = self._verify_ai_email_facts(subject, body, facts, company_name)
        effective_config = self._config(campaign_id).to_dict()
        for key, value in (sender_supplements or {}).items():
            if value:
                effective_config["sender_title" if key == "sender_position" else key] = value
        assessment = evaluate_draft_quality(
            subject=subject, body=body, facts=facts, config=effective_config,
            claim_issues=claim_issues, missing_information=missing_information or [],
            recipient_company=company_name,
        )
        missing = sorted(set(claim_issues) | set(assessment["missing_information"]))
        status = "DRAFT_INCOMPLETE" if missing else "draft"
        with self.db.transaction(immediate=True):
            self.db.execute("UPDATE outbound_messages SET subject=?,body=?,status=?,missing_variables_json=? WHERE id=?",
                            (subject, body, status, json_dumps(missing), message_id))
        return {
            "message_id": message_id, "status": status, "missing_information": missing,
            "quality_assessment": assessment, "rechecked": True, "operator": operator,
        }

    # Stage 4.5 P2-03: per-company generation isolation and bounded retry.
    MAX_DRAFT_ATTEMPTS = 2
    _DETERMINISTIC_REJECTION_MARKERS = (
        "company_name_not_grounded", "unverified_number:", "untrusted_instruction_echo",
    )

    @classmethod
    def _is_retryable_draft_error(cls, exc: BaseException | None) -> bool:
        """Only transport/transient model-output failures may be retried (max 2 attempts)."""
        if exc is None:
            return False
        text = str(exc).lower()
        if any(marker in text for marker in cls._DETERMINISTIC_REJECTION_MARKERS):
            return False
        if isinstance(exc, (ValidationError, ConfigurationError, PermissionDeniedError, BudgetExceededError)):
            return False
        from .ollama_provider import OllamaProviderError
        if isinstance(exc, OllamaProviderError):
            if getattr(exc, "retryable", False):
                return True
            return any(token in text for token in (
                "company name is absent", "invalid json", "no output", "strict schema validation",
            ))
        return bool(getattr(exc, "retryable", False))

    def _company_generation_attempts(self, campaign_id: str, company_id: str) -> int:
        rows = self.db.fetchall(
            "SELECT details_json FROM audit_logs WHERE campaign_id=? AND event_type='Draft Generation Attempt' "
            "AND entity_type='company' AND entity_id=?", (campaign_id, company_id))
        return len(rows)

    def _generate_one_company(self, campaign_id: str, config: CampaignConfig,
                              template: dict[str, Any] | None, row: Any,
                              *, ai_generator: Any, ai_mode: bool) -> dict[str, Any]:
        """Stage 4.5 P2-03: one company = one independent generation, save and result record."""
        from .ollama_provider import evaluate_draft_quality, resolve_sender_profile
        company_id = row["id"]
        attempts_before = self._company_generation_attempts(campaign_id, company_id)
        existing = self.db.fetchone(
            "SELECT id,status,missing_variables_json FROM outbound_messages "
            "WHERE campaign_id=? AND company_id=? AND message_kind='first_touch' ORDER BY created_at DESC LIMIT 1",
            (campaign_id, company_id))
        if existing:
            quality = "NEEDS_REVIEW" if existing["status"] == "DRAFT_INCOMPLETE" else "VERIFIED"
            return {
                "company_id": company_id, "company_name": row["company_name"],
                "generation_status": "SUCCESS", "quality_status": quality,
                "attempt_count": attempts_before, "error_reason": "", "draft_id": existing["id"],
                "reused_existing": True,
            }
        effective_config = {**config.to_dict(), **resolve_sender_profile(config.to_dict())}
        last_exc: BaseException | None = None
        attempt_count = attempts_before
        for attempt in range(1, self.MAX_DRAFT_ATTEMPTS + 1):
            attempt_count = attempts_before + attempt
            self.db.audit("Draft Generation Attempt", campaign_id, "company", company_id, {
                "attempt_count": attempt_count, "company_name": row["company_name"],
                "recipient_company": row["company_name"],
                "sender_profile": {k: effective_config.get(k, "") for k in
                                   ("sender_name", "sender_title", "sender_organization")},
                "email_mode": config.email_mode, "retry": attempt > 1,
            })
            try:
                tracking_url = ""
                if config.tracking_enabled and (config.website_url or row["website"]):
                    tracking = self.tracking.create_link(
                        campaign_id, config.website_url or row["website"], company_id=company_id,
                        contact_id=row["contact_id"], country=row["country"],
                        admin_level_1=row["admin_level_1"], city=row["city"],
                        customer_type=row["customer_type"], template_id=config.template_id,
                        template_version=config.template_version, sender_account_id=config.sender_account_id)
                    tracking_url = tracking["tracking_url"]
                facts = {r["field_name"]: json.loads(r["value_json"] or "null")
                         for r in self.db.fetchall("SELECT field_name,value_json FROM research_results WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))}
                company_custom = json.loads(row["custom_fields_json"] or "{}")
                contact_custom = json.loads(row["contact_custom_fields"] or "{}")
                contact_name = row["contact_name"] or ""
                first_name = contact_name.split()[0] if contact_name.strip() else ""
                values: dict[str, Any] = {
                    "first_name": first_name, "contact_name": contact_name,
                    "company_name": row["company_name"], "country": row["country"],
                    "sender_name": effective_config.get("sender_name", ""),
                    "sender_title": effective_config.get("sender_title", ""),
                    "sender_position": effective_config.get("sender_title", ""),
                    "sender_organization": effective_config.get("sender_organization", ""),
                    "state": row["admin_level_1"], "admin_level_1": row["admin_level_1"],
                    "city": row["city"], "customer_type": row["customer_type"],
                    "website": row["website"], "website_url": row["website"],
                    "tracked_website_url": tracking_url, "tracking_url": tracking_url,
                }
                for source in (facts, company_custom, contact_custom):
                    for key, value in source.items():
                        values.setdefault(normalize_variable_name(key), value)
                personalization: list[str] = []
                claim_issues: list[str] = []
                assessment: dict[str, Any] = {}
                blocking_missing: list[str] = []
                if ai_mode:
                    self._set_provider_scope(self.research, campaign_id, company_id)
                    generated_email = ai_generator(
                        config=effective_config,
                        company={"name": row["company_name"], "website": row["website"], "country": row["country"],
                                 "region": row["admin_level_1"], "city": row["city"]},
                        contact={"name": contact_name, "role": row["contact_role"], "email": row["business_email"]},
                        facts=facts, tracking_url=tracking_url, template=template)
                    # AUD-P2-07: AI output is final email content, never re-rendered as a template.
                    subject, body = generated_email["subject"], generated_email["body"]
                    personalization = [x for x in generated_email.get("personalization_fact_fields", []) if x in facts]
                    claim_issues = self._verify_ai_email_facts(subject, body, facts, row["company_name"])
                    deterministic_rejections = [i for i in claim_issues if i.startswith(self._DETERMINISTIC_REJECTION_MARKERS)]
                    if deterministic_rejections:
                        raise ValidationError("Generated email failed deterministic fact grounding: " + ", ".join(deterministic_rejections))
                    review_meta = generated_email.get("quality_assessment") or {}
                    assessment = evaluate_draft_quality(
                        subject=subject, body=body, facts=facts, config=effective_config,
                        claim_issues=claim_issues,
                        missing_information=review_meta.get("missing_information") or [],
                        recipient_company=row["company_name"],
                    )
                    blocking_missing = sorted(set(claim_issues))
                    missing = sorted(set(blocking_missing) | set(assessment["missing_information"]))
                elif template:
                    subject_result = render_template(template["subject_template"], values)
                    body_result = render_template(template["body_template"], values)
                    subject, body = subject_result.text, body_result.text
                    missing = sorted(set(subject_result.missing + body_result.missing))
                    blocking_missing = missing
                else:
                    subject = f"A practical idea for {row['company_name']}"
                    body = (f"Hi {contact_name or 'there'},\n\nI’m reaching out because {row['company_name']} looks like a strong fit for {config.product_or_service or config.customer_type}. "
                            f"{config.value_proposition or 'We help teams improve outcomes with a practical, low-friction approach.'}\n\n{config.cta}\n\nBest,\n{config.sender_account_id or 'Sales Team'}")
                    subject_result, body_result = render_template(subject, values), render_template(body, values)
                    subject, body = subject_result.text, body_result.text
                    missing = sorted(set(subject_result.missing + body_result.missing))
                    blocking_missing = missing
                status = "DRAFT_INCOMPLETE" if missing else "draft"
                message_id = f"out-{uuid.uuid4().hex[:12]}"
                created_at = utc_now()
                quality_status = assessment.get("quality_status") or ("NEEDS_REVIEW" if missing else "VERIFIED")
                with self.db.transaction(immediate=True):
                    self.db.execute(
                        "INSERT INTO outbound_messages(id,campaign_id,company_id,contact_id,sender_account_id,recipient_email,subject,body,template_id,template_version,message_kind,status,tracking_url,missing_variables_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (message_id, campaign_id, company_id, row["contact_id"], config.sender_account_id,
                         row["business_email"], subject, body, config.template_id, config.template_version,
                         "first_touch", status, tracking_url or None, json_dumps(missing), created_at))
                    if ai_mode:
                        self._record_ai_draft_generated(
                            campaign_id, message_id, row, facts, config, subject, body,
                            personalization, assessment, missing, timestamp=created_at,
                        )
                        # Stage 4.6 P2-03: unmodified raw model output + identity context
                        # retained as audit evidence for both success and identity failures.
                        self.db.audit("AI Draft Raw Model Output", campaign_id, "company", company_id, {
                            "raw_subject": subject, "raw_body": body,
                            "recipient_company": row["company_name"],
                            "sender_profile": {k: effective_config.get(k, "") for k in
                                               ("sender_name", "sender_title", "sender_organization")},
                            "quality_status": quality_status,
                            "draft_id": message_id,
                        })
                    self.db.audit("Draft Generated", campaign_id, "company", company_id, {
                        "recipient": row["business_email"], "template_id": config.template_id,
                        "personalization_fact_fields": personalization,
                        "personalization_semantics": "audit_metadata_only",
                        "missing_variables": missing, "quality_status": quality_status,
                        "high_risk_claim_evidence": assessment.get("claim_evidence") or [],
                        "ai_draft": ai_mode,
                    })
                    self.db.audit("Draft Generation Result", campaign_id, "company", company_id, {
                        "company_name": row["company_name"], "recipient_company": row["company_name"],
                        "generation_status": "SUCCESS",
                        "quality_status": quality_status, "attempt_count": attempt_count,
                        "error_reason": "", "draft_id": message_id,
                        "identity_flags": [f for f in assessment.get("high_risk_claims") or []
                                           if f in ("recipient_as_sender", "unverified_sender_identity",
                                                    "unverified_sender_organization",
                                                    "broken_sender_statement", "model_persona_signature",
                                                    "sender_addressed_as_recipient")],
                    })
                self._try_contact_state(campaign_id, company_id,
                                        ContactState.DRAFTED.value if status == "draft" else ContactState.HUMAN_REVIEW.value)
                return {
                    "company_id": company_id, "company_name": row["company_name"],
                    "generation_status": "SUCCESS", "quality_status": quality_status,
                    "attempt_count": attempt_count, "error_reason": "", "draft_id": message_id,
                    "needs_review": bool(missing), "blocking_missing": blocking_missing,
                    "unverified": bool(claim_issues),
                }
            except Exception as exc:
                last_exc = exc
                if self._is_retryable_draft_error(exc) and attempt < self.MAX_DRAFT_ATTEMPTS:
                    continue
                break
        error = to_error(last_exc)
        deterministic = any(
            marker in str(last_exc).lower() for marker in self._DETERMINISTIC_REJECTION_MARKERS)
        quality_status = "REJECTED" if deterministic else "FAILED"
        raw_row = self.db.fetchone(
            "SELECT details_json FROM audit_logs WHERE campaign_id=? AND "
            "event_type='AI Draft Raw Model Output' AND entity_type='company' AND entity_id=? "
            "ORDER BY id DESC LIMIT 1", (campaign_id, company_id))
        raw_excerpt = json.loads(raw_row["details_json"] or "{}") if raw_row else {}
        self.db.audit("Draft Generation Result", campaign_id, "company", company_id, {
            "company_name": row["company_name"], "recipient_company": row["company_name"],
            "generation_status": "FAILED",
            "quality_status": quality_status, "attempt_count": attempt_count,
            "error_reason": str(error), "error_code": error.code, "draft_id": None,
            "retryable": self._is_retryable_draft_error(last_exc),
            "raw_model_output": {"subject": raw_excerpt.get("raw_subject"),
                                 "body": raw_excerpt.get("raw_body")} if raw_excerpt else None,
        })
        return {
            "company_id": company_id, "company_name": row["company_name"],
            "generation_status": "FAILED", "quality_status": quality_status,
            "attempt_count": attempt_count, "error_reason": str(error),
            "error_code": error.code, "draft_id": None,
            "retryable": self._is_retryable_draft_error(last_exc),
        }

    _TEMPLATE_SENDER_VAR_RE = re.compile(r"\{\{\s*(sender_[a-z_]+)\s*\}\}", re.I)
    _SENDER_FIELD_ALIASES = {
        "sender_full_name": "sender_name",
        "sender_position": "sender_title", "sender_role": "sender_title",
        "sender_company": "sender_organization", "sender_company_name": "sender_organization",
    }

    def sender_profile_readiness(self, campaign_id: str) -> dict[str, Any]:
        """Stage 4.6 P2-02: read-only preflight of explicit sender identity and template variables."""
        from .ollama_provider import resolve_sender_profile
        config = self._config(campaign_id)
        profile = resolve_sender_profile(config.to_dict())
        required = ("sender_name", "sender_title", "sender_organization")
        missing = [k for k in required if not profile.get(k)]
        template_row = (self.db.fetchone(
            "SELECT * FROM template_versions WHERE template_id=? AND version=?",
            (config.template_id, config.template_version or 1)) if config.template_id else None)
        template = dict(template_row) if template_row else None
        template_vars: list[str] = []
        if template:
            for field in ("subject_template", "body_template"):
                template_vars.extend(self._TEMPLATE_SENDER_VAR_RE.findall(str(template.get(field) or "")))
        template_missing = sorted({self._SENDER_FIELD_ALIASES.get(v.lower(), v.lower())
                                   for v in template_vars
                                   if not profile.get(self._SENDER_FIELD_ALIASES.get(v.lower(), v.lower()))})
        warnings: list[str] = []
        if not profile.get("sender_organization"):
            warnings.append(
                "sender_organization is missing: no sender company will be invented or inferred from "
                "the recipient company; AI drafts that assert an identity require human review.")
        if not profile.get("sender_name"):
            warnings.append("sender_name is missing: no personal sender name will be invented.")
        if template_missing:
            warnings.append("Template requires sender variables not configured: " + ", ".join(template_missing))
        ai_mode = config.email_mode.lower() in {"ai_generate", "ai_generate_and_edit"}
        blocking = bool(template_missing and not ai_mode)
        return {
            "campaign_id": campaign_id, "email_mode": config.email_mode,
            "sender_profile": profile, "missing_fields": missing,
            "sender_organization_provided": bool(profile.get("sender_organization")),
            "template_sender_variables": sorted(set(template_vars)),
            "template_missing_sender_variables": template_missing,
            "template_blocking": blocking,
            "warnings": warnings, "ready_for_generation": not blocking,
            "config_fields": list(required), "no_recipient_inference": True,
        }

    def generate(self, campaign_id: str) -> dict[str, Any]:
        current_status = self.campaign(campaign_id)["status"]
        if current_status not in (
            CampaignState.RESEARCHED.value, CampaignState.CONTACT_FOUND.value,
            CampaignState.CONTACT_NOT_FOUND.value, CampaignState.DRAFTED.value,
            CampaignState.RETRYING.value, CampaignState.TEST_READY.value,
        ):
            raise StateTransitionError("generate requires researched data or contact research")
        if current_status in (CampaignState.RESEARCHED.value, CampaignState.CONTACT_FOUND.value,
                              CampaignState.CONTACT_NOT_FOUND.value):
            self._set_campaign_state(campaign_id, CampaignState.DRAFTED)
        # Stage 4.6 P2-02: preflight BEFORE batch generation; never mutate campaign state
        # on a configuration gap so the user can fix CampaignConfig and re-run.
        readiness = self.sender_profile_readiness(campaign_id)
        self.db.audit("Sender Profile Preflight", campaign_id, "campaign", campaign_id, readiness)
        if readiness["template_blocking"]:
            raise ConfigurationError(
                "Template requires sender variables before batch generation: " +
                ", ".join(readiness["template_missing_sender_variables"]) +
                ". Set sender_name / sender_title / sender_organization in the Campaign JSON config; "
                "recipient company values will never be substituted automatically.")
        try:
            config = self._config(campaign_id)
            template_row = self.db.fetchone("SELECT * FROM template_versions WHERE template_id=? AND version=?", (config.template_id, config.template_version or 1)) if config.template_id else None
            template = dict(template_row) if template_row else None
            rows = self.db.fetchall("SELECT c.*,ct.id AS contact_id,ct.name AS contact_name,ct.role AS contact_role,ct.business_email,ct.custom_fields_json AS contact_custom_fields FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? AND cc.qualification_status='qualified' AND (ct.status='active' OR ct.status IS NULL)", (campaign_id,))
            ai_generator = getattr(self.model_assist, "generate_email", None) if self.model_assist is not None else None
            if ai_generator is None:
                ai_generator = getattr(self.research, "generate_email", None)
            ai_mode = bool(ai_generator and config.email_mode.lower() in {"ai_generate", "ai_generate_and_edit"})
            company_results: list[dict[str, Any]] = []
            for row in rows:
                if not row["business_email"]:
                    continue
                company_results.append(self._generate_one_company(
                    campaign_id, config, template, row, ai_generator=ai_generator, ai_mode=ai_mode))
            generated = sum(1 for r in company_results if r["generation_status"] == "SUCCESS")
            incomplete = sum(1 for r in company_results if r.get("needs_review"))
            unverified = sum(1 for r in company_results if r.get("unverified"))
            blocked_incomplete = sum(1 for r in company_results if r.get("blocking_missing"))
            failed = [r for r in company_results if r["generation_status"] == "FAILED"]
            complete = generated - blocked_incomplete
            needs_review = incomplete - blocked_incomplete
            batch_status = ("SUCCESS" if generated and not failed else
                            "PARTIAL_SUCCESS" if generated and failed else "FAILED")
            base = {
                "drafted": generated, "draft_incomplete": incomplete,
                "needs_human_review": needs_review, "draft_unverified": unverified,
                "company_results": company_results, "failed_companies": len(failed),
                "batch_status": batch_status,
            }
            if generated == 0 and not company_results:
                reason = "no eligible contacts with verified active email"
                self.db.audit("Draft Generation Blocked", campaign_id, "campaign", campaign_id,
                              {"drafted": 0, "incomplete": 0, "reason": reason})
                return {"ok": False, **base, "blocked_reason": reason, "status": self.campaign(campaign_id)["status"]}
            if complete == 0:
                reason = ("all company generations failed" if generated == 0
                          else "all drafts are incomplete or contain unverified claims")
                self.db.audit("Draft Generation Blocked", campaign_id, "campaign", campaign_id,
                              {"drafted": generated, "incomplete": incomplete, "failed": len(failed), "reason": reason})
                if generated == 0:
                    error_message = "; ".join(f"{r['company_name']}: {r['error_reason']}" for r in failed)
                    self._set_campaign_state(campaign_id, CampaignState.FAILED.value,
                                             {"stage": "generate", "failed_companies": failed},
                                             error_code="GENERATION_FAILED", error_message=error_message,
                                             stage="generate")
                    return {"ok": False, **base, "blocked_reason": reason, "status": CampaignState.FAILED.value}
                return {"ok": False, **base, "blocked_reason": reason, "status": self.campaign(campaign_id)["status"]}
            if current_status != CampaignState.TEST_READY.value:
                self._set_campaign_state(campaign_id, CampaignState.TEST_READY,
                                         {"drafted": generated, "incomplete": incomplete, "complete": complete,
                                          "failed_companies": len(failed), "batch_status": batch_status})
            return base
        except Exception as exc:
            self._fail_campaign(campaign_id, "generate", exc)
            raise to_error(exc) from exc

    def update_draft(self, campaign_id: str, message_id: str, *, subject: str, body: str) -> None:
        """AUD-P2-06: user text is stored verbatim; Stage 4.2 re-checks AI drafts."""
        row = self.db.fetchone("SELECT id,status,subject,body FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        if not row:
            raise ValidationError(f"Draft not found: {message_id}")
        if row["status"] not in {"draft", "DRAFT_INCOMPLETE"}:
            raise ValidationError("only unsent draft messages can be edited")
        ai_original = self._draft_events(campaign_id, message_id, event_type="AI Draft Generated", limit=1)
        if ai_original:
            prior_missing = list(ai_original[0]["details"].get("missing_information") or [])
            reviews = self._draft_events(campaign_id, message_id, event_type="Draft Review Saved", newest_first=True, limit=1)
            supplemented = set((reviews[0]["details"].get("human_supplements") or {}) if reviews else {})
            carried = [k for k in prior_missing if k not in supplemented]
            recheck = self._recheck_draft_grounding(campaign_id, message_id, subject=subject, body=body,
                                                    missing_information=carried)
            after_status = recheck["status"]
            after_quality = recheck["quality_assessment"]["quality_status"]
        else:
            with self.db.transaction(immediate=True):
                self.db.execute("UPDATE outbound_messages SET subject=?,body=?,status='draft',missing_variables_json='[]' WHERE id=?", (subject, body, message_id))
            after_status = "draft"
            after_quality = "VERIFIED"
        self.db.audit("Draft Human Edited", campaign_id, "outbound_message", message_id, {
            "literal_braces_preserved": True, "before_subject": row["subject"], "before_body": row["body"],
            "after_subject": subject, "after_body": body,
            "status_after": after_status, "quality_status_after": after_quality,
            "grounding_rechecked": bool(ai_original), "send_authorization": "NOT_AUTHORIZED",
        })
        incomplete = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status='DRAFT_INCOMPLETE'", (campaign_id,))["n"]
        complete = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status='draft'", (campaign_id,))["n"]
        if not incomplete and complete and self.campaign(campaign_id)["status"] == CampaignState.DRAFTED.value:
            self._set_campaign_state(campaign_id, CampaignState.TEST_READY, {"drafted": complete, "incomplete": 0, "via": "draft_edit"})

    @staticmethod
    def _apply_sender_supplement(body: str, supplements: dict[str, str]) -> str:
        """Deterministically apply human-supplied sender identity without duplicating sign-offs."""
        from .ollama_provider import PLACEHOLDER_RE
        text = re.sub(r"[ \t]*" + PLACEHOLDER_RE.pattern, "", body.rstrip(), flags=re.I)
        # When a human supplies real sender identity, remove fabricated AI identity
        # rather than keeping both the model's persona and the human signature.
        if supplements.get("sender_name"):
            text = re.sub(r"\s*My name is Qwen,?\s*and I am reaching out from Alibaba Cloud\.?", "", text, flags=re.I)
            text = re.sub(
                r"(?im)^\s*(?:best regards|best|regards|sincerely),?\s*\n\s*"
                r"(?:Qwen|Alibaba Cloud|OpenAI|ChatGPT|Claude|Gemini|Llama)\s*$", "", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        signoff = re.search(r"(?im)^\s*(?:best regards|best|regards|sincerely),?\s*$", text)
        if signoff and not text[signoff.end():].strip():
            text = text[:signoff.start()].rstrip()
        lines = [supplements[k] for k in ("sender_name", "sender_position", "sender_organization") if supplements.get(k)]
        if not lines:
            return text
        return text + "\n\nBest regards,\n" + "\n".join(lines)

    def draft_review(self, campaign_id: str, message_id: str) -> dict[str, Any]:
        """Stage 4.2: full human-review view of one AI Draft with evidence linkage."""
        row = self.db.fetchone(
            "SELECT om.*, c.company_name, c.country FROM outbound_messages om "
            "LEFT JOIN companies c ON c.id=om.company_id WHERE om.id=? AND om.campaign_id=?",
            (message_id, campaign_id))
        if not row:
            raise ValidationError(f"Draft not found: {message_id}")
        config = self._config(campaign_id)
        generated = self._draft_events(campaign_id, message_id, event_type="AI Draft Generated", newest_first=True, limit=1)
        edits = self._draft_events(campaign_id, message_id, event_type="Draft Human Edited")
        checks = self._draft_events(campaign_id, message_id, event_type="Draft Grounding Checked")
        reviews = self._draft_events(campaign_id, message_id, event_type="Draft Review Saved", newest_first=True, limit=1)
        original = generated[0]["details"] if generated else {}
        last_review = reviews[0]["details"] if reviews else {}
        last_check = checks[-1]["details"] if checks else {}
        last_assessment = last_check.get("quality_assessment") if isinstance(last_check.get("quality_assessment"), dict) else {}
        missing = json.loads(row["missing_variables_json"] or "[]")
        quality = (last_assessment.get("quality_status") or last_check.get("quality_status")
                   or original.get("quality_status")
                   or ("NEEDS_REVIEW" if missing else "VERIFIED"))
        # A fresh post-edit check with zero flags must clear stale original flags.
        if "high_risk_claims" in last_assessment:
            high_risk = last_assessment["high_risk_claims"]
            high_risk_evidence = last_assessment.get("claim_evidence") or []
        elif "high_risk_claims" in last_check:
            high_risk = last_check["high_risk_claims"]
            high_risk_evidence = (last_check.get("quality_assessment") or {}).get("claim_evidence") or []
        else:
            high_risk = (original.get("high_risk_claims")
                         or [x for x in missing if "unverified" in x or "inconsistent" in x])
            high_risk_evidence = original.get("high_risk_claim_evidence") or []
        evidence = original.get("evidence_summary") or self._draft_evidence_summary(
            campaign_id, row["company_id"], self._draft_facts(campaign_id, row["company_id"]),
            verified_facts_used=[], unconfirmed_claims=high_risk,
            missing_information=missing, grounding_status=quality,
            model_name=original.get("model_name") or self._draft_model_name(),
            generation_timestamp=row["created_at"],
        )
        history = [
            {"event": e["event_type"], "at": e["created_at"],
             "quality_status": e["details"].get("quality_status")}
            for e in self._draft_events(campaign_id, message_id)
        ]
        ai_content = ({"subject": original.get("ai_original_subject"), "body": original.get("ai_original_body")}
                      if original else None)
        human_content = ({"subject": edits[-1]["details"].get("after_subject"),
                          "body": edits[-1]["details"].get("after_body")}
                         if edits else None)
        return {
            "message_id": message_id, "campaign_id": campaign_id,
            "subject": row["subject"], "body": row["body"],
            "company": row["company_name"] or "", "country": row["country"] or "",
            "product": config.product_or_service,
            "model_name": evidence.get("model_name") or original.get("model_name") or self._draft_model_name(),
            "quality_status": quality,
            "missing_information": missing, "high_risk_claims": high_risk,
            "high_risk_claim_evidence": high_risk_evidence,
            "evidence_summary": evidence,
            "human_review_required": bool(quality != "VERIFIED" or missing or high_risk),
            "ready_for_next_step": row["status"] == "draft" and quality == "VERIFIED" and not missing,
            "draft_status": row["status"],
            "review_status": last_review.get("review_status") or "NOT_REVIEWED",
            "send_authorization": "NOT_AUTHORIZED",
            "ai_original_content": ai_content,
            "human_edited_content": human_content,
            "final_saved_content": {"subject": row["subject"], "body": row["body"]},
            "human_supplements": last_review.get("human_supplements") or {},
            "post_edit_grounding": last_check or None,
            "version_history": history,
        }

    def list_draft_reviews(self, campaign_id: str) -> list[dict[str, Any]]:
        ids = [r["id"] for r in self.db.fetchall(
            "SELECT id FROM outbound_messages WHERE campaign_id=? ORDER BY created_at", (campaign_id,))]
        return [{
            "message_id": x["message_id"], "company": x["company"], "country": x["country"],
            "product": x["product"], "model_name": x["model_name"],
            "quality_status": x["quality_status"], "missing_information": x["missing_information"],
            "high_risk_claims": x["high_risk_claims"],
            "high_risk_claim_evidence": x["high_risk_claim_evidence"],
            "human_review_required": x["human_review_required"],
            "ready_for_next_step": x["ready_for_next_step"], "review_status": x["review_status"],
            "draft_status": x["draft_status"], "send_authorization": x["send_authorization"],
        } for x in (self.draft_review(campaign_id, mid) for mid in ids)]

    def review_draft(self, campaign_id: str, message_id: str, *, sender_name: str | None = None,
                     sender_position: str | None = None, sender_organization: str | None = None,
                     subject: str | None = None, body: str | None = None, mark_reviewed: bool = False,
                     operator: str = "human") -> dict[str, Any]:
        """Human review workflow: supplement, edit, recheck grounding; never authorizes sending."""
        row = self.db.fetchone("SELECT * FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        if not row:
            raise ValidationError(f"Draft not found: {message_id}")
        if row["status"] not in {"draft", "DRAFT_INCOMPLETE"}:
            raise ValidationError("only unsent draft messages can be reviewed or edited")
        supplements: dict[str, str] = {}
        for key, value in (("sender_name", sender_name), ("sender_position", sender_position),
                           ("sender_organization", sender_organization)):
            if value is not None and value.strip():
                supplements[key] = value.strip()
        final_subject = row["subject"] if subject is None else subject
        final_body = row["body"] if body is None else body
        if supplements:
            final_body = self._apply_sender_supplement(final_body, supplements)
        if final_subject != row["subject"] or final_body != row["body"]:
            self.db.audit("Draft Human Edited", campaign_id, "outbound_message", message_id, {
                "before_subject": row["subject"], "before_body": row["body"],
                "after_subject": final_subject, "after_body": final_body,
                "human_supplements": supplements, "send_authorization": "NOT_AUTHORIZED",
            })
        generated = self._draft_events(campaign_id, message_id, event_type="AI Draft Generated", newest_first=True, limit=1)
        prior_missing = list(generated[0]["details"].get("missing_information") or []) if generated else json.loads(row["missing_variables_json"] or "[]")
        # Stage 4.6: human-supplied identity or an explicit human review decision
        # resolves *profile gaps*, but NEVER clears textual identity/claim risks;
        # _recheck_draft_grounding re-runs the full identity boundary on final text.
        human_changed = bool(supplements or final_subject != row["subject"] or final_body != row["body"])
        carried = [k for k in prior_missing if k not in supplements and not (
            mark_reviewed and human_changed and k in {"sender_name", "sender_organization"})]
        recheck = self._recheck_draft_grounding(campaign_id, message_id, subject=final_subject,
                                                body=final_body, missing_information=carried,
                                                operator=operator, sender_supplements=supplements)
        assessment = recheck["quality_assessment"]
        quality = assessment["quality_status"]
        if mark_reviewed:
            review_status = "HUMAN_REVIEWED" if quality == "VERIFIED" else "HUMAN_REVIEWED_WITH_WARNINGS"
        elif supplements or final_subject != row["subject"] or final_body != row["body"]:
            review_status = "IN_PROGRESS"
        else:
            review_status = "NOT_REVIEWED"
        self.db.audit("Draft Grounding Checked", campaign_id, "outbound_message", message_id, recheck)
        self.db.audit("Draft Review Saved", campaign_id, "outbound_message", message_id, {
            "message_id": message_id, "review_status": review_status,
            "human_supplements": supplements, "mark_reviewed": bool(mark_reviewed),
            "quality_status": quality, "high_risk_claims": assessment["high_risk_claims"],
            "high_risk_claim_evidence": assessment["claim_evidence"],
            "missing_information": recheck["missing_information"],
            "post_edit_grounding_performed": True,
            "send_authorization": "NOT_AUTHORIZED", "operator": operator,
        })
        view = self.draft_review(campaign_id, message_id)
        view["warnings"] = (["high_risk_claims_remain: " + ", ".join(assessment["high_risk_claims"])]
                            if assessment["high_risk_claims"] else []) + (
                            ["missing_information_remains: " + ", ".join(recheck["missing_information"])]
                            if recheck["missing_information"] else [])
        return view

    def save_draft_as_template(self, campaign_id: str, message_id: str, name: str) -> tuple[str, int]:
        row = self.db.fetchone("SELECT subject,body,status FROM outbound_messages WHERE id=? AND campaign_id=?", (message_id, campaign_id))
        if not row:
            raise ValidationError(f"Draft not found: {message_id}")
        if row["status"] != "draft":
            raise ValidationError("only unsent draft messages can be saved as a template")
        template = self.add_template(name, row["subject"], row["body"], mode="saved_draft")
        self.db.audit("Draft Saved As Template", campaign_id, "outbound_message", message_id, {"template_id": template[0], "version": template[1]})
        return template

    def _sender_email(self, config: CampaignConfig) -> str:
        if not config.sender_account_id:
            raise ConfigurationError("sender_account_id is required")
        row = self.db.fetchone("SELECT email_address FROM email_accounts WHERE id=? AND active=1", (config.sender_account_id,))
        if not row:
            raise ConfigurationError("sender account is missing or inactive")
        return row["email_address"]

    def _channel(self, channel_id: str | None) -> dict[str, Any] | None:
        if not channel_id:
            return None
        row = self.db.fetchone("SELECT * FROM notification_channels WHERE id=? AND active=1", (channel_id,))
        return dict(row) if row else None

    # ----- notification outbox (AUD-P2-13) -----
    def _notify(self, campaign_id: str, channel_id: str | None, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        channel = self._channel(channel_id)
        if not channel:
            return {"status": "skipped", "reason": "no_channel"}
        idem = self._idempotency_key("notify", campaign_id, channel_id, event_type, json_dumps(payload))
        existing = self.db.fetchone("SELECT * FROM notification_outbox WHERE idempotency_key=?", (idem,))
        with self.db.transaction(immediate=True):
            if existing:
                if existing["status"] == "sent":
                    return {"status": "sent", "duplicate_ignored": True, "id": existing["id"]}
                if existing["status"] in {"sending", "unknown"}:
                    return {"status": existing["status"], "duplicate_ignored": True, "id": existing["id"]}
                outbox_id = existing["id"]
                self.db.execute("UPDATE notification_outbox SET status='sending',updated_at=? WHERE id=?", (utc_now(), outbox_id))
                self.db.execute("UPDATE notifications SET status='sending',attempt_count=attempt_count+1 WHERE idempotency_key=?", (idem,))
            else:
                outbox_id = f"nt-{uuid.uuid4().hex[:12]}"
                self.db.execute("INSERT INTO notification_outbox(id,campaign_id,channel_id,event_type,idempotency_key,payload_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (outbox_id, campaign_id, channel_id, event_type, idem, json_dumps(payload), "sending", utc_now(), utc_now()))
                self.db.execute("INSERT INTO notifications(id,campaign_id,channel_id,event_type,payload_json,idempotency_key,status,attempt_count,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (outbox_id, campaign_id, channel_id, event_type, json_dumps(payload), idem, "sending", 1, utc_now()))
        try:
            if getattr(self.notifications, "is_real_provider", False):
                if not str(channel.get("target", "")).startswith("env:FEISHU_TEST_WEBHOOK_URL"):
                    raise PermissionDeniedError("Real Feishu notifications are limited to env:FEISHU_TEST_WEBHOOK_URL test channels.")
                payload = {**payload, "summary": "Test-only campaign event; no customer outreach was sent."}
            result = self.notifications.send(channel, event_type, payload)
            ok = bool(result.get("ok", True))
            status = "sent" if ok else "failed"
            error = "provider returned ok=false" if not ok else None
            provider_id = result.get("provider_message_id")
        except Exception as exc:
            err = to_error(exc)
            status = "failed"
            error = str(err)
            provider_id = None
            self.db.audit("Notification Failed", campaign_id, "notification", outbox_id, {"event_type": event_type, "error_code": err.code, "error": error})
        with self.db.transaction(immediate=True):
            self.db.execute("UPDATE notification_outbox SET status=?,provider_message_id=?,error_code=?,error_message=?,updated_at=? WHERE id=?",
                            (status, provider_id, None if status == "sent" else "NOTIFICATION_DELIVERY_FAILED", error, utc_now(), outbox_id))
            self.db.execute("UPDATE notifications SET status=?,provider_message_id=?,error_code=?,error_message=? WHERE id=?",
                            (status, provider_id, None if status == "sent" else "NOTIFICATION_DELIVERY_FAILED", error, outbox_id))
        return {"status": status, "id": outbox_id, "error": error}

    def retry_notifications(self, campaign_id: str) -> dict[str, Any]:
        rows = self.db.fetchall("SELECT * FROM notification_outbox WHERE campaign_id=? AND status='failed'", (campaign_id,))
        results = []
        for row in rows:
            results.append(self._notify(campaign_id, row["channel_id"], row["event_type"], json.loads(row["payload_json"])))
        return {"retried": len(rows), "results": results}

    # ----- reliable two-phase sending (AUD-P1-04, P2-03, P2-13) -----
    def _sent_attempt_status(self, key: str) -> str | None:
        row = self.db.fetchone("SELECT status FROM send_attempts WHERE idempotency_key=? ORDER BY attempt_no DESC LIMIT 1", (key,))
        return row["status"] if row else None

    @staticmethod
    def _is_unknown_send_error(exc: BaseException) -> bool:
        if isinstance(exc, SendOutcomeUnknownError):
            return True
        text = str(exc).lower()
        return any(marker in text for marker in _UNKNOWN_SEND_ERRORS)

    def _send_one(self, campaign_id: str, draft: Any, *, sender: str, mode: str, recipient: str, metadata: dict[str, Any]) -> dict[str, Any]:
        key = self._idempotency_key("send", mode, campaign_id, draft["id"], recipient)
        prior = self._sent_attempt_status(key)
        if prior == "sent":
            return {"outcome": "already_sent", "idempotency_key": key}
        if prior in SEND_UNKNOWN_LEGACY_STATUSES:
            return {"outcome": SEND_UNKNOWN_STATUS, "idempotency_key": key}
        # Stage 3.9 P2-05: a different idempotency key must not bypass an
        # unresolved UNKNOWN send elsewhere in the same campaign.
        try:
            self._assert_no_unresolved_unknown(campaign_id)
        except PermissionDeniedError:
            return {"outcome": SEND_UNKNOWN_STATUS, "idempotency_key": key,
                    "blocked_by": "campaign_unresolved_unknown"}
        with self.db.transaction(immediate=True):
            attempt_no = int(self.db.fetchone("SELECT COALESCE(MAX(attempt_no),0) n FROM send_attempts WHERE outbound_message_id=?", (draft["id"],))["n"]) + 1
            now = utc_now()
            self.db.execute(
                "INSERT INTO send_attempts(outbound_message_id,campaign_id,idempotency_key,attempt_no,mode,status,started_at,lease_until,resolution_status) "
                "VALUES(?,?,?,?,?,'sending',?,?,'PENDING')",
                (draft["id"], campaign_id, key, attempt_no, mode, now, recovery_lease_until()),
            )
            self.db.execute("UPDATE outbound_messages SET status='sending',send_status='sending',send_attempts=?,last_error_code=NULL,last_error_message=NULL WHERE id=?", (attempt_no, draft["id"]))
        try:
            result = self.email.send_email(sender=sender, recipient=recipient, subject=draft["subject"], body=draft["body"], live=False, metadata=metadata)
            provider_id = str(result.get("provider_message_id") or "")
        except Exception as exc:
            err = to_error(exc)
            unknown = self._is_unknown_send_error(exc)
            outcome = SEND_UNKNOWN_STATUS if unknown else "failed"
            resolution = "UNKNOWN" if unknown else "CONFIRMED_NOT_SENT"
            with self.db.transaction(immediate=True):
                self.db.execute(
                    "UPDATE send_attempts SET status=?,resolution_status=?,error_code=?,error_message=?,finished_at=?,lease_until=NULL "
                    "WHERE idempotency_key=? AND status='sending'",
                    (outcome, resolution, err.code, str(err), utc_now(), key),
                )
                self.db.execute("UPDATE outbound_messages SET status=?,send_status=?,last_error_code=?,last_error_message=? WHERE id=?",
                                (outcome, SEND_UNKNOWN_REPORT_STATUS if unknown else "failed", err.code, str(err), draft["id"]))
            self.db.audit("Send Result Unknown" if unknown else "Send Failed", campaign_id, "outbound_message", draft["id"], {"attempt": attempt_no, "error_code": err.code, "error": str(err)})
            return {"outcome": outcome, "error": str(err), "error_code": err.code, "idempotency_key": key}
        final_status = "test_sent" if mode == "test" else "sent"
        with self.db.transaction(immediate=True):
            self.db.execute(
                "UPDATE send_attempts SET status='sent',resolution_status='CONFIRMED_SENT',provider_message_id=?,finished_at=?,lease_until=NULL "
                "WHERE idempotency_key=? AND status='sending'",
                (provider_id, utc_now(), key),
            )
            self.db.execute("UPDATE outbound_messages SET status=?,send_status='sent',provider_message_id=?,sent_at=? WHERE id=?", (final_status, provider_id, utc_now(), draft["id"]))
        if mode == "live":
            self.db.audit("Email Sent", campaign_id, "outbound_message", draft["id"], {"recipient": recipient, "provider": "fake", "test_mode": True})
        return {"outcome": "sent", "provider_message_id": provider_id, "idempotency_key": key}

    def send_status(self, campaign_id: str) -> dict[str, Any]:
        statuses = {row["status"]: row["n"] for row in self.db.fetchall("SELECT status,COUNT(*) n FROM outbound_messages WHERE campaign_id=? GROUP BY status", (campaign_id,))}
        attempts = [dict(row) for row in self.db.fetchall("SELECT * FROM send_attempts WHERE campaign_id=? ORDER BY id", (campaign_id,))]
        return {"statuses": statuses, "attempts": attempts,
                "unknown_count": sum(1 for a in attempts if a["status"] in SEND_UNKNOWN_LEGACY_STATUSES)}

    def send_test(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        self._assert_no_unresolved_unknown(campaign_id)
        incomplete = self.db.fetchall("SELECT id FROM outbound_messages WHERE campaign_id=? AND status='DRAFT_INCOMPLETE'", (campaign_id,))
        if incomplete:
            raise ValidationError("DRAFT_INCOMPLETE messages must be fixed before test send.")
        if campaign["status"] != CampaignState.TEST_READY.value:
            raise StateTransitionError("campaign is not ready for test")
        config = self._config(campaign_id)
        sender = self._sender_email(config)
        if not config.test_email:
            raise ConfigurationError("test_email is required")
        drafts = self.db.fetchall("SELECT * FROM outbound_messages WHERE campaign_id=? AND status='draft' ORDER BY created_at", (campaign_id,))
        if not drafts:
            raise ValidationError("no complete drafts")
        sent = failed = unknown = already = 0
        try:
            for draft in drafts:
                outcome = self._send_one(campaign_id, draft, sender=sender, mode="test", recipient=config.test_email,
                                         metadata={"campaign_id": campaign_id, "approved": False, "approved_test_recipient": config.test_email,
                                                   "campaign_recipient": False, "original_recipient": draft["recipient_email"], "test_only": True})
                if outcome.get("blocked_by") == "campaign_unresolved_unknown":
                    break  # campaign-level UNKNOWN guard: stop remaining sends
                if outcome["outcome"] == "sent": sent += 1
                elif outcome["outcome"] == "already_sent": already += 1
                elif outcome["outcome"] == SEND_UNKNOWN_STATUS: unknown += 1
                else: failed += 1
            total = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status IN ('test_sent','sent')", (campaign_id,))["n"]
            notification = self._notify(campaign_id, config.test_notification_channel_id, "test_send", {"campaign": campaign_id, "count": sent, "test_recipient": config.test_email})
            if failed or unknown:
                self._set_campaign_state(campaign_id, CampaignState.FAILED.value,
                                         {"stage": "send_test", "sent": sent, "failed": failed, "unknown": unknown},
                                         error_code="PARTIAL_TEST_SEND", error_message=f"sent={sent}, failed={failed}, unknown={unknown}", stage="send_test")
                return {"sent": sent, "recipient": config.test_email, "live": False, "failed": failed, "unknown": unknown, "cumulative_sent": total, "notification": notification}
            self._set_campaign_state(campaign_id, CampaignState.TEST_SENT, {"count": sent, "recipient": config.test_email, "notification": notification})
            self._set_campaign_state(campaign_id, CampaignState.AWAITING_APPROVAL)
            return {"sent": sent, "recipient": config.test_email, "live": False}
        except Exception as exc:
            self._fail_campaign(campaign_id, "send_test", exc)
            raise to_error(exc) from exc

    def approve(self, campaign_id: str) -> None:
        if self.campaign(campaign_id)["status"] != CampaignState.AWAITING_APPROVAL.value:
            raise StateTransitionError("campaign is not awaiting approval")
        now = utc_now()
        with self.db.transaction(immediate=True):
            self.db.execute("UPDATE campaigns SET approved_at=?,updated_at=? WHERE id=?", (now, now, campaign_id))
        self._set_campaign_state(campaign_id, CampaignState.APPROVED)
        self.db.audit("Campaign Approved", campaign_id, "campaign", campaign_id, {})

    def _per_day_sent(self, campaign_id: str) -> int:
        today = datetime.now(UTC).date().isoformat()
        # Only live (customer/live-mode) sends count toward per_day; test sends do not.
        # Failed/unknown attempts also consume the daily quota so retries cannot
        # bypass the sending limit by hammering the mail provider.
        row = self.db.fetchone(
            "SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status IN ('sent','sending','unknown','unknown_result','failed') AND COALESCE(sent_at,created_at)>=?",
            (campaign_id, today),
        )
        row2 = self.db.fetchone(
            "SELECT COUNT(*) n FROM send_attempts WHERE campaign_id=? AND mode='live' AND started_at>=?",
            (campaign_id, today),
        )
        return max(int(row["n"]), int(row2["n"]))

    def start(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        self._assert_no_unresolved_unknown(campaign_id)
        if campaign["status"] != CampaignState.APPROVED.value:
            raise StateTransitionError("live send requires campaign APPROVED")
        # Customer/lead sends are impossible through a credentialed provider.
        if getattr(self.email, "is_real_provider", False):
            raise PermissionDeniedError("hard-blocks customer/lead sends; only send_test() may use a test-only real provider.")
        config = self._config(campaign_id)
        sender = self._sender_email(config)
        live = bool(campaign["live_send"]) and os.getenv("LIVE_SEND", "false").lower() == "true"
        if live:
            raise PermissionDeniedError("Real live send is hard-blocked; no real email provider is connected")
        per_run = int(config.sending_limits.get("per_run", 50))
        per_day = int(config.sending_limits.get("per_day", 100))
        remaining = max(0, per_day - self._per_day_sent(campaign_id))
        if remaining <= 0:
            self._fail_campaign(campaign_id, "start", BudgetExceededError("per_day sending limit reached", details={"per_day": per_day}))
            raise BudgetExceededError("per_day sending limit reached", details={"per_day": per_day})
        self._set_campaign_state(campaign_id, CampaignState.SENDING, {"live": False, "per_run": per_run, "per_day_remaining": remaining})
        return self._execute_sends(campaign_id, mode="live", limit=min(per_run, remaining))

    def _execute_sends(self, campaign_id: str, *, mode: str, limit: int | None = None) -> dict[str, Any]:
        self._assert_no_unresolved_unknown(campaign_id)
        try:
            config = self._config(campaign_id)
            sender = self._sender_email(config)
            rows = self.db.fetchall("SELECT om.*,c.company_name FROM outbound_messages om LEFT JOIN companies c ON c.id=om.company_id WHERE om.campaign_id=? AND om.status='test_sent' ORDER BY om.created_at", (campaign_id,))
            if limit is not None:
                rows = rows[:limit]
            sent = blocked = failed = unknown = already = 0
            for draft in rows:
                is_blocked, reason = self.suppression.blocked(campaign_id, draft["recipient_email"], draft["company_name"] or "", config.no_go_list_ids)
                if is_blocked:
                    with self.db.transaction(immediate=True):
                        self.db.execute("UPDATE outbound_messages SET status='suppressed',send_status='suppressed' WHERE id=?", (draft["id"],))
                    self._try_contact_state(campaign_id, draft["company_id"], ContactState.SUPPRESSED.value, {"reason": reason})
                    self.db.audit("Email Suppressed", campaign_id, "outbound_message", draft["id"], {"reason": reason})
                    blocked += 1
                    continue
                outcome = self._send_one(campaign_id, draft, sender=sender, mode="live", recipient=draft["recipient_email"],
                                         metadata={"campaign_id": campaign_id, "approved": True, "test_mode": True})
                if outcome.get("blocked_by") == "campaign_unresolved_unknown":
                    break  # campaign-level UNKNOWN guard: stop remaining sends
                if outcome["outcome"] == "sent":
                    sent += 1
                    self._try_contact_state(campaign_id, draft["company_id"], ContactState.SENT.value)
                elif outcome["outcome"] == "already_sent": already += 1
                elif outcome["outcome"] == SEND_UNKNOWN_STATUS: unknown += 1
                else: failed += 1
            total = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status='sent'", (campaign_id,))["n"]
            if failed or unknown:
                details = {"sent": sent, "failed": failed, "unknown": unknown, "suppressed": blocked, "cumulative_sent": total}
                self._set_campaign_state(campaign_id, CampaignState.PARTIAL_SENT.value if sent else CampaignState.FAILED.value,
                                         {"stage": "start", **details},
                                         error_code="PARTIAL_SEND" if sent else "SEND_FAILED", error_message=json_dumps(details), stage="start")
                return {"sent": sent, "suppressed": blocked, "live": False, "provider": "fake", "failed": failed, "unknown": unknown, "cumulative_sent": total}
            self._set_campaign_state(campaign_id, CampaignState.SENT, {"sent": sent, "suppressed": blocked, "test_mode": True})
            self._set_campaign_state(campaign_id, CampaignState.WAITING_REPLY)
            return {"sent": sent, "suppressed": blocked, "live": False, "provider": "fake"}
        except Exception as exc:
            self._fail_campaign(campaign_id, "start", exc)
            raise to_error(exc) from exc

    # ----- replies and follow-up (AUD-P1-05, P2-04) -----
    def _resolve_campaign_contact(self, campaign_id: str, message: InboundMessage, headers: dict[str, str]) -> tuple[str | None, str | None, str]:
        email_addr = normalize_email(message.sender_email)
        # 1) Campaign-scoped contact association (never a global contacts lookup).
        row = self.db.fetchone(
            "SELECT ct.id contact_id, cc.company_id FROM campaign_contacts cc JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? AND ct.business_email=?",
            (campaign_id, email_addr),
        )
        if row:
            return row["company_id"], row["contact_id"], "campaign_contact"
        # 2) In-Reply-To / References against this campaign's outbound messages.
        refs = " ".join([str(headers.get("In-Reply-To", "")), str(headers.get("References", ""))])
        if refs:
            for token in set(re.findall(r"<[^>]+>", refs)):
                out = self.db.fetchone("SELECT company_id,contact_id FROM outbound_messages WHERE campaign_id=? AND provider_message_id=?", (campaign_id, token))
                if out:
                    return out["company_id"], out["contact_id"], "in_reply_to"
        # 3) Campaign-scoped company email-domain match (never cross-campaign).
        domain = email_addr.split("@", 1)[1] if "@" in email_addr else ""
        if domain:
            row = self.db.fetchone("SELECT company_id,contact_id FROM campaign_contacts WHERE campaign_id=? AND company_id IN (SELECT id FROM companies WHERE normalized_domain=?) LIMIT 1", (campaign_id, normalize_domain(domain)))
            if row:
                return row["company_id"], row["contact_id"], "campaign_domain"
        if message.contact_id:
            owned = self.db.fetchone("SELECT cc.company_id FROM campaign_contacts cc JOIN contacts ct ON ct.company_id=cc.company_id WHERE cc.campaign_id=? AND ct.id=?", (campaign_id, message.contact_id))
            if owned:
                return owned["company_id"], message.contact_id, "declared_contact"
        return None, None, "unmatched"

    def _claim_inbound(self, campaign_id: str, message: InboundMessage, config: CampaignConfig, headers: dict[str, str], company_id: str | None, contact_id: str | None) -> tuple[str, str, str]:
        uid = str(headers.get("X-Provider-UID") or "")
        account = str(config.sender_account_id or "")
        mailbox = str(config.test_email or "")
        namespace_key = self._idempotency_key("inbound", campaign_id, account, mailbox, uid, message.message_id)
        now = utc_now()
        with self.db.transaction(immediate=True):
            cur = self.db.execute(
                "INSERT OR IGNORE INTO inbound_messages(id,campaign_id,company_id,contact_id,sender_email,subject,body,headers_json,in_reply_to,references_json,provider_uid,received_at,processing_status,idempotency_key,lease_until) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'processing',?,?)",
                (message.message_id, campaign_id, company_id, contact_id, normalize_email(message.sender_email), message.subject, message.body[:6000],
                 json_dumps(headers), str(headers.get("In-Reply-To", "")), json_dumps(str(headers.get("References", "")).split()), uid, now, namespace_key, recovery_lease_until()),
            )
            if cur.rowcount == 0:
                existing = self.db.fetchone("SELECT id,processing_status,idempotency_key FROM inbound_messages WHERE id=? OR idempotency_key=?", (message.message_id, namespace_key))
                status = existing["processing_status"] if existing else "completed"
                if status == "failed":
                    self.db.execute("UPDATE inbound_messages SET processing_status='processing',error_code=NULL,error_message=NULL,processed_at=NULL,lease_until=? WHERE id=?", (recovery_lease_until(), existing["id"]))
                    return existing["id"], namespace_key, "retry_failed"
                return existing["id"] if existing else message.message_id, namespace_key, "duplicate_ignored"
            # Guard against a different message_id with the same namespace key.
            dup = self.db.fetchone("SELECT COUNT(*) n FROM inbound_messages WHERE idempotency_key=?", (namespace_key,))["n"]
            if dup > 1:
                self.db.execute("DELETE FROM inbound_messages WHERE id=?", (message.message_id,))
                return message.message_id, namespace_key, "duplicate_ignored"
        return message.message_id, namespace_key, "claimed"

    def process_inbound(self, campaign_id: str, message: InboundMessage) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        config = self._config(campaign_id)
        headers = message.headers or {}
        company_id, contact_id, attribution = self._resolve_campaign_contact(campaign_id, message, headers)
        inbound_id, idem, claim = self._claim_inbound(campaign_id, message, config, headers, company_id, contact_id)
        if claim == "duplicate_ignored":
            return {"status": "duplicate_ignored", "message_id": inbound_id, "reason": "idempotency_key already processed"}
        if attribution == "unmatched":
            self.db.audit("Inbound Message Unmatched", campaign_id, "inbound_message", inbound_id, {"sender": normalize_email(message.sender_email), "reason": "no campaign-scoped contact or outbound thread match"})
        try:
            # Local authoritative JS gate (fail-closed, no Python regex rules).
            gate = self.reply_gate(message.subject, message.sender_email, message.body)
            with self.db.transaction(immediate=True):
                if gate:
                    category = gate["category"]
                    self.db.execute("INSERT OR REPLACE INTO message_types(inbound_message_id,category,effective_reply,details_json) VALUES(?,?,?,?)",
                                    (inbound_id, category, int(gate.get("effective_reply", False)), json_dumps(gate)))
                else:
                    self.db.execute("INSERT OR REPLACE INTO message_types(inbound_message_id,category,effective_reply,details_json) VALUES(?,?,?,?)",
                                    (inbound_id, "human_reply", 1, json_dumps({"version": VERSION})))
            if gate:
                self._try_campaign_advance(campaign_id, CampaignState.MESSAGE_RECEIVED.value)
                if gate["kind"] == "suppression":
                    self.suppression.add("global", "EMAIL", message.sender_email, "explicit opt-out", "reply_gate")
                    self._try_contact_state(campaign_id, company_id, ContactState.SUPPRESSED.value, {"gate": gate["category"]})
                    self.db.audit("Suppression Added", campaign_id, "contact", contact_id, {"email": message.sender_email, "reason": gate["category"], "rules_version": gate.get("version")})
                    outcome = {"status": "suppressed", **gate}
                else:
                    target = ContactState.BOUNCED.value if gate["category"] == "bounce_or_delivery_failure" else ContactState.AUTO_REPLY_IGNORED.value
                    self._try_contact_state(campaign_id, company_id, target, {"gate": gate["category"]})
                    if target == ContactState.AUTO_REPLY_IGNORED.value:
                        self._try_campaign_advance(campaign_id, CampaignState.AUTO_REPLY_IGNORED.value)
                    self.db.audit("Bounce Processed" if target == ContactState.BOUNCED.value else "Auto Reply Ignored", campaign_id, "inbound_message", inbound_id, {**gate, "attribution": attribution})
                    outcome = {"status": target, **gate}
                self._complete_inbound(inbound_id, "invalid" if gate["kind"] != "suppression" else "suppression", None)
                return outcome
            # Confirmed human reply: untrusted external input, hard length cap.
            safe_body = str(message.body or "")[:6000]
            self._set_provider_scope(self.classifier, campaign_id, company_id)
            classification = self.classifier.classify(safe_body)
            intent = classification.get("intent") or classification.get("category")
            with self.db.transaction(immediate=True):
                self.db.execute("INSERT OR REPLACE INTO reply_classifications(inbound_message_id,intent,confidence,rationale,created_at) VALUES(?,?,?,?,?)",
                                (inbound_id, intent, classification.get("confidence"), classification.get("rationale"), utc_now()))
            self.db.audit("Human Reply Classified", campaign_id, "inbound_message", inbound_id, {**classification, "attribution": attribution, "rules_version": VERSION})
            self._try_campaign_advance(campaign_id, CampaignState.CLASSIFIED.value)
            ordinary_dnc = intent == "DO_NOT_CONTACT"
            suppress_classified_dnc = ordinary_dnc and config.ordinary_rejection_policy.lower() == "suppress"
            state = {
                "INTERESTED": ContactState.ROUTED_TO_SALES.value,
                "DO_NOT_CONTACT": ContactState.SUPPRESSED.value if suppress_classified_dnc else ContactState.HUMAN_REVIEW.value,
                "REDIRECT_CONTACT": ContactState.REDIRECTED.value,
                "OTHER_HUMAN_REPLY": ContactState.HUMAN_REVIEW.value,
                "HUMAN_REVIEW": ContactState.HUMAN_REVIEW.value,
            }.get(intent, ContactState.HUMAN_REVIEW.value)
            self._try_contact_state(campaign_id, company_id, state, {"intent": intent})
            if suppress_classified_dnc:
                self.suppression.add("global", "EMAIL", message.sender_email, "classified do-not-contact under campaign policy", "reply_classifier")
            elif ordinary_dnc:
                self.db.audit("Ordinary Rejection Needs Review", campaign_id, "inbound_message", inbound_id, {"intent": intent, "policy": config.ordinary_rejection_policy})
            notification_status = None
            notification_detail = None
            if intent == "INTERESTED":
                channel_id = self._route_channel(config, company_id)
                notification = self._notify(campaign_id, channel_id, "interested_reply", {"campaign_id": campaign_id, "intent": intent, "sender": message.sender_email, "subject": message.subject, "body": safe_body})
                notification_status = notification["status"]
                notification_detail = notification
                self._try_campaign_advance(campaign_id, CampaignState.ROUTED_TO_SALES.value)
                self.db.audit("Lead Routed", campaign_id, "inbound_message", inbound_id, {"channel_id": channel_id, "intent": intent, "notification": notification_status})
            elif intent == "REDIRECT_CONTACT":
                replacement_email = normalize_email(str(classification.get("extracted_contact_email", "")))
                if company_id and replacement_email:
                    with self.db.transaction(immediate=True):
                        existing = self.db.fetchone("SELECT id FROM contacts WHERE company_id=? AND business_email=?", (company_id, replacement_email))
                        if existing:
                            replacement_id = existing["id"]
                            self.db.audit("Contact Redirect Duplicate Ignored", campaign_id, "inbound_message", inbound_id, {"email": replacement_email})
                        else:
                            replacement_id = f"ct-{uuid.uuid4().hex[:12]}"
                            self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,created_at) VALUES(?,?,?,?,?,?,?)",
                                            (replacement_id, company_id, classification.get("extracted_contact_name", ""), classification.get("extracted_contact_role", ""), replacement_email, json_dumps({"source": "reply_redirect"}), utc_now()))
                            self.db.audit("Contact Redirected", campaign_id, "contact", replacement_id, {"source_message": inbound_id, "email": replacement_email})
                else:
                    self.db.audit("Contact Redirected", campaign_id, "inbound_message", inbound_id, {"next_action": "collect replacement contact"})
                self._try_campaign_advance(campaign_id, CampaignState.REDIRECTED.value)
            else:
                self.db.audit("Human Review Created", campaign_id, "inbound_message", inbound_id, {"intent": intent})
                self._try_campaign_advance(campaign_id, CampaignState.HUMAN_REVIEW.value)
            self._complete_inbound(inbound_id, "human", intent)
            result: dict[str, Any] = {"status": "classified", **classification}
            if notification_status == "skipped":
                result["notification"] = {"status": "skipped", "reason": "no_channel"}
            elif notification_status and notification_status != "sent":
                result["notification"] = {"status": notification_status, "error": "notification delivery failed; retry via retry_notifications"}
            return result
        except Exception as exc:
            err = to_error(exc)
            with self.db.transaction(immediate=True):
                self.db.execute("UPDATE inbound_messages SET processing_status='failed',error_code=?,error_message=?,processed_at=? WHERE id=?", (err.code, str(err), utc_now(), inbound_id))
            self.db.audit("Inbound Processing Failed", campaign_id, "inbound_message", inbound_id, {"error_code": err.code, "error": str(err)})
            raise err from exc

    def _try_campaign_advance(self, campaign_id: str, target: str) -> bool:
        from .states import can_transition
        current = self.campaign(campaign_id)["status"]
        if not can_transition(current, target):
            self.db.audit("Campaign Transition Skipped", campaign_id, "campaign", campaign_id, {"from": current, "to": target})
            return False
        self._set_campaign_state(campaign_id, target)
        return True

    def _complete_inbound(self, inbound_id: str, message_type: str, intent: str | None) -> None:
        with self.db.transaction(immediate=True):
            self.db.execute("UPDATE inbound_messages SET message_type=?,processed_at=?,processing_status='completed',lease_until=NULL WHERE id=?", (message_type, utc_now(), inbound_id))

    def recover_startup(self, *, now: str | None = None, lease_seconds: int | None = None) -> dict[str, int]:
        """Stage 3.5-E: reconcile orphaned in-flight states without resending anything."""
        from .recovery import recover_startup
        return recover_startup(self.db, now=now, lease_seconds=lease_seconds)

    def resolve_send_unknown(self, campaign_id: str, *, attempt_id: str, verdict: str, operator: str, basis: str) -> dict[str, Any]:
        """Stage 3.5-I: record a human determination for an UNKNOWN send attempt."""
        from .recovery import resolve_send_unknown
        return resolve_send_unknown(self.db, attempt_id=attempt_id, verdict=verdict, operator=operator,
                                    basis=basis, campaign_id=campaign_id)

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
        rows = self.db.fetchall("SELECT om.company_id,om.contact_id FROM outbound_messages om WHERE om.campaign_id=? AND om.status='sent'", (campaign_id,))
        created = 0
        with self.db.transaction(immediate=True):
            for row in rows:
                exists = self.db.fetchone("SELECT id FROM followups WHERE campaign_id=? AND company_id=? AND status='pending'", (campaign_id, row["company_id"]))
                if exists:
                    continue
                due = (datetime.now(UTC) + timedelta(days=int(rules.get("delay_days", 5)))).isoformat()
                self.db.execute("INSERT INTO followups(id,campaign_id,company_id,contact_id,step,due_at,status,body,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (f"fu-{uuid.uuid4().hex[:12]}", campaign_id, row["company_id"], row["contact_id"], 1, due, "pending", "Follow-up draft pending a fresh No-Go check.", utc_now()))
                self.db.audit("Follow-up Created", campaign_id, "company", row["company_id"], {"due_at": due})
                created += 1
        if created:
            self._try_campaign_advance(campaign_id, ContactState.FOLLOW_UP_PENDING.value)
        return created

    def run_followups(self, campaign_id: str) -> dict[str, Any]:
        config = self._config(campaign_id)
        pending = self.db.fetchall("SELECT f.*,c.company_name,ct.business_email FROM followups f LEFT JOIN companies c ON c.id=f.company_id LEFT JOIN contacts ct ON ct.id=f.contact_id WHERE f.campaign_id=? AND f.status='pending'", (campaign_id,))
        skipped = sent = 0
        with self.db.transaction(immediate=True):
            for row in pending:
                blocked, reason = self.suppression.blocked(campaign_id, row["business_email"] or "", row["company_name"] or "", config.no_go_list_ids)
                if blocked:
                    self.db.execute("UPDATE followups SET status='suppressed' WHERE id=?", (row["id"],)); skipped += 1; continue
                self.db.execute("UPDATE followups SET status='held_for_approval' WHERE id=?", (row["id"],)); skipped += 1
        return {"sent": sent, "held_or_suppressed": skipped, "note": "Follow-ups require a new approval/send run."}

    # ----- analytics and views -----
    def preview(self, campaign_id: str) -> list[dict[str, Any]]:
        return [dict(x) for x in self.db.fetchall("SELECT company_id,recipient_email,subject,body,tracking_url,status FROM outbound_messages WHERE campaign_id=? ORDER BY created_at", (campaign_id,))]

    def status(self, campaign_id: str) -> dict[str, Any]:
        campaign = self.campaign(campaign_id)
        counts = {row["status"]: row["n"] for row in self.db.fetchall("SELECT status,COUNT(*) AS n FROM outbound_messages WHERE campaign_id=? GROUP BY status", (campaign_id,))}
        contacts = {row["current_state"]: row["n"] for row in self.db.fetchall("SELECT current_state,COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=? GROUP BY current_state", (campaign_id,))}
        try:
            sender_profile = self.sender_profile_readiness(campaign_id)
        except Exception as exc:  # Minimal legacy/synthetic DBs must stay read-only usable.
            sender_profile = {"available": False, "reason": str(exc), "no_recipient_inference": True}
        return {"campaign": campaign, "outbound": counts, "contacts": contacts,
                "send_status": self.send_status(campaign_id),
                "sender_profile": sender_profile}

    def analytics(self, campaign_id: str) -> dict[str, Any]:
        sent = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status='sent'", (campaign_id,))["n"]
        replies = self.db.fetchone("SELECT COUNT(*) n FROM inbound_messages WHERE campaign_id=?", (campaign_id,))["n"]
        human = self.db.fetchone("SELECT COUNT(*) n FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=? AND mt.effective_reply=1", (campaign_id,))["n"]
        interested = self.db.fetchone("SELECT COUNT(*) n FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id WHERE im.campaign_id=? AND rc.intent='INTERESTED'", (campaign_id,))["n"]
        clicks = self.db.fetchone("SELECT COUNT(*) n FROM tracking_clicks tc JOIN tracking_links tl ON tl.id=tc.tracking_link_id WHERE tl.campaign_id=?", (campaign_id,))["n"]
        def rate(n: int, d: int) -> float: return round(n / d, 4) if d else 0.0
        breakdown = self.db.fetchall("SELECT c.country,c.admin_level_1,c.customer_type,om.template_id,om.template_version,om.sender_account_id,COUNT(*) sent FROM outbound_messages om JOIN companies c ON c.id=om.company_id WHERE om.campaign_id=? AND om.status='sent' GROUP BY c.country,c.admin_level_1,c.customer_type,om.template_id,om.template_version,om.sender_account_id", (campaign_id,))
        auto = self.db.fetchone("SELECT COUNT(*) n FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=? AND mt.category IN ('auto_reply','out_of_office','system_message','unknown_system_message','automatic_reply_or_ooo')", (campaign_id,))["n"]
        bounces = self.db.fetchone("SELECT COUNT(*) n FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=? AND mt.category='bounce_or_delivery_failure'", (campaign_id,))["n"]
        review = self._count_intent(campaign_id, "HUMAN_REVIEW") + self._count_intent(campaign_id, "OTHER_HUMAN_REPLY")
        test_sent = self.db.fetchone("SELECT COUNT(*) n FROM audit_logs WHERE campaign_id=? AND event_type='Test Sent'", (campaign_id,))["n"]
        if not test_sent:
            test_sent = self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status IN ('test_sent','sent')", (campaign_id,))["n"]
        return {"campaign_id": campaign_id, "sent": sent, "sent_tests": test_sent, "delivered": None, "replies": replies, "human_replies": human, "auto_replies": auto, "bounces": bounces, "interested_replies": interested, "do_not_contact": self._count_intent(campaign_id, "DO_NOT_CONTACT"), "redirected_contacts": self._count_intent(campaign_id, "REDIRECT_CONTACT"), "human_review": review, "invalid_or_bounced": self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND current_state=?", (campaign_id, ContactState.BOUNCED.value))["n"], "website_clicks": clicks, "reply_rate": rate(replies, sent), "interested_rate": rate(interested, human), "click_rate": rate(clicks, sent), "breakdown": [dict(r) for r in breakdown]}

    def _count_intent(self, campaign_id: str, intent: str) -> int:
        return self.db.fetchone("SELECT COUNT(*) n FROM reply_classifications rc JOIN inbound_messages im ON im.id=rc.inbound_message_id WHERE im.campaign_id=? AND rc.intent=?", (campaign_id, intent))["n"]


def demo_config(sender_account_id: str, test_channel_id: str, template: tuple[str, int] | None = None) -> CampaignConfig:
    return CampaignConfig(name="Demo California Golf Outreach", customer_type="Golf Course", icp_description="Commercial golf courses with official websites", include_conditions=["private"], exclude_conditions=["mini golf", "golf shop"], country="US", admin_level_1=["California"], research_fields=["Company Name", "Official Website", "Private / Public", "Number of Holes"], custom_research_fields=["Recent Renovation"], research_notes="Prioritize real commercial facilities.", target_recipient_role="General Manager", product_or_service="course maintenance support", value_proposition="We help commercial facilities reduce maintenance friction.", cta="Would you be open to a short conversation?", website_url="https://example.com/landing", sender_account_id=sender_account_id, test_email="qa@example.com", test_notification_channel_id=test_channel_id, follow_up_rules={"enabled": True, "delay_days": 5, "max_steps": 1}, sending_limits={"per_run": 10, "per_day": 10}, template_id=template[0] if template else None, template_version=template[1] if template else None)
