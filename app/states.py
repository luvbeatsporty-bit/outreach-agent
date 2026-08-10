from __future__ import annotations

from enum import Enum


class CampaignState(str, Enum):
    NEW = "NEW"
    DISCOVERING = "DISCOVERING"
    DISCOVERED = "DISCOVERED"
    QUALIFYING = "QUALIFYING"
    RESEARCHING = "RESEARCHING"
    RESEARCH_AMBIGUOUS = "RESEARCH_AMBIGUOUS"
    RESEARCHED = "RESEARCHED"
    CONTACT_RESEARCH = "CONTACT_RESEARCH"
    CONTACT_FOUND = "CONTACT_FOUND"
    CONTACT_NOT_FOUND = "CONTACT_NOT_FOUND"
    DRAFTED = "DRAFTED"
    TEST_READY = "TEST_READY"
    TEST_SENT = "TEST_SENT"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    SENDING = "SENDING"
    SENT = "SENT"
    WAITING_REPLY = "WAITING_REPLY"
    MESSAGE_RECEIVED = "MESSAGE_RECEIVED"
    AUTO_REPLY_IGNORED = "AUTO_REPLY_IGNORED"
    BOUNCED = "BOUNCED"
    HUMAN_REPLY = "HUMAN_REPLY"
    CLASSIFIED = "CLASSIFIED"
    ROUTED_TO_SALES = "ROUTED_TO_SALES"
    REDIRECTED = "REDIRECTED"
    SUPPRESSED = "SUPPRESSED"
    FOLLOW_UP_PENDING = "FOLLOW_UP_PENDING"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    FAILED = "FAILED"


_ALLOWED: dict[str, set[str]] = {
    CampaignState.NEW: {CampaignState.DISCOVERING, CampaignState.FAILED},
    CampaignState.DISCOVERING: {CampaignState.DISCOVERED, CampaignState.FAILED},
    CampaignState.DISCOVERED: {CampaignState.QUALIFYING, CampaignState.RESEARCHING, CampaignState.FAILED},
    CampaignState.QUALIFYING: {CampaignState.RESEARCHING, CampaignState.RESEARCH_AMBIGUOUS, CampaignState.FAILED},
    CampaignState.RESEARCHING: {CampaignState.RESEARCHED, CampaignState.RESEARCH_AMBIGUOUS, CampaignState.FAILED},
    CampaignState.RESEARCH_AMBIGUOUS: {CampaignState.RESEARCHING, CampaignState.FAILED},
    CampaignState.RESEARCHED: {CampaignState.CONTACT_RESEARCH, CampaignState.DRAFTED, CampaignState.FAILED},
    CampaignState.CONTACT_RESEARCH: {CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND, CampaignState.FAILED},
    CampaignState.CONTACT_FOUND: {CampaignState.DRAFTED, CampaignState.FAILED},
    CampaignState.CONTACT_NOT_FOUND: {CampaignState.DRAFTED, CampaignState.FAILED},
    CampaignState.DRAFTED: {CampaignState.TEST_READY, CampaignState.FAILED},
    CampaignState.TEST_READY: {CampaignState.TEST_SENT, CampaignState.FAILED},
    CampaignState.TEST_SENT: {CampaignState.AWAITING_APPROVAL, CampaignState.FAILED},
    CampaignState.AWAITING_APPROVAL: {CampaignState.APPROVED, CampaignState.FAILED},
    CampaignState.APPROVED: {CampaignState.SENDING, CampaignState.FAILED},
    CampaignState.SENDING: {CampaignState.SENT, CampaignState.FAILED},
    CampaignState.SENT: {CampaignState.WAITING_REPLY, CampaignState.MESSAGE_RECEIVED, CampaignState.FAILED},
    CampaignState.WAITING_REPLY: {CampaignState.MESSAGE_RECEIVED, CampaignState.FOLLOW_UP_PENDING, CampaignState.FAILED},
    CampaignState.MESSAGE_RECEIVED: {CampaignState.AUTO_REPLY_IGNORED, CampaignState.BOUNCED, CampaignState.HUMAN_REPLY, CampaignState.SUPPRESSED, CampaignState.FAILED},
    CampaignState.HUMAN_REPLY: {CampaignState.CLASSIFIED, CampaignState.HUMAN_REVIEW, CampaignState.SUPPRESSED, CampaignState.REDIRECTED, CampaignState.ROUTED_TO_SALES, CampaignState.FOLLOW_UP_PENDING, CampaignState.FAILED},
    CampaignState.CLASSIFIED: {CampaignState.ROUTED_TO_SALES, CampaignState.REDIRECTED, CampaignState.SUPPRESSED, CampaignState.HUMAN_REVIEW, CampaignState.FOLLOW_UP_PENDING, CampaignState.FAILED},
    CampaignState.ROUTED_TO_SALES: {CampaignState.FOLLOW_UP_PENDING, CampaignState.FAILED},
    CampaignState.REDIRECTED: {CampaignState.CONTACT_RESEARCH, CampaignState.FAILED},
    CampaignState.SUPPRESSED: set(),
    CampaignState.FOLLOW_UP_PENDING: {CampaignState.SENDING, CampaignState.FAILED},
    CampaignState.AUTO_REPLY_IGNORED: {CampaignState.WAITING_REPLY, CampaignState.FAILED},
    CampaignState.BOUNCED: set(),
    CampaignState.HUMAN_REVIEW: {CampaignState.CLASSIFIED, CampaignState.FAILED},
    CampaignState.FAILED: set(),
}


def can_transition(current: str, target: str) -> bool:
    return target in _ALLOWED.get(current, set())


def assert_transition(current: str, target: str) -> None:
    if current == target:
        return
    if not can_transition(current, target):
        raise ValueError(f"Invalid campaign transition: {current} -> {target}")
