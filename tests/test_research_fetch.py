from __future__ import annotations

import unittest
from dataclasses import dataclass
from typing import Iterable, Mapping

from app.research_fetch import (
    ERROR_DNS_RESOLUTION_FAILED,
    ERROR_DNS_UNSAFE,
    ERROR_REDIRECT_LIMIT,
    ERROR_RESPONSE_TOO_LARGE,
    ERROR_SSRF_BLOCKED,
    ERROR_UNSUPPORTED_CONTENT,
    ERROR_UNSUPPORTED_SCHEME,
    ResearchFetchPolicy,
    ResearchTransportResponse,
    ResearchWebFetcher,
)


class _FakeTransport:
    """Hermetic response sequence: no socket or public-network access."""

    def __init__(self, responses: list[ResearchTransportResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def request(
        self,
        url: str,
        *,
        connect_timeout_seconds: float,
        read_timeout_seconds: float,
        headers: Mapping[str, str],
        connect_ip: str,
    ) -> ResearchTransportResponse:
        self.calls.append({
            "url": url,
            "connect_timeout": connect_timeout_seconds,
            "read_timeout": read_timeout_seconds,
            "headers": dict(headers),
            "connect_ip": connect_ip,
        })
        if not self.responses:
            raise AssertionError("Unexpected transport request")
        return self.responses.pop(0)


def _response(status: int = 200, content_type: str = "text/html; charset=utf-8", body: bytes | Iterable[bytes] = b"") -> ResearchTransportResponse:
    chunks = [body] if isinstance(body, bytes) else body
    return ResearchTransportResponse(status, {"Content-Type": content_type}, chunks)


def _public_resolver(hostname: str, port: int) -> list[str]:
    if hostname == "private-resolution.example":
        return ["192.168.1.12"]
    if hostname == "private-redirect.example":
        return ["10.20.30.40"]
    return ["93.184.216.34"]


def _failing_resolver(hostname: str, port: int) -> list[str]:
    raise OSError("synthetic DNS failure")


class ResearchFetchTest(unittest.TestCase):
    def fetcher(self, responses: list[ResearchTransportResponse], **policy: object) -> tuple[ResearchWebFetcher, _FakeTransport]:
        transport = _FakeTransport(responses)
        return ResearchWebFetcher(
            policy=ResearchFetchPolicy(**policy),
            transport=transport,
            resolver=_public_resolver,
        ), transport

    def test_http_https_only_and_private_network_literals_fail_before_transport(self):
        fetcher, transport = self.fetcher([])
        unsafe_urls = (
            "file:///etc/passwd", "ftp://public.example/data", "data:text/plain,hello",
            "javascript:alert(1)", "http://localhost/private", "http://foo.local/path",
            "http://127.0.0.1/", "http://10.0.0.1/", "http://172.16.1.1/",
            "http://192.168.1.1/", "http://169.254.169.254/", "http://[::1]/",
            "http://[fc00::1]/", "http://[fe80::1]/",
        )
        for url in unsafe_urls:
            with self.subTest(url=url):
                result = fetcher.fetch(url)
                self.assertIn(result.error_category, {ERROR_UNSUPPORTED_SCHEME, ERROR_SSRF_BLOCKED})
        self.assertEqual(transport.calls, [])

    def test_hostname_resolving_to_private_address_is_blocked(self):
        fetcher, transport = self.fetcher([])
        result = fetcher.fetch("https://private-resolution.example/contact")
        self.assertEqual(result.error_category, ERROR_DNS_UNSAFE)
        self.assertEqual(transport.calls, [])

    def test_redirect_target_is_revalidated_before_second_request(self):
        fetcher, transport = self.fetcher([
            ResearchTransportResponse(302, {"Location": "http://127.0.0.1/private"}, []),
        ])
        result = fetcher.fetch("https://public.example/start")
        self.assertEqual(result.error_category, ERROR_SSRF_BLOCKED)
        self.assertEqual(result.redirect_count, 1)
        self.assertEqual([call["url"] for call in transport.calls], ["https://public.example/start"])

    def test_dns_failure_fails_closed_and_metadata_names_are_blocked(self):
        fetcher = ResearchWebFetcher(
            transport=_FakeTransport([]),
            resolver=_failing_resolver,
        )
        self.assertEqual(fetcher.fetch("https://unresolvable.example/").error_category, ERROR_DNS_RESOLUTION_FAILED)
        self.assertEqual(fetcher.fetch("http://metadata.google.internal/latest").error_category, ERROR_SSRF_BLOCKED)

    def test_redirect_to_private_hostname_is_revalidated_before_second_request(self):
        transport = _FakeTransport([
            ResearchTransportResponse(302, {"Location": "https://private-redirect.example/contact"}, []),
        ])
        fetcher = ResearchWebFetcher(transport=transport, resolver=_public_resolver)
        result = fetcher.fetch("https://public.example/start")
        self.assertEqual(result.error_category, ERROR_DNS_UNSAFE)
        self.assertEqual(result.redirect_count, 1)
        self.assertEqual(len(transport.calls), 1)

    def test_bounded_public_redirect_returns_final_url_and_provenance(self):
        fetcher, transport = self.fetcher([
            ResearchTransportResponse(302, {"Location": "/contact"}, []),
            _response(body=b"Contact manager@example.org"),
        ])
        result = fetcher.fetch("https://public.example/start")
        self.assertTrue(result.ok)
        self.assertEqual(result.final_url, "https://public.example/contact")
        self.assertEqual(result.redirect_count, 1)
        self.assertEqual(result.parsed_page.source_url, result.final_url)
        self.assertEqual([call["url"] for call in transport.calls], [
            "https://public.example/start", "https://public.example/contact",
        ])

    def test_redirect_cap_is_hard_and_bounded(self):
        fetcher, transport = self.fetcher([
            ResearchTransportResponse(302, {"Location": "/one"}, []),
            ResearchTransportResponse(302, {"Location": "/two"}, []),
        ], max_redirects=1)
        result = fetcher.fetch("https://public.example/start")
        self.assertEqual(result.error_category, ERROR_REDIRECT_LIMIT)
        self.assertEqual(result.redirect_count, 1)
        self.assertEqual(len(transport.calls), 2)

    def test_response_size_is_enforced_without_content_length(self):
        fetcher, transport = self.fetcher([
            _response(body=[b"abc", b"def", b"ghi"]),
        ], max_response_bytes=8)
        result = fetcher.fetch("https://public.example/large")
        self.assertEqual(result.error_category, ERROR_RESPONSE_TOO_LARGE)
        self.assertEqual(len(transport.calls), 1)

    def test_content_length_over_limit_does_not_consume_body(self):
        consumed = False

        def body():
            nonlocal consumed
            consumed = True
            yield b"small"

        fetcher, _ = self.fetcher([
            ResearchTransportResponse(200, {"Content-Type": "text/html", "Content-Length": "9"}, body()),
        ], max_response_bytes=8)
        result = fetcher.fetch("https://public.example/advertised-large")
        self.assertEqual(result.error_category, ERROR_RESPONSE_TOO_LARGE)
        self.assertFalse(consumed)

    def test_content_type_allowlist_accepts_html_and_plain_text_but_rejects_binary(self):
        html_fetcher, _ = self.fetcher([_response(body=b"<title>Club</title><p>hello</p>")])
        html_result = html_fetcher.fetch("https://public.example/html")
        self.assertTrue(html_result.ok)
        self.assertEqual(html_result.parsed_page.title, "Club")
        self.assertEqual(html_result.parsed_page.visible_text, "hello")

        text_fetcher, _ = self.fetcher([_response(content_type="text/plain", body=b"hello manager@example.com")])
        text_result = text_fetcher.fetch("https://public.example/plain")
        self.assertTrue(text_result.ok)
        self.assertEqual([item.email for item in text_result.parsed_page.emails], ["manager@example.com"])

        for mime in ("application/pdf", "application/zip"):
            with self.subTest(mime=mime):
                fetcher, _ = self.fetcher([_response(content_type=mime, body=b"binary")])
                self.assertEqual(fetcher.fetch("https://public.example/file").error_category, ERROR_UNSUPPORTED_CONTENT)

    def test_html_parser_extracts_visible_evidence_and_excludes_script_style(self):
        body = b'''<!doctype html><html><head><title>Example Golf Club</title><style>.x{}</style></head>
        <body><p>Contact <a href="mailto:Greenkeeper@Example.COM?subject=Demo">our greenkeeper</a>
        or course.manager@example.org.</p><script>someone@example.com</script>
        <a href="/contact">Contact team</a></body></html>'''
        fetcher, _ = self.fetcher([_response(body=body)])
        result = fetcher.fetch("https://public.example/about")
        page = result.parsed_page
        self.assertTrue(result.ok)
        self.assertEqual(page.title, "Example Golf Club")
        self.assertIn("Contact our greenkeeper", page.visible_text)
        self.assertNotIn("someone@example.com", page.visible_text)
        self.assertEqual([item.email for item in page.emails], ["Greenkeeper@example.com", "course.manager@example.org"])
        self.assertEqual([item.evidence_type for item in page.emails], ["mailto", "visible_text"])
        self.assertEqual(page.emails[0].source_url, "https://public.example/about")
        self.assertTrue(page.emails[1].snippet)
        self.assertEqual([(link.url, link.text) for link in page.links], [("https://public.example/contact", "Contact team")])

    def test_duplicate_mailto_and_visible_email_become_one_candidate(self):
        body = b'<p>greenkeeper@example.com</p><a href="mailto:greenkeeper@example.com?subject=Demo">Email</a>'
        fetcher, _ = self.fetcher([_response(body=body)])
        result = fetcher.fetch("https://public.example/contact")
        self.assertEqual([item.email for item in result.parsed_page.emails], ["greenkeeper@example.com"])
        self.assertEqual(result.parsed_page.emails[0].evidence_type, "mailto")

    def test_plain_text_email_punctuation_and_malformed_values_are_handled_conservatively(self):
        fetcher, _ = self.fetcher([_response(content_type="text/plain", body=b"Email: manager@example.org. Bad: manager@@example.org and malformed@example.org..")])
        result = fetcher.fetch("https://public.example/plain")
        self.assertTrue(result.ok)
        self.assertEqual([item.email for item in result.parsed_page.emails], ["manager@example.org"])

    def test_declared_charset_is_decoded_deterministically(self):
        body = "联系 manager@example.org".encode("gb18030")
        fetcher, _ = self.fetcher([_response(content_type="text/plain; charset=gb18030", body=body)])
        result = fetcher.fetch("https://public.example/charset")
        self.assertTrue(result.ok)
        self.assertIn("联系 manager@example.org", result.body_text)
        self.assertEqual(result.parsed_page.emails[0].email, "manager@example.org")

    def test_no_public_email_means_no_email_is_guessed(self):
        fetcher, _ = self.fetcher([_response(body=b"<title>Example Golf Club</title><p>John Smith, Course Manager</p>")])
        result = fetcher.fetch("https://public.example/team")
        self.assertTrue(result.ok)
        self.assertEqual(result.parsed_page.emails, ())
        self.assertNotIn("john.smith@examplegolfclub.com", result.body_text)

    def test_policy_passes_a_bounded_timeout_to_the_transport(self):
        fetcher, transport = self.fetcher([_response(body=b"<p>ok</p>")], connect_timeout_seconds=2.0, read_timeout_seconds=4.0)
        self.assertTrue(fetcher.fetch("https://public.example/ok").ok)
        self.assertEqual(transport.calls[0]["connect_timeout"], 2.0)
        self.assertEqual(transport.calls[0]["read_timeout"], 4.0)


if __name__ == "__main__":
    unittest.main()
