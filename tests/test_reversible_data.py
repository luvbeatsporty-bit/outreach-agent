from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.models import CampaignConfig, Lead
from app.production import ProductionPilot, ProductionSafetyError
from app.providers import FakeEmailProvider, FakeResearchProvider, FakeSearchProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class ReversibleDataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "reversible.sqlite3")
        self.search = FakeSearchProvider([])
        self.engine = CampaignEngine(self.db, search=self.search, research=FakeResearchProvider(), email=FakeEmailProvider())

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes) -> CampaignConfig:
        values = dict(name="Reversible Research", customer_type="Golf Course", icp_description="Commercial golf courses", country="United States", country_code="US", admin_level_1=["California"], research_mode="research_workspace")
        values.update(changes)
        return CampaignConfig(**values)

    def upload(self, campaign_id: str, filename: str, text: str) -> dict:
        path = Path(self.temp.name) / filename
        path.write_text(text, encoding="utf-8")
        return self.engine.import_existing_research(campaign_id, str(path), source_file=filename)

    @staticmethod
    def lead(name: str, city: str = "San Diego", website: str = "https://club.test") -> Lead:
        return Lead("agent", name, website, "United States", "California", city, "Golf Course", "Commercial golf course", [website])

    def test_upload_undo_restore_and_ui_history_are_campaign_scoped(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "outreach_test_leads.csv", "Company,Website,Country,Admin Level 1,City\nUpload Club,https://upload.test,United States,California,San Diego\n")
        job = self.db.fetchone("SELECT id FROM research_jobs WHERE campaign_id=? AND job_type='USER_UPLOAD'", (campaign,))
        self.assertEqual(self.engine.research_workspace(campaign)["companies"], 1)

        web = LocalWebApp(self.db, engine=self.engine)
        try:
            completed_page = web.handle("GET", f"/leads?campaign={campaign}").body
            main_history = completed_page.split('id="undone-research-jobs"', 1)[0]
            self.assertIn("outreach_test_leads.csv", main_history)
            self.assertIn("Completed", main_history)
            self.assertIn("Undo Import", main_history)

            preview = self.engine.import_undo_preview(campaign, job["id"])
            self.assertEqual(preview["records"], 1)
            self.assertEqual(preview["will_leave_active_workspace"], 1)
            undo_response = web.handle("POST", f"/campaigns/{campaign}/undo-import", {
                "job_id": job["id"], "return_to": "research_workspace",
            })
            self.assertEqual(undo_response.status, 303)
            self.assertTrue(undo_response.headers["Location"].endswith("#research-job-history"))
            self.assertEqual(self.engine.research_workspace(campaign)["companies"], 0)
            self.assertEqual(len(self.engine.removed_companies(campaign)), 1)
            self.assertEqual(self.db.fetchone("SELECT status FROM research_jobs WHERE id=?", (job["id"],))["status"], "RETRACTED_BY_USER")

            undone_page = web.handle("GET", f"/leads?campaign={campaign}").body
            active_history, undone_history = undone_page.split('id="undone-research-jobs"', 1)
            self.assertNotIn("outreach_test_leads.csv", active_history)
            self.assertIn("Show 1 Undone Import", undone_history)
            self.assertIn("outreach_test_leads.csv", undone_history)
            self.assertIn("Status", undone_history)
            self.assertIn("Undone", undone_history)
            self.assertIn("Restore Import", undone_history)
            self.assertNotIn("RETRACTED_BY_USER", undone_page)
            self.assertIn("Recently Deleted Companies", undone_page)
            self.assertIn("Restore to Campaign", undone_page)

            restore_response = web.handle("POST", f"/campaigns/{campaign}/restore-import", {
                "job_id": job["id"], "return_to": "research_workspace",
            })
            self.assertEqual(restore_response.status, 303)
            self.assertTrue(restore_response.headers["Location"].endswith("#undone-research-jobs"))
            self.assertEqual(self.engine.research_workspace(campaign)["companies"], 1)
            restored_page = web.handle("GET", f"/leads?campaign={campaign}").body
            self.assertIn("outreach_test_leads.csv", restored_page.split('id="research-job-history"', 1)[1])
            self.assertNotIn('id="undone-research-jobs"', restored_page)
        finally:
            web.close()

    def test_multiple_undone_jobs_are_collapsed_and_campaign_detail_uses_friendly_labels(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "first.csv", "Company,Website,Country,Admin Level 1,City\nFirst Club,https://first.test,United States,California,San Diego\n")
        self.upload(campaign, "second.csv", "Company,Website,Country,Admin Level 1,City\nSecond Club,https://second.test,United States,California,San Diego\n")
        jobs = self.db.fetchall("SELECT id FROM research_jobs WHERE campaign_id=? AND job_type='USER_UPLOAD' ORDER BY started_at", (campaign,))
        for job in jobs:
            self.engine.undo_research_import(campaign, str(job["id"]))

        web = LocalWebApp(self.db, engine=self.engine)
        try:
            workspace_page = web.handle("GET", f"/leads?campaign={campaign}").body
            active_history, undone_history = workspace_page.split('id="undone-research-jobs"', 1)
            self.assertNotIn("first.csv", active_history)
            self.assertNotIn("second.csv", active_history)
            self.assertIn("Show 2 Undone Imports", undone_history)
            self.assertIn("first.csv", undone_history)
            self.assertIn("second.csv", undone_history)
            self.assertNotIn("RETRACTED", workspace_page)

            campaign_page = web.handle("GET", f"/campaigns/{campaign}").body
            campaign_active, campaign_undone = campaign_page.split('id="campaign-undone-research-jobs"', 1)
            self.assertNotIn("first.csv", campaign_active)
            self.assertNotIn("second.csv", campaign_active)
            self.assertIn("Show 2 Undone Imports", campaign_undone)
            self.assertIn("Undone", campaign_undone)
            self.assertNotIn("RETRACTED", campaign_page)
        finally:
            web.close()

    def test_post_redirects_and_global_position_helper_preserve_context(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "outreach_test_leads.csv", "Company,Website,Country,Admin Level 1,City\nUpload Club,https://upload.test,United States,California,San Diego\n")
        company = self.db.fetchone("SELECT company_id FROM campaign_contacts WHERE campaign_id=?", (campaign,))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            upload_response = web.handle("POST", f"/campaigns/{campaign}/import", {"return_to": "research_workspace", "research_csv": "Company,Country\nAnother Club,United States\n"})
            self.assertTrue(upload_response.headers["Location"].endswith("#research-job-history"))
            remove_response = web.handle("POST", f"/campaigns/{campaign}/remove-company", {"company_id": company["company_id"], "return_to": "research_workspace"})
            self.assertTrue(remove_response.headers["Location"].endswith("#research-companies"))

            self.engine.pause_production(campaign, True)
            production_response = web.handle("POST", f"/campaigns/{campaign}/production-pause", {"paused": "false"})
            self.assertTrue(production_response.headers["Location"].endswith("#production"))

            website_response = web.handle("POST", "/settings/websites", {"name": "Position Site", "website_url": "https://position.test"})
            self.assertTrue(website_response.headers["Location"].endswith("#advanced-destination-websites"))
            page = web.handle("GET", f"/leads?campaign={campaign}").body
            self.assertIn("outreach.post-action-position.v1", page)
            self.assertIn("params.delete('notice')", page)
            self.assertIn("sessionStorage.setItem(storageKey", page)
            self.assertIn("window.scrollTo(0, saved.y)", page)
            self.assertIn("scrollIntoView({block: 'start'})", page)
            self.assertIn("form.getAttribute('method') || 'get').toLowerCase() !== 'post'", page)
            self.assertIn("location.pathname", page)
            self.assertIn("action.includes('/production-')", page)
        finally:
            web.close()

    def test_undo_merged_upload_preserves_agent_source_and_resolves_projection(self):
        campaign = self.engine.create_campaign(self.config())
        self.search.leads = [self.lead("Merged Club", website="https://agent.test")]
        self.engine.discover(campaign)
        self.upload(campaign, "override.csv", "Company,Website,Country,Admin Level 1,City\nMerged Club,https://upload.test,United States,California,San Diego\n")
        company = self.db.fetchone("SELECT id FROM companies WHERE company_name='Merged Club'")
        upload_job = self.db.fetchone("SELECT id FROM research_jobs WHERE campaign_id=? AND job_type='USER_UPLOAD'", (campaign,))
        self.engine.undo_research_import(campaign, upload_job["id"])
        self.assertEqual(self.engine.research_workspace(campaign)["companies"], 1)
        active = {row["source_type"] for row in self.db.fetchall("SELECT source_type FROM company_research_sources WHERE campaign_id=? AND company_id=? AND active=1", (campaign, company["id"]))}
        self.assertEqual(active, {"AGENT_DISCOVERY"})
        self.assertEqual(self.db.fetchone("SELECT website FROM companies WHERE id=?", (company["id"],))["website"], "https://agent.test")

    def test_individual_remove_restore_and_unknown_geography_remain_safe(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "two.csv", "Company,Website,Country,Admin Level 1,City\nOne Club,https://one.test,United States,California,San Diego\nTwo Club,https://two.test,United States,California,Monterey\n")
        first = self.db.fetchone("SELECT c.id FROM companies c WHERE c.company_name='One Club'")
        self.engine.remove_company_from_campaign(campaign, first["id"])
        self.assertEqual(self.engine.research_workspace(campaign)["companies"], 1)
        self.engine.restore_company_to_campaign(campaign, first["id"])
        self.assertEqual(self.engine.research_workspace(campaign)["companies"], 2)

        manual_campaign = self.engine.create_campaign(self.config(name="Unknown geography"))
        manual = self.engine.add_manual_lead(manual_campaign, Lead("manual", "Unknown Club", "", "", "", "", "Golf Course", ""))
        self.assertEqual(manual["geography"]["status"], "GEOGRAPHY_UNVERIFIED")

    def test_campaign_and_resource_soft_deletes_restore_without_touching_dnc_or_history(self):
        campaign = self.engine.create_campaign(self.config())
        self.engine.archive_campaign(campaign)
        self.assertIsNotNone(self.db.fetchone("SELECT deleted_at FROM campaigns WHERE id=?", (campaign,))["deleted_at"])
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            self.assertNotIn(self.config().name, web.handle("GET", "/leads").body)
            archived = web.handle("GET", f"/campaigns/{campaign}").body
            self.assertIn("is archived", archived)
            self.assertIn("Restore Campaign", archived)
        finally:
            web.close()
        self.engine.restore_campaign(campaign)

        template, _ = self.engine.add_template("Reversible", "Hello", "Body")
        site = self.engine.add_website("Reversible Site", "https://site.test")
        no_go = self.engine.add_no_go_list("Optional List")
        sender = self.engine.add_email_account("Sender", "fake", "sender@test.example")
        recipient = self.engine.add_test_recipient("Owner", "owner@test.example")
        self.db.execute("INSERT INTO suppression_list(scope,entry_type,value,reason,source,active,created_at) VALUES(?,?,?,?,?,?,?)", ( "GLOBAL", "EMAIL", "dnc@example.test", "unsubscribe", "SYSTEM", 1, "2026-01-01T00:00:00+00:00"))
        self.engine.delete_template(template); self.engine.delete_website(site); self.engine.delete_no_go_list(no_go)
        self.engine.delete_email_account(sender); self.engine.delete_test_recipient(recipient)
        self.assertEqual(self.db.fetchone("SELECT active FROM suppression_list WHERE value='dnc@example.test'")["active"], 1)
        for table, item in (("templates", template), ("websites", site), ("no_go_lists", no_go), ("email_accounts", sender), ("test_recipients", recipient)):
            self.assertIsNotNone(self.db.fetchone(f"SELECT deleted_at FROM {table} WHERE id=?", (item,))["deleted_at"])
        self.engine.restore_template(template); self.engine.restore_website(site); self.engine.restore_no_go_list(no_go)
        self.engine.restore_email_account(sender); self.engine.restore_test_recipient(recipient)

    def test_settings_disconnect_clears_optional_credentials_and_normal_ui_is_safe(self):
        credentials = MemoryCredentialStore()
        web = LocalWebApp(self.db, engine=self.engine, credential_store=credentials)
        try:
            response = web.handle("POST", "/settings/ai", {"mode": "openai", "api_key": "openai-secret"})
            self.assertEqual(response.status, 303)
            ai_ref = self.engine.app_setting("ai_provider_credential_reference")
            self.assertTrue(ai_ref)
            self.assertEqual(credentials.get(ai_ref), "openai-secret")
            page = web.handle("GET", "/settings").body
            self.assertNotIn("AI Provider", page)
            self.assertNotIn("Tracking Service", page)
            self.assertNotIn("openai-secret", page)
            disconnected = web.handle("POST", "/settings/ai/disconnect")
            self.assertEqual(disconnected.status, 303)
            self.assertIsNone(self.db.fetchone("SELECT value_json FROM app_settings WHERE key='ai_provider_credential_reference'"))
            self.assertNotIn(ai_ref, credentials.values)
            self.assertEqual(self.engine.app_setting("ai_provider_mode", "none"), "none")

            self.db.execute("INSERT INTO app_settings(key,value_json,updated_at) VALUES(?,?,?)", ("tracking_gateway_url", '{"url":"https://go.example.test"}', "2026-08-18T00:00:00+00:00"))
            tracking_ref = credentials.put("tracking-secret", label="tracking")
            self.db.execute("INSERT INTO app_settings(key,value_json,updated_at) VALUES(?,?,?)", ("tracking_gateway_credential_reference", '{"reference":"%s"}' % tracking_ref, "2026-08-18T00:00:00+00:00"))
            web._apply_tracking_gateway_settings()
            cleared = web.handle("POST", "/settings/tracking-gateway/clear")
            self.assertEqual(cleared.status, 303)
            self.assertIsNone(self.db.fetchone("SELECT value_json FROM app_settings WHERE key='tracking_gateway_url'"))
            self.assertIsNone(self.db.fetchone("SELECT value_json FROM app_settings WHERE key='tracking_gateway_credential_reference'"))
            self.assertNotIn(tracking_ref, credentials.values)
        finally:
            web.close()

    def test_research_workspace_uses_confirmations_and_does_not_render_raw_job_json(self):
        campaign = self.engine.create_campaign(self.config())
        self.upload(campaign, "outreach_test_leads.csv", "Company,Website,Country,Admin Level 1,City\nUpload Club,https://upload.test,United States,California,San Diego\n")
        web = LocalWebApp(self.db, engine=self.engine, credential_store=MemoryCredentialStore())
        try:
            page = web.handle("GET", f"/leads?campaign={campaign}").body
            self.assertIn("outreach_test_leads.csv", page)
            self.assertIn("Undo Import", page)
            self.assertIn("View Import", page)
            self.assertIn("Import rows: 1", page)
            self.assertIn("Will disappear from active workspace: 1", page)
            self.assertIn("Merged companies preserved: 0", page)
            self.assertIn("Historical audit preserved: Yes", page)
            self.assertIn("This retracts only this job’s contribution", page)
            self.assertNotIn("coverage_note", page)
            self.assertIn("Remove From Campaign", page)
            self.assertIn("immutable history will be preserved", page)
        finally:
            web.close()

    def test_dependency_mutation_invalidates_approval_and_archived_campaign_blocks_production(self):
        site = self.engine.add_website("Approval Site", "https://approval.test")
        sender = self.engine.add_email_account("Approval Sender", "fake", "sender@approval.test")
        campaign = self.engine.create_campaign(self.config(destination_website_id=site, sender_account_id=sender))
        self.db.execute("UPDATE campaigns SET production_approved_at='2026-01-01T00:00:00+00:00',production_approval_snapshot_json='{}' WHERE id=?", (campaign,))
        self.engine.update_website(site, name="Changed Site")
        self.assertIsNone(self.db.fetchone("SELECT production_approved_at FROM campaigns WHERE id=?", (campaign,))["production_approved_at"])
        self.engine.archive_campaign(campaign)
        with self.assertRaises(ProductionSafetyError) as error:
            self.engine.production.readiness(campaign)
        self.assertIn("CAMPAIGN_ARCHIVED", str(error.exception))


if __name__ == "__main__":
    unittest.main()
