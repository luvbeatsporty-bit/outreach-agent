"""Stage 2A / AUD-P2-11: test-only SMTP adapter with complete exception handling."""
from __future__ import annotations

import os
import smtplib
import ssl
import uuid
from email.message import EmailMessage
from typing import Any

from ..errors import ExternalServiceError, SendOutcomeUnknownError, sanitize_message
from ..suppression import normalize_email


class TestOnlyEmailError(ExternalServiceError):
    code = "TEST_ONLY_EMAIL_ERROR"


_SMTP_ERRORS = (OSError, smtplib.SMTPException, ssl.SSLError)


class SMTPTestEmailProvider:
    """Credentialed SMTP delivery limited to the one configured campaign test inbox."""

    provider_name = "smtp_test_only"
    is_real_provider = True
    test_only = True

    def _settings(self) -> dict[str, Any]:
        host = os.getenv("SMTP_HOST", "").strip()
        username = os.getenv("SMTP_USERNAME", "").strip()
        password = os.getenv("SMTP_PASSWORD", "")
        if not host or not username or not password:
            raise TestOnlyEmailError("SMTP_HOST, SMTP_USERNAME, and SMTP_PASSWORD must be configured for SMTP test delivery.")
        if os.getenv("TEST_ONLY_MODE", "false").lower() != "true":
            raise TestOnlyEmailError("TEST_ONLY_MODE=true is required before any SMTP test email can be sent.")
        try:
            port = int(os.getenv("SMTP_PORT", "465"))
        except ValueError as exc:
            raise TestOnlyEmailError("SMTP_PORT must be an integer") from exc
        if not (1 <= port <= 65535):
            raise TestOnlyEmailError("SMTP_PORT must be between 1 and 65535")
        return {
            "host": host,
            "port": port,
            "username": username,
            "password": password,
            "security": os.getenv("SMTP_SECURITY", "ssl").strip().lower(),
        }

    def test_connection(self, account: dict[str, Any]) -> dict[str, Any]:
        cfg = self._settings()
        try:
            if cfg["security"] == "starttls":
                with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as server:
                    server.starttls(context=ssl.create_default_context())
                    server.login(cfg["username"], cfg["password"])
            else:
                with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=15, context=ssl.create_default_context()) as server:
                    server.login(cfg["username"], cfg["password"])
        except _SMTP_ERRORS as exc:
            raise TestOnlyEmailError(f"SMTP test connection failed: {sanitize_message(exc)}") from exc
        return {"ok": True, "provider": self.provider_name, "sender": account["email_address"], "test_only": True}

    def send_email(self, *, sender: str, recipient: str, subject: str, body: str, live: bool, metadata: dict[str, Any]) -> dict[str, Any]:
        approved = normalize_email(str(metadata.get("approved_test_recipient", "")))
        if not approved or normalize_email(recipient) != approved:
            raise TestOnlyEmailError("Blocked: SMTP provider only permits recipient == campaign.test_email.")
        if metadata.get("campaign_recipient"):
            raise TestOnlyEmailError("Blocked: campaign lead recipients can never be sent through the test-only provider.")
        cfg = self._settings()
        msg = EmailMessage()
        msg["From"] = sender
        msg["To"] = recipient
        msg["Subject"] = subject if subject.startswith("[TEST]") else f"[TEST] {subject}"
        msg["X-Outreach-Test-Only"] = "true"
        msg["X-Outreach-Campaign"] = str(metadata.get("campaign_id", ""))
        msg["Message-ID"] = f"<{uuid.uuid4().hex}@outreach-agent.local>"
        msg.set_content("This is a TEST campaign email. No customer outreach was sent.\n\n" + body)
        try:
            if cfg["security"] == "starttls":
                with smtplib.SMTP(cfg["host"], cfg["port"], timeout=20) as server:
                    server.starttls(context=ssl.create_default_context())
                    server.login(cfg["username"], cfg["password"])
                    server.send_message(msg)
            else:
                with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=20, context=ssl.create_default_context()) as server:
                    server.login(cfg["username"], cfg["password"])
                    server.send_message(msg)
        except _SMTP_ERRORS as exc:
            text = sanitize_message(exc)
            unknown_markers = ("timeout", "timed out", "connection reset", "broken pipe", "connection aborted", "remote disconnect")
            if isinstance(exc, (TimeoutError, ConnectionResetError, BrokenPipeError, ConnectionAbortedError)) or any(m in text.lower() for m in unknown_markers):
                raise SendOutcomeUnknownError(f"SMTP test send outcome unknown: {text}") from exc
            raise TestOnlyEmailError(f"SMTP test send failed: {text}") from exc
        return {"provider_message_id": msg["Message-ID"], "status": "sent", "provider": self.provider_name, "test_only": True}
