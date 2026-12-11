from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import InboundMessage
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.workflow import CampaignEngine, demo_config


class FollowupAnalyticsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "followup.sqlite3")
        self.email = FakeEmailProvider()
        self.engine = CampaignEngine(self.db, email=self.email, notifications=FakeNotificationProvider())
        sender_id = self.engine.add_email_account("Demo Sender", "fake", "sender@example.test")
        channel_id = self.engine.add_notification_channel("Sales", "fake", "group://sales")
        template = self.engine.add_template("Round One", "Hello {company_name}", "Hi {contact_name}, please see {tracking_url}")
        self.config = demo_config(sender_id, channel_id, template)

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _sent_campaign(self) -> str:
        campaign_id = self.engine.create_campaign(self.config)
        coverage = self.engine.discover(campaign_id)
        self.assertEqual(coverage["qualified"], 2)
        self.engine.research_campaign(campaign_id)
        self.assertEqual(self.engine.research_contacts(campaign_id)["found"], 2)
        self.assertEqual(self.engine.generate(campaign_id)["drafted"], 2)
        self.engine.send_test(campaign_id)
        self.engine.approve(campaign_id)
        result = self.engine.start(campaign_id)
        self.assertEqual(result["sent"], 2)
        return campaign_id

    def test_followup_is_a_distinct_normal_campaign_and_excludes_reply_blockers(self) -> None:
        source_id = self._sent_campaign()
        before_send_count = len(self.email.sent)
        pine = self.engine.process_inbound(
            source_id,
            InboundMessage("followup-interested", "alex@pinevalleyresort.example", "Re: Hello", "We are interested; let's schedule a call"),
        )
        self.assertEqual(pine["intent"], "INTERESTED")

        result = self.engine.create_followup_campaign(source_id)
        followup_id = result["campaign_id"]
        self.assertNotEqual(followup_id, source_id)
        self.assertEqual(result["parent_campaign_id"], source_id)
        self.assertEqual(result["round"], 2)
        self.assertEqual(result["eligible_leads"], 1)
        self.assertEqual(result["blocked_leads"], 1)
        self.assertEqual(len(self.email.sent), before_send_count)

        followup = self.engine.campaign(followup_id)
        self.assertEqual(followup["config"]["parent_campaign_id"], source_id)
        self.assertEqual(followup["config"]["outreach_round"], 2)
        copied = self.db.fetchall("SELECT cc.company_id,ct.business_email FROM campaign_contacts cc JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=?", (followup_id,))
        self.assertEqual([row["business_email"] for row in copied], ["alex@oceanlinksclub.example"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=?", (followup_id,))["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=? AND status='sent'", (source_id,))["n"], 2)

    def test_analytics_uses_accepted_sends_and_excludes_auto_reply_from_interested(self) -> None:
        campaign_id = self._sent_campaign()
        self.engine.process_inbound(
            campaign_id,
            InboundMessage("analytics-interested", "alex@pinevalleyresort.example", "Re: Hello", "We are interested; let's schedule a call"),
        )
        auto = self.engine.process_inbound(
            campaign_id,
            InboundMessage("analytics-auto", "alex@oceanlinksclub.example", "Automatic reply", "Out of office until Monday"),
        )
        self.assertEqual(auto["status"], "AUTO_REPLY_IGNORED")
        metrics = self.engine.analytics(campaign_id)
        self.assertEqual(metrics["sent"], 2)
        self.assertEqual(metrics["replies"], 2)
        self.assertEqual(metrics["reply_rate"], 1.0)
        self.assertEqual(metrics["auto_replies"], 1)
        self.assertEqual(metrics["interested_replies"], 1)
        self.assertEqual(metrics["interested_rate"], 1.0)
        self.assertEqual(metrics["delivered"], None)


if __name__ == "__main__":
    unittest.main()
