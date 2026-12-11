from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.geography import entity_for_id, location_display
from app.geography_boundary import GEOGRAPHY_UNVERIFIED, IN_SCOPE
from app.models import CampaignConfig, Lead
from app.no_ai import NoAIResearchProvider, NoAISearchProvider
from app.providers import FakeEmailProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class QualificationGateTest(unittest.TestCase):
    """Regression tests for Geography -> Qualification as two separate gates."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "qualification.sqlite3")
        # Provider=none is deliberately the default fixture. These tests prove
        # user-provided reachability/location facts cannot fabricate business fit.
        self.engine = CampaignEngine(
            self.db,
            search=NoAISearchProvider(),
            research=NoAIResearchProvider(),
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

    def campaign(self, **changes: object) -> str:
        values: dict[str, object] = {
            "name": "UK Golf Courses Test",
            "customer_type": "Golf Course",
            "icp_description": "Commercial golf courses with official websites",
            "country": "United Kingdom",
            "country_code": "GB",
            "admin_level_1": ["England"],
            "admin_level_2": ["Greater London", "West Berkshire"],
            "selected_locations": [self.loc("GB-ENG-LND"), self.loc("GB-WBK")],
            "research_mode": "research_workspace",
        }
        values.update(changes)
        return self.engine.create_campaign(CampaignConfig(**values))

    def upload(self, campaign_id: str, name: str, csv: str) -> dict:
        path = Path(self.temp.name) / name
        path.write_text(csv, encoding="utf-8")
        return self.engine.import_existing_research(campaign_id, str(path), source_file=name)

    def contact(self, campaign_id: str, company_name: str):
        return self.db.fetchone(
            "SELECT c.company_name,c.geography_status AS company_geo,cc.geography_status,"
            "cc.qualification_status,cc.qualification_reason,cc.qualification_evidence_json,"
            "cc.qualification_updated_at FROM companies c JOIN campaign_contacts cc "
            "ON cc.company_id=c.id WHERE cc.campaign_id=? AND c.company_name=?",
            (campaign_id, company_name),
        )

    def test_current_fixture_is_in_scope_but_needs_review_without_business_evidence(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "current-fixture.csv", """Company,Website,Country,Region / City,Contact,Email
