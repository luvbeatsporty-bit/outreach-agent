from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.db import Database
from app.models import CampaignConfig
from app.providers import FakeEmailProvider
from app.states import CampaignState
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class DraftWorkflowTest(unittest.TestCase):
    """Focused regression coverage for Qualified Lead -> Draft -> Preview."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "drafts.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider())
        self.sender_id = self.engine.add_email_account("Draft Sender", "fake", "sender@example.test")
        self.template_id, self.template_version = self.engine.add_template(
            "Golf Intro", "Hello {first_name}", "Hi {contact_name}, {company_name} is a {customer_type}."
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def campaign(self, name: str = "Draft Campaign", *, template: bool = True) -> str:
        return self.engine.create_campaign(CampaignConfig(
            name=name,
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United Kingdom",
            admin_level_1=["England"],
            sender_account_id=self.sender_id,
            email_mode="USER_TEMPLATE",
            template_id=self.template_id if template else None,
            template_version=self.template_version if template else None,
        ))

    def import_one(self, campaign_id: str, *, company: str = "England Golf Club", email: str = "jane@england.example", business: str = "Golf Course") -> str:
        path = Path(self.temp.name) / f"{campaign_id}-{company.replace(' ', '-')}.csv"
        path.write_text(
            "Company,Website,Country,Region / City,Business Type,Contact,Email\n"
            f"{company},https://{company.replace(' ', '').lower()}.example,United Kingdom,England / London,{business},Jane Manager,{email}\n",
            encoding="utf-8",
        )
        self.engine.import_existing_research(campaign_id, str(path))
        return str(self.db.fetchone("SELECT company_id FROM campaign_contacts WHERE campaign_id=?", (campaign_id,))["company_id"])

    def contact_row(self, campaign_id: str, company_id: str):
        return self.db.fetchone("SELECT * FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign_id, company_id))

    def set_gate(self, campaign_id: str, company_id: str, *, qualification: str = "qualified", geography: str = "IN_SCOPE") -> None:
        self.db.execute(
            "UPDATE campaign_contacts SET qualification_status=?, geography_status=? WHERE campaign_id=? AND company_id=?",
            (qualification, geography, campaign_id, company_id),
        )

    def test_qualified_lead_can_create_exactly_one_draft_and_render_template_snapshot(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign)
        result = self.engine.create_draft(campaign, company)
        self.assertTrue(result["created"])
        self.assertEqual(result["status"], "draft")
        self.assertEqual(result["subject"], "Hello Jane")
        self.assertIn("England Golf Club", result["body"])
        row = self.db.fetchone("SELECT template_id,template_version,company_id,contact_id FROM outbound_messages WHERE id=?", (result["id"],))
        self.assertEqual(row["template_id"], self.template_id)
        self.assertEqual(row["template_version"], self.template_version)
        self.assertEqual(row["company_id"], company)
        self.assertTrue(row["contact_id"])
        duplicate = self.engine.create_draft(campaign, company)
        self.assertFalse(duplicate["created"])
        self.assertTrue(duplicate["existing"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=? AND company_id=?", (campaign, company))["n"], 1)

    def test_all_nonqualified_or_non_scope_states_fail_closed(self) -> None:
        for qualification, geography in (
            ("needs_review", "IN_SCOPE"),
            ("disqualified", "IN_SCOPE"),
            ("qualified", "OUTSIDE_GEOGRAPHY"),
            ("qualified", "GEOGRAPHY_UNVERIFIED"),
        ):
            with self.subTest(qualification=qualification, geography=geography):
                campaign = self.campaign(name=f"{qualification}-{geography}")
                company = self.import_one(campaign)
                self.set_gate(campaign, company, qualification=qualification, geography=geography)
                with self.assertRaisesRegex(ValueError, "eligible"):
                    self.engine.create_draft(campaign, company)
                self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=?", (campaign,))["n"], 0)

    def test_removed_missing_contact_and_missing_email_are_blocked(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign)
        self.engine.remove_company_from_campaign(campaign, company)
        with self.assertRaises(ValueError):
            self.engine.create_draft(campaign, company)

        no_contact_campaign = self.campaign(name="No contact")
        no_contact_company = self.import_one(no_contact_campaign, email="")
        # The upload has no usable active email, so the shared eligibility query blocks it.
        with self.assertRaises(ValueError):
            self.engine.create_draft(no_contact_campaign, no_contact_company)

        missing_email_campaign = self.campaign(name="Missing email")
        missing_email_company = self.import_one(missing_email_campaign, email="")
        self.db.execute("UPDATE campaign_contacts SET qualification_status='qualified' WHERE campaign_id=? AND company_id=?", (missing_email_campaign, missing_email_company))
        with self.assertRaises(ValueError):
            self.engine.create_draft(missing_email_campaign, missing_email_company)

    def test_missing_inactive_deleted_template_and_paused_campaign_fail_closed(self) -> None:
        missing = self.campaign(name="No template", template=False)
        missing_company = self.import_one(missing)
        with self.assertRaisesRegex(ValueError, "template"):
            self.engine.create_draft(missing, missing_company)

        inactive = self.campaign(name="Inactive template")
        inactive_company = self.import_one(inactive)
        self.engine.deactivate_template(self.template_id)
        with self.assertRaisesRegex(ValueError, "template"):
            self.engine.create_draft(inactive, inactive_company)
        # Recreate the shared fixture template for the independent deleted-template check.
        self.template_id, self.template_version = self.engine.add_template("Replacement", "Hi {first_name}", "Body")
        deleted = self.campaign(name="Deleted template")
        deleted_company = self.import_one(deleted)
        self.engine.delete_template(self.template_id)
        with self.assertRaisesRegex(ValueError, "template"):
            self.engine.create_draft(deleted, deleted_company)

        paused = self.campaign(name="Paused")
        paused_company = self.import_one(paused)
        self.db.execute("UPDATE campaigns SET production_paused_at='2026-08-21T00:00:00+00:00' WHERE id=?", (paused,))
        with self.assertRaisesRegex(ValueError, "paused"):
            self.engine.create_draft(paused, paused_company)

    def test_two_campaigns_isolate_drafts_for_same_company(self) -> None:
        first = self.campaign(name="Campaign A")
        company = self.import_one(first, company="Shared Club", email="a@shared.example")
        second = self.campaign(name="Campaign B")
        company_b = self.import_one(second, company="Shared Club", email="b@shared.example")
        self.assertEqual(company, company_b)
        first_draft = self.engine.create_draft(first, company)
        second_draft = self.engine.create_draft(second, company_b)
        self.assertNotEqual(first_draft["id"], second_draft["id"])
        rows = self.db.fetchall("SELECT campaign_id,recipient_email FROM outbound_messages WHERE company_id=?", (company,))
        self.assertEqual(
            {(r["campaign_id"], r["recipient_email"]) for r in rows},
            {(first, "a@shared.example"), (second, "b@shared.example")},
        )

    def test_edit_persists_template_changes_do_not_overwrite_and_reset_only_unsent(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign)
        draft = self.engine.create_draft(campaign, company)
        self.engine.update_draft(campaign, draft["id"], subject="Edited subject", body="Edited body")
        reloaded = self.db.fetchone("SELECT subject,body,status FROM outbound_messages WHERE id=?", (draft["id"],))
        self.assertEqual((reloaded["subject"], reloaded["body"], reloaded["status"]), ("Edited subject", "Edited body", "draft"))
        self.db.execute("UPDATE template_versions SET subject_template='Changed later' WHERE template_id=? AND version=?", (self.template_id, self.template_version))
        self.assertEqual(self.db.fetchone("SELECT subject FROM outbound_messages WHERE id=?", (draft["id"],))["subject"], "Edited subject")
        self.engine.delete_draft(campaign, draft["id"])
        self.assertIsNone(self.db.fetchone("SELECT id FROM outbound_messages WHERE id=?", (draft["id"],)))

        second = self.engine.create_draft(campaign, company)
        self.db.execute("UPDATE outbound_messages SET status='sent' WHERE id=?", (second["id"],))
        with self.assertRaises(ValueError):
            self.engine.update_draft(campaign, second["id"], subject="No", body="No")
        with self.assertRaises(ValueError):
            self.engine.delete_draft(campaign, second["id"])

    def test_preview_is_read_only_and_web_campaign_page_exposes_actions(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign)
        draft = self.engine.create_draft(campaign, company)
        before = self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=?", (campaign,))["n"]
        preview = self.engine.preview(campaign)
        after = self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=?", (campaign,))["n"]
        self.assertEqual(before, after)
        self.assertEqual(preview[0]["id"], draft["id"])

        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/campaigns/{campaign}")
            self.assertEqual(page.status, 200)
            for label in ("Outreach / Drafts", "Preview", "Edit"):
                self.assertIn(label, page.body)
            self.assertNotIn("<details><summary class=\"button secondary\">Edit", page.body)
            self.assertNotIn("Save Draft", page.body)
            editor = web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/edit")
            self.assertEqual(editor.status, 200)
            self.assertIn("Edit Draft", editor.body)
            self.assertIn("Save Draft", editor.body)
            self.assertIn("draft-editor", editor.body)
            self.assertIn("min-height:440px", editor.body)
            single = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertEqual(single.status, 200)
            self.assertIn("Intended Lead Recipient", single.body)
            self.assertIn("TEST recipient", single.body)
            self.assertIn("Real lead will NOT receive this email", single.body)
            invalid = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id=missing")
            self.assertEqual(invalid.status, 400)
        finally:
            web.close()
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=?", (campaign,))["n"], 0)

    def test_web_qualified_to_draft_preview_edit_save_round_trip(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign)
        self.set_gate(campaign, company)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            created = web.handle(
                "POST",
                f"/campaigns/{campaign}/drafts/create",
                {"company_id": company},
            )
            self.assertEqual(created.status, 303)
            draft = self.db.fetchone(
                "SELECT id FROM outbound_messages WHERE campaign_id=? AND company_id=?",
                (campaign, company),
            )
            self.assertIsNotNone(draft)
            draft_id = draft["id"]

            preview = web.handle(
                "GET",
                f"/campaigns/{campaign}/preview?draft_id={draft_id}",
            )
            self.assertEqual(preview.status, 200)
            self.assertIn("Intended Lead Recipient", preview.body)
            self.assertIn("jane@england.example", preview.body)

            saved = web.handle(
                "POST",
                f"/campaigns/{campaign}/drafts/{draft_id}/edit",
                {"subject": "Edited subject", "body": "Edited body"},
            )
            self.assertEqual(saved.status, 303)
            reloaded = self.db.fetchone(
                "SELECT subject,body,status FROM outbound_messages WHERE id=?",
                (draft_id,),
            )
            self.assertEqual(
                (reloaded["subject"], reloaded["body"], reloaded["status"]),
                ("Edited subject", "Edited body", "draft"),
            )
        finally:
            web.close()

    def test_test_sent_draft_editor_is_read_only_and_does_not_mutate_snapshot(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign)
        draft = self.engine.create_draft(campaign, company)
        self.db.execute("UPDATE outbound_messages SET status='test_sent' WHERE id=?", (draft["id"],))
        before = self.db.fetchone("SELECT subject,body FROM outbound_messages WHERE id=?", (draft["id"],))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            editor = web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/edit")
            self.assertEqual(editor.status, 200)
            self.assertIn("Draft history is read-only", editor.body)
            self.assertNotIn("Save Draft", editor.body)
            self.assertIn("Preview Draft", editor.body)
        finally:
            web.close()
        after = self.db.fetchone("SELECT subject,body FROM outbound_messages WHERE id=?", (draft["id"],))
        self.assertEqual(tuple(before), tuple(after))

    def test_test_recipient_is_not_lead_recipient(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign, email="lead@customer.example")
        draft = self.engine.create_draft(campaign, company)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertEqual(page.status, 200)
            self.assertIn("lead@customer.example", page.body)
            self.assertIn("TEST recipient", page.body)
            self.assertIn("Real lead will NOT receive this email", page.body)
        finally:
            web.close()

    def test_production_is_not_created_by_single_draft_flow(self) -> None:
        campaign = self.campaign()
        company = self.import_one(campaign)
        self.engine.create_draft(campaign, company)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=?", (campaign,))["n"], 0)
        self.assertIsNone(self.db.fetchone("SELECT production_approved_at FROM campaigns WHERE id=?", (campaign,))["production_approved_at"])


if __name__ == "__main__":
    unittest.main()

class DraftEligibilitySourceTest(DraftWorkflowTest):
    def test_all_supported_provenance_sources_share_same_draft_eligibility(self) -> None:
        for source_type in ("USER_UPLOAD", "MANUAL_ADD", "AGENT_DISCOVERY", "AGENT_ENRICHMENT"):
            with self.subTest(source_type=source_type):
                campaign = self.campaign(name=f"{source_type} campaign")
                company = self.import_one(campaign, company=f"{source_type} Golf Club")
                self.set_gate(campaign, company)
                self.db.execute(
                    "INSERT OR IGNORE INTO company_research_sources(campaign_id,company_id,source_type,first_seen_at,last_seen_at) VALUES(?,?,?,?,?)",
                    (campaign, company, source_type, "2026-08-23T00:00:00+00:00", "2026-08-23T00:00:00+00:00"),
                )
                result = self.engine.resolve_draft_eligibility(campaign, company)
                self.assertTrue(result["eligible"], result)
                self.assertTrue(self.engine.create_draft(campaign, company)["created"])

    def test_ai_provider_or_research_status_is_not_a_draft_gate(self) -> None:
        campaign = self.campaign(name="Uploaded without AI")
        company = self.import_one(campaign)
        self.set_gate(campaign, company)
        self.db.execute("UPDATE campaigns SET status=? WHERE id=?", (CampaignState.AWAITING_APPROVAL, campaign))
        result = self.engine.resolve_draft_eligibility(campaign, company)
        self.assertTrue(result["eligible"], result)
        self.assertTrue(self.engine.create_draft(campaign, company)["created"])

    def test_web_uses_shared_resolver_and_keeps_eligibility_failure_inline(self) -> None:
        campaign = self.campaign(name="Friendly eligibility")
        company = self.import_one(campaign)
        self.set_gate(campaign, company, qualification="needs_review")
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/campaigns/{campaign}")
            self.assertEqual(page.status, 200)
            self.assertIn("Not ready", page.body)
            self.assertIn("qualification review", page.body)
            self.assertNotIn("Create Draft", page.body)
            posted = web.handle("POST", f"/campaigns/{campaign}/drafts/create", {"company_id": company})
            self.assertEqual(posted.status, 303)
            self.assertIn("campaign-drafts", posted.headers["Location"])
            self.assertNotIn("Request blocked", posted.body)
            follow = web.handle("GET", posted.headers["Location"])
            self.assertIn("not eligible for drafting", follow.body)
            self.assertNotIn("draft creation requires researched Campaign data", follow.body)
        finally:
            web.close()

    def test_test_sent_history_remains_visible_after_campaign_reload(self) -> None:
        campaign = self.campaign(name="Draft lifecycle")
        company = self.import_one(campaign)
        draft = self.engine.create_draft(campaign, company)
        self.db.execute(
            "UPDATE outbound_messages SET status='test_sent',delivery_mode='TEST',provider_message_id=?,sent_at=? WHERE id=?",
            ("<test-lifecycle@example.test>", "2026-08-23T12:00:00+00:00", draft["id"]),
        )
        self.db.execute("UPDATE campaigns SET status=? WHERE id=?", (CampaignState.AWAITING_APPROVAL, campaign))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/campaigns/{campaign}")
            self.assertEqual(page.status, 200)
            self.assertIn("TEST sent", page.body)
            self.assertIn("Preview Draft", page.body)
            self.assertNotIn(f'value="{company}"><button>Create Draft', page.body)
        finally:
            web.close()
        self.assertIsNotNone(self.db.fetchone("SELECT id FROM outbound_messages WHERE id=?", (draft["id"],)))

    def test_generate_does_not_rewind_post_test_campaign_state(self) -> None:
        campaign = self.campaign(name="Generate lifecycle")
        company = self.import_one(campaign)
        self.set_gate(campaign, company)
        self.db.execute("UPDATE campaigns SET status=? WHERE id=?", (CampaignState.AWAITING_APPROVAL, campaign))
        result = self.engine.generate(campaign)
        self.assertEqual(result["drafted"], 1)
        self.assertEqual(self.db.fetchone("SELECT status FROM campaigns WHERE id=?", (campaign,))["status"], CampaignState.AWAITING_APPROVAL)
