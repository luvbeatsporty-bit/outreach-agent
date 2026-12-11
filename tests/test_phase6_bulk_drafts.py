from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig
from app.no_ai import NoAIResearchProvider, NoAISearchProvider
from app.providers import FakeEmailProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


PNG = b"\x89PNG\r\n\x1a\n" + b"phase6-poster"


class Phase6BulkDraftsTest(unittest.TestCase):
    """Hermetic coverage for explicit, no-send bulk Draft preparation."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase6.sqlite3")
        self.email = FakeEmailProvider()
        self.engine = CampaignEngine(
            self.db,
            search=NoAISearchProvider(),
            research=NoAIResearchProvider(),
            email=self.email,
        )
        self.web = LocalWebApp(self.db, engine=self.engine)

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def campaign(self, *, template_id: str, version: int, tracking: bool = False, website_url: str = "") -> str:
        return self.engine.create_campaign(CampaignConfig(
            name="Phase 6 Golf", customer_type="Golf Course", icp_description="Golf clubs",
            country="United Kingdom", country_code="GB", admin_level_1=["England"],
            email_mode="USER_TEMPLATE", email_test_mode="DEMO", test_email="owner@example.test",
            tracking_enabled=tracking, website_url=website_url, template_id=template_id, template_version=version,
        ))

    def import_leads(self, campaign_id: str, rows: list[tuple[str, str, str]]) -> dict[str, str]:
        source = Path(self.temp.name) / f"{campaign_id}.csv"
        lines = ["Company,Website,Country,Region / City,Business Type,Contact,Email"]
        for company, contact, email in rows:
            lines.append(
                f"{company},https://{company.lower().replace(' ', '-')}.example,United Kingdom,England / London,Golf Course,{contact},{email}"
            )
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.engine.import_existing_research(campaign_id, str(source), source_file="phase6.csv")
        result: dict[str, str] = {}
        for row in self.db.fetchall(
            "SELECT c.id,c.company_name FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id WHERE cc.campaign_id=?",
            (campaign_id,),
        ):
            result[str(row["company_name"])] = str(row["id"])
            self.db.execute(
                "UPDATE campaign_contacts SET qualification_status='qualified',geography_status='IN_SCOPE' WHERE campaign_id=? AND company_id=?",
                (campaign_id, row["id"]),
            )
        return result

    def draft_rows(self, campaign_id: str) -> list[dict[str, object]]:
        return [dict(row) for row in self.db.fetchall(
            "SELECT * FROM outbound_messages WHERE campaign_id=? ORDER BY created_at,id", (campaign_id,)
        )]

    def test_bulk_creates_personalized_drafts_and_is_idempotent(self) -> None:
        template_id, version = self.engine.add_template(
            "Golf", "Demo for {{GolfClub}}", "Hi {{FirstName}} — {{GolfClub}}",
        )
        campaign_id = self.campaign(template_id=template_id, version=version)
        self.import_leads(campaign_id, [
            ("Ealing Links Golf Club", "Jason Lim", "jason@ealing.example"),
            ("Croydon Fairways Golf Club", "Emily Jones", "emily@croydon.example"),
        ])

        first = self.engine.generate_missing_drafts_for_campaign(campaign_id)
        self.assertEqual((first["created_count"], first["already_existing_count"], first["blocked_count"], first["failed_count"]), (2, 0, 0, 0))
        drafts = self.draft_rows(campaign_id)
        self.assertEqual(len(drafts), 2)
        by_recipient = {str(row["recipient_email"]): row for row in drafts}
        self.assertEqual(by_recipient["jason@ealing.example"]["subject"], "Demo for Ealing Links Golf Club")
        self.assertEqual(by_recipient["jason@ealing.example"]["body"], "Hi Jason — Ealing Links Golf Club")
        self.assertEqual(by_recipient["emily@croydon.example"]["subject"], "Demo for Croydon Fairways Golf Club")
        self.assertEqual(by_recipient["emily@croydon.example"]["plain_body"], "Hi Emily — Croydon Fairways Golf Club")

        second = self.engine.generate_missing_drafts_for_campaign(campaign_id)
        self.assertEqual((second["created_count"], second["already_existing_count"]), (0, 2))
        self.assertEqual(len(self.draft_rows(campaign_id)), 2)
        self.assertEqual(self.email.sent, [])

    def test_blocked_or_missing_personalization_never_stops_other_leads(self) -> None:
        template_id, version = self.engine.add_template("First name", "Hi {{FirstName}}", "Hello {{GolfClub}}")
        campaign_id = self.campaign(template_id=template_id, version=version)
        ids = self.import_leads(campaign_id, [
            ("Ready Golf Club", "Alex Green", "alex@ready.example"),
            ("No Name Golf Club", "", "noname@example.example"),
            ("Unqualified Golf Club", "Morgan Reed", "morgan@unqualified.example"),
        ])
        self.db.execute(
            "UPDATE campaign_contacts SET qualification_status='needs_review' WHERE campaign_id=? AND company_id=?",
            (campaign_id, ids["Unqualified Golf Club"]),
        )

        result = self.engine.generate_missing_drafts_for_campaign(campaign_id)
        self.assertEqual(result["created_count"], 1)
        self.assertEqual(result["blocked_count"], 2)
        self.assertEqual([row["recipient_email"] for row in self.draft_rows(campaign_id)], ["alex@ready.example"])
        blockers = " ".join(reason for item in result["blocked"] for reason in item["reasons"])
        self.assertIn("Missing contact first name", blockers)
        self.assertIn("qualification review", blockers)

    def test_existing_draft_test_and_production_history_are_not_replaced(self) -> None:
        template_id, version = self.engine.add_template("Golf", "Hello {{FirstName}}", "{{GolfClub}}")
        campaign_id = self.campaign(template_id=template_id, version=version)
        ids = self.import_leads(campaign_id, [
            ("Ealing Links Golf Club", "Jason Lim", "jason@ealing.example"),
            ("Croydon Fairways Golf Club", "Emily Jones", "emily@croydon.example"),
            ("Sent Golf Club", "Sam West", "sam@sent.example"),
            ("New Golf Club", "Nora Hall", "nora@new.example"),
        ])
        ealing = self.engine.create_draft(campaign_id, ids["Ealing Links Golf Club"])
        croydon = self.engine.create_draft(campaign_id, ids["Croydon Fairways Golf Club"])
        sent = self.engine.create_draft(campaign_id, ids["Sent Golf Club"])
        self.db.execute("UPDATE outbound_messages SET status='test_sent',delivery_mode='TEST' WHERE id=?", (croydon["id"],))
        self.db.execute("UPDATE outbound_messages SET status='sent',delivery_mode='PRODUCTION' WHERE id=?", (sent["id"],))
        before = {row["id"]: dict(row) for row in self.db.fetchall("SELECT * FROM outbound_messages WHERE campaign_id=?", (campaign_id,))}

        result = self.engine.generate_missing_drafts_for_campaign(campaign_id)
        self.assertEqual((result["created_count"], result["already_existing_count"]), (1, 3))
        after = {row["id"]: dict(row) for row in self.db.fetchall("SELECT * FROM outbound_messages WHERE campaign_id=?", (campaign_id,))}
        self.assertEqual(after[ealing["id"]], before[ealing["id"]])
        self.assertEqual(after[croydon["id"]], before[croydon["id"]])
        self.assertEqual(after[sent["id"]], before[sent["id"]])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=?", (campaign_id,))["n"], 4)

    def test_rich_snapshot_images_links_and_personalization_agree(self) -> None:
        asset = self.engine.upload_email_asset("Golf Equipment Line-up poster", "poster.png", PNG, "image/png")
        blocks = [
            {"type": "text", "content": "Hi {{FirstName}}, welcome to {{GolfClub}}."},
            {"type": "image", "asset_id": asset["id"], "alt_text": "Golf Equipment Line-up poster"},
            {"type": "destination_link", "label": "Solution Link for {{GolfClub}}", "url": "https://solution.example"},
        ]
        template_id, version = self.engine.add_template(
            "Rich", "On-course demo for {{CompanyName}}", "fallback", rich_content=blocks,
        )
        campaign_id = self.campaign(template_id=template_id, version=version)
        self.import_leads(campaign_id, [("Ealing Links Golf Club", "Jason Lim", "jason@ealing.example")])

        self.assertEqual(self.engine.generate_missing_drafts_for_campaign(campaign_id)["created_count"], 1)
        draft = self.draft_rows(campaign_id)[0]
        self.assertEqual(draft["subject"], "On-course demo for Ealing Links Golf Club")
        self.assertIn("Hi Jason, welcome to Ealing Links Golf Club.", str(draft["body"]))
        self.assertIn("Hi Jason, welcome to Ealing Links Golf Club.", str(draft["html_body"]))
        self.assertIn("Solution Link for Ealing Links Golf Club", str(draft["html_body"]))
        self.assertIn("cid:", str(draft["html_body"]))
        self.assertEqual(json.loads(str(draft["rich_content_snapshot_json"]))[0]["content"], "Hi {{first_name}}, welcome to {{company_name}}.")
        self.assertEqual(len(json.loads(str(draft["asset_snapshot_json"]))), 1)

    def test_legacy_aliases_and_template_version_pinning(self) -> None:
        template_id, v1 = self.engine.add_template(
            "Legacy", "Hi {{first_name}}", "{{company_name}} {{tracked_website_url}} {{recent_renovation}}",
        )
        campaign_id = self.campaign(template_id=template_id, version=v1, tracking=True, website_url="https://fjd.example/solution")
        ids = self.import_leads(campaign_id, [
            ("Ealing Links Golf Club", "Jason Lim", "jason@ealing.example"),
            ("New Golf Club", "Nora Hall", "nora@new.example"),
        ])
        self.db.execute(
            "INSERT INTO research_results(campaign_id,company_id,field_name,value_json,confidence,status,researched_at) VALUES(?,?,?,?,?,?,datetime('now'))",
            (campaign_id, ids["Ealing Links Golf Club"], "recent_renovation", json.dumps("2025 clubhouse refresh"), 1.0, "imported"),
        )
        original = self.engine.create_draft(campaign_id, ids["Ealing Links Golf Club"])
        _ignored, v2 = self.engine.create_template_version(template_id, "v2 {{First_Name}}", "v2 {{Company}}")
        self.engine.assign_campaign_template(campaign_id, template_id, v2)

        result = self.engine.generate_missing_drafts_for_campaign(campaign_id)
        self.assertEqual(result["created_count"], 1)
        original_row = self.db.fetchone("SELECT subject,body,tracking_url,template_version FROM outbound_messages WHERE id=?", (original["id"],))
        new_row = self.db.fetchone("SELECT subject,body,template_version FROM outbound_messages WHERE recipient_email='nora@new.example'", ())
        self.assertEqual(original_row["template_version"], v1)
        self.assertIn("Jason", original_row["subject"])
        self.assertIn("2025 clubhouse refresh", original_row["body"])
        self.assertTrue(original_row["tracking_url"])
        self.assertIn(str(original_row["tracking_url"]), original_row["body"])
        self.assertEqual(new_row["template_version"], v2)
        self.assertEqual(new_row["subject"], "v2 Nora")
        self.assertEqual(new_row["body"], "v2 New Golf Club")


    def test_unresolved_template_mapping_fails_closed_before_any_draft_is_written(self) -> None:
        template_id, version = self.engine.add_template("Needs mapping", "Hi {{UnknownLeadValue}}", "Welcome")
        campaign_id = self.campaign(template_id=template_id, version=version)
        self.import_leads(campaign_id, [("Mapped Golf Club", "Alex Green", "alex@mapped.example")])

        preparation = self.engine.bulk_draft_preparation(campaign_id)
        result = self.engine.generate_missing_drafts_for_campaign(campaign_id)
        page = self.web.handle("GET", f"/campaigns/{campaign_id}")

        self.assertTrue(preparation["template_blocked"])
        self.assertEqual((result["created_count"], result["blocked_count"]), (0, 1))
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=?", (campaign_id,))["n"], 0)
        self.assertIn("Template needs attention", page.body)
        self.assertNotIn("variable_mappings_json", page.body)
        self.assertEqual(self.email.sent, [])

    def test_post_only_read_only_gets_and_stable_rich_sample_preview(self) -> None:
        asset = self.engine.upload_email_asset("Poster", "poster.png", PNG, "image/png")
        template_id, version = self.engine.add_template(
            "Preview", "Hi {{FirstName}}", "fallback",
            rich_content=[
                {"type": "text", "content": "Hi {{FirstName}} at {{GolfClub}}"},
                {"type": "image", "asset_id": asset["id"], "alt_text": "Poster"},
                {"type": "destination_link", "label": "Solution Link", "url": "https://solution.example"},
            ],
        )
        campaign_id = self.campaign(template_id=template_id, version=version)
        self.import_leads(campaign_id, [(f"Club {number}", f"Person {number}", f"p{number}@club.example") for number in range(6)])
        before = self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=?", (campaign_id,))["n"]
        campaign_get = self.web.handle("GET", f"/campaigns/{campaign_id}")
        self.assertEqual(campaign_get.status, 200)
        self.assertIn("Generate Drafts", campaign_get.body)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=?", (campaign_id,))["n"], before)

        post = self.web.handle("POST", f"/campaigns/{campaign_id}/generate-drafts")
        self.assertEqual(post.status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=?", (campaign_id,))["n"], 6)
        preview_one = self.web.handle("GET", f"/campaigns/{campaign_id}/draft-samples")
        snapshot = [tuple(row) for row in self.db.fetchall("SELECT id,updated_at,status FROM outbound_messages WHERE campaign_id=? ORDER BY created_at,id", (campaign_id,))]
        preview_two = self.web.handle("GET", f"/campaigns/{campaign_id}/draft-samples")
        self.assertEqual(preview_one.status, 200)
        self.assertEqual(preview_one.body, preview_two.body)
        self.assertIn("Showing the first 5 ready Drafts", preview_one.body)
        self.assertEqual(preview_one.body.count('class="card"') >= 6, True)
        self.assertIn("Solution Link", preview_one.body)
        self.assertIn("/assets/", preview_one.body)
        self.assertEqual(snapshot, [tuple(row) for row in self.db.fetchall("SELECT id,updated_at,status FROM outbound_messages WHERE campaign_id=? ORDER BY created_at,id", (campaign_id,))])
        self.assertEqual(self.email.sent, [])


if __name__ == "__main__":
    unittest.main()
