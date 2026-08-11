"""Dependency-free WSGI Web App for the existing outreach workflow.

The UI deliberately stays thin: CampaignEngine, SQLite, tracking, reply gate and
provider safety controls remain the source of truth.  No browser route can start
customer/lead delivery or an automatic real follow-up.
"""
from __future__ import annotations

import html
import io
import json
import os
import tempfile
import threading
import webbrowser
from dataclasses import dataclass, replace
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse
from wsgiref.simple_server import WSGIRequestHandler, make_server

from .config import ProviderSettings
from .credential_store import CredentialStore, CredentialStoreError, default_credential_store, redact_error
from .db import Database, json_dumps, utc_now
from .email_connector import AccountEmailRouter, EmailConnectorError, EmailProviderRegistry
from .factory import create_engine
from .geography import (COUNTRY_REGISTRY, client_selector_data, code_for_name, hierarchy_paths,
                        metadata_for_code, normalize_country_code, normalize_locations)
from .models import CampaignConfig, InboundMessage
from .states import CampaignState
from .tracking_server import serve_tracking
from .workflow import CampaignEngine


@dataclass
class WebResponse:
    status: int = 200
    body: str = ""
    headers: dict[str, str] | None = None


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _csv(value: str) -> list[str]:
    return [part.strip() for part in value.replace("\n", ",").split(",") if part.strip()]


def _form_list(form: dict[str, str], json_name: str, legacy_name: str) -> list[str]:
    """Read tag-editor JSON while retaining legacy comma-separated callers."""
    value = _json(form.get(json_name, ""), None)
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return _csv(form.get(legacy_name, ""))


def _json(value: Any, default: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, json.JSONDecodeError):
        return default


def _option(value: str, label: str, selected: str = "") -> str:
    return f'<option value="{_e(value)}"{" selected" if value == selected else ""}>{_e(label)}</option>'


def _geography_selector_script(payload: dict[str, Any]) -> str:
    """Offline hierarchical selector. The server validates the posted entities again."""
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return """<script>
(() => {
  const data = """ + data + r""";
  const country = document.getElementById('country_code');
  const countryName = document.getElementById('country_name');
  const countrySearch = document.getElementById('country_search');
  const scopeInputs = [...document.querySelectorAll('input[name="geography_scope"]')];
  const group = document.getElementById('locations_group');
  const query = document.getElementById('location_search');
  const results = document.getElementById('location_results');
  const selectedBox = document.getElementById('selected_locations');
  const selectedHidden = document.getElementById('geography_entities_json');
  const legacyRegions = document.getElementById('regions_json');
  const legacyCities = document.getElementById('cities_json');
  const hint = document.getElementById('location_hint');
  const searchLabel = document.getElementById('location_search_label');
  const summary = document.getElementById('coverage_summary');
  const customToggle = document.getElementById('custom_area_toggle');
  const customGroup = document.getElementById('custom_area_group');
  const customInput = document.getElementById('custom_area_input');
  const customConfirm = document.getElementById('custom_area_confirm');
  const customAdd = document.getElementById('custom_area_add');
  const customError = document.getElementById('custom_area_error');
  let selected = [];
  const normal = value => String(value || '').trim().toLocaleLowerCase();
  const selectedScope = () => scopeInputs.find(input => input.checked)?.value || 'selected_regions';
  const typeLabel = item => item.type || item.level || 'Location';
  const context = item => (item.hierarchy || []).slice(1).join(' · ') || (data.countries[item.country_code]?.name || item.country_code);
  const display = item => `${item.display_name || item.name} — ${typeLabel(item)} — ${context(item)}`;
  const descendantsOf = (item, parentId) => {
    let cursor = item;
    while (cursor?.parent_id) { if (cursor.parent_id === parentId) return true; cursor = data.locations.find(candidate => candidate.id === cursor.parent_id); }
    return false;
  };
  const activeParent = () => [...selected].reverse().find(item => item.verified && item.level !== 'city' && item.level !== 'custom_area');
  const renderSelected = () => {
    selectedBox.replaceChildren();
    selected.forEach((item, index) => {
      const chip = document.createElement('span'); chip.className = 'location-chip' + (!item.verified ? ' unverified' : '');
      chip.append(document.createTextNode(display(item)));
      const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '×'; remove.setAttribute('aria-label', 'Remove ' + item.name);
      remove.addEventListener('click', () => { selected.splice(index, 1); renderSelected(); renderResults(); }); chip.append(remove); selectedBox.append(chip);
    });
    selectedHidden.value = JSON.stringify(selected);
    legacyRegions.value = JSON.stringify(selected.filter(item => item.level === 'admin_level_1').map(item => item.name));
    legacyCities.value = JSON.stringify(selected.filter(item => item.level === 'city').map(item => item.name));
    const countryItem = data.countries[country.value];
    summary.textContent = selectedScope() === 'entire_country' ? `Entire ${countryItem?.name || 'Country'}: no location restriction.` : (selected.length ? `Specific locations only (${selected.length} selected). Parent/child selections are retained as one typed hierarchy.` : 'Select one or more verified areas, or explicitly add an unverified Custom Area.');
  };
  const renderResults = () => {
    results.replaceChildren();
    const code = country.value, text = normal(query.value), parent = activeParent();
    if (!code) { hint.textContent = 'Select a country first.'; return; }
    const meta = data.countries[code];
    searchLabel.firstChild.textContent = `Search ${meta?.admin_level_1_label || 'Locations'}`;
    let candidates = data.locations.filter(item => item.country_code === code);
    const matchesText = items => text ? items.filter(item => normal(item.name).includes(text) || (item.aliases || []).some(alias => normal(alias).includes(text))) : items;
    if (parent) {
      const narrowed = candidates.filter(item => item.parent_id === parent.id || descendantsOf(item, parent.id));
      const narrowedMatches = matchesText(narrowed);
      // A selected branch guides refinement, but it must not lock the user
      // out of adding another branch (for example California and Nevada).
      // If a new query matches only elsewhere in the country, fall back to
      // the country-wide typed result instead of silently returning nothing.
      candidates = (narrowedMatches.length || !text) ? narrowed : candidates;
    }
    candidates = matchesText(candidates);
    candidates = candidates.filter(item => !selected.some(chosen => chosen.id === item.id)).slice(0, 20);
    hint.textContent = meta?.level1_status === 'LEVEL1_DATA_MISSING' ? 'Regional data is not available yet. You can add a custom area.' : 'Choose a verified location. Results show type and hierarchy.';
    candidates.forEach(item => {
      const button = document.createElement('button'); button.type = 'button'; button.className = 'location-result';
      button.innerHTML = `<b>${item.display_name || item.name}</b><span>${typeLabel(item)} · ${context(item)}</span>`;
      button.addEventListener('click', () => { selected.push(item); query.value = ''; renderSelected(); renderResults(); }); results.append(button);
    });
    if (text && !candidates.length) { const notice = document.createElement('p'); notice.className = 'muted'; notice.textContent = 'No verified matching location in this country.'; results.append(notice); }
  };
  const refreshCountry = () => {
    const meta = data.countries[country.value]; countryName.value = meta?.name || '';
    if (selected.length) { selected = []; customGroup.hidden = true; customError.textContent = ''; }
    renderSelected(); renderResults();
  };
  const refreshScope = () => { group.hidden = selectedScope() === 'entire_country'; renderSelected(); };
  country.addEventListener('change', refreshCountry); query.addEventListener('input', renderResults);
  scopeInputs.forEach(input => input.addEventListener('change', refreshScope));
  countrySearch.addEventListener('input', () => { const text = normal(countrySearch.value); [...country.options].forEach(option => { option.hidden = !!option.value && !normal(option.text).includes(text); }); });
  customToggle.addEventListener('click', () => { customGroup.hidden = !customGroup.hidden; customError.textContent = ''; if (!customGroup.hidden) customInput.focus(); });
  customAdd.addEventListener('click', () => {
    const name = customInput.value.trim(), code = country.value; customError.textContent = '';
    if (!code) return customError.textContent = 'Select a country before adding a Custom Area.';
    if (!name) return customError.textContent = 'Enter a Custom Area name.';
    const knownElsewhere = data.locations.find(item => normal(item.name) === normal(name) && item.country_code !== code);
    if (knownElsewhere) return customError.textContent = `${name} is not within ${data.countries[code]?.name || code}. Choose the verified result in its correct country instead.`;
    if (!customConfirm.checked) return customError.textContent = 'Confirm that this is an unverified Custom Area.';
    const id = `custom:${code}:${normal(name).replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'area'}`;
    if (!selected.some(item => item.id === id)) selected.push({id, name, display_name:name, country_code:code, level:'custom_area', type:'CUSTOM_AREA', parent_id:`country:${code}`, parent_name:data.countries[code]?.name || code, external_code:'', aliases:[], verified:false, user_defined:true, status:'UNVERIFIED_LOCATION', hierarchy:[data.countries[code]?.name || code, name]});
    customInput.value = ''; customConfirm.checked = false; customGroup.hidden = true; renderSelected(); renderResults();
  });
  refreshCountry(); refreshScope();
})();
</script>"""


