"""Stage 2A / AUD-P2-11: test-only IMAP adapter with timeout and IMAP error handling."""
from __future__ import annotations

import email
import imaplib
import os
from email.message import Message
from email.utils import parseaddr
from typing import Any

from ..errors import ExternalServiceError, sanitize_message
from ..models import InboundMessage
from ..suppression import normalize_email

IMAP_TIMEOUT = int(os.getenv("OUTREACH_IMAP_TIMEOUT", "20"))
_IMAP_ERRORS = (OSError, imaplib.IMAP4.error)


class InboxMonitorError(ExternalServiceError):
    code = "INBOX_MONITOR_ERROR"


class IMAPTestInboxProvider:
    """Read-only IMAP monitor for replies to this application's test messages."""

    provider_name = "imap_test_only"
    is_real_provider = True
    test_only = True

    def _settings(self) -> dict[str, Any]:
        host = os.getenv("IMAP_HOST", "").strip()
        username = os.getenv("IMAP_USERNAME", "").strip()
        password = os.getenv("IMAP_PASSWORD", "")
        if not host or not username or not password:
            raise InboxMonitorError("IMAP_HOST, IMAP_USERNAME, and IMAP_PASSWORD are required for test inbox monitoring.")
        if os.getenv("TEST_ONLY_MODE", "false").lower() != "true":
            raise InboxMonitorError("TEST_ONLY_MODE=true is required before IMAP monitoring.")
        try:
            port = int(os.getenv("IMAP_PORT", "993"))
        except ValueError as exc:
            raise InboxMonitorError("IMAP_PORT must be an integer") from exc
        return {"host": host, "port": port, "username": username, "password": password, "folder": os.getenv("IMAP_FOLDER", "INBOX")}

    def test_connection(self) -> dict[str, Any]:
        cfg = self._settings()
        try:
            with imaplib.IMAP4_SSL(cfg["host"], cfg["port"], timeout=IMAP_TIMEOUT) as client:
                client.login(cfg["username"], cfg["password"])
                client.select(cfg["folder"], readonly=True)
        except _IMAP_ERRORS as exc:
            raise InboxMonitorError(f"IMAP test connection failed: {sanitize_message(exc)}") from exc
        return {"ok": True, "provider": self.provider_name, "test_only": True}

    @staticmethod
    def _text(msg: Message) -> str:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/plain" and not part.get_filename():
                    payload = part.get_payload(decode=True)
                    return (payload or b"").decode(part.get_content_charset() or "utf-8", "replace")
            return ""
        payload = msg.get_payload(decode=True)
        return (payload or b"").decode(msg.get_content_charset() or "utf-8", "replace")

    @staticmethod
    def belongs_to_campaign(msg: Message, *, known_message_ids: set[str], test_email: str) -> bool:
        references = " ".join([msg.get("In-Reply-To", ""), msg.get("References", "")])
        if any(mid and mid in references for mid in known_message_ids):
            return True
        recipients = " ".join([msg.get("To", ""), msg.get("Cc", "")]).lower()
        return bool(test_email and normalize_email(test_email) in recipients)

    def fetch_campaign_replies(self, *, campaign_id: str, known_message_ids: set[str], test_email: str, seen_uids: set[str]) -> list[InboundMessage]:
        cfg = self._settings()
        out: list[InboundMessage] = []
        try:
            with imaplib.IMAP4_SSL(cfg["host"], cfg["port"], timeout=IMAP_TIMEOUT) as client:
                client.login(cfg["username"], cfg["password"])
                status, _ = client.select(cfg["folder"], readonly=True)
                if status != "OK":
                    raise InboxMonitorError("IMAP could not select the configured test folder.")
                status, data = client.uid("search", None, "ALL")
                if status != "OK" or not data:
                    raise InboxMonitorError("IMAP could not search the configured test folder.")
                for uid_b in data[0].split():
                    uid = uid_b.decode("ascii", "ignore")
                    if uid in seen_uids:
                        continue
                    status, raw = client.uid("fetch", uid, "(RFC822)")
                    if status != "OK" or not raw or not raw[0]:
                        continue
                    msg = email.message_from_bytes(raw[0][1])
                    if not self.belongs_to_campaign(msg, known_message_ids=known_message_ids, test_email=test_email):
                        continue
                    sender = normalize_email(parseaddr(msg.get("From", ""))[1])
                    message_id = msg.get("Message-ID", f"imap-{campaign_id}-{uid}").strip()
                    out.append(InboundMessage(message_id=message_id, sender_email=sender, subject=msg.get("Subject", ""), body=self._text(msg), headers={"In-Reply-To": msg.get("In-Reply-To", ""), "References": msg.get("References", ""), "X-Provider-UID": uid}))
        except _IMAP_ERRORS as exc:
            raise InboxMonitorError(f"IMAP test monitor failed: {sanitize_message(exc)}") from exc
        return out
