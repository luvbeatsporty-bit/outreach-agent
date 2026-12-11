from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.tracking_gateway import TrackingGatewayApplication, TrackingGatewayStore, token_hash


class TrackingGatewayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "gateway.sqlite3"
        self.key = "gateway-test-secret"
        self.app = TrackingGatewayApplication(self.path, self.key, persistence_ready=True)
        self.token = "x" * 28
        self.payload = {
            "token": self.token,
            "installation_id": "install-opaque",
            "campaign_reference": "campaign-opaque",
            "local_tracking_reference": "local-track-opaque",
            "destination_url": "https://seller.example.test/landing?utm_source=outreach_agent",
            # Extra user data must be ignored and never persisted.
            "contact_email": "lead@example.test",
            "company_name": "Private Company",
            "email_body": "private outreach body",
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _request(self, method: str, path: str, body: dict | None = None, *, authorized: bool = True):
        headers = {"Authorization": "Bearer " + self.key} if authorized else {}
        data = json.dumps(body).encode() if body is not None else None
        return self.app.handle(method, path, headers=headers, body=data)

    def test_health_authentication_idempotency_and_pii_boundary(self) -> None:
        health = self._request("GET", "/healthz")
        self.assertEqual(health.status, 200)
        self.assertEqual(health.body, {"ok": True, "service": "tracking-gateway", "persistence_ready": True})
        self.assertEqual(self._request("POST", "/api/tracking/register", self.payload, authorized=False).status, 401)
        self.assertEqual(self._request("POST", "/api/tracking/register", self.payload).body["status"], "registered")
        self.assertEqual(self._request("POST", "/api/tracking/register", self.payload).body["status"], "already_registered")
        store = TrackingGatewayStore(self.path)
        try:
            row = store.conn.execute("SELECT * FROM gateway_links").fetchone()
            stored = dict(row)
            self.assertEqual(stored["token_hash"], token_hash(self.token))
            self.assertNotEqual(stored["token_hash"], self.token)
            self.assertNotIn("contact_email", stored)
            self.assertNotIn("company_name", stored)
            self.assertNotIn("email_body", stored)
            self.assertNotIn("lead@example.test", json.dumps(stored))
        finally:
            store.close()

    def test_click_redirect_invalid_token_and_authenticated_event_sync(self) -> None:
        self._request("POST", "/api/tracking/register", self.payload)
        redirected = self._request("GET", "/t/" + self.token)
        self.assertEqual(redirected.status, 302)
        self.assertEqual(redirected.headers, {"Location": self.payload["destination_url"], "Cache-Control": "no-store"})
        self.assertEqual(self._request("GET", "/t/not-a-real-token").status, 404)
        self.assertEqual(self._request("GET", "/api/tracking/events?since=0", authorized=False).status, 401)
        response = self._request("GET", "/api/tracking/events?ignored=x&since=0")
        self.assertEqual(response.status, 200)
        self.assertEqual(len(response.body["events"]), 1)
        self.assertEqual(response.body["events"][0]["local_tracking_reference"], "local-track-opaque")
        self.assertNotIn("token", response.body["events"][0])
        self.assertNotIn("email", json.dumps(response.body))


if __name__ == "__main__":
    unittest.main()
