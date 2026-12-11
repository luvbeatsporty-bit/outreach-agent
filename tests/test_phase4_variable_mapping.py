from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig, Lead
from app.providers import FakeEmailProvider
from app.template_binding import resolve_template_version
from app.template_import import import_template_content
from app.template_variables import (
    detect_template_variables,
    reconcile_variable_mappings,
    render_mapped_template,
)
from app.web import LocalWebApp
from app.workflow import CampaignEngine
from tests.test_phase3_upload_first_templates import representative_word_template


class Phase4VariableMappingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase4.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider())
        self.web = LocalWebApp(self.db, engine=self.engine)

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    @staticmethod
    def blocks(*contents: str) -> list[dict[str, str]]:
        return [{"type": "text", "content": content} for content in contents]

    def test_detection_deduplicates_subject_body_and_link_labels_only(self) -> None:
        blocks = [
            {"type": "text", "content": "Hi {{FirstName}}, {{GolfClub}}."},
            {"type": "destination_link", "label": "Visit {{GolfClub}}", "url": "https://example.test/{{IgnoredUrl}}"},
            {"type": "image", "asset_id": "ignored", "alt_text": "{{IgnoredImage}}"},
        ]
        found = detect_template_variables("On-course demo for {{GolfClub}}", blocks)
        self.assertEqual([item["source_token"] for item in found], ["{{GolfClub}}", "{{FirstName}}"])
        mappings = reconcile_variable_mappings("On-course demo for {{GolfClub}}", blocks)
        self.assertEqual({item["source_token"]: item["canonical_key"] for item in mappings}, {
            "{{GolfClub}}": "company_name", "{{FirstName}}": "first_name",
        })

    def test_required_aliases_unknown_review_and_safe_parser(self) -> None:
        first_aliases = ["FirstName", "first_name", "First_Name", "firstname"]
        company_aliases = ["GolfClub", "Company", "CompanyName", "company_name", "company"]
        first = reconcile_variable_mappings("", self.blocks(*(f"{{{{{name}}}}}" for name in first_aliases)))
        company = reconcile_variable_mappings("", self.blocks(*(f"{{{{{name}}}}}" for name in company_aliases)))
        self.assertEqual({item["canonical_key"] for item in first}, {"first_name"})
        self.assertEqual({item["canonical_key"] for item in company}, {"company_name"})
        unknown = reconcile_variable_mappings("Hi {{Manager}}", [])
        self.assertEqual(unknown[0]["status"], "needs_mapping")
        unsafe = detect_template_variables("{{__import__('os').system('nope')}}", [])
        self.assertEqual(unsafe, [])

    def test_manual_mapping_persists_versions_and_edit_rescans(self) -> None:
        template_id, _ = self.engine.add_template(
            "Manual", "Hi {{Manager}}", "Welcome {{FirstName}}", variable_mappings={"{{Manager}}": "contact_role"}
        )
        v1 = self.db.fetchone("SELECT subject_template,body_template,variable_mappings_json FROM template_versions WHERE template_id=? AND version=1", (template_id,))
        saved_v1 = json.loads(v1["variable_mappings_json"])
        self.assertEqual(v1["subject_template"], "Hi {{Manager}}")
        self.assertEqual(v1["body_template"], "Welcome {{FirstName}}")
        self.assertEqual({item["source_token"]: item["canonical_key"] for item in saved_v1}["{{Manager}}"], "contact_role")
        self.assertIsNotNone(resolve_template_version(self.db, template_id, 1))

        self.engine.save_template_edit(
            template_id, name="Manual", subject="Hi {{FirstName}}", rich_content=self.blocks("Welcome {{Website}}"),
        )
        v2 = self.db.fetchone("SELECT variable_mappings_json FROM template_versions WHERE template_id=? AND version=2", (template_id,))
        saved_v2 = json.loads(v2["variable_mappings_json"])
        self.assertEqual({item["source_token"] for item in saved_v2}, {"{{FirstName}}", "{{Website}}"})
        self.assertEqual({item["source_token"] for item in saved_v1}, {"{{Manager}}", "{{FirstName}}"})
        self.assertEqual({item["source_token"]: item["canonical_key"] for item in saved_v2}["{{Website}}"], "")
        self.assertIsNone(resolve_template_version(self.db, template_id, 2))

    def test_imported_docx_and_web_mapping_review(self) -> None:
        parsed = import_template_content("FJD Golf Outreach.docx", representative_word_template())
        mappings = reconcile_variable_mappings(parsed["subject"], parsed["blocks"])
        self.assertEqual({item["source_token"]: item["canonical_key"] for item in mappings}, {
            "{{GolfClub}}": "company_name", "{{FirstName}}": "first_name",
        })
        review = self.web.handle("POST", "/templates/import", {}, {"import_file": ("FJD Golf Outreach.docx", representative_word_template())})
        self.assertEqual(review.status, 200)
        self.assertIn("Variable Mapping", review.body)
        self.assertIn("{{GolfClub}}", review.body)
        self.assertIn("Contact First Name", review.body)

    def test_manual_authoring_and_preview_render_aliases_without_ai(self) -> None:
        response = self.web.handle("POST", "/templates", {
            "name": "Manual Alias", "subject": "Demo for {{GolfClub}}", "rich_content": json.dumps(self.blocks("Hi {{FirstName}}")),
        })
        self.assertEqual(response.status, 303)
        template = self.db.fetchone("SELECT id FROM templates WHERE name='Manual Alias'")
        preview = self.web.handle("GET", f"/templates/{template['id']}/preview")
        self.assertEqual(preview.status, 200)
        self.assertIn("Demo for Ealing Links Golf Club", preview.body)
        self.assertIn("Hi Jason", preview.body)
        stored = self.db.fetchone("SELECT subject_template,rich_content_json FROM template_versions WHERE template_id=?", (template["id"],))
        self.assertEqual(stored["subject_template"], "Demo for {{GolfClub}}")
        self.assertIn("{{FirstName}}", stored["rich_content_json"])

    def test_existing_plain_draft_generation_renders_mapped_aliases(self) -> None:
        template_id, version = self.engine.add_template(
            "Plain Alias", "Demo for {{GolfClub}}", "Hi {{FirstName}} — {{GolfClub}}",
        )
        campaign_id = self.engine.create_campaign(CampaignConfig(
            name="Plain Alias Campaign", country="United Kingdom", customer_type="Golf Course",
            icp_description="Golf", email_mode="USER_TEMPLATE",
            template_id=template_id, template_version=version,
        ))
        source = Path(self.temp.name) / "plain-alias.csv"
        source.write_text(
            "Company,Website,Country,Region / City,Business Type,Contact,Email\n"
            "Ealing Links Golf Club,https://ealing.example,United Kingdom,England / London,Golf Course,Jason Lim,jason@ealing.example\n",
            encoding="utf-8",
        )
        self.engine.import_existing_research(campaign_id, str(source))
        company_id = str(self.db.fetchone(
            "SELECT company_id FROM campaign_contacts WHERE campaign_id=?", (campaign_id,)
        )["company_id"])
        self.db.execute(
            "UPDATE campaign_contacts SET qualification_status='qualified',geography_status='IN_SCOPE' WHERE campaign_id=? AND company_id=?",
            (campaign_id, company_id),
        )

        result = self.engine.generate(campaign_id)
        draft = self.db.fetchone(
            "SELECT subject,body,status FROM outbound_messages WHERE campaign_id=?", (campaign_id,)
        )
        self.assertEqual(result, {"drafted": 1, "draft_incomplete": 0})
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(draft["subject"], "Demo for Ealing Links Golf Club")
        self.assertEqual(draft["body"], "Hi Jason — Ealing Links Golf Club")

    def test_legacy_rich_templates_are_inferred_from_json_blocks(self) -> None:
        blocks = self.blocks("Hi {{FirstName}}", "Welcome to {{GolfClub}}")
        template_id, version = self.engine.add_template("Legacy Rich", "Demo {{GolfClub}}", "ignored", rich_content=blocks)
        self.db.execute("UPDATE template_versions SET variable_mappings_json=NULL WHERE template_id=? AND version=?", (template_id, version))
        loaded = self.engine.template(template_id)
        self.assertEqual(loaded["variable_mapping_status"], "ready")
        self.assertEqual(
            {item["source_token"]: item["canonical_key"] for item in loaded["variable_mappings"]},
            {"{{GolfClub}}": "company_name", "{{FirstName}}": "first_name"},
        )
        self.assertIsNotNone(resolve_template_version(self.db, template_id, version))

    def test_legacy_templates_are_inferred_and_rendered(self) -> None:
        template_id, version = self.engine.add_template("Legacy", "Hi {{first_name}}", "Welcome {{company_name}}")
        self.db.execute("UPDATE template_versions SET variable_mappings_json=NULL WHERE template_id=?", (template_id,))
        self.assertIsNotNone(resolve_template_version(self.db, template_id, version))
        mappings = self.engine.template(template_id)["variable_mappings"]
        rendered = render_mapped_template("Hi {{first_name}} at {{company_name}}", {"first_name": "Jason", "company_name": "Ealing"}, mappings)
        self.assertEqual(rendered.text, "Hi Jason at Ealing")

    def test_unresolved_template_visible_but_not_assignable(self) -> None:
        template_id, version = self.engine.add_template("Needs Mapping", "Hi {{Manager}}", "Body")
        campaign_id = self.engine.create_campaign(CampaignConfig(name="Phase 4", country="United Kingdom", customer_type="Golf Course", icp_description="Golf"))
        library = self.web.handle("GET", "/templates")
        selector = self.web.handle("GET", f"/campaigns/{campaign_id}/templates/select")
        self.assertIn("Needs Mapping", library.body)
        self.assertIn("Map variables in Template Library first", selector.body)
        with self.assertRaisesRegex(ValueError, "usable template"):
            self.engine.assign_campaign_template(campaign_id, template_id, version)


if __name__ == "__main__":
    unittest.main()
