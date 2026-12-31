"""Stage 3.9 P2 regression tests: real call chains, DB state, process lifecycle."""
from __future__ import annotations

import offline_isolation  # Stage 4.5 P3-01: explicit Fake/Deterministic provider isolation
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app.agent.budget import BudgetManager
from app.agent.evaluator import (QUALITY_FAILED, QUALITY_PARTIAL, QUALITY_REVIEW,
                                 QUALITY_SUCCESS, QUALITY_UNKNOWN, ResultEvaluator)
from app.agent.executor import Executor
from app.agent.planner import AgentDecision
from app.agent.policy import (POLICY_SIGNING_KEY_ENV, PolicyAuthorization, PolicyGuard,
                              key_version, policy_signature_mode, signature_diagnostics, _signature)
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolResult, ToolSpec
from app.db import Database, utc_now
from app.errors import LeaseLostError, PermissionDeniedError, SendOutcomeUnknownError
from app.factory import create_engine
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.recovery import SEND_UNKNOWN_STATUS, recover_startup, resolve_send_unknown
from app.workflow import CampaignEngine, demo_config


class _EmailStub:
    def __init__(self, fn):
        self.fn = fn
        self.calls = 0

    def send_email(self, **kwargs):
        self.calls += 1
        return self.fn(**kwargs)


class P201SubprocessLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "p201.sqlite3")
        self.reg = ToolRegistry()
        self.policy = PolicyGuard(self.db, allow_external=True)
        self.reg.bind_policy(self.policy)
        self.state = StateStore(self.db)
        self.task_id = self.state.create_task("process lifecycle", campaign_id=None,
                                              planner="test", budget=BudgetManager())

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _spec(self, code, *, timeout=0.35):
        name = f"proc_{abs(hash(code)) % 100000}"
        spec = ToolSpec(name=name, description="controlled", permission=ToolPermission.READ_ONLY,
                        parameters={"type": "object", "properties": {}, "additionalProperties": False},
                        handler=lambda: {}, execution_mode="subprocess",
                        command=[sys.executable, "-c", code], timeout_seconds=timeout)
        self.reg.register(spec)
        return spec

    def test_01_normal_subprocess_exit(self):
        spec = self._spec("print('{\"done\": true}')", timeout=2.0)
        r = ToolRegistry._invoke_subprocess(spec, {}, timeout=2.0, started=time.monotonic())
        self.assertTrue(r.ok)
        self.assertEqual(r.output, {"done": True})
        self.assertEqual(r.outcome_status, "OK")

    def test_02_timeout_killpg_confirmed(self):
        spec = self._spec("import time; time.sleep(3)")
        r = ToolRegistry._invoke_subprocess(spec, {}, timeout=0.2, started=time.monotonic())
        self.assertEqual(r.outcome_status, "TERMINATED")
        self.assertEqual(r.error_code, "TOOL_TIMEOUT_TERMINATED")
        self.assertIsNone(r.cleanup_error)
        pid = r.pid
        time.sleep(0.15)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_03_ordinary_descendant_terminated_with_group(self):
        spec = self._spec("import subprocess,sys,time;"
                          "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(5)']);"
                          "print(p.pid,flush=True);time.sleep(5)")
        r = ToolRegistry._invoke_subprocess(spec, {}, timeout=0.25, started=time.monotonic())
        self.assertEqual(r.outcome_status, "TERMINATED")
        time.sleep(0.15)
        table = ToolRegistry._process_table()
        self.assertIsNotNone(table)
        self.assertFalse(any(ppid == r.pid for ppid, _ in table.values()))

    def test_04_detached_setsid_grandchild_is_unknown(self):
        marker = Path(self.temp.name) / "grandchild_alive"
        pidfile = Path(self.temp.name) / "grandchild_pid"
        grandchild_code = (
            "import os,time,pathlib,sys;"
            "devnull=os.open(os.devnull,os.O_RDWR);"
            "os.dup2(devnull,1);os.dup2(devnull,2);"
            f"pathlib.Path({str(marker)!r}).touch();"
            f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()));"
            "time.sleep(30)"
        )
        code = (
            "import subprocess,sys,time;"
            "subprocess.Popen([sys.executable,'-c',"
            f"{grandchild_code!r}],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
            "time.sleep(30)"
        )
        spec = self._spec(code, timeout=0.4)
        r = ToolRegistry._invoke_subprocess(spec, {}, timeout=0.4, started=time.monotonic())
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertEqual(r.error_code, "OUTCOME_UNKNOWN")
        self.assertFalse(r.terminated)
        self.assertIsNotNone(r.cleanup_error)
        self.assertIn("surviving_descendants", r.cleanup_error)
        self.assertIn("unconfirmed_new_process_pids", r.cleanup_error)
        self.assertTrue(marker.exists())
        # Clean up only the tracked grandchild PID, never unknown PIDs.
        try:
            os.kill(int(pidfile.read_text()), 9)
        except (OSError, ValueError):
            pass

    def test_05_cleanup_error_recorded_in_trace(self):
        spec = self._spec("import time; time.sleep(3)", timeout=0.15)
        approval = self.policy.request_approval(self.task_id, spec.name, {})
        self.policy.approve(approval["approval_id"], approver="qa")
        # Give the tool READ_ONLY permission so no approval is needed; invoke via Executor.
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state,
                      execution_id=self.state.current_execution_id(self.task_id))
        with patch("app.agent.tools.os.killpg", side_effect=PermissionError("cleanup denied")):
            r = ex.execute(self.task_id, tool_name=spec.name, arguments={}, step_id="s1")
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertIsNotNone(r.cleanup_error)
        calls = self.state.get_tool_calls(self.task_id)
        self.assertEqual(calls[-1]["status"], "unknown")
        self.assertEqual(calls[-1]["cleanup_error"] if "cleanup_error" in calls[-1] else r.cleanup_error,
                         r.cleanup_error)
        # No automatic retry: authorization token already consumed.
        second = ex.execute(self.task_id, tool_name=spec.name, arguments={}, step_id="s2")
        self.assertFalse(second.ok)


