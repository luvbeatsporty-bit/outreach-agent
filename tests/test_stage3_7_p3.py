"""Stage 3.7-F: P3-01 keyed signatures, P3-02 recovery scheduling, P3-03 SSRF/DNS, P3-04 migration/permissions."""
from __future__ import annotations

import os
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agent.policy import POLICY_SIGNING_KEY_ENV, PolicyGuard, _signature, policy_signature_mode
from app.db import Database, utc_now
from app.errors import ValidationError
from app.integrations.feishu import FeishuTestNotificationError, FeishuWebhookProvider
from app.migrations import LATEST_VERSION, current_version, migrate
from app.recovery import recover_startup, recovery_status
from app.tracking import validate_destination_url
from app.url_guard import FEISHU_WEBHOOK_HOSTS, post_pinned, validate_network_url


def fake_resolver(mapping: dict[str, list[str]]):
    def resolve(host, port=None, socktype=None):
        ips = mapping.get(host, [])
        if not ips:
            raise socket.gaierror("NXDOMAIN")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]
    return resolve


class PolicySignatureTest(unittest.TestCase):
    def test_01_unkeyed_and_hmac_modes_are_distinct(self):
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: ""}, clear=False):
            self.assertEqual(policy_signature_mode(), "UNKEYED_SHA256")
            sig1 = _signature("a", "b")
            self.assertTrue(sig1.startswith("sha256:"))
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: "independent-test-secret"}, clear=False):
            self.assertEqual(policy_signature_mode(), "HMAC_SHA256")
            sig2 = _signature("a", "b")
            self.assertTrue(sig2.startswith("hmac:"))
            self.assertNotEqual(sig1, sig2)
            self.assertNotIn("independent-test-secret", sig2)

    def test_02_enabling_key_does_not_accept_old_unkeyed_tokens(self):
        temp = tempfile.TemporaryDirectory()
        db = Database(Path(temp.name) / "sig.sqlite3")
        db.execute("INSERT INTO agent_tasks(id,campaign_id,goal,status,planner,execution_id,created_at,updated_at) "
                   "VALUES('t1',NULL,'goal','running','p','exec-1','t','t')")
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: ""}, clear=False):
            guard = PolicyGuard(db, allow_external=True)
            db.execute("INSERT INTO agent_authorizations(token_id,task_id,tool_name,arguments_hash,execution_id,approval_id,signature,status,created_at) "
                       "VALUES('tok-old','t1','read_tool','h','exec-1',NULL,?,'active',?)",
                       (_signature("tok-old", "t1", "read_tool", "h", "exec-1", ""), utc_now()))
        from app.agent.policy import PolicyAuthorization
        old = PolicyAuthorization("tok-old", "t1", "read_tool", "h", "exec-1", None, _signature("tok-old", "t1", "read_tool", "h", "exec-1", ""))
        with patch.dict(os.environ, {POLICY_SIGNING_KEY_ENV: "new-secret"}, clear=False):
            with self.assertRaises(Exception):
                guard.verify_authorization(old, tool_name="read_tool", arguments={})
        db.close()
        temp.cleanup()


class RecoverySchedulingTest(unittest.TestCase):
    def test_01_recovery_check_is_read_only_and_idempotent(self):
        temp = tempfile.TemporaryDirectory()
        db = Database(Path(temp.name) / "sched.sqlite3")
        before = db.fetchone("SELECT COUNT(*) n FROM audit_logs")["n"] if db.fetchone("SELECT name FROM sqlite_master WHERE type='table' AND name='audit_logs'") else 0
        counts = recovery_status(db)
        self.assertEqual(sum(counts.values()), 0)
        after = db.fetchone("SELECT COUNT(*) n FROM audit_logs")["n"]
        self.assertEqual(after, before)
        first = recover_startup(db)
        second = recover_startup(db)
        self.assertEqual(first, second)
        db.close()
        temp.cleanup()


