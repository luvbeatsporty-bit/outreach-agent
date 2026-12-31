"""Stage 2D / D5: model provider abstraction decoupling Agent Runtime from vendor SDK."""
from __future__ import annotations

from typing import Any, Protocol

from .config import ProviderSettings
from .errors import ValidationError
from .openai_provider import AGENT_DECISION_SCHEMA, OpenAIResponsesClient, validate_strict_schema


class ModelProvider(Protocol):
    name: str

    def structured(self, *, operation: str, instructions: str, input_text: str,
                   schema_name: str, schema: dict[str, Any], model: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        ...


class OpenAIModelProvider:
    """Adapter over the existing OpenAIResponsesClient; no SDK types leak to Runtime."""

    name = "openai_responses"

    def __init__(self, client: OpenAIResponsesClient, settings: ProviderSettings | None = None):
        self.client = client
        self.settings = settings or client.settings

    def structured(self, *, operation: str, instructions: str, input_text: str,
                   schema_name: str, schema: dict[str, Any], model: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        data, sources, meta = self.client.structured(
            model=model or self.settings.schema_model, operation=operation,
            instructions=instructions, input_text=input_text,
            schema_name=schema_name, schema=schema, web_search=False,
        )
        usage = meta.get("usage") or {}
        return data, {"usage": usage, "sources": sources, "estimated_cost": meta.get("estimated_cost", 0.0), "truncated": meta.get("truncated", False)}


class ScriptedModelProvider:
    """Contract-test double returning queued decisions; never contacts an external API."""

    name = "scripted_contract_test"

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def structured(self, *, operation: str, instructions: str, input_text: str,
                   schema_name: str, schema: dict[str, Any], model: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        self.calls.append({"operation": operation, "instructions": instructions, "input_text": input_text, "schema_name": schema_name, "schema": schema})
        if not self.responses:
            raise RuntimeError("ScriptedModelProvider has no queued responses")
        response = self.responses.pop(0)
        if schema_name == "agent_decision" and schema == AGENT_DECISION_SCHEMA:
            validate_strict_schema(schema, path="agent_decision")
            # Contract-test doubles must match the real strict schema, otherwise
            # tests can silently drift from the real ModelProvider path.
            if not isinstance(response, dict) or set(response) != set(schema["properties"]):
                raise ValidationError("ScriptedModelProvider response does not match AGENT_DECISION_SCHEMA fields")
            for key, value in response.items():
                if not isinstance(value, str):
                    raise ValidationError(f"ScriptedModelProvider response field '{key}' must be a string")
            if response["action"] not in {"call_tool", "clarify", "finish"}:
                raise ValidationError("ScriptedModelProvider response has an invalid action")
        return response, {"usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20}, "estimated_cost": 0.0}


__all__ = ["AGENT_DECISION_SCHEMA", "ModelProvider", "OpenAIModelProvider", "ScriptedModelProvider"]
