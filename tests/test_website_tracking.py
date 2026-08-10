from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from app.db import Database
from app.factory import create_engine
from app.models import CampaignConfig
from app.tracking import TrackingService
from app.tracking_server import make_tracking_handler
from app.url_utils import merge_tracking_utm, normalize_website_url
from app.web import LocalWebApp


LONDON_SELECTION = [
    {"id": "GB-ENG-LND-LON", "external_code": "GB-ENG-LND-LON", "name": "London", "level": "city"},
]


class WebsiteTrackingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "website-tracking.sqlite3")
        self.tracking = TrackingService(self.db, "http://127.0.0.1:8787")
        self.engine = create_engine(self.db)
        self.engine.tracking = self.tracking

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _campaign(self, *, website_id: str | None, template: tuple[str, int] | None = None, live_send: bool = False) -> str:
        sender = self.engine.add_email_account("Test sender", "fake", "sender@example.test")
        config = CampaignConfig(
            name="London Golf Course Outreach", customer_type="Golf Course", icp_description="Official golf courses",
            country="United Kingdom", country_code="GB", geography_scope="selected_regions",
            selected_locations=LONDON_SELECTION, cities=["London"], research_mode="upload_existing_research",
            email_mode="USER_TEMPLATE", destination_website_id=website_id, sender_account_id=sender,
            test_email="qa@example.test", template_id=template[0] if template else None,
            template_version=template[1] if template else None, tracking_enabled=True,
        )
        return self.engine.create_campaign(config, live_send=live_send)

    def _import_london_lead(self, campaign_id: str) -> None:
        source = Path(self.temp.name) / "london.csv"
        source.write_text(
            "Company,Official Website,Country,Admin Level 1,Admin Level 1 Code,Admin Level 2,Admin Level 2 Code,City,City Code,Contact Name,Contact Role,Email\n"
            "ABC Golf Club,https://abc-golf.example,United Kingdom,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON,Ada Manager,General Manager,ada@abc-golf.example\n"
        )
        self.engine.import_existing_research(campaign_id, str(source))

    def test_url_normalization_and_safe_utm_merge(self):
        self.assertEqual(normalize_website_url("mycompany.com"), "https://mycompany.com/")
        self.assertEqual(
            merge_tracking_utm("https://mycompany.com/product?lang=en#pricing", campaign_slug="uk-london-golf-course", template_id="intro", template_version=3),
            "https://mycompany.com/product?lang=en&utm_source=outreach_agent&utm_medium=email&utm_campaign=uk-london-golf-course&utm_content=template-intro-v3#pricing",
        )
        for invalid in ("javascript:alert(1)", "file:///tmp/a", "data:text/plain,hi", "https://user:pass@example.com"):
            with self.assertRaises(ValueError, msg=invalid):
                normalize_website_url(invalid)

    def test_campaign_slug_and_tracking_attribution_are_opaque(self):
        website_id = self.engine.add_website("Main Company Website", "example.org?lang=en")
        template = self.engine.add_template("Tracked", "Hello {company_name}", "Learn more: {tracking_url}")
        campaign_id = self._campaign(website_id=website_id, template=template)
        self.assertEqual(self.engine.campaign(campaign_id)["config"]["campaign_slug"], "uk-london-golf-course")
        self._import_london_lead(campaign_id)
        self.assertEqual(self.engine.generate(campaign_id)["drafted"], 1)
        link = dict(self.db.fetchone("SELECT * FROM tracking_links WHERE campaign_id=? AND test_or_production='PRODUCTION'", (campaign_id,)))
        self.assertTrue(link["tracking_url"].startswith("http://127.0.0.1:8787/t/"))
        self.assertEqual(link["tracking_token"], link["id"])
        self.assertNotIn("ada@abc-golf.example", link["tracking_url"])
        self.assertNotIn("ada@abc-golf.example", link["destination_url"])
        self.assertNotIn(link["company_id"], link["destination_url"])
        query = parse_qs(urlsplit(link["destination_url"]).query)
        self.assertEqual(query["utm_source"], ["outreach_agent"])
        self.assertEqual(query["utm_medium"], ["email"])
        self.assertEqual(query["utm_campaign"], ["uk-london-golf-course"])
        self.assertEqual(link["base_destination_url"], "https://example.org/?lang=en")
        self.assertEqual(link["resolved_destination_url"], link["destination_url"])
        self.assertEqual(link["country"], "United Kingdom")
        self.assertEqual(link["admin_level_1"], "England")
        self.assertEqual(link["admin_level_2"], "Greater London")
        self.assertEqual(link["city"], "London")
        self.assertEqual(link["customer_type"], "Golf Course")
        self.assertEqual(link["company_name"], "ABC Golf Club")
        snapshot = json.loads(link["research_snapshot_json"])
        self.assertEqual(snapshot["official_website"], "https://abc-golf.example")
        self.assertEqual(snapshot["contact_role"], "General Manager")

    def test_each_contact_gets_a_distinct_opaque_production_token(self):
        website_id = self.engine.add_website("Main", "https://example.org")
        template = self.engine.add_template("Tracked", "Hello", "Learn more: {tracking_url}")
        campaign_id = self._campaign(website_id=website_id, template=template)
        source = Path(self.temp.name) / "two-london-leads.csv"
        source.write_text(
            "Company,Official Website,Country,Admin Level 1,Admin Level 1 Code,Admin Level 2,Admin Level 2 Code,City,City Code,Contact Name,Contact Role,Email\n"
            "ABC Golf Club,https://abc-golf.example,United Kingdom,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON,Ada Manager,General Manager,ada@abc-golf.example\n"
            "DEF Golf Club,https://def-golf.example,United Kingdom,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON,Ben Manager,General Manager,ben@def-golf.example\n"
        )
        self.engine.import_existing_research(campaign_id, str(source))
        self.assertEqual(self.engine.generate(campaign_id)["drafted"], 2)
        links = [dict(row) for row in self.db.fetchall(
            "SELECT contact_id,tracking_token,tracking_url FROM tracking_links WHERE campaign_id=? AND test_or_production='PRODUCTION' ORDER BY contact_id",
            (campaign_id,),
        )]
        self.assertEqual(len(links), 2)
        self.assertEqual(len({link["contact_id"] for link in links}), 2)
        self.assertEqual(len({link["tracking_token"] for link in links}), 2)
        self.assertEqual(len({link["tracking_url"] for link in links}), 2)
        for link in links:
            self.assertNotIn("@", link["tracking_url"])
            self.assertGreaterEqual(len(link["tracking_token"]), 32)

    def test_repeated_test_clicks_do_not_pollute_production_analytics(self):
        website_id = self.engine.add_website("Main", "https://example.org")
        template = self.engine.add_template("Tracked", "Hello", "Visit {tracked_website_url}")
        campaign_id = self._campaign(website_id=website_id, template=template)
        self._import_london_lead(campaign_id)
        self.engine.generate(campaign_id)
        test = self.engine.send_test(campaign_id)
        self.assertEqual(len(test["test_tracking_urls"]), 1)
        token = test["test_tracking_urls"][0].rsplit("/", 1)[-1]
        first_destination = self.tracking.click(token, "browser-one")
        second_destination = self.tracking.click(token, "browser-two")
        self.assertEqual(first_destination, second_destination)
        test_link = dict(self.db.fetchone("SELECT * FROM tracking_links WHERE id=?", (token,)))
        self.assertEqual(test_link["test_or_production"], "TEST")
        self.assertEqual(test_link["click_count"], 2)
        self.assertTrue(test_link["first_clicked_at"])
        self.assertTrue(test_link["last_clicked_at"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM tracking_click_events WHERE tracking_token_id=? AND event_type='TEST_CLICK'", (token,))["n"], 2)
        analytics = self.engine.analytics(campaign_id)
        self.assertEqual(analytics["production_clicks"], 0)
        self.assertEqual(analytics["production_unique_clickers"], 0)
        self.assertEqual(analytics["test_clicks"], 2)
        self.assertEqual(analytics["test_unique_clickers"], 1)
        self.assertTrue(any(row["admin_level_2"] == "Greater London" and row["city"] == "London" for row in analytics["breakdown"]))

    def test_tracking_server_redirects_current_and_legacy_paths(self):
        class FakeConnection:
            def __init__(self, request: bytes):
                import io
                self.rfile = io.BytesIO(request)
                self.wfile = io.BytesIO()

            def makefile(self, mode: str, *args, **kwargs):
                return self.rfile if "r" in mode else self.wfile

            def sendall(self, data: bytes) -> None:
                self.wfile.write(data)

            def close(self) -> None:
                return None

        campaign_id = self._campaign(website_id=None)
        link = self.tracking.create_link(campaign_id, "https://example.org", campaign_slug="uk-london-golf-course")
        handler_class = make_tracking_handler(str(self.db.path))
        # Exercise the actual BaseHTTPRequestHandler route without opening a TCP
        # port; this remains hermetic in restricted test environments.
        for route in ("t", "c"):
            connection = FakeConnection(
                f"GET /{route}/{link['tracking_token']} HTTP/1.1\r\nHost: localhost\r\nUser-Agent: test-agent\r\n\r\n".encode()
            )
            handler_class(connection, ("127.0.0.1", 12345), object())
            response = connection.wfile.getvalue().decode("iso-8859-1")
            self.assertIn("HTTP/1.0 302 Found", response)
            self.assertIn(f"Location: {link['destination_url']}", response)
            self.assertIn("Cache-Control: no-store", response)

    def test_website_ui_hides_country_mappings_but_legacy_data_remains_readable(self):
        legacy_id = self.engine.add_website("Legacy Website", "https://legacy.example", {"US": "https://legacy.example/us"})
        legacy = self.db.fetchone("SELECT default_url,country_urls_json FROM websites WHERE id=?", (legacy_id,))
        self.assertEqual(legacy["default_url"], "https://legacy.example/")
        self.assertEqual(json.loads(legacy["country_urls_json"])["US"], "https://legacy.example/us")
        app = LocalWebApp(self.db, engine=self.engine)
        self.assertNotIn("Country URLs", app.handle("GET", "/settings").body)
        self.assertNotIn("Country URLs", app.handle("GET", "/campaigns/new").body)
        self.assertIn("Website &amp; Tracking", app.handle("GET", "/campaigns/new").body)
        self.assertIn("Website URL", app.handle("GET", "/settings").body)
        config = CampaignConfig(name="Legacy", customer_type="Golf Course", icp_description="x", country="United States", website_url="https://legacy.example/cli")
        self.assertEqual(self.engine.resolve_destination_url(config), "https://legacy.example/cli")

    def test_no_website_keeps_manual_research_available_but_blocks_tracked_test_send(self):
        template = self.engine.add_template("Needs tracking", "Hello", "Visit {tracking_url}")
        campaign_id = self._campaign(website_id=None, template=template)
        self._import_london_lead(campaign_id)
        self.assertEqual(self.engine.generate(campaign_id), {"drafted": 1, "draft_incomplete": 1})
        draft = self.engine.preview(campaign_id)[0]
        self.assertEqual(draft["status"], "DRAFT_INCOMPLETE")
        self.assertIn("tracking_url", json.loads(draft["missing_variables_json"]))
        with self.assertRaisesRegex(ValueError, "WEBSITE_REQUIRED"):
            self.engine.send_test(campaign_id)

    def test_none_ai_provider_and_production_send_block_remain_unchanged(self):
        import os
        original = os.environ.get("AI_PROVIDER")
        os.environ["AI_PROVIDER"] = "none"
        try:
            engine = create_engine(self.db)
            self.assertEqual(type(engine.search).__name__, "NoAISearchProvider")
        finally:
            if original is None:
                os.environ.pop("AI_PROVIDER", None)
            else:
                os.environ["AI_PROVIDER"] = original
        website_id = self.engine.add_website("Main", "https://example.org")
        template = self.engine.add_template("Tracked", "Hello", "{tracking_url}")
        campaign_id = self._campaign(website_id=website_id, template=template, live_send=True)
        self._import_london_lead(campaign_id)
        self.engine.generate(campaign_id)
        self.engine.send_test(campaign_id)
        self.engine.approve(campaign_id)
        import os
        prior = os.environ.get("LIVE_SEND")
        os.environ["LIVE_SEND"] = "true"
        try:
            with self.assertRaises(RuntimeError):
                self.engine.start(campaign_id)
        finally:
            if prior is None:
                os.environ.pop("LIVE_SEND", None)
            else:
                os.environ["LIVE_SEND"] = prior


if __name__ == "__main__":
    unittest.main()
