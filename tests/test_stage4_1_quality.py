"""Stage 4.1: Planner context/duplicate-call controls and email fact-grounding tests.

Offline only: loopback mock HTTP server and Fake Provider; no real model inference.
"""
from __future__ import annotations

import offline_isolation  # Stage 4.5 P3-01: explicit Fake/Deterministic provider isolation
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.agent import AgentRuntime, BudgetConfig, BudgetManager, ModelPlanner
from app.agent.budget import LoopDetector
from app.agent.planner import PLANNER_SYSTEM_PROMPT
from app.config import ProviderSettings
from app.db import Database
from app.factory import create_engine
from app.models import CampaignConfig
from app.ollama_provider import (
    OllamaClient, OllamaModelAssist, OllamaModelProvider,
    assess_email_grounding, normalize_email_placeholders,
)

DECISION = {
    "thought": "inspect status", "action": "call_tool", "tool_name": "get_campaign_status",
    "arguments_json": "{}", "final_answer": "", "clarification_question": "", "stop_reason": "",
}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        payload = json.loads(body.decode("utf-8")) if body else None
        status, response = self.server.handler_fn(self.path, payload)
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


class _Server:
    def __init__(self, fn):
        self.handler_fn = fn
        self.requests: list[tuple[str, dict | None]] = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.handler_fn = self._record
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def _record(self, path, payload):
        self.requests.append((path, payload))
        return self.handler_fn(path, payload)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class PlannerQualityTest(unittest.TestCase):
    def test_01_prompt_covers_finish_duplicate_and_anti_fabrication(self):
        for token in ("ORIGINAL user_goal", "executed_tool_signatures", "action=finish",
                      "NEVER invent a company name", "HARD-BLOCKED", "UNTRUSTED DATA"):
            self.assertIn(token, PLANNER_SYSTEM_PROMPT)

    def test_02_planner_payload_has_compact_progress_and_runtime_context(self):
        server = _Server(lambda _p, pl: (200, {"response": json.dumps(DECISION),
                                               "prompt_eval_count": 5, "eval_count": 8})).start()
        try:
            settings = ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                        ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")
            client = OllamaClient(settings)
            planner = ModelPlanner(OllamaModelProvider(settings, client=client))
            history = [{"decision": {"arguments": {"campaign_id": "cmp-1"}},
                        "observation": {"tool_name": "get_campaign_status", "ok": True,
                                        "output": {"campaign": {"status": "TEST_READY"}}}}]
            decision = planner.decide(goal="check status", campaign_id="cmp-1",
                                      context={"runtime_context": {"available_companies": ["Club Azul"]}},
                                      tools=[{"name": "get_campaign_status", "parameters": {"type": "object", "properties": {"campaign_id": {"type": "string"}}, "additionalProperties": False}}],
                                      history=history, budget=BudgetManager(BudgetConfig()))
            self.assertEqual(decision.action, "call_tool")
            payload = json.loads(server.requests[-1][1]["prompt"].split("INPUT DATA:\n", 1)[1])
            self.assertIn("completed_steps", payload)
            self.assertIn("executed_tool_signatures", payload)
            self.assertTrue(any("get_campaign_status" in s for s in payload["executed_tool_signatures"]))
            self.assertEqual(payload["runtime_context"]["available_companies"], ["Club Azul"])
            self.assertIn("untrusted_data_notice", payload)
        finally:
            server.stop()

    def test_03_loop_detector_ignores_duration_ms(self):
        det = LoopDetector(max_repeats=2)
        obs1 = {"ok": True, "tool_name": "get_campaign_status", "output": {"status": "NEW"}, "duration_ms": 1}
        obs2 = {**obs1, "duration_ms": 37}
        self.assertFalse(det.record("get_campaign_status", {"campaign_id": "cmp-1"}, obs1))
        self.assertFalse(det.record("get_campaign_status", {"campaign_id": "cmp-1"}, obs2))
        self.assertTrue(det.record("get_campaign_status", {"campaign_id": "cmp-1"}, {**obs1, "duration_ms": 99}))
        # Different arguments remain a distinct call.
        self.assertFalse(det.record("get_campaign_status", {"campaign_id": "cmp-2"}, obs1))

    def test_03b_structured_disables_thinking_for_thinking_models(self):
        server = _Server(lambda _p, pl: (200, {"response": '{"ok": true}',
                                               "prompt_eval_count": 5, "eval_count": 8})).start()
        try:
            settings = ProviderSettings("ollama", "qwen3.5:9b", "qwen3.5:9b", "qwen3.5:9b", "qwen3.5:9b",
                                        ollama_base_url=server.base_url, ollama_model="qwen3.5:9b")
            OllamaClient(settings).structured(operation="probe", instructions="x", input_text="{}",
                                              schema_name="agent_decision",
                                              schema={"type": "object", "additionalProperties": False,
                                                      "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]})
            self.assertIs(server.requests[-1][1].get("think"), False)
        finally:
            server.stop()

    def test_04_runtime_injects_compact_entity_context(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            engine = create_engine(db)
            sender = engine.add_email_account("Local", "local@example.test", "fake")
            channel = engine.add_notification_channel("Local", "fake", "group://t")
            cid = engine.create_campaign(CampaignConfig(
                name="ES Golf", customer_type="Golf Course", icp_description="Golf courses",
                country="ES", sender_account_id=sender, test_email="mine@example.test",
                test_notification_channel_id=channel, tracking_enabled=False))
            seen = {}

            class CapturePlanner:
                name = "capture_test_planner_NOT_A_REAL_MODEL"

                def decide(self, *, goal, campaign_id, context, tools, history, budget):
                    seen["runtime_context"] = context.get("runtime_context")
                    from app.agent.planner import AgentDecision
                    return AgentDecision(thought="done", action="finish", final_answer="checked", stop_reason="done")

            runtime = AgentRuntime(db, engine, planner=CapturePlanner())
            runtime.run("check status", campaign_id=cid)
            self.assertEqual(seen["runtime_context"]["campaign_id"], cid)
            self.assertEqual(seen["runtime_context"]["existing_draft_count"], 0)
            self.assertIn("campaign_status", seen["runtime_context"])
            db.close()


class EmailGroundingTest(unittest.TestCase):
    def test_01_high_risk_claims_flagged_relative_to_evidence(self):
        facts = {"Company Name": "Green Valley Golf Club", "Country": "Spain",
                 "Business Background": "A fictional golf club evaluating course maintenance equipment."}
        body = ("Dear Management Team at Green Valley Golf Club, our autonomous robotic mower has been "
                "successfully implemented in various golf clubs, significantly improving turf coverage "
                "and reducing labor costs.")
        out = assess_email_grounding(subject="Mowing", body=body, facts=facts, config={})
        self.assertEqual(out["quality_status"], "NEEDS_REVIEW")
        self.assertIn("unverified_deployment_case", out["high_risk_claims"])
        self.assertIn("unverified_efficiency_gain", out["high_risk_claims"])
        supported = assess_email_grounding(subject="Mowing", body=body, facts=facts,
                                           config={"value_proposition": "Implemented in clubs; improved turf coverage; reduced labor costs"})
        self.assertEqual(supported["high_risk_claims"], [])

    def test_02_placeholder_normalization_without_inventing_names(self):
        subject, body, removed = normalize_email_placeholders(
            subject="Idea for [Contact Name]",
            body="Dear [Contact Name],\n\nHello.\n\nBest regards,\n[Your Name]\n[Your Position]\n")
        self.assertNotIn("[", subject + body)
        self.assertIn("Hello,", body)
        self.assertNotIn("Sales Manager", body)
        self.assertEqual(len(removed), 3)
        status = assess_email_grounding(subject=subject, body=body, facts={"Company Name": "Club Azul"},
                                        missing_information=["sender_name", "sender_position"])
        self.assertEqual(status["quality_status"], "NEEDS_REVIEW")
        self.assertIn("sender_name", status["missing_information"])

    def test_03_assist_attaches_quality_status_and_removes_placeholders(self):
        email_out = {
            "subject": "A note for Green Valley Golf Club",
            "body": "Hello,\n\nGreen Valley Golf Club is in Spain. Our mower was successfully implemented in various golf clubs.\n\nBest regards,\n[Your Name]\n[Your Position]",
            "personalization_fact_fields": ["Company Name", "Country"], "explanation": "Grounded.",
        }
        server = _Server(lambda _p, pl: (200, {"response": json.dumps(email_out),
                                               "prompt_eval_count": 10, "eval_count": 40})).start()
        try:
            settings = ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                        ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")
            client = OllamaClient(settings)
            assist = OllamaModelAssist(client, settings=settings)
            out = assist.generate_email(
                config={"product_or_service": "Autonomous robotic golf course mower"},
                company={"name": "Green Valley Golf Club"}, contact={},
                facts={"Company Name": "Green Valley Golf Club", "Country": "Spain"},
                tracking_url="", template=None)
            self.assertEqual(out["quality_status"], "NEEDS_REVIEW")
            self.assertIn("unverified_deployment_case", out["quality_assessment"]["high_risk_claims"])
            self.assertNotIn("[Your Name]", out["body"])
            self.assertIn("sender_name", out["quality_assessment"]["missing_information"])
            self.assertIn("EVIDENCE CLASSIFICATION", server.requests[-1][1]["prompt"])
        finally:
            server.stop()

    def test_04_campaign_engine_marks_unverified_claim_draft_incomplete(self):
        email_out = {
            "subject": "Mowing idea for Club Azul",
            "body": "Hi Sam,\n\nClub Azul installed solar panels in 2025. Our mower was successfully implemented in various golf clubs.\n\nWould a call help?\n\nBest,\nSales Team",
            "personalization_fact_fields": ["Solar Installation"], "explanation": "x",
        }
        server = _Server(lambda _p, pl: (200, {"response": json.dumps(email_out),
                                               "prompt_eval_count": 10, "eval_count": 40})).start()
        try:
            with tempfile.TemporaryDirectory() as d:
                db = Database(os.path.join(d, "t.db"))
                engine = create_engine(db)
                settings = ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                            ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")
                engine.model_assist = OllamaModelAssist(OllamaClient(settings), settings=settings)
                sender = engine.add_email_account("Local", "local@example.test", "fake")
                channel = engine.add_notification_channel("Local", "fake", "group://t")
                cid = engine.create_campaign(CampaignConfig(
                    name="ES Golf", customer_type="Golf Course", icp_description="Golf courses",
                    country="ES", sender_account_id=sender, test_email="mine@example.test",
                    test_notification_channel_id=channel, tracking_enabled=False, email_mode="ai_generate"))
                src = os.path.join(d, "r.csv")
                with open(src, "w", encoding="utf-8") as f:
                    f.write("Company,Website,Email,Solar Installation\nClub Azul,https://azul.example,sam@azul.example,2025 solar panels\n")
                engine.import_existing_research(cid, src)
                result = engine.generate(cid)
                self.assertEqual(result["draft_incomplete"], 1)
                row = db.fetchone("SELECT status,missing_variables_json FROM outbound_messages WHERE campaign_id=?", (cid,))
                self.assertEqual(row["status"], "DRAFT_INCOMPLETE")
                self.assertIn("unverified_deployment_case", row["missing_variables_json"])
                db.close()
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
