from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any
from urllib import request


class FeishuTestNotificationError(RuntimeError):
    pass


class FeishuWebhookProvider:
    """Incoming-webhook notification adapter, constrained to an env-backed test channel."""

    provider_name = "feishu_webhook_test"
    is_real_provider = True
    test_only = True

    def _url(self, channel: dict[str, Any]) -> str:
        if os.getenv("FEISHU_TEST_ONLY_MODE", "false").lower() != "true":
            raise FeishuTestNotificationError("FEISHU_TEST_ONLY_MODE=true is required before posting a Feishu test notification.")
        target = str(channel.get("target", ""))
        if not target.startswith("env:"):
            raise FeishuTestNotificationError("Feishu webhook target must be an environment-variable reference, e.g. env:FEISHU_TEST_WEBHOOK_URL.")
        variable = target.removeprefix("env:")
        url = os.getenv(variable, "")
        if not url.startswith("https://"):
            raise FeishuTestNotificationError(f"{variable} is missing or is not an HTTPS webhook URL.")
        return url

    def send(self, channel: dict[str, Any], event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = self._url(channel)
        lines = ["[TEST ONLY] Outreach Agent notification", f"Event: {event_type}", f"Time: {datetime.now(UTC).isoformat()}"]
        for key in ("campaign", "test_recipient", "subject", "sender", "website_url", "tracking_url", "summary"):
            if payload.get(key):
                lines.append(f"{key}: {payload[key]}")
        data = json.dumps({"msg_type": "text", "content": {"text": "\n".join(lines)}}).encode("utf-8")
        req = request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with request.urlopen(req, timeout=15) as response:
                raw = response.read().decode("utf-8", "replace")
        except OSError as exc:
            raise FeishuTestNotificationError(f"Feishu test notification failed: {exc}") from exc
        return {"provider_message_id": "feishu-test", "status": "sent", "provider": self.provider_name, "response": raw[:500], "test_only": True}
