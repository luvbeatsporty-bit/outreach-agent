from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.geography import entity_for_id, location_display
from app.geography_boundary import (
    GEOGRAPHY_UNVERIFIED,
    IN_SCOPE,
    OUTSIDE_GEOGRAPHY,
    effective_geography_scopes,
    validate_lead_geography,
)
from app.models import CampaignConfig, Lead
from app.openai_provider import CANDIDATE_SCHEMA, OpenAISearchProvider
from app.providers import FakeEmailProvider, FakeResearchProvider, FakeSearchProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class _RecordingPlannerClient:
    """Local-only OpenAI-client double; it never opens a network connection."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.settings = type("Settings", (), {"schema_model": "local-test"})()

    def structured(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "queries": [
                {"query": "golf courses London England United Kingdom", "region": "London", "purpose": "official sites", "source_focus": "official sites"},
                {"query": "private golf clubs Greater London", "region": "Greater London", "purpose": "private clubs", "source_focus": "associations"},
                {"query": "golf resorts London England", "region": "London", "purpose": "resorts", "source_focus": "official sites"},
            ],
            "coverage_notes": ["local test only"],
        }, [], {"response_id": "local-test"}

    def set_scope(self, *_args):
        pass


class _RecordingResearch(FakeResearchProvider):
    def __init__(self) -> None:
        self.company_names: list[str] = []

    def research_company(self, lead, fields, notes):
        self.company_names.append(lead.company_name)
        return {field: f"local:{field}" for field in fields}


class GeographyBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "boundary.sqlite3")
        self.email = FakeEmailProvider()

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    @staticmethod
    def loc(code: str) -> dict:
        entity = entity_for_id(code)
        assert entity is not None, code
        return location_display(entity)

    def london_config(self, **changes) -> CampaignConfig:
        values = {
            "name": "London-only golf courses",
            "customer_type": "Golf Course",
            "icp_description": "Commercial golf courses with official websites",
            "country": "United Kingdom",
            "country_code": "GB",
            "admin_level_1": ["England"],
            "admin_level_2": ["Greater London"],
            "cities": ["London"],
            "selected_locations": [self.loc("GB-ENG"), self.loc("GB-ENG-LND"), self.loc("GB-ENG-LND-LON")],
            "research_fields": ["Company Name"],
            "research_mode": "manual_add",
        }
        values.update(changes)
        return CampaignConfig(**values)

    @staticmethod
    def lead(name: str, *, country: str = "United Kingdom", country_code: str = "GB", admin1: str = "England", admin1_code: str = "GB-ENG", admin2: str = "Greater London", admin2_code: str = "GB-ENG-LND", city: str = "London", city_code: str = "GB-ENG-LND-LON") -> Lead:
        return Lead(
            external_id=f"lead-{name.lower().replace(' ', '-')}",
            company_name=name,
            website=f"https://{name.lower().replace(' ', '-')}.example.test",
            country=country,
            admin_level_1=admin1,
            city=city,
            customer_type="Golf Course",
            qualification_status="QUALIFIED",
            qualification_reason="local fixture",
            qualification_confidence=0.95,
            country_code=country_code,
            admin_level_1_code=admin1_code,
            admin_level_2=admin2,
            admin_level_2_code=admin2_code,
            city_code=city_code,
        )

    def test_london_only_validator_matrix_and_parent_scope(self):
        config = self.london_config().to_dict()
        cases = {
            "London": (self.lead("London Test Golf Club"), IN_SCOPE, "WITHIN_SELECTED_SCOPE", ""),
            "Manchester": (self.lead("Manchester Test Golf Club", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN"), OUTSIDE_GEOGRAPHY, "CITY_OUTSIDE_SELECTED_SCOPE", "city"),
            "Surrey": (self.lead("Surrey Test Golf Club", admin2="Surrey", admin2_code="GB-SRY", city="Guildford", city_code=""), OUTSIDE_GEOGRAPHY, "CITY_OUTSIDE_SELECTED_SCOPE", "city"),
            "Unknown City": (self.lead("Unknown City Golf Club", city="UNKNOWN", city_code=""), GEOGRAPHY_UNVERIFIED, "CITY_NOT_VERIFIED", "city"),
            "London Ontario": (self.lead("London Ontario Golf Club", country="Canada", country_code="CA", admin1="Ontario", admin1_code="CA-ON", admin2="", admin2_code="", city="London", city_code=""), OUTSIDE_GEOGRAPHY, "COUNTRY_MISMATCH", "country"),
        }
        for label, (lead, status, reason, failed_level) in cases.items():
            with self.subTest(label=label):
                result = validate_lead_geography(config, lead)
                self.assertEqual(result.status, status)
                self.assertEqual(result.reason, reason)
                self.assertEqual(result.failed_level, failed_level)

        england = self.london_config(
            name="Entire England",
            admin_level_2=[],
            cities=[],
            selected_locations=[self.loc("GB-ENG")],
        ).to_dict()
        manchester = self.lead("Manchester Under England", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")
        self.assertEqual(validate_lead_geography(england, manchester).status, IN_SCOPE)
        self.assertEqual([scope["external_code"] for scope in effective_geography_scopes(config)], ["GB-ENG-LND-LON"])
        self.assertEqual([scope["external_code"] for scope in effective_geography_scopes(england)], ["GB-ENG"])

    def test_multiple_branches_preserve_deepest_scope_per_branch(self):
        config = CampaignConfig(
            name="California plus Las Vegas",
            customer_type="Golf Course",
            icp_description="Commercial courses",
            country="United States",
            country_code="US",
            admin_level_1=["California", "Nevada"],
            cities=["Las Vegas"],
            selected_locations=[self.loc("US-CA"), self.loc("US-NV"), self.loc("US-NV-LAS")],
        ).to_dict()
        self.assertEqual([scope["external_code"] for scope in effective_geography_scopes(config)], ["US-CA", "US-NV-LAS"])
        los_angeles = self.lead("Los Angeles Golf Club", country="United States", country_code="US", admin1="California", admin1_code="US-CA", admin2="Los Angeles County", admin2_code="US-CA-LA", city="Los Angeles", city_code="US-CA-LA-LAX")
        las_vegas = self.lead("Las Vegas Golf Club", country="United States", country_code="US", admin1="Nevada", admin1_code="US-NV", admin2="", admin2_code="", city="Las Vegas", city_code="US-NV-LAS")
        arizona = self.lead("Arizona Golf Club", country="United States", country_code="US", admin1="Arizona", admin1_code="US-AZ", admin2="", admin2_code="", city="", city_code="")
        self.assertEqual(validate_lead_geography(config, los_angeles).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(config, las_vegas).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(config, arizona).status, OUTSIDE_GEOGRAPHY)

    def test_fake_discovery_uses_validator_before_qualification_and_research(self):
        london = self.lead("London Discovery Golf Club")
        manchester = self.lead("Manchester Discovery Golf Club", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")
        unknown = self.lead("Unknown Discovery Golf Club", city="UNKNOWN", city_code="")
        ontario = self.lead("Ontario Discovery Golf Club", country="Canada", country_code="CA", admin1="Ontario", admin1_code="CA-ON", admin2="", admin2_code="", city="London", city_code="")
        research = _RecordingResearch()
        engine = CampaignEngine(self.db, search=FakeSearchProvider([london, manchester, unknown, ontario]), research=research, email=self.email)
        campaign_id = engine.create_campaign(self.london_config())
        result = engine.discover(campaign_id)
        self.assertEqual(result["candidate"], 4)
        self.assertEqual(result["qualified"], 1)
        self.assertEqual(result["excluded"], 2)
        self.assertEqual(result["needs_review"], 1)
        rows = self.db.fetchall("SELECT c.company_name,c.geography_status,c.geography_validation_reason,cc.qualification_status FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=? ORDER BY c.company_name", (campaign_id,))
        self.assertEqual({row["company_name"]: (row["geography_status"], row["qualification_status"]) for row in rows}, {
            "London Discovery Golf Club": (IN_SCOPE, "qualified"),
            "Manchester Discovery Golf Club": (OUTSIDE_GEOGRAPHY, "excluded"),
            "Ontario Discovery Golf Club": (OUTSIDE_GEOGRAPHY, "excluded"),
            "Unknown Discovery Golf Club": (GEOGRAPHY_UNVERIFIED, "uncertain"),
        })
        engine.research_campaign(campaign_id)
        self.assertEqual(research.company_names, ["London Discovery Golf Club"])
        self.assertEqual(self.email.sent, [])

    def test_csv_upload_and_manual_add_share_hard_boundary(self):
        source = Path(self.temp.name) / "london-boundary.csv"
        rows = [
            ["London Upload Golf Club", "United Kingdom", "GB", "England", "GB-ENG", "Greater London", "GB-ENG-LND", "London", "GB-ENG-LND-LON"],
            ["Manchester Upload Golf Club", "United Kingdom", "GB", "England", "GB-ENG", "Greater Manchester", "GB-ENG-GTM", "Manchester", "GB-ENG-GTM-MAN"],
            ["Unknown Upload Golf Club", "United Kingdom", "GB", "England", "GB-ENG", "Greater London", "GB-ENG-LND", "UNKNOWN", ""],
            ["Ontario Upload Golf Club", "Canada", "CA", "Ontario", "CA-ON", "", "", "London", ""],
            ["Empty Geography Upload Golf Club", "", "", "", "", "", "", "", ""],
        ]
        with source.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["Company", "Country", "Country Code", "State", "State Code", "Admin Level 2", "Admin Level 2 Code", "City", "City Code"])
            writer.writerows(rows)
        engine = CampaignEngine(self.db, email=self.email)
        campaign_id = engine.create_campaign(self.london_config())
        result = engine.import_existing_research(campaign_id, str(source), mode="UPLOAD_ONLY")
        self.assertEqual(result["imported"], 5)
        statuses = {row["company_name"]: row["geography_status"] for row in self.db.fetchall("SELECT company_name,geography_status FROM companies ORDER BY company_name")}
        self.assertEqual(statuses, {
            "London Upload Golf Club": IN_SCOPE,
            "Manchester Upload Golf Club": OUTSIDE_GEOGRAPHY,
            "Unknown Upload Golf Club": GEOGRAPHY_UNVERIFIED,
            "Ontario Upload Golf Club": OUTSIDE_GEOGRAPHY,
            "Empty Geography Upload Golf Club": GEOGRAPHY_UNVERIFIED,
        })
        self.assertEqual(self.email.sent, [])

        for expected, lead in [
            (IN_SCOPE, self.lead("Manual London Golf Club")),
            (OUTSIDE_GEOGRAPHY, self.lead("Manual Manchester Golf Club", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")),
            (GEOGRAPHY_UNVERIFIED, self.lead("Manual Unknown Golf Club", city="UNKNOWN", city_code="")),
        ]:
            manual_campaign = engine.create_campaign(self.london_config(name=f"Manual {expected}"))
            added = engine.add_manual_lead(manual_campaign, lead)
            self.assertEqual(added["geography"]["status"], expected)
        self.assertEqual(self.email.sent, [])

    def test_web_pages_show_boundary_status_and_hold_unverified_geography(self):
        source = Path(self.temp.name) / "web-boundary.csv"
        source.write_text(
            "Company,Country,Country Code,State,State Code,Admin Level 2,Admin Level 2 Code,City,City Code\n"
            "London Web Golf Club,United Kingdom,GB,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON\n"
            "Unknown Web Golf Club,United Kingdom,GB,England,GB-ENG,Greater London,GB-ENG-LND,UNKNOWN,\n",
            encoding="utf-8",
        )
        engine = CampaignEngine(self.db)
        campaign_id = engine.create_campaign(self.london_config())
        engine.import_existing_research(campaign_id, str(source))
        web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())
        leads = web.handle("GET", f"/leads?campaign={campaign_id}")
        review = web.handle("GET", "/human-review")
        self.assertEqual(leads.status, 200)
        self.assertIn(IN_SCOPE, leads.body)
        self.assertIn(GEOGRAPHY_UNVERIFIED, leads.body)
        self.assertIn("CITY_NOT_VERIFIED", leads.body)
        self.assertEqual(review.status, 200)
        self.assertIn("Unknown Web Golf Club", review.body)
        self.assertIn(GEOGRAPHY_UNVERIFIED, review.body)
        self.assertIn("CITY_NOT_VERIFIED", review.body)
        self.assertNotIn(f'/human-review/{campaign_id}/', review.body)

    def test_openai_planning_payload_and_candidate_schema_keep_typed_geography(self):
        properties = CANDIDATE_SCHEMA["properties"]["candidates"]["items"]["properties"]
        for field in ("country_code", "admin_level_1", "admin_level_1_code", "admin_level_2", "admin_level_2_code", "city", "city_code"):
            self.assertIn(field, properties)
        client = _RecordingPlannerClient()
        config = self.london_config().to_dict()
        plan = OpenAISearchProvider(client).plan(config)
        self.assertEqual(len(plan["queries"]), 3)
        payload = json.loads(client.calls[0]["input_text"])
        self.assertEqual(payload["country"], "United Kingdom")
        self.assertEqual(payload["regions"], ["England"])
        self.assertEqual(payload["cities"], ["London"])
        self.assertEqual([item["external_code"] for item in payload["selected_locations"]], ["GB-ENG", "GB-ENG-LND", "GB-ENG-LND-LON"])
        self.assertEqual(payload["selected_locations"][-1]["hierarchy"], ["United Kingdom", "England", "Greater London", "London"])


if __name__ == "__main__":
    unittest.main()
