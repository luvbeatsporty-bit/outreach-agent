"""Stage 2C / AUD-P2-02: unified, sanitized, structured error hierarchy.

Every expected failure carries a stable machine-readable ``code`` and an explicit
``retryable`` flag. Messages are sanitised before being surfaced to CLI/API
consumers so credentials, tokens, and connection strings never leak.
"""
from __future__ import annotations

import re
from typing import Any

_SECRET_TOKEN = re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{8,}|xox[baprs]-[A-Za-z0-9-]+|gh[pousr]_[A-Za-z0-9]{8,})\b")
_KEY_VALUE = re.compile(r"(?i)\b(api[_-]?key|token|password|passwd|secret|authorization|webhook)\s*(?:[:=]|\s+)([^\s,;\"'()]+)")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@")


def sanitize_message(message: Any, *, limit: int = 400) -> str:
    text = str(message or "")
    text = _SECRET_TOKEN.sub("[REDACTED]", text)
    text = _KEY_VALUE.sub(lambda m: f"{m.group(1)}[REDACTED]", text)
    text = _URL_CREDENTIALS.sub(lambda m: f"{m.group(1)}[REDACTED]", text)
    if len(text) > limit:
        text = text[:limit] + "...[truncated]"
    return text


class OutreachError(RuntimeError):
    code: str = "OUTREACH_ERROR"
    retryable: bool = False
    exit_code: int = 2

    def __init__(self, message: str = "", *, details: dict[str, Any] | None = None, cause: BaseException | None = None):
        self.raw_message = str(message or self.code)
        self.details = dict(details or {})
        self.cause = cause
        super().__init__(sanitize_message(self.raw_message))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": False, "code": self.code, "error": str(self), "retryable": self.retryable}
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(ValueError, OutreachError):
    code = "VALIDATION_ERROR"

    def __init__(self, message: str = "", *, details: dict[str, Any] | None = None, cause: BaseException | None = None):
        OutreachError.__init__(self, message, details=details, cause=cause)


class ConfigurationError(OutreachError):
    code = "CONFIGURATION_ERROR"


class ProviderError(OutreachError):
    code = "PROVIDER_ERROR"
    retryable = True


class ModelTimeoutError(ProviderError):
    code = "MODEL_TIMEOUT"
    retryable = True


class ToolExecutionError(OutreachError):
    code = "TOOL_EXECUTION_ERROR"
    retryable = False


class ExternalServiceError(OutreachError):
    code = "EXTERNAL_SERVICE_ERROR"
    retryable = True


class SendOutcomeUnknownError(ExternalServiceError):
    """Structured signal that an external delivery may have occurred; never auto-retry."""
    code = "SEND_OUTCOME_UNKNOWN"
    retryable = False


class DatabaseError(OutreachError):
    code = "DATABASE_ERROR"


class StateTransitionError(OutreachError):
    code = "STATE_TRANSITION_ERROR"


class BudgetExceededError(OutreachError):
    code = "BUDGET_EXCEEDED"
    retryable = False


class PermissionDeniedError(OutreachError):
    code = "PERMISSION_DENIED"
    retryable = False


class LeaseLostError(OutreachError):
    """Agent execution lease expired or was superseded; continuation is unsafe."""
    code = "LEASE_LOST"
    retryable = False


class HeartbeatLostError(OutreachError):
    """Heartbeat could not confirm an active lease; high-risk side effects must stop."""
    code = "HEARTBEAT_LOST"
    retryable = False


class IdempotencyConflictError(OutreachError):
    code = "IDEMPOTENCY_CONFLICT"
    retryable = False


def to_error(exc: BaseException) -> OutreachError:
    """Map any expected exception to the unified hierarchy without leaking internals."""
    if isinstance(exc, OutreachError):
        return exc
    from .no_ai import AIResearchUnavailable
    from .openai_provider import OpenAIProviderError
    from .integrations.email import TestOnlyEmailError
    from .integrations.inbox import InboxMonitorError
    from .integrations.feishu import FeishuTestNotificationError
    from .reply import ReplyRuleUnavailableError

    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return ValidationError(str(exc), cause=exc)
    if isinstance(exc, (AIResearchUnavailable, ReplyRuleUnavailableError)):
        return ProviderError(str(exc), cause=exc)
    if isinstance(exc, OpenAIProviderError):
        return ProviderError(str(exc), cause=exc)
    if isinstance(exc, (TestOnlyEmailError, InboxMonitorError, FeishuTestNotificationError)):
        return ExternalServiceError(str(exc), cause=exc)
    if isinstance(exc, PermissionError):
        return PermissionDeniedError(str(exc), cause=exc)
    if isinstance(exc, TimeoutError):
        return ModelTimeoutError(str(exc), cause=exc)
    if isinstance(exc, sqlite3_error_types()):
        return DatabaseError(str(exc), cause=exc)
    return OutreachError(f"Unexpected error: {type(exc).__name__}: {exc}", cause=exc)


def sqlite3_error_types() -> tuple[type[BaseException], ...]:
    import sqlite3
    return (sqlite3.Error,)
