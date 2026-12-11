from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig
from app.providers import FakeEmailProvider
from app.research_fetch import EmailEvidence, ResearchFetchPolicy, ResearchFetchResult, ResearchLink, ResearchPage
from app.search_provider import STATUS_ERROR, STATUS_OK, WebSearchRequest, WebSearchResponse, WebSearchResult
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class FixtureWebSearch:
    """Hermetic public-search double; it never opens the network."""

    provider_name = "fixture-web-search"

    def __init__(self, urls: list[str], *, ok: bool = True) -> None:
        self.urls = urls
        self.ok = ok
        self.requests: list[WebSearchRequest] = []

    def search(self, request: WebSearchRequest) -> WebSearchResponse:
        self.requests.append(request)
        if not self.ok:
            return WebSearchResponse((), self.provider_name, STATUS_ERROR, "PROVIDER_UNAVAILABLE")
        results = tuple(
            WebSearchResult(f"Search title {index}", url, "Search snippets are never leads.", index, self.provider_name, request.query, "2026-08-24T00:00:00Z")
            for index, url in enumerate(self.urls, start=1)
        )
        return WebSearchResponse(results, self.provider_name, STATUS_OK)


class FixtureWebFetcher:
    """Safe-fetch interface double with a real policy object for readiness."""

    def __init__(self, pages: dict[str, ResearchPage | None]) -> None:
        self.pages = pages
        self.policy = ResearchFetchPolicy(max_response_bytes=4096, max_redirects=1, connect_timeout_seconds=1, read_timeout_seconds=1)
        self.urls: list[str] = []

    def fetch(self, url: str) -> ResearchFetchResult:
        self.urls.append(url)
        page = self.pages.get(url)
        if page is None:
            return ResearchFetchResult(url, url, None, "", error_category="NETWORK_ERROR")
        return ResearchFetchResult(url, url, 200, "text/html", retrieved_at="2026-08-24T00:00:00Z", parsed_page=page)


def page(
    url: str,
    *,
    title: str = "Royal Example Golf Club | Official Site",
    text: str = "Commercial Golf Course in United States California San Diego.",
    emails: tuple[str, ...] = (),
    links: tuple[ResearchLink, ...] = (),
) -> ResearchPage:
    evidence = tuple(EmailEvidence(email, url, "visible_text", "2026-08-24T00:00:00Z", email) for email in emails)
    return ResearchPage(url, title, text, evidence, links, "2026-08-24T00:00:00Z")


class AutomaticWebResearchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "automatic-web.sqlite3")
        self.email = FakeEmailProvider()

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes: object) -> CampaignConfig:
        values: dict[str, object] = {
            "name": "Automatic Web Research",
            "customer_type": "Golf Course",
            "icp_description": "Commercial golf courses",
            "country": "United States",
            "country_code": "US",
            "admin_level_1": ["California"],
            "cities": ["San Diego"],
            "research_mode": "research_workspace",
        }
        values.update(changes)
        return CampaignConfig(**values)

    def engine(self, urls: list[str], pages: dict[str, ResearchPage | None], **config_changes: object) -> tuple[CampaignEngine, str, FixtureWebSearch, FixtureWebFetcher]:
        search = FixtureWebSearch(urls)
        fetcher = FixtureWebFetcher(pages)
        engine = CampaignEngine(self.db, email=self.email, web_search=search, web_fetcher=fetcher)
        campaign = engine.create_campaign(self.config(**config_changes))
        return engine, campaign, search, fetcher

    def company_count(self) -> int:
        return int(self.db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts")["n"])

    def status(self) -> str:
        return str(self.db.fetchone("SELECT qualification_status FROM campaign_contacts")["qualification_status"])

    def test_queries_are_deterministic_bounded_and_reuse_saved_target_brief(self) -> None:
        engine, campaign, search, _ = self.engine([], {}, include_conditions=["private"], target_recipient_role="Head Greenkeeper")
        result = engine.automatic_web_research(campaign)
        self.assertEqual(result["queries"], [
            "Golf Course San Diego Head Greenkeeper",
            "Golf Course California Head Greenkeeper",
            "Golf Course private United States Head Greenkeeper",
        ])
        self.assertEqual(len(search.requests), 3)
        self.assertTrue(all(request.max_results == 5 for request in search.requests))
        self.assertEqual(self.email.sent, [])

    def test_search_snippet_never_persists_when_homepage_safe_fetch_fails(self) -> None:
        engine, campaign, _, fetcher = self.engine(["https://unreachable.example/about"], {})
        result = engine.automatic_web_research(campaign)
        self.assertEqual(fetcher.urls, ["https://unreachable.example/"])
        self.assertEqual(result["fetch_failures"], 1)
        self.assertEqual(self.company_count(), 0)
        self.assertEqual(self.email.sent, [])

    def test_fetches_only_homepage_and_two_explicit_same_site_relevant_pages(self) -> None:
        home = "https://royal.example/"
        contact, team = "https://royal.example/contact", "https://royal.example/team"
        links = (
            ResearchLink(contact, "Contact"), ResearchLink(team, "Our Team"), ResearchLink("https://royal.example/about", "About"),
            ResearchLink("https://other.example/contact", "Contact"), ResearchLink("https://royal.example/news", "News"),
        )
        engine, campaign, _, fetcher = self.engine([home], {home: page(home, links=links), contact: page(contact), team: page(team)})
        result = engine.automatic_web_research(campaign)
        self.assertEqual(fetcher.urls, [home, contact, team])
        self.assertEqual(result["pages_fetched"], 3)

    def test_missing_public_email_stays_needs_review_and_does_not_guess_an_address(self) -> None:
        home = "https://no-email.example/"
        engine, campaign, _, _ = self.engine([home], {home: page(home)})
        result = engine.automatic_web_research(campaign)
        row = self.db.fetchone("SELECT qualification_status,qualification_reason FROM campaign_contacts")
        self.assertEqual(result["no_public_email"], 1)
        self.assertEqual(row["qualification_status"], "needs_review")
        self.assertEqual(row["qualification_reason"], "NO_PUBLIC_EMAIL_EVIDENCE")
        self.assertIsNone(self.db.fetchone("SELECT * FROM contacts"))
        self.assertEqual(self.email.sent, [])

    def test_target_role_without_strict_person_evidence_stays_needs_review(self) -> None:
        home = "https://ambiguous.example/"
        engine, campaign, _, _ = self.engine([home], {home: page(home, emails=("hello@ambiguous.example",))}, target_recipient_role="Head Greenkeeper")
        engine.automatic_web_research(campaign)
        row = self.db.fetchone("SELECT qualification_status,qualification_reason FROM campaign_contacts")
        self.assertEqual(row["qualification_status"], "needs_review")
        self.assertEqual(row["qualification_reason"], "TARGET_ROLE_CONTACT_AMBIGUOUS")
        contact = self.db.fetchone("SELECT name,role,business_email FROM contacts")
        self.assertEqual((contact["name"], contact["role"], contact["business_email"]), ("", "", "hello@ambiguous.example"))

    def test_public_role_contact_and_explicit_business_location_evidence_can_qualify(self) -> None:
        home, team = "https://qualified.example/", "https://qualified.example/team"
        engine, campaign, _, _ = self.engine(
            [home],
            {
                home: page(home, emails=("office@qualified.example",), links=(ResearchLink(team, "Leadership Team"),)),
                team: page(team, title="Royal Example Golf Club Team", text="Jane Doe is Head Greenkeeper. Email jane@qualified.example. Commercial Golf Course in United States California San Diego.", emails=("jane@qualified.example",)),
            },
            target_recipient_role="Head Greenkeeper",
        )
        result = engine.automatic_web_research(campaign)
        self.assertEqual(result["qualified"], 1)
        self.assertEqual(self.status(), "qualified")
        contact = self.db.fetchone("SELECT name,role,business_email FROM contacts")
        self.assertEqual((contact["name"], contact["role"], contact["business_email"]), ("Jane Doe", "Head Greenkeeper", "jane@qualified.example"))

    def test_outside_and_unverified_geography_never_qualify(self) -> None:
        outside, unclear = "https://outside.example/", "https://unclear.example/"
        engine, campaign, _, _ = self.engine(
            [outside, unclear],
            {
                outside: page(outside, title="Outside Golf Club | Official", text="Commercial Golf Course in United States Nevada.", emails=("info@outside.example",)),
                unclear: page(unclear, title="Unclear Golf Club | Official", text="Commercial Golf Course. Contact the club.", emails=("info@unclear.example",)),
            },
        )
        result = engine.automatic_web_research(campaign)
        statuses = {row["company_name"]: row["qualification_status"] for row in self.db.fetchall("SELECT c.company_name,cc.qualification_status FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id")}
        self.assertEqual(result["excluded"], 1)
        self.assertEqual(result["needs_review"], 1)
        self.assertEqual(set(statuses.values()), {"excluded", "needs_review"})

    def test_company_domain_email_and_selected_no_go_are_checked_before_persistence(self) -> None:
        cases = [
            ("company", "Blocked Golf Club", "https://company-block.example/", "info@company-block.example"),
            ("domain", "Domain Golf Club", "https://domain-block.example/", "info@domain-block.example"),
            ("email", "Email Golf Club", "https://email-block.example/", "blocked@example.test"),
            ("selected", "Selected Golf Club", "https://selected-block.example/", "info@selected-block.example"),
        ]
        for kind, name, home, email in cases:
            with self.subTest(kind=kind):
                local = Database(Path(self.temp.name) / f"{kind}.sqlite3")
                try:
                    search, fetcher = FixtureWebSearch([home]), FixtureWebFetcher({home: page(home, title=f"{name} | Official", emails=(email,))})
                    engine = CampaignEngine(local, email=FakeEmailProvider(), web_search=search, web_fetcher=fetcher)
                    if kind == "selected":
                        list_id = engine.add_no_go_list("Campaign no-go")
                        engine.add_no_go_entry(list_id, "COMPANY", name, "selected")
                        config = self.config(name=f"No-go {kind}", no_go_list_ids=[list_id])
                    else:
                        config = self.config(name=f"No-go {kind}")
                    campaign = engine.create_campaign(config)
                    if kind == "company":
                        engine.suppression.add("global", "COMPANY", name, "global")
                    elif kind == "domain":
                        engine.suppression.add("global", "DOMAIN", "domain-block.example", "global")
                    elif kind == "email":
                        engine.suppression.add("global", "EMAIL", email, "global")
                    result = engine.automatic_web_research(campaign)
                    self.assertEqual(result["suppressed"], 1)
                    self.assertEqual(int(local.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts")["n"]), 0)
                    self.assertEqual(int(local.fetchone("SELECT COUNT(*) AS n FROM research_observations")["n"]), 0)
                finally:
                    local.close()

    def test_identity_conflict_is_not_silently_merged(self) -> None:
        home = "https://shared-domain.example/"
        search = FixtureWebSearch([home])
        fetcher = FixtureWebFetcher({home: page(home, title="First Golf Club | Official", emails=("info@shared-domain.example",))})
        engine = CampaignEngine(self.db, email=self.email, web_search=search, web_fetcher=fetcher)
        campaign = engine.create_campaign(self.config())
        engine.automatic_web_research(campaign)
        fetcher.pages[home] = page(home, title="Second Golf Club | Official", emails=("info@shared-domain.example",))
        result = engine.automatic_web_research(campaign)
        self.assertEqual(self.company_count(), 1)
        self.assertEqual(result["identity_conflicts"], 1)
        self.assertEqual(int(self.db.fetchone("SELECT COUNT(*) AS n FROM identity_conflicts")["n"]), 1)

    def test_durable_queued_job_completes_with_summary_and_no_raw_traceback(self) -> None:
        home = "https://job.example/"
        engine, campaign, _, _ = self.engine([home], {home: page(home, emails=("info@job.example",))})
        job_id = engine.queue_research_job(campaign, "WEB_RESEARCH")
        self.assertEqual(self.db.fetchone("SELECT status FROM research_jobs WHERE id=?", (job_id,))["status"], "QUEUED")
        result = engine.automatic_web_research(campaign, job_id=job_id)
        job = self.db.fetchone("SELECT status,error,details_json FROM research_jobs WHERE id=?", (job_id,))
        self.assertEqual(job["status"], "COMPLETED")
        self.assertIsNone(job["error"])
        self.assertEqual(json.loads(job["details_json"])["companies_found"], result["companies_found"])
        self.assertNotIn("Traceback", str(job["error"] or ""))

    def test_ready_workspace_uses_external_research_upload_without_provider_action(self) -> None:
        home = "https://ui.example/"
        engine, campaign, _, _ = self.engine([home], {home: page(home, emails=("info@ui.example",))}, target_recipient_role="Head Greenkeeper")
        web = LocalWebApp(self.db, engine=engine)
        try:
            response = web.handle("GET", f"/leads?campaign={campaign}")
            self.assertIn("Upload Research Results", response.body)
            self.assertIn("Add Manually", response.body)
            self.assertIn("How to Research Leads", response.body)
            self.assertNotIn("Automatic Research", response.body)
            self.assertNotIn("Start Research", response.body)
            self.assertNotIn("/agent-research", response.body)
        finally:
            web.close()


if __name__ == "__main__":
    unittest.main()
