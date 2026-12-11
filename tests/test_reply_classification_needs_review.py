from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import InboundMessage
from app.no_ai import DeterministicReplyClassifier
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine, demo_config


class ReplyClassificationNeedsReviewTest(unittest.TestCase):
    """Phase 9 safety tests using only local deterministic providers."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "reply-classification.sqlite3")
        self.email = FakeEmailProvider()
        self.engine = CampaignEngine(
            self.db,
            email=self.email,
            notifications=FakeNotificationProvider(),
            classifier=DeterministicReplyClassifier(),
        )
        sender_id = self.engine.add_email_account("Demo", "fake", "sender@example.test")
        channel_id = self.engine.add_notification_channel("Sales", "fake", "group://sales")
        template = self.engine.add_template("Reply Template", "Hello", "Hi {{first_name}}")
        self.campaign_id = self.engine.create_campaign(demo_config(sender_id, channel_id, template))

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _category(self, message_id: str) -> str:
        row = self.db.fetchone("SELECT category FROM reply_classifications WHERE inbound_message_id=?", (message_id,))
        self.assertIsNotNone(row)
        return str(row["category"])

    def test_deterministic_categories_suppress_opt_out_and_never_send(self) -> None:
        before_sends = len(self.email.sent)
        auto = self.engine.process_inbound(
            self.campaign_id,
            InboundMessage("reply-auto", "auto@example.test", "Automatic reply", "Out of office until Monday"),
        )
        bounce = self.engine.process_inbound(
            self.campaign_id,
            InboundMessage("reply-bounce", "mailer-daemon@example.test", "Mail delivery failure", "550 user unknown"),
        )
        opt_out = self.engine.process_inbound(
            self.campaign_id,
            InboundMessage("reply-opt-out", "remove@example.test", "Re: Hello", "Please unsubscribe and remove me."),
        )

        self.assertEqual(auto["status"], "AUTO_REPLY_IGNORED")
        self.assertEqual(bounce["status"], "BOUNCED")
        self.assertEqual(opt_out["status"], "suppressed")
        self.assertEqual(self._category("reply-auto"), "AUTO_REPLY")
        self.assertEqual(self._category("reply-bounce"), "INVALID_MAILBOX")
        self.assertEqual(self._category("reply-opt-out"), "UNSUBSCRIBE")
        blocked, _ = self.engine.suppression.blocked(self.campaign_id, "remove@example.test", "", [])
        self.assertTrue(blocked)
        self.assertEqual(len(self.email.sent), before_sends)

    def test_ambiguous_and_forwarded_replies_require_review_without_contact_creation(self) -> None:
        before_contacts = self.db.fetchone("SELECT COUNT(*) AS n FROM contacts")["n"]
        ambiguous = self.engine.process_inbound(
            self.campaign_id,
            InboundMessage("reply-ambiguous", "person@example.test", "Re: Hello", "Thanks for reaching out; perhaps another time."),
        )
        redirect = self.engine.process_inbound(
            self.campaign_id,
            InboundMessage(
                "reply-redirect",
                "person@example.test",
                "Re: Hello",
                "Please contact Jamie Lee at jamie.lee@example.test instead.",
            ),
        )

        self.assertEqual(ambiguous["intent"], "NEEDS_REVIEW")
        self.assertEqual(redirect["intent"], "REDIRECT_CONTACT")
        self.assertEqual(self._category("reply-ambiguous"), "NEEDS_REVIEW")
        self.assertEqual(self._category("reply-redirect"), "FORWARDED_NEW_CONTACT")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM contacts")["n"], before_contacts)
        audit = self.db.fetchone("SELECT COUNT(*) AS n FROM audit_logs WHERE event_type='New Contact Candidate Needs Review'")
        self.assertEqual(audit["n"], 1)

        page = LocalWebApp(self.db, engine=self.engine).replies_page()
        self.assertIn("Needs Review", page)
        self.assertIn("Forwarded / New Contact", page)
        self.assertNotIn("jamie.lee@example.test</a>", page)


if __name__ == "__main__":
    unittest.main()
