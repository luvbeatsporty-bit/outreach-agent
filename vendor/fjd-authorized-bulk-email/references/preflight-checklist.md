# Batch-send preflight checklist

Complete in order and record the result:

1. Authorization mode: choose `single_run` with current-thread send approval, or `preauthorized_batch` with a recorded initial explicit pre-authorization. Never infer either mode.
2. Scope: campaign ID, geography, recipient type, and exact immutable queue remain within the recorded recipient scope.
3. Queue integrity: JSONL queue hash matches, recipients are normalized and deduplicated, campaign/template/sender rows match, and held/manual-review rows are excluded.
4. Live recipient safety: No-Go, unsubscribe, bounce, legal/privacy, do-not-contact, suppression, and manual-review checks pass for each recipient now.
5. Content: template/version, personalization, links, images, attachments, and sender identity match the manifest.
6. Volume: queue count and cumulative confirmed sends are within the authorization limit; sender split and rate limits comply with SOP.
7. Manifest: expiry, send window, scope hash, queue hash, results file, requested campaign, active sender, and active template pass `scripts/validate_authorization.py`. Pre-authorized continuations must pass `--continuation`.
8. Execution: use bounded batches, idempotency/send index, per-recipient live safety check, and immediate append-only results.
9. Reconciliation: confirm sent/failed counts, detect duplicates, and stop on uncertain coverage. Never claim completion from a process exit code alone.

If any item is `fail` or `unknown`, do not send. A changed scope, queue, sender, template, limit, send window, or expiry requires a new explicit authorization.
