from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.db import Database, utc_now
from app.geography_boundary import GEOGRAPHY_UNVERIFIED, IN_SCOPE, OUTSIDE_GEOGRAPHY
from app.models import CampaignConfig, Lead
from app.providers import FakeEmailProvider, FakeResearchProvider, FakeSearchProvider
from app.workflow import CampaignEngine
from app.web import LocalWebApp


class GlobalDataConsistencyTest(unittest.TestCase):
    """Master regression matrix for identity, provenance, projections and lifecycle.

    These tests intentionally exercise the public mutation paths (CSV upload,
    manual add, correction, campaign edit and reversible removal) rather than
    asserting only the shape of individual database rows.
    """

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "global-data-consistency.sqlite3")
        self.engine = CampaignEngine(
            self.db,
            search=FakeSearchProvider([]),
            research=FakeResearchProvider(),
            email=FakeEmailProvider(),
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def campaign(self, name: str, *, country: str = "United Kingdom", country_code: str = "GB", admin1: list[str] | None = None, customer_type: str = "Golf Course") -> str:
        return self.engine.create_campaign(CampaignConfig(
            name=name,
            customer_type=customer_type,
            icp_description=f"Commercial {customer_type}s",
            country=country,
            country_code=country_code,
            admin_level_1=admin1 or (["England"] if country_code == "GB" else ["California"]),
            research_mode="research_workspace",
        ))

    def upload(self, campaign_id: str, filename: str, data: str) -> dict:
        path = Path(self.temp.name) / filename
        path.write_text(data, encoding="utf-8")
        return self.engine.import_existing_research(campaign_id, str(path), source_file=filename)

    def company(self, campaign_id: str, name: str):
        return self.db.fetchone(
            """SELECT c.*,cc.company_id,cc.contact_id,cc.geography_status AS campaign_geography,
                      cc.projected_country,cc.projected_admin_level_1,cc.projected_admin_level_2,cc.projected_city,
                      cc.qualification_status,cc.qualification_reason,cc.removed_at
                 FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id
                 WHERE cc.campaign_id=? AND c.company_name=?""",
            (campaign_id, name),
        )

    def test_legal_suffix_identity_merges_but_material_domain_name_conflict_does_not(self) -> None:
        campaign = self.campaign("Identity")
        self.upload(campaign, "legal-a.csv", "Company,Website,Country,Admin Level 1,City\nWestminster Park Golf Club Ltd,https://westminster.test,United Kingdom,England,London\n")
        merged = self.upload(campaign, "legal-b.csv", "Company,Website,Country,Admin Level 1,City\nWestminster Park Golf Club Limited,westminster.test,United Kingdom,England,London\n")
        self.assertEqual(merged["duplicate"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM companies WHERE website='https://westminster.test'")["n"], 1)

        rejected = self.upload(campaign, "identity-conflict.csv", "Company,Website,Country,Admin Level 1,City\nNorthstar Automation Labs,https://westminster.test,United Kingdom,England,London\n")
        self.assertEqual(rejected["identity_conflicts"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM identity_conflicts WHERE campaign_id=? AND status='OPEN'", (campaign,))["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM companies")["n"], 1)

    def test_user_geography_corrections_rebuild_and_undo_restore_latest_active_source(self) -> None:
        campaign = self.campaign("Corrections")
        first = self.upload(campaign, "a.csv", "Company,Website,Country,Region / City\nCorrectable Club,https://correctable.test,Canada,Ontario / Toronto\n")
        second = self.upload(campaign, "b.csv", "Company,Website,Country,Region / City\nCorrectable Club,https://correctable.test,United Kingdom,England / Manchester\n")
        third = self.upload(campaign, "c.csv", "Company,Website,Country,Region / City\nCorrectable Club,https://correctable.test,United Kingdom,Greater London / London\n")
        current = self.company(campaign, "Correctable Club")
        self.assertEqual(current["projected_country"], "United Kingdom")
        self.assertEqual(current["projected_admin_level_2"], "Greater London")
        self.assertEqual(current["campaign_geography"], IN_SCOPE)

        # Removing an older correction cannot overwrite the newer active source.
        self.engine.undo_research_import(campaign, second["job_id"])
        still_current = self.company(campaign, "Correctable Club")
        self.assertEqual(still_current["projected_city"], "London")

        # Removing the newest source falls back deterministically to the oldest
        # still-active observation; its Canadian location is outside this UK scope.
        self.engine.undo_research_import(campaign, third["job_id"])
        restored = self.company(campaign, "Correctable Club")
        self.assertEqual(restored["projected_country"], "Canada")
        self.assertEqual(restored["campaign_geography"], OUTSIDE_GEOGRAPHY)

    def test_independent_agent_fact_conflicts_with_user_fact_without_silent_overwrite(self) -> None:
        campaign = self.campaign("Fact conflict")
        self.upload(campaign, "user.csv", "Company,Website,Country,Admin Level 1,City\nFact Club,https://facts.test,United Kingdom,England,London\n")
        row = self.company(campaign, "Fact Club")
        self.engine._persist_research_result(campaign, row["id"], "Employee Count", 120, source_type="USER_UPLOAD", status="PROVIDED")
        self.engine._persist_research_result(campaign, row["id"], "Employee Count", 80, source_type="AGENT_ENRICHMENT", status="VERIFIED_PUBLIC")
        self.engine._rebuild_research_projection(campaign, row["id"])
        fact = self.db.fetchone("SELECT value_json,status FROM research_results WHERE campaign_id=? AND company_id=? AND field_name='Employee Count'", (campaign, row["id"]))
        self.assertEqual(fact["status"], "CONFLICT")
        self.assertEqual(json.loads(fact["value_json"]), 80)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_observations WHERE campaign_id=? AND company_id=? AND field_name='Employee Count'", (campaign, row["id"]))["n"], 2)

    def test_geography_and_qualification_are_independent_and_recalculate_after_campaign_edit(self) -> None:
        campaign = self.campaign("Qualification")
        self.upload(campaign, "qualification.csv", "Company,Website,Country,Admin Level 1,City,Business Type\nEvidence Club,https://evidence.test,United Kingdom,England,London,Golf Course\nNo Evidence Club,https://none.test,United Kingdom,England,Manchester,\n")
        evidence = self.company(campaign, "Evidence Club")
        no_evidence = self.company(campaign, "No Evidence Club")
        self.assertEqual(evidence["campaign_geography"], IN_SCOPE)
        self.assertEqual(evidence["qualification_status"], "qualified")
        self.assertEqual(no_evidence["campaign_geography"], IN_SCOPE)
        self.assertEqual(no_evidence["qualification_status"], "needs_review")
        self.engine.update_campaign_qualification_config(campaign, customer_type="Hotel")
        changed = self.company(campaign, "Evidence Club")
        self.assertEqual(changed["campaign_geography"], IN_SCOPE)
        self.assertEqual(changed["qualification_status"], "disqualified")
        self.engine.update_campaign_qualification_config(campaign, customer_type="Golf Course")
        self.assertEqual(self.company(campaign, "Evidence Club")["qualification_status"], "qualified")

    def test_upload_and_manual_paths_share_unknown_geography_gate(self) -> None:
        campaign = self.campaign("Unknown geography")
        self.upload(campaign, "unknown.csv", "Company,Website,Country,Admin Level 1,City\nUpload Unknown,https://upload-unknown.test,Fictionland,Unknown Region,Made Up Place\n")
        manual = self.engine.add_manual_lead(campaign, Lead("manual", "Manual Unknown", "https://manual-unknown.test", "Fictionland", "Unknown Region", "Made Up Place", "Golf Course"))
        self.assertEqual(self.company(campaign, "Upload Unknown")["campaign_geography"], GEOGRAPHY_UNVERIFIED)
        self.assertEqual(self.db.fetchone("SELECT geography_status FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign, manual["company_id"]))["geography_status"], GEOGRAPHY_UNVERIFIED)

    def test_contact_email_correction_is_campaign_scoped_and_preserves_bounce_safety(self) -> None:
        first = self.campaign("Contact A")
        second = self.campaign("Contact B")
        payload = "Company,Website,Country,Admin Level 1,City,Contact,Email\nShared Contact Club,https://shared-contact.test,United Kingdom,England,London,Alex Smith,old@shared-contact.test\n"
        self.upload(first, "contact-a.csv", payload)
        self.upload(second, "contact-b.csv", payload)
        one, two = self.company(first, "Shared Contact Club"), self.company(second, "Shared Contact Club")
        self.assertEqual(one["company_id"], two["company_id"])
        self.assertNotEqual(one["contact_id"], two["contact_id"])
        self.engine.edit_contact(first, one["contact_id"], email="new@shared-contact.test")
        corrected = self.db.fetchone("SELECT business_email FROM contacts WHERE id=(SELECT contact_id FROM campaign_contacts WHERE campaign_id=? AND company_id=?)", (first, one["company_id"]))
        unaffected = self.db.fetchone("SELECT business_email FROM contacts WHERE id=(SELECT contact_id FROM campaign_contacts WHERE campaign_id=? AND company_id=?)", (second, two["company_id"]))
        self.assertEqual(corrected["business_email"], "new@shared-contact.test")
        self.assertEqual(unaffected["business_email"], "old@shared-contact.test")
        first_contact = self.db.fetchone("SELECT contact_id FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (first, one["company_id"]))["contact_id"]
        self.engine.edit_contact(first, first_contact, status="BOUNCED")
        self.engine.edit_contact(first, first_contact, email="replacement@shared-contact.test")
        status = self.db.fetchone("SELECT status,business_email FROM contacts WHERE id=?", (first_contact,))
        self.assertEqual((status["status"], status["business_email"]), ("BOUNCED", "replacement@shared-contact.test"))

    def test_cross_campaign_geography_projection_and_qualification_do_not_leak(self) -> None:
        uk = self.campaign("UK campaign")
        us = self.campaign("US campaign", country="United States", country_code="US", admin1=["California"], customer_type="Hotel")
        self.upload(uk, "uk.csv", "Company,Website,Country,Admin Level 1,City,Business Type\nShared Identity,https://shared-identity.test,United Kingdom,England,London,Golf Course\n")
        self.upload(us, "us.csv", "Company,Website,Country,Admin Level 1,City,Business Type\nShared Identity,https://shared-identity.test,United States,California,San Diego,Hotel\n")
        england, california = self.company(uk, "Shared Identity"), self.company(us, "Shared Identity")
        self.assertEqual(england["company_id"], california["company_id"])
        self.assertEqual((england["projected_country"], england["campaign_geography"], england["qualification_status"]), ("United Kingdom", IN_SCOPE, "qualified"))
        self.assertEqual((california["projected_country"], california["campaign_geography"], california["qualification_status"]), ("United States", IN_SCOPE, "qualified"))

    def test_approval_is_invalidated_by_projection_change_and_remove_restore_is_reversible(self) -> None:
        campaign = self.campaign("Invalidation")
        upload = self.upload(campaign, "invalidate.csv", "Company,Website,Country,Admin Level 1,City\nInvalidate Club,https://invalidate.test,United Kingdom,England,London\n")
        row = self.company(campaign, "Invalidate Club")
        self.db.execute("UPDATE campaigns SET production_approved_at=?,production_approval_snapshot_json=? WHERE id=?", (utc_now(), "{}", campaign))
        self.db.execute("INSERT INTO production_queue(id,campaign_id,company_id,draft_id,sender_account_id,recipient_email_snapshot,subject_snapshot,body_snapshot,tracking_reference,tracking_url_snapshot,idempotency_key,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("queue-consistency", campaign, row["company_id"], "draft", "sender", "lead@example.test", "S", "B", "t", "https://tracking.example.test", "consistency-key", "READY", utc_now(), utc_now()))
        self.engine.edit_research(campaign, row["company_id"], field_name="Company Description", value="Updated fact")
        invalidated = self.db.fetchone("SELECT production_approved_at FROM campaigns WHERE id=?", (campaign,))
        queue = self.db.fetchone("SELECT status,last_error FROM production_queue WHERE id='queue-consistency'")
        self.assertIsNone(invalidated["production_approved_at"])
        self.assertEqual((queue["status"], queue["last_error"]), ("BLOCKED", "DEPENDENCY_CHANGED_REAPPROVAL_REQUIRED"))
        self.engine.remove_company_from_campaign(campaign, row["company_id"])
        self.assertIsNotNone(self.company(campaign, "Invalidate Club")["removed_at"])
        self.engine.restore_company_to_campaign(campaign, row["company_id"])
        restored = self.company(campaign, "Invalidate Club")
        self.assertIsNone(restored["removed_at"])
        self.assertEqual(restored["campaign_geography"], IN_SCOPE)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign, row["company_id"]))["n"], 1)
        self.assertTrue(upload["job_id"])

    def _remove_all(self, campaign_id: str) -> list[str]:
        ids = [str(row["company_id"]) for row in self.db.fetchall(
            "SELECT company_id FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (campaign_id,)
        )]
        self.engine.remove_companies_from_campaign(campaign_id, ids, reason="Remove All")
        return ids

    def test_removed_match_is_explicit_and_never_silently_reactivates_membership(self) -> None:
        campaign = self.campaign("Removed match")
        first = self.upload(campaign, "removed.csv", "Company,Website,Country,Admin Level 1,City\nRemoved Club,https://removed-match.test,United Kingdom,England,London\n")
        company_id = str(self.company(campaign, "Removed Club")["company_id"])
        self.engine.remove_company_from_campaign(campaign, company_id)

        retry = self.upload(campaign, "removed-retry.csv", "Company,Website,Country,Admin Level 1,City\nRemoved Club,https://removed-match.test,United Kingdom,England,London\n")
        job = self.db.fetchone("SELECT * FROM research_jobs WHERE id=?", (retry["job_id"],))
        membership = self.db.fetchone("SELECT removed_at FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign, company_id))

        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM companies WHERE website='https://removed-match.test'")["n"], 1)
        self.assertIsNotNone(membership["removed_at"])
        self.assertEqual((retry["processed"], retry["imported"], retry["removed_matches"], retry["outcome_total"]), (1, 0, 1, 1))
        self.assertTrue(retry["outcomes_reconciled"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_observations WHERE job_id=?", (retry["job_id"],))["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_job_companies WHERE job_id=?", (retry["job_id"],))["n"], 0)
        self.assertEqual((job["processed_count"], job["imported_count"], job["duplicate_count"]), (1, 0, 0))
        self.assertTrue(first["job_id"])

    def test_five_removed_upload_rows_have_reconciled_removed_match_outcomes_and_ui_guidance(self) -> None:
        campaign = self.campaign("Five removed rows")
        rows = "".join(
            f"Club {index},https://five-removed-{index}.test,United Kingdom,England,London\n" for index in range(1, 6)
        )
        source = "Company,Website,Country,Admin Level 1,City\n" + rows
        self.upload(campaign, "five.csv", source)
        self._remove_all(campaign)
        retry = self.upload(campaign, "five-retry.csv", source)

        self.assertEqual(retry["processed"], 5)
        self.assertEqual(retry["removed_matches"], 5)
        self.assertEqual(retry["imported"], 0)
        self.assertEqual(retry["duplicate"], 0)
        self.assertEqual(retry["outcome_total"], 5)
        self.assertEqual(retry["outcomes"], {
            "new_companies": 0, "merged_existing": 0, "removed_matches": 5,
            "identity_conflicts": 0, "skipped": 0, "failed": 0,
        })
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND removed_at IS NULL", (campaign,))["n"], 0)

        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/leads?campaign={campaign}").body
        finally:
            web.close()
        self.assertIn("Removed Matches: 5", page)
        self.assertIn("Restore required.", page)
        self.assertIn("Restore them before they can re-enter this Campaign.", page)
        self.assertIn("Per-row outcomes reconciled: 5 / 5", page)

    def test_removed_match_restore_rebuilds_scope_qualification_once_without_duplicate_membership(self) -> None:
        campaign = self.campaign("Restore removed match")
        self.upload(campaign, "restore.csv", "Company,Website,Country,Admin Level 1,City,Business Type\nRestore Club,https://restore-match.test,United Kingdom,England,London,Golf Course\n")
        company_id = str(self.company(campaign, "Restore Club")["company_id"])
        self.engine.remove_company_from_campaign(campaign, company_id)
        retry = self.upload(campaign, "restore-retry.csv", "Company,Website,Country,Admin Level 1,City,Business Type\nRestore Club,https://restore-match.test,United Kingdom,England,London,Golf Course\n")
        self.assertEqual(retry["removed_matches"], 1)

        self.engine.restore_company_to_campaign(campaign, company_id)
        restored = self.company(campaign, "Restore Club")
        self.assertIsNone(restored["removed_at"])
        self.assertEqual(restored["campaign_geography"], IN_SCOPE)
        self.assertEqual(restored["qualification_status"], "qualified")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign, company_id))["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM companies WHERE website='https://restore-match.test'")["n"], 1)

    def test_removed_match_upload_is_campaign_scoped_and_cannot_mutate_active_other_campaign(self) -> None:
        first = self.campaign("Removed Campaign A")
        second = self.campaign("Active Campaign B")
        self.upload(first, "a.csv", "Company,Website,Country,Admin Level 1,City,Contact Name,Business Email\nShared Removed,https://cross-removed.test,United Kingdom,England,London,A Contact,a@cross-removed.test\n")
        self.upload(second, "b.csv", "Company,Website,Country,Admin Level 1,City,Contact Name,Business Email\nShared Removed,https://cross-removed.test,United Kingdom,England,Manchester,B Contact,b@cross-removed.test\n")
        company_id = str(self.company(first, "Shared Removed")["company_id"])
        self.engine.remove_company_from_campaign(first, company_id)
        self.db.execute("UPDATE campaigns SET production_approved_at=?,production_approval_snapshot_json=? WHERE id=?", (utc_now(), "{}", second))
        before = self.db.fetchone("SELECT cc.removed_at,cc.geography_status,cc.qualification_status,cc.contact_id,ct.name,ct.business_email,c.production_approved_at FROM campaign_contacts cc JOIN contacts ct ON ct.id=cc.contact_id JOIN campaigns c ON c.id=cc.campaign_id WHERE cc.campaign_id=? AND cc.company_id=?", (second, company_id))

        retry = self.upload(first, "a-retry.csv", "Company,Website,Country,Admin Level 1,City,Contact Name,Business Email\nShared Removed,https://cross-removed.test,United Kingdom,England,London,Changed A,a-changed@cross-removed.test\n")
        after = self.db.fetchone("SELECT cc.removed_at,cc.geography_status,cc.qualification_status,cc.contact_id,ct.name,ct.business_email,c.production_approved_at FROM campaign_contacts cc JOIN contacts ct ON ct.id=cc.contact_id JOIN campaigns c ON c.id=cc.campaign_id WHERE cc.campaign_id=? AND cc.company_id=?", (second, company_id))

        self.assertEqual(retry["removed_matches"], 1)
        self.assertEqual(tuple(before), tuple(after))
        self.assertIsNotNone(self.db.fetchone("SELECT removed_at FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (first, company_id))["removed_at"])

    def test_removed_identity_conflict_wins_over_removed_match_classification(self) -> None:
        campaign = self.campaign("Removed conflict")
        self.upload(campaign, "conflict-base.csv", "Company,Website,Country,Admin Level 1,City\nNorthstar Automation Labs,https://removed-conflict.test,United Kingdom,England,London\n")
        company_id = str(self.company(campaign, "Northstar Automation Labs")["company_id"])
        self.engine.remove_company_from_campaign(campaign, company_id)

        retry = self.upload(campaign, "conflict-retry.csv", "Company,Website,Country,Admin Level 1,City\nWestminster Park Golf Club,https://removed-conflict.test,United Kingdom,England,London\n")
        self.assertEqual(retry["identity_conflicts"], 1)
        self.assertEqual(retry["removed_matches"], 0)
        self.assertEqual(retry["skipped"], 0)
        self.assertEqual(retry["outcome_total"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM identity_conflicts WHERE campaign_id=? AND status='OPEN'", (campaign,))["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM companies")["n"], 1)
        self.assertIsNotNone(self.db.fetchone("SELECT removed_at FROM campaign_contacts WHERE campaign_id=? AND company_id=?", (campaign, company_id))["removed_at"])

    def test_removed_match_restore_never_reopens_sent_queue_item(self) -> None:
        campaign = self.campaign("Sent history")
        self.upload(campaign, "sent.csv", "Company,Website,Country,Admin Level 1,City,Business Type\nSent History Club,https://sent-history.test,United Kingdom,England,London,Golf Course\n")
        company_id = str(self.company(campaign, "Sent History Club")["company_id"])
        self.db.execute("INSERT INTO production_queue(id,campaign_id,company_id,draft_id,sender_account_id,recipient_email_snapshot,subject_snapshot,body_snapshot,tracking_reference,tracking_url_snapshot,idempotency_key,status,created_at,updated_at,sent_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "sent-reupload-queue", campaign, company_id, "draft", "sender", "lead@example.test", "Subject", "Body", "reference", "https://tracking.example.test", "sent-reupload-key", "SENT", utc_now(), utc_now(), utc_now(),
        ))
        self.engine.remove_company_from_campaign(campaign, company_id)
        retry = self.upload(campaign, "sent-retry.csv", "Company,Website,Country,Admin Level 1,City,Business Type\nSent History Club,https://sent-history.test,United Kingdom,England,London,Golf Course\n")
        self.engine.restore_company_to_campaign(campaign, company_id)

        sent = self.db.fetchone("SELECT status,sent_at FROM production_queue WHERE id='sent-reupload-queue'")
        self.assertEqual(retry["removed_matches"], 1)
        self.assertEqual(sent["status"], "SENT")
        self.assertIsNotNone(sent["sent_at"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM production_queue WHERE campaign_id=? AND company_id=? AND status='READY'", (campaign, company_id))["n"], 0)

    def test_failed_import_rolls_back_and_clean_retry_has_no_duplicate_memberships(self) -> None:
        campaign = self.campaign("Atomic retry")
        original = self.engine._upsert_uploaded_contact
        def fail_second(campaign_id, company_id, lead, **kwargs):
            if lead.company_name == "Second Atomic":
                raise RuntimeError("fixture rollback")
            return original(campaign_id, company_id, lead, **kwargs)
        self.engine._upsert_uploaded_contact = fail_second
        csv = "Company,Website,Country,Admin Level 1,City\nFirst Atomic,https://first-atomic.test,United Kingdom,England,London\nSecond Atomic,https://second-atomic.test,United Kingdom,England,London\n"
        with self.assertRaisesRegex(RuntimeError, "fixture rollback"):
            self.upload(campaign, "atomic.csv", csv)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 0)
        self.engine._upsert_uploaded_contact = original
        completed = self.upload(campaign, "atomic.csv", csv)
        self.assertEqual(completed["imported"], 2)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 2)


if __name__ == "__main__":
    unittest.main()
