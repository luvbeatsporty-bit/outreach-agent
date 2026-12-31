"""Stage 4.5: AI email quality fixes, batch isolation and offline isolation regressions.

Offline only: temporary SQLite DBs, loopback mock HTTP and Fake Providers.
No real model inference, no external API calls, no production database access.
"""
from __future__ import annotations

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
from app.config import ProviderSettings
from app.db import Database
from app.factory import create_engine
from app.models import CampaignConfig
from app.ollama_provider import (
    OllamaClient, OllamaModelAssist, OllamaProviderError, OllamaUnavailableError,
    assess_email_grounding, classify_claim_risk, evaluate_draft_quality,
    repair_sender_statements, resolve_sender_profile,
)
from test_stage4_1_quality import _Server

FACTS = {"Company Name": "Club Azul", "Country": "Spain",
         "Course": "18-hole golf course established in 1977"}


class _ScriptedAssist:
    """Per-company scripted model outputs/exceptions for batch isolation tests."""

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


def _email(company: str, body: str | None = None, subject: str | None = None) -> dict:
    return {
        "subject": subject or f"A practical idea for {company}",
        "body": body or f"Hello,\n\n{company} is in Spain. Our mower supports golf course maintenance.\n\nWould a short call help?",
        "personalization_fact_fields": ["Company Name", "Country"],
        "explanation": "Grounded in stored facts.",
    }


def _setup_engine(directory: str, *, companies: list[str], email_mode: str = "ai_generate",
                  assist=None, value_proposition: str = ""):
    db = Database(os.path.join(directory, "t.sqlite3"))
    engine = create_engine(db)
    sender = engine.add_email_account("Local", "sender@example.invalid", "fake")
    channel = engine.add_notification_channel("Local", "fake", "group://t")
    cid = engine.create_campaign(CampaignConfig(
        name="Stage 4.5 Test", customer_type="Golf Club", icp_description="Golf clubs in Spain",
        country="ES", product_or_service="Golf Robotic Mower",
        value_proposition=value_proposition, sender_account_id=sender,
        test_email="qa@example.invalid", test_notification_channel_id=channel,
        tracking_enabled=False, email_mode=email_mode))
    src = os.path.join(directory, "leads.csv")
    with open(src, "w", encoding="utf-8") as f:
        f.write("Company,Website,Email,Country,Course\n")
        for name in companies:
            slug = name.lower().replace(" ", "-")
            f.write(f"{name},https://{slug}.example,contact@{slug}.example,Spain,18-hole golf course established in 1977\n")
    engine.import_existing_research(cid, src)
    if assist is not None:
        engine.model_assist = assist
    return db, engine, cid


