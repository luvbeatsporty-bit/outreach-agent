from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.web import LocalWebApp
from app.models import CampaignConfig


class ProductSimplificationPhase1Test(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase1.sqlite3")
        self.web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def test_primary_and_secondary_navigation_are_separated(self) -> None:
        page = self.web.handle("GET", "/").body
        primary = page.split('aria-label="Primary navigation"', 1)[1].split("</nav>", 1)[0]
        secondary = page.split('aria-label="Secondary navigation"', 1)[1].split("</nav>", 1)[0]
        for label in ("Home", "Campaigns", "Leads", "Templates", "Replies", "Analytics"):
            self.assertIn(f">{label}<", primary)
        for label in ("Settings", "Guide"):
            self.assertIn(f">{label}<", secondary)
        self.assertNotIn("Human Review", primary)

    def test_home_quick_start_uses_truthful_local_capability_labels(self) -> None:
        page = self.web.handle("GET", "/").body
        self.assertIn("Getting Started", page)
        for step in ("Connect Gmail", "Create Campaign", "Get Leads", "Choose Template", "Review", "Send Test", "Send Campaign", "Handle Replies"):
            self.assertIn(step, page)
        self.assertIn("Upload research results from Excel/CSV or add leads manually.", page)
        self.assertNotIn("Automatic Research", page)
        self.assertNotIn("Tavily", page)
        self.assertIn("Pilot Required", page)
        self.assertNotIn("SQLite", page)
        self.assertNotIn("credential reference", page)

    def test_guide_and_contextual_review_routes_are_available(self) -> None:
        guide = self.web.handle("GET", "/guide")
        self.assertEqual(guide.status, 200)
        for text in ("Quick Start", "Connect Gmail", "Choose Template", "Review", "Go to Handle Replies", "Leads → Needs Review"):
            self.assertIn(text, guide.body)
        replies = self.web.handle("GET", "/replies").body
        self.assertIn('id="needs-review"', replies)
        self.assertIn("Needs Review", replies)

    def test_leads_and_templates_have_simple_primary_entries(self) -> None:
        campaign = self.web.engine.create_campaign(CampaignConfig(name="Phase 1", country="United States", customer_type="Golf Course", icp_description="Test"))
        leads = self.web.handle("GET", f"/leads?campaign={campaign}").body
        for label in ("Existing Leads", "Qualified", "Needs Review", "Excluded", "Upload Research Results", "Add Manually", "How to Research Leads"):
            self.assertIn(label, leads)
        self.assertNotIn("Automatic Research", leads)
        self.assertNotIn("Upload Leads", leads)
        templates = self.web.handle("GET", "/templates").body
        self.assertLess(templates.index("Upload Template"), templates.index("Create Manually"))

    def test_legacy_human_review_route_is_retained_but_not_in_navigation(self) -> None:
        legacy = self.web.handle("GET", "/human-review")
        self.assertEqual(legacy.status, 200)
        self.assertIn("Advanced Human Review", legacy.body)
        self.assertNotIn('href="/human-review"', self.web.handle("GET", "/").body)


if __name__ == "__main__":
    unittest.main()
