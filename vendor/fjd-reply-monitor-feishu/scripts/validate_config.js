#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');
const REQUIRED_RUNTIME_RULES_VERSION = '2026-08-04.7-human-reply-register';

const file = process.argv[2];
if (!file) {
  console.error('Usage: validate_config.js <config.json>');
  process.exit(2);
}

const resolved = path.resolve(file);
let cfg;
try {
  cfg = JSON.parse(fs.readFileSync(resolved, 'utf8'));
} catch (err) {
  console.error(`Invalid JSON config: ${resolved}`);
  console.error(err.message);
  process.exit(1);
}

const required = [
  'campaign_id',
  'monitored_mailboxes',
  'send_result_files',
  'sales_chat_id',
  'review_chat_id',
  'manual_verification_chat_id',
  'output_dir',
  'runtime_rules_version'
];

const errors = [];
for (const key of required) {
  if (cfg[key] === undefined || cfg[key] === null || cfg[key] === '') errors.push(`missing ${key}`);
}
for (const key of ['monitored_mailboxes', 'send_result_files']) {
  if (!Array.isArray(cfg[key]) || cfg[key].length === 0) errors.push(`${key} must be a non-empty array`);
}
for (const [i, p] of (cfg.send_result_files || []).entries()) {
  if (typeof p !== 'string' || !p.trim()) errors.push(`send_result_files[${i}] must be a non-empty string`);
  else if (!fs.existsSync(path.resolve(path.dirname(resolved), p)) && !fs.existsSync(p)) errors.push(`send_result_files[${i}] does not exist: ${p}`);
}
if (cfg.runtime_rules_version && cfg.runtime_rules_version !== REQUIRED_RUNTIME_RULES_VERSION) {
  errors.push(`runtime_rules_version must be ${REQUIRED_RUNTIME_RULES_VERSION}; private/copied older classifiers are not permitted`);
}
if (cfg.route_policy && cfg.route_policy !== 'human_non_opt_out_to_sales') {
  errors.push('route_policy must be human_non_opt_out_to_sales');
}

if (errors.length) {
  console.error('Config validation failed:');
  for (const e of errors) console.error(`- ${e}`);
  process.exit(1);
}

console.log(JSON.stringify({
  ok: true,
  config: resolved,
  campaign_id: cfg.campaign_id,
  monitored_mailboxes: cfg.monitored_mailboxes.length,
  send_result_files: cfg.send_result_files.length,
  runtime_rules_version: cfg.runtime_rules_version,
  sales_chat_id: cfg.sales_chat_id,
  review_chat_id: cfg.review_chat_id,
  manual_verification_chat_id: cfg.manual_verification_chat_id
}, null, 2));
