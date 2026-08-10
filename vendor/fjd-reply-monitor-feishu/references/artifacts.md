# Required Artifacts

Every campaign reply monitor must keep these files under `output_dir`:

- `reply_monitor_state.json`
- `reply_classification.csv`
- `sales_reply_register.csv` (one lead per normalized customer email)
- `bounce_or_system_replies.csv`
- `suppression_log.jsonl`
- `manual_verification_queue.csv`
- `manual_verification_share_log.jsonl`
- `native_mail_card_share_log.jsonl`
- `mail_flag_log.jsonl`
- `native_mail_card_revocation_log.jsonl`
- `uncertain_replies.csv`
- optional red-flag audit files
- `latest_run_summary.json`

## Reply classification and sales register

Keep immutable per-message classification evidence with: run timestamp, campaign ID, source mailbox, customer message ID, thread ID, sender, normalized customer email, matched send ID, subject, cleaned newest-reply excerpt, category, `initial_reply_result`, `human_reply`, `effective_reply`, explicit opt-out evidence, route action, target chat, native-card/Feishu message ID, and flag evidence.

Maintain one row per normalized customer email in `sales_reply_register.csv`. Later messages must append/retain source-message evidence and update that existing sales register row; they must not create a duplicate lead or increase the initial-effective headline count. Preserve salesperson-entered fields, including follow-up owner/date, `sales_final_status`, `sales_final_result`, and `sales_invalidation_reason`.

## Startup compensation and audit

At every run start, check campaign-matched recent messages, classification evidence, the sales register, sales-share evidence, flag evidence, and revocations. Compensate only when a required action is clear and no duplicate evidence exists.

`FLAGGED` or `processed_message_ids` alone are not evidence of routing. A successful historical card prevents duplicate sending even if later revoked; only a successful non-revoked sales card followed by a successful flag proves completed routing.

## Summary fields

`latest_run_summary.json` must include: scan timestamp, scanned mailboxes, send-index count, candidate messages checked, campaign-matched new messages, human replies, initial valid replies (unique normalized customer emails), later evidence updates, sales cards forwarded, flags added after forward, suppression count, invalid/system count by category, unresolved/review count, duplicates prevented, errors, and the runtime rules version.

Do not write a clean no-reply summary after a failed/timeout run, stale summary, missing output, or missing/zero/stale send index.
