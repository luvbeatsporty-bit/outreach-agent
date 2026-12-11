from __future__ import annotations

import base64
import json
import re
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from app.db import Database
from app.models import CampaignConfig
from app.providers import FakeEmailProvider
from app.template_import import default_template_name, import_template_content
from app.web import LocalWebApp
from app.workflow import CampaignEngine


PNG = b"\x89PNG\r\n\x1a\nphase-3-lineup"
JPEG = b"\xff\xd8\xffphase-3-signature"


def representative_word_template() -> bytes:
    """Build a hermetic DOCX fixture matching the Phase 3 golden email shape."""
    document = b'''<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
            xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
            xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">
  <w:body>
    <w:p><w:r><w:t>Subject: On-Course Demo for {{GolfClub}}?</w:t></w:r></w:p>
    <w:p><w:r><w:t>Hi {{FirstName}},</w:t></w:r></w:p>
    <w:p><w:r><w:t>I thought this might be relevant to {{GolfClub}}.</w:t></w:r></w:p>
    <w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData><a:blip r:embed="rImg1"/></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
    <w:p><w:r><w:t>You can also explore the complete solution here:</w:t></w:r></w:p>
    <w:p><w:hyperlink r:id="rLink1"><w:r><w:t>Explore the Full FJD Golf Course Solution</w:t></w:r></w:hyperlink></w:p>
    <w:p><w:r><w:t>Would you be open to an on-course demo?</w:t></w:r></w:p>
    <w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData><a:blip r:embed="rImg2"/></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
    <w:p><w:r><w:t>Unsubscribe text</w:t></w:r></w:p>
  </w:body>
</w:document>'''
    relationships = b'''<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rImg1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/golf-line-up.png"/>
  <Relationship Id="rLink1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://fjd.example/golf-course-solution" TargetMode="External"/>
  <Relationship Id="rImg2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/ewan-signature.jpg"/>
</Relationships>'''
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", document)
        archive.writestr("word/_rels/document.xml.rels", relationships)
        archive.writestr("word/media/golf-line-up.png", PNG)
        archive.writestr("word/media/ewan-signature.jpg", JPEG)
    return buffer.getvalue()


