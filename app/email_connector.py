"""Universal, test-only email connector registry.

The campaign workflow sees one router.  Provider-specific SMTP/IMAP settings,
capabilities and credentials stay in this module so adding a preset does not
change CampaignEngine business logic.
"""
from __future__ import annotations

import imaplib
import json
import smtplib
import ssl
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from typing import Any, Protocol

from .credential_store import CredentialStore, CredentialStoreError
from .db import Database, utc_now
from .providers import FakeEmailProvider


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
            "fake": EmailProviderPreset("fake", "Fake / Demo Email", auth_type="none", supports_oauth=False, supports_app_password=False, documentation_hint="Used only for local demos and automated tests; no network connection is created."),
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

    def send_test_email(self, **kwargs: Any) -> dict[str, Any]:
        return self.send_email(**kwargs)

    def send_email(self, *, sender: str, recipient: str, subject: str, body: str, live: bool, metadata: dict[str, Any]) -> dict[str, Any]:
        account_id = str(metadata.get("sender_account_id") or "")
        account = self._account(account_id)
        approved = str(metadata.get("approved_test_recipient") or "").strip().lower()
        if live or metadata.get("campaign_recipient") or not approved or recipient.strip().lower() != approved:
            raise EmailConnectorError("Test-only sending permits only the Campaign test recipient before any network connection.")
        if not subject.startswith("[TEST]"):
            subject = "[TEST] " + subject
        if account["provider"] == "fake":
            result = self.fake.send_email(sender=sender, recipient=recipient, subject=subject, body=body, live=False, metadata=metadata)
            return {**result, "provider": "fake", "test_only": True}
        config = _account_config(account)
        creds = self._credential(account)
        msg = EmailMessage()
        msg["From"] = formataddr((account["name"], sender))
        msg["To"] = recipient
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain="outreach-agent.local")
        msg["X-Outreach-Agent-Test-Only"] = "true"
        msg["X-Outreach-Agent-Campaign"] = str(metadata.get("campaign_id") or "")
        msg.set_content(body)
        try:
            with self._smtp(config, config.get("smtp_username") or account["email_address"], creds.get("smtp_password") or creds.get("password", "")) as client:
                client.send_message(msg)
        except (OSError, smtplib.SMTPException, CredentialStoreError) as exc:
            raise EmailConnectorError("SMTP test send failed. No production recipient was attempted.") from exc
        return {"provider_message_id": msg["Message-ID"], "status": "sent", "provider": account["provider"], "test_only": True}

    def disconnect(self) -> None:
        return None
