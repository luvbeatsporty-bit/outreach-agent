"""Stage 2C / AUD-P2-05: strict CampaignConfig validation with field paths."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .errors import ValidationError

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_RESEARCH_MODES = {"ai_discovery_ai_research", "upload_only", "upload_and_enrich", "manual"}
_EMAIL_MODES = {"ai_generate", "ai_generate_and_edit", "user_template", "USER_TEMPLATE"}


@dataclass
class CampaignConfig:
    name: str
    customer_type: str
    icp_description: str
    include_conditions: list[str] = field(default_factory=list)
    exclude_conditions: list[str] = field(default_factory=list)
    additional_target_notes: str = ""
    country: str = ""
    admin_level_1: list[str] = field(default_factory=list)
    admin_level_2: list[str] = field(default_factory=list)
    cities: list[str] = field(default_factory=list)
    geography_scope: str = "selected_regions"
    research_fields: list[str] = field(default_factory=list)
    custom_research_fields: list[str] = field(default_factory=list)
    research_notes: str = ""
    research_mode: str = "ai_discovery_ai_research"
    email_mode: str = "ai_generate"
    target_recipient_role: str = ""
    product_or_service: str = ""
    value_proposition: str = ""
    email_goal: str = "start a conversation"
    language: str = "English"
    tone: str = "professional"
    cta: str = "Would you be open to a short conversation?"
    email_notes: str = ""
    # Preserve the supplied reply Skill default: ordinary declines need human review.
    ordinary_rejection_policy: str = "human_review"
    website_url: str = ""
    tracking_enabled: bool = True
    sender_account_id: str | None = None
    # Stage 4.5 P2-01: explicit optional sender identity; never inferred by the model.
    sender_name: str = ""
    sender_title: str = ""
    sender_organization: str = ""
    test_email: str = ""
    test_notification_channel_id: str | None = None
    production_routing: dict[str, str] = field(default_factory=dict)
    no_go_list_ids: list[str] = field(default_factory=list)
    follow_up_rules: dict[str, Any] = field(default_factory=lambda: {"enabled": False, "delay_days": 5, "max_steps": 1})
    sending_limits: dict[str, int] = field(default_factory=lambda: {"per_run": 50, "per_day": 100})
    template_id: str | None = None
    template_version: int | None = None
    research_import_path: str = ""
    research_import_mapping: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CampaignConfig":
        if not isinstance(data, dict):
            raise ValidationError("Campaign configuration must be a JSON object", details={"path": "$"})
        known = set(cls.__dataclass_fields__)
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValidationError(f"Unknown campaign configuration field(s): {', '.join(unknown)}", details={"path": "$", "unknown_fields": unknown})
        try:
            config = cls(**data)
        except TypeError as exc:
            raise ValidationError(f"Invalid campaign configuration: {exc}", details={"path": "$"}) from exc
        config.validate()
        return config

    @staticmethod
    def _positive_int(value: Any, path: str) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValidationError(f"{path} must be a positive integer", details={"path": path})
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{path} must be a positive integer", details={"path": path}) from exc
        if number <= 0:
            raise ValidationError(f"{path} must be a positive integer", details={"path": path})
        return number

    def validate(self) -> None:
        for required in ("name", "customer_type", "country"):
            if not isinstance(getattr(self, required), str) or not getattr(self, required).strip():
                raise ValidationError(f"{required} is required", details={"path": required})
        if self.test_email and not _EMAIL_RE.match(self.test_email.strip()):
            raise ValidationError("test_email must be a valid email address", details={"path": "test_email"})
        if self.website_url:
            from .tracking import validate_destination_url
            try:
                validate_destination_url(self.website_url)
            except ValidationError as exc:
                raise ValidationError(f"website_url is invalid: {exc}", details={"path": "website_url"}) from exc
        if self.research_mode not in _RESEARCH_MODES:
            raise ValidationError(f"research_mode must be one of {sorted(_RESEARCH_MODES)}", details={"path": "research_mode"})
        if self.email_mode not in _EMAIL_MODES:
            raise ValidationError(f"email_mode must be one of {sorted(_EMAIL_MODES)}", details={"path": "email_mode"})
        if self.ordinary_rejection_policy not in {"human_review", "suppress"}:
            raise ValidationError("ordinary_rejection_policy must be human_review or suppress", details={"path": "ordinary_rejection_policy"})
        if not isinstance(self.sending_limits, dict):
            raise ValidationError("sending_limits must be an object", details={"path": "sending_limits"})
        self._positive_int(self.sending_limits.get("per_run", 50), "sending_limits.per_run")
        self._positive_int(self.sending_limits.get("per_day", 100), "sending_limits.per_day")
        if not isinstance(self.follow_up_rules, dict):
            raise ValidationError("follow_up_rules must be an object", details={"path": "follow_up_rules"})
        delay = self.follow_up_rules.get("delay_days", 5)
        if isinstance(delay, bool) or not isinstance(delay, int) or delay < 0:
            raise ValidationError("follow_up_rules.delay_days must be a non-negative integer", details={"path": "follow_up_rules.delay_days"})
        if "max_steps" in self.follow_up_rules:
            self._positive_int(self.follow_up_rules["max_steps"], "follow_up_rules.max_steps")
        if self.template_version is not None:
            self._positive_int(self.template_version, "template_version")
        for key in ("include_conditions", "exclude_conditions", "admin_level_1", "admin_level_2", "cities", "research_fields", "custom_research_fields", "no_go_list_ids"):
            if not isinstance(getattr(self, key), list):
                raise ValidationError(f"{key} must be a list", details={"path": key})
        for key in ("production_routing", "research_import_mapping"):
            if not isinstance(getattr(self, key), dict):
                raise ValidationError(f"{key} must be an object", details={"path": key})


@dataclass
class Lead:
    external_id: str
    company_name: str
    website: str
    country: str
    admin_level_1: str
    city: str
    customer_type: str
    description: str = ""
    source_urls: list[str] = field(default_factory=list)
    contact_name: str = ""
    contact_role: str = ""
    business_email: str = ""
    custom_fields: dict[str, Any] = field(default_factory=dict)
    qualification_status: str = ""
    qualification_reason: str = ""
    qualification_confidence: float = 0.0


@dataclass
class InboundMessage:
    message_id: str
    sender_email: str
    subject: str
    body: str
    company_name: str = ""
    contact_id: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