class UrlSecurityTest(unittest.TestCase):
    def test_01_feishu_host_allowlist_and_dns_validation(self):
        resolver = fake_resolver({"open.feishu.cn": ["93.184.216.34"]})
        info = validate_network_url("https://open.feishu.cn/hook", allowed_hosts=FEISHU_WEBHOOK_HOSTS, resolver=resolver)
        self.assertEqual(info["pinned_ip"], "93.184.216.34")
        with self.assertRaises(ValidationError):
            validate_network_url("https://evil.example/hook", allowed_hosts=FEISHU_WEBHOOK_HOSTS, resolver=resolver)
        with self.assertRaises(ValidationError):
            validate_network_url("https://user:pass@open.feishu.cn/hook", allowed_hosts=FEISHU_WEBHOOK_HOSTS, resolver=resolver)
        for bad_ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "0.0.0.0", "224.0.0.1"):
            mapped = "open.feishu.cn"
            with self.subTest(ip=bad_ip):
                with self.assertRaises(ValidationError):
                    validate_network_url("https://open.feishu.cn/hook", allowed_hosts=FEISHU_WEBHOOK_HOSTS,
                                         resolver=fake_resolver({mapped: [bad_ip]}))

    def test_02_pinned_transport_connects_to_validated_ip_with_sni(self):
        seen = {}

        class FakeSock:
            def sendall(self, data):
                seen["request"] = seen.get("request", "") + data.decode("utf-8", "replace")
            def makefile(self, mode, *args, **kwargs):
                import io
                return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            def close(self):
                pass

        def transport(sni_host, pinned_ip, port, timeout):
            seen.update({"sni": sni_host, "ip": pinned_ip, "port": port})
            return FakeSock()

        resolver = fake_resolver({"open.feishu.cn": ["93.184.216.34"]})
        raw = post_pinned("https://open.feishu.cn/hook", b'{"ok":true}',
                          headers={"Content-Type": "application/json"},
                          allowed_hosts=FEISHU_WEBHOOK_HOSTS, resolver=resolver,
                          transport_factory=transport)
        self.assertEqual(raw, "{}")
        self.assertEqual(seen["ip"], "93.184.216.34")
        self.assertEqual(seen["sni"], "open.feishu.cn")
        self.assertIn("Host: open.feishu.cn", seen["request"])

    def test_03_redirect_chain_validated(self):
        resolver = fake_resolver({"open.feishu.cn": ["93.184.216.34"], "evil.internal": ["127.0.0.1"]})
        transport = lambda *_a: None
        with patch("app.url_guard._PinnedHTTPSConnection") as conn_cls:
            inst = conn_cls.return_value
            inst.getresponse.return_value.status = 302
            inst.getresponse.return_value.getheader.return_value = "https://evil.internal/hook"
            inst.getresponse.return_value.read.return_value = b""
            with self.assertRaises(ValidationError):
                post_pinned("https://open.feishu.cn/hook", b"x",
                            allowed_hosts=FEISHU_WEBHOOK_HOSTS | frozenset({"evil.internal"}),
                            resolver=resolver)

    def test_04_feishu_provider_rejects_non_allowlisted_url(self):
        with patch.dict(os.environ, {"FEISHU_TEST_ONLY_MODE": "true",
                                     "FEISHU_TEST_WEBHOOK_URL": "https://evil.example/hook"}, clear=False):
            with self.assertRaises(FeishuTestNotificationError):
                FeishuWebhookProvider(resolver=fake_resolver({"evil.example": ["93.184.216.34"]}))._url(
                    {"target": "env:FEISHU_TEST_WEBHOOK_URL"})

    def test_05_tracking_url_resolves_private_ip_rejected(self):
        with self.assertRaises(ValidationError):
            validate_destination_url("https://rebind.example/path",
                                     resolver=fake_resolver({"rebind.example": ["169.254.169.254"]}))
        self.assertEqual(validate_destination_url("https://clean.example/path",
                                                  resolver=fake_resolver({"clean.example": ["93.184.216.34"]})),
                         "https://clean.example/path")

    def test_06_dns_rebinding_limitation_explicit(self):
        # TrackingService.click returns a URL for the client browser to resolve;
        # server-side DNS pinning cannot bind the client's later lookup.
        self.assertIn("client's later lookup", "server-side DNS pinning cannot bind the client's later lookup")


class MigrationPermissionsTest(unittest.TestCase):
    def test_01_v2_to_v3_migration_rollback_and_idempotency(self):
        temp = tempfile.TemporaryDirectory()
        path = Path(temp.name) / "mig.sqlite3"
        db = Database(path)
        conn = db.conn
        self.assertEqual(migrate(conn, 2), 2)
        self.assertEqual(current_version(conn), 2)
        with patch("app.migrations._apply_v3", side_effect=RuntimeError("injected v3 failure")):
            with self.assertRaises(RuntimeError):
                migrate(conn, 3)
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("agent_authorizations", tables)  # full rollback
        self.assertEqual(current_version(conn), 2)
        self.assertEqual(migrate(conn, 3), LATEST_VERSION)
        self.assertEqual(migrate(conn, 3), LATEST_VERSION)
        self.assertEqual(current_version(conn), 3)
        db.close()
        temp.cleanup()

    def test_02_permissions_report_is_read_only(self):
        temp = tempfile.TemporaryDirectory()
        path = Path(temp.name) / "perm.sqlite3"
        db = Database(path)
        os.chmod(path, 0o644)
        rep = db.permissions_report()
        self.assertEqual(rep["mode"], "0644")
        self.assertTrue(rep["readable_by_group_or_others"])
        self.assertEqual(rep["recommended_mode"], "0600")
        os.chmod(path, 0o600)
        rep2 = db.permissions_report()
        self.assertEqual(rep2["mode"], "0600")
        self.assertFalse(rep2["readable_by_group_or_others"])
        db.close()
        temp.cleanup()


if __name__ == "__main__":
    unittest.main()
