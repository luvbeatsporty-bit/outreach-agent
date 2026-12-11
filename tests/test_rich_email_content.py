from __future__ import annotations

import json
import re
from html import unescape
from io import BytesIO
import tempfile
import unittest
from unittest.mock import patch
from email import policy
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.models import CampaignConfig
from app.providers import FakeEmailProvider
from app.email_connector import AccountEmailRouter
from app.rich_email import compose_inline_email, normalize_blocks
from app.template_import import import_template_content
from app.email_assets import get_asset
from app.web import LocalWebApp
from app.workflow import CampaignEngine


PNG = b"\x89PNG\r\n\x1a\n" + b"png-test-payload"
JPEG = b"\xff\xd8\xff" + b"jpeg-test-payload"
WEBP = b"RIFF\x10\x00\x00\x00WEBPtest"


class RichEmailContentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "rich.sqlite3")
        self.provider = FakeEmailProvider()
        self.engine = CampaignEngine(self.db, email=self.provider)
        self.sender_id = self.engine.add_email_account("Demo Sender", "fake", "sender@example.test")
        self.template_id, self.template_version = self.engine.add_template(
            "Rich Golf Template", "Hello {{first_name}}", "fallback",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def campaign(self, *, name: str = "Rich Campaign", destination: str | None = None) -> str:
        return self.engine.create_campaign(CampaignConfig(
            name=name,
            customer_type="Golf Course",
            icp_description="Commercial golf courses",
            country="United Kingdom",
            admin_level_1=["England"],
            sender_account_id=self.sender_id,
            email_mode="USER_TEMPLATE",
            email_test_mode="DEMO",
            test_email="owner@example.test",
            tracking_enabled=False,
            template_id=self.template_id,
            template_version=self.template_version,
            destination_website_id=destination,
        ))

    def rich_campaign(self, *, destination: str | None = None) -> str:
        asset_one = self.engine.upload_email_asset("Line-up", "line.png", PNG, "image/png")
        asset_two = self.engine.upload_email_asset("Signature", "signature.jpg", JPEG, "image/jpeg")
        blocks = [
            {"type": "text", "content": "Hi {{first_name}}"},
            {"type": "image", "asset_id": asset_one["id"], "alt_text": "Equipment"},
            {"type": "destination_link", "label": "Explore {{company_name}}"},
            {"type": "image", "asset_id": asset_two["id"], "alt_text": "Ewan signature"},
        ]
        self.engine.create_template_version(self.template_id, "Hello {{first_name}}", "fallback", blocks)
        campaign = self.engine.create_campaign(CampaignConfig(
            name="Rich Campaign",
            customer_type="Golf Course", icp_description="Commercial golf courses",
            country="United Kingdom", admin_level_1=["England"],
            sender_account_id=self.sender_id, email_mode="USER_TEMPLATE",
            email_test_mode="DEMO", test_email="owner@example.test", tracking_enabled=False,
            template_id=self.template_id, template_version=2, destination_website_id=destination,
        ))
        return campaign

    def import_lead(self, campaign_id: str, company: str = "Croydon Fairways Golf Club") -> str:
        path = Path(self.temp.name) / f"{campaign_id}.csv"
        path.write_text(
            "Company,Website,Country,Region / City,Business Type,Contact,Email\n"
            f"{company},https://customer.example,United Kingdom,England / London,Golf Course,Emily Jones,emily@customer.example\n",
            encoding="utf-8",
        )
        self.engine.import_existing_research(campaign_id, str(path))
        row = self.db.fetchone("SELECT company_id FROM campaign_contacts WHERE campaign_id=?", (campaign_id,))
        return str(row["company_id"])

    def test_asset_upload_validation_storage_and_preview_route(self) -> None:
        png = self.engine.upload_email_asset("PNG", "wrong.jpg", PNG, "image/png")
        jpg = self.engine.upload_email_asset("JPEG", "photo.jpeg", JPEG, "image/jpeg")
        webp = self.engine.upload_email_asset("WebP", "photo.webp", WEBP, "image/webp")
        for asset in (png, jpg, webp):
            self.assertTrue(Path(get_asset(self.db, asset["id"], include_deleted=True)["path"]).is_file())
            self.assertNotIn("payload", asset)
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM sqlite_master WHERE name='email_assets'")["n"], 1)
        with self.assertRaisesRegex(ValueError, "unsupported|invalid"):
            self.engine.upload_email_asset("Bad", "bad.png", b"not-an-image", "image/png")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.engine.upload_email_asset("Bad", "bad.jpg", PNG, "image/jpeg")
        with self.assertRaisesRegex(ValueError, "10 MB"):
            self.engine.upload_email_asset("Large", "large.png", PNG + b"x" * (10 * 1024 * 1024), "image/png")
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            response = web.handle("GET", f"/email-assets/{png['id']}")
            self.assertEqual(response.status, 200)
            self.assertEqual(response.body, PNG)
            self.assertEqual(web.handle("GET", "/email-assets/../../etc/passwd").status, 404)
        finally:
            web.close()

    def test_rich_order_resolver_draft_snapshot_preview_and_destination_isolation(self) -> None:
        website = self.engine.add_website("FJD destination", "https://fjd.example/solution")
        campaign = self.rich_campaign(destination=website)
        self.assertIsNotNone(self.engine.resolve_active_campaign_template(campaign))
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        self.assertEqual(draft["status"], "draft")
        self.assertIn("Hi Emily", draft["plain_body"])
        self.assertIn("Croydon Fairways Golf Club", draft["plain_body"])
        self.assertIn("cid:asset_", draft["html_body"])
        self.assertIn("Explore Croydon Fairways Golf Club", draft["plain_body"])
        self.assertNotIn("customer.example", draft["html_body"])
        stored = self.db.fetchone("SELECT html_body,plain_body,asset_snapshot_json,destination_website_snapshot_json FROM outbound_messages WHERE id=?", (draft["id"],))
        self.assertEqual(json.loads(stored["destination_website_snapshot_json"])["default_url"], "https://fjd.example/solution")
        snapshot_row = self.db.fetchone("SELECT rich_content_snapshot_json FROM outbound_messages WHERE id=?", (draft["id"],))
        self.assertEqual([b["type"] for b in json.loads(snapshot_row["rich_content_snapshot_json"])], ["text", "image", "destination_link", "image"])
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            preview = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertEqual(preview.status, 200)
            self.assertIn(f"/campaigns/{campaign}/drafts/{draft['id']}/assets/", preview.body)
            asset_id = json.loads(stored["asset_snapshot_json"])[0]["asset_id"]
            self.assertEqual(web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{asset_id}").status, 200)
            self.assertEqual(web.handle("GET", f"/campaigns/other/drafts/{draft['id']}/assets/{asset_id}").status, 404)
            self.assertEqual(web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/assets/not-in-snapshot").status, 404)
        finally:
            web.close()

    def test_deleted_asset_blocks_future_resolver_but_preserves_historical_draft_until_purge(self) -> None:
        campaign = self.rich_campaign()
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        asset_id = json.loads(self.db.fetchone("SELECT asset_snapshot_json FROM outbound_messages WHERE id=?", (draft["id"],))["asset_snapshot_json"])[0]["asset_id"]
        self.engine.delete_email_asset(asset_id)
        self.assertIsNone(self.engine.resolve_active_campaign_template(campaign))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            preview = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertEqual(preview.status, 200)
            self.assertEqual(web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{asset_id}").status, 200)
        finally:
            web.close()
        self.db.execute("UPDATE email_assets SET purge_at=? WHERE id=?", ("2020-01-01T00:00:00+00:00", asset_id))
        result = self.engine.purge_expired_user_data()
        self.assertEqual(result["resources"], 1)
        self.assertIsNone(self.db.fetchone("SELECT storage_path FROM email_assets WHERE id=? AND purged_at IS NULL", (asset_id,)))
        self.assertEqual(self.db.fetchone("SELECT restorable FROM email_assets WHERE id=?", (asset_id,))["restorable"], 0)
        self.assertEqual(web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{asset_id}").status, 404)
        self.assertTrue(self.db.fetchone("SELECT 1 FROM lifecycle_purge_tombstones WHERE entity_type='email_assets' AND entity_id=?", (asset_id,)))
        web.close()

    def test_restore_asset_revalidates_template_and_unprotected_purge_removes_row_and_bytes(self) -> None:
        campaign = self.rich_campaign()
        company = self.import_lead(campaign)
        self.engine.create_draft(campaign, company)
        asset_id = json.loads(self.db.fetchone("SELECT asset_snapshot_json FROM outbound_messages WHERE campaign_id=?", (campaign,))["asset_snapshot_json"])[0]["asset_id"]
        self.engine.delete_email_asset(asset_id)
        self.assertIsNone(self.engine.resolve_active_campaign_template(campaign))
        self.engine.restore_email_asset(asset_id)
        self.assertIsNotNone(self.engine.resolve_active_campaign_template(campaign))
        orphan = self.engine.upload_email_asset("Orphan", "orphan.png", PNG)
        path = Path(get_asset(self.db, orphan["id"], include_deleted=True)["path"])
        self.engine.delete_email_asset(orphan["id"])
        self.db.execute("UPDATE email_assets SET purge_at=? WHERE id=?", ("2020-01-01T00:00:00+00:00", orphan["id"]))
        self.engine.purge_expired_user_data()
        self.assertFalse(path.exists())
        self.assertIsNone(self.db.fetchone("SELECT id FROM email_assets WHERE id=?", (orphan["id"],)))
        self.assertTrue(self.db.fetchone("SELECT 1 FROM lifecycle_purge_tombstones WHERE entity_type='email_assets' AND entity_id=?", (orphan["id"],)))

    def test_rich_test_send_isolated_and_mime_is_inline_related(self) -> None:
        website = self.engine.add_website("FJD", "https://fjd.example/solution")
        campaign = self.rich_campaign(destination=website)
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        result = self.engine.send_test(campaign, draft["id"])
        self.assertEqual(result["mode"], "DEMO")
        self.assertEqual(len(self.provider.sent), 1)
        sent = self.provider.sent[0]
        self.assertEqual(sent["recipient"], "owner@example.test")
        self.assertEqual(sent["metadata"]["campaign_recipient"], False)
        self.assertTrue(sent["html_body"])
        self.assertEqual(len(sent["inline_assets"]), 2)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=?", (campaign,))["n"], 0)
        first = sent["inline_assets"][0]
        msg = compose_inline_email(sender="sender@example.test", recipient="owner@example.test", subject="Subject", plain_body="fallback", html_body=f"<img src=\"cid:{first['content_id']}\">", assets=[first], asset_bytes={first["asset_id"]: PNG})
        parsed = BytesParser(policy=policy.default).parsebytes(bytes(msg))
        self.assertTrue(parsed.is_multipart())
        self.assertEqual(parsed.get_content_subtype(), "related")
        self.assertTrue(any(part.get("Content-ID") == f"<{first['content_id']}>" and part.get_content_disposition() == "inline" for part in parsed.walk()))

    def test_gmail_test_connector_sends_rich_multipart_related_without_network(self) -> None:
        credentials = MemoryCredentialStore()
        credential_ref = credentials.put("test-oauth-token", label="gmail")
        router = AccountEmailRouter(self.db, credentials)
        sender_id = self.engine.add_email_account(
            "Gmail Sender", "gmail", "sender@gmail.example", credential_ref,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl", "smtp_username": "sender@gmail.example", "auth_type": "app_password"},
            connection_status={"send": {"ok": True}},
        )
        recipient_id = self.engine.add_test_recipient("Owner", "owner@gmail.example")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verified_at=? WHERE id=?", ("2026-08-21T00:00:00+00:00", recipient_id))
        website = self.engine.add_website("FJD", "https://fjd.example/solution")
        campaign = self.rich_campaign(destination=website)
        config = json.loads(self.db.fetchone("SELECT config_json FROM campaigns WHERE id=?", (campaign,))["config_json"])
        config.update({"sender_account_id": sender_id, "email_test_mode": "TEST", "test_recipient_id": recipient_id})
        self.db.execute("UPDATE campaigns SET config_json=? WHERE id=?", (json.dumps(config), campaign))
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        recorder = type("Recorder", (), {"messages": [], "__enter__": lambda self: self, "__exit__": lambda self, *_: False, "send_message": lambda self, message: self.messages.append(message)})()
        with patch.object(AccountEmailRouter, "_smtp", return_value=recorder):
            routed = CampaignEngine(self.db, email=router)
            routed.send_test(campaign, draft["id"])
        message = recorder.messages[0]
        self.assertEqual(message.get_content_subtype(), "related")
        self.assertEqual(message["To"], "owner@gmail.example")
        self.assertTrue(any(part.get("Content-Disposition", "").startswith("inline") for part in message.walk()))
        self.assertTrue(any(part.get("Content-ID") for part in message.walk()))

    def test_legacy_plain_text_template_remains_compatible_and_preview_has_no_side_effects(self) -> None:
        campaign = self.campaign()
        company = self.import_lead(campaign, "Legacy Club")
        before_audit = self.db.fetchone("SELECT COUNT(*) AS n FROM audit_logs")["n"]
        before_queue = self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue")["n"]
        draft = self.engine.create_draft(campaign, company)
        self.assertIsNone(self.db.fetchone("SELECT html_body FROM outbound_messages WHERE id=?", (draft["id"],))["html_body"])
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
        finally:
            web.close()
        self.assertEqual(before_queue, self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue")["n"])
        self.assertGreater(self.db.fetchone("SELECT COUNT(*) AS n FROM audit_logs")["n"], before_audit)  # draft generation only

    def test_normalize_blocks_rejects_unsafe_html_and_preserves_order(self) -> None:
        with self.assertRaises(ValueError):
            normalize_blocks([{"type": "script", "content": "alert(1)"}])
        with self.assertRaises(ValueError):
            normalize_blocks([{"type": "unknown", "content": "bad"}])
        blocks = normalize_blocks([{"type": "text", "content": "A"}, {"type": "destination_link", "label": "CTA"}])
        self.assertEqual([item["type"] for item in blocks], ["text", "destination_link"])

    def test_draft_edit_shows_snapshot_rich_blocks_and_preserves_them_on_save(self) -> None:
        website = self.engine.add_website("FJD Landing", "https://fjd.example/solution")
        campaign = self.rich_campaign(destination=website)
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        before = self.db.fetchone(
            "SELECT subject,body,plain_body,html_body,rich_content_snapshot_json,asset_snapshot_json,destination_website_snapshot_json FROM outbound_messages WHERE id=?",
            (draft["id"],),
        )
        assets = json.loads(before["asset_snapshot_json"])
        first_url = f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{assets[0]['asset_id']}"
        second_url = f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{assets[1]['asset_id']}"
        blocks = json.loads(before["rich_content_snapshot_json"])
        edited_blocks = [dict(block) for block in blocks]
        edited_blocks[0]["content"] = "Edited greeting for Emily"
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            editor = web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/edit")
            self.assertEqual(editor.status, 200)
            self.assertIn("Visual Email Editor", editor.body)
            self.assertIn("Line-up", editor.body)
            self.assertIn("Signature", editor.body)
            self.assertIn(first_url, editor.body)
            self.assertIn(second_url, editor.body)
            self.assertIn("Explore Croydon Fairways Golf Club", editor.body)
            self.assertIn("Reset to Template", editor.body)
            self.assertIn("Your draft-specific changes will be replaced.", editor.body)
            initial_match = re.search(r'data-initial="([^"]*)"', editor.body)
            self.assertIsNotNone(initial_match)
            self.assertEqual(
                [block["type"] for block in json.loads(unescape(initial_match.group(1)))],
                ["text", "image", "destination_link", "image"],
            )

            saved = web.handle(
                "POST",
                f"/campaigns/{campaign}/drafts/{draft['id']}/edit",
                {"subject": "Edited rich subject", "rich_content": json.dumps(edited_blocks)},
            )
            self.assertEqual(saved.status, 303)
            after = self.db.fetchone(
                "SELECT subject,body,plain_body,html_body,rich_content_snapshot_json,asset_snapshot_json,destination_website_snapshot_json FROM outbound_messages WHERE id=?",
                (draft["id"],),
            )
            self.assertEqual(after["subject"], "Edited rich subject")
            self.assertIn("Edited greeting for Emily", after["body"])
            self.assertEqual(after["body"], after["plain_body"])
            self.assertIn("cid:draft_asset-", after["html_body"])
            self.assertEqual([block["type"] for block in json.loads(after["rich_content_snapshot_json"])], ["text", "image", "destination_link", "image"])
            self.assertEqual(after["destination_website_snapshot_json"], before["destination_website_snapshot_json"])

            preview = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertEqual(preview.status, 200)
            self.assertIn("Edited rich subject", preview.body)
            self.assertIn(first_url, preview.body)
            self.assertIn(second_url, preview.body)
            self.assertIn("Explore Croydon Fairways Golf Club", preview.body)
        finally:
            web.close()

    def test_draft_edit_and_preview_use_historical_assets_after_template_changes(self) -> None:
        campaign = self.rich_campaign()
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        before = self.db.fetchone("SELECT asset_snapshot_json FROM outbound_messages WHERE id=?", (draft["id"],))
        old_asset = json.loads(before["asset_snapshot_json"])[0]
        new_asset = self.engine.upload_email_asset("Replacement", "replacement.png", PNG, "image/png")
        self.engine.create_template_version(
            self.template_id,
            "Replacement subject",
            "Replacement body",
            [{"type": "image", "asset_id": new_asset["id"], "alt_text": "Replacement image"}],
        )
        self.engine.assign_campaign_template(campaign, self.template_id, 3)
        old_url = f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{old_asset['asset_id']}"
        new_url = f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{new_asset['id']}"
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            editor = web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/edit")
            preview = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertIn(old_url, editor.body)
            self.assertNotIn(new_url, editor.body)
            self.assertIn(old_url, preview.body)
            self.assertNotIn(new_url, preview.body)
        finally:
            web.close()

    def test_test_sent_rich_draft_is_read_only_and_keeps_visible_historical_assets(self) -> None:
        campaign = self.rich_campaign()
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        before = self.db.fetchone(
            "SELECT subject,body,rich_content_snapshot_json,asset_snapshot_json,destination_website_snapshot_json FROM outbound_messages WHERE id=?",
            (draft["id"],),
        )
        asset = json.loads(before["asset_snapshot_json"])[0]
        self.db.execute("UPDATE outbound_messages SET status='test_sent' WHERE id=?", (draft["id"],))
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            editor = web.handle("GET", f"/campaigns/{campaign}/drafts/{draft['id']}/edit")
            self.assertEqual(editor.status, 200)
            self.assertIn("Draft history is read-only", editor.body)
            self.assertIn("Rich Email Content", editor.body)
            self.assertIn(f"/campaigns/{campaign}/drafts/{draft['id']}/assets/{asset['asset_id']}", editor.body)
            self.assertNotIn("Save Draft", editor.body)
        finally:
            web.close()
        after = self.db.fetchone(
            "SELECT subject,body,rich_content_snapshot_json,asset_snapshot_json,destination_website_snapshot_json FROM outbound_messages WHERE id=?",
            (draft["id"],),
        )
        self.assertEqual(tuple(after), tuple(before))


if __name__ == "__main__":
    unittest.main()

    def test_reset_to_template_refreshes_in_place_without_changing_draft_identity(self) -> None:
        campaign = self.rich_campaign()
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        original_id = draft["id"]
        self.engine.update_draft_rich(
            campaign, original_id, subject="Customer-specific subject",
            rich_content=[{"type": "text", "content": "Customer-specific text"}],
        )
        self.engine.create_template_version(
            self.template_id, "Updated {{company_name}}", "ignored",
            [{"type": "text", "content": "Updated {{first_name}} for {{company_name}}"}],
        )
        self.engine.assign_campaign_template(campaign, self.template_id, 3)

        refreshed = self.engine.reset_draft_to_template(campaign, original_id)
        stored = self.db.fetchone(
            "SELECT id,template_version,subject,plain_body,status FROM outbound_messages WHERE id=?", (original_id,)
        )
        self.assertEqual(refreshed["id"], original_id)
        self.assertEqual(stored["id"], original_id)
        self.assertEqual(stored["template_version"], 3)
        self.assertEqual(stored["subject"], "Updated Croydon Fairways Golf Club")
        self.assertIn("Updated Emily for Croydon Fairways Golf Club", stored["plain_body"])
        audit = self.db.fetchone(
            "SELECT payload_json FROM audit_logs WHERE entity_id=? AND action='Draft Reset to Template' ORDER BY created_at DESC LIMIT 1",
            (original_id,),
        )
        self.assertTrue(json.loads(audit["payload_json"])["same_draft_id"])

    def test_apply_template_refreshes_only_unsent_drafts_and_keeps_sent_history_immutable(self) -> None:
        campaign = self.rich_campaign()
        first_company = self.import_lead(campaign, "First Golf Club")
        sent_draft = self.engine.create_draft(campaign, first_company)
        sent_before = self.db.fetchone(
            "SELECT id,template_version,subject,plain_body,rich_content_snapshot_json,asset_snapshot_json FROM outbound_messages WHERE id=?",
            (sent_draft["id"],),
        )
        self.db.execute("UPDATE outbound_messages SET status='test_sent' WHERE id=?", (sent_draft["id"],))

        second_path = Path(self.temp.name) / "second-golf-club.csv"
        second_path.write_text(
            "Company,Website,Country,Region / City,Business Type,Contact,Email\n"
            "Second Golf Club,https://second.example,United Kingdom,England / London,Golf Course,Jason Lim,jason@second.example\n",
            encoding="utf-8",
        )
        self.engine.import_existing_research(campaign, str(second_path))
        second_company = self.db.fetchone(
            "SELECT c.id FROM companies c WHERE c.company_name='Second Golf Club'"
        )["id"]
        unsent_draft = self.engine.create_draft(campaign, str(second_company))
        unsent_id = unsent_draft["id"]

        self.engine.create_template_version(
            self.template_id, "Version three for {{company_name}}", "ignored",
            [{"type": "text", "content": "Version three hello {{first_name}}"}],
        )
        result = self.engine.apply_template_version_to_unsent_drafts(self.template_id, 3)

        unsent_after = self.db.fetchone(
            "SELECT id,template_version,subject,plain_body,status FROM outbound_messages WHERE id=?", (unsent_id,)
        )
        sent_after = self.db.fetchone(
            "SELECT id,template_version,subject,plain_body,rich_content_snapshot_json,asset_snapshot_json,status FROM outbound_messages WHERE id=?",
            (sent_draft["id"],),
        )
        self.assertEqual(result["drafts_refreshed"], 1)
        self.assertEqual(unsent_after["id"], unsent_id)
        self.assertEqual(unsent_after["template_version"], 3)
        self.assertEqual(unsent_after["subject"], "Version three for Second Golf Club")
        self.assertIn("Version three hello Jason", unsent_after["plain_body"])
        self.assertEqual(dict(sent_after), {**dict(sent_before), "status": "test_sent"})

    def test_archive_hides_template_from_campaign_selection_without_breaking_draft_snapshot(self) -> None:
        campaign = self.rich_campaign()
        company = self.import_lead(campaign)
        draft = self.engine.create_draft(campaign, company)
        before = self.db.fetchone("SELECT subject,html_body FROM outbound_messages WHERE id=?", (draft["id"],))
        self.engine.archive_template(self.template_id)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            selector = web.handle("GET", f"/campaigns/{campaign}/templates/select")
            self.assertNotIn("Rich Golf Template", selector.body)
            preview = web.handle("GET", f"/campaigns/{campaign}/preview?draft_id={draft['id']}")
            self.assertIn(before["subject"], preview.body)
        finally:
            web.close()
        self.engine.restore_archived_template(self.template_id)
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            self.assertIn("Rich Golf Template", web.handle("GET", f"/campaigns/{campaign}/templates/select").body)
        finally:
            web.close()

    def test_template_import_parses_supported_formats_and_web_review_does_not_persist(self) -> None:
        html_import = import_template_content(
            "template.html", b"<p>Hello {{first_name}}</p><a href='https://fjd.example/solution'>Explore</a><img src='poster.png'>"
        )
        self.assertEqual([item["type"] for item in html_import["blocks"]], ["text", "destination_link"])
        self.assertEqual(html_import["blocks"][1]["url"], "https://fjd.example/solution")
        self.assertTrue(html_import["warnings"])
        self.assertEqual(
            [item["content"] for item in import_template_content("template.txt", b"First paragraph\n\nSecond paragraph")["blocks"]],
            ["First paragraph", "Second paragraph"],
        )

        docx = BytesIO()
        with ZipFile(docx, "w") as archive:
            archive.writestr("word/document.xml", """<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main' xmlns:r='http://schemas.openxmlformats.org/officeDocument/2006/relationships'><w:body><w:p><w:r><w:t>Hello from Word</w:t></w:r></w:p><w:p><w:hyperlink r:id='rId1'><w:r><w:t>Open solution</w:t></w:r></w:hyperlink></w:p></w:body></w:document>""")
            archive.writestr("word/_rels/document.xml.rels", """<Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'><Relationship Id='rId1' Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink' Target='https://fjd.example/solution' TargetMode='External'/></Relationships>""")
            archive.writestr("word/media/poster.png", PNG)
        docx_import = import_template_content("template.docx", docx.getvalue())
        self.assertEqual([item["type"] for item in docx_import["blocks"]], ["text", "destination_link"])
        self.assertEqual(docx_import["blocks"][1]["url"], "https://fjd.example/solution")
        self.assertTrue(docx_import["warnings"])

        before = self.db.fetchone("SELECT COUNT(*) AS n FROM templates")["n"]
        web = LocalWebApp(self.db, engine=self.engine)
        try:
            review = web.handle("POST", "/templates/import", {
                "name": "Imported review", "customer_type": "Golf Course", "language": "English",
                "subject": "Hello {{first_name}}", "pasted_content": "Review this before saving.",
            })
            self.assertEqual(review.status, 200)
            self.assertIn("Review Imported Template", review.body)
            self.assertIn("Review this before saving.", review.body)
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM templates")["n"], before)
        finally:
            web.close()


class RichEmailUiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "rich-ui.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider())
        self.web = LocalWebApp(self.db, engine=self.engine)

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def test_settings_exposes_asset_library_upload_preview_rename_delete_and_restore(self) -> None:
        empty = self.web.handle("GET", "/templates")
        self.assertEqual(empty.status, 200)
        self.assertIn("Advanced / Assets and Destination Websites", empty.body)
        self.assertIn("Assets", empty.body)
        self.assertIn("Asset Library", empty.body)
        self.assertIn("Upload Asset", empty.body)
        self.assertIn("PNG / JPEG / WebP · Max 10 MB", empty.body)
        uploaded = self.web.handle("POST", "/settings/email-assets", {"display_name": "Golf Equipment Line-up"}, {"asset": ("line-up.png", PNG)})
        self.assertIn(uploaded.status, {302, 303})
        asset = self.engine.list_email_assets()[0]
        settings = self.web.handle("GET", "/templates")
        self.assertIn("Golf Equipment Line-up", settings.body)
        self.assertIn(f'/email-assets/{asset["id"]}', settings.body)
        self.assertIn("Rename", settings.body)
        renamed = self.web.handle("POST", f'/settings/email-assets/{asset["id"]}/rename', {"display_name": "FJD Golf Line-up"})
        self.assertIn(renamed.status, {302, 303})
        self.assertEqual(self.engine.list_email_assets()[0]["display_name"], "FJD Golf Line-up")
        self.assertEqual(self.web.handle("GET", f'/email-assets/{asset["id"]}').status, 200)
        self.assertIn(self.web.handle("POST", f'/settings/email-assets/{asset["id"]}/delete').status, {302, 303})
        deleted = self.web.handle("GET", "/templates")
        self.assertIn("Recently Deleted Email Assets", deleted.body)
        self.assertIn("Restore", deleted.body)
        self.assertIn(self.web.handle("POST", f'/settings/email-assets/{asset["id"]}/restore').status, {302, 303})

    def test_invalid_asset_upload_returns_safe_settings_error(self) -> None:
        response = self.web.handle("POST", "/settings/email-assets", {"display_name": "Unsafe"}, {"asset": ("unsafe.png", b"not-an-image")})
        self.assertEqual(response.status, 400)
        self.assertIn("Asset Library", response.body)
        self.assertIn("unsupported or invalid image file", response.body)
        self.assertNotIn("Traceback", response.body)

    def test_templates_use_single_visual_editor_and_versioned_rich_order(self) -> None:
        asset = self.engine.upload_email_asset("Ewan Signature Poster", "ewan.png", PNG)
        library = self.web.handle("GET", "/templates")
        self.assertEqual(library.status, 200)
        self.assertIn("Template Library", library.body)
        self.assertIn("Create Manually", library.body)
        self.assertIn("Upload Template", library.body)
        self.assertNotIn("Visual Email Editor", library.body)

        create = self.web.handle("GET", "/templates/new")
        self.assertEqual(create.status, 200)
        self.assertIn("Visual Email Editor", create.body)
        self.assertIn("Add Text", create.body)
        self.assertIn("Add Poster / Image", create.body)
        self.assertIn("Add Link", create.body)
        self.assertIn("Preview current changes", create.body)
        self.assertIn("Upload from computer", create.body)
        self.assertNotIn("Rich blocks JSON", create.body)
        self.assertNotIn("name=\"body\"", create.body)
        self.assertIn("Move up", create.body)
        self.assertIn("Move down", create.body)

        template = self.engine.add_template("UI Rich", "Hi {{first_name}}", "legacy body")
        legacy_page = self.web.handle("GET", f"/templates/{template[0]}/edit")
        match = re.search(r'id="template-editor-[^"]+" data-initial="([^"]*)"', legacy_page.body)
        self.assertIsNotNone(match)
        self.assertEqual(json.loads(unescape(match.group(1))), [{"type": "text", "content": "legacy body"}])
        blocks = [
            {"type": "text", "content": "Hi {{first_name}}"},
            {"type": "image", "asset_id": asset["id"], "alt_text": "Signature"},
            {"type": "destination_link", "label": "Explore the solution", "url": "https://fjd.example/solution"},
            {"type": "text", "content": "Regards"},
        ]
        saved = self.web.handle("POST", f"/templates/{template[0]}/versions", {"subject": "Hi {{first_name}}", "body": "ignored legacy duplicate", "rich_content": json.dumps(blocks)})
        self.assertIn(saved.status, {302, 303})
        stored = self.db.fetchone("SELECT version,body_template,rich_content_json FROM template_versions WHERE template_id=? ORDER BY version DESC LIMIT 1", (template[0],))
        self.assertEqual(stored["version"], 2)
        self.assertEqual([block["type"] for block in json.loads(stored["rich_content_json"])], ["text", "image", "destination_link", "text"])
        self.assertEqual(stored["body_template"], "Hi {{first_name}}\n\n[Image: Signature]\n\nExplore the solution\n\nRegards")
        self.assertNotIn("ignored legacy duplicate", stored["body_template"])

    def test_template_editor_uses_simple_ordered_block_controls(self) -> None:
        page = self.web.handle("GET", "/templates/new")
        self.assertEqual(page.status, 200)
        self.assertIn("const move = (index, direction)", page.body)
        self.assertIn("blocks.push({type:'text',content:''})", page.body)
        self.assertIn("blocks.push({type:'destination_link'", page.body)
        self.assertIn("Replace Poster", page.body)
        self.assertIn("const remove = index", page.body)
        self.assertIn("Move up", page.body)
        self.assertIn("Move down", page.body)
        self.assertNotIn("data-contextual-add-toolbar", page.body)

    def test_template_editor_preview_is_explicit_and_uses_unsaved_editor_state(self) -> None:
        page = self.web.handle("GET", "/templates/new")
        self.assertEqual(page.status, 200)
        self.assertIn('data-action="preview"', page.body)
        self.assertIn('data-preview hidden', page.body)
        self.assertIn('data-preview-subject', page.body)
        self.assertIn('data-preview-body', page.body)
        self.assertIn('Preview of unsaved changes', page.body)
        self.assertIn('Not saved yet', page.body)
        self.assertIn("const renderPreview", page.body)
        self.assertIn("subject?.addEventListener('input',renderPreview);", page.body)
        preview_script = page.body[page.body.index('const renderPreview'):page.body.index('const renderAssets')]
        self.assertNotIn('fetch(', preview_script)
        self.assertNotIn('/templates/', preview_script)
        self.assertNotIn('create_draft', preview_script)

    def test_template_editor_can_upload_an_image_without_visiting_settings(self) -> None:
        response = self.web.handle(
            "POST", "/templates/assets", {"display_name": "Inline Upload"},
            {"asset": ("inline.png", PNG)},
        )
        self.assertEqual(response.status, 200)
        payload = json.loads(response.body)
        self.assertEqual(payload["name"], "Inline Upload")
        self.assertEqual(payload["mime"], "image/png")
        self.assertEqual(payload["preview"], f"/email-assets/{payload['id']}")
        self.assertEqual(len(self.engine.list_email_assets()), 1)
        page = self.web.handle("GET", "/templates/new")
        self.assertIn("Inline Upload", page.body)
        self.assertIn("Upload from computer", page.body)

    def test_template_editor_inline_upload_reports_a_safe_error(self) -> None:
        response = self.web.handle(
            "POST", "/templates/assets", {"display_name": "Unsafe"},
            {"asset": ("unsafe.png", b"not-an-image")},
        )
        self.assertEqual(response.status, 400)
        payload = json.loads(response.body)
        self.assertIn("unsupported or invalid image file", payload["error"])
        self.assertNotIn("Traceback", payload["error"])

    def test_destination_website_is_explicit_on_campaign_and_not_customer_website(self) -> None:
        sender = self.engine.add_email_account("Demo", "fake", "sender@example.test")
        template_id, version = self.engine.add_template("Campaign Template", "Hi", "Body")
        destination = self.engine.add_website("FJD Landing", "https://fjd.example/landing")
        campaign = self.engine.create_campaign(CampaignConfig(
            name="Destination Campaign", customer_type="Golf Course", icp_description="Golf",
            country="United Kingdom", admin_level_1=["England"], sender_account_id=sender,
            email_mode="USER_TEMPLATE", email_test_mode="DEMO", test_email="owner@example.test",
            tracking_enabled=False, template_id=template_id, template_version=version,
            destination_website_id=destination,
        ))
        page = self.web.handle("GET", f"/campaigns/{campaign}")
        self.assertIn("Destination Website", page.body)
        self.assertIn("FJD Landing", page.body)
        self.assertIn("never taken from the customer official website", page.body)


if __name__ == "__main__":
    unittest.main()