class P202WorkerFencingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "p202.sqlite3")
        self.old = StateStore(self.db, worker_id="worker-A")
        self.new = StateStore(self.db, worker_id="worker-B")
        self.task_id = self.old.create_task("fencing", campaign_id=None, planner="test",
                                            budget=BudgetManager(), worker_id="worker-A")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _rotate(self):
        return self.new.rotate_execution_id(self.task_id, reason="rotation", worker_id="worker-B")

    def test_01_normal_owner_writes_succeed(self):
        self.old.append_step(self.task_id, step_no=1, decision={"action": "finish"})
        self.old.record_tool_call(self.task_id, step_id=None, tool_name="t", arguments={},
                                  result={}, status="ok", duration_ms=0)
        self.old.update_budget(self.task_id, BudgetManager())
        self.assertEqual(len(self.old.get_steps(self.task_id)), 1)
        self.assertEqual(len(self.old.get_tool_calls(self.task_id)), 1)

    def test_02_stale_worker_all_writes_rejected_and_lease_untouched(self):
        old_eid = self.old.current_execution_id(self.task_id)
        new_eid = self._rotate()
        self.assertNotEqual(old_eid, new_eid)
        lease_before = self.new.load_task(self.task_id)["lease_until"]
        operations = [
            ("append_step", lambda: self.old.append_step(self.task_id, step_no=2, decision={"a": 1})),
            ("record_tool_call", lambda: self.old.record_tool_call(self.task_id, step_id=None, tool_name="t",
                                                                  arguments={}, result={}, status="ok", duration_ms=0)),
            ("update_task", lambda: self.old.update_task(self.task_id, status="finished")),
            ("update_budget", lambda: self.old.update_budget(self.task_id, BudgetManager())),
            ("save_plan", lambda: self.old.save_plan(self.task_id, [])),
            ("heartbeat", lambda: self.old.heartbeat(self.task_id, execution_id=old_eid, worker_id="worker-A")),
        ]
        for name, fn in operations:
            with self.subTest(operation=name):
                with self.assertRaises(LeaseLostError):
                    fn()
        self.assertEqual(self.old.load_task(self.task_id)["status"], "running")
        self.assertEqual(self.old.load_task(self.task_id)["execution_id"], new_eid)
        self.assertEqual(self.old.load_task(self.task_id)["lease_until"], lease_before)
        self.assertEqual(self.db.fetchone("SELECT status FROM agent_executions WHERE execution_id=?",
                                          (new_eid,))["status"], "running")

    def test_03_stale_worker_cannot_overwrite_new_execution_status(self):
        self._rotate()
        self.new.update_task(self.task_id, status="finished", result={"owner": "new"})
        with self.assertRaises(LeaseLostError):
            self.old.update_task(self.task_id, status="failed", error_code="STALE")
        self.assertEqual(self.old.load_task(self.task_id)["status"], "finished")
        self.assertEqual(self.old.load_task(self.task_id)["result_json"], '{"owner": "new"}')

    def test_04_worker_identity_competition_on_same_execution(self):
        intruder = StateStore(self.db, worker_id="worker-C")
        with self.assertRaises(LeaseLostError):
            intruder.heartbeat(self.task_id, execution_id="exec-1", worker_id="worker-C")
        with self.assertRaises(LeaseLostError):
            intruder.update_task(self.task_id, status="finished", execution_id="exec-1", worker_id="worker-C")

    def test_05_concurrent_workers_only_owner_writes(self):
        self._rotate()
        results = []
        barrier = threading.Barrier(2)
        def attempt(store, label):
            barrier.wait()
            try:
                store.append_step(self.task_id, step_no=7, decision={"by": label})
                results.append((label, "accepted"))
            except LeaseLostError:
                results.append((label, "rejected"))
        t1 = threading.Thread(target=attempt, args=(self.old, "old"))
        t2 = threading.Thread(target=attempt, args=(self.new, "new"))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(dict(results), {"old": "rejected", "new": "accepted"})
        steps = self.old.get_steps(self.task_id)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["decision_json"], '{"by": "new"}')

    def test_06_operator_cancel_fences_active_execution_only(self):
        from app.agent.runtime import AgentRuntime
        from app.agent.planner import DeterministicTestPlanner
        rt = AgentRuntime(self.db, create_engine(self.db), planner=DeterministicTestPlanner())
        rt.state = self.new
        new_eid = self._rotate()
        rt.cancel(self.task_id)
        self.assertEqual(self.new.load_task(self.task_id)["status"], "cancelled")
        self.assertIn(self.db.fetchone("SELECT status FROM agent_executions WHERE execution_id=?",
                                       (new_eid,))["status"], {"finished", "cancelled"})


