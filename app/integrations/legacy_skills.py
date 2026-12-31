"""Stage 2E / AUD-P3-02: unified reply-gate wrapper around the authoritative vendor JS."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..reply import VERSION, gate_message


@dataclass(frozen=True)
class LegacySkillReview:
    bulk_email_skill: str = "fjd-authorized-bulk-email"
    reply_monitor_skill: str = "fjd-reply-monitor-feishu"
    reply_rules_version: str = VERSION
    bulk_send_boundary: str = "immutable JSONL queue + authorization manifest + per-recipient No-Go gate"


class LegacyReplyMonitorTool:
    """Compatibility wrapper delegating to the single authoritative reply gate."""

    def __init__(self) -> None:
        self.review = LegacySkillReview()

    def message_gate(self, *, subject: str, from_email: str, reply_text: str) -> dict[str, Any] | None:
        return gate_message(subject, from_email, reply_text)
