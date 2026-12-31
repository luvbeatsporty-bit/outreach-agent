"""Stage 3.7-B: subprocess cleanup failure must be OUTCOME_UNKNOWN, never a safe failure."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agent.budget import BudgetManager
from app.agent.evaluator import QUALITY_UNKNOWN, ResultEvaluator
from app.agent.executor import Executor
from app.agent.planner import AgentDecision
from app.agent.policy import PolicyGuard
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
from app.db import Database


class SubprocessCleanupSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "subproc.sqlite3")
        self.reg = ToolRegistry()
        self.policy = PolicyGuard(self.db, allow_external=True)
        self.state = StateStore(self.db)
        self.task_id = self.state.create_task("subprocess cleanup", campaign_id=None,
                                             planner="test", budget=BudgetManager())
        self.db.execute("UPDATE agent_tasks SET status='running' WHERE id=?", (self.task_id,))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _tool(self, *, cmd=None, timeout=0.25):
        spec = ToolSpec(
            name="sleep_tool", description="controlled child", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
            requires_approval=True, parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda: {}, execution_mode="subprocess",
            command=cmd or [sys.executable, "-c", "import time; time.sleep(1.5)"],
            timeout_seconds=timeout,
        )
        self.reg.register(spec)
        return spec

    def _execute(self, *, killpg_side_effect=None, poll_patch=None):
        approval = self.policy.request_approval(self.task_id, "sleep_tool", {})
        self.policy.approve(approval["approval_id"], approver="qa")
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state)
        killpg_patch = (patch("app.agent.tools.os.killpg", side_effect=killpg_side_effect)
                        if killpg_side_effect is not None else patch("app.agent.tools.os.killpg"))
        with killpg_patch:
            if poll_patch:
                with patch("subprocess.Popen.poll", side_effect=poll_patch):
                    return ex.execute(self.task_id, tool_name="sleep_tool", arguments={}, step_id="s1")
            return ex.execute(self.task_id, tool_name="sleep_tool", arguments={}, step_id="s1")

    def test_01_normal_timeout_killpg_succeeds(self):
        self._tool(timeout=0.15)
        r = self._execute()
        self.assertFalse(r.ok)
        self.assertEqual(r.error_code, "TOOL_TIMEOUT_TERMINATED")
        self.assertEqual(r.outcome_status, "TERMINATED")
        self.assertTrue(r.terminated)
        self.assertIsNone(r.cleanup_error)
        self.assertIsNotNone(r.pid)

    def test_02_process_lookup_error_still_confirms_reap(self):
        # Child exits shortly after timeout; killpg observes it already gone.
        self._tool(cmd=[sys.executable, "-c", "import time; time.sleep(0.25)"], timeout=0.05)
        r = self._execute(killpg_side_effect=ProcessLookupError("gone"))
        self.assertEqual(r.error_code, "TOOL_TIMEOUT_TERMINATED")
        self.assertEqual(r.outcome_status, "TERMINATED")
        self.assertTrue(r.terminated)

    def test_03_permission_error_on_killpg_is_unknown(self):
        self._tool(timeout=0.15)
        r = self._execute(killpg_side_effect=PermissionError("killpg denied"))
        self.assertFalse(r.ok)
        self.assertEqual(r.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertFalse(r.terminated)
        self.assertIn("PermissionError", (r.cleanup_error or ""))
        self.assertIsNotNone(r.pid)

    def test_04_plain_oserror_on_killpg_is_unknown(self):
        self._tool(timeout=0.15)
        r = self._execute(killpg_side_effect=OSError("kernel refused"))
        self.assertEqual(r.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertFalse(r.terminated)
        self.assertIn("kernel refused", (r.cleanup_error or ""))

    def test_05_reap_communicate_failure_is_unknown(self):
        self._tool(cmd=[sys.executable, "-c", "import time; time.sleep(0.4)"], timeout=0.05)
        approval = self.policy.request_approval(self.task_id, "sleep_tool", {})
        self.policy.approve(approval["approval_id"], approver="qa")
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state)
        real_communicate = subprocess.Popen.communicate
        calls = {"n": 0}

        def flaky_communicate(self_proc, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                # Simulate a cleanup communication error while still reaping the
                # direct child to avoid leaking an orphan in the test environment.
                import os, signal
                with __import__("contextlib").suppress(ProcessLookupError, PermissionError):
                    os.killpg(self_proc.pid, signal.SIGKILL)
                real_communicate(self_proc, timeout=5)
                raise subprocess.TimeoutExpired(cmd="reap", timeout=5)
            return real_communicate(self_proc, *a, **kw)

        with patch.object(subprocess.Popen, "communicate", flaky_communicate):
            r = ex.execute(self.task_id, tool_name="sleep_tool", arguments={}, step_id="s1")
        self.assertEqual(r.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertFalse(r.terminated)
        self.assertIn("reap: TimeoutExpired", (r.cleanup_error or ""))
        # Clean up the intentionally surviving test child (no business service involved).
        import os, signal
        with __import__("contextlib").suppress(ProcessLookupError, PermissionError):
            os.killpg(r.pid, signal.SIGKILL)

    def test_06_process_still_alive_after_cleanup_is_unknown(self):
        import time as _time
        self._tool(timeout=0.15)
        with patch("app.agent.tools.os.killpg"):
            res = ToolRegistry._invoke_subprocess(self.reg.get("sleep_tool"), {}, timeout=0.15,
                                                  started=_time.monotonic())
        self.assertEqual(res.error_code, "TOOL_TIMEOUT_TERMINATED")
        with patch("app.agent.tools.subprocess.Popen.poll", return_value=None), \
             patch("app.agent.tools.os.killpg"):
            res2 = ToolRegistry._invoke_subprocess(self.reg.get("sleep_tool"), {}, timeout=0.15,
                                                   started=_time.monotonic())
        self.assertEqual(res2.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(res2.outcome_status, "UNKNOWN")
        self.assertFalse(res2.terminated)
        self.assertIn("process still alive", (res2.cleanup_error or ""))

    def test_07_cleanup_success_but_nonzero_exit_is_failed(self):
        self._tool(cmd=[sys.executable, "-c", "import sys; sys.exit(3)"], timeout=2.0)
        r = self._execute()
        self.assertEqual(r.error_code, "TOOL_SUBPROCESS_FAILED")
        self.assertEqual(r.outcome_status, "FAILED")
        self.assertNotEqual(r.error_code, "OUTCOME_UNKNOWN")

    def test_08_subprocess_success_json(self):
        self._tool(cmd=[sys.executable, "-c", "print('{\"done\": true}')"], timeout=2.0)
        r = self._execute()
        self.assertTrue(r.ok)
        self.assertEqual(r.output, {"done": True})
        self.assertEqual(r.outcome_status, "OK")

    def test_09_unknown_never_auto_retried_and_evaluates_to_unknown(self):
        self._tool(timeout=0.15)
        first = self._execute(killpg_side_effect=PermissionError("denied"))
        self.assertEqual(first.outcome_status, "UNKNOWN")
        obs = first.to_observation()
        self.assertEqual(obs["cleanup_error"], first.cleanup_error)
        ev = ResultEvaluator().evaluate(
            decision=AgentDecision(thought="finish", action="finish", final_answer="done"),
            observations=[obs], budget=BudgetManager(), goal="run child")
        self.assertEqual(ev.quality, QUALITY_UNKNOWN)
        self.assertEqual(ev.status, "unknown")
        self.assertIn("TOOL_UNKNOWN_OUTCOME", ev.reason_codes)
        # Single-use authorization is already consumed; a second attempt cannot execute.
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state)
        second = ex.execute(self.task_id, tool_name="sleep_tool", arguments={}, step_id="s2")
        self.assertFalse(second.ok)
        self.assertNotEqual(second.outcome_status, "OK")
        self.assertIn(second.error_code, {"PERMISSION_DENIED", "OUTCOME_UNKNOWN"})

    def test_10_unknown_error_code_not_converted_to_failed(self):
        self._tool(timeout=0.15)
        r = self._execute(killpg_side_effect=OSError("cleanup failed"))
        self.assertEqual(r.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertNotIn("PERMISSION_DENIED", str(r.error_message))


if __name__ == "__main__":
    unittest.main()
