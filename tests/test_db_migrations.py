from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.db import Database


class DatabaseMigrationTest(unittest.TestCase):
    def test_legacy_email_assets_migrates_before_import_session_index_creation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE email_assets (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    storage_path TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT,
                    deleted_reason TEXT,
                    deleted_source TEXT,
                    restorable INTEGER NOT NULL DEFAULT 1,
                    purge_at TEXT,
                    purged_at TEXT
                );
                CREATE TABLE campaigns (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    live_send INTEGER NOT NULL DEFAULT 0,
                    approved_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE templates (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    body TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    customer_type TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    archived_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO email_assets (
                    id, display_name, original_filename, mime_type, size_bytes, sha256,
                    storage_path, active, created_at, updated_at
                ) VALUES (
                    'legacy-asset', 'Legacy logo', 'logo.png', 'image/png', 12, 'legacy-sha',
                    'data/email_assets/legacy/logo.png', 1, '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00'
                );
                INSERT INTO campaigns (
                    id, name, status, config_json, live_send, created_at, updated_at
                ) VALUES (
                    'legacy-campaign', 'Legacy Campaign', 'DRAFT', '{}', 0,
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
                );
                INSERT INTO templates (
                    id, name, mode, body, created_at, updated_at
                ) VALUES (
                    'legacy-template', 'Legacy Template', 'user_template', 'Hello',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
                );
                """
            )
            connection.commit()
            connection.close()

            database = Database(path)
            try:
                columns = {
                    row["name"] for row in database.fetchall("PRAGMA table_info(email_assets)")
                }
                self.assertIn("import_session_id", columns)
                self.assertIsNotNone(
                    database.fetchone(
                        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                        ("idx_email_assets_import_session",),
                    )
                )
                asset = database.fetchone(
                    "SELECT id, display_name, original_filename, mime_type, size_bytes, sha256, storage_path, active "
                    "FROM email_assets WHERE id=?",
                    ("legacy-asset",),
                )
                self.assertEqual(
                    tuple(asset),
                    (
                        "legacy-asset",
                        "Legacy logo",
                        "logo.png",
                        "image/png",
                        12,
                        "legacy-sha",
                        "data/email_assets/legacy/logo.png",
                        1,
                    ),
                )
                self.assertEqual(
                    tuple(database.fetchone("SELECT id, name, status FROM campaigns WHERE id=?", ("legacy-campaign",))),
                    ("legacy-campaign", "Legacy Campaign", "DRAFT"),
                )
                self.assertEqual(
                    tuple(database.fetchone("SELECT id, name, body FROM templates WHERE id=?", ("legacy-template",))),
                    ("legacy-template", "Legacy Template", "Hello"),
                )
            finally:
                database.close()

    def test_fresh_database_creates_email_assets_column_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "fresh.sqlite3")
            try:
                columns = {
                    row["name"] for row in database.fetchall("PRAGMA table_info(email_assets)")
                }
                self.assertIn("import_session_id", columns)
                self.assertIsNotNone(
                    database.fetchone(
                        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                        ("idx_email_assets_import_session",),
                    )
                )
                self.assertEqual(
                    database.fetchone("SELECT COUNT(*) AS n FROM email_assets")["n"],
                    0,
                )
            finally:
                database.close()


if __name__ == "__main__":
    unittest.main()
