# Reusable AI Sales Outreach Agent — Phase 3

A local, non-technical-user Web App for building and reviewing outbound campaigns. It reuses the existing Python `CampaignEngine`, SQLite workflow, research/import providers, reply gate, tracking, analytics, and vendored safety skills.

## Start normally (no Terminal required)

In Finder, double-click:

```text
scripts/Start Outreach Agent.command
```

It opens the local dashboard at `http://127.0.0.1:8787`.

Developer/advanced equivalent:

```bash
python3 -m app web
# or after installation:
outreach-agent web
```

The dashboard binds to localhost only. Use `python3 -m app web --with-tracking` when you want local tracking redirects on port 8080.

## Geography data

Campaign Step 1 uses a bundled, offline typed geography registry at
`app/data/geography_entities.json`. The Web App never downloads geography data
at runtime and does not use an AI provider to populate the selector.

### Geography Data Source

- **Primary dataset:** `amckenna41/iso3166-2` pinned source snapshot.
- **Dataset version:** `1.8.2`.
- **Source reference:** `https://github.com/amckenna41/iso3166-2`.
- **License:** MIT; redistribution in this ZIP and commercial product use are
  permitted subject to the included license notice.
- **Verified source archive SHA-256:**
  `8a19721b1db68c53ebc9cb30ceebe0fe02c1a8afd011664f7ea8d912f0bf7d84`.
- **Verified geography JSON SHA-256:**
  `dd85d8e6c72aa1ddaa64e806b3e108a057e514f5fb90fac830bb6e0a64bc8125`.
- **Verified LICENSE SHA-256:**
  `3b5d3d72410bc9f9313676069772a17b1103578c6c49f6560748517508a9cb30`.
- **Imported at:** recorded in the generated dataset metadata and
  `app/data/sources/iso3166-2-v1.8.2/PROVENANCE.json`.

The package vendors only the verified geography JSON, README, MIT LICENSE, and
generated provenance manifest under `app/data/sources/iso3166-2-v1.8.2/`. It
does **not** vendor, install, import, or execute code from the upstream project.

### Coverage and UI behavior

Under the product `UN_M49_CN_ALIGNED` display policy, the public Country
Registry contains **191** options:

- `LEVEL1_AVAILABLE`: **190**
- `LEVEL1_NOT_APPLICABLE`: **1** — Vatican City (`VA`), a city-state without a
  meaningful separate public Level-1 selector
- `LEVEL1_DATA_MISSING`: **0**
- `LEVEL1_COVERAGE_PERCENT`: **100.0%** of countries where a Level-1 selector
  is applicable (**99.5%** of all public options have verified Level-1 entries)

Country labels are derived from verified subdivision types, for example
**States**, **Provinces**, **Departments**, **Prefectures**, **Emirates**, or
**Territories**. If a country's first-level classifications are genuinely mixed
or have no reliable user-facing name, the selector uses **Regions**. Custom Area
remains available for informal areas such as Bay Area, Silicon Valley, and
Northern England; it is explicitly marked unverified.

Raw source codes and names are not the UI truth. The import pipeline applies
normalization into the Geography Entity Model and only then applies the display
policy:

```text
Pinned source ZIP → validate → normalize → display policy
→ geography_entities.json → offline Web selector
```

The policy remains separate from the raw source data. Taiwan is intentionally
not shown as a peer top-level Country option; `TW` imports normalize to `CN` and
resolve to the typed `CN-TW` entity (`中国台湾 / Taiwan, China`). `HK` and `MO`
remain external/interoperability aliases that resolve through the same China
hierarchy, rather than scattered business-code exceptions.

### Update procedure

Use only a reviewed, pinned ZIP. The update script reads data and provenance
text from the ZIP without executing upstream code:

```bash
python3 scripts/update_geography_data.py \
  --source-zip vendor_sources/iso3166-2_v1.8.2.zip
python3 scripts/update_geography_data.py --report
```

Before replacing the offline bundle, the script validates source/version/license
metadata, archive/data/license hashes, the expected source schema, unique
subdivision codes, and the parent graph. It then regenerates
`geography_entities.json`, `geography_coverage_report.json`, and the vendored
provenance files. Small curated overrides are limited to policy normalization
and a few lower-level examples; they are not the primary global database.

