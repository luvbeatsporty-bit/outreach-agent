"""Fail-closed Local Production Pilot orchestration.

No code in this module starts a send on its own: queue dispatch requires an
explicit caller confirmation, and each queue item is checked again immediately
before the provider is called.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from .config import production_min_interval_seconds, production_pilot_daily_limit, production_pilot_max_batch
from .db import Database, json_dumps, utc_now
from .email_connector import is_user_supported_email_provider
from .suppression import SuppressionService, normalize_email
from .tracking_gateway import TrackingGatewayClient, TrackingGatewayError
from .template_binding import resolve_active_campaign_template

HIGH_CONFIDENCE = {"VERIFIED_PUBLIC", "HIGH_CONFIDENCE_PUBLIC", "PUBLIC_BUSINESS_VERIFIED"}
PRIVATE_HOST_RE = re.compile(r"^(localhost|localhost\.)$", re.I)


class ProductionSafetyError(ValueError):
    pass


def _load(value: str | None) -> dict[str, Any]:
    try: return json.loads(value or "{}")
    except json.JSONDecodeError: return {}


def public_https_url(value: str) -> bool:
    """Accept only HTTPS URLs whose literal host is not loopback/private/reserved.

    Host names are intentionally not resolved here: resolution is network-dependent
    and a local application must fail closed on literal private endpoints without
    turning a transient DNS failure into a potentially unsafe bypass.
    """
    try:
        parts = urlsplit(value)
        hostname = (parts.hostname or "").rstrip(".").lower()
        if parts.scheme != "https" or not hostname or PRIVATE_HOST_RE.match(hostname):
            return False
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            return True
        return not any((address.is_private, address.is_loopback, address.is_link_local,
                        address.is_multicast, address.is_reserved, address.is_unspecified))
    except ValueError:
        return False


class ProductionPilot:
    @staticmethod
    def _is_qualified(value: Any) -> bool:
        """Accept the persisted canonical status without weakening the gate.

        Older fixtures used ``QUALIFIED`` while the workflow persists the
        canonical lowercase ``qualified``. Both identify the sole positive
        outcome; every other status remains fail-closed.
        """
        return str(value or "").strip().upper() == "QUALIFIED"

    def __init__(self, db: Database, email: Any, tracking_gateway: TrackingGatewayClient | Any):
        self.db, self.email, self.gateway = db, email, tracking_gateway
        self.suppression = SuppressionService(db)

    def enabled(self) -> bool:
        row = self.db.fetchone("SELECT value_json FROM app_settings WHERE key='production_pilot_enabled'")
        return bool(row and _load(row["value_json"]).get("enabled") is True)

    def set_enabled(self, enabled: bool, *, acknowledged: bool = False) -> bool:
        if enabled and not acknowledged:
            raise ProductionSafetyError("PRODUCTION_PILOT_CONFIRMATION_REQUIRED")
        self.db.execute("INSERT INTO app_settings(key,value_json,updated_at) VALUES('production_pilot_enabled',?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at", (json_dumps({"enabled": bool(enabled)}), utc_now()))
        self.db.audit("Production Pilot Enabled" if enabled else "Production Pilot Disabled", details={"enabled": bool(enabled)})
        return bool(enabled)

    def _campaign(self, campaign_id: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not row: raise KeyError(campaign_id)
        if row["deleted_at"]:
            raise ProductionSafetyError("CAMPAIGN_ARCHIVED: restore the Campaign and complete a fresh Production review before sending.")
        result = dict(row); result["config"] = _load(result.get("config_json")); return result

    def _sender_ready(self, sender_id: str) -> tuple[bool, str]:
        row = self.db.fetchone("SELECT * FROM email_accounts WHERE id=?", (sender_id,))
        if not row: return False, "SENDER_MISSING"
        if not bool(row["active"]): return False, "SENDER_INACTIVE"
        account = dict(row); status, caps = _load(account.get("connection_status_json")), _load(account.get("capabilities_json"))
        if account["provider"] == "fake": return True, "FAKE_PROVIDER_FOR_TESTS"
        if not is_user_supported_email_provider(account.get("provider")):
            return False, "SENDER_PROVIDER_UNSUPPORTED"
        if not caps.get("send", True): return False, "SENDER_CANNOT_SEND"
        if not status.get("send", {}).get("ok"): return False, "SENDER_CONNECTION_NOT_READY"
        return True, "OK"

    @staticmethod
    def _contact_confidence(contact: dict[str, Any]) -> str:
        explicit = str(contact.get("email_confidence") or "").upper()
        if explicit: return explicit
        meta = _load(contact.get("custom_fields_json"))
        return str(meta.get("email_confidence") or meta.get("verification_status") or "UNKNOWN").upper()

    def mark_contact_email_verified(self, contact_id: str, *, source: str = "public business website") -> None:
        row = self.db.fetchone("SELECT id FROM contacts WHERE id=?", (contact_id,))
        if not row: raise KeyError(contact_id)
        self.db.execute("UPDATE contacts SET email_confidence='VERIFIED_PUBLIC',email_source=?,email_status='VALID' WHERE id=?", (source, contact_id))

    def _gateway_ok(self) -> bool:
        try:
            return bool(self.gateway and self.gateway.configured and self.gateway.health())
        except (TrackingGatewayError, OSError, AttributeError):
            return False

    def _gateway_persistence_ready(self) -> bool:
        """Require an explicit persistence capability from real gateways.

        A public redirect service with an ephemeral database must not be treated
        as production-ready. Hermetic test doubles can expose `persistence_ready`
        directly; the shipped client reads the gateway health capability.
        """
        try:
            if not self.gateway or not self.gateway.configured:
                return False
            if hasattr(self.gateway, "persistence_ready"):
                return bool(self.gateway.persistence_ready()) if callable(self.gateway.persistence_ready) else bool(self.gateway.persistence_ready)
            if hasattr(self.gateway, "health_details"):
                return bool(self.gateway.health_details().get("persistence_ready"))
            return False
        except (TrackingGatewayError, OSError, AttributeError):
            return False

    def readiness(self, campaign_id: str) -> dict[str, Any]:
        """Return the fail-closed send gates that apply without click tracking.

        Tracking remains readable for historical attribution only.  It is not a
        prerequisite for preparing or sending a new Production campaign.
        """
        campaign = self._campaign(campaign_id); cfg = campaign["config"]
        sender_id = str(cfg.get("sender_account_id") or "")
        sender_ok, sender_reason = self._sender_ready(sender_id)
        rows = self.db.fetchall("SELECT cc.company_id,cc.qualification_status,cc.geography_status,ct.id AS contact_id,ct.business_email,ct.email_confidence,ct.custom_fields_json,ct.status AS contact_status,c.company_name FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? AND cc.removed_at IS NULL", (campaign_id,))
        eligible = 0; reasons: list[str] = []
        for row in rows:
            data = dict(row)
            confidence = self._contact_confidence(data)
            blocked, _ = self.suppression.blocked(campaign_id, data.get("business_email") or "", data.get("company_name") or "", list(cfg.get("no_go_list_ids") or []))
            if self._is_qualified(data["qualification_status"]) and data["geography_status"] == "IN_SCOPE" and data.get("business_email") and confidence in HIGH_CONFIDENCE and str(data.get("contact_status") or "active").upper() not in {"BOUNCED", "INVALID", "DO_NOT_CONTACT"} and not blocked:
                eligible += 1
        drafts = self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=? AND status='DRAFT_INCOMPLETE'", (campaign_id,))
        active_template = resolve_active_campaign_template(self.db, campaign_id)
        checks = {
            "production_pilot_enabled": self.enabled(), "real_sender_connected": sender_ok,
            "qualified_contacts": eligible > 0, "templates_complete": bool(active_template),
            "drafts_complete": int(drafts["n"]) == 0,
            "campaign_not_paused": not bool(campaign.get("production_paused_at")),
        }
        reasons.extend([] if checks["production_pilot_enabled"] else ["PRODUCTION_PILOT_DISABLED"])
        reasons.extend([] if sender_ok else [sender_reason])
        reasons.extend([] if eligible else ["NO_ELIGIBLE_QUALIFIED_CONTACTS"])
        if not active_template: reasons.append("TEMPLATE_REQUIRED")
        if not checks["drafts_complete"]: reasons.append("DRAFT_INCOMPLETE")
        if not checks["campaign_not_paused"]: reasons.append("CAMPAIGN_PAUSED")
        return {"campaign_id": campaign_id, "ready": not reasons, "checks": checks, "eligible_contacts": eligible, "reasons": reasons}

    def _eligible_draft_rows(self, campaign_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("""SELECT om.*,cc.qualification_status,cc.geography_status AS cc_geography,c.company_name,ct.business_email,ct.status AS contact_status,ct.email_confidence,ct.custom_fields_json
            FROM outbound_messages om JOIN campaign_contacts cc ON cc.campaign_id=om.campaign_id AND cc.company_id=om.company_id
            JOIN companies c ON c.id=om.company_id LEFT JOIN contacts ct ON ct.id=om.contact_id
            WHERE om.campaign_id=? AND om.status='draft' AND cc.removed_at IS NULL""", (campaign_id,))]

    def build_queue(self, campaign_id: str, *, selected_draft_ids: list[str] | None = None) -> list[dict[str, Any]]:
        campaign = self._campaign(campaign_id)
        if campaign.get("production_approved_at"):
            raise ProductionSafetyError("RECIPIENT_CHANGE_REQUIRES_REAPPROVAL")
        cfg = campaign["config"]; readiness = self.readiness(campaign_id)
        if not readiness["checks"]["templates_complete"]:
            raise ProductionSafetyError("TEMPLATE_REQUIRED")
        if not readiness["checks"]["drafts_complete"]:
            raise ProductionSafetyError("DRAFT_INCOMPLETE")
        selected = set(selected_draft_ids or [])
        queue: list[dict[str, Any]] = []
        for draft in self._eligible_draft_rows(campaign_id):
            if selected and draft["id"] not in selected: continue
            confidence = self._contact_confidence(draft)
            blocked, block_reason = self.suppression.blocked(campaign_id, draft.get("business_email") or "", draft.get("company_name") or "", list(cfg.get("no_go_list_ids") or []))
            status, reason = "PENDING", ""
            if not self._is_qualified(draft["qualification_status"]): status, reason = "BLOCKED", "QUALIFICATION_REQUIRED"
            elif draft["cc_geography"] != "IN_SCOPE": status, reason = "BLOCKED", "GEOGRAPHY_REQUIRED"
            elif not draft.get("business_email"): status, reason = "BLOCKED", "EMAIL_REQUIRED"
            elif confidence not in HIGH_CONFIDENCE: status, reason = "BLOCKED", "EMAIL_CONFIDENCE_REQUIRED"
            elif str(draft.get("contact_status") or "active").upper() in {"BOUNCED", "INVALID", "DO_NOT_CONTACT"}: status, reason = "BLOCKED", "CONTACT_STATUS_BLOCKED"
            elif blocked: status, reason = "BLOCKED", "SUPPRESSED:" + str(block_reason)
            # New queues snapshot the direct destination links already rendered
            # into the Draft. Historical tracking references stay untouched.
            body, tracking_ref, tracking_url = str(draft["body"]), "", ""
            idem = hashlib.sha256(f"{campaign_id}|{draft['id']}|{draft.get('template_version')}|{draft.get('contact_id')}".encode()).hexdigest()
            existing = self.db.fetchone("SELECT * FROM production_queue WHERE idempotency_key=?", (idem,))
            if existing: queue.append(dict(existing)); continue
            queue_id = f"pq-{uuid.uuid4().hex[:16]}"; when = utc_now()
            self.db.execute("INSERT INTO production_queue(id,campaign_id,company_id,contact_id,draft_id,draft_version,sender_account_id,recipient_email_snapshot,subject_snapshot,body_snapshot,tracking_reference,tracking_url_snapshot,idempotency_key,status,last_error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (queue_id,campaign_id,draft["company_id"],draft.get("contact_id"),draft["id"],draft.get("template_version"),cfg.get("sender_account_id") or "",draft.get("business_email") or draft["recipient_email"],draft["subject"],body,tracking_ref,tracking_url,idem,status,reason,when,when))
            self.db.audit("Production Queue Item Prepared",campaign_id,"production_queue",queue_id,{"recipient":draft.get("business_email") or draft["recipient_email"],"status":status,"reason":reason,"tracking":False})
            queue.append(dict(self.db.fetchone("SELECT * FROM production_queue WHERE id=?", (queue_id,))))
        return queue

    def recipients(self, campaign_id: str) -> list[dict[str, Any]]:
        """Return the durable review queue with safe, human-readable context."""
        rows = self.db.fetchall("""
            SELECT q.*, c.company_name, c.country, c.admin_level_1, c.admin_level_2, c.city,
                   ct.name AS contact_name, ct.business_email, ct.email_confidence, ct.status AS contact_status
            FROM production_queue q
            JOIN companies c ON c.id=q.company_id
            LEFT JOIN contacts ct ON ct.id=q.contact_id
            WHERE q.campaign_id=?
            ORDER BY q.created_at, q.id
        """, (campaign_id,))
        return [dict(row) for row in rows]

    def progress(self, campaign_id: str) -> dict[str, int]:
        """Summarise persisted queue state without treating failures as sent."""
        rows = self.db.fetchall(
            "SELECT status, COUNT(*) AS n FROM production_queue WHERE campaign_id=? GROUP BY status",
            (campaign_id,),
        )
        counts = {str(row["status"]): int(row["n"]) for row in rows}
        sent = counts.get("SENT", 0)
        failed = counts.get("FAILED", 0)
        skipped = sum(counts.get(status, 0) for status in ("BLOCKED", "SKIPPED"))
        pending = sum(counts.get(status, 0) for status in ("PENDING", "READY", "SENDING", "WAITING_FOR_CONNECTION", "PAUSED"))
        total = sum(counts.values())
        return {
            "total": total,
            "sent": sent,
            "pending": pending,
            "failed": failed,
            "skipped": skipped,
            "remaining": total - sent,
        }

    def select_recipient(self, queue_id: str, selected: bool) -> None:
        """Change a queue selection only before the campaign approval snapshot."""
        row = self.db.fetchone("SELECT campaign_id,status FROM production_queue WHERE id=?", (queue_id,))
        if not row:
            raise KeyError(queue_id)
        campaign = self._campaign(str(row["campaign_id"]))
        if campaign.get("production_approved_at"):
            raise ProductionSafetyError("RECIPIENT_CHANGE_REQUIRES_REAPPROVAL")
        if row["status"] not in {"PENDING", "BLOCKED"}:
            raise ProductionSafetyError("RECIPIENT_NOT_REVIEWABLE")
        self.db.execute(
            "UPDATE production_queue SET selected=?,updated_at=? WHERE id=?",
            (1 if selected else 0, utc_now(), queue_id),
        )
        self.db.audit(
            "Production Recipient Selected" if selected else "Production Recipient Deselected",
            str(row["campaign_id"]), "production_queue", queue_id, {"selected": bool(selected)},
        )

    def approve(self, campaign_id: str, *, acknowledged: bool = False) -> dict[str, Any]:
        if not acknowledged: raise ProductionSafetyError("PRODUCTION_APPROVAL_CONFIRMATION_REQUIRED")
        readiness = self.readiness(campaign_id)
        if not readiness["ready"]: raise ProductionSafetyError("PRODUCTION_NOT_READY:" + ",".join(readiness["reasons"]))
        queues = self.db.fetchall("SELECT * FROM production_queue WHERE campaign_id=? AND selected=1 AND status='PENDING'", (campaign_id,))
        if not queues: raise ProductionSafetyError("NO_APPROVED_RECIPIENTS")
        if len(queues) > production_pilot_max_batch(): raise ProductionSafetyError("PRODUCTION_MAX_BATCH_EXCEEDED")
        snapshot = [{"id": q["id"], "recipient": q["recipient_email_snapshot"], "draft_id": q["draft_id"], "idempotency_key": q["idempotency_key"]} for q in queues]
        self.db.execute("UPDATE campaigns SET production_approved_at=?,production_approval_snapshot_json=?,updated_at=? WHERE id=?", (utc_now(), json_dumps(snapshot), utc_now(), campaign_id))
        self.db.execute("UPDATE production_queue SET status='READY',updated_at=? WHERE campaign_id=? AND selected=1 AND status='PENDING'", (utc_now(), campaign_id))
        self.db.audit("Campaign Production Approved", campaign_id, "campaign", campaign_id, {"recipients": len(snapshot)})
        return {"approved": True, "recipients": len(snapshot), "status": "READY"}

    def pause(self, campaign_id: str, paused: bool = True) -> None:
        campaign = self._campaign(campaign_id)
        now = utc_now()
        self.db.execute("UPDATE campaigns SET production_paused_at=?,updated_at=? WHERE id=?", (now if paused else None, now, campaign_id))
        if paused:
            self.db.execute("UPDATE production_queue SET status='PAUSED',updated_at=? WHERE campaign_id=? AND status IN ('PENDING','READY','WAITING_FOR_CONNECTION')", (now, campaign_id))
        elif campaign.get("production_approved_at"):
            # Restore only items paused by this user action. Failed/blocked/sent
            # records retain their terminal state and can never be revived by UI.
            self.db.execute("UPDATE production_queue SET status='READY',last_error=NULL,updated_at=? WHERE campaign_id=? AND status='PAUSED' AND selected=1", (now, campaign_id))
        self.db.audit("Production Campaign Paused" if paused else "Production Campaign Resumed", campaign_id, "campaign", campaign_id, {})

    def _gate(self, queue: dict[str, Any]) -> list[str]:
        campaign = self._campaign(queue["campaign_id"]); cfg = campaign["config"]; errors: list[str] = []
        if not self.enabled(): errors.append("PRODUCTION_PILOT_DISABLED")
        if not campaign.get("production_approved_at"): errors.append("CAMPAIGN_NOT_APPROVED")
        if campaign.get("production_paused_at"): errors.append("CAMPAIGN_PAUSED")
        if queue["status"] not in {"READY", "WAITING_FOR_CONNECTION"}: errors.append("QUEUE_NOT_READY")
        sender_ok, sender_reason = self._sender_ready(queue["sender_account_id"])
        if not sender_ok: errors.append(sender_reason)
        row = self.db.fetchone("""SELECT cc.qualification_status,cc.geography_status AS cc_geo,c.company_name,ct.* FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? AND cc.company_id=? AND cc.removed_at IS NULL""", (queue["campaign_id"], queue["company_id"]))
        data = dict(row) if row else {}
        if not self._is_qualified(data.get("qualification_status")): errors.append("QUALIFICATION_REQUIRED")
        if data.get("cc_geo") != "IN_SCOPE": errors.append("GEOGRAPHY_REQUIRED")
        if normalize_email(data.get("business_email") or "") != normalize_email(queue["recipient_email_snapshot"]): errors.append("RECIPIENT_CHANGED_REAPPROVAL_REQUIRED")
        if self._contact_confidence(data) not in HIGH_CONFIDENCE: errors.append("EMAIL_CONFIDENCE_REQUIRED")
        if str(data.get("status") or "active").upper() in {"BOUNCED", "INVALID", "DO_NOT_CONTACT"}: errors.append("CONTACT_STATUS_BLOCKED")
        blocked, reason = self.suppression.blocked(queue["campaign_id"], queue["recipient_email_snapshot"], data.get("company_name") or "", list(cfg.get("no_go_list_ids") or []))
        if blocked: errors.append("SUPPRESSED:" + str(reason))
        # Direct destination links are rendered into new Draft snapshots.  No
        # public redirect gateway or click service participates in send safety.
        if "{{" in queue["body_snapshot"]: errors.append("UNRESOLVED_TEMPLATE_VARIABLES")
        today = datetime.now(UTC).date().isoformat(); used = self.db.fetchone("SELECT COUNT(*) AS n FROM production_send_audits WHERE sender_account_id=? AND status='SENT' AND substr(sent_at,1,10)=?", (queue["sender_account_id"], today))
        if int(used["n"]) >= production_pilot_daily_limit(): errors.append("PRODUCTION_DAILY_LIMIT_REACHED")
        last = self.db.fetchone("SELECT sent_at FROM production_send_audits WHERE sender_account_id=? AND status='SENT' ORDER BY sent_at DESC LIMIT 1", (queue["sender_account_id"],))
        if last:
            try:
                elapsed = (datetime.now(UTC) - datetime.fromisoformat(last["sent_at"])).total_seconds()
                if elapsed < production_min_interval_seconds(): errors.append("PRODUCTION_MIN_INTERVAL_NOT_MET")
            except ValueError: errors.append("SEND_HISTORY_INVALID")
        return errors

    def send(self, campaign_id: str, *, confirmation: str, queue_ids: list[str] | None = None) -> dict[str, Any]:
        if confirmation != "SEND PRODUCTION": raise ProductionSafetyError("EXPLICIT_PRODUCTION_SEND_CONFIRMATION_REQUIRED")
        selected = queue_ids or [str(r["id"]) for r in self.db.fetchall("SELECT id FROM production_queue WHERE campaign_id=? AND status='READY' AND selected=1", (campaign_id,))]
        if not selected: raise ProductionSafetyError("NO_READY_PRODUCTION_QUEUE_ITEMS")
        if len(selected) > production_pilot_max_batch(): raise ProductionSafetyError("PRODUCTION_MAX_BATCH_EXCEEDED")
        results = []
        for queue_id in selected:
            row = self.db.fetchone("SELECT * FROM production_queue WHERE id=? AND campaign_id=?", (queue_id, campaign_id))
            if not row: raise KeyError(queue_id)
            queue = dict(row); errors = self._gate(queue); now = utc_now()
            audit_base = (f"psa-{uuid.uuid4().hex[:16]}", queue_id, campaign_id, queue["company_id"], queue.get("contact_id"), queue["sender_account_id"], queue["recipient_email_snapshot"], queue.get("draft_version"), queue["tracking_reference"])
            if errors:
                status = ("PAUSED" if "CAMPAIGN_PAUSED" in errors else
                          "WAITING_FOR_CONNECTION" if "SENDER_CONNECTION_NOT_READY" in errors
                          else "BLOCKED")
                self.db.execute("UPDATE production_queue SET status=?,last_error=?,updated_at=? WHERE id=?", (status, ",".join(errors), now, queue_id))
                self.db.execute("INSERT INTO production_send_audits(id,queue_id,campaign_id,company_id,contact_id,sender_account_id,recipient,draft_version,tracking_reference,safety_gate_result_json,status,error_code,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (*audit_base,json_dumps({"passed": False,"errors":errors}),status,",".join(errors),now))
                results.append({"queue_id": queue_id,"status":status,"errors":errors}); continue
            try:
                self.db.execute("UPDATE production_queue SET status='SENDING',attempt_count=attempt_count+1,updated_at=? WHERE id=?", (now, queue_id))
                result = self.email.send_email(sender=str(self.db.fetchone("SELECT email_address FROM email_accounts WHERE id=?", (queue["sender_account_id"],))["email_address"]),recipient=queue["recipient_email_snapshot"],subject=queue["subject_snapshot"],body=queue["body_snapshot"],live=True,metadata={"mode":"PRODUCTION","production_safety_gate":"passed","approved":True,"campaign_id":campaign_id,"queue_id":queue_id,"idempotency_key":queue["idempotency_key"],"tracking_reference":queue["tracking_reference"],"sender_account_id":queue["sender_account_id"]})
                provider_id = str(result.get("provider_message_id") or "").strip()
                if not provider_id or str(result.get("status") or "").lower() not in {"sent", "accepted", "queued", "demo_sent"}:
                    raise RuntimeError("PROVIDER_ACCEPTANCE_NOT_CONFIRMED")
                self.db.execute("UPDATE production_queue SET status='SENT',provider_message_id=?,sent_at=?,updated_at=? WHERE id=?", (provider_id,now,now,queue_id))
                self.db.execute("UPDATE outbound_messages SET status='sent',provider_message_id=?,sent_at=?,delivery_mode='PRODUCTION',approved_draft_snapshot_json=?,idempotency_key=?,production_queue_id=? WHERE id=?", (provider_id,now,json_dumps({"subject":queue["subject_snapshot"],"body":queue["body_snapshot"]}),queue["idempotency_key"],queue_id,queue["draft_id"]))
                self.db.execute("INSERT INTO production_send_audits(id,queue_id,campaign_id,company_id,contact_id,sender_account_id,recipient,draft_version,tracking_reference,safety_gate_result_json,status,provider_message_id,created_at,sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (*audit_base,json_dumps({"passed":True}),"SENT",provider_id,now,now))
                self.db.audit("Production Email Sent",campaign_id,"production_queue",queue_id,{"tracking_reference":queue["tracking_reference"],"recipient":queue["recipient_email_snapshot"]})
                results.append({"queue_id":queue_id,"status":"SENT","provider_message_id":provider_id})
            except (OSError, RuntimeError, ValueError):
                code = "SEND_FAILED"
                self.db.execute("UPDATE production_queue SET status=?,last_error=?,updated_at=? WHERE id=?", ("FAILED", code,now,queue_id))
                self.db.execute("INSERT INTO production_send_audits(id,queue_id,campaign_id,company_id,contact_id,sender_account_id,recipient,draft_version,tracking_reference,safety_gate_result_json,status,error_code,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (*audit_base,json_dumps({"passed":False,"errors":[code]}),"FAILED",code,now))
                results.append({"queue_id":queue_id,"status":"FAILED","error":code})
        return {"campaign_id":campaign_id,"results":results}

    def _installation_id(self) -> str:
        row = self.db.fetchone("SELECT value_json FROM app_settings WHERE key='tracking_installation_id'")
        if row: return str(_load(row["value_json"]).get("id"))
        value = "install-" + uuid.uuid4().hex
        self.db.execute("INSERT INTO app_settings(key,value_json,updated_at) VALUES('tracking_installation_id',?,?)", (json_dumps({"id":value}),utc_now()))
        return value

    def sync_clicks(self) -> dict[str, Any]:
        if not self._gateway_ok(): return {"ok":False,"error":"TRACKING_GATEWAY_UNHEALTHY"}
        state=self.db.fetchone("SELECT cursor FROM tracking_sync_state WHERE id=1"); cursor=state["cursor"] if state else ""
        data=self.gateway.events(cursor); count=0
        for event in data.get("events",[]):
            ref=str(event.get("local_tracking_reference") or "")
            if not ref: continue
            when=str(event.get("clicked_at") or utc_now())
            event_id = f"gateway-click-{event.get('id') or hashlib.sha256((ref + when).encode()).hexdigest()[:24]}"
            existing=self.db.fetchone("SELECT event_id FROM tracking_click_events WHERE event_id=?", (event_id,))
            if existing: continue
            self.db.execute("UPDATE tracking_links SET click_count=click_count+1,first_clicked_at=COALESCE(first_clicked_at,?),last_clicked_at=? WHERE id=?",(when,when,ref))
            self.db.execute("""INSERT OR IGNORE INTO tracking_click_events(event_id,tracking_token_id,campaign_id,company_id,contact_id,clicked_at,campaign_snapshot_json,geography_snapshot_json,customer_type,template_id,template_version,sender_account_id,website_resource_id,event_type,user_agent)
                SELECT ?,id,campaign_id,company_id,contact_id,?,'{}','{}',customer_type,template_id,template_version,sender_account_id,website_resource_id,'CLICK','tracking-gateway' FROM tracking_links WHERE id=?""",(event_id,when,ref))
            count+=1
        self.db.execute("INSERT INTO tracking_sync_state(id,cursor,updated_at) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at", (str(data.get("next_cursor") or cursor),utc_now()))
        return {"ok":True,"synced":count,"cursor":str(data.get("next_cursor") or cursor)}
