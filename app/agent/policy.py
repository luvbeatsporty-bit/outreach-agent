"""Stage 3.5-C PolicyGuard: single-use, TTL-bound, execution-scoped approvals.

Every protected tool call must pass through ``authorize()`` and obtain a
``PolicyAuthorization`` token. ``ToolRegistry.invoke`` verifies and consumes that
token atomically before executing the handler, so neither replay nor direct
registry invocation can bypass human approval.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..db import utc_now
from ..errors import PermissionDeniedError
from .tools import ToolPermission, ToolSpec

HARD_BLOCKED_TOOLS = frozenset({"send_customer_emails", "bulk_outreach"})


def approval_ttl_seconds() -> int:
    try:
        return max(1, int(os.getenv("OUTREACH_APPROVAL_TTL_SECONDS", "300")))
    except ValueError:
        return 300


def canonical_arguments(arguments: dict[str, Any]) -> str:
    return json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)


def arguments_hash(arguments: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_arguments(arguments).encode("utf-8")).hexdigest()


POLICY_SIGNING_KEY_ENV = "OUTREACH_POLICY_SIGNING_KEY"


def policy_signature_mode() -> str:
    key = os.getenv(POLICY_SIGNING_KEY_ENV, "")
    return "HMAC_SHA256" if key else "UNKEYED_SHA256"


def key_version() -> str:
    """Stage 3.9 P2-06: non-secret key epoch identifier for rotation/fencing."""
    key = os.getenv(POLICY_SIGNING_KEY_ENV, "")
    if not key:
        return "unkeyed"
    return "hmac-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def signature_diagnostics() -> dict[str, Any]:
    """Stage 3.9 P3-02: report signing mode without exposing key material."""
    mode = policy_signature_mode()
    unkeyed = mode == "UNKEYED_SHA256"
    return {
        "policy_signature_mode": mode,
        "key_version": key_version(),
        "integrity_only": unkeyed,
        "warning": "INTEGRITY_ONLY_NOT_AUTHENTICATED" if unkeyed else None,
    }


def _signature(*parts: str) -> str:
    """Stage 3.9 P2-06: key-versioned HMAC-SHA256 or explicit unkeyed integrity digest.

    Without an external key this is explicitly UNKEYED_SHA256 integrity-only with
    a distinct `sha256:` prefix. Enabling or rotating the key changes both the
    prefix/key-version and the digest, so every previously issued token fails
    closed with no silent downgrade.
    """
    payload = json.dumps(list(parts), separators=(",", ":")).encode("utf-8")
    key = os.getenv(POLICY_SIGNING_KEY_ENV, "")
    if key:
        version = key_version().split("-", 1)[1]
        return "hmac:" + version + ":" + hmac.new(key.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class PolicyAuthorization:
    token_id: str
    task_id: str
    tool_name: str
    arguments_hash: str
    execution_id: str
    approval_id: str | None
    signature: str


_PERMISSION_RANK = {
    ToolPermission.READ_ONLY.value: 0,
    ToolPermission.LOCAL_WRITE.value: 1,
    ToolPermission.EXTERNAL_SIDE_EFFECT.value: 2,
    ToolPermission.SENSITIVE_OPERATION.value: 3,
}
_ACTIVE_TASK_STATUSES = frozenset({"running", "awaiting_approval"})


class PolicyGuard:
    def __init__(self, db, *, allowed_tools: set[str] | None = None, allow_external: bool = False,
                 max_permission: str | ToolPermission | None = None):
        self.db = db
        self.allowed_tools = allowed_tools
        self.allow_external = allow_external
        self.max_permission = (max_permission.value if isinstance(max_permission, ToolPermission) else max_permission)
        if self.max_permission is not None and self.max_permission not in _PERMISSION_RANK:
            raise ValueError(f"Unknown max_permission: {self.max_permission}")

    def check_policy_for_call(self, tool_name: str, arguments: dict[str, Any], *,
                              permission: str | ToolPermission | None = None,
                              requires_approval: bool = False,
                              task_id: str | None = None,
                              execution_id: str | None = None) -> None:
        """Unified, non-bypassable policy check executed before ANY tool handler.

        Applies equally to protected and unprotected tools regardless of whether
        the caller supplied an authorization token or a verifier.
        """
        if self.allowed_tools is not None and tool_name not in self.allowed_tools:
            raise PermissionDeniedError(f"Tool is not in the allowed whitelist: {tool_name}",
                                        details={"tool": tool_name, "code": "TOOL_NOT_WHITELISTED"})
        if tool_name in HARD_BLOCKED_TOOLS:
            raise PermissionDeniedError(f"Tool is hard-blocked without explicit live authorization: {tool_name}",
                                        details={"tool": tool_name, "hard_blocked": True})
        perm_value = permission.value if isinstance(permission, ToolPermission) else permission
        if perm_value is not None and self.max_permission is not None:
            if _PERMISSION_RANK.get(perm_value, 99) > _PERMISSION_RANK[self.max_permission]:
                raise PermissionDeniedError(f"Tool permission {perm_value} exceeds execution policy {self.max_permission}",
                                            details={"tool": tool_name, "code": "PERMISSION_TIER_DENIED"})
        risky = perm_value in {ToolPermission.EXTERNAL_SIDE_EFFECT.value,
                               ToolPermission.SENSITIVE_OPERATION.value} or requires_approval
        if risky and not self.allow_external:
            raise PermissionDeniedError(f"External side effects are disabled; enable explicitly and approve {tool_name}",
                                        details={"tool": tool_name, "approval_required": True})
        if task_id is not None and self.db is not None and self.db.fetchone(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_tasks'") is not None:
            row = self.db.fetchone("SELECT status,execution_id FROM agent_tasks WHERE id=?", (task_id,))
            if not row:
                raise PermissionDeniedError(f"Task not found: {task_id}",
                                            details={"tool": tool_name, "code": "TASK_NOT_FOUND"})
            if row["status"] not in _ACTIVE_TASK_STATUSES:
                raise PermissionDeniedError(f"Task {task_id} is not active: {row['status']}",
                                            details={"tool": tool_name, "code": "TASK_NOT_ACTIVE"})
            if execution_id and row["execution_id"] and row["execution_id"] != execution_id:
                raise PermissionDeniedError("Execution context mismatch",
                                            details={"tool": tool_name, "code": "EXECUTION_MISMATCH"})

    def check_tool_access(self, spec: ToolSpec, arguments: dict[str, Any], *,
                          task_id: str | None = None, execution_id: str | None = None) -> None:
        self.check_policy_for_call(spec.name, arguments, permission=spec.permission,
                                   requires_approval=spec.requires_approval,
                                   task_id=task_id, execution_id=execution_id)

    def _approval_signature(self, task_id: str, tool_name: str, arguments: dict[str, Any],
                            execution_id: str, approval_id: str) -> str:
        return _signature(task_id, tool_name, arguments_hash(arguments), execution_id, approval_id)

    def current_execution_id(self, task_id: str) -> str:
        row = self.db.fetchone("SELECT execution_id FROM agent_tasks WHERE id=?", (task_id,))
        return (row["execution_id"] if row and row["execution_id"] else "exec-1")

    def request_approval(self, task_id: str, tool_name: str, arguments: dict[str, Any],
                         *, execution_id: str | None = None) -> dict[str, Any]:
        approval_id = f"appr-{uuid.uuid4().hex[:12]}"
        exec_id = execution_id or self.current_execution_id(task_id)
        digest = arguments_hash(arguments)
        signature = _signature(task_id, tool_name, digest, exec_id, approval_id)
        expires_at = (datetime.now(UTC) + timedelta(seconds=approval_ttl_seconds())).isoformat()
        self.db.execute(
            "INSERT INTO agent_approvals(id,task_id,tool_name,arguments_json,status,created_at,"
            "arguments_hash,execution_id,expires_at,signature) VALUES(?,?,?,?,'pending',?,?,?,?,?)",
            (approval_id, task_id, tool_name, canonical_arguments(arguments), utc_now(),
             digest, exec_id, expires_at, signature),
        )
        self.db.audit("Agent Approval Requested", None, "agent_approval", approval_id,
                      {"task_id": task_id, "tool": tool_name, "arguments_hash": digest,
                       "execution_id": exec_id, "expires_at": expires_at})
        return {"approval_id": approval_id, "status": "pending", "tool_name": tool_name,
                "arguments": arguments, "arguments_hash": digest, "execution_id": exec_id,
                "expires_at": expires_at, "risk": "human approval required before external side effect"}

    def pending_approval(self, task_id: str, tool_name: str, arguments: dict[str, Any], *,
                         execution_id: str | None = None) -> dict[str, Any] | None:
        row = self.db.fetchone(
            "SELECT * FROM agent_approvals WHERE task_id=? AND tool_name=? AND arguments_hash=? "
            "AND execution_id=? AND status='pending' AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
            (task_id, tool_name, arguments_hash(arguments), execution_id or self.current_execution_id(task_id), utc_now()),
        )
        return dict(row) if row else None

    def approve(self, approval_id: str, *, approver: str, expected_execution_id: str | None = None) -> dict[str, Any]:
        with self.db.transaction(immediate=True):
            row = self.db.fetchone("SELECT * FROM agent_approvals WHERE id=?", (approval_id,))
            if not row:
                raise PermissionDeniedError(f"Approval not found: {approval_id}")
            if expected_execution_id and row["execution_id"] != expected_execution_id:
                raise PermissionDeniedError("Approval execution_id mismatch", details={"code": "APPROVAL_EXECUTION_MISMATCH"})
            if row["execution_id"] != self.current_execution_id(row["task_id"]):
                raise PermissionDeniedError("Approval belongs to a previous execution", details={"code": "APPROVAL_EXECUTION_MISMATCH"})
            cur = self.db.execute(
                "UPDATE agent_approvals SET status='approved',approver=?,decided_at=? "
                "WHERE id=? AND status='pending' AND expires_at > ?",
                (approver, utc_now(), approval_id, utc_now()),
            )
            if cur.rowcount != 1:
                raise PermissionDeniedError(f"Approval {approval_id} is expired or no longer pending",
                                            details={"code": "APPROVAL_EXPIRED_OR_UNAVAILABLE"})
        self.db.audit("Agent Approval Granted", None, "agent_approval", approval_id,
                      {"approver": approver, "tool": row["tool_name"], "execution_id": row["execution_id"]})
        return {"approval_id": approval_id, "status": "approved", "tool_name": row["tool_name"],
                "execution_id": row["execution_id"], "expires_at": row["expires_at"]}

    def deny(self, approval_id: str, *, approver: str) -> dict[str, Any]:
        cur = self.db.execute(
            "UPDATE agent_approvals SET status='denied',approver=?,decided_at=? WHERE id=? AND status='pending'",
            (approver, utc_now(), approval_id),
        )
        if cur.rowcount != 1:
            raise PermissionDeniedError(f"Approval {approval_id} is not pending")
        self.db.audit("Agent Approval Denied", None, "agent_approval", approval_id, {"approver": approver})
        return {"approval_id": approval_id, "status": "denied"}

    def revoke(self, approval_id: str, *, reason: str, revoker: str = "system") -> dict[str, Any]:
        cur = self.db.execute(
            "UPDATE agent_approvals SET status='revoked',revoked_at=?,revoke_reason=? "
            "WHERE id=? AND status IN ('pending','approved')",
            (utc_now(), reason, approval_id),
        )
        if cur.rowcount != 1:
            raise PermissionDeniedError(f"Approval {approval_id} cannot be revoked")
        self.db.audit("Agent Approval Revoked", None, "agent_approval", approval_id,
                      {"revoker": revoker, "reason": reason})
        return {"approval_id": approval_id, "status": "revoked", "reason": reason}

    def revoke_task_approvals(self, task_id: str, *, reason: str) -> int:
        cur = self.db.execute(
            "UPDATE agent_approvals SET status='revoked',revoked_at=?,revoke_reason=? "
            "WHERE task_id=? AND status IN ('pending','approved')",
            (utc_now(), reason, task_id),
        )
        self.db.audit("Agent Approvals Revoked", None, "agent_task", task_id,
                      {"reason": reason, "count": cur.rowcount})
        return cur.rowcount

    def _issue_token(self, *, task_id: str, tool_name: str, arguments: dict[str, Any],
                     execution_id: str, approval_id: str | None) -> PolicyAuthorization:
        token_id = f"auth-{uuid.uuid4().hex[:12]}"
        digest = arguments_hash(arguments)
        signature = _signature(token_id, task_id, tool_name, digest, execution_id, approval_id or "")
        self.db.execute(
            "INSERT INTO agent_authorizations(token_id,task_id,tool_name,arguments_hash,execution_id,"
            "approval_id,signature,status,created_at) VALUES(?,?,?,?,?,?,?,'active',?)",
            (token_id, task_id, tool_name, digest, execution_id, approval_id, signature, utc_now()),
        )
        return PolicyAuthorization(token_id, task_id, tool_name, digest, execution_id, approval_id, signature)

    def authorize(self, spec: ToolSpec, arguments: dict[str, Any], *, task_id: str,
                  execution_id: str | None = None) -> PolicyAuthorization:
        """Validate policy and atomically consume the matching approval (if required)."""
        self.check_tool_access(spec, arguments, task_id=task_id, execution_id=execution_id)
        exec_id = execution_id or self.current_execution_id(task_id)
        if spec.permission in {ToolPermission.READ_ONLY, ToolPermission.LOCAL_WRITE} and not spec.requires_approval:
            return self._issue_token(task_id=task_id, tool_name=spec.name, arguments=arguments,
                                     execution_id=exec_id, approval_id=None)
        if not self.allow_external:
            raise PermissionDeniedError(f"External side effects are disabled; enable explicitly and approve {spec.name}",
                                        details={"tool": spec.name, "approval_required": True})
        digest = arguments_hash(arguments)
        now = utc_now()
        with self.db.transaction(immediate=True):
            row = self.db.fetchone(
                "SELECT id FROM agent_approvals WHERE task_id=? AND tool_name=? AND arguments_hash=? "
                "AND execution_id=? AND status='approved' AND expires_at > ? ORDER BY decided_at LIMIT 1",
                (task_id, spec.name, digest, exec_id, now),
            )
            if not row:
                raise PermissionDeniedError(f"Human approval required, expired, consumed, or execution-bound for {spec.name}",
                                            details={"tool": spec.name, "approval_required": True,
                                                     "approval_reason": "missing_expired_consumed_or_execution_mismatch"})
            approval_id = row["id"]
            cur = self.db.execute(
                "UPDATE agent_approvals SET status='consumed',consumed_at=? "
                "WHERE id=? AND status='approved' AND expires_at > ?",
                (now, approval_id, now),
            )
            if cur.rowcount != 1:
                raise PermissionDeniedError("Approval was consumed concurrently",
                                            details={"tool": spec.name, "approval_required": True})
            token = self._issue_token(task_id=task_id, tool_name=spec.name, arguments=arguments,
                                      execution_id=exec_id, approval_id=approval_id)
        self.db.audit("Agent Approval Consumed", None, "agent_approval", approval_id,
                      {"task_id": task_id, "tool": spec.name, "arguments_hash": digest,
                       "execution_id": exec_id, "token_id": token.token_id})
        return token

    def verify_authorization(self, authorization: PolicyAuthorization, *, tool_name: str,
                             arguments: dict[str, Any]) -> None:
        """Atomically verify and consume a single-use authorization token."""
        if not isinstance(authorization, PolicyAuthorization):
            raise PermissionDeniedError("Missing PolicyAuthorization token",
                                        details={"code": "AUTHORIZATION_REQUIRED"})
        self.check_policy_for_call(authorization.tool_name, arguments,
                                   task_id=authorization.task_id,
                                   execution_id=authorization.execution_id)
        with self.db.transaction(immediate=True):
            row = self.db.fetchone("SELECT * FROM agent_authorizations WHERE token_id=?", (authorization.token_id,))
            if not row or row["status"] != "active":
                raise PermissionDeniedError("Authorization token is invalid or already consumed",
                                            details={"code": "AUTHORIZATION_CONSUMED"})
            digest = arguments_hash(arguments)
            expected_prefix = "hmac:" if policy_signature_mode() == "HMAC_SHA256" else "sha256:"
            if (not str(row["signature"] or "").startswith(expected_prefix)
                    or not str(authorization.signature or "").startswith(expected_prefix)):
                raise PermissionDeniedError(
                    "Authorization signature mode does not match current signing configuration",
                    details={"code": "AUTHORIZATION_MODE_MISMATCH", "expected_mode": policy_signature_mode()})
            recomputed = _signature(authorization.token_id, authorization.task_id, authorization.tool_name,
                                    digest, authorization.execution_id, authorization.approval_id or "")
            if (row["tool_name"] != tool_name or row["arguments_hash"] != digest
                    or row["task_id"] != authorization.task_id
                    or row["execution_id"] != authorization.execution_id
                    or row["approval_id"] != authorization.approval_id
                    or authorization.tool_name != tool_name
                    or authorization.arguments_hash != digest
                    or not hmac.compare_digest(str(row["signature"]), recomputed)
                    or not hmac.compare_digest(str(authorization.signature), recomputed)):
                raise PermissionDeniedError("Authorization token does not match tool, arguments or current key version",
                                            details={"code": "AUTHORIZATION_MISMATCH"})
            cur = self.db.execute(
                "UPDATE agent_authorizations SET status='consumed',consumed_at=? WHERE token_id=? AND status='active'",
                (utc_now(), authorization.token_id),
            )
            if cur.rowcount != 1:
                raise PermissionDeniedError("Authorization token consumed concurrently",
                                            details={"code": "AUTHORIZATION_CONSUMED"})
