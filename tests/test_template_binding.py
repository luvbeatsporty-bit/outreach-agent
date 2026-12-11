from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig
from app.production import ProductionSafetyError
from app.providers import FakeEmailProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class CampaignTemplateBindingTest(unittest.TestCase):
    """Regression coverage for explicit Campaign template assignment."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "template-binding.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider())
        self.sender_id = self.engine.add_email_account("Template Sender", "fake", "sender@example.test")
        self.template_id, self.version = self.engine.add_template(
            "UK Golf Course Test Template",
            "On-Course Demo for {{company_name}}?",
            "Hi {{first_name}},\n\nCould we arrange an on-course demo for {{company_name}}?",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def campaign(self, name: str, *, assigned: bool = False) -> str:
        return self.engine.create_campaign(CampaignConfig(
            name=name,
            customer_type="Golf Course",
            icp_description="Official golf courses",
            country="United Kingdom",
            admin_level_1=["England"],
            sender_account_id=self.sender_id,
            email_mode="USER_TEMPLATE",
            template_id=self.template_id if assigned else None,
            template_version=self.version if assigned else None,
        ))

    def import_qualified_lead(self, campaign_id: str, *, company: str = "Croydon Fairways Golf Club") -> str:
        csv_path = Path(self.temp.name) / f"{campaign_id}.csv"
        csv_path.write_text(
            "Company,Website,Country,Region / City,Business Type,Contact,Email\n"
            f"{company},https://croydon.example,United Kingdom,England / London,Golf Course,Emily Jones,emily@croydon.example\n",
            encoding="utf-8",
        )
        self.engine.import_existing_research(campaign_id, str(csv_path))
        row = self.db.fetchone("SELECT company_id FROM campaign_contacts WHERE campaign_id=?", (campaign_id,))
        return str(row["company_id"])

    def test_library_template_is_not_campaign_ready_until_explicitly_assigned(self) -> None:
        campaign = self.campaign("Unassigned")
        self.assertTrue(self.engine.list_templates())
        self.assertIsNone(self.engine.resolve_active_campaign_template(campaign))
        readiness = self.engine.production_readiness(campaign)
        self.assertFalse(readiness["checks"]["templates_complete"])
        self.assertIn("TEMPLATE_REQUIRED", readiness["reasons"])

        assigned = self.engine.assign_campaign_template(campaign, self.template_id, self.version)
        self.assertTrue(assigned["changed"])
        self.assertEqual((assigned["template_id"], assigned["template_version"]), (self.template_id, self.version))
        stored = self.db.fetchone("SELECT config_json FROM campaigns WHERE id=?", (campaign,))
        config = json.loads(stored["config_json"])
        self.assertEqual((config["template_id"], config["template_version"]), (self.template_id, self.version))
        snapshot = self.db.fetchone("SELECT config_json FROM campaign_config_snapshots WHERE campaign_id=? ORDER BY id DESC LIMIT 1", (campaign,))
        self.assertEqual(json.loads(snapshot["config_json"])["template_id"], self.template_id)
        self.assertTrue(self.engine.production_readiness(campaign)["checks"]["templates_complete"])

    def test_assignment_enables_draft_and_renders_campaign_specific_snapshot(self) -> None:
        campaign = self.campaign("UK Golf Courses Test")
        company = self.import_qualified_lead(campaign)
        with self.assertRaisesRegex(ValueError, "usable active Campaign template"):
            self.engine.create_draft(campaign, company)

        self.engine.assign_campaign_template(campaign, self.template_id, self.version)
        draft = self.engine.create_draft(campaign, company)
        self.assertEqual(draft["subject"], "On-Course Demo for Croydon Fairways Golf Club?")
        self.assertIn("Hi Emily", draft["body"])
        self.assertIn("Croydon Fairways Golf Club", draft["body"])
        stored = self.db.fetchone("SELECT template_id,template_version,subject,body FROM outbound_messages WHERE id=?", (draft["id"],))
        self.assertEqual((stored["template_id"], stored["template_version"]), (self.template_id, self.version))

    def test_templates_complete_means_template_resolver_only_not_draft_completeness(self) -> None:
        campaign = self.campaign("Exact readiness", assigned=True)
        self.db.execute(
            "INSERT INTO outbound_messages(id,campaign_id,recipient_email,subject,body,message_kind,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("out-incomplete", campaign, "incomplete@example.test", "Incomplete", "Incomplete", "first_touch", "DRAFT_INCOMPLETE", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        readiness = self.engine.production_readiness(campaign)
        self.assertTrue(readiness["checks"]["templates_complete"])
        self.assertFalse(readiness["checks"]["drafts_complete"])
        self.assertIn("DRAFT_INCOMPLETE", readiness["reasons"])
        with self.assertRaisesRegex(ProductionSafetyError, "DRAFT_INCOMPLETE"):
            self.engine.build_production_queue(campaign)

    def test_assignment_is_campaign_scoped_and_existing_draft_snapshot_does_not_change(self) -> None:
        campaign_a = self.campaign("Campaign A", assigned=True)
        campaign_b = self.campaign("Campaign B")
        company_a = self.import_qualified_lead(campaign_a, company="A Golf Club")
        draft = self.engine.create_draft(campaign_a, company_a)
        replacement_id, replacement_version = self.engine.add_template("Replacement", "Replacement for {{company_name}}", "Hello {{first_name}}")
        self.engine.assign_campaign_template(campaign_b, replacement_id, replacement_version)
        self.engine.assign_campaign_template(campaign_a, replacement_id, replacement_version)

        historical = self.db.fetchone("SELECT template_id,template_version,subject FROM outbound_messages WHERE id=?", (draft["id"],))
        self.assertEqual((historical["template_id"], historical["template_version"]), (self.template_id, self.version))
        self.assertEqual(historical["subject"], "On-Course Demo for A Golf Club?")
        self.assertEqual(self.engine.resolve_active_campaign_template(campaign_b)["template_id"], replacement_id)

    def test_invalid_or_removed_assignment_fails_closed_and_invalidates_unsent_review(self) -> None:
        campaign = self.campaign("Lifecycle", assigned=True)
        self.assertTrue(self.engine.production_readiness(campaign)["checks"]["templates_complete"])
        self.db.execute("UPDATE campaigns SET production_approved_at='approved',production_approval_snapshot_json='[]' WHERE id=?", (campaign,))
        self.engine.deactivate_template(self.template_id)
        self.assertIsNone(self.engine.resolve_active_campaign_template(campaign))
        self.assertFalse(self.engine.production_readiness(campaign)["checks"]["templates_complete"])
        self.assertIsNone(self.db.fetchone("SELECT production_approved_at FROM campaigns WHERE id=?", (campaign,))["production_approved_at"])
        with self.assertRaisesRegex(ProductionSafetyError, "TEMPLATE_REQUIRED"):
            self.engine.build_production_queue(campaign)
        with self.assertRaisesRegex(ValueError, "active, non-deleted"):
            self.engine.assign_campaign_template(campaign, self.template_id, self.version)

    def test_preview_keeps_historical_draft_visible_but_uses_resolver_for_test_availability(self) -> None:
        campaign = self.campaign("Preview lifecycle", assigned=True)
        company = self.import_qualified_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        self.engine.deactivate_template(self.template_id)

        web = LocalWebApp(self.db, engine=self.engine)
        try:
            preview = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertEqual(preview.status, 200)
            self.assertIn("On-Course Demo for Croydon Fairways Golf Club?", preview.body)
            self.assertIn("Campaign template no longer usable.", preview.body)
            self.assertIn("Select Template", preview.body)
            self.assertIn("usable Campaign Template", preview.body)
            self.assertNotIn("Send this Test Email only", preview.body)
        finally:
            web.close()

    def test_web_surfaces_assignment_and_hides_unusable_template_choices(self) -> None:
        campaign = self.campaign("Web Campaign")
        inactive_id, _ = self.engine.add_template("Inactive", "Subject", "Body")
        self.engine.deactivate_template(inactive_id)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            detail = web.handle("GET", f"/campaigns/{campaign}")
            self.assertEqual(detail.status, 200)
            self.assertIn("Outreach Template", detail.body)
            self.assertIn("No outreach template assigned.", detail.body)
            self.assertIn("Select Template", detail.body)
            self.assertIn("Template required", detail.body) if "Croydon" in detail.body else None

            selector = web.handle("GET", f"/campaigns/{campaign}/templates/select")
            self.assertEqual(selector.status, 200)
            self.assertIn("UK Golf Course Test Template", selector.body)
            self.assertNotIn("Inactive", selector.body)
            assigned = web.handle("POST", f"/campaigns/{campaign}/templates/assign", {
                "template_id": self.template_id,
                "template_version": str(self.version),
            })
            self.assertEqual(assigned.status, 303)
            self.assertIn("campaign-template", assigned.headers["Location"])
            updated = web.handle("GET", f"/campaigns/{campaign}")
            self.assertIn("UK Golf Course Test Template", updated.body)
            self.assertIn("Version 1", updated.body)
            self.assertIn("Change Template", updated.body)
        finally:
            web.close()


if __name__ == "__main__":
    unittest.main()
