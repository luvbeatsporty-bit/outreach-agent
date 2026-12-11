from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from app.config import ProviderSettings
from app.db import Database
from app.factory import create_engine
from app.models import CampaignConfig, Lead
from app.openai_provider import OpenAIProviderError, OpenAIReplyClassifier, OpenAIResearchProvider, OpenAIResponsesClient, OpenAISearchProvider
from app.providers import FakeResearchProvider, FakeSearchProvider
from app.wizard import create_campaign_wizard
from app.workflow import CampaignEngine


class _RecordingResponses:
    def __init__(self, payload: dict, raw: dict | None = None):
        self.payload = payload
        self.raw = raw or {"id": "resp-test", "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}, "output": [{"url": "https://source.example", "title": "Source title"}]}
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        raw = dict(self.raw)
        raw["output_text"] = json.dumps(self.payload)
        return SimpleNamespace(output_text=json.dumps(self.payload), model_dump=lambda: raw)


class _RecordingClient:
    def __init__(self, values: dict):
        self.values = values
        self.calls: list[dict] = []
        self.settings = ProviderSettings("openai", "research", "email", "reply", "schema")

    def set_scope(self, *args):
        self.scope = args

    def structured(self, **kwargs):
        self.calls.append(kwargs)
        operation = kwargs["operation"]
        return self.values[operation], [{"url": "https://official.example", "title": "Official"}], {"response_id": "x"}


class _SpyResearch(FakeResearchProvider):
    def __init__(self):
        self.company_calls: list[list[str]] = []

    def research_company(self, lead, fields, notes):
        self.company_calls.append(list(fields))
        return {field: f"verified:{field}" for field in fields}


class Phase2ATest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.sqlite3")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def config(self, **overrides) -> CampaignConfig:
        base = dict(name="Phase 2A Test", customer_type="Golf Course", icp_description="Commercial courses", country="US", admin_level_1=["California"], research_fields=["Company Name", "Existing", "Missing"], target_recipient_role="General Manager", product_or_service="maintenance", value_proposition="reduce friction", website_url="https://example.test")
        base.update(overrides)
        return CampaignConfig(**base)

    def test_phase1_database_migrates_admin_level_2_column(self):
        legacy_path = Path(self.tmp.name) / "legacy-phase1.sqlite3"
        legacy = sqlite3.connect(legacy_path)
        try:
            legacy.execute(
                "CREATE TABLE geographies (id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, "
                "country TEXT NOT NULL, admin_level_1 TEXT, city TEXT, scope TEXT)"
            )
            legacy.commit()
        finally:
            legacy.close()
        migrated = Database(legacy_path)
        try:
            columns = {row["name"] for row in migrated.fetchall("PRAGMA table_info(geographies)")}
            self.assertIn("admin_level_2", columns)
        finally:
            migrated.close()

    def test_provider_settings_factory_and_invalid_mode(self):
        # This is the legacy PROVIDER_MODE compatibility contract.  Explicitly
        # blank AI_PROVIDER falls back to it, regardless of the test runner's
        # public Phase 2B environment setting.
        with patch.dict(os.environ, {"AI_PROVIDER": "", "PROVIDER_MODE": "fake"}, clear=False):
            self.assertIsInstance(create_engine(self.db).search, FakeSearchProvider)
            os.environ["PROVIDER_MODE"] = "nope"
            with self.assertRaises(ValueError):
                create_engine(self.db)

    def test_openai_client_key_absence_fails_without_request(self):
        old = os.environ.pop("OPENAI_API_KEY", None)
        try:
            client = OpenAIResponsesClient(self.db, ProviderSettings("openai", "r", "e", "p", "s"))
            with self.assertRaises(OpenAIProviderError) as error:
                client.structured(model="r", operation="test", instructions="x", input_text="{}", schema_name="x", schema={"type": "object"})
            self.assertIn("no real research was attempted", str(error.exception))
        finally:
            if old is not None: os.environ["OPENAI_API_KEY"] = old

    def test_openai_web_search_does_not_fall_back_to_preview_tool(self):
        class FailingResponses:
            def __init__(self):
                self.calls: list[dict] = []

            def create(self, **kwargs):
                self.calls.append(kwargs)
                raise RuntimeError("web_search tool unavailable")

        old = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-key-not-real"
        try:
            client = OpenAIResponsesClient(self.db, ProviderSettings("openai", "research", "email", "reply", "schema"))
            failing = FailingResponses()
            client._client = SimpleNamespace(responses=failing)
            with self.assertRaises(OpenAIProviderError):
                client.structured(
                    model="research", operation="discovery", instructions="x", input_text="{}",
                    schema_name="result", schema={"type": "object"}, web_search=True,
                )
            self.assertEqual(len(failing.calls), 1)
            self.assertEqual(failing.calls[0]["tools"], [{"type": "web_search"}])
        finally:
            if old is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = old

    def test_openai_structured_payload_sources_and_usage(self):
        old = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-key-not-real"
        try:
            client = OpenAIResponsesClient(self.db, ProviderSettings("openai", "research", "email", "reply", "schema"))
            recording = _RecordingResponses({"ok": True})
            client._client = SimpleNamespace(responses=recording)
            client.set_scope("cmp-test", "co-test")
            data, sources, _ = client.structured(model="research", operation="company_research", instructions="instruction", input_text="{}", schema_name="fact", schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}, web_search=True)
            self.assertEqual(data, {"ok": True})
            self.assertEqual(sources[0]["title"], "Source title")
            request = recording.calls[0]
            self.assertEqual(request["tools"], [{"type": "web_search"}])
            self.assertEqual(request["text"]["format"]["type"], "json_schema")
            self.assertTrue(request["text"]["format"]["strict"])
            usage = self.db.fetchone("SELECT * FROM usage_logs WHERE campaign_id=?", ("cmp-test",))
            self.assertEqual(usage["search_count"], 1)
            self.assertEqual(usage["total_tokens"], 18)
        finally:
            if old is None: os.environ.pop("OPENAI_API_KEY", None)
            else: os.environ["OPENAI_API_KEY"] = old

    def test_query_planner_has_geography_and_multiple_queries(self):
        fake = _RecordingClient({"query_planning": {"queries": [{"query": "golf courses California", "region": "California", "purpose": "official", "source_focus": "official sites"}, {"query": "California golf association directory", "region": "California", "purpose": "directory", "source_focus": "directory"}, {"query": "San Diego private golf clubs", "region": "California", "purpose": "city", "source_focus": "local"}], "coverage_notes": ["not exhaustive"]}})
        typed_location = {"id": "location:US-CA", "name": "California", "display_name": "California", "country_code": "US", "level": "admin_level_1", "type": "State", "parent_id": "country:US", "parent_name": "United States", "external_code": "US-CA", "aliases": [], "verified": True, "status": "VERIFIED_PUBLIC", "hierarchy": ["United States", "California"]}
        plan = OpenAISearchProvider(fake).plan(self.config(cities=["San Diego"], selected_locations=[typed_location]).to_dict())
        self.assertEqual(len(plan["queries"]), 3)
        input_payload = json.loads(fake.calls[0]["input_text"])
        self.assertEqual(input_payload["country"], "US")
        self.assertIn("California", input_payload["regions"])
        self.assertIn("San Diego", input_payload["cities"])
        self.assertEqual(input_payload["selected_locations"], [typed_location])

    def test_dedup_preserves_same_domain_different_city_and_tracks_uncertain(self):
        leads = [
            Lead("a", "Same Brand North", "https://brand.example", "US", "California", "San Diego", "Golf Course", qualification_status="QUALIFIED", qualification_reason="evidence", qualification_confidence=.9),
            Lead("b", "Same Brand South", "https://brand.example", "US", "California", "Los Angeles", "Golf Course", qualification_status="UNCERTAIN", qualification_reason="not enough", qualification_confidence=.4),
            Lead("c", "Same Brand Duplicate", "https://brand.example", "US", "California", "San Diego", "Golf Course", qualification_status="QUALIFIED", qualification_reason="evidence", qualification_confidence=.9),
        ]
        engine = CampaignEngine(self.db, search=FakeSearchProvider(leads))
        campaign = engine.create_campaign(self.config())
        result = engine.discover(campaign)
        self.assertEqual(result["candidate"], 3)
        self.assertEqual(result["duplicate"], 1)
        self.assertEqual(result["qualified"], 1)
        self.assertEqual(result["needs_review"], 1)
        rows = self.db.fetchall("SELECT qualification_status,qualification_reason,qualification_confidence FROM campaign_contacts WHERE campaign_id=?", (campaign,))
        self.assertEqual({r["qualification_status"] for r in rows}, {"qualified", "needs_review"})

    def test_csv_import_upload_only_preserves_mapping_and_does_not_enrich(self):
        source = Path(self.tmp.name) / "existing.csv"
        source.write_text("Company,Website,State,Email,Renovation\nPine,http://pine.example,California,gm@pine.example,2025\n", encoding="utf-8")
        spy = _SpyResearch()
        engine = CampaignEngine(self.db, research=spy)
        campaign = engine.create_campaign(self.config())
        result = engine.import_existing_research(campaign, str(source), mode="UPLOAD_ONLY")
        self.assertEqual(result["imported"], 1)
        self.assertEqual(spy.company_calls, [])
        fact = self.db.fetchone("SELECT value_json,status FROM research_results WHERE campaign_id=? AND field_name='Renovation'", (campaign,))
        self.assertEqual(json.loads(fact["value_json"]), "2025")
        self.assertEqual(fact["status"], "uploaded")
        self.assertEqual(engine.campaign(campaign)["status"], "RESEARCHED")

    def test_xlsx_import_and_selective_enrichment_only_missing_fields(self):
        source = Path(self.tmp.name) / "existing.xlsx"
        self._write_minimal_xlsx(source)
        spy = _SpyResearch()
        engine = CampaignEngine(self.db, research=spy)
        campaign = engine.create_campaign(self.config(research_fields=["Existing", "Missing"]))
        result = engine.import_existing_research(campaign, str(source), mode="UPLOAD_AND_ENRICH")
        self.assertEqual(result["imported"], 1)
        self.assertEqual(spy.company_calls, [["Missing"]])
        self.assertEqual(engine.campaign(campaign)["status"], "RESEARCHED")
        source_fact = self.db.fetchone("SELECT source_title,query FROM research_sources rs JOIN research_results rr ON rr.id=rs.research_result_id WHERE rr.campaign_id=? LIMIT 1", (campaign,))
        self.assertEqual(source_fact["source_title"], "User-uploaded row")
        self.assertEqual(source_fact["query"], "existing research upload")

    def test_ai_email_filters_unverified_fields_and_reply_schema_is_normalized(self):
        values = {
            "email_personalization": {"subject": "Hi", "body": "Body", "personalization_fact_fields": ["Existing", "Invented"], "explanation": "x"},
            "human_reply_classification": {"category": "REDIRECT_CONTACT", "confidence": .8, "summary": "redirect", "reason": "asked", "extracted_contact_name": "Jamie", "extracted_contact_role": "GM", "extracted_contact_email": "jamie@example.com", "suggested_action": "contact"},
        }
        client = _RecordingClient(values)
        research = OpenAIResearchProvider(client)
        draft = research.generate_email(config=self.config().to_dict(), company={"name": "Pine"}, contact={"name": "A"}, facts={"Existing": "verified"}, tracking_url="https://track", template=None)
        self.assertEqual(draft["personalization_fact_fields"], ["Existing"])
        reply = OpenAIReplyClassifier(client).classify("Please speak to Jamie")
        self.assertEqual(reply["intent"], "REDIRECT_CONTACT")
        self.assertEqual(reply["extracted_contact_email"], "jamie@example.com")

    def test_wizard_collects_required_sections_without_target_quantity(self):
        answers = iter([
            "Wizard", "Hotel", "Independent hotels", "resort", "hostel", "notes", "US", "selected_regions", "California", "", "San Diego", "ai_discovery_ai_research", "", "Spa", "research", "ai_generate", "GM", "service", "value", "conversation", "English", "warm", "Call?", "avoid hype", "https://example.test", "yes", "", "", "", "route note", "", "disabled", "", "yes",
        ])
        config = create_campaign_wizard(input_fn=lambda _: next(answers), schema_suggester=lambda _: [{"name": "Rooms", "rationale": "x", "priority": "high"}])
        self.assertEqual(config.customer_type, "Hotel")
        self.assertEqual(config.research_fields, ["Rooms"])
        self.assertEqual(config.custom_research_fields, ["Spa"])
        self.assertNotIn("target_quantity", config.to_dict())

    def test_contact_low_confidence_is_not_usable_for_drafts(self):
        class LowConfidenceResearch(FakeResearchProvider):
            def research_contact(self, lead, role):
                return {"name": "Pat", "role": role, "business_email": "pat@public.example", "confidence": 0.2, "evidence_summary": "weak match"}

        lead = Lead("low", "Low Confidence Club", "https://low.example", "US", "California", "San Diego", "Golf Course", qualification_status="QUALIFIED", qualification_reason="evidence", qualification_confidence=.9)
        sender = CampaignEngine(self.db).add_email_account("sender", "fake", "sender@example.test")
        engine = CampaignEngine(self.db, search=FakeSearchProvider([lead]), research=LowConfidenceResearch())
        campaign = engine.create_campaign(self.config(sender_account_id=sender))
        engine.discover(campaign); engine.research_campaign(campaign)
        result = engine.research_contacts(campaign)
        self.assertEqual(result["low_confidence"], 1)
        contact = self.db.fetchone("SELECT status,custom_fields_json FROM contacts WHERE company_id=(SELECT company_id FROM campaign_contacts WHERE campaign_id=?)", (campaign,))
        self.assertEqual(contact["status"], "low_confidence")
        self.assertEqual(json.loads(contact["custom_fields_json"])["verification_status"], "UNVERIFIED_PUBLIC")
        self.assertEqual(engine.generate(campaign)["drafted"], 0)

    def test_user_template_body_is_preserved_and_draft_can_be_saved(self):
        lead = Lead("template", "Template Club", "https://template.example", "US", "California", "San Diego", "Golf Course", qualification_status="QUALIFIED", qualification_reason="evidence", qualification_confidence=.9)
        engine = CampaignEngine(self.db, search=FakeSearchProvider([lead]))
        sender = engine.add_email_account("sender", "fake", "sender@example.test")
        template = engine.add_template("Keep body", "Hi {company_name}", "Hello {contact_name}, visit {tracking_url}.")
        campaign = engine.create_campaign(self.config(sender_account_id=sender, template_id=template[0], template_version=template[1], email_mode="USER_TEMPLATE"))
        engine.discover(campaign); engine.research_campaign(campaign); engine.research_contacts(campaign); engine.generate(campaign)
        draft = engine.preview(campaign)[0]
        self.assertTrue(draft["body"].startswith("Hello Alex Morgan, visit "))
        engine.update_draft(campaign, self.db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=?", (campaign,))["id"], subject="Edited", body="Edited body")
        saved = engine.save_draft_as_template(campaign, self.db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=?", (campaign,))["id"], "Saved")
        stored = self.db.fetchone("SELECT body_template FROM template_versions WHERE template_id=?", (saved[0],))
        self.assertEqual(stored["body_template"], "Edited body")

    @staticmethod
    def _write_minimal_xlsx(path: Path) -> None:
        import zipfile
        workbook = '''<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Company</t></is></c><c r="B1" t="inlineStr"><is><t>Website</t></is></c><c r="C1" t="inlineStr"><is><t>Existing</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>Oak</t></is></c><c r="B2" t="inlineStr"><is><t>https://oak.example</t></is></c><c r="C2" t="inlineStr"><is><t>provided</t></is></c></row></sheetData></worksheet>'''
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("xl/worksheets/sheet1.xml", workbook)
