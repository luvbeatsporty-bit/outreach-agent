"""Stage 3.7-C: Agent long-task heartbeat and lease lifecycle."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app.agent.budget import BudgetManager
from app.agent.policy import PolicyGuard
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
from app.db import Database
from app.errors import LeaseLostError
from app.recovery import recover_startup


class HeartbeatLeaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "heartbeat.sqlite3")
        self.state = StateStore(self.db, worker_id="worker-A")
        self.budget = BudgetManager()
        self.task_id = self.state.create_task("long task", campaign_id=None, planner="test", budget=self.budget)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _set_lease(self, *, lease_offset: int, heartbeat_offset: int | None = None):
        now = datetime.now(UTC)
        lease = (now + timedelta(seconds=lease_offset)).isoformat()
        hb = (now + timedelta(seconds=heartbeat_offset if heartbeat_offset is not None else lease_offset - 90)).isoformat()
        self.db.execute("UPDATE agent_tasks SET lease_until=?,heartbeat_at=? WHERE id=?", (lease, hb, self.task_id))
        self.db.execute("UPDATE agent_executions SET lease_until=?,heartbeat_at=? WHERE task_id=? AND status='running'",
                        (lease, hb, self.task_id))

    def test_01_active_task_beyond_original_lease_survives_recovery(self):
        # Simulate a task alive for 120s (> 90s default lease) with periodic heartbeats.
        base = datetime.now(UTC)
        for step in (30, 60, 90, 120):
            ts = (base + timedelta(seconds=step)).isoformat()
            lease = (base + timedelta(seconds=step + 90)).isoformat()
            self.assertTrue(self.state.heartbeat(self.task_id, now=ts, lease_until=lease, grace_seconds=0))
        counts = recover_startup(self.db, now=(base + timedelta(seconds=120)).isoformat())
        self.assertEqual(counts["stale_agent_tasks"], 0)
        self.assertEqual(self.db.fetchone("SELECT status FROM agent_tasks WHERE id=?", (self.task_id,))["status"], "running")

    def test_02_refresh_updates_both_task_and_execution(self):
        before = dict(self.db.fetchone("SELECT lease_until,heartbeat_at FROM agent_tasks WHERE id=?", (self.task_id,)))
        time.sleep(0.02)
        self.state.heartbeat(self.task_id)
        after = dict(self.db.fetchone("SELECT lease_until,heartbeat_at FROM agent_tasks WHERE id=?", (self.task_id,)))
        ex = dict(self.db.fetchone("SELECT lease_until,heartbeat_at FROM agent_executions WHERE task_id=? AND status='running'", (self.task_id,)))
        self.assertGreater(after["lease_until"], before["lease_until"])
        self.assertGreater(after["heartbeat_at"], before["heartbeat_at"])
        self.assertEqual(ex["lease_until"], after["lease_until"])
        self.assertEqual(ex["heartbeat_at"], after["heartbeat_at"])

    def test_03_long_tool_call_keeps_heartbeat_alive(self):
        from app.agent.runtime import AgentRuntime
        from app.providers import FakeEmailProvider, FakeNotificationProvider
        from app.workflow import CampaignEngine
        # Direct runtime construction with short lease to prove a >lease tool call survives.
        old = os.environ.get("OUTREACH_RECOVERY_LEASE_SECONDS")
        os.environ["OUTREACH_RECOVERY_LEASE_SECONDS"] = "1"
        try:
            engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())
            reg = ToolRegistry()
            reg.register(ToolSpec(name="slow_read", description="slow", permission=ToolPermission.READ_ONLY,
                                  parameters={"type": "object", "properties": {}, "additionalProperties": False},
                                  handler=lambda: (time.sleep(1.4) or {"done": True}), timeout_seconds=10.0))
            from tests.test_stage2_agent import ScriptedPlanner, call_tool, finish
            planner = ScriptedPlanner([call_tool("slow_read", {}), finish("done")])
            rt = AgentRuntime(self.db, engine, planner=planner, registry=reg, policy=PolicyGuard(self.db))
            # Use a separate StateStore with matching worker id on the runtime.
            rt.state = self.state
            result = rt.run("long tool call")
            self.assertTrue(result["ok"])
            counts = recover_startup(self.db)
            self.assertEqual(counts["stale_agent_tasks"], 0)
        finally:
            if old is None:
                os.environ.pop("OUTREACH_RECOVERY_LEASE_SECONDS", None)
            else:
                os.environ["OUTREACH_RECOVERY_LEASE_SECONDS"] = old

    def test_04_heartbeat_abort_check_stops_handler_before_execution(self):
        from app.agent.executor import Executor
        calls = []
        reg = ToolRegistry()
        reg.register(ToolSpec(name="guarded", description="g", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {}, "additionalProperties": False},
                              handler=lambda: calls.append(1) or {"ok": True}))
        pol = PolicyGuard(self.db)
        ex = Executor(reg, pol, BudgetManager(), self.state)
        r = ex.execute(self.task_id, tool_name="guarded", arguments={}, step_id="s1",
                       abort_check=lambda: True)
        self.assertEqual(r.error_code, "HEARTBEAT_LOST")
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertEqual(calls, [])

    def test_05_expired_task_is_recovered_and_abandoned(self):
        self._set_lease(lease_offset=-120, heartbeat_offset=-120)
        counts = recover_startup(self.db)
        self.assertEqual(counts["stale_agent_tasks"], 1)
        row = dict(self.db.fetchone("SELECT status,recovery_status,error_code FROM agent_tasks WHERE id=?", (self.task_id,)))
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["recovery_status"], "abandoned")
        self.assertEqual(row["error_code"], "RECOVERY_STALE_EXECUTION")

    def test_06_old_execution_cannot_refresh_new_lease(self):
        self.state.rotate_execution_id(self.task_id, reason="test rotate")
        with self.assertRaises(LeaseLostError):
            self.state.heartbeat(self.task_id, execution_id="exec-1", worker_id="worker-A")

    def test_07_worker_identity_mismatch_is_rejected(self):
        with self.assertRaises(LeaseLostError):
            self.state.heartbeat(self.task_id, worker_id="worker-B")

    def test_08_concurrent_multi_worker_recovery_runs_once(self):
        self._set_lease(lease_offset=-120, heartbeat_offset=-120)
        results = []
        barrier = threading.Barrier(6)

        def worker():
            barrier.wait()
            results.append(recover_startup(self.db)["stale_agent_tasks"])

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 1, results)

    def test_09_cancel_and_finish_stop_heartbeat(self):
        self.state.update_task(self.task_id, status="cancelled")
        with self.assertRaises(LeaseLostError):
            self.state.heartbeat(self.task_id)
        task2 = self.state.create_task("second", campaign_id=None, planner="test", budget=BudgetManager())
        self.state.update_task(task2, status="finished")
        with self.assertRaises(LeaseLostError):
            self.state.heartbeat(task2)

    def test_10_transient_db_failure_distinguished_from_lease_loss(self):
        with patch.object(self.state, "heartbeat", side_effect=[RuntimeError("db locked"), True]) as hb, \
             patch("app.agent.runtime.recovery_lease_seconds", return_value=3):
            from app.agent.runtime import AgentRuntime
            from app.providers import FakeEmailProvider, FakeNotificationProvider
            from app.workflow import CampaignEngine
            engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())
            rt = AgentRuntime(self.db, engine, policy=PolicyGuard(self.db))
            rt.state = self.state
            rt._heartbeat_stop = threading.Event()
            rt._start_heartbeat(self.task_id)
            time.sleep(1.15)
            rt._stop_heartbeat()
            self.assertGreaterEqual(hb.call_count, 2)
            self.assertFalse(rt._heartbeat_abort_check())

    def test_11_heartbeat_failure_blocks_runtime_tool_call(self):
        from app.agent.runtime import AgentRuntime
        from app.providers import FakeEmailProvider, FakeNotificationProvider
        from app.workflow import CampaignEngine
        from tests.test_stage2_agent import ScriptedPlanner, call_tool, finish
        engine = CampaignEngine(self.db, email=FakeEmailProvider(), notifications=FakeNotificationProvider())
        reg = ToolRegistry()
        calls = []
        reg.register(ToolSpec(name="read_only", description="r", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {}, "additionalProperties": False},
                              handler=lambda: calls.append(1) or {"ok": True}))
        planner = ScriptedPlanner([call_tool("read_only", {}), finish("done")])
        rt = AgentRuntime(self.db, engine, planner=planner, registry=reg, policy=PolicyGuard(self.db))
        rt.state = self.state
        original_decide = planner.decide

        def decide_and_lose_lease(**kwargs):
            rt._set_heartbeat_error("LEASE_LOST: simulated")
            return original_decide(**kwargs)

        planner.decide = decide_and_lose_lease
        r = rt.run("abort before tool")
        self.assertEqual(r["error_code"], "HEARTBEAT_LOST")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
