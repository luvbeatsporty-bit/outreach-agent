from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.db import Database, json_dumps, utc_now
from app.models import InboundMessage
from app.providers import FakeEmailProvider, FakeNotificationProvider, FakeReplyClassifier
from app.web import LocalWebApp
from app.workflow import CampaignEngine, demo_config


class RepliesResultCenterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "reply-center.sqlite3")
        self.email = FakeEmailProvider()
        self.notifications = FakeNotificationProvider()
        self.engine = CampaignEngine(
            self.db, email=self.email, notifications=self.notifications, classifier=FakeReplyClassifier()
        )
        self.sender = self.engine.add_email_account("Demo", "fake", "sender@example.test")
        self.channel = self.engine.add_notification_channel("Legacy only", "fake", "group://legacy")
        self.template_a, self.version_a = self.engine.add_template("UK Golf First Outreach — Ewan", "First subject", "Hello")
        self.template_b, self.version_b = self.engine.add_template("UK Golf Follow-up — Demo Reminder", "Follow subject", "Hello again")
        self.campaign = self.engine.create_campaign(demo_config(self.sender, self.channel, (self.template_a, self.version_a)))
        self._seed_context()
        self.web = LocalWebApp(self.db, engine=self.engine)

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def _seed_context(self) -> None:
        now = utc_now()
        self.db.execute(
            "INSERT INTO companies(id,company_name,country,customer_type,created_at) VALUES(?,?,?,?,?)",
            ("company-a", "Croydon Fairways Golf Club", "UK", "Golf Course", now),
        )
        self.db.execute(
            "INSERT INTO contacts(id,company_id,name,business_email,status,email_status,created_at) VALUES(?,?,?,?,?,?,?)",
            ("contact-a", "company-a", "Jason Smith", "jason@example.test", "active", "VALID", now),
        )
        self.db.execute(
            "INSERT INTO campaign_contacts(campaign_id,company_id,contact_id,qualification_status,geography_status,current_state,first_seen_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (self.campaign, "company-a", "contact-a", "qualified", "IN_SCOPE", "WAITING_REPLY", now, now),
        )
        self._outbound("out-first", self.template_a, self.version_a, "UK Golf First Outreach — Ewan", 1, "On-Course Demo?")
        self._outbound("out-follow", self.template_b, self.version_b, "UK Golf Follow-up — Demo Reminder", 2, "Demo reminder")
        self._inbound("reply-first", "out-first", "Interested in a demo", "INTERESTED", received_at="2026-08-01T10:00:00+00:00")
        self._inbound("reply-follow", "out-follow", "No budget until next quarter", "NOT_INTERESTED", received_at="2026-08-02T10:00:00+00:00")

    def _outbound(self, oid: str, template_id: str, version: int, snapshot: str, round_value: int, subject: str) -> None:
        now = utc_now()
        self.db.execute(
            """INSERT INTO outbound_messages(id,campaign_id,company_id,contact_id,sender_account_id,recipient_email,subject,body,template_id,template_version,template_name_snapshot,outreach_round,message_kind,provider_message_id,status,delivery_mode,sent_at,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (oid, self.campaign, "company-a", "contact-a", self.sender, "jason@example.test", subject, "Hello", template_id, version, snapshot, round_value, "OUTREACH", f"<{oid}@mail>", "sent", "PRODUCTION", now, now),
        )

    def _inbound(self, iid: str, outbound_id: str, text: str, category: str, *, received_at: str | None = None, source: str = "automatic", details: dict | None = None) -> None:
        when = received_at or utc_now()
        self.db.execute(
            """INSERT INTO inbound_messages(id,campaign_id,company_id,contact_id,outbound_message_id,sender_email,subject,body,clean_reply_text,headers_json,received_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (iid, self.campaign, "company-a", "contact-a", outbound_id, "jason@example.test", "Re: subject", text, text, "{}", when),
        )
        self.db.execute(
            "INSERT INTO reply_classifications(inbound_message_id,intent,category,details_json,source,created_at) VALUES(?,?,?,?,?,?)",
            (iid, category, category, json_dumps(details or {}), source, when),
        )

    def _post(self, path: str, form: dict[str, str]):
        return self.web._post(path, form, {})

    def test_reply_context_filters_and_template_breakdown_remain_historical(self) -> None:
        page = self.web.replies_page()
        for value in ("Croydon Fairways Golf Club", "Jason Smith", "UK Golf First Outreach — Ewan — v1", "Initial Outreach", "On-Course Demo?", "UK Golf Follow-up — Demo Reminder", "Follow-up Round 2"):
            self.assertIn(value, page)
        first = self.web._reply_records({"template": "UK Golf First Outreach — Ewan|1|1"})
        follow = self.web._reply_records({"template": "UK Golf Follow-up — Demo Reminder|1|2"})
        self.assertEqual([row["id"] for row in first], ["reply-first"])
        self.assertEqual([row["id"] for row in follow], ["reply-follow"])
        self.assertEqual([row["id"] for row in self.web._reply_records({"campaign": self.campaign})], ["reply-follow", "reply-first"])
        self.assertEqual([row["id"] for row in self.web._reply_records({"date_from": "2026-08-02", "date_to": "2026-08-02"})], ["reply-follow"])
        self.assertIn("Reply Results by Sent Email / Template", page)
        self.assertIn("Sent / accepted", page)

    def test_custom_categories_rules_preview_apply_and_manual_safety_are_safe(self) -> None:
        result = self._post("/replies/categories", {"display_name": "No Budget", "description": "Budget delayed", "default_followup_action": "TEMPORARY_EXCLUSION", "temporary_exclusion_days": "30"})
        self.assertIn("Custom+reply+category+added", result.headers["Location"])
        category = self.db.fetchone("SELECT * FROM reply_categories WHERE key='NO_BUDGET'")
        self.assertEqual(category["temporary_exclusion_days"], 30)
        result = self._post("/replies/categories/NO_BUDGET/edit", {"display_name": "Contact Next Quarter", "description": "Retry later", "default_followup_action": "TEMPORARY_EXCLUSION", "temporary_exclusion_days": "60", "display_order": "77"})
        self.assertIn("Reply+category+updated", result.headers["Location"])
        self.assertEqual(self.db.fetchone("SELECT display_name FROM reply_categories WHERE key='NO_BUDGET'")["display_name"], "Contact Next Quarter")
        with self.assertRaises(ValueError):
            self._post("/replies/categories/UNSUBSCRIBE/delete", {})

        self._post("/replies/rules", {"category_key": "NO_BUDGET", "match_any": "no budget", "match_all": "", "exclude": "", "priority": "100", "scope_campaign_id": self.campaign, "scope_template": "UK Golf Follow-up — Demo Reminder|1|2", "scope_outreach_round": "2"})
        rule = self.db.fetchone("SELECT * FROM reply_classification_rules WHERE category_key='NO_BUDGET'")
        page = self.web.replies_page({"rule_preview": rule["id"]})
        self.assertIn("Preview only", page)
        self.assertEqual(self.db.fetchone("SELECT category FROM reply_classifications WHERE inbound_message_id='reply-follow'")["category"], "NOT_INTERESTED")
        applied = self._post(f"/replies/rules/{rule['id']}/apply", {})
        self.assertIn("Applied+rule+to+1+historical", applied.headers["Location"])
        self.assertEqual(self.db.fetchone("SELECT category FROM reply_classifications WHERE inbound_message_id='reply-follow'")["category"], "NO_BUDGET")
        self.assertEqual(self.db.fetchone("SELECT source FROM reply_classifications WHERE inbound_message_id='reply-follow'")["source"], "custom_rule_historical")
        # A historical custom key remains a user-visible result; it must not be
        # collapsed into the legacy Needs Review fallback during projection.
        self.assertEqual([item["id"] for item in self.web._reply_records({"category": "NO_BUDGET"})], ["reply-follow"])
        history = self.db.fetchone("SELECT COUNT(*) AS n FROM reply_classification_history WHERE inbound_message_id='reply-follow'")
        self.assertEqual(history["n"], 1)

        self._inbound("reply-manual", "out-follow", "no budget", "NEEDS_REVIEW")
        self.engine.set_reply_category("reply-manual", "INTERESTED", source="manual")
        self._post(f"/replies/rules/{rule['id']}/apply", {})
        self.assertEqual(self.db.fetchone("SELECT category FROM reply_classifications WHERE inbound_message_id='reply-manual'")["category"], "INTERESTED")
        self._inbound("reply-safe", "out-first", "unsubscribe", "UNSUBSCRIBE", source="system_safety_rule", details={"gate": {"kind": "suppression"}})
        with self.assertRaises(ValueError):
            self.engine.set_reply_category("reply-safe", "INTERESTED", source="manual")
        self.assertEqual([item["id"] for item in self.web._reply_records({"category": "UNSUBSCRIBE"})], ["reply-safe"])

        self._post(f"/replies/rules/{rule['id']}/toggle", {})
        self.assertEqual(self.db.fetchone("SELECT active FROM reply_classification_rules WHERE id=?", (rule["id"],))["active"], 0)
        self._post(f"/replies/rules/{rule['id']}/delete", {})
        self.assertEqual(self.db.fetchone("SELECT active FROM reply_classification_rules WHERE id=?", (rule["id"],))["active"], 0)
        self._post("/replies/categories/NO_BUDGET/delete", {})
        self.assertEqual(self.db.fetchone("SELECT active FROM reply_categories WHERE key='NO_BUDGET'")["active"], 0)

    def test_rules_are_clean_text_deterministic_and_safety_overrides(self) -> None:
        self.db.execute("INSERT INTO reply_categories(key,display_name,description,default_followup_action,exclusion_behavior,display_order,is_system,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", ("DEMO_INTEREST", "Interested in Demo", "", "SALES_ACTION", "FOLLOWUP_ONLY", 70, 0, 1, utc_now(), utc_now()))
        now = utc_now()
        for rid, category, priority, any_terms, all_terms in (
            ("rule-broad", "INTERESTED", 200, ["demo"], []),
            ("rule-specific", "DEMO_INTEREST", 100, ["demo"], ["interested"]),
        ):
            self.db.execute("INSERT INTO reply_classification_rules(id,category_key,match_any_json,match_all_json,exclude_json,priority,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)", (rid, category, json.dumps(any_terms), json.dumps(all_terms), "[]", priority, 1, now, now))
        matches = self.engine._matching_reply_rules(campaign_id=self.campaign, outbound_id="out-first", clean_reply_text="Interested in a demo")
        self.assertEqual([match["id"] for match in matches], ["rule-specific", "rule-broad"])
        self.assertEqual(self.engine._matching_reply_rule(campaign_id=self.campaign, outbound_id="out-first", clean_reply_text="Interested in a demo")["category_key"], "DEMO_INTEREST")
        # Quoted history is removed by the inbound-message cleaning stage before
        # the rule engine runs; classification must use only that clean text.
        self.assertFalse(self.engine._reply_rule_matches(matches[0], campaign_id=self.campaign, outbound_id="out-first", clean_reply_text="Thanks"))

        before_notifications = len(self.notifications.sent)
        self.engine.process_inbound(self.campaign, InboundMessage("reply-live", "jason@example.test", "Re: subject", "Please unsubscribe", headers={"In-Reply-To": "<out-first@mail>"}))
        self.assertEqual(self.db.fetchone("SELECT category FROM reply_classifications WHERE inbound_message_id='reply-live'")["category"], "UNSUBSCRIBE")
        self.assertEqual(len(self.notifications.sent), before_notifications)

    def test_exclusions_keep_semantics_and_temporary_rows_expire(self) -> None:
        self.db.execute("INSERT INTO reply_categories(key,display_name,description,default_followup_action,exclusion_behavior,temporary_exclusion_days,display_order,is_system,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", ("CONTACT_LATER", "Contact Later", "", "TEMPORARY_EXCLUSION", "TEMPORARY_EXCLUSION", 30, 80, 0, 1, utc_now(), utc_now()))
        self._inbound("reply-later", "out-follow", "contact later", "CONTACT_LATER")
        result = self._post("/replies/exclusions", {"campaign": self.campaign, "include_CONTACT_LATER": "1", "name": "Later"})
        self.assertIn("Follow-up+Exclusion+Set+created", result.headers["Location"])
        entry = self.db.fetchone("SELECT exclude_until FROM followup_exclusion_entries WHERE inbound_message_id='reply-later'")
        self.assertIsNotNone(entry["exclude_until"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM suppression_list WHERE value='jason@example.test'")["n"], 0)
        self.db.execute("UPDATE followup_exclusion_entries SET exclude_until=? WHERE inbound_message_id='reply-later'", ((datetime.now(UTC) - timedelta(days=1)).isoformat(),))
        # The follow-up eligibility query must explicitly ignore expired temporary exclusions.
        sql = Path("app/workflow.py").read_text()
        self.assertIn("exclude_until IS NULL OR exclude_until>?", sql)
        page = self.web.replies_page()
        self.assertIn("Contact Later", page)
        self.assertIn("Build Exclusion List", page)
        self.assertNotIn("Feishu", page)
        self.assertNotIn("Test Notifications", page)
        self.assertEqual(len(self.email.sent), 0)


if __name__ == "__main__":
    unittest.main()
