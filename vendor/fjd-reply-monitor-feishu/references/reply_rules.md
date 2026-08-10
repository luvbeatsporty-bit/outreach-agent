# Reply Classification Rules — Human Reply First

**Controlling version:** `2026-08-04.7-human-reply-register`.

## Classification order

1. Strictly match the message to the current campaign send index. Ignore every unmatched message.
2. For each source `message_id`, extract only the newest customer-authored body. Remove quoted FJD outreach, old thread history, signatures, forwarded headers, and FJD unsubscribe footers. A quoted unsubscribe link is never evidence that the customer opted out.
3. Run the bundled shared runtime gate. It only returns a result for explicit opt-out/complaint or conclusively invalid non-human/system/marketing messages.
4. If the gate returns `suppression`, set `initial_reply_result=invalid`, `explicit_opt_out=true`, `contact_permission=prohibited`, `next_action=suppress_contact`; do not count, forward, flag, or put it in the review queue.
5. If the gate returns `invalid`, log the message only; do not count, forward, flag, or put it in the review queue.
6. If the gate is clear and the content is confirmed human and content-bearing, classify it as `valid`, set `effective_reply=true`, `sales_final_status=pending_sales_review`, and send its original native mail card to the campaign sales chat.
7. If humanity or the opt-out meaning is genuinely unresolved, classify as `uncertain`, set `manual_review_required=true`, and share the original card only to Bruce's review chat.

## Valid human replies

All confirmed human non-opt-out campaign replies are initially valid—even if negative, not actionable, or not a fit today. Examples include:

- price, material, demo, meeting, or product questions;
- referrals, internal forwarding, copied colleagues, and replacement/contact-person information;
- “No thanks,” “Not interested,” “our needs are met,” “we already have a solution,” and “wrong person”;
- no current need, budget or timing constraints, existing suppliers, no relevant facility, or no maintenance responsibility;
- a human reply selling an unrelated product is not valid; it is unsolicited marketing and must be logged as invalid.

Do not infer an email address, phone number, product fit, date, or cross-sell direction. Contact/personnel changes are valid when human; the monitor must never send a customer email or resend campaign mail automatically.

## Invalid messages

- **Suppression:** clear unsubscribe, remove-from-list, stop-contact, deletion request, spam report, or clear marketing complaint.
- **Log only:** bounce, OOO, system/ticket acknowledgement, verification/gatekeeper, portal/file notice, unsolicited marketing, advertising, newsletter, or attempt to sell to FJD.

“Not interested,” “No thanks,” “we already have a supplier,” and ordinary “wrong person” language are not suppression evidence.

## Sales-owned final validation

For every `valid` initial reply, default `sales_final_status` is `pending_sales_review`. Codex must leave `sales_final_result` and `sales_invalidation_reason` blank and never overwrite sales-owned fields. Sales may later set:

- `active_opportunity`
- `follow_up_later`
- `converted`
- `invalidated_by_sales`

A sales invalidation never changes `initial_reply_result` and does not make the contact prohibited.

## Required record fields

```json
{
  "initial_reply_result": "valid | invalid | uncertain",
  "reply_source": "human | automatic | bounce | automated_marketing | uncertain",
  "is_human_reply": true,
  "explicit_opt_out": false,
  "reply_type": "positive_interest | information_request | demo_request | internal_forward | referral_contact_provided | human_decline | needs_met | not_currently_exploring | existing_supplier | budget_or_timing | wrong_contact | other_human_reply | unsubscribe | complaint | out_of_office | auto_reply | automated_marketing | bounce | uncertain",
  "contact_permission": "allowed | cooldown | follow_up_later | change_contact | prohibited | uncertain",
  "next_action": "assign_to_sales | schedule_demo | send_information | track_internal_referral | contact_referral | research_new_contact | follow_up_later | suppress_contact | wait_for_human_reply | data_cleanup | manual_review",
  "sales_final_status": "pending_sales_review | not_required | active_opportunity | follow_up_later | converted | invalidated_by_sales",
  "sales_final_result": "",
  "sales_invalidation_reason": "",
  "normalized_customer_email": "",
  "reply_summary_zh": "",
  "evidence": [],
  "confidence": 0.0,
  "manual_review_required": false,
  "manual_review_reason": ""
}
```

Store up to two brief evidence excerpts for human/non-human and opt-out determination. One lead is counted per normalized customer email for a campaign; later messages add immutable evidence and update that lead rather than counting a new initial valid reply.
