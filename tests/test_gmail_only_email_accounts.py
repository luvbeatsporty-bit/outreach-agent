from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database, utc_now
from app.email_connector import (AccountEmailRouter, ConnectionValidationError, EmailConnectorError,
                                 EmailProviderRegistry, ReplySyncStageError, is_reply_sync_ready, resolve_reply_sync_readiness, is_user_supported_email_provider)
from app.models import CampaignConfig
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class GmailOnlyEmailAccountsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "gmail-only.sqlite3")
        self.credentials = MemoryCredentialStore()
        self.web = LocalWebApp(self.db, credential_store=self.credentials)
        self.web.engine.email.validate_connection = Mock(return_value={
            "send": {"ok": True}, "receive": {"ok": True},
            "threading": "SUPPORTED", "test_only": True,
        })

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def post(self, path: str, form: dict[str, str] | None = None):
        return self.web.handle("POST", path, form or {})

    def test_settings_uses_receive_health_when_cached_reply_status_is_stale(self) -> None:
        account_id = self.web.engine.add_email_account(
            "Megan", "gmail", "megan@example.test",
            self.credentials.put(json.dumps({"smtp_password": "safe", "imap_password": "safe"}), label="email"),
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"auth_method": "app_password"},
            connection_status={
                "send": {"ok": True},
                "receive": {"ok": True},
                "reply_sync_status": "NEEDS_RETRY",
            },
        )
        page = self.web.account_card(self.web.engine.email_account(account_id))
        self.assertIn("<b>Reply Sync:</b> ✓ Ready", page)

    def test_authoritative_scope_exposes_only_gmail_but_registry_keeps_future_connectors(self) -> None:
        self.assertTrue(is_user_supported_email_provider("gmail"))
        self.assertFalse(is_user_supported_email_provider("microsoft"))
        self.assertFalse(is_user_supported_email_provider("generic_smtp_imap"))
        self.assertEqual(
            {item.provider_id for item in EmailProviderRegistry().all()},
            {"gmail", "microsoft", "feishu", "icloud", "yahoo", "generic_smtp_imap", "fake"},
        )
        page = self.web.handle("GET", "/settings").body
        self.assertIn("Gmail / Google Workspace", page)
        self.assertIn("Connect Gmail", page)
        self.assertIn("Google App Password", page)
        self.assertNotIn("Connect with Google", page)
        self.assertNotIn("Advanced: Use a Google App Password instead", page)
        for hidden in ("Microsoft 365 / Outlook", "Feishu Mail", "iCloud Mail", "Yahoo Mail", "Other SMTP / IMAP"):
            self.assertNotIn(hidden, page)

    def test_gmail_workspace_address_is_allowed_in_primary_app_password_flow(self) -> None:
        saved = self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "Workspace", "email_address": " sales@company.example ",
            "mail_password": "se cret",
        })
        self.assertEqual(saved.status, 303)
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address=?", ("sales@company.example",))
        self.assertEqual(account["provider"], "gmail")
        self.assertEqual(json.loads(account["connection_config_json"])["auth_method"], "app_password")
        self.assertNotIn(b"secret", Path(self.db.path).read_bytes())

    def test_invalid_email_and_missing_app_password_are_rejected_before_any_account_is_saved(self) -> None:
        invalid = self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "Invalid", "email_address": "not-an-email", "mail_password": "abcd efgh ijkl mnop",
        })
        self.assertEqual(invalid.status, 400)
        self.assertIn("Enter a valid Gmail or Google Workspace email address.", invalid.body)

        missing = self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "Missing password", "email_address": "owner@example.test", "mail_password": "   ",
        })
        self.assertEqual(missing.status, 400)
        self.assertIn("Enter a Google App Password.", missing.body)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_accounts")["n"], 0)
        self.assertEqual(self.credentials.values, {})

    def test_spaced_app_password_is_normalized_in_secure_storage_never_sqlite(self) -> None:
        raw_password = "abcd efgh ijkl mnop"
        response = self.post("/settings/email-accounts", {
            "provider": "gmail", "email_address": " Owner@Example.Test ", "name": "", "mail_password": raw_password,
        })
        self.assertEqual(response.status, 303)
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address=?", ("owner@example.test",))
        self.assertEqual(account["name"], "owner")
        secure_payload = json.loads(self.credentials.get(account["credential_reference"]))
        self.assertEqual(secure_payload, {"smtp_password": "abcdefghijklmnop", "imap_password": "abcdefghijklmnop"})
        db_bytes = Path(self.db.path).read_bytes()
        self.assertNotIn(raw_password.encode(), db_bytes)
        self.assertNotIn(b"abcdefghijklmnop", db_bytes)

    def test_failed_gmail_validation_does_not_save_an_account_or_keep_temporary_secret(self) -> None:
        self.web.engine.email.validate_connection.side_effect = ConnectionValidationError({
            "smtp_587_connect": "PASS", "smtp_587_starttls": "PASS", "smtp_587_auth": "FAIL",
            "smtp_465_connect": "NOT_TESTED", "smtp_465_tls": "NOT_TESTED", "smtp_465_auth": "NOT_TESTED",
            "imap_connect": "NOT_TESTED", "imap_ssl": "NOT_TESTED", "imap_auth": "NOT_TESTED",
            "category": "SMTP_587_AUTH_FAILED", "reason": "Google rejected the Gmail authentication on SMTP port 587.",
        })
        response = self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "Owner", "email_address": "owner@example.test", "mail_password": "abcd efgh ijkl mnop",
        })
        self.assertEqual(response.status, 400)
        self.assertIn("Gmail connection failed", response.body)
        self.assertIn("SMTP 587 connection", response.body)
        self.assertIn("SMTP 587 authentication", response.body)
        self.assertIn("SMTP_587_AUTH_FAILED", response.body)
        self.assertNotIn("SMTPAuthenticationError", response.body)
        self.assertNotIn("secret-do-not-show", response.body)
        self.assertNotIn("abcdefghijklmnop", response.body)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_accounts")["n"], 0)
        self.assertEqual(self.credentials.values, {})

    def test_smtp_ready_imap_timeout_saves_sender_and_keeps_secure_credential(self) -> None:
        self.web.engine.email.validate_sender_connection = Mock(return_value={
            "test_only": True, "threading": "SUPPORTED", "account_status": "CONNECTED",
            "send_status": "READY", "reply_sync_status": "NEEDS_RETRY",
            "send": {"ok": True, "smtp_587_connect": "PASS", "smtp_587_starttls": "PASS", "smtp_587_auth": "PASS"},
            "receive": {"ok": False, "category": "NETWORK_TIMEOUT", "reason": "The IMAP connection timed out.", "imap_connect": "FAIL", "imap_ssl": "NOT_TESTED", "imap_auth": "NOT_TESTED"},
        })
        response = self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "Megan", "email_address": "megan@example.test", "mail_password": "abcd efgh ijkl mnop",
        })
        self.assertEqual(response.status, 303)
        from urllib.parse import unquote_plus
        self.assertIn("Sending is ready", unquote_plus(response.headers["Location"]))
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address=?", ("megan@example.test",))
        status = json.loads(account["connection_status_json"])
        self.assertTrue(status["send"]["ok"])
        self.assertFalse(status["receive"]["ok"])
        self.assertEqual(status["reply_sync_status"], "NEEDS_ATTENTION")
        self.assertIn(account["credential_reference"], self.credentials.values)
        self.assertNotIn(b"abcdefghijklmnop", Path(self.db.path).read_bytes())

        recipient_id = self.web.engine.add_test_recipient("Megan", "recipient@example.test")
        page = self.web.handle("GET", "/settings").body
        self.assertIn("Connected", page)
        self.assertIn("Sending:</b> ✓ Ready", page)
        self.assertIn("Reply Sync:</b> ⚠ Needs Attention", page)
        self.assertIn("Retry Reply Sync", page)
        self.assertIn(f'value="{account["id"]}"', page)
        self.assertNotIn("Gmail connection failed", page)
        self.assertEqual(self.db.fetchone("SELECT verification_status FROM test_recipients WHERE id=?", (recipient_id,))["verification_status"], "UNVERIFIED")

    def test_reply_sync_retry_uses_saved_credential_without_retesting_smtp(self) -> None:
        self.web.engine.email.validate_sender_connection = Mock(return_value={
            "test_only": True, "threading": "SUPPORTED", "account_status": "CONNECTED",
            "send_status": "READY", "reply_sync_status": "NEEDS_RETRY",
            "send": {"ok": True}, "receive": {"ok": False, "category": "NETWORK_TIMEOUT"},
        })
        self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "Megan", "email_address": "megan@example.test", "mail_password": "abcd efgh ijkl mnop",
        })
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address=?", ("megan@example.test",))
        retry_result = {
            "account_id": account["id"], "test_only": True, "threading": "SUPPORTED",
            "account_status": "CONNECTED", "send_status": "READY", "reply_sync_status": "READY",
            "send": {"ok": True}, "receive": {"ok": True, "imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS"},
        }
        self.web.engine.email.test_connection = Mock(return_value=retry_result)
        response = self.post(f'/settings/email-accounts/{account["id"]}/test', {"kind": "receive"})
        self.assertEqual(response.status, 303)
        self.web.engine.email.test_connection.assert_called_once_with(account["id"], "receive")
        self.assertNotIn("mail_password", str(self.web.engine.email.test_connection.call_args))

    def test_settings_send_and_reply_sync_actions_are_separate_and_bounded(self) -> None:
        reference = self.credentials.put(json.dumps({"smtp_password": "safe", "imap_password": "safe"}), label="email")
        account_id = self.web.engine.add_email_account(
            "Settings Health", "gmail", "health@example.test", reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={
                "smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_security": "starttls",
                "imap_host": "imap.gmail.com", "imap_port": 993, "imap_security": "ssl",
                "imap_folder": "INBOX", "auth_method": "app_password",
            },
            connection_status={
                "send": {"ok": True},
                "receive": {"ok": False, "category": "NETWORK_TIMEOUT", "reason": "The IMAP connection timed out."},
                "reply_sync_status": "NEEDS_RETRY",
            },
        )
        account = self.web.engine.email_account(account_id)

        # The send action uses a send-only route and cannot manufacture a
        # successful receive health result. Mock only SMTP; the real route and
        # persistence path must retain the prior failed IMAP health.
        self.web.engine.email.validate_connection.reset_mock()
        self.web.engine.email.validate_connection.return_value = {"send": {"ok": True, "smtp_587_auth": "PASS"}}
        with patch.object(self.web.engine.email, "retry_reply_sync_readiness") as retry_test:
            response = self.post(f"/settings/email-accounts/{account_id}/test-sending")
        self.assertEqual(response.status, 303)
        self.assertTrue(response.headers["Location"].endswith(f"#email-account-{account_id}"))
        self.web.engine.email.validate_connection.assert_called_once_with(account, self.web.engine.email._account(account_id) and json.loads(account["connection_config_json"]), "send")
        retry_test.assert_not_called()
        saved = json.loads(self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"])
        self.assertTrue(saved["send"]["ok"])
        self.assertFalse(saved["receive"]["ok"])
        self.assertEqual(saved["reply_sync_status"], "NEEDS_ATTENTION")

        # Retry Reply Sync invokes the dedicated fresh IMAP health path. It is
        # not a full mailbox sync and therefore never imports replies.
        successful = {
            "send": {"ok": True},
            "receive": {
                "ok": True, "imap_connect": "PASS", "imap_ssl": "PASS",
                "imap_auth": "PASS", "mailbox_select": "PASS",
            },
            "send_status": "READY", "reply_sync_status": "READY",
        }
        with patch.object(self.web.engine.email, "test_sending") as send_test, \
             patch.object(self.web.engine.email, "retry_reply_sync_readiness", return_value=successful) as retry_test, \
             patch.object(self.web.engine, "monitor_inbox") as full_sync, \
             patch.object(self.web.engine.email, "send_email") as send_email:
            response = self.post(f"/settings/email-accounts/{account_id}/retry-reply-sync")
        self.assertEqual(response.status, 303)
        self.assertTrue(response.headers["Location"].endswith(f"#email-account-{account_id}"))
        retry_test.assert_called_once_with(account_id)
        send_test.assert_not_called()
        full_sync.assert_not_called()
        send_email.assert_not_called()

    def test_settings_reply_sync_retry_persists_success_and_truthful_failure_without_import(self) -> None:
        reference = self.credentials.put(json.dumps({"smtp_password": "safe", "imap_password": "safe"}), label="email")
        account_id = self.web.engine.add_email_account(
            "Retry Health", "gmail", "retry@example.test", reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={
                "imap_host": "imap.gmail.com", "imap_port": 993, "imap_security": "ssl",
                "imap_folder": "INBOX", "auth_method": "app_password",
            },
            connection_status={
                "send": {"ok": True}, "receive": {"ok": False, "category": "NETWORK_TIMEOUT"},
                "reply_sync_status": "NEEDS_RETRY",
            },
        )
        setup = {
            "ok": True, "imap_connect": "PASS", "imap_ssl": "PASS",
            "imap_auth": "PASS", "mailbox_select": "PASS",
        }

        class HealthOnlyIMAP:
            def login(self, *_args): return None
            def select(self, *_args, **_kwargs): return "OK", [b"12"]
            def logout(self): return None

        with patch("app.email_connector.imaplib.IMAP4_SSL", return_value=HealthOnlyIMAP()) as opener, \
             patch.object(self.web.engine, "monitor_inbox") as full_sync:
            response = self.post(f"/settings/email-accounts/{account_id}/retry-reply-sync")
        self.assertEqual(response.status, 303)
        self.assertTrue(response.headers["Location"].endswith(f"#email-account-{account_id}"))
        self.assertEqual(opener.call_count, 1)
        saved = json.loads(self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"])
        self.assertEqual(saved["reply_sync_status"], "READY")
        self.assertTrue(saved["receive"]["ok"])
        self.assertIn('Reply Sync:</b> ✓ Ready', self.web.handle("GET", "/settings").body)
        full_sync.assert_not_called()

        failure = {
            "ok": False, "category": "IMAP_SELECT_FAILED",
            "reason": "IMAP connected, but the mailbox could not be opened.",
            "imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS",
            "mailbox_select": "FAIL",
        }
        with patch.object(self.web.engine.email, "_test_imap", return_value=failure) as health_test, \
             patch.object(self.web.engine, "monitor_inbox") as full_sync:
            response = self.post(f"/settings/email-accounts/{account_id}/retry-reply-sync")
        self.assertEqual(response.status, 303)
        health_test.assert_called_once()
        saved = json.loads(self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"])
        self.assertEqual(saved["reply_sync_status"], "NEEDS_ATTENTION")
        self.assertEqual(saved["receive"]["category"], "IMAP_SELECT_FAILED")
        self.assertEqual(saved["receive"]["reason"], failure["reason"])
        full_sync.assert_not_called()

    def test_settings_renders_safe_authoritative_reply_sync_failure_reasons(self) -> None:
        failures = {
            "NETWORK_TIMEOUT": "Connection timed out while reaching Gmail IMAP.",
            "IMAP_AUTH_FAILED": "Gmail rejected the IMAP login.",
            "IMAP_SELECT_FAILED": "Gmail connected, but the inbox could not be opened.",
        }
        secret = "never-render-this-app-password"
        for index, (category, reason) in enumerate(failures.items()):
            with self.subTest(category=category):
                reference = self.credentials.put(json.dumps({"smtp_password": secret, "imap_password": secret}), label="email")
                account_id = self.web.engine.add_email_account(
                    f"Failure {index}", "gmail", f"failure-{index}@example.test", reference,
                    capabilities={"send": True, "receive": True, "reply_monitor": True},
                    connection_config={"auth_method": "app_password"},
                    connection_status={
                        "send": {"ok": True},
                        "receive": {"ok": False, "category": category, "reason": "provider detail must not control display"},
                        "reply_sync_status": "NEEDS_RETRY",
                    },
                )
                card = self.web.account_card(self.web.engine.email_account(account_id))
                self.assertIn(f'id="email-account-{account_id}"', card)
                self.assertIn('Reply Sync:</b> ⚠ Needs Attention', card)
                self.assertIn('<b>Reason:</b>', card)
                self.assertIn(reason, card)
                self.assertNotIn(secret, card)
                self.assertNotIn("provider detail must not control display", card)

    def test_unready_sender_is_not_offered_for_test_recipient_verification(self) -> None:
        account_id = self.web.engine.add_email_account(
            "Not Ready", "gmail", "not-ready@example.test", "credential-ref",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_status={"send": {"ok": False}, "receive": {"ok": True}},
        )
        self.web.engine.add_test_recipient("Megan", "recipient@example.test")
        page = self.web.handle("GET", "/settings").body
        self.assertNotIn(f'value="{account_id}"', page)

    def test_reconnect_same_normalized_gmail_replaces_credential_without_duplicate_and_is_selectable_for_verification(self) -> None:
        first = self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "First name", "email_address": "Owner@Example.Test", "mail_password": "aaaa bbbb cccc dddd",
        })
        self.assertEqual(first.status, 303)
        before = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address=?", ("owner@example.test",))
        old_reference = before["credential_reference"]

        second = self.post("/settings/email-accounts", {
            "provider": "gmail", "name": "Updated name", "email_address": " owner@example.test ", "mail_password": "eeee ffff gggg hhhh",
        })
        self.assertEqual(second.status, 303)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_accounts WHERE email_address=?", ("owner@example.test",))["n"], 1)
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address=?", ("owner@example.test",))
        self.assertEqual(account["name"], "Updated name")
        self.assertNotEqual(account["credential_reference"], old_reference)
        self.assertNotIn(old_reference, self.credentials.values)
        self.assertIn(account["credential_reference"], self.credentials.values)

        recipient_id = self.web.engine.add_test_recipient("Megan", "megan@example.test")
        page = self.web.handle("GET", "/settings").body
        self.assertIn("Updated name — owner@example.test", page)
        self.assertIn(f'value="{account["id"]}"', page)
        self.assertIn("Google App Password", page)
        self.assertEqual(self.db.fetchone("SELECT verification_status FROM test_recipients WHERE id=?", (recipient_id,))["verification_status"], "UNVERIFIED")

    def test_unsupported_public_posts_are_fail_closed_without_rows(self) -> None:
        for provider in ("outlook", "microsoft", "feishu", "icloud", "yahoo", "generic_smtp_imap", "fake"):
            response = self.post("/settings/email-accounts", {
                "provider": provider, "name": provider, "email_address": f"{provider}@example.test",
                "mail_password": "secret",
            })
            self.assertEqual(response.status, 400, provider)
            self.assertIn("Only Gmail / Google Workspace", response.body)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_accounts")["n"], 0)

    def test_legacy_rows_are_preserved_deferred_and_excluded_from_sender_choices(self) -> None:
        legacy_id = self.web.engine.add_email_account("Old Microsoft", "microsoft", "old@example.test")
        page = self.web.handle("GET", "/settings").body
        self.assertIn("Old Microsoft", page)
        self.assertIn("Unsupported in this version", page)
        self.assertIn("Deferred / preserved for history", page)
        self.assertNotIn(f'/settings/email-accounts/{legacy_id}/test', page)
        campaign_page = self.web.handle("GET", "/campaigns/new").body
        self.assertNotIn("Old Microsoft", campaign_page)
        self.assertNotIn("old@example.test", campaign_page)
        self.assertEqual(self.db.fetchone("SELECT provider FROM email_accounts WHERE id=?", (legacy_id,))["provider"], "microsoft")

    def test_test_recipient_verification_rejects_legacy_sender(self) -> None:
        legacy_id = self.web.engine.add_email_account("Old Microsoft", "microsoft", "old@example.test")
        recipient_id = self.web.engine.add_test_recipient("Owner", "owner@example.test")
        with self.assertRaisesRegex(ValueError, "connected real Sender Account"):
            self.web.engine.request_test_recipient_verification(recipient_id, legacy_id, "https://agent.example.test")

    def test_legacy_sender_is_rejected_by_connection_test_and_production_readiness(self) -> None:
        legacy_id = self.web.engine.add_email_account("Old Microsoft", "microsoft", "old@example.test")
        self.assertEqual(self.post(f"/settings/email-accounts/{legacy_id}/test", {"kind": "both"}).status, 400)
        campaign_id = self.web.engine.create_campaign(CampaignConfig(
            name="Legacy sender campaign", customer_type="Golf Course", icp_description="Official golf courses", country="United Kingdom",
            sender_account_id=legacy_id,
        ))
        ready, reason = self.web.engine.production._sender_ready(legacy_id)
        self.assertFalse(ready)
        self.assertEqual(reason, "SENDER_PROVIDER_UNSUPPORTED")
        monitored = self.web.engine.monitor_production_inbox(campaign_id)
        self.assertEqual(monitored["status"], "sender_provider_unsupported")


    def test_post_replies_sync_uses_authoritative_readiness_and_reaches_imap_opener(self) -> None:
        account_id = self.web.engine.add_email_account(
            "Gmail Sender", "gmail", "sender@example.test", "credential-ref",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"imap_host": "imap.gmail.com", "imap_port": 993, "imap_security": "ssl", "imap_folder": "INBOX", "auth_method": "app_password"},
            connection_status={"send": {"ok": True}, "receive": {"ok": True}, "reply_sync_status": "NEEDS_RETRY"},
        )
        recipient_id = self.web.engine.add_test_recipient("Verified Test", "recipient@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verified_at=?,updated_at=? WHERE id=?", (utc_now(), utc_now(), recipient_id))
        campaign_id = self.web.engine.create_campaign(CampaignConfig(
            name="Reply Sync Route Test", customer_type="Golf Course",
            icp_description="Official golf courses", country="United Kingdom",
            sender_account_id=account_id, email_test_mode="TEST",
            test_recipient_id=recipient_id,
        ))
        self.db.execute(
            "INSERT INTO outbound_messages(id,campaign_id,recipient_email,subject,body,message_kind,status,provider_message_id,created_at,updated_at,delivery_mode,test_recipient_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("draft-route-test", campaign_id, "lead@example.test", "Demo", "Body", "first_touch", "test_sent",
             "<outbound-route-test@example.test>", utc_now(), utc_now(), "TEST", recipient_id),
        )

        class EmptyInbox:
            def uid(self, command, *_args):
                self.last_command = command
                return "OK", [b""]
            def logout(self):
                return None

        setup = {
            "ok": True, "imap_connect": "PASS", "imap_ssl": "PASS",
            "imap_auth": "PASS", "mailbox_select": "PASS",
        }
        with patch.object(self.web.engine.email, "_open_gmail_imap", return_value=(EmptyInbox(), setup)) as opener:
            response = self.post("/replies/sync")

        self.assertEqual(response.status, 303)
        self.assertNotIn("IMAP_NOT_READY", response.headers.get("Location", ""))
        self.assertEqual(opener.call_count, 2)
        diagnostics = self.web.handle("GET", response.headers["Location"]).body
        self.assertIn("Reply Sync:</b> ✓ Ready", diagnostics)
        self.assertIn("Latest Reply Sync Results", diagnostics)


    def test_post_replies_sync_returns_after_bounded_actual_imap_timeout(self) -> None:
        reference = self.credentials.put(json.dumps({"smtp_password": "safe", "imap_password": "safe"}), label="email")
        account_id = self.web.engine.add_email_account(
            "Megan", "gmail", "megan@example.test", reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"imap_host": "imap.gmail.com", "imap_port": 993, "imap_security": "ssl", "imap_folder": "INBOX", "auth_method": "app_password"},
            connection_status={"send": {"ok": True}, "receive": {"ok": True}},
        )
        recipient_id = self.web.engine.add_test_recipient("Verified Test", "recipient@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verified_at=?,updated_at=? WHERE id=?", (utc_now(), utc_now(), recipient_id))
        campaign_id = self.web.engine.create_campaign(CampaignConfig(
            name="Bounded Reply Route", customer_type="Golf Course", icp_description="Official golf courses",
            country="United Kingdom", sender_account_id=account_id, email_test_mode="TEST", test_recipient_id=recipient_id,
        ))
        self.db.execute(
            "INSERT INTO outbound_messages(id,campaign_id,recipient_email,subject,body,message_kind,status,provider_message_id,created_at,updated_at,delivery_mode,test_recipient_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("draft-route-timeout", campaign_id, "lead@example.test", "Demo", "Body", "first_touch", "test_sent",
             "<outbound-route-timeout@example.test>", utc_now(), utc_now(), "TEST", recipient_id),
        )
        router = AccountEmailRouter(
            self.db, self.credentials, imap_operation_timeout_seconds=0.03,
            imap_total_timeout_seconds=0.08,
        )
        self.web.engine.email = router
        self.web.engine.production.email = router

        class SlowSearchIMAP:
            block_search = True
            def __init__(self, *_args, **_kwargs): pass
            def login(self, *_args): return "OK", []
            def select(self, *_args, **_kwargs): return "OK", [b"1"]
            def logout(self): return None
            def uid(self, command, *_args):
                if command == "search" and self.block_search:
                    import time; time.sleep(0.25)
                return "OK", [b""]

        with patch("app.email_connector.imaplib.IMAP4_SSL", SlowSearchIMAP):
            import time
            started = time.monotonic()
            response = self.post("/replies/sync")
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(response.status, 303)
            page = self.web.handle("GET", response.headers["Location"]).body
            self.assertIn("Reply sync incomplete.", page)
            self.assertIn("NETWORK_TIMEOUT", page)
            self.assertNotIn("Request blocked", page)
            # The lock is released even when the previous scan's IMAP operation timed out.
            SlowSearchIMAP.block_search = False
            follow_up = self.post("/replies/sync")
        self.assertEqual(follow_up.status, 303)

    def test_post_replies_sync_self_preflights_saved_failure_and_persists_truthful_failure(self) -> None:
        account_id = self.web.engine.add_email_account(
            "Gmail Sender", "gmail", "sender@example.test", "credential-ref",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"imap_host": "imap.gmail.com", "imap_port": 993, "imap_security": "ssl", "imap_folder": "INBOX", "auth_method": "app_password"},
            connection_status={"send": {"ok": True}, "receive": {"ok": False, "category": "NETWORK_TIMEOUT"}, "reply_sync_status": "NEEDS_RETRY"},
        )
        recipient_id = self.web.engine.add_test_recipient("Verified Test", "recipient@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verified_at=?,updated_at=? WHERE id=?", (utc_now(), utc_now(), recipient_id))
        campaign_id = self.web.engine.create_campaign(CampaignConfig(
            name="Reply Sync Preflight Test", customer_type="Golf Course",
            icp_description="Official golf courses", country="United Kingdom",
            sender_account_id=account_id, email_test_mode="TEST", test_recipient_id=recipient_id,
        ))
        self.db.execute(
            "INSERT INTO outbound_messages(id,campaign_id,recipient_email,subject,body,message_kind,status,provider_message_id,created_at,updated_at,delivery_mode,test_recipient_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("draft-preflight-test", campaign_id, "lead@example.test", "Demo", "Body", "first_touch", "test_sent",
             "<outbound-preflight-test@example.test>", utc_now(), utc_now(), "TEST", recipient_id),
        )
        failure = {"ok": False, "category": "IMAP_SELECT_FAILED", "reason": "Gmail connected, but the inbox could not be opened.",
                   "imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS", "mailbox_select": "FAIL"}
        with patch.object(self.web.engine.email, "_test_imap", return_value=failure) as preflight, \
             patch.object(self.web.engine, "monitor_inbox") as scan:
            response = self.post("/replies/sync")
        self.assertEqual(response.status, 303)
        preflight.assert_called_once()
        scan.assert_not_called()
        saved = json.loads(self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"])
        self.assertFalse(saved["receive"]["ok"])
        self.assertEqual(saved["receive"]["category"], "IMAP_SELECT_FAILED")
        self.assertTrue(saved["receive"].get("checked_at"))
        self.assertEqual(saved["reply_sync_status"], "NEEDS_ATTENTION")
        diagnostics = self.web.handle("GET", response.headers["Location"]).body
        self.assertIn("IMAP_SELECT_FAILED", diagnostics)
        self.assertIn("Gmail connected, but the inbox could not be opened.", diagnostics)
        self.assertIn("No conclusion can be made about new replies", diagnostics)

    def test_post_replies_sync_self_heals_not_checked_without_settings_retry(self) -> None:
        account_id = self.web.engine.add_email_account(
            "Gmail Sender", "gmail", "sender@example.test", "credential-ref",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"imap_host": "imap.gmail.com", "imap_port": 993, "imap_security": "ssl", "imap_folder": "INBOX", "auth_method": "app_password"},
            connection_status={"send": {"ok": True}},
        )
        recipient_id = self.web.engine.add_test_recipient("Verified Test", "recipient@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verified_at=?,updated_at=? WHERE id=?", (utc_now(), utc_now(), recipient_id))
        campaign_id = self.web.engine.create_campaign(CampaignConfig(
            name="Reply Sync Self Heal", customer_type="Golf Course", icp_description="Official golf courses",
            country="United Kingdom", sender_account_id=account_id, email_test_mode="TEST", test_recipient_id=recipient_id,
        ))
        self.db.execute(
            "INSERT INTO outbound_messages(id,campaign_id,recipient_email,subject,body,message_kind,status,provider_message_id,created_at,updated_at,delivery_mode,test_recipient_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("draft-self-heal", campaign_id, "lead@example.test", "Demo", "Body", "first_touch", "test_sent",
             "<outbound-self-heal@example.test>", utc_now(), utc_now(), "TEST", recipient_id),
        )
        healthy = {"ok": True, "imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS", "mailbox_select": "PASS"}
        scan_result = {"matched": 0, "processed": [], "stage_results": {"imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS", "mailbox_select": "PASS", "uid_search": "PASS"}}
        with patch.object(self.web.engine.email, "_test_imap", return_value=healthy) as preflight, \
             patch.object(self.web.engine, "monitor_inbox", return_value=scan_result) as scan, \
             patch.object(self.web.engine.email, "send_email") as send_email:
            response = self.post("/replies/sync")
        self.assertEqual(response.status, 303)
        preflight.assert_called_once()
        scan.assert_called_once()
        send_email.assert_not_called()
        saved = json.loads(self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"])
        self.assertTrue(saved["receive"]["ok"])
        self.assertTrue(saved["receive"].get("checked_at"))
        self.assertEqual(saved["reply_sync_status"], "READY")

    def test_restart_and_get_pages_preserve_ready_receive_health_without_scanning(self) -> None:
        account_id = self.web.engine.add_email_account(
            "Restart Ready", "gmail", "restart@example.test", "credential-ref",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"auth_method": "app_password"},
            connection_status={"send": {"ok": True}, "receive": {"ok": True, "checked_at": "2026-08-20T10:00:00+00:00"}, "reply_sync_status": "READY"},
        )
        expected = self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"]
        self.web.close(); self.db.close()
        self.db = Database(Path(self.temp.name) / "gmail-only.sqlite3")
        self.web = LocalWebApp(self.db, credential_store=self.credentials)
        with patch.object(self.web.engine.email, "_open_gmail_imap") as opener, \
             patch.object(self.web.engine, "monitor_inbox") as scan:
            settings = self.web.handle("GET", "/settings").body
            replies = self.web.handle("GET", "/replies").body
        saved = self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"]
        self.assertEqual(saved, expected)
        self.assertIn("Reply Sync:</b> ✓ Ready", settings)
        self.assertIn("Last checked:</b> 2026-08-20T10:00:00+00:00", settings)
        self.assertIn("Sync Replies Now", replies)
        opener.assert_not_called()
        scan.assert_not_called()

    def test_not_checked_is_not_rendered_as_failure_on_startup_or_settings_get(self) -> None:
        account_id = self.web.engine.add_email_account(
            "New Gmail", "gmail", "new@example.test", "credential-ref",
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config={"auth_method": "app_password"}, connection_status={"send": {"ok": True}},
        )
        page = self.web.handle("GET", "/settings").body
        saved = json.loads(self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))["connection_status_json"])
        self.assertNotIn("receive", saved)
        self.assertEqual(saved.get("reply_sync_status"), None)
        self.assertIn("Reply Sync:</b> Not checked yet", page)
        self.assertNotIn("⚠ Needs Attention", self.web.account_card(self.web.engine.email_account(account_id)))



