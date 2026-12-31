"""Stage 3.5-E/I: startup crash recovery and manual unknown-send resolution.

Recovery never resends an email or replays an external side effect. It converts
expired in-flight intents into explicit UNKNOWN/retryable states so a human can
verify or safely retry.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from .db import utc_now
from .errors import ValidationError
from .states import CampaignState, can_transition

UNKNOWN_VERDICTS = frozenset({"CONFIRMED_SENT", "CONFIRMED_NOT_SENT", "UNKNOWN"})
# Stage 3.7-E: one canonical internal status for unknown send outcomes.
# Legacy 'unknown' rows are accepted only at read boundaries for compatibility.
SEND_UNKNOWN_STATUS = "unknown_result"
SEND_UNKNOWN_LEGACY_STATUSES = frozenset({"unknown", "unknown_result"})
SEND_UNKNOWN_REPORT_STATUS = "unknown"


def recovery_lease_seconds() -> int:
    try:
        return max(1, int(os.getenv("OUTREACH_RECOVERY_LEASE_SECONDS", "90")))
    except ValueError:
        return 90


def recovery_lease_until() -> str:
    return (datetime.now(UTC) + timedelta(seconds=recovery_lease_seconds())).isoformat()


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        value = datetime.fromisoformat(str(ts))
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    except ValueError:
        return None


def _is_expired(row: Any, *, fallback_field: str, now_dt: datetime, lease_seconds: int) -> bool:
    lease = _parse(row["lease_until"] if "lease_until" in row.keys() else None)
    if lease is not None:
        return lease <= now_dt
    started = _parse(row[fallback_field] if fallback_field in row.keys() else None)
    if started is None:
        return False
    return (now_dt - started) >= timedelta(seconds=lease_seconds)


def recovery_status(db, *, now: str | None = None, lease_seconds: int | None = None) -> dict[str, int]:
    """Stage 3.7-F P3-02: read-only preview of orphan candidates; never writes."""
    now = now or utc_now()
    now_dt = _parse(now) or datetime.now(UTC)
    lease = recovery_lease_seconds() if lease_seconds is None else int(lease_seconds)
    counts = {"sending_to_unknown": 0, "inbound_processing_to_failed": 0, "stale_agent_tasks": 0}
    for row in db.fetchall("SELECT * FROM send_attempts WHERE status='sending'"):
        if _is_expired(row, fallback_field="started_at", now_dt=now_dt, lease_seconds=lease):
            counts["sending_to_unknown"] += 1
    for row in db.fetchall("SELECT * FROM inbound_messages WHERE processing_status='processing'"):
        if _is_expired(row, fallback_field="received_at", now_dt=now_dt, lease_seconds=lease):
            counts["inbound_processing_to_failed"] += 1
    for row in db.fetchall("SELECT * FROM agent_tasks WHERE status='running'"):
        if not _is_expired(row, fallback_field="updated_at", now_dt=now_dt, lease_seconds=lease):
            continue
        hb = _parse(row["heartbeat_at"] if "heartbeat_at" in row.keys() else None)
        lease_ts = _parse(row["lease_until"] if "lease_until" in row.keys() else None)
        if hb is not None and (now_dt - hb) <= timedelta(seconds=lease) and (lease_ts is None or lease_ts >= hb):
            continue
        counts["stale_agent_tasks"] += 1
    return counts


def recover_startup(db, *, now: str | None = None, lease_seconds: int | None = None) -> dict[str, int]:
    """Reconcile orphaned in-flight states. Never performs external calls or resends."""
    now = now or utc_now()
    now_dt = _parse(now) or datetime.now(UTC)
    lease = recovery_lease_seconds() if lease_seconds is None else int(lease_seconds)
    counts = {"sending_to_unknown": 0, "inbound_processing_to_failed": 0, "stale_agent_tasks": 0}
    db.audit("Recovery Check Started", None, "recovery", "startup",
             {"now": now, "lease_seconds": lease, "automatic_resend": False, "trigger": "explicit_operator"})
    with db.transaction(immediate=True):
        for row in db.fetchall("SELECT * FROM send_attempts WHERE status='sending'"):
            if not _is_expired(row, fallback_field="started_at", now_dt=now_dt, lease_seconds=lease):
                continue
            message = "Process crashed while sending; external delivery outcome is unknown. Manual verification required; no automatic retry."
            db.execute(
                "UPDATE send_attempts SET status=?,resolution_status='UNKNOWN',"
                "error_code='RECOVERY_UNKNOWN_OUTCOME',error_message=?,finished_at=?,lease_until=NULL WHERE id=?",
                (SEND_UNKNOWN_STATUS, message, now, row["id"]),
            )
            db.execute(
                "UPDATE outbound_messages SET status=?,send_status=?,"
                "last_error_code='RECOVERY_UNKNOWN_OUTCOME',last_error_message=? WHERE id=? AND status='sending'",
                (SEND_UNKNOWN_STATUS, SEND_UNKNOWN_REPORT_STATUS, message, row["outbound_message_id"]),
            )
            current = db.fetchone("SELECT status FROM campaigns WHERE id=?", (row["campaign_id"],))
            if current and can_transition(current["status"], CampaignState.HUMAN_REVIEW.value):
                db.execute("UPDATE campaigns SET status=?,updated_at=? WHERE id=?", (CampaignState.HUMAN_REVIEW.value, now, row["campaign_id"]))
            db.audit("Send Outcome Unknown Recovered", row["campaign_id"], "send_attempt", row["id"],
                     {"outbound_message_id": row["outbound_message_id"], "idempotency_key": row["idempotency_key"],
                      "reason": "expired_sending_lease", "automatic_retry": False})
            counts["sending_to_unknown"] += 1

        for row in db.fetchall("SELECT * FROM inbound_messages WHERE processing_status='processing'"):
            if not _is_expired(row, fallback_field="received_at", now_dt=now_dt, lease_seconds=lease):
                continue
            message = "Inbound processing lease expired after crash; message is now safely retryable."
            db.execute(
                "UPDATE inbound_messages SET processing_status='failed',error_code='RECOVERY_ORPHAN_PROCESSING',"
                "error_message=?,lease_until=NULL WHERE id=?",
                (message, row["id"]),
            )
            db.audit("Inbound Processing Recovery", row["campaign_id"], "inbound_message", row["id"],
                     {"reason": "expired_processing_lease", "retryable": True})
            counts["inbound_processing_to_failed"] += 1

        for row in db.fetchall("SELECT * FROM agent_tasks WHERE status='running'"):
            if not _is_expired(row, fallback_field="updated_at", now_dt=now_dt, lease_seconds=lease):
                continue
            # Stage 3.7-C: a recent heartbeat proves an active worker even if the
            # lease timestamp was stale or skewed; never misclassify live workers.
            hb = _parse(row["heartbeat_at"] if "heartbeat_at" in row.keys() else None)
            lease_ts = _parse(row["lease_until"] if "lease_until" in row.keys() else None)
            if hb is not None and (now_dt - hb) <= timedelta(seconds=lease):
                # A live worker refreshes heartbeat_at and lease_until together;
                # only a consistent, fresh heartbeat prevents stale recovery.
                if lease_ts is None or lease_ts >= hb:
                    continue
            reason = "Agent task lease expired after crash; stale execution abandoned without replaying approvals."
            db.execute(
                "UPDATE agent_tasks SET status='failed',error_code='RECOVERY_STALE_EXECUTION',"
                "error_message=?,recovery_status='abandoned',updated_at=? WHERE id=?",
                (reason, now, row["id"]),
            )
            db.execute("UPDATE agent_approvals SET status='revoked',revoked_at=?,revoke_reason='recovery_stale_execution' "
                       "WHERE task_id=? AND status IN ('pending','approved')", (now, row["id"]))
            db.execute("UPDATE agent_authorizations SET status='consumed',consumed_at=? "
                       "WHERE task_id=? AND status='active'", (now, row["id"]))
            db.execute("UPDATE agent_executions SET status='abandoned',finished_at=?,reason='recovery_stale_execution' "
                       "WHERE task_id=? AND status='running'", (now, row["id"]))
            db.audit("Agent Task Recovery", row["campaign_id"], "agent_task", row["id"],
                     {"reason": "expired_task_lease", "approvals_revoked": True})
            counts["stale_agent_tasks"] += 1
    return counts


def resolve_send_unknown(db, *, attempt_id: str, verdict: str, operator: str, basis: str,
                         campaign_id: str | None = None) -> dict[str, Any]:
    """Record a human determination for an UNKNOWN send. Operator, time and basis are audited."""
    if verdict not in UNKNOWN_VERDICTS:
        raise ValidationError(f"Invalid resolution verdict: {verdict}", details={"allowed": sorted(UNKNOWN_VERDICTS)})
    if not str(operator or "").strip() or not str(basis or "").strip():
        raise ValidationError("operator and basis are required to resolve an unknown send")
    with db.transaction(immediate=True):
        row = db.fetchone("SELECT * FROM send_attempts WHERE id=?", (attempt_id,))
        if not row or (campaign_id and row["campaign_id"] != campaign_id):
            raise ValidationError(f"Send attempt not found in campaign: {attempt_id}")
        if row["status"] not in SEND_UNKNOWN_LEGACY_STATUSES or row["resolution_status"] != "UNKNOWN":
            raise ValidationError("Only an unresolved UNKNOWN send attempt can be resolved",
                                  details={"status": row["status"], "resolution_status": row["resolution_status"]})
        now = utc_now()
        db.execute(
            "UPDATE send_attempts SET resolution_status=?,resolved_by=?,resolved_at=?,resolution_basis=? WHERE id=?",
            (verdict, operator, now, basis, attempt_id),
        )
        if verdict == "CONFIRMED_SENT":
            db.execute(
                "UPDATE outbound_messages SET status='sent',send_status='sent',sent_at=COALESCE(sent_at,?),"
                "last_error_code=NULL,last_error_message=NULL WHERE id=?",
                (now, row["outbound_message_id"]),
            )
        elif verdict == "CONFIRMED_NOT_SENT":
            db.execute(
                "UPDATE outbound_messages SET status='failed',send_status='failed',"
                "last_error_code='MANUAL_RESOLUTION_NOT_SENT',last_error_message=? WHERE id=?",
                (basis[:400], row["outbound_message_id"]),
            )
        db.audit("Send Unknown Resolved", row["campaign_id"], "send_attempt", attempt_id,
                 {"outbound_message_id": row["outbound_message_id"], "verdict": verdict,
                  "operator": operator, "basis": basis, "resolved_at": now,
                  "automatic_retry": False})
    return {"ok": True, "attempt_id": attempt_id, "outbound_message_id": row["outbound_message_id"],
            "verdict": verdict, "operator": operator, "resolved_at": now, "basis": basis}
