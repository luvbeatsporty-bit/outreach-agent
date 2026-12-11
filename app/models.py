from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class CampaignConfig:
    name: str
    customer_type: str
    icp_description: str
    include_conditions: list[str] = field(default_factory=list)
    exclude_conditions: list[str] = field(default_factory=list)
    additional_target_notes: str = ""
    country: str = ""
    # ISO-style code retained alongside the display name for geography-aware UIs.
    country_code: str = ""
    admin_level_1: list[str] = field(default_factory=list)
    admin_level_2: list[str] = field(default_factory=list)
    cities: list[str] = field(default_factory=list)
    # Typed Geography Entity payload retained alongside legacy projection fields.
    selected_locations: list[dict[str, Any]] = field(default_factory=list)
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
    # Preserve the supplied reply Skill default: ordinary declines need human review; only explicit opt-outs suppress automatically.
    ordinary_rejection_policy: str = "human_review"
    # Legacy direct destination URL remains for existing CLI campaigns only. New
    # Web campaigns select a reusable operator Website resource instead.
    website_url: str = ""
    # Automatically generated from typed campaign geography + customer type;
    # users never need to enter or edit this identifier.
    campaign_slug: str = ""
    destination_website_id: str | None = None
    tracking_enabled: bool = True
    sender_account_id: str | None = None
    # TEST uses a verified Test Recipient resource. DEMO is restricted to the
    # Fake / Demo provider and never performs a network send.
    email_test_mode: str = "TEST"
    test_recipient_id: str | None = None
    # Legacy compatibility only. Existing values are treated as UNVERIFIED
    # until the owner creates and verifies a Test Recipient resource.
    test_email: str = ""
    test_notification_channel_id: str | None = None
    production_routing: dict[str, str] = field(default_factory=dict)
    no_go_list_ids: list[str] = field(default_factory=list)
    follow_up_rules: dict[str, Any] = field(default_factory=lambda: {"enabled": False, "delay_days": 5, "max_steps": 1})
    sending_limits: dict[str, int] = field(default_factory=lambda: {"per_run": 50, "per_day": 100})
    template_id: str | None = None
    template_version: int | None = None
    # Optional import path/mapping used by the interactive no-AI wizard; never contains credentials.
    research_import_path: str = ""
    research_import_mapping: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CampaignConfig":
        fields = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in fields})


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
    # Typed, deterministic geography fields. Optional so legacy callers using
    # the original positional Lead constructor remain compatible.
    country_code: str = ""
    admin_level_1_code: str = ""
    admin_level_2: str = ""
    admin_level_2_code: str = ""
    city_code: str = ""
    geography_entity_id: str = ""
    geography_status: str = ""
    geography_validation_reason: str = ""
    geography_failed_level: str = ""
    geography_matched_scope: dict[str, Any] | None = None
    normalized_geography: dict[str, Any] | None = None


@dataclass
class InboundMessage:
    message_id: str
    sender_email: str
    subject: str
    body: str
    company_name: str = ""
    contact_id: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    # Clean presentation/classification text is separate from the parsed raw
    # inbound body so quoted history remains available for audit/reprocessing.
    clean_reply_text: str = ""