## Normal user workflow

1. Select **Create Campaign** from the Dashboard — no Settings setup is required first.
2. Complete the target, geography, research, and outreach steps. In Execution, select a connected Sender Account and a verified Test Recipient. **Developer / Demo Email** is available only as a secondary offline tool; it is not the ordinary-user default.
3. Upload/paste CSV/XLSX research or use manual/import mode with **AI Provider: None**. A customer’s **Official Website** is research data, not a Campaign input.
4. Add or select **Your Website** once: a Website Name and Website URL for your own company or landing page. Country-specific URL mappings are legacy data only and are not shown or created in the normal UI.
5. Select a template, generate drafts, and review the Preview. The system generates the campaign slug, safe UTM metadata, resolved destination URL, and one opaque tracking URL per contact. Links record attribution and redirect only to **Your Website**, never to a customer’s Official Website.
6. In **Settings → Test Recipients**, add an inbox you control, choose a connected real Sender Account, send the ownership verification email, and open the link. The one-time token expires after 30 minutes; the database stores only its SHA-256 hash.
7. Use **Send Test** only after typing `SEND TEST`. Real Test Mode selects exactly one draft and sends only to that Campaign’s active, verified Test Recipient—not to a lead, contact, CSV field, or arbitrary address.
8. In the real Test Recipient inbox, inspect the real email, click its tracking URL, reply in-thread, then select **Check matching Test Replies**. Only exact known Test-message threads from that verified inbox are read and classified.
9. Use **Settings** later to manage, edit, disable, or review reusable resources. View TEST-only activity, matching test replies, analytics, and the Human Review queue.

No OpenAI API key is needed for Fake, upload, manual research, templates, previews, test-only fake email, reply fixtures, or analytics.

## Email connector architecture

The Web App uses one test-only `EmailProvider` router. Provider presets include:

- Google / Gmail (Gmail and Google Workspace selection)
- Microsoft 365 / Outlook
- Feishu Mail
- iCloud Mail
- Yahoo Mail
- Other SMTP / IMAP
- Fake / Demo Email

The address suggestion is optional: known consumer domains receive a suggestion, while enterprise domains are never guessed. Provider-specific SMTP/IMAP configuration is stored separately from Campaign business logic.

### OAuth status

**Google and Microsoft OAuth are `OWNER_SETUP_REQUIRED`.** A product owner must create and configure official OAuth app registration, consent/redirect settings, and any tenant policy. This package does not bypass official OAuth requirements and does not claim OAuth is connected.

Where a provider allows it, an operator can instead choose its secure SMTP/IMAP mail-client or app-password method for a restricted real integration test later.

### Email mode model

The app deliberately separates three modes:

- **DEMO:** `Developer / Demo Email` is an offline, no-network simulation. It accepts only `.test` recipients and is intended for developer demos and automated tests. It is never shown as an ordinary-user default or reported as real delivery.
- **TEST:** a connected non-Fake Sender Account sends one selected draft to one active, verified Test Recipient resource. Messages receive a `[TEST]` subject prefix and test-only headers. The default limits are `TEST_SEND_DAILY_LIMIT=10` real sends per sender per day and `TEST_RECIPIENT_LIMIT=5` active resources.
- **PRODUCTION:** disabled. `LIVE_SEND=false` remains mandatory and no Test action is production authorization.

A Test Recipient is not a Sender Account and has no SMTP/IMAP credential. It can be disabled; deletion is blocked after its historical test audit is referenced. Test delivery audits, inbound replies, DNC suppression, tracking clicks, and analytics are tagged and isolated from production records.

### Credential safety

- The normal Web UX uses macOS Keychain / Local Secure Storage.
- SQLite stores only an opaque credential reference, never a password, API key, OAuth token, or webhook URL.
- Submitted secrets are not rendered, logged, or exported by the Web App.
- `.env` is retained only as advanced/developer compatibility; it is not the normal-user setup path.

For a remote verification link or a public tracking-link test, set `TRACKING_BASE_URL` to the app's public HTTPS base URL. The local default `http://127.0.0.1:8787` works only on the same computer.

