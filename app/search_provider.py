"""Provider-neutral, bounded public-web search adapters.

Search providers return discovery evidence only.  They never create Leads and
never open result URLs; ``app.research_fetch`` remains the only webpage fetcher.
"""
from __future__ import annotations

import json
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Callable, Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

SEARCH_PROVIDER_TAVILY = "tavily"

STATUS_OK = "OK"
STATUS_ERROR = "ERROR"

ERROR_NOT_CONFIGURED = "NOT_CONFIGURED"
ERROR_AUTH_FAILED = "AUTH_FAILED"
ERROR_TIMEOUT = "TIMEOUT"
ERROR_RATE_LIMITED = "RATE_LIMITED"
ERROR_INVALID_REQUEST = "INVALID_REQUEST"
ERROR_PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
ERROR_MALFORMED_RESPONSE = "MALFORMED_RESPONSE"

DEFAULT_TAVILY_ENDPOINT = "https://api.tavily.com/search"
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS = 10
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 1_000_000
MAX_QUERY_CHARS = 500


@dataclass(frozen=True)
class WebSearchRequest:
    """A bounded search request with optional targeting context.

    ``country`` and ``location`` deliberately remain provider-neutral.  A
    future orchestration layer can use them for deterministic query generation
    without coupling Campaign logic to one provider's request schema.
    """

    query: str
    country: str = ""
    location: str = ""
    max_results: int = DEFAULT_MAX_RESULTS


@dataclass(frozen=True)
class WebSearchResult:
    title: str
    url: str
    snippet: str
    rank: int
    provider: str
    query: str
    searched_at: str


@dataclass(frozen=True)
class WebSearchResponse:
    results: tuple[WebSearchResult, ...]
    provider: str
    status: str
    error_category: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK and self.error_category is None


@dataclass(frozen=True)
class SearchTransportResponse:
    """Minimal transport response suitable for hermetic adapters tests."""

    status_code: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


class WebSearchProvider(Protocol):
    """Provider-neutral discovery contract for a future orchestration layer."""

    def search(self, request: WebSearchRequest) -> WebSearchResponse: ...


class SearchTransport(Protocol):
    def post(
        self,
        url: str,
        *,
        body: bytes,
        headers: Mapping[str, str],
        timeout_seconds: float,
    ) -> SearchTransportResponse: ...


class UrllibSearchTransport:
    """Small standard-library HTTP transport; it has no retry or pagination."""

    def post(
        self,
        url: str,
        *,
        body: bytes,
        headers: Mapping[str, str],
        timeout_seconds: float,
    ) -> SearchTransportResponse:
        request = Request(url, data=body, headers=dict(headers), method="POST")
        try:
            with urlopen(request, timeout=timeout_seconds) as response:  # nosec B310 - endpoint is validated HTTPS
                payload = response.read(MAX_RESPONSE_BYTES + 1)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise ValueError("Search provider response exceeded the configured bound.")
                return SearchTransportResponse(
                    status_code=int(response.status),
                    body=payload,
                    headers={str(key): str(value) for key, value in response.headers.items()},
                )
        except HTTPError as exc:
            payload = exc.read(MAX_RESPONSE_BYTES + 1)
            if len(payload) > MAX_RESPONSE_BYTES:
                payload = b""
            return SearchTransportResponse(
                status_code=int(exc.code),
                body=payload,
                headers={str(key): str(value) for key, value in exc.headers.items()} if exc.headers else {},
            )


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _normalize_text(value: object) -> str:
    return " ".join(str(value or "").split())


