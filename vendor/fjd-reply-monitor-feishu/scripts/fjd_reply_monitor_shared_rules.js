'use strict';

// Canonical runtime gate for every FJD reply monitor.
// It blocks only conclusively invalid/suppression messages. A confirmed human
// non-opt-out reply must continue to the human-reply-first sales classifier.
const VERSION = '2026-08-04.7-human-reply-register';

function fold(value) {
  return String(value || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase();
}

function result(category, nextAction, extra = {}) {
  return {
    category,
    human_reply: false,
    effective_reply: false,
    should_forward: false,
    should_flag: false,
    next_action: nextAction,
    ...extra,
  };
}

// These expressions intentionally exclude ordinary declines such as "no thanks"
// and "not interested". Those are human non-opt-out replies and are sales-routed.
const OPT_OUT_OR_COMPLAINT_RE = /\b(unsubscribe|remove\s+(?:me|us|our (?:email|address|details))|take\s+(?:me|us)\s+off(?:\s+(?:your|the))?\s+(?:email|mailing|contact)\s+list|stop\s+(?:emailing|contacting)|do\s+not\s+contact(?:\s+(?:me|us))?(?:\s+again)?|don't\s+contact(?:\s+(?:me|us))?(?:\s+again)?|please\s+cease(?:\s+all)?\s+(?:further\s+)?(?:communication|contact)|delete\s+(?:my|our)\s+(?:personal\s+)?(?:data|information|details)|this\s+is\s+spam|report\s+(?:this|you)\s+(?:as\s+)?spam|stop\s+contacting\s+(?:our\s+)?(?:company|club|organisation|organization))\b/;
const BOUNCE_RE = /\b(undeliverable|undelivered|delivery status notification|delivery failure|failure notice|mail delivery subsystem|returned mail|recipient address rejected|mailbox unavailable|mailbox full|user unknown|host not found|address not found|message blocked|mailer-daemon|postmaster|\b550\b|5\.1\.1|5\.4\.1)\b/;
const VERIFICATION_RE = /\b(mailinblack|xefi|captcha|verify your email|sender verification|click here to deliver|deliver your email|challenge-response|quarantine|verification required|complete verification|human verification)\b/;
const AUTO_RE = /\b(automatic reply|auto[- ]?reply|autoresponder|out of office|out of town|\booo\b|vacation|annual leave|away from (?:the )?office|office closed|no access to (?:my )?email|respuesta automatica|reponse automatique)\b/;
const TICKET_OR_SYSTEM_RE = /\b(ticket|support portal|case number|request number|reference number|your request has been received|we have received your (?:email|message|inquiry)|thank you for contacting|auto-generated|automated response|respond within \d+ business (?:hours|days)|portal notification|security notification)\b/;
const PORTAL_OR_FILE_NOTICE_RE = /\b(a (?:file|document) (?:has been|was) (?:shared|uploaded)|files? (?:are|is) (?:available|ready) (?:for download|in the portal)|view (?:the )?(?:file|document) in (?:the )?portal|download (?:the )?(?:attached )?(?:file|document)|secure (?:portal|message) notification)\b/;
const UNSOLICITED_MARKETING_RE = /\b(view (?:this )?email in (?:your )?browser|manage (?:your )?preferences|special offer|limited[- ]time offer|coupon|newsletter|sponsored content|advertisement|advertising opportunity|book your stand|exhibitor package|promote your business|buy our|our (?:marketing|advertising) services)\b/;

function classifySharedGate({ subject = '', fromEmail = '', replyText = '', bodyText = '' } = {}) {
  // replyText/bodyText must be the already-cleaned newest customer-authored text.
  const reply = fold(replyText || bodyText);
  const envelope = fold(`${subject}\n${fromEmail}\n${reply}`);

  if (OPT_OUT_OR_COMPLAINT_RE.test(reply)) {
    return {
      kind: 'suppression',
      result: result('explicit_opt_out_or_complaint', 'Suppress this contact; do not count, forward, flag, or review.', {
        human_reply: true,
        explicit_opt_out: true,
        contact_permission: 'prohibited',
      }),
    };
  }
  if (BOUNCE_RE.test(envelope)) return { kind: 'invalid', result: result('bounce_or_delivery_failure', 'Log only; do not count, forward, or flag.') };
  if (VERIFICATION_RE.test(envelope)) return { kind: 'invalid', result: result('verification_or_gatekeeper', 'Log only; do not count, forward, or flag.') };
  if (AUTO_RE.test(envelope)) return { kind: 'invalid', result: result('automatic_reply_or_ooo', 'Log only; do not count, forward, or flag.') };
  if (TICKET_OR_SYSTEM_RE.test(envelope)) return { kind: 'invalid', result: result('ticket_or_system_message', 'Log only; do not count, forward, or flag.') };
  if (PORTAL_OR_FILE_NOTICE_RE.test(envelope)) return { kind: 'invalid', result: result('portal_or_file_notice', 'Log only; do not count, forward, or flag.') };
  if (UNSOLICITED_MARKETING_RE.test(envelope)) return { kind: 'invalid', result: result('unsolicited_marketing_or_advertising', 'Log only; do not count, forward, or flag.') };
  return null;
}

module.exports = { VERSION, fold, classifySharedGate };

