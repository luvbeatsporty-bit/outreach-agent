"""Universal, test-only email connector registry.

The campaign workflow sees one router.  Provider-specific SMTP/IMAP settings,
capabilities and credentials stay in this module so adding a preset does not
change CampaignEngine business logic.
"""
from __future__ import annotations

import email
import imaplib
import json
import smtplib
import ssl
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from typing import Any, Protocol

from .credential_store import CredentialStore, CredentialStoreError
from .db import Database, utc_now
from .models import InboundMessage
from .providers import FakeEmailProvider
from .suppression import normalize_email


class EmailConnectorError(RuntimeError):
    pass


@dataclass(frozen=True)
class EmailCapabilities:
    send: bool
    receive: bool
    threading: bool
    smtp: bool
    imap: bool
    oauth: bool
    app_password: bool
    test_send: bool = True
    reply_monitor: bool = True

    def to_dict(self) -> dict[str, bool]:
        return asdict(self)


@dataclass(frozen=True)
class EmailProviderPreset:
    provider_id: str
    display_name: str
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "ssl"
    imap_host: str = ""
    imap_port: int = 993
    imap_security: str = "ssl"
    auth_type: str = "app_password"
    supports_oauth: bool = False
    supports_app_password: bool = True
    supports_send: bool = True
    supports_receive: bool = True
    documentation_hint: str = "Use an app password or mail-client password supplied by your provider."

    def capabilities(self) -> EmailCapabilities:
        return EmailCapabilities(
            send=self.supports_send,
            receive=self.supports_receive,
            threading=self.supports_receive,
            smtp=bool(self.smtp_host) or self.provider_id == "generic_smtp_imap",
            imap=bool(self.imap_host) or self.provider_id == "generic_smtp_imap",
            oauth=self.supports_oauth,
            app_password=self.supports_app_password,
        )

    def public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["capabilities"] = self.capabilities().to_dict()
        return data


class EmailProviderRegistry:
    """Public, credential-free provider presets and optional suggestions."""

    def __init__(self) -> None:
        self._items = {
            "gmail": EmailProviderPreset("gmail", "Google / Gmail", "smtp.gmail.com", 465, "ssl", "imap.gmail.com", 993, "ssl", "oauth_or_app_password", True, True, documentation_hint="Google OAuth requires an owner-managed OAuth application. App-password fallback depends on the account's Google security policy."),
            "microsoft": EmailProviderPreset("microsoft", "Microsoft 365 / Outlook", "smtp.office365.com", 587, "starttls", "outlook.office365.com", 993, "ssl", "oauth_or_app_password", True, True, documentation_hint="Microsoft OAuth requires an owner-managed Microsoft Entra application. Tenant settings determine whether SMTP/IMAP client authentication is available."),
            "feishu": EmailProviderPreset("feishu", "Feishu Mail", "smtp.feishu.cn", 465, "ssl", "imap.feishu.cn", 993, "ssl", "app_password", False, True, documentation_hint="Confirm that your Feishu Mail administrator permits SMTP/IMAP and create a mail-client password before testing."),
            "icloud": EmailProviderPreset("icloud", "iCloud Mail", "smtp.mail.me.com", 587, "starttls", "imap.mail.me.com", 993, "ssl", "app_password", False, True),
            "yahoo": EmailProviderPreset("yahoo", "Yahoo Mail", "smtp.mail.yahoo.com", 465, "ssl", "imap.mail.yahoo.com", 993, "ssl", "app_password", False, True),
            "generic_smtp_imap": EmailProviderPreset("generic_smtp_imap", "Other SMTP / IMAP", "", 465, "ssl", "", 993, "ssl", "app_password", False, True, documentation_hint="Enter the SMTP and IMAP settings supplied by your mail provider. Use secure SSL or STARTTLS only."),
            "fake": EmailProviderPreset("fake", "Developer / Demo Email", auth_type="none", supports_oauth=False, supports_app_password=False, documentation_hint="Demo only. No real email is sent; used only for local demos and automated tests."),
        }
        self._domains = {
            "gmail.com": "gmail", "googlemail.com": "gmail",
            "outlook.com": "microsoft", "hotmail.com": "microsoft", "live.com": "microsoft",
            "icloud.com": "icloud", "me.com": "icloud", "mac.com": "icloud",
            "yahoo.com": "yahoo", "yahoo.co.jp": "yahoo",
        }

    def all(self) -> list[EmailProviderPreset]:
        return [self._items[key] for key in ("gmail", "microsoft", "feishu", "icloud", "yahoo", "generic_smtp_imap", "fake")]

    def get(self, provider_id: str) -> EmailProviderPreset:
        try:
            return self._items[provider_id]
        except KeyError as exc:
            raise EmailConnectorError("Select a supported email provider or Other SMTP / IMAP.") from exc

    def suggest(self, email_address: str) -> dict[str, Any]:
        domain = email_address.rsplit("@", 1)[-1].lower().strip() if "@" in email_address else ""
        provider_id = self._domains.get(domain)
        if not provider_id:
            return {"suggested_provider": None, "message": "Choose Google Workspace, Microsoft 365, Feishu Mail, or Other SMTP / IMAP. We do not guess enterprise email providers."}
        preset = self.get(provider_id)
        return {"suggested_provider": provider_id, "display_name": preset.display_name, "message": f"We think this is {preset.display_name}. You can choose a different provider."}


