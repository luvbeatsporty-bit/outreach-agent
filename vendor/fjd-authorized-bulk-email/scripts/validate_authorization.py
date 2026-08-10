#!/usr/bin/env python3
"""Fail-closed validator for FJD batch-send authorization manifests."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


HEX = set("0123456789abcdef")
AUTHORIZATION_MODES = {"single_run", "preauthorized_batch"}


def fail(message: str) -> int:
    print(json.dumps({"approved": False, "can_send": False, "error": message}, ensure_ascii=False))
    return 2


def require_string(data: dict[str, Any], field: str, minimum: int = 1) -> str:
    value = data.get(field)
    if not isinstance(value, str) or len(value.strip()) < minimum:
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def parse_time(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be an ISO-8601 timestamp")
    text = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in HEX for ch in value)


def canonical_json_hash(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def resolve_path(manifest_path: Path, raw_value: object, field: str) -> Path:
    value = require_string({field: raw_value}, field)
    path = Path(value)
    return path.resolve() if path.is_absolute() else (manifest_path.parent / path).resolve()


def normalize_recipient(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a recipient email string")
    recipient = value.strip().casefold()
    if not recipient or "@" not in recipient or recipient.startswith("@") or recipient.endswith("@"):
        raise ValueError(f"{field} must contain a valid-looking recipient email")
    return recipient


def read_queue(path: Path, campaign_id: str, template_id: str, sender_mailboxes: set[str]) -> list[str]:
    if not path.is_file():
        raise ValueError(f"queue file not found: {path}")
    recipients: list[str] = []
    seen: set[str] = set()
    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"queue line {line_number} is not valid JSON: {exc.msg}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"queue line {line_number} must be a JSON object")
            if row.get("campaign_id") != campaign_id:
                raise ValueError(f"queue line {line_number} campaign_id does not match manifest")
            if row.get("template_id") != template_id:
                raise ValueError(f"queue line {line_number} template_id does not match manifest")
            sender = row.get("sender_mailbox")
            if not isinstance(sender, str) or sender.strip().casefold() not in sender_mailboxes:
                raise ValueError(f"queue line {line_number} sender_mailbox is not allowed by manifest")
            recipient = normalize_recipient(row.get("recipient"), f"queue line {line_number} recipient")
            if recipient in seen:
                raise ValueError(f"queue contains duplicate normalized recipient: {recipient}")
            seen.add(recipient)
            recipients.append(recipient)
    if not recipients:
        raise ValueError("queue is empty")
    return recipients


def read_confirmed_sends(
    path: Path,
    authorization_id: str,
    queue_sha256: str,
    sender_mailboxes: set[str],
    template_id: str,
) -> set[str]:
    if not path.is_file():
        raise ValueError(f"send_results_path file not found: {path}")
    sent: set[str] = set()
    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            try:
                result = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"results line {line_number} is not valid JSON: {exc.msg}") from exc
            if not isinstance(result, dict):
                raise ValueError(f"results line {line_number} must be a JSON object")
            if result.get("authorization_id") != authorization_id:
                continue
            if result.get("queue_sha256") != queue_sha256:
                raise ValueError(f"results line {line_number} reuses authorization_id with a different queue hash")
            if result.get("status") != "sent":
                continue
            recipient = normalize_recipient(result.get("recipient"), f"results line {line_number} recipient")
            sender = result.get("sender_mailbox")
            if not isinstance(sender, str) or sender.strip().casefold() not in sender_mailboxes:
                raise ValueError(f"results line {line_number} sender_mailbox is not allowed by manifest")
            if result.get("template_id") != template_id:
                raise ValueError(f"results line {line_number} template_id does not match manifest")
            if not isinstance(result.get("provider_message_id"), str) or not result["provider_message_id"].strip():
                raise ValueError(f"results line {line_number} confirmed send lacks provider_message_id")
            if recipient in sent:
                raise ValueError(f"duplicate confirmed send in results for recipient: {recipient}")
            sent.add(recipient)
    return sent


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a fail-closed bulk email authorization manifest.")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--campaign-id", required=True, help="Campaign ID requested by the live runner.")
    parser.add_argument("--sender-mailbox", required=True, help="Sender mailbox selected by the live runner.")
    parser.add_argument("--template-id", required=True, help="Template ID/version selected by the live runner.")
    parser.add_argument("--continuation", action="store_true", help="Required for a pre-authorized continuation run.")
    args = parser.parse_args()

    try:
        manifest_path = args.manifest.resolve()
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return fail("manifest root must be a JSON object")
        required = [
            "status", "authorization_id", "authorization_mode", "approved_by", "approved_at", "expires_at",
            "campaign_id", "recipient_scope", "recipient_scope_sha256", "queue_path", "queue_sha256",
            "send_results_path", "recipient_limit", "sender_mailboxes", "template_id", "send_window",
            "allow_bulk_send", "allow_continuation", "approval_statement",
        ]
        missing = [field for field in required if field not in data]
        if missing:
            return fail("missing required fields: " + ", ".join(missing))
        if data["status"] != "approved":
            return fail("status must be exactly 'approved'")
        mode = data["authorization_mode"]
        if mode not in AUTHORIZATION_MODES:
            return fail("authorization_mode must be 'single_run' or 'preauthorized_batch'")
        if data["allow_bulk_send"] is not True:
            return fail("allow_bulk_send must be true")
        if not isinstance(data["allow_continuation"], bool):
            return fail("allow_continuation must be a boolean")
        if mode == "preauthorized_batch":
            if data["allow_continuation"] is not True:
                return fail("preauthorized_batch requires allow_continuation=true")
            if not args.continuation:
                return fail("preauthorized_batch requires --continuation for a continuation send")
        elif args.continuation:
            return fail("--continuation is only valid for authorization_mode='preauthorized_batch'")
        require_string(data, "authorization_id")
        require_string(data, "approved_by")
        if len(require_string(data, "approval_statement")) < 20:
            return fail("approval_statement must record a specific explicit user authorization")
        campaign_id = require_string(data, "campaign_id")
        template_id = require_string(data, "template_id")
        if args.campaign_id != campaign_id:
            return fail("live campaign_id does not match manifest")
        if args.template_id != template_id:
            return fail("live template_id does not match manifest")
        if not isinstance(data["sender_mailboxes"], list) or not data["sender_mailboxes"]:
            return fail("sender_mailboxes must be a non-empty list")
        sender_mailboxes = {
            mailbox.strip().casefold()
            for mailbox in data["sender_mailboxes"]
            if isinstance(mailbox, str) and mailbox.strip()
        }
        if len(sender_mailboxes) != len(data["sender_mailboxes"]):
            return fail("sender_mailboxes must contain only non-empty unique strings")
        if args.sender_mailbox.strip().casefold() not in sender_mailboxes:
            return fail("live sender_mailbox is not allowed by manifest")
        if not isinstance(data["recipient_limit"], int) or isinstance(data["recipient_limit"], bool) or data["recipient_limit"] < 1:
            return fail("recipient_limit must be a positive integer")
        if not is_sha256(data["queue_sha256"]):
            return fail("queue_sha256 must be 64 lowercase hexadecimal characters")
        if not is_sha256(data["recipient_scope_sha256"]):
            return fail("recipient_scope_sha256 must be 64 lowercase hexadecimal characters")
        if canonical_json_hash(data["recipient_scope"]) != data["recipient_scope_sha256"]:
            return fail("recipient_scope_sha256 does not match canonical recipient_scope JSON")
        now = datetime.now(timezone.utc)
        approved_at = parse_time(data["approved_at"], "approved_at")
        expires_at = parse_time(data["expires_at"], "expires_at")
        if expires_at <= approved_at:
            return fail("expires_at must be later than approved_at")
        if now >= expires_at:
            return fail("authorization manifest is expired")
        window = data["send_window"]
        if not isinstance(window, dict):
            return fail("send_window must be an object")
        window_start = parse_time(window.get("start"), "send_window.start")
        window_end = parse_time(window.get("end"), "send_window.end")
        if window_end <= window_start or now < window_start or now >= window_end:
            return fail("current time is outside send_window")
        queue_path = resolve_path(manifest_path, data["queue_path"], "queue_path")
        actual_sha = hashlib.sha256(queue_path.read_bytes()).hexdigest() if queue_path.is_file() else ""
        if actual_sha != data["queue_sha256"]:
            return fail("queue_sha256 does not match the queue file")
        recipients = read_queue(queue_path, campaign_id, template_id, sender_mailboxes)
        if len(recipients) > data["recipient_limit"]:
            return fail(f"queue has {len(recipients)} rows, above recipient_limit={data['recipient_limit']}")
        results_path = resolve_path(manifest_path, data["send_results_path"], "send_results_path")
        sent = read_confirmed_sends(results_path, data["authorization_id"], actual_sha, sender_mailboxes, template_id)
        if not sent.issubset(set(recipients)):
            return fail("send results contain a confirmed recipient outside the immutable queue")
        if len(sent) > data["recipient_limit"]:
            return fail("confirmed sends exceed recipient_limit")
        print(json.dumps({
            "approved": True,
            "can_send": True,
            "authorization_id": data["authorization_id"],
            "authorization_mode": mode,
            "campaign_id": campaign_id,
            "queue": str(queue_path),
            "queue_sha256": actual_sha,
            "recipient_count": len(recipients),
            "confirmed_sent_count": len(sent),
            "remaining_recipient_capacity": data["recipient_limit"] - len(sent),
            "recipient_limit": data["recipient_limit"],
            "expires_at": expires_at.isoformat(),
        }, ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return fail(str(exc))


if __name__ == "__main__":
    sys.exit(main())
