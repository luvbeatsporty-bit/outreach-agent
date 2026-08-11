from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS email_accounts (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL, email_address TEXT NOT NULL UNIQUE,
 credential_reference TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS test_recipients (
 id TEXT PRIMARY KEY, display_name TEXT NOT NULL, email_address TEXT NOT NULL UNIQUE,
 verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED', verification_token_hash TEXT,
 verification_expires_at TEXT, verification_sent_at TEXT, verification_attempts INTEGER NOT NULL DEFAULT 0,
 verified_at TEXT, active INTEGER NOT NULL DEFAULT 1, disabled_at TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS test_send_audits (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, sender_account_id TEXT NOT NULL,
 test_recipient_id TEXT NOT NULL, test_message_id TEXT NOT NULL, provider_message_id TEXT,
 tracking_token_id TEXT, reply_thread_id TEXT, mode TEXT NOT NULL DEFAULT 'TEST', status TEXT NOT NULL,
 sent_at TEXT NOT NULL, recipient_snapshot TEXT NOT NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id), FOREIGN KEY(sender_account_id) REFERENCES email_accounts(id),
 FOREIGN KEY(test_recipient_id) REFERENCES test_recipients(id)
);
CREATE TABLE IF NOT EXISTS test_suppressions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, test_recipient_id TEXT,
 email_address TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS templates (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, mode TEXT NOT NULL, body TEXT, active INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS template_versions (
 id TEXT PRIMARY KEY, template_id TEXT NOT NULL, version INTEGER NOT NULL, subject_template TEXT NOT NULL,
 body_template TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(template_id, version), FOREIGN KEY(template_id) REFERENCES templates(id)
);
CREATE TABLE IF NOT EXISTS notification_channels (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL, target TEXT NOT NULL,
 credential_reference TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS websites (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, default_url TEXT NOT NULL, country_urls_json TEXT NOT NULL DEFAULT '{}',
 active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_settings (
 key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS no_go_lists (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'campaign', active INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS no_go_entries (
 id INTEGER PRIMARY KEY AUTOINCREMENT, list_id TEXT NOT NULL, entry_type TEXT NOT NULL, value TEXT NOT NULL,
 reason TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, UNIQUE(list_id, entry_type, value), FOREIGN KEY(list_id) REFERENCES no_go_lists(id)
);
CREATE TABLE IF NOT EXISTS campaigns (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL, config_json TEXT NOT NULL,
 live_send INTEGER NOT NULL DEFAULT 0, approved_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS campaign_config_snapshots (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, config_json TEXT NOT NULL, created_at TEXT NOT NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS geographies (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, country TEXT NOT NULL, admin_level_1 TEXT, admin_level_2 TEXT,
 city TEXT, scope TEXT, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS companies (
 id TEXT PRIMARY KEY, external_id TEXT, company_name TEXT NOT NULL, website TEXT, country TEXT, admin_level_1 TEXT,
 city TEXT, customer_type TEXT, description TEXT, custom_fields_json TEXT, source_urls_json TEXT,
 country_code TEXT, admin_level_1_code TEXT, admin_level_2 TEXT, admin_level_2_code TEXT, city_code TEXT,
 geography_entity_id TEXT, geography_status TEXT NOT NULL DEFAULT 'GEOGRAPHY_UNVERIFIED', geography_validation_reason TEXT,
 geography_failed_level TEXT, geography_matched_scope_json TEXT, normalized_geography_json TEXT, created_at TEXT NOT NULL,
 UNIQUE(company_name, website)
);
CREATE TABLE IF NOT EXISTS contacts (
 id TEXT PRIMARY KEY, company_id TEXT NOT NULL, name TEXT, role TEXT, business_email TEXT, phone TEXT,
 custom_fields_json TEXT, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
 FOREIGN KEY(company_id) REFERENCES companies(id)
);
CREATE TABLE IF NOT EXISTS campaign_contacts (
 campaign_id TEXT NOT NULL, company_id TEXT NOT NULL, contact_id TEXT, qualification_status TEXT NOT NULL,
 exclusion_reason TEXT, qualification_reason TEXT, qualification_confidence REAL, current_state TEXT NOT NULL, first_seen_at TEXT NOT NULL, geography_status TEXT NOT NULL DEFAULT 'GEOGRAPHY_UNVERIFIED', geography_reason TEXT, geography_matched_scope_json TEXT, geography_failed_level TEXT,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(campaign_id, company_id), FOREIGN KEY(campaign_id) REFERENCES campaigns(id), FOREIGN KEY(company_id) REFERENCES companies(id), FOREIGN KEY(contact_id) REFERENCES contacts(id)
);
CREATE TABLE IF NOT EXISTS lead_discovery_runs (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
 candidate_count INTEGER NOT NULL DEFAULT 0, qualified_count INTEGER NOT NULL DEFAULT 0, excluded_count INTEGER NOT NULL DEFAULT 0,
 duplicate_count INTEGER NOT NULL DEFAULT 0, needs_review_count INTEGER NOT NULL DEFAULT 0, coverage_json TEXT NOT NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS lead_discovery_sources (
 id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, search_query TEXT NOT NULL, search_region TEXT,
 source TEXT, result_count INTEGER NOT NULL DEFAULT 0, FOREIGN KEY(run_id) REFERENCES lead_discovery_runs(id)
);
CREATE TABLE IF NOT EXISTS research_results (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, company_id TEXT NOT NULL, field_name TEXT NOT NULL,
 value_json TEXT, confidence REAL, status TEXT NOT NULL, researched_at TEXT NOT NULL, UNIQUE(campaign_id, company_id, field_name),
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id), FOREIGN KEY(company_id) REFERENCES companies(id)
);
CREATE TABLE IF NOT EXISTS research_fields (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, field_name TEXT NOT NULL, source TEXT NOT NULL,
 UNIQUE(campaign_id, field_name), FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS research_sources (
 id INTEGER PRIMARY KEY AUTOINCREMENT, research_result_id INTEGER NOT NULL, url TEXT NOT NULL, source_title TEXT, query TEXT, retrieved_at TEXT NOT NULL,
 FOREIGN KEY(research_result_id) REFERENCES research_results(id)
);
CREATE TABLE IF NOT EXISTS outbound_messages (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, company_id TEXT, contact_id TEXT, sender_account_id TEXT,
 recipient_email TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, template_id TEXT, template_version INTEGER,
 message_kind TEXT NOT NULL, provider_message_id TEXT, status TEXT NOT NULL, tracking_url TEXT, sent_at TEXT,
 created_at TEXT NOT NULL, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS inbound_messages (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, company_id TEXT, contact_id TEXT, sender_email TEXT NOT NULL,
 subject TEXT, body TEXT NOT NULL, message_type TEXT, received_at TEXT NOT NULL, processed_at TEXT,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS message_types (
 id INTEGER PRIMARY KEY AUTOINCREMENT, inbound_message_id TEXT NOT NULL UNIQUE, category TEXT NOT NULL,
 effective_reply INTEGER NOT NULL, details_json TEXT NOT NULL, FOREIGN KEY(inbound_message_id) REFERENCES inbound_messages(id)
);
CREATE TABLE IF NOT EXISTS reply_classifications (
 id INTEGER PRIMARY KEY AUTOINCREMENT, inbound_message_id TEXT NOT NULL UNIQUE, intent TEXT NOT NULL, confidence REAL,
 rationale TEXT, created_at TEXT NOT NULL, FOREIGN KEY(inbound_message_id) REFERENCES inbound_messages(id)
);
CREATE TABLE IF NOT EXISTS followups (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, company_id TEXT, contact_id TEXT, step INTEGER NOT NULL,
 due_at TEXT NOT NULL, status TEXT NOT NULL, body TEXT, created_at TEXT NOT NULL, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS suppression_list (
 id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, entry_type TEXT NOT NULL, value TEXT NOT NULL,
 reason TEXT, source TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, UNIQUE(scope, entry_type, value)
);
CREATE TABLE IF NOT EXISTS tracking_links (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, company_id TEXT, contact_id TEXT, destination_url TEXT NOT NULL,
 tracking_url TEXT NOT NULL UNIQUE, country TEXT, admin_level_1 TEXT, admin_level_2 TEXT, city TEXT, customer_type TEXT, template_id TEXT,
 template_version INTEGER, sender_account_id TEXT, campaign_name TEXT, campaign_slug TEXT, company_name TEXT,
 website_resource_id TEXT, base_destination_url TEXT, resolved_destination_url TEXT, tracking_token TEXT, research_snapshot_json TEXT NOT NULL DEFAULT '{}', first_clicked_at TEXT, last_clicked_at TEXT, click_count INTEGER NOT NULL DEFAULT 0,
 test_or_production TEXT NOT NULL DEFAULT 'PRODUCTION', created_at TEXT NOT NULL, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS tracking_clicks (
 id INTEGER PRIMARY KEY AUTOINCREMENT, tracking_link_id TEXT NOT NULL, clicked_at TEXT NOT NULL, user_agent TEXT,
 FOREIGN KEY(tracking_link_id) REFERENCES tracking_links(id)
);
CREATE TABLE IF NOT EXISTS tracking_click_events (
 event_id TEXT PRIMARY KEY, tracking_token_id TEXT NOT NULL, campaign_id TEXT NOT NULL, company_id TEXT, contact_id TEXT,
 clicked_at TEXT NOT NULL, campaign_snapshot_json TEXT NOT NULL DEFAULT '{}', geography_snapshot_json TEXT NOT NULL DEFAULT '{}',
 customer_type TEXT, template_id TEXT, template_version INTEGER, sender_account_id TEXT, website_resource_id TEXT,
 event_type TEXT NOT NULL, user_agent TEXT, FOREIGN KEY(tracking_token_id) REFERENCES tracking_links(id),
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS notifications (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, channel_id TEXT, event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
 provider_message_id TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS usage_logs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT, company_id TEXT, provider TEXT NOT NULL, model TEXT NOT NULL, operation TEXT NOT NULL, request_count INTEGER NOT NULL DEFAULT 1, search_count INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, estimated_cost REAL, started_at TEXT NOT NULL, completed_at TEXT NOT NULL, details_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_logs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT, event_type TEXT NOT NULL, entity_type TEXT, entity_id TEXT,
 details_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_campaign_contacts_state ON campaign_contacts(campaign_id, current_state);
CREATE INDEX IF NOT EXISTS idx_inbound_campaign ON inbound_messages(campaign_id, received_at);
CREATE INDEX IF NOT EXISTS idx_audit_campaign ON audit_logs(campaign_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tracking_events_campaign ON tracking_click_events(campaign_id, event_type, clicked_at);
CREATE INDEX IF NOT EXISTS idx_tracking_events_token ON tracking_click_events(tracking_token_id, clicked_at);
CREATE INDEX IF NOT EXISTS idx_test_send_audits_sender_day ON test_send_audits(sender_account_id, sent_at);
CREATE INDEX IF NOT EXISTS idx_test_send_audits_campaign ON test_send_audits(campaign_id, sent_at);
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Database:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or os.getenv("DATABASE_PATH", "data/outreach.db"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._ensure_column("campaign_contacts", "qualification_reason", "TEXT")
        self._ensure_column("campaign_contacts", "qualification_confidence", "REAL")
        self._ensure_column("research_sources", "source_title", "TEXT")
        self._ensure_column("research_sources", "query", "TEXT")
        self._ensure_column("geographies", "admin_level_2", "TEXT")
        self._ensure_column("companies", "country_code", "TEXT")
        self._ensure_column("companies", "admin_level_1_code", "TEXT")
        self._ensure_column("companies", "admin_level_2", "TEXT")
        self._ensure_column("companies", "admin_level_2_code", "TEXT")
        self._ensure_column("companies", "city_code", "TEXT")
        self._ensure_column("companies", "geography_entity_id", "TEXT")
        self._ensure_column("companies", "geography_status", "TEXT NOT NULL DEFAULT 'GEOGRAPHY_UNVERIFIED'")
        self._ensure_column("companies", "geography_validation_reason", "TEXT")
        self._ensure_column("companies", "geography_failed_level", "TEXT")
        self._ensure_column("companies", "geography_matched_scope_json", "TEXT")
        self._ensure_column("companies", "normalized_geography_json", "TEXT")
        self._ensure_column("campaign_contacts", "geography_status", "TEXT NOT NULL DEFAULT 'GEOGRAPHY_UNVERIFIED'")
        self._ensure_column("campaign_contacts", "geography_reason", "TEXT")
        self._ensure_column("campaign_contacts", "geography_matched_scope_json", "TEXT")
        self._ensure_column("campaign_contacts", "geography_failed_level", "TEXT")
        # Phase 2B migration: preserve message threading metadata for the read-only
        # inbox monitor, while keeping secrets outside SQLite.
        self._ensure_column("inbound_messages", "headers_json", "TEXT")
        self._ensure_column("inbound_messages", "in_reply_to", "TEXT")
        self._ensure_column("inbound_messages", "references_json", "TEXT")
        self._ensure_column("inbound_messages", "provider_uid", "TEXT")
        self._ensure_column("outbound_messages", "missing_variables_json", "TEXT")
        # Automatic Website / Tracking attribution metadata. Existing rows are
        # preserved; new rows use the normalized fields below.
        for column, definition in {
            "admin_level_2": "TEXT", "campaign_name": "TEXT", "campaign_slug": "TEXT",
            "company_name": "TEXT", "website_resource_id": "TEXT", "base_destination_url": "TEXT",
            "resolved_destination_url": "TEXT", "tracking_token": "TEXT",
            "research_snapshot_json": "TEXT NOT NULL DEFAULT '{}'",
            "first_clicked_at": "TEXT", "last_clicked_at": "TEXT", "click_count": "INTEGER NOT NULL DEFAULT 0",
            "test_or_production": "TEXT NOT NULL DEFAULT 'PRODUCTION'",
        }.items():
            self._ensure_column("tracking_links", column, definition)
        # Backfill human-readable aliases for existing tracking rows without changing
        # their opaque primary-key tokens or historic redirect destinations.
        self.conn.execute("UPDATE tracking_links SET tracking_token=id WHERE tracking_token IS NULL OR tracking_token='' ")
        self.conn.execute("UPDATE tracking_links SET resolved_destination_url=destination_url WHERE resolved_destination_url IS NULL OR resolved_destination_url='' ")
        # Phase 3: non-secret account configuration/capability metadata for the
        # local Web App. `credential_reference` remains the sole DB secret hook.
        self._ensure_column("email_accounts", "capabilities_json", "TEXT")
        self._ensure_column("email_accounts", "connection_config_json", "TEXT")
        self._ensure_column("email_accounts", "connection_status_json", "TEXT")
        # Real Email Test Mode data stays separate from production outbound and
        # suppression records. These migrations retain legacy local databases.
        self._ensure_column("outbound_messages", "delivery_mode", "TEXT NOT NULL DEFAULT 'PRODUCTION'")
        self._ensure_column("outbound_messages", "test_recipient_id", "TEXT")
        self._ensure_column("inbound_messages", "delivery_mode", "TEXT NOT NULL DEFAULT 'PRODUCTION'")
        self._ensure_column("inbound_messages", "test_recipient_id", "TEXT")
        self.conn.commit()

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        columns = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def log_usage(self, *, campaign_id: str | None, company_id: str | None, provider: str, model: str, operation: str, request_count: int = 1, search_count: int = 0, input_tokens: int | None = None, output_tokens: int | None = None, total_tokens: int | None = None, estimated_cost: float | None = None, details: dict[str, Any] | None = None, started_at: str | None = None, completed_at: str | None = None) -> None:
        self.execute("INSERT INTO usage_logs(campaign_id,company_id,provider,model,operation,request_count,search_count,input_tokens,output_tokens,total_tokens,estimated_cost,started_at,completed_at,details_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (campaign_id, company_id, provider, model, operation, request_count, search_count, input_tokens, output_tokens, total_tokens, estimated_cost, started_at or utc_now(), completed_at or utc_now(), json_dumps(details or {})))

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def audit(self, event_type: str, campaign_id: str | None = None, entity_type: str | None = None,
              entity_id: str | None = None, details: dict[str, Any] | None = None) -> None:
        self.execute(
            "INSERT INTO audit_logs(campaign_id,event_type,entity_type,entity_id,details_json,created_at) VALUES(?,?,?,?,?,?)",
            (campaign_id, event_type, entity_type, entity_id, json_dumps(details or {}), utc_now()),
        )

    def health(self) -> dict[str, Any]:
        return {"database": str(self.path), "schema": "ok", "tables": self.fetchone("SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table'")["n"]}
