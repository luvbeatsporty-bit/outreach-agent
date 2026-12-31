"""Stage 2D BudgetManager & loop detection."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..errors import BudgetExceededError


@dataclass
class BudgetConfig:
    max_steps: int = 12
    max_tool_calls: int = 20
    max_model_calls: int = 12
    timeout_seconds: int = 120
    token_budget: int = 40000
    cost_budget: float = 1.0
    max_retries: int = 2

    def validate(self) -> None:
        for field in ("max_steps", "max_tool_calls", "max_model_calls", "timeout_seconds", "token_budget"):
            if getattr(self, field) <= 0:
                raise ValueError(f"{field} must be positive")
        if self.cost_budget <= 0:
            raise ValueError("cost_budget must be positive")


class BudgetManager:
    def __init__(self, config: BudgetConfig | None = None, *, started_at: str | None = None):
        self.config = config or BudgetConfig()
        self.config.validate()
        self.started = datetime.now(UTC)
        self.deadline = self.started + timedelta(seconds=self.config.timeout_seconds)
        self.used_steps = 0
        self.used_tool_calls = 0
        self.used_model_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.estimated_cost = 0.0
        self.started_at = started_at or self.started.isoformat()

    def check(self, *, include_steps: bool = True) -> None:
        if datetime.now(UTC) > self.deadline:
            raise BudgetExceededError("Agent task timeout reached", details={"timeout_seconds": self.config.timeout_seconds})
        if include_steps and self.used_steps >= self.config.max_steps:
            raise BudgetExceededError("max_steps reached", details={"max_steps": self.config.max_steps})
        if self.used_tool_calls >= self.config.max_tool_calls:
            raise BudgetExceededError("max_tool_calls reached", details={"max_tool_calls": self.config.max_tool_calls})
        if self.used_model_calls >= self.config.max_model_calls:
            raise BudgetExceededError("max_model_calls reached", details={"max_model_calls": self.config.max_model_calls})
        if self.input_tokens + self.output_tokens >= self.config.token_budget:
            raise BudgetExceededError("token budget reached", details={"token_budget": self.config.token_budget})
        if self.estimated_cost >= self.config.cost_budget:
            raise BudgetExceededError("cost budget reached", details={"cost_budget": self.config.cost_budget})

    def consume_step(self) -> None:
        self.check()
        self.used_steps += 1

    def consume_model_call(self, *, input_tokens: int = 0, output_tokens: int = 0, cost: float = 0.0) -> None:
        # Step was already reserved by consume_step(); do not re-check step count.
        self.check(include_steps=False)
        self.used_model_calls += 1
        self.input_tokens += max(0, int(input_tokens))
        self.output_tokens += max(0, int(output_tokens))
        self.estimated_cost += max(0.0, float(cost))

    def consume_tool_call(self, cost_units: float = 0.0) -> None:
        self.check(include_steps=False)
        self.used_tool_calls += 1
        self.estimated_cost += max(0.0, float(cost_units))

    def remaining(self) -> dict[str, Any]:
        return {
            "steps": max(0, self.config.max_steps - self.used_steps),
            "tool_calls": max(0, self.config.max_tool_calls - self.used_tool_calls),
            "model_calls": max(0, self.config.max_model_calls - self.used_model_calls),
            "tokens": max(0, self.config.token_budget - self.input_tokens - self.output_tokens),
            "seconds": max(0.0, (self.deadline - datetime.now(UTC)).total_seconds()),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self.config), "started_at": self.started_at, "deadline_at": self.deadline.isoformat(),
            "used_steps": self.used_steps, "used_tool_calls": self.used_tool_calls, "used_model_calls": self.used_model_calls,
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens, "estimated_cost": self.estimated_cost,
            "remaining": self.remaining(),
        }


class LoopDetector:
    """Stop repeated identical tool calls that make no new progress."""

    def __init__(self, max_repeats: int = 2):
        self.max_repeats = max_repeats
        self._counts: dict[str, int] = {}
        self._observations: set[str] = set()

    # Volatile execution timing must not make semantically identical observations look new.
    VOLATILE_OBSERVATION_KEYS = frozenset({"duration_ms", "started_at", "finished_at"})

    def observation_hash(self, payload: Any) -> str:
        if isinstance(payload, dict):
            payload = {k: v for k, v in payload.items() if k not in self.VOLATILE_OBSERVATION_KEYS}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def record(self, tool_name: str, arguments: dict[str, Any], observation: Any) -> bool:
        """Return True when the same call repeats without producing a new observation."""
        obs_hash = self.observation_hash(observation)
        if obs_hash in self._observations:
            sig = f"{tool_name}:{self.observation_hash(arguments)}:{obs_hash}"
            self._counts[sig] = self._counts.get(sig, 0) + 1
            return self._counts[sig] >= self.max_repeats
        self._observations.add(obs_hash)
        self._counts.clear()
        return False
