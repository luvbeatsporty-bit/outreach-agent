from __future__ import annotations

import secrets
import uuid
from typing import Any

from .db import Database, json_dumps, utc_now
from .url_utils import merge_tracking_utm, normalize_website_url


class TrackingService:
    """Offline tracking-token service.

    Tracking tokens are the attribution source of truth.  Query parameters carry
    only campaign-level UTM metadata and never embed contact, email, company ID,
    or any other private lead identifier.
    """

    def __init__(self, db: Database, base_url: str = "https://tracking.invalid"):
        self.db = db
        self.base_url = normalize_website_url(base_url).rstrip("/")

    def create_link(
        self,
        campaign_id: str,
        destination_url: str,
        *,
        company_id: str | None = None,
        contact_id: str | None = None,
        country: str = "",
        admin_level_1: str = "",
        admin_level_2: str = "",
        city: str = "",
        customer_type: str = "",
        template_id: str | None = None,
        template_version: int | None = None,
        sender_account_id: str | None = None,
        campaign_name: str = "",
        campaign_slug: str = "",
        company_name: str = "",
        website_resource_id: str | None = None,
        research_snapshot: dict[str, Any] | None = None,
        test_or_production: str = "PRODUCTION",
    ) -> dict[str, str]:
        """Create one cryptographically opaque, per-contact tracking token."""
        mode = str(test_or_production or "PRODUCTION").upper()
        if mode not in {"TEST", "PRODUCTION"}:
            raise ValueError("tracking mode must be TEST or PRODUCTION")
        base_destination = normalize_website_url(destination_url)
        final_url = merge_tracking_utm(
            base_destination,
            campaign_slug=campaign_slug or campaign_id,
            template_id=template_id,
            template_version=template_version,
        )
        now = utc_now()
        # token_urlsafe uses cryptographic OS randomness. The unique DB key is an
        # additional guard against the already-negligible collision probability.
        for _ in range(5):
            token = secrets.token_urlsafe(24)
            tracking_url = f"{self.base_url}/t/{token}"
            try:
                self.db.execute(
                    "INSERT INTO tracking_links("
                    "id,campaign_id,company_id,contact_id,destination_url,tracking_url,country,admin_level_1,admin_level_2,city,customer_type,template_id,template_version,sender_account_id,"
                    "campaign_name,campaign_slug,company_name,website_resource_id,base_destination_url,resolved_destination_url,tracking_token,research_snapshot_json,test_or_production,created_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        token, campaign_id, company_id, contact_id, final_url, tracking_url,
                        country, admin_level_1, admin_level_2, city, customer_type, template_id,
                        template_version, sender_account_id, campaign_name, campaign_slug or campaign_id,
                        company_name, website_resource_id, base_destination, final_url, token,
                        json_dumps(research_snapshot or {}), mode, now,
                    ),
                )
                self.db.audit(
                    "Tracking Link Generated", campaign_id, "tracking_link", token,
                    {"destination_url": final_url, "test_or_production": mode, "campaign_slug": campaign_slug or campaign_id},
                )
                return {"id": token, "tracking_token": token, "tracking_url": tracking_url, "destination_url": final_url}
            except Exception as exc:
                # Do not hide a non-uniqueness storage failure. sqlite's text is
                # intentionally checked narrowly so normal database errors fail.
                if "UNIQUE constraint failed: tracking_links" not in str(exc):
                    raise
        raise RuntimeError("Could not generate a unique tracking token")

    def click(self, token: str, user_agent: str = "fake-browser") -> str:
        row = self.db.fetchone("SELECT * FROM tracking_links WHERE id=?", (token,))
        if not row:
            raise KeyError(token)
        link = dict(row)
        now = utc_now()
        event_type = "TEST_CLICK" if link.get("test_or_production") == "TEST" else "PRODUCTION_CLICK"
        campaign_snapshot = {
            "campaign_id": link["campaign_id"], "campaign_name": link.get("campaign_name") or "",
            "campaign_slug": link.get("campaign_slug") or link["campaign_id"],
        }
        geography_snapshot = {
            "country": link.get("country") or "", "admin_level_1": link.get("admin_level_1") or "",
            "admin_level_2": link.get("admin_level_2") or "", "city": link.get("city") or "",
        }
        # Keep legacy tracking_clicks populated for existing offline installations,
        # while the new event table stores immutable attribution per click.
        self.db.execute("INSERT INTO tracking_clicks(tracking_link_id,clicked_at,user_agent) VALUES(?,?,?)", (token, now, user_agent))
        self.db.execute(
            "INSERT INTO tracking_click_events("
            "event_id,tracking_token_id,campaign_id,company_id,contact_id,clicked_at,campaign_snapshot_json,geography_snapshot_json,customer_type,template_id,template_version,sender_account_id,website_resource_id,event_type,user_agent"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"click-{uuid.uuid4().hex}", token, link["campaign_id"], link.get("company_id"), link.get("contact_id"), now,
                json_dumps(campaign_snapshot), json_dumps(geography_snapshot), link.get("customer_type") or "",
                link.get("template_id"), link.get("template_version"), link.get("sender_account_id"),
                link.get("website_resource_id"), event_type, user_agent,
            ),
        )
        self.db.execute(
            "UPDATE tracking_links SET click_count=COALESCE(click_count,0)+1,first_clicked_at=COALESCE(first_clicked_at,?),last_clicked_at=? WHERE id=?",
            (now, now, token),
        )
        self.db.audit(
            "Click Received", link["campaign_id"], "tracking_link", token,
            {"event_type": event_type, "user_agent": user_agent},
        )
        return str(link["destination_url"])
