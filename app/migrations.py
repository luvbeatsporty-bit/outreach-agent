"""Stage 2 additive, transactional, reversible SQLite migrations.

Baseline (v1) is the original Stage 1 29-table schema. v2 adds only new tables,
columns and indexes; it never drops or rebuilds user tables, never deletes rows,
and runs inside a single SQLite transaction so any failure rolls back cleanly.
"""
from __future__ import annotations

import sqlite3

from .db import utc_now
from .suppression import normalize_domain

LATEST_VERSION = 3

V2_TABLES = (
    "send_attempts",
    "notification_outbox",
    "company_identity",
    "agent_tasks",
    "agent_steps",
    "agent_tool_calls",
    "agent_budgets",
    "agent_approvals",
)

V3_TABLES = (
    "agent_authorizations",
    "agent_executions",
)

V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
 version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS send_attempts (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 outbound_message_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
 idempotency_key TEXT NOT NULL UNIQUE, attempt_no INTEGER NOT NULL,
 mode TEXT NOT NULL DEFAULT 'live', status TEXT NOT NULL, provider_message_id TEXT,
 error_code TEXT, error_message TEXT,
 started_at TEXT NOT NULL, finished_at TEXT,
 FOREIGN KEY(outbound_message_id) REFERENCES outbound_messages(id),
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS notification_outbox (
 id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, channel_id TEXT,
 event_type TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
 payload_json TEXT NOT NULL, status TEXT NOT NULL,
 provider_message_id TEXT, error_code TEXT, error_message TEXT,
 attempt_count INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS company_identity (
 normalized_domain TEXT NOT NULL, country_norm TEXT NOT NULL,
 region_norm TEXT NOT NULL, city_norm TEXT NOT NULL,
 company_id TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
 PRIMARY KEY(normalized_domain, country_norm, region_norm, city_norm),
 FOREIGN KEY(company_id) REFERENCES companies(id)
);
CREATE TABLE IF NOT EXISTS agent_tasks (
 id TEXT PRIMARY KEY, campaign_id TEXT, goal TEXT NOT NULL,
 status TEXT NOT NULL, planner TEXT NOT NULL,
 plan_json TEXT, context_json TEXT, result_json TEXT,
 error_code TEXT, error_message TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
);
CREATE TABLE IF NOT EXISTS agent_steps (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL, step_no INTEGER NOT NULL,
 decision_json TEXT NOT NULL, tool_name TEXT, tool_arguments_json TEXT,
 tool_result_json TEXT, status TEXT NOT NULL, error_message TEXT,
 created_at TEXT NOT NULL, finished_at TEXT,
 UNIQUE(task_id, step_no), FOREIGN KEY(task_id) REFERENCES agent_tasks(id)
);
CREATE TABLE IF NOT EXISTS agent_tool_calls (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL, step_id TEXT,
 tool_name TEXT NOT NULL, arguments_json TEXT NOT NULL, result_json TEXT,
 status TEXT NOT NULL, duration_ms INTEGER, error_code TEXT, error_message TEXT,
 created_at TEXT NOT NULL, FOREIGN KEY(task_id) REFERENCES agent_tasks(id)
);
CREATE TABLE IF NOT EXISTS agent_budgets (
 task_id TEXT PRIMARY KEY, max_steps INTEGER NOT NULL, max_tool_calls INTEGER NOT NULL,
 max_model_calls INTEGER NOT NULL, used_steps INTEGER NOT NULL DEFAULT 0,
 used_tool_calls INTEGER NOT NULL DEFAULT 0, used_model_calls INTEGER NOT NULL DEFAULT 0,
 input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
 estimated_cost REAL NOT NULL DEFAULT 0, timeout_seconds INTEGER NOT NULL,
 token_budget INTEGER NOT NULL DEFAULT 40000, cost_budget REAL NOT NULL DEFAULT 1.0,
 started_at TEXT NOT NULL, deadline_at TEXT,
 FOREIGN KEY(task_id) REFERENCES agent_tasks(id)
);
CREATE TABLE IF NOT EXISTS agent_approvals (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL, tool_name TEXT NOT NULL,
 arguments_json TEXT NOT NULL, status TEXT NOT NULL,
 approver TEXT, created_at TEXT NOT NULL, decided_at TEXT,
 FOREIGN KEY(task_id) REFERENCES agent_tasks(id)
);
CREATE INDEX IF NOT EXISTS idx_send_attempts_message ON send_attempts(outbound_message_id, attempt_no);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON notification_outbox(status, created_at);
CREATE INDEX IF NOT EXISTS idx_company_identity_domain ON company_identity(normalized_domain);
CREATE INDEX IF NOT EXISTS idx_agent_steps_task ON agent_steps(task_id, step_no);
CREATE INDEX IF NOT EXISTS idx_agent_tool_calls_task ON agent_tool_calls(task_id, created_at);
"""

V2_COLUMNS: dict[str, dict[str, str]] = {
    "campaigns": {
        "error_code": "TEXT", "error_message": "TEXT", "failed_stage": "TEXT",
        "last_error_at": "TEXT", "agent_enabled": "INTEGER NOT NULL DEFAULT 0",
    },
    "inbound_messages": {
        "processing_status": "TEXT NOT NULL DEFAULT 'processing'",
        "idempotency_key": "TEXT", "error_code": "TEXT", "error_message": "TEXT",
    },
    "outbound_messages": {
        "idempotency_key": "TEXT", "send_status": "TEXT NOT NULL DEFAULT 'not_sent'",
        "send_attempts": "INTEGER NOT NULL DEFAULT 0",
        "last_error_code": "TEXT", "last_error_message": "TEXT",
    },
    "notifications": {
        "idempotency_key": "TEXT", "error_code": "TEXT", "error_message": "TEXT",
        "attempt_count": "INTEGER NOT NULL DEFAULT 0",
    },
    "companies": {"normalized_domain": "TEXT"},
    "research_sources": {"company_id": "TEXT", "evidence_type": "TEXT", "campaign_id": "TEXT"},
    "send_attempts": {"mode": "TEXT NOT NULL DEFAULT 'live'"},
    "agent_budgets": {
        "token_budget": "INTEGER NOT NULL DEFAULT 40000",
        "cost_budget": "REAL NOT NULL DEFAULT 1.0",
    },
}

V2_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_inbound_idempotency ON inbound_messages(idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_outbound_idempotency ON outbound_messages(idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_idempotency ON notifications(idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_companies_normalized_domain ON companies(normalized_domain)",
    "CREATE INDEX IF NOT EXISTS idx_research_sources_company ON research_sources(company_id)",
)


V3_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_authorizations (
 token_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, tool_name TEXT NOT NULL,
 arguments_hash TEXT NOT NULL, execution_id TEXT NOT NULL,
 approval_id TEXT, signature TEXT NOT NULL, status TEXT NOT NULL,
 created_at TEXT NOT NULL, consumed_at TEXT,
 FOREIGN KEY(task_id) REFERENCES agent_tasks(id)
);
CREATE TABLE IF NOT EXISTS agent_executions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, execution_id TEXT NOT NULL, task_id TEXT NOT NULL,
 status TEXT NOT NULL, started_at TEXT NOT NULL, heartbeat_at TEXT, lease_until TEXT,
 finished_at TEXT, reason TEXT, worker_id TEXT,
 UNIQUE(execution_id, task_id), FOREIGN KEY(task_id) REFERENCES agent_tasks(id)
);
"""

V3_COLUMNS: dict[str, dict[str, str]] = {
    "agent_approvals": {
        "arguments_hash": "TEXT", "execution_id": "TEXT", "expires_at": "TEXT",
        "consumed_at": "TEXT", "revoked_at": "TEXT", "signature": "TEXT", "revoke_reason": "TEXT",
    },
    "agent_tasks": {
        "execution_id": "TEXT", "lease_until": "TEXT", "heartbeat_at": "TEXT", "recovery_status": "TEXT",
    },
    "agent_executions": {"worker_id": "TEXT", "lease_until": "TEXT"},
    "agent_tool_calls": {
        "execution_id": "TEXT", "approval_id": "TEXT",
        "outcome_status": "TEXT NOT NULL DEFAULT 'OK'", "terminated": "INTEGER NOT NULL DEFAULT 0",
    },
    "send_attempts": {
        "execution_id": "TEXT", "lease_until": "TEXT",
        "resolution_status": "TEXT NOT NULL DEFAULT 'PENDING'",
        "resolved_by": "TEXT", "resolved_at": "TEXT", "resolution_basis": "TEXT",
    },
    "inbound_messages": {"execution_id": "TEXT", "lease_until": "TEXT"},
}

V3_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_agent_approvals_lookup ON agent_approvals(task_id, tool_name, status, execution_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_authorizations_status ON agent_authorizations(status, token_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_executions_task ON agent_executions(task_id, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_send_attempts_lease ON send_attempts(status, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_inbound_lease ON inbound_messages(processing_status, lease_until)",
)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def current_version(conn: sqlite3.Connection) -> int:
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "schema_migrations" not in tables:
        return 1
    row = conn.execute("SELECT MAX(version) v FROM schema_migrations").fetchone()
    return int(row["v"]) if row and row["v"] is not None else 1


def _add_columns(conn: sqlite3.Connection, columns: dict[str, dict[str, str]]) -> None:
    present = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    for table, cols in columns.items():
        if table not in present:
            continue
        existing = _columns(conn, table)
        for column, definition in cols.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _apply_v2(conn: sqlite3.Connection) -> None:
    # executescript implicitly commits; use per-statement execute to stay transactional.
    for statement in _split_statements(V2_SCHEMA):
        conn.execute(statement)
    _add_columns(conn, V2_COLUMNS)
    # Backfill normalized_domain for all pre-existing companies without deleting anything.
    for row in conn.execute("SELECT id, website, company_name FROM companies").fetchall():
        domain = normalize_domain(row["website"] or "")
        conn.execute("UPDATE companies SET normalized_domain=? WHERE id=?", (domain or None, row["id"]))
        if domain:
            conn.execute(
                "INSERT OR IGNORE INTO company_identity(normalized_domain,country_norm,region_norm,city_norm,company_id,created_at) VALUES(?,?,?,?,?,?)",
                (domain, "", "", "", row["id"], utc_now()),
            )
    for statement in V2_INDEXES:
        conn.execute(statement)
    conn.execute("INSERT OR IGNORE INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)", (2, "stage2_agent_reliability", utc_now()))


def _apply_v3(conn: sqlite3.Connection) -> None:
    for statement in _split_statements(V3_SCHEMA):
        conn.execute(statement)
    _add_columns(conn, V3_COLUMNS)
    for statement in V3_INDEXES:
        conn.execute(statement)
    conn.execute("INSERT OR IGNORE INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)", (3, "stage3_5_execution_approval_recovery", utc_now()))


def migrate(conn: sqlite3.Connection, target: int = LATEST_VERSION) -> int:
    """Apply migrations inside a single transaction; rolls back entirely on error."""
    version = current_version(conn)
    if target > LATEST_VERSION:
        raise ValueError(f"Unknown migration target: {target}")
    if target < version:
        return downgrade(conn, target)
    if target == version:
        # Repair partial databases (e.g. an interrupted column addition)
        # without changing schema_migrations or dropping any user data.
        if version >= 2:
            _ensure_v2_additive(conn)
        if version >= 3:
            _ensure_v3_additive(conn)
        return version
    try:
        conn.execute("BEGIN")
        if version < 2 and target >= 2:
            _apply_v2(conn)
        if version >= 2 and target >= 3:
            _apply_v2(conn)
        if version < 3 and target >= 3:
            _apply_v3(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return target


def _repair_v2(conn: sqlite3.Connection) -> None:
    _apply_v2(conn)


def _repair_v3(conn: sqlite3.Connection) -> None:
    for statement in _split_statements(V3_SCHEMA):
        conn.execute(statement)
    _add_columns(conn, V3_COLUMNS)
    for statement in V3_INDEXES:
        conn.execute(statement)


def _ensure_v2_additive(conn: sqlite3.Connection) -> None:
    """Idempotently restore missing v2 tables, additive columns and indexes."""
    try:
        conn.execute("BEGIN")
        _repair_v2(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _ensure_v3_additive(conn: sqlite3.Connection) -> None:
    """Idempotently restore additive columns/indexes on an existing v3 database."""
    try:
        conn.execute("BEGIN")
        _repair_v3(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def downgrade(conn: sqlite3.Connection, target: int = 1) -> int:
    """Drop only Stage-2/3-created tables/indexes. Added columns are left intact (additive-safe).

    For full column-level rollback, restore the pre-Stage-2 SQLite backup.
    """
    if target not in {1, 2}:
        raise ValueError(f"Unsupported downgrade target: {target}")
    try:
        conn.execute("BEGIN")
        if target <= 2:
            for statement in V3_INDEXES:
                name = statement.split("INDEX IF NOT EXISTS ")[1].split(" ON ")[0]
                conn.execute(f"DROP INDEX IF EXISTS {name}")
            for table in V3_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute("DELETE FROM schema_migrations WHERE version >= 3")
        if target == 1:
            for statement in V2_INDEXES:
                name = statement.split("INDEX IF NOT EXISTS ")[1].split(" ON ")[0]
                conn.execute(f"DROP INDEX IF EXISTS {name}")
            for table in V2_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute("DELETE FROM schema_migrations WHERE version >= 2")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return target


def _split_statements(script: str) -> list[str]:
    return [part.strip() for part in script.split(";") if part.strip()]
