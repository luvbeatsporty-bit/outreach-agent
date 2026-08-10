from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Any

from ..reply import VERSION, gate_message


@dataclass(frozen=True)
class LegacySkillReview:
    bulk_email_skill: str = "fjd-authorized-bulk-email"
    reply_monitor_skill: str = "fjd-reply-monitor-feishu"
    reply_rules_version: str = VERSION
    bulk_send_boundary: str = "immutable JSONL queue + authorization manifest + per-recipient No-Go gate"


class LegacyReplyMonitorTool:
    """Small Tool-shaped wrapper around the supplied reply Skill's shared gate.

    It deliberately stops before Feishu side effects. The production adapter will
    call the Skill's mailbox scan/card routing only after campaign matching.
    """

    def __init__(self) -> None:
        self.review = LegacySkillReview()

    def message_gate(self, *, subject: str, from_email: str, reply_text: str) -> dict[str, Any] | None:
        return gate_message(subject, from_email, reply_text)

    def validate_vendored_rules(self, workspace: str | Path) -> dict[str, Any]:
        """Run the vendor's unchanged deterministic self-test locally (no mailbox/network call)."""
        script = Path(workspace) / "vendor" / "fjd-reply-monitor-feishu" / "scripts" / "self_test_shared_rules.js"
        completed = subprocess.run(["node", str(script)], capture_output=True, text=True, check=False, timeout=30)
        return {"ok": completed.returncode == 0, "returncode": completed.returncode, "output": (completed.stdout + completed.stderr).strip()[-2000:]}


class LegacyBulkEmailTool:
    """Safety boundary for the supplied authorized bulk-email Skill.

    Phase 1 exposes the boundary and never claims a real send. A future adapter
    must invoke the bundled validator immediately before each external send.
    """

    def __init__(self) -> None:
        self.review = LegacySkillReview()

    def preflight_contract(self) -> dict[str, Any]:
        return {
            "authorization_required": True,
            "immutable_queue_required": True,
            "queue_sha256_required": True,
            "per_recipient_nogo_required": True,
            "append_only_results_required": True,
            "real_send_enabled": False,
        }