## Current safety boundary

`LIVE_SEND=false` remains the required operating mode.

- Customer/lead production sending is hard blocked, including after a campaign is approved.
- No bulk production campaign can be sent from the Web App.
- No automatic real follow-up is enabled.
- A real adapter can perform only ownership verification, test connection checks, a one-draft Test send to the exact configured verified Test Recipient, and matching test replies.
- The sender/router rejects Fake-mode verification, unverified/disabled resources, recipient mismatches, any lead/contact destination, bulk Test sends, and all production sends before SMTP is opened.
- Receive monitoring is account-scoped and read-only; send-only accounts fail safely when reply monitoring is requested.
- The router identifies itself as real to `CampaignEngine`, so `start()` fails closed even if a real account is configured.
- The supplied `fjd-authorized-bulk-email` authorization skill remains a future boundary and is not invoked by Phase 3 for customer delivery.
- The existing reply gate remains the underlying reply rule engine; the UI does not create a second rule set.

## Notification channels

The UI can save Fake/Demo channels and securely record a user-owned Feishu **test** webhook for future restricted integration. Feishu real test delivery from a Web-saved Keychain reference remains intentionally disabled in this package until a dedicated stored-test connector is enabled and tested. No customer communication is sent through notification channels.

## Verification

All automated tests are hermetic: they use Fake providers, in-memory credentials, and mocked mail transports. They do not open SMTP, IMAP, Feishu, OpenAI, or production network connections. The real-test-mode suite verifies recipient hashing/expiry, exact-recipient enforcement, daily limits, test-reply isolation, and the production lock.

```bash
python3 -m unittest discover -s tests -v
DATABASE_PATH=/tmp/outreach-demo.sqlite3 AI_PROVIDER=fake LIVE_SEND=false python3 -m app demo-e2e
DATABASE_PATH=/tmp/outreach-none.sqlite3 AI_PROVIDER=none LIVE_SEND=false python3 -m app validate
python3 vendor/fjd-authorized-bulk-email/scripts/self_test_authorization.py
node vendor/fjd-reply-monitor-feishu/scripts/self_test_shared_rules.js
```

The Phase 3 test suite includes a no-socket Web E2E: Fake account → website → campaign → CSV research import → template → preview → fake test send → reply fixture → reply gate → analytics, plus the production-send hard block.

## Package

Build a portable, secret-free ZIP:

```bash
python3 scripts/build_distribution.py
```

The output is `dist/outreach-agent.zip`. It excludes databases, `.env` files, caches, logs, uploaded data, and local Keychain contents. Clean extraction verifies unit tests, Fake E2E, and no-AI validation.

## Render Web Service deployment

This repository can run as a Render Web Service without changing campaign,
research, email, geography, or production-send safety behavior. The committed
`render.yaml` starts the existing standard-library WSGI application; it does
not introduce Flask, FastAPI, Gunicorn, or a separate production send worker.

- **Root Directory:** leave blank (the repository root).
- **Build Command:** `python3 -m pip install --no-cache-dir ".[openai]"`
- **Start Command:** `python3 -m app web --host 0.0.0.0 --port "$PORT" --no-browser`
- **Health Check Path:** `/healthz`

Render supplies `PORT`; the start command binds the Web App to `0.0.0.0` only
in the hosted process. Local development is unchanged: `python3 -m app web`
continues to use `127.0.0.1:8787` by default.

The initial hosted instance creates an **empty** SQLite database in its
instance filesystem. No local `data/outreach.db`, local credential store, or
campaign/preflight data is deployed. Render's ordinary instance filesystem is
ephemeral, so create and attach a persistent disk before storing work you need
to retain; then set `DATABASE_PATH` to a path on that disk (for example,
`/var/data/outreach.db`) in the Render dashboard. Do not commit that database.

The committed Render defaults keep `AI_PROVIDER=none`, fake email and
notifications, and `LIVE_SEND=false`. Optional cloud configuration belongs in
Render Environment Variables, never in Git: `OPENAI_API_KEY`, model variables,
and any supported test-only connector variables. The existing local tracking
redirect server remains a separate localhost-only port and is intentionally not
started by the Render Web Service.
