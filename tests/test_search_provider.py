from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.credential_store import MemoryCredentialStore
from app.db import Database
from app.no_ai import NoAIResearchProvider, NoAISearchProvider
from app.providers import FakeEmailProvider
from app.search_provider import (
    DEFAULT_TAVILY_ENDPOINT,
    ERROR_AUTH_FAILED,
    ERROR_INVALID_REQUEST,
    ERROR_MALFORMED_RESPONSE,
    ERROR_NOT_CONFIGURED,
    ERROR_PROVIDER_UNAVAILABLE,
    ERROR_RATE_LIMITED,
    ERROR_TIMEOUT,
    MAX_RESULTS,
    SEARCH_PROVIDER_TAVILY,
    STATUS_ERROR,
    STATUS_OK,
    SearchTransportResponse,
    TavilySearchProvider,
    WebSearchRequest,
)
from app.web import LocalWebApp
from app.workflow import CampaignEngine


class _FakeTransport:
    """Hermetic transport; it cannot contact Tavily or any public host."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, object]] = []

    def post(self, url, *, body, headers, timeout_seconds):
        self.calls.append({
            "url": url,
            "body": bytes(body),
            "headers": dict(headers),
            "timeout_seconds": timeout_seconds,
        })
        if not self.outcomes:
            raise AssertionError("Unexpected Tavily transport request")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _response(status: int, payload: object) -> SearchTransportResponse:
    if isinstance(payload, bytes):
        body = payload
    else:
        body = json.dumps(payload).encode("utf-8")
    return SearchTransportResponse(status, body, {"Content-Type": "application/json"})


class TavilySearchProviderTest(unittest.TestCase):
    def provider(self, outcomes, *, key: str = "tvly-secret", **kwargs):
        transport = _FakeTransport(outcomes)
        return TavilySearchProvider(
            key,
            transport=transport,
            clock=lambda: "2026-08-24T00:00:00Z",
            **kwargs,
        ), transport

    def test_parses_provenance_in_provider_order_and_uses_basic_bounded_request(self):
        provider, transport = self.provider([_response(200, {"results": [
            {"title": "First result", "url": "https://one.example/about", "content": "  First\n snippet  "},
            {"title": "Second result", "url": "https://two.example", "content": "Second snippet"},
        ]})])
        result = provider.search(WebSearchRequest(" Golf Courses ", country="US", location="California", max_results=2))

        self.assertTrue(result.ok)
        self.assertEqual(result.status, STATUS_OK)
        self.assertEqual(result.provider, SEARCH_PROVIDER_TAVILY)
        self.assertNotIn("tvly-secret", repr(result))
        self.assertEqual([item.title for item in result.results], ["First result", "Second result"])
        self.assertEqual(result.results[0].url, "https://one.example/about")
        self.assertEqual(result.results[0].snippet, "First snippet")
        self.assertEqual([item.rank for item in result.results], [1, 2])
        for item in result.results:
            self.assertEqual(item.provider, SEARCH_PROVIDER_TAVILY)
            self.assertEqual(item.query, "Golf Courses")
            self.assertEqual(item.searched_at, "2026-08-24T00:00:00Z")

        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["url"], DEFAULT_TAVILY_ENDPOINT)
        self.assertEqual(call["headers"], {"Accept": "application/json", "Content-Type": "application/json"})
        request_payload = json.loads(call["body"])
        self.assertEqual(request_payload["search_depth"], "basic")
        self.assertEqual(request_payload["max_results"], 2)
        self.assertEqual(request_payload["query"], "Golf Courses")

    def test_deduplicates_normalized_urls_and_keeps_first_result_order(self):
        provider, _transport = self.provider([_response(200, {"results": [
            {"title": "First", "url": "https://EXAMPLE.com#overview", "content": "A"},
            {"title": "Duplicate", "url": "https://example.com/", "content": "B"},
            {"title": "Third", "url": "https://third.example/path#team", "content": "C"},
        ]})])
        result = provider.search(WebSearchRequest("clubs", max_results=5))

        self.assertTrue(result.ok)
        self.assertEqual([(row.title, row.url, row.rank) for row in result.results], [
            ("First", "https://example.com/", 1),
            ("Third", "https://third.example/path", 2),
        ])

    def test_max_results_is_hard_bounded_without_pagination(self):
        provider, transport = self.provider([_response(200, {"results": [
            {"title": str(i), "url": f"https://{i}.example", "content": "x"}
            for i in range(MAX_RESULTS + 3)
        ]})])
        result = provider.search(WebSearchRequest("clubs", max_results=999))

        self.assertTrue(result.ok)
        self.assertEqual(len(result.results), MAX_RESULTS)
        self.assertEqual(json.loads(transport.calls[0]["body"])["max_results"], MAX_RESULTS)
        self.assertEqual(len(transport.calls), 1)

    def test_http_and_transport_failures_are_structured_without_provider_text(self):
        cases = [
            ([_response(401, {})], ERROR_AUTH_FAILED),
            ([_response(403, {})], ERROR_AUTH_FAILED),
            ([_response(429, {})], ERROR_RATE_LIMITED),
            ([_response(400, {})], ERROR_INVALID_REQUEST),
            ([_response(500, {})], ERROR_PROVIDER_UNAVAILABLE),
            ([TimeoutError("tvly-secret timeout")], ERROR_TIMEOUT),
        ]
        for outcomes, expected in cases:
            with self.subTest(expected=expected):
                provider, _transport = self.provider(outcomes)
                result = provider.search(WebSearchRequest("clubs"))
                self.assertEqual(result.status, STATUS_ERROR)
                self.assertEqual(result.error_category, expected)
                self.assertNotIn("tvly-secret", repr(result))

    def test_malformed_and_invalid_result_data_are_handled_without_creating_evidence(self):
        provider, _transport = self.provider([_response(200, b"not-json")])
        self.assertEqual(provider.search(WebSearchRequest("clubs")).error_category, ERROR_MALFORMED_RESPONSE)

        provider, _transport = self.provider([_response(200, {"results": [{"title": "No URL"}, "not-an-object"]})])
        self.assertEqual(provider.search(WebSearchRequest("clubs")).error_category, ERROR_MALFORMED_RESPONSE)

        provider, _transport = self.provider([_response(200, {"results": [
            {"title": "Ignored", "url": "mailto:test@example.com"},
            {"title": "Usable", "url": "https://usable.example", "content": "public"},
        ]})])
        result = provider.search(WebSearchRequest("clubs"))
        self.assertTrue(result.ok)
        self.assertEqual([row.title for row in result.results], ["Usable"])

    def test_missing_credential_and_invalid_request_fail_closed_without_transport(self):
        provider, transport = self.provider([], key="")
        result = provider.search(WebSearchRequest("clubs"))
        self.assertEqual(result.error_category, ERROR_NOT_CONFIGURED)
        self.assertEqual(transport.calls, [])

        provider, transport = self.provider([])
        result = provider.search(WebSearchRequest("x" * 501))
        self.assertEqual(result.error_category, ERROR_INVALID_REQUEST)
        self.assertEqual(transport.calls, [])


class TavilySettingsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "tavily-settings.sqlite3")
        self.credentials = MemoryCredentialStore()
        self.engine = CampaignEngine(
            self.db,
            search=NoAISearchProvider(),
            research=NoAIResearchProvider(),
            email=FakeEmailProvider(),
        )
        self.web = LocalWebApp(self.db, engine=self.engine, credential_store=self.credentials)

    def tearDown(self):
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def test_legacy_tavily_routes_are_no_ops_and_never_render_the_setting(self):
        secret = "tvly-super-secret-should-never-render"
        reference = self.credentials.put(secret, label="legacy-tavily")
        self.engine.set_app_setting("tavily_search_credential_reference", reference)

        initial = self.web.handle("GET", "/settings")
        for forbidden in ("Tavily", "Automatic Research", "Search Provider", secret, reference):
            self.assertNotIn(forbidden, initial.body)

        saved = self.web.handle("POST", "/settings/tavily", {"api_key": "replacement-key"})
        self.assertEqual(saved.status, 303)
        self.assertTrue(saved.headers["Location"].endswith("#settings-overview"))
        self.assertEqual(self.engine.app_setting("tavily_search_credential_reference"), reference)
        self.assertEqual(self.credentials.get(reference), secret)
        self.assertNotIn("replacement-key", self.credentials.values.values())

        disconnected = self.web.handle("POST", "/settings/tavily/disconnect", {})
        self.assertEqual(disconnected.status, 303)
        self.assertEqual(self.engine.app_setting("tavily_search_credential_reference"), reference)
        self.assertEqual(self.credentials.get(reference), secret)


    def test_stale_legacy_credential_reference_is_hidden_without_network(self):
        self.engine.set_app_setting("tavily_search_credential_reference", "memory:missing-tavily")
        page = self.web.handle("GET", "/settings").body
        self.assertNotIn("Tavily", page)
        self.assertNotIn("memory:missing-tavily", page)


if __name__ == "__main__":
    unittest.main()