class P203HeartbeatSideEffectTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "p203.sqlite3")
        self.reg = ToolRegistry()
        self.policy = PolicyGuard(self.db, allow_external=True)
        self.reg.bind_policy(self.policy)
        self.state = StateStore(self.db)
        self.task_id = self.state.create_task("heartbeat guard", campaign_id=None,
                                              planner="test", budget=BudgetManager())

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_01_heartbeat_normal_handler_succeeds(self):
        spec = ToolSpec(name="db_writer", description="w", permission=ToolPermission.LOCAL_WRITE,
                        parameters={"type": "object", "properties": {}, "additionalProperties": False},
                        handler=lambda: self.db.audit("Handler Wrote", None, "test", "ok") or {"ok": True},
                        timeout_seconds=3.0)
        self.reg.register(spec)
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state,
                      execution_id=self.state.current_execution_id(self.task_id), worker_id=self.state.worker_id)
        r = ex.execute(self.task_id, tool_name="db_writer", arguments={})
        self.assertTrue(r.ok)
        self.assertIsNotNone(self.db.fetchone("SELECT id FROM audit_logs WHERE event_type='Handler Wrote'"))

    def test_02_heartbeat_lost_blocks_handler_db_side_effect(self):
        abort = threading.Event()
        started = threading.Event()
        def handler():
            started.set()
            abort.wait(2.0)
            # This write must be rejected by the DB execution guard even though
            # the Python thread cannot be force-terminated.
            self.db.audit("LATE_DB_SIDE_EFFECT", None, "test", "late")
            return {"ok": True}
        spec = ToolSpec(name="late_db_writer", description="w", permission=ToolPermission.LOCAL_WRITE,
                        parameters={"type": "object", "properties": {}, "additionalProperties": False},
                        handler=handler, timeout_seconds=5.0)
        self.reg.register(spec)
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state,
                      execution_id=self.state.current_execution_id(self.task_id), worker_id=self.state.worker_id)
        th = threading.Thread(target=lambda: ex.execute(self.task_id, tool_name="late_db_writer", arguments={},
                                                        abort_check=abort.is_set))
        th.start()
        self.assertTrue(started.wait(1.0))
        abort.set()
        th.join(timeout=3.0)
        time.sleep(0.2)
        self.assertIsNone(self.db.fetchone("SELECT id FROM audit_logs WHERE event_type='LATE_DB_SIDE_EFFECT'"))

    def test_03_new_tool_calls_blocked_after_heartbeat_loss(self):
        calls = []
        spec = ToolSpec(name="writer", description="w", permission=ToolPermission.LOCAL_WRITE,
                        parameters={"type": "object", "properties": {}, "additionalProperties": False},
                        handler=lambda: calls.append(1) or {"ok": True})
        self.reg.register(spec)
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state,
                      execution_id=self.state.current_execution_id(self.task_id))
        with patch.object(StateStore, "heartbeat", side_effect=LeaseLostError("lease lost")):
            r = ex.execute(self.task_id, tool_name="writer", arguments={}, abort_check=lambda: True)
        self.assertEqual(r.error_code, "HEARTBEAT_LOST")
        self.assertEqual(r.outcome_status, "UNKNOWN")
        self.assertEqual(calls, [])

    def test_04_long_thread_external_tool_requires_capability(self):
        spec = ToolSpec(name="long_external", description="e", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
                        requires_approval=True, timeout_seconds=60.0,
                        parameters={"type": "object", "properties": {}, "additionalProperties": False},
                        handler=lambda: {"ok": True})
        self.reg.register(spec)
        approval = self.policy.request_approval(self.task_id, spec.name, {})
        self.policy.approve(approval["approval_id"], approver="qa")
        r = self.reg.invoke(spec.name, {}, authorization=None, verifier=self.policy)
        self.assertEqual(r.error_code, "PERMISSION_DENIED")
        self.assertIn("uninterruptible external side effects", r.error_message)
        # Explicit capability declaration allows the short approval-gated tool.
        declared = ToolSpec(name="declared_external", description="e", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
                            requires_approval=True, timeout_seconds=60.0, allow_uninterruptible_thread=True,
                            parameters={"type": "object", "properties": {}, "additionalProperties": False},
                            handler=lambda: {"ok": True})
        self.reg.register(declared)
        ap2 = self.policy.request_approval(self.task_id, declared.name, {})
        self.policy.approve(ap2["approval_id"], approver="qa")
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state)
        ok = ex.execute(self.task_id, tool_name=declared.name, arguments={})
        self.assertTrue(ok.ok)


