"""Stage 4.6: sender/recipient identity boundary, preflight and batch joint safety.

Offline only: temporary SQLite DBs and scripted Fake Providers.
No real model inference, no external API calls, no production database access.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import offline_isolation  # Stage 4.5 P3-01: explicit Fake/Deterministic provider isolation

from app.cli import main
from app.db import Database
from app.factory import create_engine
from app.models import CampaignConfig
from app.ollama_provider import (
    OllamaUnavailableError, assess_email_grounding, assess_identity_boundary,
    evaluate_draft_quality,
)

FACTS = {"Company Name": "Pinebrook Golf Club", "Country": "Spain",
         "Course": "18-hole parkland course designed in 1982"}
FULL_PROFILE = {"sender_name": "Alex Rivera", "sender_title": "Sales Lead",
                "sender_organization": "Green Mower Co"}


class _ScriptedAssist:
    def __init__(self, outcomes: dict[str, list]):
        self.outcomes = outcomes
        self.calls: list[str] = []

    def generate_email(self, *, config, company, contact, facts, tracking_url, template):
        name = company["name"]
        self.calls.append(name)
        queue = self.outcomes.get(name, [])
        if not queue:
            raise AssertionError(f"unexpected model call for {name}")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _email(company: str, body: str | None = None) -> dict:
    return {
        "subject": f"A practical idea for {company}",
        "body": body or (f"Hello,\n\n{company} is in Spain. Our robotic mower is designed to support turf maintenance.\n\n"
                         "Would you be open to a short conversation?\n\nBest regards,\nAlex Rivera\nSales Lead\nGreen Mower Co"),
        "personalization_fact_fields": ["Company Name", "Country"],
        "explanation": "Grounded in stored facts.",
    }


def _setup_engine(directory: str, *, companies: list[str], assist=None,
                  email_mode: str = "ai_generate", sender: dict | None = None,
                  template_id: str | None = None, template_version: int | None = None):
    db = Database(os.path.join(directory, "t.sqlite3"))
    engine = create_engine(db)
    sender_id = engine.add_email_account("Local", "sender@example.invalid", "fake")
    channel = engine.add_notification_channel("Local", "fake", "group://t")
    cfg = CampaignConfig(
        name="Stage 4.6 Identity Test", customer_type="Golf Club",
        icp_description="Fictional golf clubs in Spain", country="ES",
        product_or_service="Golf Robotic Mower", email_mode=email_mode,
        sender_account_id=sender_id, test_email="qa@example.invalid",
        test_notification_channel_id=channel, tracking_enabled=False,
        sender_name=(sender or {}).get("sender_name", ""),
        sender_title=(sender or {}).get("sender_title", ""),
        sender_organization=(sender or {}).get("sender_organization", ""),
        template_id=template_id, template_version=template_version,
    )
    cid = engine.create_campaign(cfg, live_send=False)
    src = os.path.join(directory, "leads.csv")
    with open(src, "w", encoding="utf-8") as f:
        f.write("Company,Website,Email,Country,Course\n")
        for name in companies:
            slug = name.lower().replace(" ", "-")
            f.write(f"{name},https://{slug}.example,contact@{slug}.example,Spain,18-hole parkland course designed in 1982\n")
    engine.import_existing_research(cid, src)
    if assist is not None:
        engine.model_assist = assist
    return db, engine, cid


class P201IdentityBoundaryTest(unittest.TestCase):
    def _assess(self, body: str, *, config: dict | None = None, recipient: str = "Pinebrook Golf Club"):
        return assess_email_grounding(subject="Idea", body=body, facts=FACTS,
                                      config=config or {}, recipient_company=recipient)

    def test_01_recipient_as_sender_at_clause_flagged(self):
        body = "At Pinebrook Golf Club, we are dedicated to supporting local golfers."
        out = self._assess(body)
        self.assertIn("recipient_as_sender", out["high_risk_claims"])
        self.assertEqual(out["quality_status"], "NEEDS_REVIEW")
        self.assertTrue(any(e["label"] == "recipient_as_sender" and "At Pinebrook Golf Club" in e["excerpt"]
                            for e in out["claim_evidence"]))

    def test_02_recipient_as_sender_variants_flagged(self):
        variants = (
            "Here at Pinebrook Golf Club, our team manages turf maintenance.",
            "I am reaching out from Pinebrook Golf Club to share a mowing option.",
            "I work for Pinebrook Golf Club and would like to share an idea.",
            "As the sales manager of Pinebrook Golf Club, I am writing to you.",
            "Hello,\n\nPinebrook Golf Club is in Spain.\n\nBest regards,\nPinebrook Golf Club",
            "Our Pinebrook Golf Club team is exploring maintenance options.",
        )
        for body in variants:
            with self.subTest(body=body):
                out = self._assess(body)
                self.assertIn("recipient_as_sender", out["high_risk_claims"])
                self.assertEqual(out["quality_status"], "NEEDS_REVIEW")

    def test_03_all_five_identity_flags_detected(self):
        cases = (
            ("At Pinebrook Golf Club, we are dedicated to golf.", "recipient_as_sender"),
            ("I am reaching out from, where we specialize in mowing.", "broken_sender_statement"),
            ("My name is Alex Rivera, Sales Lead at Green Mower Co.", "unverified_sender_identity"),
            ("I am reaching out from Other Mower Co regarding Pinebrook Golf Club.",
             "unverified_sender_organization"),
            ("Best regards,\nQwen\nProduct Manager", "model_persona_signature"),
        )
        for body, expected in cases:
            with self.subTest(expected=expected):
                cfg = {"sender_organization": "Green Mower Co"} if expected == "unverified_sender_organization" else {}
                out = self._assess(body, config=cfg)
                self.assertIn(expected, out["high_risk_claims"])
                self.assertEqual(out["quality_status"], "NEEDS_REVIEW")

    def test_04_normal_personalization_and_salutation_allowed(self):
        bodies = (
            "Hello,\n\nPinebrook Golf Club is an 18-hole parkland course designed in 1982. "
            "Our robotic mower is designed to support turf maintenance.\n\nWould you be open to a short call?",
            "Dear Management Team at Pinebrook Golf Club, our autonomous robotic mower is designed to support turf maintenance.",
            "I learned about Pinebrook Golf Club from a recent RFEG listing.",
        )
        for body in bodies:
            with self.subTest(body=body):
                out = self._assess(body)
                self.assertEqual(out["high_risk_claims"], [])
                self.assertEqual(out["quality_status"], "VERIFIED")

    def test_05_full_sender_profile_and_consistent_signature_allowed(self):
        body = ("Hello,\n\nPinebrook Golf Club is in Spain. I am reaching out from Green Mower Co "
                "to share a mowing option.\n\nBest regards,\nAlex Rivera\nSales Lead\nGreen Mower Co")
        out = self._assess(body, config=FULL_PROFILE)
        self.assertEqual(out["high_risk_claims"], [])
        self.assertEqual(out["quality_status"], "VERIFIED")

    def test_06_no_sender_profile_still_allows_neutral_opening(self):
        body = "Hello,\n\nPinebrook Golf Club has an 18-hole course. Our mower can help streamline maintenance workflows."
        out = self._assess(body)
        self.assertEqual(out["high_risk_claims"], [])
        self.assertEqual(out["quality_status"], "VERIFIED")

    def test_07_assess_identity_boundary_uses_profile_not_keywords(self):
        body = "Hello,\n\nAt Pinebrook Golf Club, we are dedicated to turf care.\n\nBest regards,\nQwen"
        out = assess_identity_boundary(subject="Idea", body=body,
                                       sender_profile=FULL_PROFILE, recipient_company="Pinebrook Golf Club")
        self.assertIn("recipient_as_sender", out["flags"])
        self.assertIn("model_persona_signature", out["flags"])
        self.assertTrue(out["claim_evidence"])

    def test_09_sender_name_used_as_recipient_greeting_flagged(self):
        body = ("Dear Alex Rivera,\n\nPinebrook Golf Club is in Spain. "
                "Our mower is designed to support turf maintenance.\n\nBest regards,\nAlex Rivera")
        out = self._assess(body, config=FULL_PROFILE)
        self.assertIn("sender_addressed_as_recipient", out["high_risk_claims"])
        self.assertEqual(out["quality_status"], "NEEDS_REVIEW")

    def test_10_reduced_human_supervision_claim_still_blocked(self):
        bodies = (
            "Hello,\n\nPinebrook Golf Club is in Spain. Our mower is designed to support turf maintenance "
            "and can help reduce the need for constant human supervision.",
            "Hello,\n\nPinebrook Golf Club is in Spain. Our robotic mowers are fully autonomous, "
            "requiring no human supervision.",
        )
        for body in bodies:
            with self.subTest(body=body):
                out = self._assess(body, config=FULL_PROFILE)
                self.assertIn("unverified_automation_claim", out["high_risk_claims"])
                self.assertEqual(out["quality_status"], "NEEDS_REVIEW")

    def test_08_identity_flags_never_allow_verified_through_evaluate_draft_quality(self):
        out = evaluate_draft_quality(
            subject="Idea", body="At Pinebrook Golf Club, we are dedicated to golf.", facts=FACTS,
            config=FULL_PROFILE, recipient_company="Pinebrook Golf Club")
        self.assertNotEqual(out["quality_status"], "VERIFIED")
        self.assertIn("recipient_as_sender:unverified", out["claim_issues"])


class P202SenderProfilePreflightTest(unittest.TestCase):
    def test_01_status_shows_sender_profile_and_missing_fields(self):
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Pinebrook Golf Club"], assist=_ScriptedAssist({}))
            try:
                status = engine.status(cid)
                sp = status["sender_profile"]
                self.assertEqual(sp["sender_profile"], {})
                self.assertEqual(sp["missing_fields"], ["sender_name", "sender_title", "sender_organization"])
                self.assertFalse(sp["sender_organization_provided"])
                self.assertTrue(sp["no_recipient_inference"])
                self.assertTrue(any("sender_organization is missing" in w for w in sp["warnings"]))
                old = os.environ.get("DATABASE_PATH")
                os.environ["DATABASE_PATH"] = os.path.join(d, "t.sqlite3")
                try:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = main(["campaign", "status", cid])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(buf.getvalue())["sender_profile"]["missing_fields"],
                                     ["sender_name", "sender_title", "sender_organization"])
                finally:
                    if old is None:
                        os.environ.pop("DATABASE_PATH", None)
                    else:
                        os.environ["DATABASE_PATH"] = old
            finally:
                db.close()

    def test_02_full_sender_profile_shown_in_status(self):
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Pinebrook Golf Club"],
                                            assist=_ScriptedAssist({}), sender=FULL_PROFILE)
            try:
                sp = engine.status(cid)["sender_profile"]
                self.assertEqual(sp["sender_profile"], FULL_PROFILE)
                self.assertEqual(sp["missing_fields"], [])
                self.assertTrue(sp["sender_organization_provided"])
                self.assertEqual(sp["warnings"], [])
            finally:
                db.close()

    def test_03_template_sender_variables_block_before_batch_generation(self):
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Pinebrook Golf Club"], assist=_ScriptedAssist({}))
            try:
                tpl_id, ver = engine.add_template("Sender Template", "Idea for {{company_name}}",
                                                  "Hi {{contact_name}},\n\nBest,\n{{ sender_name }}\n{{ sender_organization }}")
                db.execute("UPDATE campaigns SET config_json=? WHERE id=?",
                           (json.dumps({**engine._config(cid).to_dict(),
                                        "template_id": tpl_id, "template_version": ver,
                                        "email_mode": "user_template"}), cid))
                readiness = engine.sender_profile_readiness(cid)
                self.assertTrue(readiness["template_blocking"])
                self.assertIn("sender_name", readiness["template_missing_sender_variables"])
                self.assertIn("sender_organization", readiness["template_missing_sender_variables"])
                with self.assertRaisesRegex(Exception, "sender_name"):
                    engine.generate(cid)
                self.assertEqual(engine.campaign(cid)["status"], "DRAFTED")
                self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=?", (cid,))["n"], 0)
                events = [r["event_type"] for r in db.fetchall("SELECT event_type FROM audit_logs WHERE campaign_id=?", (cid,))]
                self.assertIn("Sender Profile Preflight", events)
                # CLI gives a clear recovery hint instead of a bare error.
                old = os.environ.get("DATABASE_PATH")
                os.environ["DATABASE_PATH"] = os.path.join(d, "t.sqlite3")
                try:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = main(["campaign", "generate", cid])
                    self.assertEqual(rc, 2)
                    err = json.loads(buf.getvalue())
                    self.assertIn("sender_name", err["error"])
                    self.assertIn("no drafts were created", err["details"]["recovery_steps"]["message"])
                finally:
                    if old is None:
                        os.environ.pop("DATABASE_PATH", None)
                    else:
                        os.environ["DATABASE_PATH"] = old
            finally:
                db.close()

    def test_04_cli_recovers_after_sender_profile_supplied(self):
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Pinebrook Golf Club"], assist=_ScriptedAssist({}))
            try:
                tpl_id, ver = engine.add_template("Sender Template", "Idea for {{company_name}}",
                                                  "Hello,\n\nWe have an idea for {{company_name}}.\n\nBest,\n{{ sender_name }}")
                db.execute("UPDATE campaigns SET config_json=? WHERE id=?",
                           (json.dumps({**engine._config(cid).to_dict(),
                                        "template_id": tpl_id, "template_version": ver,
                                        "email_mode": "user_template"}), cid))
                cfg = engine._config(cid).to_dict()
                cfg.update(FULL_PROFILE)
                db.execute("UPDATE campaigns SET config_json=? WHERE id=?", (json.dumps(cfg), cid))
                self.assertTrue(engine.sender_profile_readiness(cid)["ready_for_generation"])
                res = engine.generate(cid)
                self.assertEqual(res["drafted"], 1)
                row = db.fetchone("SELECT body,status FROM outbound_messages WHERE campaign_id=?", (cid,))
                self.assertIn("Alex Rivera", row["body"])
                self.assertEqual(row["status"], "draft")
            finally:
                db.close()


class P203BatchIdentityJointSafetyTest(unittest.TestCase):
    def test_01_five_companies_shared_sender_and_no_cross_company_leak(self):
        names = [f"Club {i}" for i in range(1, 6)]
        outcomes = {n: [_email(n)] for n in names}
        assist = _ScriptedAssist(outcomes)
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=names, assist=assist, sender=FULL_PROFILE)
            try:
                res = engine.generate(cid)
                self.assertEqual(res["batch_status"], "SUCCESS")
                self.assertEqual(res["drafted"], 5)
                self.assertEqual(len(assist.calls), 5)
                seen_senders = []
                for entry in res["company_results"]:
                    row = db.fetchone("SELECT body,status FROM outbound_messages WHERE id=?", (entry["draft_id"],))
                    self.assertEqual(entry["quality_status"], "VERIFIED")
                    self.assertEqual(row["status"], "draft")
                    self.assertIn(entry["company_name"], row["body"])
                    self.assertIn("Green Mower Co", row["body"])
                    self.assertIn("Alex Rivera", row["body"])
                    for other in names:
                        if other != entry["company_name"]:
                            self.assertNotIn(other, row["body"])
                    seen_senders.append("Green Mower Co")
                self.assertEqual(set(seen_senders), {"Green Mower Co"})
                preflight = db.fetchall("SELECT details_json FROM audit_logs WHERE campaign_id=? AND event_type='Sender Profile Preflight'", (cid,))
                self.assertEqual(len(preflight), 1)
                self.assertEqual(json.loads(preflight[0]["details_json"])["sender_profile"], FULL_PROFILE)
                raw_events = db.fetchall("SELECT details_json FROM audit_logs WHERE campaign_id=? AND event_type='AI Draft Raw Model Output'", (cid,))
                self.assertEqual(len(raw_events), 5)
                for ev in raw_events:
                    details = json.loads(ev["details_json"])
                    self.assertEqual(details["sender_profile"], FULL_PROFILE)
                    self.assertIn(details["recipient_company"], names)
            finally:
                db.close()

    def test_02_identity_failure_is_needs_review_without_retry_and_does_not_roll_back_others(self):
        names = [f"Club {i}" for i in range(1, 6)]
        identity_leak = ("Hello,\n\nAt Club 2, we are dedicated to supporting local golfers. "
                         "Our mower is designed to support turf maintenance.\n\nBest regards,\nAlex Rivera\nGreen Mower Co")
        outcomes = {
            "Club 1": [_email("Club 1")],
            "Club 2": [_email("Club 2", identity_leak)],
            "Club 3": [_email("Club 3")],
            "Club 4": [_email("Club 4")],
            "Club 5": [OllamaUnavailableError("SIMULATED transport failure (no model call)")] * 2,
        }
        assist = _ScriptedAssist(outcomes)
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=names, assist=assist, sender=FULL_PROFILE)
            try:
                res = engine.generate(cid)
                self.assertEqual(res["batch_status"], "PARTIAL_SUCCESS")
                self.assertEqual(res["drafted"], 4)
                self.assertEqual(res["failed_companies"], 1)
                self.assertEqual(assist.calls.count("Club 2"), 1)  # identity check failure not retried
                self.assertEqual(assist.calls.count("Club 5"), 2)  # bounded transport retry
                by_name = {r["company_name"]: r for r in res["company_results"]}
                self.assertEqual(by_name["Club 2"]["quality_status"], "NEEDS_REVIEW")
                self.assertIsNotNone(by_name["Club 2"]["draft_id"])
                self.assertEqual(by_name["Club 2"]["attempt_count"], 1)
                self.assertEqual(by_name["Club 5"]["generation_status"], "FAILED")
                self.assertIsNone(by_name["Club 5"]["draft_id"])
                row2 = db.fetchone("SELECT body,missing_variables_json FROM outbound_messages WHERE id=?",
                                   (by_name["Club 2"]["draft_id"],))
                self.assertIn("At Club 2, we", row2["body"])
                self.assertIn("sender_name", json.loads(row2["missing_variables_json"]))
                results = [json.loads(r["details_json"]) for r in db.fetchall(
                    "SELECT details_json FROM audit_logs WHERE campaign_id=? AND event_type='Draft Generation Result'", (cid,))]
                c2 = next(r for r in results if r["company_name"] == "Club 2" and r["generation_status"] == "SUCCESS")
                self.assertIn("recipient_as_sender", c2["identity_flags"])
                self.assertEqual(c2["recipient_company"], "Club 2")
                c5 = next(r for r in results if r["company_name"] == "Club 5" and r["generation_status"] == "FAILED")
                self.assertEqual(c5["attempt_count"], 2)
                self.assertIn("SIMULATED transport failure", c5["error_reason"])
                # No duplicate drafts and no sends.
                self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=?", (cid,))["n"], 4)
                self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM send_attempts WHERE campaign_id=?", (cid,))["n"], 0)
            finally:
                db.close()

    def test_03_human_edit_rechecks_identity_and_never_authorizes_sending(self):
        bad = ("Hello,\n\nAt Pinebrook Golf Club, we are dedicated to supporting local golfers. "
               "Our mower is designed to support turf maintenance.")
        assist = _ScriptedAssist({"Pinebrook Golf Club": [_email("Pinebrook Golf Club", bad)]})
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Pinebrook Golf Club"], assist=assist, sender=FULL_PROFILE)
            try:
                engine.generate(cid)
                mid = db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=?", (cid,))["id"]
                before = engine.draft_review(cid, mid)
                self.assertIn("recipient_as_sender", before["high_risk_claims"])
                self.assertNotEqual(before["quality_status"], "VERIFIED")
                # Merely marking reviewed cannot clear a textual identity risk.
                reviewed = engine.review_draft(cid, mid, mark_reviewed=True)
                self.assertIn("recipient_as_sender", reviewed["high_risk_claims"])
                self.assertEqual(reviewed["review_status"], "HUMAN_REVIEWED_WITH_WARNINGS")
                self.assertEqual(reviewed["send_authorization"], "NOT_AUTHORIZED")
                # Human actually removes the misattributed sentence -> recheck clears it.
                fixed = ("Hello,\n\nPinebrook Golf Club has an 18-hole parkland course designed in 1982. "
                         "Our robotic mower is designed to support turf maintenance.\n\n"
                         "Best regards,\nAlex Rivera\nSales Lead\nGreen Mower Co")
                after = engine.review_draft(cid, mid, body=fixed, mark_reviewed=True)
                self.assertEqual(after["high_risk_claims"], [])
                self.assertEqual(after["quality_status"], "VERIFIED")
                self.assertEqual(after["send_authorization"], "NOT_AUTHORIZED")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
