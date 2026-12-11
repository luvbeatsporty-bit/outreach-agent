"""Google OAuth 2.0 support for the installed Gmail connector.

The packaged Outreach Agent is an installed desktop application, even though its
UI is served by a localhost web process.  The OAuth flow therefore uses a
Google Desktop/Installed client, the system browser, PKCE, and a per-request
loopback listener.  A desktop client ID (and, when Google supplies one, its
non-confidential client secret) is application metadata, not a customer secret.

OAuth tokens and PKCE verifiers live only in the local credential store.  SQLite
retains only state hashes, opaque credential references, timestamps, and the
non-secret loopback redirect URI needed to complete a pending flow.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from .config import load_local_env

try:  # The generated/package-time module may be replaced by the build system.
    from .google_oauth_config import PACKAGED_GOOGLE_OAUTH_CLIENT_ID, PACKAGED_GOOGLE_OAUTH_CLIENT_SECRET
except ImportError:  # pragma: no cover - source tree fallback
    PACKAGED_GOOGLE_OAUTH_CLIENT_ID = ""
    PACKAGED_GOOGLE_OAUTH_CLIENT_SECRET = ""


class GoogleOAuthError(RuntimeError):
    pass


GOOGLE_OAUTH_CONFIGURATION_MESSAGE = (
    "Google OAuth is not configured for this build. "
    "Add the required Google Desktop OAuth Client configuration and rebuild the app."
)


@dataclass(frozen=True)
class GoogleOAuthSettings:
    """Runtime OAuth metadata.

    ``client_secret`` and ``redirect_uri`` are optional compatibility overrides
    for development or a legacy Web-client test.  They are not required by the
    installed-app flow and must never be treated as confidential customer
    configuration.
    """

    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    client_type: str = "desktop"

    @classmethod
    def from_env(cls) -> "GoogleOAuthSettings":
        load_local_env()
        configured_redirect = os.getenv("GOOGLE_OAUTH_REDIRECT_URI", "").strip()
        # Environment values are useful for local tests/overrides.  A packaged
        # build supplies the public desktop client ID in google_oauth_config.py,
        # so an end user does not need to create or configure OAuth credentials.
        client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip() or PACKAGED_GOOGLE_OAUTH_CLIENT_ID.strip()
        return cls(
            client_id=client_id,
            # Google may emit a client_secret in a Desktop credential bundle.
            # It is accepted only as non-confidential protocol metadata.
            client_secret=os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip() or PACKAGED_GOOGLE_OAUTH_CLIENT_SECRET.strip(),
            # An explicit URI is retained for hermetic tests/legacy development.
            # Packaged desktop flows always replace it with a random loopback URI.
            redirect_uri=configured_redirect,
            client_type="desktop",
        )

    @property
    def configured(self) -> bool:
        return bool(self.client_id)


JsonTransport = Callable[[str, str, dict[str, str] | None, dict[str, str] | None], dict[str, Any]]


class GoogleOAuthClient:
    authorization_endpoint = "https://accounts.google.com/o/oauth2/v2/auth"
    token_endpoint = "https://oauth2.googleapis.com/token"
    userinfo_endpoint = "https://openidconnect.googleapis.com/v1/userinfo"
    scopes = ("openid", "email", "https://mail.google.com/")

    def __init__(self, settings: GoogleOAuthSettings | None = None, *, transport: JsonTransport | None = None) -> None:
        self.settings = settings or GoogleOAuthSettings.from_env()
        self._transport = transport or self._request_json

    @property
    def configured(self) -> bool:
        return self.settings.configured

    @staticmethod
    def new_state() -> str:
        return secrets.token_urlsafe(32)

    @staticmethod
    def new_pkce_verifier() -> str:
        # 86 URL-safe characters, within Google's 43-128 character range.
        return secrets.token_urlsafe(64)

    @staticmethod
    def state_hash(state: str) -> str:
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    @staticmethod
    def code_challenge(verifier: str) -> str:
        return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")

    def _require_configured(self) -> None:
        if not self.configured:
            raise GoogleOAuthError(GOOGLE_OAUTH_CONFIGURATION_MESSAGE)

    @staticmethod
    def _require_redirect_uri(redirect_uri: str | None) -> str:
        value = str(redirect_uri or "").strip()
        if not value:
            raise GoogleOAuthError("Google OAuth did not provide a local callback address. Start Connect with Google again.")
        parsed = urlparse(value)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise GoogleOAuthError("Google OAuth callback must use a local loopback address.")
        return value

    def authorization_url(self, *, state: str, verifier: str, redirect_uri: str | None = None) -> str:
        self._require_configured()
        callback = self._require_redirect_uri(redirect_uri or self.settings.redirect_uri)
        params = {
            "client_id": self.settings.client_id,
            "redirect_uri": callback,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": self.code_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return self.authorization_endpoint + "?" + urlencode(params)

    def exchange_code(self, *, code: str, verifier: str, redirect_uri: str | None = None) -> dict[str, Any]:
        self._require_configured()
        callback = self._require_redirect_uri(redirect_uri or self.settings.redirect_uri)
        form = {
            "code": code,
            "client_id": self.settings.client_id,
            "redirect_uri": callback,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        }
        # Optional for installed clients.  If present in a downloaded Desktop
        # credential, it is not a confidential security boundary.
        if self.settings.client_secret:
            form["client_secret"] = self.settings.client_secret
        return self._normalize_token(self._transport(self.token_endpoint, "POST", form, None))

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        self._require_configured()
        form = {
            "client_id": self.settings.client_id,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
        if self.settings.client_secret:
            form["client_secret"] = self.settings.client_secret
        return self._normalize_token(self._transport(self.token_endpoint, "POST", form, None))

    def user_email(self, access_token: str) -> str:
        if not access_token:
            raise GoogleOAuthError("Google did not return an access token.")
        profile = self._transport(self.userinfo_endpoint, "GET", None, {"Authorization": f"Bearer {access_token}"})
        email = str(profile.get("email") or "").strip().lower()
        if not email or "@" not in email or profile.get("email_verified") is False:
            raise GoogleOAuthError("Google did not confirm a usable email address for this account.")
        return email

    @staticmethod
    def expiry(expires_in: Any) -> str:
        try:
            seconds = max(0, int(expires_in))
        except (TypeError, ValueError):
            seconds = 0
        return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()

    def _normalize_token(self, token: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(token, dict) or not token.get("access_token"):
            raise GoogleOAuthError("Google OAuth did not return a usable access token.")
        return {
            "access_token": str(token["access_token"]),
            "refresh_token": str(token.get("refresh_token") or ""),
            "expires_at": self.expiry(token.get("expires_in")),
            "token_type": str(token.get("token_type") or "Bearer"),
        }

    @staticmethod
    def _request_json(url: str, method: str, form: dict[str, str] | None, headers: dict[str, str] | None) -> dict[str, Any]:
        data = urlencode(form or {}).encode("utf-8") if form is not None else None
        request_headers = {"Accept": "application/json", **(headers or {})}
        if data is not None:
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = Request(url, data=data, headers=request_headers, method=method)
        try:
            with urlopen(request, timeout=20) as response:  # nosec B310: fixed Google OAuth endpoints
                payload = json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # urllib's HTTPError body is intentionally not rendered to UI
            raise GoogleOAuthError("Google OAuth could not complete. Check the connection and try again.") from exc
        if not isinstance(payload, dict):
            raise GoogleOAuthError("Google OAuth returned an invalid response.")
        if payload.get("error"):
            raise GoogleOAuthError("Google OAuth rejected the request. Check the installed-app OAuth client configuration.")
        return payload


class LoopbackOAuthListener:
    """One-shot 127.0.0.1 listener for an installed-app OAuth response."""

    # Google documents the Desktop loopback redirect as a literal loopback IP
    # plus random port. Keep the callback at its root rather than relying on
    # Web-client-style registered callback paths.
    path = "/"

    @staticmethod
    def terminal_callback_message(location: str | None) -> str:
        """Return safe browser-facing copy for a local-app redirect result."""
        notice = ""
        if location:
            notice = parse_qs(urlparse(location).query).get("notice", [""])[-1].lower()
        if "cancel" in notice:
            return "Google connection was cancelled. You can return to Outreach Agent."
        if "failed" in notice or "could not" in notice or "expired" in notice:
            return "Google connection could not be completed. Return to Outreach Agent and try again."
        return "Google account connected successfully. You can return to Outreach Agent."

    def __init__(self, callback: Callable[[dict[str, str]], Any], *, host: str = "127.0.0.1") -> None:
        self.host = host
        self._callback = callback
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                # OAuth query strings contain one-time code/state values.
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != owner.path:
                    self.send_error(404)
                    return
                query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
                try:
                    response = owner._callback(query)
                    status = int(getattr(response, "status", 303))
                    headers = dict(getattr(response, "headers", None) or {})
                    location = headers.get("Location")
                    if status in {301, 302, 303, 307, 308} and location and urlparse(location).scheme:
                        self.send_response(status)
                        self.send_header("Location", location)
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                    else:
                        # The local app intentionally returns a relative
                        # /settings redirect.  Following that redirect on the
                        # ephemeral OAuth listener would request the wrong
                        # path on the callback port.  Render a terminal page
                        # instead and let the user return to the already-open
                        # dashboard tab.
                        body = (
                            "Google connection could not be completed. Return to Outreach Agent and try again."
                            if status >= 400
                            else owner.terminal_callback_message(location)
                        )
                        encoded = body.encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(encoded)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(encoded)
                except Exception:
                    # Never return a traceback or OAuth material to the browser.
                    body = b"Google connection could not be completed. Return to Outreach Agent and try again."
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                finally:
                    threading.Thread(target=owner.close, daemon=True).start()

        self._server = ThreadingHTTPServer((host, 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="google-oauth-loopback", daemon=True)
        self._thread.start()

    @property
    def redirect_uri(self) -> str:
        return f"http://{self.host}:{self._server.server_port}"

    def close(self) -> None:
        server = getattr(self, "_server", None)
        if server is not None:
            server.shutdown()
            server.server_close()
            self._server = None
        thread = getattr(self, "_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)
            self._thread = None
