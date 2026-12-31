from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import quote

from .errors import ConfigurationError, LeaseLostError


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS email_accounts (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL, email_address TEXT NOT NULL UNIQUE,
 credential_reference TEXT, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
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
 city TEXT, customer_type TEXT, description TEXT, custom_fields_json TEXT, source_urls_json TEXT, created_at TEXT NOT NULL,
 UNIQUE(company_name, website)
);
CREATE TABLE IF NOT EXISTS contacts (
 id TEXT PRIMARY KEY, company_id TEXT NOT NULL, name TEXT, role TEXT, business_email TEXT, phone TEXT,
 custom_fields_json TEXT, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
 FOREIGN KEY(company_id) REFERENCES companies(id)
);
CREATE TABLE IF NOT EXISTS campaign_contacts (
 campaign_id TEXT NOT NULL, company_id TEXT NOT NULL, contact_id TEXT, qualification_status TEXT NOT NULL,
 exclusion_reason TEXT, qualification_reason TEXT, qualification_confidence REAL, current_state TEXT NOT NULL, first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL,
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
 tracking_url TEXT NOT NULL UNIQUE, country TEXT, admin_level_1 TEXT, city TEXT, customer_type TEXT, template_id TEXT,
 template_version INTEGER, sender_account_id TEXT, created_at TEXT NOT NULL, FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS tracking_clicks (
 id INTEGER PRIMARY KEY AUTOINCREMENT, tracking_link_id TEXT NOT NULL, clicked_at TEXT NOT NULL, user_agent TEXT,
 FOREIGN KEY(tracking_link_id) REFERENCES tracking_links(id)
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
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Database:
    def __init__(self, path: str | Path | None = None, *, ensure_schema: bool = True,
                 migrate_to: int | None = None, readonly: bool = False):
        self.path = Path(path or os.getenv("DATABASE_PATH", "data/outreach.db"))
        self.readonly = readonly
        self._lock = threading.RLock()
        self._guard_local = threading.local()
        self._tx_depth = 0
        if readonly:
            if not self.path.is_file():
                raise ConfigurationError(f"Database does not exist: {self.path}; read-only commands never create a database")
            uri = f"file:{quote(str(self.path.resolve()))}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            if ensure_schema:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            # Agent tool execution uses a timeout worker thread; guard all SQLite
            # access with an RLock and allow shared connection across threads.
            self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA foreign_keys = ON")
            self.conn.execute("PRAGMA busy_timeout = 5000")
            if not readonly and ensure_schema:
                self.conn.executescript(SCHEMA)
                self._legacy_ensure_columns()
                from .migrations import LATEST_VERSION, migrate
                migrate(self.conn, LATEST_VERSION if migrate_to is None else migrate_to)
                self.conn.commit()

    def bind_execution_guard(self, *, task_id: str, execution_id: str, worker_id: str | None = None,
                             abort_check: Callable[[], bool] | None = None) -> None:
        """Stage 3.9 P2-03: bind the current thread to one agent execution.

        Any subsequent DB write from this thread fails closed with LeaseLostError
        as soon as the execution's lease/identity is lost, even if the tool handler
        thread itself cannot be force-terminated by Python.
        """
        self._guard_local.guard = {
            "task_id": task_id, "execution_id": execution_id,
            "worker_id": worker_id, "abort_check": abort_check,
        }

    def clear_execution_guard(self) -> None:
        if hasattr(self._guard_local, "guard"):
            del self._guard_local.guard

    def _check_execution_guard(self) -> None:
        guard = getattr(self._guard_local, "guard", None)
        if not guard:
            return
        check = guard.get("abort_check")
        if check is not None and check():
            raise LeaseLostError("Execution lease/heartbeat lost; DB write from unconfirmed handler blocked")
        tables = {row["name"] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "agent_tasks" not in tables or "agent_executions" not in tables:
            return
        row = self.conn.execute(
            "SELECT execution_id,status FROM agent_tasks WHERE id=?", (guard["task_id"],)).fetchone()
        if not row or row["execution_id"] != guard["execution_id"] or row["status"] != "running":
            raise LeaseLostError("Execution was rotated or task is not running; DB write from stale handler blocked")
        ex = self.conn.execute(
            "SELECT status,worker_id FROM agent_executions WHERE task_id=? AND execution_id=?",
            (guard["task_id"], guard["execution_id"])).fetchone()
        if not ex or ex["status"] != "running":
            raise LeaseLostError("Execution is no longer running; DB write from stale handler blocked")
        if ex["worker_id"] and guard.get("worker_id") and ex["worker_id"] != guard["worker_id"]:
            raise LeaseLostError("Worker identity mismatch; DB write from stale handler blocked")

    def _legacy_ensure_columns(self) -> None:
        self._ensure_column("campaign_contacts", "qualification_reason", "TEXT")
        self._ensure_column("campaign_contacts", "qualification_confidence", "REAL")
        self._ensure_column("research_sources", "source_title", "TEXT")
        self._ensure_column("research_sources", "query", "TEXT")
        self._ensure_column("geographies", "admin_level_2", "TEXT")
        self._ensure_column("inbound_messages", "headers_json", "TEXT")
        self._ensure_column("inbound_messages", "in_reply_to", "TEXT")
        self._ensure_column("inbound_messages", "references_json", "TEXT")
        self._ensure_column("inbound_messages", "provider_uid", "TEXT")
        self._ensure_column("outbound_messages", "missing_variables_json", "TEXT")

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        with self._lock:
            columns = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in columns:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def log_usage(self, *, campaign_id: str | None, company_id: str | None, provider: str, model: str, operation: str, request_count: int = 1, search_count: int = 0, input_tokens: int | None = None, output_tokens: int | None = None, total_tokens: int | None = None, estimated_cost: float | None = None, details: dict[str, Any] | None = None, started_at: str | None = None, completed_at: str | None = None) -> None:
        self.execute("INSERT INTO usage_logs(campaign_id,company_id,provider,model,operation,request_count,search_count,input_tokens,output_tokens,total_tokens,estimated_cost,started_at,completed_at,details_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (campaign_id, company_id, provider, model, operation, request_count, search_count, input_tokens, output_tokens, total_tokens, estimated_cost, started_at or utc_now(), completed_at or utc_now(), json_dumps(details or {})))

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Explicit atomicity boundary; nested calls use SAVEPOINTs."""
        with self._lock:
            if self.readonly:
                raise ConfigurationError("Read-only database connection cannot start a transaction")
            self._check_execution_guard()
            if self._tx_depth:
                savepoint = f"sp_{uuid.uuid4().hex[:10]}"
                self.conn.execute(f"SAVEPOINT {savepoint}")
                try:
                    yield self.conn
                    self._check_execution_guard()
                    self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                except Exception:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                    raise
                return
            self.conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            self._tx_depth += 1
            try:
                yield self.conn
                self._check_execution_guard()
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            finally:
                self._tx_depth -= 1

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            if not self.readonly:
                self._check_execution_guard()
            cur = self.conn.execute(sql, params)
            if not self._tx_depth and not self.readonly:
                self._check_execution_guard()
                self.conn.commit()
            return cur

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def audit(self, event_type: str, campaign_id: str | None = None, entity_type: str | None = None,
              entity_id: str | None = None, details: dict[str, Any] | None = None) -> None:
        self.execute(
            "INSERT INTO audit_logs(campaign_id,event_type,entity_type,entity_id,details_json,created_at) VALUES(?,?,?,?,?,?)",
            (campaign_id, event_type, entity_type, entity_id, json_dumps(details or {}), utc_now()),
        )

    def permissions_report(self) -> dict[str, Any]:
        """Stage 3.7-F P3-04: read-only permission check and deployment hint."""
        import os
        import stat
        path = str(self.path)
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            octal = f"{mode:04o}"
            world_or_group_readable = bool(mode & (stat.S_IRGRP | stat.S_IROTH))
        except OSError:
            octal = "unknown"
            world_or_group_readable = False
        return {
            "path": path, "mode": octal,
            "readable_by_group_or_others": world_or_group_readable,
            "recommended_mode": "0600",
            "deployment_hint": ("Run 'chmod 0600 <database>' after explicit operator authorization; "
                                "Stage 3.7 intentionally does not modify production database permissions."),
        }

    def health(self) -> dict[str, Any]:
        from .migrations import current_version
        return {
            "database": str(self.path), "schema": "ok",
            "tables": self.fetchone("SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table'")["n"],
            "migration_version": current_version(self.conn),
        }
