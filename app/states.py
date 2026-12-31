"""Stage 2B / AUD-P1-02, AUD-P3-03: complete Campaign & Contact state machines.

All state writes from business code must go through ``assert_transition`` or
``assert_contact_transition``. Terminal states are explicit; failure and recovery
paths are first-class transitions with auditable reasons.
"""
from __future__ import annotations

from enum import Enum


class CampaignState(str, Enum):
    NEW = "NEW"
    PLANNING = "PLANNING"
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
    PARTIAL_SENT = "PARTIAL_SENT"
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
    RETRYING = "RETRYING"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


_REPLY_ACTIVE = {
    CampaignState.WAITING_REPLY, CampaignState.MESSAGE_RECEIVED, CampaignState.CLASSIFIED,
    CampaignState.HUMAN_REPLY, CampaignState.ROUTED_TO_SALES, CampaignState.REDIRECTED,
    CampaignState.HUMAN_REVIEW, CampaignState.FOLLOW_UP_PENDING, CampaignState.AUTO_REPLY_IGNORED,
}

_ALLOWED: dict[CampaignState, set[CampaignState]] = {
    CampaignState.NEW: {CampaignState.PLANNING, CampaignState.DISCOVERING, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.PLANNING: {CampaignState.DISCOVERING, CampaignState.RESEARCHED, CampaignState.DRAFTED, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.DISCOVERING: {CampaignState.QUALIFYING, CampaignState.DISCOVERED, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.DISCOVERED: {CampaignState.QUALIFYING, CampaignState.RESEARCHING, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.QUALIFYING: {CampaignState.RESEARCHING, CampaignState.DISCOVERED, CampaignState.RESEARCH_AMBIGUOUS, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.RESEARCHING: {CampaignState.RESEARCHED, CampaignState.RESEARCH_AMBIGUOUS, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.RESEARCH_AMBIGUOUS: {CampaignState.RESEARCHING, CampaignState.RESEARCHED, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.RESEARCHED: {CampaignState.CONTACT_RESEARCH, CampaignState.DRAFTED, CampaignState.RESEARCH_AMBIGUOUS, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.CONTACT_RESEARCH: {CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.CONTACT_FOUND: {CampaignState.DRAFTED, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.CONTACT_NOT_FOUND: {CampaignState.DRAFTED, CampaignState.CONTACT_RESEARCH, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.DRAFTED: {CampaignState.TEST_READY, CampaignState.RESEARCHED, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.TEST_READY: {CampaignState.TEST_SENT, CampaignState.DRAFTED, CampaignState.FAILED, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    CampaignState.TEST_SENT: {CampaignState.AWAITING_APPROVAL, CampaignState.TEST_READY, CampaignState.FAILED, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    CampaignState.AWAITING_APPROVAL: {CampaignState.APPROVED, CampaignState.FAILED, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    CampaignState.APPROVED: {CampaignState.SENDING, CampaignState.FAILED, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    CampaignState.SENDING: {CampaignState.SENT, CampaignState.PARTIAL_SENT, CampaignState.FAILED, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    # Stage 3.9 P3-04: PARTIAL_SENT recovery allows SENDING (resume) and RETRYING
    # (retry dispatch), matching CampaignEngine.retry()'s accepted status set.
    CampaignState.PARTIAL_SENT: {CampaignState.SENDING, CampaignState.RETRYING, CampaignState.SENT, CampaignState.FAILED, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    CampaignState.SENT: {CampaignState.WAITING_REPLY, CampaignState.MESSAGE_RECEIVED, CampaignState.PARTIAL_SENT, CampaignState.FAILED, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    CampaignState.WAITING_REPLY: {*(_REPLY_ACTIVE - {CampaignState.WAITING_REPLY}), CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.MESSAGE_RECEIVED: {*(_REPLY_ACTIVE - {CampaignState.MESSAGE_RECEIVED}), CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.CLASSIFIED: {*(_REPLY_ACTIVE - {CampaignState.CLASSIFIED}), CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.HUMAN_REPLY: {*(_REPLY_ACTIVE - {CampaignState.HUMAN_REPLY}), CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.ROUTED_TO_SALES: {*(_REPLY_ACTIVE - {CampaignState.ROUTED_TO_SALES}), CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.REDIRECTED: {*(_REPLY_ACTIVE - {CampaignState.REDIRECTED}), CampaignState.CONTACT_RESEARCH, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.HUMAN_REVIEW: {*(_REPLY_ACTIVE - {CampaignState.HUMAN_REVIEW}), CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.FOLLOW_UP_PENDING: {*(_REPLY_ACTIVE - {CampaignState.FOLLOW_UP_PENDING}), CampaignState.SENDING, CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.AUTO_REPLY_IGNORED: {*(_REPLY_ACTIVE - {CampaignState.AUTO_REPLY_IGNORED}), CampaignState.FAILED, CampaignState.CANCELLED},
    CampaignState.BOUNCED: set(),
    CampaignState.SUPPRESSED: set(),
    # Recovery states: only entered from FAILED or PARTIAL_SENT, never implicitly.
    CampaignState.RETRYING: {
        CampaignState.DISCOVERING, CampaignState.DISCOVERED, CampaignState.QUALIFYING,
        CampaignState.RESEARCHING, CampaignState.RESEARCHED, CampaignState.CONTACT_RESEARCH,
        CampaignState.DRAFTED, CampaignState.TEST_READY, CampaignState.TEST_SENT,
        CampaignState.APPROVED, CampaignState.SENDING, CampaignState.PARTIAL_SENT,
        CampaignState.SENT, CampaignState.FAILED, CampaignState.CANCELLED,
    },
    CampaignState.FAILED: {CampaignState.RETRYING, CampaignState.CANCELLED, CampaignState.HUMAN_REVIEW},
    CampaignState.CANCELLED: set(),
}


class ContactState(str, Enum):
    DISCOVERED = "DISCOVERED"
    QUALIFIED = "QUALIFIED"
    EXCLUDED = "EXCLUDED"
    UNCERTAIN = "UNCERTAIN"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    CONTACT_FOUND = "CONTACT_FOUND"
    CONTACT_NOT_FOUND = "CONTACT_NOT_FOUND"
    DRAFTED = "DRAFTED"
    TEST_SENT = "TEST_SENT"
    SENT = "SENT"
    MESSAGE_RECEIVED = "MESSAGE_RECEIVED"
    CLASSIFIED = "CLASSIFIED"
    HUMAN_REPLY = "HUMAN_REPLY"
    ROUTED_TO_SALES = "ROUTED_TO_SALES"
    REDIRECTED = "REDIRECTED"
    AUTO_REPLY_IGNORED = "AUTO_REPLY_IGNORED"
    BOUNCED = "BOUNCED"
    SUPPRESSED = "SUPPRESSED"
    FOLLOW_UP_PENDING = "FOLLOW_UP_PENDING"
    FAILED = "FAILED"


_CONTACT_ALLOWED: dict[ContactState, set[ContactState]] = {
    ContactState.DISCOVERED: {ContactState.QUALIFIED, ContactState.EXCLUDED, ContactState.UNCERTAIN, ContactState.CONTACT_FOUND, ContactState.CONTACT_NOT_FOUND, ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.QUALIFIED: {ContactState.CONTACT_FOUND, ContactState.CONTACT_NOT_FOUND, ContactState.HUMAN_REVIEW, ContactState.DRAFTED, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.EXCLUDED: {ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.UNCERTAIN: {ContactState.QUALIFIED, ContactState.EXCLUDED, ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.HUMAN_REVIEW: {ContactState.CONTACT_FOUND, ContactState.CONTACT_NOT_FOUND, ContactState.DRAFTED, ContactState.ROUTED_TO_SALES, ContactState.REDIRECTED, ContactState.CLASSIFIED, ContactState.SUPPRESSED, ContactState.BOUNCED, ContactState.FAILED},
    ContactState.CONTACT_FOUND: {ContactState.DRAFTED, ContactState.TEST_SENT, ContactState.SENT, ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.BOUNCED, ContactState.FAILED},
    ContactState.CONTACT_NOT_FOUND: {ContactState.CONTACT_FOUND, ContactState.HUMAN_REVIEW, ContactState.DRAFTED, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.DRAFTED: {ContactState.TEST_SENT, ContactState.SENT, ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.BOUNCED, ContactState.FAILED},
    ContactState.TEST_SENT: {ContactState.SENT, ContactState.MESSAGE_RECEIVED, ContactState.AUTO_REPLY_IGNORED, ContactState.BOUNCED, ContactState.SUPPRESSED, ContactState.HUMAN_REVIEW, ContactState.FAILED},
    ContactState.SENT: {ContactState.MESSAGE_RECEIVED, ContactState.AUTO_REPLY_IGNORED, ContactState.BOUNCED, ContactState.SUPPRESSED, ContactState.ROUTED_TO_SALES, ContactState.REDIRECTED, ContactState.HUMAN_REVIEW, ContactState.FOLLOW_UP_PENDING, ContactState.FAILED},
    ContactState.MESSAGE_RECEIVED: {ContactState.CLASSIFIED, ContactState.HUMAN_REPLY, ContactState.AUTO_REPLY_IGNORED, ContactState.BOUNCED, ContactState.SUPPRESSED, ContactState.HUMAN_REVIEW, ContactState.FAILED},
    ContactState.CLASSIFIED: {ContactState.ROUTED_TO_SALES, ContactState.REDIRECTED, ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.FOLLOW_UP_PENDING, ContactState.FAILED},
    ContactState.HUMAN_REPLY: {ContactState.CLASSIFIED, ContactState.ROUTED_TO_SALES, ContactState.REDIRECTED, ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.ROUTED_TO_SALES: {ContactState.MESSAGE_RECEIVED, ContactState.FOLLOW_UP_PENDING, ContactState.HUMAN_REVIEW, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.REDIRECTED: {ContactState.CONTACT_FOUND, ContactState.HUMAN_REVIEW, ContactState.MESSAGE_RECEIVED, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.AUTO_REPLY_IGNORED: {ContactState.MESSAGE_RECEIVED, ContactState.SENT, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.FOLLOW_UP_PENDING: {ContactState.DRAFTED, ContactState.SENT, ContactState.SUPPRESSED, ContactState.FAILED},
    ContactState.BOUNCED: set(),
    ContactState.SUPPRESSED: set(),
    ContactState.FAILED: {ContactState.CONTACT_FOUND, ContactState.HUMAN_REVIEW, ContactState.DRAFTED, ContactState.SENT},
}


def _normalize(value: str | Enum) -> str:
    return value.value if isinstance(value, Enum) else str(value)


def can_transition(current: str, target: str) -> bool:
    return _normalize(target) in {s.value for s in _ALLOWED.get(CampaignState(_normalize(current)), set())}


def assert_transition(current: str, target: str) -> None:
    cur, tgt = _normalize(current), _normalize(target)
    if cur == tgt:
        return
    try:
        allowed = {s.value for s in _ALLOWED[CampaignState(cur)]}
    except ValueError as exc:
        raise ValueError(f"Unknown campaign state: {cur}") from exc
    if tgt not in allowed:
        raise ValueError(f"Invalid campaign transition: {cur} -> {tgt}")


def can_contact_transition(current: str, target: str) -> bool:
    return _normalize(target) in {s.value for s in _CONTACT_ALLOWED.get(ContactState(_normalize(current)), set())}


def assert_contact_transition(current: str, target: str) -> None:
    cur, tgt = _normalize(current), _normalize(target)
    if cur == tgt:
        return
    try:
        allowed = {s.value for s in _CONTACT_ALLOWED[ContactState(cur)]}
    except ValueError as exc:
        raise ValueError(f"Unknown contact state: {cur}") from exc
    if tgt not in allowed:
        raise ValueError(f"Invalid contact transition: {cur} -> {tgt}")


def campaign_allowed_graph() -> dict[str, list[str]]:
    return {s.value: sorted(t.value for t in targets) for s, targets in _ALLOWED.items()}


def contact_allowed_graph() -> dict[str, list[str]]:
    return {s.value: sorted(t.value for t in targets) for s, targets in _CONTACT_ALLOWED.items()}
