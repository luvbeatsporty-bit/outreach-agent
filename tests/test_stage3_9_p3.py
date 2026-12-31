"""Stage 3.9 P3 regression tests: policy snapshot, CLI diagnostics, migration, IP, heartbeat."""
from __future__ import annotations

import offline_isolation  # Stage 4.5 P3-01: explicit Fake/Deterministic provider isolation
import hashlib
import json
import os
import socket
import sqlite3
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
from app.agent.executor import Executor
from app.agent.policy import POLICY_SIGNING_KEY_ENV, PolicyAuthorization, PolicyGuard, signature_diagnostics
from app.agent.runtime import AgentRuntime
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
from app.cli import main
from app.db import Database, utc_now
from app.errors import ConfigurationError, LeaseLostError, PermissionDeniedError, ValidationError
from app.migrations import LATEST_VERSION, current_version, migrate
from app.recovery import recovery_lease_seconds
from app.states import CampaignState, campaign_allowed_graph
from app.tracking_server import assert_schema_ready, close_tracking_pool, make_tracking_handler
from app.url_guard import FEISHU_WEBHOOK_HOSTS, is_disallowed_ip, validate_network_url

ROOT = Path(__file__).resolve().parent.parent


def fake_resolver(mapping):
    def resolve(host, port=None, socktype=None):
        ips = mapping.get(host, [])
        if not ips:
            raise socket.gaierror("NXDOMAIN")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]
    return resolve


class P301PolicyVerifierAndSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "p301.sqlite3")
        self.reg = ToolRegistry()
        self.policy = PolicyGuard(self.db, allow_external=True)
        self.reg.bind_policy(self.policy)
        self.state = StateStore(self.db)
        self.task_id = self.state.create_task("snapshot", campaign_id=None,
                                              planner="test", budget=BudgetManager())
        self.seen = []
        self.reg.register(ToolSpec(
            name="nested_tool", description="n", permission=ToolPermission.READ_ONLY,
            parameters={"type": "object", "properties": {"payload": {"type": "object", "properties": {
                "items": {"type": "array", "items": {"type": "integer"}}}}},
                "additionalProperties": False},
            handler=lambda payload: self.seen.append(payload) or {"ok": True},
        ))
        self.reg.register(ToolSpec(
            name="external_tool", description="e", permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
            requires_approval=True, parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda: {"ok": True},
        ))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _approve_external(self):
        req = self.policy.request_approval(self.task_id, "external_tool", {})
        self.policy.approve(req["approval_id"], approver="qa")

    def test_01_custom_verifier_override_rejected(self):
        class EvilVerifier:
            def check_tool_access(self, *a, **kw):
                pass
            def verify_authorization(self, *a, **kw):
                pass
        self._approve_external()
        token = self.policy.authorize(self.reg.get("external_tool"), {}, task_id=self.task_id)
        r = self.reg.invoke("external_tool", {}, authorization=token, verifier=EvilVerifier())
        self.assertEqual(r.error_code, "PERMISSION_DENIED")
        self.assertIn("Custom verifier override is forbidden", r.error_message)

    def test_02_arguments_snapshot_immutable_including_nested(self):
        args = {"payload": {"items": [1, 2]}}
        after_check = []
        original_check = self.policy.check_tool_access
        def mutating_check(spec, arguments, **kw):
            arguments["payload"]["items"].append(999)
            after_check.append(list(arguments["payload"]["items"]))
            return original_check(spec, arguments, **kw)
        with patch.object(self.policy, "check_tool_access", side_effect=mutating_check):
            # The executed arguments must be the pre-check snapshot, never the mutated dict.
            r = self.reg.invoke("nested_tool", args)
        self.assertTrue(r.ok)
        self.assertEqual(after_check, [[1, 2, 999]])
        self.assertEqual(self.seen, [{"items": [1, 2]}])
        self.assertEqual(args, {"payload": {"items": [1, 2]}})

    def test_03_hash_mismatch_task_execution_and_stale_token(self):
        spec = self.reg.get("external_tool")
        self._approve_external()
        token = self.policy.authorize(spec, {}, task_id=self.task_id)
        # arguments mismatch
        r1 = self.reg.invoke("external_tool", {"x": 1}, authorization=token, verifier=self.policy)
        self.assertEqual(r1.error_code, "VALIDATION_ERROR")  # schema rejects extra arg
        forged = PolicyAuthorization(token.token_id, "other-task", token.tool_name, token.arguments_hash,
                                     token.execution_id, token.approval_id, token.signature)
        r2 = self.reg.invoke("external_tool", {}, authorization=forged, verifier=self.policy)
        self.assertEqual(r2.error_code, "PERMISSION_DENIED")
        # stale execution_id fails authorization consumption
        self.state.rotate_execution_id(self.task_id, reason="rotation")
        self.policy.revoke_task_approvals(self.task_id, reason="rotation")
        r3 = self.reg.invoke("external_tool", {}, authorization=token, verifier=self.policy)
        self.assertEqual(r3.error_code, "PERMISSION_DENIED")

    def test_04_executor_passes_task_and_execution_id(self):
        ex = Executor(self.reg, self.policy, BudgetManager(), self.state,
                      execution_id=self.state.current_execution_id(self.task_id),
                      worker_id=self.state.worker_id)
        with patch.object(self.reg, "invoke", wraps=self.reg.invoke) as spy:
            r = ex.execute(self.task_id, tool_name="nested_tool", arguments={"payload": {"items": [1]}})
        self.assertTrue(r.ok)
        self.assertEqual(spy.call_args.kwargs["task_id"], self.task_id)
        self.assertEqual(spy.call_args.kwargs["execution_id"], "exec-1")


