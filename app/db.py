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
CREATE TABLE IF NOT EXISTS google_oauth_sessions (
 state_hash TEXT PRIMARY KEY, verifier_reference TEXT NOT NULL, redirect_uri TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_google_oauth_sessions_expires ON google_oauth_sessions(expires_at);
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
 customer_type TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', archived_at TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS template_versions (
 id TEXT PRIMARY KEY, template_id TEXT NOT NULL, version INTEGER NOT NULL, subject_template TEXT NOT NULL,
 body_template TEXT NOT NULL, rich_content_json TEXT, variable_mappings_json TEXT, created_at TEXT NOT NULL, UNIQUE(template_id, version), FOREIGN KEY(template_id) REFERENCES templates(id)
);
CREATE TABLE IF NOT EXISTS email_assets (
 id TEXT PRIMARY KEY, display_name TEXT NOT NULL, original_filename TEXT NOT NULL, mime_type TEXT NOT NULL,
 size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, storage_path TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT, deleted_reason TEXT, deleted_source TEXT,
 restorable INTEGER NOT NULL DEFAULT 1, purge_at TEXT, purged_at TEXT, import_session_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_email_assets_active ON email_assets(active, deleted_at, purged_at);
CREATE TABLE IF NOT EXISTS template_import_sessions (
 id TEXT PRIMARY KEY, source_filename TEXT NOT NULL, asset_ids_json TEXT NOT NULL DEFAULT '[]',
 created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_template_import_sessions_expires ON template_import_sessions(expires_at);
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
 exclusion_reason TEXT, qualification_reason TEXT, qualification_confidence REAL, qualification_evidence_json TEXT, qualification_updated_at TEXT, current_state TEXT NOT NULL, first_seen_at TEXT NOT NULL, geography_status TEXT NOT NULL DEFAULT 'GEOGRAPHY_UNVERIFIED', geography_reason TEXT, geography_matched_scope_json TEXT, geography_failed_level TEXT,
 projected_country TEXT, projected_admin_level_1 TEXT, projected_admin_level_2 TEXT, projected_city TEXT,
 projected_country_code TEXT, projected_admin_level_1_code TEXT, projected_admin_level_2_code TEXT, projected_city_code TEXT,
 projected_geography_entity_id TEXT, projected_normalized_geography_json TEXT,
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
CREATE TABLE IF NOT EXISTS research_jobs (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, job_type TEXT NOT NULL, status TEXT NOT NULL,
 started_at TEXT NOT NULL, finished_at TEXT, processed_count INTEGER NOT NULL DEFAULT 0,
 imported_count INTEGER NOT NULL DEFAULT 0, duplicate_count INTEGER NOT NULL DEFAULT 0,
 error TEXT, details_json TEXT NOT NULL DEFAULT '{}',
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS company_research_sources (
 campaign_id TEXT NOT NULL, company_id TEXT NOT NULL, source_type TEXT NOT NULL,
 first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, source_file TEXT,
 PRIMARY KEY(campaign_id, company_id, source_type),
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id), FOREIGN KEY(company_id) REFERENCES companies(id)
);
CREATE TABLE IF NOT EXISTS research_observations (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, company_id TEXT NOT NULL,
 field_name TEXT NOT NULL, value_json TEXT, source_type TEXT NOT NULL, source_url TEXT,
 source_file TEXT, source_title TEXT, query TEXT, confidence REAL, status TEXT NOT NULL,
 job_id TEXT, observed_at TEXT NOT NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id), FOREIGN KEY(company_id) REFERENCES companies(id),
 FOREIGN KEY(job_id) REFERENCES research_jobs(id)
);
CREATE TABLE IF NOT EXISTS identity_conflicts (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, job_id TEXT, existing_company_id TEXT,
 incoming_company_name TEXT NOT NULL, incoming_website TEXT, incoming_external_id TEXT,
 decision TEXT NOT NULL, reason TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'OPEN',
 created_at TEXT NOT NULL, resolved_at TEXT,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id), FOREIGN KEY(job_id) REFERENCES research_jobs(id),
 FOREIGN KEY(existing_company_id) REFERENCES companies(id)
);
CREATE INDEX IF NOT EXISTS idx_identity_conflicts_campaign_open ON identity_conflicts(campaign_id, status, created_at);
CREATE TABLE IF NOT EXISTS contact_observations (
 id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, contact_id TEXT NOT NULL,
 field_name TEXT NOT NULL, value_json TEXT, source_type TEXT NOT NULL, source_url TEXT,
 source_note TEXT, job_id TEXT, retracted_at TEXT, retracted_reason TEXT, observed_at TEXT NOT NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id), FOREIGN KEY(contact_id) REFERENCES contacts(id)
);
CREATE INDEX IF NOT EXISTS idx_contact_observations_projection ON contact_observations(campaign_id, contact_id, field_name, retracted_at, observed_at);

