"""Stage 3.5-E/I crash recovery and manual UNKNOWN send resolution tests (offline)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.agent.budget import BudgetManager
from app.agent.state import StateStore
from app.db import Database, utc_now
from app.errors import PermissionDeniedError, SendOutcomeUnknownError, ValidationError
from app.integrations.email import SMTPTestEmailProvider
from app.models import CampaignConfig, InboundMessage
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.recovery import recover_startup, resolve_send_unknown
from app.workflow import CampaignEngine

ROOT = Path(__file__).resolve().parents[1]


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "recovery.sqlite3")
        self.email = FakeEmailProvider()
        self.engine = CampaignEngine(self.db, email=self.email, notifications=FakeNotificationProvider())
        self.sender = self.engine.add_email_account("Sender", "fake", "sender@example.test")
        self.channel = self.engine.add_notification_channel("Channel", "fake", "group://sales")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes):
        base = dict(name="Recovery Test", customer_type="Golf Course", icp_description="Commercial golf courses",
                    country="US", admin_level_1=["California"], include_conditions=["private"],
                    exclude_conditions=["mini golf"], research_fields=["Company Name", "Official Website"],
                    sender_account_id=self.sender, test_email="qa@example.test",
                    test_notification_channel_id=self.channel, website_url="https://example.test/landing",
                    sending_limits={"per_run": 10, "per_day": 10})
        base.update(changes)
        return CampaignConfig(**base)

    def _ready(self):
        cid = self.engine.create_campaign(self.config())
        self.engine.discover(cid)
        self.engine.research_campaign(cid)
        self.engine.research_contacts(cid)
        self.engine.generate(cid)
        return cid

    def _expire(self, table: str, field: str, ident: str):
        past = (datetime.now(UTC) - timedelta(seconds=600)).isoformat()
        self.db.execute(f"UPDATE {table} SET lease_until=? WHERE {field}=?", (past, ident))

    def test_01_sending_crash_becomes_unknown_without_resend(self):
        cid = self._ready()
        draft = self.db.fetchone("SELECT * FROM outbound_messages WHERE campaign_id=? AND status='draft' ORDER BY created_at LIMIT 1", (cid,))
        # Simulate a crash after send intent was persisted but before provider result was recorded.
        self.db.execute(
            "INSERT INTO send_attempts(outbound_message_id,campaign_id,idempotency_key,attempt_no,mode,status,started_at,lease_until,resolution_status) "
            "VALUES(?,?,'crash-key',1,'test','sending',?,?,'PENDING')",
            (draft["id"], cid, utc_now(), utc_now()),
        )
        self.db.execute("UPDATE outbound_messages SET status='sending',send_status='sending' WHERE id=?", (draft["id"],))
        before = len(self.email.sent)
        counts = self.engine.recover_startup()
        self.assertEqual(counts["sending_to_unknown"], 1)
        self.assertEqual(len(self.email.sent), before)
        attempt = self.db.fetchone("SELECT * FROM send_attempts WHERE idempotency_key='crash-key'")
        self.assertEqual(attempt["status"], "unknown_result")
        self.assertEqual(attempt["resolution_status"], "UNKNOWN")
        self.assertEqual(attempt["error_code"], "RECOVERY_UNKNOWN_OUTCOME")
        self.assertEqual(self.db.fetchone("SELECT status,send_status FROM outbound_messages WHERE id=?", (draft["id"],))["send_status"], "unknown")
        self.assertEqual(self.engine.campaign(cid)["status"], "HUMAN_REVIEW")
        from app.errors import StateTransitionError
        with self.assertRaises((PermissionDeniedError, StateTransitionError)):
            self.engine.retry(cid)
        audit = self.db.fetchone("SELECT details_json FROM audit_logs WHERE event_type='Send Outcome Unknown Recovered' AND entity_id=?", (attempt["id"],))
        self.assertIsNotNone(audit)
        self.assertIs(json.loads(audit["details_json"])["automatic_retry"], False)

    def test_02_structured_unknown_send_error_and_manual_resolution(self):
        cid = self._ready()
        provider = FakeEmailProvider()
        provider.send_email = lambda **kw: (_ for _ in ()).throw(SendOutcomeUnknownError("SMTP test send outcome unknown: timed out"))
        engine = CampaignEngine(self.db, email=provider, notifications=FakeNotificationProvider())
        result = engine.send_test(cid)
        self.assertGreaterEqual(result["unknown"], 1)
        attempt = self.db.fetchone("SELECT * FROM send_attempts WHERE campaign_id=? AND status='unknown_result' ORDER BY id DESC LIMIT 1", (cid,))
        self.assertEqual(attempt["resolution_status"], "UNKNOWN")
        self.assertEqual(self.engine.send_status(cid)["unknown_count"], result["unknown"])
        # Invalid verdict and missing operator/basis rejected.
        with self.assertRaises(ValidationError):
            engine.resolve_send_unknown(cid, attempt_id=attempt["id"], verdict="SENT", operator="qa", basis="mailbox log")
        with self.assertRaises(ValidationError):
            engine.resolve_send_unknown(cid, attempt_id=attempt["id"], verdict="CONFIRMED_SENT", operator="", basis="log")
        with self.assertRaises(ValidationError):
            engine.resolve_send_unknown("other-campaign", attempt_id=attempt["id"], verdict="CONFIRMED_SENT", operator="qa", basis="log")
        resolved = engine.resolve_send_unknown(cid, attempt_id=attempt["id"], verdict="CONFIRMED_SENT",
                                                operator="qa-operator", basis="verified in recipient mailbox")
        self.assertEqual(resolved["verdict"], "CONFIRMED_SENT")
        self.assertEqual(self.db.fetchone("SELECT status FROM outbound_messages WHERE id=?", (attempt["outbound_message_id"],))["status"], "sent")
        row = self.db.fetchone("SELECT * FROM send_attempts WHERE id=?", (attempt["id"],))
        self.assertEqual(row["resolved_by"], "qa-operator")
        self.assertEqual(row["resolution_basis"], "verified in recipient mailbox")
        audit = self.db.fetchone("SELECT details_json FROM audit_logs WHERE event_type='Send Unknown Resolved' AND entity_id=?", (attempt["id"],))
        self.assertEqual(json.loads(audit["details_json"])["operator"], "qa-operator")
        # Cannot resolve twice.
        with self.assertRaises(ValidationError):
            engine.resolve_send_unknown(cid, attempt_id=attempt["id"], verdict="CONFIRMED_SENT", operator="qa", basis="again")

    def test_03_resolve_confirmed_not_sent_and_allow_explicit_retry(self):
        cid = self._ready()
        draft = self.db.fetchone("SELECT * FROM outbound_messages WHERE campaign_id=? AND status='draft' ORDER BY created_at LIMIT 1", (cid,))
        self.db.execute(
            "INSERT INTO send_attempts(outbound_message_id,campaign_id,idempotency_key,attempt_no,mode,status,started_at,resolution_status) "
            "VALUES(?,?,'unknown-2',1,'test','unknown_result',?,'UNKNOWN')",
            (draft["id"], cid, utc_now()),
        )
        self.db.execute("UPDATE outbound_messages SET status='unknown_result',send_status='unknown' WHERE id=?", (draft["id"],))
        self.engine.resolve_send_unknown(cid, attempt_id=self.db.fetchone("SELECT id FROM send_attempts WHERE idempotency_key='unknown-2'")["id"],
                                         verdict="CONFIRMED_NOT_SENT", operator="qa", basis="bounce log from provider")
        self.assertEqual(self.db.fetchone("SELECT status,send_status FROM outbound_messages WHERE id=?", (draft["id"],))["status"], "failed")

    def test_04_inbound_processing_crash_is_retryable(self):
        cid = self._ready()
        msg = InboundMessage(message_id="msg-crash-1", sender_email="qa@example.test", subject="Hello", body="Interested in pricing")
        headers = {"X-Provider-UID": "uid-1"}
        self.db.execute(
            "INSERT INTO inbound_messages(id,campaign_id,sender_email,subject,body,headers_json,received_at,processing_status,idempotency_key,lease_until) "
            "VALUES(?,?,?,?,?,?,?,'processing','idem-1',?)",
            (msg.message_id, cid, msg.sender_email, msg.subject, msg.body, json.dumps(headers), utc_now(), utc_now()),
        )
        counts = self.engine.recover_startup()
        self.assertEqual(counts["inbound_processing_to_failed"], 1)
        row = self.db.fetchone("SELECT processing_status,error_code FROM inbound_messages WHERE id=?", (msg.message_id,))
        self.assertEqual(row["processing_status"], "failed")
        self.assertEqual(row["error_code"], "RECOVERY_ORPHAN_PROCESSING")
        processed = self.engine.process_inbound(cid, msg)
        self.assertEqual(processed["status"], "classified")
        self.assertEqual(self.db.fetchone("SELECT processing_status FROM inbound_messages WHERE id=?", (msg.message_id,))["processing_status"], "completed")

    def test_05_stale_agent_task_revokes_approvals_and_tokens(self):
        store = StateStore(self.db)
        task_id = store.create_task("crash", campaign_id=None, planner="p", budget=BudgetManager())
        self.db.execute("INSERT INTO agent_approvals(id,task_id,tool_name,arguments_json,status,created_at,expires_at,execution_id) "
                        "VALUES('appr-stale',?,'notify_feishu','{}','approved',?,'2099-01-01T00:00:00+00:00','exec-1')", (task_id, utc_now()))
        self.db.execute("INSERT INTO agent_authorizations(token_id,task_id,tool_name,arguments_hash,execution_id,approval_id,signature,status,created_at) "
                        "VALUES('auth-stale',?,'notify_feishu','h','exec-1','appr-stale','s','active',?)", (task_id, utc_now()))
        self._expire("agent_tasks", "id", task_id)
        counts = self.engine.recover_startup()
        self.assertEqual(counts["stale_agent_tasks"], 1)
        self.assertEqual(store.load_task(task_id)["status"], "failed")
        self.assertEqual(store.load_task(task_id)["recovery_status"], "abandoned")
        self.assertEqual(store.get_approvals(task_id)[0]["status"], "revoked")
        self.assertEqual(self.db.fetchone("SELECT status FROM agent_authorizations WHERE token_id='auth-stale'")["status"], "consumed")

    def test_06_fresh_leases_not_recovered(self):
        cid = self._ready()
        draft = self.db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=? AND status='draft' ORDER BY created_at LIMIT 1", (cid,))
        self.db.execute(
            "INSERT INTO send_attempts(outbound_message_id,campaign_id,idempotency_key,attempt_no,mode,status,started_at,lease_until,resolution_status) "
            "VALUES(?,?,'fresh-key',1,'test','sending',?,?,'PENDING')",
            (draft["id"], cid, utc_now(), (datetime.now(UTC) + timedelta(seconds=600)).isoformat()),
        )
        counts = self.engine.recover_startup()
        self.assertEqual(counts["sending_to_unknown"], 0)
        self.assertEqual(self.db.fetchone("SELECT status FROM send_attempts WHERE idempotency_key='fresh-key'")["status"], "sending")

    def test_07_cli_recover_and_send_resolve_isolated(self):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", AI_PROVIDER="none", EMAIL_PROVIDER="fake",
                   NOTIFICATION_PROVIDER="fake", DATABASE_PATH=str(Path(self.temp.name) / "cli.sqlite3"))
        rec = subprocess.run([sys.executable, "-m", "app", "recover-startup"], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(rec.returncode, 0, rec.stderr)
        payload = json.loads(rec.stdout)
        self.assertEqual(payload["automatic_resend"], False)
        self.assertEqual(payload["external_calls"], 0)

    def test_08_smtp_provider_raises_structured_unknown_error(self):
        from unittest.mock import patch
        import smtplib
        with patch.dict(os.environ, {"SMTP_HOST": "smtp.example.test", "SMTP_USERNAME": "u", "SMTP_PASSWORD": "p",
                                     "TEST_ONLY_MODE": "true", "SMTP_SECURITY": "starttls"}):
            provider = SMTPTestEmailProvider()
            with patch("smtplib.SMTP") as mock_smtp:
                mock_smtp.return_value.__enter__.return_value.send_message.side_effect = TimeoutError("timed out")
                with self.assertRaises(SendOutcomeUnknownError):
                    provider.send_email(sender="s@example.test", recipient="qa@example.test", subject="t", body="b",
                                        live=False, metadata={"approved_test_recipient": "qa@example.test"})


if __name__ == "__main__":
    unittest.main()
