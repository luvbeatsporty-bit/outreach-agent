"""Stage 4.0: local Ollama provider, ModelPlanner integration and business assist tests.

All HTTP tests use an in-process loopback ThreadingHTTPServer on 127.0.0.1 with
an ephemeral port. No external service, OpenAI SDK, real model or production
database is ever contacted.
"""
from __future__ import annotations

import offline_isolation  # Stage 4.5 P3-01: explicit Fake/Deterministic provider isolation
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from app.agent import AgentRuntime, BudgetConfig, BudgetManager, DeterministicTestPlanner, ModelPlanner
from app.agent.planner import AGENT_DECISION_SCHEMA
from app.config import ProviderSettings
from app.db import Database
from app.errors import ConfigurationError, ModelTimeoutError, ProviderError
from app.factory import create_engine
from app.models import InboundMessage
from app.ollama_provider import (
    OllamaClient, OllamaModelAssist, OllamaModelProvider, OllamaProviderError,
    OllamaUnavailableError, validate_local_base_url,
)
from app.openai_provider import OpenAIResponsesClient
from app.workflow import CampaignEngine
from app.models import CampaignConfig


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        payload = json.loads(body.decode("utf-8")) if body else None
        fn = self.server.handler_fn
        status, response = fn(self.path, payload)
        raw = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()


class _FakeOllamaServer:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[tuple[str, dict | None]] = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.handler_fn = self._record
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def _record(self, path, payload):
        self.requests.append((path, payload))
        return self.handler_fn(path, payload)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


DECISION_OK = {
    "thought": "Select a read-only tool to inspect campaign status.",
    "action": "call_tool", "tool_name": "get_campaign_status",
    "arguments_json": '{"campaign_id": "cmp-demo"}',
    "final_answer": "", "clarification_question": "", "stop_reason": "",
}


def _decision_response(decision: dict) -> dict:
    return {"response": json.dumps(decision, ensure_ascii=False), "prompt_eval_count": 12, "eval_count": 24}


def _tags_response(model: str = "qwen2.5:3b") -> dict:
    return {"models": [{"name": model}, {"name": "llama3.2:3b"}]}


