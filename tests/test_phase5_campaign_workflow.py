from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig
from app.no_ai import NoAIResearchProvider, NoAISearchProvider
from app.providers import FakeEmailProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class Phase5CampaignWorkflowTest(unittest.TestCase):
    """Hermetic regression coverage for the ordinary Campaign workflow."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase5.sqlite3")
        self.engine = CampaignEngine(
            self.db,
            search=NoAISearchProvider(),
            research=NoAIResearchProvider(),
            email=FakeEmailProvider(),
        )
        self.web = LocalWebApp(self.db, engine=self.engine)

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes: object) -> CampaignConfig:
        values: dict[str, object] = {
            "name": "UK Golf Courses Test",
            "customer_type": "Golf Course",
            "icp_description": "Official golf courses in Greater London",
            "country": "United Kingdom",
            "country_code": "GB",
            "admin_level_1": ["England"],
            "target_recipient_role": "General Manager",
            "include_conditions": ["Commercial facilities"],
            "exclude_conditions": ["Mini golf"],
            "additional_target_notes": "Prefer course operators.",
            "email_mode": "USER_TEMPLATE",
            "email_test_mode": "TEST",
        }
        values.update(changes)
        return CampaignConfig(**values)  # type: ignore[arg-type]

    def campaign(self, **changes: object) -> str:
        return self.engine.create_campaign(self.config(**changes))

    def primary_workflow(self, campaign_id: str) -> str:
        response = self.web.handle("GET", f"/campaigns/{campaign_id}")
        self.assertEqual(response.status, 200)
        self.assertIn('<section id="campaign-workflow">', response.body)
        return response.body.split('<section id="campaign-workflow">', 1)[1].split('<details class="card" id="campaign-advanced">', 1)[0]

    def add_template(self, name: str, subject: str, body: str) -> tuple[str, int]:
        return self.engine.add_template(name, subject, body)

    def test_primary_workflow_has_seven_steps_in_order_and_external_lead_choices(self) -> None:
        campaign_id = self.campaign()
        page = self.primary_workflow(campaign_id)

        labels = ["Target", "Get Leads", "Choose Template", "Prepare Emails", "Review", "Send Test", "Send Campaign"]
        positions = [page.index(f"{number}. {label}") for number, label in enumerate(labels, start=1)]
        self.assertEqual(positions, sorted(positions))
        for anchor in (
            "campaign-target",
            "campaign-get-leads",
            "campaign-template",
            "campaign-prepare-emails",
            "campaign-review",
            "campaign-send-test",
            "campaign-send-campaign",
        ):
            self.assertIn(f'id="{anchor}"', page)

        choices = re.findall(r'<article class="workflow-choice"><h3>([^<]+)</h3>', page)
        self.assertEqual(choices, ["Upload Research Results", "Add Manually"])
        self.assertIn("How to Research Leads", page)
        self.assertNotIn("Automatic Research", page)
        self.assertNotIn('href="/settings#ai-providers"', page)
        self.assertIn(f'action="/campaigns/{campaign_id}/import"', page)
        self.assertIn(f'action="/campaigns/{campaign_id}/manual-add"', page)

    def test_target_and_lead_summary_project_actual_campaign_state(self) -> None:
        campaign_id = self.campaign()
        source = Path(self.temp.name) / "qualified.csv"
        source.write_text(
            "Company,Website,Country,Region / City,Business Type,Contact,Email\n"
            "Ealing Golf Club,https://ealing.example,United Kingdom,England / London,Golf Course,Alex Green,alex@ealing.example\n",
            encoding="utf-8",
        )
        self.engine.import_existing_research(campaign_id, str(source), source_file="qualified.csv")

        page = self.primary_workflow(campaign_id)
        for label in ("Campaign Name", "Country", "Region / City", "Customer Type", "Target Roles", "Include", "Exclude", "No-Go", "Notes"):
            self.assertIn(f"<th>{label}</th>", page)
        self.assertIn("UK Golf Courses Test", page)
        self.assertIn("Ready", page)
        self.assertIn("<b>Total</b><span>1</span>", page)
        # Imported data remains governed by the existing qualification gate;
        # this fixture currently projects as Needs Qualification Review.
        self.assertIn("<b>Qualified</b><span>0</span>", page)
        self.assertIn("<b>Needs Qualification Review</b><span>1</span>", page)
        self.assertIn("<b>Excluded</b><span>0</span>", page)
        self.assertIn(f'href="/leads?campaign={campaign_id}"', page)

    def test_template_name_mapping_readiness_and_selector_are_human_readable(self) -> None:
        mapped_id, mapped_version = self.add_template(
            "UK Golf Course Test Template v2",
            "Hello {{GolfClub}}",
            "Hi {{FirstName}}, welcome to {{GolfClub}}.",
        )
        mapped_campaign = self.campaign(template_id=mapped_id, template_version=mapped_version)
        mapped_page = self.primary_workflow(mapped_campaign)
        self.assertIn("Template:</b> UK Golf Course Test Template v2", mapped_page)
        self.assertIn("Version:</b> Version 1", mapped_page)
        self.assertIn("Variables Ready", mapped_page)
        self.assertIn(f'href="/campaigns/{mapped_campaign}/templates/select"', mapped_page)

        selector = self.web.handle("GET", f"/campaigns/{mapped_campaign}/templates/select")
        self.assertEqual(selector.status, 200)
        self.assertIn("Template Name", selector.body)
        self.assertIn("UK Golf Course Test Template v2", selector.body)
        self.assertIn("Assigned", selector.body)

        unresolved_id, unresolved_version = self.add_template(
            "Needs Mapping Template",
            "Hello {{DecisionMaker}}",
            "Welcome to {{GolfClub}}.",
        )
        unresolved_campaign = self.campaign(
            name="Unresolved Variables",
            template_id=unresolved_id,
            template_version=unresolved_version,
        )
        unresolved_page = self.primary_workflow(unresolved_campaign)
        self.assertIn("Needs Mapping Template", unresolved_page)
        self.assertIn("Needs Variable Mapping", unresolved_page)
        self.assertIn("Template needs variable mapping.", unresolved_page)

    def test_review_shows_sender_verified_recipient_and_pilot_required_without_test_readiness(self) -> None:
        template_id, template_version = self.add_template(
            "Ready Template",
            "Hello {{GolfClub}}",
            "Hi {{FirstName}}.",
        )
        sender_id = self.engine.add_email_account(
            "London Sender",
            "gmail",
            "sender@example.test",
            credential_reference="test-only-credential-reference",
            capabilities={"send": True},
            connection_status={"send": {"ok": True}},
        )
        recipient_id = self.engine.add_test_recipient("QA Owner", "qa-owner@example.test")
        self.db.execute(
            "UPDATE test_recipients SET verification_status='VERIFIED' WHERE id=?",
            (recipient_id,),
        )
        campaign_id = self.campaign(
            template_id=template_id,
            template_version=template_version,
            sender_account_id=sender_id,
            test_recipient_id=recipient_id,
        )
        page = self.primary_workflow(campaign_id)

        self.assertIn("Sender</th><td>Ready", page)
        self.assertIn("Test Recipient</th><td>QA Owner — VERIFIED", page)
        self.assertIn("Production Pilot</th><td>Pilot Required", page)
        self.assertIn("No eligible Draft is available.", page)
        self.assertIn("Production Pilot is required.", page)
        self.assertIn("Sender:</b> London Sender &lt;sender@example.test&gt; — Ready", page)
        self.assertIn("Test Recipient:</b> QA Owner — VERIFIED", page)
        self.assertIn('id="campaign-send-campaign"', page)
        self.assertIn("Pilot Required", page)
        self.assertIn("TEST send remains restricted to the selected verified Test Recipient", page)
        self.assertNotIn("Send this Test Email only", page)

    def test_unverified_test_recipient_never_appears_ready_and_advanced_history_stays_available(self) -> None:
        recipient_id = self.engine.add_test_recipient("Unverified Owner", "unverified@example.test")
        campaign_id = self.campaign(test_recipient_id=recipient_id)
        full_page = self.web.handle("GET", f"/campaigns/{campaign_id}").body
        page = self.primary_workflow(campaign_id)

        self.assertIn("No verified Test Recipient is selected.", page)
        self.assertIn("No verified Test Recipient selected", page)
        self.assertNotIn("Unverified Owner — VERIFIED", page)
        self.assertIn("No active Gmail account with Sending ready is available", full_page)
        for legacy_anchor in (
            "campaign-research",
            "campaign-research-history",
            "campaign-sender",
            "campaign-test-recipient",
            "campaign-destination-website",
            "campaign-drafts",
            "production",
            "campaign-setup",
        ):
            self.assertIn(f'id="{legacy_anchor}"', full_page)
        self.assertIn("Lead Overview", full_page)
        self.assertIn("Research Job History", full_page)

    def test_campaign_get_is_read_only_and_primary_workflow_hides_technical_details(self) -> None:
        campaign_id = self.campaign()
        forbidden = (
            "queue_research_job",
            "create_draft",
            "generate",
            "send_test",
            "send_production",
            "monitor_inbox",
            "sync_test_replies",
            "monitor_production_inbox",
        )
        originals = {name: getattr(self.engine, name) for name in forbidden}

        def fail_if_called(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("Campaign GET must not perform an external or workflow mutation")

        try:
            for name in forbidden:
                setattr(self.engine, name, fail_if_called)
            page = self.primary_workflow(campaign_id)
        finally:
            for name, original in originals.items():
                setattr(self.engine, name, original)

        for technical in (
            "template_id",
            "sender_account_id",
            "credential_reference",
            "asset_id",
            "CID",
            "SMTP host",
            "IMAP host",
            "JSON",
        ):
            self.assertNotIn(technical, page)
        self.assertIn('id="campaign-advanced"', self.web.handle("GET", f"/campaigns/{campaign_id}").body)


if __name__ == "__main__":
    unittest.main()
