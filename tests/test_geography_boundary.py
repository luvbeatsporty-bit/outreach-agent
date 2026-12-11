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

    def england_config(self, **changes) -> CampaignConfig:
        values = {
            "name": "England-wide golf courses",
            "customer_type": "Golf Course",
            "icp_description": "Commercial golf courses with official websites",
            "country": "United Kingdom",
            "country_code": "GB",
            "admin_level_1": ["England"],
            "admin_level_2": [],
            "cities": [],
            "selected_locations": [self.loc("GB-ENG")],
            "research_fields": ["Company Name"],
            "research_mode": "manual_add",
        }
        values.update(changes)
        return CampaignConfig(**values)

    def test_every_verified_scope_depth_has_parent_coverage_and_strict_exclusion(self):
        config = self.england_config().to_dict()
        for label, lead in (
            ("London", self.lead("England London", admin2="Greater London", admin2_code="GB-ENG-LND", city="London", city_code="GB-ENG-LND-LON")),
            ("Manchester", self.lead("England Manchester", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")),
        ):
            with self.subTest(label=label):
                result = validate_lead_geography(config, lead)
                self.assertEqual(result.status, IN_SCOPE)
                self.assertEqual(result.reason, "WITHIN_SELECTED_SCOPE")
        scotland = self.lead("Scotland Edinburgh", admin1="Scotland", admin1_code="GB-SCT", admin2="Edinburgh, City of", admin2_code="GB-EDH", city="", city_code="")
        self.assertEqual(validate_lead_geography(config, scotland).status, OUTSIDE_GEOGRAPHY)

        london_config = self.england_config(
            name="Greater London final scope", admin_level_1=["England"],
            admin_level_2=["Greater London"], selected_locations=[self.loc("GB-ENG-LND")],
        ).to_dict()
        self.assertEqual(validate_lead_geography(london_config, self.lead("London under Greater London")).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(london_config, self.lead("Manchester outside Greater London", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")).status, OUTSIDE_GEOGRAPHY)
        unknown = self.lead("Unknown under England", city="UNKNOWN", city_code="")
        self.assertEqual(validate_lead_geography(config, unknown).status, GEOGRAPHY_UNVERIFIED)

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

        # A parent final scope can coexist with a deeper node in another branch:
        # England is all in scope, while only Edinburgh is selected in Scotland.
        uk_config = self.england_config(
            name="Entire England plus Edinburgh",
            selected_locations=[self.loc("GB-ENG"), self.loc("GB-EDH")],
        ).to_dict()
        self.assertEqual([scope["external_code"] for scope in effective_geography_scopes(uk_config)], ["GB-EDH", "GB-ENG"])
        edinburgh = self.lead("Edinburgh Golf Club", admin1="Scotland", admin1_code="GB-SCT", admin2="Edinburgh, City of", admin2_code="GB-EDH", city="", city_code="")
        glasgow = self.lead("Glasgow Golf Club", admin1="Scotland", admin1_code="GB-SCT", admin2="Glasgow City", admin2_code="GB-GLG", city="", city_code="")
        self.assertEqual(validate_lead_geography(uk_config, self.lead("England Branch London")).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(uk_config, edinburgh).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(uk_config, glasgow).status, OUTSIDE_GEOGRAPHY)

    def test_multiple_sibling_area_scopes_are_a_union_for_upload_and_manual_add(self):
        config = self.london_config(
            name="Greater London plus Greater Manchester",
            admin_level_2=["Greater London", "Greater Manchester"],
            cities=[],
            selected_locations=[self.loc("GB-ENG-LND"), self.loc("GB-ENG-GTM")],
        )
        scope = config.to_dict()
        london = self.lead("London union", city="London", city_code="GB-ENG-LND-LON")
        manchester = self.lead("Manchester union", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")
        birmingham = self.lead("Birmingham outside", admin2="Birmingham", admin2_code="GB-BIR", city="", city_code="")
        self.assertEqual(validate_lead_geography(scope, london).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(scope, manchester).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(scope, birmingham).status, OUTSIDE_GEOGRAPHY)

        source = Path(self.temp.name) / "multi-area-boundary.csv"
        source.write_text(
            "Company,Country,Country Code,State,State Code,Admin Level 2,Admin Level 2 Code,City,City Code\n"
            "London Upload,United Kingdom,GB,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON\n"
            "Manchester Upload,United Kingdom,GB,England,GB-ENG,Greater Manchester,GB-ENG-GTM,Manchester,GB-ENG-GTM-MAN\n"
            "Birmingham Upload,United Kingdom,GB,England,GB-ENG,Birmingham,GB-BIR,,\n",
            encoding="utf-8",
        )
        engine = CampaignEngine(self.db, email=self.email)
        campaign_id = engine.create_campaign(config)
        engine.import_existing_research(campaign_id, str(source), mode="UPLOAD_ONLY")
        statuses = {
            row["company_name"]: row["geography_status"]
            for row in self.db.fetchall("SELECT company_name,geography_status FROM companies ORDER BY company_name")
        }
        self.assertEqual(statuses, {
            "London Upload": IN_SCOPE,
            "Manchester Upload": IN_SCOPE,
            "Birmingham Upload": OUTSIDE_GEOGRAPHY,
        })

        for expected, lead in ((IN_SCOPE, london), (IN_SCOPE, manchester), (OUTSIDE_GEOGRAPHY, birmingham)):
            manual_campaign = engine.create_campaign(self.london_config(
                name=f"Manual union {lead.company_name}",
                admin_level_2=["Greater London", "Greater Manchester"], cities=[],
                selected_locations=[self.loc("GB-ENG-LND"), self.loc("GB-ENG-GTM")],
            ))
            self.assertEqual(engine.add_manual_lead(manual_campaign, lead)["geography"]["status"], expected)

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
            "Unknown Discovery Golf Club": (GEOGRAPHY_UNVERIFIED, "needs_review"),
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

    def test_england_scope_upload_and_manual_add_share_parent_semantics(self):
        source = Path(self.temp.name) / "england-boundary.csv"
        source.write_text(
            "Company,Country,Country Code,State,State Code,Admin Level 2,Admin Level 2 Code,City,City Code\n"
            "London England Golf Club,United Kingdom,GB,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON\n"
            "Manchester England Golf Club,United Kingdom,GB,England,GB-ENG,Greater Manchester,GB-ENG-GTM,Manchester,GB-ENG-GTM-MAN\n"
            "Glasgow Scotland Golf Club,United Kingdom,GB,Scotland,GB-SCT,Glasgow,GB-SCT-GLG,Glasgow,GB-SCT-GLG-GLA\n"
            "Unknown England Golf Club,United Kingdom,GB,England,GB-ENG,Greater London,GB-ENG-LND,UNKNOWN,\n",
            encoding="utf-8",
        )
        engine = CampaignEngine(self.db, email=self.email)
        campaign_id = engine.create_campaign(self.england_config())
        result = engine.import_existing_research(campaign_id, str(source), mode="UPLOAD_ONLY")
        self.assertEqual(result["imported"], 4)
        statuses = {row["company_name"]: row["geography_status"] for row in self.db.fetchall("SELECT company_name,geography_status FROM companies ORDER BY company_name")}
        self.assertEqual(statuses, {
            "London England Golf Club": IN_SCOPE,
            "Manchester England Golf Club": IN_SCOPE,
            "Glasgow Scotland Golf Club": OUTSIDE_GEOGRAPHY,
            "Unknown England Golf Club": GEOGRAPHY_UNVERIFIED,
        })
        for expected, lead in (
            (IN_SCOPE, self.lead("Manual England London")),
            (IN_SCOPE, self.lead("Manual England Manchester", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")),
            (OUTSIDE_GEOGRAPHY, self.lead("Manual Scotland", admin1="Scotland", admin1_code="GB-SCT", admin2="Edinburgh, City of", admin2_code="GB-EDH", city="", city_code="")),
            (GEOGRAPHY_UNVERIFIED, self.lead("Manual England Unknown", city="UNKNOWN", city_code="")),
        ):
            manual_campaign = engine.create_campaign(self.england_config(name=f"Manual {expected} {lead.company_name}"))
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
        self.assertIn(f'/human-review/{campaign_id}/', review.body)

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

        england_client = _RecordingPlannerClient()
        england_payload = json.loads(OpenAISearchProvider(england_client).plan(self.england_config().to_dict()) and england_client.calls[0]["input_text"])
        self.assertEqual(england_payload["cities"], [])
        self.assertEqual([scope["external_code"] for scope in england_payload["research_scopes"]], ["GB-ENG"])
        self.assertEqual(england_payload["research_scopes"][0]["level"], "admin_level_1")
        self.assertIn("throughout United Kingdom › England", england_payload["geography_instruction"])
        self.assertIn("do not narrow a parent scope", england_client.calls[0]["instructions"])

        union_client = _RecordingPlannerClient()
        union_config = self.london_config(
            name="London and Manchester research",
            admin_level_2=["Greater London", "Greater Manchester"],
            cities=[],
            selected_locations=[self.loc("GB-ENG-LND"), self.loc("GB-ENG-GTM")],
        ).to_dict()
        OpenAISearchProvider(union_client).plan(union_config)
        union_payload = json.loads(union_client.calls[0]["input_text"])
        self.assertEqual(
            [scope["external_code"] for scope in union_payload["research_scopes"]],
            ["GB-ENG-GTM", "GB-ENG-LND"],
        )
        self.assertIn("Greater London", union_payload["geography_instruction"])
        self.assertIn("Greater Manchester", union_payload["geography_instruction"])
        self.assertIn(" or ", union_payload["geography_instruction"])

    def test_existing_campaign_geography_edit_revalidates_boundary_and_invalidates_stale_queue(self):
        england = self.london_config(
            name="Editable England",
            admin_level_1=["England"], admin_level_2=[], cities=[], selected_locations=[self.loc("GB-ENG")],
        )
        engine = CampaignEngine(self.db, email=self.email)
        campaign_id = engine.create_campaign(england)
        source = Path(self.temp.name) / "editable-england.csv"
        source.write_text(
            "Company,Country,Country Code,State,State Code,Admin Level 2,Admin Level 2 Code,City,City Code\n"
            "London Club,United Kingdom,GB,England,GB-ENG,Greater London,GB-ENG-LND,London,GB-ENG-LND-LON\n"
            "Manchester Club,United Kingdom,GB,England,GB-ENG,Greater Manchester,GB-ENG-GTM,Manchester,GB-ENG-GTM-MAN\n"
            "Glasgow Club,United Kingdom,GB,Scotland,GB-SCT,Glasgow City,GB-GLG,Glasgow,GB-GLG-GLA\n",
            encoding="utf-8",
        )
        engine.import_existing_research(campaign_id, str(source), mode="UPLOAD_ONLY")
        now = "2026-08-17T00:00:00+00:00"
        company_id = self.db.fetchone("SELECT id FROM companies WHERE company_name='London Club'")["id"]
        self.db.execute("UPDATE campaigns SET production_approved_at=?,production_approval_snapshot_json=? WHERE id=?", (now, "[]", campaign_id))
        self.db.execute("INSERT INTO production_queue(id,campaign_id,company_id,contact_id,draft_id,draft_version,sender_account_id,recipient_email_snapshot,subject_snapshot,body_snapshot,tracking_reference,tracking_url_snapshot,idempotency_key,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("pq-stale", campaign_id, company_id, None, "draft-stale", 1, "sender", "lead@example.test", "Subject", "Body", "track", "https://track.example.test/x", "idem-stale", "READY", now, now))

        web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())
        editor = web.handle("GET", f"/campaigns/{campaign_id}/geography/edit")
        self.assertEqual(editor.status, 200)
        for text in ("Edit Campaign Geography", "Selected Research Areas", "Change", "Remove", "initial_selected", "GB-ENG"):
            self.assertIn(text, editor.body)

        greater_london = self.loc("GB-ENG-LND")
        response = web.handle("POST", f"/campaigns/{campaign_id}/geography", {
            "country_code": "GB", "geography_scope": "selected_regions",
            "geography_entities_json": json.dumps([greater_london]),
        }, {})
        self.assertEqual(response.status, 303)
        config = engine.campaign(campaign_id)["config"]
        self.assertEqual([item["external_code"] for item in config["selected_locations"]], ["GB-ENG-LND"])
        statuses = {row["company_name"]: row["geography_status"] for row in self.db.fetchall("SELECT c.company_name,cc.geography_status FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=?", (campaign_id,))}
        self.assertEqual(statuses, {"London Club": IN_SCOPE, "Manchester Club": OUTSIDE_GEOGRAPHY, "Glasgow Club": OUTSIDE_GEOGRAPHY})
        campaign = engine.campaign(campaign_id)
        self.assertIsNone(campaign["production_approved_at"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM production_queue WHERE campaign_id=?", (campaign_id,))["n"], 0)
        audit = self.db.fetchone("SELECT details_json FROM audit_logs WHERE campaign_id=? AND event_type='Campaign Geography Updated' ORDER BY rowid DESC", (campaign_id,))
        self.assertIsNotNone(audit)
        self.assertTrue(json.loads(audit["details_json"])["production_reapproval_required"])


    def test_parent_child_replacement_preserves_other_branch_and_recomputes_boundary(self):
        engine = CampaignEngine(self.db, email=self.email)
        campaign_id = engine.create_campaign(self.london_config(
            name="Branch replacement",
            admin_level_1=["England", "Scotland"],
            admin_level_2=["Greater London", "Edinburgh, City of"],
            cities=[],
            selected_locations=[self.loc("GB-ENG-LND"), self.loc("GB-EDH")],
        ))

        initial = engine.campaign(campaign_id)["config"]
        self.assertEqual([item["external_code"] for item in effective_geography_scopes(initial)], ["GB-EDH", "GB-ENG-LND"])

        # Replace the England branch with two specific England children; the
        # independent Scotland branch remains untouched.
        engine.update_campaign_geography(
            campaign_id, country_code="GB", geography_scope="selected_regions",
            selected_locations=[self.loc("GB-ENG-LND"), self.loc("GB-ENG-GTM"), self.loc("GB-EDH")],
        )
        specific = engine.campaign(campaign_id)["config"]
        self.assertEqual(
            [item["external_code"] for item in effective_geography_scopes(specific)],
            ["GB-EDH", "GB-ENG-GTM", "GB-ENG-LND"],
        )
        self.assertEqual(validate_lead_geography(specific, self.lead("London", city="London", city_code="GB-ENG-LND-LON")).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(specific, self.lead("Manchester", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(specific, self.lead("Glasgow", admin1="Scotland", admin1_code="GB-SCT", admin2="Glasgow City", admin2_code="GB-GLG", city="Glasgow", city_code="GB-GLG-GLA")).status, OUTSIDE_GEOGRAPHY)

        # Replace only the England children with their parent.  Edinburgh stays
        # selected as its own Scotland branch.
        engine.update_campaign_geography(
            campaign_id, country_code="GB", geography_scope="selected_regions",
            selected_locations=[self.loc("GB-ENG"), self.loc("GB-EDH")],
        )
        parent = engine.campaign(campaign_id)["config"]
        self.assertEqual([item["external_code"] for item in parent["selected_locations"]], ["GB-ENG", "GB-EDH"])
        self.assertEqual(validate_lead_geography(parent, self.lead("Manchester", admin2="Greater Manchester", admin2_code="GB-ENG-GTM", city="Manchester", city_code="GB-ENG-GTM-MAN")).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(parent, self.lead("Edinburgh", admin1="Scotland", admin1_code="GB-SCT", admin2="Edinburgh, City of", admin2_code="GB-EDH", city="", city_code="")).status, IN_SCOPE)
        self.assertEqual(validate_lead_geography(parent, self.lead("Glasgow", admin1="Scotland", admin1_code="GB-SCT", admin2="Glasgow City", admin2_code="GB-GLG", city="Glasgow", city_code="GB-GLG-GLA")).status, OUTSIDE_GEOGRAPHY)


if __name__ == "__main__":
    unittest.main()
