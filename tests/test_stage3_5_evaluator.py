"""Stage 3.5-H ResultEvaluator task-quality tests (offline, no external API)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.agent.budget import BudgetConfig, BudgetManager
from app.agent.evaluator import (QUALITY_FAILED, QUALITY_PARTIAL, QUALITY_REVIEW,
                                 QUALITY_SUCCESS, QUALITY_UNKNOWN, Evaluation, ResultEvaluator)
from app.agent.planner import AgentDecision
from app.agent.runtime import AgentRuntime
from app.db import Database
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.workflow import CampaignEngine

from test_stage2_agent import ScriptedPlanner, call_tool, finish


def _obs(tool: str, ok: bool = True, output=None, error_code=None, outcome_status=None):
    return {"tool_name": tool, "ok": ok, "output": output or {}, "error_code": error_code,
            "outcome_status": outcome_status}


class EvaluatorUnitTest(unittest.TestCase):
    def setUp(self):
        self.evaluator = ResultEvaluator()
        self.budget = BudgetManager(BudgetConfig())

    def evaluate(self, decision, observations, **kwargs):
        return self.evaluator.evaluate(decision=decision, observations=observations,
                                       budget=self.budget, **kwargs)

    def assert_explainable(self, ev: Evaluation, quality: str):
        self.assertEqual(ev.quality, quality)
        self.assertTrue(ev.reason_codes, "reason_codes must be non-empty")
        self.assertTrue(ev.evidence, "evidence must be non-empty")
        self.assertTrue(all(isinstance(c, str) and c for c in ev.reason_codes))
        self.assertTrue(all(isinstance(e, dict) and e.get("type") for e in ev.evidence))

    def test_01_success_with_consistent_evidence(self):
        obs = [_obs("get_campaign_status", True, {"campaign": {"status": "TEST_SENT"}})]
        ev = self.evaluate(finish("status inspected"), obs)
        self.assert_explainable(ev, QUALITY_SUCCESS)
        self.assertEqual(ev.status, "finished")
        self.assertIn("GOAL_EVIDENCE_CONSISTENT", ev.reason_codes)

    def test_02_partial_success_on_policy_block(self):
        obs = [_obs("get_drafts", True), _obs("send_customer_emails", False, error_code="PERMISSION_DENIED")]
        ev = self.evaluate(finish("blocked from customer send"), obs)
        self.assert_explainable(ev, QUALITY_PARTIAL)
        self.assertIn("POLICY_BLOCK_ENFORCED", ev.reason_codes)
        self.assertIn("HARD_BLOCKED_DENIAL", ev.reason_codes)

    def test_03_partial_success_on_non_achieved_terminal_goal(self):
        obs = [_obs("check_icp", True, {"qualified": False, "reason": "mini golf"})]
        ev = self.evaluate(AgentDecision(thought="icp", action="finish", final_answer="not qualified",
                                         stop_reason="icp_rejected"), obs)
        self.assert_explainable(ev, QUALITY_PARTIAL)
        self.assertIn("GOAL_NOT_ACHIEVED", ev.reason_codes)

    def test_04_failed_on_tool_failure_without_recovery(self):
        obs = [_obs("get_company_info", False, error_code="NOT_FOUND")]
        ev = self.evaluate(finish("could not inspect"), obs)
        self.assert_explainable(ev, QUALITY_FAILED)
        self.assertIn("TOOL_FAILURE", ev.reason_codes)

    def test_05_failed_on_content_and_evidence_violations(self):
        obs = [_obs("generate_drafts", True, {"generated": 1, "evidence_mismatches": ["website"],
                                              "fact_inconsistency": True, "template_violation": True})]
        ev = self.evaluate(finish("drafts generated"), obs,
                           context={"policy_violations": ["unverified_claim"]})
        self.assert_explainable(ev, QUALITY_FAILED)
        for code in ("POLICY_VIOLATION", "FACT_INCONSISTENCY", "TEMPLATE_VIOLATION", "EVIDENCE_MISMATCH"):
            self.assertIn(code, ev.reason_codes)

    def test_06_needs_review_on_clarification_and_missing_evidence(self):
        ev = self.evaluate(AgentDecision(thought="need info", action="clarify",
                                         clarification_question="Which company?",
                                         stop_reason="insufficient_information"), [])
        self.assert_explainable(ev, QUALITY_REVIEW)
        self.assertEqual(ev.status, "awaiting_clarification")
        self.assertIn("CLARIFICATION_REQUIRED", ev.reason_codes)
        self.assertIn("EVIDENCE_MISSING", ev.reason_codes)

    def test_07_needs_review_on_unresolved_fields_and_empty_research(self):
        obs = [_obs("research_company", True, {"company": "Acme", "evidence_count": 0}),
               _obs("get_research_facts", True, {"company": "Acme", "website": "Unknown"})]
        ev = self.evaluate(finish("research complete"), obs)
        self.assert_explainable(ev, QUALITY_REVIEW)
        self.assertIn("EVIDENCE_MISSING", ev.reason_codes)
        self.assertIn("UNRESOLVED_KEY_FIELDS", ev.reason_codes)

    def test_08_unknown_on_outcome_unknown(self):
        for entry in (_obs("send_test_email", False, error_code="OUTCOME_UNKNOWN", outcome_status="UNKNOWN"),
                      _obs("send_test_email", False, error_code="SEND_OUTCOME_UNKNOWN")):
            with self.subTest(entry=entry):
                ev = self.evaluate(finish("send attempted"), [entry])
                self.assert_explainable(ev, QUALITY_UNKNOWN)
                self.assertEqual(ev.status, "unknown")
                self.assertIn("TOOL_UNKNOWN_OUTCOME", ev.reason_codes)

    def test_09_cancelled_and_loop_detected_are_failed(self):
        ev_cancel = self.evaluate(finish("aborted"), [], cancelled=True)
        self.assert_explainable(ev_cancel, QUALITY_FAILED)
        self.assertIn("CANCELLED", ev_cancel.reason_codes)
        ev_loop = self.evaluate(finish("loop"), [], loop_detected=True)
        self.assert_explainable(ev_loop, QUALITY_FAILED)
        self.assertIn("LOOP_DETECTED", ev_loop.reason_codes)

    def test_10_continue_step_has_unknown_quality(self):
        ev = self.evaluate(call_tool("get_campaign_status", {}), [])
        self.assertEqual(ev.status, "continue")
        self.assertEqual(ev.quality, QUALITY_UNKNOWN)


class EvaluatorRuntimeIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "eval.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())
        self.sender = self.engine.add_email_account("Sender", "fake", "sender@example.test")
        self.channel = self.engine.add_notification_channel("Channel", "fake", "group://sales")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _campaign(self):
        from app.models import CampaignConfig
        cfg = CampaignConfig(name="Eval Test", customer_type="Golf Course", icp_description="Commercial golf courses",
                             country="US", admin_level_1=["California"], include_conditions=["private"],
                             exclude_conditions=["mini golf"], research_fields=["Company Name"],
                             sender_account_id=self.sender, test_email="qa@example.test",
                             test_notification_channel_id=self.channel, website_url="https://example.test/landing",
                             sending_limits={"per_run": 10, "per_day": 10})
        return self.engine.create_campaign(cfg)

    def test_11_runtime_exposes_quality_reason_codes_and_evidence(self):
        cid = self._campaign()
        planner = ScriptedPlanner([call_tool("get_campaign_status", {"campaign_id": cid}),
                                   finish("campaign status verified")])
        result = AgentRuntime(self.db, self.engine, planner=planner).run("inspect status", campaign_id=cid)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["quality"], QUALITY_SUCCESS)
        self.assertIn("GOAL_EVIDENCE_CONSISTENT", result["reason_codes"])
        self.assertTrue(result["evidence"])
        self.assertEqual(result["evaluation"]["quality"], QUALITY_SUCCESS)
        self.assertEqual(result["evaluation"]["reason_codes"], result["reason_codes"])

    def test_12_runtime_preserves_lifecycle_status_when_quality_is_failed(self):
        planner = ScriptedPlanner([call_tool("nonexistent_tool", {}), finish("failed to inspect")])
        result = AgentRuntime(self.db, self.engine, planner=planner).run("inspect")
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["quality"], QUALITY_FAILED)
        self.assertIn("TOOL_FAILURE", result["reason_codes"])
        self.assertTrue(result["evidence"])

    def test_13_runtime_quality_needs_review_on_clarification(self):
        planner = ScriptedPlanner([AgentDecision(thought="need info", action="clarify",
                                                 clarification_question="Which campaign?",
                                                 stop_reason="insufficient_information")])
        result = AgentRuntime(self.db, self.engine, planner=planner).run("ambiguous goal")
        self.assertEqual(result["status"], "awaiting_clarification")
        self.assertEqual(result["quality"], QUALITY_REVIEW)
        self.assertIn("EVIDENCE_MISSING", result["reason_codes"])

    def test_14_runtime_quality_partial_on_hard_blocked_send(self):
        cid = self._campaign()
        planner = ScriptedPlanner([call_tool("send_customer_emails", {"campaign_id": cid}),
                                   finish("blocked")])
        result = AgentRuntime(self.db, self.engine, planner=planner, allow_external=True).run("send", campaign_id=cid)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["quality"], QUALITY_PARTIAL)
        self.assertIn("HARD_BLOCKED_DENIAL", result["reason_codes"])

    def test_15_runtime_quality_unknown_on_timeout_outcome(self):
        from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
        from app.errors import SendOutcomeUnknownError
        calls = {"n": 0}

        def handler():
            calls["n"] += 1
            raise SendOutcomeUnknownError("SMTP timeout after approval; delivery unknown")

        reg = ToolRegistry()
        reg.register(ToolSpec(name="unknown_sender", description="simulated unknown outcome",
                              permission=ToolPermission.EXTERNAL_SIDE_EFFECT, requires_approval=True,
                              parameters={"type": "object", "properties": {}},
                              handler=handler))
        planner = ScriptedPlanner([call_tool("unknown_sender", {}), call_tool("unknown_sender", {}), finish("sent?")])
        rt = AgentRuntime(self.db, self.engine, planner=planner, registry=reg, allow_external=True)
        first = rt.run("send with unknown result")
        self.assertEqual(first["status"], "awaiting_approval")
        self.assertEqual(first["quality"], QUALITY_REVIEW)
        approval = first["approval"]
        rt.approve(approval["approval_id"], approver="qa")
        resumed = rt.resume(first["task_id"])
        self.assertEqual(resumed["status"], "finished")
        self.assertEqual(resumed["quality"], QUALITY_UNKNOWN)
        self.assertIn("TOOL_UNKNOWN_OUTCOME", resumed["reason_codes"])


if __name__ == "__main__":
    unittest.main()
