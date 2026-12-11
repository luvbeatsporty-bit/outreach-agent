"""Fail-closed research page fetching and deterministic page extraction.

This module is intentionally provider-neutral.  It accepts one URL at a time,
fetches only bounded HTTP(S) responses, and never creates leads or starts a
research job.  Search-provider orchestration belongs to a later phase.
"""
from __future__ import annotations

import html
import http.client
import ipaddress
import re
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Mapping, Protocol
from urllib.parse import unquote, urljoin, urlsplit


ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_CONTENT_TYPES = frozenset({"text/html", "text/plain", "application/xhtml+xml"})
DEFAULT_MAX_RESPONSE_BYTES = 1_000_000
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_CONNECT_TIMEOUT_SECONDS = 3.0
DEFAULT_READ_TIMEOUT_SECONDS = 5.0

ERROR_INVALID_URL = "INVALID_URL"
ERROR_UNSUPPORTED_SCHEME = "UNSUPPORTED_SCHEME"
ERROR_SSRF_BLOCKED = "SSRF_BLOCKED"
ERROR_DNS_RESOLUTION_FAILED = "DNS_RESOLUTION_FAILED"
ERROR_DNS_UNSAFE = "DNS_UNSAFE_ADDRESS"
ERROR_REDIRECT_LIMIT = "REDIRECT_LIMIT"
ERROR_REDIRECT_INVALID = "REDIRECT_INVALID"
ERROR_NETWORK = "NETWORK_ERROR"
ERROR_HTTP_STATUS = "HTTP_STATUS"
ERROR_RESPONSE_TOO_LARGE = "RESPONSE_TOO_LARGE"
ERROR_UNSUPPORTED_CONTENT = "UNSUPPORTED_CONTENT_TYPE"
ERROR_TIMEOUT = "TIMEOUT"
ERROR_PARSE = "PARSE_ERROR"

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~@-])"
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    r"(?![A-Za-z0-9!#$%&'*+/=?^_`{|}~@-]|\.\.)"
)
_EMAIL_EDGE_CHARS = " \t\r\n<>()[]{}\"'`,;:!?。！？"
_BLOCKED_HOSTNAMES = frozenset({
    "localhost", "localhost.", "metadata", "metadata.google.internal",
    "host.docker.internal",
})


@dataclass(frozen=True)
class ResearchFetchPolicy:
    """Centralized hard limits for one research fetch chain.

    The default transport applies explicit, distinct connect and read timers
    to every socket operation, so neither stage can become unbounded.
    Future transports must preserve those bounds without changing this
    provider-neutral policy.
    """

    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    max_redirects: int = DEFAULT_MAX_REDIRECTS
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    read_timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if self.max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        if self.max_redirects < 0:
            raise ValueError("max_redirects must not be negative")
        if self.connect_timeout_seconds <= 0 or self.read_timeout_seconds <= 0:
            raise ValueError("research timeouts must be positive")

@dataclass(frozen=True)
class ResearchTransportResponse:
    status_code: int
    headers: Mapping[str, str]
    body: Iterable[bytes]
    close: Callable[[], None] | None = None


class ResearchTransport(Protocol):
    def request(
        self,
        url: str,
        *,
        connect_timeout_seconds: float,
        read_timeout_seconds: float,
        headers: Mapping[str, str],
        connect_ip: str,
    ) -> ResearchTransportResponse: ...