class LocalWebApp:
    """Route dispatcher. Tests call ``handle`` directly; no socket is needed."""

    def __init__(self, db: Database, *, engine: CampaignEngine | None = None, credential_store: CredentialStore | None = None, registry: EmailProviderRegistry | None = None) -> None:
        self.db = db
        self.registry = registry or EmailProviderRegistry()
        self.credentials = credential_store or default_credential_store()
        self.engine = engine or self._build_web_engine()
        self.engine.email = AccountEmailRouter(db, self.credentials, self.registry)

    def _build_web_engine(self) -> CampaignEngine:
        mode_row = self.db.fetchone("SELECT value_json FROM app_settings WHERE key='ai_provider_mode'")
        mode = _json(mode_row["value_json"], "none") if mode_row else "none"
        settings = replace(ProviderSettings.from_env(), provider_mode=mode if mode in {"none", "fake", "openai"} else "none")
        ref_row = self.db.fetchone("SELECT value_json FROM app_settings WHERE key='ai_provider_credential_reference'")
        ref = _json(ref_row["value_json"], "") if ref_row else ""
        api_key = None
        if settings.provider_mode == "openai" and ref:
            try:
                api_key = self.credentials.get(str(ref))
            except CredentialStoreError:
                settings = replace(settings, provider_mode="none")
        return create_engine(self.db, settings=settings, openai_api_key=api_key)

    def _reload_web_engine(self) -> None:
        self.engine = self._build_web_engine()
        self.engine.email = AccountEmailRouter(self.db, self.credentials, self.registry)

    # --- WSGI / parsing ---
    def __call__(self, environ: dict[str, Any], start_response: Callable) -> list[bytes]:
        method = environ.get("REQUEST_METHOD", "GET").upper()
        target = environ.get("PATH_INFO", "/")
        if environ.get("QUERY_STRING"):
            target += "?" + environ["QUERY_STRING"]
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ.get("wsgi.input", io.BytesIO()).read(length) if length else b""
        form, files = self.parse_form(environ.get("CONTENT_TYPE", ""), body)
        response = self.handle(method, target, form, files)
        headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", **(response.headers or {})}
        start_response(f"{response.status} {HTTPStatus(response.status).phrase}", list(headers.items()))
        return [response.body.encode("utf-8")]

    @staticmethod
    def parse_form(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
        if not body:
            return {}, {}
        if content_type.startswith("application/x-www-form-urlencoded"):
            parsed = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
            return {key: values[-1] for key, values in parsed.items()}, {}
        form: dict[str, str] = {}
        files: dict[str, tuple[str, bytes]] = {}
        if content_type.startswith("multipart/form-data"):
            message = BytesParser(policy=policy.default).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if not name:
                    continue
                payload = part.get_payload(decode=True) or b""
                if part.get_filename():
                    files[name] = (part.get_filename() or "upload", payload)
                else:
                    form[name] = payload.decode(part.get_content_charset() or "utf-8", "replace")
        return form, files

    def handle(self, method: str, target: str, form: dict[str, str] | None = None, files: dict[str, tuple[str, bytes]] | None = None) -> WebResponse:
        parsed = urlparse(target)
        path = parsed.path.rstrip("/") or "/"
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        try:
            if method == "GET":
                return self._get(path, query)
            if method == "POST":
                return self._post(path, form or {}, files or {})
            return self.error(405, "This local app accepts only GET and POST requests.")
        except (ValueError, KeyError, EmailConnectorError, CredentialStoreError) as exc:
            if path.startswith("/settings/websites"):
                parts = path.split("/")
                edit_id = parts[3] if len(parts) > 4 and parts[4] == "edit" else ""
                page = self.page("Settings", self.settings_page(
                    website_edit_id=edit_id,
                    website_form_values=form or {},
                    error_message=redact_error(exc),
                ))
                page.status = 400
                return page
            return self.error(400, redact_error(exc))
        except Exception:
            # Never expose SQL, local paths, credentials, or tracebacks.
            return self.error(500, "The request could not be completed. No email or production send was attempted.")

    # --- routing ---
    def _get(self, path: str, query: dict[str, str]) -> WebResponse:
        notice = self.notice(query)
        if path == "/healthz":
            # A minimal, non-sensitive readiness check for platform health probes.
            # It validates that the app can read its SQLite connection without
            # exposing database paths, configuration, or credentials publicly.
            self.db.fetchone("SELECT 1")
            return self.json_response({"ok": True})
        if path.startswith("/settings/websites/") and path.endswith("/delete"):
            website_id = path.split("/")[3]
            return self.page("Settings", notice + self.settings_page(delete_website_id=website_id))
        if path.startswith("/settings/test-recipients/") and path.endswith("/verify"):
            recipient_id = path.split("/")[3]
            token = query.get("token", "")
            if not token:
                raise ValueError("Verification link is incomplete.")
            self.engine.verify_test_recipient(recipient_id, token)
            return self.settings_redirect("Test Recipient verified. It can now receive restricted Test emails.", "test-recipients")
        pages = {
            "/": ("Dashboard", self.dashboard), "/campaigns": ("Campaigns", self.campaigns),
            "/campaigns/new": ("Create Campaign", self.campaign_form), "/replies": ("Replies", self.replies_page),
            "/templates": ("Templates", self.templates_page), "/settings": ("Settings", self.settings_page),
            "/human-review": ("Human Review", self.human_review_page),
        }
        if path in pages:
            title, render = pages[path]
            return self.page(title, notice + render())
        if path in {"/leads", "/research"}:
            return self.page("Leads & Research", notice + self.leads_page(query.get("campaign", "")))
        if path == "/analytics":
            return self.page("Analytics", notice + self.analytics_page(query.get("campaign", "")))
        if path == "/api/provider-suggestion":
            return WebResponse(200, json.dumps(self.registry.suggest(query.get("email", "")), ensure_ascii=False), {"Content-Type": "application/json; charset=utf-8"})
        if path.startswith("/campaigns/"):
            bits = path.split("/")
            campaign_id = bits[2]
            if len(bits) > 3 and bits[3] == "preview":
                return self.page("Preview Email", notice + self.campaign_preview(campaign_id))
            return self.page("Campaign", notice + self.campaign_detail(campaign_id))
        return self.error(404, "This page does not exist.")

    def _post(self, path: str, form: dict[str, str], files: dict[str, tuple[str, bytes]]) -> WebResponse:
        if path == "/settings/test-recipients":
            recipient_id = self.engine.add_test_recipient(form.get("display_name", ""), form.get("email_address", ""))
            sender_account_id = form.get("sender_account_id", "").strip()
            if sender_account_id:
                self.engine.request_test_recipient_verification(recipient_id, sender_account_id, self._verification_base_url())
                return self.settings_redirect("Verification email requested. Check the Test Recipient inbox.", "test-recipients")
            return self.settings_redirect("Test Recipient saved. Choose a real Sender Account to send ownership verification.", "test-recipients")
        if path.startswith("/settings/test-recipients/"):
            recipient_id, action = path.split("/")[3:5]
            if action == "send-verification":
                self.engine.request_test_recipient_verification(recipient_id, form.get("sender_account_id", ""), self._verification_base_url())
                return self.settings_redirect("Verification email requested. Check the Test Recipient inbox.", "test-recipients")
            if action == "disable":
                self.engine.update_test_recipient(recipient_id, active=False)
                return self.settings_redirect("Test Recipient disabled.", "test-recipients")
            if action == "delete":
                self.engine.delete_test_recipient(recipient_id)
                return self.settings_redirect("Test Recipient deleted.", "test-recipients")
        if path == "/settings/email-accounts": return self.create_email_account(form)
        if path.startswith("/settings/email-accounts/"):
            account_id, action = path.split("/")[3:5]
            if action == "test":
                result = self.engine.email.test_connection(account_id, form.get("kind", "both"))
                return self.settings_redirect(self.connection_notice(result), "email-accounts")
            if action == "edit":
                self.engine.update_email_account(account_id, name=form.get("name", "").strip() or None)
                return self.settings_redirect("Email account updated", "email-accounts")
            if action == "deactivate":
                self.engine.update_email_account(account_id, active=False)
                return self.settings_redirect("Email account disabled", "email-accounts")
            if action == "delete":
                self.engine.delete_email_account(account_id)
                return self.settings_redirect("Email account deleted", "email-accounts")
        if path == "/settings/websites":
            self.engine.add_website(form.get("name", "") or form.get("website_url_name", ""), form.get("website_url", "") or form.get("default_url", ""))
            return self.settings_redirect("Website saved", "websites")
        if path.startswith("/settings/websites/"):
            website_id, action = path.split("/")[3:5]
            if action == "edit":
                self.engine.update_website(website_id, name=form.get("name", "").strip(), default_url=form.get("website_url", "").strip())
                return self.settings_redirect("Website updated", "websites")
            if action == "activate":
                self.engine.update_website(website_id, active=True)
                return self.settings_redirect("Website activated", "websites")
            if action == "deactivate":
                self.engine.update_website(website_id, active=False)
                return self.settings_redirect("Website deactivated", "websites")
            if action == "delete":
                self.engine.delete_website(website_id)
                return self.settings_redirect("Website deleted", "websites")
        if path == "/settings/ai": return self.save_ai_setting(form)
        if path == "/settings/notifications": return self.create_notification(form)
        if path.startswith("/settings/notifications/") and path.endswith("/deactivate"):
            self.engine.update_notification_channel(path.split("/")[3], active=False)
            return self.settings_redirect("Notification channel deactivated", "notification-channels")
        if path == "/settings/no-go-lists":
            self.engine.add_no_go_list(form.get("name", ""), form.get("scope", "campaign"))
            return self.settings_redirect("No-Go list created", "no-go-lists")
        if path.startswith("/settings/no-go-lists/"):
            list_id, action = path.split("/")[3:5]
            if action == "entries":
                for value in _csv(form.get("values", "")):
                    self.engine.add_no_go_entry(list_id, form.get("entry_type", "EMAIL"), value, form.get("reason", ""))
                return self.settings_redirect("No-Go entries saved", "no-go-lists")
            if action == "deactivate":
                self.engine.update_no_go_list(list_id, active=False)
                return self.settings_redirect("No-Go list deactivated", "no-go-lists")
        if path == "/templates":
            self.engine.add_template(form.get("name", ""), form.get("subject", ""), form.get("body", ""))
            return self.redirect("/templates?notice=Template+saved")
        if path.startswith("/templates/"):
            template_id, action = path.split("/")[2:4]
            template = next((item for item in self.engine.list_templates() if item["id"] == template_id), None)
            if not template: raise KeyError(template_id)
            if action == "duplicate":
                self.engine.add_template("Copy of " + template["name"], template["subject_template"], template["body_template"])
                return self.redirect("/templates?notice=Template+duplicated")
            if action == "deactivate":
                self.engine.deactivate_template(template_id)
                return self.redirect("/templates?notice=Template+deactivated")
        if path == "/leads/research":
            self.engine.edit_research(form["campaign_id"], form["company"], field_name=form["field_name"], value=form.get("value", ""), status=form.get("status", "PROVIDED"), source_url=form.get("source_url", ""), note=form.get("note", ""))
            return self.redirect("/leads?" + urlencode({"campaign": form["campaign_id"], "notice": "Research fact saved"}))
        if path.startswith("/human-review/") and path.endswith("/resolve"):
            _, _, campaign_id, company_id, _ = path.split("/")
            resolution = form.get("resolution", "CLASSIFIED")
            if resolution not in {"CLASSIFIED", "SUPPRESSED"}: raise ValueError("Choose a safe human-review resolution.")
            self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (resolution, utc_now(), campaign_id, company_id))
            self.db.audit("Human Review Resolved", campaign_id, "company", company_id, {"resolution": resolution, "note": form.get("note", "")})
            return self.redirect("/human-review?notice=Human+review+resolved")
        if path == "/campaigns/inline-email": return self.inline_email_account(form)
        if path == "/campaigns/inline-template": return self.inline_template(form)
        if path == "/campaigns/inline-website": return self.inline_website(form)
        if path == "/campaigns/inline-notification": return self.inline_notification(form)
        if path == "/campaigns/inline-no-go-list": return self.inline_no_go_list(form)
        if path == "/campaigns": return self.create_campaign(form, files)
        if path.startswith("/campaigns/"):
            bits = path.split("/"); campaign_id = bits[2]; action = bits[3] if len(bits) > 3 else ""
            if action == "import": return self.import_research(campaign_id, form, files)
            if action == "generate":
                self.engine.generate(campaign_id); return self.redirect(f"/campaigns/{campaign_id}?notice=Drafts+generated")
            if action == "send-test": return self.send_test(campaign_id, form)
            if action == "check-test-replies":
                result = self.engine.monitor_inbox(campaign_id)
                return self.redirect(f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Checked matching Test replies only: {result['matched']} matched."}))
            if action == "reply-fixture": return self.process_reply_fixture(campaign_id, form)
        return self.error(404, "This action does not exist.")

    # --- layout ---
    def page(self, title: str, body: str) -> WebResponse:
        nav = [("/", "Dashboard"), ("/campaigns", "Campaigns"), ("/leads", "Leads / Research"), ("/replies", "Replies"), ("/analytics", "Analytics"), ("/templates", "Templates"), ("/settings", "Settings"), ("/human-review", "Human Review")]
        links = "".join(f'<a href="{path}">{label}</a>' for path, label in nav)
        return WebResponse(200, f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{_e(title)} · Outreach Agent</title><style>
:root{{--ink:#1d2939;--muted:#667085;--line:#e4e7ec;--brand:#175cd3}}*{{box-sizing:border-box}}body{{font:15px/1.45 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:var(--ink);margin:0;background:#f8fafc}}header{{background:#fff;border-bottom:1px solid var(--line);padding:14px 28px;position:sticky;top:0}}header strong{{font-size:18px}}nav{{display:flex;gap:14px;flex-wrap:wrap;margin-top:10px}}nav a{{color:#344054;text-decoration:none;font-size:14px}}main{{max-width:1180px;margin:22px auto;padding:0 22px}}h1{{font-size:28px;margin:0 0 8px}}h2{{font-size:19px;margin:22px 0 10px}}.safety{{background:#fff4ed;color:#9c2a00;border:1px solid #ffdcc5;border-radius:8px;padding:10px 12px;font-weight:600;margin:14px 0}}.card{{background:#fff;border:1px solid var(--line);border-radius:12px;padding:18px;margin:14px 0}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}}.metric{{background:#fff;border:1px solid var(--line);padding:15px;border-radius:10px}}.metric b{{font-size:27px;display:block}}label{{display:block;font-weight:600;margin-top:10px}}input,select,textarea{{width:100%;padding:9px;border:1px solid #d0d5dd;border-radius:7px;margin-top:5px;font:inherit}}textarea{{min-height:78px}}button,.button{{display:inline-block;background:var(--brand);border:0;color:#fff;padding:9px 13px;border-radius:7px;margin:10px 6px 0 0;text-decoration:none;font:inherit;cursor:pointer}}button.secondary,.secondary{{background:#fff;color:var(--ink);border:1px solid #d0d5dd}}table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--line)}}th,td{{padding:9px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}}th{{font-size:12px;text-transform:uppercase;color:var(--muted)}}.muted{{color:var(--muted)}}.notice{{background:#ecfdf3;color:#05603a;padding:10px;border-radius:8px;margin:12px 0}}.danger{{background:#fff1f3;color:#b42318;padding:10px;border-radius:8px}}.danger-button{{background:#b42318}}code{{background:#f2f4f7;padding:2px 5px;border-radius:4px}}.split{{display:grid;grid-template-columns:1fr 1fr;gap:18px}}form.inline{{display:inline}}@media(max-width:700px){{.split{{grid-template-columns:1fr}}main{{padding:0 12px}}}}
</style></head><body><header><strong>Outreach Agent</strong><div class="muted">Local workspace · no API required</div><nav>{links}</nav></header><main><h1>{_e(title)}</h1><div class="safety">TEST-ONLY MODE — Customer/lead production sending and automatic real follow-up remain blocked.</div>{body}</main></body></html>''')

    def error(self, status: int, message: str) -> WebResponse:
        response = self.page("Request blocked" if status < 500 else "Request failed", f'<div class="danger">{_e(message)}</div><a class="button secondary" href="/">Back to Dashboard</a>')
        response.status = status
        return response

    @staticmethod
    def redirect(location: str) -> WebResponse: return WebResponse(303, "", {"Location": location})

    def settings_redirect(self, notice: str, section: str) -> WebResponse:
        """Keep Settings actions within their originating resource section."""
        return self.redirect("/settings?" + urlencode({"notice": notice}) + f"#{section}")
    @staticmethod
    def json_response(payload: dict[str, Any], status: int = 200) -> WebResponse:
        return WebResponse(status, json.dumps(payload, ensure_ascii=False), {"Content-Type": "application/json; charset=utf-8"})
    @staticmethod
    def notice(query: dict[str, str]) -> str: return f'<div class="notice">{_e(query["notice"])}</div>' if query.get("notice") else ""

    # --- pages ---
    def dashboard(self) -> str:
        count = lambda sql: self.db.fetchone(sql)["n"]
        campaign_count = count("SELECT COUNT(*) n FROM campaigns")
        metrics = [("Campaigns", campaign_count), ("Leads", count("SELECT COUNT(*) n FROM campaign_contacts")), ("Human Replies", count("SELECT COUNT(*) n FROM message_types WHERE effective_reply=1")), ("Interested Leads", count("SELECT COUNT(*) n FROM reply_classifications WHERE intent='INTERESTED'")), ("Website Clicks", count("SELECT COUNT(*) n FROM tracking_clicks")), ("Suppressed Contacts", count("SELECT COUNT(*) n FROM suppression_list WHERE active=1")), ("Human Reviews", count("SELECT COUNT(*) n FROM campaign_contacts WHERE current_state='HUMAN_REVIEW'"))]
        if campaign_count == 0:
            return '<div class="card"><h2>Welcome to Outreach Agent</h2><p>Create your first outreach campaign.</p><p class="muted">You can connect email accounts, add websites, and create other resources during Campaign setup. Settings is only for managing those resources later.</p><p><a class="button" href="/campaigns/new">+ Create Your First Campaign</a></p></div>'
        cards = "".join(f'<div class="metric"><span class="muted">{label}</span><b>{value}</b></div>' for label, value in metrics)
        activity = self.db.fetchall("SELECT event_type,details_json,created_at FROM audit_logs ORDER BY id DESC LIMIT 8")
        rows = "".join(f'<tr><td>{_e(row["created_at"])}</td><td>{_e(row["event_type"])}</td><td class="muted">{_e(row["details_json"])}</td></tr>' for row in activity) or '<tr><td colspan="3" class="muted">No activity yet. Create a Campaign to begin; you can add a Fake / Demo sender and Website &amp; Tracking inside the wizard.</td></tr>'
        return f'<div class="grid">{cards}</div><p><a class="button" href="/campaigns/new">Create Campaign</a><a class="button secondary" href="/settings">Manage Resources</a></p><div class="card"><h2>Recent Activity</h2><table><tr><th>Time</th><th>Activity</th><th>Details</th></tr>{rows}</table></div>'

    def campaigns(self) -> str:
        rows = self.db.fetchall("SELECT id,name,status,created_at FROM campaigns ORDER BY created_at DESC")
        table = "".join(f'<tr><td><a href="/campaigns/{_e(row["id"])}">{_e(row["name"])}</a></td><td>{_e(row["status"])}</td><td>{_e(row["created_at"])}</td></tr>' for row in rows) or '<tr><td colspan="3" class="muted">No campaigns yet.</td></tr>'
        return f'<a class="button" href="/campaigns/new">Create Campaign</a><div class="card"><table><tr><th>Campaign</th><th>Status</th><th>Created</th></tr>{table}</table></div>'

    def campaign_form(self) -> str:
        """Render a first-run-safe, five-step Campaign Wizard.

        Every reusable resource can be made in-place. Settings remains a resource
        library for later administration, never a prerequisite for creating the
        first Campaign.
        """
        accounts = [a for a in self.engine.list_email_accounts() if a["active"]]
        verified_test_recipients = self.engine.list_test_recipients()
        templates = [t for t in self.engine.list_templates() if t["active"]]
        websites = [w for w in self.engine.list_websites() if w["active"]]
        channels = [c for c in self.engine.list_notification_channels() if c["active"]]
        no_go_lists = [item for item in self.engine.list_no_go_lists() if item["active"]]
        no_ai = self.engine.app_setting("ai_provider_mode", "none") != "openai"
        unavailable = " disabled" if no_ai else ""
        account_options = "".join(_option(a["id"], f'{a["name"]} — {a["email_address"]}') for a in accounts)
        test_recipient_options = '<option value="">Choose a verified Test Recipient</option>' + "".join(_option(item["id"], f'{item["display_name"]} — {item["email_address"]}') for item in verified_test_recipients if item["active"] and item["verification_status"] == "VERIFIED")
        template_options = '<option value="">Manual draft (no template)</option>' + "".join(_option(f'{t["id"]}:{t["version"]}', f'{t["name"]} (v{t["version"]})') for t in templates)
        website_options = '<option value="">No Website selected yet</option>' + "".join(_option(w["id"], w["name"]) for w in websites)
        channel_options = '<option value="">Skip test notifications</option>' + "".join(_option(c["id"], c["name"]) for c in channels)
        no_go_options = '<option value="">Skip optional No-Go List</option>' + "".join(_option(item["id"], item["name"]) for item in no_go_lists)
        email_connector = self.email_connector_fields("inline_email", include_names=False)
        safe_demo = '<div class="notice"><b>Safe Demo Mode</b><br>You can complete your first Campaign with Demo Email and manual or imported research. No AI account is required.</div>' if no_ai else ''
        country_options = '<option value="">Search or select a country</option>' + "".join(_option(code, item["name"]) for code, item in sorted(COUNTRY_REGISTRY.items(), key=lambda pair: pair[1]["name"]))
        target_step = f'<section class="wizard-step" data-wizard-step="1"><div class="card"><h2>1. Target Customer</h2><p class="muted">Answer four simple questions: where to look, who to find, what good-fit customers look like, and what to include or exclude.</p><label>Campaign Name<input name="name" required placeholder="e.g. California Golf Courses"></label><div class="target-section"><h3>Where</h3><label>Country<input id="country_search" class="country-search" type="search" placeholder="Search countries"><select id="country_code" name="country_code" required>{country_options}</select><input id="country_name" type="hidden" name="country"></label><label>Coverage<span class="muted">Choose the geographic coverage for this Campaign.</span></label><label><input type="radio" name="geography_scope" value="entire_country"> Entire Country</label><label><input type="radio" name="geography_scope" value="selected_regions" checked> Select Areas</label><div id="locations_group"><label id="location_search_label">Search Provinces / States / Regions<input id="location_search" type="search" placeholder="Search a location" autocomplete="off" aria-label="Search location"><span id="location_hint" class="muted">Choose a verified location. Results always show location type and hierarchy.</span></label><div id="location_results" class="location-results" role="listbox" aria-label="Location results"></div><button id="custom_area_toggle" class="secondary" type="button">+ Add Custom Area</button><div id="custom_area_group" hidden><label>Custom Area<input id="custom_area_input" type="text" placeholder="e.g. Bay Area"></label><label class="muted"><input id="custom_area_confirm" type="checkbox"> I understand this is an unverified Custom Area, not an administrative region.</label><button id="custom_area_add" class="secondary" type="button">Add Custom Area</button><p id="custom_area_error" class="muted"></p></div><p><b>Selected research areas</b></p><div id="selected_locations" class="selected-locations" aria-live="polite"></div><input id="geography_entities_json" type="hidden" name="geography_entities_json"><input id="regions_json" type="hidden" name="regions_json"><input id="cities_json" type="hidden" name="cities_json"><p id="coverage_summary" class="muted">Entire Country means all areas in the selected country.</p></div></div><div class="target-section"><h3>Who</h3><label>Customer Type<input name="customer_type" required placeholder="Golf Course"></label><p class="muted">Examples: Golf Course · Sports Stadium · Hotel · Distributor</p><label>Ideal Customer Profile<textarea name="icp_description" placeholder="Describe the type of customer you want to find.&#10;&#10;Commercial full-size golf courses with official websites. Prioritize private clubs and golf resorts."></textarea></label></div><div class="target-section"><h3>Filters &amp; Notes</h3><label>Include Criteria<div id="include_tags" class="tag-editor"><input id="include_input" type="text" placeholder="Add a criterion and press Enter" aria-label="Add include criterion"></div><input id="include_conditions_json" type="hidden" name="include_conditions_json"><button id="include_add" class="secondary" type="button">+ Add</button></label><label>Exclude Criteria<div id="exclude_tags" class="tag-editor"><input id="exclude_input" type="text" placeholder="Add a criterion and press Enter" aria-label="Add exclude criterion"></div><input id="exclude_conditions_json" type="hidden" name="exclude_conditions_json"><button id="exclude_add" class="secondary" type="button">+ Add</button></label><label>Additional Notes<textarea name="additional_target_notes" placeholder="Add any extra instructions that do not fit the fields above."></textarea></label></div></div></section>'
        geography_script = _geography_selector_script(client_selector_data())

        return f"""<style>
.location-results{{display:grid;gap:6px;margin:6px 0}}.location-result{{text-align:left;background:#fff;border:1px solid var(--line);padding:8px 10px}}.location-result span{{display:block;color:var(--muted);font-size:12px;margin-top:2px}}.selected-locations{{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}}.location-chip{{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:999px;padding:4px 8px;background:#f7f9fc;font-size:12px}}.location-chip.unverified{{border-color:#c77d00;background:#fff8e6}}.location-chip button{{padding:0 4px;background:transparent;color:var(--ink)}}.wizard-progress{{display:flex;gap:8px;list-style:none;padding:0;margin:12px 0 20px;flex-wrap:wrap}}.wizard-progress li{{border:1px solid var(--line);border-radius:999px;padding:6px 10px;color:var(--muted);font-size:13px}}.wizard-progress li.active{{background:#eaf2ff;border-color:var(--brand);color:var(--brand);font-weight:700}}.wizard-step[hidden]{{display:none}}.wizard-actions{{display:flex;justify-content:space-between;gap:10px;margin-top:18px}}.inline-resource{{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}}.inline-resource summary{{cursor:pointer;font-weight:700;color:var(--brand)}}.target-section{{margin:14px 0;padding:16px;border:1px solid var(--line);border-radius:10px;background:#fff}}.target-section h3{{margin:0 0 6px;font-size:16px}}.tag-editor{{display:flex;flex-wrap:wrap;gap:6px;align-items:center;border:1px solid #d0d5dd;border-radius:7px;padding:7px;margin-top:5px;background:#fff}}.tag-editor input{{border:0;outline:0;flex:1;min-width:155px;padding:3px;margin:0}}.tag{{display:inline-flex;align-items:center;gap:5px;background:#eaf2ff;color:#1849a9;border-radius:999px;padding:4px 8px;font-size:13px}}.tag button{{background:transparent;color:#1849a9;border:0;padding:0;margin:0;font-size:16px;line-height:1}}.tag-choices{{display:flex;gap:6px;flex-wrap:wrap;margin-top:7px}}.tag-choice{{background:#fff;color:var(--brand);border:1px solid #b2ccff;margin:0;padding:5px 8px;font-size:13px}}.country-search{{margin-bottom:6px}}
</style>
<p class="muted">Create a Campaign from start to finish here. You can connect email, add a website, create a template, create a test channel, and add a No-Go List without leaving this Wizard.</p>{safe_demo}
<form id="campaign_wizard" method="post" action="/campaigns" enctype="multipart/form-data" novalidate>
<ol class="wizard-progress" aria-label="Campaign setup progress"><li data-wizard-indicator="1" class="active">1 Target</li><li data-wizard-indicator="2">2 Research</li><li data-wizard-indicator="3">3 Outreach</li><li data-wizard-indicator="4">4 Execution</li><li data-wizard-indicator="5">5 Review</li></ol>
{target_step}
<section class="wizard-step" data-wizard-step="2" hidden><div class="card"><h2>2. Research</h2><p class="muted">Customer Official Websites belong to leads and are discovered or imported with research—not entered as a Campaign resource.</p><label>Research Mode<select name="research_mode"><option value="upload_existing_research">Upload Existing Research</option><option value="manual_add">Manual Add</option><option value="ai_discovery_ai_research"{unavailable}>AI Discovery + Research</option><option value="upload_and_ai_enrich"{unavailable}>Upload + AI Enrich</option></select></label>{'<p class="muted">AI Discovery + Research is unavailable until an AI Provider is connected. Continue with upload or manual research.</p>' if no_ai else ''}<label>CSV or XLSX Upload<input type="file" name="research_file" accept=".csv,.xlsx"></label><label>Or Paste CSV Data<textarea name="research_csv" placeholder="Company,Official Website,Contact,Email"></textarea></label><label>Requested Research Fields<input name="research_fields" value="Company Name, Official Website, Contact, Email"></label><label>Custom Fields<input name="custom_research_fields"></label><label>Research Notes<textarea name="research_notes"></textarea></label></div></section>
<section class="wizard-step" data-wizard-step="3" hidden><div class="card"><h2>3. Outreach</h2><label>Draft Method<select name="email_mode"><option value="USER_TEMPLATE">User Template</option><option value="MANUAL_DRAFT">Manual Draft</option><option value="ai_generate"{unavailable}>AI Generate</option><option value="ai_generate_and_edit"{unavailable}>AI Generate + Edit</option></select></label><label>Template<select id="template_choice" name="template_choice">{template_options}</select></label><details class="inline-resource"><summary>+ Create Template</summary><label>Template Name<input id="inline_template_name" placeholder="Intro email"></label><label>Subject<input id="inline_template_subject" placeholder="Hello {{{{company_name}}}}"></label><label>Body<textarea id="inline_template_body" placeholder="Hi {{{{first_name}}}},&#10;&#10;{{{{value_proposition}}}}"></textarea></label><p class="muted">Variables: <code>{{{{first_name}}}}</code>, <code>{{{{company_name}}}}</code>, <code>{{{{country}}}}</code>, <code>{{{{tracked_website_url}}}}</code>.</p><button type="button" onclick="addCampaignResource('template')">Save &amp; Use Template</button><span id="inline_template_status" class="muted"></span></details><label>Recipient Role<input name="target_recipient_role"></label><label>Product / Service<input name="product_or_service"></label><label>Value Proposition<textarea name="value_proposition"></textarea></label><label>CTA<input name="cta" value="Would you be open to a short conversation?"></label></div></section>
<section class="wizard-step" data-wizard-step="4" hidden><div class="card"><h2>4. Execution</h2><label>Sender Account<select id="sender_account_id" name="sender_account_id"><option value="">No sender connected yet</option>{account_options}</select></label><p class="muted">Connect your own Sender Email Account. Production customer sending remains locked.</p><details class="inline-resource"><summary>+ Connect Email</summary>{email_connector}<button type="button" id="inline_email_save_button" onclick="addCampaignResource('email')">Save Email Account</button><span id="inline_email_status" class="muted"></span></details>{self.email_connector_script("inline_email", save_button_id="inline_email_save_button")}<h3>Test Recipient</h3><label>Verified Test Recipient<select id="test_recipient_id" name="test_recipient_id">{test_recipient_options}</select></label><p class="muted">Test emails will only be sent to verified test recipients. Real leads will NOT receive this email. <a href="/settings#test-recipients">Add or verify a Test Recipient in Settings</a>.</p><div id="demo_test_email_group" hidden><label>Developer / Demo-only recipient<input name="test_email" type="email" placeholder="you@example.test"></label><p class="muted">Demo Mode never connects to the internet and only accepts .test addresses.</p></div><h3>Website &amp; Tracking</h3><label>Your Website<select id="destination_website_id" name="destination_website_id">{website_options}</select></label><p class="muted">Recipients will ultimately visit this website after clicking the tracked link in your outreach email. This is your website—not a customer’s Official Website.</p><p><b>Tracking Links</b><br><span class="muted">Automatic ✓ Each recipient will receive a unique tracked link. Click activity will be recorded automatically.</span></p><details class="inline-resource"><summary>+ Add Website</summary><label>Website Name<input id="inline_website_name" placeholder="Main Company Website"></label><label>Website URL<input id="inline_website_url" type="url" placeholder="https://example.com"></label><button type="button" onclick="addCampaignResource('website')">Save &amp; Use</button><span id="inline_website_status" class="muted"></span></details><label>Test Notification<select id="test_notification_channel_id" name="test_notification_channel_id">{channel_options}</select></label><details class="inline-resource"><summary>+ Add Test Channel</summary><label>Channel Name<input id="inline_notification_name" placeholder="My Demo Test Channel"></label><p class="muted">Creates a Fake / Demo test channel only. No customer notification is sent.</p><button type="button" onclick="addCampaignResource('notification')">Save &amp; Use Test Channel</button><span id="inline_notification_status" class="muted"></span></details><label>No-Go List<select id="no_go_list_id" name="no_go_list_id">{no_go_options}</select></label><details class="inline-resource"><summary>+ Create No-Go List</summary><label>List Name<input id="inline_no_go_name" placeholder="Campaign exclusions"></label><label>Scope<select id="inline_no_go_scope"><option value="campaign">This Campaign</option><option value="global">Global</option></select></label><button type="button" onclick="addCampaignResource('no-go')">Save &amp; Use No-Go List</button><span id="inline_no_go_status" class="muted"></span></details><input type="hidden" name="tracking_enabled" value="true"><div class="split"><p><b>Follow-up Rules</b><br><span class="muted">Disabled. Automatic real follow-up remains blocked.</span></p><p><b>Sending Limits</b><br><span class="muted">Test-only safeguards remain active. Customer sending is blocked.</span></p></div></div></section>
<section class="wizard-step" data-wizard-step="5" hidden><div class="card"><h2>5. Review</h2><p>Review your Campaign before creating it. Resources created here are saved and selected automatically; they will also be available later in Settings.</p><dl id="wizard_review" class="muted"></dl><p><b>TEST-ONLY MODE:</b> Creating a Campaign does not send email. Customer/lead production sending and automatic follow-up remain hard blocked.</p></div></section>
<div class="wizard-actions"><span><a class="button secondary" href="/campaigns">Cancel</a><button type="button" class="secondary" id="wizard_back" hidden>Back</button></span><span><button type="button" id="wizard_continue">Continue → Research</button><button type="submit" id="wizard_submit" hidden>Create Campaign</button></span></div>
</form>
<script>
(() => {{
  const form = document.getElementById('campaign_wizard'); if (!form) return;
  let current = 1; const sections = [...form.querySelectorAll('[data-wizard-step]')];
  const back = document.getElementById('wizard_back'), next = document.getElementById('wizard_continue'), submit = document.getElementById('wizard_submit');
  const renderReview = () => {{ const value = name => form.elements[name]?.value || 'Not set'; document.getElementById('wizard_review').innerHTML = `<dt><b>Campaign</b></dt><dd>${{value('name')}}</dd><dt><b>Target</b></dt><dd>${{value('customer_type')}} · ${{value('country')}}</dd><dt><b>Research</b></dt><dd>${{form.elements.research_mode?.selectedOptions[0]?.textContent || 'Not set'}}</dd><dt><b>Sender</b></dt><dd>${{form.elements.sender_account_id?.selectedOptions[0]?.textContent || 'None yet'}}</dd><dt><b>Website</b></dt><dd>${{form.elements.destination_website_id?.selectedOptions[0]?.textContent || 'None yet'}}</dd>`; }};
  const show = step => {{ current = step; sections.forEach(section => section.hidden = Number(section.dataset.wizardStep) !== step); form.querySelectorAll('[data-wizard-indicator]').forEach(item => item.classList.toggle('active', Number(item.dataset.wizardIndicator) === step)); back.hidden = step === 1; next.hidden = step === 5; submit.hidden = step !== 5; if (step === 5) renderReview(); next.textContent = step === 1 ? 'Continue → Research' : 'Continue'; window.scrollTo(0, 0); }};
  next.addEventListener('click', () => {{ const section = form.querySelector(`[data-wizard-step="${{current}}"]`); const required = [...section.querySelectorAll('[required]')]; if (required.some(input => !input.reportValidity())) return; show(Math.min(5, current + 1)); }});
  back.addEventListener('click', () => show(Math.max(1, current - 1))); show(1);
}})();
async function addCampaignResource(kind) {{
  const definitions = {{
    email: {{url:'/campaigns/inline-email', select:'sender_account_id', status:'inline_email_status', fields:{{name:'inline_email_name', email_address:'inline_email_email_address', provider:'inline_email_provider', auth_mode:'inline_email_auth_mode', mail_password:'inline_email_mail_password', smtp_username:'inline_email_smtp_username', smtp_host:'inline_email_smtp_host', smtp_port:'inline_email_smtp_port', smtp_security:'inline_email_smtp_security', imap_username:'inline_email_imap_username', imap_host:'inline_email_imap_host', imap_port:'inline_email_imap_port', imap_security:'inline_email_imap_security', imap_folder:'inline_email_imap_folder'}}}},
    website: {{url:'/campaigns/inline-website', select:'destination_website_id', status:'inline_website_status', fields:{{name:'inline_website_name', website_url:'inline_website_url'}}}},
    template: {{url:'/campaigns/inline-template', select:'template_choice', status:'inline_template_status', fields:{{name:'inline_template_name', subject:'inline_template_subject', body:'inline_template_body'}}}},
    notification: {{url:'/campaigns/inline-notification', select:'test_notification_channel_id', status:'inline_notification_status', fields:{{name:'inline_notification_name'}}}},
    'no-go': {{url:'/campaigns/inline-no-go-list', select:'no_go_list_id', status:'inline_no_go_status', fields:{{name:'inline_no_go_name', scope:'inline_no_go_scope'}}}}
  }};
  const item = definitions[kind], status = document.getElementById(item.status), data = new URLSearchParams();
  for (const [name, id] of Object.entries(item.fields)) data.set(name, document.getElementById(id).value);
  status.textContent = 'Saving…';
  try {{ const response = await fetch(item.url, {{method:'POST', headers:{{'Content-Type':'application/x-www-form-urlencoded'}}, body:data}}); const result = await response.json(); if (!response.ok) throw new Error(result.error || 'Could not save this resource.'); const select = document.getElementById(item.select); select.add(new Option(result.label, result.id, true, true)); select.value = result.id; select.dispatchEvent(new Event('change')); status.textContent = '✓ Saved and selected.'; }} catch (error) {{ status.textContent = error.message || 'Could not save this resource.'; }}
}}
(() => {{
  const sender = document.getElementById('sender_account_id');
  const demo = document.getElementById('demo_test_email_group');
  const recipient = document.getElementById('test_recipient_id');
  if (!sender || !demo || !recipient) return;
  const providers = {json.dumps({a["id"]: a["provider"] for a in accounts})};
  const refreshTestMode = () => {{
    const isDemo = providers[sender.value] === 'fake';
    demo.hidden = !isDemo;
    recipient.required = Boolean(sender.value) && !isDemo;
  }};
  sender.addEventListener('change', refreshTestMode); refreshTestMode();
}})();
</script>{geography_script}"""


    def campaign_detail(self, campaign_id: str) -> str:
        campaign = self.engine.campaign(campaign_id); config = campaign["config"]; drafts = self.engine.preview(campaign_id)
        lead_count = self.db.fetchone("SELECT COUNT(*) n FROM campaign_contacts WHERE campaign_id=?", (campaign_id,))["n"]
        recipient = self._campaign_test_recipient(config); mode = self._campaign_email_mode(config)
        actions = ""
        if campaign["status"] in {CampaignState.RESEARCHED, CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND}:
            actions += f'<form method="post" action="/campaigns/{_e(campaign_id)}/generate"><button>Generate Drafts</button></form>'
        if drafts: actions += f'<a class="button secondary" href="/campaigns/{_e(campaign_id)}/preview">Preview Email ({len(drafts)})</a>'
        if mode == "TEST" and config.get("sender_account_id"):
            actions += f'<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/check-test-replies"><button class="secondary">Check matching Test Replies</button></form>'
        config_obj = CampaignConfig.from_dict(config); website = self.engine.destination_website(config_obj)
        base_url = self.engine.resolve_destination_url(config_obj, config.get("country", ""))
        website_label = f'{website["name"]} — {base_url}' if website and base_url else (base_url or "Not set — research can continue")
        locations = config.get("selected_locations") or []; paths = hierarchy_paths(locations) if locations else []
        geography_label = " | ".join(" → ".join(part for part in path) for path in paths) if paths else ("Entire Country" if config.get("geography_scope") == "entire_country" else ", ".join(config.get("admin_level_1") or []) or "No area selected")
        setup = [("Target", config.get("customer_type")), ("Country", config.get("country")), ("Research Area", geography_label), ("Coverage", "Entire Country" if config.get("geography_scope") == "entire_country" else "Specific Locations Only"), ("Research mode", config.get("research_mode")), ("Email mode", mode + " MODE"), ("Test Recipient", recipient), ("Website", website_label), ("Tracking", "Automatic" if config.get("tracking_enabled") else "Disabled")]
        setup_rows = "".join(f'<tr><th>{_e(key)}</th><td>{_e(value)}</td></tr>' for key, value in setup)
        return f'''<div class="card"><h2>{_e(campaign["name"])}</h2><p><b>Status:</b> {_e(campaign["status"])} · <b>{_e(mode)} MODE</b> · <b>Test recipient:</b> {_e(recipient)}</p><p class="muted">No production send action exists in this app.</p></div><div class="split"><div class="card"><h2>Research &amp; Leads</h2><p>{lead_count} lead records</p><form method="post" action="/campaigns/{_e(campaign_id)}/import" enctype="multipart/form-data"><label>Upload CSV or XLSX<input name="research_file" type="file" accept=".csv,.xlsx" required></label><button class="secondary">Import Research</button></form><a class="button secondary" href="/leads?campaign={_e(campaign_id)}">View Leads &amp; Research</a></div><div class="card"><h2>Drafts &amp; Test</h2>{actions or '<p class="muted">Import Research first. No production send action is available.</p>'}</div></div><div class="card"><h2>Campaign Setup</h2><table>{setup_rows}</table></div>'''

    def campaign_preview(self, campaign_id: str) -> str:
        campaign = self.engine.campaign(campaign_id); config = campaign["config"]; config_obj = CampaignConfig.from_dict(config)
        drafts = self.engine.preview(campaign_id); mode = self._campaign_email_mode(config); recipient = self._campaign_test_recipient(config)
        cards: list[str] = []; website_required = False
        for draft in drafts:
            lead = self.db.fetchone("SELECT company_name,website,country FROM companies WHERE id=?", (draft["company_id"],))
            link = self.db.fetchone("SELECT destination_url FROM tracking_links WHERE tracking_url=?", (draft.get("tracking_url"),)) if draft.get("tracking_url") else None
            destination = link["destination_url"] if link else self.engine.resolve_destination_url(config_obj, lead["country"] if lead else config.get("country", ""))
            missing = _json(draft.get("missing_variables_json"), []); required = any(name in {"tracking_url", "tracked_website_url", "destination_website_url"} for name in missing)
            website_required = website_required or required
            website_notice = '<div class="danger"><b>WEBSITE_REQUIRED</b> — Add Your Website before Test Send because this draft requires a tracked link.</div>' if required else ''
            company = lead["company_name"] if lead else "Unknown company"
            card = f'''<div class="card"><p><b>{_e(mode)} MODE</b></p><p><b>Personalization based on:</b> {_e(company)}</p><p><b>Actual recipient:</b> {_e(recipient)}</p><p class="muted">Real lead will NOT receive this email.</p><p><b>Customer Official Website (research):</b> {_e(lead["website"] if lead else "Unknown from Research")}</p><p><b>Your Website (destination):</b> {_e(destination or "Not configured")}</p><p><b>Tracking:</b> Automatic · <span class="muted">the unique contact link is generated separately and is not exposed in this review.</span></p>{website_notice}<p><b>Subject:</b> {_e("[TEST] " + draft["subject"] if not draft["subject"].startswith("[TEST]") else draft["subject"])}</p><pre>{_e(draft["body"])}</pre>'''
            ready = not required and campaign["status"] == CampaignState.TEST_READY and draft["status"] == "draft" and bool(recipient)
            if ready:
                card += f'''<form method="post" action="/campaigns/{_e(campaign_id)}/send-test"><input type="hidden" name="draft_id" value="{_e(draft["id"])}"><label>Type SEND TEST to confirm<input name="confirmation" required></label><button>Send this Test Email only</button></form>'''
            card += '</div>'; cards.append(card)
        unavailable = '<div class="card muted">Test Send is unavailable until a sender, a verified Test Recipient (or .test Demo recipient), and complete drafts are configured.</div>' if drafts and not any('Send this Test Email only' in card for card in cards) else ''
        return f'<a class="button secondary" href="/campaigns/{_e(campaign_id)}">Back to Campaign</a>{"".join(cards) or "<div class=\"card muted\">No drafts yet.</div>"}{unavailable}'

    def leads_page(self, campaign_id: str) -> str:
        where, params = ("WHERE cc.campaign_id=?", (campaign_id,)) if campaign_id else ("", ())
        rows = self.db.fetchall(f"SELECT cc.campaign_id,c.id company_id,c.company_name,c.country,c.admin_level_1,c.admin_level_2,c.city,c.website,c.geography_status,c.geography_validation_reason,cc.qualification_status,cc.current_state,ct.name contact_name,ct.business_email FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id LEFT JOIN contacts ct ON ct.id=cc.contact_id {where} ORDER BY c.company_name", params)
        table = "".join(f'<tr><td>{_e(row["company_name"])}</td><td>{_e(row["country"])} / {_e(row["admin_level_1"])} / {_e(row["admin_level_2"])} / {_e(row["city"])}</td><td>{_e(row["geography_status"])}<br><span class="muted">{_e(row["geography_validation_reason"])}</span></td><td>{_e(row["website"])}</td><td>{_e(row["qualification_status"])}</td><td>{_e(row["contact_name"])}<br><span class="muted">{_e(row["business_email"])}</span></td><td>{_e(row["current_state"])}</td></tr>' for row in rows) or '<tr><td colspan="7" class="muted">No imported leads yet.</td></tr>'
        editor = ""
        if campaign_id and rows:
            options = "".join(_option(row["company_name"], row["company_name"]) for row in rows)
            editor = f'<div class="card"><h2>Manual Research Correction</h2><form method="post" action="/leads/research"><input type="hidden" name="campaign_id" value="{_e(campaign_id)}"><label>Company<select name="company">{options}</select></label><label>Field<input name="field_name" required></label><label>Value<textarea name="value"></textarea></label><label>Evidence URL<input name="source_url" type="url"></label><label>Status<select name="status"><option>PROVIDED</option><option>VERIFIED_PUBLIC</option><option>SUPPORTED</option><option>INFERRED</option><option>UNKNOWN</option></select></label><label>Note<input name="note"></label><button>Save Research Fact</button></form></div>'
        return f'<div class="card"><p class="muted">Facts remain labelled as provided, verified, supported, inferred, or unknown. Inferred facts are never displayed as verified.</p><table><tr><th>Company</th><th>Location</th><th>Geography Boundary</th><th>Official Website</th><th>Qualification</th><th>Contact</th><th>Research status</th></tr>{table}</table></div>{editor}'

    def replies_page(self) -> str:
        rows = self.db.fetchall("SELECT im.received_at,im.sender_email,im.subject,im.body,rc.intent FROM inbound_messages im LEFT JOIN reply_classifications rc ON rc.inbound_message_id=im.id ORDER BY im.received_at DESC")
        table = "".join(f'<tr><td>{_e(row["received_at"])}</td><td>{_e(row["sender_email"])}</td><td>{_e(row["subject"])}</td><td>{_e(row["intent"] or "System / pending")}</td><td>{_e(row["body"])}</td></tr>' for row in rows) or '<tr><td colspan="5" class="muted">No test replies yet.</td></tr>'
        return f'<div class="card"><p>Only matching test-message replies are eligible for real mailbox monitoring. Auto replies are audited but not promoted as prospects.</p><table><tr><th>Time</th><th>From</th><th>Subject</th><th>Outcome</th><th>Reply</th></tr>{table}</table></div>'

    def analytics_page(self, campaign_id: str) -> str:
        campaigns = self.db.fetchall("SELECT id,name FROM campaigns ORDER BY created_at DESC")
        if not campaign_id and campaigns: campaign_id = campaigns[0]["id"]
        selector = '<form method="get"><label>Campaign<select name="campaign">' + "".join(_option(row["id"], row["name"], campaign_id) for row in campaigns) + '</select></label><button class="secondary">View Analytics</button></form>'
        if not campaign_id: return selector + '<div class="card muted">Create a Campaign to view test-only analytics.</div>'
        data = self.engine.analytics(campaign_id)
        metrics = [("Production Clicks", data["production_clicks"]), ("Unique Clickers", data["production_unique_clickers"]), ("Test Clicks", data["test_clicks"]), ("Test Unique Clickers", data["test_unique_clickers"]), ("Sent tests", data["sent_tests"]), ("Human replies", data["human_replies"]), ("Interested", data["interested_replies"]), ("Do Not Contact", data["do_not_contact"]), ("Redirected", data["redirected_contacts"]), ("Human review", data["human_review"])]
        rows = "".join(f'<tr><td>{_e(row.get("test_or_production"))}</td><td>{_e(row.get("country"))}</td><td>{_e(row.get("admin_level_1"))}</td><td>{_e(row.get("admin_level_2"))}</td><td>{_e(row.get("city"))}</td><td>{_e(row.get("customer_type"))}</td><td>{_e(row.get("company_name"))}</td><td>{_e(row.get("template_id"))} v{_e(row.get("template_version"))}</td><td>{_e(row.get("sender_account_id"))}</td><td>{_e(row.get("total_clicks"))}</td><td>{_e(row.get("first_clicked_at") or "—")}</td><td>{_e(row.get("last_clicked_at") or "—")}</td></tr>' for row in data["breakdown"]) or '<tr><td colspan="12" class="muted">No tracking activity yet.</td></tr>'
        return selector + '<div class="grid">' + "".join(f'<div class="metric"><span class="muted">{label}</span><b>{value}</b></div>' for label, value in metrics) + f'<div class="card"><p><b>Production metrics exclude test clicks.</b> Production click rate: {_e(data["click_rate"])} · First production click: {_e(data["production_first_clicked_at"] or "—")} · Last production click: {_e(data["production_last_clicked_at"] or "—")}</p><p class="muted">Test Activity confirms local tracking and redirects without affecting production engagement.</p></div><div class="card"><h2>Tracking Attribution</h2><table><tr><th>Mode</th><th>Country</th><th>Level 1</th><th>Level 2 / Region</th><th>City</th><th>Customer Type</th><th>Company</th><th>Template</th><th>Sender</th><th>Clicks</th><th>First Click</th><th>Last Click</th></tr>{rows}</table></div>'

    def templates_page(self) -> str:
        templates = self.engine.list_templates()
        rows = "".join(f'<tr><td>{_e(item["name"])}</td><td>{_e(item["version"])}</td><td>{_e(item["subject_template"])}</td><td><pre>{_e(item["body_template"])}</pre></td><td><form class="inline" method="post" action="/templates/{_e(item["id"])}/duplicate"><button class="secondary">Duplicate</button></form><form class="inline" method="post" action="/templates/{_e(item["id"])}/deactivate"><button class="secondary">Deactivate</button></form></td></tr>' for item in templates) or '<tr><td colspan="5" class="muted">No templates yet.</td></tr>'
        return f'''<div class="split"><div class="card"><h2>Create Template</h2><form method="post" action="/templates"><label>Template name<input name="name" required></label><label>Subject<input name="subject" required placeholder="Hello {{company_name}}"></label><label>Body<textarea name="body" required placeholder="Hi {{first_name}},&#10;&#10;Visit {{tracked_website_url}}"></textarea></label><button>Save Template</button></form><p class="muted">Variables include <code>{{{{first_name}}}}</code>, <code>{{{{company_name}}}}</code>, <code>{{{{country}}}}</code>, <code>{{{{state}}}}</code>, <code>{{{{website_url}}}}</code>, and uploaded research fields.</p></div><div class="card"><h2>Template Library</h2><table><tr><th>Name</th><th>Version</th><th>Subject</th><th>Body</th><th>Actions</th></tr>{rows}</table></div></div>'''

    def email_connector_fields(self, prefix: str, *, include_names: bool) -> str:
        """Render the shared, consumer-facing Email Account fields for Settings and the Campaign Wizard."""
        def field_attrs(name: str) -> str:
            name_attr = f' name="{_e(name)}"' if include_names else ""
            return f'id="{_e(prefix)}_{_e(name)}" data-email-field="{_e(name)}"{name_attr}'

        default_provider = next((item.provider_id for item in self.registry.all() if item.provider_id == "gmail"), "generic_smtp_imap")
        provider_options = "".join(_option(item.provider_id, item.display_name, default_provider) for item in self.registry.all())
        return f'''<div class="email-connector" id="{_e(prefix)}_connector" data-email-connector>
<label>Account Name<input {field_attrs("name")} required placeholder="US Sales Email"></label>
<label><span id="{_e(prefix)}_email_label">Email Address</span><input {field_attrs("email_address")} type="email" required placeholder="sender@example.com"></label>
<label>Provider<select {field_attrs("provider")}>{provider_options}</select></label>
<input {field_attrs("auth_mode")} type="hidden" value="secure_store">
<p class="muted"><b>Authentication Method:</b> <span id="{_e(prefix)}_auth_method">Connect a real sender securely</span></p>
<p class="muted" id="{_e(prefix)}_connection_status">Connection Status: Not Tested — save first, then use Test Connection.</p>
<div class="notice" id="{_e(prefix)}_oauth_notice" hidden><b>OWNER_SETUP_REQUIRED</b><p id="{_e(prefix)}_oauth_copy">Google connection is not ready yet. The product owner needs to configure the Google OAuth application.</p><button type="button" class="secondary" id="{_e(prefix)}_oauth_connect" disabled>Connect</button></div>
<details id="{_e(prefix)}_app_password" data-email-app-password hidden><summary id="{_e(prefix)}_app_password_summary">Advanced option: Use App Password Instead</summary><div id="{_e(prefix)}_password_section" hidden><label id="{_e(prefix)}_password_label"><span id="{_e(prefix)}_password_label_text">App Password</span><input {field_attrs("mail_password")} type="password" autocomplete="new-password"></label><p class="muted">Stored only in Local Secure Storage. It is never shown again or written to SQLite.</p></div></details>
<details id="{_e(prefix)}_advanced" data-email-advanced hidden><summary>Advanced Settings</summary><p class="muted">Provider presets are used by default. Change these only when your mail administrator gives you different values.</p><div class="split"><div><label>SMTP Username<input {field_attrs("smtp_username")} autocomplete="username"></label><label>SMTP Host<input {field_attrs("smtp_host")} placeholder="smtp.example.com"></label><label>SMTP Port<input {field_attrs("smtp_port")} type="number" min="1" max="65535" placeholder="465"></label><label>SMTP Security<select {field_attrs("smtp_security")}><option value="ssl">SSL</option><option value="starttls">STARTTLS</option></select></label></div><div><label>IMAP Username<input {field_attrs("imap_username")} autocomplete="username"></label><label>IMAP Host<input {field_attrs("imap_host")} placeholder="imap.example.com"></label><label>IMAP Port<input {field_attrs("imap_port")} type="number" min="1" max="65535" placeholder="993"></label><label>IMAP Security<select {field_attrs("imap_security")}><option value="ssl">SSL</option></select></label><label>IMAP Folder<input {field_attrs("imap_folder")} value="INBOX"></label></div></div></details>
</div>'''

    @staticmethod
    def email_connector_script(prefix: str, *, save_button_id: str = "") -> str:
        save_button = json.dumps(save_button_id)
        return f'''<script>
(() => {{
  const root = document.getElementById({json.dumps(prefix + "_connector")});
  if (!root) return;
  const byId = (suffix) => document.getElementById({json.dumps(prefix)} + suffix);
  const provider = byId('_provider'), authMode = byId('_auth_mode'), appPassword = byId('_app_password');
  const advanced = byId('_advanced'), password = byId('_mail_password'), saveButton = {save_button} ? document.getElementById({save_button}) : null;
  const field = (name) => root.querySelector('[data-email-field="' + name + '"]');
  const update = () => {{
    const value = provider.value, fake = value === 'fake', generic = value === 'generic_smtp_imap';
    const oauth = value === 'gmail' || value === 'microsoft';
    byId('_email_label').textContent = fake ? 'Demo Email Address' : 'Email Address';
    authMode.value = fake ? 'none' : 'secure_store';
    byId('_auth_method').textContent = fake ? 'No credential — local demo only' : (oauth ? 'One-click sign-in unavailable; App Password is optional' : (generic ? 'Mail-client credential' : 'App Password / Mail Client Password'));
    byId('_oauth_notice').hidden = !oauth;
    byId('_oauth_copy').textContent = value === 'gmail' ? 'Google connection is not ready yet. The product owner needs to configure the Google OAuth application.' : 'Microsoft connection is not ready yet. The product owner needs to configure the Microsoft OAuth application.';
    byId('_oauth_connect').textContent = value === 'gmail' ? 'Connect with Google' : 'Connect with Microsoft';
    appPassword.hidden = fake;
    byId('_app_password_summary').hidden = !oauth;
    if (oauth) appPassword.open = appPassword.open && true; else appPassword.open = !fake;
    byId('_password_label_text').textContent = generic ? 'Password / App Password' : (value === 'feishu' ? 'Mail Client Password / App Password' : 'App Password');
    const needPassword = !fake && (!oauth || appPassword.open);
    password.required = needPassword;
    byId('_password_section').hidden = fake || (oauth && !appPassword.open);
    advanced.hidden = fake;
    advanced.open = generic;
    for (const name of ['smtp_username','smtp_host','smtp_port','smtp_security','imap_username','imap_host','imap_port','imap_security','imap_folder']) {{
      const element = field(name); if (element) element.required = generic && ['smtp_host','smtp_port','imap_host','imap_port'].includes(name);
    }}
    if (saveButton) {{ saveButton.textContent = fake ? 'Save Developer / Demo Account' : 'Save Email Account'; saveButton.disabled = oauth && !appPassword.open; }}
  }};
  provider.addEventListener('change', update);
  appPassword.addEventListener('toggle', update);
  update();
}})();
</script>'''

    def settings_interaction_script(self) -> str:
        """Preserve Settings context for traditional POST → redirect actions."""
        return r'''<script>
(() => {
  const storageKey = 'outreach.settings.restore.v1';
  const sectionFor = form => {
    const action = form.getAttribute('action') || '';
    if (action.includes('/settings/test-recipients')) return 'test-recipients';
    if (action.includes('/settings/email-accounts')) return 'email-accounts';
    if (action.includes('/settings/ai')) return 'ai-providers';
    if (action.includes('/settings/websites')) return 'websites';
    if (action.includes('/settings/notifications')) return 'notification-channels';
    if (action.includes('/settings/no-go-lists')) return 'no-go-lists';
    return '';
  };
  const forms = [...document.querySelectorAll('form[action^="/settings/"]')];
  forms.forEach(form => {
    form.addEventListener('submit', () => {
      const section = sectionFor(form);
      if (!section) return;
      try { sessionStorage.setItem(storageKey, JSON.stringify({section, y: window.scrollY})); } catch (_) {}
    });
    form.addEventListener('keydown', event => {
      if (event.key !== 'Enter') return;
      const target = event.target;
      // A textarea keeps its normal newline behavior. Ordinary fields never
      // submit a Settings form just because the user presses Enter.
      if (target instanceof HTMLTextAreaElement) return;
      if (target instanceof HTMLInputElement && !['button', 'submit', 'checkbox', 'radio'].includes(target.type)) {
        event.preventDefault();
        if (target.closest('[data-tag-input]')) target.dispatchEvent(new CustomEvent('outreach:add-tag', {bubbles: true}));
      }
    });
  });
  let saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null'); } catch (_) {}
  const section = location.hash.replace(/^#/, '') || saved?.section;
  requestAnimationFrame(() => {
    if (saved && saved.section === section && Number.isFinite(saved.y)) window.scrollTo(0, saved.y);
    else if (section) document.getElementById(section)?.scrollIntoView({block: 'start'});
    document.querySelector('[data-settings-invalid]')?.focus();
    try { sessionStorage.removeItem(storageKey); } catch (_) {}
  });
})();
</script>'''

    def settings_page(self, *, website_edit_id: str = "", website_form_values: dict[str, str] | None = None,
                      delete_website_id: str = "", error_message: str = "") -> str:
        accounts = self.engine.list_email_accounts()
        websites = self.engine.list_websites()
        channels = self.engine.list_notification_channels()
        lists = self.engine.list_no_go_lists()
        submitted = website_form_values or {}
        account_cards = "".join(self.account_card(item) for item in accounts) or '<p class="muted">No email accounts yet. Add a Fake / Demo Email to explore safely without a network connection.</p>'

        def website_actions(item: dict[str, Any]) -> str:
            website_id = _e(item["id"])
            is_editing = item["id"] == website_edit_id
            name = submitted.get("name", item["name"]) if is_editing else item["name"]
            url = submitted.get("website_url", item["default_url"]) if is_editing else item["default_url"]
            invalid = ' data-settings-invalid' if is_editing and error_message else ''
            status_action = "deactivate" if item["active"] else "activate"
            status_label = "Deactivate" if item["active"] else "Activate"
            return f'''<details class="inline"{' open' if is_editing else ''}><summary class="button secondary">Edit</summary><form method="post" action="/settings/websites/{website_id}/edit"><label>Website Name<input name="name" value="{_e(name)}" required{invalid}></label><label>Website URL<input name="website_url" type="url" value="{_e(url)}" required></label><button>Save Changes</button></form></details><form class="inline" method="post" action="/settings/websites/{website_id}/{status_action}"><button class="secondary">{status_label}</button></form><a class="button danger-button" href="/settings/websites/{website_id}/delete#websites">Delete</a>'''

        website_rows = "".join(
            f'<tr><td>{_e(item["name"])}</td><td>{_e(item["default_url"])}</td><td>{"Active" if item["active"] else "Inactive"}</td><td>{website_actions(item)}</td></tr>'
            for item in websites
        ) or '<tr><td colspan="4" class="muted">No websites saved.</td></tr>'
        channel_rows = "".join(
            f'<tr><td>{_e(item["name"])}</td><td>{_e(item["provider"])}</td><td>{"Stored securely" if item["credential_reference"] else "No credential"}</td><td>{"Active" if item["active"] else "Inactive"}</td><td><form class="inline" method="post" action="/settings/notifications/{_e(item["id"])}/deactivate"><button class="secondary">Deactivate</button></form></td></tr>'
            for item in channels
        ) or '<tr><td colspan="5" class="muted">No notification channels saved.</td></tr>'
        list_rows = "".join(
            f'<tr><td>{_e(item["name"])}</td><td>{_e(item["scope"])}</td><td>{_e(item["entry_count"])}</td><td>{"Active" if item["active"] else "Inactive"}</td><td><form method="post" action="/settings/no-go-lists/{_e(item["id"])}/entries"><label>Values<textarea name="values" required></textarea></label><label>Type<select name="entry_type"><option>EMAIL</option><option>DOMAIN</option><option>COMPANY</option></select></label><label>Reason<input name="reason"></label><button class="secondary">Add</button></form><form class="inline" method="post" action="/settings/no-go-lists/{_e(item["id"])}/deactivate"><button class="secondary">Deactivate</button></form></td></tr>'
            for item in lists
        ) or '<tr><td colspan="5" class="muted">No No-Go lists saved.</td></tr>'
        ai_mode = self.engine.app_setting("ai_provider_mode", "none")
        email_form = self.email_connector_fields("settings_email", include_names=True)
        create_name = submitted.get("name", "") if not website_edit_id else ""
        create_url = submitted.get("website_url", "") if not website_edit_id else ""
        error = f'<div class="danger">{_e(error_message)}</div>' if error_message else ""

        delete_confirmation = ""
        if delete_website_id:
            try:
                item = next(site for site in websites if site["id"] == delete_website_id)
                usage = self.engine.website_usage(delete_website_id)
            except (KeyError, StopIteration):
                item = None
                usage = None
            if item and usage and usage["in_use"]:
                delete_confirmation = f'''<div class="danger"><b>This website is used by existing Campaign or tracking history and cannot be permanently deleted.</b><p>Campaign references: {_e(usage["campaign_count"])} · Tracking records: {_e(usage["tracking_count"])} · Click events: {_e(usage["click_event_count"])}</p><form class="inline" method="post" action="/settings/websites/{_e(item["id"])}/deactivate"><button class="secondary">Deactivate Website</button></form><a class="button secondary" href="/settings#websites">Cancel</a></div>'''
            elif item:
                delete_confirmation = f'''<div class="danger"><h3>Delete “{_e(item["name"])}”?</h3><p>This removes the Website Resource permanently.</p><form class="inline" method="post" action="/settings/websites/{_e(item["id"])}/delete"><button class="danger-button">Delete Website</button></form><a class="button secondary" href="/settings#websites">Cancel</a></div>'''

        return f'''<div class="card" id="email-accounts"><h2>Email Accounts</h2><p>Add the mailbox you use for test-only outreach. Provider presets keep server details out of the normal setup. Passwords are stored only in Local Secure Storage; SQLite stores only a credential reference.</p><form method="post" action="/settings/email-accounts">{email_form}<button id="settings_email_save_button">Save Demo Account</button></form>{self.email_connector_script("settings_email", save_button_id="settings_email_save_button")}<h3>Saved Accounts</h3>{account_cards}</div><div class="split"><div class="card" id="ai-providers"><h2>AI Providers</h2><form method="post" action="/settings/ai"><label>AI Provider<select name="mode"><option value="none" {'selected' if ai_mode == 'none' else ''}>None — manual/import workflow</option><option value="fake" {'selected' if ai_mode == 'fake' else ''}>Fake / Demo</option><option value="openai" {'selected' if ai_mode == 'openai' else ''}>OpenAI (optional)</option></select></label><label>OpenAI API key (only when connecting OpenAI)<input name="api_key" type="password" autocomplete="new-password"></label><button>Save AI Setting</button></form><p class="muted">OpenAI is optional. No API key is required for upload/manual workflows. ChatGPT/Codex login is not an API credential.</p></div><div class="card" id="websites"><h2>Websites</h2><p class="muted">Save your own company or landing website once. Campaign tracking links redirect recipients here; customer Official Websites remain research data.</p>{error}<form method="post" action="/settings/websites"><label>Website Name<input name="name" value="{_e(create_name)}" required></label><label>Website URL<input name="website_url" type="url" value="{_e(create_url)}" required></label><button>Save Website</button></form>{delete_confirmation}<table><tr><th>Name</th><th>Website URL</th><th>Status</th><th>Actions</th></tr>{website_rows}</table></div></div><div class="split"><div class="card" id="notification-channels"><h2>Test Notifications</h2><form method="post" action="/settings/notifications"><label>Channel name<input name="name" required></label><label>Provider<select name="provider"><option value="fake">Fake / Demo</option><option value="feishu_webhook_test">Feishu test webhook (setup only)</option></select></label><label>Feishu test webhook URL<input name="webhook_url" type="password" autocomplete="new-password"></label><button>Save Test Channel</button></form><p class="muted">Notifications are never customer messages. Feishu real test delivery is not enabled from this Web UI until its secure stored-test connector is configured.</p><table><tr><th>Name</th><th>Provider</th><th>Credential</th><th>Status</th><th>Actions</th></tr>{channel_rows}</table></div><div class="card" id="no-go-lists"><h2>No-Go Lists</h2><form method="post" action="/settings/no-go-lists"><label>List name<input name="name" required></label><label>Scope<select name="scope"><option value="campaign">Campaign</option><option value="global">Global</option></select></label><button>Create No-Go List</button></form><table><tr><th>Name</th><th>Scope</th><th>Entries</th><th>Status</th><th>Manage</th></tr>{list_rows}</table></div></div>{self.test_recipients_card()}{self.settings_interaction_script()}'''


    def human_review_page(self) -> str:
        rows = self.db.fetchall("SELECT cc.campaign_id,cc.company_id,c.company_name,c.country,c.admin_level_1,c.admin_level_2,c.city,c.normalized_geography_json,c.geography_validation_reason,cc.geography_status,campaigns.name,campaigns.config_json FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id JOIN campaigns ON campaigns.id=cc.campaign_id WHERE cc.geography_status='GEOGRAPHY_UNVERIFIED' ORDER BY cc.updated_at DESC")
        reply_rows = self.db.fetchall("SELECT cc.campaign_id,cc.company_id,c.company_name,ct.name,ct.business_email FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.current_state='HUMAN_REVIEW' AND (cc.geography_status IS NULL OR cc.geography_status!='GEOGRAPHY_UNVERIFIED') ORDER BY cc.updated_at DESC")
        drafts = self.db.fetchall("SELECT recipient_email,subject,missing_variables_json FROM outbound_messages WHERE status='DRAFT_INCOMPLETE'")
        table = "".join(f'<tr><td>Geography</td><td>{_e(row["name"])}<br><b>{_e(row["company_name"])}</b></td><td>{_e(row["country"])} / {_e(row["admin_level_1"])} / {_e(row["admin_level_2"])} / {_e(row["city"])}<br><span class="muted">{_e(row["geography_validation_reason"])} · {_e(row["geography_status"])}</span></td><td>Candidate location: {_e(row["normalized_geography_json"] or "Unknown")}<br>Review and correct the location before research or outreach.</td></tr>' for row in rows)
        table += "".join(f'<tr><td>Lead / Reply</td><td>{_e(row["company_name"])}</td><td>{_e(row["name"])} {_e(row["business_email"])}</td><td><form method="post" action="/human-review/{_e(row["campaign_id"])}/{_e(row["company_id"])}/resolve"><label>Resolution<select name="resolution"><option value="CLASSIFIED">Resolve as classified</option><option value="SUPPRESSED">Suppress / do not contact</option></select></label><label>Note<input name="note"></label><button>Resolve</button></form></td></tr>' for row in reply_rows)
        table += "".join(f'<tr><td>Template</td><td>{_e(row["recipient_email"])}</td><td>Missing: {_e(row["missing_variables_json"])}</td><td>Fix template/research data before test send.</td></tr>' for row in drafts)
        return f'<div class="card"><p>Human review is a safe holding queue. Geography-uncertain leads are display-only here and cannot be promoted by the reply resolver.</p><table><tr><th>Type</th><th>Item</th><th>Reason / Location</th><th>Safe action</th></tr>{table or "<tr><td colspan=\"4\" class=\"muted\">Nothing needs review.</td></tr>"}</table></div>'

    # --- actions ---
    def save_email_account(self, form: dict[str, str]) -> tuple[str, str]:
        provider = form.get("provider", "generic_smtp_imap")
        preset = self.registry.get(provider)
        email = form.get("email_address", "").strip().lower()
        if not email or "@" not in email:
            raise ValueError("Enter a valid email address.")
        secret, reference = form.get("mail_password", ""), ""
        if provider in {"gmail", "microsoft"} and not secret:
            product = "Google" if provider == "gmail" else "Microsoft"
            raise ValueError(f"OWNER_SETUP_REQUIRED: {product} OAuth must be configured by the product owner. Use an Advanced App Password only if your provider supports it.")
        if provider != "fake":
            if form.get("auth_mode", "secure_store") != "secure_store" or not secret:
                raise ValueError("A real email account requires Local Secure Storage and a provider app/mail-client password.")
            reference = self.credentials.put(json_dumps({"smtp_password": secret, "imap_password": secret}), label="email")
        config = {
            "smtp_host": form.get("smtp_host", "").strip() or preset.smtp_host,
            "smtp_port": int(form.get("smtp_port") or preset.smtp_port),
            "smtp_security": form.get("smtp_security", "") or preset.smtp_security,
            "smtp_username": form.get("smtp_username", "").strip() or email,
            "imap_host": form.get("imap_host", "").strip() or preset.imap_host,
            "imap_port": int(form.get("imap_port") or preset.imap_port),
            "imap_security": form.get("imap_security", "") or preset.imap_security,
            "imap_username": form.get("imap_username", "").strip() or email,
            "imap_folder": form.get("imap_folder", "INBOX").strip() or "INBOX",
        }
        if provider != "fake" and (not config["smtp_host"] or not config["imap_host"]):
            raise ValueError("Provide secure SMTP and IMAP hosts for Other SMTP / IMAP.")
        if config["smtp_security"] not in {"ssl", "starttls"}:
            raise ValueError("SMTP must use SSL or STARTTLS.")
        name = form.get("name", "").strip() or email
        account_id = self.engine.add_email_account(name, provider, email, reference, capabilities=preset.capabilities().to_dict(), connection_config=config)
        return account_id, f"{name} — {email}"

    def create_email_account(self, form: dict[str, str]) -> WebResponse:
        self.save_email_account(form)
        return self.settings_redirect("✓ Email account saved — connection not tested yet", "email-accounts")

    def save_ai_setting(self, form: dict[str, str]) -> WebResponse:
        mode = form.get("mode", "none")
        if mode not in {"none", "fake", "openai"}: raise ValueError("Choose None, Fake / Demo, or OpenAI.")
        self.engine.set_app_setting("ai_provider_mode", mode)
        if form.get("api_key", ""):
            self.engine.set_app_setting("ai_provider_credential_reference", self.credentials.put(form["api_key"], label="openai"))
        self._reload_web_engine()
        return self.settings_redirect("AI provider preference saved", "ai-providers")

    def save_notification(self, form: dict[str, str]) -> tuple[str, str]:
        provider = form.get("provider", "fake")
        name = form.get("name", "Fake Test Channel").strip() or "Fake Test Channel"
        if provider == "fake":
            return self.engine.add_notification_channel(name, "fake", "fake://local"), name
        if provider == "feishu_webhook_test":
            secret = form.get("webhook_url", "")
            if not secret.startswith("https://"):
                raise ValueError("Enter an HTTPS Feishu test webhook URL.")
            reference = self.credentials.put(secret, label="feishu")
            return self.engine.add_notification_channel(name, provider, "credential:" + reference, reference), name
        raise ValueError("Choose a supported test notification provider.")

    def create_notification(self, form: dict[str, str]) -> WebResponse:
        self.save_notification(form)
        return self.settings_redirect("Test notification channel saved", "notification-channels")

    def inline_email_account(self, form: dict[str, str]) -> WebResponse:
        account_id, label = self.save_email_account(form)
        return self.json_response({"id": account_id, "label": label})

    def inline_template(self, form: dict[str, str]) -> WebResponse:
        name = form.get("name", "").strip()
        template_id, version = self.engine.add_template(name, form.get("subject", ""), form.get("body", ""))
        return self.json_response({"id": f"{template_id}:{version}", "label": f"{name} (v{version})"})

    def inline_website(self, form: dict[str, str]) -> WebResponse:
        name = form.get("name", "").strip()
        website_id = self.engine.add_website(name, (form.get("website_url", "") or form.get("default_url", "")).strip())
        return self.json_response({"id": website_id, "label": name})

    def inline_notification(self, form: dict[str, str]) -> WebResponse:
        channel_id, label = self.save_notification({"name": form.get("name", ""), "provider": "fake"})
        return self.json_response({"id": channel_id, "label": label})

    def inline_no_go_list(self, form: dict[str, str]) -> WebResponse:
        name = form.get("name", "").strip()
        list_id = self.engine.add_no_go_list(name, form.get("scope", "campaign"))
        return self.json_response({"id": list_id, "label": name})


    @staticmethod
    def country_urls(text: str) -> dict[str, str]:
        return {country.strip().upper(): url.strip() for line in text.splitlines() if "=" in line for country, url in [line.split("=", 1)] if country.strip() and url.strip()}

    def create_campaign(self, form: dict[str, str], files: dict[str, tuple[str, bytes]]) -> WebResponse:
        destination_website_id = form.get("destination_website_id") or form.get("website_id") or None
        if destination_website_id and not self.db.fetchone("SELECT id FROM websites WHERE id=? AND active=1", (destination_website_id,)):
            raise ValueError("Choose an active Website resource.")
        choice = form.get("template_choice", "")
        template_id, version = (choice.split(":", 1) if ":" in choice else (None, None))
        no_go_list_id = form.get("no_go_list_id", "").strip()
        raw_country_code = form.get("country_code", "").strip()
        country_name = form.get("country", "").strip()
        country_code = normalize_country_code(raw_country_code or code_for_name(country_name) or country_name)
        if country_code:
            # Canonical display policy also migrates legacy TW / Taiwan inputs to China.
            country_name = metadata_for_code(country_code)["name"]
        geography_scope = form.get("geography_scope", "selected_regions")
        structured_locations = _json(form.get("geography_entities_json", ""), None)
        if geography_scope == "entire_country":
            selected_locations: list[dict[str, Any]] = []
        else:
            raw_locations: list[dict[str, Any] | str] = structured_locations if isinstance(structured_locations, list) else [
                *_form_list(form, "regions_json", "regions"), *_form_list(form, "cities_json", "cities"),
            ]
            selected_locations = normalize_locations(raw_locations, country_code) if raw_locations else []
        # These are projections for the unchanged Campaign Engine / older providers.
        regions = [item["name"] for item in selected_locations if item.get("level") == "admin_level_1"]
        admin_level_2 = [item["name"] for item in selected_locations if item.get("level") == "admin_level_2"]
        cities = [item["name"] for item in selected_locations if item.get("level") in {"city", "locality", "custom_area"}]
        sender_account_id = form.get("sender_account_id") or None
        email_test_mode, test_recipient_id, test_email = "TEST", None, ""
        if sender_account_id:
            account = self.engine.email_account(sender_account_id)
            if not account["active"]:
                raise ValueError("Choose an active Sender Account.")
            if account["provider"] == "fake":
                email_test_mode = "DEMO"
                test_email = form.get("test_email", "").strip().lower()
                if test_email and not test_email.endswith(".test"):
                    raise ValueError("Developer / Demo Email only accepts a .test Demo recipient.")
            else:
                test_recipient_id = form.get("test_recipient_id", "").strip() or None
                if test_recipient_id:
                    self.engine.test_recipient(test_recipient_id, verified=True)
        config = CampaignConfig(
            name=form.get("name", ""), customer_type=form.get("customer_type", ""), icp_description=form.get("icp_description", ""),
            include_conditions=_form_list(form, "include_conditions_json", "include_conditions"),
            exclude_conditions=_form_list(form, "exclude_conditions_json", "exclude_conditions"),
            additional_target_notes=form.get("additional_target_notes", ""), country=country_name, country_code=country_code,
            geography_scope=geography_scope, admin_level_1=regions, admin_level_2=admin_level_2, cities=cities,
            selected_locations=selected_locations,
            research_fields=_csv(form.get("research_fields", "")), custom_research_fields=_csv(form.get("custom_research_fields", "")),
            research_mode=form.get("research_mode", "upload_existing_research"), research_notes=form.get("research_notes", ""),
            email_mode=form.get("email_mode", "USER_TEMPLATE"), target_recipient_role=form.get("target_recipient_role", ""),
            product_or_service=form.get("product_or_service", ""), value_proposition=form.get("value_proposition", ""),
            cta=form.get("cta", "Would you be open to a short conversation?"),
            # website_url is retained only for old non-UI callers; the Web UI uses
            # destination_website_id and never renders a raw destination URL input.
            website_url=form.get("website_url", "").strip(), destination_website_id=destination_website_id,
            tracking_enabled=form.get("tracking_enabled", "true") == "true", sender_account_id=sender_account_id,
            email_test_mode=email_test_mode, test_recipient_id=test_recipient_id, test_email=test_email,
            test_notification_channel_id=form.get("test_notification_channel_id") or None,
            no_go_list_ids=[no_go_list_id] if no_go_list_id else [], template_id=template_id,
            template_version=int(version) if version else None,
        )
        campaign_id = self.engine.create_campaign(config, live_send=False)
        if files.get("research_file") or form.get("research_csv", "").strip():
            self._import_uploaded(campaign_id, form, files)
        return self.redirect(f"/campaigns/{campaign_id}?notice=Campaign+created")

    def import_research(self, campaign_id: str, form: dict[str, str], files: dict[str, tuple[str, bytes]]) -> WebResponse:
        result = self._import_uploaded(campaign_id, form, files)
        return self.redirect(f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Imported {result['imported']} research rows"}))

    def _import_uploaded(self, campaign_id: str, form: dict[str, str], files: dict[str, tuple[str, bytes]]) -> dict[str, Any]:
        filename, payload = files.get("research_file", ("research.csv", form.get("research_csv", "").encode()))
        if not payload: raise ValueError("Upload a CSV/XLSX file or paste CSV data.")
        suffix = ".xlsx" if filename.lower().endswith(".xlsx") else ".csv"
        with tempfile.NamedTemporaryFile(prefix="outreach-web-upload-", suffix=suffix, delete=False) as handle:
            handle.write(payload); path = handle.name
        try: return self.engine.import_existing_research(campaign_id, path, mode="UPLOAD_ONLY")
        finally:
            try: os.unlink(path)
            except OSError: pass

    def send_test(self, campaign_id: str, form: dict[str, str]) -> WebResponse:
        if form.get("confirmation") != "SEND TEST": raise ValueError("Type SEND TEST to confirm a test-only send.")
        result = self.engine.send_test(campaign_id, form.get("draft_id") or None)
        return self.redirect(f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Test sent only to {result['recipient']}"}))

    def process_reply_fixture(self, campaign_id: str, form: dict[str, str]) -> WebResponse:
        message = InboundMessage(message_id="web-fixture-" + os.urandom(6).hex(), sender_email=form.get("sender_email", "tester@example.test"), subject=form.get("subject", "Test reply"), body=form.get("body", ""))
        self.engine.process_inbound(campaign_id, message)
        return self.redirect("/replies?notice=Fixture+reply+processed")

    def _verification_base_url(self) -> str:
        return os.getenv("TRACKING_BASE_URL", "").strip() or "http://127.0.0.1:8787"

    def _campaign_email_mode(self, config: dict[str, Any]) -> str:
        sender_id = config.get("sender_account_id") or ""
        try:
            return "DEMO" if sender_id and self.engine.email_account(sender_id)["provider"] == "fake" else "TEST"
        except (KeyError, ValueError):
            return str(config.get("email_test_mode") or "TEST").upper()

    def _campaign_test_recipient(self, config: dict[str, Any]) -> str:
        if self._campaign_email_mode(config) == "DEMO":
            return config.get("test_email") or "Not set — .test address required"
        recipient_id = config.get("test_recipient_id")
        if not recipient_id:
            return "Not set — verified Test Recipient required"
        try:
            return self.engine.test_recipient(str(recipient_id), verified=True)["email_address"]
        except ValueError:
            return "Not verified — select an active verified Test Recipient"

    def test_recipients_card(self) -> str:
        recipients = self.engine.list_test_recipients(include_disabled=True)
        real_accounts = []
        for account in self.engine.list_email_accounts():
            if not account["active"] or account["provider"] == "fake":
                continue
            caps = _json(account.get("capabilities_json"), {})
            if caps.get("send", True):
                real_accounts.append(account)
        sender_options = '<option value="">Choose real Sender Account</option>' + ''.join(_option(item["id"], f'{item["name"]} — {item["email_address"]}') for item in real_accounts)
        rows = []
        for item in recipients:
            rid = _e(item["id"]); status = "DISABLED" if not item["active"] else item["verification_status"]
            actions = ""
            if item["active"] and item["verification_status"] != "VERIFIED":
                actions += f'<form class="inline" method="post" action="/settings/test-recipients/{rid}/send-verification"><label class="muted">Sender<select name="sender_account_id">{sender_options}</select></label><button class="secondary">Send/Resend verification</button></form>'
            if item["active"]:
                actions += f'<form class="inline" method="post" action="/settings/test-recipients/{rid}/disable"><button class="secondary">Disable</button></form>'
            if not self.db.fetchone("SELECT id FROM test_send_audits WHERE test_recipient_id=? LIMIT 1", (item["id"],)):
                actions += f'<form class="inline" method="post" action="/settings/test-recipients/{rid}/delete"><button class="secondary">Delete</button></form>'
            else:
                actions += '<span class="muted">Has test history — disable instead of delete.</span>'
            rows.append(f'<tr><td>{_e(item["display_name"])}</td><td>{_e(item["email_address"])}</td><td>{_e(status)}</td><td>{actions}</td></tr>')
        table = ''.join(rows) or '<tr><td colspan="4" class="muted">No Test Recipients yet.</td></tr>'
        base = self._verification_base_url()
        remote_note = 'Remote verification links require a public TRACKING_BASE_URL. The current localhost URL works only on this computer.' if base.startswith('http://127.0.0.1') or base.startswith('http://localhost') else 'Verification links use the configured public TRACKING_BASE_URL.'
        return f'''<div class="card" id="test-recipients"><h2>Test Recipients</h2><p>Add an email address you control. It is separate from a Sender Email Account and receives restricted real Test emails only after ownership verification.</p><form method="post" action="/settings/test-recipients"><label>Display Name<input name="display_name" required placeholder="My personal inbox"></label><label>Test Recipient Email<input name="email_address" type="email" required placeholder="you@example.com"></label><label>Real Sender Account for verification<select name="sender_account_id">{sender_options}</select></label><button>Add &amp; Send Verification</button></form><p class="muted">{_e(remote_note)} Verification tokens are never displayed or stored in plaintext.</p><table><tr><th>Name</th><th>Email</th><th>Status</th><th>Actions</th></tr>{table}</table></div>'''

    def account_card(self, account: dict[str, Any]) -> str:
        status = _json(account.get("connection_status_json"), {})
        caps = _json(account.get("capabilities_json"), {})
        def state(key: str, unavailable: str = "Not Tested") -> str:
            result = status.get(key)
            if result and result.get("ok"):
                return "✓ Connected"
            return unavailable
        send = state("send")
        receive = state("receive", "Not Configured" if not caps.get("receive", True) else "Not Tested")
        reply = "✓ Available" if status.get("receive", {}).get("ok") else ("Available after Receive is connected" if caps.get("reply_monitor", True) else "Not Configured")
        try:
            provider = self.registry.get(account["provider"]).display_name
        except EmailConnectorError:
            provider = account["provider"]
        aid = _e(account["id"])
        enabled = bool(account["active"])
        actions = f'''<form class="inline" method="post" action="/settings/email-accounts/{aid}/test"><input type="hidden" name="kind" value="both"><button class="secondary">Test Connection</button></form><details class="inline"><summary class="button secondary">Edit</summary><form method="post" action="/settings/email-accounts/{aid}/edit"><label>Account Name<input name="name" value="{_e(account["name"])}" required></label><button class="secondary">Save Name</button></form></details>'''
        if enabled:
            actions += f'<form class="inline" method="post" action="/settings/email-accounts/{aid}/deactivate"><button class="secondary">Disable</button></form>'
        actions += f'<form class="inline" method="post" action="/settings/email-accounts/{aid}/delete"><button class="secondary">Delete</button></form>'
        return f'''<div class="card"><div class="split"><div><h3>{_e(account["name"])}</h3><p><a href="mailto:{_e(account["email_address"])}">{_e(account["email_address"])}</a></p><p class="muted">{_e(provider)} · {"Active" if enabled else "Disabled"}</p></div><div><p><b>Send:</b> {_e(send)}</p><p><b>Receive:</b> {_e(receive)}</p><p><b>Reply Monitoring:</b> {_e(reply)}</p></div></div><div>{actions}</div></div>'''

    @staticmethod
    def connection_notice(result: dict[str, Any]) -> str:
        send = "Connected" if result.get("send", {}).get("ok") else "Not Tested"
        receive = "Connected" if result.get("receive", {}).get("ok") else "Not Tested"
        reply = "Available" if result.get("receive", {}).get("ok") else "Not Configured"
        return f"Connection test complete — Send: {send} · Receive: {receive} · Reply Monitoring: {reply}"



class SafeWSGIRequestHandler(WSGIRequestHandler):
    """Never put one-time verification tokens into local access logs."""
    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        path = urlparse(self.path).path if "token=" in self.path else self.path
        self.log_message('"%s" %s %s', path, str(code), str(size))


def serve_web(database_path: str, host: str = "127.0.0.1", port: int = 8787, *, open_browser: bool = True, with_tracking: bool = False, tracking_port: int = 8080) -> None:
    # Keep the safe loopback default for local development, while explicitly
    # allowing the wildcard bind Render requires for its reverse proxy.
    if host not in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}:
        raise ValueError("The Web App host must be a loopback address or a wildcard bind address.")
    db = Database(database_path); app = LocalWebApp(db)
    if with_tracking: threading.Thread(target=serve_tracking, args=(database_path, "127.0.0.1", tracking_port), daemon=True).start()
    url = f"http://{host}:{port}"
    try:
        with make_server(host, port, app, handler_class=SafeWSGIRequestHandler) as server:
            print(f"Outreach Agent Web App running at {url}")
            if open_browser: webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\nOutreach Agent Web App stopped.")
    finally:
        db.close()
