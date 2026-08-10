---
name: fjd-reply-monitor-feishu
description: Campaign-scoped FJD customer-reply monitoring with Feishu/Lark forwarding. Use when Codex needs to configure, build, run, audit, or repair outreach reply monitors for Feishu/Lark mailboxes; apply the human-reply-first gate; forward every confirmed human non-opt-out campaign reply to sales; preserve a one-lead-per-customer register; and keep final opportunity decisions with sales.
---

# FJD Reply Monitor Feishu

Use this skill for FJD terminal/customer outreach reply monitoring across countries and campaigns.

The monitor is campaign-scoped: it may read shared sender mailboxes, but it can only process replies matched to the current thread's campaign send index and can only forward to the Feishu/Lark chat configured for that campaign.

## Controlling policy — Human Reply First (2026-08-04.7-human-reply-register)

After strict campaign matching, every **confirmed, content-bearing human customer reply** is an initial effective sales reply unless it contains a clear opt-out, request to stop contact, or complaint/spam report. This includes interest, questions, referrals, rejection, no current need, existing solutions, no facilities, contact/personnel changes, wrong contact, and future timing.

The monitor must not decide whether the reply is a viable opportunity, whether another product might fit, or whether a lead should be closed. Sales makes that final decision. A human decline such as “No thanks,” “Not interested,” “we already have a solution,” “our needs are met,” or “wrong person” is **not** an unsubscribe and must be forwarded as an initial valid reply.

Only these are initially invalid:

- explicit opt-out, stop-contact request, deletion request, or clear complaint/spam report — suppress only; do not count, forward, flag, or send to review;
- bounce, OOO, system, ticket, verification, portal/file notice — log only; do not count, forward, or flag;
- unsolicited marketing, advertising, newsletter, or a third party attempting to sell to FJD — log only; do not count, forward, or flag.

If the newest customer-authored content cannot be reliably resolved as human versus non-human, or as ordinary decline versus opt-out, route the original native mail card **only** to Bruce's configured review chat. Do not create a manual-review queue merely because a reply is negative or lacks a demo request.

## Required config

Create or verify a per-campaign config before running a monitor:

```json
{
  "campaign_id": "country_terminal_campaign_id",
  "campaign_type": "sports_pitch",
  "monitored_mailboxes": ["sender@example.com"],
  "send_result_files": ["output/.../send_results.jsonl"],
  "sales_chat_id": "oc_sales_chat_id",
  "review_chat_id": "oc_bruce_review_chat_id",
  "manual_verification_chat_id": "oc_bruce_review_chat_id",
  "output_dir": "output/..._reply_monitor",
  "runtime_rules_version": "2026-08-04.7-human-reply-register",
  "route_policy": "human_non_opt_out_to_sales"
}
```

`review_chat_id` and `manual_verification_chat_id` must identify Bruce's review chat. Run `node scripts/validate_config.js <config.json>` when a config file exists.

## Required workflow

1. Load the current campaign send index from every configured `send_result_files` path. Verify paths and report loaded row counts. A missing, zero, or stale/unusually low send index is an error, never a clean no-reply result.
2. Scan only configured `monitored_mailboxes`; strict-match messages to the current campaign before classification.
3. For every new message ID, isolate the newest customer-authored text. Strip quoted FJD outbound history, signatures, forwarded history, and the unsubscribe link/footer quoted from FJD mail. A quoted unsubscribe link is never customer opt-out evidence.
4. Load `scripts/fjd_reply_monitor_shared_rules.js` and handle every non-null gate result before other classification. The bundled version must be `2026-08-04.7-human-reply-register`; do not use copied/private older classifiers.
5. For a confirmed human non-opt-out reply, write `initial_reply_result=valid`, `effective_reply=true`, `sales_final_status=pending_sales_review`, and route its original native mail card to `sales_chat_id`.
6. After durable successful sales-card evidence, add the `flagged` label to the original mail. A non-revoked successful card **and** later successful flag are the proof of completed routing.
7. Route only genuinely unresolved messages to Bruce's review chat. Log invalid/system/suppression messages without sales or review forwarding unless an explicit legal/compliance procedure requires otherwise.
8. Keep immutable message-ID evidence, but maintain one sales-register lead per normalized customer email. Later replies update the evidence and sales record; they never create a second lead or another initial-effective headline count.
9. Never overwrite salesperson-entered follow-up fields, sales status, or final-validation fields. Sales—not Codex—may set `active_opportunity`, `follow_up_later`, `converted`, or `invalidated_by_sales`.
10. Run startup compensation and red-flag audits. Never report a clean cycle if the runner failed, timed out, could not write `latest_run_summary.json`, or has stale/missing send-index evidence.

## Non-negotiable boundaries

- Do not process replies outside the current campaign allowlist or send them to another campaign's chat.
- Classify every `message_id` independently; use thread history only for campaign matching and context extraction.
- Do not send customer emails, resend campaign mail, infer a contact address, or open suspicious portal/file links.
- Do not post monitor summaries, diagnostics, tests, or correction notes to sales chats.
- Do not treat subject, sender display name, signature, attachment, `processed_message_ids`, or `FLAGGED` alone as classification/routing proof.
- A successful historical card remains duplicate-prevention evidence even if later revoked. Only a successful, non-revoked sales card plus a later successful flag proves completed routing.
- Do not convert a sales invalidation into a suppression. `invalidated_by_sales` does not mean opt-out.

## Required classification record

See `references/reply_rules.md` for the required fields and values. At minimum store the immutable source message ID, normalized customer email, `initial_reply_result`, reply source, opt-out evidence, route evidence, `sales_final_status`, and unchanged sales-owned fields.

## References

- Read `references/reply_rules.md` before classification or classifier changes.
- Read `references/routing.md` before Feishu/Lark routing.
- Read `references/artifacts.md` before creating output files or backfill logic.
- Run `node scripts/self_test_shared_rules.js` after any bundled-rule update.