class EmailProvider(Protocol):
    def test_connection(self, account_id: str, kind: str = "both") -> dict[str, Any]: ...
    def send_test_email(self, **kwargs: Any) -> dict[str, Any]: ...
    def send_email(self, **kwargs: Any) -> dict[str, Any]: ...
    def get_capabilities(self, account_id: str) -> dict[str, bool]: ...
    def disconnect(self) -> None: ...


def _account_config(account: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(account.get("connection_config_json") or "{}")
    except json.JSONDecodeError as exc:
        raise EmailConnectorError("Saved email configuration is invalid.") from exc


def _capabilities(account: dict[str, Any], registry: EmailProviderRegistry) -> dict[str, bool]:
    raw = account.get("capabilities_json") or ""
    if raw:
        try:
            return dict(json.loads(raw))
        except json.JSONDecodeError:
            pass
    return registry.get(account["provider"]).capabilities().to_dict()


class AccountEmailRouter:
    """Routes test sends by saved account while blocking production sends."""

    provider_name = "universal_test_only_router"
    is_real_provider = True  # deliberately makes CampaignEngine.start() fail closed
    test_only = True

    def __init__(self, db: Database, credential_store: CredentialStore, registry: EmailProviderRegistry | None = None) -> None:
        self.db = db
        self.credentials = credential_store
        self.registry = registry or EmailProviderRegistry()
        self.fake = FakeEmailProvider()

    def _account(self, account_id: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT * FROM email_accounts WHERE id=? AND active=1", (account_id,))
        if not row:
            raise EmailConnectorError("Choose an active sender account in Campaign Execution.")
        return dict(row)

    def get_capabilities(self, account_id: str) -> dict[str, bool]:
        return _capabilities(self._account(account_id), self.registry)

    def test_connection(self, account_id: str, kind: str = "both") -> dict[str, Any]:
        account = self._account(account_id)
        if account["provider"] == "fake":
            # Fake/Demo has no network connection, but it still records the
            # completed local test so the account card reflects what the user did.
            results = {"account_id": account_id, "send": {"ok": True, "mode": "fake"}, "receive": {"ok": True, "mode": "fake"}, "threading": "SUPPORTED", "test_only": True}
            self.db.execute("UPDATE email_accounts SET connection_status_json=?,updated_at=? WHERE id=?", (json.dumps(results, sort_keys=True), utc_now(), account_id))
            return results
        config = _account_config(account)
        results: dict[str, Any] = {"account_id": account_id, "test_only": True, "threading": "SUPPORTED"}
        if kind in {"send", "both"}:
            results["send"] = self._test_smtp(account, config)
        if kind in {"receive", "both"}:
            results["receive"] = self._test_imap(account, config)
        self.db.execute("UPDATE email_accounts SET connection_status_json=?,updated_at=? WHERE id=?", (json.dumps(results, sort_keys=True), utc_now(), account_id))
        return results

    def _credential(self, account: dict[str, Any]) -> dict[str, str]:
        ref = account.get("credential_reference") or ""
        if not ref:
            raise EmailConnectorError("Connect this account with a mail-client password before testing.")
        raw = self.credentials.get(ref)
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = {"smtp_password": raw, "imap_password": raw}
        if not isinstance(value, dict):
            raise EmailConnectorError("Credential format is invalid.")
        return {str(k): str(v) for k, v in value.items()}

    @staticmethod
    def _smtp(config: dict[str, Any], username: str, password: str):
        host, port = config.get("smtp_host", ""), int(config.get("smtp_port", 465))
        security = config.get("smtp_security", "ssl")
        context = ssl.create_default_context()
        if security == "ssl":
            client = smtplib.SMTP_SSL(host, port, context=context, timeout=20)
        elif security == "starttls":
            client = smtplib.SMTP(host, port, timeout=20)
            client.ehlo(); client.starttls(context=context); client.ehlo()
        else:
            raise EmailConnectorError("SMTP must use SSL or STARTTLS.")
        client.login(username, password)
        return client

    def _test_smtp(self, account: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        if not config.get("smtp_host"):
            raise EmailConnectorError("SMTP server is required for this account.")
        creds = self._credential(account)
        try:
            with self._smtp(config, config.get("smtp_username") or account["email_address"], creds.get("smtp_password") or creds.get("password", "")):
                pass
        except (OSError, smtplib.SMTPException, CredentialStoreError) as exc:
            raise EmailConnectorError("SMTP connection or authentication failed. Check the provider settings and app password.") from exc
        return {"ok": True, "security": config.get("smtp_security", "ssl")}

    def _test_imap(self, account: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        if not config.get("imap_host"):
            raise EmailConnectorError("IMAP server is required for reply monitoring.")
        if config.get("imap_security", "ssl") != "ssl":
            raise EmailConnectorError("IMAP must use SSL for this local connector.")
        creds = self._credential(account)
        try:
            with imaplib.IMAP4_SSL(config["imap_host"], int(config.get("imap_port", 993))) as client:
                client.login(config.get("imap_username") or account["email_address"], creds.get("imap_password") or creds.get("password", ""))
                client.select(config.get("imap_folder") or "INBOX", readonly=True)
        except (OSError, imaplib.IMAP4.error, CredentialStoreError) as exc:
            raise EmailConnectorError("IMAP connection or authentication failed. Check the provider settings and app password.") from exc
        return {"ok": True, "readonly": True, "folder": config.get("imap_folder") or "INBOX"}

    @staticmethod
    def _message_text(message: Any) -> str:
        if message.is_multipart():
            for part in message.walk():
                if part.get_content_type() == "text/plain" and not part.get_filename():
                    payload = part.get_payload(decode=True) or b""
                    return payload.decode(part.get_content_charset() or "utf-8", "replace")
            return ""
        payload = message.get_payload(decode=True) or b""
        return payload.decode(message.get_content_charset() or "utf-8", "replace")

    def fetch_test_replies(self, *, sender_account_id: str, campaign_id: str, known_message_ids: set[str], test_email: str, seen_uids: set[str]) -> list[InboundMessage]:
        """Read only explicitly threaded replies from this saved account.

        IMAP searches are constrained by `In-Reply-To` / `References` before a
        full RFC822 message is fetched. This avoids collecting arbitrary inbox
        mail and keeps message matching tied to an audit-able Test send.
        """
        account = self._account(sender_account_id)
        if account["provider"] == "fake":
            return []
        capabilities = _capabilities(account, self.registry)
        if not capabilities.get("receive", False) or not capabilities.get("reply_monitor", False):
            raise EmailConnectorError("This sender can send tests, but reply monitoring is not available.")
        try:
            status = json.loads(account.get("connection_status_json") or "{}")
        except json.JSONDecodeError:
            status = {}
        if not status.get("receive", {}).get("ok"):
            raise EmailConnectorError("Test Connection must confirm Receive before monitoring Test replies.")
        config, creds = _account_config(account), self._credential(account)
        if config.get("imap_security", "ssl") != "ssl":
            raise EmailConnectorError("IMAP must use SSL for read-only Test reply monitoring.")
        if not known_message_ids:
            return []
        selected: set[bytes] = set()
        try:
            with imaplib.IMAP4_SSL(config["imap_host"], int(config.get("imap_port", 993))) as client:
                client.login(config.get("imap_username") or account["email_address"], creds.get("imap_password") or creds.get("password", ""))
                client.select(config.get("imap_folder") or "INBOX", readonly=True)
                for message_id in known_message_ids:
                    for header in ("In-Reply-To", "References"):
                        status_code, data = client.uid("search", None, "HEADER", header, message_id)
                        if status_code == "OK" and data and data[0]:
                            selected.update(data[0].split())
                messages: list[InboundMessage] = []
                for uid_b in selected:
                    uid = uid_b.decode("ascii", "ignore")
                    if not uid or uid in seen_uids:
                        continue
                    status_code, raw = client.uid("fetch", uid, "(RFC822)")
                    if status_code != "OK" or not raw or not raw[0]:
                        continue
                    message = email.message_from_bytes(raw[0][1])
                    references = " ".join([message.get("In-Reply-To", ""), message.get("References", "")])
                    sender = normalize_email(parseaddr(message.get("From", ""))[1])
                    # Header search can be fuzzy across providers; exact local
                    # checks complete the thread + participant validation.
                    if sender != normalize_email(test_email) or not any(mid and mid in references for mid in known_message_ids):
                        continue
                    messages.append(InboundMessage(
                        message_id=message.get("Message-ID", f"imap-{campaign_id}-{uid}").strip(),
                        sender_email=sender, subject=message.get("Subject", ""), body=self._message_text(message),
                        headers={"In-Reply-To": message.get("In-Reply-To", ""), "References": message.get("References", ""), "X-Provider-UID": uid},
                    ))
        except (OSError, imaplib.IMAP4.error, CredentialStoreError) as exc:
            raise EmailConnectorError("Read-only IMAP test reply monitoring failed.") from exc
        return messages

    def _send_ready(self, account: dict[str, Any]) -> None:
        capabilities = _capabilities(account, self.registry)
        if not capabilities.get("send", False):
            raise EmailConnectorError("This sender account does not have Send capability.")
        try:
            status = json.loads(account.get("connection_status_json") or "{}")
        except json.JSONDecodeError:
            status = {}
        if not status.get("send", {}).get("ok"):
            raise EmailConnectorError("Test Connection must confirm Send before a real Test Email can be sent.")

    def _verified_recipient(self, campaign_id: str, recipient_id: str, recipient: str) -> dict[str, Any]:
        campaign = self.db.fetchone("SELECT config_json,live_send FROM campaigns WHERE id=?", (campaign_id,))
        if not campaign or bool(campaign["live_send"]):
            raise EmailConnectorError("Production sending is disabled; Test Mode requires a non-production campaign.")
        try:
            config = json.loads(campaign["config_json"] or "{}")
        except json.JSONDecodeError as exc:
            raise EmailConnectorError("Campaign test configuration is invalid.") from exc
        if str(config.get("test_recipient_id") or "") != recipient_id:
            raise EmailConnectorError("Blocked: recipient is not the Campaign's configured Test Recipient.")
        row = self.db.fetchone("SELECT * FROM test_recipients WHERE id=? AND active=1", (recipient_id,))
        if not row or row["verification_status"] != "VERIFIED":
            raise EmailConnectorError("Blocked: Test Recipient must be active and verified.")
        if str(row["email_address"]).strip().lower() != recipient.strip().lower():
            raise EmailConnectorError("Blocked: recipient must exactly match the verified Test Recipient.")
        return dict(row)

    def send_verification_email(self, *, sender_account_id: str, recipient: str, verification_url: str) -> dict[str, Any]:
        """Send only a fixed ownership-verification message, never outreach content."""
        account = self._account(sender_account_id)
        recipient = recipient.strip().lower()
        if not recipient or "@" not in recipient:
            raise EmailConnectorError("Enter a valid Test Recipient email address.")
        subject = "Verify this test email address"
        body = ("You requested to use this email address as a Test Recipient in Outreach Agent.\n\n"
                f"Verify ownership: {verification_url}\n\n"
                "This is an ownership-verification message, not a sales email. If you did not request it, ignore it.")
        if account["provider"] == "fake":
            return {"provider_message_id": make_msgid(domain="outreach-agent.local"), "status": "demo_sent", "provider": "fake", "mode": "DEMO"}
        self._send_ready(account)
        config, creds = _account_config(account), self._credential(account)
        msg = EmailMessage(); msg["From"] = formataddr((account["name"], account["email_address"])); msg["To"] = recipient
        msg["Subject"] = subject; msg["Message-ID"] = make_msgid(domain="outreach-agent.local")
        msg["X-Outreach-Agent-Mode"] = "verification"; msg.set_content(body)
        try:
            with self._smtp(config, config.get("smtp_username") or account["email_address"], creds.get("smtp_password") or creds.get("password", "")) as client:
                client.send_message(msg)
        except (OSError, smtplib.SMTPException, CredentialStoreError) as exc:
            raise EmailConnectorError("Verification email could not be sent. No outreach email was attempted.") from exc
        return {"provider_message_id": msg["Message-ID"], "status": "sent", "provider": account["provider"], "mode": "VERIFICATION"}

    def send_test_email(self, **kwargs: Any) -> dict[str, Any]:
        return self.send_email(**kwargs)

    def send_email(self, *, sender: str, recipient: str, subject: str, body: str, live: bool, metadata: dict[str, Any]) -> dict[str, Any]:
        account_id = str(metadata.get("sender_account_id") or "")
        account = self._account(account_id)
        mode = str(metadata.get("mode") or "").upper()
        if live:
            raise EmailConnectorError("Production email sending is disabled.")
        if account["provider"] == "fake":
            if mode != "DEMO" or not recipient.strip().lower().endswith(".test"):
                raise EmailConnectorError("Developer / Demo Email may send only Demo Mode messages to .test addresses.")
            result = self.fake.send_email(sender=sender, recipient=recipient, subject=subject, body=body, live=False, metadata=metadata)
            return {**result, "provider": "fake", "test_only": True, "mode": "DEMO"}
        if (mode != "TEST" or metadata.get("campaign_recipient") or metadata.get("recipient_source") != "verified_test_recipient"
                or not metadata.get("test_recipient_id") or not metadata.get("campaign_id")):
            raise EmailConnectorError("Test-only sending is blocked: real Test Mode requires an exact verified Test Recipient resource.")
        verified = self._verified_recipient(str(metadata["campaign_id"]), str(metadata["test_recipient_id"]), recipient)
        self._send_ready(account)
        if not subject.startswith("[TEST]"):
            subject = "[TEST] " + subject
        config, creds = _account_config(account), self._credential(account)
        msg = EmailMessage(); msg["From"] = formataddr((account["name"], sender)); msg["To"] = verified["email_address"]
        msg["Subject"] = subject; msg["Message-ID"] = make_msgid(domain="outreach-agent.local")
        msg["X-Outreach-Agent-Mode"] = "test"; msg["X-Outreach-Agent-Test-Only"] = "true"; msg["X-Outreach-Agent-Campaign"] = str(metadata.get("campaign_id") or "")
        msg.set_content("This is a TEST campaign email. No customer outreach was sent.\n\n" + body)
        try:
            with self._smtp(config, config.get("smtp_username") or account["email_address"], creds.get("smtp_password") or creds.get("password", "")) as client:
                client.send_message(msg)
        except (OSError, smtplib.SMTPException, CredentialStoreError) as exc:
            raise EmailConnectorError("SMTP test send failed. No production recipient was attempted.") from exc
        return {"provider_message_id": msg["Message-ID"], "status": "sent", "provider": account["provider"], "test_only": True, "mode": "TEST"}

    def disconnect(self) -> None:
        return None
