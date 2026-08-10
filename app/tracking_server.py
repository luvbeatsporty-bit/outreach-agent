from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .db import Database
from .tracking import TrackingService


def make_tracking_handler(db_path: str):
    class TrackingHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            parts = path.split("/")
            # /t/<token> is the current public route. /c/<token> remains a
            # read-only compatibility route for already-created legacy links.
            if len(parts) != 3 or parts[1] not in {"t", "c"} or not parts[2]:
                self.send_error(404)
                return
            db = Database(db_path)
            try:
                destination = TrackingService(db).click(parts[2], self.headers.get("User-Agent", "unknown"))
            except KeyError:
                self.send_error(404)
                return
            finally:
                db.close()
            self.send_response(302)
            self.send_header("Location", destination)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def log_message(self, _format: str, *_args) -> None:
            return
    return TrackingHandler


def serve_tracking(db_path: str, host: str = "127.0.0.1", port: int = 8080) -> None:
    server = ThreadingHTTPServer((host, port), make_tracking_handler(db_path))
    print(f"Tracking redirect server listening on http://{host}:{port}/t/<token>")
    server.serve_forever()
