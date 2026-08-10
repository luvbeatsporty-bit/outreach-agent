---
name: fjd-authorized-bulk-email
description: Prepare, approve, and execute FJD/Landscaping batch outreach emails using either a one-time current-thread approval or an explicitly configured, time-limited pre-authorized batch. Use for batch outreach, campaign queue preparation, pre-authorization setup or validation, sending, resend control, and send-result reconciliation. Never send from implied intent, an unvalidated manifest, or a changed campaign scope.
---

# FJD Authorized Bulk Email

Use this skill for every campaign that may send more than one customer email, including first-touch outreach, follow-ups, resends, and bulk contact updates.

Treat sending as an external side effect. Preserve all recipient safety checks regardless of authorization mode.

## Authorization modes

### Standard one-time approval

Use a `single_run` manifest when the user approves one exact batch in the current Codex thread. Require a direct, unambiguous send-now approval identifying the campaign or immutable queue, recipient scope, sender mailbox(es), template/version, and recipient limit.

### Pre-authorized batch continuation

Use a `preauthorized_batch` manifest only after the user explicitly creates it in the current Codex thread. The initial authorization must identify all of the following:

- campaign ID and recipient scope;
- immutable JSONL queue and its SHA-256 hash;
- sender mailbox(es);
- template ID/version;
- total recipient limit;
- allowed send window and expiry; and
- the durable append-only send-results file.

After successful validation, a runner may continue sending from that exact queue without requesting a new chat confirmation **only** while the manifest is unexpired and all validations pass. Require `--continuation` when validating a pre-authorized continuation; never infer it from “continue”, an old task, a prior batch, or a queue file.

Any change to recipients/queue hash, declared recipient scope, sender mailbox, template, recipient limit, campaign ID, send window, or expiry invalidates the pre-authorization. Stop and obtain a new explicit pre-authorization. A pre-authorization does not authorize resends, follow-ups, or new recipients unless its immutable queue contains those exact records and the manifest explicitly permits them.

## Non-negotiable safety gate

Before every send attempt, require all of the following:

1. A valid, unexpired `single_run` or `preauthorized_batch` manifest. Validate it with the bundled script and pass the live campaign ID, actual sender mailbox, actual template ID, and `--continuation` for pre-authorized continuations.
2. An immutable JSONL queue whose current SHA-256 hash, normalized-recipient deduplication, campaign IDs, senders, and template IDs pass validation.
3. A recipient count at or below the authorization limit, with confirmed prior sends from this authorization counted from the append-only results file.
4. A fresh per-recipient No-Go, suppression, unsubscribe, bounce, do-not-contact, legal/privacy, and manual-review check. Do not infer an exception from a prior run or from the queue alone.
5. A live sender-identity, rate-limit, idempotency, and per-recipient delivery check.

If any check is missing, failed, stale, or uncertain, stop before sending. Do not send a smaller test batch to bypass a failure. Never create authorization on the user’s behalf.

## Required workflow

### 1. Read governing instructions

Read the workspace `AGENTS.md`, `FJD_TERMINAL_OUTREACH_STANDARD_SOP.md`, campaign configuration, approved template, No-Go/suppression lists, and mailbox or Feishu routing references. Do not silently broaden geography, audience, template, sender, volume, timing, or follow-up scope.

Use Feishu/Lark mailbox tools by default. Use another provider only when the user explicitly requests it for that campaign.

### 2. Build an immutable, reviewable queue

Create a durable JSONL queue with one object per recipient. Include at minimum: `campaign_id`, `recipient`, `recipient_type`, `company`, `source_evidence_url`, `email_domain_match`, `sender_mailbox`, `template_id`, personalization inputs, suppression result, and queue status.

Deduplicate by normalized recipient address before hashing. Keep generic, inferred, free-mail, source-less, suppressed, or manual-review records out of the sendable queue and retain a row-level decision log for excluded records. Do not modify an approved queue in place; build a new queue and obtain a new manifest if the scope changes.

### 3. Create and validate authorization

For a standard run, show a preflight summary and obtain current-thread approval. For a pre-authorized batch, obtain the user’s initial explicit authorization once, then create the manifest using `references/preauthorization-schema.md`.

Validate every run immediately before the first send:

```bash
python3 scripts/validate_authorization.py path/to/manifest.json \
  --campaign-id "campaign-id" \
  --sender-mailbox "sender@example.com" \
  --template-id "template-v3" \
  --continuation
```

Omit `--continuation` for `single_run`. A successful validator result is necessary, not sufficient: also perform the fresh recipient-level safety checks below.

### 4. Send only while every gate passes

Re-check every recipient at send time against No-Go, unsubscribe, bounce, do-not-contact, legal/privacy, suppression, and manual-review sources. Skip and durably log blocked records; do not count them as sent or silently replace them.

Use bounded batches, provider/SOP rate limits, idempotency keys, and a durable send index. Before each send, ensure the recipient has no confirmed `sent` result for the same authorization and queue hash. Do not exceed the manifest limit across all runs.

Immediately append one result per attempted recipient to the manifest’s `send_results_path`. For a confirmed send, write at minimum: `authorization_id`, `queue_sha256`, `recipient`, `sender_mailbox`, `template_id`, timestamp, provider message ID, and `status: "sent"`. Record failures separately; never claim delivery from a process exit code alone.

For emails containing images, place compressed images inline in the HTML body at their intended positions and attach the same compressed files as fallback. For DOCX templates, extract embedded images, preserve placement, compress for mobile display, and inspect MIME structure when the mail tool allows it.

Send the required Feishu/Lark notification after each confirmed email when the campaign workflow requires it. Do not send internal analysis or no-send summaries to sales groups.

### 5. Reconcile and stop safely

Reconcile results against the immutable queue after every batch. Stop immediately when provider/API coverage is uncertain, validation fails, the manifest expires, a scope field changes, the limit is reached, or any recipient safety source cannot be checked. Retry only when the same manifest explicitly permits retries and coverage is certain; never resend a confirmed message automatically.

## References and validation

- Read `references/preauthorization-schema.md` for manifest fields and examples.
- Read `references/preflight-checklist.md` for the required review order.
- Run `python3 scripts/self_test_authorization.py` after installing or changing this skill.
