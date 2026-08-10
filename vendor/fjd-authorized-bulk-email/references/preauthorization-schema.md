# Authorization manifest schema

Use one manifest per immutable queue. Store it alongside the queue and its append-only result file. Do not edit an approved manifest in place; create a new manifest after any scope change.

## Common required fields

```json
{
  "status": "approved",
  "authorization_id": "unique-id",
  "authorization_mode": "preauthorized_batch",
  "approved_by": "user or approver identity",
  "approved_at": "2026-08-01T00:00:00Z",
  "expires_at": "2026-08-08T00:00:00Z",
  "campaign_id": "campaign-id",
  "recipient_scope": {
    "country": "US",
    "recipient_type": "landscaping-company",
    "source": "approved-leads-2026-08-01"
  },
  "recipient_scope_sha256": "sha256 of canonical recipient_scope JSON",
  "queue_path": "approved-queue.jsonl",
  "queue_sha256": "64 lowercase hex characters",
  "send_results_path": "approved-send-results.jsonl",
  "recipient_limit": 100,
  "sender_mailboxes": ["sender@example.com"],
  "template_id": "template-v3",
  "send_window": {
    "start": "2026-08-01T00:00:00Z",
    "end": "2026-08-08T00:00:00Z"
  },
  "allow_bulk_send": true,
  "allow_continuation": true,
  "allow_resends": false,
  "approval_statement": "On 2026-08-01, I explicitly pre-authorize campaign campaign-id for the immutable approved queue, sender@example.com, template-v3, up to 100 recipients, through 2026-08-08T00:00:00Z.",
  "notes": "optional scope notes"
}
```

Set `authorization_mode` to exactly `single_run` for a one-time current-thread send approval. It still uses the common fields, but set `allow_continuation` to `false` and do not pass `--continuation` to the validator.

## Pre-authorized continuation requirements

A `preauthorized_batch` manifest is valid for continuation only if all of these hold:

- the initial explicit approval is recorded in `approval_statement`;
- `allow_continuation` and `allow_bulk_send` are both `true`;
- current time is within `send_window` and before `expires_at`;
- canonical `recipient_scope` matches `recipient_scope_sha256`;
- the JSONL queue hash matches exactly, its recipients are normalized and unique, and every row has the same campaign/template and an allowed sender;
- the requested campaign, active sender mailbox, and active template match the manifest; and
- confirmed `sent` results for this authorization and queue hash are unique and remain at or below `recipient_limit`.

The validator does not replace live safety checks. Re-check No-Go, suppression, unsubscribe, bounce, do-not-contact, legal/privacy, and manual-review data for every recipient at send time.

## Hash commands

Calculate queue SHA-256:

```bash
shasum -a 256 approved-queue.jsonl
```

Calculate the canonical scope hash:

```bash
python3 -c 'import hashlib,json; s={"country":"US","recipient_type":"landscaping-company","source":"approved-leads-2026-08-01"}; print(hashlib.sha256(json.dumps(s,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest())'
```

## Queue and result formats

The immutable queue is JSONL: one object per non-empty line. Each row must include a non-empty `recipient`, matching `campaign_id`, matching `template_id`, and `sender_mailbox` included in `sender_mailboxes`.

Before the first send, create an empty `send_results_path` file. Append a JSON object after every attempt. A confirmed send must include at least:

```json
{
  "authorization_id": "unique-id",
  "queue_sha256": "64 lowercase hex characters",
  "recipient": "person@example.com",
  "sender_mailbox": "sender@example.com",
  "template_id": "template-v3",
  "timestamp": "2026-08-01T01:00:00Z",
  "provider_message_id": "provider-id",
  "status": "sent"
}
```

Do not reuse a manifest or authorization ID for a changed queue, a changed scope, a new template, a new sender, a changed limit, or a renewed send window. Create a new explicit authorization instead.