class HostResolver(Protocol):
    def __call__(self, hostname: str, port: int) -> Iterable[str]: ...


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TLS connection that dials an already-validated IP but verifies the host."""

    def __init__(self, connect_ip: str, port: int, server_hostname: str, *, timeout: float) -> None:
        super().__init__(connect_ip, port=port, timeout=timeout)
        self._server_hostname = server_hostname

    def connect(self) -> None:
        self.sock = socket.create_connection((self.host, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._server_hostname)


class PinnedIPResearchTransport:
    """Default pinned-IP GET transport with redirects deliberately disabled.

    The fetcher resolves and validates every hostname before this transport is
    called. The transport dials that vetted address directly, avoiding a second
    unvalidated DNS resolution between validation and connection.
    """

    def request(
        self,
        url: str,
        *,
        connect_timeout_seconds: float,
        read_timeout_seconds: float,
        headers: Mapping[str, str],
        connect_ip: str,
    ) -> ResearchTransportResponse:
        parts = urlsplit(url)
        hostname = parts.hostname or ""
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if parts.scheme.lower() == "https":
            connection: http.client.HTTPConnection = _PinnedHTTPSConnection(
                connect_ip, port, hostname, timeout=connect_timeout_seconds
            )
        else:
            connection = http.client.HTTPConnection(connect_ip, port=port, timeout=connect_timeout_seconds)
        request_headers = dict(headers)
        request_headers["Host"] = hostname if parts.port is None else f"{hostname}:{port}"
        try:
            connection.connect()
            if connection.sock is not None:
                connection.sock.settimeout(read_timeout_seconds)
            connection.request("GET", target, headers=request_headers)
            response = connection.getresponse()
        except Exception:
            connection.close()
            raise

        def close() -> None:
            response.close()
            connection.close()

        return ResearchTransportResponse(
            status_code=int(response.status),
            headers={str(k): str(v) for k, v in response.getheaders()},
            body=_body_chunks(response, connection),
            close=close,
        )


def _body_chunks(response: Any, connection: http.client.HTTPConnection, chunk_size: int = 64 * 1024) -> Iterable[bytes]:
    try:
        while True:
            chunk = response.read(chunk_size)
            if not chunk:
                break
            yield bytes(chunk)
    finally:
        response.close()
        connection.close()


def _close_response(response: ResearchTransportResponse) -> None:
    if response.close is not None:
        response.close()


def _default_resolver(hostname: str, port: int) -> Iterable[str]:
    return sorted({
        str(item[4][0])
        for item in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        if item[4]
    })


def _is_unsafe_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
        or (isinstance(address, ipaddress.IPv4Address) and address in ipaddress.ip_network("100.64.0.0/10"))
    )


def _hostname_is_blocked(hostname: str) -> bool:
    normalized = hostname.rstrip(".").lower()
    return (
        normalized in _BLOCKED_HOSTNAMES
        or normalized.endswith(".localhost")
        or normalized.endswith(".local")
        or normalized.endswith(".internal")
    )


def _header(headers: Mapping[str, str], name: str) -> str:
    wanted = name.lower()
    return next((str(value) for key, value in headers.items() if str(key).lower() == wanted), "")


def _content_type(headers: Mapping[str, str]) -> tuple[str, str | None]:
    value = _header(headers, "Content-Type")
    parts = [part.strip() for part in value.split(";")]
    mime = parts[0].lower() if parts and parts[0] else ""
    charset = None
    for part in parts[1:]:
        key, separator, raw = part.partition("=")
        if separator and key.strip().lower() == "charset":
            charset = raw.strip().strip('"\'') or None
    return mime, charset


def _decode_body(body: bytes, charset: str | None) -> str:
    encoding = charset or "utf-8"
    try:
        return body.decode(encoding, errors="replace")
    except (LookupError, UnicodeError):
        return body.decode("utf-8", errors="replace")


def _clean_email(value: str) -> str | None:
    candidate = unquote(html.unescape(str(value or ""))).strip().strip(_EMAIL_EDGE_CHARS)
    if not candidate or "@" not in candidate:
        return None
    match = _EMAIL_RE.fullmatch(candidate)
    if not match:
        return None
    local, domain = candidate.rsplit("@", 1)
    if not local or not domain or local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    return f"{local}@{domain.lower()}"


@dataclass(frozen=True)
class EmailEvidence:
    email: str
    source_url: str
    evidence_type: str
    retrieved_at: str
    snippet: str = ""


@dataclass(frozen=True)
class ResearchLink:
    url: str
    text: str = ""
    relation: str = "link"


@dataclass(frozen=True)
class ResearchPage:
    source_url: str
    title: str
    visible_text: str
    emails: tuple[EmailEvidence, ...] = ()
    links: tuple[ResearchLink, ...] = ()
    retrieved_at: str = ""


class _ResearchHTMLParser(HTMLParser):
    _EXCLUDED = {"script", "style", "noscript", "template", "svg"}

    def __init__(self, *, source_url: str, retrieved_at: str) -> None:
        super().__init__(convert_charrefs=True)
        self.source_url = source_url
        self.retrieved_at = retrieved_at
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[ResearchLink] = []
        self.mailto_emails: list[str] = []
        self._excluded_depth = 0
        self._title_depth = 0
        self._current_link: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self._EXCLUDED:
            self._excluded_depth += 1
        if tag == "title":
            self._title_depth += 1
        if tag == "a" and self._excluded_depth == 0:
            attributes = {str(key).lower(): str(value or "") for key, value in attrs}
            href = attributes.get("href", "").strip()
            if href.lower().startswith("mailto:"):
                email = _clean_email(href[7:].split("?", 1)[0])
                if email and email not in self.mailto_emails:
                    self.mailto_emails.append(email)
            elif href and not href.lower().startswith(("javascript:", "data:")):
                target = urljoin(self.source_url, href)
                if urlsplit(target).scheme.lower() in ALLOWED_SCHEMES:
                    self._current_link = {"url": target, "text": ""}

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "a" and self._current_link is not None:
            text = " ".join(self._current_link["text"].split())
            self.links.append(ResearchLink(self._current_link["url"], text))
            self._current_link = None
        if tag == "title" and self._title_depth:
            self._title_depth -= 1
        if tag in self._EXCLUDED and self._excluded_depth:
            self._excluded_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._excluded_depth:
            return
        if self._title_depth:
            self.title_parts.append(data)
        else:
            self.text_parts.append(data)
        if self._current_link is not None:
            self._current_link["text"] += f" {data}"


def _snippet(text: str, start: int, end: int, radius: int = 80) -> str:
    return " ".join(text[max(0, start - radius):min(len(text), end + radius)].split())


def _email_evidence(text: str, *, source_url: str, retrieved_at: str, evidence_type: str) -> list[EmailEvidence]:
    evidence: list[EmailEvidence] = []
    seen: set[str] = set()
    for match in _EMAIL_RE.finditer(text):
        email = _clean_email(match.group(0))
        if email and email not in seen:
            seen.add(email)
            evidence.append(EmailEvidence(email, source_url, evidence_type, retrieved_at, _snippet(text, match.start(), match.end())))
    return evidence


def parse_research_page(body_text: str, *, content_type: str, source_url: str, retrieved_at: str | None = None) -> ResearchPage:
    """Parse one already-fetched text/html or text/plain page without network I/O."""
    timestamp = retrieved_at or datetime.now(UTC).isoformat()
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in {"text/html", "application/xhtml+xml"}:
        parser = _ResearchHTMLParser(source_url=source_url, retrieved_at=timestamp)
        parser.feed(body_text)
        parser.close()
        title = " ".join(" ".join(parser.title_parts).split())
        visible_text = " ".join(" ".join(parser.text_parts).split())
        mailto_emails = [
            EmailEvidence(email, source_url, "mailto", timestamp)
            for email in parser.mailto_emails
        ]
        visible_emails = _email_evidence(visible_text, source_url=source_url, retrieved_at=timestamp, evidence_type="visible_text")
        emails: list[EmailEvidence] = []
        for item in [*mailto_emails, *visible_emails]:
            if not any(existing.email == item.email for existing in emails):
                emails.append(item)
        return ResearchPage(source_url, title, visible_text, tuple(emails), tuple(parser.links), timestamp)
    if mime == "text/plain":
        visible_text = " ".join(body_text.split())
        return ResearchPage(source_url, "", visible_text, tuple(_email_evidence(visible_text, source_url=source_url, retrieved_at=timestamp, evidence_type="visible_text")), (), timestamp)
    raise ValueError(f"Unsupported research content type: {mime or 'unknown'}")


@dataclass(frozen=True)
class ResearchFetchResult:
    requested_url: str
    final_url: str
    status_code: int | None
    content_type: str
    body_bytes: bytes = b""
    body_text: str = ""
    retrieved_at: str = ""
    redirect_count: int = 0
    error_category: str | None = None
    parsed_page: ResearchPage | None = None

    @property
    def ok(self) -> bool:
        return self.error_category is None and self.status_code is not None and 200 <= self.status_code < 300


class ResearchWebFetcher:
    """Fetch exactly one URL using fail-closed SSRF and size/content bounds."""

    def __init__(self, *, policy: ResearchFetchPolicy | None = None, transport: ResearchTransport | None = None, resolver: HostResolver | None = None) -> None:
        self.policy = policy or ResearchFetchPolicy()
        self.transport = transport or PinnedIPResearchTransport()
        self.resolver = resolver or _default_resolver

    def _validate_and_resolve(self, url: str) -> tuple[str | None, list[str], str | None]:
        try:
            parts = urlsplit(url)
            scheme = parts.scheme.lower()
            hostname = parts.hostname
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError:
            return None, [], ERROR_INVALID_URL
        if scheme not in ALLOWED_SCHEMES:
            return None, [], ERROR_UNSUPPORTED_SCHEME
        if not parts.netloc or not hostname or parts.username or parts.password:
            return None, [], ERROR_INVALID_URL
        if any(ord(char) < 32 or ord(char) == 127 for char in url) or any(char.isspace() for char in parts.netloc):
            return None, [], ERROR_INVALID_URL
        if _hostname_is_blocked(hostname):
            return None, [], ERROR_SSRF_BLOCKED
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None
        if literal is not None:
            if _is_unsafe_ip(hostname):
                return None, [], ERROR_SSRF_BLOCKED
            return url, [hostname], None
        try:
            addresses = [str(address) for address in self.resolver(hostname, port)]
        except (OSError, socket.gaierror, ValueError):
            return None, [], ERROR_DNS_RESOLUTION_FAILED
        if not addresses:
            return None, [], ERROR_DNS_RESOLUTION_FAILED
        if any(_is_unsafe_ip(address) for address in addresses):
            return None, [], ERROR_DNS_UNSAFE
        return url, addresses, None

    def fetch(self, url: str) -> ResearchFetchResult:
        requested = str(url or "").strip()
        retrieved_at = datetime.now(UTC).isoformat()
        current = requested
        redirect_count = 0
        while True:
            safe_url, addresses, validation_error = self._validate_and_resolve(current)
            if validation_error:
                return ResearchFetchResult(
                    requested, current, None, "", retrieved_at=retrieved_at,
                    redirect_count=redirect_count, error_category=validation_error,
                )
            try:
                response = self.transport.request(
                    safe_url or current,
                    connect_timeout_seconds=self.policy.connect_timeout_seconds,
                    read_timeout_seconds=self.policy.read_timeout_seconds,
                    headers={
                        "Accept": "text/html, text/plain, application/xhtml+xml;q=0.9",
                        "User-Agent": "OutreachAgentResearch/1.0",
                    },
                    connect_ip=addresses[0] if addresses else "",
                )
            except (TimeoutError, socket.timeout):
                return ResearchFetchResult(
                    requested, current, None, "", retrieved_at=retrieved_at,
                    redirect_count=redirect_count, error_category=ERROR_TIMEOUT,
                )
            except (OSError, http.client.HTTPException) as exc:
                category = ERROR_TIMEOUT if "timed out" in str(exc).lower() else ERROR_NETWORK
                return ResearchFetchResult(
                    requested, current, None, "", retrieved_at=retrieved_at,
                    redirect_count=redirect_count, error_category=category,
                )

            try:
                status = int(response.status_code)
                location = _header(response.headers, "Location")
                if status in {301, 302, 303, 307, 308} and location:
                    if redirect_count >= self.policy.max_redirects:
                        return ResearchFetchResult(
                            requested, current, status, _header(response.headers, "Content-Type"),
                            retrieved_at=retrieved_at, redirect_count=redirect_count,
                            error_category=ERROR_REDIRECT_LIMIT,
                        )
                    target = urljoin(current, location)
                    if not target or urlsplit(target).scheme.lower() not in ALLOWED_SCHEMES:
                        return ResearchFetchResult(
                            requested, current, status, "", retrieved_at=retrieved_at,
                            redirect_count=redirect_count, error_category=ERROR_REDIRECT_INVALID,
                        )
                    redirect_count += 1
                    current = target
                    continue

                mime, charset = _content_type(response.headers)
                if status < 200 or status >= 300:
                    return ResearchFetchResult(
                        requested, current, status, mime, retrieved_at=retrieved_at,
                        redirect_count=redirect_count, error_category=ERROR_HTTP_STATUS,
                    )
                if mime not in ALLOWED_CONTENT_TYPES:
                    return ResearchFetchResult(
                        requested, current, status, mime, retrieved_at=retrieved_at,
                        redirect_count=redirect_count, error_category=ERROR_UNSUPPORTED_CONTENT,
                    )
                length = _header(response.headers, "Content-Length")
                try:
                    if length and int(length) > self.policy.max_response_bytes:
                        return ResearchFetchResult(
                            requested, current, status, mime, retrieved_at=retrieved_at,
                            redirect_count=redirect_count, error_category=ERROR_RESPONSE_TOO_LARGE,
                        )
                except ValueError:
                    pass

                chunks: list[bytes] = []
                total = 0
                try:
                    for chunk in response.body:
                        total += len(chunk)
                        if total > self.policy.max_response_bytes:
                            return ResearchFetchResult(
                                requested, current, status, mime, retrieved_at=retrieved_at,
                                redirect_count=redirect_count, error_category=ERROR_RESPONSE_TOO_LARGE,
                            )
                        chunks.append(bytes(chunk))
                except (TimeoutError, socket.timeout):
                    return ResearchFetchResult(
                        requested, current, status, mime, retrieved_at=retrieved_at,
                        redirect_count=redirect_count, error_category=ERROR_TIMEOUT,
                    )
                except (OSError, http.client.HTTPException) as exc:
                    category = ERROR_TIMEOUT if "timed out" in str(exc).lower() else ERROR_NETWORK
                    return ResearchFetchResult(
                        requested, current, status, mime, retrieved_at=retrieved_at,
                        redirect_count=redirect_count, error_category=category,
                    )

                body = b"".join(chunks)
                text = _decode_body(body, charset)
                try:
                    parsed = parse_research_page(text, content_type=mime, source_url=current, retrieved_at=retrieved_at)
                except (ValueError, UnicodeError):
                    return ResearchFetchResult(
                        requested, current, status, mime, body, text, retrieved_at,
                        redirect_count, ERROR_PARSE,
                    )
                return ResearchFetchResult(
                    requested, current, status, mime, body, text, retrieved_at,
                    redirect_count, None, parsed,
                )
            finally:
                _close_response(response)