class P201SenderStatementTest(unittest.TestCase):
    def test_01_sender_organization_complete_uses_exact_name(self):
        profile = resolve_sender_profile({"sender_name": "Alex Rivera", "sender_title": "Sales Lead",
                                          "sender_organization": "Green Mower Co"})
        self.assertEqual(profile, {"sender_name": "Alex Rivera", "sender_title": "Sales Lead",
                                   "sender_organization": "Green Mower Co"})
        body = "Hello,\n\nClub Azul is in Spain.\n\nI am reaching out from Green Mower Co to share a mowing option.\n\nBest regards,\nAlex Rivera"
        out = assess_email_grounding(subject="Idea", body=body, facts=FACTS,
                                     config={**profile, "product_or_service": "mower"})
        self.assertEqual(out["high_risk_claims"], [])
        self.assertEqual(out["quality_status"], "VERIFIED")

    def test_02_sender_organization_missing_flags_unverified_identity(self):
        body = "Hello,\n\nClub Azul is in Spain. I am reaching out from Acme Robotics to share a mowing option."
        out = assess_email_grounding(subject="Idea", body=body, facts=FACTS, config={})
        self.assertIn("unverified_sender_identity", out["high_risk_claims"])
        self.assertIn("sender_organization", out["missing_information"])
        self.assertEqual(out["quality_status"], "NEEDS_REVIEW")

    def test_03_sender_name_and_title_missing_do_not_fabricate(self):
        body = "Hello,\n\nClub Azul is in Spain. Our mower supports turf maintenance."
        out = assess_email_grounding(subject="Idea", body=body, facts=FACTS, config={})
        self.assertEqual(out["high_risk_claims"], [])
        self.assertEqual(out["quality_status"], "VERIFIED")
        fabricated = assess_email_grounding(
            subject="Idea", body="My name is Alex Rivera, Sales Lead at Green Mower Co. Club Azul is in Spain.",
            facts=FACTS, config={})
        self.assertIn("unverified_sender_identity", fabricated["high_risk_claims"])
        self.assertIn("sender_name", fabricated["missing_information"])

    def test_04_model_outputs_from_comma_repaired_and_checked(self):
        raw = "Hello,\n\nI am reaching out from, where we specialize in turf maintenance for Club Azul."
        repaired, notes = repair_sender_statements(raw)
        self.assertIn("repaired_from_comma_where", notes)
        self.assertNotIn("from,", repaired)
        self.assertIn("because we specialize", repaired)
        out = assess_email_grounding(subject="Idea", body=repaired, facts=FACTS, config={})
        self.assertEqual(out["high_risk_claims"], [])
        unrepaired = assess_email_grounding(subject="Idea", body=raw, facts=FACTS, config={})
        self.assertIn("broken_sender_statement", unrepaired["high_risk_claims"])
        self.assertEqual(unrepaired["quality_status"], "NEEDS_REVIEW")

    def test_05_model_outputs_from_to_repaired(self):
        raw = "Hello,\n\nI am reaching out from to share a mowing idea for Club Azul."
        repaired, notes = repair_sender_statements(raw)
        self.assertIn("repaired_from_to", notes)
        self.assertEqual(repaired, "Hello,\n\nI am reaching out to share a mowing idea for Club Azul.")
        self.assertEqual(assess_email_grounding(subject="Idea", body=repaired, facts=FACTS, config={})["high_risk_claims"], [])

    def test_06_fabricated_sender_company_flagged_even_with_sender_name(self):
        body = "Hello,\n\nMy name is Alex Rivera and I am reaching out from Green Mower Co. Club Azul is in Spain."
        out = assess_email_grounding(subject="Idea", body=body, facts=FACTS,
                                     config={"sender_name": "Alex Rivera"})
        self.assertIn("unverified_sender_identity", out["high_risk_claims"])
        self.assertIn("sender_organization", out["missing_information"])

    def test_07_provided_organization_mismatch_rejected(self):
        body = "Hello,\n\nI am reaching out from Other Mower Co regarding Club Azul."
        out = assess_email_grounding(subject="Idea", body=body, facts=FACTS,
                                     config={"sender_organization": "Green Mower Co"})
        self.assertIn("unverified_sender_organization", out["high_risk_claims"])

    def test_08_normal_opener_and_normal_from_expression_preserved(self):
        body = "Hello,\n\nI learned about Club Azul from a recent RFEG listing. Our mower is designed to support turf maintenance."
        repaired, notes = repair_sender_statements(body)
        self.assertEqual(repaired, body)
        self.assertEqual(notes, [])
        self.assertEqual(assess_email_grounding(subject="Idea", body=body, facts=FACTS, config={})["high_risk_claims"], [])
        normal = "Hello,\n\nClub Azul is in Spain. Our mower offers an additional mowing option."
        self.assertEqual(repair_sender_statements(normal), (normal, []))

    def test_08b_model_persona_signoff_flagged_without_sender_profile(self):
        body = ("Hello,\n\nClub Azul is in Spain. Our mower supports turf maintenance.\n\n"
                "Best regards,\nQwen\nProduct Manager\nPinebrook Golf Club Solutions")
        out = assess_email_grounding(subject="Idea", body=body, facts=FACTS, config={})
        self.assertIn("unverified_sender_identity", out["high_risk_claims"])
        self.assertIn("sender_organization", out["missing_information"])

    def test_09_assist_postprocesses_broken_from_before_quality_check(self):
        email_out = _email("Club Azul",
                           "Hello,\n\nI am reaching out from, where we specialize in mowing for Club Azul.")
        server = _Server(lambda _p, pl: (200, {"response": json.dumps(email_out),
                                               "prompt_eval_count": 8, "eval_count": 40})).start()
        try:
            settings = ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                        ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")
            assist = OllamaModelAssist(OllamaClient(settings), settings=settings)
            out = assist.generate_email(config={"product_or_service": "mower"},
                                        company={"name": "Club Azul"}, contact={},
                                        facts=FACTS, tracking_url="", template=None)
            self.assertNotIn("from,", out["body"])
            self.assertIn("because we specialize", out["body"])
            self.assertEqual(out["quality_status"], "VERIFIED")
            prompt = server.requests[-1][1]["prompt"]
            self.assertIn('"sender_organization_provided": false', prompt)
            self.assertIn("If sender_organization is ABSENT", prompt)
        finally:
            server.stop()


