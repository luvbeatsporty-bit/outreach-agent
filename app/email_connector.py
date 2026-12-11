"""Universal local email connector registry.

The campaign workflow sees one router.  Provider-specific SMTP/IMAP settings,
capabilities and credentials stay in this module so adding a preset does not
change CampaignEngine business logic.
"""
from __future__ import annotations

import base64
import email
import imaplib
import json
import logging
import re
import smtplib
import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from dataclasses import asdict, dataclass
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formataddr, make_msgid, parseaddr
from html.parser import HTMLParser
from html import unescape
from typing import Any, Callable, Protocol

from .credential_store import CredentialStore, CredentialStoreError
from .db import Database, utc_now
from .google_oauth import GoogleOAuthClient, GoogleOAuthError
from .models import InboundMessage
from .rich_email import compose_inline_email
from .providers import FakeEmailProvider
from .suppression import normalize_email


class EmailConnectorError(RuntimeError):
    pass


# A manual reply sync is a foreground action, not a mailbox migration.  Keep
# its network work small enough that the local Web UI can always return a
# useful result instead of waiting on a large Gmail mailbox.
IMAP_REPLY_SYNC_TIMEOUT_SECONDS = 8
# A manual button click must return even if an IMAP implementation ignores its
# socket timeout. The scan shares one absolute budget across connect/auth/select,
# UID search, and bounded header/body fetches.
IMAP_REPLY_SYNC_TOTAL_TIMEOUT_SECONDS = 8
IMAP_REPLY_SYNC_BATCH_SIZE = 50
IMAP_REPLY_FIRST_SYNC_LOOKBACK_DAYS = 30
_LOG = logging.getLogger(__name__)


class ReplyFetchResult(list):
    """List-compatible, bounded IMAP scan result with safe stage diagnostics."""

    def __init__(self, messages=(), *, last_scanned_uid: str | None = None,
                 mailbox_uidvalidity: str | None = None, checkpoint_reset: bool = False,
                 scanned_headers: int = 0, matched_threads: int = 0,
                 full_message_fetches: int = 0, timings_ms: dict[str, int] | None = None,
                 stage_results: dict[str, str] | None = None):
        super().__init__(messages)
        self.last_scanned_uid = last_scanned_uid
        self.mailbox_uidvalidity = mailbox_uidvalidity
        self.checkpoint_reset = checkpoint_reset
        self.scanned_headers = scanned_headers
        self.matched_threads = matched_threads
        self.full_message_fetches = full_message_fetches
        self.timings_ms = timings_ms or {}
        self.stage_results = stage_results or {}


_CONNECTION_LABELS = (
    ("smtp_587_connect", "SMTP 587 connection"),
    ("smtp_587_starttls", "SMTP 587 STARTTLS"),
    ("smtp_587_auth", "SMTP 587 authentication"),
    ("smtp_465_connect", "SMTP 465 SSL fallback connection"),
    ("smtp_465_tls", "SMTP 465 SSL fallback TLS"),
    ("smtp_465_auth", "SMTP 465 SSL fallback authentication"),
    ("imap_connect", "IMAP connection"),
    ("imap_ssl", "IMAP SSL"),
    ("imap_auth", "IMAP authentication"),
)


class ConnectionStageError(EmailConnectorError):
    """A safe, structured failure from one Gmail connection stage."""

    def __init__(self, diagnostics: dict[str, Any]):
        self.diagnostics = diagnostics
        super().__init__(str(diagnostics.get("reason") or "Email connection failed."))


class ReplySyncStageError(EmailConnectorError):
    """A safe, stage-labelled failure from a real mailbox scan."""

    def __init__(self, diagnostics: dict[str, Any]):
        self.diagnostics = diagnostics
        super().__init__(str(diagnostics.get("reason") or "Reply sync could not complete."))


class ConnectionValidationError(EmailConnectorError):
    """Aggregated SMTP/IMAP diagnostics safe for the Web UI."""

    def __init__(self, diagnostics: dict[str, Any]):
        self.diagnostics = diagnostics
        super().__init__(format_connection_diagnostics(diagnostics))


def format_connection_diagnostics(diagnostics: dict[str, Any]) -> str:
    """Render stage-level results without exception text or credential data."""
    lines = ["Gmail connection failed."]
    for key, label in _CONNECTION_LABELS:
        value = str(diagnostics.get(key) or "NOT_TESTED")
        lines.append(f"{label}: {value}")
    reason = str(diagnostics.get("reason") or "")
    category = str(diagnostics.get("category") or "")
    if reason:
        lines.append(f"Reason: {reason}")
    if category:
        lines.append(f"Diagnostic code: {category}")
    return "\n".join(lines)


def _network_category(exc: BaseException, prefix: str) -> tuple[str, str]:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "NETWORK_TIMEOUT", f"The {prefix} connection timed out."
    if isinstance(exc, socket.gaierror):
        return "DNS_FAILED", f"The {prefix} server address could not be resolved."
    return f"{prefix.upper()}_CONNECT_FAILED", f"Could not establish a secure connection to the {prefix} server."


def _bounded_imap_call(operation: Callable[[], Any], *, timeout_seconds: float) -> Any:
    """Bound one potentially blocking IMAP operation without exposing internals.

    ``imaplib`` normally honors a socket timeout, but a foreground Web request
    must also return when a library/socket implementation ignores it. The
    worker is daemonized; callers close the associated client on timeout where
    one exists. No exception text, credentials, or IMAP response is surfaced.
    """
    result: dict[str, Any] = {}
    finished = threading.Event()

    def invoke() -> None:
        try:
            result["value"] = operation()
        except BaseException as exc:  # re-raise in the request thread
            result["error"] = exc
        finally:
            finished.set()

    worker = threading.Thread(target=invoke, name="outreach-imap-operation", daemon=True)
    worker.start()
    if not finished.wait(max(0.001, float(timeout_seconds))):
        raise TimeoutError("IMAP operation timed out")
    if "error" in result:
        raise result["error"]
    return result.get("value")


# Product exposure is intentionally narrower than the reusable connector
# registry.  The registry keeps future providers and test transports available
# to the backend, while the current user-facing product is Gmail-only.
SUPPORTED_USER_EMAIL_PROVIDERS = frozenset({"gmail"})


def is_user_supported_email_provider(provider_id: str | None) -> bool:
    return str(provider_id or "").strip().lower() in SUPPORTED_USER_EMAIL_PROVIDERS


REPLY_SYNC_STAGE_LABELS = {
    "imap_connect": "IMAP connection",
    "imap_ssl": "IMAP SSL",
    "imap_auth": "IMAP authentication",
    "mailbox_select": "Mailbox SELECT",
    "checkpoint": "UID checkpoint",
    "uid_search": "UID SEARCH",
    "header_fetch": "Header fetch",
    "thread_matching": "Thread matching",
    "message_fetch": "Matched full-message fetch",
    "message_parse": "Message parse",
    "persistence": "Persistence",
}


def resolve_reply_sync_readiness(account: dict[str, Any]) -> dict[str, Any]:
    """Resolve whether an account may enter a foreground reply scan.

    ``receive.ok`` is the authoritative result of the last IMAP capability
    validation.  ``reply_sync_status`` is only a persisted/display projection
    of that result and may be stale in accounts written by an older version.
    Requiring both fields made Settings and the scanner disagree: Settings
    could see a successful receive check while the scanner rejected the same
    account before opening IMAP.

    This resolver deliberately does not use last-sync success, a UID
    checkpoint, or a cached ``reply_sync_status`` value as a second gate.
    Those describe scan history, not whether the account is allowed to start
    the next scan.
    """
    provider = str(account.get("provider") or "").strip().lower()
    if provider != "fake" and not is_user_supported_email_provider(provider):
        return {"ready": False, "category": "IMAP_NOT_READY", "reason": "This email provider does not support Gmail reply sync."}
    if account.get("active") is False or account.get("active") == 0:
        return {"ready": False, "category": "IMAP_NOT_READY", "reason": "This Gmail account is disabled."}
    if account.get("deleted_at"):
        return {"ready": False, "category": "IMAP_NOT_READY", "reason": "This Gmail account is no longer active."}
    if provider != "fake" and not str(account.get("credential_reference") or "").strip():
        return {"ready": False, "category": "IMAP_NOT_READY", "reason": "This Gmail account has no secure credential."}
    raw_status = account.get("connection_status_json")
    if isinstance(raw_status, dict):
        status = raw_status
    else:
        try:
            status = json.loads(raw_status or "{}")
        except (TypeError, json.JSONDecodeError):
            # Legacy/corrupt display data does not prove Gmail failed. Treat it
            # as unknown so the explicit Sync action can self-check safely.
            return {"ready": False, "state": "NOT_CHECKED", "category": "IMAP_NOT_CHECKED", "reason": ""}
    if not isinstance(status, dict):
        return {"ready": False, "state": "NOT_CHECKED", "category": "IMAP_NOT_CHECKED", "reason": ""}
    receive = status.get("receive")
    # An absent receive result means this process has not performed a bounded
    # IMAP check yet.  That is deliberately distinct from an actual failure:
    # opening Settings or restarting the app must never manufacture an error.
    if not isinstance(receive, dict) or "ok" not in receive:
        return {"ready": False, "state": "NOT_CHECKED", "category": "IMAP_NOT_CHECKED", "reason": ""}
    if receive.get("ok") is not True:
        return {
            "ready": False,
            "state": "NEEDS_ATTENTION",
            "category": str(receive.get("category") or "IMAP_CHECK_FAILED"),
            "reason": str(receive.get("reason") or "Reply Sync needs attention before Gmail can be checked."),
            "health": status,
        }
    return {"ready": True, "state": "READY", "category": None, "reason": "", "health": status}


