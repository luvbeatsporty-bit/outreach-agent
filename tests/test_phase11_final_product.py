from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.models import CampaignConfig
from app.web import LocalWebApp


class Phase11FinalProductTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase11.sqlite3")
        self.web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def test_final_navigation_and_home_copy_are_product_facing(self) -> None:
        page = self.web.handle("GET", "/").body
        primary = page.split('aria-label="Primary navigation"', 1)[1].split("</nav>", 1)[0]
        secondary = page.split('aria-label="Secondary navigation"', 1)[1].split("</nav>", 1)[0]
        self.assertEqual(
            [label for label in ("Home", "Campaigns", "Leads", "Templates", "Replies", "Analytics") if f">{label}<" in primary],
            ["Home", "Campaigns", "Leads", "Templates", "Replies", "Analytics"],
        )
        self.assertIn(">Settings<", secondary)
        self.assertIn(">Guide<", secondary)
        self.assertNotIn("Back to Dashboard", page)
        self.assertNotIn("Human Review", primary)

    def test_settings_surfaces_capability_summary_and_advanced_controls(self) -> None:
        page = self.web.handle("GET", "/settings").body
        for label in ("Gmail", "Sending", "Reply Sync", "Test Recipient", "Production Pilot"):
            self.assertIn(label, page)
        self.assertNotIn("Advanced settings", page)
        for hidden in ("Automatic Research", "Tavily", "AI Provider", "OpenAI API Key", "Tracking Service", "Email Assets", "Test Notifications", "No-Go Lists"):
            self.assertNotIn(hidden, page)
        templates = self.web.handle("GET", "/templates").body
        self.assertIn("Advanced / Assets and Destination Websites", templates)
        self.assertIn("Pilot required", page)
        self.assertIn("Production Pilot", page)

    def test_guide_explains_follow_up_without_automatic_sending(self) -> None:
        page = self.web.handle("GET", "/guide").body
        self.assertIn("Create Follow-up", page)
        self.assertIn("never sends email automatically", page)
        self.assertIn("same safe workflow", page)
        self.assertIn("Replies → Needs Review", page)

    def test_campaign_keeps_follow_up_in_the_normal_workflow(self) -> None:
        campaign_id = self.web.engine.create_campaign(
            CampaignConfig(name="Phase 11", country="United States", customer_type="Golf Course", icp_description="Test")
        )
        page = self.web.handle("GET", f"/campaigns/{campaign_id}").body
        self.assertIn('id="follow-up"', page)
        self.assertIn("Create Follow-up", page)
        self.assertIn("never sends automatically", page)
        self.assertIn("same Template, Draft, Test, Review, and Send safety flow", page)

    def test_get_pages_do_not_start_research_or_send(self) -> None:
        campaign_id = self.web.engine.create_campaign(
            CampaignConfig(name="Phase 11 read only", country="United States", customer_type="Golf Course", icp_description="Test")
        )
        before_jobs = self.db.fetchone("SELECT COUNT(*) AS n FROM research_jobs")['n']
        before_outbound = self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages")['n']
        self.web.handle("GET", f"/campaigns/{campaign_id}")
        self.web.handle("GET", f"/leads?campaign={campaign_id}")
        self.web.handle("GET", "/replies")
        self.web.handle("GET", "/analytics")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM research_jobs")['n'], before_jobs)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages")['n'], before_outbound)


if __name__ == "__main__":
    unittest.main()
