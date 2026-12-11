from __future__ import annotations

import base64
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.email_connector import AccountEmailRouter, EmailConnectorError
from app.google_oauth import (GOOGLE_OAUTH_CONFIGURATION_MESSAGE, GoogleOAuthClient,
                               GoogleOAuthError, GoogleOAuthSettings, LoopbackOAuthListener)
from app.web import LocalWebApp, SafeWSGIRequestHandler, WebResponse


class _Loopback:
    def __init__(self, callback, redirect_uri: str) -> None:
        self.callback = callback
        self.redirect_uri = redirect_uri
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _SMTP:
    def __init__(self) -> None:
        self.commands: list[tuple[str, str]] = []

    def docmd(self, command: str, argument: str):
        self.commands.append((command, argument))
        return 235, b"2.7.0 Accepted"


class _IMAP:
    def __init__(self) -> None:
        self.mechanism = ""
        self.payload = b""

    def authenticate(self, mechanism: str, callback):
        self.mechanism = mechanism
        self.payload = callback(b"")
        return "OK", [b"authenticated"]


class GoogleOAuthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "google-oauth.sqlite3")
        self.credentials = MemoryCredentialStore()
        self.calls: list[tuple[str, str, dict[str, str] | None, dict[str, str] | None]] = []
        self.profile_email = "owner@workspace.example"
        self.refresh_error = False
        self._next_loopback_port = 48100
        self.listeners: list[_Loopback] = []

        def transport(url: str, method: str, form: dict[str, str] | None, headers: dict[str, str] | None):
            self.calls.append((url, method, form, headers))
            if url.endswith("/token"):
                if form and form.get("grant_type") == "refresh_token":
                    if self.refresh_error:
                        raise GoogleOAuthError("invalid_grant")
                    return {"access_token": "rotated-access-token", "expires_in": 3600, "token_type": "Bearer"}
                return {
                    "access_token": "callback-access-token",
                    "refresh_token": "callback-refresh-token",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
            return {"email": self.profile_email, "email_verified": True}

        # Desktop client: no confidential client_secret and no fixed dashboard
        # callback. Each authorization starts a unique local loopback URI.
        self.oauth = GoogleOAuthClient(
            GoogleOAuthSettings(client_id="google-desktop-client-id", client_secret="", redirect_uri="", client_type="desktop"),
            transport=transport,
        )

        def listener_factory(callback):
            port = self._next_loopback_port
            self._next_loopback_port += 1
            listener = _Loopback(callback, f"http://127.0.0.1:{port}")
            self.listeners.append(listener)
            return listener

        self.web = LocalWebApp(
            self.db, credential_store=self.credentials, google_oauth=self.oauth,
            google_oauth_listener_factory=listener_factory,
        )

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def start(self) -> tuple[str, str, str]:
        response = self.web.handle("POST", "/settings/email-accounts/google/connect")
        self.assertEqual(response.status, 303)
        self.assertTrue(response.headers)
        parsed = urlparse(response.headers["Location"])
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "accounts.google.com")
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["access_type"], ["offline"])
        self.assertEqual(query["prompt"], ["consent"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["client_id"], ["google-desktop-client-id"])
        scopes = set(query["scope"][0].split())
        self.assertEqual(scopes, {"openid", "email", "https://mail.google.com/"})
        redirect = query["redirect_uri"][0]
        self.assertRegex(redirect, r"^http://127\.0\.0\.1:[0-9]+$")
        return query["state"][0], query["code_challenge"][0], redirect

    def callback(self, state: str, *, code: str = "authorization-code-secret"):
        return self.web.handle("GET", f"/settings/email-accounts/google/callback?state={state}&code={code}")

    def test_configured_oauth_backend_is_hidden_from_the_current_app_password_ui(self):
        page = self.web.handle("GET", "/settings").body
        self.assertIn("Connect Gmail", page)
        self.assertIn("Google App Password", page)
        self.assertNotIn('formaction="/settings/email-accounts/google/connect"', page)
        self.assertNotIn("Connect with Google", page)
        self.assertNotIn("Advanced: Use a Google App Password instead", page)
        self.assertNotIn("OWNER_SETUP_REQUIRED", page)
        self.assertNotIn("Set the Google OAuth environment variables", page)

    def test_missing_oauth_configuration_is_hidden_from_ui_but_oauth_route_remains_fail_closed(self):
        disabled = LocalWebApp(
            self.db,
            credential_store=self.credentials,
            google_oauth=GoogleOAuthClient(GoogleOAuthSettings()),
        )
        try:
            page = disabled.handle("GET", "/settings").body
            self.assertIn("Connect Gmail", page)
            self.assertNotIn(GOOGLE_OAUTH_CONFIGURATION_MESSAGE, page)
            self.assertNotIn("OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE", page)
            blocked = disabled.handle("POST", "/settings/email-accounts/google/connect")
            self.assertEqual(blocked.status, 400)
            self.assertIn(GOOGLE_OAUTH_CONFIGURATION_MESSAGE, blocked.body)
        finally:
            disabled.close()

    def test_loopback_callback_displays_terminal_success_copy_for_relative_settings_redirect(self):
        body = LoopbackOAuthListener.terminal_callback_message(
            "/settings?notice=Google+account+connected+securely#email-accounts"
        )
        self.assertIn("Google account connected successfully", body)
        self.assertNotIn("state", body)
        self.assertNotIn("code", body)

    def test_desktop_authorization_url_uses_ephemeral_loopback_pkce_state_and_required_scopes(self):
        state, challenge, redirect = self.start()
        row = self.db.fetchone("SELECT * FROM google_oauth_sessions")
        self.assertIsNotNone(row)
        self.assertEqual(row["state_hash"], self.oauth.state_hash(state))
        self.assertEqual(row["redirect_uri"], redirect)
        self.assertNotEqual(row["state_hash"], state)
        self.assertTrue(row["verifier_reference"].startswith("memory:google-oauth-pkce-"))
        verifier = self.credentials.get(row["verifier_reference"])
        self.assertEqual(self.oauth.code_challenge(verifier), challenge)
        self.assertNotIn(state.encode(), Path(self.db.path).read_bytes())
        self.assertNotIn(verifier.encode(), Path(self.db.path).read_bytes())
        self.assertTrue(self.listeners[-1].redirect_uri == redirect)

    def test_timeout_cleanup_discards_listener_session_and_secure_pkce_verifier_without_a_callback(self):
        state, _, _ = self.start()
        row = self.db.fetchone("SELECT verifier_reference FROM google_oauth_sessions")
        self.assertIsNotNone(row)
        self.web._expire_google_oauth_session(self.oauth.state_hash(state))
        self.assertIsNone(self.db.fetchone("SELECT * FROM google_oauth_sessions"))
        self.assertNotIn(row["verifier_reference"], self.credentials.values)
        self.assertTrue(self.listeners[-1].closed)

    def test_callback_connects_verified_gmail_and_keeps_token_material_out_of_sqlite(self):
        state, _, redirect = self.start()
        result = self.callback(state)
        self.assertEqual(result.status, 303)
        self.assertIn("Google+account+connected+securely", result.headers["Location"])
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address='owner@workspace.example'")
        self.assertIsNotNone(account)
        config = json.loads(account["connection_config_json"])
        self.assertEqual(account["provider"], "gmail")
        self.assertEqual(config["auth_method"], "google_oauth")
        self.assertEqual(config["oauth_provider"], "google")
        token = json.loads(self.credentials.get(account["credential_reference"]))
        self.assertEqual(token["access_token"], "callback-access-token")
        exchange = next(form for url, _, form, _ in self.calls if url.endswith("/token") and form and form.get("grant_type") == "authorization_code")
        self.assertEqual(exchange["redirect_uri"], redirect)
        self.assertNotIn("client_secret", exchange)
        database_bytes = Path(self.db.path).read_bytes()
        for secret in ("authorization-code-secret", "callback-access-token", "callback-refresh-token", state):
            self.assertNotIn(secret.encode(), database_bytes)
        self.assertIsNone(self.db.fetchone("SELECT * FROM google_oauth_sessions"))
        self.assertTrue(self.listeners[0].closed)
        settings = self.web.handle("GET", "/settings").body
        self.assertIn("owner@workspace.example", settings)
        self.assertIn("Google-connected account", settings)
        self.assertNotIn("Google OAuth", settings)
        # OAuth remains a preserved future backend, but this current
        # Gmail-only product does not project an untested account to a ready
        # Test-sender choice. SMTP validation is the required sending evidence.
        self.assertNotIn(f'value="{account["id"]}"', settings)
        self.assertIn("Needs sending connection", settings)

    def test_state_replay_cancellation_missing_code_and_expiry_fail_closed_without_orphans(self):
        state, _, _ = self.start()
        first = self.callback(state, code="one-time-code")
        self.assertEqual(first.status, 303)
        replay = self.callback(state, code="one-time-code")
        self.assertEqual(replay.status, 303)
        self.assertIn("expired+or+was+already+used", replay.headers["Location"])

        cancellation, _, _ = self.start()
        pending = self.db.fetchone("SELECT verifier_reference FROM google_oauth_sessions")
        cancelled = self.web.handle("GET", f"/settings/email-accounts/google/callback?state={cancellation}&error=access_denied")
        self.assertEqual(cancelled.status, 303)
        self.assertIn("Google+connection+was+cancelled", cancelled.headers["Location"])
        self.assertNotIn(pending["verifier_reference"], self.credentials.values)

        missing_state = self.web.handle("GET", "/settings/email-accounts/google/callback?code=no-state")
        self.assertEqual(missing_state.status, 303)
        self.assertIn("could+not+be+completed", missing_state.headers["Location"])

        expired, _, _ = self.start()
        row = self.db.fetchone("SELECT verifier_reference FROM google_oauth_sessions")
        self.db.execute("UPDATE google_oauth_sessions SET expires_at=?", ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),))
        expired_response = self.callback(expired, code="expired-code")
        self.assertEqual(expired_response.status, 303)
        self.assertIn("expired+or+was+already+used", expired_response.headers["Location"])
        self.assertIsNone(self.db.fetchone("SELECT * FROM google_oauth_sessions"))
        self.assertNotIn(row["verifier_reference"], self.credentials.values)

    def test_duplicate_reconnect_updates_in_place_and_two_accounts_are_isolated(self):
        state, _, _ = self.start()
        self.assertEqual(self.callback(state).status, 303)
        first = self.db.fetchone("SELECT id,credential_reference FROM email_accounts WHERE email_address=?", (self.profile_email,))
        old_ref = first["credential_reference"]

        state, _, _ = self.start()
        reconnected = self.callback(state, code="replacement-code")
        self.assertIn("reconnected+securely", reconnected.headers["Location"])
        same = self.db.fetchone("SELECT id,credential_reference FROM email_accounts WHERE email_address=?", (self.profile_email,))
        self.assertEqual(same["id"], first["id"])
        self.assertNotEqual(same["credential_reference"], old_ref)
        self.assertNotIn(old_ref, self.credentials.values)
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM email_accounts WHERE deleted_at IS NULL")["n"], 1)

        self.profile_email = "other@workspace.example"
        state, _, _ = self.start()
        self.assertEqual(self.callback(state, code="other-code").status, 303)
        accounts = self.db.fetchall("SELECT email_address,credential_reference FROM email_accounts WHERE deleted_at IS NULL ORDER BY email_address")
        self.assertEqual([row["email_address"] for row in accounts], ["other@workspace.example", "owner@workspace.example"])
        self.assertNotEqual(accounts[0]["credential_reference"], accounts[1]["credential_reference"])

    def test_google_app_password_is_primary_connection_flow(self):
        self.web.engine.email.validate_connection = lambda account, config, kind="both": {"send": {"ok": True}, "receive": {"ok": True}, "threading": "SUPPORTED", "test_only": True}
        saved = self.web.handle("POST", "/settings/email-accounts", {
            "name": "Fallback", "provider": "gmail", "email_address": "fallback@gmail.example",
            "auth_mode": "secure_store", "mail_password": "google-app-password",
        })
        self.assertEqual(saved.status, 303)
        account = self.db.fetchone("SELECT * FROM email_accounts WHERE email_address='fallback@gmail.example'")
        self.assertEqual(json.loads(account["connection_config_json"])["auth_method"], "app_password")
        self.assertEqual(json.loads(self.credentials.get(account["credential_reference"]))["smtp_password"], "google-app-password")
        self.assertNotIn(b"google-app-password", Path(self.db.path).read_bytes())

    def test_xoauth2_refresh_rotation_and_revoked_consent_never_falls_back_to_password(self):
        initial = json.dumps({
            "access_token": "expired-access-token", "refresh_token": "refresh-token-only-in-secure-store",
            "expires_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(), "token_type": "Bearer",
        })
        old_ref = self.credentials.put(initial, label="google-oauth")
        account_id = self.web.engine.add_email_account(
            "Google Sender", "gmail", "sender@workspace.example", old_ref,
            connection_config={
                "smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl",
                "smtp_username": "sender@workspace.example", "imap_host": "imap.gmail.com", "imap_port": 993,
                "imap_security": "ssl", "imap_username": "sender@workspace.example", "imap_folder": "INBOX",
                "auth_method": "google_oauth", "oauth_provider": "google",
            },
        )
        router = AccountEmailRouter(self.db, self.credentials, google_oauth=self.oauth)
        account = router._account(account_id)
        config = json.loads(account["connection_config_json"])
        smtp = _SMTP()
        router._authenticate_smtp(smtp, account, config, router._credential(account))
        self.assertEqual(smtp.commands[0][0], "AUTH")
        self.assertTrue(smtp.commands[0][1].startswith("XOAUTH2 "))
        smtp_payload = base64.b64decode(smtp.commands[0][1].split(" ", 1)[1]).decode()
        self.assertIn("auth=Bearer rotated-access-token", smtp_payload)
        rotated_ref = self.db.fetchone("SELECT credential_reference FROM email_accounts WHERE id=?", (account_id,))["credential_reference"]
        self.assertNotEqual(rotated_ref, old_ref)
        self.assertNotIn(old_ref, self.credentials.values)
        refreshed_account = router._account(account_id)
        imap = _IMAP()
        router._authenticate_imap(imap, refreshed_account, config, router._credential(refreshed_account))
        self.assertEqual(imap.mechanism, "XOAUTH2")
        self.assertIn(b"auth=Bearer rotated-access-token", imap.payload)
        database_bytes = Path(self.db.path).read_bytes()
        for secret in ("expired-access-token", "refresh-token-only-in-secure-store", "rotated-access-token"):
            self.assertNotIn(secret.encode(), database_bytes)

        self.refresh_error = True
        token = json.loads(self.credentials.get(rotated_ref))
        token["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        self.credentials.values[rotated_ref] = json.dumps(token)
        with self.assertRaisesRegex(EmailConnectorError, "Reconnect this Google account"):
            router._authenticate_smtp(_SMTP(), router._account(account_id), config, router._credential(router._account(account_id)))

    def test_disconnect_deletes_secure_token_without_erasing_history_and_oauth_never_changes_production(self):
        before = self.db.fetchall("SELECT * FROM app_settings WHERE key LIKE 'production%' OR key LIKE 'pilot%'")
        state, _, _ = self.start()
        self.assertEqual(self.callback(state).status, 303)
        after_connect = self.db.fetchall("SELECT * FROM app_settings WHERE key LIKE 'production%' OR key LIKE 'pilot%'")
        self.assertEqual([tuple(row) for row in before], [tuple(row) for row in after_connect])
        account = self.db.fetchone("SELECT id,credential_reference FROM email_accounts WHERE email_address=?", (self.profile_email,))
        token_ref = account["credential_reference"]
        deleted = self.web.handle("POST", f"/settings/email-accounts/{account['id']}/delete")
        self.assertEqual(deleted.status, 303)
        self.assertNotIn(token_ref, self.credentials.values)
        deleted_account = self.db.fetchone("SELECT active,deleted_at FROM email_accounts WHERE id=?", (account["id"],))
        self.assertEqual(deleted_account["active"], 0)
        self.assertIsNotNone(deleted_account["deleted_at"])
        after_delete = self.db.fetchall("SELECT * FROM app_settings WHERE key LIKE 'production%' OR key LIKE 'pilot%'")
        self.assertEqual([tuple(row) for row in before], [tuple(row) for row in after_delete])

    def test_callback_access_logs_redact_code_state_and_token_values(self):
        handler = object.__new__(SafeWSGIRequestHandler)
        handler.path = "/settings/email-accounts/google/callback?state=raw-state&code=raw-code&access_token=raw-token"
        handler.log_message = Mock()
        handler.log_request(303, 0)
        emitted = " ".join(str(part) for part in handler.log_message.call_args.args)
        self.assertIn("/settings/email-accounts/google/callback", emitted)
        self.assertNotIn("raw-state", emitted)
        self.assertNotIn("raw-code", emitted)
        self.assertNotIn("raw-token", emitted)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
