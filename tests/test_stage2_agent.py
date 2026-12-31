"""Stage 2D/2E Autonomous Agent runtime contract tests (offline, no external API)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from app.agent.budget import BudgetConfig, BudgetManager, LoopDetector
from app.agent.evaluator import ResultEvaluator
from app.agent.executor import Executor
from app.agent.planner import AgentDecision, DeterministicTestPlanner, ModelPlanner, PLANNER_SYSTEM_PROMPT
from app.agent.policy import HARD_BLOCKED_TOOLS, PolicyGuard
from app.agent.runtime import AgentRuntime
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolResult, ToolSpec
from app.db import Database
from app.errors import PermissionDeniedError, ValidationError
from app.model_provider import AGENT_DECISION_SCHEMA, ScriptedModelProvider
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.workflow import CampaignEngine

ROOT = Path(__file__).resolve().parents[1]


class ScriptedPlanner:
    """Explicitly a test double: queued decisions, records all planner inputs."""

    name = "scripted_contract_test_planner_NOT_A_REAL_MODEL"

    def __init__(self, decisions: list[AgentDecision]):
        self.decisions = list(decisions)
        self.calls: list[dict[str, Any]] = []

    def decide(self, *, goal, campaign_id, context, tools, history, budget) -> AgentDecision:
        self.calls.append({
            "goal": goal, "campaign_id": campaign_id, "context": dict(context),
            "tools": [t["name"] for t in tools], "history": list(history),
            "remaining": budget.remaining(),
        })
        if not self.decisions:
            return AgentDecision(thought="Queue exhausted", action="finish", final_answer="No more decisions", stop_reason="queue_exhausted")
        return self.decisions.pop(0)


def call_tool(name: str, arguments: dict[str, Any] | None = None, thought: str = "decided") -> AgentDecision:
    return AgentDecision(thought=thought, action="call_tool", tool_name=name, arguments=arguments or {})


def finish(answer: str = "done", stop_reason: str = "goal_complete") -> AgentDecision:
    return AgentDecision(thought="completed", action="finish", final_answer=answer, stop_reason=stop_reason)


class Stage2AgentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "agent.sqlite3")
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())
        self.sender = self.engine.add_email_account("Sender", "fake", "sender@example.test")
        self.channel = self.engine.add_notification_channel("Channel", "fake", "group://sales")
        self.cid = None

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def config(self, **changes):
        base = dict(name="Agent Test", customer_type="Golf Course", icp_description="Commercial golf courses",
                    country="US", admin_level_1=["California"], include_conditions=["private"],
                    exclude_conditions=["mini golf"], research_fields=["Company Name", "Official Website"],
                    sender_account_id=self.sender, test_email="qa@example.test",
                    test_notification_channel_id=self.channel, website_url="https://example.test/landing",
                    sending_limits={"per_run": 10, "per_day": 10})
        base.update(changes)
        from app.models import CampaignConfig
        return CampaignConfig(**base)

    def runtime(self, planner, **kwargs) -> AgentRuntime:
        return AgentRuntime(self.db, self.engine, planner=planner, **kwargs)

    def _ready_campaign(self):
        if self.cid is None:
            self.cid = self.engine.create_campaign(self.config())
            self.engine.discover(self.cid)
            self.engine.research_campaign(self.cid)
            self.engine.research_contacts(self.cid)
            self.engine.generate(self.cid)
            self.engine.send_test(self.cid)
        return self.cid

    # ----- D1/D2/D6: registry & permissions -----
    def test_01_default_registry_permissions_and_schema(self):
        reg = AgentRuntime.build_default_registry(self.engine)
        names = reg.names()
        self.assertEqual(len(names), 17)
        self.assertEqual(len(set(names)), 17)
        specs = reg.describe_for_planner()
        self.assertEqual(len(specs), 17)
        levels = {s["permission"] for s in specs}
        self.assertEqual(levels, {p.value for p in ToolPermission})
        self.assertIn("send_customer_emails", names)
        self.assertEqual(HARD_BLOCKED_TOOLS - set(names), {"bulk_outreach"})  # reserved guard for any future bulk tool
        for spec in specs:
            self.assertEqual(spec["parameters"]["type"], "object")
            for key, child in spec["parameters"]["properties"].items():
                self.assertIn("type", child, f"{spec['name']}.{key}")
        self.assertTrue(reg.get("get_campaign_status").permission == ToolPermission.READ_ONLY)
        self.assertTrue(reg.get("send_test_email").requires_approval)
        self.assertTrue(reg.get("send_customer_emails").requires_approval)

    def test_02_dynamic_tool_selection_and_order_depends_on_goal(self):
        cid = self._ready_campaign()
        p1 = ScriptedPlanner([call_tool("get_campaign_status", {"campaign_id": cid}), finish("status read")])
        r1 = self.runtime(p1).run("查看当前活动状态", campaign_id=cid)
        self.assertEqual(r1["status"], "finished")
        self.assertEqual([c["tool_name"] for c in self.runtime(p1).state.get_tool_calls(r1["task_id"])], ["get_campaign_status"])
        p2 = ScriptedPlanner([call_tool("get_drafts", {"campaign_id": cid}), call_tool("get_analytics", {"campaign_id": cid}), finish("drafts and analytics read")])
        r2 = self.runtime(p2).run("检查草稿与效果数据", campaign_id=cid)
        self.assertEqual(r2["status"], "finished")
        calls = self.runtime(p2).state.get_tool_calls(r2["task_id"])
        self.assertEqual([c["tool_name"] for c in calls], ["get_drafts", "get_analytics"])
        self.assertNotEqual([c["tool_name"] for c in calls], ["get_campaign_status"])
        # Planner receives live tool descriptions and growing observation history.
        self.assertEqual(len(p2.calls[0]["tools"]), 17)
        self.assertEqual(len(p2.calls[0]["history"]), 0)
        self.assertEqual(p2.calls[1]["history"][0]["observation"]["tool_name"], "get_drafts")
        self.assertTrue(p2.calls[1]["history"][0]["observation"]["ok"])

    def test_03_observations_feedback_into_next_decision(self):
        cid = self._ready_campaign()
        seen = {}

        class FeedbackPlanner:
            name = "feedback_test_planner_NOT_A_REAL_MODEL"

            def decide(self, *, goal, campaign_id, context, tools, history, budget):
                if not history:
                    return call_tool("get_campaign_status", {"campaign_id": cid})
                obs = history[-1]["observation"]
                seen["status"] = ((obs["output"] or {}).get("campaign") or {}).get("status")
                return finish(f"observed status={seen['status']}")

        result = self.runtime(FeedbackPlanner()).run("read status then decide", campaign_id=cid)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(seen["status"], "AWAITING_APPROVAL")
        self.assertIn("AWAITING_APPROVAL", result["answer"])

    def test_04_model_planner_uses_provider_and_strict_schema(self):
        provider = ScriptedModelProvider([
            {"thought": "inspect", "action": "call_tool", "tool_name": "get_campaign_status",
             "arguments_json": json.dumps({"campaign_id": "cmp-x"}), "final_answer": "",
             "clarification_question": "", "stop_reason": ""},
            {"thought": "unknown tool", "action": "call_tool", "tool_name": "not_a_tool",
             "arguments_json": "{}", "final_answer": "", "clarification_question": "", "stop_reason": ""},
            {"thought": "done", "action": "finish", "tool_name": "", "arguments_json": "",
             "final_answer": "completed", "clarification_question": "", "stop_reason": ""},
        ])
        planner = ModelPlanner(provider)
        budget = BudgetManager(BudgetConfig(max_steps=10))
        d1 = planner.decide(goal="status", campaign_id="cmp-x", context={}, tools=AgentRuntime.build_default_registry(self.engine).describe_for_planner(), history=[], budget=budget)
        self.assertEqual(d1.action, "call_tool")
        self.assertEqual(d1.tool_name, "get_campaign_status")
        d2 = planner.decide(goal="status", campaign_id="cmp-x", context={}, tools=[{"name": "get_campaign_status"}], history=[], budget=budget)
        self.assertEqual(d2.action, "clarify")
        self.assertEqual(d2.stop_reason, "unavailable_tool")
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(provider.calls[0]["schema_name"], "agent_decision")
        self.assertEqual(provider.calls[0]["schema"], AGENT_DECISION_SCHEMA)
        self.assertIn("UNTRUSTED DATA", PLANNER_SYSTEM_PROMPT)
        self.assertIn("untrusted_data_notice", provider.calls[0]["input_text"])
        self.assertIn("available_tools", provider.calls[0]["input_text"])

    # ----- D3/D4: failure recovery, replanning, budgets, loops -----
    def test_05_tool_failure_triggers_replan(self):
        cid = self._ready_campaign()
        planner = ScriptedPlanner([
            call_tool("get_company_info", {"campaign_id": cid, "company": "Nonexistent Resort"}),
            call_tool("get_campaign_status", {"campaign_id": cid}),
            finish("recovered via fallback"),
        ])
        budget = BudgetConfig(max_steps=6, max_tool_calls=4)
        result = self.runtime(planner, budget_config=budget).run("inspect company", campaign_id=cid)
        self.assertEqual(result["status"], "finished")
        calls = self.runtime(planner).state.get_tool_calls(result["task_id"])
        self.assertEqual(calls[0]["status"], "failed")
        self.assertEqual(calls[1]["status"], "ok")
        self.assertEqual(planner.calls[2]["history"][0]["observation"]["ok"], False)
        self.assertIsNotNone(planner.calls[2]["history"][0]["observation"]["error_code"])

    def test_06_budget_max_steps_stops_unbounded_loop(self):
        cid = self._ready_campaign()
        planner = ScriptedPlanner([call_tool("get_campaign_status", {"campaign_id": cid}) for _ in range(10)])
        result = self.runtime(planner, budget_config=BudgetConfig(max_steps=2)).run("loop forever", campaign_id=cid)
        self.assertEqual(result["status"], "budget_stopped")
        self.assertEqual(result["budget"]["used_steps"], 2)
        self.assertLessEqual(result["trace"]["tool_calls"], 2)

    def test_07_loop_detector_stops_identical_observation(self):
        reg = ToolRegistry()
        reg.register(ToolSpec(name="same_tool", description="constant", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {}}, handler=lambda: {"value": 1}))
        planner = ScriptedPlanner([call_tool("same_tool", {}) for _ in range(8)])
        policy = PolicyGuard(self.db)
        result = AgentRuntime(self.db, self.engine, planner=planner, registry=reg, policy=policy,
                              budget_config=BudgetConfig(max_steps=12)).run("repeat")
        self.assertEqual(result["status"], "budget_stopped")
        self.assertEqual(result["error_code"], "LOOP_DETECTED")
        self.assertTrue(LoopDetector().record("x", {}, {"a": 1}) is False)
        det = LoopDetector(max_repeats=2)
        self.assertFalse(det.record("t", {}, {"same": True}))
        self.assertFalse(det.record("t", {}, {"same": True}))
        self.assertTrue(det.record("t", {}, {"same": True}))

    # ----- D5/D6: policy, approval, trace, resume -----
    def test_08_hard_blocked_customer_send_denied(self):
        cid = self._ready_campaign()
        calls = []
        original_start = self.engine.start
        self.engine.start = lambda *a, **kw: calls.append((a, kw)) or {"sent": 999}
        try:
            planner = ScriptedPlanner([call_tool("send_customer_emails", {"campaign_id": cid}), finish("blocked")])
            result = self.runtime(planner, allow_external=True).run("send to customers", campaign_id=cid)
        finally:
            self.engine.start = original_start
        self.assertEqual(result["status"], "finished")
        self.assertEqual(calls, [])
        trace = self.runtime(planner).trace(result["task_id"])
        self.assertEqual(trace["tool_calls"][0]["error_code"], "PERMISSION_DENIED")
        self.assertEqual(trace["tool_calls"][0]["status"], "failed")
        self.assertEqual(self.runtime(planner).state.get_approvals(result["task_id"]), [])

    def test_09_allowed_tools_whitelist_denied(self):
        cid = self._ready_campaign()
        planner = ScriptedPlanner([call_tool("get_drafts", {"campaign_id": cid}), finish("done")])
        result = self.runtime(planner, allowed_tools={"get_campaign_status"}).run("read drafts", campaign_id=cid)
        self.assertEqual(result["status"], "finished")
        trace = self.runtime(planner).trace(result["task_id"])
        self.assertEqual(trace["tool_calls"][0]["error_code"], "PERMISSION_DENIED")
        with self.assertRaises(PermissionDeniedError):
            PolicyGuard(self.db, allowed_tools={"get_campaign_status"}).authorize(
                AgentRuntime.build_default_registry(self.engine).get("get_drafts"), {}, task_id="t")

    def test_10_approval_flow_then_resume_executes_external_tool(self):
        cid = self._ready_campaign()
        args = {"campaign_id": cid, "event_type": "agent_check", "message": "approval gate test"}
        planner = ScriptedPlanner([
            call_tool("notify_feishu", args),
            call_tool("notify_feishu", args),
            finish("notification sent after approval"),
        ])
        rt = self.runtime(planner, allow_external=True)
        first = rt.run("send test notification", campaign_id=cid)
        self.assertEqual(first["status"], "awaiting_approval")
        approval = first["approval"]
        self.assertEqual(approval["tool_name"], "notify_feishu")
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(self.runtime(planner).state.get_approvals(first["task_id"])[0]["status"], "pending")
        rt.approve(approval["approval_id"], approver="qa-operator")
        resumed = rt.resume(first["task_id"])
        self.assertEqual(resumed["status"], "finished")
        trace = rt.trace(first["task_id"])
        self.assertEqual(trace["approvals"][0]["status"], "consumed")
        self.assertEqual(trace["approvals"][0]["approver"], "qa-operator")
        self.assertIsNotNone(trace["approvals"][0]["consumed_at"])
        self.assertEqual([c["tool_name"] for c in trace["tool_calls"]], ["notify_feishu", "notify_feishu"])
        self.assertEqual(trace["tool_calls"][0]["status"], "failed")
        self.assertEqual(trace["tool_calls"][1]["status"], "ok")

    def test_11_resume_after_budget_stop_continues_with_monotonic_steps(self):
        cid = self._ready_campaign()
        planner = ScriptedPlanner([
            call_tool("get_campaign_status", {"campaign_id": cid}),
            call_tool("get_drafts", {"campaign_id": cid}),
            call_tool("get_analytics", {"campaign_id": cid}),
            finish("all three inspected"),
        ])
        rt1 = self.runtime(planner, budget_config=BudgetConfig(max_steps=2))
        first = rt1.run("inspect three views", campaign_id=cid)
        self.assertEqual(first["status"], "budget_stopped")
        self.assertEqual(first["budget"]["used_steps"], 2)
        rt2 = self.runtime(planner, budget_config=BudgetConfig(max_steps=8))
        second = rt2.resume(first["task_id"], budget_config=BudgetConfig(max_steps=8))
        self.assertEqual(second["status"], "finished")
        trace = rt2.trace(first["task_id"])
        step_numbers = [s["step_no"] for s in trace["steps"]]
        self.assertEqual(step_numbers, sorted(set(step_numbers)))
        self.assertEqual(len([c for c in trace["tool_calls"] if c["status"] == "ok"]), 3)

    def test_12_cancel_task(self):
        cid = self._ready_campaign()
        planner = ScriptedPlanner([call_tool("get_campaign_status", {"campaign_id": cid}) for _ in range(5)])
        result = self.runtime(planner).run("cancel me", campaign_id=cid, cancel_check=lambda: True)
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(result["ok"])

    def test_13_trace_persistence_all_tables(self):
        cid = self._ready_campaign()
        planner = ScriptedPlanner([call_tool("get_campaign_status", {"campaign_id": cid}), finish("ok")])
        rt = self.runtime(planner, allow_external=True)
        result = rt.run("trace check", campaign_id=cid)
        for table, key in (("agent_tasks", "id"), ("agent_steps", "task_id"), ("agent_tool_calls", "task_id"), ("agent_budgets", "task_id")):
            self.assertGreater(self.db.fetchone(f"SELECT COUNT(*) n FROM {table} WHERE {key}=?", (result["task_id"],))["n"], 0)
        trace = rt.trace(result["task_id"])
        self.assertEqual(trace["planner"], planner.name)
        self.assertEqual(trace["tool_calls"][0]["tool_name"], "get_campaign_status")
        self.assertIsInstance(trace["steps"][0]["decision_json"], dict)
        self.assertEqual(trace["budget"]["used_steps"], 2)

    def test_14_tool_timeout_enforced(self):
        reg = ToolRegistry()
        reg.register(ToolSpec(name="slow_tool", description="slow", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {}},
                              handler=lambda: (time.sleep(0.3) or {"done": True}), timeout_seconds=0.05))
        budget = BudgetManager(BudgetConfig())
        store = StateStore(self.db)
        task_id = store.create_task("timeout test", campaign_id=None, planner="test", budget=budget)
        executor = Executor(reg, PolicyGuard(self.db), budget, store)
        started = time.monotonic()
        result = executor.execute(task_id, tool_name="slow_tool", arguments={})
        wall = time.monotonic() - started
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(result.outcome_status, "UNKNOWN")
        self.assertFalse(result.terminated)
        self.assertLess(wall, 0.25)  # caller is not blocked until the 0.3s handler finishes

    def test_15_argument_schema_validation(self):
        reg = ToolRegistry()
        calls = []
        reg.register(ToolSpec(name="typed", description="typed", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {"count": {"type": "integer", "minimum": 1}},
                                          "required": ["count"], "additionalProperties": False},
                              handler=lambda count: calls.append(count) or {"count": count}))
        self.assertEqual(reg.invoke("typed", {"unknown": 1}).error_code, "VALIDATION_ERROR")
        self.assertEqual(reg.invoke("typed", {}).error_code, "VALIDATION_ERROR")
        self.assertEqual(reg.invoke("typed", {"count": 0}).error_code, "VALIDATION_ERROR")
        self.assertEqual(reg.invoke("typed", {"count": "2"}).error_code, "VALIDATION_ERROR")
        self.assertEqual(calls, [])
        ok = reg.invoke("typed", {"count": 2})
        self.assertTrue(ok.ok)
        self.assertEqual(calls, [2])

    def test_16_deterministic_test_planner_labeled_and_goal_driven(self):
        plan = DeterministicTestPlanner()
        self.assertIn("NOT_A_REAL_MODEL", plan.name)
        budget = BudgetManager(BudgetConfig())
        tools = AgentRuntime.build_default_registry(self.engine).describe_for_planner()
        d = plan.decide(goal="ICP 资格检查", campaign_id=None, context={}, tools=tools, history=[], budget=budget)
        self.assertEqual(d.tool_name, "check_icp")
        d2 = plan.decide(goal="research company", campaign_id=None, context={}, tools=tools, history=[], budget=budget)
        self.assertEqual(d2.tool_name, "research_company")
        # ICP rejected -> stop instead of drafting.
        history = [{"step": 1, "decision": {"tool_name": "check_icp"}, "observation": {"ok": True, "tool_name": "check_icp", "output": {"qualified": False, "reason": "mini golf"}}}]
        d3 = plan.decide(goal="research and draft", campaign_id=None, context={}, tools=tools, history=history, budget=budget)
        self.assertEqual(d3.action, "finish")
        self.assertEqual(d3.stop_reason, "icp_rejected")

    # ----- D7/D8: real engine tools & CLI -----
    def test_17_agent_tools_execute_real_engine_operations(self):
        cid = self.engine.create_campaign(self.config())
        planner = ScriptedPlanner([
            call_tool("discover_leads", {"campaign_id": cid}),
            call_tool("get_campaign_status", {"campaign_id": cid}),
            finish("real operations verified"),
        ])
        result = self.runtime(planner).run("discover then status", campaign_id=cid)
        self.assertEqual(result["status"], "finished")
        trace = self.runtime(planner).trace(result["task_id"])
        self.assertEqual([c["status"] for c in trace["tool_calls"]], ["ok", "ok"])
        self.assertGreater(self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (cid,))["n"], 0)
        self.assertIn("campaign", trace["tool_calls"][1]["result_json"])

    def test_18_campaign_transitions_to_planning_via_state_machine(self):
        cid = self.engine.create_campaign(self.config())
        planner = ScriptedPlanner([finish("plan recorded")])
        result = self.runtime(planner).run("plan campaign", campaign_id=cid)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(self.engine.campaign(cid)["status"], "PLANNING")
        audit = self.db.fetchone("SELECT id FROM audit_logs WHERE event_type='Planning' AND entity_id=?", (cid,))
        self.assertIsNotNone(audit)

    def test_19_unknown_tool_and_handler_exception_recorded(self):
        planner = ScriptedPlanner([
            call_tool("nonexistent_tool", {}),
            call_tool("classify_reply", {"text": "x" * 10}),
            finish("errors handled"),
        ])
        rt = self.runtime(planner)
        result = rt.run("error handling", campaign_id=None)
        self.assertEqual(result["status"], "finished")
        trace = rt.trace(result["task_id"])
        self.assertEqual(trace["tool_calls"][0]["error_code"], "TOOL_NOT_FOUND")
        self.assertTrue(trace["tool_calls"][0]["status"] == "failed")

    def test_20_cli_agent_subcommands_offline(self):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", AI_PROVIDER="none", EMAIL_PROVIDER="fake",
                   NOTIFICATION_PROVIDER="fake", DATABASE_PATH=str(Path(self.temp.name) / "cli-agent.sqlite3"))
        tools = subprocess.run([sys.executable, "-m", "app", "agent-tools"], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(tools.returncode, 0, tools.stderr)
        self.assertEqual(len(json.loads(tools.stdout)["tools"]), 17)
        run = subprocess.run([sys.executable, "-m", "app", "agent-run", "--goal", "inspect status",
                              "--planner", "deterministic-test"], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        payload = json.loads(run.stdout)
        self.assertIn(payload["status"], {"finished", "awaiting_clarification", "budget_stopped"})
        task_id = payload["task_id"]
        status = subprocess.run([sys.executable, "-m", "app", "agent-status", task_id], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["task"]["id"], task_id)
        trace = subprocess.run([sys.executable, "-m", "app", "agent-trace", task_id], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(trace.returncode, 0, trace.stderr)
        self.assertIn("NOT_A_REAL_MODEL", json.loads(trace.stdout)["planner"])


if __name__ == "__main__":
    unittest.main()
