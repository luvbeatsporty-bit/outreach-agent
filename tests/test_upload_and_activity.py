from __future__ import annotations

import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from app.db import Database
from app.models import CampaignConfig
from app.providers import FakeEmailProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class UploadAndActivityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "workspace.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider())

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes):
        values = dict(
            name="Upload Activity Campaign",
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United States",
            country_code="US",
            admin_level_1=["California"],
            research_mode="research_workspace",
        )
        values.update(changes)
        return CampaignConfig(**values)

    def campaign(self):
        return self.engine.create_campaign(self.config())

    @staticmethod
    def xlsx_bytes(rows: list[tuple[str, str, str, str, str]]) -> bytes:
        def cell(col: str, row: int, value: str) -> str:
            return f'<c r="{col}{row}" t="inlineStr"><is><t>{value}</t></is></c>'
        headers = ["Company", "Website", "Country", "Admin Level 1", "City"]
        xml = ['<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
        xml.append('<row r="1">' + ''.join(cell(col, 1, value) for col, value in zip("ABCDE", headers)) + '</row>')
        for row_no, values in enumerate(rows, 2):
            xml.append(f'<row r="{row_no}">' + ''.join(cell(col, row_no, value) for col, value in zip("ABCDE", values)) + '</row>')
        xml.append('</sheetData></worksheet>')
        target = Path(tempfile.mktemp(suffix=".xlsx"))
        try:
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("xl/worksheets/sheet1.xml", ''.join(xml))
            return target.read_bytes()
        finally:
            target.unlink(missing_ok=True)

    def upload(self, campaign_id: str, filename: str, payload: bytes):
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            return web.handle("POST", f"/campaigns/{campaign_id}/import", {"return_to": "research_workspace", "return_anchor": "research-actions"}, {"research_file": (filename, payload)})
        finally:
            web.close()

    def test_valid_xlsx_succeeds_through_real_web_handler_and_is_completed(self):
        campaign = self.campaign()
        response = self.upload(campaign, "leads.xlsx", self.xlsx_bytes([("XLSX Club", "https://xlsx.test", "United States", "California", "San Diego")]))
        self.assertEqual(response.status, 303)
        self.assertIn("/leads?campaign=", response.headers["Location"])
        job = self.db.fetchone("SELECT * FROM research_jobs WHERE campaign_id=? ORDER BY started_at DESC LIMIT 1", (campaign,))
        self.assertEqual(job["status"], "COMPLETED")
        self.assertEqual(job["imported_count"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 1)
        self.assertGreater(self.db.fetchone("SELECT COUNT(*) n FROM research_observations WHERE job_id=?", (job["id"],))["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages")["n"], 0)

    def test_valid_csv_succeeds_and_workspace_refreshes(self):
        campaign = self.campaign()
        payload = b"Company,Website,Country,Admin Level 1,City\nCSV Club,https://csv.test,United States,California,San Diego\n"
        response = self.upload(campaign, "leads.csv", payload)
        self.assertEqual(response.status, 303)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", f"/leads?campaign={campaign}").body
            self.assertIn("CSV Club", page)
            self.assertIn("View Import", page)
            self.assertIn("Undo Import", page)
            self.assertIn("Lead Overview", page)
        finally:
            web.close()

    def test_same_company_retry_merges_instead_of_unique_constraint_failure(self):
        campaign = self.campaign()
        first = b"Company,Website,Country,Admin Level 1,City\nRetry Club,https://retry.test,United States,California,San Diego\n"
        self.assertEqual(self.upload(campaign, "first.csv", first).status, 303)
        second = b"Company,Website,Country,Admin Level 1,City\nRetry Club,https://retry.test,United Kingdom,England,London\n"
        self.assertEqual(self.upload(campaign, "retry.csv", second).status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM companies WHERE website='https://retry.test'")["n"], 1)
        latest = self.db.fetchone("SELECT status,duplicate_count FROM research_jobs WHERE campaign_id=? ORDER BY started_at DESC LIMIT 1", (campaign,))
        self.assertEqual(latest["status"], "COMPLETED")
        self.assertEqual(latest["duplicate_count"], 1)

    def test_failed_import_rolls_back_all_contributions_and_retry_is_clean(self):
        campaign = self.campaign()
        original = self.engine._upsert_uploaded_contact
        def fail_on_second(campaign_id, company_id, lead, **kwargs):
            if lead.company_name == "Second Club":
                raise RuntimeError("fixture failure")
            return original(campaign_id, company_id, lead, **kwargs)
        self.engine._upsert_uploaded_contact = fail_on_second
        source = Path(self.temp.name) / "two.csv"
        source.write_text("Company,Website,Country,Admin Level 1,City\nFirst Club,https://first.test,United States,California,San Diego\nSecond Club,https://second.test,United States,California,San Diego\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.engine.import_existing_research(campaign, str(source), source_file="two.csv")
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_observations WHERE campaign_id=?", (campaign,))["n"], 0)
        failed = self.db.fetchone("SELECT status,imported_count FROM research_jobs WHERE campaign_id=? ORDER BY started_at DESC LIMIT 1", (campaign,))
        self.assertEqual(failed["status"], "FAILED")
        self.assertEqual(failed["imported_count"], 0)
        self.engine._upsert_uploaded_contact = original
        self.assertEqual(self.engine.import_existing_research(campaign, str(source), source_file="two.csv")["imported"], 2)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 2)

    def test_invalid_uploads_stay_in_research_workspace_with_clear_error(self):
        campaign = self.campaign()
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            for filename, payload in (("bad.txt", b"hello"), ("empty.csv", b""), ("broken.xlsx", b"not a workbook"), ("missing-company.csv", b"Website\nhttps://missing-company.test\n")):
                response = web.handle("POST", f"/campaigns/{campaign}/import", {"return_to": "research_workspace"}, {"research_file": (filename, payload)})
                self.assertEqual(response.status, 303)
                self.assertIn("/leads?campaign=", response.headers["Location"])
                self.assertIn("Research+upload+failed", response.headers["Location"])
                page = web.handle("GET", response.headers["Location"]).body
                self.assertIn('id="research-actions"', page)
                self.assertIn("Research upload failed. No data was imported.", page)
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 0)
        finally:
            web.close()

    def test_undo_and_restore_remain_available_after_web_upload(self):
        campaign = self.campaign()
        self.upload(campaign, "undo.csv", b"Company,Website,Country,Admin Level 1,City\nUndo Club,https://undo.test,United States,California,San Diego\n")
        job = self.db.fetchone("SELECT id FROM research_jobs WHERE campaign_id=? ORDER BY started_at DESC LIMIT 1", (campaign,))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            undone = web.handle("POST", f"/campaigns/{campaign}/undo-import", {"job_id": job["id"], "return_to": "research_workspace"})
            self.assertEqual(undone.status, 303)
            self.assertEqual(self.db.fetchone("SELECT status FROM research_jobs WHERE id=?", (job["id"],))["status"], "RETRACTED_BY_USER")
            restored = web.handle("POST", f"/campaigns/{campaign}/restore-import", {"job_id": job["id"], "return_to": "research_workspace"})
            self.assertEqual(restored.status, 303)
            self.assertEqual(self.db.fetchone("SELECT status FROM research_jobs WHERE id=?", (job["id"],))["status"], "COMPLETED")
        finally:
            web.close()

    def audit(self, event: str, details: dict | None = None):
        self.db.audit(event, "campaign", "company", "company", details or {})
        return self.db.fetchone("SELECT id FROM audit_logs ORDER BY id DESC LIMIT 1")["id"]

    def test_recent_activity_hide_restore_and_clear_preserve_audit_and_data(self):
        campaign = self.campaign()
        company = self.engine.import_existing_research(campaign, str(self._csv_file("Company,Website,Country,Admin Level 1,City\nActivity Club,https://activity.test,United States,California,San Diego\n")))
        before_activity_audits = self.db.fetchone("SELECT COUNT(*) n FROM audit_logs")["n"]
        audit_id = self.audit("Research Import Undone")
        self.audit("PRODUCTION_APPROVAL_INVALIDATED")
        production_audit_id = self.audit("Production Send Audit")
        self.db.execute("INSERT INTO suppression_list(scope,entry_type,value,reason,source,active,created_at) VALUES(?,?,?,?,?,?,?)", ("GLOBAL", "EMAIL", "dnc@example.test", "unsubscribe", "SYSTEM", 1, "2026-08-18T00:00:00+00:00"))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            page = web.handle("GET", "/").body
            self.assertIn('id="recent-activity"', page)
            self.assertIn("Research import undone", page)
            self.assertIn("Production approval reset", page)
            self.assertNotIn("PRODUCTION_APPROVAL_INVALIDATED", page)
            hidden = web.handle("POST", f"/activity/{audit_id}/hide")
            self.assertEqual(hidden.status, 303)
            self.assertIsNotNone(self.db.fetchone("SELECT * FROM activity_feed_visibility WHERE audit_log_id=?", (audit_id,)))
            self.assertIsNotNone(self.db.fetchone("SELECT id FROM audit_logs WHERE id=?", (audit_id,)))
            hidden_page = web.handle("GET", "/").body
            visible_part = hidden_page.split('id="hidden-activity"', 1)[0]
            self.assertNotIn("Research import undone", visible_part)
            self.assertIn('id="hidden-activity"', hidden_page)
            restored = web.handle("POST", f"/activity/{audit_id}/restore")
            self.assertEqual(restored.status, 303)
            self.assertIn("Research import undone", web.handle("GET", "/").body)
            cleared = web.handle("POST", "/activity/clear")
            self.assertEqual(cleared.status, 303)
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM audit_logs")["n"], before_activity_audits + 3)
            self.assertIsNotNone(self.db.fetchone("SELECT id FROM audit_logs WHERE id=?", (production_audit_id,)))
            self.assertEqual(self.db.fetchone("SELECT active FROM suppression_list WHERE value='dnc@example.test'")["active"], 1)
            cleared_page = web.handle("GET", "/").body
            self.assertIn("Show Hidden Activity", cleared_page)
            self.assertIn("Cancel", cleared_page)
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 1)
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM research_jobs WHERE campaign_id=? AND status='COMPLETED'", (campaign,))["n"], 1)
            restored_all = web.handle("POST", "/activity/restore-all")
            self.assertEqual(restored_all.status, 303)
            self.assertIn("Research import undone", web.handle("GET", "/").body)
        finally:
            web.close()

    def test_activity_limit_and_repetitive_events_are_summarized(self):
        old = os.environ.get("RECENT_ACTIVITY_LIMIT")
        os.environ["RECENT_ACTIVITY_LIMIT"] = "2"
        try:
            self.campaign()
            self.audit("Lead Discovered")
            self.audit("Lead Discovered")
            web = LocalWebApp(self.db, engine=self.engine)
            try:
                page = web.handle("GET", "/").body
                self.assertIn("2 similar", page)
                self.assertEqual(page.count("Recorded safely."), 1)
            finally:
                web.close()
        finally:
            if old is None:
                os.environ.pop("RECENT_ACTIVITY_LIMIT", None)
            else:
                os.environ["RECENT_ACTIVITY_LIMIT"] = old

    def _csv_file(self, content: str) -> Path:
        path = Path(self.temp.name) / f"{len(list(Path(self.temp.name).iterdir()))}.csv"
        path.write_text(content, encoding="utf-8")
        return path


if __name__ == "__main__":
    unittest.main()
