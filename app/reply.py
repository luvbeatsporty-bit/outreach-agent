from __future__ import annotations

import re
from typing import Any

# Compatibility semantics with the supplied
# fjd-reply-monitor-feishu 2026-08-04.7-human-reply-register shared gate.
VERSION = "2026-08-04.7-human-reply-register"

_OPT_OUT = re.compile(r"\b(unsubscribe|remove\s+(?:me|us)|stop\s+(?:emailing|contacting)|do\s+not\s+contact|don't\s+contact|please\s+cease|delete\s+(?:my|our)\s+(?:data|information)|this\s+is\s+spam|report\s+(?:this|you)\s+as\s+spam)\b", re.I)
_BOUNCE = re.compile(r"\b(undeliverable|undelivered|delivery status notification|delivery failure|failure notice|mail delivery subsystem|returned mail|recipient address rejected|mailbox unavailable|mailbox full|user unknown|host not found|address not found|message blocked|mailer-daemon|postmaster|550|5\.1\.1|5\.4\.1)\b", re.I)
_AUTO = re.compile(r"\b(automatic reply|auto[- ]?reply|autoresponder|out of office|\booo\b|vacation|annual leave|away from (?:the )?office|office closed|no access to (?:my )?email)\b", re.I)
_SYSTEM = re.compile(r"\b(ticket|support portal|case number|request number|reference number|your request has been received|auto-generated|automated response|portal notification|security notification)\b", re.I)
_MARKETING = re.compile(r"\b(newsletter|special offer|limited[- ]time offer|advertisement|advertising opportunity|book your stand|promote your business|buy our)\b", re.I)


def gate_message(subject: str, from_email: str, reply_text: str, body_text: str = "") -> dict[str, Any] | None:
    reply = reply_text or body_text or ""
    envelope = f"{subject}\n{from_email}\n{reply}"
    if _OPT_OUT.search(reply):
        return {"category": "explicit_opt_out_or_complaint", "kind": "suppression", "effective_reply": False, "should_forward": False, "next_action": "suppress"}
    if _BOUNCE.search(envelope):
        return {"category": "bounce_or_delivery_failure", "kind": "invalid", "effective_reply": False, "should_forward": False, "next_action": "log_only"}
    if _AUTO.search(envelope):
        return {"category": "automatic_reply_or_ooo", "kind": "invalid", "effective_reply": False, "should_forward": False, "next_action": "log_only"}
    if _SYSTEM.search(envelope):
        return {"category": "ticket_or_system_message", "kind": "invalid", "effective_reply": False, "should_forward": False, "next_action": "log_only"}
    if _MARKETING.search(envelope):
        return {"category": "unsolicited_marketing_or_advertising", "kind": "invalid", "effective_reply": False, "should_forward": False, "next_action": "log_only"}
    return None
