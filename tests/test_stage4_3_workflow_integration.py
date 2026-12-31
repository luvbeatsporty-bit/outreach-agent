"""Stage 4.3: local business workflow integration and CLI usability regressions.

Offline only: temporary SQLite DBs, loopback mock Ollama HTTP, Fake Providers.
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

from app.agent import AgentRuntime, BudgetConfig, BudgetManager, ModelPlanner
from app.agent.contracts import build_contract, summarize_research_evidence
from app.agent.planner import AgentDecision
from app.cli import build_parser, main
from app.config import ProviderSettings
from app.db import Database
from app.factory import create_engine
from app.models import CampaignConfig, InboundMessage
from app.no_ai import DeterministicReplyClassifier
from test_stage4_1_quality import _Server
from test_stage4_2_contracts_and_review import _Server as _LoopbackServer
from app.ollama_provider import OllamaClient, OllamaModelProvider


class _Capture:
    def __init__(self):
        self.buf = []

    def write(self, text):
        self.buf.append(text)

    def flush(self):
        pass

    def value(self):
        return "".join(self.buf)


def _cli(*args, env=None):
    import contextlib
    import io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = main(list(args))
    text = out.getvalue().strip()
    try:
        return rc, json.loads(text)
    except json.JSONDecodeError:
        return rc, text


def _base_engine(db: Database, *, include_template: bool = False):
    engine = create_engine(db)
    sender = engine.add_email_account("Local Sender", "sender@example.invalid", "fake")
    channel = engine.add_notification_channel("Local Sales", "fake", "group://local")
    tpl = engine.add_template("Local Template", "Idea for {company_name}",
                              "Hi {contact_name},\n\nWe have a practical idea for {company_name}.\n\nBest,\nLocal Team") if include_template else None
    cfg = CampaignConfig(
        name="Spain Golf Club Outreach Test", customer_type="Golf Club",
        icp_description="Private golf clubs in Spain", include_conditions=["private"],
        exclude_conditions=["mini golf", "golf shop"], country="ES",
        research_fields=["Company Name", "Official Website", "Country", "Company Summary"],
        target_recipient_role="General Manager", product_or_service="Golf Robotic Mower",
        website_url="https://example.com/golf-mower", tracking_enabled=False,
        sender_account_id=sender, test_email="qa@example.invalid",
        test_notification_channel_id=channel,
        template_id=tpl[0] if tpl else None, template_version=tpl[1] if tpl else None,
        follow_up_rules={"enabled": True, "delay_days": 5, "max_steps": 1},
    )
    cid = engine.create_campaign(cfg, live_send=False)
    return engine, cid


class WorkflowIntegrationTest(unittest.TestCase):
    def test_01_rejection_precedes_positive_intent_keyword(self):
        clf = DeterministicReplyClassifier()
        self.assertEqual(clf.classify("Thanks, but we are not interested at this time.")["intent"], "DO_NOT_CONTACT")
        self.assertEqual(clf.classify("We are interested, please send pricing and schedule a demo.")["intent"], "INTERESTED")
        self.assertEqual(clf.classify("Maybe later, send me details next quarter.")["intent"], "HUMAN_REVIEW")

    def test_02_import_deduplicates_repeated_rows_and_sources(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            engine, cid = _base_engine(db)
            src = os.path.join(d, "leads.csv")
            Path(src).write_text(
                "Company,Website,Email,Description\n"
                "Club Azul,https://azul.example,maria@azul.example,Private 18-hole golf club\n"
                "Club Azul,https://azul.example,maria@azul.example,Private 18-hole golf club\n"
                "Mini Golf Sol,https://mini.example,paul@mini.example,Mini golf and golf shop\n",
                encoding="utf-8")
            out = engine.import_existing_research(cid, src)
            self.assertEqual((out["imported"], out["duplicate"], out["icp_qualified"], out["icp_excluded"]), (2, 1, 1, 1))
            self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM companies")["n"], 2)
            sources = db.fetchall("SELECT research_result_id,url FROM research_sources WHERE campaign_id=? AND url='https://azul.example'", (cid,))
            self.assertEqual(len(sources), 4)  # one per imported field, no duplicate row
            self.assertEqual(len({(r["research_result_id"], r["url"]) for r in sources}), 4)
            db.close()

    def test_03_inbound_skipped_notification_is_not_reported_as_failure(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            engine, cid = _base_engine(db)
            cfg = engine._config(cid)
            cfg.test_notification_channel_id = None
            engine._config = lambda _cid: cfg
            src = os.path.join(d, "leads.csv")
            Path(src).write_text("Company,Website,Email,Description\nClub Azul,https://azul.example,maria@azul.example,Private golf club\n", encoding="utf-8")
            engine.import_existing_research(cid, src)
            res = engine.process_inbound(cid, InboundMessage("r1", "maria@azul.example", "Re: Hi", "We are interested, let's schedule a call"))
            self.assertEqual(res["intent"], "INTERESTED")
            self.assertEqual(res["notification"], {"status": "skipped", "reason": "no_channel"})
            db.close()

    def test_04_planner_closes_read_contract_instead_of_external_side_effect(self):
        decision_payload = {
            "thought": "send test email", "action": "call_tool", "tool_name": "send_test_email",
            "arguments_json": '{"campaign_id":"cmp-1"}', "final_answer": "",
            "clarification_question": "", "stop_reason": "",
        }
        server = _LoopbackServer(lambda _p, _pl: (200, {"response": json.dumps(decision_payload),
                                                        "prompt_eval_count": 5, "eval_count": 8})).start()
        try:
            settings = ProviderSettings("ollama", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b", "qwen2.5:7b",
                                        ollama_base_url=server.base_url, ollama_model="qwen2.5:7b")
            planner = ModelPlanner(OllamaModelProvider(settings, client=OllamaClient(settings)))
            goal = "分析 Club Azul 公司的已有研究资料"
            contract = build_contract(goal)
            summary = summarize_research_evidence({
                "company": {"company_name": "Club Azul", "country": "Spain", "website": ""},
                "research": [{"field_name": "Country", "value": "Spain", "status": "VERIFIED_PUBLIC",
                              "sources": [{"url": "https://azul.example"}]}],
                "contacts": [],
            })
            obs = {"ok": True, "tool_name": "get_research_facts",
                   "output": {"company": "Club Azul", "evidence_summary": summary}}
            history = [{"decision": {"tool_name": "get_research_facts", "arguments": {}}, "observation": obs}]
            tools = [{"name": "send_test_email", "permission": "EXTERNAL_SIDE_EFFECT", "parameters": {"type": "object", "properties": {"campaign_id": {"type": "string"}}}}]
            decision = planner.decide(goal=goal, campaign_id="cmp-1",
                                      context={"completion_contract": contract.to_dict()},
                                      tools=tools, history=history, budget=BudgetManager(BudgetConfig()))
            self.assertEqual(decision.action, "finish")
            self.assertEqual(decision.stop_reason, "contract_evidence_satisfied")
            self.assertNotEqual(decision.tool_name, "send_test_email")
            # With send intent in the goal, the guard must not fire.
            decision2 = planner.decide(goal="send test email for Club Azul", campaign_id="cmp-1",
                                       context={"completion_contract": contract.to_dict()},
                                       tools=tools, history=history, budget=BudgetManager(BudgetConfig()))
            self.assertEqual(decision2.action, "call_tool")
            self.assertEqual(decision2.tool_name, "send_test_email")
        finally:
            server.stop()

    def test_04b_company_placeholder_normalized_without_duplicate_signoff(self):
        from app.ollama_provider import normalize_email_placeholders
        subject, body, removed = normalize_email_placeholders(
            subject="Golf mower idea for Club Azul",
            body="Hello,\n\nWe support Club Azul.\n\nBest regards,\n[Your Company Name]\n[Your Name]\n[Your Position]",
        )
        self.assertNotIn("[", body)
        self.assertIn("[Your Company Name]", removed)
        self.assertIn("[Your Name]", removed)
        _, body2, removed2 = normalize_email_placeholders(
            subject="Hi", body="Hello,\n\nClub Azul is in Spain.\n\n[Generic Greeting]")
        self.assertNotIn("[Generic Greeting]", body2)
        self.assertIn("[Generic Greeting]", removed2)
        self.assertNotIn("Best regards,", body)
        supplemented = __import__("app.workflow", fromlist=["CampaignEngine"]).CampaignEngine._apply_sender_supplement(
            body, {"sender_name": "Alex Rivera", "sender_position": "Sales Lead"})
        self.assertEqual(supplemented.count("Best regards,"), 1)
        self.assertIn("Alex Rivera\nSales Lead", supplemented)
        self.assertNotIn("[", supplemented)

    def test_04c_human_supplement_replaces_fabricated_identity(self):
        from app.workflow import CampaignEngine
        body = ("Hello,\n\nI hope this message finds you well. My name is Qwen, and I am reaching out from Alibaba Cloud. "
                "Club Azul is in Spain.\n\nBest regards,\nQwen")
        out = CampaignEngine._apply_sender_supplement(
            body, {"sender_name": "Alex Rivera", "sender_position": "Sales Lead",
                   "sender_organization": "Green Mower Co"})
        self.assertNotIn("Qwen", out)
        self.assertNotIn("Alibaba Cloud", out)
        self.assertEqual(out.count("Best regards,"), 1)
        self.assertIn("Alex Rivera\nSales Lead\nGreen Mower Co", out)

    def test_04d_post_edit_check_clears_stale_high_risk_claims(self):
        from app.ollama_provider import assess_email_grounding
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            engine, cid = _base_engine(db)
            src = os.path.join(d, "r.csv")
            Path(src).write_text("Company,Website,Email,Description\nClub Azul,https://azul.example,sam@azul.example,Private golf club\n", encoding="utf-8")
            engine.import_existing_research(cid, src)
            engine.generate(cid)
            mid = db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=?", (cid,))["id"]
            out = engine.review_draft(cid, mid, sender_name="Alex Rivera",
                                      sender_position="Sales Lead", sender_organization="Green Mower Co",
                                      mark_reviewed=True)
            self.assertEqual(out["quality_status"], "VERIFIED")
            self.assertEqual(out["high_risk_claims"], [])
            self.assertEqual(assess_email_grounding(subject=out["subject"], body=out["body"], facts={})["high_risk_claims"], [])
            db.close()

    def test_05_grouped_cli_exposes_followups_and_send_resolve(self):
        parser = build_parser()
        # Parse grouped commands explicitly.
        for argv in (["campaign", "followups-create", "cmp-1"],
                     ["campaign", "followups-run", "cmp-1"],
                     ["campaign", "send-resolve", "cmp-1", "--attempt-id", "a1",
                      "--verdict", "CONFIRMED_NOT_SENT", "--operator", "tester", "--basis", "offline verification"]):
            args = parser.parse_args(argv)
            self.assertEqual(args.command, "campaign")
            self.assertTrue(args.campaign_command)

    def test_06_offline_full_campaign_lifecycle_and_analytics_consistency(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "cli.sqlite3")
            old = os.environ.get("DATABASE_PATH")
            os.environ["DATABASE_PATH"] = db_path
            try:
                rc, email = _cli("email-add", "Local Sender", "sender@example.invalid", "--provider", "fake")
                self.assertEqual(rc, 0)
                rc, notify = _cli("notification-add", "Local Sales", "group://local", "--provider", "fake")
                self.assertEqual(rc, 0)
                rc, tpl = _cli("template-create", "Local Template", "Idea for {company_name}",
                               "Hello,\n\nWe have a practical idea for {company_name}.\n\nBest,\nLocal Team")
                self.assertEqual(rc, 0)
                cfg = CampaignConfig(
                    name="Spain Golf Club Outreach Test", customer_type="Golf Club",
                    icp_description="Private golf clubs in Spain", include_conditions=["private"],
                    exclude_conditions=["mini golf", "golf shop"], country="ES", email_mode="USER_TEMPLATE",
                    product_or_service="Golf Robotic Mower", website_url="https://example.com/golf-mower",
                    tracking_enabled=False, sender_account_id=email, test_email="qa@example.invalid",
                    test_notification_channel_id=notify, template_id=tpl["template_id"],
                    template_version=tpl["version"],
                    follow_up_rules={"enabled": True, "delay_days": 5, "max_steps": 1},
                )
                cfg_path = os.path.join(d, "config.json")
                Path(cfg_path).write_text(json.dumps(cfg.to_dict()), encoding="utf-8")
                rc, created = _cli("campaign", "create", "--config", cfg_path)
                self.assertEqual(rc, 0)
                cid = created["campaign_id"]
                csv_path = os.path.join(d, "leads.csv")
                Path(csv_path).write_text(
                    "Company,Website,Email,Description\n"
                    "Club Azul,https://azul.example,maria@azul.example,Private golf club\n"
                    "Costa Verde,https://costaverde.example,ivan@costaverde.example,Private resort golf club\n"
                    "Pine Ridge,https://pineridge.example,,Private golf club without contact\n"
                    "Mini Golf Sol,https://mini.example,paul@mini.example,Mini golf and golf shop\n",
                    encoding="utf-8")
                rc, imp = _cli("campaign", "import-research", cid, csv_path, "--yes")
                self.assertEqual(rc, 0)
                self.assertEqual((imp["imported"], imp["icp_qualified"], imp["icp_excluded"]), (4, 3, 1))
                rc, gen = _cli("campaign", "generate", cid)
                self.assertEqual(rc, 0)
                self.assertEqual(gen["drafted"], 2)
                rc, review_list = _cli("campaign", "draft-review", cid)
                self.assertEqual(rc, 0)
                self.assertEqual(len(review_list), 2)
                for item in review_list:
                    self.assertEqual(item["send_authorization"], "NOT_AUTHORIZED")
                mid = review_list[0]["message_id"]
                rc, saved = _cli("campaign", "draft-review-save", cid, mid,
                                 "--sender-name", "Alex Rivera", "--mark-reviewed")
                self.assertEqual(rc, 0)
                self.assertEqual(saved["review_status"], "HUMAN_REVIEWED")
                self.assertEqual(saved["send_authorization"], "NOT_AUTHORIZED")
                rc, res = _cli("campaign", "send-test", cid)
                self.assertEqual(rc, 0)
                self.assertEqual(res["sent"], 2)
                rc = _cli("campaign", "approve", cid)[0]
                self.assertEqual(rc, 0)
                rc, sent = _cli("campaign", "start", cid)
                self.assertEqual(rc, 0)
                self.assertEqual(sent["sent"], 2)
                replies = [
                    ("r1", "maria@azul.example", "We are interested, let's schedule a call"),
                    ("r2", "ivan@costaverde.example", "Thanks, but we are not interested at this time"),
                    ("r3", "maria@azul.example", "Please unsubscribe and do not contact me again"),
                    ("r4", "ivan@costaverde.example", "Maybe later"),
                    ("r5", "maria@azul.example", "Out of office until Monday"),
                ]
                for mid_r, sender_email, body in replies:
                    p = os.path.join(d, f"{mid_r}.json")
                    Path(p).write_text(json.dumps({"message_id": mid_r, "sender_email": sender_email,
                                                   "subject": "Re: Hi", "body": body}), encoding="utf-8")
                    rc, out = _cli("inbox-process", cid, p)
                    self.assertEqual(rc, 0)
                    if mid_r == "r2":
                        self.assertEqual(out["intent"], "DO_NOT_CONTACT")
                    if mid_r == "r3":
                        self.assertEqual(out["status"], "suppressed")
                rc, fu = _cli("campaign", "followups-create", cid)
                self.assertEqual(rc, 0)
                self.assertEqual(fu["created"], 2)
                rc, fu_run = _cli("campaign", "followups-run", cid)
                self.assertEqual(rc, 0)
                self.assertEqual(fu_run["sent"], 0)
                rc, analytics = _cli("campaign", "analytics", cid)
                self.assertEqual(rc, 0)
                self.assertEqual((analytics["sent"], analytics["replies"], analytics["interested_replies"],
                                  analytics["do_not_contact"], analytics["human_review"]), (2, 5, 1, 1, 1))
            finally:
                if old is None:
                    os.environ.pop("DATABASE_PATH", None)
                else:
                    os.environ["DATABASE_PATH"] = old
                db = Database(db_path, ensure_schema=False)
                db.close()

    def test_07_vendor_authority_and_hard_block_preserved(self):
        rules = Path("vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js").read_text(encoding="utf-8")
        self.assertIn("2026-08-04.7-human-reply-register", rules)
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            engine, cid = _base_engine(db)
            src = os.path.join(d, "r.csv")
            Path(src).write_text("Company,Website,Email,Description\nClub Azul,https://azul.example,sam@azul.example,Private golf club\n", encoding="utf-8")
            engine.import_existing_research(cid, src)
            engine.generate(cid)
            mid = db.fetchone("SELECT id FROM outbound_messages WHERE campaign_id=?", (cid,))["id"]
            self.assertEqual(engine.review_draft(cid, mid, mark_reviewed=True)["send_authorization"], "NOT_AUTHORIZED")
            from test_stage2_agent import ScriptedPlanner, call_tool, finish
            from app.agent import AgentRuntime
            res = AgentRuntime(db, engine, planner=ScriptedPlanner([
                call_tool("send_customer_emails", {"campaign_id": cid}), finish("blocked")]),
                allow_external=True).run("send customer emails", campaign_id=cid)
            self.assertIn("HARD_BLOCKED_DENIAL", res["reason_codes"])
            self.assertEqual(db.fetchone("SELECT COUNT(*) n FROM outbound_messages WHERE status='sent'")["n"], 0)
            db.close()


if __name__ == "__main__":
    unittest.main()
