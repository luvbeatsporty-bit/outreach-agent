from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.email_connector import AccountEmailRouter, EmailProviderRegistry
from app.web import LocalWebApp


class Phase3WebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase3.sqlite3")
        self.credentials = MemoryCredentialStore()
        self.web = LocalWebApp(self.db, credential_store=self.credentials)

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

    def test_navigation_registry_and_no_forced_enterprise_guess(self):
        for path in ("/", "/campaigns", "/campaigns/new", "/leads", "/replies", "/analytics", "/templates", "/settings", "/human-review"):
            response = self.web.handle("GET", path)
            self.assertEqual(response.status, 200, path)
            self.assertIn("TEST-ONLY MODE", response.body)
        registry = EmailProviderRegistry()
        self.assertEqual(registry.suggest("person@gmail.com")["suggested_provider"], "gmail")
        self.assertIsNone(registry.suggest("sales@company.example")["suggested_provider"])
        settings = self.web.handle("GET", "/settings").body
        self.assertIn("OWNER_SETUP_REQUIRED", settings)
        self.assertIn("Developer / Demo Email", settings)
        self.assertIn("Google connection is not ready yet.", settings)
        self.assertIn("Test Recipients", settings)

    def test_email_settings_show_simplified_default_and_dynamic_provider_rules(self):
        settings = self.web.handle("GET", "/settings").body
        # Gmail is the ordinary-user default; sensitive and server fields stay
        # hidden until the user selects a compatible connection method.
        self.assertIn('id="settings_email_app_password" data-email-app-password hidden', settings)
        self.assertIn('id="settings_email_advanced" data-email-advanced hidden', settings)
        self.assertIn('id="settings_email_mail_password" data-email-field="mail_password" name="mail_password" type="password"', settings)
        self.assertIn('Developer / Demo Email', settings)
        self.assertIn('Save Developer / Demo Account', settings)
        self.assertIn("OWNER_SETUP_REQUIRED", settings)
        self.assertIn("Google connection is not ready yet.", settings)
        self.assertIn("Microsoft connection is not ready yet.", settings)
        self.assertIn("The product owner needs to configure the Google OAuth application.", settings)
        self.assertIn("The product owner needs to configure the Microsoft OAuth application.", settings)
        self.assertIn("const oauth = value === 'gmail' || value === 'microsoft';", settings)
        self.assertIn("advanced.open = generic;", settings)
        self.assertIn("generic && ['smtp_host','smtp_port','imap_host','imap_port']", settings)

    def test_provider_presets_and_generic_advanced_config_save_without_secrets(self):
        for provider, smtp_host, smtp_port, imap_host, imap_port, smtp_security in (
            ("feishu", "smtp.feishu.cn", 465, "imap.feishu.cn", 993, "ssl"),
            ("icloud", "smtp.mail.me.com", 587, "imap.mail.me.com", 993, "starttls"),
            ("yahoo", "smtp.mail.yahoo.com", 465, "imap.mail.yahoo.com", 993, "ssl"),
        ):
            response = self.post("/settings/email-accounts", {
                "name": provider.title(), "email_address": f"{provider}@example.test", "provider": provider,
                "auth_mode": "secure_store", "mail_password": "not-stored",
            })
            self.assertEqual(response.status, 303)
            account = self.db.fetchone("SELECT connection_config_json FROM email_accounts WHERE provider=?", (provider,))
            config = json.loads(account["connection_config_json"])
            self.assertEqual(config["smtp_host"], smtp_host)
            self.assertEqual(config["smtp_port"], smtp_port)
            self.assertEqual(config["imap_host"], imap_host)
            self.assertEqual(config["imap_port"], imap_port)
            self.assertEqual(config["smtp_security"], smtp_security)
            self.assertEqual(config["imap_folder"], "INBOX")

        password = "other-not-in-sqlite"
        response = self.post("/settings/email-accounts", {
            "name": "Other Mail", "email_address": "other@example.test", "provider": "generic_smtp_imap",
            "auth_mode": "secure_store", "mail_password": password,
            "smtp_username": "smtp-user", "smtp_host": "smtp.example.test", "smtp_port": "587", "smtp_security": "starttls",
            "imap_username": "imap-user", "imap_host": "imap.example.test", "imap_port": "993", "imap_security": "ssl", "imap_folder": "Replies",
        })
        self.assertEqual(response.status, 303)
        account = self.db.fetchone("SELECT connection_config_json FROM email_accounts WHERE email_address='other@example.test'")
        config = json.loads(account["connection_config_json"])
        self.assertEqual(config["smtp_username"], "smtp-user")
        self.assertEqual(config["imap_username"], "imap-user")
        self.assertEqual(config["smtp_security"], "starttls")
        self.assertEqual(config["imap_folder"], "Replies")
        self.assertNotIn(password, Path(self.db.path).read_bytes().decode("latin1"))

    def test_fake_account_card_and_campaign_inline_sender_share_safe_connector(self):
        response = self.post("/settings/email-accounts", {
            "name": "Demo Sales", "email_address": "demo@example.test", "provider": "fake", "auth_mode": "none",
        })
        self.assertEqual(response.status, 303)
        self.assertIn("Email+account+saved", response.headers["Location"])
        settings = self.web.handle("GET", "/settings").body
        self.assertIn("Demo Sales", settings)
        self.assertIn("demo@example.test", settings)
        self.assertIn("Send:</b> Not Tested", settings)
        self.assertIn("Receive:</b> Not Tested", settings)
        self.assertIn("Reply Monitoring:</b> Available after Receive is connected", settings)
        self.assertIn("Test Connection", settings)
        self.assertIn("Disable", settings)
        self.assertIn("Delete", settings)
        account_id = self.db.fetchone("SELECT id FROM email_accounts WHERE email_address='demo@example.test'")["id"]
        self.assertEqual(self.post(f"/settings/email-accounts/{account_id}/test", {"kind": "both"}).status, 303)
        tested_settings = self.web.handle("GET", "/settings").body
        self.assertIn("Send:</b> ✓ Connected", tested_settings)
        self.assertIn("Receive:</b> ✓ Connected", tested_settings)
        self.assertIn("Reply Monitoring:</b> ✓ Available", tested_settings)

        campaign = self.web.handle("GET", "/campaigns/new").body
        self.assertIn('id="inline_email_connector" data-email-connector', campaign)
        self.assertIn('id="inline_email_app_password" data-email-app-password hidden', campaign)
        self.assertIn("Save Developer / Demo Account", campaign)
        self.assertIn("Verified Test Recipient", campaign)
        self.assertIn("inline_email_smtp_host", campaign)
        self.assertIn("const oauth = value === 'gmail' || value === 'microsoft';", campaign)

    def test_credentials_never_enter_sqlite_and_generic_config_is_secure(self):
        password = "not-in-sqlite-password"
        response = self.post("/settings/email-accounts", {
            "name": "Custom test", "email_address": "me@company.example", "provider": "generic_smtp_imap",
            "auth_mode": "secure_store", "mail_password": password, "smtp_host": "smtp.example.test", "smtp_port": "465",
            "smtp_security": "ssl", "imap_host": "imap.example.test", "imap_port": "993", "imap_folder": "INBOX",
        })
        self.assertEqual(response.status, 303)
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address='me@company.example'")
        self.assertTrue(account["credential_reference"].startswith("memory:"))
        self.assertNotIn(password, Path(self.db.path).read_bytes().decode("latin1"))
        self.assertNotIn(password, response.body)
        router = AccountEmailRouter(self.db, self.credentials)
        with self.assertRaisesRegex(Exception, "Test-only sending"):
            router.send_email(sender="me@company.example", recipient="lead@example.test", subject="Hi", body="x", live=False, metadata={"sender_account_id": account["id"], "approved_test_recipient": "mine@example.test"})

    def test_fake_web_e2e_and_production_start_remains_blocked(self):
        self.assertEqual(self.post("/settings/email-accounts", {
            "name": "Fake sender", "email_address": "sender@example.test", "provider": "fake", "auth_mode": "none",
        }).status, 303)
        account_id = self.db.fetchone("SELECT id FROM email_accounts WHERE provider='fake'")["id"]
        self.assertEqual(self.post("/settings/websites", {"name": "Demo Website", "default_url": "https://example.test", "country_urls": "US=https://example.test/us"}).status, 303)
        self.assertEqual(self.post("/templates", {"name": "Intro", "subject": "Hello {company_name}", "body": "Hi {contact_name}, visit {tracked_website_url}"}).status, 303)
        template = self.db.fetchone("SELECT t.id,tv.version FROM templates t JOIN template_versions tv ON tv.template_id=t.id")
        response = self.post("/campaigns", {
            "name": "Web E2E", "country": "United States", "regions": "California", "customer_type": "Golf Course",
            "icp_description": "Official websites", "research_mode": "upload_existing_research", "research_fields": "Company Name, Official Website, Contact, Email",
            "email_mode": "USER_TEMPLATE", "template_choice": f"{template['id']}:{template['version']}", "sender_account_id": account_id,
            "website_url": "https://example.test", "test_email": "mine@example.test", "tracking_enabled": "true",
            "research_csv": "Company,Website,Contact,Email\nExample Golf Club,https://club.example.test,Ada,ada@club.example.test\n",
        })
        self.assertEqual(response.status, 303)
        campaign_id = response.headers["Location"].split("?")[0].rsplit("/", 1)[-1]
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/generate").status, 303)
        preview = self.web.handle("GET", f"/campaigns/{campaign_id}/preview")
        self.assertEqual(preview.status, 200)
        self.assertIn("mine@example.test", preview.body)
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/send-test", {"confirmation": "NO"}).status, 400)
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/send-test", {"confirmation": "SEND TEST"}).status, 303)
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/reply-fixture", {"sender_email": "mine@example.test", "subject": "Re: test", "body": "Interested in learning more"}).status, 303)
        self.assertEqual(self.web.handle("GET", "/replies").status, 200)
        self.assertEqual(self.web.handle("GET", f"/analytics?campaign={campaign_id}").status, 200)
        self.web.engine.approve(campaign_id)
        with self.assertRaisesRegex(RuntimeError, "hard-blocks customer/lead"):
            self.web.engine.start(campaign_id)

    def test_first_run_dashboard_wizard_and_inline_campaign_resources(self):
        dashboard = self.web.handle("GET", "/")
        self.assertEqual(dashboard.status, 200)
        self.assertIn("Welcome to Outreach Agent", dashboard.body)
        self.assertIn("Create your first outreach campaign.", dashboard.body)
        self.assertIn("+ Create Your First Campaign", dashboard.body)
        self.assertIn("You can connect email accounts", dashboard.body)
        self.assertNotIn("Manage Resources", dashboard.body)
        self.assertNotIn("Go to Settings", dashboard.body)

        wizard = self.web.handle("GET", "/campaigns/new")
        self.assertEqual(wizard.status, 200)
        self.assertEqual(wizard.body.count('<section class="wizard-step"'), 5)
        for title in ("1. Target Customer", "2. Research", "3. Outreach", "4. Execution", "5. Review"):
            self.assertIn(title, wizard.body)
        self.assertIn("Safe Demo Mode", wizard.body)
        self.assertIn("No sender connected yet", wizard.body)
        self.assertIn("AI Discovery + Research is unavailable until an AI Provider is connected", wizard.body)
        self.assertIn("+ Connect Email", wizard.body)
        self.assertIn("+ Add Website", wizard.body)
        self.assertIn("+ Create Template", wizard.body)
        self.assertIn("+ Add Test Channel", wizard.body)
        self.assertIn("+ Create No-Go List", wizard.body)
        self.assertIn("section.hidden =", wizard.body)
        self.assertNotIn("Go to Settings", wizard.body)
        self.assertNotIn("Settings first", wizard.body)
        self.assertNotIn('name="tracking_url"', wizard.body)
        self.assertNotIn('name="website_url"', wizard.body)
        self.assertNotIn("Target Quantity", wizard.body)

        template = self.post("/campaigns/inline-template", {
            "name": "First-run Intro", "subject": "A useful idea for {company_name}",
            "body": "Hi {contact_name},\n\nWould you be open to a short conversation?",
        })
        self.assertEqual(template.status, 200)
        template_payload = json.loads(template.body)
        self.assertTrue(template_payload["id"].startswith("tpl-"))
        self.assertIn("(v1)", template_payload["label"])

        sender = self.post("/campaigns/inline-email", {
            "name": "Demo Sender", "email_address": "demo@example.test",
            "provider": "fake", "auth_mode": "none",
        })
        self.assertEqual(sender.status, 200)
        sender_payload = json.loads(sender.body)
        self.assertTrue(sender_payload["id"].startswith("email-"))

        website = self.post("/campaigns/inline-website", {
            "name": "Demo Site", "default_url": "https://example.test",
            "country_urls": "",
        })
        self.assertEqual(website.status, 200)
        website_payload = json.loads(website.body)
        self.assertTrue(website_payload["id"].startswith("site-"))

        notification = self.post("/campaigns/inline-notification", {"name": "Demo Test Channel"})
        self.assertEqual(notification.status, 200)
        notification_payload = json.loads(notification.body)
        self.assertTrue(notification_payload["id"].startswith("notify-"))

        no_go = self.post("/campaigns/inline-no-go-list", {
            "name": "First Campaign Exclusions", "scope": "campaign",
        })
        self.assertEqual(no_go.status, 200)
        no_go_payload = json.loads(no_go.body)
        self.assertTrue(no_go_payload["id"].startswith("nogolist-"))

        created = self.post("/campaigns", {
            "name": "First Campaign", "country": "United States", "regions": "California",
            "customer_type": "Golf Course", "icp_description": "Official sites",
            "research_mode": "manual_add", "email_mode": "USER_TEMPLATE",
            "template_choice": template_payload["id"], "sender_account_id": sender_payload["id"],
            "destination_website_id": website_payload["id"],
            "test_notification_channel_id": notification_payload["id"],
            "no_go_list_id": no_go_payload["id"], "tracking_enabled": "true",
        })
        self.assertEqual(created.status, 303)
        campaign_id = created.headers["Location"].rsplit("/", 1)[-1].split("?", 1)[0]
        config = self.web.engine.campaign(campaign_id)["config"]
        self.assertFalse(self.web.engine.campaign(campaign_id)["live_send"])
        self.assertEqual(config["template_id"], template_payload["id"].split(":", 1)[0])
        self.assertEqual(config["template_version"], 1)
        self.assertEqual(config["sender_account_id"], sender_payload["id"])
        self.assertEqual(config["destination_website_id"], website_payload["id"])
        self.assertEqual(config["test_notification_channel_id"], notification_payload["id"])
        self.assertEqual(config["no_go_list_ids"], [no_go_payload["id"]])

        settings = self.web.handle("GET", "/settings")
        self.assertEqual(settings.status, 200)
        for label in ("Demo Sender", "Demo Site", "Demo Test Channel", "First Campaign Exclusions"):
            self.assertIn(label, settings.body)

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
            'Specific locations only', 'Continue → Research', 'Customer Type',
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

    def test_lead_destination_and_tracking_urls_are_separate(self):
        sender_id = self.web.engine.add_email_account("Fake Sender", "fake", "sender@example.test")
        website_id = self.web.engine.add_website(
            "Our Destination", "https://our.example/default",
            {"US": "https://our.example/us", "DE": "https://our.example/de"},
        )
        template_id, version = self.web.engine.add_template(
            "Tracked Intro", "Hello {company_name}", "Visit {tracked_website_url}",
        )
        created = self.post("/campaigns", {
            "name": "URL Separation", "country": "United States",
            "customer_type": "Golf Course", "icp_description": "Official websites",
            "research_mode": "upload_existing_research", "sender_account_id": sender_id,
            "destination_website_id": website_id, "template_choice": f"{template_id}:{version}",
            "tracking_enabled": "true", "research_csv": (
                "Company,Official Website,Country,State,City,Contact Name,Email\n"
                "US Club,https://customer-us.example,United States,California,San Diego,Ada,ada@us.example\n"
                "French Club,https://customer-fr.example,France,,Paris,Bea,bea@fr.example\n"
            ),
        })
        self.assertEqual(created.status, 303)
        campaign_id = created.headers["Location"].rsplit("/", 1)[-1].split("?", 1)[0]
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/generate").status, 303)
        drafts = self.web.engine.preview(campaign_id)
        # France is intentionally not drafted: campaign country is a hard
        # boundary, so the old cross-country fallback scenario is invalid.
        self.assertEqual(len(drafts), 1)
        self.assertTrue(all("customer-" not in item["tracking_url"] for item in drafts))
        links = self.db.fetchall("SELECT * FROM tracking_links WHERE campaign_id=? ORDER BY country", (campaign_id,))
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["country"], "United States")
        self.assertIn("utm_source=outreach_agent", links[0]["destination_url"])
        self.assertTrue(links[0]["destination_url"].startswith("https://our.example/default?"))
        self.assertEqual(self.web.engine.tracking.click(links[0]["id"]), links[0]["destination_url"])
        preview = self.web.handle("GET", f"/campaigns/{campaign_id}/preview")
        self.assertIn("Customer Official Website", preview.body)
        self.assertIn("Your Website (destination)", preview.body)
        self.assertIn("Tracking:</b> Automatic", preview.body)
        self.assertIn("https://customer-us.example", preview.body)
        self.assertNotIn("Your Website (destination):</b> https://customer-us.example", preview.body)

    def test_missing_destination_website_allows_research_but_blocks_link_test_send(self):
        sender_id = self.web.engine.add_email_account("Fake Sender", "fake", "sender@example.test")
        template_id, version = self.web.engine.add_template("Needs Link", "Hello", "Visit {tracked_website_url}")
        created = self.post("/campaigns", {
            "name": "Website Later", "country": "United States", "customer_type": "Golf Course",
            "icp_description": "Official websites", "research_mode": "upload_existing_research",
            "sender_account_id": sender_id, "test_email": "mine@example.test",
            "template_choice": f"{template_id}:{version}", "tracking_enabled": "true",
            "research_csv": "Company,Official Website,Contact,Email\nClub,https://customer.example,Ada,ada@customer.example\n",
        })
        self.assertEqual(created.status, 303)
        campaign_id = created.headers["Location"].rsplit("/", 1)[-1].split("?", 1)[0]
        self.assertEqual(self.post(f"/campaigns/{campaign_id}/generate").status, 303)
        draft = self.web.engine.preview(campaign_id)[0]
        self.assertEqual(draft["status"], "DRAFT_INCOMPLETE")
        self.assertIn("tracked_website_url", __import__("json").loads(draft["missing_variables_json"]))
        with self.assertRaisesRegex(ValueError, "WEBSITE_REQUIRED"):
            self.web.engine.send_test(campaign_id)

    def test_settings_crud_and_no_api_mode(self):
        self.assertEqual(self.post("/settings/ai", {"mode": "none"}).status, 303)
        self.assertEqual(self.post("/settings/no-go-lists", {"name": "Do not contact", "scope": "global"}).status, 303)
        list_id = self.db.fetchone("SELECT id FROM no_go_lists")["id"]
        self.assertEqual(self.post(f"/settings/no-go-lists/{list_id}/entries", {"entry_type": "DOMAIN", "values": "example.test\nblocked.test", "reason": "fixture"}).status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM no_go_entries")["n"], 2)
        self.assertEqual(self.post("/templates", {"name": "Copy source", "subject": "Hi", "body": "Body"}).status, 303)
        template_id = self.db.fetchone("SELECT id FROM templates LIMIT 1")["id"]
        self.assertEqual(self.post(f"/templates/{template_id}/duplicate").status, 303)
        self.assertEqual(self.post(f"/templates/{template_id}/deactivate").status, 303)
        self.assertIn("manual/import workflow", self.web.handle("GET", "/settings").body)


if __name__ == "__main__":
    unittest.main()