CREATE TABLE IF NOT EXISTS outbound_messages (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, company_id TEXT, contact_id TEXT, sender_account_id TEXT,
 recipient_email TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, template_id TEXT, template_version INTEGER,
 message_kind TEXT NOT NULL, provider_message_id TEXT, status TEXT NOT NULL, tracking_url TEXT, sent_at TEXT,
 created_at TEXT NOT NULL, updated_at TEXT, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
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
CREATE TABLE IF NOT EXISTS followup_exclusion_sets (
 id TEXT PRIMARY KEY, campaign_id TEXT, name TEXT NOT NULL, criteria_json TEXT NOT NULL,
 created_at TEXT NOT NULL, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS followup_exclusion_entries (
 id INTEGER PRIMARY KEY AUTOINCREMENT, exclusion_set_id TEXT NOT NULL, inbound_message_id TEXT NOT NULL,
 campaign_id TEXT, company_id TEXT, contact_id TEXT, email TEXT, category TEXT NOT NULL,
 reason TEXT, created_at TEXT NOT NULL,
 UNIQUE(exclusion_set_id, inbound_message_id),
 FOREIGN KEY(exclusion_set_id) REFERENCES followup_exclusion_sets(id),
 FOREIGN KEY(inbound_message_id) REFERENCES inbound_messages(id)
);
CREATE INDEX IF NOT EXISTS idx_followup_exclusion_sets_campaign ON followup_exclusion_sets(campaign_id, created_at);
CREATE INDEX IF NOT EXISTS idx_followup_exclusion_entries_campaign ON followup_exclusion_entries(campaign_id, company_id, contact_id, email);
CREATE INDEX IF NOT EXISTS idx_followup_exclusion_entries_category ON followup_exclusion_entries(category);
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
CREATE TABLE IF NOT EXISTS activity_feed_visibility (
 audit_log_id INTEGER PRIMARY KEY, hidden_at TEXT NOT NULL, hidden_reason TEXT NOT NULL,
 FOREIGN KEY(audit_log_id) REFERENCES audit_logs(id)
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
        self._transaction_depth = 0
        self.conn.executescript(SCHEMA)
        self._ensure_column("google_oauth_sessions", "redirect_uri", "TEXT NOT NULL DEFAULT ''")
        self._ensure_column("campaign_contacts", "qualification_reason", "TEXT")
        self._ensure_column("campaign_contacts", "qualification_confidence", "REAL")
        # Qualification is an independently auditable gate. The detailed source
        # evidence remains in research_observations; these fields retain the
        # decision snapshot and when it was last recalculated.
        self._ensure_column("campaign_contacts", "qualification_evidence_json", "TEXT")
        self._ensure_column("campaign_contacts", "qualification_updated_at", "TEXT")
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
        # Geography is evaluated per Campaign Company membership.  The global
        # companies row remains identity/source compatibility data and cannot be
        # allowed to leak a Campaign-specific correction into another Campaign.
        for column in (
            "projected_country", "projected_admin_level_1", "projected_admin_level_2", "projected_city",
            "projected_country_code", "projected_admin_level_1_code", "projected_admin_level_2_code", "projected_city_code",
            "projected_geography_entity_id", "projected_normalized_geography_json",
        ):
            self._ensure_column("campaign_contacts", column, "TEXT")
        # Phase 2B migration: preserve message threading metadata for the read-only
        # inbox monitor, while keeping secrets outside SQLite.
        self._ensure_column("inbound_messages", "headers_json", "TEXT")
        self._ensure_column("inbound_messages", "in_reply_to", "TEXT")
        self._ensure_column("inbound_messages", "references_json", "TEXT")
        self._ensure_column("inbound_messages", "provider_uid", "TEXT")
        self._ensure_column("inbound_messages", "clean_reply_text", "TEXT")
        self._ensure_column("inbound_messages", "outbound_message_id", "TEXT")
        self._ensure_column("outbound_messages", "template_name_snapshot", "TEXT")
        self._ensure_column("outbound_messages", "outreach_round", "INTEGER")
        self._ensure_column("reply_classifications", "category", "TEXT")
        self._ensure_column("reply_classifications", "details_json", "TEXT NOT NULL DEFAULT '{}'")
        self._ensure_column("reply_classifications", "source", "TEXT NOT NULL DEFAULT 'automatic'")
        self._ensure_column("reply_classifications", "rule_id", "TEXT")
        self._ensure_column("template_versions", "rich_content_json", "TEXT")
        self._ensure_column("template_versions", "variable_mappings_json", "TEXT")
        self._ensure_column("email_assets", "import_session_id", "TEXT")
        # This index must be created only after the legacy-column migration.
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_email_assets_import_session ON email_assets(import_session_id)")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS template_import_sessions (
            id TEXT PRIMARY KEY, source_filename TEXT NOT NULL, asset_ids_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL, expires_at TEXT NOT NULL
        )""")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_template_import_sessions_expires ON template_import_sessions(expires_at)")
        self._ensure_column("templates", "customer_type", "TEXT NOT NULL DEFAULT ''")
        self._ensure_column("templates", "language", "TEXT NOT NULL DEFAULT ''")
        self._ensure_column("templates", "description", "TEXT NOT NULL DEFAULT ''")
        self._ensure_column("templates", "archived_at", "TEXT")
        self._ensure_column("outbound_messages", "missing_variables_json", "TEXT")
        self._ensure_column("outbound_messages", "html_body", "TEXT")
        self._ensure_column("outbound_messages", "plain_body", "TEXT")
        self._ensure_column("outbound_messages", "rich_content_snapshot_json", "TEXT")
        self._ensure_column("outbound_messages", "asset_snapshot_json", "TEXT")
        self._ensure_column("outbound_messages", "destination_website_snapshot_json", "TEXT")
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
        # Local Production Pilot / background monitor migrations. These tables
        # contain snapshots and opaque references only; credentials remain in
        # the OS credential store and the public gateway never uses this DB.
        self._ensure_column("campaigns", "production_approved_at", "TEXT")
        self._ensure_column("campaigns", "production_paused_at", "TEXT")
        self._ensure_column("campaigns", "production_approval_snapshot_json", "TEXT")
        self._ensure_column("contacts", "email_confidence", "TEXT")
        self._ensure_column("contacts", "email_source", "TEXT")
        self._ensure_column("contacts", "email_status", "TEXT")
        self._ensure_column("outbound_messages", "approved_draft_snapshot_json", "TEXT")
        self._ensure_column("outbound_messages", "idempotency_key", "TEXT")
        self._ensure_column("outbound_messages", "production_queue_id", "TEXT")
        self._ensure_column("outbound_messages", "updated_at", "TEXT")
        # Reversible user-data migration. These fields never erase audit/safety
        # rows; they only remove ordinary resources from active workflow views.
        for table in ("campaigns", "templates", "websites", "email_accounts", "test_recipients", "notification_channels", "no_go_lists"):
            self._ensure_column(table, "deleted_at", "TEXT")
            self._ensure_column(table, "deleted_reason", "TEXT")
            self._ensure_column(table, "deleted_source", "TEXT")
            self._ensure_column(table, "restorable", "INTEGER NOT NULL DEFAULT 1")
            self._ensure_column(table, "purge_at", "TEXT")
            self._ensure_column(table, "purged_at", "TEXT")
        self._ensure_column("campaign_contacts", "removed_at", "TEXT")
        self._ensure_column("campaign_contacts", "removed_reason", "TEXT")
        self._ensure_column("campaign_contacts", "removed_source", "TEXT")
        self._ensure_column("campaign_contacts", "purge_at", "TEXT")
        self._ensure_column("campaign_contacts", "purged_at", "TEXT")
        self._ensure_column("research_jobs", "retracted_at", "TEXT")
        self._ensure_column("research_jobs", "retracted_reason", "TEXT")
        self._ensure_column("research_jobs", "purge_at", "TEXT")
        self._ensure_column("research_jobs", "purged_at", "TEXT")
        self._ensure_column("research_observations", "retracted_at", "TEXT")
        self._ensure_column("research_observations", "retracted_reason", "TEXT")
        self._ensure_column("contact_observations", "job_id", "TEXT")
        self._ensure_column("company_research_sources", "active", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column("company_research_sources", "retracted_at", "TEXT")
        self._ensure_column("company_research_sources", "retracted_reason", "TEXT")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS research_job_companies (
          job_id TEXT NOT NULL, campaign_id TEXT NOT NULL, company_id TEXT NOT NULL,
          source_type TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
          retracted_at TEXT, retracted_reason TEXT, created_at TEXT NOT NULL,
          PRIMARY KEY(job_id, company_id, source_type),
          FOREIGN KEY(job_id) REFERENCES research_jobs(id),
          FOREIGN KEY(campaign_id) REFERENCES campaigns(id),
          FOREIGN KEY(company_id) REFERENCES companies(id)
        );
        CREATE INDEX IF NOT EXISTS idx_campaign_contacts_active ON campaign_contacts(campaign_id, removed_at);
        CREATE INDEX IF NOT EXISTS idx_job_companies_active ON research_job_companies(job_id, active);
        CREATE INDEX IF NOT EXISTS idx_observations_job_active ON research_observations(job_id, retracted_at);
        CREATE TABLE IF NOT EXISTS lifecycle_purge_tombstones (
          id INTEGER PRIMARY KEY AUTOINCREMENT, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
          campaign_id TEXT, event_type TEXT NOT NULL, protected_history INTEGER NOT NULL DEFAULT 0,
          purged_at TEXT NOT NULL, details_json TEXT NOT NULL DEFAULT '{}',
          UNIQUE(entity_type, entity_id, event_type)
        );
        CREATE INDEX IF NOT EXISTS idx_lifecycle_tombstones_campaign ON lifecycle_purge_tombstones(campaign_id, purged_at);
        CREATE TABLE IF NOT EXISTS production_queue (
          id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, company_id TEXT NOT NULL,
          contact_id TEXT, draft_id TEXT NOT NULL, draft_version INTEGER,
          sender_account_id TEXT NOT NULL, recipient_email_snapshot TEXT NOT NULL,
          subject_snapshot TEXT NOT NULL, body_snapshot TEXT NOT NULL,
          tracking_reference TEXT NOT NULL, tracking_url_snapshot TEXT NOT NULL,
          idempotency_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'PENDING',
          attempt_count INTEGER NOT NULL DEFAULT 0, last_error TEXT, selected INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, sent_at TEXT,
          provider_message_id TEXT, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
        );
        CREATE TABLE IF NOT EXISTS production_send_audits (
          id TEXT PRIMARY KEY, queue_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
          company_id TEXT, contact_id TEXT, sender_account_id TEXT, recipient TEXT NOT NULL,
          draft_version INTEGER, tracking_reference TEXT, safety_gate_result_json TEXT NOT NULL,
          status TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'PRODUCTION', provider_message_id TEXT,
          error_code TEXT, created_at TEXT NOT NULL, sent_at TEXT,
          FOREIGN KEY(queue_id) REFERENCES production_queue(id)
        );
        CREATE TABLE IF NOT EXISTS mailbox_checkpoints (
          sender_account_id TEXT PRIMARY KEY, last_checked_at TEXT, last_processed_uid TEXT,
          last_processed_message_id TEXT, provider_cursor TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tracking_sync_state (
          id INTEGER PRIMARY KEY CHECK(id=1), cursor TEXT, updated_at TEXT NOT NULL
        );
        """)
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS reply_categories (
          key TEXT PRIMARY KEY, display_name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
          default_followup_action TEXT NOT NULL DEFAULT 'NO_ACTION', exclusion_behavior TEXT NOT NULL DEFAULT 'FOLLOWUP_ONLY',
          temporary_exclusion_days INTEGER, display_order INTEGER NOT NULL DEFAULT 100,
          is_system INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reply_classification_rules (
          id TEXT PRIMARY KEY, category_key TEXT NOT NULL, match_any_json TEXT NOT NULL DEFAULT '[]',
          match_all_json TEXT NOT NULL DEFAULT '[]', exclude_json TEXT NOT NULL DEFAULT '[]', priority INTEGER NOT NULL DEFAULT 100,
          scope_campaign_id TEXT, scope_template_id TEXT, scope_template_version INTEGER, scope_outreach_round INTEGER,
          is_system INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          FOREIGN KEY(category_key) REFERENCES reply_categories(key)
        );
        CREATE INDEX IF NOT EXISTS idx_reply_rules_priority ON reply_classification_rules(active, priority, created_at);
        CREATE TABLE IF NOT EXISTS reply_classification_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT, inbound_message_id TEXT NOT NULL, previous_category TEXT, new_category TEXT NOT NULL,
          source TEXT NOT NULL, rule_id TEXT, changed_at TEXT NOT NULL, actor TEXT, details_json TEXT NOT NULL DEFAULT '{}',
          FOREIGN KEY(inbound_message_id) REFERENCES inbound_messages(id)
        );
        CREATE INDEX IF NOT EXISTS idx_reply_history_inbound ON reply_classification_history(inbound_message_id, changed_at);
        """)
        # Reply-center tables were introduced after the original schema.  Keep
        # their migrations additive so an older database can still open without
        # losing any historical reply or classification evidence.
        self._ensure_column("reply_classification_rules", "scope_template_version", "INTEGER")
        self._ensure_column("reply_classification_rules", "scope_outreach_round", "INTEGER")
        self._ensure_column("reply_classification_rules", "is_system", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("reply_classification_rules", "active", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column("reply_classification_rules", "updated_at", "TEXT")
        self._ensure_column("followup_exclusion_entries", "exclude_until", "TEXT")
        now = utc_now()
        defaults = [
          ("INTERESTED", "Interested", "A positive buying signal.", "SALES_ACTION", "FOLLOWUP_ONLY", 10),
          ("NOT_INTERESTED", "Not Interested", "A clear business rejection.", "EXCLUDE_FOLLOWUP", "FOLLOWUP_ONLY", 20),
          ("UNSUBSCRIBE", "Unsubscribe", "A request not to receive further contact.", "GLOBAL_SUPPRESSION", "GLOBAL_SUPPRESSION", 30),
          ("INVALID_MAILBOX", "Invalid / Old Mailbox", "An unusable or bounced address.", "EMAIL_INVALIDATION", "EMAIL_INVALIDATION", 40),
          ("FORWARDED_NEW_CONTACT", "Forwarded / New Contact", "A reply that names another person.", "NEEDS_REVIEW", "FOLLOWUP_ONLY", 50),
          ("AUTO_REPLY", "Auto Reply", "An automatic or out-of-office response.", "NO_ACTION", "NONE", 60),
          ("NEEDS_REVIEW", "Needs Review", "A reply requiring a human decision.", "NEEDS_REVIEW", "FOLLOWUP_ONLY", 1000),
        ]
        for key, label, desc, action, behavior, order in defaults:
            # Only the fail-closed safety concepts are undeletable.  Other
            # shipped categories remain ordinary defaults that users may
            # customize or deactivate without weakening unsubscribe/mailbox
            # protection.
            is_system = 1 if key in {"UNSUBSCRIBE", "INVALID_MAILBOX", "NEEDS_REVIEW"} else 0
            self.conn.execute("INSERT OR IGNORE INTO reply_categories(key,display_name,description,default_followup_action,exclusion_behavior,display_order,is_system,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (key,label,desc,action,behavior,order,is_system,1,now,now))
        self.conn.execute("UPDATE reply_categories SET is_system=0 WHERE key IN ('INTERESTED','NOT_INTERESTED','FORWARDED_NEW_CONTACT','AUTO_REPLY')")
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
        outermost = self._transaction_depth == 0
        if outermost:
            self.conn.execute("BEGIN")
        self._transaction_depth += 1
        try:
            yield self.conn
            self._transaction_depth -= 1
            if outermost:
                self.conn.commit()
        except Exception:
            self._transaction_depth -= 1
            if outermost:
                self.conn.rollback()
            raise

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, params)
        if self._transaction_depth == 0:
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