def normalize_public_url(value: object) -> str | None:
    """Return a stable public HTTP(S) URL, without a fragment, or ``None``."""
    raw = str(value or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").rstrip(".").lower()
    if scheme not in {"http", "https"} or not hostname or parts.username or parts.password:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    netloc = hostname
    if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{hostname}:{port}"
    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _error(provider: str, category: str) -> WebSearchResponse:
    return WebSearchResponse((), provider, STATUS_ERROR, category)


def _error_for_status(status_code: int) -> str | None:
    if 200 <= status_code < 300:
        return None
    if status_code in {401, 403}:
        return ERROR_AUTH_FAILED
    if status_code == 429:
        return ERROR_RATE_LIMITED
    if 400 <= status_code < 500:
        return ERROR_INVALID_REQUEST
    return ERROR_PROVIDER_UNAVAILABLE


class TavilySearchProvider:
    """Tavily's basic Search API, isolated from Campaign provider contracts.

    The API key exists only in the outbound request body.  It is never placed
    in result objects, error objects, or any diagnostics generated here.
    """

    provider_name = SEARCH_PROVIDER_TAVILY

    def __init__(
        self,
        api_key: str | None,
        *,
        transport: SearchTransport | None = None,
        endpoint: str = DEFAULT_TAVILY_ENDPOINT,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self._api_key = str(api_key or "").strip()
        self._transport = transport or UrllibSearchTransport()
        self._endpoint = endpoint
        self._timeout_seconds = timeout_seconds
        self._clock = clock or _utc_now

    def search(self, request: WebSearchRequest) -> WebSearchResponse:
        query = _normalize_text(request.query)
        if not self._api_key:
            return _error(self.provider_name, ERROR_NOT_CONFIGURED)
        if not query or len(query) > MAX_QUERY_CHARS or self._timeout_seconds <= 0:
            return _error(self.provider_name, ERROR_INVALID_REQUEST)
        if not self._valid_endpoint():
            return _error(self.provider_name, ERROR_INVALID_REQUEST)
        try:
            requested_max = int(request.max_results)
        except (TypeError, ValueError):
            return _error(self.provider_name, ERROR_INVALID_REQUEST)
        max_results = max(1, min(requested_max, MAX_RESULTS))
        payload = json.dumps(
            {
                "api_key": self._api_key,
                "query": query,
                "search_depth": "basic",
                "max_results": max_results,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            response = self._transport.post(
                self._endpoint,
                body=payload,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                timeout_seconds=self._timeout_seconds,
            )
        except (TimeoutError, socket.timeout):
            return _error(self.provider_name, ERROR_TIMEOUT)
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)) or "timed out" in str(exc.reason).lower():
                return _error(self.provider_name, ERROR_TIMEOUT)
            return _error(self.provider_name, ERROR_PROVIDER_UNAVAILABLE)
        except (OSError, ValueError):
            return _error(self.provider_name, ERROR_PROVIDER_UNAVAILABLE)

        category = _error_for_status(int(response.status_code))
        if category:
            return _error(self.provider_name, category)
        return self._parse_response(response.body, query, max_results)

    def _valid_endpoint(self) -> bool:
        try:
            parts = urlsplit(self._endpoint)
        except ValueError:
            return False
        return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password

    def _parse_response(self, body: bytes, query: str, max_results: int) -> WebSearchResponse:
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _error(self.provider_name, ERROR_MALFORMED_RESPONSE)
        raw_results = decoded.get("results") if isinstance(decoded, dict) else None
        if not isinstance(raw_results, list):
            return _error(self.provider_name, ERROR_MALFORMED_RESPONSE)

        searched_at = str(self._clock())
        results: list[WebSearchResult] = []
        seen_urls: set[str] = set()
        invalid_result_seen = False
        for item in raw_results:
            if not isinstance(item, dict):
                invalid_result_seen = True
                continue
            normalized_url = normalize_public_url(item.get("url"))
            if not normalized_url:
                invalid_result_seen = True
                continue
            if normalized_url in seen_urls:
                continue
            seen_urls.add(normalized_url)
            title = _normalize_text(item.get("title"))
            snippet = _normalize_text(item.get("content", item.get("snippet", "")))
            results.append(WebSearchResult(
                title=title,
                url=normalized_url,
                snippet=snippet,
                rank=len(results) + 1,
                provider=self.provider_name,
                query=query,
                searched_at=searched_at,
            ))
            if len(results) >= max_results:
                break
        if invalid_result_seen and not results:
            return _error(self.provider_name, ERROR_MALFORMED_RESPONSE)
        return WebSearchResponse(tuple(results), self.provider_name, STATUS_OK)
