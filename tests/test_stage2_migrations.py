"""Stage 2E migration compatibility, rollback and transaction tests."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.migrations import LATEST_VERSION, current_version, downgrade, migrate


class Stage2MigrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "migrate.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def _cols(self, conn: sqlite3.Connection, table: str) -> set[str]:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}

    def test_01_v1_to_v2_preserves_rows_and_backfills_identity(self):
        db = Database(self.path, migrate_to=1)
        self.assertEqual(current_version(db.conn), 1)
        db.execute("INSERT INTO email_accounts(id,name,provider,email_address,created_at,updated_at) VALUES('e1','S','fake','s@example.test','t','t')")
        db.execute("INSERT INTO campaigns(id,name,status,config_json,live_send,created_at,updated_at) VALUES('c1','Legacy','NEW','{}',0,'t','t')")
        db.execute("INSERT INTO companies(id,company_name,website,created_at) VALUES('co1','Pine Resort','https://pine.example','t')")
        db.close()

        # Fresh open migrates to v2 without dropping data.
        db = Database(self.path)
        self.assertEqual(current_version(db.conn), LATEST_VERSION)
        self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM campaigns")["n"], 1)
        self.assertEqual(db.fetchone("SELECT normalized_domain FROM companies WHERE id='co1'")["normalized_domain"], "pine.example")
        self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM company_identity WHERE company_id='co1'")["n"], 1)
        self.assertIn("error_code", self._cols(db.conn, "campaigns"))
        self.assertIn("mode", self._cols(db.conn, "send_attempts"))
        self.assertIn("token_budget", self._cols(db.conn, "agent_budgets"))
        self.assertIn("cost_budget", self._cols(db.conn, "agent_budgets"))
        db.close()

    def test_02_partial_v2_compatibility_columns_added(self):
        db = Database(self.path, migrate_to=1)
        conn = db.conn
        conn.executescript(
            """
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
            CREATE TABLE send_attempts (id INTEGER PRIMARY KEY AUTOINCREMENT, outbound_message_id TEXT, campaign_id TEXT,
              idempotency_key TEXT UNIQUE, attempt_no INTEGER, status TEXT, provider_message_id TEXT,
              error_code TEXT, error_message TEXT, started_at TEXT, finished_at TEXT);
            CREATE TABLE agent_budgets (task_id TEXT PRIMARY KEY, max_steps INTEGER, max_tool_calls INTEGER,
              max_model_calls INTEGER, used_steps INTEGER DEFAULT 0, used_tool_calls INTEGER DEFAULT 0,
              used_model_calls INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
              estimated_cost REAL DEFAULT 0, timeout_seconds INTEGER, started_at TEXT, deadline_at TEXT);
            INSERT INTO schema_migrations(version,name,applied_at) VALUES(2,'partial_v2','t');
            """
        )
        conn.commit()
        migrate(conn, LATEST_VERSION)
        self.assertIn("mode", self._cols(conn, "send_attempts"))
        self.assertIn("token_budget", self._cols(conn, "agent_budgets"))
        self.assertIn("cost_budget", self._cols(conn, "agent_budgets"))
        db.close()

    def test_03_downgrade_drops_only_stage2_tables_and_preserves_columns(self):
        db = Database(self.path)
        migrate(db.conn, 1)
        self.assertEqual(current_version(db.conn), 1)
        tables = {r["name"] for r in db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("send_attempts", tables)
        self.assertNotIn("agent_tasks", tables)
        self.assertIn("campaigns", tables)
        self.assertIn("error_code", self._cols(db.conn, "campaigns"))
        db.close()

    def test_04_failed_migration_rolls_back(self):
        db = Database(self.path, migrate_to=1)
        conn = db.conn
        conn.execute("CREATE TABLE send_attempts (id INTEGER PRIMARY KEY, duplicate_marker TEXT)")
        conn.commit()
        with self.assertRaises(sqlite3.OperationalError):
            migrate(conn, LATEST_VERSION)
        # No schema_migrations row for v2 was committed.
        self.assertEqual(current_version(conn), 1)
        db.close()


if __name__ == "__main__":
    unittest.main()