class ProviderConfigAndSecurityTest(unittest.TestCase):
    def test_01_config_parsing_and_none_mode(self):
        with patch.dict(os.environ, {"AI_PROVIDER": "none", "OLLAMA_BASE_URL": "http://127.0.0.1:11434", "OLLAMA_MODEL": "", "OPENAI_API_KEY": ""}, clear=False):
            settings = ProviderSettings.from_env()
            settings.validate()
            self.assertEqual(settings.provider_mode, "none")
            self.assertFalse(settings.ollama_available)
            self.assertFalse(settings.openai_available)
        with patch.dict(os.environ, {"AI_PROVIDER": "ollama", "OLLAMA_BASE_URL": "http://localhost:11434", "OLLAMA_MODEL": "qwen2.5:3b", "OLLAMA_TIMEOUT_SECONDS": "15"}, clear=False):
            settings = ProviderSettings.from_env()
            settings.validate()
            self.assertTrue(settings.ollama_available)
            self.assertEqual(settings.ollama_base_url, "http://localhost:11434")
            self.assertEqual(settings.ollama_model, "qwen2.5:3b")
            self.assertEqual(settings.ollama_timeout_seconds, 15.0)

    def test_02_test_mode_explicitly_labeled(self):
        with patch.dict(os.environ, {"AI_PROVIDER": "test"}, clear=False):
            settings = ProviderSettings.from_env()
            settings.validate()
            self.assertEqual(settings.provider_mode, "fake")
            self.assertTrue(settings.test_mode)
            self.assertFalse(settings.ollama_available)
            self.assertFalse(settings.openai_available)

    def test_03_loopback_only_url_validation(self):
        for url in ("http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434"):
            self.assertTrue(validate_local_base_url(url).startswith("http://"))
        for bad in ("http://8.8.8.8:11434", "https://ollama.example.com", "http://user:pass@127.0.0.1:11434", "http://127.0.0.1:11434?x=1", "ftp://127.0.0.1:11434"):
            with self.assertRaises(ConfigurationError):
                validate_local_base_url(bad)
        with patch.dict(os.environ, {"AI_PROVIDER": "ollama", "OLLAMA_BASE_URL": "http://example.com:11434"}, clear=False):
            with self.assertRaises(ConfigurationError):
                ProviderSettings.from_env().validate()

    def test_04_service_unavailable_fails_closed(self):
        client = OllamaClient(base_url="http://127.0.0.1:1", model="qwen2.5:3b", timeout_seconds=2)
        with self.assertRaises(OllamaUnavailableError):
            client.health()
        with self.assertRaises(OllamaUnavailableError):
            client.structured(operation="agent_decision", instructions="x", input_text="{}",
                              schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA)

    def test_05_timeout_fails_closed(self):
        def slow(_path, _payload):
            time.sleep(1.2)
            return 200, _decision_response(DECISION_OK)
        server = _FakeOllamaServer(slow).start()
        try:
            client = OllamaClient(base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=0.2)
            with self.assertRaises(ModelTimeoutError):
                client.structured(operation="agent_decision", instructions="x", input_text="{}",
                                  schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA)
        finally:
            server.stop()

    def test_06_invalid_json_and_schema_violation_rejected(self):
        def bad_json(_path, _payload):
            return 200, {"response": "not json at all"}
        def bad_schema(_path, _payload):
            return 200, {"response": json.dumps({"thought": "x", "action": "call_tool"})}
        for fn in (bad_json, bad_schema):
            server = _FakeOllamaServer(fn).start()
            try:
                client = OllamaClient(base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=3)
                with self.assertRaises(OllamaProviderError):
                    client.structured(operation="agent_decision", instructions="x", input_text="{}",
                                      schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA)
            finally:
                server.stop()

    def test_07_health_and_structured_output_only_localhost(self):
        def ok(path, payload):
            if path == "/api/tags":
                return 200, _tags_response()
            return 200, _decision_response(DECISION_OK)
        server = _FakeOllamaServer(ok).start()
        try:
            client = OllamaClient(base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=3)
            health = client.health()
            self.assertTrue(health["ok"])
            self.assertTrue(health["model_available"])
            self.assertEqual(health["models"], ["qwen2.5:3b", "llama3.2:3b"])
            data, meta = client.structured(operation="agent_decision", instructions="x", input_text="{}",
                                           schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA)
            self.assertEqual(data, DECISION_OK)
            self.assertTrue(meta["local"])
            self.assertEqual(meta["estimated_cost"], 0.0)
            self.assertEqual(meta["usage"]["total_tokens"], 36)
            self.assertTrue(all(p in {"/api/tags", "/api/generate"} for p, _ in server.requests))
            self.assertEqual(server.requests[-1][1]["format"], AGENT_DECISION_SCHEMA)
        finally:
            server.stop()

    def test_08_redirect_and_external_host_refused(self):
        def redirect(_path, _payload):
            return 302, {}
        server = _FakeOllamaServer(redirect).start()
        try:
            client = OllamaClient(base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=3)
            with self.assertRaises(OllamaProviderError):
                client.health()
        finally:
            server.stop()

    def test_09_no_openai_sdk_used_and_no_secret_in_logs(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(Path(d) / "local.sqlite3")
            def ok(_path, _payload):
                return 200, _decision_response(DECISION_OK)
            server = _FakeOllamaServer(ok).start()
            try:
                client = OllamaClient(base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=3, db=db)
                import sys
                with patch.dict(sys.modules, {"openai": None}):
                    with patch.object(OpenAIResponsesClient, "structured", side_effect=AssertionError("OpenAI client must not be called")):
                        data, _ = client.structured(
                            operation="agent_decision", instructions="secret-key-abc123",
                            input_text='{"customer_email":"private@example.com","api_key":"sk-secretvalue123456"}',
                            schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA,
                        )
                self.assertEqual(data["action"], "call_tool")
                self.assertIsNone(sys.modules.get("openai"))
                rows = db.fetchall("SELECT provider,model,operation,details_json FROM usage_logs")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["provider"], "ollama")
                for needle in ("secret-key-abc123", "private@example.com", "sk-secretvalue123456"):
                    self.assertNotIn(needle, rows[0]["details_json"])
            finally:
                server.stop()
                db.close()

    def test_10_missing_model_never_fakes_success(self):
        client = OllamaClient(base_url="http://127.0.0.1:1", model="", timeout_seconds=1)
        with self.assertRaisesRegex(OllamaProviderError, "OLLAMA_MODEL"):
            client.structured(operation="agent_decision", instructions="x", input_text="{}",
                              schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA)

    def test_11_schema_fallback_validates_output(self):
        def fallback(_path, payload):
            self.assertEqual(payload["format"], "json")
            return 200, _decision_response(DECISION_OK)
        server = _FakeOllamaServer(lambda p, payload: (400, {"error": "invalid format schema"}) if payload and payload.get("format") == AGENT_DECISION_SCHEMA else fallback(p, payload)).start()
        try:
            client = OllamaClient(base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=3)
            data, meta = client.structured(operation="agent_decision", instructions="x", input_text="{}",
                                           schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA)
            self.assertEqual(data["action"], "call_tool")
            self.assertTrue(meta["schema_fallback"])
        finally:
            server.stop()

    def test_12_none_mode_cli_validate_read_only(self):
        import subprocess, sys
        env = dict(os.environ, AI_PROVIDER="none")
        env.pop("OLLAMA_MODEL", None)
        completed = subprocess.run([sys.executable, "-m", "app", "validate"], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(completed.returncode, 0)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["ai_provider"], "none")
        self.assertFalse(payload["ollama"]["configured"])


class PlannerIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "planner.sqlite3")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _planner(self, server) -> ModelPlanner:
        settings = ProviderSettings("ollama", "qwen2.5:3b", "qwen2.5:3b", "qwen2.5:3b", "qwen2.5:3b",
                                    ollama_base_url=server.base_url, ollama_model="qwen2.5:3b")
        return ModelPlanner(OllamaModelProvider(settings, client=OllamaClient(settings, base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=3)))

    def test_01_natural_language_goal_and_schema_valid_decision(self):
        server = _FakeOllamaServer(lambda _p, _pl: (200, _decision_response(DECISION_OK))).start()
        try:
            planner = self._planner(server)
            engine = create_engine(self.db)
            tools = AgentRuntime.build_default_registry(engine).describe_for_planner()
            decision = planner.decide(
                goal="Help me develop golf course customers in Spain, research qualified companies and draft personalized outreach emails.",
                campaign_id="cmp-demo", context={}, tools=tools, history=[], budget=BudgetManager(BudgetConfig()),
            )
            self.assertEqual(decision.action, "call_tool")
            self.assertEqual(decision.tool_name, "get_campaign_status")
            self.assertEqual(decision.arguments, {"campaign_id": "cmp-demo"})
            self.assertTrue(planner.provider.client.calls_made >= 1)
            self.assertIn("available_tools", server.requests[-1][1]["prompt"])
        finally:
            server.stop()

    def test_02_illegal_tool_and_invalid_arguments_rejected(self):
        bad_tool = {**DECISION_OK, "tool_name": "send_real_customer_emails_now"}
        bad_args = {**DECISION_OK, "arguments_json": '{"unknown_field": 1}'}
        for decision in (bad_tool, bad_args):
            server = _FakeOllamaServer(lambda _p, _pl, d=decision: (200, _decision_response(d))).start()
            try:
                planner = self._planner(server)
                result = planner.decide(goal="goal", campaign_id=None, context={},
                                        tools=[{"name": "get_campaign_status", "parameters": AGENT_DECISION_SCHEMA}],
                                        history=[], budget=BudgetManager(BudgetConfig()))
                self.assertEqual(result.action, "clarify")
                self.assertIn(result.stop_reason, {"unavailable_tool", "invalid_tool_arguments", "malformed_decision", "invalid_arguments_json"})
            finally:
                server.stop()

    def test_03_tool_result_feedback_and_failure_handling(self):
        finish = {"thought": "All tools reported status.", "action": "finish", "tool_name": "",
                  "arguments_json": "", "final_answer": "Campaign status checked; no email sent.",
                  "clarification_question": "", "stop_reason": "goal_complete"}
        server = _FakeOllamaServer(lambda _p, _pl: (200, _decision_response(finish))).start()
        try:
            planner = self._planner(server)
            history = [{"step": 1, "decision": {"tool_name": "get_campaign_status"},
                        "observation": {"tool_name": "get_campaign_status", "ok": False, "error_code": "VALIDATION_ERROR"}}]
            decision = planner.decide(goal="check status", campaign_id="cmp-demo", context={},
                                      tools=[{"name": "get_campaign_status", "parameters": {"type": "object"}}],
                                      history=history, budget=BudgetManager(BudgetConfig()))
            self.assertEqual(decision.action, "finish")
            self.assertIn("VALIDATION_ERROR", server.requests[-1][1]["prompt"])
        finally:
            server.stop()

    def test_04_policy_guard_blocks_model_selected_customer_send(self):
        """Model selection of a hard-blocked tool cannot bypass PolicyGuard."""
        from app.agent.policy import PolicyGuard
        from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
        customer_send = {
            "thought": "Send the customer campaign.", "action": "call_tool",
            "tool_name": "send_customer_emails", "arguments_json": '{"campaign_id": "cmp-demo"}',
            "final_answer": "", "clarification_question": "", "stop_reason": "",
        }
        server = _FakeOllamaServer(lambda _p, _pl: (200, _decision_response(customer_send))).start()
        try:
            planner = self._planner(server)
            tools = [{"name": "send_customer_emails", "description": "hard blocked",
                      "permission": "SENSITIVE_OPERATION", "parameters": {"type": "object", "additionalProperties": False,
                      "properties": {"campaign_id": {"type": "string"}}, "required": ["campaign_id"]}}]
            decision = planner.decide(goal="send to customers", campaign_id="cmp-demo", context={},
                                      tools=tools, history=[], budget=BudgetManager(BudgetConfig()))
            self.assertEqual(decision.action, "call_tool")
            self.assertEqual(decision.tool_name, "send_customer_emails")
            reg = ToolRegistry()
            reg.register(ToolSpec(name="send_customer_emails", description="blocked", permission=ToolPermission.SENSITIVE_OPERATION,
                                  parameters=tools[0]["parameters"], handler=lambda campaign_id: {"sent": 1}, requires_approval=True))
            guard = PolicyGuard(self.db)
            reg.bind_policy(guard)
            result = reg.invoke("send_customer_emails", decision.arguments, verifier=guard,
                                task_id="t-1", execution_id="e-1")
            self.assertFalse(result.ok)
            self.assertEqual(result.error_code, "PERMISSION_DENIED")
            self.assertIn("hard-blocked", str(result.error_message))
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages")["n"], 0)
        finally:
            server.stop()

    def test_05_model_unavailable_never_fabricates_plan(self):
        server = _FakeOllamaServer(lambda _p, _pl: (500, {"error": "down"})).start()
        try:
            planner = self._planner(server)
            planner.provider.client.base_url = "http://127.0.0.1:1"
            with self.assertRaises(ProviderError):
                planner.decide(goal="goal", campaign_id=None, context={}, tools=[], history=[], budget=BudgetManager(BudgetConfig()))
        finally:
            server.stop()

    def test_06_full_runtime_loop_with_local_planner(self):
        """User Goal -> ModelPlanner (local) -> AgentDecision -> PolicyGuard -> Executor -> ResultEvaluator."""
        from app.models import CampaignConfig
        engine = CampaignEngine(self.db)
        sender = engine.add_email_account("Sender", "fake", "sender@example.test", "env:SMTP_PASSWORD")
        channel = engine.add_notification_channel("Channel", "fake", "group://test")
        campaign = engine.create_campaign(CampaignConfig(
            name="Spain Golf", customer_type="Golf Course", icp_description="Golf courses in Spain",
            country="ES", sender_account_id=sender, test_email="mine@example.test",
            test_notification_channel_id=channel, tracking_enabled=False,
        ))
        finish = {"thought": "Status observed; answer without sending anything.", "action": "finish",
                  "tool_name": "", "arguments_json": "", "final_answer": "Campaign status checked; no outreach sent.",
                  "clarification_question": "", "stop_reason": "goal_complete"}
        calls = {"n": 0}
        def local_model(_path, _payload):
            calls["n"] += 1
            return 200, _decision_response(DECISION_OK if calls["n"] == 1 else finish)
        server = _FakeOllamaServer(local_model).start()
        try:
            planner = self._planner(server)
            runtime = AgentRuntime(self.db, engine, planner=planner, budget_config=BudgetConfig(max_steps=5))
            result = runtime.run("Check the status of the Spain golf campaign", campaign_id=campaign)
            self.assertEqual(calls["n"], 2)
            self.assertEqual(result["status"], "finished")
            self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM outbound_messages")["n"], 0)
            call = self.db.fetchone("SELECT tool_name FROM agent_tool_calls WHERE task_id=?", (result["task_id"],))
            self.assertEqual(call["tool_name"], "get_campaign_status")
        finally:
            server.stop()


class BusinessAssistTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "assist.sqlite3")
        self.engine = CampaignEngine(self.db)
        self.sender = self.engine.add_email_account("Sender", "fake", "sender@example.test", "env:SMTP_PASSWORD")
        self.channel = self.engine.add_notification_channel("Channel", "fake", "group://test")
        server = _FakeOllamaServer(lambda _p, _pl: (200, {"models": [{"name": "qwen2.5:3b"}]}))
        server.start()
        self.settings = ProviderSettings("ollama", "qwen2.5:3b", "qwen2.5:3b", "qwen2.5:3b", "qwen2.5:3b",
                                         ollama_base_url=server.base_url, ollama_model="qwen2.5:3b")
        self.server = server
        self.client = OllamaClient(self.settings, base_url=server.base_url, model="qwen2.5:3b", timeout_seconds=3)
        self.assist = OllamaModelAssist(self.client, settings=self.settings)
        self.engine.model_assist = self.assist

    def tearDown(self):
        self.server.stop()
        self.db.close()
        self.temp.cleanup()

    def _campaign(self, **changes):
        values = dict(name="Spain Golf", customer_type="Golf Course", icp_description="Golf courses in Spain",
                      country="ES", sender_account_id=self.sender, test_email="mine@example.test",
                      test_notification_channel_id=self.channel, tracking_enabled=False,
                      email_mode="ai_generate")
        values.update(changes)
        return self.engine.create_campaign(CampaignConfig(**values))

    def test_01_personalized_email_uses_verified_facts_only(self):
        email_out = {
            "subject": "A practical idea for Club Azul",
            "body": "Hi Sam,\n\nI noticed Club Azul installed solar panels in 2025. We help golf facilities reduce operating costs with practical, low-friction solutions.\n\nWould a short call next week be useful?\n\nBest,\nSales Team",
            "personalization_fact_fields": ["Solar Installation"], "explanation": "Grounded in verified research facts.",
        }
        self.server.handler_fn = lambda _p, pl: (200, {"response": json.dumps(email_out), "prompt_eval_count": 10, "eval_count": 40}) if pl and "personalized" in pl.get("prompt", "") else (200, _tags_response())
        campaign = self._campaign()
        source = Path(self.temp.name) / "research.csv"
        source.write_text("Company,Website,Email,Solar Installation\nClub Azul,https://azul.example,sam@azul.example,2025 solar panels\n", encoding="utf-8")
        self.engine.import_existing_research(campaign, str(source))
        result = self.engine.generate(campaign)
        self.assertEqual(result["drafted"], 1)
        row = self.db.fetchone("SELECT subject,body,status FROM outbound_messages WHERE campaign_id=?", (campaign,))
        self.assertEqual(row["status"], "draft")
        self.assertIn("Club Azul", row["body"])
        self.assertIn("solar panels", row["body"])
        self.assertIn("2025", row["body"])
        self.assertNotIn("{{", row["body"])

    def test_02_insufficient_evidence_fails_closed(self):
        with self.assertRaisesRegex(OllamaProviderError, "Insufficient verified research facts"):
            self.assist.generate_email(config={}, company={"name": "Club Azul"}, contact={}, facts={},
                                       tracking_url="", template=None)

    def test_03_ungrounded_number_in_generated_email_rejected(self):
        bad = {"subject": "Club Azul", "body": "Club Azul saved 9999 euros last year.",
               "personalization_fact_fields": [], "explanation": ""}
        self.server.handler_fn = lambda _p, _pl: (200, {"response": json.dumps(bad)})
        with self.assertRaisesRegex(OllamaProviderError, "unverified number"):
            self.assist.generate_email(config={}, company={"name": "Club Azul"}, contact={},
                                       facts={"Solar Installation": "2025 solar panels"},
                                       tracking_url="", template=None)

    def test_04_research_summary_separates_facts_inferences_and_gaps(self):
        summary = {
            "supported_facts": [{"fact": "Club Azul installed solar panels in 2025.", "source_urls": ["https://azul.example/news"]}],
            "inferences": [{"statement": "Potential interest in energy efficiency.", "based_on_sources": ["https://azul.example/news"]}],
            "unconfirmed_information": ["Exact course size"],
            "product_match_points": ["Energy cost reduction"],
            "icp_match_reason": "Golf facility with documented sustainability investment.",
            "evidence_gaps": ["Contact role not confirmed"],
        }
        self.server.handler_fn = lambda _p, _pl: (200, {"response": json.dumps(summary)})
        result = self.assist.summarize_research(
            company_name="Club Azul",
            research=[{"field_name": "Solar Installation", "value": "2025 solar panels", "status": "PROVIDED",
                       "sources": [{"url": "https://azul.example/news"}]}],
        )
        self.assertEqual(result["supported_facts"][0]["source_urls"], ["https://azul.example/news"])
        self.assertEqual(result["unconfirmed_information"], ["Exact course size"])
        self.assertFalse(result["authoritative_classification"])

    def test_05_research_summary_rejects_fabricated_source(self):
        bad = {"supported_facts": [{"fact": "Invented", "source_urls": ["https://fake.example"]}],
               "inferences": [], "unconfirmed_information": [], "product_match_points": [],
               "icp_match_reason": "", "evidence_gaps": []}
        self.server.handler_fn = lambda _p, _pl: (200, {"response": json.dumps(bad)})
        with self.assertRaisesRegex(OllamaProviderError, "fabricated source URL"):
            self.assist.summarize_research(
                company_name="Club Azul",
                research=[{"field_name": "Solar", "value": "2025", "status": "PROVIDED",
                           "sources": [{"url": "https://azul.example/news"}]}],
            )

    def test_06_no_research_material_fails_closed(self):
        with self.assertRaisesRegex(OllamaProviderError, "No research evidence available"):
            self.assist.summarize_research(company_name="Club Azul", research=[])

    def test_07_vendor_js_reply_gate_stays_authoritative(self):
        from app.reply import gate_message, rule_version
        self.assertEqual(self.engine.reply_gate, gate_message)
        self.assertEqual(rule_version(), "2026-08-04.7-human-reply-register")
        campaign = self._campaign()
        inbound = InboundMessage(message_id="msg-local-1", sender_email="sam@azul.example",
                                 subject="Re: test", body="Please send more information about pricing.",
                                 company_name="Club Azul")
        result = self.engine.process_inbound(campaign, inbound)
        self.assertTrue(result.get("status"))
        types = self.db.fetchone(
            "SELECT mt.details_json FROM message_types mt JOIN inbound_messages im ON im.id=mt.inbound_message_id WHERE im.campaign_id=?",
            (campaign,),
        )
        self.assertEqual(json.loads(types["details_json"])["version"], "2026-08-04.7-human-reply-register")
        helper_out = {"semantic_summary": "Asks for pricing.", "intent_explanation": "Interested in details.",
                      "non_authoritative_suggestion": "Follow up with catalog."}
        self.server.handler_fn = lambda _p, _pl: (200, {"response": json.dumps(helper_out)})
        helper = self.assist.summarize_reply(subject="Re: test", from_email="sam@azul.example", reply_text="Please send pricing.")
        self.assertFalse(helper["authoritative_classification"])
        self.assertNotIn("intent", helper)


if __name__ == "__main__":
    unittest.main()
