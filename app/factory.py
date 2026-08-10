from __future__ import annotations

import os

from .config import ProviderSettings
from .db import Database
from .integrations.email import SMTPTestEmailProvider
from .integrations.feishu import FeishuWebhookProvider
from .no_ai import DeterministicReplyClassifier, NoAIResearchProvider, NoAISearchProvider
from .openai_provider import OpenAIReplyClassifier, OpenAIResearchProvider, OpenAIResponsesClient, OpenAISearchProvider
from .tracking import TrackingService
from .workflow import CampaignEngine


def _email_provider():
    provider = os.getenv("EMAIL_PROVIDER", "fake").strip().lower()
    if provider == "fake":
        return None
    if provider in {"smtp", "smtp_imap", "smtp_test_only"}:
        return SMTPTestEmailProvider()
    raise ValueError("EMAIL_PROVIDER must be fake or smtp_test_only")


def _notification_provider():
    provider = os.getenv("NOTIFICATION_PROVIDER", "fake").strip().lower()
    if provider == "fake":
        return None
    if provider in {"feishu", "feishu_webhook", "feishu_webhook_test"}:
        return FeishuWebhookProvider()
    raise ValueError("NOTIFICATION_PROVIDER must be fake or feishu_webhook_test")


def create_engine(db: Database, *, settings: ProviderSettings | None = None, openai_api_key: str | None = None) -> CampaignEngine:
    settings = settings or ProviderSettings.from_env()
    settings.validate()
    kwargs = {"email": _email_provider(), "notifications": _notification_provider(), "tracking": TrackingService(db, os.getenv("TRACKING_BASE_URL", "http://127.0.0.1:8080"))}
    if settings.provider_mode == "fake":
        return CampaignEngine(db, **kwargs)
    if settings.provider_mode == "openai" and (openai_api_key or settings.openai_available):
        client = OpenAIResponsesClient(db, settings, api_key=openai_api_key)
        return CampaignEngine(
            db,
            search=OpenAISearchProvider(client, settings),
            research=OpenAIResearchProvider(client, settings),
            classifier=OpenAIReplyClassifier(client, settings),
            **kwargs,
        )
    # `none` and uncredentialed `openai` retain all manual operational flows.
    return CampaignEngine(
        db,
        search=NoAISearchProvider(),
        research=NoAIResearchProvider(),
        classifier=DeterministicReplyClassifier(),
        **kwargs,
    )
