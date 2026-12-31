"""Stage 2C / AUD-P1-09, AUD-P2-10: initialized-once tracking redirect server."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .db import Database
from .errors import ConfigurationError, ValidationError
from .migrations import LATEST_VERSION, current_version
from .tracking import TrackingService

_SHARED_LOCK = threading.Lock()
_SHARED_DBS: dict[str, tuple[Database, TrackingService, threading.Lock]] = {}


def assert_schema_ready(db: Database) -> None:
    """Stage 3.9 P3-03: never auto-migrate when starting a read/write service."""
    version = current_version(db.conn)
    if version < LATEST_VERSION:
        raise ConfigurationError(
            f"Database schema v{version} requires explicit migration to v{LATEST_VERSION}; "
            "starting tracking-server will NOT migrate implicitly. "
            "Run 'python -m app migrate --confirm' after operator authorization.")


def _shared(db_path: str) -> tuple[Database, TrackingService, threading.Lock]:
    with _SHARED_LOCK:
        entry = _SHARED_DBS.get(db_path)
        if entry is None:
            db = Database(db_path, ensure_schema=False)
            try:
                assert_schema_ready(db)
            except Exception:
                db.close()
                raise
            entry = (db, TrackingService(db), threading.Lock())
            _SHARED_DBS[db_path] = entry
        return entry


def close_tracking_pool() -> None:
    with _SHARED_LOCK:
        for db, _, _ in _SHARED_DBS.values():
            db.close()
        _SHARED_DBS.clear()


def make_tracking_handler(db_path: str, *, shared_db: Database | None = None):
    if shared_db is not None:
        db, service, lock = shared_db, TrackingService(shared_db), threading.Lock()
    else:
        db, service, lock = _shared(db_path)

    class TrackingHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            parts = path.split("/")
            if len(parts) != 3 or parts[1] != "c" or not parts[2]:
                self.send_error(404)
                return
            with lock:
                try:
                    destination = service.click(parts[2], self.headers.get("User-Agent", "unknown"))
                except (KeyError, ValidationError):
                    self.send_error(404)
                    return
            self.send_response(302)
            self.send_header("Location", destination)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def log_message(self, _format: str, *_args) -> None:
            return
    return TrackingHandler


def serve_tracking(db_path: str, host: str = "127.0.0.1", port: int = 8080) -> None:
    server = ThreadingHTTPServer((host, port), make_tracking_handler(db_path))
    print(f"Tracking redirect server listening on http://{host}:{port}/c/<token>")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        close_tracking_pool()
