from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.db import Database, utc_now
from app.geography import entity_for_id, location_display
from app.geography_boundary import GEOGRAPHY_UNVERIFIED, IN_SCOPE, OUTSIDE_GEOGRAPHY
from app.models import CampaignConfig
from app.providers import FakeEmailProvider, FakeResearchProvider, FakeSearchProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class LifecycleGeographyBulkTest(unittest.TestCase):
    """Regression coverage for user-data lifecycle, upload corrections and bulk scope removal."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "lifecycle-geography.sqlite3")
        self.engine = CampaignEngine(
            self.db,
            search=FakeSearchProvider([]),
            research=FakeResearchProvider(),
            email=FakeEmailProvider(),
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    @staticmethod
    def loc(code: str) -> dict:
        entity = entity_for_id(code)
        assert entity is not None, code
        return location_display(entity)

    def uk_campaign(self, name: str = "UK geography correction") -> str:
        return self.engine.create_campaign(CampaignConfig(
            name=name,
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United Kingdom",
            country_code="GB",
            admin_level_1=["England"],
            admin_level_2=["Greater London", "West Berkshire"],
            selected_locations=[self.loc("GB-ENG-LND"), self.loc("GB-WBK")],
            research_mode="research_workspace",
        ))

    def us_campaign(self, name: str = "US bulk removal") -> str:
        return self.engine.create_campaign(CampaignConfig(
            name=name,
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United States",
            country_code="US",
            admin_level_1=["California"],
            research_mode="research_workspace",
        ))

    def upload(self, campaign_id: str, name: str, text: str) -> dict:
        path = Path(self.temp.name) / name
        path.write_text(text, encoding="utf-8")
        return self.engine.import_existing_research(campaign_id, str(path), source_file=name)

    def company(self, campaign_id: str, name: str):
        return self.db.fetchone(
            "SELECT c.*,cc.geography_status AS contact_geo,cc.qualification_status AS contact_qualification "
            "FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id "
            "WHERE cc.campaign_id=? AND c.company_name=?",
            (campaign_id, name),
        )

    def import_us_companies(self, campaign_id: str, prefix: str, count: int) -> list[str]:
        records = ["Company,Website,Country,Admin Level 1,City"]
        for index in range(count):
            records.append(f"{prefix} {index},https://{prefix.lower()}-{index}.test,United States,California,San Diego")
        self.upload(campaign_id, f"{prefix}.csv", "\n".join(records) + "\n")
        return [str(row["company_id"]) for row in self.db.fetchall(
            "SELECT company_id FROM campaign_contacts WHERE campaign_id=? ORDER BY company_id", (campaign_id,)
        )]

    def test_latest_user_upload_replaces_active_geography_and_preserves_provenance(self):
        campaign = self.uk_campaign()
        old = self.upload(campaign, "old.csv", "Company,Website,Country,Region / City\nNorthstar,https://northstar.test,Canada,Ontario / Toronto\n")
        corrected = self.upload(campaign, "corrected.csv", "Company,Website,Country,Region / City\nNorthstar,https://northstar.test,United Kingdom,Greater London / Westminster\n")
        row = self.company(campaign, "Northstar")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM companies WHERE company_name='Northstar'")["n"], 1)
        self.assertEqual(row["country"], "United Kingdom")
        self.assertEqual(row["admin_level_2"], "Greater London")
        self.assertEqual(row["contact_geo"], IN_SCOPE)
        self.assertEqual(corrected["duplicate"], 1)
        self.assertGreaterEqual(corrected["facts_updated"], 1)
        self.assertGreaterEqual(corrected["geography_revalidated"], 1)
        observations = self.db.fetchall("SELECT value_json FROM research_observations WHERE campaign_id=? AND company_id=? AND field_name='Geography Boundary'", (campaign, row["id"]))
        self.assertEqual(len(observations), 2)
        self.assertTrue(any("Canada" in item["value_json"] for item in observations))
        self.assertTrue(old["job_id"])

    def test_undo_newer_upload_restores_the_previous_user_projection(self):
        campaign = self.uk_campaign()
        self.upload(campaign, "old.csv", "Company,Website,Country,Region / City\nNorthstar,https://northstar.test,Canada,Ontario / Toronto\n")
        corrected = self.upload(campaign, "corrected.csv", "Company,Website,Country,Region / City\nNorthstar,https://northstar.test,United Kingdom,Greater London / Westminster\n")
        self.engine.undo_research_import(campaign, corrected["job_id"])
        row = self.company(campaign, "Northstar")
        self.assertEqual(row["country"], "Canada")
        self.assertNotEqual(row["contact_geo"], IN_SCOPE)

    def test_region_city_mapping_recognizes_verified_parent_and_preserves_raw_locality(self):
        campaign = self.uk_campaign()
        self.upload(campaign, "region-city.csv", "Company,Website,Country,Region / City\nWestminster Club,https://westminster.test,United Kingdom,Greater London / Westminster\n")
        row = self.company(campaign, "Westminster Club")
        self.assertEqual(row["country"], "United Kingdom")
        self.assertEqual(row["admin_level_1"], "England")
        self.assertEqual(row["admin_level_2"], "Greater London")
        self.assertEqual(row["contact_geo"], IN_SCOPE)
        custom = json.loads(row["custom_fields_json"] or "{}")
        self.assertEqual(custom["Uploaded locality detail"], "Westminster")

    def test_five_corrected_uk_fixture_locations_are_all_in_scope(self):
        campaign = self.uk_campaign()
        # Reproduce the reported bug: all five Company Name + Website identities
        # already exist, but their old user-upload geography is wrong.
        self.upload(campaign, "old-fixture.csv", """Company Name,Official Website,Country,Region / City
