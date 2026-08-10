# Release notes

## 2026-08-04.7-human-reply-register

- Implements the authoritative v1.3 Human-Reply-First policy from `FJD_Demo_Outreach_Reply_Rules_Codex_Prompt_v1.3_CN.docx` (effective 2026-08-04).
- Routes every confirmed, content-bearing human campaign reply that is not an explicit opt-out/complaint to the campaign sales chat, including declines, no current need, existing solutions, no-facility replies, wrong contacts, referrals, and personnel changes.
- Removes previous gates that suppressed ordinary human declines, sports no-facility messages, data corrections, and contact changes.
- Limits invalid messages to explicit suppression, bounce/OOO/system/ticket/verification/portal-file notices, and unsolicited marketing/advertising/newsletters.
- Requires a one-lead-per-normalized-customer-email sales register and preserves immutable message evidence and salesperson-owned final fields.
- Prohibits automatic customer-email sending/resends and suspicious portal/file-link opening by the monitor.
- Updates runtime self-tests and routing/artifact guidance for the new policy.

## 2026-07-31.3

- Bundled the canonical content-first runtime gate inside the skill.
