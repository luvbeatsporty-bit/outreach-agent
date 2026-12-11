"""Small, deployable public tracking gateway.

The gateway intentionally stores only token hashes and opaque local references.
It never stores mailbox credentials, lead email addresses, company details, or
email bodies.  The public redirect is deliberately separate from the local
Outreach Agent Web App.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen


def now() -> str:
    return datetime.now(UTC).isoformat()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TrackingGatewayError(RuntimeError):
    pass


class TrackingGatewayStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or os.getenv("TRACKING_GATEWAY_DATABASE_PATH", "data/tracking-gateway.db"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS gateway_links (
          token_hash TEXT PRIMARY KEY, installation_id TEXT NOT NULL,
          campaign_reference TEXT NOT NULL, local_tracking_reference TEXT NOT NULL,
          destination_url TEXT NOT NULL, created_at TEXT NOT NULL,
          first_clicked_at TEXT, last_clicked_at TEXT, click_count INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'ACTIVE'
        );
        CREATE TABLE IF NOT EXISTS gateway_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash TEXT NOT NULL,
          local_tracking_reference TEXT NOT NULL, clicked_at TEXT NOT NULL,
          event_type TEXT NOT NULL DEFAULT 'CLICK'
        );
        CREATE INDEX IF NOT EXISTS idx_gateway_events_id ON gateway_events(id);
        """)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def register(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Create an idempotent opaque link mapping.

        Only the explicit allow-list below is read.  Extra request keys are
        discarded so accidental customer fields cannot enter this database.
        """
        token = str(data.get("token") or "")
        destination = str(data.get("destination_url") or "")
        installation = str(data.get("installation_id") or "")
        campaign_ref = str(data.get("campaign_reference") or "")
        local_ref = str(data.get("local_tracking_reference") or "")
        parsed_destination = urlsplit(destination)
        if (not token or len(token) < 20 or parsed_destination.scheme != "https" or not parsed_destination.hostname
                or not installation or not campaign_ref or not local_ref):
            raise TrackingGatewayError("INVALID_TRACKING_REGISTRATION")
        digest = token_hash(token)
        row = self.conn.execute("SELECT * FROM gateway_links WHERE token_hash=?", (digest,)).fetchone()
        if row:
            # Idempotent only when the opaque mapping has not changed.
            if (row["installation_id"] != installation or row["campaign_reference"] != campaign_ref
                    or row["local_tracking_reference"] != local_ref or row["destination_url"] != destination):
                raise TrackingGatewayError("TRACKING_TOKEN_CONFLICT")
            return {"ok": True, "status": "already_registered"}
        self.conn.execute(
            "INSERT INTO gateway_links(token_hash,installation_id,campaign_reference,local_tracking_reference,destination_url,created_at) VALUES(?,?,?,?,?,?)",
            (digest, installation, campaign_ref, local_ref, destination, now()),
        )
        self.conn.commit()
        return {"ok": True, "status": "registered"}

    def click(self, token: str) -> str:
        digest = token_hash(token)
        row = self.conn.execute("SELECT * FROM gateway_links WHERE token_hash=? AND status='ACTIVE'", (digest,)).fetchone()
        if not row:
            raise KeyError(token)
        when = now()
        self.conn.execute(
            "UPDATE gateway_links SET click_count=click_count+1, first_clicked_at=COALESCE(first_clicked_at,?), last_clicked_at=? WHERE token_hash=?",
            (when, when, digest),
        )
        self.conn.execute(
            "INSERT INTO gateway_events(token_hash,local_tracking_reference,clicked_at) VALUES(?,?,?)",
            (digest, row["local_tracking_reference"], when),
        )
        self.conn.commit()
        return str(row["destination_url"])

    def events(self, cursor: str | None) -> dict[str, Any]:
        after = int(cursor or 0) if str(cursor or "").isdigit() else 0
        rows = self.conn.execute(
            "SELECT id,local_tracking_reference,clicked_at,event_type FROM gateway_events WHERE id>? ORDER BY id LIMIT 500",
            (after,),
        ).fetchall()
        return {"events": [dict(row) for row in rows], "next_cursor": str(rows[-1]["id"] if rows else after)}


class TrackingGatewayClient:
    """Local-app client. API key is process/keychain supplied, never SQLite."""
    def __init__(self, base_url: str = "", api_key: str = "", *, timeout: float = 5.0):
        self.base_url, self.api_key, self.timeout = base_url.rstrip("/"), api_key, timeout

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.configured:
            raise TrackingGatewayError("TRACKING_GATEWAY_NOT_CONFIGURED")
        headers = {"Authorization": "Bearer " + self.api_key}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            with urlopen(Request(self.base_url + path, data=data, headers=headers, method=method), timeout=self.timeout) as response:  # nosec B310 - operator-configured public gateway
                result = json.loads(response.read().decode("utf-8"))
                if response.status != 200 or not result.get("ok"):
                    raise TrackingGatewayError(str(result.get("error") or "TRACKING_GATEWAY_ERROR"))
                return result
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise TrackingGatewayError("TRACKING_GATEWAY_UNAVAILABLE") from exc

    def health_details(self) -> dict[str, Any]:
        if not self.configured:
            return {"ok": False}
        try:
            with urlopen(self.base_url + "/healthz", timeout=self.timeout) as response:  # nosec B310 - operator-configured public gateway
                payload = json.loads(response.read().decode("utf-8"))
                return payload if response.status == 200 and isinstance(payload, dict) else {"ok": False}
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
            return {"ok": False}

    def health(self) -> bool:
        return bool(self.health_details().get("ok"))

    def persistence_ready(self) -> bool:
        return bool(self.health_details().get("persistence_ready"))

    def register(self, *, token: str, installation_id: str, campaign_reference: str, local_tracking_reference: str, destination_url: str) -> dict[str, Any]:
        return self._request("POST", "/api/tracking/register", {
            "token": token,
            "installation_id": installation_id,
            "campaign_reference": campaign_reference,
            "local_tracking_reference": local_tracking_reference,
            "destination_url": destination_url,
        })

    def events(self, cursor: str | None) -> dict[str, Any]:
        return self._request("GET", "/api/tracking/events?" + urlencode({"since": str(cursor or "")}))


@dataclass(frozen=True)
class GatewayResponse:
    status: int
    body: dict[str, Any] | None = None
    headers: dict[str, str] | None = None


class TrackingGatewayApplication:
    """Pure request dispatcher for the minimal tracking-only public service.

    Keeping routing independent from a live socket makes its auth/redirect
    behavior unit-testable without exposing any local server during tests.
    """
    def __init__(self, store_path: str | Path, api_key: str, *, persistence_ready: bool | None = None):
        self.store_path = str(store_path)
        self.api_key = api_key
        self._persistence_ready = persistence_ready

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        authorization = headers.get("Authorization", "")
        return bool(self.api_key) and secrets.compare_digest(authorization, "Bearer " + self.api_key)

    def _persistence_is_ready(self) -> bool:
        if self._persistence_ready is not None:
            return self._persistence_ready
        return os.getenv("TRACKING_GATEWAY_PERSISTENCE_READY", "false").lower() in {"1", "true", "yes", "on"}

    def handle(self, method: str, target: str, *, headers: Mapping[str, str] | None = None, body: bytes | str | None = None) -> GatewayResponse:
        headers = headers or {}
        parsed = urlsplit(target)
        path = parsed.path
        if method == "GET" and path == "/healthz":
            return GatewayResponse(200, {"ok": True, "service": "tracking-gateway", "persistence_ready": self._persistence_is_ready()})
        if method == "GET" and path.startswith("/t/") and len(path.split("/")) == 3:
            store = TrackingGatewayStore(self.store_path)
            try:
                destination = store.click(path.split("/")[2])
            except KeyError:
                return GatewayResponse(404, {"ok": False, "error": "NOT_FOUND"})
            finally:
                store.close()
            return GatewayResponse(302, None, {"Location": destination, "Cache-Control": "no-store"})
        if method == "GET" and path == "/api/tracking/events":
            if not self._authorized(headers):
                return GatewayResponse(401, {"ok": False, "error": "UNAUTHORIZED"})
            cursor = parse_qs(parsed.query).get("since", [""])[-1]
            store = TrackingGatewayStore(self.store_path)
            try:
                return GatewayResponse(200, {"ok": True, **store.events(cursor)})
            finally:
                store.close()
        if method == "POST" and path == "/api/tracking/register":
            if not self._authorized(headers):
                return GatewayResponse(401, {"ok": False, "error": "UNAUTHORIZED"})
            try:
                raw = body.encode("utf-8") if isinstance(body, str) else (body or b"")
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise TrackingGatewayError("INVALID_JSON")
            except (UnicodeDecodeError, json.JSONDecodeError, TrackingGatewayError):
                return GatewayResponse(400, {"ok": False, "error": "INVALID_JSON"})
            store = TrackingGatewayStore(self.store_path)
            try:
                return GatewayResponse(200, store.register(payload))
            except TrackingGatewayError as exc:
                return GatewayResponse(400, {"ok": False, "error": str(exc)})
            finally:
                store.close()
        return GatewayResponse(404, {"ok": False, "error": "NOT_FOUND"})


def _write_gateway_response(handler: BaseHTTPRequestHandler, response: GatewayResponse) -> None:
    handler.send_response(response.status)
    for name, value in (response.headers or {}).items():
        handler.send_header(name, value)
    if response.body is not None:
        data = json.dumps(response.body).encode("utf-8")
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
    else:
        handler.end_headers()


def make_tracking_gateway_handler(store_path: str, api_key: str):
    app = TrackingGatewayApplication(store_path, api_key)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            _write_gateway_response(self, app.handle("GET", self.path, headers=self.headers))

        def do_POST(self) -> None:  # noqa: N802
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = 0
            _write_gateway_response(self, app.handle("POST", self.path, headers=self.headers, body=self.rfile.read(size)))

    return Handler


def serve_tracking_gateway(host: str = "0.0.0.0", port: int = 8080, *, database_path: str | None = None, api_key: str | None = None) -> None:
    key = api_key if api_key is not None else os.getenv("TRACKING_GATEWAY_API_KEY", "")
    if not key:
        raise ValueError("TRACKING_GATEWAY_API_KEY is required for the public tracking gateway.")
    db_path = database_path or os.getenv("TRACKING_GATEWAY_DATABASE_PATH", "data/tracking-gateway.db")
    server = ThreadingHTTPServer((host, port), make_tracking_gateway_handler(db_path, key))
    print(f"Tracking Gateway listening on http://{host}:{port}/t/<token>")
    server.serve_forever()