class UploadFirstTemplatesPhase3Test(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase3-upload-first.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider())
        self.web = LocalWebApp(self.db, engine=self.engine)

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def import_golden_docx(self, filename: str = "英国高尔夫_副本.docx"):
        return self.web.handle(
            "POST", "/templates/import", {}, {"import_file": (filename, representative_word_template())}
        )

    @staticmethod
    def review_session_id(body: str) -> str:
        match = re.search(r'name="import_session_id" value="(import-[^"]+)"', body)
        if not match:
            raise AssertionError("Import review did not retain a temporary session id")
        return match.group(1)

    def test_upload_is_primary_and_metadata_is_deferred_until_review(self) -> None:
        library = self.web.handle("GET", "/templates")
        self.assertEqual(library.status, 200)
        self.assertIn('class="button" href="/templates/import">Upload Template', library.body)
        self.assertIn('class="button secondary" href="/templates/new">Create Manually', library.body)
        self.assertLess(library.body.index("Upload Template"), library.body.index("Create Manually"))

        upload = self.web.handle("GET", "/templates/import")
        self.assertEqual(upload.status, 200)
        for value in ("Upload Email Template", "Choose File", "Word (.docx)", "HTML (.html, .htm)", "Text (.txt)", "Parse and Review"):
            self.assertIn(value, upload.body)
        self.assertNotIn("Template Name", upload.body)
        self.assertNotIn("Customer Type", upload.body)
        self.assertEqual(default_template_name("英国高尔夫_副本.docx"), "英国高尔夫_副本")

    def test_golden_docx_preserves_subject_placeholders_images_link_and_order(self) -> None:
        parsed = import_template_content("golf-outreach.docx", representative_word_template())
        self.assertEqual(parsed["subject"], "On-Course Demo for {{GolfClub}}?")
        self.assertEqual(parsed["warnings"], [])
        self.assertEqual([block["type"] for block in parsed["blocks"]], [
            "text", "text", "import_image", "text", "destination_link", "text", "import_image", "text",
        ])
        self.assertEqual(parsed["blocks"][0]["content"], "Hi {{FirstName}},")
        self.assertEqual(parsed["blocks"][1]["content"], "I thought this might be relevant to {{GolfClub}}.")
        self.assertEqual(parsed["blocks"][4], {
            "type": "destination_link",
            "label": "Explore the Full FJD Golf Course Solution",
            "url": "https://fjd.example/golf-course-solution",
        })
        self.assertEqual([item["payload"] for item in parsed["media"]], [PNG, JPEG])
        self.assertEqual([item["filename"] for item in parsed["media"]], ["golf-line-up.png", "ewan-signature.jpg"])
        self.assertNotIn("Subject:", "\n".join(str(block.get("content") or "") for block in parsed["blocks"]))

    def test_review_cancel_keeps_templates_unpersisted_and_removes_temporary_assets(self) -> None:
        before = self.db.fetchone("SELECT COUNT(*) AS n FROM templates")["n"]
        review = self.import_golden_docx()
        self.assertEqual(review.status, 200)
        self.assertIn("Review Imported Template", review.body)
        self.assertIn("Nothing has been saved yet.", review.body)
        self.assertIn("英国高尔夫_副本", review.body)
        self.assertIn("On-Course Demo for {{GolfClub}}?", review.body)
        self.assertIn("Detected:</b> 5 text sections · 2 images · 1 links", review.body)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM templates")["n"], before)
        session_id = self.review_session_id(review.body)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM template_import_sessions")["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_assets")["n"], 2)
        self.assertEqual(self.engine.list_email_assets(), [])
        self.assertEqual(
            self.db.fetchone("SELECT COUNT(*) AS n FROM email_assets WHERE import_session_id=?", (session_id,))["n"], 2,
        )

        cancelled = self.web.handle("GET", f"/templates/import/cancel?session={session_id}")
        self.assertEqual(cancelled.status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM templates")["n"], before)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM template_import_sessions")["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_assets")["n"], 0)
        self.assertEqual(list((Path(self.temp.name) / "email_assets").glob("*")), [])

    def test_html_txt_save_library_selector_and_abandoned_import_cleanup(self) -> None:
        html = (
            b"<p>Hi {{FirstName}}</p>"
            + b'<img src="data:image/png;base64,' + base64.b64encode(PNG) + b'">'
            + b"<p>After image</p><a href='https://fjd.example/solution'>Explore</a>"
            + b"<img src='https://untrusted.example/poster.png'>"
        )
        html_import = import_template_content("template.html", html)
        self.assertEqual([block["type"] for block in html_import["blocks"]], ["text", "import_image", "text", "destination_link"])
        self.assertEqual(html_import["blocks"][-1]["url"], "https://fjd.example/solution")
        self.assertEqual(html_import["media"][0]["payload"], PNG)
        self.assertTrue(html_import["warnings"])
        self.assertEqual(
            [block["content"] for block in import_template_content("template.txt", b"First\n\nSecond")["blocks"]],
            ["First", "Second"],
        )

        review = self.import_golden_docx("FJD Golf Outreach.docx")
        session_id = self.review_session_id(review.body)
        temporary_assets = self.db.fetchall(
            "SELECT id FROM email_assets WHERE import_session_id=? ORDER BY created_at,id", (session_id,)
        )
        # Simulate a user removing the second imported image while reviewing.
        # Explicit Save must promote only the image still present in the editor.
        blocks = [
            {"type": "text", "content": "Hi {{FirstName}},"},
            {"type": "image", "asset_id": temporary_assets[0]["id"], "alt_text": "Golf equipment line-up"},
            {"type": "destination_link", "label": "Explore the Full FJD Golf Course Solution", "url": "https://fjd.example/golf-course-solution"},
        ]
        saved = self.web.handle("POST", "/templates", {
            "name": "FJD Golf Outreach", "customer_type": "Golf Course", "language": "English",
            "description": "Imported Word outreach", "subject": "On-Course Demo for {{GolfClub}}?",
            "rich_content": json.dumps(blocks), "import_session_id": session_id,
        })
        self.assertEqual(saved.status, 303)
        template = self.db.fetchone("SELECT id FROM templates WHERE name=?", ("FJD Golf Outreach",))
        self.assertIsNotNone(template)
        version = self.db.fetchone("SELECT version,rich_content_json FROM template_versions WHERE template_id=?", (template["id"],))
        self.assertEqual(version["version"], 1)
        self.assertEqual([block["type"] for block in json.loads(version["rich_content_json"])], ["text", "image", "destination_link"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM template_import_sessions")["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_assets WHERE import_session_id IS NULL")["n"], 1)
        self.assertIsNone(self.db.fetchone("SELECT id FROM email_assets WHERE id=?", (temporary_assets[1]["id"],)))
        self.assertIn("FJD Golf Outreach", self.web.handle("GET", "/templates").body)
        campaign_id = self.engine.create_campaign(CampaignConfig(
            name="Imported Template Campaign", country="United Kingdom", customer_type="Golf Course", icp_description="Golf clubs",
        ))
        self.assertIn("FJD Golf Outreach", self.web.handle("GET", f"/campaigns/{campaign_id}/templates/select").body)

        abandoned = self.web.handle(
            "POST", "/templates/import", {},
            {"import_file": ("abandoned.html", b'<img src="data:image/png;base64,' + base64.b64encode(PNG) + b'">')},
        )
        abandoned_session = self.review_session_id(abandoned.body)
        self.db.execute("UPDATE template_import_sessions SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (abandoned_session,))
        reopened = self.web.handle("GET", "/templates/import")
        self.assertEqual(reopened.status, 200)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM template_import_sessions WHERE id=?", (abandoned_session,))["n"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_assets WHERE import_session_id=?", (abandoned_session,))["n"], 0)


if __name__ == "__main__":
    unittest.main()
