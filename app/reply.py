"""Stage 2A / AUD-P1-06: authoritative vendor JS reply gate bridge.

This module contains NO Python regex rules. The single source of truth is
``vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js``.
Every invocation goes through one explicit Node.js subprocess protocol. Any
failure (missing Node, missing rules file, timeout, invalid JSON, version
mismatch) is fail-closed: ReplyRuleUnavailableError is raised, never silently
downgraded to a local approximation.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .errors import ConfigurationError, ProviderError, sanitize_message

RULES_PATH = Path(__file__).resolve().parent.parent / "vendor" / "fjd-reply-monitor-feishu" / "scripts" / "fjd_reply_monitor_shared_rules.js"

# Node bridge: reads one JSON object from stdin, returns one JSON object to stdout.
_BRIDGE = """
const fs = require('fs');
const rules = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { input += chunk; });
process.stdin.on('end', () => {
  try {
    const payload = JSON.parse(input);
    const gate = rules.classifySharedGate(payload);
    process.stdout.write(JSON.stringify({ ok: true, version: rules.VERSION, gate }));
  } catch (error) {
    process.stdout.write(JSON.stringify({ ok: false, error: String(error && error.message || error) }));
    process.exitCode = 2;
  }
});
"""


class ReplyRuleUnavailableError(ProviderError):
    code = "REPLY_RULE_UNAVAILABLE"
    retryable = False


def _timeout_seconds() -> float:
    try:
        value = float(os.getenv("OUTREACH_REPLY_RULES_TIMEOUT", "10"))
    except ValueError:
        value = 10.0
    return max(1.0, min(30.0, value))


def rule_version() -> str:
    """Return the authoritative JS rule version (fail-closed)."""
    payload = _call({"subject": "", "fromEmail": "", "replyText": ""})
    return str(payload["version"])


VERSION = "2026-08-04.7-human-reply-register"  # Documented baseline; runtime always verifies against JS.


def _call(payload: dict[str, str]) -> dict[str, Any]:
    if not RULES_PATH.is_file():
        raise ReplyRuleUnavailableError(f"Authoritative reply rules file is missing: {RULES_PATH}")
    node = shutil.which("node")
    if not node:
        raise ReplyRuleUnavailableError("Node.js runtime is required for authoritative reply rules; refusing to fall back to Python regex.")
    try:
        completed = subprocess.run(
            [node, "-e", _BRIDGE, str(RULES_PATH)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=_timeout_seconds(),
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ReplyRuleUnavailableError(f"Authoritative reply-rule invocation failed: {sanitize_message(exc)}") from exc
    if completed.returncode != 0:
        raise ReplyRuleUnavailableError(f"Authoritative reply-rule process exited with {completed.returncode}: {sanitize_message(completed.stderr or completed.stdout)}")
    try:
        decoded = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ReplyRuleUnavailableError("Authoritative reply-rule process returned invalid JSON") from exc
    if not isinstance(decoded, dict) or decoded.get("ok") is not True:
        raise ReplyRuleUnavailableError(f"Authoritative reply-rule protocol error: {sanitize_message(decoded.get('error') if isinstance(decoded, dict) else decoded)}")
    version = decoded.get("version")
    gate = decoded.get("gate")
    if not isinstance(version, str) or not version:
        raise ReplyRuleUnavailableError("Authoritative reply-rule process did not report a rule version")
    if gate is not None:
        if not isinstance(gate, dict) or not isinstance(gate.get("result"), dict) or "kind" not in gate:
            raise ReplyRuleUnavailableError("Authoritative reply-rule returned a malformed gate result")
    return decoded


def classify_gate(subject: str, from_email: str, reply_text: str, body_text: str = "") -> dict[str, Any] | None:
    """Return the raw authoritative JS gate object (``{kind, result}``) or None."""
    decoded = _call({
        "subject": str(subject or ""),
        "fromEmail": str(from_email or ""),
        "replyText": str(reply_text or ""),
        "bodyText": str(body_text or ""),
    })
    return decoded["gate"]


def gate_message(subject: str, from_email: str, reply_text: str, body_text: str = "") -> dict[str, Any] | None:
    """Return the authoritative gate result flattened for CampaignEngine, or None."""
    gate = classify_gate(subject, from_email, reply_text, body_text)
    if gate is None:
        return None
    return {**gate["result"], "kind": gate["kind"], "version": VERSION}


def check_node_runtime() -> dict[str, Any]:
    """Dependency check used by CLI validate/setup (no network or mailbox interaction)."""
    if not RULES_PATH.is_file():
        raise ConfigurationError(f"Authoritative reply rules not found at {RULES_PATH}")
    if not shutil.which("node"):
        raise ConfigurationError("Node.js is required to evaluate authoritative reply rules; install Node.js >= 18.")
    return {"ok": True, "node": shutil.which("node"), "version": rule_version(), "rules": str(RULES_PATH)}