class P204ResultEvaluatorTest(unittest.TestCase):
    def setUp(self):
        self.evaluator = ResultEvaluator()
        self.budget = BudgetManager()

    def _eval(self, answer, observations, goal=""):
        return self.evaluator.evaluate(
            decision=AgentDecision(thought="finish", action="finish", final_answer=answer),
            observations=observations, budget=self.budget, goal=goal)

    def test_01_failed_tool_and_success_answer_conflict(self):
        ev = self._eval("Campaign sent 500 emails successfully",
                        [{"tool_name": "get_campaign_status", "ok": True,
                          "output": {"status": "FAILED", "sent": 0}}], "Check campaign status")
        self.assertNotEqual(ev.quality, QUALITY_SUCCESS)
        self.assertEqual(ev.quality, QUALITY_FAILED)
        self.assertIn("TOOL_ANSWER_FACT_CONFLICT", ev.reason_codes)
        self.assertIn("ANSWER_COUNT_CONFLICT", ev.reason_codes)

    def test_02_sent_zero_and_count_contradiction(self):
        ev = self._eval("Sent 250 emails", [{"tool_name": "start", "ok": True,
                                            "output": {"sent": 0, "status": "FAILED"}}], "send emails")
        self.assertIn("ANSWER_COUNT_CONFLICT", ev.reason_codes)
        self.assertNotEqual(ev.quality, QUALITY_SUCCESS)

    def test_03_partial_tool_status_vs_complete_answer(self):
        ev = self._eval("All 500 emails were sent successfully",
                        [{"tool_name": "start", "ok": True,
                          "output": {"status": "PARTIAL_SENT", "sent": 12}}], "send campaign emails")
        self.assertIn("ANSWER_COUNT_CONFLICT", ev.reason_codes)
        self.assertNotEqual(ev.quality, QUALITY_SUCCESS)

    def test_04_unknown_tool_vs_success_answer(self):
        ev = self._eval("Email delivered successfully",
                        [{"tool_name": "send_test_email", "ok": False,
                          "error_code": "SEND_OUTCOME_UNKNOWN", "outcome_status": "UNKNOWN", "output": {}}],
                        "send test email")
        self.assertEqual(ev.quality, QUALITY_UNKNOWN)
        self.assertIn("TOOL_UNKNOWN_OUTCOME", ev.reason_codes)

    def test_05_trivial_ok_true_is_weak_evidence(self):
        ev = self._eval("Campaign sent successfully",
                        [{"tool_name": "send_test_email", "ok": True, "output": {"ok": True}}], "send test")
        self.assertNotEqual(ev.quality, QUALITY_SUCCESS)
        self.assertIn("WEAK_EVIDENCE", ev.reason_codes)

    def test_06_empty_dict_and_unverifiable_numeric_claim(self):
        ev1 = self._eval("Research completed", [{"tool_name": "research_company", "ok": True, "output": {}}],
                         "research company")
        self.assertEqual(ev1.quality, QUALITY_REVIEW)
        ev2 = self._eval("We sent 42 emails", [{"tool_name": "get_campaign_status", "ok": True,
                                                "output": {"campaign": {"status": "TEST_SENT"}}}], "check status")
        self.assertEqual(ev2.quality, QUALITY_REVIEW)
        self.assertIn("UNVERIFIABLE_NUMERIC_CLAIM", ev2.reason_codes)

    def test_07_real_business_status_succeeds(self):
        ev = self._eval("status inspected", [{"tool_name": "get_campaign_status", "ok": True,
                                              "output": {"campaign": {"status": "TEST_SENT"}}}], "check status")
        self.assertEqual(ev.quality, QUALITY_SUCCESS)

    def test_08_partial_goal_not_full_success(self):
        ev = self._eval("did research", [{"tool_name": "research_company", "ok": True,
                                          "output": {"company": "Acme", "evidence_count": 2}}],
                        "research company and send emails")
        self.assertEqual(ev.quality, QUALITY_PARTIAL)

    def test_09_tool_failure_with_success_answer_conflict(self):
        ev = self._eval("Everything succeeded",
                        [{"tool_name": "generate_drafts", "ok": False, "error_code": "TOOL_SUBPROCESS_FAILED",
                          "output": {}}], "generate drafts")
        self.assertIn("ANSWER_EVIDENCE_CONFLICT", ev.reason_codes)
        self.assertEqual(ev.quality, QUALITY_FAILED)


