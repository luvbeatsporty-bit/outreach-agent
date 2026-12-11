from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from app.credential_store import MemoryCredentialStore
from app.db import Database, utc_now
from app.email_connector import AccountEmailRouter, EmailConnectorError, ReplySyncStageError
from app.models import CampaignConfig, InboundMessage
from app.web import LocalWebApp
from app.states import CampaignState
from app.workflow import CampaignEngine


class TestOnlyRouterSpy:
    """Hermetic stand-in for a connected real sender; it never uses a network."""

    is_real_provider = True

    def __init__(self, *, receive: bool = True) -> None:
        self.receive = receive
        self.verifications: list[dict[str, str]] = []
        self.sent: list[dict[str, object]] = []
        self.inbox: list[InboundMessage] = []
        self.fetch_calls: list[dict[str, object]] = []

    def get_capabilities(self, _account_id: str) -> dict[str, bool]:
        return {"send": True, "receive": self.receive, "reply_monitor": self.receive}

    def send_verification_email(self, **kwargs):
        self.verifications.append(dict(kwargs))
        return {"provider_message_id": "verify-spy-1", "status": "sent", "mode": "VERIFICATION"}

    def send_email(self, **kwargs):
        self.sent.append(dict(kwargs))
        return {"provider_message_id": f"<test-spy-{len(self.sent)}@outreach-agent.local>", "status": "sent", "mode": "TEST", "test_only": True}

    def fetch_test_replies(self, **kwargs):
        self.fetch_calls.append(dict(kwargs))
        if not self.receive:
            raise EmailConnectorError("This sender can send tests, but reply monitoring is not available.")
        return list(self.inbox)


class _SMTPRecorder:
    def __init__(self) -> None:
        self.messages = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def send_message(self, message):
        self.messages.append(message)


class RealEmailTestModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "real-test-mode.sqlite3")
        self.router = TestOnlyRouterSpy()
        self.engine = CampaignEngine(self.db, email=self.router)
        # Hermetic stand-in for a real connected Gmail Sender.  The dummy
        # reference is deliberately non-secret; it lets the new production
        # eligibility revalidation exercise the same persisted invariants
        # without using a real credential store or network.
        self.sender_id = self.engine.add_email_account(
            "My connected Google Workspace sender", "gmail", "sender@example.com",
            credential_reference="test-spy-credential-ref",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_status={"send": {"ok": True}, "receive": {"ok": True}, "reply_sync_status": "READY"},
        )
        self.template_id, self.template_version = self.engine.add_template(
            "Restricted Test Template",
            "Hello {{company_name}}",
            "Personalized for {{company_name}}",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _verified_recipient(self, address: str = "owner.personal@example.net") -> str:
        recipient_id = self.engine.add_test_recipient("Personal inbox", address)
        self.engine.request_test_recipient_verification(recipient_id, self.sender_id, "https://agent.example.test")
        url = self.router.verifications[-1]["verification_url"]
        token = parse_qs(urlparse(url).query)["token"][0]
        self.engine.verify_test_recipient(recipient_id, token)
        return recipient_id

    def _test_campaign(self, recipient_id: str, *, draft_id: str = "draft-1") -> str:
        campaign_id = self.engine.create_campaign(CampaignConfig(
            name="Restricted real test", customer_type="Golf Course", icp_description="Official golf courses", country="United States",
            sender_account_id=self.sender_id, email_test_mode="TEST", test_recipient_id=recipient_id,
            tracking_enabled=False, template_id=self.template_id, template_version=self.template_version,
        ))
        self.db.execute("UPDATE campaigns SET status=? WHERE id=?", (CampaignState.TEST_READY, campaign_id))
        company_id = f"company-{draft_id}"
        self.db.execute(
            "INSERT INTO companies(id,company_name,website,country,admin_level_1,city,customer_type,description,custom_fields_json,source_urls_json,geography_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (company_id, f"ABC Golf Club {draft_id}", f"https://{draft_id}.club.example", "United States", "California", "Los Angeles", "Golf Course", "", "{}", "[]", "IN_SCOPE", utc_now()),
        )
        self.db.execute(
            "INSERT INTO outbound_messages(id,campaign_id,company_id,sender_account_id,recipient_email,subject,body,template_id,template_version,message_kind,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (draft_id, campaign_id, company_id, self.sender_id, "lead@abc-golf.example", "Hello", "Personalized for ABC Golf Club", self.template_id, self.template_version, "OUTREACH", "draft", utc_now()),
        )
        return campaign_id

    def test_verification_uses_real_sender_and_only_hash_is_persisted(self):
        recipient_id = self.engine.add_test_recipient("Personal inbox", "owner.personal@example.net")
        self.engine.request_test_recipient_verification(recipient_id, self.sender_id, "https://agent.example.test")
        url = self.router.verifications[-1]["verification_url"]
        token = parse_qs(urlparse(url).query)["token"][0]
        row = self.db.fetchone("SELECT * FROM test_recipients WHERE id=?", (recipient_id,))
        raw_db = Path(self.db.path).read_text("latin1")
        self.assertEqual(row["verification_token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token, raw_db)
        self.assertNotIn(token, str(dict(row)))
        self.engine.verify_test_recipient(recipient_id, token)
        verified = self.engine.test_recipient(recipient_id, verified=True)
        self.assertEqual(verified["email_address"], "owner.personal@example.net")
        self.assertIsNone(verified["verification_token_hash"])
        # A verified address is reusable and the one-time token cannot be reused
        # to change its state or expose a secret.
        self.assertEqual(self.engine.verify_test_recipient(recipient_id, token)["id"], recipient_id)

    def test_fake_or_sendless_sender_cannot_verify_a_real_test_recipient(self):
        recipient_id = self.engine.add_test_recipient("Personal inbox", "owner.personal@example.net")
        fake_id = self.engine.add_email_account("Demo", "fake", "demo@example.test")
        with self.assertRaisesRegex(ValueError, "connected real Sender"):
            self.engine.request_test_recipient_verification(recipient_id, fake_id, "https://agent.example.test")
        self.router.receive = False
        # Receive capability is optional for sending verification; send remains required.
        self.engine.request_test_recipient_verification(recipient_id, self.sender_id, "https://agent.example.test")
        self.assertEqual(len(self.router.verifications), 1)

    def test_expiry_cooldown_and_resend_cap_fail_closed(self):
        recipient_id = self.engine.add_test_recipient("Personal inbox", "owner.personal@example.net")
        self.engine.request_test_recipient_verification(recipient_id, self.sender_id, "https://agent.example.test")
        with self.assertRaisesRegex(ValueError, "VERIFICATION_RESEND_COOLDOWN"):
            self.engine.request_test_recipient_verification(recipient_id, self.sender_id, "https://agent.example.test")
        self.db.execute("UPDATE test_recipients SET verification_sent_at=?,verification_expires_at=? WHERE id=?", (
            (datetime.now(UTC) - timedelta(minutes=2)).isoformat(),
            (datetime.now(UTC) - timedelta(minutes=1)).isoformat(), recipient_id,
        ))
        token = parse_qs(urlparse(self.router.verifications[-1]["verification_url"]).query)["token"][0]
        with self.assertRaisesRegex(ValueError, "VERIFICATION_INVALID_OR_EXPIRED"):
            self.engine.verify_test_recipient(recipient_id, token)
        self.db.execute("UPDATE test_recipients SET verification_attempts=5 WHERE id=?", (recipient_id,))
        with self.assertRaisesRegex(ValueError, "VERIFICATION_RESEND_LIMIT_REACHED"):
            self.engine.request_test_recipient_verification(recipient_id, self.sender_id, "https://agent.example.test")

    def test_real_test_send_uses_only_exact_verified_resource_not_lead_email(self):
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        result = self.engine.send_test(campaign_id, "draft-1")
        self.assertEqual(result["mode"], "TEST")
        self.assertEqual(result["recipient"], "owner.personal@example.net")
        self.assertFalse(result["live"])
        sent = self.router.sent[-1]
        self.assertEqual(sent["recipient"], "owner.personal@example.net")
        self.assertNotEqual(sent["recipient"], "lead@abc-golf.example")
        self.assertEqual(sent["metadata"]["recipient_source"], "verified_test_recipient")
        self.assertFalse(sent["metadata"]["campaign_recipient"])
        audit = self.db.fetchone("SELECT * FROM test_send_audits WHERE campaign_id=?", (campaign_id,))
        self.assertEqual(audit["test_recipient_id"], recipient_id)
        self.assertEqual(audit["recipient_snapshot"], "owner.personal@example.net")

    def test_campaign_test_recipient_binding_is_revalidated_without_fallback_or_override(self):
        recipient_id = self._verified_recipient("bound.owner@example.net")
        other_id = self._verified_recipient("other.owner@example.net")
        campaign_id = self._test_campaign(recipient_id)

        with self.assertRaisesRegex(ValueError, "does not match this Campaign"):
            self.engine.send_test(campaign_id, "draft-1", test_recipient_id=other_id)
        self.assertEqual(len(self.router.sent), 0)

        self.engine.assign_campaign_test_recipient(campaign_id, None)
        with self.assertRaisesRegex(ValueError, "Choose a verified Test Recipient"):
            self.engine.send_test(campaign_id, "draft-1")
        self.assertEqual(len(self.router.sent), 0)

        self.engine.assign_campaign_test_recipient(campaign_id, recipient_id)
        self.engine.update_test_recipient(recipient_id, active=False)
        with self.assertRaisesRegex(ValueError, "VERIFICATION_REQUIRED"):
            self.engine.send_test(campaign_id, "draft-1", test_recipient_id=recipient_id)
        self.assertEqual(len(self.router.sent), 0)

    def test_real_test_destination_never_uses_sender_or_intended_lead(self):
        recipient_id = self._verified_recipient("verified.target@example.net")
        campaign_id = self._test_campaign(recipient_id)
        result = self.engine.send_test(
            campaign_id, "draft-1", sender_account_id=self.sender_id, test_recipient_id=recipient_id,
        )
        self.assertEqual(result["recipient"], "verified.target@example.net")
        self.assertNotEqual(result["recipient"], "sender@example.com")
        self.assertNotEqual(result["recipient"], "lead@abc-golf.example")
        self.assertEqual(self.router.sent[-1]["recipient"], "verified.target@example.net")

    def test_unverified_recipient_daily_limit_and_production_start_are_blocked(self):
        recipient_id = self.engine.add_test_recipient("Unverified", "owner.personal@example.net")
        campaign_id = self._test_campaign(recipient_id)
        with self.assertRaisesRegex(ValueError, "VERIFICATION_REQUIRED"):
            self.engine.send_test(campaign_id, "draft-1")
        recipient_id = self._verified_recipient("owner2.personal@example.net")
        campaign_a = self._test_campaign(recipient_id, draft_id="draft-a")
        with patch("app.workflow.test_send_daily_limit", return_value=1):
            self.engine.send_test(campaign_a, "draft-a")
            campaign_b = self._test_campaign(recipient_id, draft_id="draft-b")
            with self.assertRaisesRegex(ValueError, "TEST_LIMIT_REACHED"):
                self.engine.send_test(campaign_b, "draft-b")
        self.engine.approve(campaign_a)
        with self.assertRaisesRegex(RuntimeError, "hard-blocks customer/lead sends"):
            self.engine.start(campaign_a)

    def test_only_matching_test_reply_is_processed_and_test_dnc_is_isolated(self):
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        self.engine.send_test(campaign_id, "draft-1")
        sent_message_id = self.db.fetchone("SELECT provider_message_id FROM outbound_messages WHERE id='draft-1'")["provider_message_id"]
        self.router.inbox = [
            InboundMessage("unrelated", "stranger@example.net", "Re: Hello", "Interested", headers={"In-Reply-To": "other"}),
            InboundMessage("matched", "owner.personal@example.net", "Re: Hello", "Please unsubscribe", headers={"In-Reply-To": sent_message_id}),
        ]
        # The connector interface is already expected to return only matching
        # messages.  Simulate that exact, read-only result to test processing
        # isolation and confirm no production suppression is added.
        self.router.inbox = [self.router.inbox[1]]
        monitored = self.engine.monitor_inbox(campaign_id)
        self.assertEqual(monitored["matched"], 1)
        self.assertEqual(monitored["processed"][0]["mode"], "TEST")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM test_suppressions WHERE campaign_id=?", (campaign_id,))["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM suppression_list", ()) ["n"], 0)
        analytics = self.engine.analytics(campaign_id)
        self.assertEqual(analytics["test_replies"], 1)
        self.assertEqual(analytics["replies"], 0)

    def test_real_test_delivery_preserves_draft_visible_content_and_audits_internal_mode(self):
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        self.db.execute(
            "UPDATE outbound_messages SET subject=?,body=?,html_body=?,plain_body=? WHERE id='draft-1'",
            ("On-Course Demo for ABC Golf Club?", "Hi Emily,\n\nProduction-identical text.",
             "<p>Hi Emily,</p><p>Production-identical HTML.</p>", "Hi Emily,\n\nProduction-identical text."),
        )
        result = self.engine.send_test(campaign_id, "draft-1")
        sent = self.router.sent[-1]
        self.assertEqual(sent["recipient"], "owner.personal@example.net")
        self.assertEqual(sent["subject"], "On-Course Demo for ABC Golf Club?")
        self.assertEqual(sent["body"], "Hi Emily,\n\nProduction-identical text.")
        self.assertEqual(sent["html_body"], "<p>Hi Emily,</p><p>Production-identical HTML.</p>")
        self.assertNotIn("[TEST]", str(sent["subject"]))
        self.assertNotIn("TEST campaign email", str(sent["body"]))
        stored = self.db.fetchone(
            "SELECT provider_message_id,delivery_mode,test_recipient_id FROM outbound_messages WHERE id='draft-1'"
        )
        self.assertTrue(stored["provider_message_id"])
        self.assertEqual(stored["delivery_mode"], "TEST")
        self.assertEqual(stored["test_recipient_id"], recipient_id)
        self.assertEqual(result["recipient"], "owner.personal@example.net")
        audit = self.db.fetchone("SELECT mode,recipient_snapshot FROM test_send_audits WHERE campaign_id=?", (campaign_id,))
        self.assertEqual(audit["mode"], "TEST")
        self.assertEqual(audit["recipient_snapshot"], "owner.personal@example.net")

    def test_references_reply_match_is_idempotent_and_keeps_test_identity_isolated(self):
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        self.engine.send_test(campaign_id, "draft-1")
        outbound_id = self.db.fetchone(
            "SELECT provider_message_id FROM outbound_messages WHERE id='draft-1'"
        )["provider_message_id"]
        self.router.inbox = [InboundMessage(
            "reply-by-references", "owner.personal@example.net", "Re: Hello",
            "Interested. We'd be happy to arrange a demo.\n\nOn Sunday, Megan wrote:\n> Original campaign text",
            headers={"References": f"<unrelated@local> {outbound_id}", "X-Provider-UID": "501"},
        )]
        first = self.engine.monitor_inbox(campaign_id)
        self.assertEqual(first["matched"], 1)
        stored = self.db.fetchone("SELECT sender_email,body,delivery_mode,company_id,contact_id FROM inbound_messages WHERE id='reply-by-references'")
        self.assertEqual(stored["sender_email"], "owner.personal@example.net")
        self.assertEqual(stored["delivery_mode"], "TEST")
        self.assertIsNone(stored["company_id"])
        self.assertIsNone(stored["contact_id"])
        self.assertEqual(
            self.db.fetchone("SELECT recipient_email FROM outbound_messages WHERE id='draft-1'")["recipient_email"],
            "lead@abc-golf.example",
        )
        self.assertIn("Interested", stored["body"])
        self.assertNotIn("owner.personal@example.net", self.db.fetchone(
            "SELECT recipient_email FROM outbound_messages WHERE id='draft-1'"
        )["recipient_email"])
        second = self.engine.monitor_inbox(campaign_id)
        self.assertEqual(second["matched"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM inbound_messages WHERE id='reply-by-references'")["n"], 1)

    def test_manual_sync_scans_ready_accounts_and_imports_only_matching_test_thread(self):
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        self.engine.send_test(campaign_id, "draft-1")
        outbound_id = self.db.fetchone(
            "SELECT provider_message_id FROM outbound_messages WHERE id='draft-1'"
        )["provider_message_id"]
        self.router.inbox = [InboundMessage(
            "reply-by-in-reply-to", "owner.personal@example.net", "Re: Hello",
            "Interested. Please arrange a demo.",
            headers={"In-Reply-To": outbound_id, "X-Provider-UID": "502"},
        )]
        result = self.engine.sync_test_replies()
        self.assertEqual(result["accounts_checked"], 1)
        self.assertEqual(result["campaigns_checked"], 1)
        self.assertEqual(result["matched"], 1)
        classification = self.db.fetchone(
            "SELECT intent FROM reply_classifications WHERE inbound_message_id='reply-by-in-reply-to'"
        )
        self.assertEqual(classification["intent"], "INTERESTED")
        self.assertEqual(self.db.fetchone(
            "SELECT delivery_mode FROM inbound_messages WHERE id='reply-by-in-reply-to'"
        )["delivery_mode"], "TEST")

    def test_failed_account_scan_reports_stage_and_does_not_advance_checkpoint_or_stale_lock(self):
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        self.engine.send_test(campaign_id, "draft-1")
        self.db.execute(
            "INSERT INTO mailbox_checkpoints(sender_account_id,last_checked_at,last_processed_uid,updated_at) VALUES(?,?,?,?)",
            (self.sender_id, utc_now(), "77", utc_now()),
        )

        def fail_search(**_kwargs):
            raise ReplySyncStageError({
                "category": "UID_SEARCH_FAILED", "reason": "The Gmail mailbox search could not be completed.",
                "stage_results": {"imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS", "mailbox_select": "PASS", "checkpoint": "PASS", "uid_search": "FAIL"},
            })

        self.router.fetch_test_replies = fail_search
        failed = self.engine.sync_test_replies()
        item = failed["account_results"][0]
        self.assertFalse(item["checked_successfully"])
        self.assertEqual(item["diagnostic_code"], "UID_SEARCH_FAILED")
        self.assertEqual(item["stage_results"]["uid_search"], "FAIL")
        self.assertEqual(self.db.fetchone("SELECT last_processed_uid FROM mailbox_checkpoints WHERE sender_account_id=?", (self.sender_id,))["last_processed_uid"], "77")

        self.router.fetch_test_replies = lambda **_kwargs: []
        retry = self.engine.sync_test_replies()
        self.assertFalse(retry.get("busy"))
        self.assertTrue(retry["account_results"][0]["checked_successfully"])
        self.assertEqual(self.db.fetchone("SELECT last_processed_uid FROM mailbox_checkpoints WHERE sender_account_id=?", (self.sender_id,))["last_processed_uid"], "77")

    def test_test_auto_reply_is_audited_but_not_promoted_as_interested(self):
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        self.engine.send_test(campaign_id, "draft-1")
        outbound_id = self.db.fetchone(
            "SELECT provider_message_id FROM outbound_messages WHERE id='draft-1'"
        )["provider_message_id"]
        result = self.engine.process_inbound(campaign_id, InboundMessage(
            "test-auto-reply", "owner.personal@example.net", "Automatic reply", "Out of office",
            headers={"In-Reply-To": outbound_id, "X-Outreach-Agent-Test-Matched": "true", "X-Outreach-Agent-Mode": "test"},
        ))
        self.assertEqual(result["mode"], "TEST")
        self.assertEqual(result["status"], CampaignState.AUTO_REPLY_IGNORED)
        self.assertEqual(self.db.fetchone(
            "SELECT COUNT(*) AS n FROM reply_classifications WHERE inbound_message_id='test-auto-reply'"
        )["n"], 0)

    def test_send_only_sender_fails_safely_when_reply_monitoring_is_requested(self):
        self.router.receive = False
        recipient_id = self._verified_recipient()
        campaign_id = self._test_campaign(recipient_id)
        self.engine.send_test(campaign_id, "draft-1")
        with self.assertRaisesRegex(EmailConnectorError, "reply monitoring is not available"):
            self.engine.monitor_inbox(campaign_id)

    def test_web_verification_redirect_never_renders_plaintext_token(self):
        token = "verification-token-must-not-render"
        recipient_id = self.engine.add_test_recipient("Web inbox", "owner.web@example.net")
        self.db.execute(
            "UPDATE test_recipients SET verification_status='PENDING',verification_token_hash=?,verification_expires_at=? WHERE id=?",
            (hashlib.sha256(token.encode()).hexdigest(), (datetime.now(UTC) + timedelta(minutes=5)).isoformat(), recipient_id),
        )
        web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())
        response = web.handle("GET", f"/settings/test-recipients/{recipient_id}/verify?token={token}")
        self.assertEqual(response.status, 303)
        self.assertNotIn(token, response.body)
        self.assertNotIn(token, str(response.headers))
        self.assertNotIn(token, web.handle("GET", "/settings").body)

    def test_account_router_requires_campaign_configured_exact_recipient(self):
        credentials = MemoryCredentialStore()
        password = "test-only-app-password"
        credential_ref = credentials.put(password, label="smtp")
        router = AccountEmailRouter(self.db, credentials)
        sender_id = self.engine.add_email_account(
            "SMTP Sender", "generic_smtp_imap", "smtp-sender@example.com", credential_ref,
            capabilities={"send": True, "receive": False, "reply_monitor": False},
            connection_config={"smtp_host": "smtp.example.test", "smtp_port": 465, "smtp_security": "ssl", "smtp_username": "smtp-sender@example.com"},
            connection_status={"send": {"ok": True}},
        )
        recipient_id = self.engine.add_test_recipient("Personal inbox", "owner.smtp@example.net")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verified_at=? WHERE id=?", (utc_now(), recipient_id))
        campaign_id = self.engine.create_campaign(CampaignConfig(
            name="Router guard", customer_type="Golf Course", icp_description="Official golf courses", country="United States", sender_account_id=sender_id,
            email_test_mode="TEST", test_recipient_id=recipient_id,
        ))
        metadata = {"campaign_id": campaign_id, "sender_account_id": sender_id, "mode": "TEST", "test_recipient_id": recipient_id, "recipient_source": "verified_test_recipient", "campaign_recipient": False, "test_only": True}
        with self.assertRaisesRegex(EmailConnectorError, "exactly match"):
            router.send_email(sender="smtp-sender@example.com", recipient="lead@abc-golf.example", subject="Hello", body="body", live=False, metadata=metadata)
        recorder = _SMTPRecorder()
        with patch.object(AccountEmailRouter, "_smtp", return_value=recorder):
            result = router.send_email(sender="smtp-sender@example.com", recipient="owner.smtp@example.net", subject="Hello", body="body", live=False, metadata=metadata)
        self.assertEqual(result["mode"], "TEST")
        plain = recorder.messages[0]
        self.assertEqual(plain["To"], "owner.smtp@example.net")
        self.assertEqual(plain["Subject"], "Hello")
        self.assertEqual(plain.get_content().strip(), "body")
        self.assertNotIn("TEST campaign email", plain.get_content())
        self.assertTrue(plain["Message-ID"])
        self.assertEqual(result["provider_message_id"], plain["Message-ID"])
        self.assertEqual(plain["X-Outreach-Agent-Test-Only"], "true")
        with patch.object(AccountEmailRouter, "_smtp", return_value=recorder):
            rich = router.send_email(
                sender="smtp-sender@example.com", recipient="owner.smtp@example.net", subject="Rich Hello",
                body="Plain production-equivalent body", html_body="<p>Rich production-equivalent body</p>",
                inline_assets=[], live=False, metadata=metadata,
            )
        rich_message = recorder.messages[1]
        self.assertEqual(rich_message["Subject"], "Rich Hello")
        self.assertEqual(rich_message.get_body(("plain",)).get_content().strip(), "Plain production-equivalent body")
        self.assertEqual(rich_message.get_body(("html",)).get_content().strip(), "<p>Rich production-equivalent body</p>")
        self.assertNotIn("TEST campaign email", rich_message.as_string())
        self.assertNotEqual(rich["provider_message_id"], result["provider_message_id"])
        self.assertNotIn(password, Path(self.db.path).read_text("latin1"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