Northstar Automation Labs,https://northstar.example.test,United States,California / San Diego
BlueHarbor Industrial Solutions,https://blueharbor.example.test,Canada,Ontario / Toronto
NovaPeak Technology Group,https://novapeak.example.test,Australia,New South Wales / Sydney
GreenForge Manufacturing,https://greenforge.example.test,Singapore,Central Region / Singapore
AtlasBridge Commerce,https://atlasbridge.example.test,United Kingdom,Greater Manchester / Manchester
""")
        result = self.upload(campaign, "uk-fixture.csv", """Company Name,Official Website,Country,Region / City
Northstar Automation Labs,https://northstar.example.test,United Kingdom,Greater London / Westminster
BlueHarbor Industrial Solutions,https://blueharbor.example.test,United Kingdom,Greater London / Croydon
NovaPeak Technology Group,https://novapeak.example.test,United Kingdom,Greater London / Ealing
GreenForge Manufacturing,https://greenforge.example.test,United Kingdom,West Berkshire / Newbury
AtlasBridge Commerce,https://atlasbridge.example.test,United Kingdom,West Berkshire / Thatcham
""")
        self.assertEqual(result["imported"], 5)
        self.assertEqual(result["duplicate"], 5)
        self.assertGreaterEqual(result["facts_updated"], 5)
        self.assertGreaterEqual(result["geography_revalidated"], 5)
        rows = self.db.fetchall("SELECT c.company_name,c.country,c.admin_level_1,c.admin_level_2,cc.geography_status,cc.qualification_status FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id WHERE cc.campaign_id=? ORDER BY c.company_name", (campaign,))
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(row["country"] == "United Kingdom" for row in rows))
        self.assertTrue(all(row["geography_status"] == IN_SCOPE for row in rows))
        self.assertTrue(all(row["admin_level_1"] == "England" for row in rows))
        self.assertEqual({row["admin_level_2"] for row in rows}, {"Greater London", "West Berkshire"})
        # ICP qualification remains a separate decision after the hard boundary.
        self.assertTrue(all(row["qualification_status"] for row in rows))

    def test_unknown_uploaded_location_remains_geography_unverified(self):
        campaign = self.uk_campaign()
        self.upload(campaign, "unknown.csv", "Company,Website,Country,Region / City\nUnknown Club,https://unknown.test,United Kingdom,Not A Verified Place / Detail\n")
        # A new unverified location must never fall back to a stale duplicate
        # projection or be guessed into one of the selected branches.
        self.assertEqual(self.company(campaign, "Unknown Club")["contact_geo"], GEOGRAPHY_UNVERIFIED)

    def test_corrected_upload_removes_stale_country_mismatch_and_outside_status(self):
        campaign = self.uk_campaign()
        self.upload(campaign, "wrong.csv", "Company,Website,Country,Region / City\nCorrect Me,https://correct-me.test,United States,California / San Diego\n")
        before = self.company(campaign, "Correct Me")
        self.assertIn(before["contact_geo"], {OUTSIDE_GEOGRAPHY, GEOGRAPHY_UNVERIFIED})
        self.upload(campaign, "right.csv", "Company,Website,Country,Region / City\nCorrect Me,https://correct-me.test,United Kingdom,West Berkshire / Newbury\n")
        after = self.company(campaign, "Correct Me")
        self.assertEqual(after["country"], "United Kingdom")
        self.assertEqual(after["contact_geo"], IN_SCOPE)

    def test_remove_selected_is_atomic_and_isolated_to_current_campaign(self):
        campaign = self.us_campaign("Bulk A")
        other = self.us_campaign("Bulk B")
        ids = self.import_us_companies(campaign, "Selected", 3)
        self.import_us_companies(other, "Other", 1)
        invalidations_before = self.db.fetchone("SELECT COUNT(*) n FROM audit_logs WHERE campaign_id=? AND event_type='Production Approval Invalidated'", (campaign,))["n"]
        result = self.engine.remove_companies_from_campaign(campaign, ids[:2])
        self.assertEqual(result["removed"], 2)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (campaign,))["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (other,))["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM audit_logs WHERE campaign_id=? AND event_type='Production Approval Invalidated'", (campaign,))["n"], invalidations_before + 1)
        self.assertTrue(all(item["permanent_delete_at"] for item in self.engine.removed_companies(campaign)))

    def test_remove_all_restores_selected_and_restores_all_without_resending(self):
        campaign = self.us_campaign()
        ids = self.import_us_companies(campaign, "Restore", 3)
        self.assertEqual(self.engine.remove_companies_from_campaign(campaign, remove_all=True)["removed"], 3)
        self.assertEqual(len(self.engine.removed_companies(campaign)), 3)
        self.assertEqual(self.engine.restore_companies_to_campaign(campaign, ids[:1])["restored"], 1)
        self.assertEqual(self.engine.restore_companies_to_campaign(campaign, restore_all=True)["restored"], 2)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (campaign,))["n"], 3)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM production_queue WHERE campaign_id=?", (campaign,))["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM production_send_audits WHERE campaign_id=?", (campaign,))["n"], 0)

    def test_removed_company_is_restorable_before_30_days_and_expires_afterward(self):
        campaign = self.us_campaign()
        company_id = self.import_us_companies(campaign, "Retention", 1)[0]
        self.engine.remove_company_from_campaign(campaign, company_id)
        self.assertEqual(self.engine.restore_companies_to_campaign(campaign, [company_id])["restored"], 1)
        self.engine.remove_company_from_campaign(campaign, company_id)
        past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        self.db.execute("UPDATE campaign_contacts SET purge_at=? WHERE campaign_id=? AND company_id=?", (past, campaign, company_id))
        with self.assertRaisesRegex(ValueError, "permanently purged"):
            self.engine.restore_companies_to_campaign(campaign, [company_id])

    def test_safe_expired_company_is_physically_purged(self):
        campaign = self.us_campaign()
        company_id = self.import_us_companies(campaign, "Safe Purge", 1)[0]
        self.engine.remove_company_from_campaign(campaign, company_id)
        past = datetime.now(UTC) - timedelta(days=1)
        self.db.execute("UPDATE campaign_contacts SET purge_at=? WHERE campaign_id=? AND company_id=?", (past.isoformat(), campaign, company_id))
        result = self.engine.purge_expired_user_data(now=datetime.now(UTC))
        self.assertEqual(result["companies"], 1)
        self.assertIsNone(self.db.fetchone("SELECT 1 FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign, company_id)))
        self.assertIsNone(self.db.fetchone("SELECT 1 FROM companies WHERE id=?", (company_id,)))
        self.assertIsNotNone(self.db.fetchone("SELECT 1 FROM lifecycle_purge_tombstones WHERE entity_type='campaign_company' AND entity_id=?", (f"{campaign}:{company_id}",)))

    def test_protected_company_history_survives_as_minimal_tombstone(self):
        campaign = self.us_campaign()
        company_id = self.import_us_companies(campaign, "Protected", 1)[0]
        now = utc_now()
        self.db.execute("INSERT INTO production_queue(id,campaign_id,company_id,draft_id,sender_account_id,recipient_email_snapshot,subject_snapshot,body_snapshot,tracking_reference,tracking_url_snapshot,idempotency_key,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("queue-protected", campaign, company_id, "draft", "sender", "lead@example.test", "Subject", "Body", "track", "https://track.test", "idempotent-protected", "SENT", now, now))
        self.db.execute("INSERT INTO production_send_audits(id,queue_id,campaign_id,company_id,recipient,safety_gate_result_json,status,created_at) VALUES(?,?,?,?,?,?,?,?)", ("audit-protected", "queue-protected", campaign, company_id, "lead@example.test", "{}", "SENT", now))
        self.db.execute("INSERT INTO suppression_list(scope,entry_type,value,reason,source,active,created_at) VALUES(?,?,?,?,?,?,?)", ("GLOBAL", "EMAIL", "dnc@example.test", "unsubscribe", "SYSTEM", 1, now))
        self.engine.remove_company_from_campaign(campaign, company_id)
        self.db.execute("UPDATE campaign_contacts SET purge_at=? WHERE campaign_id=? AND company_id=?", ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), campaign, company_id))
        self.engine.purge_expired_user_data()
        company = self.db.fetchone("SELECT * FROM companies WHERE id=?", (company_id,))
        contact = self.db.fetchone("SELECT * FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign, company_id))
        self.assertTrue(company["company_name"].startswith("[Purged Company"))
        self.assertIsNone(company["website"])
        self.assertIsNotNone(contact["purged_at"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM production_send_audits WHERE id='audit-protected'")["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM suppression_list WHERE value='dnc@example.test'")["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT protected_history FROM lifecycle_purge_tombstones WHERE entity_type='campaign_company' AND entity_id=?", (f"{campaign}:{company_id}",))["protected_history"], 1)

    def test_retracted_import_is_purged_and_cannot_be_restored_after_retention(self):
        campaign = self.us_campaign()
        imported = self.upload(campaign, "undo.csv", "Company,Website,Country,Admin Level 1,City\nUndo Club,https://undo.test,United States,California,San Diego\n")
        self.engine.undo_research_import(campaign, imported["job_id"])
        self.db.execute("UPDATE research_jobs SET purge_at=? WHERE id=?", ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), imported["job_id"]))
        self.engine.purge_expired_user_data()
        self.assertIsNone(self.db.fetchone("SELECT 1 FROM research_jobs WHERE id=?", (imported["job_id"],)))
        self.assertIsNotNone(self.db.fetchone("SELECT 1 FROM lifecycle_purge_tombstones WHERE entity_type='research_job' AND entity_id=?", (imported["job_id"],)))
        with self.assertRaises(ValueError):
            self.engine.restore_research_import(campaign, imported["job_id"])

    def test_unprotected_archived_campaign_is_physically_purged(self):
        campaign = self.us_campaign("Expired campaign")
        self.engine.archive_campaign(campaign)
        self.db.execute("UPDATE campaigns SET purge_at=? WHERE id=?", ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), campaign))
        self.engine.purge_expired_user_data()
        self.assertIsNone(self.db.fetchone("SELECT 1 FROM campaigns WHERE id=?", (campaign,)))

    def test_startup_cleanup_is_safe_idempotent_and_hides_purged_trash(self):
        template_id, _ = self.engine.add_template("Expired", "Hi", "Body")
        self.engine.delete_template(template_id)
        self.db.execute("UPDATE templates SET purge_at=? WHERE id=?", ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), template_id))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            self.assertIsNone(self.db.fetchone("SELECT 1 FROM templates WHERE id=?", (template_id,)))
            self.assertNotIn("Expired", web.handle("GET", "/templates").body)
            second = self.engine.purge_expired_user_data()
            self.assertEqual(second["resources"], 0)
        finally:
            web.close()

    def test_trash_ui_shows_deadline_and_bulk_actions_preserve_scroll_anchor(self):
        campaign = self.us_campaign()
        ids = self.import_us_companies(campaign, "UI", 2)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            active = web.handle("GET", f"/leads?campaign={campaign}").body
            self.assertIn("Remove All Active Companies", active)
            self.engine.remove_companies_from_campaign(campaign, ids)
            trashed = web.handle("GET", f"/leads?campaign={campaign}").body
            self.assertIn("Restore Selected", trashed)
            self.assertIn("Restore All", trashed)
            self.assertIn("Permanently deletes", trashed)
            self.assertIn('data-return-anchor="recently-deleted-companies"', trashed)
            self.assertIn("scrollTo", trashed)
        finally:
            web.close()

    def test_settings_trash_hides_nonrestorable_resources_and_displays_deadline(self):
        template_id, _ = self.engine.add_template("Trash template", "Hi", "Body")
        self.engine.delete_template(template_id)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            visible = web.handle("GET", "/templates").body
            self.assertIn("Permanently deletes", visible)
            self.assertIn("Trash template", visible)
            self.db.execute("UPDATE templates SET restorable=0,purged_at=? WHERE id=?", (utc_now(), template_id))
            hidden = web.handle("GET", "/templates").body
            self.assertNotIn("Trash template", hidden)
        finally:
            web.close()


if __name__ == "__main__":
    unittest.main()
