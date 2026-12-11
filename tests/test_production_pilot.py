from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app.db import Database, utc_now
from app.models import CampaignConfig, InboundMessage
from app.production import ProductionSafetyError, public_https_url
from app.providers import FakeEmailProvider
from app.reply_monitor import BackgroundReplyMonitor
from app.suppression import SuppressionService
from app.tracking import TrackingService
from app.tracking_gateway import TrackingGatewayError
from app.workflow import CampaignEngine


class FakeGateway:
    """Hermetic public-gateway substitute. It never makes a network call."""

    configured = True
    base_url = "https://tracking.example.test"

    def __init__(self, *, healthy: bool = True, persistent: bool = True, register_error: Exception | None = None):
        self.healthy = healthy
        self.persistent = persistent
        self.register_error = register_error
        self.registered: list[dict[str, str]] = []
        self.event_payload: dict[str, object] = {"events": [], "next_cursor": ""}

    def health(self) -> bool:
        return self.healthy

    def persistence_ready(self) -> bool:
        return self.persistent

    def register(self, **kwargs):
        if self.register_error:
            raise self.register_error
        self.registered.append(kwargs)
        return {"ok": True, "status": "registered"}

    def events(self, _cursor: str | None):
        return self.event_payload


class FixtureInbox:
    def __init__(self, messages: list[InboundMessage]):
        self.messages = messages
        self.calls: list[dict[str, object]] = []

    def fetch_production_replies(self, **kwargs):
        self.calls.append(kwargs)
        seen = set(kwargs["seen_uids"])
        return [message for message in self.messages if (message.headers or {}).get("X-Provider-UID") not in seen]


class ProductionPilotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "production.sqlite3")
        self.provider = FakeEmailProvider()
        self.engine = CampaignEngine(self.db, email=self.provider)
        self.gateway = FakeGateway()
        self.engine.production.gateway = self.gateway
        self.sender_id = self.engine.add_email_account("Pilot Sender", "fake", "pilot@example.test")
        self.template_id, self.template_version = self.engine.add_template(
            "Pilot Template", "A short introduction to {{company_name}}", "Hello {{first_name}}, visit {{tracked_website_url}}"
        )
        self.campaign_id, self.company_id, self.contact_id, self.draft_id = self._fixture_campaign()

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _fixture_campaign(self, *, email_confidence: str = "VERIFIED_PUBLIC", contact_status: str = "active") -> tuple[str, str, str, str]:
        campaign_id = self.engine.create_campaign(CampaignConfig(
            name="London Golf Course Pilot", customer_type="Golf Course", icp_description="Official London golf courses",
            country="United Kingdom", admin_level_1=["England"], cities=["London"], sender_account_id=self.sender_id,
            website_url="https://seller.example.test", tracking_enabled=True,
            template_id=self.template_id, template_version=self.template_version,
            follow_up_rules={"enabled": True, "delay_days": 1, "max_steps": 1},
        ))
        company_id, contact_id, draft_id = "co-london", "ct-london", "draft-london"
        now = utc_now()
        self.db.execute("INSERT INTO companies(id,company_name,website,country,admin_level_1,admin_level_2,city,customer_type,description,custom_fields_json,source_urls_json,geography_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (company_id, "London Golf Club", "https://london-golf.example.test", "United Kingdom", "England", "Greater London", "London", "Golf Course", "", "{}", "[]", "IN_SCOPE", now))
        self.db.execute("INSERT INTO contacts(id,company_id,name,role,business_email,custom_fields_json,status,email_confidence,email_source,email_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (contact_id, company_id, "Jordan Smith", "Manager", "jordan@london-golf.example.test", "{}", contact_status, email_confidence, "public company website", "VALID", now))
        self.db.execute("INSERT INTO campaign_contacts(campaign_id,company_id,contact_id,qualification_status,exclusion_reason,qualification_reason,qualification_confidence,current_state,first_seen_at,geography_status,geography_reason,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (campaign_id, company_id, contact_id, "QUALIFIED", "", "Fixture matches ICP", 1.0, "QUALIFIED", now, "IN_SCOPE", "Fixture in scope", now))
        link = TrackingService(self.db, "https://old-tracking.example.test").create_link(campaign_id, "https://seller.example.test", company_id=company_id, contact_id=contact_id, country="United Kingdom", admin_level_1="England", admin_level_2="Greater London", city="London", customer_type="Golf Course", template_id=self.template_id, template_version=self.template_version, sender_account_id=self.sender_id, campaign_name="London Golf Course Pilot", campaign_slug="london-golf-course", company_name="London Golf Club", test_or_production="PRODUCTION")
        self.db.execute("INSERT INTO outbound_messages(id,campaign_id,company_id,contact_id,sender_account_id,recipient_email,subject,body,template_id,template_version,message_kind,status,tracking_url,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (draft_id, campaign_id, company_id, contact_id, self.sender_id, "jordan@london-golf.example.test", "A short introduction", "Hello Jordan, visit " + link["tracking_url"], self.template_id, self.template_version, "OUTREACH", "draft", link["tracking_url"], now))
        return campaign_id, company_id, contact_id, draft_id

    def _queue_approve(self) -> str:
        queue = self.engine.build_production_queue(self.campaign_id)
        self.assertEqual(len(queue), 1)
        self.engine.set_production_pilot(True, acknowledged=True)
        result = self.engine.approve_production(self.campaign_id, acknowledged=True)
        self.assertTrue(result["approved"])
        return str(queue[0]["id"])

    def test_enable_confirmation_and_disabled_campaign_gate(self) -> None:
        with self.assertRaisesRegex(ProductionSafetyError, "CONFIRMATION"):
            self.engine.set_production_pilot(True)
        self.engine.build_production_queue(self.campaign_id)
        with self.assertRaisesRegex(ProductionSafetyError, "PRODUCTION_PILOT_DISABLED"):
            self.engine.approve_production(self.campaign_id, acknowledged=True)
        self.assertFalse(self.engine.production_pilot_enabled())

    def test_recipient_review_select_then_approval_freezes_selection(self) -> None:
        queue_id = self._queue_approve()
        recipients = self.engine.production_recipients(self.campaign_id)
        row = recipients[0]
        self.assertEqual(row["company_name"], "London Golf Club")
        self.assertEqual(row["contact_name"], "Jordan Smith")
        self.assertEqual(row["country"], "United Kingdom")
        self.assertEqual(row["email_confidence"], "VERIFIED_PUBLIC")
        with self.assertRaisesRegex(ProductionSafetyError, "RECIPIENT_CHANGE_REQUIRES_REAPPROVAL"):
            self.engine.select_production_recipient(queue_id, False)

    def test_per_message_gate_sends_direct_snapshot_without_tracking_registration(self) -> None:
        queue_id = self._queue_approve()
        result = self.engine.send_production(self.campaign_id, confirmation="SEND PRODUCTION", queue_ids=[queue_id])
        self.assertEqual(result["results"][0]["status"], "SENT")
        self.assertEqual(self.gateway.registered, [])
        self.assertEqual(len(self.provider.sent), 1)
        self.assertEqual(self.provider.sent[0]["metadata"]["mode"], "PRODUCTION")
        self.assertEqual(self.provider.sent[0]["metadata"]["sender_account_id"], self.sender_id)
        # This fixture deliberately uses a historical tracked draft snapshot.
        # Production must send the durable snapshot unchanged while creating no
        # new tracking registration or queue metadata.
        self.assertEqual(
            self.provider.sent[0]["body"],
            self.db.fetchone("SELECT body FROM outbound_messages WHERE id=?", (self.draft_id,))["body"],
        )
        queue = self.db.fetchone("SELECT status,provider_message_id,tracking_reference,tracking_url_snapshot FROM production_queue WHERE id=?", (queue_id,))
        audit = self.db.fetchone("SELECT mode,status,recipient FROM production_send_audits WHERE queue_id=? ORDER BY created_at DESC", (queue_id,))
        self.assertEqual(queue["status"], "SENT")
        self.assertEqual(queue["tracking_reference"], "")
        self.assertEqual(queue["tracking_url_snapshot"], "")
        self.assertEqual(audit["mode"], "PRODUCTION")
        self.assertEqual(audit["status"], "SENT")

    def test_provider_acceptance_and_durable_progress_are_required_before_success(self) -> None:
        queue_id = self._queue_approve()

        def ambiguous_provider_response(**_kwargs):
            # Simulates a connector returning from a call without a durable
            # acceptance state. It must never advance a recipient to SENT.
            return {"ok": True, "provider_message_id": "provider-ambiguous"}

        self.provider.send_email = ambiguous_provider_response
        result = self.engine.send_production(self.campaign_id, confirmation="SEND PRODUCTION", queue_ids=[queue_id])
        self.assertEqual(result["results"], [{"queue_id": queue_id, "status": "FAILED", "error": "SEND_FAILED"}])
        queue = self.db.fetchone("SELECT status,provider_message_id FROM production_queue WHERE id=?", (queue_id,))
        outbound = self.db.fetchone("SELECT status,provider_message_id FROM outbound_messages WHERE id=?", (self.draft_id,))
        self.assertEqual(dict(queue), {"status": "FAILED", "provider_message_id": None})
        self.assertEqual(dict(outbound), {"status": "draft", "provider_message_id": None})
        self.assertEqual(
            self.engine.production_progress(self.campaign_id),
            {"total": 1, "sent": 0, "pending": 0, "failed": 1, "skipped": 0, "remaining": 1},
        )

    def test_tracking_gateway_failure_does_not_block_production_send(self) -> None:
        self.gateway.register_error = TrackingGatewayError("offline")
        queue_id = self._queue_approve()
        result = self.engine.send_production(self.campaign_id, confirmation="SEND PRODUCTION", queue_ids=[queue_id])
        self.assertEqual(result["results"][0]["status"], "SENT")
        self.assertEqual(len(self.provider.sent), 1)
        self.assertEqual(self.gateway.registered, [])

    def test_fresh_suppression_and_contact_status_checks_block_after_approval(self) -> None:
        queue_id = self._queue_approve()
        SuppressionService(self.db).add("global", "EMAIL", "jordan@london-golf.example.test", "DNC", "fixture")
        result = self.engine.send_production(self.campaign_id, confirmation="SEND PRODUCTION", queue_ids=[queue_id])
        self.assertEqual(result["results"][0]["status"], "BLOCKED")
        self.assertIn("SUPPRESSED", result["results"][0]["errors"][0])
        self.assertEqual(len(self.provider.sent), 0)

    def test_email_confidence_geography_and_qualification_are_fail_closed(self) -> None:
        self.db.execute("UPDATE contacts SET email_confidence='LOW_CONFIDENCE' WHERE id=?", (self.contact_id,))
        queue = self.engine.build_production_queue(self.campaign_id)
        self.assertEqual(queue[0]["status"], "BLOCKED")
        self.assertEqual(queue[0]["last_error"], "EMAIL_CONFIDENCE_REQUIRED")
        self.db.execute("UPDATE contacts SET email_confidence='VERIFIED_PUBLIC' WHERE id=?", (self.contact_id,))
        self.db.execute("UPDATE campaign_contacts SET geography_status='OUT_OF_SCOPE' WHERE campaign_id=? AND company_id=?", (self.campaign_id, self.company_id))
        with self.assertRaisesRegex(ProductionSafetyError, "NO_ELIGIBLE_QUALIFIED_CONTACTS"):
            self.engine.approve_production(self.campaign_id, acknowledged=True)

    def test_needs_review_is_blocked_from_production_recipient_eligibility(self) -> None:
        self.db.execute("UPDATE campaign_contacts SET qualification_status='needs_review' WHERE campaign_id=? AND company_id=?", (self.campaign_id, self.company_id))
        self.assertEqual(self.engine.production_readiness(self.campaign_id)["eligible_contacts"], 0)
        queue = self.engine.build_production_queue(self.campaign_id)
        self.assertEqual(queue[0]["status"], "BLOCKED")
        self.assertEqual(queue[0]["last_error"], "QUALIFICATION_REQUIRED")

    def test_disqualified_is_blocked_from_production_recipient_eligibility(self) -> None:
        self.db.execute("UPDATE campaign_contacts SET qualification_status='disqualified' WHERE campaign_id=? AND company_id=?", (self.campaign_id, self.company_id))
        self.assertEqual(self.engine.production_readiness(self.campaign_id)["eligible_contacts"], 0)
        queue = self.engine.build_production_queue(self.campaign_id)
        self.assertEqual(queue[0]["status"], "BLOCKED")
        self.assertEqual(queue[0]["last_error"], "QUALIFICATION_REQUIRED")

    def test_canonical_lowercase_qualified_remains_production_eligible(self) -> None:
        # Workflow persists canonical lowercase values; legacy fixture values are
        # uppercase. Both must mean the single positive qualification outcome.
        self.db.execute("UPDATE campaign_contacts SET qualification_status='qualified' WHERE campaign_id=? AND company_id=?", (self.campaign_id, self.company_id))
        self.assertEqual(self.engine.production_readiness(self.campaign_id)["eligible_contacts"], 1)
        queue = self.engine.build_production_queue(self.campaign_id)
        self.assertEqual(queue[0]["status"], "PENDING")

    def test_tracking_configuration_does_not_affect_production_readiness(self) -> None:
        for value in ("http://tracking.example.test", "https://localhost", "https://127.0.0.1", "https://10.0.0.4", "https://192.168.1.7", "https://172.16.0.9", "file:///tmp/click"):
            self.assertFalse(public_https_url(value), value)
        self.assertTrue(public_https_url("https://tracking.example.test"))
        self.gateway.base_url = "https://127.0.0.1:8443"
        self.gateway.persistent = False
        readiness = self.engine.production_readiness(self.campaign_id)
        self.assertNotIn("PUBLIC_TRACKING_REQUIRED", readiness["reasons"])
        self.assertNotIn("TRACKING_GATEWAY_PERSISTENCE_NOT_READY", readiness["reasons"])

    def test_pause_resume_and_duplicate_restart_protection(self) -> None:
        queue_id = self._queue_approve()
        self.engine.pause_production(self.campaign_id, True)
        self.assertEqual(self.db.fetchone("SELECT status FROM production_queue WHERE id=?", (queue_id,))["status"], "PAUSED")
        self.engine.pause_production(self.campaign_id, False)
        self.assertEqual(self.db.fetchone("SELECT status FROM production_queue WHERE id=?", (queue_id,))["status"], "READY")
        self.engine.send_production(self.campaign_id, confirmation="SEND PRODUCTION", queue_ids=[queue_id])
        reloaded = CampaignEngine(self.db, email=self.provider)
        reloaded.production.gateway = self.gateway
        with self.assertRaisesRegex(ProductionSafetyError, "NO_READY_PRODUCTION_QUEUE_ITEMS"):
            reloaded.send_production(self.campaign_id, confirmation="SEND PRODUCTION")
        self.assertEqual(len(self.provider.sent), 1)

    def test_daily_and_batch_limits(self) -> None:
        queue_id = self._queue_approve()
        with patch.dict(os.environ, {"PRODUCTION_PILOT_DAILY_LIMIT": "1"}, clear=False):
            self.db.execute("INSERT INTO production_send_audits(id,queue_id,campaign_id,company_id,contact_id,sender_account_id,recipient,draft_version,tracking_reference,safety_gate_result_json,status,created_at,sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", ("audit-yesterday", queue_id, self.campaign_id, self.company_id, self.contact_id, self.sender_id, "old@example.test", 1, "old", "{}", "SENT", utc_now(), utc_now()))
            result = self.engine.send_production(self.campaign_id, confirmation="SEND PRODUCTION", queue_ids=[queue_id])
        self.assertEqual(result["results"][0]["status"], "BLOCKED")
        self.assertIn("PRODUCTION_DAILY_LIMIT_REACHED", result["results"][0]["errors"])

    def test_legacy_sender_fails_readiness_and_is_not_monitored(self) -> None:
        # Legacy rows remain in the database for history, but the current
        # product cannot mark them Production-ready or use them for inbox work.
        self.db.execute("UPDATE email_accounts SET provider='microsoft' WHERE id=?", (self.sender_id,))
        readiness = self.engine.production_readiness(self.campaign_id)
        self.assertFalse(readiness["checks"]["real_sender_connected"])
        self.assertIn("SENDER_PROVIDER_UNSUPPORTED", readiness["reasons"])
        result = self.engine.monitor_production_inbox(self.campaign_id, FixtureInbox([]))
        self.assertEqual(result, {"matched": 0, "mode": "PRODUCTION", "status": "sender_provider_unsupported"})

    def test_production_replies_are_checkpointed_and_do_not_create_followups(self) -> None:
        queue_id = self._queue_approve()
        self.engine.send_production(self.campaign_id, confirmation="SEND PRODUCTION", queue_ids=[queue_id])
        provider_id = self.db.fetchone("SELECT provider_message_id FROM production_queue WHERE id=?", (queue_id,))["provider_message_id"]
        unrelated = InboundMessage("unrelated", "stranger@example.test", "hello", "hello", headers={"X-Provider-UID": "1"})
        reply = InboundMessage("reply-1", "jordan@london-golf.example.test", "Re: intro", "I am interested in a conversation", headers={"X-Provider-UID": "2", "In-Reply-To": provider_id, "X-Outreach-Agent-Production-Matched": "true"})
        inbox = FixtureInbox([unrelated, reply])
        result = self.engine.monitor_production_inbox(self.campaign_id, inbox)
        self.assertEqual(result["matched"], 1)
        classification = self.db.fetchone("SELECT intent FROM reply_classifications WHERE inbound_message_id='reply-1'")
        checkpoint = self.db.fetchone("SELECT last_processed_uid FROM mailbox_checkpoints WHERE sender_account_id=?", (self.sender_id,))
        self.assertEqual(classification["intent"], "INTERESTED")
        self.assertEqual(checkpoint["last_processed_uid"], "2")
        self.assertEqual(self.engine.create_followups(self.campaign_id), 0)
        def worker_engine(worker_db: Database) -> CampaignEngine:
            engine = CampaignEngine(worker_db, email=self.provider)
            engine.production.gateway = self.gateway
            return engine

        worker = BackgroundReplyMonitor(self.db.path, worker_engine, interval_seconds=30)
        self.assertEqual(worker.run_once()["campaigns"], 1)

    def test_background_reply_monitor_uses_worker_owned_sqlite_connection(self) -> None:
        self._queue_approve()

        def worker_engine(worker_db: Database) -> CampaignEngine:
            engine = CampaignEngine(worker_db, email=self.provider)
            engine.production.gateway = self.gateway
            return engine

        worker = BackgroundReplyMonitor(self.db.path, worker_engine, interval_seconds=30)
        results: list[dict[str, object]] = []
        failures: list[BaseException] = []

        def invoke() -> None:
            try:
                results.append(worker.run_once())
            except BaseException as exc:
                failures.append(exc)

        thread = threading.Thread(target=invoke, name="reply-monitor-test")
        thread.start()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive(), "background monitor must not retain the test thread")
        self.assertEqual(failures, [])
        self.assertEqual(results[0]["campaigns"], 1)
        self.assertNotIn("SQLite objects created in a thread", str(results))

    def test_disabled_background_reply_monitor_skips_production_inbox_and_tracking(self) -> None:
        calls: list[str] = []

        class DisabledEngine:
            def production_pilot_enabled(self) -> bool:
                return False
            def monitor_production_inbox(self, _campaign_id: str):
                calls.append("inbox")
                return {"matched": 0}
            def sync_tracking_gateway(self):
                calls.append("tracking")
                return {"ok": True}

        worker = BackgroundReplyMonitor(self.db.path, lambda _db: DisabledEngine(), interval_seconds=30)
        results: list[dict[str, object]] = []
        thread = threading.Thread(target=lambda: results.append(worker.run_once()), name="disabled-reply-monitor-test")
        thread.start()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [{"campaigns": 0, "matched": 0, "errors": [], "skipped": "PRODUCTION_PILOT_DISABLED"}])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
