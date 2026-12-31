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
    # Stage 4.0: free local Ollama provider (defaults preserve backwards compatibility).
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = ""
    ollama_timeout_seconds: float = 60.0

    @classmethod
    def from_env(cls) -> "ProviderSettings":
        load_local_env()
        # AI_PROVIDER is the public name. PROVIDER_MODE remains a
        # backwards-compatible alias for Phase 1/2A installations.
        # Treat an explicitly blank AI_PROVIDER as unset so older .env files
        # can deliberately defer to PROVIDER_MODE during a staged migration.
        explicit_mode = os.getenv("AI_PROVIDER", "").strip().lower()
        mode = explicit_mode or os.getenv("PROVIDER_MODE", "none").strip().lower()
        # `test` is an explicit alias for the clearly labeled fake/test provider.
        if mode == "test":
            mode = "fake"
        try:
            timeout = float(os.getenv("OLLAMA_TIMEOUT_SECONDS", "60"))
        except ValueError:
            timeout = 60.0
        return cls(
            provider_mode=mode,
            research_model=os.getenv("RESEARCH_MODEL", "gpt-5-mini"),
            email_model=os.getenv("EMAIL_MODEL", "gpt-5-mini"),
            reply_model=os.getenv("REPLY_MODEL", "gpt-5-mini"),
            schema_model=os.getenv("SCHEMA_MODEL", "gpt-5-mini"),
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip(),
            ollama_model=os.getenv("OLLAMA_MODEL", "").strip(),
            ollama_timeout_seconds=timeout,
        )

    @property
    def openai_available(self) -> bool:
        return self.provider_mode == "openai" and bool(os.getenv("OPENAI_API_KEY"))

    @property
    def ollama_available(self) -> bool:
        return self.provider_mode == "ollama" and bool(self.ollama_model)

    @property
    def test_mode(self) -> bool:
        """Fake/test providers are explicitly labeled; never presented as real AI."""
        return self.provider_mode == "fake"

    def validate(self) -> None:
        if self.provider_mode not in {"fake", "test", "openai", "none", "ollama"}:
            raise ValueError("AI_PROVIDER (or legacy PROVIDER_MODE) must be fake, test, none, ollama, or openai")
        if self.provider_mode == "ollama":
            from .ollama_provider import validate_local_base_url
            validate_local_base_url(self.ollama_base_url)
