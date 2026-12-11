from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig, Lead
from app.no_ai import NoAIResearchProvider, NoAISearchProvider
from app.providers import FakeEmailProvider, FakeResearchProvider, FakeSearchProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class _WorkspaceResearch(FakeResearchProvider):
    def __init__(self):
        self.company_calls: list[tuple[str, list[str]]] = []
        self.last_sources: dict[str, list[dict[str, str]]] = {}

    def research_company(self, lead, fields, notes):
        self.company_calls.append((lead.company_name, list(fields)))
        values = super().research_company(lead, fields, notes)
        if "Employee Count" in fields:
            values["Employee Count"] = 80
            self.last_sources = {"Employee Count": [{"url": "https://public.example/employees", "title": "Public source", "query": "employee count"}]}
        return values


class ResearchWorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "workspace.sqlite3")
        self.search = FakeSearchProvider([])
        self.research = _WorkspaceResearch()
        self.engine = CampaignEngine(self.db, search=self.search, research=self.research, email=FakeEmailProvider())

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes) -> CampaignConfig:
        values = dict(
            name="Research Workspace",
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United States",
            country_code="US",
            admin_level_1=["California"],
            research_fields=["Company Name", "Employee Count"],
            research_mode="research_workspace",
        )
        values.update(changes)
        return CampaignConfig(**values)

    def lead(self, name="Royal Example Golf Club", website="https://example.test", city="San Diego", description="Commercial golf course"):
        return Lead("test", name, website, "United States", "California", city, "Golf Course", description, [website])

    def upload(self, campaign_id: str, filename: str, csv: str):
        source = Path(self.temp.name) / filename
        source.write_text(csv, encoding="utf-8")
        return self.engine.import_existing_research(campaign_id, str(source), source_file=filename)

    def test_agent_first_then_upload_merges_dedupes_and_preserves_sources(self):
        self.search.leads = [self.lead()]
        campaign = self.engine.create_campaign(self.config())
        self.engine.discover(campaign)
        self.upload(campaign, "research.csv", "Company,Website,Country,Admin Level 1,City,Employee Count\nRoyal Example Golf Club Ltd,example.test,United States,California,San Diego,120\n")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 1)
        company = self.db.fetchone("SELECT * FROM companies")
        source_types = {row["source_type"] for row in self.db.fetchall("SELECT source_type FROM company_research_sources WHERE campaign_id=?", (campaign,))}
        self.assertIn("AGENT_DISCOVERY", source_types)
        self.assertIn("USER_UPLOAD", source_types)
        self.assertGreaterEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_observations WHERE campaign_id=? AND source_type='USER_UPLOAD'", (campaign,))["n"], 2)
        job = self.db.fetchone("SELECT details_json FROM research_jobs WHERE campaign_id=? AND job_type='USER_UPLOAD'", (campaign,))
        self.assertEqual(json.loads(job["details_json"])["file"], "research.csv")
        self.assertEqual(company["website"], "https://example.test")

    def test_second_upload_is_additive_and_does_not_delete_prior_rows(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "first.csv", "Company,Website,Country,Admin Level 1,City\nFirst Club,https://first.test,United States,California,San Diego\n")
        self.upload(campaign, "second.csv", "Company,Website,Country,Admin Level 1,City\nSecond Club,https://second.test,United States,California,Monterey\n")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 2)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_jobs WHERE campaign_id=? AND job_type='USER_UPLOAD'", (campaign,))["n"], 2)

    def test_user_fact_conflict_is_retained_and_public_agent_source_is_kept(self):
        self.search.leads = [self.lead()]
        campaign = self.engine.create_campaign(self.config())
        self.engine.discover(campaign)
        self.engine.research_campaign(campaign)
        self.upload(campaign, "provided.csv", "Company,Website,Country,Admin Level 1,City,Employee Count\nRoyal Example Golf Club,https://example.test,United States,California,San Diego,120\n")
        row = self.db.fetchone("SELECT * FROM research_results WHERE campaign_id=? AND field_name='Employee Count'", (campaign,))
        self.assertEqual(row["status"], "CONFLICT")
        self.assertEqual(json.loads(row["value_json"]), 80)
        observations = self.db.fetchall("SELECT source_type,value_json,status,source_url,source_file FROM research_observations WHERE campaign_id=? AND field_name='Employee Count' ORDER BY id", (campaign,))
        self.assertEqual([(r["source_type"], json.loads(r["value_json"])) for r in observations], [("AGENT_ENRICHMENT", 80), ("USER_UPLOAD", "120")])
        self.assertEqual(observations[0]["source_url"], "https://public.example/employees")
        self.assertEqual(observations[1]["status"], "PROVIDED")
        shown = self.engine.show_research(campaign, "Royal Example Golf Club")
        self.assertTrue(shown["research"][0]["observations"])
        self.assertTrue(any(f["field_name"] == "Employee Count" and f["needs_review"] for f in shown["research"]))

    def test_user_first_agent_enriches_new_fields_and_manual_company_is_supported(self):
        campaign = self.engine.create_campaign(self.config(research_fields=["Company Name", "Employee Count", "Membership Model"]))
        result = self.upload(campaign, "user.csv", "Company,Website,Country,Admin Level 1,City\nUser Club,https://user.test,United States,California,San Diego\n")
        self.assertEqual(result["imported"], 1)
        manual = self.engine.add_manual_lead(campaign, self.lead("Manual Club", "https://manual.test"))
        self.assertEqual(manual["status"], "qualified")
        enriched = self.engine.enrich_imported_research(campaign)
        self.assertEqual(enriched["companies_enriched"], 2)
        self.assertTrue(any(name == "User Club" and "Membership Model" in fields for name, fields in self.research.company_calls))
        self.assertTrue(any(name == "Manual Club" for name, _ in self.research.company_calls))

    def test_upload_and_manual_share_strict_geography_validation(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "geo.csv", "Company,Website,Country,Admin Level 1,City\nManchester Club,https://manchester.test,United Kingdom,England,Manchester\nUnknown Club,https://unknown.test,United States,California,\n")
        manual = self.engine.add_manual_lead(campaign, Lead("outside", "Glasgow Club", "https://glasgow.test", "United Kingdom", "Scotland", "Glasgow", "Golf Course", "Commercial"))
        statuses = {row["company_name"]: row["geography_status"] for row in self.db.fetchall("SELECT company_name,geography_status FROM companies")}
        self.assertEqual(statuses["Manchester Club"], "OUTSIDE_GEOGRAPHY")
        self.assertEqual(statuses["Glasgow Club"], "OUTSIDE_GEOGRAPHY")
        self.assertEqual(manual["geography"]["status"], "OUTSIDE_GEOGRAPHY")

    def test_continue_agent_research_preserves_prior_results_and_dedupes(self):
        first = self.lead("First Club", "https://first.test")
        second = self.lead("Second Club", "https://second.test", city="Monterey")
        self.search.leads = [first]
        campaign = self.engine.create_campaign(self.config())
        self.engine.discover(campaign)
        self.search.leads = [first, second]
        self.engine.discover(campaign)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 2)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_jobs WHERE campaign_id=? AND job_type='AGENT_DISCOVERY'", (campaign,))["n"], 2)
        self.assertTrue(any(row["duplicate_count"] > 0 for row in self.db.fetchall("SELECT * FROM research_jobs WHERE campaign_id=?", (campaign,))))

    def test_no_ai_never_fabricates_but_upload_and_manual_still_work(self):
        db = Database(Path(self.temp.name) / "no-ai.sqlite3")
        try:
            engine = CampaignEngine(db, search=NoAISearchProvider(), research=NoAIResearchProvider(), email=FakeEmailProvider())
            campaign = engine.create_campaign(self.config(name="No AI"))
            self.assertFalse(engine.agent_research_available())
            self.assertEqual(self.upload_with_engine(engine, campaign, "no-ai.csv", "Company,Website,Country,Admin Level 1,City\nUploaded Club,https://uploaded.test,United States,California,San Diego\n")["imported"], 1)
            self.assertEqual(engine.add_manual_lead(campaign, self.lead("Manual No AI"))["status"], "qualified")
            self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM companies WHERE company_name LIKE '%Pine Valley%'")["n"], 0)
        finally:
            db.close()

    def upload_with_engine(self, engine, campaign_id, filename, csv):
        source = Path(self.temp.name) / filename
        source.write_text(csv, encoding="utf-8")
        return engine.import_existing_research(campaign_id, str(source), source_file=filename)

    def test_uploaded_contact_is_not_replaced_by_agent_contact_research(self):
        campaign = self.engine.create_campaign(self.config(research_fields=["Company Name"]))
        self.upload(campaign, "contact.csv", "Company,Website,Country,Admin Level 1,City,Contact,Email,Business Type\nContact Club,https://contact.test,United States,California,San Diego,John Smith,john@contact.test,Golf Course\n")
        self.engine.research_contacts(campaign)
        contact = self.db.fetchone("SELECT name,role,business_email,custom_fields_json FROM contacts")
        self.assertEqual(contact["name"], "John Smith")
        self.assertEqual(contact["business_email"], "john@contact.test")
        self.assertIn("AGENT_ENRICHMENT", json.loads(contact["custom_fields_json"])["sources"])

    def test_unverified_agent_email_is_not_verified(self):
        class UnverifiedResearch(_WorkspaceResearch):
            def research_contact(self, lead, role):
                return {"name": "Possible", "role": role, "business_email": "possible@example.test", "confidence": 0.3, "verification_status": "UNVERIFIED_PUBLIC"}
        db = Database(Path(self.temp.name) / "email.sqlite3")
        try:
            engine = CampaignEngine(db, search=FakeSearchProvider([self.lead("Email Club")]), research=UnverifiedResearch(), email=FakeEmailProvider())
            campaign = engine.create_campaign(self.config(name="Email Safety", research_fields=["Company Name"]))
            engine.discover(campaign)
            engine.research_campaign(campaign)
            engine.research_contacts(campaign)
            row = db.fetchone("SELECT status FROM contacts")
            self.assertEqual(row["status"], "low_confidence")
        finally:
            db.close()

    def test_workspace_and_leads_ui_expose_actions_sources_jobs_and_conflicts(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "ui.csv", "Company,Website,Country,Admin Level 1,City\nUI Club,https://ui.test,United States,California,San Diego\n")
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/campaigns/{campaign}")
            leads = web.handle("GET", f"/leads?campaign={campaign}")
            self.assertEqual(page.status, 200)
            self.assertIn("Lead Overview", page.body)
            self.assertIn("Upload More Research Results", page.body)
            self.assertIn("Add Manually", page.body)
            self.assertNotIn("Enrich Existing Results", page.body)
            self.assertIn("Research Job History", page.body)
            self.assertIn("Research upload", page.body)
            self.assertIn("Source", leads.body)
            self.assertIn("Upload", leads.body)
            self.assertIn("Get Leads", leads.body)
            self.assertNotIn("Automatic Research", leads.body)
        finally:
            web.close()

    def test_research_workspace_auto_selects_single_campaign_and_shows_setup_actions_without_provider(self):
        db = Database(Path(self.temp.name) / "workspace-no-ai.sqlite3")
        engine = CampaignEngine(db, search=NoAISearchProvider(), research=NoAIResearchProvider(), email=FakeEmailProvider())
        campaign = engine.create_campaign(self.config(name="UK Golf Courses Test"))
        web = LocalWebApp(db, engine=engine)
        try:
            page = web.handle("GET", "/leads")
            self.assertEqual(page.status, 200)
            self.assertIn("Leads", page.body)
            self.assertIn("UK Golf Courses Test", page.body)
            self.assertIn("Customer Type:</b> Golf Course", page.body)
            self.assertIn("Upload Research Results", page.body)
            self.assertIn("Add Manually", page.body)
            self.assertIn("How to Research Leads", page.body)
            self.assertNotIn("Automatic Research", page.body)
            self.assertNotIn("Start Agent Research", page.body)
            self.assertNotIn("no API required", page.body)

            # The visible Agent action is a safe setup-required path: it does
            # not enqueue a job or fabricate companies when provider=none.
            response = web.handle("POST", f"/campaigns/{campaign}/agent-research", {"return_to": "research_workspace"})
            self.assertEqual(response.status, 303)
            self.assertIn(f"/leads?campaign={campaign}", response.headers["Location"])
            self.assertEqual(db.fetchone("SELECT COUNT(*) AS n FROM research_jobs WHERE campaign_id=?", (campaign,))["n"], 0)
            self.assertEqual(db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 0)
        finally:
            web.close()
            db.close()

    def test_research_workspace_selector_is_campaign_scoped_and_upload_merges_selected_campaign(self):
        first = self.engine.create_campaign(self.config(name="First Campaign"))
        second = self.engine.create_campaign(self.config(name="Second Campaign"))
        self.upload(second, "second.csv", "Company,Website,Country,Admin Level 1,City\nSecond Club,https://second.test,United States,California,San Diego\n")
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            selected = web.handle("GET", f"/leads?campaign={first}")
            self.assertIn('<select name="campaign">', selected.body)
            self.assertIn("First Campaign", selected.body)
            self.assertIn("Second Campaign", selected.body)
            self.assertNotIn("Second Club</td>", selected.body)

            response = web.handle(
                "POST",
                f"/campaigns/{first}/import",
                {"return_to": "research_workspace"},
                {"research_file": ("first.csv", b"Company,Website,Country,Admin Level 1,City\nFirst Club,https://first.test,United States,California,San Diego\n")},
            )
            self.assertEqual(response.status, 303)
            self.assertIn(f"/leads?campaign={first}", response.headers["Location"])
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=?", (first,))["n"], 1)
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=?", (second,))["n"], 1)
        finally:
            web.close()

    def test_research_workspace_existing_company_actions_and_manual_add_keep_geography_gate(self):
        db = Database(Path(self.temp.name) / "workspace-manual-no-ai.sqlite3")
        engine = CampaignEngine(db, search=NoAISearchProvider(), research=NoAIResearchProvider(), email=FakeEmailProvider())
        campaign = engine.create_campaign(self.config(name="Manual Workspace"))
        web = LocalWebApp(db, engine=engine)
        try:
            uploaded = web.handle(
                "POST",
                f"/campaigns/{campaign}/import",
                {"return_to": "research_workspace"},
                {"research_file": ("seed.csv", b"Company,Website,Country,Admin Level 1,City\nSeed Club,https://seed.test,United States,California,San Diego\n")},
            )
            self.assertEqual(uploaded.status, 303)
            page = web.handle("GET", f"/leads?campaign={campaign}")
            self.assertIn("Upload More Research Results", page.body)
            self.assertNotIn("Upload More Leads", page.body)
            self.assertIn("Add Company", page.body)
            self.assertNotIn("Enrich Existing Results", page.body)
            self.assertNotIn("Automatic Research", page.body)

            enrich = web.handle("POST", f"/campaigns/{campaign}/enrich", {"return_to": "research_workspace"})
            self.assertEqual(enrich.status, 303)
            self.assertEqual(db.fetchone("SELECT COUNT(*) AS n FROM research_jobs WHERE campaign_id=? AND job_type='AGENT_ENRICHMENT'", (campaign,))["n"], 0)

            manual = web.handle("POST", f"/campaigns/{campaign}/manual-add", {
                "return_to": "research_workspace",
                "company_name": "Glasgow Club",
                "website": "https://glasgow.test",
                "country": "United Kingdom",
                "admin_level_1": "Scotland",
                "city": "Glasgow",
                "contact_name": "Pat Example",
                "business_email": "pat@glasgow.test",
                "description": "Manual research note",
            })
            self.assertEqual(manual.status, 303)
            self.assertIn(f"/leads?campaign={campaign}", manual.headers["Location"])
            company = db.fetchone("SELECT geography_status FROM companies WHERE company_name='Glasgow Club'")
            self.assertEqual(company["geography_status"], "OUTSIDE_GEOGRAPHY")
        finally:
            web.close()
            db.close()


    def test_new_campaign_ui_can_start_agent_and_worker_runs_after_request_returns(self):
        started = threading.Event()
        release = threading.Event()

        class SlowSearch(FakeSearchProvider):
            def discover(self, config):
                started.set()
                release.wait(2)
                return super().discover(config)

        search = SlowSearch([self.lead("Queued Club")])
        db = Database(Path(self.temp.name) / "queued.sqlite3")
        engine = CampaignEngine(db, search=search, research=self.research, email=FakeEmailProvider())
        campaign = engine.create_campaign(self.config(name="Queued Campaign"))
        web = LocalWebApp(db, engine=engine)
        try:
            page = web.handle("GET", f"/campaigns/{campaign}")
            self.assertIn("Upload Research Results", page.body)
            self.assertIn("How to Research Leads", page.body)
            self.assertNotIn("Start Agent Research", page.body)
            response = web.handle("POST", f"/campaigns/{campaign}/agent-research")
            self.assertEqual(response.status, 303)
            self.assertFalse(started.wait(0.2), "legacy compatibility route must not start provider research")
            self.assertEqual(db.fetchone("SELECT COUNT(*) AS n FROM research_jobs WHERE campaign_id=?", (campaign,))["n"], 0)
            # Lower-level worker behavior remains covered through the durable
            # engine API, without exposing that provider action in ordinary UI.
            job_id = engine.queue_research_job(campaign, "AGENT_DISCOVERY")
            web._ensure_research_worker().wake()
            self.assertTrue(started.wait(5), "worker did not start the queued job")
            job = db.fetchone("SELECT status FROM research_jobs WHERE id=?", (job_id,))
            self.assertEqual(job["status"], "RUNNING")
            release.set()
            self.assertIsNotNone(web.research_worker)
            self.assertTrue(web.research_worker.wait_for_idle())
            self.assertEqual(db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 1)
        finally:
            release.set()
            web.close()
            db.close()

    def test_restart_requeues_running_job_and_dedupes_already_processed_company(self):
        db = Database(Path(self.temp.name) / "restart.sqlite3")
        engine = CampaignEngine(db, search=FakeSearchProvider([self.lead("Restart Club")]), research=self.research, email=FakeEmailProvider())
        campaign = engine.create_campaign(self.config(name="Restart Campaign"))
        job_id = engine.queue_research_job(campaign, "AGENT_DISCOVERY")
        db.execute("UPDATE research_jobs SET status='RUNNING' WHERE id=?", (job_id,))
        # Simulate a checkpoint from a process that stopped after persisting a
        # company but before marking the job terminal.
        engine.discover(campaign, job_id=job_id)
        db.execute("UPDATE research_jobs SET status='RUNNING',finished_at=NULL WHERE id=?", (job_id,))
        app = LocalWebApp(db, engine=engine)
        try:
            self.assertIsNotNone(app.research_worker)
            self.assertTrue(app.research_worker.wait_for_idle())
            self.assertEqual(db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 1)
            self.assertEqual(db.fetchone("SELECT status FROM research_jobs WHERE id=?", (job_id,))["status"], "COMPLETED")
        finally:
            app.close()
            db.close()

    def test_legacy_upload_campaign_remains_compatible(self):
        campaign = self.engine.create_campaign(self.config(name="Legacy", research_mode="upload_existing_research"))
        result = self.upload(campaign, "legacy.csv", "Company,Website,Country,Admin Level 1,City\nLegacy Club,https://legacy.test,United States,California,San Diego\n")
        self.assertEqual(result["imported"], 1)
        self.assertEqual(self.engine.campaign(campaign)["status"], "RESEARCHED")


if __name__ == "__main__":
    unittest.main()
