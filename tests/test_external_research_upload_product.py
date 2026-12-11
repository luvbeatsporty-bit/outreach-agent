from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.models import CampaignConfig
from app.no_ai import NoAIResearchProvider, NoAISearchProvider
from app.providers import FakeEmailProvider
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class ExternalResearchUploadProductTest(unittest.TestCase):
    """Regression coverage for the upload-first ordinary-user lead workflow."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "external-research.sqlite3")
        self.credentials = MemoryCredentialStore()
        self.engine = CampaignEngine(
            self.db,
            search=NoAISearchProvider(),
            research=NoAIResearchProvider(),
            email=FakeEmailProvider(),
        )
        self.web = LocalWebApp(self.db, engine=self.engine, credential_store=self.credentials)

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def campaign(self) -> str:
        return self.engine.create_campaign(CampaignConfig(
            name="External Research Upload",
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United States",
            country_code="US",
            admin_level_1=["California"],
            research_mode="research_workspace",
        ))

    @staticmethod
    def xlsx_bytes() -> bytes:
        headers = ["Golf Course", "Domain", "Country", "Region / City", "Email"]
        values = ["XLSX Fairways", "https://xlsx.example.test", "United States", "California / San Diego", "pro@example.test"]

        def cell(column: str, row: int, value: str) -> str:
            return f'<c r="{column}{row}" t="inlineStr"><is><t>{value}</t></is></c>'

        xml = ['<?xml version="1.0" encoding="UTF-8"?>', '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
        xml.append('<row r="1">' + ''.join(cell(column, 1, value) for column, value in zip("ABCDE", headers)) + '</row>')
        xml.append('<row r="2">' + ''.join(cell(column, 2, value) for column, value in zip("ABCDE", values)) + '</row>')
        xml.append('</sheetData></worksheet>')
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("xl/worksheets/sheet1.xml", ''.join(xml))
        return output.getvalue()

    def test_ordinary_ui_is_upload_first_and_never_exposes_provider_setup(self) -> None:
        campaign = self.campaign()
        before_jobs = self.db.fetchone("SELECT COUNT(*) AS n FROM research_jobs")["n"]
        home = self.web.handle("GET", "/").body
        detail = self.web.handle("GET", f"/campaigns/{campaign}").body
        leads = self.web.handle("GET", f"/leads?campaign={campaign}").body
        settings = self.web.handle("GET", "/settings").body

        for page in (home, detail, leads, settings):
            for forbidden in ("Automatic Research", "Tavily", "Search Provider", "Tavily API Key"):
                self.assertNotIn(forbidden, page)
        self.assertIn("Upload research results from Excel/CSV or add leads manually.", home)
        self.assertIn("Open Leads", home)
        for required in ("Upload Research Results", "Add Manually", "How to Research Leads"):
            self.assertIn(required, detail)
            self.assertIn(required, leads)
        for label in ("Existing Leads", "Qualified", "Needs Review", "Excluded"):
            self.assertIn(label, leads)
        self.assertNotIn("/agent-research", detail)
        self.assertNotIn("/agent-research", leads)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM research_jobs")["n"], before_jobs)

    def test_guide_and_template_are_downloadable_and_safe(self) -> None:
        guide = self.web.handle("GET", "/guide/research")
        self.assertEqual(guide.status, 200)
        for text in ("Do not invent email addresses", "Source URL", "{{Country}}", "{{TargetRoles}}"):
            self.assertIn(text, guide.body)

        template = self.web.handle("GET", "/research-template.csv")
        self.assertEqual(template.status, 200)
        self.assertIn("attachment", template.headers.get("Content-Disposition", ""))
        header = template.body.decode("utf-8").splitlines()[0]
        self.assertEqual(
            header,
            "Company Name,Website,Country,Region / City,Contact Name,Contact Role,Email,Source URL,Notes",
        )

    def test_csv_aliases_evidence_and_row_review_outcomes_are_preserved(self) -> None:
        campaign = self.campaign()
        source = Path(self.temp.name) / "external-results.csv"
        source.write_text(
            "Golf Club,Domain,Country,Region / City,Contact First Name,Contact Role,Email,Source URL,Notes,Research Evidence,Source Title,Qualification Notes,LinkedIn / Contact Page,Customer Type\n"
            "Evidence Club,https://evidence.example.test,United States,California / San Diego,Avery,Course Manager,avery@evidence.example.test,https://evidence.example.test/contact,Official contact page,Public role page,Contact page,Strong customer-type match,https://linkedin.example.test/in/avery,Golf Course\n"
            ",https://missing.example.test,United States,California / San Diego,,,,,,,,,,,\n",
            encoding="utf-8",
        )
        result = self.engine.import_existing_research(campaign, str(source), source_file=source.name)
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["skipped"], 1)

        company = self.db.fetchone("SELECT * FROM companies WHERE company_name='Evidence Club'")
        self.assertIsNotNone(company)
        self.assertEqual(json.loads(company["source_urls_json"]), [
            "https://evidence.example.test",
            "https://evidence.example.test/contact",
            "https://linkedin.example.test/in/avery",
        ])
        custom = json.loads(company["custom_fields_json"])
        self.assertEqual(custom["Customer Type"], "Golf Course")
        self.assertEqual(custom["Research Evidence"], "Public role page")
        self.assertEqual(custom["Source Title"], "Contact page")
        self.assertEqual(custom["Qualification Notes"], "Strong customer-type match")
        self.assertEqual(custom["Notes"], "Official contact page")
        contact = self.db.fetchone("SELECT name,role,business_email FROM contacts WHERE company_id=?", (company["id"],))
        self.assertEqual((contact["name"], contact["role"], contact["business_email"]), ("Avery", "Course Manager", "avery@evidence.example.test"))
        observation = self.db.fetchone("SELECT source_url FROM research_observations WHERE company_id=? ORDER BY observed_at DESC LIMIT 1", (company["id"],))
        self.assertEqual(observation["source_url"], "https://evidence.example.test/contact")
        job = self.db.fetchone("SELECT details_json FROM research_jobs WHERE id=?", (result["job_id"],))
        outcomes = json.loads(job["details_json"])["row_outcomes"]
        self.assertIn({"row": 3, "outcome": "SKIPPED", "reason": "Missing Company Name"}, outcomes)
        page = self.web.handle("GET", f"/leads?campaign={campaign}").body
        self.assertIn("Row review reasons", page)
        self.assertIn("Missing Company Name", page)

    def test_csv_xlsx_and_hidden_legacy_provider_route_need_no_provider(self) -> None:
        campaign = self.campaign()
        xlsx = self.web.handle(
            "POST", f"/campaigns/{campaign}/import", {"return_to": "research_workspace"},
            {"research_file": ("external-results.xlsx", self.xlsx_bytes())},
        )
        self.assertEqual(xlsx.status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 1)
        before_jobs = self.db.fetchone("SELECT COUNT(*) AS n FROM research_jobs WHERE campaign_id=?", (campaign,))["n"]
        legacy = self.web.handle("POST", f"/campaigns/{campaign}/agent-research", {"return_to": "research_workspace"})
        self.assertEqual(legacy.status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM research_jobs WHERE campaign_id=?", (campaign,))["n"], before_jobs)
        manual = self.web.handle("POST", f"/campaigns/{campaign}/manual-add", {
            "company_name": "Manual Upload Alternative", "country": "United States", "admin_level_1": "California", "city": "San Diego",
        })
        self.assertEqual(manual.status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM campaign_contacts WHERE campaign_id=?", (campaign,))["n"], 2)


if __name__ == "__main__":
    unittest.main()
