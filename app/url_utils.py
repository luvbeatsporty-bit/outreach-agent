"""Safe, deterministic URL helpers for Website Resources and tracking redirects."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_ALLOWED_SCHEMES = {"http", "https"}


def normalize_website_url(value: str) -> str:
    """Normalize an operator-owned Website Resource without making a network call.

    A bare host is treated as HTTPS.  Only normal web URLs are accepted: a
    tracking redirect must never target executable/browser-local schemes.
    """
    candidate = str(value or "").strip()
    if not candidate:
        raise ValueError("Website URL is required.")
    if any(ord(char) < 32 or ord(char) == 127 for char in candidate):
        raise ValueError("Website URL must not contain control characters.")
    # An explicit URI scheme must be parsed as-is so `javascript:`, `data:`,
    # and `file:` are rejected rather than accidentally treated as host names.
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", candidate) is None:
        candidate = "https://" + candidate
    try:
        parts = urlsplit(candidate)
        hostname = parts.hostname
    except ValueError as exc:
        raise ValueError("Website URL must be a valid http:// or https:// URL.") from exc
    if (parts.scheme.lower() not in _ALLOWED_SCHEMES or not parts.netloc or not hostname
            or any(char.isspace() for char in parts.netloc)):
        raise ValueError("Website URL must be a valid http:// or https:// URL.")
    if parts.username or parts.password:
        raise ValueError("Website URL must not contain embedded credentials.")
    # Preserve an intentional path/query/fragment.  Lowercasing only the scheme
    # avoids silently changing a user-owned path or query value.
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "/", parts.query, parts.fragment))


def merge_tracking_utm(base_url: str, *, campaign_slug: str, template_id: str | None = None,
                       template_version: int | None = None) -> str:
    """Merge system-owned campaign UTM fields into an already-valid Website URL."""
    normalized = normalize_website_url(base_url)
    parts = urlsplit(normalized)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params.update({
        "utm_source": "outreach_agent",
        "utm_medium": "email",
        "utm_campaign": campaign_slug,
    })
    if template_id:
        content = f"template-{template_id}"
        if template_version is not None:
            content += f"-v{int(template_version)}"
        params["utm_content"] = content
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))
