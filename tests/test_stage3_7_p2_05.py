"""Stage 3.7-E: canonical UNKNOWN send status and human-verification guards."""
from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.db import Database, utc_now
from app.errors import PermissionDeniedError, SendOutcomeUnknownError, ValidationError
from app.models import CampaignConfig
from app.providers import FakeEmailProvider, FakeNotificationProvider
from app.recovery import (SEND_UNKNOWN_LEGACY_STATUSES, SEND_UNKNOWN_REPORT_STATUS,
                          SEND_UNKNOWN_STATUS, recover_startup, resolve_send_unknown)
from app.workflow import CampaignEngine


class _EmailStub:
    def __init__(self, fn):
        self.send_email = fn
        self.is_real_provider = False


class UnknownSendStatusTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "unknown.sqlite3")
        self.email = FakeEmailProvider()
        self.engine = CampaignEngine(self.db, email=self.email, notifications=FakeNotificationProvider())
        self.sender = self.engine.add_email_account("Sender", "fake", "sender@example.test")
        self.channel = self.engine.add_notification_channel("Channel", "fake", "group://sales")
        self.cid = self._ready()

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _config(self, **changes):
        base = dict(name="Unknown Test", customer_type="Golf Course", icp_description="Commercial golf courses",
                    country="US", admin_level_1=["California"], include_conditions=["private"],
                    exclude_conditions=["mini golf"], research_fields=["Company Name", "Official Website"],
                    sender_account_id=self.sender, test_email="qa@example.test",
                    test_notification_channel_id=self.channel, website_url="https://example.test/landing",
                    sending_limits={"per_run": 10, "per_day": 10})
        base.update(changes)
        return CampaignConfig(**base)

    def _ready(self):
        cid = self.engine.create_campaign(self._config())
        self.engine.discover(cid)
        self.engine.research_campaign(cid)
        self.engine.research_contacts(cid)
        self.engine.generate(cid)
        return cid

    def _drafts(self):
        return [dict(r) for r in self.db.fetchall(
            "SELECT * FROM outbound_messages WHERE campaign_id=? AND status='draft' ORDER BY created_at", (self.cid,))]

    def _unknown_attempt(self, draft, *, legacy: bool = False):
        status = "unknown" if legacy else SEND_UNKNOWN_STATUS
        key = self.engine._idempotency_key("send", "test", self.cid, draft["id"], "qa@example.test")
        with self.db.transaction(immediate=True):
            self.db.execute(
                "INSERT INTO send_attempts(outbound_message_id,campaign_id,idempotency_key,attempt_no,mode,status,"
                "resolution_status,started_at,finished_at) VALUES(?,?,?,1,'test',?,'UNKNOWN',?,?)",
                (draft["id"], self.cid, key, status, utc_now(), utc_now()),
            )
            self.db.execute("UPDATE outbound_messages SET status=?,send_status=? WHERE id=?",
                            (status, SEND_UNKNOWN_REPORT_STATUS, draft["id"]))
        return key

    def test_01_canonical_unknown_status_on_send_exception(self):
        draft = self._drafts()[0]

        def flaky(**kwargs):
            raise SendOutcomeUnknownError("SMTP timeout after DATA")

        self.engine.email = _EmailStub(flaky)
        out = self.engine._send_one(self.cid, draft, sender="sender@example.test", mode="test",
                                    recipient="qa@example.test", metadata={})
        self.assertEqual(out["outcome"], SEND_UNKNOWN_STATUS)
        attempt = self.db.fetchone("SELECT status,resolution_status FROM send_attempts WHERE idempotency_key=?", (out["idempotency_key"],))
        self.assertEqual(attempt["status"], SEND_UNKNOWN_STATUS)
        self.assertEqual(attempt["resolution_status"], "UNKNOWN")
        msg = self.db.fetchone("SELECT status,send_status FROM outbound_messages WHERE id=?", (draft["id"],))
        self.assertEqual(msg["status"], SEND_UNKNOWN_STATUS)
        self.assertEqual(msg["send_status"], SEND_UNKNOWN_REPORT_STATUS)

    def test_02_retry_blocks_unresolved_unknown_result(self):
        draft = self._drafts()[0]
        self._unknown_attempt(draft)
        self.engine._set_campaign_state(self.cid, "FAILED", {})
        with self.assertRaises(PermissionDeniedError):
            self.engine.retry(self.cid)

    def test_03_retry_blocks_legacy_unknown(self):
        draft = self._drafts()[0]
        self._unknown_attempt(draft, legacy=True)
        self.engine._set_campaign_state(self.cid, "FAILED", {})
        with self.assertRaises(PermissionDeniedError):
            self.engine.retry(self.cid)

    def test_04_send_one_blocks_same_idempotency_key_for_both_statuses(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                draft = self._drafts()[0]
                key = self._unknown_attempt(draft, legacy=legacy)
                sent = {"n": 0}

                def counted(**kwargs):
                    sent["n"] += 1
                    return {"provider_message_id": "p1"}

                self.engine.email = _EmailStub(counted)
                out = self.engine._send_one(self.cid, draft, sender="sender@example.test", mode="test",
                                            recipient="qa@example.test", metadata={})
                self.assertEqual(out["outcome"], SEND_UNKNOWN_STATUS)
                self.assertEqual(out["idempotency_key"], key)
                self.assertEqual(sent["n"], 0)

    def test_05_different_idempotency_key_still_sends(self):
        """Stage 3.9 P2-05: a different idempotency key MUST NOT bypass an unresolved UNKNOWN."""
        drafts = self._drafts()
        self._unknown_attempt(drafts[0])
        sent = {"n": 0}

        def counted(**kwargs):
            sent["n"] += 1
            return {"provider_message_id": "p1"}

        self.engine.email = _EmailStub(counted)
        out = self.engine._send_one(self.cid, drafts[1], sender="sender@example.test", mode="test",
                                    recipient="qa@example.test", metadata={})
        self.assertEqual(out["outcome"], SEND_UNKNOWN_STATUS)
        self.assertEqual(out["blocked_by"], "campaign_unresolved_unknown")
        self.assertEqual(sent["n"], 0)
        self.assertNotEqual(out["idempotency_key"],
                            self.engine._idempotency_key("send", "test", self.cid, drafts[0]["id"], "qa@example.test"))

    def test_06_recovery_unknown_blocks_retry_and_manual_resolution(self):
        draft = self._drafts()[0]
        with self.db.transaction(immediate=True):
            self.db.execute(
                "INSERT INTO send_attempts(outbound_message_id,campaign_id,idempotency_key,attempt_no,mode,status,"
                "started_at,lease_until,resolution_status) VALUES(?,?,?,1,'test','sending',?,?,'PENDING')",
                (draft["id"], self.cid, "rec-key", (datetime.now(UTC) - timedelta(seconds=600)).isoformat(),
                 (datetime.now(UTC) - timedelta(seconds=600)).isoformat()),
            )
            self.db.execute("UPDATE outbound_messages SET status='sending',send_status='sending' WHERE id=?", (draft["id"],))
        counts = recover_startup(self.db)
        self.assertEqual(counts["sending_to_unknown"], 1)
        self.assertEqual(self.db.fetchone("SELECT status FROM send_attempts WHERE idempotency_key='rec-key'")["status"], SEND_UNKNOWN_STATUS)
        self.engine._set_campaign_state(self.cid, "FAILED", {})
        with self.assertRaises(PermissionDeniedError):
            self.engine.retry(self.cid)
        attempt_id = self.db.fetchone("SELECT id FROM send_attempts WHERE idempotency_key='rec-key'")["id"]
        res = resolve_send_unknown(self.db, attempt_id=attempt_id,
                                   verdict="CONFIRMED_SENT", operator="qa", basis="provider log shows delivered")
        self.assertEqual(res["verdict"], "CONFIRMED_SENT")

    def test_07_manual_confirmed_not_sent_allows_retry_guard(self):
        draft = self._drafts()[0]
        self._unknown_attempt(draft)
        attempt = self.db.fetchone("SELECT id FROM send_attempts WHERE campaign_id=?", (self.cid,))
        res = resolve_send_unknown(self.db, attempt_id=attempt["id"], verdict="CONFIRMED_NOT_SENT",
                                   operator="ops", basis="SMTP logs confirm no DATA accepted")
        self.assertEqual(res["verdict"], "CONFIRMED_NOT_SENT")
        self.assertEqual(self.db.fetchone("SELECT status FROM outbound_messages WHERE id=?", (draft["id"],))["status"], "failed")
        unresolved = self.db.fetchone(
            "SELECT COUNT(*) n FROM send_attempts WHERE campaign_id=? AND status IN ('unknown','unknown_result') AND resolution_status='UNKNOWN'",
            (self.cid,))["n"]
        self.assertEqual(unresolved, 0)
        # Explicit campaign retry now passes the UNKNOWN guard (no automatic resend).
        self.engine._set_campaign_state(self.cid, "FAILED", {})
        self.engine.retry(self.cid)

    def test_08_duplicate_or_conflicting_manual_resolution_rejected(self):
        draft = self._drafts()[0]
        self._unknown_attempt(draft)
        attempt = self.db.fetchone("SELECT id FROM send_attempts WHERE campaign_id=?", (self.cid,))
        resolve_send_unknown(self.db, attempt_id=attempt["id"], verdict="CONFIRMED_SENT",
                             operator="qa", basis="delivery receipt")
        with self.assertRaises(ValidationError):
            resolve_send_unknown(self.db, attempt_id=attempt["id"], verdict="CONFIRMED_NOT_SENT",
                                 operator="qa", basis="conflicting")

    def test_09_send_status_counts_both_statuses(self):
        drafts = self._drafts()
        self._unknown_attempt(drafts[0])
        self._unknown_attempt(drafts[1], legacy=True)
        self.assertEqual(self.engine.send_status(self.cid)["unknown_count"], 2)

    def test_10_partial_send_with_unknown_result(self):
        self.engine._set_campaign_state(self.cid, "TEST_SENT")
        self.engine._set_campaign_state(self.cid, "AWAITING_APPROVAL")
        self.engine.approve(self.cid)
        self.engine._set_campaign_state(self.cid, "SENDING")
        drafts = self._drafts()
        for d in drafts:
            self.db.execute("UPDATE outbound_messages SET status='test_sent',send_status='test_sent' WHERE id=?", (d["id"],))
        calls = {"n": 0}

        def partial(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise SendOutcomeUnknownError("SMTP timeout on first message")
            return {"provider_message_id": "p2"}

        self.engine.email = _EmailStub(partial)
        result = self.engine._execute_sends(self.cid, mode="live", limit=2)
        # Stage 3.9 P2-05: the first unresolved UNKNOWN blocks all later sends.
        self.assertGreaterEqual(result["unknown"], 1)
        self.assertEqual(result["sent"], 0)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(self.engine.campaign(self.cid)["status"], "FAILED")
        unresolved = self.db.fetchone(
            "SELECT COUNT(*) n FROM send_attempts WHERE campaign_id=? AND status IN ('unknown','unknown_result') AND resolution_status='UNKNOWN'",
            (self.cid,))["n"]
        self.assertEqual(unresolved, 1)


if __name__ == "__main__":
    unittest.main()