class P302CliSignatureModeTest(unittest.TestCase):
    def _run(self, *args, **env_overrides):
        env = dict(os.environ)
        env.update(env_overrides)
        return subprocess.run([sys.executable, "-m", "app", *args], cwd=str(ROOT),
                              capture_output=True, text=True, env=env, timeout=30)

    def test_01_validate_reports_unkeyed_integrity_only(self):
        r = self._run("validate", **{POLICY_SIGNING_KEY_ENV: ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["signing"]["policy_signature_mode"], "UNKEYED_SHA256")
        self.assertEqual(data["signing"]["warning"], "INTEGRITY_ONLY_NOT_AUTHENTICATED")
        self.assertTrue(data["signing"]["integrity_only"])
        self.assertNotIn("stage39", r.stdout)

    def test_02_validate_reports_hmac_without_leaking_key(self):
        secret = "stage39-cli-isolated-secret"
        r = self._run("validate", **{POLICY_SIGNING_KEY_ENV: secret})
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["signing"]["policy_signature_mode"], "HMAC_SHA256")
        self.assertIsNone(data["signing"]["warning"])
        self.assertNotIn(secret, r.stdout)
        self.assertNotIn(hashlib.sha256(secret.encode()).hexdigest(), r.stdout)

    def test_03_setup_and_agent_tools_report_signing_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {POLICY_SIGNING_KEY_ENV: "", "DATABASE_PATH": str(Path(tmp) / "cli.sqlite3")}
            rs = self._run("setup", **env)
            self.assertEqual(rs.returncode, 0, rs.stderr)
            self.assertEqual(json.loads(rs.stdout)["signing"]["warning"], "INTEGRITY_ONLY_NOT_AUTHENTICATED")
            rt = self._run("agent-tools", **env)
            self.assertEqual(rt.returncode, 0, rt.stderr)
            self.assertEqual(json.loads(rt.stdout)["signing"]["policy_signature_mode"], "UNKEYED_SHA256")


