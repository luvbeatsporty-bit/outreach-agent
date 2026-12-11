from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database, utc_now
from app.email_connector import AccountEmailRouter, EmailConnectorError, EmailProviderRegistry
from app.web import LocalWebApp
from app.models import CampaignConfig
from app.states import CampaignState


class Phase3WebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase3.sqlite3")
        self.credentials = MemoryCredentialStore()
        self.web = LocalWebApp(self.db, credential_store=self.credentials)
        self.web.engine.email.validate_connection = Mock(return_value={
            "send": {"ok": True}, "receive": {"ok": True},
            "threading": "SUPPORTED", "test_only": True,
        })

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def post(self, path: str, form: dict[str, str] | None = None, files=None):
        return self.web.handle("POST", path, form or {}, files or {})

    def test_public_health_endpoint_is_non_sensitive_and_database_backed(self):
        response = self.web.handle("GET", "/healthz")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers, {"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(json.loads(response.body), {"ok": True})
        self.assertNotIn(str(self.db.path), response.body)

    def test_navigation_registry_and_current_gmail_product_scope(self):
        for path in ("/", "/campaigns", "/campaigns/new", "/leads", "/replies", "/analytics", "/templates", "/settings", "/human-review"):
            response = self.web.handle("GET", path)
            self.assertEqual(response.status, 200, path)
            self.assertIn("SAFETY MODE", response.body)
        registry = EmailProviderRegistry()
        self.assertEqual(registry.suggest("person@gmail.com")["suggested_provider"], "gmail")
        self.assertIsNone(registry.suggest("sales@company.example")["suggested_provider"])
        self.assertEqual({item.provider_id for item in registry.all()}, {"gmail", "microsoft", "feishu", "icloud", "yahoo", "generic_smtp_imap", "fake"})
        settings = self.web.handle("GET", "/settings").body
        self.assertIn("Gmail / Google Workspace", settings)
        self.assertIn("Connect Gmail", settings)
        self.assertIn("Google App Password", settings)
        self.assertNotIn("Connect with Google", settings)
        self.assertNotIn("Advanced: Use a Google App Password instead", settings)
        self.assertIn("Test Recipients", settings)
        self.assertNotIn("OWNER_SETUP_REQUIRED", settings)
        self.assertNotIn("Microsoft 365 / Outlook", settings)
        self.assertNotIn("Feishu Mail", settings)
        self.assertNotIn("iCloud Mail", settings)
        self.assertNotIn("Yahoo Mail", settings)
        self.assertNotIn("Other SMTP / IMAP", settings)
        self.assertNotIn("Developer / Demo Email", settings)

    def test_gmail_settings_use_primary_app_password_flow(self):
        settings = self.web.handle("GET", "/settings").body
        self.assertIn('id="settings_email_provider" data-email-field="provider" name="provider" type="hidden" value="gmail"', settings)
        self.assertNotIn('data-email-app-password', settings)
        self.assertIn('id="settings_email_mail_password" data-email-field="mail_password" name="mail_password" type="password"', settings)
        self.assertIn("Connect Gmail", settings)
        self.assertIn("How do I get an App Password?", settings)
        self.assertNotIn("Connect with Google", settings)
        self.assertNotIn("Google OAuth is not configured for this build", settings)
        self.assertNotIn("Advanced: Use a Google App Password instead", settings)
        self.assertNotIn('name="smtp_host"', settings)
        self.assertNotIn('name="imap_host"', settings)
        self.assertNotIn('<select name="provider"><option value="gmail"', settings)
        self.assertNotIn("saveButton.disabled = !open", settings)

    def test_public_email_posts_fail_closed_except_direct_gmail_app_password_connection(self):
        for provider in ("outlook", "microsoft", "feishu", "icloud", "yahoo", "generic_smtp_imap", "fake"):
            response = self.post("/settings/email-accounts", {
                "name": provider.title(), "email_address": f"{provider}@example.test", "provider": provider,
                "mail_password": "not-stored",
            })
            self.assertEqual(response.status, 400, provider)
            self.assertIn("Only Gmail / Google Workspace", response.body)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_accounts")["n"], 0)

        password = "gmail-app-password-not-in-sqlite"
        response = self.post("/settings/email-accounts", {
            "name": "Workspace Sales", "email_address": "sales@company.example", "provider": "gmail", "mail_password": password,
        })
        self.assertEqual(response.status, 303)
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address='sales@company.example'")
        self.assertEqual(account["provider"], "gmail")
        self.assertEqual(json.loads(account["connection_config_json"])["auth_method"], "app_password")
        self.assertNotIn(password, Path(self.db.path).read_bytes().decode("latin1"))

    def test_legacy_provider_is_preserved_but_excluded_from_new_user_flows(self):
        legacy_id = self.web.engine.add_email_account("Legacy Outlook", "microsoft", "legacy@example.test")
        settings = self.web.handle("GET", "/settings").body
        self.assertIn("Legacy Outlook", settings)
        self.assertIn("Unsupported in this version", settings)
        self.assertIn("Deferred / preserved for history", settings)
        self.assertNotIn(f'/settings/email-accounts/{legacy_id}/test', settings)
        self.assertEqual(self.post(f"/settings/email-accounts/{legacy_id}/test", {"kind": "both"}).status, 400)
        campaign = self.web.handle("GET", "/campaigns/new").body
        self.assertNotIn("Legacy Outlook", campaign)
        self.assertNotIn("legacy@example.test", campaign)
        recipient = self.web.engine.add_test_recipient("My inbox", "owner@example.test")
        with self.assertRaisesRegex(ValueError, "connected real Sender Account"):
            self.web.engine.request_test_recipient_verification(recipient, legacy_id, "https://agent.example.test")

    def test_campaign_inline_connector_is_gmail_only(self):
        campaign = self.web.handle("GET", "/campaigns/new").body
        self.assertIn('id="inline_email_connector" data-email-connector', campaign)
        self.assertIn("+ Connect Gmail", campaign)
        self.assertIn("Connect Gmail", campaign)
        self.assertNotIn("Connect with Google", campaign)
        self.assertNotIn("Advanced: Use a Google App Password instead", campaign)
        self.assertNotIn("inline_email_smtp_host", campaign)
        self.assertNotIn("Developer / Demo Email", campaign)
        blocked = self.post("/campaigns/inline-email", {
            "provider": "fake", "name": "Nope", "email_address": "nope@example.test",
            "google_app_password_advanced": "true", "mail_password": "x",
        })
        self.assertEqual(blocked.status, 400)

    def _ready_gmail_sender(self, name: str = "Megan", email: str = "megan@example.test") -> str:
        """Create a non-secret Gmail fixture with explicit SMTP success."""
        return self.web.engine.add_email_account(
            name, "gmail", email,
            credential_reference="test-gmail-credential-reference",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_status={"send": {"ok": True}, "receive": {"ok": True}},
        )

    def _test_ready_campaign(
        self, sender_account_id: str | None = None, *, bind_test_recipient: bool = True,
    ) -> tuple[str, str, str]:
        template_id, version = self.web.engine.add_template("Sender Binding Template", "Hello", "Hello")
        recipient_id = self.web.engine.add_test_recipient("Megan", "verified-owner@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED' WHERE id=?", (recipient_id,))
        campaign_id = self.web.engine.create_campaign(CampaignConfig(
            name="Sender Binding", customer_type="Golf Course", icp_description="Official golf courses",
            country="United States", sender_account_id=sender_account_id, email_test_mode="TEST",
            test_recipient_id=recipient_id if bind_test_recipient else None, tracking_enabled=False, template_id=template_id,
            template_version=version,
        ))
        self.db.execute("UPDATE campaigns SET status=? WHERE id=?", (CampaignState.TEST_READY, campaign_id))
        company_id = f"company-{campaign_id}"
        draft_id = f"draft-{campaign_id}"
        self.db.execute(
            "INSERT INTO companies(id,company_name,website,country,admin_level_1,city,customer_type,description,custom_fields_json,source_urls_json,geography_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (company_id, "Croydon Fairways Golf Club", "https://croydon.example.test", "United States", "California", "Los Angeles", "Golf Course", "", "{}", "[]", "IN_SCOPE", utc_now()),
        )
        self.db.execute(
            "INSERT INTO outbound_messages(id,campaign_id,company_id,sender_account_id,recipient_email,subject,body,template_id,template_version,message_kind,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (draft_id, campaign_id, company_id, sender_account_id or "", "lead@example.test", "Hello", "Hello", template_id, version, "OUTREACH", "draft", utc_now()),
        )
        return campaign_id, draft_id, recipient_id

    def test_campaign_sender_binding_is_explicit_and_preview_submits_bound_sender(self):
        sender_id = self._ready_gmail_sender()
        disabled_id = self.web.engine.add_email_account(
            "Disabled", "gmail", "disabled@example.test", credential_reference="test-disabled-ref",
            capabilities={"send": True}, connection_status={"send": {"ok": True}},
        )
        self.web.engine.update_email_account(disabled_id, active=False)
        unready_id = self.web.engine.add_email_account(
            "Not ready", "gmail", "unready@example.test", credential_reference="test-unready-ref",
            capabilities={"send": True}, connection_status={"send": {"ok": False}},
        )
        campaign_id, draft_id, _recipient_id = self._test_ready_campaign()

        detail = self.web.handle("GET", f"/campaigns/{campaign_id}")
        self.assertIn("No Sender Account is bound", detail.body)
        self.assertIn("Megan — megan@example.test", detail.body)
        self.assertNotIn("Disabled — disabled@example.test", detail.body)
        self.assertNotIn("Not ready — unready@example.test", detail.body)

        saved = self.post(f"/campaigns/{campaign_id}/sender", {"sender_account_id": sender_id})
        self.assertEqual(saved.status, 303)
        self.assertTrue(saved.headers["Location"].endswith("#campaign-sender"))
        self.assertEqual(self.web.engine.campaign(campaign_id)["config"]["sender_account_id"], sender_id)

        preview = self.web.handle("GET", f"/campaigns/{campaign_id}/preview?draft_id={draft_id}")
        self.assertEqual(preview.status, 200)
        self.assertIn("From:</b> Megan &lt;megan@example.test&gt;", preview.body)
        self.assertIn('name="sender_account_id" value="' + sender_id + '"', preview.body)
        self.assertIn("verified-owner@example.test", preview.body)
        self.assertIn("Real lead will NOT receive this email.", preview.body)

    def test_campaign_test_recipient_binding_is_explicit_and_persisted(self):
        sender_id = self._ready_gmail_sender()
        campaign_id, _draft_id, verified_id = self._test_ready_campaign(
            sender_id, bind_test_recipient=False,
        )
        unverified_id = self.web.engine.add_test_recipient("Unverified", "unverified@example.test")
        disabled_id = self.web.engine.add_test_recipient("Disabled", "disabled@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED' WHERE id=?", (disabled_id,))
        self.web.engine.update_test_recipient(disabled_id, active=False)
        deleted_id = self.web.engine.add_test_recipient("Deleted", "deleted@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED' WHERE id=?", (deleted_id,))
        self.web.engine.delete_test_recipient(deleted_id)

        detail = self.web.handle("GET", f"/campaigns/{campaign_id}")
        self.assertIn("No verified Test Recipient is bound", detail.body)
        self.assertIn("Megan — verified-owner@example.test — VERIFIED", detail.body)
        self.assertNotIn("Unverified — unverified@example.test", detail.body)
        self.assertNotIn("Disabled — disabled@example.test", detail.body)
        self.assertNotIn("Deleted — deleted@example.test", detail.body)
        self.assertEqual(self.web.engine.campaign(campaign_id)["config"]["test_recipient_id"], None)
        with self.assertRaisesRegex(ValueError, "active, verified Test Recipient"):
            self.web.engine.assign_campaign_test_recipient(campaign_id, unverified_id)
        with self.assertRaisesRegex(ValueError, "active, verified Test Recipient"):
            self.web.engine.assign_campaign_test_recipient(campaign_id, disabled_id)
        with self.assertRaisesRegex(ValueError, "active, verified Test Recipient"):
            self.web.engine.assign_campaign_test_recipient(campaign_id, deleted_id)

        before = int(self.db.fetchone(
            "SELECT COUNT(*) AS n FROM campaign_config_snapshots WHERE campaign_id=?", (campaign_id,)
        )["n"])
        saved = self.post(
            f"/campaigns/{campaign_id}/test-recipient", {"test_recipient_id": verified_id},
        )
        self.assertEqual(saved.status, 303)
        self.assertTrue(saved.headers["Location"].endswith("#campaign-test-recipient"))
        self.assertEqual(self.web.engine.campaign(campaign_id)["config"]["test_recipient_id"], verified_id)
        self.assertEqual(int(self.db.fetchone(
            "SELECT COUNT(*) AS n FROM campaign_config_snapshots WHERE campaign_id=?", (campaign_id,)
        )["n"]), before + 1)
        reloaded = self.web.handle("GET", f"/campaigns/{campaign_id}")
        self.assertIn("Selected Test Recipient:</b> Megan &lt;verified-owner@example.test&gt; — VERIFIED", reloaded.body)

    def test_test_recipient_missing_gates_final_confirmation_until_explicitly_bound(self):
        sender_id = self._ready_gmail_sender()
        campaign_id, draft_id, recipient_id = self._test_ready_campaign(
            sender_id, bind_test_recipient=False,
        )

        preview = self.web.handle("GET", f"/campaigns/{campaign_id}/preview?draft_id={draft_id}")
        self.assertIn("Test Recipient — Not set — verified Test Recipient required", preview.body)
        self.assertIn("Choose a verified Test Recipient before sending.", preview.body)
        self.assertNotIn("Type SEND TEST to confirm", preview.body)
        self.assertNotIn("Send this Test Email only", preview.body)

        self.post(f"/campaigns/{campaign_id}/test-recipient", {"test_recipient_id": recipient_id})
        bound = self.web.handle("GET", f"/campaigns/{campaign_id}/preview?draft_id={draft_id}")
        self.assertIn("TEST recipient:</b> Megan &lt;verified-owner@example.test&gt; — VERIFIED", bound.body)
        self.assertIn("From:</b> Megan &lt;megan@example.test&gt;", bound.body)
        self.assertIn("Intended Lead Recipient:</b> lead@example.test", bound.body)
        self.assertIn("Type SEND TEST to confirm", bound.body)
        self.assertIn("Send this Test Email only", bound.body)
        self.assertIn('name="test_recipient_id" value="' + recipient_id + '"', bound.body)

    def test_campaign_sender_binding_revalidates_active_smtp_and_secure_credential(self):
        campaign_id, _draft_id, _recipient_id = self._test_ready_campaign()
        missing_credential = self.web.engine.add_email_account(
            "Missing credential", "gmail", "missing-credential@example.test",
            capabilities={"send": True}, connection_status={"send": {"ok": True}},
        )
        unready = self.web.engine.add_email_account(
            "Unready", "gmail", "unready@example.test", credential_reference="test-unready-ref",
            capabilities={"send": True}, connection_status={"send": {"ok": False}},
        )
        disabled = self._ready_gmail_sender("Disabled", "disabled@example.test")
        self.web.engine.update_email_account(disabled, active=False)

        with self.assertRaisesRegex(ValueError, "no secure credential"):
            self.web.engine.assign_campaign_sender(campaign_id, missing_credential)
        with self.assertRaisesRegex(ValueError, "Sending ready"):
            self.web.engine.assign_campaign_sender(campaign_id, unready)
        with self.assertRaisesRegex(ValueError, "active Sender Account"):
            self.web.engine.assign_campaign_sender(campaign_id, disabled)
        self.assertIsNone(self.web.engine.campaign(campaign_id)["config"]["sender_account_id"])

    def test_send_test_missing_or_mismatched_sender_stays_in_preview_and_never_falls_back(self):
        sender_id = self._ready_gmail_sender()
        other_id = self._ready_gmail_sender("Other", "other@example.test")
        campaign_id, draft_id, _recipient_id = self._test_ready_campaign(sender_id)

        missing = self.post(f"/campaigns/{campaign_id}/send-test", {"draft_id": draft_id, "confirmation": "SEND TEST"})
        self.assertEqual(missing.status, 400)
        self.assertIn("Choose a Gmail sender before sending this TEST email.", missing.body)
        self.assertNotIn("Request blocked", missing.body)
        self.assertNotIn("sender_account_id is required", missing.body)

        mismatched = self.post(f"/campaigns/{campaign_id}/send-test", {
            "draft_id": draft_id, "sender_account_id": other_id, "confirmation": "SEND TEST",
        })
        self.assertEqual(mismatched.status, 400)
        self.assertIn("does not match this Campaign", mismatched.body)
        self.assertNotIn("Request blocked", mismatched.body)
        self.assertEqual(self.web.engine.campaign(campaign_id)["config"]["sender_account_id"], sender_id)

    def test_verification_cooldown_redirects_to_friendly_settings_notice_without_token(self):
        sender_id = self._ready_gmail_sender()
        recipient_id = self.web.engine.add_test_recipient("Cooldown", "cooldown@example.test")
        calls: list[dict[str, object]] = []

        def capture_verification(**kwargs):
            calls.append(dict(kwargs))
            return {"provider_message_id": "verification-test", "status": "sent"}

        self.web.engine.email.send_verification_email = capture_verification
        first = self.post(
            f"/settings/test-recipients/{recipient_id}/send-verification",
            {"sender_account_id": sender_id},
        )
        self.assertEqual(first.status, 303)
        self.assertIn("Verification+email+sent+to+cooldown%40example.test", first.headers["Location"])
        self.assertTrue(first.headers["Location"].endswith("#test-recipients"))
        self.assertEqual(len(calls), 1)
        secret_url = str(calls[0]["verification_url"])
        secret_token = secret_url.split("token=", 1)[1]

        cooldown = self.post(
            f"/settings/test-recipients/{recipient_id}/send-verification",
            {"sender_account_id": sender_id},
        )
        self.assertEqual(cooldown.status, 303)
        self.assertTrue(cooldown.headers["Location"].endswith("#test-recipients"))
        self.assertIn("Verification+email+was+recently+sent", cooldown.headers["Location"])
        self.assertNotIn("VERIFICATION_RESEND_COOLDOWN", cooldown.headers["Location"])
        self.assertNotIn(secret_token, cooldown.headers["Location"])
        self.assertEqual(len(calls), 1)

        settings = self.web.handle("GET", cooldown.headers["Location"])
        self.assertEqual(settings.status, 200)
        self.assertIn("Verification email was recently sent.", settings.body)
        self.assertNotIn("VERIFICATION_RESEND_COOLDOWN", settings.body)
        self.assertNotIn(secret_token, settings.body)
        self.assertIn("Send/Resend verification", settings.body)

        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED' WHERE id=?", (recipient_id,))
        verified_settings = self.web.handle("GET", "/settings").body
        self.assertNotIn(f'/settings/test-recipients/{recipient_id}/send-verification', verified_settings)

    def test_replies_manual_sync_has_friendly_success_zero_and_failure_notices(self):
        self.web.engine.sync_test_replies = Mock(return_value={"matched": 1, "accounts_checked": 1, "warnings": 0})
        page = self.web.handle("GET", "/replies")
        self.assertIn("Sync Replies Now", page.body)
        self.web.engine.sync_test_replies.assert_not_called()
        success = self.post("/replies/sync")
        self.assertEqual(success.status, 303)
        self.assertIn("Reply+sync+complete.+1+new+matching+reply+found.", success.headers["Location"])
        self.web.engine.sync_test_replies = Mock(return_value={"matched": 0, "accounts_checked": 1, "warnings": 0})
        zero = self.post("/replies/sync")
        self.assertEqual(zero.status, 303)
        self.assertIn("No+new+matching+replies+found.", zero.headers["Location"])
        self.web.engine.sync_test_replies = Mock(return_value={"busy": True})
        busy = self.post("/replies/sync")
        self.assertEqual(busy.status, 303)
        self.assertIn("already+running", busy.headers["Location"])
        self.web.engine.sync_test_replies = Mock(side_effect=EmailConnectorError("imap timeout"))
        failed = self.post("/replies/sync")
        self.assertEqual(failed.status, 303)
        failed_page = self.web.handle("GET", failed.headers["Location"])
        self.assertIn("Reply sync could not connect to Gmail.", failed_page.body)
        self.assertIn("Your sending connection is unaffected.", failed_page.body)
        self.assertNotIn("Request blocked", failed_page.body)

    def test_replies_sync_failure_shows_per_account_uid_search_diagnostic_not_zero_result(self):
        stages = {
            "imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS", "mailbox_select": "PASS",
            "checkpoint": "PASS", "uid_search": "FAIL", "header_fetch": "NOT_TESTED", "thread_matching": "NOT_TESTED",
            "message_fetch": "NOT_TESTED", "message_parse": "NOT_TESTED", "persistence": "NOT_TESTED",
        }
        self.web.engine.sync_test_replies = Mock(return_value={
            "matched": 0, "accounts_checked": 1, "warnings": 1,
            "account_results": [{
                "account_id": "gmail-1", "account_display": "Megan <luv.beat.sporty@gmail.com>",
                "checked_successfully": False, "new_matching_replies": 0,
                "diagnostic_code": "UID_SEARCH_FAILED", "reason": "The Gmail mailbox search could not be completed.",
                "stage_results": stages, "last_processed_uid_before": "90", "last_processed_uid_after": "90",
            }],
        })
        response = self.post("/replies/sync")
        self.assertEqual(response.status, 303)
        page = self.web.handle("GET", response.headers["Location"]).body
        self.assertIn("Reply sync incomplete.", page)
        self.assertIn("No conclusion can be made about new replies", page)
        self.assertNotIn("Reply sync complete. No new matching replies found.", page)
        self.assertIn("Megan &lt;luv.beat.sporty@gmail.com&gt;", page)
        self.assertIn("UID_SEARCH_FAILED", page)
        self.assertIn("UID SEARCH: <b>FAIL</b>", page)
        self.assertNotIn("Request blocked", page)

    def test_fake_web_e2e_and_production_start_remains_blocked(self):
        # Fake remains a direct backend fixture only; it is intentionally not
        # creatable from the current Gmail-only product UI.
        account_id = self.web.engine.add_email_account("Fake sender", "fake", "sender@example.test")
        self.assertEqual(self.post("/settings/websites", {"name": "Demo Website", "default_url": "https://example.test", "country_urls": "US=https://example.test/us"}).status, 303)
        self.assertEqual(self.post("/templates", {"name": "Intro", "subject": "Hello {company_name}", "body": "Hi {contact_name}, visit {tracked_website_url}"}).status, 303)
        template = self.db.fetchone("SELECT t.id,tv.version FROM templates t JOIN template_versions tv ON tv.template_id=t.id")
        response = self.post("/campaigns", {
            "name": "Web E2E", "country": "United States", "regions": "California", "customer_type": "Golf Course",
            "icp_description": "Official websites", "research_mode": "upload_existing_research", "research_fields": "Company Name, Official Website, Contact, Email",
            "email_mode": "USER_TEMPLATE", "template_choice": f"{template['id']}:{template['version']}", "sender_account_id": account_id,
            "website_url": "https://example.test", "test_email": "mine@example.test", "tracking_enabled": "true",
            "research_csv": "Company,Website,Contact,Email,Business Type\nExample Golf Club,https://club.example.test,Ada,ada@club.example.test,Golf Course\n",
        })
        self.assertEqual(response.status, 303)
        campaign_id = response.headers["Location"].split("?")[0].rsplit("/", 1)[-1]
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/generate").status, 303)
        preview = self.web.handle("GET", f"/campaigns/{campaign_id}/preview")
        self.assertEqual(preview.status, 200)
        self.assertIn("mine@example.test", preview.body)
        # Even the hermetic DEMO fixture must submit its explicit Campaign
        # sender binding; the web handler never guesses a first account.
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/send-test", {"confirmation": "NO", "sender_account_id": account_id}).status, 400)
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/send-test", {"confirmation": "SEND TEST", "sender_account_id": account_id}).status, 303)
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/reply-fixture", {"sender_email": "mine@example.test", "subject": "Re: test", "body": "Interested in learning more"}).status, 303)
        self.assertEqual(self.web.handle("GET", "/replies").status, 200)
        self.assertEqual(self.web.handle("GET", f"/analytics?campaign={campaign_id}").status, 200)
        self.web.engine.approve(campaign_id)
        with self.assertRaisesRegex(RuntimeError, "hard-blocks customer/lead"):
            self.web.engine.start(campaign_id)

    def test_first_run_dashboard_wizard_uses_upload_first_resources(self):
        dashboard = self.web.handle("GET", "/")
        self.assertEqual(dashboard.status, 200)
        self.assertIn("Welcome to Outreach Agent", dashboard.body)
        self.assertIn("Create Your First Campaign", dashboard.body)
        self.assertNotIn("Automatic Research", dashboard.body)

        wizard = self.web.handle("GET", "/campaigns/new")
        self.assertEqual(wizard.status, 200)
        self.assertEqual(wizard.body.count('<section class="wizard-step"'), 5)
        for title in ("1. Target Customer", "2. Get Leads", "3. Outreach", "4. Execution", "5. Review"):
            self.assertIn(title, wizard.body)
        for label in ("Upload Research Results", "Add Manually", "How to Research Leads", "Download Research Excel Template", "Templates → Advanced"):
            self.assertIn(label, wizard.body)
        for hidden in ("Automatic Research", "Tavily", "+ Add Website", "+ Add Test Channel", "+ Create No-Go List", 'name="tracking_url"', 'name="website_url"'):
            self.assertNotIn(hidden, wizard.body)

        template = self.post("/campaigns/inline-template", {
            "name": "First-run Intro", "subject": "A useful idea for {company_name}",
            "body": "Hi {contact_name},\n\nWould you be open to a short conversation?",
        })
        self.assertEqual(template.status, 200)
        template_payload = json.loads(template.body)
        sender_id = self.web.engine.add_email_account("Demo Sender", "fake", "demo@example.test")
        created = self.post("/campaigns", {
            "name": "First Campaign", "country": "United States", "regions": "California",
            "customer_type": "Golf Course", "icp_description": "Official sites",
            "research_mode": "upload_existing_research", "email_mode": "USER_TEMPLATE",
            "template_choice": template_payload["id"], "sender_account_id": sender_id,
        })
        self.assertEqual(created.status, 303)
        campaign_id = created.headers["Location"].rsplit("/", 1)[-1].split("?", 1)[0]
        config = self.web.engine.campaign(campaign_id)["config"]
        self.assertEqual(config["template_id"], template_payload["id"].split(":", 1)[0])
        self.assertIsNone(config["destination_website_id"])
        settings = self.web.handle("GET", "/settings").body
        self.assertNotIn("No-Go Lists", settings)
        self.assertNotIn("Tracking Service", settings)

    def test_step_one_geography_registry_and_structured_tag_persistence(self):
        wizard = self.web.handle("GET", "/campaigns/new")
        self.assertEqual(wizard.status, 200)
        for text in (
            'id="country_search"', 'name="country_code"', 'Search or select a country',
            'name="geography_entities_json"', 'name="regions_json"', 'name="cities_json"',
            'Search Provinces / States / Regions', 'Selected research areas',
            '+ Add Custom Area', 'UNVERIFIED_LOCATION', 'CUSTOM_AREA',
            'Greater London', 'City / Local Area', '中国台湾 / Taiwan, China',
            'name="include_conditions_json"', 'name="exclude_conditions_json"',
            'Specific locations only', 'Continue → Leads', 'Customer Type',
            'Examples: Golf Course · Sports Stadium · Hotel · Distributor',
            'Describe the type of customer you want to find.',
        ):
            self.assertIn(text, wizard.body)
        self.assertNotIn('value="TW"', wizard.body)
        self.assertNotIn('No built-in regional dataset yet.', wizard.body)
        self.assertNotIn("Target Quantity", wizard.body)

        created = self.post("/campaigns", {
            "name": "US Multi-region", "country_code": "US", "country": "",
            "geography_scope": "selected_regions", "regions_json": json.dumps(["California", "Nevada"]),
            "cities_json": json.dumps(["Los Angeles", "Las Vegas"]),
            "customer_type": "Adventure & Recreation Venue",
            "icp_description": "Commercial full-size facilities with official websites.",
            "include_conditions_json": json.dumps(["Private Club", "Golf Resort"]),
            "exclude_conditions_json": json.dumps(["Mini Golf", "Driving Range-only"]),
            "additional_target_notes": "Prioritize recent renovations and major events.",
            "research_mode": "manual_add",
        })
        self.assertEqual(created.status, 303)
        campaign_id = created.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        config = self.web.engine.campaign(campaign_id)["config"]
        self.assertEqual(config["country_code"], "US")
        self.assertEqual(config["country"], "United States")
        self.assertEqual(config["geography_scope"], "selected_regions")
        self.assertEqual(config["admin_level_1"], ["California", "Nevada"])
        self.assertEqual(config["cities"], ["Los Angeles", "Las Vegas"])
        self.assertEqual(config["customer_type"], "Adventure & Recreation Venue")
        self.assertEqual(config["include_conditions"], ["Private Club", "Golf Resort"])
        self.assertEqual(config["exclude_conditions"], ["Mini Golf", "Driving Range-only"])
        self.assertEqual(config["additional_target_notes"], "Prioritize recent renovations and major events.")
        self.assertFalse(self.web.engine.campaign(campaign_id)["live_send"])

        whole_country = self.post("/campaigns", {
            "name": "Spain Entire Country", "country_code": "ES", "country": "",
            "geography_scope": "entire_country", "regions_json": json.dumps(["Madrid"]),
            "customer_type": "Hotel", "research_mode": "manual_add",
        })
        self.assertEqual(whole_country.status, 303)
        whole_id = whole_country.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        whole_config = self.web.engine.campaign(whole_id)["config"]
        self.assertEqual(whole_config["country"], "Spain")
        self.assertEqual(whole_config["country_code"], "ES")
        self.assertEqual(whole_config["admin_level_1"], [])

        legacy = self.post("/campaigns", {
            "name": "Legacy Geography", "country": "United States", "regions": "California, Nevada",
            "cities": "San Diego, Las Vegas", "customer_type": "Golf Course",
            "include_conditions": "Private Club, Golf Resort", "exclude_conditions": "Mini Golf, Driving Range-only",
            "research_mode": "manual_add",
        })
        self.assertEqual(legacy.status, 303)
        legacy_id = legacy.headers["Location"].split("?", 1)[0].rsplit("/", 1)[-1]
        legacy_config = self.web.engine.campaign(legacy_id)["config"]
        self.assertEqual(legacy_config["country_code"], "US")
        self.assertEqual(legacy_config["admin_level_1"], ["California", "Nevada"])
        self.assertEqual(legacy_config["cities"], ["San Diego", "Las Vegas"])
        self.assertEqual(legacy_config["include_conditions"], ["Private Club", "Golf Resort"])
        self.assertEqual(legacy_config["exclude_conditions"], ["Mini Golf", "Driving Range-only"])

    def test_new_drafts_use_direct_destination_urls(self):
        sender_id = self.web.engine.add_email_account("Fake Sender", "fake", "sender@example.test")
        website_id = self.web.engine.add_website("Our Destination", "https://our.example/default")
        template_id, version = self.web.engine.add_template("Direct Intro", "Hello {company_name}", "Visit {tracked_website_url}")
        created = self.post("/campaigns", {
            "name": "Direct Link", "country": "United States", "customer_type": "Golf Course",
            "icp_description": "Official websites", "research_mode": "upload_existing_research", "sender_account_id": sender_id,
            "destination_website_id": website_id, "template_choice": f"{template_id}:{version}",
            "research_csv": "Company,Official Website,Country,State,City,Contact Name,Email,Business Type\nUS Club,https://customer-us.example,United States,California,San Diego,Ada,ada@us.example,Golf Course\n",
        })
        self.assertEqual(created.status, 303)
        campaign_id = created.headers["Location"].rsplit("/", 1)[-1].split("?", 1)[0]
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/generate").status, 303)
        draft = self.web.engine.preview(campaign_id)[0]
        self.assertIn("https://our.example/default", draft["body"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM tracking_links WHERE campaign_id=?", (campaign_id,))["n"], 0)
        queue = self.web.engine.build_production_queue(campaign_id)
        self.assertEqual(queue[0]["tracking_reference"], "")
        self.assertEqual(queue[0]["tracking_url_snapshot"], "")

    def test_missing_destination_website_allows_research_but_blocks_link_test_send(self):
        sender_id = self.web.engine.add_email_account("Fake Sender", "fake", "sender@example.test")
        template_id, version = self.web.engine.add_template("Needs Link", "Hello", "Visit {tracked_website_url}")
        created = self.post("/campaigns", {
            "name": "Website Later", "country": "United States", "customer_type": "Golf Course",
            "icp_description": "Official websites", "research_mode": "upload_existing_research",
            "sender_account_id": sender_id, "test_email": "mine@example.test",
            "template_choice": f"{template_id}:{version}", "tracking_enabled": "true",
            "research_csv": "Company,Official Website,Contact,Email,Business Type\nClub,https://customer.example,Ada,ada@customer.example,Golf Course\n",
        })
        self.assertEqual(created.status, 303)
        campaign_id = created.headers["Location"].rsplit("/", 1)[-1].split("?", 1)[0]
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/generate").status, 303)
        draft = self.web.engine.preview(campaign_id)[0]
        self.assertEqual(draft["status"], "DRAFT_INCOMPLETE")
        self.assertIn("tracked_website_url", __import__("json").loads(draft["missing_variables_json"]))
        with self.assertRaisesRegex(ValueError, "WEBSITE_REQUIRED"):
            self.web.engine.send_test(campaign_id)

    def test_settings_stays_operational_without_provider_configuration(self):
        self.assertEqual(self.post("/templates", {"name": "Copy source", "subject": "Hi", "body": "Body"}).status, 303)
        template_id = self.db.fetchone("SELECT id FROM templates LIMIT 1")["id"]
        self.assertEqual(self.post(f"/templates/{template_id}/duplicate").status, 303)
        settings = self.web.handle("GET", "/settings").body
        for hidden in ("AI Provider", "OpenAI API Key", "Tavily", "Tracking Service", "No-Go Lists", "Test Notifications"):
            self.assertNotIn(hidden, settings)
        templates = self.web.handle("GET", "/templates").body
        self.assertIn("Advanced / Assets and Destination Websites", templates)



if __name__ == "__main__":
    unittest.main()