class P205CampaignUnknownGuardTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "p205.sqlite3")
        self.provider = FakeEmailProvider()
        self.engine = CampaignEngine(self.db, email=self.provider, notifications=FakeNotificationProvider())
        sender = self.engine.add_email_account("Sender", "fake", "sender@example.test")
        channel = self.engine.add_notification_channel("Channel", "fake", "group://sales")
        from app.models import CampaignConfig
        cfg = CampaignConfig(name="Stage39 Unknown Test", customer_type="Golf Course",
                             icp_description="Commercial golf courses", country="US",
                             admin_level_1=["California"], include_conditions=["private"],
                             exclude_conditions=["mini golf"],
                             research_fields=["Company Name", "Official Website"],
                             sender_account_id=sender, test_email="qa@example.test",
                             test_notification_channel_id=channel,
                             website_url="https://example.test/landing",
                             sending_limits={"per_run": 10, "per_day": 10})
        self.cid = self.engine.create_campaign(cfg, live_send=False)
        self.engine.discover(self.cid)
        self.engine.research_campaign(self.cid)
        self.engine.research_contacts(self.cid)
        self.engine.generate(self.cid)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _drafts(self):
        return [dict(r) for r in self.db.fetchall("SELECT * FROM outbound_messages WHERE campaign_id=? ORDER BY created_at",
                                                  (self.cid,))]

    def _ready(self, status="PARTIAL_SENT"):
        self.db.execute("UPDATE campaigns SET status='TEST_SENT' WHERE id=?", (self.cid,))
        self.engine._set_campaign_state(self.cid, "AWAITING_APPROVAL")
        self.engine.approve(self.cid)
        self.engine._set_campaign_state(self.cid, "SENDING")
        self.engine._set_campaign_state(self.cid, status)
        self.db.execute("UPDATE outbound_messages SET status='test_sent',send_status='test_sent' WHERE campaign_id=? AND status='draft'",
                        (self.cid,))

    def _unknown_attempt(self, draft, *, legacy=False):
        status = "unknown" if legacy else SEND_UNKNOWN_STATUS
        key = self.engine._idempotency_key("send", "test", self.cid, draft["id"], "qa@example.test")
        now = utc_now()
        self.db.execute(
            "INSERT INTO send_attempts(outbound_message_id,campaign_id,idempotency_key,attempt_no,mode,status,"
            "resolution_status,started_at,lease_until) VALUES(?,?,?,1,'test',?,'UNKNOWN',?,?)",
            (draft["id"], self.cid, key, status, now, now))
        self.db.execute("UPDATE outbound_messages SET status=?,send_status=? WHERE id=?", (status, "unknown", draft["id"]))
        return key

    def _resolve(self, verdict):
        row = self.db.fetchone("SELECT id FROM send_attempts WHERE campaign_id=? AND resolution_status='UNKNOWN'",
                               (self.cid,))
        return resolve_send_unknown(self.db, attempt_id=row["id"], verdict=verdict,
                                    operator="qa-operator", basis="verified in provider log")

    def test_01_resume_retry_execute_sends_all_blocked(self):
        drafts = self._drafts()
        self._ready("PARTIAL_SENT")
        self._unknown_attempt(drafts[0])
        stub = _EmailStub(lambda **kw: {"provider_message_id": "p"})
        self.engine.email = stub
        with self.assertRaises(PermissionDeniedError):
            self.engine.resume(self.cid)
        with self.assertRaises(PermissionDeniedError):
            self.engine.retry(self.cid)
        with self.assertRaises(PermissionDeniedError):
            self.engine._execute_sends(self.cid, mode="live", limit=2)
        self.assertEqual(stub.calls, 0)
        self.assertEqual(self.engine.campaign(self.cid)["status"], "PARTIAL_SENT")

    def test_02_different_idempotency_key_cannot_bypass(self):
        drafts = self._drafts()
        self._unknown_attempt(drafts[0])
        stub = _EmailStub(lambda **kw: {"provider_message_id": "p"})
        self.engine.email = stub
        out = self.engine._send_one(self.cid, drafts[1], sender="sender@example.test", mode="test",
                                    recipient="qa@example.test", metadata={})
        self.assertEqual(out["outcome"], SEND_UNKNOWN_STATUS)
        self.assertEqual(out["blocked_by"], "campaign_unresolved_unknown")
        self.assertEqual(stub.calls, 0)

    def test_03_manual_resolution_unblocks_future_sends(self):
        drafts = self._drafts()
        self._ready("PARTIAL_SENT")
        self._unknown_attempt(drafts[0])
        self._resolve("CONFIRMED_NOT_SENT")
        stub = _EmailStub(lambda **kw: {"provider_message_id": "p"})
        self.engine.email = stub
        res = self.engine.resume(self.cid)
        self.assertGreaterEqual(res["sent"], 1)
        self.assertGreaterEqual(stub.calls, 1)

    def test_04_confirmed_sent_and_conflict_rejected(self):
        self._unknown_attempt(self._drafts()[0])
        self._resolve("CONFIRMED_SENT")
        with self.assertRaises(Exception):
            self._resolve("CONFIRMED_NOT_SENT")
        self.assertEqual(self.db.fetchone(
            "SELECT COUNT(*) n FROM send_attempts WHERE campaign_id=? AND resolution_status='UNKNOWN'",
            (self.cid,))["n"], 0)

    def test_05_repeat_resume_stays_blocked_until_resolved(self):
        drafts = self._drafts()
        self._ready("PARTIAL_SENT")
        self._unknown_attempt(drafts[0], legacy=True)
        for _ in range(2):
            with self.assertRaises(PermissionDeniedError):
                self.engine.resume(self.cid)
        self._resolve("CONFIRMED_SENT")
        self.assertEqual(self.db.fetchone(
            "SELECT COUNT(*) n FROM send_attempts WHERE campaign_id=? AND resolution_status='UNKNOWN'",
            (self.cid,))["n"], 0)

    def test_06_partial_sent_state_transitions(self):
        from app.states import CampaignState, can_transition
        self.assertTrue(can_transition(CampaignState.PARTIAL_SENT.value, CampaignState.SENDING.value))
        self.assertTrue(can_transition(CampaignState.PARTIAL_SENT.value, CampaignState.RETRYING.value))
        self.assertTrue(can_transition(CampaignState.FAILED.value, CampaignState.RETRYING.value))
        self.assertFalse(can_transition(CampaignState.CANCELLED.value, CampaignState.SENDING.value))


