from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig
from app.no_ai import NoAIResearchProvider, NoAISearchProvider
from app.providers import FakeEmailProvider, FakeResearchProvider, FakeSearchProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class _ConfiguredSearchProvider:
    """Hermetic stand-in for a future configured real provider; never invoked."""

    def discover(self, config):
        raise AssertionError("capability inspection must not invoke discovery")


class _ConfiguredResearchProvider:
    """Hermetic stand-in for a future configured real provider; never invoked."""

    def research_company(self, lead, fields, notes):
        raise AssertionError("capability inspection must not invoke enrichment")

    def research_contact(self, lead, role):
        raise AssertionError("capability inspection must not invoke contact research")


class Phase7ResearchCapabilityAuditTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase7.sqlite3")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    @staticmethod
    def config(name: str = "Phase 7 Research") -> CampaignConfig:
        return CampaignConfig(
            name=name,
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United States",
            country_code="US",
            admin_level_1=["California"],
            research_mode="research_workspace",
        )

    def test_none_provider_requires_setup_but_keeps_manual_lead_paths_available(self):
        engine = CampaignEngine(
            self.db,
            search=NoAISearchProvider(),
            research=NoAIResearchProvider(),
            email=FakeEmailProvider(),
        )
        capability = engine.automatic_research_capability()

        self.assertFalse(engine.agent_research_available())
        self.assertEqual(capability["status"], "SETUP_REQUIRED")
        self.assertFalse(capability["ready"])

        campaign = engine.create_campaign(self.config())
        web = LocalWebApp(self.db, engine=engine)
        try:
            page = web.handle("GET", f"/leads?campaign={campaign}")
            self.assertEqual(page.status, 200)
            self.assertIn("Upload Research Results", page.body)
            self.assertIn("Add Manually", page.body)
            self.assertNotIn("Automatic Research", page.body)
        finally:
            web.close()

    def test_fake_provider_is_executable_for_tests_but_not_product_ready(self):
        engine = CampaignEngine(
            self.db,
            search=FakeSearchProvider(),
            research=FakeResearchProvider(),
            email=FakeEmailProvider(),
        )
        capability = engine.automatic_research_capability()

        self.assertTrue(engine.agent_research_available())
        self.assertEqual(capability["status"], "MOCK_ONLY")
        self.assertEqual(capability["label"], "Demo Only")
        self.assertFalse(capability["ready"])

        campaign = engine.create_campaign(self.config("Fake Provider"))
        web = LocalWebApp(self.db, engine=engine)
        try:
            page = web.handle("GET", f"/leads?campaign={campaign}")
            self.assertEqual(page.status, 200)
            self.assertIn("Upload Research Results", page.body)
            self.assertIn("How to Research Leads", page.body)
            self.assertNotIn("Automatic Research", page.body)
            self.assertNotIn("Demo Only", page.body)
        finally:
            web.close()

    def test_configured_protocol_implementations_are_inspected_without_provider_calls(self):
        engine = CampaignEngine(
            self.db,
            search=_ConfiguredSearchProvider(),
            research=_ConfiguredResearchProvider(),
            email=FakeEmailProvider(),
        )

        capability = engine.automatic_research_capability()

        self.assertTrue(engine.agent_research_available())
        self.assertEqual(capability["status"], "READY")
        self.assertTrue(capability["ready"])


if __name__ == "__main__":
    unittest.main()
