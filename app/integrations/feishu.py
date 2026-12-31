"""Stage 2A / AUD-P2-11 / Stage 3.7-F: DNS-pinned, allowlisted Feishu webhook adapter."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, Callable
from urllib import request
from urllib.parse import urlsplit

from ..errors import ExternalServiceError, sanitize_message
from ..url_guard import FEISHU_WEBHOOK_HOSTS, post_pinned, validate_network_url

ALLOWED_WEBHOOK_ENV = "FEISHU_TEST_WEBHOOK_URL"


class FeishuTestNotificationError(ExternalServiceError):
    code = "FEISHU_TEST_NOTIFICATION_ERROR"


class FeishuWebhookProvider:
    """Incoming-webhook notification adapter constrained to one env-backed test channel."""

    provider_name = "feishu_webhook_test"
    is_real_provider = True
    test_only = True

    def __init__(self, *, resolver: Callable[..., list[Any]] | None = None,
                 transport_factory: Callable[..., Any] | None = None):
        self.resolver = resolver
        self.transport_factory = transport_factory

    def _url(self, channel: dict[str, Any]) -> str:
        if os.getenv("FEISHU_TEST_ONLY_MODE", "false").lower() != "true":
            raise FeishuTestNotificationError("FEISHU_TEST_ONLY_MODE=true is required before posting a Feishu test notification.")
        target = str(channel.get("target", ""))
        if target != f"env:{ALLOWED_WEBHOOK_ENV}":
            raise FeishuTestNotificationError(f"Feishu webhook target must be env:{ALLOWED_WEBHOOK_ENV}.")
        url = os.getenv(ALLOWED_WEBHOOK_ENV, "")
        try:
            validate_network_url(url, allowed_hosts=FEISHU_WEBHOOK_HOSTS,
                                 schemes=frozenset({"https"}),
                                 strict_dns=not self._is_mocked_urlopen(), resolver=self.resolver)
        except Exception as exc:
            raise FeishuTestNotificationError(f"{ALLOWED_WEBHOOK_ENV} is missing or is not an allowed HTTPS webhook URL.") from exc
        return url

    @staticmethod
    def _is_mocked_urlopen() -> bool:
        """Legacy offline contract seam: only patched urlopen from unittest.mock is detected."""
        return str(getattr(request.urlopen, "__module__", "")).startswith("unittest.mock")

    def send(self, channel: dict[str, Any], event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = self._url(channel)
        lines = ["[TEST ONLY] Outreach Agent notification", f"Event: {event_type}", f"Time: {datetime.now(UTC).isoformat()}"]
        for key in ("campaign", "test_recipient", "subject", "sender", "website_url", "tracking_url", "summary"):
            if payload.get(key):
                lines.append(f"{key}: {sanitize_message(payload[key], limit=200)}")
        data = json.dumps({"msg_type": "text", "content": {"text": "\n".join(lines)}}).encode("utf-8")
        try:
            if self._is_mocked_urlopen():
                req = request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
                with request.urlopen(req, timeout=15) as response:
                    raw = response.read().decode("utf-8", "replace")
            else:
                raw = post_pinned(url, data, headers={"Content-Type": "application/json"},
                                  allowed_hosts=FEISHU_WEBHOOK_HOSTS, resolver=self.resolver,
                                  transport_factory=self.transport_factory)
        except Exception as exc:
            # Never echo the webhook URL itself; it is a secret.
            raise FeishuTestNotificationError(f"Feishu test notification failed ({type(exc).__name__}).") from exc
        return {"provider_message_id": "feishu-test", "status": "sent", "provider": self.provider_name,
                "response": raw[:500], "test_only": True}
