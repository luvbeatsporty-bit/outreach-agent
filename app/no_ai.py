from __future__ import annotations

import re
from typing import Any


class AIResearchUnavailable(RuntimeError):
    pass


class NoAISearchProvider:
    def discover(self, config: dict[str, Any]):
        raise AIResearchUnavailable(
            "AI Research unavailable — configure an AI Provider or use Upload Existing Research."
        )


class NoAIResearchProvider:
    """Manual-research mode: no model calls and no fabricated values."""

    def research_company(self, lead, fields: list[str], notes: str) -> dict[str, Any]:
        raise AIResearchUnavailable(
            "AI enrichment is unavailable. Uploaded research remains usable; configure an AI Provider to enrich missing fields."
        )

    def research_contact(self, lead, role: str) -> dict[str, Any]:
        raise AIResearchUnavailable(
            "AI contact research is unavailable. Add or edit a public contact manually."
        )


class DeterministicReplyClassifier:
    """No-API fallback: only classify clear signals, otherwise require a human."""

    _INTERESTED = re.compile(
        r"\b(pric(?:e|ing)|quote|spec(?:ification)?s?|catalog(?:ue)?|sample|demo|meeting|"
        r"schedule|next step|technical details?|delivery|partnership|let'?s talk|interested)\b",
        re.I,
    )
    _REDIRECT = re.compile(r"\b(contact|speak to|reach out to|wrong person|please email)\b", re.I)
    _REJECTION = re.compile(r"\b(not interested|no interest|please do not email|do not send)\b", re.I)
    _EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")

    def classify(self, text: str) -> dict[str, Any]:
        # Explicit rejection must be evaluated before positive-intent keywords:
        # "not interested" contains "interested" and must never route to sales.
        if self._REJECTION.search(text):
            return {"intent": "DO_NOT_CONTACT", "confidence": 0.95, "rationale": "Deterministic explicit rejection phrase"}
        if self._INTERESTED.search(text):
            return {"intent": "INTERESTED", "confidence": 0.95, "rationale": "Deterministic positive-intent phrase"}
        if self._REDIRECT.search(text):
            email = self._EMAIL.search(text)
            payload: dict[str, Any] = {"intent": "REDIRECT_CONTACT", "confidence": 0.86, "rationale": "Deterministic redirect phrase"}
            if email:
                payload["extracted_contact_email"] = email.group(0)
            return payload
        return {"intent": "HUMAN_REVIEW", "confidence": 0.0, "rationale": "No AI Provider is configured; human review is required."}
