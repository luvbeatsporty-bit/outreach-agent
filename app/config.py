from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_local_env(path: str | Path = ".env") -> None:
    """Load simple local dotenv values without overriding explicit process env.

    Credentials remain process-only: values are never logged or persisted.
    """
    env_path = Path(path)
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[:1] == value[-1:] and value[:1] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class ProviderSettings:
    """Runtime-only optional AI provider configuration. Secrets never enter SQLite."""

    provider_mode: str
    research_model: str
    email_model: str
    reply_model: str
    schema_model: str

    @classmethod
    def from_env(cls) -> "ProviderSettings":
        load_local_env()
        # AI_PROVIDER is the public Phase 2B name. PROVIDER_MODE remains a
        # backwards-compatible alias for Phase 1/2A installations.
        # Treat an explicitly blank AI_PROVIDER as unset so older .env files
        # can deliberately defer to PROVIDER_MODE during a staged migration.
        explicit_mode = os.getenv("AI_PROVIDER", "").strip().lower()
        mode = explicit_mode or os.getenv("PROVIDER_MODE", "none").strip().lower()
        return cls(
            provider_mode=mode,
            research_model=os.getenv("RESEARCH_MODEL", "gpt-5-mini"),
            email_model=os.getenv("EMAIL_MODEL", "gpt-5-mini"),
            reply_model=os.getenv("REPLY_MODEL", "gpt-5-mini"),
            schema_model=os.getenv("SCHEMA_MODEL", "gpt-5-mini"),
        )

    @property
    def openai_available(self) -> bool:
        return self.provider_mode == "openai" and bool(os.getenv("OPENAI_API_KEY"))

    def validate(self) -> None:
        if self.provider_mode not in {"fake", "openai", "none"}:
            raise ValueError("AI_PROVIDER (or legacy PROVIDER_MODE) must be fake, none, or openai")


def test_send_daily_limit() -> int:
    """Configured real Test Mode safety limit (Fake / Demo is excluded)."""
    try:
        return max(1, int(os.getenv("TEST_SEND_DAILY_LIMIT", "10")))
    except ValueError:
        return 10


def test_recipient_limit() -> int:
    """Maximum active Test Recipient resources per local workspace."""
    try:
        return max(1, int(os.getenv("TEST_RECIPIENT_LIMIT", "5")))
    except ValueError:
        return 5
