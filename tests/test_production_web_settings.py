from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.web import LocalWebApp


class ProductionWebSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "web.sqlite3")
        self.store = MemoryCredentialStore()
        self.app = LocalWebApp(self.db, credential_store=self.store)

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def test_tracking_gateway_key_uses_secure_reference_not_sqlite_plaintext(self) -> None:
        response = self.app.handle("POST", "/settings/tracking-gateway", {
            "tracking_gateway_url": "https://tracking.example.test",
            "tracking_gateway_api_key": "do-not-store-this-plaintext",
        })
        self.assertEqual(response.status, 303)
        raw = "\n".join(str(row["value_json"]) for row in self.db.fetchall("SELECT value_json FROM app_settings"))
        self.assertNotIn("do-not-store-this-plaintext", raw)
        ref = json.loads(self.db.fetchone("SELECT value_json FROM app_settings WHERE key='tracking_gateway_credential_reference'")["value_json"])["reference"]
        self.assertTrue(ref.startswith("memory:"))
        self.assertEqual(self.store.get(ref), "do-not-store-this-plaintext")
        self.assertEqual(self.app.engine.production.gateway.base_url, "https://tracking.example.test")
        settings = self.app.handle("GET", "/settings").body
        self.assertNotIn("Tracking Service", settings)
        self.assertNotIn("tracking_gateway_url", settings)
        self.assertNotIn("do-not-store-this-plaintext", settings)

    def test_private_tracking_url_and_unconfirmed_enable_are_rejected(self) -> None:
        response = self.app.handle("POST", "/settings/tracking-gateway", {
            "tracking_gateway_url": "https://127.0.0.1:9443",
            "tracking_gateway_api_key": "a-key",
        })
        self.assertEqual(response.status, 400)
        self.assertIn("public HTTPS URL", response.body)
        response = self.app.handle("POST", "/settings/production-pilot", {"enabled": "true", "confirmation": "no"})
        self.assertEqual(response.status, 400)
        self.assertFalse(self.app.engine.production_pilot_enabled())
        response = self.app.handle("POST", "/settings/production-pilot", {"enabled": "true", "confirmation": "ENABLE PRODUCTION PILOT"})
        self.assertEqual(response.status, 303)
        self.assertTrue(self.app.engine.production_pilot_enabled())


if __name__ == "__main__":
    unittest.main()
