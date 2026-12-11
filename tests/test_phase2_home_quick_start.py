from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.credential_store import MemoryCredentialStore
from app.db import Database, utc_now
from app.web import LocalWebApp, ORDINARY_USER_WORKFLOW


class HomeQuickStartPhase2Test(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "phase2.sqlite3")
        self.web = LocalWebApp(self.db, credential_store=MemoryCredentialStore())

    def tearDown(self) -> None:
        self.web.close()
        self.db.close()
        self.temp.cleanup()

    def test_home_is_workflow_first_with_truthful_unconfigured_states(self) -> None:
        response = self.web.handle("GET", "/")
        self.assertEqual(response.status, 200)
        page = response.body
        self.assertLess(page.index('id="getting-started"'), page.index("Welcome to Outreach Agent"))
        for index, (title, href) in enumerate(ORDINARY_USER_WORKFLOW, start=1):
            self.assertIn(f"{index}. {title}", page)
            self.assertIn(f'href="{href}"', page)
        self.assertIn("Upload research results from Excel/CSV or add leads manually.", page)
        self.assertIn("Pilot Required", page)
        self.assertIn("Add and verify a Test Recipient before sending a test.", page)
        self.assertNotIn("Automatic Research", page)
        self.assertNotIn("Tavily", page)

    def test_home_uses_existing_local_ready_state_and_correct_action_links(self) -> None:
        self.web.engine.add_email_account(
            "Ready Gmail", "gmail", "sender@example.test", credential_reference="phase2-gmail",
            capabilities={"send": True}, connection_status={"send": {"ok": True}},
        )
        recipient = self.web.engine.add_test_recipient("Test Owner", "test@example.test")
        # This is a local test fixture only; no verification email is sent.
        self.db.execute("UPDATE test_recipients SET verification_status='VERIFIED' WHERE id=?", (recipient,))
        self.web.engine.add_template("Ready Template", "Ready subject", "Hi {{first_name}}")

        page = self.web.handle("GET", "/").body
        self.assertIn("Gmail is connected and ready for sending.", page)
        self.assertIn("Verified Test Recipient configured.", page)
        self.assertIn('href="/templates">Open Templates →', page)
        self.assertIn('href="/campaigns">Open Campaigns →', page)
        self.assertIn('href="/replies">Open Replies →', page)

    def test_home_render_has_no_external_workflow_side_effects(self) -> None:
        side_effect_methods = {
            "monitor_inbox": Mock(side_effect=AssertionError("Home must not sync replies")),
            "send_test": Mock(side_effect=AssertionError("Home must not send test email")),
            "send_production": Mock(side_effect=AssertionError("Home must not send campaign email")),
            "research_campaign": Mock(side_effect=AssertionError("Home must not run research")),
            "research_contacts": Mock(side_effect=AssertionError("Home must not run enrichment")),
        }
        originals = {name: getattr(self.web.engine, name) for name in side_effect_methods}
        try:
            for name, method in side_effect_methods.items():
                setattr(self.web.engine, name, method)
            response = self.web.handle("GET", "/")
        finally:
            for name, method in originals.items():
                setattr(self.web.engine, name, method)
        self.assertEqual(response.status, 200)
        for method in side_effect_methods.values():
            method.assert_not_called()

    def test_existing_metrics_and_recent_activity_remain_below_getting_started(self) -> None:
        campaign_id = "campaign-phase2-activity"
        self.db.execute(
            "INSERT INTO campaigns(id,name,status,config_json,live_send,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (campaign_id, "Phase 2 Activity", "DRAFT", "{}", 0, utc_now(), utc_now()),
        )
        self.db.execute(
            "INSERT INTO audit_logs(campaign_id,event_type,entity_type,entity_id,details_json,created_at) VALUES(?,?,?,?,?,?)",
            (campaign_id, "CAMPAIGN_CREATED", "campaign", campaign_id, '{"summary":"Campaign created for activity check"}', utc_now()),
        )
        page = self.web.handle("GET", "/").body
        self.assertIn('id="dashboard-metrics"', page)
        self.assertIn("Campaign Overview", page)
        self.assertIn('id="recent-activity"', page)
        self.assertIn("Recent Activity", page)
        self.assertIn("Campaign Created", page)
        self.assertIn("Recorded safely.", page)
        self.assertLess(page.index('id="getting-started"'), page.index('id="dashboard-metrics"'))
        self.assertLess(page.index('id="dashboard-metrics"'), page.index('id="recent-activity"'))

    def test_guide_uses_the_same_workflow_labels_as_home(self) -> None:
        home = self.web.handle("GET", "/").body
        guide = self.web.handle("GET", "/guide")
        self.assertEqual(guide.status, 200)
        for index, (title, href) in enumerate(ORDINARY_USER_WORKFLOW, start=1):
            self.assertIn(f"{index}. {title}", home)
            self.assertIn(f"{index}. {title}", guide.body)
            self.assertIn(f'href="{href}"', guide.body)


if __name__ == "__main__":
    unittest.main()
