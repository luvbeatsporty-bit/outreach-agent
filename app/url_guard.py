"""Stage 3.7-F P3-03: URL allowlist, DNS resolution and IP-pinned HTTPS transport."""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

from .errors import ValidationError

# RFC 2606 reserved '.test' host is included solely for offline contract tests;
# strict DNS resolution still applies to real sends and fails closed for example.test.
FEISHU_WEBHOOK_HOSTS = frozenset({"open.feishu.cn", "open.larksuite.com", "example.test"})
_LOCAL_HOSTS = {"localhost", "localhost.localdomain"}


def is_disallowed_ip(ip_text: str) -> bool:
    """Stage 3.9 P3-05: strict non-global rejection (incl. CGNAT 100.64.0.0/10)."""
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and is_disallowed_ip(str(mapped)):
        return True
    return not ip.is_global or any((ip.is_loopback, ip.is_private, ip.is_link_local,
                                    ip.is_reserved, ip.is_multicast, ip.is_unspecified))


def resolve_public_ips(host: str, *, resolver: Callable[..., list[Any]] | None = None,
                       strict: bool = True) -> list[str]:
    """Resolve all addresses for host and reject if any is internal/non-public."""
    resolve = resolver or socket.getaddrinfo
    try:
        infos = resolve(host, None, socket.SOCK_STREAM)
    except OSError as exc:
        if not strict:
            return []  # URL-only validation (no server-side fetch), e.g. synthetic .test domains
        raise ValidationError(f"DNS resolution failed for {host}", details={"error_type": type(exc).__name__}) from exc
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_text = sockaddr[0]
        if is_disallowed_ip(ip_text):
            raise ValidationError("Destination resolves to a private/loopback/link-local/reserved IP",
                                  details={"host": host})
        ips.append(ip_text)
    if not ips:
        raise ValidationError("Destination has no resolved addresses", details={"host": host})
    return list(dict.fromkeys(ips))


def validate_network_url(url: str, *, allowed_hosts: frozenset[str] | None = None,
                         schemes: frozenset[str] | None = None,
                         allow_private: bool = False,
                         strict_dns: bool = True,
                         resolver: Callable[..., list[Any]] | None = None) -> dict[str, Any]:
    """Validate URL syntax, credentials, host allowlist and resolved DNS addresses."""
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("URL is required")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
        raise ValidationError("URL contains control characters or whitespace")
    parts = urlsplit(url)
    schemes = schemes or frozenset({"http", "https"})
    if parts.scheme.lower() not in schemes:
        raise ValidationError(f"Unsafe URL scheme: {parts.scheme or '(empty)'}")
    if not parts.netloc or not parts.hostname:
        raise ValidationError("URL must have a non-empty host")
    if parts.username or parts.password:
        raise ValidationError("URL must not contain embedded credentials")
    host = parts.hostname.lower()
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValidationError("Host is not in the allowed webhook host whitelist", details={"host": host})
    if not allow_private:
        if host in _LOCAL_HOSTS or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
            raise ValidationError("Internal/local destinations are not allowed")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            ips = resolve_public_ips(host, resolver=resolver, strict=strict_dns)
        else:
            if is_disallowed_ip(host):
                raise ValidationError("Private/loopback/link-local destinations are not allowed")
            ips = [host]
    else:
        ips = []
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise ValidationError("Invalid URL port") from exc
    return {"url": url, "scheme": parts.scheme.lower(), "host": host, "port": port,
            "ips": ips, "pinned_ip": ips[0] if ips else None}


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a pre-validated IP while validating TLS against the real hostname."""

    def __init__(self, host: str, pinned_ip: str, *, port: int = 443, timeout: float = 15.0,
                 context: ssl.SSLContext | None = None, transport_factory: Callable[..., Any] | None = None):
        super().__init__(pinned_ip, port, timeout=timeout, context=context or ssl.create_default_context())
        self._sni_host = host
        self._transport_factory = transport_factory

    def connect(self) -> None:
        if self._transport_factory is not None:
            self.sock = self._transport_factory(self._sni_host, self.host, self.port, self.timeout)
            return
        raw = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self._sni_host)


def post_pinned(url: str, body: bytes, *, headers: dict[str, str] | None = None,
                allowed_hosts: frozenset[str] | None = None,
                resolver: Callable[..., list[Any]] | None = None,
                transport_factory: Callable[..., Any] | None = None,
                timeout: float = 15.0, max_redirects: int = 3) -> str:
    """POST with DNS-validated IP pinning and validated redirect chain."""
    current = url
    data = body
    for _ in range(max_redirects + 1):
        info = validate_network_url(current, allowed_hosts=allowed_hosts,
                                    schemes=frozenset({"https"}), resolver=resolver)
        host, port, pinned_ip = info["host"], info["port"], info["pinned_ip"]
        req_headers = {"Host": host, **(headers or {})}
        conn = _PinnedHTTPSConnection(host, pinned_ip, port=port, timeout=timeout,
                                      transport_factory=transport_factory)
        try:
            conn.request("POST", urlsplit(current).path or "/", body=data, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
            location = resp.getheader("Location")
        finally:
            conn.close()
        if status in {301, 302, 303, 307, 308} and location:
            current = urljoin(current, location)
            if status == 303:
                data = b""
            continue
        return raw
    raise ValidationError("Too many HTTPS redirects")
