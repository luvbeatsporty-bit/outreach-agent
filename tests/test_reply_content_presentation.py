from __future__ import annotations

import tempfile
import unittest
from email import message_from_bytes
from pathlib import Path

from app.db import Database, utc_now
from app.email_connector import AccountEmailRouter
from app.models import InboundMessage
from app.providers import FakeReplyClassifier
from app.web import LocalWebApp
from app.workflow import CampaignEngine, demo_config


class _CapturingClassifier(FakeReplyClassifier):
    def __init__(self) -> None:
        self.values: list[str] = []

    def classify(self, text: str) -> dict[str, object]:
        self.values.append(text)
        return super().classify(text)


class ReplyContentPresentationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "reply-content.sqlite3")

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def test_rfc2047_subject_decoding_handles_q_base64_mixed_and_invalid_values(self) -> None:
        self.assertEqual(
            AccountEmailRouter.decode_mime_subject("=?UTF-8?Q?Re=3A_=5BTEST=5D_Demo?="),
            "Re: [TEST] Demo",
        )
        self.assertEqual(
            AccountEmailRouter.decode_mime_subject("=?UTF-8?B?5L2g5aW977yM5oSf6LCi?="),
            "你好，感谢",
        )
        self.assertEqual(
            AccountEmailRouter.decode_mime_subject("Re: =?UTF-8?Q?Golf_=E7=90=83=E5=9C=BA?= Update"),
            "Re: Golf 球场 Update",
        )
        self.assertEqual(
            AccountEmailRouter.decode_mime_subject("=?UTF-8?Q?Re=3A?= =?UTF-8?B?IOWwj+W5tOaZuuWtkA==?=\r\n =?UTF-8?Q?_Demo?="),
            "Re: 小年智子 Demo",
        )
        self.assertEqual(AccountEmailRouter.decode_mime_subject("Plain subject"), "Plain subject")
        malformed = "=?utf-8?Q?not-valid=ZZ?="
        self.assertTrue(AccountEmailRouter.decode_mime_subject(malformed))

    def test_clean_reply_extraction_strips_163_and_common_english_history(self) -> None:
        cases = {
            "Interested. We'd be happy to arrange a demo.\n\n---- 回复的原邮件 ----\n发件人： Megan\n主题： Demo\nInterested old": "Interested. We'd be happy to arrange a demo.",
            "Yes, we'd like to see a demo.\n\n-----Original Message-----\nFrom: Megan\nSubject: Demo": "Yes, we'd like to see a demo.",
            "Sounds good.\n\nOn Aug 23, 2026, Megan wrote:\n> Previous content": "Sounds good.",
            "No thanks.\n\n> Previous content\n>> nested": "No thanks.",
            "Please unsubscribe.\n\n-----Original Message-----\nInterested in a demo": "Please unsubscribe.",
            "Thanks.\n\nFrom: Megan <sender@example.test>\nSent: Today\nTo: Me\nSubject: Demo\nOld body": "Thanks.",
            "谢谢。\n\n发件人：Megan\n发送日期：今天\n收件人：我\n主题：演示\n旧正文": "谢谢。",
            "Interested": "Interested",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(AccountEmailRouter.extract_clean_reply_text(raw), expected)

    def test_html_reply_uses_current_content_without_quote_containers(self) -> None:
        raw = b"""From: owner@example.test\r\nContent-Type: multipart/alternative; boundary=abc\r\n\r\n--abc\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<div>Interested.<br>Best, John</div><div class=\"gmail_quote\">On yesterday Megan wrote:<blockquote>Old campaign body</blockquote></div>\r\n--abc--\r\n"""
        message = message_from_bytes(raw)
        self.assertEqual(AccountEmailRouter.clean_message_text(message), "Interested.\nBest, John")

    def test_process_inbound_preserves_raw_body_but_classifies_clean_text(self) -> None:
        classifier = _CapturingClassifier()
        engine = CampaignEngine(self.db, classifier=classifier)
        sender_id = engine.add_email_account("Demo", "fake", "sender@example.test", "env:SMTP_PASSWORD")
        channel_id = engine.add_notification_channel("Test", "fake", "group://test")
        campaign_id = engine.create_campaign(demo_config(sender_id, channel_id))
        raw = "No thanks.\n\n-----Original Message-----\nInterested. We'd be happy to arrange a demo."
        result = engine.process_inbound(campaign_id, InboundMessage("reply-clean", "person@example.test", "Re: Demo", raw))
        self.assertEqual(result["intent"], "OTHER_HUMAN_REPLY")
        self.assertEqual(classifier.values, ["No thanks."])
        stored = self.db.fetchone("SELECT body,clean_reply_text FROM inbound_messages WHERE id='reply-clean'")
        self.assertEqual(stored["body"], raw)
        self.assertEqual(stored["clean_reply_text"], "No thanks.")

    def test_historical_stored_reply_renders_decoded_and_clean_without_resync(self) -> None:
        web = LocalWebApp(self.db)
        sender_id = web.engine.add_email_account("Demo", "fake", "sender@example.test", "env:SMTP_PASSWORD")
        channel_id = web.engine.add_notification_channel("Test", "fake", "group://test")
        campaign_id = web.engine.create_campaign(demo_config(sender_id, channel_id))
        raw = "Interested. We'd be happy to arrange a demo.\n\n---- 回复的原邮件 ----\n发件人： Megan\n主题： [TEST] Demo\nOld body"
        self.db.execute(
            "INSERT INTO inbound_messages(id,campaign_id,sender_email,subject,body,received_at) VALUES(?,?,?,?,?,?)",
            ("historic-mime", campaign_id, "test@example.test", "=?UTF-8?Q?Re=3A_=5BTEST=5D_Demo?=", raw, utc_now()),
        )
        page = web.handle("GET", "/replies").body
        self.assertIn("Re: [TEST] Demo", page)
        self.assertIn("Interested. We&#x27;d be happy to arrange a demo.", page)
        self.assertNotIn("回复的原邮件", page)
        self.assertEqual(self.db.fetchone("SELECT body FROM inbound_messages WHERE id='historic-mime'")["body"], raw)


if __name__ == "__main__":
    unittest.main()