class P202ClaimRiskTest(unittest.TestCase):
    def _assess(self, body: str, *, config: dict | None = None, facts: dict | None = None):
        return assess_email_grounding(subject="Idea for Club Azul", body=body,
                                      facts=facts if facts is not None else FACTS,
                                      config=config or {})

    def test_01_unsupported_reducing_operational_costs_flagged(self):
        out = self._assess("Hello,\n\nClub Azul is in Spain. Our mower ensures consistent maintenance and reducing operational costs.")
        self.assertIn("unverified_cost_reduction", out["high_risk_claims"])
        self.assertEqual(out["quality_status"], "NEEDS_REVIEW")
        self.assertTrue(any("reducing operational costs" in e["excerpt"] for e in out["claim_evidence"]))

    def test_02_unsupported_quantified_cost_reduction_flagged(self):
        out = self._assess("Hello,\n\nClub Azul is in Spain. We reduced labor costs by 40% for clubs.")
        self.assertIn("unverified_cost_reduction", out["high_risk_claims"])
        self.assertEqual(out["quality_status"], "NEEDS_REVIEW")

    def test_03_unsupported_no_supervision_flagged(self):
        out = self._assess("Hello,\n\nClub Azul is in Spain. The mower works without the need for constant human supervision.")
        self.assertIn("unverified_automation_claim", out["high_risk_claims"])

    def test_04_unsupported_fully_autonomous_flagged(self):
        out = self._assess("Hello,\n\nClub Azul is in Spain. We provide fully autonomous maintenance.")
        self.assertIn("unverified_automation_claim", out["high_risk_claims"])

    def test_05_allowed_value_propositions(self):
        for phrase in (
            "designed to support turf maintenance",
            "can help streamline maintenance workflows",
            "offers an additional mowing option",
            "may help reduce manual workload",
        ):
            out = self._assess(f"Hello,\n\nClub Azul is in Spain. Our mower {phrase}.")
            self.assertEqual(out["high_risk_claims"], [], phrase)
            self.assertEqual(out["quality_status"], "VERIFIED", phrase)
            self.assertEqual(classify_claim_risk(phrase, "")[0]["category"] if classify_claim_risk(phrase, "") else "allowed", "allowed")

    def test_06_supported_specific_performance_claim_allowed(self):
        config = {"value_proposition": "Cost savings of 30% and reduced labor costs verified in customer trials"}
        out = self._assess("Hello,\n\nClub Azul is in Spain. Our mower is reducing operational costs by 30%.",
                           config=config)
        self.assertEqual(out["high_risk_claims"], [])

    def test_07_human_edit_removing_claim_clears_flag_and_recheck(self):
        with tempfile.TemporaryDirectory() as d:
            email_out = _email("Club Azul",
                               "Hello,\n\nClub Azul is in Spain. Our mower reduces operational costs.")
            server = _Server(lambda _p, pl: (200, {"response": json.dumps(email_out),
                                                   "prompt_eval_count": 8, "eval_count": 40})).start()
            try:
                db, engine, cid = _setup_engine(d, companies=["Club Azul"], assist=OllamaModelAssist(
                    OllamaClient(ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                                  ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")),
                    settings=ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                              ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")))
                try:
                    engine.generate(cid)
                    mid = db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=?", (cid,))["id"]
                    before = engine.draft_review(cid, mid)
                    self.assertIn("unverified_cost_reduction", before["high_risk_claims"])
                    self.assertEqual(before["quality_status"], "NEEDS_REVIEW")
                    cleaned = "Hello,\n\nClub Azul is in Spain. Our mower is designed to support turf maintenance."
                    after = engine.review_draft(cid, mid, body=cleaned, mark_reviewed=True)
                    self.assertEqual(after["high_risk_claims"], [])
                    self.assertEqual(after["high_risk_claim_evidence"], [])
                    self.assertEqual(after["quality_status"], "VERIFIED")
                    self.assertEqual(after["review_status"], "HUMAN_REVIEWED")
                    self.assertEqual(after["send_authorization"], "NOT_AUTHORIZED")
                finally:
                    db.close()
            finally:
                server.stop()

    def test_04b_automation_claim_not_exempted_by_hedged_value_proposition(self):
        out = self._assess(
            "Hello,\n\nClub Azul is in Spain. This technology can help streamline workflows and reduce operational costs, "
            "all while operating without the need for constant human supervision.")
        self.assertIn("unverified_automation_claim", out["high_risk_claims"])
        self.assertNotIn("unverified_cost_reduction", out["high_risk_claims"])

    def test_07b_email_notes_are_instructions_not_verified_evidence(self):
        out = self._assess(
            "Hello,\n\nClub Azul is in Spain. Our mower reduces operational costs and works without the need for constant human supervision.",
            config={"email_notes": "reducing operational costs; without the need for constant human supervision"})
        self.assertIn("unverified_cost_reduction", out["high_risk_claims"])
        self.assertIn("unverified_automation_claim", out["high_risk_claims"])

    def test_08_human_retains_claim_and_stale_flags_never_override_recheck(self):
        with tempfile.TemporaryDirectory() as d:
            email_out = _email("Club Azul",
                               "Hello,\n\nClub Azul is in Spain. Our mower reduces operational costs.")
            server = _Server(lambda _p, pl: (200, {"response": json.dumps(email_out),
                                                   "prompt_eval_count": 8, "eval_count": 40})).start()
            try:
                settings = ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                            ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")
                db, engine, cid = _setup_engine(d, companies=["Club Azul"],
                                                assist=OllamaModelAssist(OllamaClient(settings), settings=settings))
                try:
                    engine.generate(cid)
                    mid = db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=?", (cid,))["id"]
                    retained = "Hello,\n\nClub Azul is in Spain. Our mower reduces operational costs and works without the need for constant human supervision."
                    after = engine.review_draft(cid, mid, body=retained, mark_reviewed=True)
                    self.assertIn("unverified_cost_reduction", after["high_risk_claims"])
                    self.assertIn("unverified_automation_claim", after["high_risk_claims"])
                    self.assertEqual(after["review_status"], "HUMAN_REVIEWED_WITH_WARNINGS")
                    self.assertEqual(after["quality_status"], "NEEDS_REVIEW")
                    self.assertEqual(after["send_authorization"], "NOT_AUTHORIZED")
                    view = engine.draft_review(cid, mid)
                    self.assertEqual(view["high_risk_claims"], after["high_risk_claims"])
                    self.assertEqual(view["high_risk_claim_evidence"], after["high_risk_claim_evidence"])
                    # A later clean recheck must erase the stale flags in the review view.
                    fixed = engine.review_draft(cid, mid, body="Hello,\n\nClub Azul is in Spain. Our mower supports turf maintenance.",
                                                mark_reviewed=True)
                    self.assertEqual(fixed["high_risk_claims"], [])
                    self.assertEqual(engine.draft_review(cid, mid)["high_risk_claims"], [])
                finally:
                    db.close()
            finally:
                server.stop()


class P203BatchIsolationTest(unittest.TestCase):
    @staticmethod
    def _outcomes(names: list[str], fail: set[str] | None = None):
        fail = fail or set()
        return {n: ([OllamaUnavailableError("Local Ollama service is unavailable")] if n in fail else [_email(n)])
                for n in names}

    def test_01_five_companies_all_success(self):
        names = [f"Club {i}" for i in range(1, 6)]
        assist = _ScriptedAssist(self._outcomes(names))
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=names, assist=assist)
            try:
                res = engine.generate(cid)
                self.assertEqual(res["batch_status"], "SUCCESS")
                self.assertEqual(res["drafted"], 5)
                self.assertEqual(res["failed_companies"], 0)
                self.assertEqual(engine.campaign(cid)["status"], "TEST_READY")
                self.assertEqual(len({r["draft_id"] for r in res["company_results"]}), 5)
            finally:
                db.close()

    def test_02_one_fails_four_succeed(self):
        names = [f"Club {i}" for i in range(1, 6)]
        assist = _ScriptedAssist(self._outcomes(names, {"Club 2"}))
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=names, assist=assist)
            try:
                res = engine.generate(cid)
                self.assertEqual(res["batch_status"], "PARTIAL_SUCCESS")
                self.assertEqual((res["drafted"], res["failed_companies"]), (4, 1))
                self.assertEqual(engine.campaign(cid)["status"], "TEST_READY")
                by_name = {r["company_name"]: r for r in res["company_results"]}
                self.assertIsNone(by_name["Club 2"]["draft_id"])
                self.assertEqual(by_name["Club 2"]["generation_status"], "FAILED")
                self.assertEqual(by_name["Club 2"]["attempt_count"], 2)
                self.assertEqual(assist.calls.count("Club 2"), 2)
                for name in names:
                    if name != "Club 2":
                        self.assertTrue(by_name[name]["draft_id"])
                        row = db.fetchone("SELECT company_id FROM outbound_messages WHERE id=?", (by_name[name]["draft_id"],))
                        company = db.fetchone("SELECT id FROM companies WHERE company_name=?", (name,))
                        self.assertEqual(row["company_id"], company["id"])
                self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=?", (cid,))["n"], 4)
            finally:
                db.close()

    def test_03_two_fail_three_succeed(self):
        names = [f"Club {i}" for i in range(1, 6)]
        assist = _ScriptedAssist(self._outcomes(names, {"Club 1", "Club 4"}))
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=names, assist=assist)
            try:
                res = engine.generate(cid)
                self.assertEqual((res["drafted"], res["failed_companies"]), (3, 2))
                self.assertEqual(res["batch_status"], "PARTIAL_SUCCESS")
                self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=?", (cid,))["n"], 3)
            finally:
                db.close()

    def test_04_first_failure_second_success_with_bounded_retry(self):
        assist = _ScriptedAssist({"Club 1": [OllamaProviderError("Generated email failed fact grounding: company name is absent"),
                                             _email("Club 1")]})
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Club 1"], assist=assist)
            try:
                res = engine.generate(cid)
                self.assertEqual(res["drafted"], 1)
                self.assertEqual(res["company_results"][0]["attempt_count"], 2)
                self.assertEqual(assist.calls, ["Club 1", "Club 1"])
            finally:
                db.close()

    def test_05_two_failures_stop_at_two_attempts(self):
        assist = _ScriptedAssist({"Club 1": [OllamaUnavailableError("Local Ollama service is unavailable"),
                                             OllamaUnavailableError("Local Ollama service is unavailable")]})
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Club 1"], assist=assist)
            try:
                res = engine.generate(cid)
                self.assertEqual(res["batch_status"], "FAILED")
                self.assertEqual(res["drafted"], 0)
                self.assertEqual(res["company_results"][0]["attempt_count"], 2)
                self.assertEqual(assist.calls, ["Club 1", "Club 1"])
                self.assertEqual(engine.campaign(cid)["status"], "FAILED")
            finally:
                db.close()

    def test_06_deterministic_grounding_rejection_is_not_retried(self):
        bad = _email("Club 1", subject="A practical idea", body="Hello,\n\nOur mower supports turf maintenance.")
        assist = _ScriptedAssist({"Club 1": [bad, bad]})
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Club 1"], assist=assist)
            try:
                res = engine.generate(cid)
                self.assertEqual(res["batch_status"], "FAILED")
                self.assertEqual(assist.calls, ["Club 1"])
                result = res["company_results"][0]
                self.assertEqual(result["quality_status"], "REJECTED")
                self.assertEqual(result["attempt_count"], 1)
                self.assertIn("company_name_not_grounded", result["error_reason"])
                self.assertIsNone(result["draft_id"])
                self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=?", (cid,))["n"], 0)
            finally:
                db.close()

    def test_07_failed_campaign_recovery_and_no_duplicate_on_rerun(self):
        names = ["Club 1", "Club 2"]
        assist = _ScriptedAssist({
            "Club 1": [OllamaUnavailableError("Local Ollama service is unavailable")] * 2,
            "Club 2": [_email("Club 2")],
        })
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=names, assist=assist)
            try:
                first = engine.generate(cid)
                self.assertEqual((first["drafted"], first["failed_companies"]), (1, 1))
                self.assertEqual(engine.campaign(cid)["status"], "TEST_READY")
                engine.fail(cid, reason="simulated operator failure")
                self.assertEqual(engine.campaign(cid)["status"], "FAILED")
                assist.outcomes["Club 1"] = [_email("Club 1")]
                recovered = engine.retry(cid, stage="generate")
                self.assertEqual(recovered["drafted"], 2)
                self.assertEqual(recovered["failed_companies"], 0)
                self.assertEqual(engine.campaign(cid)["status"], "TEST_READY")
                repeat = engine.generate(cid)
                self.assertEqual(repeat["drafted"], 2)
                self.assertTrue(all(r.get("reused_existing") for r in repeat["company_results"]))
                self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=?", (cid,))["n"], 2)
                self.assertEqual(assist.calls.count("Club 2"), 1)
            finally:
                db.close()

    def test_08_all_failed_campaign_state_and_cli_recovery_hint(self):
        import io
        from contextlib import redirect_stdout
        assist = _ScriptedAssist({"Club 1": [OllamaUnavailableError("Local Ollama service is unavailable")] * 2})
        with tempfile.TemporaryDirectory() as d:
            db, engine, cid = _setup_engine(d, companies=["Club 1"], assist=assist)
            failed = engine.generate(cid)
            self.assertEqual(failed["batch_status"], "FAILED")
            self.assertEqual(engine.campaign(cid)["status"], "FAILED")
            db.close()
            old = os.environ.get("DATABASE_PATH")
            os.environ["DATABASE_PATH"] = os.path.join(d, "t.sqlite3")
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = main(["campaign", "generate", cid])
                self.assertEqual(rc, 2)
                err = json.loads(buf.getvalue())
                self.assertEqual(err["code"], "STATE_TRANSITION_ERROR")
                steps = err["details"]["recovery_steps"]
                self.assertEqual(steps["current_status"], "FAILED")
                self.assertIn(f"python3 -m app campaign retry {cid} --stage generate", steps["commands"])
                self.assertIn(f"python3 -m app campaign resume {cid}", steps["alternative"])
                self.assertIn("No automatic recovery", steps["note"])
            finally:
                if old is None:
                    os.environ.pop("DATABASE_PATH", None)
                else:
                    os.environ["DATABASE_PATH"] = old


class P301OfflineIsolationTest(unittest.TestCase):
    def test_01_offline_suite_ignores_user_dotenv_ollama_mode(self):
        import subprocess
        code = (
            "import sys, os; sys.path.insert(0, 'tests'); import offline_isolation; "
            "from app.config import ProviderSettings; from app.factory import create_engine; "
            "from app.db import Database; "
            "db=Database(':memory:'); e=create_engine(db); "
            "print(ProviderSettings.from_env().provider_mode, e.model_assist is None, "
            "e.research.__class__.__name__); db.close()"
        )
        out = subprocess.check_output(
            [sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parents[1]),
            env={**os.environ, "AI_PROVIDER": "ollama", "OLLAMA_MODEL": "qwen2.5:7b-instruct-q4_K_M"},
            text=True).strip()
        self.assertEqual(out, "none True NoAIResearchProvider")

    def test_02_real_model_tests_require_explicit_opt_in(self):
        source = Path(__file__).read_text(encoding="utf-8")
        self.assertIn("import offline_isolation", source)
        self.assertNotIn("AI_PROVIDER=\"ollama\"", source.replace("offline_isolation", ""))


if __name__ == "__main__":
    unittest.main()
