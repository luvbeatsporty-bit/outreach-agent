"""Stage 3.7-A: unified non-bypassable tool policy check in ToolRegistry.invoke()."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from app.agent.budget import BudgetManager
from app.agent.executor import Executor
from app.agent.policy import PolicyGuard
from app.agent.runtime import AgentRuntime
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
from app.db import Database
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.workflow import CampaignEngine


class UnifiedPolicyCheckTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "policy.sqlite3")
        self.calls: list[str] = []
        self.reg = ToolRegistry()
        self.reg.register(ToolSpec(name="read_tool", description="r", permission=ToolPermission.READ_ONLY,
                                   parameters={"type": "object", "properties": {"x": {"type": "integer"}},
                                               "additionalProperties": False},
                                   handler=lambda x=1: self.calls.append("read") or {"ok": True}))
        self.reg.register(ToolSpec(name="write_tool", description="w", permission=ToolPermission.LOCAL_WRITE,
                                   parameters={"type": "object", "properties": {}, "additionalProperties": False},
                                   handler=lambda: self.calls.append("write") or {"ok": True}))
        self.reg.register(ToolSpec(name="external_tool", description="e", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
                                   requires_approval=True,
                                   parameters={"type": "object", "properties": {}, "additionalProperties": False},
                                   handler=lambda: self.calls.append("external") or {"ok": True}))
        self.db.execute("INSERT INTO agent_tasks(id,campaign_id,goal,status,planner,execution_id,created_at,updated_at) "
                        "VALUES('t1',NULL,'goal','running','p','exec-1','t','t')")
        self.db.execute("INSERT INTO agent_tasks(id,campaign_id,goal,status,planner,execution_id,created_at,updated_at) "
                        "VALUES('done',NULL,'goal','finished','p','exec-1','t','t')")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _bind(self, **kwargs):
        policy = PolicyGuard(self.db, **kwargs)
        self.reg.bind_policy(policy)
        return policy

    def test_01_direct_registry_invoke_respects_whitelist_for_read_only(self):
        self._bind(allowed_tools={"read_tool"})
        ok = self.reg.invoke("read_tool", {})
        self.assertTrue(ok.ok, ok.error_message)
        denied = self.reg.invoke("write_tool", {})
        self.assertFalse(denied.ok)
        self.assertEqual(denied.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, ["read"])

    def test_02_direct_registry_invoke_respects_whitelist_for_local_write(self):
        self._bind(allowed_tools={"read_tool"})
        denied = self.reg.invoke("write_tool", {})
        self.assertFalse(denied.ok)
        self.assertEqual(denied.error_code, "PERMISSION_DENIED")
        self.assertEqual(denied.error_message, "Tool is not in the allowed whitelist: write_tool")
        self.assertEqual(self.calls, [])

    def test_03_unprotected_tool_still_enforces_risk_tier(self):
        self._bind(max_permission=ToolPermission.READ_ONLY)
        self.assertTrue(self.reg.invoke("read_tool", {}).ok)
        denied = self.reg.invoke("write_tool", {})
        self.assertFalse(denied.ok)
        self.assertEqual(denied.error_code, "PERMISSION_DENIED")
        self.assertIn("exceeds execution policy", denied.error_message)
        self.assertEqual(self.calls, ["read"])

    def test_04_unprotected_tool_checks_task_scope_and_execution(self):
        self._bind()
        self.assertTrue(self.reg.invoke("read_tool", {}, task_id="t1", execution_id="exec-1").ok)
        finished = self.reg.invoke("read_tool", {}, task_id="done", execution_id="exec-1")
        self.assertFalse(finished.ok)
        self.assertEqual(finished.error_code, "PERMISSION_DENIED")
        self.assertIn("not active", finished.error_message)
        mismatch = self.reg.invoke("read_tool", {}, task_id="t1", execution_id="exec-2")
        self.assertFalse(mismatch.ok)
        self.assertEqual(mismatch.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, ["read"])

    def test_05_protected_tool_requires_authorization(self):
        self._bind(allow_external=True)
        denied = self.reg.invoke("external_tool", {})
        self.assertFalse(denied.ok)
        self.assertEqual(denied.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])

    def test_06_unknown_tool_raises(self):
        from app.errors import ToolExecutionError
        self._bind()
        with self.assertRaises(ToolExecutionError):
            self.reg.invoke("does_not_exist", {})

    def test_07_invalid_arguments_rejected_before_policy_and_handler(self):
        self._bind()
        r = self.reg.invoke("read_tool", {"x": "not-int"})
        self.assertFalse(r.ok)
        self.assertEqual(r.error_code, "VALIDATION_ERROR")
        r2 = self.reg.invoke("read_tool", {"extra": 1})
        self.assertEqual(r2.error_code, "VALIDATION_ERROR")
        self.assertEqual(self.calls, [])

    def test_08_bound_policy_is_used_without_verifier_argument(self):
        self._bind(allow_external=True)
        fd = self.reg.invoke("external_tool", {}, authorization="forged")
        self.assertEqual(fd.error_code, "PERMISSION_DENIED")
        unv = self.reg.invoke("read_tool", {}, authorization="forged")
        self.assertEqual(unv.error_code, "AUTHORIZATION_REQUIRED")
        state = StateStore(self.db)
        policy = self.reg.policy
        approval = policy.request_approval("t1", "external_tool", {})
        # No verifier passed; bound policy still blocks protected tool without a token.
        denied = self.reg.invoke("external_tool", {})
        self.assertEqual(denied.error_code, "PERMISSION_DENIED")
        self.assertEqual(self.calls, [])
        # Executor path (with verifier and real token) remains compatible.
        policy.approve(approval["approval_id"], approver="qa")
        ex = Executor(self.reg, policy, BudgetManager(), state)
        ok = ex.execute("t1", tool_name="external_tool", arguments={}, step_id="s1")
        self.assertTrue(ok.ok, ok.error_message)
        self.assertEqual(self.calls, ["external"])

    def test_09_concurrent_direct_invokes_cannot_bypass_whitelist(self):
        self._bind(allowed_tools={"read_tool"})
        results = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            results.append(self.reg.invoke("write_tool", {}).error_code)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, ["PERMISSION_DENIED"] * 8)
        self.assertEqual(self.calls, [])

    def test_10_runtime_normal_calls_still_work(self):
        engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())
        rt = AgentRuntime(self.db, engine, allow_external=False)
        self.assertIs(rt.registry.policy, rt.policy)
        result = rt.run("status check")
        self.assertTrue(result["ok"])
        self.assertEqual(rt.policy.__class__.__name__, "PolicyGuard")


if __name__ == "__main__":
    unittest.main()
