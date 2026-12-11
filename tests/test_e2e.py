from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import InboundMessage
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.workflow import CampaignEngine, demo_config


class FakeE2ETest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "e2e.sqlite3")
        self.email = FakeEmailProvider()
        self.notifications = FakeNotificationProvider()
        self.engine = CampaignEngine(self.db, email=self.email, notifications=self.notifications)
        sender_id = self.engine.add_email_account("Demo Sender", "fake", "sender@example.com", "env:SMTP_PASSWORD")
        channel_id = self.engine.add_notification_channel("Test and Sales", "fake", "group://sales")
        template = self.engine.add_template("Demo Template", "Hello {company_name}", "Hi {contact_name},\n\nPlease see our direct destination.")
        self.config = demo_config(sender_id, channel_id, template)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def run_to_waiting_reply(self, live_send=False):
        campaign_id = self.engine.create_campaign(self.config, live_send=live_send)
        coverage = self.engine.discover(campaign_id)
        self.assertEqual(coverage["candidate"], 4)
        self.assertEqual(coverage["qualified"], 2)
        self.assertEqual(coverage["excluded"], 1)
        self.assertEqual(coverage["duplicate"], 1)
        self.engine.research_campaign(campaign_id)
        self.assertEqual(self.engine.research_contacts(campaign_id)["found"], 2)
        self.assertEqual(self.engine.generate(campaign_id)["drafted"], 2)
        self.assertEqual(len(self.engine.preview(campaign_id)), 2)
        return campaign_id

    def test_fake_e2e_and_test_mode_isolation(self):
        campaign_id = self.run_to_waiting_reply(live_send=True)
        test_result = self.engine.send_test(campaign_id)
        self.assertEqual(test_result["sent"], 2)
        self.assertEqual(test_result["recipient"], "qa@example.test")
        self.assertFalse(test_result["live"])
        self.assertEqual(test_result["test_tracking_urls"], [])
        self.assertEqual({x["recipient"] for x in self.email.sent}, {"qa@example.test"})
        self.assertEqual(len(self.notifications.sent), 1)
        self.engine.approve(campaign_id)
        live_result = self.engine.start(campaign_id)
        self.assertFalse(live_result["live"])
        self.assertEqual(live_result["sent"], 2)
        sent_recipients = {x["recipient"] for x in self.email.sent if x["metadata"].get("approved")}
        self.assertEqual(sent_recipients, {"alex@pinevalleyresort.example", "alex@oceanlinksclub.example"})
        self.assertEqual(self.engine.campaign(campaign_id)["status"], "WAITING_REPLY")

    def test_reply_gate_auto_bounce_optout_and_human_routes(self):
        campaign_id = self.run_to_waiting_reply()
        self.engine.send_test(campaign_id); self.engine.approve(campaign_id); self.engine.start(campaign_id)
        auto = self.engine.process_inbound(campaign_id, InboundMessage("m-auto", "alex@pinevalleyresort.example", "Automatic reply", "Out of office until Monday"))
        self.assertEqual(auto["status"], "AUTO_REPLY_IGNORED")
        bounce = self.engine.process_inbound(campaign_id, InboundMessage("m-bounce", "alex@oceanlinksclub.example", "Mail delivery failure", "550 user unknown"))
        self.assertEqual(bounce["status"], "BOUNCED")
        interested = self.engine.process_inbound(campaign_id, InboundMessage("m-interest", "alex@pinevalleyresort.example", "Re: Hello", "We are interested, let's schedule a call"))
        self.assertEqual(interested["intent"], "INTERESTED")
        self.assertEqual(len(self.notifications.sent), 1)
        optout = self.engine.process_inbound(campaign_id, InboundMessage("m-optout", "alex@oceanlinksclub.example", "Re: Hello", "Please unsubscribe and do not contact me"))
        self.assertEqual(optout["status"], "suppressed")
        blocked, _ = self.engine.suppression.blocked(campaign_id, "alex@oceanlinksclub.example", "Ocean Links Club")
        self.assertTrue(blocked)
        redirect = self.engine.process_inbound(campaign_id, InboundMessage("m-redirect", "alex@pinevalleyresort.example", "Re: Hello", "Please speak to our facilities manager"))
        self.assertEqual(redirect["intent"], "REDIRECT_CONTACT")
        other = self.engine.process_inbound(campaign_id, InboundMessage("m-other", "alex@pinevalleyresort.example", "Re: Hello", "Thanks for reaching out; maybe later"))
        self.assertEqual(other["intent"], "OTHER_HUMAN_REPLY")
        self.assertEqual(self.engine.create_followups(campaign_id), 2)
        analytics = self.engine.analytics(campaign_id)
        self.assertEqual(analytics["sent"], 2)
        self.assertEqual(analytics["human_replies"], 3)
        self.assertEqual(analytics["interested_replies"], 1)

    def test_suppression_is_checked_before_second_round(self):
        campaign_id = self.run_to_waiting_reply()
        self.engine.send_test(campaign_id); self.engine.approve(campaign_id); self.engine.start(campaign_id)
        self.engine.process_inbound(campaign_id, InboundMessage("m-optout", "alex@pinevalleyresort.example", "Re: Hello", "Stop emailing me"))
        self.assertEqual(self.engine.create_followups(campaign_id), 2)
        result = self.engine.run_followups(campaign_id)
        self.assertEqual(result["held_or_suppressed"], 2)
        status = self.db.fetchone("SELECT status FROM followups WHERE campaign_id=? AND company_id=(SELECT company_id FROM contacts WHERE business_email=?)", (campaign_id, "alex@pinevalleyresort.example"))["status"]
        self.assertEqual(status, "suppressed")

    def test_campaign_no_go_list_applies_only_when_selected(self):
        no_go_id = self.engine.add_no_go_list("Campaign-specific blocks", "campaign")
        self.engine.add_no_go_entry(no_go_id, "DOMAIN", "pinevalleyresort.example", "existing customer")

        # A Campaign that does not select this list is unaffected.
        unselected_campaign = self.run_to_waiting_reply()
        self.assertEqual(len(self.engine.preview(unselected_campaign)), 2)

        # A selected No-Go list is a Draft eligibility safety gate. It prevents
        # the blocked lead from entering a Draft/send lifecycle at all rather
        # than letting a Draft be created and relying on a later send-time skip.
        self.config.no_go_list_ids = [no_go_id]
        selected_campaign = self.engine.create_campaign(self.config)
        self.engine.discover(selected_campaign)
        self.engine.research_campaign(selected_campaign)
        self.engine.research_contacts(selected_campaign)
        self.assertEqual(self.engine.generate(selected_campaign)["drafted"], 1)
        drafts = self.engine.preview(selected_campaign)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["recipient_email"], "alex@oceanlinksclub.example")

    def test_real_live_send_is_fail_closed_without_tracking_configuration(self):
        campaign_id = self.run_to_waiting_reply(live_send=True)
        self.engine.send_test(campaign_id); self.engine.approve(campaign_id)
        import os
        previous = os.environ.get("LIVE_SEND")
        os.environ["LIVE_SEND"] = "true"
        try:
            with self.assertRaises(RuntimeError):
                self.engine.start(campaign_id)
        finally:
            if previous is None:
                os.environ.pop("LIVE_SEND", None)
            else:
                os.environ["LIVE_SEND"] = previous
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM tracking_links WHERE campaign_id=?", (campaign_id,))["n"], 0)
        drafts = self.engine.preview(campaign_id)
        self.assertTrue(all("tracking" not in draft["body"].lower() for draft in drafts))



if __name__ == "__main__":
    unittest.main()
