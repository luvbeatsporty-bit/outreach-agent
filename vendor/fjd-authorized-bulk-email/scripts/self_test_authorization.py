#!/usr/bin/env python3
"""Focused self-test for the batch authorization validator."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


SCRIPT = Path(__file__).with_name("validate_authorization.py")


def canonical_hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def validate(manifest: Path, continuation: bool = True) -> tuple[int, dict]:
    command = [
        sys.executable, str(SCRIPT), str(manifest),
        "--campaign-id", "campaign-a",
        "--sender-mailbox", "sender@example.com",
        "--template-id", "template-v3",
    ]
    if continuation:
        command.append("--continuation")
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    return result.returncode, json.loads(result.stdout)


def main() -> int:
    passed = 0
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        queue = root / "queue.jsonl"
        results = root / "results.jsonl"
        rows = [
            {"campaign_id": "campaign-a", "recipient": "Alice@example.com", "sender_mailbox": "sender@example.com", "template_id": "template-v3"},
            {"campaign_id": "campaign-a", "recipient": "bob@example.com", "sender_mailbox": "sender@example.com", "template_id": "template-v3"},
        ]
        write_jsonl(queue, rows)
        results.write_text("", encoding="utf-8")
        now = datetime.now(timezone.utc)
        scope = {"country": "US", "recipient_type": "landscaping-company"}
        manifest_data = {
            "status": "approved",
            "authorization_id": "auth-test-1",
            "authorization_mode": "preauthorized_batch",
            "approved_by": "test-user",
            "approved_at": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "campaign_id": "campaign-a",
            "recipient_scope": scope,
            "recipient_scope_sha256": canonical_hash(scope),
            "queue_path": queue.name,
            "queue_sha256": hashlib.sha256(queue.read_bytes()).hexdigest(),
            "send_results_path": results.name,
            "recipient_limit": 2,
            "sender_mailboxes": ["sender@example.com"],
            "template_id": "template-v3",
            "send_window": {"start": (now - timedelta(minutes=1)).isoformat(), "end": (now + timedelta(hours=1)).isoformat()},
            "allow_bulk_send": True,
            "allow_continuation": True,
            "allow_resends": False,
            "approval_statement": "Test user explicitly pre-authorized campaign-a with exact scope and limit.",
        }
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps(manifest_data), encoding="utf-8")

        code, output = validate(manifest)
        assert code == 0 and output["can_send"] and output["remaining_recipient_capacity"] == 2, output
        passed += 1

        code, output = validate(manifest, continuation=False)
        assert code != 0 and "--continuation" in output["error"], output
        passed += 1

        changed_scope = dict(manifest_data)
        changed_scope["recipient_scope"] = {"country": "CA"}
        manifest.write_text(json.dumps(changed_scope), encoding="utf-8")
        code, output = validate(manifest)
        assert code != 0 and "recipient_scope_sha256" in output["error"], output
        passed += 1

        manifest.write_text(json.dumps(manifest_data), encoding="utf-8")
        with queue.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"campaign_id": "campaign-a", "recipient": "carol@example.com", "sender_mailbox": "sender@example.com", "template_id": "template-v3"}) + "\n")
        code, output = validate(manifest)
        assert code != 0 and "queue_sha256" in output["error"], output
        passed += 1

        write_jsonl(queue, rows)
        manifest_data["queue_sha256"] = hashlib.sha256(queue.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(manifest_data), encoding="utf-8")
        write_jsonl(results, [{
            "authorization_id": "auth-test-1", "queue_sha256": manifest_data["queue_sha256"],
            "recipient": "alice@example.com", "sender_mailbox": "sender@example.com", "template_id": "template-v3",
            "timestamp": now.isoformat(), "provider_message_id": "provider-1", "status": "sent",
        }])
        code, output = validate(manifest)
        assert code == 0 and output["confirmed_sent_count"] == 1 and output["remaining_recipient_capacity"] == 1, output
        passed += 1

        with results.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "authorization_id": "auth-test-1", "queue_sha256": manifest_data["queue_sha256"],
                "recipient": "Alice@example.com", "sender_mailbox": "sender@example.com", "template_id": "template-v3",
                "timestamp": now.isoformat(), "provider_message_id": "provider-2", "status": "sent",
            }) + "\n")
        code, output = validate(manifest)
        assert code != 0 and "duplicate confirmed send" in output["error"], output
        passed += 1

    print(json.dumps({"ok": True, "passed": passed}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