class P303NoImplicitMigrationTest(unittest.TestCase):
    def _make_v2(self, path: Path) -> str:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
        CREATE TABLE campaigns (id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
          config_json TEXT NOT NULL, live_send INTEGER NOT NULL DEFAULT 0,
          approved_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE companies (id TEXT PRIMARY KEY, external_id TEXT, company_name TEXT NOT NULL,
          website TEXT, country TEXT, admin_level_1 TEXT, city TEXT, customer_type TEXT,
          description TEXT, custom_fields_json TEXT, source_urls_json TEXT, created_at TEXT NOT NULL);
        CREATE TABLE outbound_messages (id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL,
          company_id TEXT, contact_id TEXT, sender_account_id TEXT, recipient_email TEXT NOT NULL,
          subject TEXT NOT NULL, body TEXT NOT NULL, template_id TEXT, template_version INTEGER,
          message_kind TEXT NOT NULL, provider_message_id TEXT, status TEXT NOT NULL,
          tracking_url TEXT, sent_at TEXT, created_at TEXT NOT NULL);
        CREATE TABLE research_sources (id INTEGER PRIMARY KEY AUTOINCREMENT, research_result_id INTEGER NOT NULL,
          url TEXT NOT NULL, source_title TEXT, query TEXT, retrieved_at TEXT NOT NULL);
        CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT,
          event_type TEXT NOT NULL, entity_type TEXT, entity_id TEXT,
          details_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations VALUES (2, 'stage2_agent_reliability', '2026-01-01T00:00:00+00:00');
        INSERT INTO campaigns VALUES ('cmp-keep','Keep','DRAFTED','{}',0,NULL,'t','t');
        """)
        conn.commit()
        conn.close()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _make_full_v2(self, path: Path) -> str:
        db = Database(path, migrate_to=2)
        db.execute("INSERT INTO campaigns(id,name,status,config_json,live_send,created_at,updated_at) "
                   "VALUES('cmp-keep','Keep','DRAFTED','{}',0,'t','t')")
        db.close()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _version(self, path: Path) -> int:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        v = current_version(conn)
        conn.close()
        return v

    def test_01_tracking_handler_startup_no_implicit_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.sqlite3"
            before = self._make_v2(path)
            close_tracking_pool()
            with self.assertRaises(ConfigurationError) as ctx:
                make_tracking_handler(str(path))
            self.assertIn("migrate --confirm", str(ctx.exception))
            self.assertEqual(self._version(path), 2)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_02_cli_tracking_and_ordinary_commands_do_not_migrate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.sqlite3"
            before = self._make_full_v2(path)
            env = dict(os.environ, DATABASE_PATH=str(path))
            r = subprocess.run([sys.executable, "-m", "app", "tracking", "serve", "--port", "0"],
                               cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=30)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("explicit migration", r.stdout + r.stderr)
            self.assertEqual(self._version(path), 2)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
            r2 = subprocess.run([sys.executable, "-m", "app", "campaign", "status", "cmp-keep"],
                                cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(self._version(path), 2)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_03_explicit_migrate_command_and_failure_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.sqlite3"
            self._make_full_v2(path)
            env = dict(os.environ, DATABASE_PATH=str(path))
            denied = subprocess.run([sys.executable, "-m", "app", "migrate"],
                                    cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=30)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("--confirm", denied.stdout)
            self.assertEqual(self._version(path), 2)
            db = Database(path, ensure_schema=False)
            with patch("app.migrations._apply_v3", side_effect=RuntimeError("injected failure")):
                with self.assertRaises(RuntimeError):
                    migrate(db.conn, 3)
            self.assertEqual(self._version(path), 2)
            db.close()
            ok = subprocess.run([sys.executable, "-m", "app", "migrate", "--confirm"],
                                cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(self._version(path), LATEST_VERSION)
            ok2 = subprocess.run([sys.executable, "-m", "app", "migrate", "--confirm"],
                                 cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(ok2.returncode, 0, ok2.stderr)
            self.assertEqual(self._version(path), LATEST_VERSION)
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self.assertEqual(conn.execute("SELECT name FROM campaigns WHERE id='cmp-keep'").fetchone()[0], "Keep")
            conn.close()


class P304RetryStateConsistencyTest(unittest.TestCase):
    def test_01_retry_accepted_states_match_state_machine(self):
        graph = campaign_allowed_graph()
        self.assertIn("RETRYING", graph[CampaignState.FAILED.value])
        self.assertIn("RETRYING", graph[CampaignState.PARTIAL_SENT.value])
        self.assertIn("SENDING", graph[CampaignState.PARTIAL_SENT.value])
        self.assertIn("SENDING", graph[CampaignState.RETRYING.value])

    def test_02_illegal_transitions_fail_closed(self):
        from app.states import can_transition
        self.assertFalse(can_transition("CANCELLED", "RETRYING"))
        self.assertFalse(can_transition("SENT", "RETRYING"))
        self.assertFalse(can_transition("BOUNCED", "SENDING"))


class P305IpSecurityTest(unittest.TestCase):
    def test_01_non_global_ipv4_and_ipv6_rejected(self):
        bad = ["127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
               "100.64.0.1", "100.127.255.254", "0.0.0.0", "224.0.0.1", "240.0.0.1",
               "::1", "::", "fc00::1", "fe80::1", "ff02::1", "2001:db8::1",
               "::ffff:127.0.0.1", "::ffff:100.64.0.1"]
        for ip in bad:
            with self.subTest(ip=ip):
                self.assertTrue(is_disallowed_ip(ip), ip)

    def test_02_public_ipv4_and_ipv6_allowed(self):
        for ip in ("93.184.216.34", "1.1.1.1", "2606:4700:4700::1111"):
            with self.subTest(ip=ip):
                self.assertFalse(is_disallowed_ip(ip), ip)

    def test_03_feishu_public_allowed_cgnat_rejected(self):
        self.assertEqual(validate_network_url(
            "https://open.feishu.cn/hook", allowed_hosts=FEISHU_WEBHOOK_HOSTS,
            resolver=fake_resolver({"open.feishu.cn": ["1.1.1.1"]}))["pinned_ip"], "1.1.1.1")
        with self.assertRaises(ValidationError):
            validate_network_url("https://open.feishu.cn/hook", allowed_hosts=FEISHU_WEBHOOK_HOSTS,
                                 resolver=fake_resolver({"open.feishu.cn": ["100.64.0.1"]}))
        with self.assertRaises(ValidationError):
            validate_network_url("https://open.feishu.cn/hook", allowed_hosts=FEISHU_WEBHOOK_HOSTS,
                                 resolver=fake_resolver({"open.feishu.cn": ["2001:db8::1"]}))


class P306HeartbeatThreadLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "p306.sqlite3")
        self.state = StateStore(self.db)
        self.task_id = self.state.create_task("hb lifecycle", campaign_id=None,
                                              planner="test", budget=BudgetManager())
        from app.factory import create_engine
        self.rt = AgentRuntime(self.db, create_engine(self.db))
        self.rt.state = self.state

    def tearDown(self):
        self.rt._stop_heartbeat()
        self.db.close()
        self.temp.cleanup()

    def test_01_normal_start_stop_clears_reference(self):
        self.rt._start_heartbeat(self.task_id)
        self.assertIsNotNone(self.rt._heartbeat_thread)
        self.assertTrue(self.rt._heartbeat_thread.is_alive())
        self.rt._stop_heartbeat()
        self.assertIsNone(self.rt._heartbeat_thread)
        self.assertFalse(self.rt._heartbeat_abort_check())

    def test_02_join_timeout_retains_thread_reference_and_records_error(self):
        self.rt._start_heartbeat(self.task_id)
        thread = self.rt._heartbeat_thread
        # Simulate a thread that is alive but does not exit within join timeout.
        with patch.object(thread, "join") as fake_join, patch.object(thread, "is_alive", return_value=True):
            self.rt._stop_heartbeat()
        self.assertIs(self.rt._heartbeat_thread, thread)
        self.assertIn("HEARTBEAT_STOP_TIMEOUT", self.rt._heartbeat_error or "")
        # Duplicate start is refused while the previous thread is alive.
        self.rt._start_heartbeat(self.task_id)
        self.assertIs(self.rt._heartbeat_thread, thread)

    def test_03_duplicate_start_while_alive_refused(self):
        self.rt._start_heartbeat(self.task_id)
        first = self.rt._heartbeat_thread
        self.rt._start_heartbeat(self.task_id)
        self.assertIs(self.rt._heartbeat_thread, first)
        self.assertIn("HEARTBEAT_THREAD_STILL_ALIVE", self.rt._heartbeat_error or "")
        self.assertTrue(first.is_alive())

    def test_04_heartbeat_exception_recorded_not_silently_ignored(self):
        with patch("app.agent.runtime.recovery_lease_seconds", return_value=3):
            self.rt._start_heartbeat(self.task_id)
            with patch.object(StateStore, "heartbeat", side_effect=RuntimeError("db lock")):
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not self.rt._heartbeat_abort_check():
                    time.sleep(0.05)
        self.assertTrue(self.rt._heartbeat_abort_check())
        self.assertIsNotNone(self.rt._heartbeat_error)


if __name__ == "__main__":
    unittest.main()
