# Feishu/Lark Routing Rules — Human Reply First

All sales routing uses native Feishu/Lark mail cards so sales can open and reply to the original email.

## Campaign isolation

Each monitor configuration owns `sales_chat_id`, `review_chat_id`, and `manual_verification_chat_id`. Process and route only messages matched to that campaign's send index. Never forward replies from another country, sender, terminal, or campaign.

## Routes

- **Confirmed human, non-opt-out reply:** send the original native mail card to `sales_chat_id`, including human declines, no-current-need responses, existing solutions, no-facility statements, wrong contacts, referrals, and personnel changes. Set `sales_final_status=pending_sales_review`.
- **Explicit opt-out or complaint:** suppression only. Do not send to sales or review, do not flag, and do not count it as effective.
- **Bounce, OOO, system/ticket, verification, portal/file notice, unsolicited marketing/newsletter:** log only. Do not send to sales or review and do not flag.
- **Genuinely unresolved message:** send the original card only to `review_chat_id` / Bruce's review chat. Do not use review simply because a human reply is negative or does not ask for a demo.

Never send customer messages, extracted contact details, suspicious links, internal monitor summaries, diagnostics, test results, or correction notes to sales chats.

## Duplicate control and flagging

Keep each source message ID as immutable evidence. Before routing, check the sales register by normalized customer email and check durable sales-card evidence for the exact message ID. Do not create a new lead or initial-effective headline count for a later message from the same customer.

A historical successful native card is duplicate-prevention evidence, even when later revoked. Completed routing proof requires both:

1. a successful, non-revoked native mail-card share to the current campaign's `sales_chat_id`; and
2. a later successful `flagged` label operation on the original message.

Only after durable evidence of a successful sales-card share, add `flagged` to the source message. Do not flag suppression, invalid, review, revoked, or unresolved messages. Do not overwrite salesperson-entered follow-up fields when later evidence arrives.

## Misroutes

If a wrong-thread or non-human message was sent to sales, revoke the card when possible, append `native_mail_card_revocation_log.jsonl`, and report only in the owning Codex task. Never post a correction summary to sales.
