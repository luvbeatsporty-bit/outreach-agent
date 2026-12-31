"""Stage 3.5 P2 remediation tests: hard timeout, crash recovery, read-only CLI, evaluator (offline)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from app.agent.budget import BudgetConfig, BudgetManager
from app.agent.executor import Executor
from app.agent.policy import PolicyGuard
from app.agent.state import StateStore
from app.agent.tools import ToolPermission, ToolRegistry, ToolSpec
from app.db import Database

ROOT = Path(__file__).resolve().parents[1]


class HardTimeoutTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "timeout.sqlite3")
        self.state = StateStore(self.db)
        self.budget = BudgetManager()
        self.task_id = self.state.create_task("timeout", campaign_id=None, planner="p", budget=self.budget)
        self.policy = PolicyGuard(self.db)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _executor(self, reg):
        return Executor(reg, self.policy, self.budget, self.state)

    def _subprocess_tool(self, name: str, code: str, timeout: float = 0.25) -> ToolRegistry:
        reg = ToolRegistry()
        reg.register(ToolSpec(
            name=name, description="subprocess", permission=ToolPermission.READ_ONLY,
            parameters={"type": "object", "properties": {}},
            handler=lambda: None, execution_mode="subprocess",
            command=[sys.executable, "-c", code], timeout_seconds=timeout,
        ))
        return reg

    def test_01_in_process_completion(self):
        reg = ToolRegistry()
        reg.register(ToolSpec(name="fast", description="", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {}}, handler=lambda: {"done": True}))
        result = self._executor(reg).execute(self.task_id, tool_name="fast", arguments={})
        self.assertTrue(result.ok)
        self.assertEqual(result.outcome_status, "OK")
        self.assertEqual(result.output, {"done": True})

    def test_02_in_process_timeout_returns_unknown_without_blocking(self):
        reg = ToolRegistry()
        calls = []
        reg.register(ToolSpec(name="slow", description="", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {}},
                              handler=lambda: (calls.append(1), time.sleep(0.6), {"done": True})[2],
                              timeout_seconds=0.05))
        t0 = time.monotonic()
        result = self._executor(reg).execute(self.task_id, tool_name="slow", arguments={})
        wall = time.monotonic() - t0
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(result.outcome_status, "UNKNOWN")
        self.assertFalse(result.terminated)
        self.assertLess(wall, 0.35)
        self.assertEqual(self.db.fetchone("SELECT outcome_status,terminated FROM agent_tool_calls WHERE task_id=?", (self.task_id,))["outcome_status"], "UNKNOWN")
        # No automatic retry on UNKNOWN.
        self.assertLessEqual(len(calls), 1)

    def test_03_subprocess_hard_timeout_terminates_child(self):
        marker = Path(self.temp.name) / "child.pid"
        code = (
            "import os, time, pathlib; "
            f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); "
            "time.sleep(10)"
        )
        reg = self._subprocess_tool("hang", code, timeout=0.3)
        t0 = time.monotonic()
        result = self._executor(reg).execute(self.task_id, tool_name="hang", arguments={})
        wall = time.monotonic() - t0
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "TOOL_TIMEOUT_TERMINATED")
        self.assertEqual(result.outcome_status, "TERMINATED")
        self.assertTrue(result.terminated)
        self.assertLess(wall, 2.0)
        pid = int(marker.read_text())
        # Verify the child process is gone (no lingering side effect worker).
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_04_subprocess_external_side_effect_before_timeout_not_retried(self):
        marker = Path(self.temp.name) / "side_effect.txt"
        code = (
            "import pathlib, time; "
            f"pathlib.Path({str(marker)!r}).write_text('executed-once'); "
            "time.sleep(10)"
        )
        reg = self._subprocess_tool("side_effect", code, timeout=0.3)
        spec = reg.get("side_effect")
        reg._tools["side_effect"] = ToolSpec(
            name=spec.name, description=spec.description, permission=ToolPermission.EXTERNAL_SIDE_EFFECT,
            parameters=spec.parameters, handler=spec.handler, execution_mode="subprocess",
            command=spec.command, timeout_seconds=0.3, requires_approval=True,
        )
        approving = PolicyGuard(self.db, allow_external=True)
        req = approving.request_approval(self.task_id, "side_effect", {})
        approving.approve(req["approval_id"], approver="qa")
        executor = Executor(reg, approving, self.budget, self.state)
        result = executor.execute(self.task_id, tool_name="side_effect", arguments={})
        self.assertEqual(result.error_code, "TOOL_TIMEOUT_TERMINATED")
        self.assertTrue(result.terminated)
        self.assertEqual(marker.read_text(), "executed-once")
        # Second attempt requires a fresh approval: no auto-retry of possibly executed side effect.
        second = executor.execute(self.task_id, tool_name="side_effect", arguments={})
        self.assertEqual(second.error_code, "PERMISSION_DENIED")
        self.assertEqual(marker.read_text(), "executed-once")

    def test_05_subprocess_success_returns_json_output(self):
        reg = self._subprocess_tool("ok", "print('{\"ok\": true, \"value\": 7}')")
        result = self._executor(reg).execute(self.task_id, tool_name="ok", arguments={})
        self.assertTrue(result.ok)
        self.assertEqual(result.output, {"ok": True, "value": 7})

    def test_06_cancel_before_start_and_during_execution(self):
        reg = ToolRegistry()
        calls = []
        reg.register(ToolSpec(name="cancellable", description="", permission=ToolPermission.READ_ONLY,
                              parameters={"type": "object", "properties": {}},
                              handler=lambda: (calls.append(1), time.sleep(0.3), {"ok": True})[2],
                              timeout_seconds=2.0))
        before = self._executor(reg).execute(self.task_id, tool_name="cancellable", arguments={}, cancel_check=lambda: True)
        self.assertEqual(before.error_code, "CANCELLED")
        self.assertEqual(before.outcome_status, "CANCELLED")
        self.assertEqual(calls, [])
        started = time.monotonic()
        during = self._executor(reg).execute(self.task_id, tool_name="cancellable", arguments={},
                                             cancel_check=lambda: time.monotonic() - started > 0.05)
        self.assertEqual(during.error_code, "CANCELLED")
        self.assertEqual(during.outcome_status, "UNKNOWN")
        self.assertFalse(during.terminated)
        self.assertLess(time.monotonic() - started, 0.3)


class ReadOnlyCliTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, *args, db_path):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", AI_PROVIDER="none", EMAIL_PROVIDER="fake",
                   NOTIFICATION_PROVIDER="fake", DATABASE_PATH=str(db_path))
        return subprocess.run([sys.executable, "-m", "app", *args], cwd=ROOT, env=env, capture_output=True, text=True)

    def test_01_missing_db_status_trace_tools_create_nothing(self):
        db_path = self.dir / "missing.sqlite3"
        for cmd in (("agent-status", "nonexistent"), ("agent-trace", "nonexistent")):
            r = self._run(*cmd, db_path=db_path)
            self.assertEqual(r.returncode, 2)
            self.assertEqual(json.loads(r.stdout)["code"], "CONFIGURATION_ERROR")
            self.assertFalse(db_path.exists())
        r = self._run("agent-tools", db_path=db_path)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads(r.stdout)["tools"]), 17)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_02_existing_db_readonly_query_does_not_modify_or_migrate(self):
        db_path = self.dir / "v1.sqlite3"
        db = Database(db_path, migrate_to=1)
        db.close()
        before = db_path.read_bytes()
        r = self._run("agent-status", "nonexistent", db_path=db_path)
        self.assertEqual(r.returncode, 2)
        self.assertIn(json.loads(r.stdout)["code"], {"DATABASE_ERROR", "VALIDATION_ERROR", "KeyError"})
        self.assertEqual(db_path.read_bytes(), before)
        ro = Database(db_path, readonly=True)
        from app.migrations import current_version
        self.assertEqual(current_version(ro.conn), 1)
        self.assertIsNone(ro.fetchone("SELECT name FROM sqlite_master WHERE type='table' AND name='agent_tasks'"))
        with self.assertRaises(Exception):
            ro.execute("CREATE TABLE should_not_exist (id INTEGER)")
        with self.assertRaises(Exception):
            with ro.transaction():
                pass
        ro.close()
        self.assertEqual(db_path.read_bytes(), before)


class DockerHardeningTest(unittest.TestCase):
    def setUp(self):
        self.root = ROOT
        self.dockerfile = (self.root / "Dockerfile").read_text(encoding="utf-8")
        self.compose = (self.root / "docker-compose.yml").read_text(encoding="utf-8")
        self.dockerignore = (self.root / ".dockerignore").read_text(encoding="utf-8")
        self.gitignore = (self.root / ".gitignore").read_text(encoding="utf-8")

    def test_01_non_root_user_and_minimal_privileges(self):
        self.assertIn("USER 10001:10001", self.dockerfile)
        self.assertIn("groupadd --system --gid 10001 outreach", self.dockerfile)
        self.assertIn("useradd --system --uid 10001", self.dockerfile)
        self.assertIn("chmod 750 /app/data /app/tmp", self.dockerfile)
        self.assertNotIn("chmod 777", self.dockerfile)
        self.assertNotIn("ARG ", self.dockerfile)
        self.assertIn('user: "10001:10001"', self.compose)
        self.assertIn("read_only: true", self.compose)
        self.assertIn("no-new-privileges:true", self.compose)
        self.assertIn("- ALL", self.compose)
        self.assertIn("/app/tmp:uid=10001,gid=10001,mode=0750", self.compose)
        self.assertIn("required: false", self.compose)

    def test_02_ignore_rules_protect_secrets_and_databases(self):
        for needles in (".env", "*.db", "*.sqlite3", "data/*", "*.csv", "*.log", "dist/", ".workbuddy/"):
            self.assertIn(needles, self.gitignore.splitlines())
        self.assertIn("!.env.example", self.gitignore.splitlines())
        self.assertIn("!data/campaign.config.example.json", self.gitignore.splitlines())
        self.assertIn("OUTREACH_AGENT_STAGE*_REPORT.md", self.dockerignore)
        self.assertIn(".workbuddy/", self.dockerignore)
        self.assertIn("*.key", self.dockerignore)
        self.assertIn("*.pem", self.dockerignore)
        self.assertIn("!data/campaign.config.example.json", self.dockerignore)

    def test_03_whitelist_copy_still_excludes_sensitive_files(self):
        copied = [line for line in self.dockerfile.splitlines() if line.startswith("COPY ")]
        self.assertTrue(copied)
        self.assertFalse(any("COPY . " in line or "COPY ." == line.split()[1] for line in copied))
        self.assertNotIn("ADD ", self.dockerfile)
        whitelist = set()
        for line in copied:
            for token in line.split()[1:-1]:
                if token == ".env.example" or token.endswith(".js") or token.endswith(".py") or token.endswith(".json") or token.endswith(".md") or token.endswith("toml"):
                    whitelist.add(token)
                elif token.endswith("/"):
                    whitelist.add(token)
        forbidden = [x for x in whitelist if x.endswith(".db") or x.startswith("data/outreach") or x == ".env"]
        self.assertEqual(forbidden, [])


if __name__ == "__main__":
    unittest.main()
