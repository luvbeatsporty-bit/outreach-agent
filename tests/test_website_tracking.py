from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.factory import create_engine
from app.models import CampaignConfig
from app.tracking import TrackingService
from app.url_utils import merge_tracking_utm, normalize_website_url
from app.web import LocalWebApp


LONDON_SELECTION = [
    {"id": "GB-ENG-LND-LON", "external_code": "GB-ENG-LND-LON", "name": "London", "level": "city"},
]


class WebsiteTrackingTest(unittest.TestCase):
    """Current direct-link behavior plus isolated legacy tracking readability."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "website-tracking.sqlite3")
        self.tracking = TrackingService(self.db, "http://127.0.0.1:8787")
        self.engine = create_engine(self.db)
        self.engine.tracking = self.tracking

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _campaign(self, *, website_id: str | None, template: tuple[str, int], live_send: bool = False) -> str:
        sender = self.engine.add_email_account("Test sender", "fake", "sender@example.test")
        return self.engine.create_campaign(CampaignConfig(
            name="London Golf Course Outreach", customer_type="Golf Course", icp_description="Official golf courses",
            country="United Kingdom", country_code="GB", geography_scope="selected_regions",
            selected_locations=LONDON_SELECTION, cities=["London"], research_mode="upload_existing_research",
            email_mode="USER_TEMPLATE", destination_website_id=website_id, sender_account_id=sender,
            test_email="qa@example.test", template_id=template[0], template_version=template[1], tracking_enabled=True,
        ), live_send=live_send)

    def _import_london_lead(self, campaign_id: str, *, two: bool = False) -> None:
        source = Path(self.temp.name) / "london.csv"
        second = (
            "DEF Golf Club,https://def-golf.example,United Kingdom,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON,Ben Manager,General Manager,ben@def-golf.example,Golf Course\n"
            if two else ""
        )
        source.write_text(
            "Company,Official Website,Country,Admin Level 1,Admin Level 1 Code,Admin Level 2,Admin Level 2 Code,City,City Code,Contact Name,Contact Role,Email,Business Type\n"
            "ABC Golf Club,https://abc-golf.example,United Kingdom,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON,Ada Manager,General Manager,ada@abc-golf.example,Golf Course\n"
            + second
        )
        self.engine.import_existing_research(campaign_id, str(source))

    def test_url_normalization_and_legacy_utm_helper_remain_safe(self):
        self.assertEqual(normalize_website_url("mycompany.com"), "https://mycompany.com/")
        self.assertIn("utm_campaign=uk-london-golf-course", merge_tracking_utm(
            "https://mycompany.com/product?lang=en#pricing", campaign_slug="uk-london-golf-course",
            template_id="intro", template_version=3,
        ))
        for invalid in ("javascript:alert(1)", "file:///tmp/a", "data:text/plain,hi", "https://user:pass@example.com"):
            with self.assertRaises(ValueError, msg=invalid):
                normalize_website_url(invalid)

    def test_new_drafts_render_direct_destination_without_new_tracking_records(self):
        website_id = self.engine.add_website("Main Company Website", "example.org?lang=en")
        template = self.engine.add_template("Direct", "Hello {company_name}", "Learn more: {tracking_url}")
        campaign_id = self._campaign(website_id=website_id, template=template)
        self._import_london_lead(campaign_id, two=True)
        self.assertEqual(self.engine.generate(campaign_id)["drafted"], 2)
        drafts = self.engine.preview(campaign_id)
        self.assertEqual(len(drafts), 2)
        self.assertTrue(all("https://example.org/?lang=en" in draft["body"] for draft in drafts))
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM tracking_links WHERE campaign_id=?", (campaign_id,))["n"], 0)
        queue = self.engine.build_production_queue(campaign_id)
        self.assertEqual(len(queue), 2)
        self.assertTrue(all(not row["tracking_reference"] and not row["tracking_url_snapshot"] for row in queue))

    def test_test_send_uses_direct_links_and_creates_no_test_tracking_urls(self):
        website_id = self.engine.add_website("Main", "https://example.org")
        template = self.engine.add_template("Direct", "Hello", "Visit {tracked_website_url}")
        campaign_id = self._campaign(website_id=website_id, template=template)
        self._import_london_lead(campaign_id)
        self.engine.generate(campaign_id)
        result = self.engine.send_test(campaign_id)
        self.assertEqual(result["test_tracking_urls"], [])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM tracking_links WHERE campaign_id=?", (campaign_id,))["n"], 0)

    def test_historical_tracking_link_remains_readable_without_becoming_current_ui(self):
        website_id = self.engine.add_website("Historical", "https://example.org")
        template = self.engine.add_template("Plain", "Hello", "Body")
        campaign_id = self._campaign(website_id=website_id, template=template)
        legacy = self.tracking.create_link(campaign_id, "https://example.org/historical", website_resource_id=website_id, test_or_production="TEST")
        self.assertTrue(self.tracking.click(legacy["id"], "legacy-browser").startswith("https://example.org/historical"))
        self.assertEqual(self.db.fetchone("SELECT click_count FROM tracking_links WHERE id=?", (legacy["id"],))["click_count"], 1)
        app = LocalWebApp(self.db, engine=self.engine)
        try:
            settings = app.handle("GET", "/settings").body
            templates = app.handle("GET", "/templates").body
            wizard = app.handle("GET", "/campaigns/new").body
        finally:
            app.close()
        self.assertNotIn("Tracking Service", settings)
        self.assertIn('id="advanced-destination-websites"', templates)
        self.assertNotIn("Website &amp; Tracking", wizard)
        self.assertNotIn("Automatic Research", wizard)


if __name__ == "__main__":
    unittest.main()
