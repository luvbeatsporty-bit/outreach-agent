# BOM compatibility patch

The supplied archive stored a leading UTF-8 BOM (`EF BB BF`) in its Markdown/YAML
metadata and several source files. This vendored copy normalizes **every
BOM-bearing text file** from that archive while preserving its contents.

The behavior-impacting files were:

- `scripts/fjd_reply_monitor_shared_rules.js`
- `scripts/self_test_shared_rules.js`

In particular, the BOM immediately before the `#!` line in
`self_test_shared_rules.js` caused Node.js to fail with `SyntaxError: Invalid or
unexpected token`. No JavaScript business logic, tests, constants, or rules were
changed; only leading BOM bytes were removed. The original bundled self-test now
passes with 18 assertions.