AtlasBridge Commerce,https://atlasbridge.example.test,United Kingdom,West Berkshire / Thatcham,Alex,alex@atlasbridge.example.test
BlueHarbor Industrial Solutions,https://blueharbor.example.test,United Kingdom,Greater London / Westminster,Blair,blair@blueharbor.example.test
GreenForge Manufacturing,https://greenforge.example.test,United Kingdom,West Berkshire / Newbury,Casey,casey@greenforge.example.test
Northstar Automation Labs,https://northstar.example.test,United Kingdom,Greater London / London,Drew,drew@northstar.example.test
NovaPeak Technology Group,https://novapeak.example.test,United Kingdom,Greater London / London,Evan,evan@novapeak.example.test
""")
        rows = self.db.fetchall(
            "SELECT c.company_name,cc.geography_status,cc.qualification_status,cc.qualification_reason "
            "FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id WHERE cc.campaign_id=? ORDER BY c.company_name",
            (campaign,),
        )
        self.assertEqual(len(rows), 5)
        self.assertEqual({row["geography_status"] for row in rows}, {IN_SCOPE})
        self.assertEqual({row["qualification_status"] for row in rows}, {"needs_review"})
        self.assertTrue(all("matches Customer Type: Golf Course" in row["qualification_reason"] for row in rows))
        overview = self.engine.research_workspace(campaign)
        self.assertEqual((overview["companies"], overview["in_scope"], overview["qualified"], overview["qualification_review"]), (5, 5, 0, 5))

    def test_explicit_golf_course_business_evidence_qualifies(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "golf-course.csv", "Company,Website,Country,Region / City,Business Type\nRoyal Course,https://royal.example.test,United Kingdom,Greater London / London,Golf Course\n")
        row = self.contact(campaign, "Royal Course")
        self.assertEqual(row["geography_status"], IN_SCOPE)
        self.assertEqual(row["qualification_status"], "qualified")
        self.assertIn("Explicit evidence matches Customer Type: Golf Course.", row["qualification_reason"])
        self.assertTrue(row["qualification_evidence_json"])
        self.assertTrue(row["qualification_updated_at"])

    def test_explicit_manufacturing_is_disqualified_while_geography_remains_in_scope(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "manufacturing.csv", "Company,Website,Country,Region / City,Business Type\nGreenForge Manufacturing,https://greenforge.example.test,United Kingdom,West Berkshire / Newbury,Manufacturing\n")
        row = self.contact(campaign, "GreenForge Manufacturing")
        self.assertEqual(row["geography_status"], IN_SCOPE)
        self.assertEqual(row["company_geo"], IN_SCOPE)
        self.assertEqual(row["qualification_status"], "disqualified")
        self.assertEqual(row["qualification_reason"], "CUSTOMER_TYPE_MISMATCH")
        self.assertEqual(self.engine.research_workspace(campaign)["disqualified"], 1)

    def test_contact_email_and_no_provider_do_not_qualify_an_upload(self) -> None:
        campaign = self.campaign()
        self.assertFalse(self.engine.agent_research_available())
        self.upload(campaign, "reachable.csv", "Company,Website,Country,Region / City,Contact,Email\nReachable Company,https://reachable.example.test,United Kingdom,Greater London / London,Pat Lee,pat@reachable.example.test\n")
        row = self.contact(campaign, "Reachable Company")
        self.assertEqual(row["geography_status"], IN_SCOPE)
        self.assertEqual(row["qualification_status"], "needs_review")
        self.assertIn("Insufficient evidence", row["qualification_reason"])

    def test_manual_add_uses_the_same_evidence_based_qualification_gate(self) -> None:
        campaign = self.campaign()
        added = self.engine.add_manual_lead(campaign, Lead(
            "manual-no-evidence", "Manual Reachable Company", "https://manual.example.test",
            "United Kingdom", "England", "London", "Golf Course", "", [],
            contact_name="Morgan", business_email="morgan@manual.example.test",
            country_code="GB", admin_level_1_code="GB-ENG", admin_level_2="Greater London",
            admin_level_2_code="GB-ENG-LND", city_code="GB-ENG-LND-LON",
        ))
        self.assertEqual(added["geography"]["status"], IN_SCOPE)
        self.assertEqual(added["status"], "needs_review")

    def test_new_manual_research_evidence_requalifies_the_company(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "needs-evidence.csv", "Company,Website,Country,Region / City\nNeeds Evidence,https://needs-evidence.example.test,United Kingdom,Greater London / London\n")
        self.assertEqual(self.contact(campaign, "Needs Evidence")["qualification_status"], "needs_review")
        self.engine.edit_research(
            campaign, "Needs Evidence", field_name="Business Type", value="Golf Course",
            status="VERIFIED_PUBLIC", source_url="https://needs-evidence.example.test/about",
        )
        row = self.contact(campaign, "Needs Evidence")
        self.assertEqual(row["qualification_status"], "qualified")
        self.assertIn("Explicit evidence matches", row["qualification_reason"])

    def test_undo_of_new_business_evidence_requalifies_to_needs_review(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "base.csv", "Company,Website,Country,Region / City\nUndo Evidence,https://undo.example.test,United Kingdom,Greater London / London\n")
        evidence = self.upload(campaign, "evidence.csv", "Company,Website,Country,Region / City,Business Type\nUndo Evidence,https://undo.example.test,United Kingdom,Greater London / London,Golf Course\n")
        self.assertEqual(self.contact(campaign, "Undo Evidence")["qualification_status"], "qualified")
        self.engine.undo_research_import(campaign, evidence["job_id"])
        row = self.contact(campaign, "Undo Evidence")
        self.assertEqual(row["geography_status"], IN_SCOPE)
        self.assertEqual(row["qualification_status"], "needs_review")

    def test_customer_type_change_requalifies_active_campaign_companies(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "course.csv", "Company,Website,Country,Region / City,Business Type\nChanging Target,https://changing-target.example.test,United Kingdom,Greater London / London,Golf Course\n")
        self.assertEqual(self.contact(campaign, "Changing Target")["qualification_status"], "qualified")
        result = self.engine.update_campaign_qualification_config(campaign, customer_type="Manufacturing")
        self.assertTrue(result["changed"])
        self.assertEqual(result["requalified"], 1)
        row = self.contact(campaign, "Changing Target")
        self.assertEqual(row["qualification_status"], "disqualified")
        self.assertEqual(row["qualification_reason"], "CUSTOMER_TYPE_MISMATCH")

    def test_unknown_geography_remains_geography_review_not_qualified(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "unknown-location.csv", "Company,Website,Country,Region / City\nUnknown Location,https://unknown.example.test,United Kingdom,Not A Verified Place\n")
        row = self.contact(campaign, "Unknown Location")
        self.assertEqual(row["geography_status"], GEOGRAPHY_UNVERIFIED)
        self.assertEqual(row["qualification_status"], "needs_review")

    def test_workspace_shows_disqualification_metric_and_human_reason(self) -> None:
        campaign = self.campaign()
        self.upload(campaign, "ui-reason.csv", "Company,Website,Country,Region / City,Business Type\nMismatch For UI,https://mismatch.example.test,United Kingdom,Greater London / London,Manufacturing\n")
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/leads?campaign={campaign}")
            self.assertEqual(page.status, 200)
            self.assertIn("Disqualified", page.body)
            self.assertIn("DISQUALIFIED", page.body)
            self.assertIn("CUSTOMER_TYPE_MISMATCH", page.body)
            self.assertIn("Needs Review", page.body)
        finally:
            web.close()


if __name__ == "__main__":
    unittest.main()
