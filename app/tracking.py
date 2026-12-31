"""Stage 2C / AUD-P1-09: safe destination validation for tracking links and redirects."""
from __future__ import annotations

import os
import uuid
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .db import Database, utc_now
from .errors import ValidationError
from .url_guard import validate_network_url


def _private_allowed() -> bool:
    return os.getenv("OUTREACH_ALLOW_PRIVATE_TRACKING_DESTINATIONS", "false").lower() == "true"


def validate_destination_url(url: str, *, allow_private: bool | None = None,
                             resolver: Callable[..., list[Any]] | None = None) -> str:
    """Reject dangerous schemes, credentials and DNS-resolved internal targets."""
    private_ok = _private_allowed() if allow_private is None else allow_private
    try:
        validate_network_url(url, allow_private=private_ok, strict_dns=False, resolver=resolver)
    except ValidationError as exc:
        # Preserve stable error messages expected by existing contract tests.
        msg = str(exc)
        if "control characters" in msg:
            raise ValidationError("destination_url contains control characters") from exc
        if "whitespace" in msg:
            raise ValidationError("destination_url contains whitespace") from exc
        if "Unsafe URL scheme" in msg:
            raise ValidationError(f"Unsafe destination scheme: {urlsplit(url).scheme or '(empty)'}") from exc
        if "non-empty host" in msg:
            raise ValidationError("destination_url must have a non-empty host") from exc
        if "embedded credentials" in msg:
            raise ValidationError("destination_url must not contain embedded credentials") from exc
        if "Internal/local" in msg:
            raise ValidationError("Internal/local destinations are not allowed") from exc
        if "Private/loopback" in msg or "resolves to" in msg:
            raise ValidationError("Private/loopback/link-local destinations are not allowed") from exc
        raise
    return url


class TrackingService:
    def __init__(self, db: Database, base_url: str = "https://tracking.invalid",
                 resolver: Callable[..., list[Any]] | None = None):
        self.db = db
        self.base_url = base_url.rstrip("/")
        self.resolver = resolver

    def create_link(self, campaign_id: str, destination_url: str, *, company_id: str | None = None, contact_id: str | None = None,
                    country: str = "", admin_level_1: str = "", city: str = "", customer_type: str = "",
                    template_id: str | None = None, template_version: int | None = None, sender_account_id: str | None = None) -> dict[str, str]:
        validated = validate_destination_url(destination_url, resolver=self.resolver)
        token = uuid.uuid4().hex
        params = {"utm_source": "ai_outreach", "utm_medium": "email", "utm_campaign": campaign_id}
        if template_id:
            params["utm_content"] = template_id
        parts = urlsplit(validated)
        final_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode({**dict(parse_qsl(parts.query)), **params}), parts.fragment))
        tracking_url = f"{self.base_url}/c/{token}"
        self.db.execute("INSERT INTO tracking_links(id,campaign_id,company_id,contact_id,destination_url,tracking_url,country,admin_level_1,city,customer_type,template_id,template_version,sender_account_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (token, campaign_id, company_id, contact_id, final_url, tracking_url, country, admin_level_1, city, customer_type, template_id, template_version, sender_account_id, utc_now()))
        self.db.audit("Tracking Link Generated", campaign_id, "tracking_link", token, {"destination_url": final_url})
        return {"id": token, "tracking_url": tracking_url, "destination_url": final_url}

    def click(self, token: str, user_agent: str = "fake-browser") -> str:
        row = self.db.fetchone("SELECT destination_url, campaign_id FROM tracking_links WHERE id=?", (token,))
        if not row:
            raise KeyError(token)
        try:
            destination = validate_destination_url(row["destination_url"], resolver=self.resolver)
        except ValidationError as exc:
            self.db.audit("Unsafe Redirect Blocked", row["campaign_id"], "tracking_link", token, {"reason": str(exc)})
            raise
        self.db.execute("INSERT INTO tracking_clicks(tracking_link_id,clicked_at,user_agent) VALUES(?,?,?)", (token, utc_now(), user_agent[:300]))
        self.db.audit("Click Received", row["campaign_id"], "tracking_link", token, {"user_agent": user_agent[:200]})
        return destination