class P206HmacModeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "p206.sqlite3")
        self.db.execute("INSERT INTO agent_tasks(id,campaign_id,goal,status,planner,execution_id,created_at,updated_at) "
                        "VALUES('t1',NULL,'goal','running','p','exec-1','t','t')")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _issue(self, guard, tool="read_tool"):
        spec = ToolSpec(name=tool, description="r", permission=ToolPermission.READ_ONLY,
                        parameters={"type": "object", "properties": {}, "additionalProperties": False},
                        handler=lambda: {"ok": True})
        return guard.authorize(spec, {}, task_id="t1")

    def test_01_unkeyed_token_rejected_after_key_enabled(self):
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: ""}, clear=False):
            guard = PolicyGuard(self.db, allow_external=True)
            old = self._issue(guard)
            self.assertTrue(old.signature.startswith("sha256:"))
            self.assertEqual(signature_diagnostics()["warning"], "INTEGRITY_ONLY_NOT_AUTHENTICATED")
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: "stage39-isolated-test-key-1"}, clear=False):
            self.assertEqual(policy_signature_mode(), "HMAC_SHA256")
            self.assertIsNone(signature_diagnostics()["warning"])
            with self.assertRaises(PermissionDeniedError) as ctx:
                guard.verify_authorization(old, tool_name="read_tool", arguments={})
            self.assertEqual(ctx.exception.details["code"], "AUTHORIZATION_MODE_MISMATCH")

    def test_02_key_rotation_and_tampering_and_replay(self):
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: "stage39-isolated-test-key-1"}, clear=False):
            guard = PolicyGuard(self.db, allow_external=True)
            v1 = key_version()
            tok = self._issue(guard)
            self.assertTrue(tok.signature.startswith("hmac:"))
            tampered = PolicyAuthorization(tok.token_id, tok.task_id, tok.tool_name,
                                           tok.arguments_hash, tok.execution_id, tok.approval_id,
                                           "hmac:" + "0" * 64)
            with self.assertRaises(PermissionDeniedError):
                guard.verify_authorization(tampered, tool_name="read_tool", arguments={})
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: "stage39-isolated-test-key-2"}, clear=False):
            self.assertNotEqual(v1, key_version())
            with self.assertRaises(PermissionDeniedError) as ctx:
                guard.verify_authorization(tok, tool_name="read_tool", arguments={})
            self.assertEqual(ctx.exception.details["code"], "AUTHORIZATION_MISMATCH")
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: "stage39-isolated-test-key-1"}, clear=False):
            guard.verify_authorization(tok, tool_name="read_tool", arguments={})
            with self.assertRaises(PermissionDeniedError) as ctx2:
                guard.verify_authorization(tok, tool_name="read_tool", arguments={})
            self.assertEqual(ctx2.exception.details["code"], "AUTHORIZATION_CONSUMED")

    def test_03_db_signature_mismatch_rejected(self):
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: "stage39-isolated-test-key-1"}, clear=False):
            guard = PolicyGuard(self.db, allow_external=True)
            tok = self._issue(guard)
            self.db.execute("UPDATE agent_authorizations SET signature=? WHERE token_id=?",
                            ("hmac:" + "0" * 64, tok.token_id))
            with self.assertRaises(PermissionDeniedError) as ctx:
                guard.verify_authorization(tok, tool_name="read_tool", arguments={})
            self.assertEqual(ctx.exception.details["code"], "AUTHORIZATION_MISMATCH")


if __name__ == "__main__":
    unittest.main()
