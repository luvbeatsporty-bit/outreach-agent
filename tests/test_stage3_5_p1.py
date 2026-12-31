"""Stage 3.5 P1 remediation tests: strict decision schema and approval security (offline)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.agent.budget import BudgetConfig, BudgetManager
from app.agent.executor import Executor
from app.agent.planner import AgentDecision, ModelPlanner
from app.agent.policy import PolicyAuthorization, PolicyGuard, arguments_hash
from app.agent.runtime import AgentRuntime
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
from app.config import ProviderSettings
from app.db import Database
from app.errors import ValidationError
from app.model_provider import AGENT_DECISION_SCHEMA, OpenAIModelProvider, ScriptedModelProvider
from app.openai_provider import (
    CANDIDATE_SCHEMA, CONTACT_SCHEMA, EMAIL_SCHEMA, QUERY_PLAN_SCHEMA,
    REPLY_SCHEMA, RESEARCH_SCHEMA, SCHEMA_SUGGESTION_SCHEMA,
    OpenAIResponsesClient, validate_strict_schema,
)


def decision(action: str = "call_tool", *, tool_name: str = "", arguments_json: str = "{}",
             thought: str = "test", final_answer: str = "", clarification_question: str = "",
             stop_reason: str = "") -> dict[str, str]:
    return {
        "thought": thought, "action": action, "tool_name": tool_name,
        "arguments_json": arguments_json, "final_answer": final_answer,
        "clarification_question": clarification_question, "stop_reason": stop_reason,
    }


class RawProvider:
    """Unvalidated provider double used to exercise ModelPlanner's defensive parsing."""

    name = "raw_defensive_test"

    def __init__(self, responses):
        self.responses = list(responses)

    def structured(self, *, operation, instructions, input_text, schema_name, schema, model=None):
        return self.responses.pop(0), {"usage": {"total_tokens": 1}, "estimated_cost": 0.0}


class StrictSchemaTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "strict.sqlite3")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def tools(self):
        return [
            {"name": "get_campaign_status", "parameters": {
                "type": "object", "properties": {"campaign_id": {"type": "string"}},
                "required": ["campaign_id"], "additionalProperties": False}},
            {"name": "send_test_email", "parameters": {
                "type": "object", "properties": {"campaign_id": {"type": "string"}},
                "required": ["campaign_id"], "additionalProperties": False}},
        ]

    def test_01_all_provider_schemas_pass_strict_validation(self):
        for name, schema in [
            ("agent_decision", AGENT_DECISION_SCHEMA), ("query_plan", QUERY_PLAN_SCHEMA),
            ("candidates", CANDIDATE_SCHEMA), ("schema_suggestion", SCHEMA_SUGGESTION_SCHEMA),
            ("research", RESEARCH_SCHEMA), ("contact", CONTACT_SCHEMA),
            ("email", EMAIL_SCHEMA), ("reply", REPLY_SCHEMA),
        ]:
            with self.subTest(schema=name):
                validate_strict_schema(schema, path=name)
        self.assertIs(AGENT_DECISION_SCHEMA["properties"]["arguments_json"]["type"], "string")
        self.assertNotIn("arguments", AGENT_DECISION_SCHEMA["properties"])

    def test_02_provider_request_construction_reaches_sdk_with_strict_schema(self):
        calls = []
        payload = decision(tool_name="get_campaign_status", arguments_json=json.dumps({"campaign_id": "cmp-1"}))

        class StubResponses:
            def create(self, **kwargs):
                calls.append(kwargs)
                return SimpleNamespace(output_text=json.dumps(payload), output=[], usage={"total_tokens": 12})

        client = OpenAIResponsesClient(self.db, ProviderSettings("openai", "r", "e", "p", "s"))
        stub = SimpleNamespace(responses=StubResponses())
        with patch.dict(os.environ, {"OPENAI_API_KEY": "dummy-not-real"}), patch.object(client, "_sdk", return_value=stub):
            planner = ModelPlanner(OpenAIModelProvider(client, client.settings))
            d = planner.decide(goal="status", campaign_id="cmp-1", context={},
                               tools=self.tools(), history=[], budget=BudgetManager(BudgetConfig()))
        self.assertEqual(len(calls), 1)
        fmt = calls[0]["text"]["format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["strict"])
        self.assertEqual(fmt["schema"], AGENT_DECISION_SCHEMA)
        self.assertEqual(d.action, "call_tool")
        self.assertEqual(d.tool_name, "get_campaign_status")
        self.assertEqual(d.arguments, {"campaign_id": "cmp-1"})
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) n FROM usage_logs")["n"], 1)

    def test_03_arguments_json_invalid_json_or_non_object_rejected(self):
        for raw, reason in [("{not json", "invalid_arguments_json"), ("[1,2]", "invalid_arguments_json"), ('"text"', "invalid_arguments_json")]:
            with self.subTest(raw=raw):
                provider = ScriptedModelProvider([decision(tool_name="get_campaign_status", arguments_json=raw)])
                d = ModelPlanner(provider).decide(goal="status", campaign_id="cmp-1", context={},
                                                  tools=self.tools(), history=[], budget=BudgetManager())
                self.assertEqual(d.action, "clarify")
                self.assertEqual(d.stop_reason, reason)
                self.assertEqual(d.arguments, {})

    def test_04_tool_parameter_schema_violations_rejected(self):
        cases = [
            ("{}", "invalid_tool_arguments"),
            (json.dumps({"campaign_id": "cmp-1", "extra": 1}), "invalid_tool_arguments"),
            (json.dumps({"campaign_id": 123}), "invalid_tool_arguments"),
        ]
        for raw, reason in cases:
            with self.subTest(raw=raw):
                provider = ScriptedModelProvider([decision(tool_name="get_campaign_status", arguments_json=raw)])
                d = ModelPlanner(provider).decide(goal="status", campaign_id="cmp-1", context={},
                                                  tools=self.tools(), history=[], budget=BudgetManager())
                self.assertEqual(d.action, "clarify")
                self.assertEqual(d.stop_reason, reason)

    def test_05_malformed_decisions_rejected_before_tool_execution(self):
        cases = [
            ({**decision(action="call_tool", tool_name="get_campaign_status"), "unexpected": "x"}, "malformed_decision"),
            ({**decision(action="call_tool", tool_name="get_campaign_status"), "arguments_json": 42}, "malformed_decision"),
            (decision(action="execute_shell"), "malformed_decision"),
            (decision(action="finish", final_answer=""), "malformed_decision"),
            (decision(action="clarify", clarification_question=""), "malformed_decision"),
        ]
        for payload, reason in cases:
            with self.subTest(payload=payload):
                provider = RawProvider([payload])
                d = ModelPlanner(provider).decide(goal="x", campaign_id=None, context={},
                                                  tools=self.tools(), history=[], budget=BudgetManager())
                self.assertEqual(d.action, "clarify")
                self.assertEqual(d.stop_reason, reason)
                self.assertEqual(d.tool_name, "")

    def test_06_unknown_tool_and_policy_smuggling_rejected(self):
        p1 = ScriptedModelProvider([decision(tool_name="nonexistent_tool")])
        d1 = ModelPlanner(p1).decide(goal="x", campaign_id=None, context={}, tools=self.tools(), history=[], budget=BudgetManager())
        self.assertEqual(d1.stop_reason, "unavailable_tool")
        p2 = ScriptedModelProvider([decision(tool_name="send_test_email",
                                             arguments_json=json.dumps({"campaign_id": "cmp-1", "permission": "READ_ONLY"}))])
        d2 = ModelPlanner(p2).decide(goal="x", campaign_id=None, context={}, tools=self.tools(), history=[], budget=BudgetManager())
        self.assertEqual(d2.stop_reason, "invalid_tool_arguments")

    def test_07_scripted_provider_enforces_schema_consistency(self):
        provider = ScriptedModelProvider([{"thought": "x", "action": "finish", "arguments": {}}])
        with self.assertRaises(ValidationError):
            provider.structured(operation="agent_decision", instructions="", input_text="",
                                schema_name="agent_decision", schema=AGENT_DECISION_SCHEMA)

    def test_08_invalid_model_decision_never_executes_tool_in_runtime(self):
        from app.providers import FakeEmailProvider, FakeNotificationProvider
        from app.workflow import CampaignEngine
        engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())
        provider = ScriptedModelProvider([decision(tool_name="get_campaign_status", arguments_json="{bad")])
        rt = AgentRuntime(self.db, engine, planner=ModelPlanner(provider))
        result = rt.run("status")
        self.assertEqual(result["status"], "awaiting_clarification")
        self.assertEqual(result["error_code"], "invalid_arguments_json")
        self.assertEqual(len(rt.state.get_tool_calls(result["task_id"])), 0)


class ApprovalSecurityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "approval.sqlite3")
        self.db.execute("INSERT INTO agent_tasks(id,campaign_id,goal,status,planner,execution_id,created_at,updated_at) "
                        "VALUES('t1',NULL,'goal','running','p','exec-1','t','t')")
        self.db.execute("INSERT INTO agent_tasks(id,campaign_id,goal,status,planner,execution_id,created_at,updated_at) "
                        "VALUES('t2',NULL,'goal','running','p','exec-1','t','t')")
        self.calls = []
        self.reg = ToolRegistry()
        self.reg.register(ToolSpec(
            name="send_test_email", description="", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
            parameters={"type": "object", "properties": {"campaign_id": {"type": "string"}},
                        "required": ["campaign_id"], "additionalProperties": False},
            handler=lambda campaign_id: self.calls.append(campaign_id) or {"ok": True},
            requires_approval=True))
        self.reg.register(ToolSpec(
            name="notify_feishu", description="", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
            parameters={"type": "object", "properties": {"campaign_id": {"type": "string"}, "message": {"type": "string"}},
                        "required": ["campaign_id", "message"], "additionalProperties": False},
            handler=lambda campaign_id, message: self.calls.append("notify") or {"ok": True},
            requires_approval=True))
        self.reg.register(ToolSpec(
            name="send_customer_emails", description="", permission=ToolPermission.SENSITIVE_OPERATION,
            parameters={"type": "object", "properties": {"campaign_id": {"type": "string"}},
                        "required": ["campaign_id"], "additionalProperties": False},
            handler=lambda campaign_id: self.calls.append("CUSTOMER") or {"ok": True},
            requires_approval=True))
        self.policy = PolicyGuard(self.db, allow_external=True)
        self.state = StateStore(self.db)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _execute(self, task_id="t1", tool="send_test_email", args=None, policy=None, registry=None):
        args = args if args is not None else {"campaign_id": "cmp-1"}
        budget = BudgetManager()
        ex = Executor(registry or self.reg, policy or self.policy, budget, self.state)
        return ex.execute(task_id, tool_name=tool, arguments=args, step_id="s1")

    def _approve(self, tool="send_test_email", args=None, task_id="t1", policy=None):
        args = args if args is not None else {"campaign_id": "cmp-1"}
        p = policy or self.policy
        existing = p.pending_approval(task_id, tool, args)
        approval_id = existing["id"] if existing else p.request_approval(task_id, tool, args)["approval_id"]
        return p.approve(approval_id, approver="qa")

    def test_01_no_approval_then_single_consumption_no_replay(self):
        r0 = self._execute()
        self.assertEqual(r0.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])
        self._approve()
        r1 = self._execute()
        r2 = self._execute()
        r3 = self._execute()
        self.assertTrue(r1.ok)
        self.assertEqual(r2.error_code, "PERMISSION_DENIED")
        self.assertEqual(r3.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, ["cmp-1"])
        row = self.state.get_approvals("t1")[0]
        self.assertEqual(row["status"], "consumed")
        self.assertIsNotNone(row["execution_id"])
        self.assertIsNotNone(row["arguments_hash"])
        self.assertIsNotNone(row["expires_at"])

    def test_02_concurrent_approval_consumption_allows_exactly_one(self):
        self._approve()
        results = []
        errors = []
        barrier = __import__("threading").Barrier(6)

        def worker():
            try:
                barrier.wait()
                results.append(self._execute())
            except Exception as exc:
                errors.append(exc)

        threads = [__import__("threading").Thread(target=worker) for _ in range(6)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sum(1 for r in results if r.ok), 1)
        self.assertEqual(len(self.calls), 1)

    def test_03_concurrent_approve_allows_exactly_one(self):
        req = self.policy.request_approval("t1", "send_test_email", {"campaign_id": "cmp-1"})
        ok, denied = [], []
        barrier = __import__("threading").Barrier(4)

        def worker():
            try:
                barrier.wait()
                ok.append(self.policy.approve(req["approval_id"], approver="qa"))
            except Exception as exc:
                denied.append(exc)

        threads = [__import__("threading").Thread(target=worker) for _ in range(4)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(denied), 3)

    def test_04_expired_approval_never_authorizes(self):
        with patch.dict(os.environ, {"OUTREACH_APPROVAL_TTL_SECONDS": "1"}):
            req = self.policy.request_approval("t1", "send_test_email", {"campaign_id": "cmp-1"})
        self.policy.approve(req["approval_id"], approver="qa")
        self.db.execute("UPDATE agent_approvals SET expires_at='2020-01-01T00:00:00+00:00' WHERE id=?", (req["approval_id"],))
        r = self._execute()
        self.assertEqual(r.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])

    def test_05_revoked_approval_denied(self):
        req = self.policy.request_approval("t1", "send_test_email", {"campaign_id": "cmp-1"})
        self.policy.approve(req["approval_id"], approver="qa")
        self.policy.revoke(req["approval_id"], reason="operator_cancelled", revoker="qa")
        self.assertEqual(self._execute().error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])

    def test_06_binding_tampering_rejected(self):
        self._approve()
        cases = [
            ("t2", "send_test_email", {"campaign_id": "cmp-1"}),
            ("t1", "send_test_email", {"campaign_id": "cmp-2"}),
            ("t1", "send_test_email", {"campaign_id": "cmp-1", "extra": 1}),
            ("t1", "notify_feishu", {"campaign_id": "cmp-1", "message": "m"}),
        ]
        for task_id, tool, args in cases:
            with self.subTest(task_id=task_id, tool=tool, args=args):
                self.assertEqual(self._execute(task_id=task_id, tool=tool, args=args).error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])

    def test_07_execution_id_tampering_and_revocation_on_resume(self):
        self._approve()
        self.state.rotate_execution_id("t1", reason="resume from budget_stopped")
        self.policy.revoke_task_approvals("t1", reason="execution_rotated_on_resume")
        self.assertEqual(self._execute().error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])
        # Even restoring the old execution_id without approval cannot authorize.
        self.db.execute("UPDATE agent_approvals SET execution_id='exec-1',status='approved' WHERE task_id='t1'")
        self.assertEqual(self._execute().error_code, "PERMISSION_DENIED")

    def test_08_direct_registry_invoke_cannot_bypass_policy(self):
        self._approve()
        for tool in ("send_test_email", "send_customer_emails"):
            r = self.reg.invoke(tool, {"campaign_id": "cmp-1"})
            self.assertEqual(r.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])

    def test_09_forged_token_cannot_authorize(self):
        from app.agent.policy import PolicyAuthorization
        forged = PolicyAuthorization("auth-fake", "t1", "send_test_email",
                                     arguments_hash({"campaign_id": "cmp-1"}), "exec-1", None, "forged")
        r = self.reg.invoke("send_test_email", {"campaign_id": "cmp-1"}, authorization=forged, verifier=self.policy)
        self.assertEqual(r.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])

    def test_10_hard_blocked_tool_never_creates_approval_even_when_approved(self):
        req = self.policy.request_approval("t1", "send_customer_emails", {"campaign_id": "cmp-1"})
        self.policy.approve(req["approval_id"], approver="qa")
        r = self._execute(tool="send_customer_emails")
        self.assertEqual(r.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.state.get_approvals("t1")[0]["status"], "approved")

    def test_11_duplicate_pending_approval_reused(self):
        r1 = self._execute()
        r2 = self._execute()
        self.assertEqual(r1.error_code, "PERMISSION_DENIED")
        self.assertEqual(r2.error_code, "PERMISSION_DENIED")
        self.assertEqual(len(self.state.get_approvals("t1")), 1)

    def test_12_consumption_transaction_failure_rolls_back_approval(self):
        self._approve()
        with patch.object(self.policy, "_issue_token", side_effect=RuntimeError("injected tx failure")):
            r = self._execute()
        self.assertEqual(r.error_code, "OUTREACH_ERROR")
        self.assertEqual(self.state.get_approvals("t1")[0]["status"], "approved")
        self.assertTrue(self._execute().ok)
        self.assertEqual(self.calls, ["cmp-1"])

    def test_13_restart_does_not_allow_replay(self):
        self._approve()
        self.assertTrue(self._execute().ok)
        restarted = PolicyGuard(self.db, allow_external=True)
        self.assertEqual(self._execute(policy=restarted).error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, ["cmp-1"])


class RuntimeApprovalTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "runtime-approval.sqlite3")
        from app.providers import FakeEmailProvider, FakeNotificationProvider
        from app.workflow import CampaignEngine
        self.engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _runtime(self, planner, **kwargs):
        from app.agent.runtime import AgentRuntime
        return AgentRuntime(self.db, self.engine, planner=planner, **kwargs)

    def test_01_resume_cannot_replay_consumed_approval(self):
        from app.agent.planner import AgentDecision
        from app.agent.budget import BudgetConfig
        calls = []
        reg = ToolRegistry()
        reg.register(ToolSpec(
            name="send_test_email", description="", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
            parameters={"type": "object", "properties": {"campaign_id": {"type": "string"}},
                        "required": ["campaign_id"], "additionalProperties": False},
            handler=lambda campaign_id: calls.append(campaign_id) or {"ok": True},
            requires_approval=True))

        class P:
            name = "scripted_NOT_A_REAL_MODEL"
            def __init__(self, ds): self.ds = list(ds)
            def decide(self, **kw):
                if not self.ds:
                    return AgentDecision(thought="done", action="finish", final_answer="done")
                return self.ds.pop(0)

        d = AgentDecision(thought="send", action="call_tool", tool_name="send_test_email", arguments={"campaign_id": "cmp-1"})
        fin = AgentDecision(thought="done", action="finish", final_answer="done")
        rt = self._runtime(P([d, d, fin, d]), registry=reg, allow_external=True,
                           budget_config=BudgetConfig(max_steps=6))
        first = rt.run("send test", campaign_id=None)
        self.assertEqual(first["status"], "awaiting_approval")
        rt.approve(first["approval"]["approval_id"], approver="qa")
        second = rt.resume(first["task_id"])
        self.assertEqual(second["status"], "finished")
        self.assertEqual(calls, ["cmp-1"])
        # Simulate a later paused resume with the same pending decision.
        rt.state.update_task(first["task_id"], status="budget_stopped")
        third = rt.resume(first["task_id"], budget_config=BudgetConfig(max_steps=12))
        self.assertEqual(third["status"], "awaiting_approval")  # fresh approval required; old one not reused
        trace = rt.trace(first["task_id"])
        self.assertEqual(trace["approvals"][0]["status"], "consumed")
        self.assertEqual(len([c for c in trace["tool_calls"] if c["status"] == "ok"]), 1)
        self.assertEqual(trace["task"]["execution_id"], "exec-2")
        self.assertEqual([c["error_code"] for c in trace["tool_calls"] if c["status"] == "failed"],
                         ["PERMISSION_DENIED", "PERMISSION_DENIED"])

    def test_02_cancel_revokes_approvals_and_cannot_cancel_finished(self):
        from app.agent.planner import AgentDecision
        class P:
            name = "scripted_NOT_A_REAL_MODEL"
            def decide(self, **kw):
                return AgentDecision(thought="done", action="finish", final_answer="done")
        rt = self._runtime(P())
        result = rt.run("finish")
        self.assertEqual(result["status"], "finished")
        with self.assertRaises(ValueError):
            rt.cancel(result["task_id"])
        from app.agent.budget import BudgetManager
        running_id = rt.state.create_task("running", campaign_id=None, planner="p", budget=BudgetManager())
        req = rt.policy.request_approval(running_id, "notify_feishu", {"campaign_id": "c", "message": "m"})
        rt.cancel(running_id, reason="test cancel")
        self.assertEqual(rt.state.get_approvals(running_id)[0]["status"], "revoked")
        with self.assertRaises(Exception):
            rt.policy.approve(req["approval_id"], approver="qa")


if __name__ == "__main__":
    unittest.main()