class _FakeSMTP:
    def __init__(self, *_args, **_kwargs) -> None:
        self.logged_in = False

    def ehlo(self) -> None:
        return None

    def starttls(self, **_kwargs) -> None:
        return None

    def login(self, _username: str, _password: str) -> None:
        self.logged_in = True

    def quit(self) -> None:
        return None

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def send_message(self, _message) -> None:
        return None


class _FakeIMAP:
    def __init__(self, *_args, **_kwargs) -> None:
        self.logged_in = False

    def login(self, _username: str, _password: str) -> None:
        self.logged_in = True

    def select(self, _folder: str, readonly: bool = True):
        return "OK", [b"0"]

    def logout(self) -> None:
        return None


class GmailConnectionDiagnosticsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "connection-diagnostics.sqlite3")
        self.credentials = MemoryCredentialStore()
        self.router = AccountEmailRouter(self.db, self.credentials)
        self.reference = self.credentials.put(json.dumps({"smtp_password": "safe-secret", "imap_password": "safe-secret"}), label="email")
        self.account = {
            "id": "pending", "provider": "gmail", "email_address": "owner@example.test",
            "credential_reference": self.reference,
        }
        preset = EmailProviderRegistry().get("gmail")
        self.config = {
            "smtp_host": preset.smtp_host, "smtp_port": preset.smtp_port, "smtp_security": preset.smtp_security,
            "smtp_username": self.account["email_address"], "imap_host": preset.imap_host,
            "imap_port": preset.imap_port, "imap_security": preset.imap_security,
            "imap_username": self.account["email_address"], "imap_folder": "INBOX", "auth_method": "app_password",
        }

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def diagnose(self):
        return self.router.validate_connection(self.account, self.config, "both")

    def assert_diagnostics(self, category: str, **stages: str) -> dict[str, object]:
        with self.assertRaises(ConnectionValidationError) as raised:
            self.diagnose()
        diagnostics = raised.exception.diagnostics
        self.assertEqual(diagnostics["category"], category)
        for key, value in stages.items():
            self.assertEqual(diagnostics[key], value)
        self.assertNotIn("safe-secret", str(diagnostics))
        return diagnostics

    def test_smtp_587_starttls_and_imap_success_report_all_stages(self) -> None:
        with patch("app.email_connector.smtplib.SMTP", side_effect=_FakeSMTP) as smtp, patch("app.email_connector.smtplib.SMTP_SSL") as smtp_ssl, patch("app.email_connector.imaplib.IMAP4_SSL", _FakeIMAP):
            result = self.diagnose()
        self.assertEqual(result["send"]["smtp_587_connect"], "PASS")
        self.assertEqual(result["send"]["smtp_587_starttls"], "PASS")
        self.assertEqual(result["send"]["smtp_587_auth"], "PASS")
        self.assertEqual(result["send"]["smtp_465_connect"], "NOT_TESTED")
        self.assertEqual(result["send"]["smtp_465_tls"], "NOT_TESTED")
        self.assertEqual(result["send"]["smtp_465_auth"], "NOT_TESTED")
        smtp.assert_called_once_with("smtp.gmail.com", 587, timeout=20)
        smtp_ssl.assert_not_called()
        self.assertEqual(result["receive"]["imap_connect"], "PASS")
        self.assertEqual(result["receive"]["imap_ssl"], "PASS")
        self.assertEqual(result["receive"]["imap_auth"], "PASS")

    def test_587_starttls_transport_failure_uses_465_ssl_fallback(self) -> None:
        import ssl

        class StartTLSFailureSMTP(_FakeSMTP):
            def starttls(self, **_kwargs) -> None:
                raise ssl.SSLError("blocked")

        with patch("app.email_connector.smtplib.SMTP", side_effect=StartTLSFailureSMTP), patch("app.email_connector.smtplib.SMTP_SSL", side_effect=_FakeSMTP) as smtp_ssl, patch("app.email_connector.imaplib.IMAP4_SSL", _FakeIMAP):
            result = self.diagnose()
        self.assertEqual(result["send"]["smtp_587_connect"], "PASS")
        self.assertEqual(result["send"]["smtp_587_starttls"], "FAIL")
        self.assertEqual(result["send"]["smtp_587_auth"], "NOT_TESTED")
        self.assertEqual(result["send"]["smtp_465_connect"], "PASS")
        self.assertEqual(result["send"]["smtp_465_tls"], "PASS")
        self.assertEqual(result["send"]["smtp_465_auth"], "PASS")
        smtp_ssl.assert_called_once()

    def test_587_auth_failure_does_not_retry_465(self) -> None:
        import smtplib

        class AuthFailureSMTP(_FakeSMTP):
            def login(self, _username: str, _password: str) -> None:
                raise smtplib.SMTPAuthenticationError(535, b"safe-secret")

        with patch("app.email_connector.smtplib.SMTP", AuthFailureSMTP), patch("app.email_connector.smtplib.SMTP_SSL") as smtp_ssl:
            self.assert_diagnostics(
                "SMTP_587_AUTH_FAILED", smtp_587_connect="PASS", smtp_587_starttls="PASS", smtp_587_auth="FAIL",
                smtp_465_connect="NOT_TESTED", smtp_465_auth="NOT_TESTED",
            )
        smtp_ssl.assert_not_called()

    def test_587_connection_failure_uses_465_ssl_fallback(self) -> None:
        with patch("app.email_connector.smtplib.SMTP", side_effect=OSError("blocked")), patch("app.email_connector.smtplib.SMTP_SSL", _FakeSMTP), patch("app.email_connector.imaplib.IMAP4_SSL", _FakeIMAP):
            result = self.diagnose()
        self.assertEqual(result["send"]["smtp_587_connect"], "FAIL")
        self.assertEqual(result["send"]["smtp_587_starttls"], "NOT_TESTED")
        self.assertEqual(result["send"]["smtp_465_connect"], "PASS")
        self.assertEqual(result["send"]["smtp_465_tls"], "PASS")
        self.assertEqual(result["send"]["smtp_465_auth"], "PASS")

    def test_both_transport_paths_fail_with_safe_aggregate_diagnostics(self) -> None:
        import ssl

        with patch("app.email_connector.smtplib.SMTP", side_effect=OSError("safe-secret")), patch("app.email_connector.smtplib.SMTP_SSL", side_effect=ssl.SSLError("safe-secret")):
            self.assert_diagnostics(
                "SMTP_ALL_TRANSPORTS_FAILED", smtp_587_connect="FAIL", smtp_587_starttls="NOT_TESTED",
                smtp_587_auth="NOT_TESTED", smtp_465_connect="NOT_TESTED", smtp_465_tls="FAIL", smtp_465_auth="NOT_TESTED",
            )

    def test_465_auth_failure_is_not_misreported_as_transport_failure(self) -> None:
        import smtplib

        class StartTLSFailureSMTP(_FakeSMTP):
            def starttls(self, **_kwargs) -> None:
                raise OSError("blocked")

        class AuthFailureSMTP(_FakeSMTP):
            def login(self, _username: str, _password: str) -> None:
                raise smtplib.SMTPAuthenticationError(535, b"safe-secret")

        with patch("app.email_connector.smtplib.SMTP", StartTLSFailureSMTP), patch("app.email_connector.smtplib.SMTP_SSL", AuthFailureSMTP):
            self.assert_diagnostics(
                "SMTP_465_AUTH_FAILED", smtp_587_connect="PASS", smtp_587_starttls="FAIL", smtp_587_auth="NOT_TESTED",
                smtp_465_connect="PASS", smtp_465_tls="PASS", smtp_465_auth="FAIL",
            )

    def test_imap_connection_ssl_and_auth_errors_retain_smtp_587_passes(self) -> None:
        with patch("app.email_connector.smtplib.SMTP", _FakeSMTP), patch("app.email_connector.imaplib.IMAP4_SSL", side_effect=OSError("blocked")):
            self.assert_diagnostics("IMAP_CONNECT_FAILED", smtp_587_auth="PASS", imap_connect="FAIL", imap_ssl="NOT_TESTED")
        import ssl
        with patch("app.email_connector.smtplib.SMTP", _FakeSMTP), patch("app.email_connector.imaplib.IMAP4_SSL", side_effect=ssl.SSLError("bad tls")):
            self.assert_diagnostics("IMAP_SSL_FAILED", smtp_587_auth="PASS", imap_connect="NOT_TESTED", imap_ssl="FAIL")
        import imaplib

        class AuthFailureIMAP(_FakeIMAP):
            def login(self, _username: str, _password: str) -> None:
                raise imaplib.IMAP4.error("safe-secret")

        with patch("app.email_connector.smtplib.SMTP", _FakeSMTP), patch("app.email_connector.imaplib.IMAP4_SSL", AuthFailureIMAP):
            self.assert_diagnostics(
                "IMAP_AUTH_FAILED", smtp_587_connect="PASS", smtp_587_starttls="PASS", smtp_587_auth="PASS",
                imap_connect="PASS", imap_ssl="PASS", imap_auth="FAIL",
            )

    def test_network_timeout_is_not_misreported_as_password_error(self) -> None:
        with patch("app.email_connector.smtplib.SMTP", side_effect=TimeoutError("safe-secret")), patch("app.email_connector.smtplib.SMTP_SSL", side_effect=TimeoutError("safe-secret")):
            self.assert_diagnostics(
                "NETWORK_TIMEOUT", smtp_587_connect="FAIL", smtp_587_auth="NOT_TESTED",
                smtp_465_connect="FAIL", smtp_465_auth="NOT_TESTED",
            )

    def test_reply_sync_retry_preserves_send_ready_and_does_not_test_smtp(self) -> None:
        engine = CampaignEngine(self.db, email=self.router)
        account_id = engine.add_email_account(
            "Gmail Sender", "gmail", self.account["email_address"], self.reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config=self.config,
            connection_status={
                "account_status": "CONNECTED", "send_status": "READY", "reply_sync_status": "NEEDS_RETRY",
                "send": {"ok": True}, "receive": {"ok": False, "category": "NETWORK_TIMEOUT"},
            },
        )
        with patch.object(self.router, "_test_smtp") as smtp_test, patch("app.email_connector.imaplib.IMAP4_SSL", _FakeIMAP):
            result = self.router.test_connection(account_id, "receive")
        smtp_test.assert_not_called()
        self.assertTrue(result["send"]["ok"])
        self.assertTrue(result["receive"]["ok"])
        self.assertEqual(result["send_status"], "READY")
        self.assertEqual(result["reply_sync_status"], "READY")
        saved = self.db.fetchone("SELECT connection_status_json FROM email_accounts WHERE id=?", (account_id,))
        self.assertEqual(json.loads(saved["connection_status_json"])["reply_sync_status"], "READY")

    def test_reply_sync_timeout_keeps_sender_connected_and_reply_fetch_is_gated(self) -> None:
        engine = CampaignEngine(self.db, email=self.router)
        account_id = engine.add_email_account(
            "Gmail Sender", "gmail", self.account["email_address"], self.reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config=self.config,
            connection_status={
                "account_status": "CONNECTED", "send_status": "READY", "reply_sync_status": "NEEDS_RETRY",
                "send": {"ok": True}, "receive": {"ok": False, "category": "NETWORK_TIMEOUT"},
            },
        )
        with patch("app.email_connector.imaplib.IMAP4_SSL", side_effect=TimeoutError("safe-secret")):
            result = self.router.test_connection(account_id, "receive")
        self.assertTrue(result["send"]["ok"])
        self.assertFalse(result["receive"]["ok"])
        self.assertEqual(result["reply_sync_status"], "NEEDS_ATTENTION")
        with self.assertRaisesRegex(EmailConnectorError, "IMAP connection timed out"):
            self.router.fetch_test_replies(
                sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<message@example.test>"},
                test_email="recipient@example.test", seen_uids=set(),
            )

    def test_bounded_reply_fetch_uses_timeout_recent_uid_window_and_header_first_matching(self) -> None:
        engine = CampaignEngine(self.db, email=self.router)
        account_id = engine.add_email_account(
            "Gmail Sender", "gmail", self.account["email_address"], self.reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config=self.config,
            connection_status={"send": {"ok": True}, "receive": {"ok": True}, "reply_sync_status": "READY"},
        )
        calls: list[tuple] = []

        class BoundedIMAP:
            instances = []
            def __init__(self, *args, **kwargs):
                self.args, self.kwargs = args, kwargs
                self.logged_in = False
                BoundedIMAP.instances.append(self)
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def login(self, *_args): self.logged_in = True
            def select(self, *_args, **_kwargs): return "OK", [b"2"]
            def uid(self, command, *args):
                calls.append((command, *args))
                if command == "search":
                    self.search_args = args
                    return "OK", [b"90 91"]
                uid = str(args[0])
                query = str(args[1])
                if uid == "90":
                    return "OK", [(b"header", b"From: unrelated@example.test\r\nIn-Reply-To: <outbound@example.test>\r\n\r\n")]
                if "HEADER.FIELDS" in query:
                    return "OK", [(b"header", b"From: owner@example.net\r\nIn-Reply-To: <outbound@example.test>\r\nSubject: Re: Demo\r\nMessage-ID: <reply@example.net>\r\n\r\n")]
                return "OK", [(b"body", b"From: owner@example.net\r\nIn-Reply-To: <outbound@example.test>\r\nSubject: Re: Demo\r\nMessage-ID: <reply@example.net>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nInterested.\r\n")]

        with patch("app.email_connector.imaplib.IMAP4_SSL", BoundedIMAP):
            result = self.router.fetch_test_replies(
                sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<outbound@example.test>"},
                test_email="owner@example.net", seen_uids=set(),
            )
        self.assertEqual(BoundedIMAP.instances[0].kwargs["timeout"], 8)
        self.assertEqual(BoundedIMAP.instances[0].search_args, (None, "SINCE", unittest.mock.ANY))
        self.assertEqual(len(result), 1)
        self.assertEqual(result.last_scanned_uid, "91")
        self.assertEqual(result.scanned_headers, 2)
        self.assertEqual(result.matched_threads, 1)
        self.assertEqual(result.full_message_fetches, 1)
        # UID 90 is unrelated: it received header-only inspection and never
        # downloaded an RFC822 body. No full mailbox or MIME traversal occurs.
        self.assertFalse(any(call[0] == "fetch" and str(call[1]) == "90" and "RFC822" in str(call[2]) for call in calls))
        self.assertTrue(any(call[0] == "fetch" and str(call[1]) == "91" and "HEADER.FIELDS" in str(call[2]) for call in calls))
        self.assertTrue(any(call[0] == "fetch" and str(call[1]) == "91" and "RFC822" in str(call[2]) for call in calls))

    def _ready_reply_sync_account(self) -> str:
        engine = CampaignEngine(self.db, email=self.router)
        return engine.add_email_account(
            "Gmail Sender", "gmail", self.account["email_address"], self.reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config=self.config,
            # Deliberately retain a stale cached projection.  A successful
            # receive health result is the readiness source of truth.
            connection_status={"send": {"ok": True}, "receive": {"ok": True}, "reply_sync_status": "NEEDS_RETRY"},
        )

    def test_receive_health_is_authoritative_over_stale_reply_sync_projection(self) -> None:
        account_id = self._ready_reply_sync_account()
        account = self.router._account(account_id)
        self.assertTrue(is_reply_sync_ready(account))
        self.assertEqual(resolve_reply_sync_readiness(account)["ready"], True)


    def test_stale_projection_does_not_block_fetch_before_imap_opener(self) -> None:
        account_id = self._ready_reply_sync_account()

        class EmptyInbox:
            def uid(self, command, *_args):
                self.last_command = command
                return "OK", [b""]
            def logout(self):
                return None

        client = EmptyInbox()
        setup = {
            "ok": True, "imap_connect": "PASS", "imap_ssl": "PASS",
            "imap_auth": "PASS", "mailbox_select": "PASS",
        }
        with patch.object(self.router, "_open_gmail_imap", return_value=(client, setup)) as opener:
            result = self.router.fetch_test_replies(
                sender_account_id=account_id, campaign_id="campaign",
                known_message_ids={"<outbound@example.test>"},
                test_email="owner@example.net", seen_uids=set(),
            )
        opener.assert_called_once()
        self.assertEqual(result.stage_results["imap_connect"], "PASS")
        self.assertEqual(result.stage_results["uid_search"], "PASS")

    def test_uid_search_failure_after_ready_account_is_not_preflight_failure(self) -> None:
        account_id = self._ready_reply_sync_account()

        class SearchFailure:
            def uid(self, command, *_args):
                if command == "search":
                    return "NO", [b""]
                return "OK", []
            def logout(self):
                return None

        setup = {
            "ok": True, "imap_connect": "PASS", "imap_ssl": "PASS",
            "imap_auth": "PASS", "mailbox_select": "PASS",
        }
        with patch.object(self.router, "_open_gmail_imap", return_value=(SearchFailure(), setup)):
            with self.assertRaises(ReplySyncStageError) as raised:
                self.router.fetch_test_replies(
                    sender_account_id=account_id, campaign_id="campaign",
                    known_message_ids={"<outbound@example.test>"},
                    test_email="owner@example.net", seen_uids=set(),
                )
        self.assertEqual(raised.exception.diagnostics["category"], "UID_SEARCH_FAILED")
        self.assertEqual(raised.exception.diagnostics["stage_results"]["imap_connect"], "PASS")
        self.assertEqual(raised.exception.diagnostics["stage_results"]["mailbox_select"], "PASS")
        self.assertEqual(raised.exception.diagnostics["stage_results"]["uid_search"], "FAIL")

    def test_retry_health_check_and_actual_sync_share_the_imap_opener(self) -> None:
        account_id = self._ready_reply_sync_account()
        account = self.router._account(account_id)
        setup = {
            "ok": True, "imap_connect": "PASS", "imap_ssl": "PASS", "imap_auth": "PASS", "mailbox_select": "PASS",
        }

        class EmptyInbox:
            def uid(self, command, *_args):
                self.last_command = command
                return "OK", [b""]
            def logout(self): return None

        client = EmptyInbox()
        with patch.object(self.router, "_open_gmail_imap", return_value=(client, setup)) as opener:
            self.router.test_connection(account_id, "receive")
            fetched = self.router.fetch_test_replies(
                sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<outbound@example.test>"},
                test_email="owner@example.net", seen_uids=set(),
            )
        self.assertEqual(len(fetched), 0)
        self.assertEqual(opener.call_count, 2)
        for call in opener.call_args_list:
            self.assertEqual(call.args[0]["id"], account_id)
            self.assertEqual(call.args[0]["credential_reference"], self.reference)
            self.assertEqual(call.args[1], self.config)

    def test_actual_sync_maps_uid_header_body_and_parse_failures_to_safe_stages(self) -> None:
        account_id = self._ready_reply_sync_account()

        class StageIMAP:
            failure = ""
            def __init__(self, *_args, **_kwargs): pass
            def login(self, *_args): return "OK", []
            def select(self, *_args, **_kwargs): return "OK", [b"1"]
            def logout(self): return None
            def uid(self, command, *args):
                if command == "search":
                    return ("NO", [b""]) if self.failure == "uid" else ("OK", [b"101"])
                query = str(args[1])
                if "HEADER.FIELDS" in query:
                    if self.failure == "header":
                        return "NO", [b""]
                    return "OK", [(b"header", b"From: owner@example.net\r\nIn-Reply-To: <outbound@example.test>\r\nMessage-ID: <reply@example.net>\r\n\r\n")]
                if self.failure == "body":
                    return "NO", [b""]
                return "OK", [(b"body", b"From: owner@example.net\r\nIn-Reply-To: <outbound@example.test>\r\nMessage-ID: <reply@example.net>\r\nContent-Type: text/plain\r\n\r\nInterested")]

        expected = {
            "uid": ("UID_SEARCH_FAILED", "uid_search"),
            "header": ("HEADER_FETCH_FAILED", "header_fetch"),
            "body": ("MESSAGE_FETCH_FAILED", "message_fetch"),
        }
        for failure, (category, stage) in expected.items():
            with self.subTest(failure=failure), patch("app.email_connector.imaplib.IMAP4_SSL", StageIMAP):
                StageIMAP.failure = failure
                with self.assertRaises(ReplySyncStageError) as raised:
                    self.router.fetch_test_replies(
                        sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<outbound@example.test>"},
                        test_email="owner@example.net", seen_uids=set(),
                    )
                diagnostics = raised.exception.diagnostics
                self.assertEqual(diagnostics["category"], category)
                self.assertEqual(diagnostics["stage_results"][stage], "FAIL")
                self.assertEqual(diagnostics["stage_results"]["imap_auth"], "PASS")
                self.assertNotIn("safe-secret", str(diagnostics))
                self.assertIn("timings_ms", diagnostics)

        StageIMAP.failure = "parse"
        with patch("app.email_connector.imaplib.IMAP4_SSL", StageIMAP), patch(
            "app.email_connector.email.message_from_bytes", side_effect=ValueError("do not expose")
        ):
            with self.assertRaises(ReplySyncStageError) as raised:
                self.router.fetch_test_replies(
                    sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<outbound@example.test>"},
                    test_email="owner@example.net", seen_uids=set(),
                )
        self.assertEqual(raised.exception.diagnostics["category"], "MESSAGE_PARSE_FAILED")
        self.assertEqual(raised.exception.diagnostics["stage_results"]["message_parse"], "FAIL")
        self.assertNotIn("do not expose", str(raised.exception.diagnostics))

    def test_all_blocking_imap_operations_are_bounded_and_stage_labelled(self) -> None:
        account_id = self._ready_reply_sync_account()
        router = AccountEmailRouter(
            self.db, self.credentials, imap_operation_timeout_seconds=0.03,
            imap_total_timeout_seconds=0.08,
        )

        class SleepingIMAP:
            stage = ""
            def __init__(self, *_args, **_kwargs):
                if self.stage == "connect":
                    import time; time.sleep(0.25)
            def login(self, *_args):
                if self.stage == "auth":
                    import time; time.sleep(0.25)
                return "OK", []
            def select(self, *_args, **_kwargs):
                if self.stage == "select":
                    import time; time.sleep(0.25)
                return "OK", [b"1"]
            def logout(self):
                return None
            def uid(self, command, *args):
                if command == "search":
                    if self.stage == "search":
                        import time; time.sleep(0.25)
                    return "OK", [b"101"]
                query = str(args[1])
                if "HEADER.FIELDS" in query:
                    if self.stage == "header":
                        import time; time.sleep(0.25)
                    return "OK", [(b"header", b"From: owner@example.net\r\nIn-Reply-To: <outbound@example.test>\r\nMessage-ID: <reply@example.net>\r\n\r\n")]
                if self.stage == "body":
                    import time; time.sleep(0.25)
                return "OK", [(b"body", b"From: owner@example.net\r\nIn-Reply-To: <outbound@example.test>\r\nMessage-ID: <reply@example.net>\r\nContent-Type: text/plain\r\n\r\nInterested")]

        expected = {
            "connect": "imap_connect", "auth": "imap_auth", "select": "mailbox_select",
            "search": "uid_search", "header": "header_fetch", "body": "message_fetch",
        }
        for blocking_stage, failed_stage in expected.items():
            with self.subTest(blocking_stage=blocking_stage), patch("app.email_connector.imaplib.IMAP4_SSL", SleepingIMAP):
                SleepingIMAP.stage = blocking_stage
                import time
                started = time.monotonic()
                with self.assertRaises(ReplySyncStageError) as raised:
                    router.fetch_test_replies(
                        sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<outbound@example.test>"},
                        test_email="owner@example.net", seen_uids=set(),
                    )
                elapsed = time.monotonic() - started
                diagnostics = raised.exception.diagnostics
                self.assertLess(elapsed, 0.5, f"{blocking_stage} must not hold the foreground request")
                self.assertEqual(diagnostics["category"], "NETWORK_TIMEOUT")
                self.assertEqual(diagnostics["stage_results"][failed_stage], "FAIL")
                self.assertNotIn("owner@example.net", diagnostics.get("reason", ""))

    def test_uidvalidity_timeout_is_checkpoint_diagnostic_and_is_bounded(self) -> None:
        account_id = self._ready_reply_sync_account()
        router = AccountEmailRouter(
            self.db, self.credentials, imap_operation_timeout_seconds=0.03,
            imap_total_timeout_seconds=0.08,
        )

        class SlowUIDValidityIMAP:
            def __init__(self, *_args, **_kwargs): pass
            def login(self, *_args): return "OK", []
            def select(self, *_args, **_kwargs): return "OK", [b"1"]
            def logout(self): return None
            def response(self, _name):
                import time; time.sleep(0.25)
                return "UIDVALIDITY", [b"1"]

        with patch("app.email_connector.imaplib.IMAP4_SSL", SlowUIDValidityIMAP):
            import time
            started = time.monotonic()
            with self.assertRaises(ReplySyncStageError) as raised:
                router.fetch_test_replies(
                    sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<outbound@example.test>"},
                    test_email="owner@example.net", seen_uids=set(),
                )
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(raised.exception.diagnostics["category"], "NETWORK_TIMEOUT")
        self.assertEqual(raised.exception.diagnostics["stage_results"]["checkpoint"], "FAIL")

    def test_uidvalidity_change_resets_uid_checkpoint_to_bounded_first_sync(self) -> None:
        account_id = self._ready_reply_sync_account()

        class UIDValidityIMAP:
            def __init__(self, *_args, **_kwargs): self.search_args = None
            def login(self, *_args): return "OK", []
            def select(self, *_args, **_kwargs): return "OK", [b"1"]
            def logout(self): return None
            def response(self, name):
                return name, [b"999"] if name == "UIDVALIDITY" else []
            def uid(self, command, *args):
                if command == "search":
                    self.search_args = args
                    return "OK", [b"101"]
                return "OK", [(b"header", b"From: unrelated@example.net\r\nMessage-ID: <unrelated@example.net>\r\n\r\n")]

        with patch("app.email_connector.imaplib.IMAP4_SSL", UIDValidityIMAP):
            result = self.router.fetch_test_replies(
                sender_account_id=account_id, campaign_id="campaign", known_message_ids={"<outbound@example.test>"},
                test_email="owner@example.net", seen_uids=set(), last_uid="200", checkpoint_uidvalidity="111",
            )
        self.assertTrue(result.checkpoint_reset)
        self.assertEqual(result.mailbox_uidvalidity, "999")
        # A UID from the old UIDVALIDITY epoch must not be searched as 201:*.
        self.assertEqual(result.stage_results["checkpoint"], "PASS")
        self.assertEqual(result.last_scanned_uid, "101")

    def test_validation_verification_and_test_send_use_the_same_gmail_smtp_opener(self) -> None:
        engine = CampaignEngine(self.db, email=self.router)
        account_id = engine.add_email_account(
            "Gmail Sender", "gmail", self.account["email_address"], self.reference,
            capabilities={"send": True, "receive": True, "reply_monitor": True},
            connection_config=self.config,
            connection_status={"send": {"ok": True}, "receive": {"ok": True}},
        )
        recipient_id = engine.add_test_recipient("Owner", "owner@example.test")
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED',verified_at=? WHERE id=?", ("2026-08-22T00:00:00+00:00", recipient_id))
        campaign_id = engine.create_campaign(CampaignConfig(
            name="Shared Gmail SMTP", customer_type="Golf Course", icp_description="Official golf courses", country="United Kingdom",
            sender_account_id=account_id, email_test_mode="TEST", test_recipient_id=recipient_id,
        ))
        diagnostics = {
            "ok": True, "host": "smtp.gmail.com", "port": 587, "security": "starttls",
            "smtp_587_connect": "PASS", "smtp_587_starttls": "PASS", "smtp_587_auth": "PASS",
            "smtp_465_connect": "NOT_TESTED", "smtp_465_tls": "NOT_TESTED", "smtp_465_auth": "NOT_TESTED",
        }
        recorder = _FakeSMTP()
        with patch.object(self.router, "_open_gmail_smtp", return_value=(recorder, diagnostics)) as opener, patch("app.email_connector.imaplib.IMAP4_SSL", _FakeIMAP):
            self.router.validate_connection(self.router._account(account_id), self.config, "both")
            self.router.send_verification_email(
                sender_account_id=account_id, recipient="owner@example.test", verification_url="http://127.0.0.1/verify",
            )
            self.router.send_email(
                sender=self.account["email_address"], recipient="owner@example.test", subject="Check", body="Plain body", live=False,
                metadata={
                    "campaign_id": campaign_id, "sender_account_id": account_id, "mode": "TEST", "test_recipient_id": recipient_id,
                    "recipient_source": "verified_test_recipient", "campaign_recipient": False, "test_only": True,
                },
            )
        self.assertEqual(opener.call_count, 3)
        self.assertTrue(all(call.args[0].get("provider") == "gmail" for call in opener.call_args_list))

    def test_tls_context_keeps_certificate_and_hostname_validation_enabled(self) -> None:
        smtp_contexts: list[object] = []
        ssl_contexts: list[object] = []

        def smtp_factory(*args, **kwargs):
            smtp_contexts.append(kwargs["context"])
            return _FakeSMTP(*args, **kwargs)

        def ssl_factory(*args, **kwargs):
            ssl_contexts.append(kwargs["context"])
            return _FakeSMTP(*args, **kwargs)

        import ssl

        class StartTLSFailureSMTP(_FakeSMTP):
            def starttls(self, **_kwargs) -> None:
                smtp_contexts.append(_kwargs["context"])
                raise ssl.SSLError("force fallback")

        with patch("app.email_connector.smtplib.SMTP", StartTLSFailureSMTP), patch("app.email_connector.smtplib.SMTP_SSL", ssl_factory), patch("app.email_connector.imaplib.IMAP4_SSL", _FakeIMAP):
            self.diagnose()
        self.assertEqual(len(smtp_contexts), 1)
        self.assertEqual(len(ssl_contexts), 1)
        for context in smtp_contexts + ssl_contexts:
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)



if __name__ == "__main__":
    unittest.main()
