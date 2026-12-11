from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch
from urllib import request

from app.config import ProviderSettings
from app.db import Database
from app.integrations.email import SMTPTestEmailProvider, TestOnlyEmailError
from app.integrations.feishu import FeishuWebhookProvider
from app.integrations.legacy_skills import LegacyReplyMonitorTool
from app.models import CampaignConfig, InboundMessage
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.tracking import TrackingService
from app.tracking_server import make_tracking_handler
from app.workflow import CampaignEngine


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class _RealButNoNetwork:
    is_real_provider = True

    def send_email(self, **_kwargs):
        raise AssertionError("customer send must be blocked before provider call")


class Phase2BTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase2b.sqlite3")
        self.email = FakeEmailProvider()
        self.notifications = FakeNotificationProvider()
        self.engine = CampaignEngine(self.db, email=self.email, notifications=self.notifications, tracking=TrackingService(self.db, "http://127.0.0.1:0"))
        self.sender = self.engine.add_email_account("Test sender", "fake", "sender@example.test", "env:SMTP_PASSWORD")
        self.channel = self.engine.add_notification_channel("Test channel", "fake", "group://test")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes):
        values = dict(name="No API campaign", customer_type="Golf Course", icp_description="Official golf facilities", country="US", sender_account_id=self.sender, test_email="mine@example.test", test_notification_channel_id=self.channel, website_url="https://destination.example/path", tracking_enabled=True, email_mode="USER_TEMPLATE")
        values.update(changes)
        return CampaignConfig(**values)

    def test_none_mode_starts_and_upload_is_usable_without_ai(self):
        with patch.dict(os.environ, {"AI_PROVIDER": "none"}, clear=False):
            os.environ.pop("OPENAI_API_KEY", None)
            settings = ProviderSettings.from_env()
            self.assertFalse(settings.openai_available)
        source = Path(self.temp.name) / "research.csv"
        source.write_text("Company,Website,Email,Recent Renovation,Business Type\nClub One,https://club.example,owner@club.example,2025 clubhouse upgrade,Golf Course\n", encoding="utf-8")
        template = self.engine.add_template("Import", "Hello {{first_name}}", "{{company_name}}: {{recent_renovation}} {{tracked_website_url}}")
        campaign = self.engine.create_campaign(self.config(template_id=template[0], template_version=template[1]))
        result = self.engine.import_existing_research(campaign, str(source))
        self.assertEqual(result["imported"], 1)
        draft = self.engine.generate(campaign)
        self.assertEqual(draft["draft_incomplete"], 1)
        with self.assertRaisesRegex(ValueError, "DRAFT_INCOMPLETE"):
            self.engine.send_test(campaign)
        message = self.db.fetchone("SELECT id,body,status,missing_variables_json FROM outbound_messages WHERE campaign_id=?", (campaign,))
        self.assertEqual(message["status"], "DRAFT_INCOMPLETE")
        self.assertIn("first_name", json.loads(message["missing_variables_json"]))
        self.assertNotIn("{{", message["body"])
        self.engine.update_draft(campaign, message["id"], subject="Hello Sam", body="Club One: complete")
        self.assertEqual(self.engine.send_test(campaign)["recipient"], "mine@example.test")
        self.assertEqual({x["recipient"] for x in self.email.sent}, {"mine@example.test"})

    def test_manual_research_and_contact_commands_backing_methods(self):
        source = Path(self.temp.name) / "research.csv"
        source.write_text("Company,Website\nClub One,https://club.example\n", encoding="utf-8")
        campaign = self.engine.create_campaign(self.config())
        self.engine.import_existing_research(campaign, str(source))
        self.engine.edit_research(campaign, "Club One", field_name="Number of Holes", value="18", status="PROVIDED", note="From operator")
        contact_id = self.engine.add_contact(campaign, "Club One", name="Sam Manager", role="GM", email="sam@club.example")
        self.engine.edit_contact(campaign, contact_id, role="General Manager")
        shown = self.engine.show_research(campaign, "Club One")
        self.assertTrue(any(x["field_name"] == "Number of Holes" and x["status"] == "PROVIDED" for x in shown["research"]))
        self.assertEqual(shown["contacts"][0]["business_email"], "sam@club.example")

    def test_smtp_provider_enforces_only_campaign_test_recipient(self):
        class SMTP:
            sent = []
            def __init__(self, *_args, **_kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def login(self, *_args): pass
            def send_message(self, msg): self.sent.append(msg)
        env = {"SMTP_HOST": "smtp.test", "SMTP_USERNAME": "me", "SMTP_PASSWORD": "secret", "TEST_ONLY_MODE": "true"}
        with patch.dict(os.environ, env, clear=False), patch("app.integrations.email.smtplib.SMTP_SSL", SMTP):
            provider = SMTPTestEmailProvider()
            with self.assertRaises(TestOnlyEmailError):
                provider.send_email(sender="me@test", recipient="lead@example.test", subject="x", body="x", live=False, metadata={"approved_test_recipient": "mine@example.test"})
            result = provider.send_email(sender="me@test", recipient="mine@example.test", subject="Hello", body="Body", live=False, metadata={"campaign_id": "cmp", "approved_test_recipient": "mine@example.test", "campaign_recipient": False})
        self.assertEqual(result["status"], "sent")
        self.assertEqual(SMTP.sent[0]["Subject"], "Hello")
        self.assertEqual(SMTP.sent[0].get_content().strip(), "Body")
        self.assertEqual(SMTP.sent[0]["X-Outreach-Test-Only"], "true")

    def test_feishu_provider_contract_is_env_backed_test_only(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def read(self): return b'{"StatusCode":0}'
        with patch.dict(os.environ, {"FEISHU_TEST_ONLY_MODE": "true", "FEISHU_TEST_WEBHOOK_URL": "https://example.test/hook"}, clear=False), patch("app.integrations.feishu.request.urlopen", return_value=Response()) as sent:
            result = FeishuWebhookProvider().send({"target": "env:FEISHU_TEST_WEBHOOK_URL"}, "test_send", {"campaign": "cmp"})
        self.assertTrue(result["test_only"])
        self.assertEqual(sent.call_count, 1)
        with self.assertRaises(Exception):
            FeishuWebhookProvider().send({"target": "https://not-allowed"}, "x", {})

    def test_inbox_match_and_no_ai_human_review(self):
        campaign = self.engine.create_campaign(self.config())
        # The mailer adapter's matching predicate cannot promote unrelated mail.
        msg = EmailMessage(); msg["In-Reply-To"] = "<test-message@local>"; msg["To"] = "mine@example.test"
        from app.integrations.inbox import IMAPTestInboxProvider
        self.assertTrue(IMAPTestInboxProvider.belongs_to_campaign(msg, known_message_ids={"<test-message@local>"}, test_email="mine@example.test"))
        unrelated = EmailMessage(); unrelated["To"] = "elsewhere@example.test"
        self.assertFalse(IMAPTestInboxProvider.belongs_to_campaign(unrelated, known_message_ids={"<test-message@local>"}, test_email="mine@example.test"))
        result = self.engine.process_inbound(campaign, InboundMessage("manual-review", "person@example.test", "Re", "Thanks, maybe later"))
        self.assertEqual(result["intent"], "OTHER_HUMAN_REPLY")  # Fake classifier in this test fixture.
        legacy = LegacyReplyMonitorTool().message_gate(subject="Automatic reply", from_email="person@example.test", reply_text="Out of office")
        self.assertIsNotNone(legacy)

    def test_tracking_redirect_persists_click_and_unknown_is_404(self):
        campaign = self.engine.create_campaign(self.config())
        tracking = TrackingService(self.db, "http://127.0.0.1:0")
        link = tracking.create_link(campaign, "https://destination.example/path?x=1")
        handler_type = make_tracking_handler(str(self.db.path))

        def run(path: str):
            handler = handler_type.__new__(handler_type)
            handler.path = path
            handler.headers = {"User-Agent": "phase2b-test"}
            captured: dict[str, object] = {}
            handler.send_response = lambda code: captured.setdefault("code", code)
            handler.send_header = lambda key, value: captured.setdefault("headers", {}).update({key: value})  # type: ignore[union-attr]
            handler.end_headers = lambda: captured.setdefault("ended", True)
            handler.send_error = lambda code: captured.setdefault("error", code)
            handler.do_GET()
            return captured

        redirect = run("/c/" + link["id"])
        self.assertEqual(redirect["code"], 302)
        self.assertIn("utm_campaign", redirect["headers"]["Location"])  # type: ignore[index]
        self.assertEqual(run("/c/does-not-exist")["error"], 404)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM tracking_clicks")["n"], 1)

    def test_customer_send_is_hard_blocked_even_live_send_true(self):
        # Reach approval via the hermetic fake mailer, then swap in a credentialed-shaped provider.
        template = self.engine.add_template("Simple", "Hi {company_name}", "Hi {contact_name}")
        campaign = self.engine.create_campaign(self.config(template_id=template[0], template_version=template[1]), live_send=True)
        source = Path(self.temp.name) / "research.csv"
        source.write_text("Company,Website,Contact,Email,Business Type\nClub One,https://club.example,Sam,sam@club.example,Golf Course\n", encoding="utf-8")
        self.engine.import_existing_research(campaign, str(source)); self.engine.generate(campaign); self.engine.send_test(campaign); self.engine.approve(campaign)
        self.engine.email = _RealButNoNetwork()
        with self.assertRaisesRegex(RuntimeError, "hard-blocks customer/lead"):
            self.engine.start(campaign)

