"""Stage 3.7-D: goal-aware ResultEvaluator quality classification."""
from __future__ import annotations

import unittest

from app.agent.budget import BudgetManager
from app.agent.evaluator import (QUALITY_FAILED, QUALITY_PARTIAL, QUALITY_REVIEW,
                                 QUALITY_SUCCESS, QUALITY_UNKNOWN, ResultEvaluator)
from app.agent.planner import AgentDecision


def finish(answer: str, stop_reason: str = "") -> AgentDecision:
    return AgentDecision(thought="done", action="finish", final_answer=answer, stop_reason=stop_reason)


def obs(tool: str, ok: bool = True, output=None, error_code: str | None = None,
        outcome_status: str = "OK") -> dict:
    return {"ok": ok, "tool_name": tool, "output": output if output is not None else {},
            "error_code": error_code, "outcome_status": outcome_status}


class GoalConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.ev = ResultEvaluator()
        self.budget = BudgetManager()

    def evaluate(self, goal: str, decision: AgentDecision, observations: list[dict], **kwargs):
        return self.ev.evaluate(decision=decision, observations=observations,
                                budget=self.budget, goal=goal, **kwargs)

    def test_01_empty_result_with_goal_is_not_success(self):
        ev = self.evaluate("research and verify Acme company facts",
                           finish("Acme fully researched and verified"),
                           [obs("get_campaign_status", True, {})])
        self.assertIn(ev.quality, {QUALITY_FAILED, QUALITY_REVIEW})
        self.assertIn("EMPTY_TOOL_RESULT", ev.reason_codes)
        self.assertIn("GOAL_NOT_DEMONSTRATED", ev.reason_codes)
        self.assertIn("VERIFICATION_EVIDENCE_MISSING", ev.reason_codes)
        self.assertTrue(ev.evidence)

    def test_02_goal_result_mismatch_is_failed(self):
        ev = self.evaluate("inspect campaign cmp-target status",
                           finish("cmp-target inspected"),
                           [obs("get_campaign_status", True, {"campaign": {"id": "cmp-other", "status": "DRAFTED"}})])
        self.assertEqual(ev.quality, QUALITY_FAILED)
        self.assertIn("GOAL_OUTPUT_MISMATCH", ev.reason_codes)

    def test_03_multi_step_partial_completion(self):
        ev = self.evaluate("research Acme and draft outreach emails",
                           finish("researched Acme; drafts not yet created"),
                           [obs("research_company", True, {"company": "Acme", "evidence_count": 3})])
        self.assertEqual(ev.quality, QUALITY_PARTIAL)
        self.assertIn("MULTI_STEP_PARTIAL", ev.reason_codes)
        self.assertIn("PARTIAL_GOAL_COVERAGE", ev.reason_codes)
        coverage = [e for e in ev.evidence if e["type"] == "goal_coverage"]
        self.assertTrue(coverage and "draft" in coverage[0]["missing"])

    def test_04_answer_claims_success_but_output_empty(self):
        ev = self.evaluate("verify Acme company facts",
                           finish("fully verified Acme facts"),
                           [obs("get_research_facts", True, {"Company Name": "Unknown"})])
        self.assertNotEqual(ev.quality, QUALITY_SUCCESS)
        self.assertIn("UNRESOLVED_KEY_FIELDS", ev.reason_codes)
        self.assertIn("ANSWER_EVIDENCE_CONFLICT", ev.reason_codes)

    def test_05_key_evidence_missing(self):
        ev = self.evaluate("research Acme company facts",
                           finish("researched Acme"),
                           [obs("research_company", True, {"company": "Acme", "evidence_count": 0})])
        self.assertEqual(ev.quality, QUALITY_REVIEW)
        self.assertIn("EVIDENCE_MISSING", ev.reason_codes)
        self.assertIn("VERIFICATION_EVIDENCE_MISSING", ev.reason_codes)

    def test_06_verification_required_without_verification_tool(self):
        ev = self.evaluate("verify company facts before drafting",
                           finish("verified"),
                           [obs("get_campaign_status", True, {"status": "TEST_READY"})])
        self.assertIn(ev.quality, {QUALITY_FAILED, QUALITY_REVIEW})
        self.assertIn("VERIFICATION_EVIDENCE_MISSING", ev.reason_codes)

    def test_07_tool_failed_but_model_claims_success(self):
        ev = self.evaluate("research Acme company facts",
                           finish("fully verified Acme"),
                           [obs("research_company", False, error_code="NOT_FOUND")])
        self.assertEqual(ev.quality, QUALITY_FAILED)
        self.assertIn("TOOL_FAILURE", ev.reason_codes)
        self.assertIn("ANSWER_EVIDENCE_CONFLICT", ev.reason_codes)

    def test_08_valid_partial_results_insufficient_for_all_goals(self):
        ev = self.evaluate("check ICP, research Acme and draft outreach emails",
                           finish("ICP checked and Acme researched; draft pending"),
                           [obs("check_icp", True, {"qualified": True, "status": "QUALIFIED"}),
                            obs("research_company", True, {"company": "Acme", "evidence_count": 2})])
        self.assertEqual(ev.quality, QUALITY_PARTIAL)
        self.assertIn("PARTIAL_GOAL_COVERAGE", ev.reason_codes)

    def test_09_clarification_required(self):
        d = AgentDecision(thought="need info", action="clarify",
                          clarification_question="Which campaign?", stop_reason="insufficient_information")
        ev = self.evaluate("draft campaign emails", d, [])
        self.assertEqual(ev.quality, QUALITY_REVIEW)
        self.assertIn("CLARIFICATION_REQUIRED", ev.reason_codes)
        self.assertIn("EVIDENCE_MISSING", ev.reason_codes)

    def test_10_interrupted_task_with_partial_progress(self):
        ev = self.evaluate("research Acme and draft emails",
                           finish("partial", stop_reason="budget_stopped"),
                           [obs("research_company", True, {"company": "Acme", "evidence_count": 2})])
        self.assertEqual(ev.quality, QUALITY_PARTIAL)
        self.assertIn("GOAL_INTERRUPTED", ev.reason_codes)

    def test_11_full_success_with_supporting_evidence(self):
        ev = self.evaluate("research Acme company facts and draft outreach emails",
                           finish("researched Acme with sources and drafted emails"),
                           [obs("research_company", True, {"company": "Acme", "evidence_count": 4}),
                            obs("generate_drafts", True, {"generated": 2})])
        self.assertEqual(ev.quality, QUALITY_SUCCESS)
        self.assertIn("GOAL_EVIDENCE_CONSISTENT", ev.reason_codes)
        self.assertTrue(any(e.get("method") == "deterministic_rule_mapping" for e in ev.evidence))

    def test_12_unknown_tool_result_stays_unknown(self):
        ev = self.evaluate("send test email",
                           finish("sent?"),
                           [obs("send_test_email", False, error_code="OUTCOME_UNKNOWN", outcome_status="UNKNOWN")])
        self.assertEqual(ev.quality, QUALITY_UNKNOWN)
        self.assertIn("TOOL_UNKNOWN_OUTCOME", ev.reason_codes)

    def test_13_legacy_empty_goal_backward_compatible(self):
        ev = self.evaluate("", finish("status checked"),
                           [obs("get_campaign_status", True, {})])
        self.assertEqual(ev.quality, QUALITY_SUCCESS)
        self.assertNotIn("EMPTY_TOOL_RESULT", ev.reason_codes)


if __name__ == "__main__":
    unittest.main()
