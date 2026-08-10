#!/usr/bin/env node
'use strict';

const assert = require('assert');
const { VERSION, classifySharedGate } = require('./fjd_reply_monitor_shared_rules');

function gateOf(input) {
  return classifySharedGate(input);
}
function categoryOf(input) {
  const gate = gateOf(input);
  return gate && gate.result && gate.result.category;
}

const cases = [
  ['bounce', { subject: 'Delivery Status Notification (Failure)' }, 'bounce_or_delivery_failure'],
  ['verification', { replyText: 'Please click here to verify your email before delivery.' }, 'verification_or_gatekeeper'],
  ['automatic reply', { replyText: 'Automatic reply: I am out of office until Monday.' }, 'automatic_reply_or_ooo'],
  ['ticket acknowledgement', { replyText: 'We have received your inquiry and will respond within 2 business days.' }, 'ticket_or_system_message'],
  ['portal notice', { replyText: 'A document has been shared. View the document in the portal.' }, 'portal_or_file_notice'],
  ['newsletter', { replyText: 'View this email in your browser. Manage your preferences.' }, 'unsolicited_marketing_or_advertising'],
  ['explicit unsubscribe', { replyText: 'Remove me from your mailing list. Stop emailing me.' }, 'explicit_opt_out_or_complaint'],
  ['spam complaint', { replyText: 'This is spam. Stop contacting our club.' }, 'explicit_opt_out_or_complaint'],
];

for (const [name, input, expected] of cases) {
  assert.strictEqual(categoryOf(input), expected, `${name}: expected ${expected}`);
}

const suppression = gateOf({ replyText: 'Remove me from your mailing list.' });
assert.strictEqual(suppression.kind, 'suppression');
assert.strictEqual(suppression.result.contact_permission, 'prohibited');

const humanNonOptOutReplies = [
  'No thanks.',
  'Not interested at the moment.',
  'Our needs are being met at this stage.',
  'We already use Toro and have no current need.',
  'Wrong person.',
  'We do not operate a sports pitch and are not responsible for field maintenance.',
  'I have passed this on to our Superintendent.',
  'I am no longer responsible; please contact Jane in Operations.',
];
for (const replyText of humanNonOptOutReplies) {
  assert.strictEqual(gateOf({ campaignType: 'sports_pitch', replyText }), null, `human non-opt-out must continue to sales classifier: ${replyText}`);
}

console.log(JSON.stringify({ ok: true, version: VERSION, passed: cases.length + 2 + humanNonOptOutReplies.length }, null, 2));