def is_reply_sync_ready(account: dict[str, Any]) -> bool:
    """Single readiness predicate shared by Settings and foreground sync."""
    return bool(resolve_reply_sync_readiness(account).get("ready"))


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
            "gmail": EmailProviderPreset("gmail", "Google / Gmail", "smtp.gmail.com", 587, "starttls", "imap.gmail.com", 993, "ssl", "oauth_or_app_password", True, True, documentation_hint="Use a Google App Password to connect Gmail or Google Workspace. Never enter your normal Google password."),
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
    def test_sending(self, account_id: str) -> dict[str, Any]: ...
    def retry_reply_sync_readiness(self, account_id: str) -> dict[str, Any]: ...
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

    def __init__(self, db: Database, credential_store: CredentialStore, registry: EmailProviderRegistry | None = None, google_oauth: GoogleOAuthClient | None = None, *, imap_operation_timeout_seconds: float | None = None, imap_total_timeout_seconds: float | None = None) -> None:
        self.db = db
        self.credentials = credential_store
        self.registry = registry or EmailProviderRegistry()
        self.google_oauth = google_oauth or GoogleOAuthClient()
        self.fake = FakeEmailProvider()
        self.imap_operation_timeout_seconds = float(imap_operation_timeout_seconds or IMAP_REPLY_SYNC_TIMEOUT_SECONDS)
        self.imap_total_timeout_seconds = float(imap_total_timeout_seconds or IMAP_REPLY_SYNC_TOTAL_TIMEOUT_SECONDS)

    def _imap_timeout(self, deadline: float | None = None) -> float:
        if deadline is None:
            return self.imap_operation_timeout_seconds
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("IMAP reply sync time budget elapsed")
        return min(self.imap_operation_timeout_seconds, remaining)

    def _imap_call(self, operation: Callable[[], Any], *, deadline: float | None = None) -> Any:
        return _bounded_imap_call(operation, timeout_seconds=self._imap_timeout(deadline))

    def _account(self, account_id: str) -> dict[str, Any]:
        row = self.db.fetchone("SELECT * FROM email_accounts WHERE id=? AND active=1", (account_id,))
        if not row:
            raise EmailConnectorError("Choose an active sender account in Campaign Execution.")
        return dict(row)

    def get_capabilities(self, account_id: str) -> dict[str, bool]:
        return _capabilities(self._account(account_id), self.registry)

    def validate_connection(self, account: dict[str, Any], config: dict[str, Any], kind: str = "both") -> dict[str, Any]:
        """Validate SMTP and IMAP independently and expose only safe stage data."""
        if account.get("provider") == "fake":
            return {"send": {"ok": True, "mode": "fake"}, "receive": {"ok": True, "mode": "fake"}, "threading": "SUPPORTED", "test_only": True}

        results: dict[str, Any] = {"test_only": True, "threading": "SUPPORTED"}
        failures: list[dict[str, Any]] = []
        if kind in {"send", "both"}:
            try:
                results["send"] = self._test_smtp(account, config)
            except ConnectionStageError as exc:
                results["send"] = exc.diagnostics
                failures.append(exc.diagnostics)
        if kind in {"receive", "both"}:
            try:
                results["receive"] = self._test_imap(account, config)
            except ConnectionStageError as exc:
                results["receive"] = exc.diagnostics
                failures.append(exc.diagnostics)

        if failures:
            # Keep successful SMTP stages visible if IMAP fails (and vice versa).
            # No original exception text, protocol reply, username, or credential
            # reference is carried into this aggregate.
            aggregate = {key: "NOT_TESTED" for key, _ in _CONNECTION_LABELS}
            for result in (results.get("send", {}), results.get("receive", {})):
                if isinstance(result, dict):
                    for key, _label in _CONNECTION_LABELS:
                        if key in result:
                            aggregate[key] = str(result[key])
            first = failures[0]
            aggregate.update({
                "category": str(first.get("category") or "UNKNOWN_CONNECTION_ERROR"),
                "reason": str(first.get("reason") or "Email connection failed."),
                "results": results,
            })
            raise ConnectionValidationError(aggregate)
        return results

    @staticmethod
    def _reply_sync_status(receive: dict[str, Any] | None) -> str:
        """Map an authoritative IMAP result to a user-safe product state."""
        if not isinstance(receive, dict) or "ok" not in receive:
            return "NOT_CHECKED"
        if receive.get("ok"):
            return "READY"
        if str(receive.get("category") or "") in {"IMAP_AUTH_FAILED", "SECURE_STORE_FAILED"}:
            return "AUTH_ISSUE"
        return "NEEDS_ATTENTION"

    @classmethod
    def _with_capability_status(cls, results: dict[str, Any]) -> dict[str, Any]:
        """Persist explicit, conservative capability health without new schema."""
        result = dict(results)
        send = result.get("send") if isinstance(result.get("send"), dict) else {}
        receive = result.get("receive") if isinstance(result.get("receive"), dict) else {}
        result["send_status"] = "READY" if send.get("ok") else "NOT_READY"
        # Never trust an older cached projection over the authoritative IMAP
        # result.  Sender creation and every later health write use this one
        # normalization point, so explicit receive failures cannot reappear as
        # the retired NEEDS_RETRY state after restart.
        result["reply_sync_status"] = cls._reply_sync_status(receive)
        result["account_status"] = "CONNECTED" if send.get("ok") else "NOT_CONNECTED"
        return result

    def validate_sender_connection(self, account: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        """Validate sending as the connection gate and IMAP as independent health.

        SMTP is required before a Gmail account can be saved. IMAP is deliberately
        best-effort: a temporary network failure must not discard a proven sender
        credential or block restricted Test sends.
        """
        send_result = self.validate_connection(account, config, "send")
        try:
            receive = self.validate_connection(account, config, "receive").get("receive", {})
        except ConnectionValidationError as exc:
            # validate_connection deliberately remains strict for explicit
            # checks; sender creation projects its safe IMAP diagnostics into
            # a non-fatal Reply Sync health state instead.
            receive = dict(exc.diagnostics.get("results", {}).get("receive") or exc.diagnostics)
        return self._with_capability_status({
            "test_only": True,
            "threading": "SUPPORTED",
            "send": send_result.get("send", {}),
            "receive": receive,
        })

    @staticmethod
    def _saved_connection_status(account: dict[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(account.get("connection_status_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            value = {}
        return value if isinstance(value, dict) else {}

    def _persist_connection_status(self, account_id: str, results: dict[str, Any]) -> dict[str, Any]:
        persisted = self._with_capability_status(results)
        self.db.execute(
            "UPDATE email_accounts SET connection_status_json=?,updated_at=? WHERE id=?",
            (json.dumps(persisted, sort_keys=True), utc_now(), account_id),
        )
        return persisted

    def test_sending(self, account_id: str) -> dict[str, Any]:
        """Run only the SMTP sending health check and retain IMAP health."""
        account = self._account(account_id)
        config = _account_config(account)
        old_status = self._saved_connection_status(account)
        checked = self.validate_connection(account, config, "send")
        results = {"account_id": account_id, **checked}
        if isinstance(old_status.get("receive"), dict):
            results["receive"] = old_status["receive"]
        return self._persist_connection_status(account_id, results)

    def retry_reply_sync_readiness(self, account_id: str) -> dict[str, Any]:
        """Run one bounded IMAP health check and persist its exact result.

        Settings exposes this as a secondary troubleshooting action.  The same
        method is also used by ``Sync Replies Now`` before a foreground scan so
        users never have to repair readiness in a separate step.
        """
        account = self._account(account_id)
        config = _account_config(account)
        old_status = self._saved_connection_status(account)
        try:
            receive = self._test_imap(account, config)
        except ConnectionStageError as exc:
            receive = exc.diagnostics
        receive = dict(receive or {})
        receive["checked_at"] = utc_now()
        results = {
            "account_id": account_id,
            "test_only": True,
            "threading": "SUPPORTED",
            "send": old_status.get("send", {}),
            "receive": receive,
        }
        return self._persist_connection_status(account_id, results)

    def record_reply_sync_failure(self, account_id: str, diagnostics: dict[str, Any] | None) -> dict[str, Any]:
        """Persist a real foreground scan failure in the shared IMAP health."""
        account = self._account(account_id)
        old_status = self._saved_connection_status(account)
        receive = dict(diagnostics or {})
        receive["ok"] = False
        receive["checked_at"] = utc_now()
        results = {
            "account_id": account_id,
            "test_only": True,
            "threading": "SUPPORTED",
            "send": old_status.get("send", {}),
            "receive": receive,
        }
        return self._persist_connection_status(account_id, results)

    def test_connection(self, account_id: str, kind: str = "both") -> dict[str, Any]:
        """Backward-compatible generic health endpoint for legacy callers."""
        if kind == "send":
            return self.test_sending(account_id)
        if kind == "receive":
            return self.retry_reply_sync_readiness(account_id)
        if kind != "both":
            raise EmailConnectorError("Choose Sending, Reply Sync, or the full connection check.")
        account = self._account(account_id)
        config = _account_config(account)
        checked = self.validate_connection(account, config, "both")
        return self._persist_connection_status(account_id, {"account_id": account_id, **checked})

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
    def _uses_google_oauth(account: dict[str, Any], config: dict[str, Any]) -> bool:
        return account.get("provider") == "gmail" and config.get("auth_method") == "google_oauth"

    @staticmethod
    def _oauth_payload(username: str, access_token: str) -> str:
        raw = f"user={username}\x01auth=Bearer {access_token}\x01\x01".encode("utf-8")
        return base64.b64encode(raw).decode("ascii")

    def _google_access_token(self, account: dict[str, Any], creds: dict[str, str]) -> str:
        """Return a valid Gmail access token, refreshing it only in secure storage.

        Refresh responses are saved as a new credential reference before the old
        reference is removed, so an interrupted refresh never leaves the sender
        without its last known credential.  Neither token material nor the
        authorization code is persisted in SQLite.
        """
        access_token = str(creds.get("access_token") or "")
        refresh_token = str(creds.get("refresh_token") or "")
        expiry_text = str(creds.get("expires_at") or "")
        try:
            expires_at = datetime.fromisoformat(expiry_text.replace("Z", "+00:00")) if expiry_text else datetime.min.replace(tzinfo=UTC)
        except ValueError:
            expires_at = datetime.min.replace(tzinfo=UTC)
        if access_token and expires_at > datetime.now(UTC) + timedelta(seconds=60):
            return access_token
        if not refresh_token:
            raise EmailConnectorError("Google account needs to be reconnected before it can send or receive.")
        try:
            refreshed = self.google_oauth.refresh(refresh_token)
        except GoogleOAuthError as exc:
            raise EmailConnectorError("Reconnect this Google account before it can send or receive.") from exc
        new_payload = {
            "refresh_token": str(refreshed.get("refresh_token") or refresh_token),
            "access_token": str(refreshed.get("access_token") or ""),
            "expires_at": str(refreshed.get("expires_at") or ""),
            "scope": str(refreshed.get("scope") or creds.get("scope") or ""),
        }
        if not new_payload["access_token"]:
            raise EmailConnectorError("Google account needs to be reconnected before it can send or receive.")
        old_ref = str(account.get("credential_reference") or "")
        new_ref = self.credentials.put(json.dumps(new_payload, sort_keys=True), label="google-oauth")
        try:
            self.db.execute("UPDATE email_accounts SET credential_reference=?,updated_at=? WHERE id=?", (new_ref, utc_now(), account["id"]))
        except Exception:
            self.credentials.delete(new_ref)
            raise
        if old_ref and old_ref != new_ref:
            self.credentials.delete(old_ref)
        return new_payload["access_token"]

    def _authenticate_smtp(self, client: Any, account: dict[str, Any], config: dict[str, Any], creds: dict[str, str]) -> None:
        username = str(config.get("smtp_username") or account["email_address"])
        if self._uses_google_oauth(account, config):
            client.docmd("AUTH", "XOAUTH2 " + self._oauth_payload(username, self._google_access_token(account, creds)))
            return
        client.login(username, creds.get("smtp_password") or creds.get("password", ""))

    def _authenticate_imap(self, client: Any, account: dict[str, Any], config: dict[str, Any], creds: dict[str, str]) -> None:
        username = str(config.get("imap_username") or account["email_address"])
        if self._uses_google_oauth(account, config):
            payload = f"user={username}\x01auth=Bearer {self._google_access_token(account, creds)}\x01\x01".encode("utf-8")
            client.authenticate("XOAUTH2", lambda _challenge: payload)
            return
        client.login(username, creds.get("imap_password") or creds.get("password", ""))

    @staticmethod
    def _close_smtp(client: Any | None) -> None:
        if client is None:
            return
        try:
            client.quit()
        except (OSError, smtplib.SMTPException):
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _gmail_smtp_stages() -> dict[str, str]:
        return {
            "smtp_587_connect": "NOT_TESTED", "smtp_587_starttls": "NOT_TESTED", "smtp_587_auth": "NOT_TESTED",
            "smtp_465_connect": "NOT_TESTED", "smtp_465_tls": "NOT_TESTED", "smtp_465_auth": "NOT_TESTED",
        }

    @staticmethod
    def _stage_result(*, ok: bool, host: str, port: int, security: str, category: str = "", reason: str = "", **stages: str) -> dict[str, Any]:
        result = {"ok": ok, "host": host, "port": port, "security": security, **stages}
        if category:
            result["category"] = category
        if reason:
            result["reason"] = reason
        return result

    def _open_gmail_587(self, account: dict[str, Any], config: dict[str, Any], creds: dict[str, str]) -> tuple[Any, dict[str, Any]]:
        """Open Gmail's primary submission route using verified STARTTLS."""
        host, port = "smtp.gmail.com", 587
        stages = self._gmail_smtp_stages()
        context = ssl.create_default_context()
        client = None
        try:
            client = smtplib.SMTP(host, port, timeout=20)
        except OSError as exc:
            category, reason = _network_category(exc, "SMTP")
            category = "SMTP_587_CONNECT_FAILED" if category not in {"NETWORK_TIMEOUT", "DNS_FAILED"} else category
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="starttls", category=category, reason=reason,
                **{**stages, "smtp_587_connect": "FAIL"},
            )) from exc
        stages["smtp_587_connect"] = "PASS"
        try:
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        except ssl.SSLError as exc:
            self._close_smtp(client)
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="starttls", category="SMTP_587_STARTTLS_FAILED",
                reason="Could not establish STARTTLS with Gmail on port 587.",
                **{**stages, "smtp_587_starttls": "FAIL"},
            )) from exc
        except (OSError, smtplib.SMTPException) as exc:
            self._close_smtp(client)
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="starttls", category="SMTP_587_STARTTLS_FAILED",
                reason="Could not establish STARTTLS with Gmail on port 587.",
                **{**stages, "smtp_587_starttls": "FAIL"},
            )) from exc
        stages["smtp_587_starttls"] = "PASS"
        try:
            self._authenticate_smtp(client, account, config, creds)
        except smtplib.SMTPAuthenticationError as exc:
            self._close_smtp(client)
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="starttls", category="SMTP_587_AUTH_FAILED",
                reason="Google rejected the Gmail authentication on SMTP port 587.",
                **{**stages, "smtp_587_auth": "FAIL"},
            )) from exc
        except (OSError, smtplib.SMTPException, EmailConnectorError) as exc:
            self._close_smtp(client)
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="starttls", category="SMTP_587_AUTH_FAILED",
                reason="SMTP authentication on Gmail port 587 could not be completed.",
                **{**stages, "smtp_587_auth": "FAIL"},
            )) from exc
        stages["smtp_587_auth"] = "PASS"
        return client, self._stage_result(ok=True, host=host, port=port, security="starttls", **stages)

    def _open_gmail_465(self, account: dict[str, Any], config: dict[str, Any], creds: dict[str, str], primary_stages: dict[str, str]) -> tuple[Any, dict[str, Any]]:
        """Open the compatibility implicit-TLS fallback after 587 transport failure."""
        host, port = "smtp.gmail.com", 465
        stages = {**self._gmail_smtp_stages(), **primary_stages}
        context = ssl.create_default_context()
        client = None
        try:
            client = smtplib.SMTP_SSL(host, port, context=context, timeout=20)
        except ssl.SSLError as exc:
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="ssl", category="SMTP_465_TLS_FAILED",
                reason="Could not establish implicit TLS with Gmail on port 465.",
                **{**stages, "smtp_465_tls": "FAIL"},
            )) from exc
        except OSError as exc:
            category, reason = _network_category(exc, "SMTP")
            category = "SMTP_465_CONNECT_FAILED" if category not in {"NETWORK_TIMEOUT", "DNS_FAILED"} else category
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="ssl", category=category, reason=reason,
                **{**stages, "smtp_465_connect": "FAIL"},
            )) from exc
        stages["smtp_465_connect"] = "PASS"
        stages["smtp_465_tls"] = "PASS"
        try:
            self._authenticate_smtp(client, account, config, creds)
        except smtplib.SMTPAuthenticationError as exc:
            self._close_smtp(client)
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="ssl", category="SMTP_465_AUTH_FAILED",
                reason="Google rejected the Gmail authentication on SMTP port 465.",
                **{**stages, "smtp_465_auth": "FAIL"},
            )) from exc
        except (OSError, smtplib.SMTPException, EmailConnectorError) as exc:
            self._close_smtp(client)
            raise ConnectionStageError(self._stage_result(
                ok=False, host=host, port=port, security="ssl", category="SMTP_465_AUTH_FAILED",
                reason="SMTP authentication on Gmail port 465 could not be completed.",
                **{**stages, "smtp_465_auth": "FAIL"},
            )) from exc
        stages["smtp_465_auth"] = "PASS"
        return client, self._stage_result(ok=True, host=host, port=port, security="ssl", **stages)

    def _open_gmail_smtp(self, account: dict[str, Any], config: dict[str, Any], creds: dict[str, str]) -> tuple[Any, dict[str, Any]]:
        """Use 587 STARTTLS first; retry 465 only after transport/TLS failure."""
        try:
            return self._open_gmail_587(account, config, creds)
        except ConnectionStageError as primary:
            primary_data = primary.diagnostics
            primary_category = str(primary_data.get("category") or "")
            if primary_category == "SMTP_587_AUTH_FAILED":
                raise
            primary_stages = {key: str(primary_data.get(key, "NOT_TESTED")) for key in self._gmail_smtp_stages()}
        try:
            return self._open_gmail_465(account, config, creds, primary_stages)
        except ConnectionStageError as fallback:
            fallback_data = fallback.diagnostics
            fallback_category = str(fallback_data.get("category") or "")
            # Once Gmail accepts a transport and rejects authentication, report
            # the authentication result directly rather than implying a TLS fix.
            if fallback_category == "SMTP_465_AUTH_FAILED":
                raise

            # Both secure transport paths were attempted.  Keep their individual
            # stage results for the UI, while retaining a precise network category
            # when the same network condition stopped both attempts.
            if primary_category == fallback_category == "NETWORK_TIMEOUT":
                category = "NETWORK_TIMEOUT"
                reason = "Connections to Gmail SMTP on ports 587 and 465 timed out before authentication."
            elif primary_category == fallback_category == "DNS_FAILED":
                category = "DNS_FAILED"
                reason = "The Gmail SMTP server address could not be resolved before authentication."
            else:
                category = "SMTP_ALL_TRANSPORTS_FAILED"
                reason = "Could not establish a secure SMTP connection to Gmail on port 587 or port 465. SMTP authentication was not reached."
            raise ConnectionStageError({
                **fallback_data,
                "ok": False,
                "category": category,
                "reason": reason,
                "primary_category": primary_category,
                "fallback_category": fallback_category,
            }) from fallback

    def _open_configured_smtp(self, account: dict[str, Any], config: dict[str, Any], creds: dict[str, str]):
        """Existing preset transport for non-Gmail/internal providers."""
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
        self._authenticate_smtp(client, account, config, creds)
        return client

    def _smtp(self, account: dict[str, Any], config: dict[str, Any], creds: dict[str, str]):
        """Single SMTP entry point for validation, verification, and TEST sends."""
        if account.get("provider") == "gmail":
            client, _diagnostics = self._open_gmail_smtp(account, config, creds)
            return client
        return self._open_configured_smtp(account, config, creds)

    def _test_smtp(self, account: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        if account.get("provider") != "gmail":
            host, port = str(config.get("smtp_host") or ""), int(config.get("smtp_port", 465))
            security = str(config.get("smtp_security", "ssl"))
            try:
                client = self._open_configured_smtp(account, config, self._credential(account))
            except (OSError, smtplib.SMTPException, CredentialStoreError, EmailConnectorError) as exc:
                raise ConnectionStageError(self._stage_result(
                    ok=False, host=host, port=port, security=security, category="SMTP_CONNECT_FAILED",
                    reason="Could not establish a secure SMTP connection.", smtp_587_connect="NOT_TESTED",
                    smtp_587_starttls="NOT_TESTED", smtp_587_auth="NOT_TESTED", smtp_465_connect="NOT_TESTED",
                    smtp_465_tls="NOT_TESTED", smtp_465_auth="NOT_TESTED",
                )) from exc
            self._close_smtp(client)
            return self._stage_result(
                ok=True, host=host, port=port, security=security, smtp_587_connect="NOT_TESTED",
                smtp_587_starttls="NOT_TESTED", smtp_587_auth="NOT_TESTED", smtp_465_connect="NOT_TESTED",
                smtp_465_tls="NOT_TESTED", smtp_465_auth="NOT_TESTED",
            )
        try:
            creds = self._credential(account)
        except (CredentialStoreError, EmailConnectorError) as exc:
            stages = self._gmail_smtp_stages()
            raise ConnectionStageError(self._stage_result(
                ok=False, host="smtp.gmail.com", port=587, security="starttls", category="SECURE_STORE_FAILED",
                reason="Local Secure Storage could not provide the Gmail credential.", **stages,
            )) from exc
        client = None
        try:
            client, result = self._open_gmail_smtp(account, config, creds)
            return result
        finally:
            self._close_smtp(client)

    @staticmethod
    def _imap_stage_defaults() -> dict[str, str]:
        return {
            "imap_connect": "NOT_TESTED", "imap_ssl": "NOT_TESTED",
            "imap_auth": "NOT_TESTED", "mailbox_select": "NOT_TESTED",
        }

    def _close_imap(self, client: Any | None) -> None:
        if client is None:
            return
        try:
            logout = getattr(client, "logout", None)
            if callable(logout):
                _bounded_imap_call(logout, timeout_seconds=0.2)
                return
        except (OSError, imaplib.IMAP4.error, TimeoutError, socket.timeout):
            # A timeout during cleanup must never hold a foreground reply sync.
            # Closing the underlying socket releases a blocked IMAP worker.
            sock = getattr(client, "sock", None)
            try:
                if sock is not None and hasattr(sock, "close"):
                    sock.close()
            except OSError:
                pass
        try:
            close = getattr(client, "close", None)
            if callable(close):
                _bounded_imap_call(close, timeout_seconds=0.2)
        except (OSError, imaplib.IMAP4.error, TimeoutError, socket.timeout):
            pass

    def _open_gmail_imap(self, account: dict[str, Any], config: dict[str, Any],
                         creds: dict[str, str] | None = None, *, deadline: float | None = None) -> tuple[Any, dict[str, Any]]:
        """Authoritative Gmail IMAP setup used by health checks and real sync."""
        host, port = str(config.get("imap_host") or ""), int(config.get("imap_port", 993))
        security = str(config.get("imap_security", "ssl"))
        stages = self._imap_stage_defaults()
        if not host:
            raise ConnectionStageError(self._stage_result(ok=False, host=host, port=port, security=security, category="IMAP_CONNECT_FAILED", reason="IMAP server is not configured.", **stages))
        if security != "ssl":
            raise ConnectionStageError(self._stage_result(ok=False, host=host, port=port, security=security, category="IMAP_SSL_FAILED", reason="Gmail IMAP must use SSL.", **{**stages, "imap_ssl": "FAIL"}))
        try:
            creds = creds or self._credential(account)
        except (CredentialStoreError, EmailConnectorError) as exc:
            raise ConnectionStageError(self._stage_result(ok=False, host=host, port=port, security=security, category="SECURE_STORE_FAILED", reason="Local Secure Storage could not provide the Gmail credential.", **{**stages, "imap_auth": "FAIL"})) from exc
        client = None
        try:
            _LOG.info("reply_sync_stage account=%s stage=imap_connect event=start", account.get("id"))
            client = self._imap_call(lambda: imaplib.IMAP4_SSL(host, port, timeout=self.imap_operation_timeout_seconds), deadline=deadline)
            stages["imap_connect"] = "PASS"
            _LOG.info("reply_sync_stage account=%s stage=imap_connect event=pass", account.get("id"))
            stages["imap_ssl"] = "PASS"
            sock = getattr(client, "sock", None)
            if sock is not None and hasattr(sock, "settimeout"):
                sock.settimeout(self.imap_operation_timeout_seconds)
        except ssl.SSLError as exc:
            self._close_imap(client)
            raise ConnectionStageError(self._stage_result(ok=False, host=host, port=port, security=security, category="IMAP_SSL_FAILED", reason="Could not establish a secure SSL connection to the IMAP server.", **{**stages, "imap_ssl": "FAIL"})) from exc
        except (OSError, TimeoutError, socket.timeout) as exc:
            self._close_imap(client)
            category, reason = _network_category(exc, "IMAP")
            raise ConnectionStageError(self._stage_result(ok=False, host=host, port=port, security=security, category=category, reason=reason, **{**stages, "imap_connect": "FAIL"})) from exc
        try:
            _LOG.info("reply_sync_stage account=%s stage=imap_auth event=start", account.get("id"))
            self._imap_call(lambda: self._authenticate_imap(client, account, config, creds), deadline=deadline)
            stages["imap_auth"] = "PASS"
            _LOG.info("reply_sync_stage account=%s stage=imap_auth event=pass", account.get("id"))
        except (imaplib.IMAP4.error, OSError, TimeoutError, socket.timeout, EmailConnectorError) as exc:
            self._close_imap(client)
            category = "NETWORK_TIMEOUT" if isinstance(exc, (TimeoutError, socket.timeout)) else "IMAP_AUTH_FAILED"
            reason = "The IMAP authentication timed out." if category == "NETWORK_TIMEOUT" else "Google rejected the IMAP authentication."
            raise ConnectionStageError(self._stage_result(ok=False, host=host, port=port, security=security, category=category, reason=reason, **{**stages, "imap_auth": "FAIL"})) from exc
        try:
            _LOG.info("reply_sync_stage account=%s stage=mailbox_select event=start", account.get("id"))
            status, _data = self._imap_call(lambda: client.select(config.get("imap_folder") or "INBOX", readonly=True), deadline=deadline)
            if str(status).upper() != "OK":
                raise imaplib.IMAP4.error("mailbox unavailable")
            stages["mailbox_select"] = "PASS"
            _LOG.info("reply_sync_stage account=%s stage=mailbox_select event=pass", account.get("id"))
        except (imaplib.IMAP4.error, OSError, TimeoutError, socket.timeout) as exc:
            self._close_imap(client)
            category = "NETWORK_TIMEOUT" if isinstance(exc, (TimeoutError, socket.timeout)) else "IMAP_SELECT_FAILED"
            reason = "The IMAP mailbox selection timed out." if category == "NETWORK_TIMEOUT" else "IMAP connected, but the mailbox could not be opened."
            raise ConnectionStageError(self._stage_result(ok=False, host=host, port=port, security=security, category=category, reason=reason, **{**stages, "mailbox_select": "FAIL"})) from exc
        return client, self._stage_result(ok=True, host=host, port=port, security=security, **stages)

    def _test_imap(self, account: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        client = None
        deadline = time.monotonic() + self.imap_total_timeout_seconds
        try:
            client, result = self._open_gmail_imap(account, config, deadline=deadline)
            return result
        finally:
            self._close_imap(client)

    @staticmethod
    def decode_mime_subject(value: Any) -> str:
        """Decode RFC 2047 encoded-words without making malformed mail fatal."""
        raw = "" if value is None else str(value)
        if not raw:
            return ""
        try:
            decoded = str(make_header(decode_header(raw)))
            return decoded or raw
        except (LookupError, UnicodeError, ValueError, TypeError):
            # A broken historical header must remain visible and must never
            # abort reply import or hide the rest of the mailbox.
            return raw

    @staticmethod
    def _decode_part_payload(part: Any) -> str:
        payload = part.get_payload(decode=True)
        if payload is None:
            value = part.get_payload()
            return value if isinstance(value, str) else ""
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, "replace")
        except (LookupError, UnicodeError):
            return payload.decode("utf-8", "replace")

    @staticmethod
    def _html_to_text(body: str) -> str:
        """Turn HTML into readable text while dropping quoted containers."""
        class _ReplyHTMLParser(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []
                self.quote_tags: list[str] = []
                self.skip_depth = 0

            @property
            def quote_depth(self):
                return len(self.quote_tags)

            def handle_starttag(self, tag, attrs):
                tag = tag.lower()
                attrs_map = {str(k).lower(): str(v or "").lower() for k, v in attrs}
                quoted = tag == "blockquote" or "quote" in attrs_map.get("class", "") or "quoted" in attrs_map.get("id", "")
                if quoted:
                    self.quote_tags.append(tag)
                elif self.skip_depth == 0 and tag.lower() in {"script", "style", "head"}:
                    self.skip_depth += 1
                elif self.skip_depth == 0 and tag.lower() in {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "hr"}:
                    self.parts.append("\n")

            def handle_endtag(self, tag):
                tag = tag.lower()
                if self.quote_tags and tag == self.quote_tags[-1]:
                    self.quote_tags.pop()
                elif self.skip_depth and tag in {"script", "style", "head"}:
                    self.skip_depth -= 1
                elif self.quote_depth == 0 and self.skip_depth == 0 and tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
                    self.parts.append("\n")

            def handle_data(self, data):
                if self.quote_depth == 0 and self.skip_depth == 0:
                    self.parts.append(data)

        parser = _ReplyHTMLParser()
        try:
            parser.feed(body or "")
            parser.close()
        except (TypeError, ValueError):
            return unescape(re.sub(r"<[^>]+>", " ", body or ""))
        return "".join(parser.parts)

    @classmethod
    def _message_parts_text(cls, message: Any) -> tuple[str, str]:
        plain_parts: list[str] = []
        html_parts: list[str] = []
        parts = list(message.walk()) if message.is_multipart() else [message]
        for part in parts:
            if part.get_filename():
                continue
            content_type = part.get_content_type().lower()
            if content_type == "text/plain":
                plain_parts.append(cls._decode_part_payload(part))
            elif content_type == "text/html":
                html_parts.append(cls._decode_part_payload(part))
        return "\n".join(plain_parts), "\n".join(html_parts)

    @classmethod
    def _message_text(cls, message: Any) -> str:
        """Return parsed inbound text, retaining quoted history for audit."""
        plain, html = cls._message_parts_text(message)
        if plain.strip():
            return plain.strip()
        return cls._html_to_text(html).strip() if html.strip() else ""

    @classmethod
    def extract_clean_reply_text(cls, body: str, *, html: bool = False) -> str:
        """Extract the newest reply without destroying the stored raw body."""
        source = cls._html_to_text(body) if html else str(body or "")
        lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        header_names = {
            "from", "sent", "to", "subject", "发件人", "发送时间", "发送日期", "收件人", "主题",
        }
        kept: list[str] = []
        for index, line in enumerate(lines):
            stripped = line.strip()
            lowered = stripped.lower()
            normalized = re.sub(r"[:：]\s*$", "", lowered)
            header_label = re.split(r"[:：]", lowered, maxsplit=1)[0].strip()
            if stripped.startswith(">"):
                break
            if (re.match(r"^-{2,}\s*(?:original message|回复的原邮件|原始邮件|原邮件)\s*-{2,}$", stripped, re.I)
                    or normalized in {"回复的原邮件", "原始邮件", "原邮件"}):
                break
            if re.match(r"^on\b.+\bwrote:\s*$", stripped, re.I):
                break
            # Mail clients often emit a header block without a separator. Only
            # treat it as quoted history when the following lines are headers too.
            if header_label in header_names and any(
                re.split(r"[:：]", lines[j].strip().lower(), maxsplit=1)[0].strip() in header_names
                for j in range(index + 1, min(len(lines), index + 5))
            ):
                break
            kept.append(line)
        text = re.sub(r"[ \t]+\n", "\n", "\n".join(kept)).strip()
        return text or str(source or body or "").strip()

    @classmethod
    def clean_message_text(cls, message: Any) -> str:
        plain, html = cls._message_parts_text(message)
        if plain.strip():
            clean = cls.extract_clean_reply_text(plain)
            if clean:
                return clean
        if html.strip():
            clean = cls.extract_clean_reply_text(html, html=True)
            if clean:
                return clean
        return cls.extract_clean_reply_text(plain or html)

    @classmethod
    def _strip_quoted_reply(cls, body: str) -> str:
        # Backwards-compatible helper retained for callers/tests.
        return cls.extract_clean_reply_text(body)

    @staticmethod
    def _message_id_tokens(value: str | None) -> set[str]:
        """Extract RFC Message-ID tokens without using Subject as identity."""
        raw = str(value or "")
        tokens = re.findall(r"<[^<>\s]+>", raw)
        if not tokens and raw.strip():
            tokens = raw.split()
        return {token.strip().strip("<>") for token in tokens if token.strip("<>")}

    @classmethod
    def _message_id_matches(cls, headers: str, known_message_ids: set[str]) -> bool:
        incoming = cls._message_id_tokens(headers)
        known = {token for value in known_message_ids for token in cls._message_id_tokens(value)}
        return bool(incoming & known)

    @staticmethod
    def _imap_payload(data: Any) -> bytes | None:
        """Return the byte payload from imaplib's deliberately irregular data."""
        for item in data or []:
            if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], (bytes, bytearray)):
                return bytes(item[1])
        return None

    @staticmethod
    def _uid_value(uid: str | bytes | None) -> int:
        try:
            return int((uid.decode("ascii", "ignore") if isinstance(uid, bytes) else str(uid or "")).strip())
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _mailbox_uidvalidity(client: Any) -> str | None:
        """Read IMAP UIDVALIDITY when the server/test client exposes it.

        A response is not required for a normal foreground scan, but when it is
        available it binds the persisted UID checkpoint to this mailbox epoch.
        """
        response = getattr(client, "response", None)
        if not callable(response):
            return None
        try:
            _name, values = response("UIDVALIDITY")
        except (OSError, imaplib.IMAP4.error, TypeError, ValueError):
            return None
        for value in values or []:
            decoded = value.decode("ascii", "ignore") if isinstance(value, bytes) else str(value or "")
            if decoded.strip().isdigit():
                return decoded.strip()
        return None

    def _bounded_reply_uids(self, client: Any, *, last_uid: str | None, deadline: float | None = None) -> tuple[list[bytes], str | None]:
        """Return a small UID range without performing a historical mailbox walk."""
        checkpoint = self._uid_value(last_uid)
        if checkpoint:
            code, data = self._imap_call(lambda: client.uid("search", None, "UID", f"{checkpoint + 1}:*"), deadline=deadline)
            if code != "OK":
                raise EmailConnectorError("Gmail reply sync could not search the Inbox.")
            uids = list((data[0] if data else b"").split())
            # Process from the checkpoint forward. A later manual click safely
            # continues the next bounded batch rather than skipping messages.
            uids = uids[:IMAP_REPLY_SYNC_BATCH_SIZE]
        else:
            since = (datetime.now(UTC) - timedelta(days=IMAP_REPLY_FIRST_SYNC_LOOKBACK_DAYS)).strftime("%d-%b-%Y")
            code, data = self._imap_call(lambda: client.uid("search", None, "SINCE", since), deadline=deadline)
            if code != "OK":
                raise EmailConnectorError("Gmail reply sync could not search recent Inbox messages.")
            # First sync is deliberately limited to a recent window and its
            # newest bounded UID set. It never crawls Gmail's full history.
            uids = list((data[0] if data else b"").split())[-IMAP_REPLY_SYNC_BATCH_SIZE:]
        uids.sort(key=self._uid_value)
        last_scanned = (uids[-1].decode("ascii", "ignore") if uids else None)
        return uids, last_scanned

    @staticmethod
    def _reply_sync_stages(*, setup: dict[str, Any] | None = None) -> dict[str, str]:
        stages = {key: "NOT_TESTED" for key in REPLY_SYNC_STAGE_LABELS}
        for key in ("imap_connect", "imap_ssl", "imap_auth", "mailbox_select"):
            if setup and key in setup:
                stages[key] = str(setup[key])
        return stages

    @staticmethod
    def _reply_sync_error(*, setup: dict[str, Any] | None, stages: dict[str, str],
                          category: str, reason: str,
                          timings_ms: dict[str, int] | None = None) -> ReplySyncStageError:
        payload = dict(setup or {})
        payload.update({"ok": False, "category": category, "reason": reason, "stage_results": stages})
        if timings_ms:
            payload["timings_ms"] = dict(timings_ms)
        return ReplySyncStageError(payload)

    def fetch_test_replies(self, *, sender_account_id: str, campaign_id: str,
                           known_message_ids: set[str], test_email: str,
                           seen_uids: set[str], last_uid: str | None = None,
                           checkpoint_uidvalidity: str | None = None) -> ReplyFetchResult:
        """Fetch a bounded, incremental set of explicitly threaded Test replies.

        The health check and this real scan share `_open_gmail_imap`; this method
        adds only UID/search/fetch work and reports the exact safe failure stage.
        """
        account = self._account(sender_account_id)
        if account["provider"] == "fake" or not known_message_ids:
            return ReplyFetchResult(stage_results=self._reply_sync_stages())
        capabilities = _capabilities(account, self.registry)
        if not capabilities.get("receive", False) or not capabilities.get("reply_monitor", False):
            raise self._reply_sync_error(setup=None, stages=self._reply_sync_stages(),
                                         category="IMAP_CONNECT_FAILED",
                                         reason="This sender does not support reply monitoring.")
        readiness = resolve_reply_sync_readiness(account)
        if not readiness.get("ready"):
            raise self._reply_sync_error(setup=None, stages=self._reply_sync_stages(),
                                         category=str(readiness.get("category") or "IMAP_NOT_READY"),
                                         reason=str(readiness.get("reason") or "Reply sync is not ready for this Gmail account. Retry Gmail reply sync in Settings."))
        config = _account_config(account)
        started = time.monotonic()
        deadline = started + self.imap_total_timeout_seconds
        timings: dict[str, int] = {}
        messages: list[InboundMessage] = []
        scanned_headers = matched_threads = full_fetches = 0
        client = None
        setup: dict[str, Any] | None = None
        stages = self._reply_sync_stages()
        try:
            setup_started = time.monotonic()
            try:
                client, setup = self._open_gmail_imap(account, config, deadline=deadline)
            except ConnectionStageError as exc:
                failed_setup = exc.diagnostics
                stages = self._reply_sync_stages(setup=failed_setup)
                raise self._reply_sync_error(
                    setup=failed_setup, stages=stages,
                    category=str(failed_setup.get("category") or "IMAP_CONNECT_FAILED"),
                    reason=str(failed_setup.get("reason") or "Gmail IMAP setup could not complete."),
                ) from exc
            timings["imap_setup"] = round((time.monotonic() - setup_started) * 1000)
            stages = self._reply_sync_stages(setup=setup)
            stages["checkpoint"] = "PASS"
            if last_uid and self._uid_value(last_uid) <= 0:
                stages["checkpoint"] = "FAIL"
                raise self._reply_sync_error(setup=setup, stages=stages, category="CHECKPOINT_INVALID",
                                             reason="The saved Gmail mailbox checkpoint is invalid. Retry Reply Sync to repair it.")
            uidvalidity_started = time.monotonic()
            try:
                _LOG.info("reply_sync_stage account=%s campaign=%s stage=uidvalidity event=start", sender_account_id, campaign_id)
                mailbox_uidvalidity = self._imap_call(lambda: self._mailbox_uidvalidity(client), deadline=deadline)
                _LOG.info("reply_sync_stage account=%s campaign=%s stage=uidvalidity event=pass", sender_account_id, campaign_id)
            except (OSError, imaplib.IMAP4.error, TimeoutError, socket.timeout) as exc:
                stages["checkpoint"] = "FAIL"
                category = "NETWORK_TIMEOUT" if isinstance(exc, (TimeoutError, socket.timeout)) else "CHECKPOINT_LOAD_FAILED"
                reason = "The Gmail mailbox checkpoint check timed out." if category == "NETWORK_TIMEOUT" else "The Gmail mailbox checkpoint could not be read safely."
                raise self._reply_sync_error(setup=setup, stages=stages, category=category, reason=reason) from exc
            timings["uidvalidity"] = round((time.monotonic() - uidvalidity_started) * 1000)
            checkpoint_reset = bool(
                checkpoint_uidvalidity and mailbox_uidvalidity
                and str(checkpoint_uidvalidity) != str(mailbox_uidvalidity)
            )
            # Never apply a UID from a previous UIDVALIDITY epoch. A safe reset
            # uses the existing bounded first-sync lookback rather than crawling
            # historical Gmail mail.
            effective_last_uid = None if checkpoint_reset else last_uid
            search_started = time.monotonic()
            try:
                _LOG.info("reply_sync_stage account=%s campaign=%s stage=uid_search event=start", sender_account_id, campaign_id)
                uids, last_scanned_uid = self._bounded_reply_uids(client, last_uid=effective_last_uid, deadline=deadline)
                _LOG.info("reply_sync_stage account=%s campaign=%s stage=uid_search event=pass", sender_account_id, campaign_id)
            except (EmailConnectorError, OSError, imaplib.IMAP4.error, TimeoutError, socket.timeout) as exc:
                stages["uid_search"] = "FAIL"
                category = "NETWORK_TIMEOUT" if isinstance(exc, (TimeoutError, socket.timeout)) else "UID_SEARCH_FAILED"
                reason = "The Gmail mailbox search timed out." if category == "NETWORK_TIMEOUT" else "The Gmail mailbox search could not be completed."
                raise self._reply_sync_error(setup=setup, stages=stages, category=category, reason=reason) from exc
            timings["uid_search"] = round((time.monotonic() - search_started) * 1000)
            stages["uid_search"] = "PASS"
            for uid_b in uids:
                uid = uid_b.decode("ascii", "ignore")
                if not uid or uid in seen_uids:
                    continue
                header_started = time.monotonic()
                try:
                    _LOG.info("reply_sync_stage account=%s campaign=%s stage=header_fetch event=start", sender_account_id, campaign_id)
                    code, data = self._imap_call(
                        lambda: client.uid(
                            "fetch", uid,
                            "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO REFERENCES FROM TO SUBJECT DATE AUTO-SUBMITTED CONTENT-TYPE)])",
                        ),
                        deadline=deadline,
                    )
                except (OSError, imaplib.IMAP4.error, TimeoutError, socket.timeout) as exc:
                    stages["header_fetch"] = "FAIL"
                    category = "NETWORK_TIMEOUT" if isinstance(exc, (TimeoutError, socket.timeout)) else "HEADER_FETCH_FAILED"
                    reason = "The Gmail header inspection timed out." if category == "NETWORK_TIMEOUT" else "A Gmail message header could not be inspected."
                    raise self._reply_sync_error(setup=setup, stages=stages, category=category, reason=reason) from exc
                timings["header_fetch"] = timings.get("header_fetch", 0) + round((time.monotonic() - header_started) * 1000)
                header_payload = self._imap_payload(data) if code == "OK" else None
                if not header_payload:
                    stages["header_fetch"] = "FAIL"
                    raise self._reply_sync_error(setup=setup, stages=stages, category="HEADER_FETCH_FAILED",
                                                 reason="A Gmail message header could not be inspected.")
                stages["header_fetch"] = "PASS"
                _LOG.info("reply_sync_stage account=%s campaign=%s stage=header_fetch event=pass", sender_account_id, campaign_id)
                scanned_headers += 1
                try:
                    header_message = email.message_from_bytes(header_payload)
                    sender = normalize_email(parseaddr(header_message.get("From", ""))[1])
                    related = self._message_id_matches(header_message.get("In-Reply-To", ""), known_message_ids) or self._message_id_matches(header_message.get("References", ""), known_message_ids)
                except (TypeError, ValueError, UnicodeError) as exc:
                    stages["message_parse"] = "FAIL"
                    raise self._reply_sync_error(setup=setup, stages=stages, category="MESSAGE_PARSE_FAILED",
                                                 reason="A Gmail message header could not be parsed safely.") from exc
                stages["thread_matching"] = "PASS"
                if sender != normalize_email(test_email) or not related:
                    continue
                matched_threads += 1
                body_started = time.monotonic()
                try:
                    _LOG.info("reply_sync_stage account=%s campaign=%s stage=message_fetch event=start", sender_account_id, campaign_id)
                    code, data = self._imap_call(lambda: client.uid("fetch", uid, "(RFC822)"), deadline=deadline)
                except (OSError, imaplib.IMAP4.error, TimeoutError, socket.timeout) as exc:
                    stages["message_fetch"] = "FAIL"
                    category = "NETWORK_TIMEOUT" if isinstance(exc, (TimeoutError, socket.timeout)) else "MESSAGE_FETCH_FAILED"
                    reason = "The matching Gmail message download timed out." if category == "NETWORK_TIMEOUT" else "A matching Gmail message could not be downloaded."
                    raise self._reply_sync_error(setup=setup, stages=stages, category=category, reason=reason) from exc
                timings["full_message_fetch"] = timings.get("full_message_fetch", 0) + round((time.monotonic() - body_started) * 1000)
                raw = self._imap_payload(data) if code == "OK" else None
                if not raw:
                    stages["message_fetch"] = "FAIL"
                    raise self._reply_sync_error(setup=setup, stages=stages, category="MESSAGE_FETCH_FAILED",
                                                 reason="A matching Gmail message could not be downloaded.")
                stages["message_fetch"] = "PASS"
                _LOG.info("reply_sync_stage account=%s campaign=%s stage=message_fetch event=pass", sender_account_id, campaign_id)
                full_fetches += 1
                try:
                    message = email.message_from_bytes(raw)
                    sender = normalize_email(parseaddr(message.get("From", ""))[1])
                    related = self._message_id_matches(message.get("In-Reply-To", ""), known_message_ids) or self._message_id_matches(message.get("References", ""), known_message_ids)
                    body = self._message_text(message)
                    clean_body = self.clean_message_text(message)
                except (TypeError, ValueError, UnicodeError) as exc:
                    stages["message_parse"] = "FAIL"
                    raise self._reply_sync_error(setup=setup, stages=stages, category="MESSAGE_PARSE_FAILED",
                                                 reason="A matching Gmail message could not be parsed safely.") from exc
                stages["message_parse"] = "PASS"
                if sender != normalize_email(test_email) or not related:
                    continue
                messages.append(InboundMessage(
                    message_id=message.get("Message-ID", f"imap-{campaign_id}-{uid}").strip(),
                    sender_email=sender, subject=message.get("Subject", ""), body=body, clean_reply_text=clean_body,
                    headers={"In-Reply-To": message.get("In-Reply-To", ""), "References": message.get("References", ""), "X-Provider-UID": uid},
                ))
        except ReplySyncStageError as exc:
            # Preserve only bounded timings and stage data for the UI/logs;
            # never add an IMAP response, credential, or message content.
            timings["total"] = round((time.monotonic() - started) * 1000)
            exc.diagnostics["timings_ms"] = dict(timings)
            _LOG.warning(
                "reply_sync_failed account=%s campaign=%s category=%s setup_ms=%s uid_search_ms=%s scanned_headers=%s matched_threads=%s full_message_fetches=%s total_ms=%s",
                sender_account_id, campaign_id, exc.diagnostics.get("category"), timings.get("imap_setup", 0),
                timings.get("uid_search", 0), scanned_headers, matched_threads, full_fetches, timings["total"],
            )
            raise
        finally:
            self._close_imap(client)
        stages["thread_matching"] = "PASS"
        timings["total"] = round((time.monotonic() - started) * 1000)
        _LOG.info("reply_sync account=%s campaign=%s setup_ms=%s uid_search_ms=%s scanned_headers=%s matched_threads=%s full_message_fetches=%s total_ms=%s",
                  sender_account_id, campaign_id, timings.get("imap_setup", 0), timings.get("uid_search", 0), scanned_headers, matched_threads, full_fetches, timings["total"])
        return ReplyFetchResult(messages, last_scanned_uid=last_scanned_uid,
                                mailbox_uidvalidity=mailbox_uidvalidity, checkpoint_reset=checkpoint_reset,
                                scanned_headers=scanned_headers, matched_threads=matched_threads,
                                full_message_fetches=full_fetches, timings_ms=timings,
                                stage_results=stages)

    def fetch_production_replies(self, *, sender_account_id: str, campaign_id: str, known_message_ids: set[str], allowed_senders: set[str], seen_uids: set[str]) -> list[InboundMessage]:
        """Read only replies tied to a Production outreach Message-ID.

        The IMAP search remains header constrained; exact thread and sender
        checks happen locally before content enters the reply classifier.
        """
        account = self._account(sender_account_id)
        if account["provider"] == "fake" or not known_message_ids:
            return []
        caps = _capabilities(account, self.registry)
        status = json.loads(account.get("connection_status_json") or "{}")
        if not caps.get("receive", False) or not caps.get("reply_monitor", False) or not status.get("receive", {}).get("ok"):
            raise EmailConnectorError("Reply sync is not ready for this Gmail account. Retry Gmail reply sync in Settings.")
        config, creds = _account_config(account), self._credential(account)
        if config.get("imap_security", "ssl") != "ssl":
            raise EmailConnectorError("IMAP must use SSL for reply monitoring.")
        allowed = {normalize_email(x) for x in allowed_senders}
        selected: set[bytes] = set(); messages: list[InboundMessage] = []
        try:
            with imaplib.IMAP4_SSL(config["imap_host"], int(config.get("imap_port", 993))) as client:
                self._authenticate_imap(client, account, config, creds)
                client.select(config.get("imap_folder") or "INBOX", readonly=True)
                for message_id in known_message_ids:
                    for header in ("In-Reply-To", "References"):
                        code, data = client.uid("search", None, "HEADER", header, message_id)
                        if code == "OK" and data and data[0]: selected.update(data[0].split())
                for uid_b in selected:
                    uid = uid_b.decode("ascii", "ignore")
                    if not uid or uid in seen_uids: continue
                    code, raw = client.uid("fetch", uid, "(RFC822)")
                    if code != "OK" or not raw or not raw[0]: continue
                    message = email.message_from_bytes(raw[0][1]); refs = " ".join([message.get("In-Reply-To", ""), message.get("References", "")])
                    sender = normalize_email(parseaddr(message.get("From", ""))[1])
                    if sender not in allowed or not (
                        self._message_id_matches(message.get("In-Reply-To", ""), known_message_ids)
                        or self._message_id_matches(message.get("References", ""), known_message_ids)
                    ): continue
                    messages.append(InboundMessage(message_id=message.get("Message-ID", f"imap-{campaign_id}-{uid}").strip(), sender_email=sender, subject=message.get("Subject", ""), body=self._message_text(message), clean_reply_text=self.clean_message_text(message), headers={"In-Reply-To":message.get("In-Reply-To", ""),"References":message.get("References", ""),"X-Provider-UID":uid,"X-Outreach-Agent-Production-Matched":"true"}))
        except (OSError, imaplib.IMAP4.error, CredentialStoreError) as exc:
            raise EmailConnectorError("Read-only Production reply monitoring failed.") from exc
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
            raise EmailConnectorError("Gmail sending is not ready. Test Sending in Settings before a real Test Email can be sent.")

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
            with self._smtp(account, config, creds) as client:
                client.send_message(msg)
        except (OSError, smtplib.SMTPException, CredentialStoreError) as exc:
            raise EmailConnectorError("Verification email could not be sent. No outreach email was attempted.") from exc
        return {"provider_message_id": msg["Message-ID"], "status": "sent", "provider": account["provider"], "mode": "VERIFICATION"}

    def send_test_email(self, **kwargs: Any) -> dict[str, Any]:
        return self.send_email(**kwargs)

    def send_email(self, *, sender: str, recipient: str, subject: str, body: str, live: bool, metadata: dict[str, Any], html_body: str | None = None, inline_assets: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        account_id = str(metadata.get("sender_account_id") or "")
        account = self._account(account_id)
        mode = str(metadata.get("mode") or "").upper()
        if live:
            # Production is reachable only from ProductionPilot after its fresh,
            # per-message fail-closed gate. Form values can never activate it.
            if mode != "PRODUCTION" or metadata.get("production_safety_gate") != "passed" or not metadata.get("queue_id") or not metadata.get("idempotency_key"):
                raise EmailConnectorError("Production send is blocked: a passed Production Safety Gate is required.")
            if account["provider"] == "fake":
                result = self.fake.send_email(sender=sender, recipient=recipient, subject=subject, body=body, live=True, metadata=metadata)
                return {**result, "provider": "fake", "mode": "PRODUCTION", "simulated": True}
            self._send_ready(account)
            config, creds = _account_config(account), self._credential(account)
            msg = EmailMessage(); msg["From"] = formataddr((account["name"], sender)); msg["To"] = recipient
            msg["Subject"] = subject; msg["Message-ID"] = make_msgid(domain="outreach-agent.local")
            msg["X-Outreach-Agent-Mode"] = "production"; msg["X-Outreach-Agent-Campaign"] = str(metadata.get("campaign_id") or "")
            msg["X-Outreach-Agent-Queue"] = str(metadata.get("queue_id") or "")
            msg.set_content(body)
            try:
                with self._smtp(account, config, creds) as client:
                    client.send_message(msg)
            except (OSError, smtplib.SMTPException, CredentialStoreError) as exc:
                raise EmailConnectorError("Production SMTP send failed. The queue item was not marked sent.") from exc
            return {"provider_message_id": msg["Message-ID"], "status": "sent", "provider": account["provider"], "mode": "PRODUCTION"}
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
        config, creds = _account_config(account), self._credential(account)
        # TEST and Production share the same rendered visible content. Safety
        # lives in the Campaign-bound destination, DB audit, and internal headers.
        message_id = make_msgid(domain="outreach-agent.local")
        if html_body:
            # Rich MIME is TEST-only in V1. Production keeps its existing
            # immutable plain snapshot and safety path unchanged.  Compose an
            # HTML alternative even when a rich message has no images; inline
            # assets are optional, not a reason to silently downgrade content.
            asset_bytes = {str(asset["asset_id"]): bytes(asset["bytes"]) for asset in (inline_assets or [])}
            snapshots = [{key: value for key, value in asset.items() if key != "bytes"} for asset in (inline_assets or [])]
            msg = compose_inline_email(
                sender=formataddr((account["name"], sender)), recipient=verified["email_address"], subject=subject,
                plain_body=body, html_body=html_body,
                assets=snapshots, asset_bytes=asset_bytes, headers={"Message-ID": message_id, "X-Outreach-Agent-Mode": "test", "X-Outreach-Agent-Test-Only": "true", "X-Outreach-Agent-Campaign": str(metadata.get("campaign_id") or "")},
            )
        else:
            msg = EmailMessage(); msg["From"] = formataddr((account["name"], sender)); msg["To"] = verified["email_address"]
            msg["Subject"] = subject; msg["Message-ID"] = message_id
            msg["X-Outreach-Agent-Mode"] = "test"; msg["X-Outreach-Agent-Test-Only"] = "true"; msg["X-Outreach-Agent-Campaign"] = str(metadata.get("campaign_id") or "")
            msg.set_content(body)
        try:
            with self._smtp(account, config, creds) as client:
                client.send_message(msg)
        except (OSError, smtplib.SMTPException, CredentialStoreError) as exc:
            raise EmailConnectorError("SMTP test send failed. No production recipient was attempted.") from exc
        return {"provider_message_id": msg["Message-ID"], "status": "sent", "provider": account["provider"], "test_only": True, "mode": "TEST"}

    def disconnect(self) -> None:
        return None
