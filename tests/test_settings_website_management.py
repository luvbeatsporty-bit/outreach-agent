from __future__ import annotations

import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.models import CampaignConfig
from app.web import LocalWebApp


class SettingsWebsiteManagementTest(unittest.TestCase):
    """Hermetic checks for Templates → Advanced Destination Website management."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "settings-websites.sqlite3")
        self.web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())
        self.engine = self.web.engine
        self.web.engine.email.validate_connection = Mock(return_value={
            "send": {"ok": True}, "receive": {"ok": True},
            "threading": "SUPPORTED", "test_only": True,
        })

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def post(self, path: str, form: dict[str, str] | None = None):
        return self.web.handle("POST", path, form or {})

    def add_website(self, name: str = "Temporary Test Website", url: str = "https://example.org") -> str:
        response = self.post("/settings/websites", {"name": name, "website_url": url})
        self.assertEqual(response.status, 303)
        self.assertEqual(response.headers["Location"], "/templates?notice=Destination+website+saved.#advanced-destination-websites")
        row = self.db.fetchone("SELECT id FROM websites WHERE name=?", (name,))
        self.assertIsNotNone(row)
        return str(row["id"])

    def referenced_website(self) -> str:
        website_id = self.add_website("Referenced Website", "https://referenced.example")
        sender_id = self.engine.add_email_account("Demo Sender", "fake", "sender@example.test")
        campaign_id = self.engine.create_campaign(CampaignConfig(
            name="Referenced Website Campaign",
            customer_type="Golf Course",
            icp_description="Fixture only",
            country="United Kingdom",
            country_code="GB",
            research_mode="upload_existing_research",
            destination_website_id=website_id,
            sender_account_id=sender_id,
            test_email="qa@example.test",
        ))
        self.engine.tracking.create_link(
            campaign_id,
            "https://referenced.example",
            website_resource_id=website_id,
            test_or_production="TEST",
        )
        return website_id

    def test_unused_website_delete_moves_to_recently_deleted_and_can_restore(self):
        website_id = self.add_website()
        confirmation = self.web.handle("GET", f"/settings/websites/{website_id}/delete").body
        self.assertIn('Move &ldquo;Temporary Test Website&rdquo; to Recently Deleted?', confirmation)
        self.assertIn("historical links remain readable", confirmation)
        self.assertIn(f'/settings/websites/{website_id}/delete', confirmation)
        self.assertIn('href="/templates#advanced-destination-websites"', confirmation)

        deleted = self.post(f"/settings/websites/{website_id}/delete")
        self.assertEqual(deleted.status, 303)
        self.assertEqual(deleted.headers["Location"], "/templates?notice=Destination+website+moved+to+Recently+Deleted%3B+historical+history+remains+readable.#advanced-destination-websites")
        row = self.db.fetchone("SELECT deleted_at,active FROM websites WHERE id=?", (website_id,))
        self.assertIsNotNone(row)
        self.assertIsNotNone(row["deleted_at"])
        self.assertEqual(row["active"], 0)
        refreshed = self.web.handle("GET", "/templates").body
        self.assertIn("Recently Deleted Destination Websites", refreshed)
        self.assertIn(">Restore</button>", refreshed)

        restored = self.post(f"/settings/websites/{website_id}/restore")
        self.assertEqual(restored.status, 303)
        self.assertIsNone(self.db.fetchone("SELECT deleted_at FROM websites WHERE id=?", (website_id,))["deleted_at"])
        self.assertIn("Temporary Test Website", self.web.handle("GET", "/templates").body)

    def test_website_delete_link_and_settings_form_script_keep_websites_context(self):
        website_id = self.add_website()
        html = self.web.handle("GET", "/templates").body
        self.assertIn(f'href="/settings/websites/{website_id}/delete#advanced-destination-websites"', html)
        self.assertIn('id="advanced-destination-websites"', html)
        self.assertIn("sessionStorage.setItem(storageKey", html)
        self.assertIn("window.scrollY", html)
        self.assertIn("window.scrollTo(0, saved.y)", html)
        self.assertIn("document.getElementById(saved.section)?.scrollIntoView", html)
        # The handler runs only on submit, never while typing/selecting.
        self.assertNotIn("addEventListener('input', () => form.submit", html)
        self.assertNotIn("addEventListener('change', () => form.submit", html)

    def test_active_inactive_actions_are_consistent_and_keep_section(self):
        website_id = self.add_website()
        active = self.web.handle("GET", "/templates").body
        self.assertIn(f'/settings/websites/{website_id}/deactivate', active)
        self.assertNotIn(f'/settings/websites/{website_id}/activate"><button class="secondary">Activate', active)

        deactivated = self.post(f"/settings/websites/{website_id}/deactivate")
        self.assertEqual(deactivated.status, 303)
        self.assertEqual(deactivated.headers["Location"], "/templates?notice=Destination+website+deactivated.#advanced-destination-websites")
        inactive = self.web.handle("GET", "/templates").body
        self.assertIn("Inactive", inactive)
        self.assertIn(f'/settings/websites/{website_id}/activate"><button class="secondary">Activate</button>', inactive)
        self.assertNotIn(f'/settings/websites/{website_id}/deactivate"><button class="secondary">Deactivate</button>', inactive)

        activated = self.post(f"/settings/websites/{website_id}/activate")
        self.assertEqual(activated.status, 303)
        self.assertEqual(activated.headers["Location"], "/templates?notice=Destination+website+activated.#advanced-destination-websites")
        active_again = self.web.handle("GET", "/templates").body
        self.assertIn(f'/settings/websites/{website_id}/deactivate"><button class="secondary">Deactivate</button>', active_again)

    def test_edit_and_validation_error_preserve_website_context_and_values(self):
        website_id = self.add_website("Original Name", "https://original.example")
        updated = self.post(f"/settings/websites/{website_id}/edit", {
            "name": "Temporary Website 2",
            "website_url": "https://updated.example/path",
        })
        self.assertEqual(updated.status, 303)
        self.assertEqual(updated.headers["Location"], "/templates?notice=Destination+website+updated.#advanced-destination-websites")
        row = self.db.fetchone("SELECT name,default_url FROM websites WHERE id=?", (website_id,))
        self.assertEqual(row["name"], "Temporary Website 2")
        self.assertEqual(row["default_url"], "https://updated.example/path")

        invalid = self.post(f"/settings/websites/{website_id}/edit", {
            "name": "Still Typed Name",
            "website_url": "javascript:alert(1)",
        })
        self.assertEqual(invalid.status, 400)
        self.assertIn('id="advanced-destination-websites"', invalid.body)
        self.assertIn("Website URL must be a valid http:// or https:// URL.", invalid.body)
        self.assertNotIn("Traceback", invalid.body)

    def test_referenced_website_soft_delete_preserves_history_and_can_restore(self):
        website_id = self.referenced_website()
        usage = self.engine.website_usage(website_id)
        self.assertEqual(usage["campaign_count"], 1)
        self.assertEqual(usage["tracking_count"], 1)
        self.assertEqual(usage["click_event_count"], 0)

        confirmation = self.web.handle("GET", f"/settings/websites/{website_id}/delete").body
        self.assertIn("Recently Deleted", confirmation)
        self.assertIn("Existing Templates, Draft snapshots, sent messages, and historical links remain readable.", confirmation)

        deleted = self.post(f"/settings/websites/{website_id}/delete")
        self.assertEqual(deleted.status, 303)
        site = self.db.fetchone("SELECT deleted_at,active FROM websites WHERE id=?", (website_id,))
        self.assertIsNotNone(site["deleted_at"])
        self.assertEqual(site["active"], 0)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM tracking_links WHERE website_resource_id=?", (website_id,))["n"], 1)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM tracking_click_events WHERE website_resource_id=?", (website_id,))["n"], 0)

        restored = self.post(f"/settings/websites/{website_id}/restore")
        self.assertEqual(restored.status, 303)
        self.assertIsNone(self.db.fetchone("SELECT deleted_at FROM websites WHERE id=?", (website_id,))["deleted_at"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM tracking_links WHERE website_resource_id=?", (website_id,))["n"], 1)

    def test_every_settings_resource_action_retains_its_section(self):
        self.assertEqual(
            self.post("/settings/ai", {"mode": "none"}).headers["Location"],
            "/settings?notice=AI+provider+preference+saved#ai-providers",
        )

        notification_created = self.post("/settings/notifications", {"name": "Fixture", "provider": "fake"})
        self.assertEqual(notification_created.headers["Location"], "/settings?notice=Test+notification+channel+saved#notification-channels")
        notification_id = self.db.fetchone("SELECT id FROM notification_channels WHERE name='Fixture'")["id"]
        self.assertEqual(
            self.post(f"/settings/notifications/{notification_id}/deactivate").headers["Location"],
            "/settings?notice=Notification+channel+deactivated#notification-channels",
        )

        no_go_created = self.post("/settings/no-go-lists", {"name": "Fixture No-Go", "scope": "global"})
        self.assertEqual(no_go_created.headers["Location"], "/settings?notice=No-Go+list+created#no-go-lists")
        no_go_id = self.db.fetchone("SELECT id FROM no_go_lists WHERE name='Fixture No-Go'")["id"]
        self.assertEqual(
            self.post(f"/settings/no-go-lists/{no_go_id}/entries", {"entry_type": "DOMAIN", "values": "blocked.example"}).headers["Location"],
            "/settings?notice=No-Go+entries+saved#no-go-lists",
        )
        self.assertEqual(
            self.post(f"/settings/no-go-lists/{no_go_id}/deactivate").headers["Location"],
            "/settings?notice=No-Go+list+deactivated#no-go-lists",
        )

        # Saving the AI setting reloads the web engine; restore the hermetic
        # Gmail connection validator before exercising the email action.
        self.web.engine.email.validate_connection = Mock(return_value={
            "send": {"ok": True}, "receive": {"ok": True},
            "threading": "SUPPORTED", "test_only": True,
        })
        email_created = self.post("/settings/email-accounts", {
            "name": "Fixture Gmail", "email_address": "fixture@example.test", "provider": "gmail",
            "mail_password": "fixture-app-password",
        })
        self.assertEqual(email_created.headers["Location"], "/settings?notice=%E2%9C%93+Gmail+connected+securely#email-accounts")
        email_id = self.db.fetchone("SELECT id FROM email_accounts WHERE email_address='fixture@example.test'")["id"]
        for action, form in (("edit", {"name": "Fixture Gmail 2"}), ("deactivate", {}), ("delete", {})):
            response = self.post(f"/settings/email-accounts/{email_id}/{action}", form)
            self.assertEqual(response.status, 303)
            expected_anchor = f"#email-account-{email_id}" if action == "edit" else "#email-accounts"
            self.assertTrue(response.headers["Location"].endswith(expected_anchor), action)



if __name__ == "__main__":
    unittest.main()
