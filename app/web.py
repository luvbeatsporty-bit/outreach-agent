"""Dependency-free WSGI Web App for the existing outreach workflow.

The UI deliberately stays thin: CampaignEngine, SQLite, tracking, reply gate and
provider safety controls remain the source of truth.  No browser route can start
customer/lead delivery or an automatic real follow-up.
"""
from __future__ import annotations

import csv
import html
import io
import json
import os
import tempfile
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import re
from email import policy
from email.parser import BytesParser
from pathlib import Path
from http import HTTPStatus
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse
from wsgiref.simple_server import WSGIRequestHandler, make_server

from .config import ProviderSettings, recent_activity_limit, tracking_gateway_api_key, tracking_gateway_url, trash_retention_days
from .credential_store import CredentialStore, CredentialStoreError, default_credential_store, redact_error
from .db import Database, json_dumps, utc_now
from .email_assets import get_asset
from .rich_email import blocks_from_template, normalize_blocks
from .template_variables import (mapped_blocks, mappings_complete, render_mapped_template,
                                 stored_or_inferred_mappings, supported_field_options)
from .template_import import default_template_name, import_template_content
from .email_connector import (AccountEmailRouter, ConnectionValidationError, EmailConnectorError,
                               EmailProviderRegistry, is_user_supported_email_provider, resolve_reply_sync_readiness)
from .google_oauth import GOOGLE_OAUTH_CONFIGURATION_MESSAGE, GoogleOAuthClient, GoogleOAuthError, LoopbackOAuthListener
from .factory import create_engine
from .geography import (COUNTRY_REGISTRY, client_selector_data, code_for_name, hierarchy_paths,
                        metadata_for_code, normalize_country_code, normalize_locations)
from .models import CampaignConfig, InboundMessage, Lead
from .states import CampaignState
from .tracking_server import serve_tracking
from .reply_monitor import BackgroundReplyMonitor
from .reply import REPLY_CATEGORIES, canonical_reply_category, reply_category_label
from .workflow import CampaignEngine
from .production import ProductionSafetyError, public_https_url
from .tracking_gateway import TrackingGatewayClient


@dataclass
class WebResponse:
    status: int = 200
    body: str = ""
    headers: dict[str, str] | None = None


# Keep Home and Guide aligned around one ordinary-user workflow. Technical
# implementation details stay in their own pages, not in these labels.
ORDINARY_USER_WORKFLOW: tuple[tuple[str, str], ...] = (
    ("Connect Gmail", "/settings"),
    ("Create Campaign", "/campaigns/new"),
    ("Get Leads", "/leads"),
    ("Choose Template", "/templates"),
    ("Review", "/campaigns"),
    ("Send Test", "/campaigns"),
    ("Send Campaign", "/campaigns"),
    ("Handle Replies", "/replies"),
)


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


def _retention_policy_copy() -> str:
    """Describe the configured soft-delete policy without inventing a duration."""
    days = trash_retention_days()
    if days == 30:
        return "Items are automatically permanently deleted 30 days after deletion."
    return f"Items are automatically permanently deleted after the current {days}-day retention period."


def _trash_retention_metadata(removed_at: str | None, purge_at: str | None) -> tuple[str, int]:
    """Return a stable, display-safe retention deadline and remaining days.

    Legacy soft-deleted records may predate the lifecycle migration and therefore
    have no ``purge_at`` yet. The UI derives the same deadline as the workflow so
    it never presents those records as restorable indefinitely.
    """
    def parse(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return result if result.tzinfo else result.replace(tzinfo=UTC)
        except ValueError:
            return None

    removed = parse(removed_at) or datetime.now(UTC)
    deadline = parse(purge_at) or (removed + timedelta(days=trash_retention_days()))
    # Keep the user-facing copy concise and timezone-independent while the
    # underlying workflow retains the precise timestamp for enforcement.
    remaining = max(0, (deadline - datetime.now(UTC)).days)
    return deadline.date().isoformat(), remaining


def _geography_selector_script(payload: dict[str, Any], *, initial_selected: list[dict[str, Any]] | None = None) -> str:
    """Offline, reversible hierarchy selector; the server verifies submissions."""
    selector_data = {**payload, "initial_selected": initial_selected or []}
    data = json.dumps(selector_data, ensure_ascii=False).replace("</", "<\\/")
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
  const navigator = document.getElementById('location_navigator');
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
  let selected = Array.isArray(data.initial_selected) ? data.initial_selected.slice() : [];
  // This is deliberately independent from `selected`: browsing must never
  // alter the scopes that will be submitted with the campaign.
  let browseParentId = '';
  let activeCountryCode = country.value || '';
  let pendingReplacement = null;
  const selectedScope = () => scopeInputs.find(input => input.checked)?.value || 'selected_regions';
  // Keeps persisted Country coverage distinct from temporarily opening the
  // explorer. A user can browse sub-areas without implicitly narrowing scope.
  let entireCountrySelected = selectedScope() === 'entire_country';
  const campaignScope = () => entireCountrySelected ? 'entire_country' : 'selected_regions';
  const normal = value => String(value || '').trim().toLocaleLowerCase();
  const typeLabel = item => item.type || item.level || 'Location';
  const pathLabel = item => (item.hierarchy || [item.display_name || item.name]).join(' › ');
  const byId = id => data.locations.find(item => item.id === id);
  const childrenOf = id => data.locations.filter(item => item.parent_id === id);
  const descendantsOf = (item, parentId) => {
    let cursor = item;
    while (cursor?.parent_id) { if (cursor.parent_id === parentId) return true; cursor = byId(cursor.parent_id); }
    return false;
  };
  const ancestorChain = item => {
    const chain = [];
    let cursor = item;
    while (cursor) { chain.unshift(cursor); cursor = byId(cursor.parent_id); }
    return chain;
  };
  const coveredBy = item => selected.find(chosen => chosen.verified && (chosen.id === item.id || descendantsOf(item, chosen.id)));
  const descendantsSelected = item => selected.filter(chosen => chosen.verified && descendantsOf(chosen, item.id));
  const setScope = value => scopeInputs.forEach(input => { input.checked = input.value === value; });
  const actionButton = (label, handler, className = '') => {
    const button = document.createElement('button'); button.type = 'button'; button.textContent = label;
    if (className) button.className = className;
    button.addEventListener('click', handler);
    return button;
  };
  const removeScope = id => { selected = selected.filter(item => item.id !== id); pendingReplacement = null; renderAll(); };
  const removeEntireCountryScope = () => { entireCountrySelected = false; setScope('selected_regions'); pendingReplacement = null; renderAll(); };
  const confirmReplacement = pending => { pendingReplacement = pending; renderResults(); };
  const applyReplacement = () => {
    const pending = pendingReplacement;
    if (!pending) return;
    if (pending.kind === 'country-to-area') { entireCountrySelected = false; setScope('selected_regions'); }
    if (pending.kind === 'areas-to-country') { selected = []; entireCountrySelected = true; setScope('entire_country'); }
    if (pending.kind === 'parent-to-child') selected = selected.filter(chosen => chosen.id !== pending.parent.id);
    if (pending.kind === 'children-to-parent') selected = selected.filter(chosen => !descendantsOf(chosen, pending.parent.id));
    if (pending.item && !selected.some(chosen => chosen.id === pending.item.id)) selected.push(pending.item);
    pendingReplacement = null;
    query.value = '';
    renderAll();
  };
  const requestAddScope = item => {
    // Legacy implicit behavior was: selected = selected.filter(chosen => !chosen.verified || !descendantsOf(chosen, item.id))
    // The reversible UI now asks for explicit confirmation before that replacement.
    if (selected.some(chosen => chosen.id === item.id)) return;
    if (!item.verified) { selected.push(item); query.value = ''; return renderAll(); }
    if (campaignScope() === 'entire_country') {
      return confirmReplacement({kind: 'country-to-area', item, countryName: data.countries[country.value]?.name || 'Country'});
    }
    const covering = coveredBy(item);
    if (covering) return confirmReplacement({kind: 'parent-to-child', parent: covering, item});
    const children = descendantsSelected(item);
    if (children.length) return confirmReplacement({kind: 'children-to-parent', parent: item, children, item});
    selected.push(item); query.value = ''; renderAll();
  };
  const requestEntireCountry = () => {
    if (campaignScope() === 'entire_country') return;
    if (selected.length) return confirmReplacement({kind: 'areas-to-country', countryName: data.countries[country.value]?.name || 'Country', children: selected.slice()});
    entireCountrySelected = true; setScope('entire_country'); renderAll();
  };
  const replacementMessage = pending => {
    if (pending.kind === 'country-to-area') return `Entire ${pending.countryName} is currently selected. Selecting specific areas will replace Entire ${pending.countryName} with your selected sub-areas.`;
    if (pending.kind === 'areas-to-country') return `Selecting Entire ${pending.countryName} will replace the specific areas currently selected within ${pending.countryName}.`;
    if (pending.kind === 'parent-to-child') return `Entire ${pending.parent.display_name || pending.parent.name} is currently selected. Selecting specific areas will replace Entire ${pending.parent.display_name || pending.parent.name} with your selected sub-areas.`;
    return `Selecting Entire ${pending.parent.display_name || pending.parent.name} will replace the specific areas currently selected within ${pending.parent.display_name || pending.parent.name}.`;
  };
  const renderSelected = () => {
    selectedBox.replaceChildren();
    const meta = data.countries[country.value];
    if (campaignScope() === 'entire_country') {
      const card = document.createElement('div'); card.className = 'location-chip';
      const text = document.createElement('b'); text.textContent = `Entire ${meta?.name || 'Country'}`; card.append(text);
      const coverage = document.createElement('small'); coverage.className = 'muted'; coverage.textContent = 'Coverage: Entire Country'; card.append(coverage);
      const actions = document.createElement('div');
      actions.append(actionButton('Change', () => { browseParentId = ''; query.value = ''; pendingReplacement = null; renderResults(); }, 'secondary'));
      actions.append(actionButton('Remove', removeEntireCountryScope, 'secondary'));
      card.append(actions); selectedBox.append(card);
    } else if (!selected.length) {
      const empty = document.createElement('p'); empty.className = 'muted'; empty.textContent = 'None — select at least one research area, or choose Use Entire Country.'; selectedBox.append(empty);
    }
    selected.forEach(item => {
      const card = document.createElement('div'); card.className = 'location-chip' + (!item.verified ? ' unverified' : '');
      const text = document.createElement('b'); text.textContent = pathLabel(item); card.append(text);
      const coverage = document.createElement('small'); coverage.className = 'muted'; coverage.textContent = item.verified ? `Coverage: Entire selected area — Entire ${item.display_name || item.name}` : 'Coverage: Unverified custom area'; card.append(coverage);
      const actions = document.createElement('div');
      const change = actionButton('Change', () => { browseParentId = item.verified ? item.id : ''; query.value = ''; pendingReplacement = null; renderResults(); }, 'secondary');
      const remove = actionButton('Remove', () => removeScope(item.id), 'secondary');
      actions.append(change, remove); card.append(actions); selectedBox.append(card);
    });
    selectedHidden.value = JSON.stringify(selected);
    legacyRegions.value = JSON.stringify(selected.filter(item => item.level === 'admin_level_1').map(item => item.name));
    legacyCities.value = JSON.stringify(selected.filter(item => item.level === 'city').map(item => item.name));
    summary.textContent = campaignScope() === 'entire_country'
      ? `Entire ${meta?.name || 'Country'}: no location restriction.`
      : (selected.length ? `Specific locations only. Coverage: Entire selected area for each of ${selected.length} selected scope${selected.length === 1 ? '' : 's'}.` : 'INCOMPLETE: Select at least one research area, or choose Use Entire Country.');
  };
  const renderNavigator = () => {
    navigator.replaceChildren();
    const code = country.value, meta = data.countries[code];
    if (!code) return;
    const crumb = (label, handler, current = false) => {
      const button = actionButton(label, handler, 'secondary'); button.className += ' geography-crumb' + (current ? ' current' : ''); return button;
    };
    navigator.append(crumb(meta?.name || code, () => { browseParentId = ''; query.value = ''; pendingReplacement = null; renderResults(); }, !browseParentId));
    const current = byId(browseParentId);
    if (current) {
      ancestorChain(current).forEach(item => { navigator.append(document.createTextNode(' › ')); navigator.append(crumb(item.display_name || item.name, () => { browseParentId = item.id; query.value = ''; pendingReplacement = null; renderResults(); }, item.id === current.id)); });
      const backTo = current.parent_id?.startsWith('country:') ? '' : (current.parent_id || '');
      navigator.append(actionButton(`← Back to ${current.parent_name || meta?.name || 'Country'}`, () => { browseParentId = backTo; query.value = ''; pendingReplacement = null; renderResults(); }, 'secondary'));
      const selectedCurrent = selected.find(item => item.id === current.id);
      const currentActions = document.createElement('div'); currentActions.className = 'location-current-actions';
      if (selectedCurrent) {
        const status = document.createElement('span'); status.className = 'muted'; status.textContent = `✓ Entire ${selectedCurrent.display_name || selectedCurrent.name} currently selected`; currentActions.append(status);
        currentActions.append(actionButton(`Keep Entire ${selectedCurrent.display_name || selectedCurrent.name}`, () => {}, 'secondary'));
        if (childrenOf(current.id).length) currentActions.append(actionButton('Explore Sub-areas →', () => { query.value = ''; renderResults(); }, 'secondary'));
        currentActions.append(actionButton('Remove Selection', () => removeScope(current.id), 'secondary'));
      } else {
        currentActions.append(actionButton(childrenOf(current.id).length ? `Use Entire ${current.display_name || current.name}` : 'Use This Area', () => requestAddScope(current)));
        if (childrenOf(current.id).length) currentActions.append(actionButton('Explore Sub-areas →', () => { query.value = ''; renderResults(); }, 'secondary'));
      }
      navigator.append(currentActions);
    } else if (campaignScope() === 'entire_country') {
      const currentActions = document.createElement('div'); currentActions.className = 'location-current-actions';
      const status = document.createElement('span'); status.className = 'muted'; status.textContent = `✓ Entire ${meta?.name || 'Country'} currently selected`; currentActions.append(status);
      currentActions.append(actionButton('Keep Entire Country', () => {}, 'secondary'));
      currentActions.append(actionButton('Remove Selection', removeEntireCountryScope, 'secondary'));
      navigator.append(currentActions);
    } else {
      navigator.append(actionButton(`Use Entire ${meta?.name || 'Country'}`, requestEntireCountry, 'secondary'));
    }
  };
  const renderReplacement = () => {
    if (!pendingReplacement) return;
    const box = document.createElement('div'); box.className = 'location-replacement';
    const message = document.createElement('b'); message.textContent = replacementMessage(pendingReplacement); box.append(message);
    const affected = pendingReplacement.children || (pendingReplacement.parent ? [pendingReplacement.parent] : []);
    if (affected.length) { const list = document.createElement('p'); list.className = 'muted'; list.textContent = `Affected scopes: ${affected.map(pathLabel).join(' · ')}`; box.append(list); }
    const confirmLabel = pendingReplacement.kind === 'children-to-parent' || pendingReplacement.kind === 'areas-to-country' ? `Use Entire ${pendingReplacement.parent?.display_name || pendingReplacement.parent?.name || pendingReplacement.countryName}` : 'Continue';
    box.append(actionButton(confirmLabel, applyReplacement), actionButton('Cancel', () => { if (pendingReplacement?.kind === 'country-to-area') setScope('entire_country'); pendingReplacement = null; renderResults(); }, 'secondary'));
    results.append(box);
  };
  const renderResults = () => {
    results.replaceChildren();
    const code = country.value, text = normal(query.value), browseParent = byId(browseParentId);
    renderNavigator();
    if (!code) { hint.textContent = 'Select a country first.'; return; }
    const meta = data.countries[code]; searchLabel.firstChild.textContent = `Search ${meta?.admin_level_1_label || 'Locations'}`;
    let candidates = data.locations.filter(item => item.country_code === code);
    const matchesText = items => text ? items.filter(item => normal(item.name).includes(text) || (item.aliases || []).some(alias => normal(alias).includes(text))) : items;
    if (browseParent) {
      const branch = candidates.filter(item => item.parent_id === browseParent.id || descendantsOf(item, browseParent.id));
      candidates = text ? matchesText(branch) : branch.filter(item => item.parent_id === browseParent.id);
    } else candidates = text ? matchesText(candidates) : candidates.filter(item => item.parent_id === `country:${code}`);
    candidates = matchesText(candidates).slice(0, 20);
    hint.textContent = browseParent ? `Exploring ${pathLabel(browseParent)}. Selection and navigation are separate.` : (meta?.level1_status === 'LEVEL1_DATA_MISSING' ? 'Regional data is not available yet. You can add a custom area.' : 'Use any verified result as the final scope, or explore its sub-areas.');
    renderReplacement();
    candidates.forEach(item => {
      const card = document.createElement('div'); card.className = 'location-result';
      const title = document.createElement('b'); title.textContent = item.display_name || item.name; card.append(title);
      const detail = document.createElement('span'); detail.textContent = `${typeLabel(item)} · ${pathLabel(item)}`; card.append(detail);
      const actions = document.createElement('div'); actions.className = 'location-actions';
      const hasChildren = childrenOf(item.id).length > 0, covering = coveredBy(item), exact = selected.some(chosen => chosen.id === item.id);
      if (exact) { const active = document.createElement('span'); active.className = 'muted'; active.textContent = `✓ Entire ${item.display_name || item.name} currently selected`; actions.append(active); }
      else if (covering) { const covered = document.createElement('span'); covered.className = 'muted'; covered.textContent = `Covered by ${covering.display_name || covering.name}`; actions.append(covered); actions.append(actionButton(`Select ${item.display_name || item.name} instead`, () => requestAddScope(item), 'secondary')); }
      else actions.append(actionButton(hasChildren ? `Use Entire ${item.display_name || item.name}` : 'Use This Area', () => requestAddScope(item)));
      if (hasChildren) actions.append(actionButton('Explore Sub-areas →', () => { browseParentId = item.id; query.value = ''; pendingReplacement = null; renderResults(); }, 'secondary'));
      card.append(actions); results.append(card);
    });
    if (text && !candidates.length) { const notice = document.createElement('p'); notice.className = 'muted'; notice.textContent = 'No verified matching location in this country.'; results.append(notice); }
  };
  const renderAll = () => { renderSelected(); renderResults(); };
  const refreshCountry = () => {
    const previous = activeCountryCode, requested = country.value || '';
    // Campaigns remain single-country.  Once an explicit scope exists, changing
    // the country cannot silently discard that scope or reinterpret it as a
    // scope for the newly chosen country.
    if (previous && requested && previous !== requested && (selected.length || entireCountrySelected)) {
      country.value = previous;
      countryName.value = data.countries[previous]?.name || '';
      hint.textContent = 'Remove or replace the current Country scope before changing Country.';
      return renderAll();
    }
    activeCountryCode = requested;
    countryName.value = data.countries[activeCountryCode]?.name || '';
    browseParentId = ''; pendingReplacement = null;
    renderAll();
  };
  const refreshScope = () => { group.hidden = selectedScope() === 'entire_country'; renderAll(); };
  country.addEventListener('change', refreshCountry); query.addEventListener('input', renderResults);
  scopeInputs.forEach(input => input.addEventListener('change', () => {
    if (!input.checked) return;
    if (input.value === 'selected_regions' && entireCountrySelected) {
      // Keep the persisted scope honest while letting the user browse for the
      // specific area that will explicitly replace it.
      setScope('entire_country'); group.hidden = false; renderAll();
      hint.textContent = 'Entire Country remains selected. Choose a specific area to replace it, or remove the selection.';
      return;
    }
    if (input.value === 'entire_country' && selected.length) { setScope('selected_regions'); return confirmReplacement({kind: 'areas-to-country', countryName: data.countries[country.value]?.name || 'Country', children: selected.slice()}); }
    entireCountrySelected = input.value === 'entire_country';
    refreshScope();
  }));
  // Legacy implicit behavior remains rejected at submit time when Select Areas is empty.
  // Compatibility string retained: country.closest('form')?.addEventListener('submit', () => setScope(campaignScope()));
  country.closest('form')?.addEventListener('submit', event => {
    if (campaignScope() === 'selected_regions' && !selected.length) {
      event.preventDefault();
      hint.textContent = 'Select at least one research area, or choose Use Entire Country.';
      selectedBox.scrollIntoView({block: 'center'});
      return;
    }
    setScope(campaignScope());
  });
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
    requestAddScope({id, name, display_name:name, country_code:code, level:'custom_area', type:'CUSTOM_AREA', parent_id:`country:${code}`, parent_name:data.countries[code]?.name || code, external_code:'', aliases:[], verified:false, user_defined:true, status:'UNVERIFIED_LOCATION', hierarchy:[data.countries[code]?.name || code, name]});
    customInput.value = ''; customConfirm.checked = false; customGroup.hidden = true;
  });
  refreshCountry(); refreshScope();
})();
</script>"""


class BackgroundResearchWorker:
    """Durable local worker for browser-triggered Agent research.

    The queue itself lives in ``research_jobs``.  Each task opens a fresh SQLite
    connection, so closing a browser never owns the work and an interrupted
    process can safely retry the additive, deduplicating workflow on next start.
    """

    JOB_TYPES = ("AGENT_DISCOVERY", "AGENT_ENRICHMENT", "WEB_RESEARCH")

    def __init__(self, database_path: str, engine_factory: Callable[[Database], CampaignEngine]) -> None:
        self.database_path = database_path
        self.engine_factory = engine_factory
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, name="outreach-research-worker", daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=2)

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """Testing/diagnostic helper; production UI reads durable job history."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            db = Database(self.database_path)
            try:
                row = db.fetchone("SELECT COUNT(*) AS n FROM research_jobs WHERE status IN ('QUEUED','RUNNING') AND job_type IN ('AGENT_DISCOVERY','AGENT_ENRICHMENT','WEB_RESEARCH')")
                if int(row["n"] or 0) == 0:
                    return True
            finally:
                db.close()
            time.sleep(0.02)
        return False

    def _claim_next(self) -> dict[str, Any] | None:
        db = Database(self.database_path)
        try:
            placeholders = ",".join("?" for _ in self.JOB_TYPES)
            row = db.fetchone(
                f"SELECT * FROM research_jobs WHERE status='QUEUED' AND job_type IN ({placeholders}) ORDER BY started_at,id LIMIT 1",
                self.JOB_TYPES,
            )
            if not row:
                return None
            claimed = db.execute("UPDATE research_jobs SET status='RUNNING',error=NULL WHERE id=? AND status='QUEUED'", (row["id"],))
            return dict(row) if claimed.rowcount == 1 else None
        finally:
            db.close()

    def _run_job(self, job: dict[str, Any]) -> None:
        db = Database(self.database_path)
        try:
            engine = self.engine_factory(db)
            details = _json(job.get("details_json"), {}) or {}
            if job["job_type"] == "AGENT_DISCOVERY":
                engine.discover(job["campaign_id"], job_id=job["id"])
            elif job["job_type"] == "WEB_RESEARCH":
                engine.automatic_web_research(job["campaign_id"], job_id=job["id"])
            else:
                selected = details.get("selected_company_ids") or None
                engine.enrich_imported_research(job["campaign_id"], selected, job_id=job["id"])
        except Exception as exc:
            # Core workflow methods normally persist their own terminal state.
            # This guard covers setup/factory failures before a workflow starts.
            db.execute(
                "UPDATE research_jobs SET status='FAILED',finished_at=?,error=? WHERE id=? AND status='RUNNING'",
                (utc_now(), str(exc), job["id"]),
            )
        finally:
            db.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._claim_next()
                if job:
                    self._run_job(job)
                    continue
            except Exception:
                # A concurrent SQLite writer may briefly hold a schema/lock
                # during startup.  Keep the durable queue alive and retry;
                # never lose a queued job because a worker poll raced a write.
                self._wake.wait(0.25)
                self._wake.clear()
                continue
            self._wake.wait(0.25)
            self._wake.clear()


class LocalWebApp:
    """Route dispatcher. Tests call ``handle`` directly; no socket is needed."""

    def __init__(self, db: Database, *, engine: CampaignEngine | None = None, credential_store: CredentialStore | None = None, registry: EmailProviderRegistry | None = None, google_oauth: GoogleOAuthClient | None = None, google_oauth_listener_factory: Callable[[Callable[[dict[str, str]], WebResponse]], LoopbackOAuthListener] | None = None) -> None:
        self.db = db
        self.registry = registry or EmailProviderRegistry()
        self.credentials = credential_store or default_credential_store()
        self.google_oauth = google_oauth or GoogleOAuthClient()
        # Injection keeps socket-free unit tests hermetic. Packaged/local runs
        # always use the actual ephemeral loopback listener.
        self._google_oauth_listener_factory = google_oauth_listener_factory or (lambda callback: LoopbackOAuthListener(callback))
        self._google_oauth_listeners: dict[str, LoopbackOAuthListener] = {}
        self._google_oauth_timeout_timers: dict[str, threading.Timer] = {}
        self._explicit_engine = engine is not None
        self.engine = engine or self._build_web_engine()
        self.engine.email = AccountEmailRouter(db, self.credentials, self.registry, self.google_oauth)
        self.engine.production.email = self.engine.email
        self._apply_tracking_gateway_settings()
        # Startup cleanup makes a local app safe even when it was not running at
        # the retention deadline.  Subsequent requests perform the 24-hour check.
        self.engine.maybe_purge_expired_user_data(force=True)
        # A previous process may have stopped while a provider call was active.
        # Retrying is safe because discovery/upsert and enrichment observations
        # are additive and deduplicated by the existing workflow layer.
        self.engine.resume_incomplete_research_jobs()
        self.research_worker: BackgroundResearchWorker | None = None
        if self._has_pending_research_jobs():
            self._ensure_research_worker()

    def _has_pending_research_jobs(self) -> bool:
        row = self.db.fetchone("SELECT COUNT(*) AS n FROM research_jobs WHERE status IN ('QUEUED','RUNNING') AND job_type IN ('AGENT_DISCOVERY','AGENT_ENRICHMENT','WEB_RESEARCH')")
        return bool(int(row["n"] or 0))

    def _ensure_research_worker(self) -> BackgroundResearchWorker:
        if self.research_worker is None:
            self.research_worker = BackgroundResearchWorker(str(self.db.path), self._build_research_worker_engine)
        return self.research_worker

    def close(self) -> None:
        for listener in list(self._google_oauth_listeners.values()):
            listener.close()
        self._google_oauth_listeners.clear()
        for timer in list(self._google_oauth_timeout_timers.values()):
            timer.cancel()
        self._google_oauth_timeout_timers.clear()
        if self.research_worker is not None:
            self.research_worker.close()
            self.research_worker = None

    def _build_reply_monitor_engine(self, worker_db: Database) -> CampaignEngine:
        """Create an isolated engine for the production-only monitor thread."""
        if not self._explicit_engine:
            engine = self._build_web_engine(worker_db)
        else:
            engine = CampaignEngine(
                worker_db,
                search=self.engine.search,
                research=self.engine.research,
                notifications=self.engine.notifications,
                classifier=self.engine.classifier,
            )
        engine.email = AccountEmailRouter(worker_db, self.credentials, self.registry, self.google_oauth)
        engine.production.email = engine.email
        engine.production.gateway = self._tracking_gateway_client(worker_db)
        return engine

    def _build_research_worker_engine(self, worker_db: Database) -> CampaignEngine:
        if not self._explicit_engine:
            return self._build_web_engine(worker_db)
        # Explicit engines are used by local tests/demo embedding.  The worker
        # owns a separate Database connection, while reusing only the injected
        # provider abstractions needed for discovery and enrichment.
        return CampaignEngine(
            worker_db,
            search=self.engine.search,
            research=self.engine.research,
            notifications=self.engine.notifications,
            classifier=self.engine.classifier,
            web_search=self.engine.web_search,
            web_fetcher=self.engine.web_fetcher,
        )

    def _tracking_gateway_client(self, db: Database | None = None) -> TrackingGatewayClient:
        database = db or self.db
        disabled_row = database.fetchone("SELECT value_json FROM app_settings WHERE key='tracking_gateway_disabled'")
        if disabled_row and bool(_json(disabled_row["value_json"], False)):
            # An explicit Disconnect must win over deployment-level defaults.
            # This keeps a user-cleared local configuration from silently
            # reconnecting to an environment-provided gateway.
            return TrackingGatewayClient("", "")
        url_row = database.fetchone("SELECT value_json FROM app_settings WHERE key='tracking_gateway_url'")
        url_value = _json(url_row["value_json"], {}) if url_row else {}
        configured_url = str(url_value.get("url", "") if isinstance(url_value, dict) else url_value or "").strip().rstrip("/")
        ref_row = database.fetchone("SELECT value_json FROM app_settings WHERE key='tracking_gateway_credential_reference'")
        ref_value = _json(ref_row["value_json"], {}) if ref_row else {}
        reference = str(ref_value.get("reference", "") if isinstance(ref_value, dict) else ref_value or "")
        key = ""
        if reference:
            try:
                key = self.credentials.get(reference)
            except CredentialStoreError:
                # A stale Keychain reference must leave production tracking
                # unconfigured rather than silently using a plaintext fallback.
                key = ""
        if not configured_url:
            configured_url = tracking_gateway_url()
        if not key and not reference:
            key = tracking_gateway_api_key()
        return TrackingGatewayClient(configured_url, key)

    def _apply_tracking_gateway_settings(self) -> None:
        self.engine.production.gateway = self._tracking_gateway_client()

    def _build_web_engine(self, db: Database | None = None) -> CampaignEngine:
        database = db or self.db
        mode_row = database.fetchone("SELECT value_json FROM app_settings WHERE key='ai_provider_mode'")
        mode = _json(mode_row["value_json"], "none") if mode_row else "none"
        settings = replace(ProviderSettings.from_env(), provider_mode=mode if mode in {"none", "fake", "openai"} else "none")
        ref_row = database.fetchone("SELECT value_json FROM app_settings WHERE key='ai_provider_credential_reference'")
        ref = _json(ref_row["value_json"], "") if ref_row else ""
        api_key = None
        if settings.provider_mode == "openai" and ref:
            try:
                api_key = self.credentials.get(str(ref))
            except CredentialStoreError:
                settings = replace(settings, provider_mode="none")
        engine = create_engine(database, settings=settings, openai_api_key=api_key)
        # Legacy search-provider credentials intentionally remain in secure
        # storage for historical compatibility, but this product version never
        # activates them in the ordinary web app. Lead research is external;
        # users import CSV/XLSX results or add a lead manually.
        return engine

    def _reload_web_engine(self) -> None:
        self.engine = self._build_web_engine()
        self.engine.email = AccountEmailRouter(self.db, self.credentials, self.registry, self.google_oauth)
        self.engine.production.email = self.engine.email
        self._apply_tracking_gateway_settings()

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
        return [response.body if isinstance(response.body, bytes) else response.body.encode("utf-8")]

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
            # The app can run for days without a scheduler.  Check the persisted
            # cleanup timestamp on normal traffic; the engine performs work at most
            # once per 24 hours and is safe to repeat.
            self.engine.maybe_purge_expired_user_data()
            parsed = urlparse(target)
            path = parsed.path.rstrip("/") or "/"
            query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
            try:
                if method == "GET":
                    return self._get(path, query)
                if method == "POST":
                    return self._post(path, form or {}, files or {})
                return self.error(405, "This local app accepts only GET and POST requests.")
            except (ValueError, KeyError, EmailConnectorError, CredentialStoreError, ProductionSafetyError) as exc:
                if path == "/templates/assets":
                    return self.json_response({"error": redact_error(exc)}, status=400)
                if isinstance(exc, ConnectionValidationError) and path.startswith("/settings/email-accounts"):
                    page = self.page("Settings", self.settings_page(email_diagnostics=exc.diagnostics))
                    page.status = 400
                    return page
                if path.startswith("/settings/websites") or path.startswith("/settings/email-assets"):
                    # Legacy POST paths are retained for compatibility, but
                    # their ordinary UI home is Templates → Advanced.
                    page = self.page(
                        "Templates",
                        f'<div class="danger" role="alert">{_e(redact_error(exc))}</div>' + self.templates_page(),
                    )
                    page.status = 400
                    return page
                return self.error(400, redact_error(exc))
            except Exception:
                # Never expose SQL, local paths, credentials, or tracebacks.
                return self.error(500, "The request could not be completed. No email or production send was attempted.")

    def _get(self, path: str, query: dict[str, str]) -> WebResponse:
            notice = self.notice(query)
            if path == "/healthz":
                # A minimal, non-sensitive readiness check for platform health probes.
                # It validates that the app can read its SQLite connection without
                # exposing database paths, configuration, or credentials publicly.
                self.db.fetchone("SELECT 1")
                return self.json_response({"ok": True})
            if path == "/research-template.csv":
                columns = (
                    "Company Name", "Website", "Country", "Region / City", "Contact Name",
                    "Contact Role", "Email", "Source URL", "Notes",
                )
                body = (",".join(columns) + "\r\n").encode("utf-8")
                return WebResponse(200, body, {
                    "Content-Type": "text/csv; charset=utf-8",
                    "Content-Disposition": 'attachment; filename="outreach-research-results-template.csv"',
                    "Cache-Control": "private, no-store",
                })
            if path.startswith("/email-assets/"):
                asset_id = path.split("/")[-1]
                asset = get_asset(self.db, asset_id, include_deleted=False)
                if not asset or not asset["path"].is_file():
                    return self.error(404, "Email Asset not found.")
                return WebResponse(200, asset["path"].read_bytes(), {"Content-Type": asset["mime_type"], "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
            # A historical Draft may safely preview an image that is in Recently
            # Deleted, but never an arbitrary deleted Asset.  The engine verifies
            # the exact campaign/draft/snapshot/SHA-256 binding before serving it.
            bits = path.split("/")
            if len(bits) == 7 and bits[1] == "campaigns" and bits[3] == "drafts" and bits[5] == "assets":
                campaign_id, draft_id, asset_id = bits[2], bits[4], bits[6]
                asset = self.engine.draft_snapshot_asset(campaign_id, draft_id, asset_id)
                if not asset:
                    return self.error(404, "Draft Email Asset not found.")
                return WebResponse(200, asset["path"].read_bytes(), {"Content-Type": asset["mime_type"], "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
            if path == "/settings/email-accounts/google/callback":
                return self.complete_google_oauth(query)
            if path.startswith("/settings/websites/") and path.endswith("/delete"):
                website_id = path.split("/")[3]
                return self.page("Templates", notice + self.templates_page(query.get("search", ""), website_delete_id=website_id))
            if path.startswith("/settings/test-recipients/") and path.endswith("/verify"):
                recipient_id = path.split("/")[3]
                token = query.get("token", "")
                if not token:
                    raise ValueError("Verification link is incomplete.")
                self.engine.verify_test_recipient(recipient_id, token)
                return self.settings_redirect("Test Recipient verified. It can now receive restricted Test emails.", "test-recipients")
            if path == "/templates/import/cancel":
                self.engine.discard_template_import(query.get("session", ""))
                return self.redirect("/templates?notice=Import+cancelled.+No+reusable+Template+was+saved")
            if path == "/templates/new":
                return self.page("Create Template", notice + self.template_editor_page())
            if path == "/templates/import":
                self.engine.cleanup_expired_template_imports()
                return self.page("Upload Template", notice + self.template_import_page())
            if path.startswith("/templates/"):
                template_bits = path.split("/")
                if len(template_bits) == 4 and template_bits[3] == "edit":
                    return self.page("Edit Template", notice + self.template_editor_page(template_bits[2]))
                if len(template_bits) == 4 and template_bits[3] == "preview":
                    return self.page("Preview Template", notice + self.template_preview_page(template_bits[2]))
            pages = {
                "/": ("Home", self.dashboard), "/campaigns": ("Campaigns", self.campaigns),
                "/campaigns/new": ("Create Campaign", self.campaign_form),
                "/settings": ("Settings", self.settings_page),
                # Retain the historical route for compatibility, but keep this
                # as an Advanced view rather than a third primary workflow.
                "/human-review": ("Advanced Human Review", self.human_review_page),
                "/guide": ("Guide", self.guide),
                "/guide/research": ("How to Research Leads", self.research_guide),
            }
            if path == "/replies/exclusions/export":
                return self.reply_exclusion_export(query)
            if path.startswith("/replies/") and path.count("/") == 2:
                inbound_id = path.split("/")[2]
                return self.page("Reply", notice + self.reply_details_page(inbound_id))
            if path == "/replies":
                return self.page("Replies", notice + self.replies_page(query, query.get("sync_results", "")))
            if path == "/templates":
                return self.page("Templates", notice + self.templates_page(query.get("search", "")))
            if path in pages:
                title, render = pages[path]
                return self.page(title, notice + render())
            if path in {"/leads", "/research"}:
                return self.page("Leads", notice + self.leads_page(query.get("campaign", ""), query.get("view", "all")))
            if path == "/analytics":
                return self.page("Analytics", notice + self.analytics_page(query.get("campaign", "")))
            if path == "/api/provider-suggestion":
                return WebResponse(200, json.dumps(self.registry.suggest(query.get("email", "")), ensure_ascii=False), {"Content-Type": "application/json; charset=utf-8"})
            if path.startswith("/campaigns/"):
                bits = path.split("/")
                campaign_id = bits[2]
                if len(bits) > 4 and bits[3] == "templates" and bits[4] == "select":
                    return self.page("Select Campaign Template", notice + self.campaign_template_selector(campaign_id))
                if len(bits) > 5 and bits[3] == "drafts" and bits[5] == "edit":
                    return self.page("Edit Draft", notice + self.draft_edit_page(campaign_id, bits[4]))
                if len(bits) > 3 and bits[3] == "preview":
                    return self.page("Preview Email", notice + self.campaign_preview(campaign_id, query.get("draft_id", "")))
                if len(bits) > 3 and bits[3] == "draft-samples":
                    return self.page("Preview Draft Samples", notice + self.campaign_sample_preview(campaign_id))
                if len(bits) > 4 and bits[3] == "geography" and bits[4] == "edit":
                    return self.page("Edit Campaign Geography", notice + self.campaign_geography_form(campaign_id))
                return self.page("Campaign", notice + self.campaign_detail(campaign_id))
            return self.error(404, "This page does not exist.")

    def _post(self, path: str, form: dict[str, str], files: dict[str, tuple[str, bytes]]) -> WebResponse:
            if path.startswith("/replies/") and path.endswith("/category"):
                inbound_id = path.split("/")[2]
                self.engine.set_reply_category(inbound_id, form.get("category", ""), source="manual")
                return self.redirect(f"/replies/{inbound_id}?" + urlencode({"notice": "Reply category updated."}))
            if path == "/replies/categories":
                display_name = str(form.get("display_name") or "").strip()
                if not display_name:
                    raise ValueError("Category name is required.")
                key = re.sub(r"[^A-Z0-9]+", "_", display_name.upper()).strip("_")
                if key in {"UNSUBSCRIBE", "INVALID_MAILBOX", "NEEDS_REVIEW"}:
                    raise ValueError("Mandatory safety categories are reserved.")
                now = utc_now()
                if self.db.fetchone("SELECT key FROM reply_categories WHERE key=?", (key,)):
                    raise ValueError("A category with this name already exists.")
                action = str(form.get("default_followup_action") or "EXCLUDE_FOLLOWUP")
                behavior = "TEMPORARY_EXCLUSION" if action == "TEMPORARY_EXCLUSION" else "FOLLOWUP_ONLY"
                max_order = self.db.fetchone("SELECT COALESCE(MAX(display_order),100) AS n FROM reply_categories")
                self.db.execute("INSERT INTO reply_categories(key,display_name,description,default_followup_action,exclusion_behavior,temporary_exclusion_days,display_order,is_system,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (key, display_name, form.get("description", ""), action, behavior, int(form.get("temporary_exclusion_days") or 0) or None, int(max_order["n"] or 100) + 1, 0, 1, now, now))
                return self.redirect("/replies?" + urlencode({"notice": "Custom reply category added."}) + "#classification-rules")
            if path.startswith("/replies/categories/") and path.endswith("/edit"):
                key = path.split("/")[3].upper()
                category = self.db.fetchone("SELECT * FROM reply_categories WHERE key=?", (key,))
                if not category:
                    raise ValueError("Reply category is unavailable.")
                display_name = str(form.get("display_name") or "").strip()
                if not display_name:
                    raise ValueError("Category name is required.")
                action = str(form.get("default_followup_action") or category["default_followup_action"])
                if category["is_system"]:
                    # A label may be clearer for the user's business, but the
                    # underlying safety action must remain impossible to weaken.
                    if key == "UNSUBSCRIBE": action, behavior = "GLOBAL_SUPPRESSION", "GLOBAL_SUPPRESSION"
                    elif key == "INVALID_MAILBOX": action, behavior = "EMAIL_INVALIDATION", "EMAIL_INVALIDATION"
                    else: action, behavior = "NEEDS_REVIEW", "FOLLOWUP_ONLY"
                else:
                    behavior = "TEMPORARY_EXCLUSION" if action == "TEMPORARY_EXCLUSION" else "FOLLOWUP_ONLY"
                self.db.execute("UPDATE reply_categories SET display_name=?,description=?,default_followup_action=?,exclusion_behavior=?,temporary_exclusion_days=?,display_order=?,updated_at=? WHERE key=?", (display_name, form.get("description", ""), action, behavior, int(form.get("temporary_exclusion_days") or 0) or None, int(form.get("display_order") or category["display_order"]), utc_now(), key))
                return self.redirect("/replies?" + urlencode({"notice": "Reply category updated."}) + "#classification-rules")
            if path.startswith("/replies/categories/") and path.endswith("/delete"):
                key = path.split("/")[3].upper()
                row = self.db.fetchone("SELECT is_system FROM reply_categories WHERE key=?", (key,))
                if not row or row["is_system"]:
                    raise ValueError("Mandatory safety categories cannot be deleted.")
                self.db.execute("UPDATE reply_categories SET active=0,updated_at=? WHERE key=?", (utc_now(), key))
                return self.redirect("/replies?" + urlencode({"notice": "Custom reply category deleted."}) + "#classification-rules")
            if path == "/replies/rules":
                category_key = str(form.get("category_key") or "").upper()
                if not self.db.fetchone("SELECT key FROM reply_categories WHERE key=? AND active=1", (category_key,)):
                    raise ValueError("Choose an active reply category.")
                match_any, match_all = _csv(form.get("match_any", "")), _csv(form.get("match_all", ""))
                if not match_any and not match_all:
                    raise ValueError("Add at least one Contains any or Contains all phrase.")
                rule_id = f"reply-rule-{uuid.uuid4().hex[:12]}"
                now = utc_now()
                scope = self._reply_scope_from_template_filter(form.get("scope_template") or form.get("scope_outbound_id") or "")
                self.db.execute("INSERT INTO reply_classification_rules(id,category_key,match_any_json,match_all_json,exclude_json,priority,scope_campaign_id,scope_template_id,scope_template_version,scope_outreach_round,is_system,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (rule_id, category_key, json_dumps(match_any), json_dumps(match_all), json_dumps(_csv(form.get("exclude", ""))), int(form.get("priority") or 500), form.get("scope_campaign_id") or None, scope.get("template_id"), scope.get("template_version"), int(form.get("scope_outreach_round") or scope.get("outreach_round") or 0) or None, 0, 1, now, now))
                return self.redirect("/replies?" + urlencode({"notice": "Classification rule added."}) + "#classification-rules")
            if path.startswith("/replies/rules/") and path.endswith("/edit"):
                rule_id = path.split("/")[3]
                rule = self.db.fetchone("SELECT * FROM reply_classification_rules WHERE id=? AND is_system=0", (rule_id,))
                if not rule:
                    raise ValueError("Classification rule is unavailable.")
                category_key = str(form.get("category_key") or rule["category_key"]).upper()
                if not self.db.fetchone("SELECT key FROM reply_categories WHERE key=? AND active=1", (category_key,)):
                    raise ValueError("Choose an active reply category.")
                match_any, match_all = _csv(form.get("match_any", "")), _csv(form.get("match_all", ""))
                if not match_any and not match_all:
                    raise ValueError("Add at least one Contains any or Contains all phrase.")
                scope = self._reply_scope_from_template_filter(form.get("scope_template") or form.get("scope_outbound_id") or "")
                self.db.execute("UPDATE reply_classification_rules SET category_key=?,match_any_json=?,match_all_json=?,exclude_json=?,priority=?,scope_campaign_id=?,scope_template_id=?,scope_template_version=?,scope_outreach_round=?,updated_at=? WHERE id=?", (category_key, json_dumps(match_any), json_dumps(match_all), json_dumps(_csv(form.get("exclude", ""))), int(form.get("priority") or 500), form.get("scope_campaign_id") or None, scope.get("template_id"), scope.get("template_version"), int(form.get("scope_outreach_round") or scope.get("outreach_round") or 0) or None, utc_now(), rule_id))
                return self.redirect("/replies?" + urlencode({"notice": "Classification rule updated. Historical replies were not changed."}) + "#classification-rules")
            if path.startswith("/replies/rules/") and path.endswith("/toggle"):
                rule_id = path.split("/")[3]
                self.db.execute("UPDATE reply_classification_rules SET active=CASE WHEN active=1 THEN 0 ELSE 1 END,updated_at=? WHERE id=? AND is_system=0", (utc_now(), rule_id))
                return self.redirect("/replies?" + urlencode({"notice": "Classification rule status updated."}) + "#classification-rules")
            if path.startswith("/replies/rules/") and path.endswith("/apply"):
                rule_id = path.split("/")[3]
                changed = self.engine.apply_reply_rule_to_matching(rule_id)
                return self.redirect("/replies?" + urlencode({"notice": f"Applied rule to {changed} historical reply record(s). Manual and safety classifications were preserved."}) + "#classification-rules")
            if path.startswith("/replies/rules/") and path.endswith("/delete"):
                rule_id = path.split("/")[3]
                self.db.execute("UPDATE reply_classification_rules SET active=0,updated_at=? WHERE id=? AND is_system=0", (utc_now(), rule_id))
                return self.redirect("/replies?" + urlencode({"notice": "Classification rule deleted."}) + "#classification-rules")
            if path == "/replies/exclusions":
                return self.create_reply_exclusion_set(form)
            if path == "/replies/sync":
                try:
                    result = self.engine.sync_test_replies()
                except (EmailConnectorError, CredentialStoreError, ValueError):
                    return self.redirect("/replies?" + urlencode({
                        "notice": "Reply sync could not connect to Gmail. Gmail could not be checked safely; resolve the connection issue and try Sync Replies Now again. Your sending connection is unaffected.",
                    }))
                if result.get("busy"):
                    return self.redirect("/replies?" + urlencode({"notice": "Reply sync is already running. Please wait for it to finish before trying again."}))
                account_results = list(result.get("account_results") or [])
                complete = [item for item in account_results if item.get("checked_successfully")]
                incomplete = [item for item in account_results if not item.get("checked_successfully")]
                matched = int(result.get("matched", 0))
                if incomplete and not complete:
                    notice = "Reply sync incomplete. No conclusion can be made about new replies until this mailbox is checked successfully."
                elif incomplete:
                    notice = (f"Reply sync completed with a warning. {len(complete)} account{' was' if len(complete) == 1 else 's were'} checked successfully; " f"{len(incomplete)} could not complete. " + (f"{matched} new matching {'reply' if matched == 1 else 'replies'} found from successfully checked accounts." if matched else "No new matching replies found from successfully checked accounts."))
                elif matched:
                    notice = f"Reply sync complete. {matched} new matching {'reply' if matched == 1 else 'replies'} found."
                else:
                    notice = "Reply sync complete. No new matching replies found."
                if not account_results and int(result.get("accounts_checked", 0)) == 0:
                    notice += " No active Gmail account is currently configured for Reply Sync."
                summary = json.dumps(account_results, separators=(",", ":"), ensure_ascii=False)
                return self.redirect("/replies?" + urlencode({"notice": notice, "sync_results": summary}))
            if path == "/settings/email-accounts/google/connect":
                return self.start_google_oauth()
            if path == "/settings/test-recipients":
                recipient_id = self.engine.add_test_recipient(form.get("display_name", ""), form.get("email_address", ""))
                sender_account_id = form.get("sender_account_id", "").strip()
                if sender_account_id:
                    try:
                        self.engine.request_test_recipient_verification(recipient_id, sender_account_id, self._verification_base_url())
                    except ValueError as exc:
                        if str(exc) == "VERIFICATION_RESEND_COOLDOWN":
                            return self.settings_redirect(self._verification_cooldown_notice(recipient_id), "test-recipients")
                        raise
                    return self.settings_redirect(self._verification_sent_notice(recipient_id), "test-recipients")
                return self.settings_redirect("Test Recipient saved. Choose a real Sender Account to send ownership verification.", "test-recipients")
            if path.startswith("/settings/test-recipients/"):
                recipient_id, action = path.split("/")[3:5]
                if action == "send-verification":
                    try:
                        self.engine.request_test_recipient_verification(recipient_id, form.get("sender_account_id", ""), self._verification_base_url())
                    except ValueError as exc:
                        if str(exc) == "VERIFICATION_RESEND_COOLDOWN":
                            return self.settings_redirect(self._verification_cooldown_notice(recipient_id), "test-recipients")
                        raise
                    return self.settings_redirect(self._verification_sent_notice(recipient_id), "test-recipients")
                if action == "disable":
                    self.engine.update_test_recipient(recipient_id, active=False)
                    return self.settings_redirect("Test Recipient disabled.", "test-recipients")
                if action == "delete":
                    self.engine.delete_test_recipient(recipient_id)
                    return self.settings_redirect("Test Recipient moved to Recently Deleted.", "test-recipients")
                if action == "restore":
                    self.engine.restore_test_recipient(recipient_id)
                    return self.settings_redirect("Test Recipient restored. It must be verified again before a real Test send.", "test-recipients")
            if path == "/settings/tracking-gateway":
                self.save_tracking_gateway_setting(form)
                return self.settings_redirect("Tracking Service saved securely.", "tracking-gateway")
            if path == "/settings/tracking-gateway/clear":
                self.clear_tracking_gateway_setting()
                return self.settings_redirect("Tracking Service disconnected and cleared.", "tracking-gateway")
            if path == "/settings/production-pilot":
                enabled = form.get("enabled") == "true"
                self.engine.set_production_pilot(enabled, acknowledged=form.get("confirmation") == "ENABLE PRODUCTION PILOT")
                return self.settings_redirect("Production Pilot enabled." if enabled else "Production Pilot disabled.", "production-pilot")
            if path == "/settings/email-accounts": return self.create_email_account(form)
            if path.startswith("/settings/email-accounts/"):
                account_id, action = path.split("/")[3:5]
                if action in {"test", "test-sending", "retry-reply-sync"}:
                    account = self.engine.email_account(account_id)
                    if not is_user_supported_email_provider(account.get("provider")):
                        raise ValueError("Unsupported email provider in this version. Only Gmail / Google Workspace is currently supported.")
                    # The ordinary Settings buttons use distinct endpoints so a
                    # send-only test can never be mistaken for a Reply Sync
                    # retry.  Keep /test for backwards-compatible local links.
                    if action == "test-sending":
                        result = self.engine.email.test_sending(account_id)
                    elif action == "retry-reply-sync":
                        result = self.engine.email.retry_reply_sync_readiness(account_id)
                    else:
                        result = self.engine.email.test_connection(account_id, form.get("kind", "both"))
                    return self.email_account_redirect(self.connection_notice(result), account_id)
                if action == "edit":
                    self.engine.update_email_account(account_id, name=form.get("name", "").strip() or None)
                    return self.email_account_redirect("Email account updated", account_id)
                if action == "deactivate":
                    self.engine.update_email_account(account_id, active=False)
                    return self.settings_redirect("Email account disabled", "email-accounts")
                if action == "delete":
                    account = self.engine.email_account(account_id)
                    self.engine.delete_email_account(account_id)
                    reference = str(account.get("credential_reference") or "")
                    if reference and not self.db.fetchone("SELECT id FROM email_accounts WHERE credential_reference=? AND id<>? AND deleted_at IS NULL", (reference, account_id)) and not self.db.fetchone("SELECT id FROM notification_channels WHERE credential_reference=? AND deleted_at IS NULL", (reference,)):
                        self.credentials.delete(reference)
                    return self.settings_redirect("Email account moved to Recently Deleted. Any orphaned secure credential was removed.", "email-accounts")
                if action == "restore":
                    self.engine.restore_email_account(account_id)
                    return self.settings_redirect("Email account restored. Reconnect its credential if it was removed.", "email-accounts")
            if path == "/settings/email-assets":
                if "asset" not in files:
                    raise ValueError("Choose an image file to upload.")
                filename, payload = files["asset"]
                self.engine.upload_email_asset(form.get("display_name", "") or filename, filename, payload)
                return self.redirect("/templates?" + urlencode({"notice": "Email Asset uploaded locally."}) + "#advanced-email-assets")
            if path.startswith("/settings/email-assets/"):
                asset_id, action = path.split("/")[3:5]
                if action == "delete":
                    self.engine.delete_email_asset(asset_id)
                    return self.redirect("/templates?" + urlencode({"notice": "Email Asset moved to Recently Deleted."}) + "#advanced-email-assets")
                if action == "restore":
                    self.engine.restore_email_asset(asset_id)
                    return self.redirect("/templates?" + urlencode({"notice": "Email Asset restored."}) + "#advanced-email-assets")
                if action == "rename":
                    self.engine.rename_email_asset(asset_id, form.get("display_name", ""))
                    return self.redirect("/templates?" + urlencode({"notice": "Email Asset renamed."}) + "#advanced-email-assets")
            if path == "/settings/websites":
                self.engine.add_website(form.get("name", "") or form.get("website_url_name", ""), form.get("website_url", "") or form.get("default_url", ""))
                return self.redirect("/templates?" + urlencode({"notice": "Destination website saved."}) + "#advanced-destination-websites")
            if path.startswith("/settings/websites/"):
                website_id, action = path.split("/")[3:5]
                if action == "edit":
                    self.engine.update_website(website_id, name=form.get("name", "").strip(), default_url=form.get("website_url", "").strip())
                    return self.redirect("/templates?" + urlencode({"notice": "Destination website updated."}) + "#advanced-destination-websites")
                if action == "activate":
                    self.engine.update_website(website_id, active=True)
                    return self.redirect("/templates?" + urlencode({"notice": "Destination website activated."}) + "#advanced-destination-websites")
                if action == "deactivate":
                    self.engine.update_website(website_id, active=False)
                    return self.redirect("/templates?" + urlencode({"notice": "Destination website deactivated."}) + "#advanced-destination-websites")
                if action == "delete":
                    self.engine.delete_website(website_id)
                    return self.redirect("/templates?" + urlencode({"notice": "Destination website moved to Recently Deleted; historical history remains readable."}) + "#advanced-destination-websites")
                if action == "restore":
                    self.engine.restore_website(website_id)
                    return self.redirect("/templates?" + urlencode({"notice": "Destination website restored."}) + "#advanced-destination-websites")
            if path == "/settings/ai": return self.save_ai_setting(form)
            if path == "/settings/ai/disconnect": return self.disconnect_ai_setting()
            if path in {"/settings/tavily", "/settings/tavily/disconnect"}:
                return self.settings_redirect(
                    "This legacy setting is unavailable in the product UI. Existing secure credentials were left unchanged.",
                    "settings-overview",
                )
            if path == "/settings/notifications": return self.create_notification(form)
            if path.startswith("/settings/notifications/"):
                channel_id, action = path.split("/")[3:5]
                if action == "deactivate":
                    self.engine.update_notification_channel(channel_id, active=False)
                    return self.settings_redirect("Notification channel deactivated", "notification-channels")
                if action == "delete":
                    self.engine.delete_notification_channel(channel_id)
                    return self.settings_redirect("Notification channel moved to Recently Deleted.", "notification-channels")
                if action == "restore":
                    self.engine.restore_notification_channel(channel_id)
                    return self.settings_redirect("Notification channel restored.", "notification-channels")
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
                if action == "delete":
                    self.engine.delete_no_go_list(list_id)
                    return self.settings_redirect("No-Go list moved to Recently Deleted. Mandatory Do Not Contact records were not changed.", "no-go-lists")
                if action == "restore":
                    self.engine.restore_no_go_list(list_id)
                    return self.settings_redirect("No-Go list restored.", "no-go-lists")
            if path == "/templates/assets":
                if "asset" not in files:
                    return self.json_response({"error": "Choose an image file to upload."}, status=400)
                filename, payload = files["asset"]
                asset = self.engine.upload_email_asset(form.get("display_name", "") or filename, filename, payload)
                return self.json_response({"id": asset["id"], "name": asset["display_name"], "mime": asset["mime_type"], "preview": f"/email-assets/{asset['id']}"})
            if path == "/templates/import":
                self.engine.cleanup_expired_template_imports()
                filename, payload = files.get("import_file", ("", b""))
                parsed = import_template_content(filename, payload, form.get("pasted_content", ""))
                blocks = parsed.get("blocks") or []
                if not blocks:
                    raise ValueError("Import did not contain usable email text or links. Paste content or choose a .docx, .html, or .txt file.")
                session_id = f"import-{uuid.uuid4().hex[:14]}"
                media = parsed.get("media") or []
                asset_ids: list[str] = []
                try:
                    self.db.execute(
                        "INSERT INTO template_import_sessions(id,source_filename,asset_ids_json,created_at,expires_at) VALUES(?,?,?,?,?)",
                        (session_id, filename or "Pasted email", "[]", utc_now(), (datetime.now(UTC) + timedelta(hours=2)).isoformat()),
                    )
                    for media_index, item in enumerate(media):
                        try:
                            asset = self.engine.upload_email_asset(
                                str(Path(str(item.get("filename") or "imported-image")).stem or "Imported image"),
                                str(item.get("filename") or "imported-image.png"),
                                bytes(item.get("payload") or b""),
                                import_session_id=session_id,
                            )
                        except ValueError:
                            parsed.setdefault("warnings", []).append("An embedded image could not be imported because its file type was unsupported. Review before saving.")
                            continue
                        asset_ids.append(str(asset["id"]))
                        for block in blocks:
                            if block.get("type") == "import_image" and int(block.get("media_index", -1)) == media_index:
                                block.update({"type": "image", "asset_id": asset["id"]})
                                block.pop("media_index", None)
                                break
                    blocks = [block for block in blocks if block.get("type") != "import_image"]
                    self.db.execute("UPDATE template_import_sessions SET asset_ids_json=? WHERE id=?", (json.dumps(asset_ids), session_id))
                except Exception:
                    self.engine.discard_template_import(session_id)
                    raise
                detected = {
                    "text": sum(1 for block in blocks if block.get("type") == "text"),
                    "images": sum(1 for block in blocks if block.get("type") == "image"),
                    "links": sum(1 for block in blocks if block.get("type") == "destination_link"),
                }
                return self.page("Review Imported Template", self.template_editor_page(
                    None, draft={
                        "name": form.get("name", "").strip() or default_template_name(filename),
                        "customer_type": form.get("customer_type", ""),
                        "language": form.get("language", "") or "English",
                        "description": form.get("description", ""),
                        "subject": form.get("subject", "") or parsed.get("subject", ""),
                        "rich_content": json.dumps(blocks, ensure_ascii=False),
                        "warnings": parsed.get("warnings") or [],
                        "import_session_id": session_id,
                        "import_asset_ids": json.dumps(asset_ids),
                        "source_filename": filename or "Pasted email",
                        "import_detected": detected,
                    }, imported=True,
                ))
            if path == "/templates":
                rich_content = form.get("rich_content", "")
                import_session_id = form.get("import_session_id", "").strip()
                blocks = normalize_blocks(rich_content) if rich_content else []
                self.engine.add_template(
                    form.get("name", ""), form.get("subject", ""), form.get("body", ""), rich_content=rich_content,
                    customer_type=form.get("customer_type", ""), language=form.get("language", ""), description=form.get("description", ""), variable_mappings=form.get("variable_mappings", ""),
                )
                if import_session_id:
                    self.engine.finalize_template_import(import_session_id, [str(block.get("asset_id")) for block in blocks if block.get("type") == "image"])
                return self.redirect("/templates?notice=Template+saved")
            if path.startswith("/templates/"):
                template_id = path.split("/")[2]
                action = path.split("/")[3] if len(path.split("/")) > 3 else ""
                if action == "edit":
                    self.engine.save_template_edit(
                        template_id, name=form.get("name", ""), customer_type=form.get("customer_type", ""),
                        language=form.get("language", ""), description=form.get("description", ""),
                        subject=form.get("subject", ""), body=form.get("body", ""), rich_content=form.get("rich_content", ""), variable_mappings=form.get("variable_mappings", ""),
                    )
                    if form.get("apply_to_unsent") == "true":
                        latest = self.engine.template(template_id)
                        refreshed = self.engine.apply_template_version_to_unsent_drafts(template_id, latest["version"])
                        notice = f"Template saved and applied to {refreshed['drafts_refreshed']} unsent Draft(s)."
                    else:
                        notice = "New Template version saved. Existing Draft snapshots are unchanged."
                    return self.redirect(f"/templates/{template_id}/edit?" + urlencode({"notice": notice}))
                if action == "versions":
                    self.engine.create_template_version(template_id, form.get("subject", ""), form.get("body", ""), rich_content=form.get("rich_content", ""))
                    return self.redirect(f"/templates/{template_id}/edit?notice=New+template+version+saved")
                if action == "duplicate":
                    copied = self.engine.duplicate_template(template_id)
                    return self.redirect(f"/templates/{copied[0]}/edit?notice=Template+duplicated")
                if action == "archive":
                    self.engine.archive_template(template_id)
                    return self.redirect("/templates?notice=Template+archived")
                if action == "restore-archive":
                    self.engine.restore_archived_template(template_id)
                    return self.redirect("/templates?notice=Template+restored")
                if action == "deactivate":
                    self.engine.deactivate_template(template_id)
                    return self.redirect("/templates?notice=Template+deactivated")
                if action == "delete":
                    self.engine.delete_template(template_id)
                    return self.redirect("/templates?notice=Template+moved+to+Recently+Deleted")
                if action == "restore":
                    self.engine.restore_template(template_id)
                    return self.redirect("/templates?notice=Template+restored")
            if path == "/leads/research":
                self.engine.edit_research(form["campaign_id"], form["company"], field_name=form["field_name"], value=form.get("value", ""), status=form.get("status", "PROVIDED"), source_url=form.get("source_url", ""), note=form.get("note", ""))
                return self.redirect(self._with_anchor("/leads?" + urlencode({"campaign": form["campaign_id"], "notice": "Research fact saved"}), "research-companies"))
            if path == "/activity/clear":
                with self.db.transaction():
                    visible = self.db.fetchall("SELECT id FROM audit_logs WHERE id NOT IN (SELECT audit_log_id FROM activity_feed_visibility)")
                    now = utc_now()
                    for row in visible:
                        self.db.execute("INSERT OR IGNORE INTO activity_feed_visibility(audit_log_id,hidden_at,hidden_reason) VALUES(?,?,?)", (row["id"], now, "Cleared from Recent Activity"))
                return self.redirect(self._with_anchor("/?" + urlencode({"notice": "Recent Activity cleared. Audit and safety history preserved."}), "recent-activity"))
            if path == "/activity/restore-all":
                self.db.execute("DELETE FROM activity_feed_visibility")
                return self.redirect(self._with_anchor("/?" + urlencode({"notice": "Hidden activity restored."}), "recent-activity"))
            if path.startswith("/activity/"):
                bits = path.split("/")
                if len(bits) == 4 and bits[3] in {"hide", "restore"}:
                    try:
                        audit_ids = [int(value) for value in form.get("audit_ids", bits[2]).split(",") if value.strip()]
                    except ValueError:
                        raise ValueError("Activity item not found.")
                    if not audit_ids:
                        raise ValueError("Activity item not found.")
                    if bits[3] == "hide":
                        now = utc_now()
                        with self.db.transaction():
                            for audit_id in audit_ids:
                                self.db.execute("INSERT OR IGNORE INTO activity_feed_visibility(audit_log_id,hidden_at,hidden_reason) VALUES(?,?,?)", (audit_id, now, "Hidden from Recent Activity"))
                        message = "Activity hidden. Audit and safety history preserved."
                    else:
                        with self.db.transaction():
                            for audit_id in audit_ids:
                                self.db.execute("DELETE FROM activity_feed_visibility WHERE audit_log_id=?", (audit_id,))
                        message = "Activity restored to Recent Activity."
                    return self.redirect(self._with_anchor("/?" + urlencode({"notice": message}), "recent-activity"))
            if path.startswith("/human-review/") and path.endswith("/resolve"):
                _, _, campaign_id, company_id, _ = path.split("/")
                resolution = form.get("resolution", "CLASSIFIED")
                if resolution not in {"CLASSIFIED", "SUPPRESSED"}: raise ValueError("Choose a safe human-review resolution.")
                self.db.execute("UPDATE campaign_contacts SET current_state=?,updated_at=? WHERE campaign_id=? AND company_id=?", (resolution, utc_now(), campaign_id, company_id))
                self.db.audit("Human Review Resolved", campaign_id, "company", company_id, {"resolution": resolution, "note": form.get("note", "")})
                return self.redirect(self._with_anchor("/human-review?notice=Human+review+resolved", "human-review-queue"))
            if path == "/campaigns/inline-email": return self.inline_email_account(form)
            if path == "/campaigns/inline-template": return self.inline_template(form)
            if path == "/campaigns/inline-website": return self.inline_website(form)
            if path == "/campaigns/inline-notification": return self.inline_notification(form)
            if path == "/campaigns/inline-no-go-list": return self.inline_no_go_list(form)
            if path == "/campaigns": return self.create_campaign(form, files)
            if path.startswith("/campaigns/"):
                bits = path.split("/"); campaign_id = bits[2]; action = bits[3] if len(bits) > 3 else ""
                if action == "import": return self.import_research(campaign_id, form, files)
                if action == "undo-import":
                    preview = self.engine.import_undo_preview(campaign_id, form.get("job_id", ""))
                    result = self.engine.undo_research_import(campaign_id, form.get("job_id", ""))
                    return self._research_workspace_redirect(campaign_id, form, f"Research import undone: {preview['records']} records reviewed; {result['removed']} left the active workspace. Historical audit preserved.", "research-job-history")
                if action == "restore-import":
                    result = self.engine.restore_research_import(campaign_id, form.get("job_id", ""))
                    return self._research_workspace_redirect(campaign_id, form, f"Research import restored: {result['restored']} companies are available again.", "undone-research-jobs")
                if action == "remove-company":
                    self.engine.remove_company_from_campaign(campaign_id, form.get("company_id", ""))
                    return self._research_workspace_redirect(campaign_id, form, "Company removed from this Campaign. You can restore it from Recently Deleted.", "research-companies")
                if action == "restore-company":
                    self.engine.restore_company_to_campaign(campaign_id, form.get("company_id", ""))
                    return self._research_workspace_redirect(campaign_id, form, "Company restored to this Campaign. Production review is required before any send.", "recently-deleted-companies")
                if action == "remove-selected":
                    selected = _csv(form.get("company_ids", ""))
                    result = self.engine.remove_companies_from_campaign(campaign_id, selected, reason="BULK_REMOVED_BY_USER")
                    return self._research_workspace_redirect(campaign_id, form, f"Removed {result['removed']} selected companies from this Campaign. You can restore them for {trash_retention_days()} days.", "research-companies")
                if action == "remove-all-companies":
                    result = self.engine.remove_companies_from_campaign(campaign_id, remove_all=True, reason="BULK_REMOVED_BY_USER")
                    return self._research_workspace_redirect(campaign_id, form, f"Removed all {result['removed']} active companies from this Campaign. You can restore them for {trash_retention_days()} days.", "research-companies")
                if action == "restore-selected":
                    selected = _csv(form.get("company_ids", ""))
                    result = self.engine.restore_companies_to_campaign(campaign_id, selected)
                    return self._research_workspace_redirect(campaign_id, form, f"Restored {result['restored']} selected companies. Production review is required before any send.", "recently-deleted-companies")
                if action == "restore-all-companies":
                    result = self.engine.restore_companies_to_campaign(campaign_id, restore_all=True)
                    return self._research_workspace_redirect(campaign_id, form, f"Restored all {result['restored']} deleted companies. Production review is required before any send.", "recently-deleted-companies")
                if action == "archive":
                    self.engine.archive_campaign(campaign_id)
                    return self.redirect("/campaigns?" + urlencode({"notice": "Campaign archived. Historical send, reply, and tracking records were preserved."}))
                if action == "restore":
                    self.engine.restore_campaign(campaign_id)
                    return self.redirect(f"/campaigns/{campaign_id}?notice=Campaign+restored")
                if action == "destination-website":
                    website = self.engine.assign_campaign_destination_website(campaign_id, form.get("destination_website_id", "").strip() or None)
                    label = website.get("name") if website else "No destination website"
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?notice=" + urlencode({"notice": f"Destination Website set: {label}"}), "campaign-destination-website"))
                if action in {"agent-research", "enrich"}:
                    # Retain legacy routes only as safe no-ops for old bookmarks.
                    # They must never queue a provider call in the upload-first product.
                    return self._research_workspace_redirect(
                        campaign_id, form,
                        "This legacy action is unavailable. Research externally, then Upload Research Results or add a lead manually.",
                        "research-actions",
                    )
                if action == "manual-add":
                    lead = Lead(external_id="manual-web", company_name=form.get("company_name", "").strip(), website=form.get("website", "").strip(), country=form.get("country", "").strip(), admin_level_1=form.get("admin_level_1", "").strip(), admin_level_2=form.get("admin_level_2", "").strip(), city=form.get("city", "").strip(), customer_type=self.engine._config(campaign_id).customer_type, description=form.get("description", "").strip(), contact_name=form.get("contact_name", "").strip(), contact_role=form.get("contact_role", "").strip(), business_email=form.get("business_email", "").strip())
                    result = self.engine.add_manual_lead(campaign_id, lead)
                    return self._research_workspace_redirect(campaign_id, form, f"Manual company added: {result['status']}", "research-companies")
                if action == "geography": return self.update_campaign_geography(campaign_id, form)
                if action == "templates" and len(bits) > 4 and bits[4] == "assign":
                    assigned = self.engine.assign_campaign_template(campaign_id, form.get("template_id", ""), form.get("template_version", ""))
                    label = f"{assigned['name']} · v{assigned['template_version']}"
                    return self.redirect(self._with_anchor(
                        f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Outreach template assigned: {label}"}),
                        "campaign-template",
                    ))
                if action == "sender":
                    account = self.engine.assign_campaign_sender(campaign_id, form.get("sender_account_id", "").strip() or None)
                    if account:
                        label = f"{account['name']} — {account['email_address']}"
                        notice = f"Campaign Sender Account saved: {label}."
                    else:
                        notice = "Campaign Sender Account cleared. Choose a Gmail sender before sending this TEST email."
                    return self.redirect(self._with_anchor(
                        f"/campaigns/{campaign_id}?" + urlencode({"notice": notice}), "campaign-sender"
                    ))
                if action == "test-recipient":
                    recipient = self.engine.assign_campaign_test_recipient(
                        campaign_id, form.get("test_recipient_id", "").strip() or None
                    )
                    if recipient:
                        label = f"{recipient['display_name']} — {recipient['email_address']}"
                        notice = f"Campaign Test Recipient saved: {label}."
                    else:
                        notice = "Campaign Test Recipient cleared. Choose a verified Test Recipient before sending this TEST email."
                    return self.redirect(self._with_anchor(
                        f"/campaigns/{campaign_id}?" + urlencode({"notice": notice}), "campaign-test-recipient"
                    ))
                if action == "generate-drafts":
                    result = self.engine.generate_missing_drafts_for_campaign(campaign_id)
                    notice = (
                        f"Draft preparation complete: {result['created_count']} created, "
                        f"{result['already_existing_count']} already ready, "
                        f"{result['blocked_count']} need review, {result['failed_count']} failed."
                    )
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?" + urlencode({"notice": notice}), "campaign-prepare-emails"))
                if action == "generate":
                    self.engine.generate(campaign_id); return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?notice=Drafts+generated", "campaign-research"))
                if action == "drafts" and len(bits) > 4 and bits[4] == "create":
                    try:
                        result = self.engine.create_draft(campaign_id, form.get("company_id", "").strip())
                    except ValueError as exc:
                        # Eligibility can change after rendering. Keep the operator
                        # in the Draft workspace instead of showing Request blocked.
                        return self.redirect(self._with_anchor(
                            f"/campaigns/{campaign_id}?" + urlencode({"notice": redact_error(exc)}),
                            "campaign-drafts",
                        ))
                    message = "Draft already exists for this qualified lead." if result.get("existing") else "Draft created. Preview it before any Test Email."
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?" + urlencode({"notice": message}), "campaign-drafts"))
                if action == "drafts" and len(bits) > 5 and bits[5] == "edit":
                    draft_id = bits[4]
                    try:
                        if form.get("rich_content", "").strip():
                            self.engine.update_draft_rich(campaign_id, draft_id, subject=form.get("subject", ""), rich_content=form.get("rich_content", ""))
                        else:
                            self.engine.update_draft(campaign_id, draft_id, subject=form.get("subject", ""), body=form.get("body", ""))
                    except (ValueError, KeyError) as exc:
                        return self.redirect(f"/campaigns/{campaign_id}/drafts/{draft_id}/edit?" + urlencode({"notice": redact_error(exc)}))
                    return self.redirect(f"/campaigns/{campaign_id}/drafts/{draft_id}/edit?" + urlencode({"notice": "Draft saved."}))
                if action == "drafts" and len(bits) > 5 and bits[5] == "reset":
                    draft_id = bits[4]
                    try:
                        self.engine.reset_draft_to_template(campaign_id, draft_id)
                    except (ValueError, KeyError) as exc:
                        return self.redirect(f"/campaigns/{campaign_id}/drafts/{draft_id}/edit?" + urlencode({"notice": redact_error(exc)}))
                    return self.redirect(f"/campaigns/{campaign_id}/drafts/{draft_id}/edit?" + urlencode({"notice": "Draft reset to the current Template."}))
                if action == "send-test": return self.send_test(campaign_id, form)
                if action == "production-build-queue":
                    self.engine.build_production_queue(campaign_id)
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?notice=Production+recipient+review+queue+created", "production"))
                if action == "production-select":
                    self.engine.select_production_recipient(form.get("queue_id", ""), form.get("selected") == "true")
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?notice=Recipient+selection+updated", "production"))
                if action == "production-approve":
                    result = self.engine.approve_production(campaign_id, acknowledged=form.get("confirmation") == "APPROVE PRODUCTION")
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Production recipients approved: {result['recipients']}"}), "production"))
                if action == "production-send":
                    result = self.engine.send_production(campaign_id, confirmation=form.get("confirmation", ""))
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Production queue processed: {len(result['results'])}"}), "production"))
                if action == "production-pause":
                    self.engine.pause_production(campaign_id, paused=form.get("paused", "true") == "true")
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?notice=Production+campaign+updated", "production"))
                if action == "production-sync":
                    # Historical tracking data remains readable, but current
                    # campaigns do not offer a tracking synchronization action.
                    return self.redirect(self._with_anchor(
                        f"/campaigns/{campaign_id}?" + urlencode({"notice": "Tracking synchronization is no longer part of the current workflow."}),
                        "production",
                    ))
                if action == "create-follow-up":
                    result = self.engine.create_followup_campaign(campaign_id, template_id=form.get("template_id") or None)
                    return self.redirect(f"/campaigns/{result['campaign_id']}?" + urlencode({"notice": f"Follow-up {result['round']} created with {result['eligible_leads']} eligible leads. Choose its Template, prepare drafts, send a Test, then review before sending."}))
                if action == "check-test-replies":
                    result = self.engine.monitor_inbox(campaign_id)
                    return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Checked matching Test replies only: {result['matched']} matched."}), "campaign-replies"))
                if action == "reply-fixture": return self.process_reply_fixture(campaign_id, form)
            return self.error(404, "This action does not exist.")

    # --- layout ---
    def page(self, title: str, body: str) -> WebResponse:
        primary_nav = [("/", "Home"), ("/campaigns", "Campaigns"), ("/leads", "Leads"), ("/templates", "Templates"), ("/replies", "Replies"), ("/analytics", "Analytics")]
        secondary_nav = [("/settings", "Settings"), ("/guide", "Guide")]
        primary_links = "".join(f'<a href="{path}">{label}</a>' for path, label in primary_nav)
        secondary_links = "".join(f'<a href="{path}">{label}</a>' for path, label in secondary_nav)
        links = f'<nav aria-label="Primary navigation">{primary_links}</nav><nav aria-label="Secondary navigation" class="secondary-nav">{secondary_links}</nav>'
        return WebResponse(200, f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{_e(title)} · Outreach Agent</title><style>
:root{{--ink:#1d2939;--muted:#667085;--line:#e4e7ec;--brand:#175cd3}}*{{box-sizing:border-box}}body{{font:15px/1.45 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:var(--ink);margin:0;background:#f8fafc}}header{{background:#fff;border-bottom:1px solid var(--line);padding:14px 28px;position:sticky;top:0}}header strong{{font-size:18px}}nav{{display:flex;gap:14px;flex-wrap:wrap;margin-top:10px}}nav a{{color:#344054;text-decoration:none;font-size:14px}}.secondary-nav{{border-top:1px solid var(--line);padding-top:8px;margin-top:8px}}.secondary-nav a{{color:var(--muted)}}main{{max-width:1180px;margin:22px auto;padding:0 22px}}h1{{font-size:28px;margin:0 0 8px}}h2{{font-size:19px;margin:22px 0 10px}}.safety{{background:#fff4ed;color:#9c2a00;border:1px solid #ffdcc5;border-radius:8px;padding:10px 12px;font-weight:600;margin:14px 0}}.card{{background:#fff;border:1px solid var(--line);border-radius:12px;padding:18px;margin:14px 0}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}}.workflow-steps{{list-style:none;padding:0;margin:16px 0 0;display:grid;gap:10px}}.workflow-step{{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;border:1px solid var(--line);border-radius:10px;padding:14px;background:#fcfcfd}}.workflow-step h3{{margin:0 0 5px;font-size:16px}}.workflow-step p{{margin:7px 0 0}}.workflow-step .button{{flex:0 0 auto;margin:0}}.status{{display:inline-block;font-size:12px;padding:2px 8px;border-radius:999px;background:#eef4ff;color:#175cd3}}.status-setup-required{{background:#fff4ed;color:#9c2a00}}.status-pilot-required{{background:#fff1f3;color:#b42318}}.metric{{background:#fff;border:1px solid var(--line);padding:15px;border-radius:10px}}.metric b{{font-size:27px;display:block}}label{{display:block;font-weight:600;margin-top:10px}}input,select,textarea{{width:100%;padding:9px;border:1px solid #d0d5dd;border-radius:7px;margin-top:5px;font:inherit}}textarea{{min-height:78px}}.draft-editor{{max-width:1000px}}.draft-editor textarea{{width:100%;min-height:440px;resize:vertical;line-height:1.55}}.draft-editor .draft-meta{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;padding:12px;background:#f8fafc;border:1px solid var(--line);border-radius:8px}}.draft-editor .draft-meta div{{min-width:0;overflow-wrap:anywhere}}.draft-editor .editor-actions{{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}}.draft-editor .editor-actions .button,.draft-editor .editor-actions button{{margin:0}}.draft-rich-content{{margin-top:22px;border-top:1px solid var(--line);padding-top:2px}}.draft-rich-content h3{{margin-bottom:4px}}.draft-rich-content-intro{{margin-top:0}}.draft-rich-block{{border:1px solid var(--line);border-radius:9px;padding:14px;margin:10px 0;background:#fcfcfd}}.draft-rich-block h4{{margin:0 0 6px;font-size:15px}}.draft-rich-block p{{margin:5px 0}}.draft-rich-block img{{display:block;max-width:100%;max-height:420px;object-fit:contain;border:1px solid #eaecf0;border-radius:7px;background:#fff;margin-top:10px}}.draft-rich-block .draft-rich-type{{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}}.draft-rich-block .draft-rich-text{{white-space:pre-wrap;line-height:1.55;color:#344054}}.sync-status{{margin-left:6px}}button[disabled]{{opacity:.65;cursor:wait}}button,.button{{display:inline-block;background:var(--brand);border:0;color:#fff;padding:9px 13px;border-radius:7px;margin:10px 6px 0 0;text-decoration:none;font:inherit;cursor:pointer}}button.secondary,.secondary{{background:#fff;color:var(--ink);border:1px solid #d0d5dd}}table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--line)}}th,td{{padding:9px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}}th{{font-size:12px;text-transform:uppercase;color:var(--muted)}}.muted{{color:var(--muted)}}.notice{{background:#ecfdf3;color:#05603a;padding:10px;border-radius:8px;margin:12px 0}}.danger{{background:#fff1f3;color:#b42318;padding:10px;border-radius:8px}}.danger-button{{background:#b42318}}code{{background:#f2f4f7;padding:2px 5px;border-radius:4px}}.split{{display:grid;grid-template-columns:1fr 1fr;gap:18px}}form.inline{{display:inline}}.email-composer{{border:1px solid var(--line);border-radius:12px;padding:16px;margin-top:12px;background:#fff;max-width:780px}}.template-editor,.template-preview{{max-width:1060px}}.visual-email-editor{{max-width:none}}.template-library-item{{display:flex;justify-content:space-between;gap:18px;padding:18px 0;border-bottom:1px solid var(--line)}}.template-library-item:last-child{{border-bottom:0}}.template-library-item h3{{margin:0 0 5px}}.template-library-item p{{margin:4px 0}}.template-library-actions{{min-width:260px;text-align:right}}.template-library-actions .button,.template-library-actions button{{margin-top:0;margin-bottom:6px}}.template-search{{display:flex;gap:10px;align-items:end;margin:16px 0}}.template-search label{{flex:1;margin:0}}.archived-templates{{margin-top:18px;border-top:1px solid var(--line);padding-top:12px}}.checkbox{{font-weight:400}}.composer-image-preview{{display:block;max-width:100%;max-height:420px;object-fit:contain;border:1px solid #eaecf0;border-radius:8px;margin:10px 0}}.composer-preview-text{{white-space:pre-wrap;line-height:1.55;margin:0 0 16px}}.rich-preview img{{display:block;max-width:100%;height:auto;margin:0 0 16px}}@media(max-width:720px){{.template-library-item{{display:block}}.template-library-actions{{min-width:0;text-align:left;margin-top:12px}}.template-search{{display:block}}}}.composer-toolbar{{display:flex;gap:8px;flex-wrap:wrap;padding:10px 0;border-bottom:1px solid var(--line)}}.composer-toolbar button{{margin:0}}.composer-toolbar-top{{justify-content:flex-end}}.composer-workspace{{display:grid;grid-template-columns:minmax(0,1fr) 104px;gap:14px;align-items:start}}.composer-contextual-add{{position:sticky;top:116px;z-index:1;display:grid;gap:7px;padding:10px;border:1px solid var(--line);border-radius:10px;background:#f8fafc;box-shadow:0 4px 12px rgba(16,24,40,.06)}}.composer-contextual-add b{{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}}.composer-contextual-add button{{margin:0;width:100%;padding:7px 8px;font-size:13px}}.composer-help{{font-size:13px;margin:10px 0}}.composer-canvas{{padding:8px 0;min-height:70px}}.composer-inline-add{{display:flex;align-items:center;gap:8px;padding:7px 0;min-height:40px}}.composer-inline-add::before{{content:'';height:1px;background:#eaecf0;flex:1}}.composer-inline-add-toggle{{margin:0!important;min-width:30px;padding:3px 9px!important;font-size:16px;line-height:1.2}}.composer-inline-add-menu{{display:flex;gap:5px;flex-wrap:wrap}}.composer-inline-add-menu button{{margin:0;font-size:12px;padding:5px 8px}}.composer-item{{position:relative;border-bottom:1px solid #f0f2f5;padding:12px 0}}.composer-item:last-child{{border-bottom:0}}.composer-text{{min-height:110px;resize:vertical;border:0;outline:0;padding:10px 4px;background:#fff;line-height:1.6}}.composer-text:focus{{box-shadow:0 0 0 2px #dbeafe;border-radius:6px}}.composer-item-controls{{text-align:right;min-height:30px}}.composer-item-controls button{{font-size:12px;margin:4px 0 0 6px;padding:5px 9px}}.composer-image{{display:flex;align-items:flex-start;gap:14px;padding:8px 4px}}.composer-image img{{max-width:100%;max-height:260px;object-fit:contain;border-radius:6px}}.composer-image-details{{display:grid;gap:4px;min-width:220px}}.composer-link-preview{{display:inline-block;background:#175cd3;color:#fff;padding:10px 16px;border-radius:7px;margin:8px 4px 4px}}.composer-link-label,.composer-alt{{max-width:420px}}.rich-preview{{border:1px solid var(--line);border-radius:8px;padding:16px;margin-top:10px;background:#fff;max-width:680px}}.rich-preview:focus{{outline:2px solid #84adff;outline-offset:2px}}.rich-preview-heading{{display:flex;align-items:baseline;justify-content:space-between;gap:12px;border-bottom:1px solid var(--line);padding-bottom:10px;margin-bottom:12px}}.rich-preview-heading h3{{margin:0;font-size:17px}}.rich-preview-subject{{padding:0 0 14px;margin-bottom:14px;border-bottom:1px solid #f0f2f5;overflow-wrap:anywhere}}.rich-preview-text{{white-space:pre-wrap;line-height:1.55;margin:0 0 16px}}.rich-preview img{{max-width:100%;height:auto;display:block;margin:0 0 16px}}.rich-preview a{{display:inline-block;margin:0 0 16px}}.asset-chooser{{border:1px solid var(--line);border-radius:10px;padding:14px;margin-top:10px;background:#f8fafc}}.asset-chooser-heading{{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}}.asset-chooser-heading button{{margin:0}}.asset-upload-row{{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:10px 0;border-bottom:1px solid var(--line)}}.asset-upload-row input{{display:none}}.asset-upload-row button{{margin:0}}.asset-choice{{display:grid;grid-template-columns:120px minmax(180px,1fr) auto;gap:12px;align-items:center;padding:12px 0;border-bottom:1px solid var(--line)}}.asset-choice:last-child{{border-bottom:0}}.asset-choice img{{width:110px;height:76px;object-fit:contain;border-radius:6px;background:#fff}}.asset-choice-info{{display:grid;gap:5px}}.asset-choice-info button{{justify-self:start}}.composer-footer{{margin-bottom:0}}@media(max-width:700px){{.composer-workspace{{display:flex;flex-direction:column}}.composer-contextual-add{{position:sticky;top:96px;bottom:auto;z-index:2;order:-1;display:flex;align-items:center;gap:7px;width:100%;padding:8px;background:rgba(248,250,252,.97)}}.composer-contextual-add b{{margin-right:auto}}.composer-contextual-add button{{width:auto;flex:1}}.composer-image{{display:block}}.composer-image-details{{min-width:0}}.asset-choice{{grid-template-columns:80px 1fr}}.asset-choice img{{width:76px;height:58px}}.asset-choice button{{grid-column:2}}}}@media(max-width:700px){{.split{{grid-template-columns:1fr}}main{{padding:0 12px}}}}
</style></head><body><header><strong>Outreach Agent</strong><div class="muted">Local workspace</div>{links}</header><main><h1>{_e(title)}</h1><div class="safety">SAFETY MODE — DEMO never sends internet email; TEST sends only to a verified Test Recipient; Production is disabled by default and requires the manually enabled Pilot, campaign approval, recipient review, fresh suppression and eligibility checks, rate/batch/daily limits, and final confirmation. Automatic Production follow-up is disabled.</div>{body}</main>{self.post_action_position_script()}</body></html>''')

    def post_action_position_script(self) -> str:
        """Restore position only after a same-context POST redirect."""
        return r'''<script>
(() => {
  const storageKey = 'outreach.post-action-position.v1';
  const pageKey = () => { const params = new URLSearchParams(location.search); params.delete('notice'); const query = params.toString(); return location.pathname + (query ? `?${query}` : ''); };
  const sectionFor = form => {
    const action = form.getAttribute('action') || '';
    const explicit = form.getAttribute('data-return-anchor');
    if (explicit) return explicit.replace(/^#/, '');
    if (action.includes('/undo-import')) return 'research-job-history';
    if (action.includes('/restore-import')) return 'undone-research-jobs';
    if (action.includes('/restore-company') || action.includes('/restore-selected') || action.includes('/restore-all-companies')) return 'recently-deleted-companies';
    if (action.includes('/remove-company') || action.includes('/remove-selected') || action.includes('/remove-all-companies')) return 'research-companies';
    if (action.includes('/campaigns/') && (action.includes('/import') || action.includes('/manual-add'))) return 'research-job-history';
    if (action.includes('/geography')) return 'campaign-setup';
    if (action.includes('/human-review/')) return 'human-review-queue';
    if (action.includes('/send-test')) return 'campaign-preview';
    if (action.includes('/production-')) return 'production';
    if (action.includes('/templates')) return 'templates';
    if (action.includes('/settings/test-recipients')) return 'test-recipients';
    if (action.includes('/settings/email-accounts')) return 'email-accounts';
    if (action.includes('/settings/ai')) return 'ai-providers';
    if (action.includes('/settings/websites')) return 'advanced-destination-websites';
    if (action.includes('/settings/notifications')) return 'notification-channels';
    if (action.includes('/settings/no-go-lists')) return 'no-go-lists';
    return '';
  };
  document.querySelectorAll('form').forEach(form => form.addEventListener('submit', () => {
    if ((form.getAttribute('method') || 'get').toLowerCase() !== 'post') return;
    const section = sectionFor(form);
    if (!section) return;
    try { sessionStorage.setItem(storageKey, JSON.stringify({key: pageKey(), y: window.scrollY, section})); } catch (_) {}
  }));
  let saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null'); } catch (_) {}
  if (!saved) return;
  if (saved.key !== pageKey()) { try { sessionStorage.removeItem(storageKey); } catch (_) {} return; }
  requestAnimationFrame(() => {
    const maxY = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    if (Number.isFinite(saved.y) && saved.y <= maxY + 4) window.scrollTo(0, saved.y);
    else document.getElementById(saved.section)?.scrollIntoView({block: 'start'});
    try { sessionStorage.removeItem(storageKey); } catch (_) {}
  });
})();
</script>'''

    def error(self, status: int, message: str) -> WebResponse:
        response = self.page("Request blocked" if status < 500 else "Request failed", f'<div class="danger">{_e(message)}</div><a class="button secondary" href="/">Back to Home</a>')
        response.status = status
        return response

    @staticmethod
    def redirect(location: str) -> WebResponse: return WebResponse(303, "", {"Location": location})

    @staticmethod
    def _with_anchor(location: str, anchor: str | None = None) -> str:
        if not anchor:
            return location
        return f"{location.split('#', 1)[0]}#{anchor.lstrip('#')}"

    def settings_redirect(self, notice: str, section: str) -> WebResponse:
        """Keep Settings actions within their originating resource section."""
        return self.redirect("/settings?" + urlencode({"notice": notice}) + f"#{section}")

    @staticmethod
    def email_account_anchor(account_id: str) -> str:
        """Stable Settings anchor for one saved email account card."""
        return f"email-account-{str(account_id).strip()}"

    def email_account_redirect(self, notice: str, account_id: str) -> WebResponse:
        """PRG redirect back to the exact Saved Account the user acted on."""
        return self.settings_redirect(notice, self.email_account_anchor(account_id))

    def _research_workspace_redirect(self, campaign_id: str, form: dict[str, str], notice: str,
                                     default_anchor: str = "research-actions") -> WebResponse:
        """Return a workspace action to the exact campaign and useful section.

        This is presentation-only routing for the existing research workflow;
        it deliberately does not alter research, geography, qualification, or
        production semantics.
        """
        anchor = (form.get("return_anchor") or default_anchor).strip() or default_anchor
        if form.get("return_to") == "research_workspace":
            location = "/leads?" + urlencode({"campaign": campaign_id, "notice": notice})
            return self.redirect(self._with_anchor(location, anchor))
        location = f"/campaigns/{campaign_id}?" + urlencode({"notice": notice})
        return self.redirect(self._with_anchor(location, anchor))

    def save_tracking_gateway_setting(self, form: dict[str, str]) -> None:
        """Store Tracking Service credentials in secure storage, never SQLite."""
        url = form.get("tracking_gateway_url", "").strip().rstrip("/")
        if not public_https_url(url):
            raise ValueError("Tracking Service must use a public HTTPS URL; private, loopback, and local addresses are not allowed.")
        key = form.get("tracking_gateway_api_key", "")
        existing = self.engine.app_setting("tracking_gateway_credential_reference", {})
        old_reference = str(existing.get("reference", "") if isinstance(existing, dict) else existing or "")
        reference = old_reference
        if key:
            reference = self.credentials.put(key, label="tracking-gateway")
        if not reference:
            raise ValueError("Enter a Tracking Service API key.")
        try:
            self.engine.set_app_setting("tracking_gateway_url", {"url": url})
            self.engine.set_app_setting("tracking_gateway_credential_reference", {"reference": reference})
            self.engine.set_app_setting("tracking_gateway_disabled", False)
            self._apply_tracking_gateway_settings()
        except Exception:
            if reference != old_reference:
                self.credentials.delete(reference)
            raise
        if old_reference and old_reference != reference:
            self.credentials.delete(old_reference)

    def clear_tracking_gateway_setting(self) -> None:
        existing = self.engine.app_setting("tracking_gateway_credential_reference", {})
        reference = str(existing.get("reference", "") if isinstance(existing, dict) else existing or "")
        self.db.execute("DELETE FROM app_settings WHERE key IN ('tracking_gateway_url','tracking_gateway_credential_reference')")
        # Mark explicitly disconnected so deployment defaults cannot silently reconnect it.
        self.engine.set_app_setting("tracking_gateway_disabled", True)
        if reference:
            self.credentials.delete(reference)
        self._apply_tracking_gateway_settings()

    def disconnect_ai_setting(self) -> WebResponse:
        reference = str(self.engine.app_setting("ai_provider_credential_reference", "") or "")
        self.db.execute("DELETE FROM app_settings WHERE key='ai_provider_credential_reference'")
        self.engine.set_app_setting("ai_provider_mode", "none")
        if reference:
            self.credentials.delete(reference)
        self._reload_web_engine()
        return self.settings_redirect("AI provider disconnected and secure credential cleared", "ai-providers")

    def save_tavily_setting(self, form: dict[str, str]) -> WebResponse:
        """Keep direct legacy callers safe without modifying secure storage."""
        del form
        return self.settings_redirect(
            "This legacy setting is unavailable in the product UI. Existing secure credentials were left unchanged.",
            "settings-overview",
        )

    def disconnect_tavily_setting(self) -> WebResponse:
        """Keep direct legacy callers safe without removing historic credentials."""
        return self.settings_redirect(
            "This legacy setting is unavailable in the product UI. Existing secure credentials were left unchanged.",
            "settings-overview",
        )

    @staticmethod
    def json_response(payload: dict[str, Any], status: int = 200) -> WebResponse:
        return WebResponse(status, json.dumps(payload, ensure_ascii=False), {"Content-Type": "application/json; charset=utf-8"})
    @staticmethod
    def notice(query: dict[str, str]) -> str: return f'<div class="notice">{_e(query["notice"])}</div>' if query.get("notice") else ""

    # --- pages ---
    def dashboard(self) -> str:
        # Opening Home must be read-only: only existing local state is read.
        # It never validates credentials, syncs a mailbox, sends email, or
        # starts research as a side effect of rendering this page.
        count = lambda sql: self.db.fetchone(sql)["n"]
        campaign_count = count("SELECT COUNT(*) n FROM campaigns WHERE deleted_at IS NULL")
        accounts = self.engine.list_email_accounts()
        gmail_ready = any(
            bool(item.get("active"))
            and bool(_json(item.get("connection_status_json"), {}).get("send", {}).get("ok"))
            for item in accounts
        )
        test_recipient_ready = any(
            bool(item.get("active")) and str(item.get("verification_status") or "").upper() == "VERIFIED"
            for item in self.engine.list_test_recipients()
        )
        template_ready = bool(self.engine.list_templates(usable_only=True, include_archived=False))
        def quick_status(status: str) -> str:
            return f'<span class="status status-{status.lower().replace(" ", "-")}"><b>{_e(status)}</b></span>'

        gmail_status = "Ready" if gmail_ready else "Setup Required"
        test_status = "Ready" if test_recipient_ready else "Setup Required"
        template_status = "Ready" if template_ready else "Setup Required"
        workflow_details = {
            "Connect Gmail": (
                gmail_status,
                "Gmail is connected and ready for sending." if gmail_ready else "Connect the Gmail account you want to use for outreach.",
                "Open Settings" if gmail_ready else "Connect Gmail",
                "/settings",
            ),
            "Create Campaign": ("Ready", "Define who you want to contact and start an outreach campaign.", "Create Campaign", "/campaigns/new"),
            "Get Leads": (
                "Ready",
                "Upload research results from Excel/CSV or add leads manually.",
                "Open Leads",
                "/leads",
            ),
            "Choose Template": (
                template_status,
                "Choose a saved email template or upload one you already use.",
                "Open Templates",
                "/templates",
            ),
            "Review": ("Ready", "Review recipients and personalized email drafts before sending.", "Open Campaigns", "/campaigns"),
            "Send Test": (
                test_status,
                "Verified Test Recipient configured." if test_recipient_ready else "Add and verify a Test Recipient before sending a test.",
                "Open Campaigns" if test_recipient_ready else "Open Settings",
                "/campaigns" if test_recipient_ready else "/settings#test-recipients",
            ),
            "Send Campaign": (
                "Pilot Required",
                "Campaign sending remains protected by the Production Pilot and final review.",
                "Open Campaigns",
                "/campaigns",
            ),
            "Handle Replies": ("Ready", "Read matching replies and resolve items that need a human decision.", "Open Replies", "/replies"),
        }
        workflow_cards = "".join(
            f'<li class="workflow-step"><div><h3>{index}. {_e(title)}</h3>{quick_status(workflow_details[title][0])}<p class="muted">{_e(workflow_details[title][1])}</p></div><a class="button secondary" href="{_e(workflow_details[title][3])}">{_e(workflow_details[title][2])} →</a></li>'
            for index, (title, href) in enumerate(ORDINARY_USER_WORKFLOW, start=1)
        )
        getting_started = f'<section class="card" id="getting-started"><h2>Getting Started</h2><p>See what is ready, what still needs setup, and what to do next.</p><ol class="workflow-steps">{workflow_cards}</ol></section>'

        metrics = [("Campaigns", campaign_count), ("Leads", count("SELECT COUNT(*) n FROM campaign_contacts cc JOIN campaigns c ON c.id=cc.campaign_id WHERE c.deleted_at IS NULL AND cc.removed_at IS NULL")), ("Human Replies", count("SELECT COUNT(*) n FROM message_types WHERE effective_reply=1")), ("Interested Leads", count("SELECT COUNT(*) n FROM reply_classifications WHERE intent='INTERESTED'")), ("Suppressed Contacts", count("SELECT COUNT(*) n FROM suppression_list WHERE active=1")), ("Human Reviews", count("SELECT COUNT(*) n FROM campaign_contacts cc JOIN campaigns c ON c.id=cc.campaign_id WHERE c.deleted_at IS NULL AND cc.removed_at IS NULL AND cc.current_state='HUMAN_REVIEW'"))]
        if campaign_count == 0:
            return getting_started + '<div class="card"><h2>Welcome to Outreach Agent</h2><p>Create your first outreach campaign.</p><p class="muted">The steps above keep setup, lead work, templates, review, and replies in one clear flow.</p><p><a class="button" href="/campaigns/new">Create Your First Campaign</a></p></div>'
        cards = "".join(f'<div class="metric"><span class="muted">{label}</span><b>{value}</b></div>' for label, value in metrics)
        visible = self.db.fetchall("""SELECT a.id,a.campaign_id,a.event_type,a.entity_type,a.entity_id,a.details_json,a.created_at
            FROM audit_logs a LEFT JOIN activity_feed_visibility v ON v.audit_log_id=a.id
            WHERE v.audit_log_id IS NULL ORDER BY a.id DESC LIMIT ?""", (recent_activity_limit(),))
        hidden = self.db.fetchall("""SELECT a.id,a.campaign_id,a.event_type,a.entity_type,a.entity_id,a.details_json,a.created_at
            FROM audit_logs a JOIN activity_feed_visibility v ON v.audit_log_id=a.id
            ORDER BY a.id DESC LIMIT ?""", (recent_activity_limit(),))
        def activity_rows(items: list[Any], *, hidden_rows: bool = False) -> str:
            grouped: list[dict[str, Any]] = []
            for row in items:
                label, summary = self._activity_display(row["event_type"], row["details_json"])
                key = (label, summary, row["campaign_id"] if "campaign_id" in row.keys() else None)
                if grouped and grouped[-1]["key"] == key:
                    grouped[-1]["ids"].append(int(row["id"]))
                    grouped[-1]["count"] += 1
                else:
                    grouped.append({"key": key, "ids": [int(row["id"])], "count": 1, "row": row, "label": label, "summary": summary})
            output = []
            for item in grouped:
                row = item["row"]
                count_text = f' <span class="muted">({item["count"]} similar)</span>' if item["count"] > 1 else ""
                ids = ",".join(str(value) for value in item["ids"])
                action = (f'<form class="inline" method="post" action="/activity/{item["ids"][0]}/{"restore" if hidden_rows else "hide"}" data-return-anchor="recent-activity"><input type="hidden" name="audit_ids" value="{_e(ids)}"><button class="secondary">{"Restore" if hidden_rows else "Hide"}</button></form>')
                output.append(f'<tr><td>{_e(row["created_at"])}</td><td>{_e(item["label"])}{count_text}</td><td class="muted">{_e(item["summary"])}</td><td>{action}</td></tr>')
            return "".join(output) or '<tr><td colspan="4" class="muted">No activity in this view.</td></tr>'
        visible_rows = activity_rows(visible)
        hidden_rows = activity_rows(hidden, hidden_rows=True)
        clear_action = '<details class="inline"><summary class="button secondary">Clear Recent Activity</summary><p class="muted">Clear recent activity from Home? This only clears the visible activity feed. Audit and safety history will be preserved.</p><form method="post" action="/activity/clear" data-return-anchor="recent-activity"><button class="danger-button">Clear</button><button type="button" class="secondary" onclick="this.closest(\'details\').open=false">Cancel</button></form></details>'
        hidden_card = f'<details class="card" id="hidden-activity"><summary class="button secondary">Show Hidden Activity ({len(hidden)})</summary><p class="muted">Hidden activity is only removed from this feed. It does not restore companies, undo imports, change DNC/suppression, or delete production audit.</p><form method="post" action="/activity/restore-all" data-return-anchor="recent-activity"><button class="secondary">Restore All</button></form><table><tr><th>Time</th><th>Activity</th><th>Details</th><th>Action</th></tr>{hidden_rows}</table></details>' if hidden else ''
        activity_card = f'<div class="card" id="recent-activity"><div style="display:flex;justify-content:space-between;gap:10px;align-items:center;flex-wrap:wrap"><h2>Recent Activity</h2>{clear_action}</div><table><tr><th>Time</th><th>Activity</th><th>Details</th><th>Action</th></tr>{visible_rows}</table></div>{hidden_card}'
        return getting_started + f'<section class="card" id="dashboard-metrics"><h2>Campaign Overview</h2><div class="grid">{cards}</div></section>{activity_card}'

    def guide(self) -> str:
        guide_descriptions = {
            "Connect Gmail": "Connect the Gmail account you will use to send and receive outreach replies.",
            "Create Campaign": "Set the audience, geography, and sender for one outreach effort.",
            "Get Leads": "Research companies externally, then upload Excel/CSV results or add leads manually in the same Leads workspace.",
            "Choose Template": "Choose a saved template or upload an email template you already use.",
            "Review": "Check recipients and personalized email drafts before testing.",
            "Send Test": "Send only to a verified Test Recipient while you confirm the final content.",
            "Send Campaign": "Campaign sending remains protected by the Pilot, campaign approval, and recipient review.",
            "Handle Replies": "Use reply categories to spot interest, opt-outs, and invalid mailboxes; review only the replies that need a human decision.",
        }
        rows = "".join(
            f'<li><h3>{index}. {_e(title)}</h3><p>{_e(guide_descriptions[title])}</p><a class="button secondary" href="{_e(href)}">Go to {_e(title)}</a></li>'
            for index, (title, href) in enumerate(ORDINARY_USER_WORKFLOW, start=1)
        )
        return f'''<div class="card" id="quick-start"><h2>Quick Start</h2><p>Use this guide to move from a new campaign to reviewed replies without learning technical details.</p><ol class="guide-steps">{rows}</ol></div><div class="card" id="research-guide"><h2>How to Research Leads</h2><p>Research campaign-matching companies externally, then upload a structured CSV or XLSX file. Keep the public evidence that supports each result.</p><p><a class="button" href="/guide/research">Open Research Guide</a><a class="button secondary" href="/research-template.csv">Download Research Excel Template</a></p></div><div class="card"><h2>Where review lives</h2><p><a href="/leads?view=review">Leads → Needs Review</a> is for lead data, geography, or qualification decisions.</p><p><a href="/replies#needs-review">Replies → Needs Review</a> is for replies that need a human response or classification.</p></div><div class="card" id="follow-up-guide"><h2>Follow-up</h2><p>After replies are reviewed, use <b>Create Follow-up</b> in the original Campaign to make a separate next-round Campaign for newly eligible leads.</p><p>It uses the same safe workflow: choose a Template, prepare drafts, preview samples, send a Test, review, then send. Creating a follow-up never sends email automatically.</p><p><a class="button secondary" href="/campaigns">Go to Campaigns</a></p></div>'''

    def research_guide(self) -> str:
        prompt = '''Research potential B2B customers for the following outreach campaign.

TARGET

Country:
{{Country}}

Region / City:
{{Region}}

Customer Type:
{{CustomerType}}

Target Roles:
{{TargetRoles}}

Include:
{{Include}}

Exclude:
{{Exclude}}

TASK

Find real operating organizations matching the target.

For each organization, research:

- Company Name
- Official Website
- Country
- Region / City
- Contact Name
- Contact Role
- Public Business Email
- Source URL
- Notes / Evidence

Rules:

1. Use real public evidence.
2. Prefer the organization's official website.
3. Prioritize contacts whose role matches the target roles.
4. Do not invent or guess email addresses.
5. If no public email can be verified, leave Email blank and write "No Public Email Found" in Notes.
6. Do not include organizations matching Exclude criteria.
7. Keep one row per contact/email.
8. Multiple contacts may exist for one company.
9. Include the source URL supporting the contact/email.
10. Return a structured table suitable for Excel.

OUTPUT COLUMNS

Company Name
Website
Country
Region / City
Contact Name
Contact Role
Email
Source URL
Notes'''
        return f'''<div class="card" id="how-to-research-leads"><h2>How to Research Leads</h2><p>Use your preferred external research workflow, then upload the results to Outreach Agent. Do not invent email addresses. If no public email is found, leave <b>Email</b> blank or write <b>No Public Email Found</b> in Notes; never guess <code>firstname.lastname@domain</code>.</p><ol><li>Research campaign-matching operating organizations externally.</li><li>Find the official company website and record country plus region/city.</li><li>Find an appropriate decision-maker or operational contact and record the role.</li><li>Use only a public business email and keep its supporting Source URL.</li><li>Preserve useful Notes and Evidence for later review.</li></ol><p><b>Role examples:</b> Golf — Head Greenkeeper, Course Manager, Golf Course Manager, General Manager. Sports Field — Grounds Manager, Head Groundskeeper, Facilities Manager, Operations Manager. Dealer/Distributor — Owner, Managing Director, Sales Director, Product Manager.</p><p><a class="button" href="/research-template.csv">Download Research Excel Template</a><a class="button secondary" href="/leads">Open Leads</a></p></div><div class="card" id="customer-research-prompt"><h2>Copyable Customer Research Prompt</h2><p>Replace the placeholders with the Campaign target, then paste this prompt into your external research tool.</p><pre>{_e(prompt)}</pre></div>'''

    @staticmethod
    def _research_job_outcomes(details: Any, *, restore_href: str) -> str:
        """Render the persisted per-row upload outcomes without inventing a second result model."""
        payload = details if isinstance(details, dict) else _json(details, {})
        payload = payload if isinstance(payload, dict) else {}
        result_keys = {"new_companies", "merged_existing", "removed_matches", "identity_conflicts", "skipped", "failed", "search_results", "companies_found", "contacts_found", "qualified", "needs_review", "excluded", "no_public_email", "suppressed", "fetch_failures", "row_outcomes"}
        if not any(key in payload for key in result_keys):
            return '<span class="muted">No per-row outcome details recorded.</span>'
        values = (
            ("New Companies", "new_companies"),
            ("Merged Existing", "merged_existing"),
            ("Updated Facts", "updated_facts"),
            ("Removed Matches", "removed_matches"),
            ("Identity Conflicts", "identity_conflicts"),
            ("Skipped", "skipped"),
            ("Failed", "failed"),
            ("Search Results", "search_results"),
            ("Pages Fetched", "pages_fetched"),
            ("Companies Found", "companies_found"),
            ("Contacts Found", "contacts_found"),
            ("Qualified", "qualified"),
            ("Needs Review", "needs_review"),
            ("Excluded", "excluded"),
            ("No Public Email", "no_public_email"),
            ("Suppressed", "suppressed"),
            ("Fetch Failures", "fetch_failures"),
        )
        rows = "".join(f'<li>{_e(label)}: {_e(payload.get(key, 0))}</li>' for label, key in values)
        reconciliation = ""
        if payload.get("outcomes_reconciled"):
            reconciliation = f'<span class="muted">Per-row outcomes reconciled: {_e(payload.get("outcome_total", 0))} / {_e(payload.get("processed", payload.get("rows", 0)))}</span>'
        removed = int(payload.get("removed_matches") or 0)
        restore = ""
        if removed:
            noun = "company is" if removed == 1 else "companies are"
            restore = f'<p class="notice"><b>Restore required.</b> {removed} uploaded {noun} currently in Recently Deleted. <a href="{_e(restore_href)}">Restore them before they can re-enter this Campaign.</a></p>'
        row_outcomes = payload.get("row_outcomes") if isinstance(payload.get("row_outcomes"), list) else []
        row_details = ""
        if row_outcomes:
            detail_rows = "".join(
                f'<li>{_e(str(item))}</li>' if not isinstance(item, dict) else f'<li>{_e(str(item.get("outcome") or item.get("status") or "Review"))} — {_e(str(item.get("reason") or item.get("message") or item.get("company_name") or ""))}</li>'
                for item in row_outcomes
            )
            row_details = f'<details><summary>Row review reasons ({len(row_outcomes)})</summary><ul class="muted">{detail_rows}</ul></details>'
        return f'<ul class="muted">{rows}</ul>{reconciliation}{row_details}{restore}'

    @staticmethod
    def _activity_display(event_type: str, details_json: str | None) -> tuple[str, str]:
        details = _json(details_json, {})
        details = details if isinstance(details, dict) else {}
        labels = {
            "Existing Research Imported": "Research uploaded",
            "Research Import Undone": "Research import undone",
            "Research Import Restored": "Research import restored",
            "Company Removed From Campaign": "Company removed",
            "Company Restored To Campaign": "Company restored",
            "Lead Discovered": "Lead discovered",
            "Researching": "Research in progress",
            "Researched": "Research completed",
            "Production Approval Invalidated": "Production approval reset",
            "PRODUCTION_APPROVAL_INVALIDATED": "Production approval reset",
            "COMPANY_REMOVED_FROM_CAMPAIGN": "Company removed",
            "RESEARCH_IMPORT_UNDONE": "Research import undone",
        }
        label = labels.get(event_type)
        if not label:
            label = event_type.replace("_", " ").strip().title()
        if event_type == "Existing Research Imported":
            removed = int(details.get("removed_matches") or 0)
            if removed:
                summary = f'Research upload processed {details.get("rows", details.get("processed", 0))} rows; {removed} matched companies in Recently Deleted and require Restore.'
            else:
                summary = f'Research uploaded; {details.get("imported", 0)} companies imported.'
        elif event_type == "Research Import Undone":
            summary = "Research import undone; provenance and audit history preserved."
        elif event_type == "Research Import Restored":
            summary = "Research import restored; Production review is required before sending."
        elif event_type == "Company Removed From Campaign":
            summary = "Company removed from this Campaign; source evidence was retained."
        elif event_type == "Company Restored To Campaign":
            summary = "Company restored to this Campaign; Production review is required."
        elif "Deleted" in event_type or "Archived" in event_type:
            summary = "Moved to Recently Deleted; historical audit preserved."
        elif "Restored" in event_type:
            summary = "Restored; any affected Production approval requires fresh review."
        else:
            summary = "Recorded safely."
        return label, summary

    @staticmethod
    def _activity_summary(event_type: str, details_json: str | None) -> str:
        # Backward-compatible helper for callers/tests; Dashboard uses the safe
        # human-readable display above.
        return LocalWebApp._activity_display(event_type, details_json)[1]

    def campaigns(self) -> str:
        rows = self.db.fetchall("SELECT id,name,status,created_at FROM campaigns WHERE deleted_at IS NULL ORDER BY created_at DESC")
        archived = self.db.fetchall("SELECT id,name,deleted_at,purge_at FROM campaigns WHERE deleted_at IS NOT NULL AND COALESCE(restorable,1)=1 AND purged_at IS NULL ORDER BY deleted_at DESC")
        table = "".join(f'<tr><td><a href="/campaigns/{_e(row["id"])}">{_e(row["name"])}</a></td><td>{_e(row["status"])}</td><td>{_e(row["created_at"])}</td></tr>' for row in rows) or '<tr><td colspan="3" class="muted">No campaigns yet.</td></tr>'
        archived_rows = "".join(
            f'<tr><td>{_e(row["name"])}</td><td>{_e(row["deleted_at"])}</td><td>{_e(_trash_retention_metadata(row["deleted_at"], row["purge_at"])[0])}<br><span class="muted">{_e(_trash_retention_metadata(row["deleted_at"], row["purge_at"])[1])} days remaining</span></td><td><form method="post" action="/campaigns/{_e(row["id"])}/restore"><button class="secondary">Restore Campaign</button></form></td></tr>'
            for row in archived
        )
        trash = f'<div class="card"><h2>Recently Deleted Campaigns</h2><p class="muted">Campaigns remain restorable for {trash_retention_days()} days, then are permanently purged unless minimal safety-history references must remain.</p><table><tr><th>Campaign</th><th>Archived</th><th>Permanently deletes</th><th>Action</th></tr>{archived_rows}</table></div>' if archived_rows else ''
        return f'<a class="button" href="/campaigns/new">Create Campaign</a><div class="card"><table><tr><th>Campaign</th><th>Status</th><th>Created</th></tr>{table}</table></div>{trash}'

    def campaign_form(self) -> str:
        """Render a first-run-safe, five-step Campaign Wizard.

        The normal path is external research upload, Template selection, draft
        review, TEST, and then a separately confirmed Production send.
        """
        accounts = [a for a in self.engine.list_email_accounts() if a["active"] and is_user_supported_email_provider(a.get("provider"))]
        verified_test_recipients = self.engine.list_test_recipients()
        templates = [t for t in self.engine.list_templates() if t["active"]]
        # Destination websites, optional notification channels, and manual
        # no-go lists remain available to historic data and internal APIs, but
        # are deliberately not campaign-wizard setup requirements.
        account_options = "".join(_option(a["id"], f'{a["name"]} — {a["email_address"]}') for a in accounts)
        test_recipient_options = '<option value="">Choose a verified Test Recipient</option>' + "".join(_option(item["id"], f'{item["display_name"]} — {item["email_address"]}') for item in verified_test_recipients if item["active"] and item["verification_status"] == "VERIFIED")
        template_options = '<option value="">Manual draft (no template)</option>' + "".join(_option(f'{t["id"]}:{t["version"]}', f'{t["name"]} (v{t["version"]})') for t in templates)
        email_connector = self.email_connector_fields("inline_email", include_names=False)
        safe_demo = '<div class="notice"><b>Safe Demo Mode</b><br>You can complete your first Campaign with Demo Email and uploaded research results or manually added leads. No external research account is required.</div>'
        country_options = '<option value="">Search or select a country</option>' + "".join(_option(code, item["name"]) for code, item in sorted(COUNTRY_REGISTRY.items(), key=lambda pair: pair[1]["name"]))
        target_step = f'<section class="wizard-step" data-wizard-step="1"><div class="card"><h2>1. Target Customer</h2><p class="muted">Answer four simple questions: where to look, who to find, what good-fit customers look like, and what to include or exclude.</p><label>Campaign Name<input name="name" required placeholder="e.g. California Golf Courses"></label><div class="target-section"><h3>Where</h3><label>Country<input id="country_search" class="country-search" type="search" placeholder="Search countries"><select id="country_code" name="country_code" required>{country_options}</select><input id="country_name" type="hidden" name="country"></label><label>Coverage<span class="muted">Choose the geographic coverage for this Campaign.</span></label><label><input type="radio" name="geography_scope" value="entire_country"> Use Entire Country</label><label><input type="radio" name="geography_scope" value="selected_regions" checked> Select Areas</label><div id="locations_group"><label id="location_search_label">Search Provinces / States / Regions<input id="location_search" type="search" placeholder="Search a location" autocomplete="off" aria-label="Search location"><span id="location_hint" class="muted">Choose a verified location. Results always show location type and hierarchy.</span></label><div id="location_navigator" class="location-navigator" aria-live="polite"></div><div id="location_results" class="location-results" role="listbox" aria-label="Location results"></div><button id="custom_area_toggle" class="secondary" type="button">+ Add Custom Area</button><div id="custom_area_group" hidden><label>Custom Area<input id="custom_area_input" type="text" placeholder="e.g. Bay Area"></label><label class="muted"><input id="custom_area_confirm" type="checkbox"> I understand this is an unverified Custom Area, not an administrative region.</label><button id="custom_area_add" class="secondary" type="button">Add Custom Area</button><p id="custom_area_error" class="muted"></p></div><p><b>Selected research areas</b></p><div id="selected_locations" class="selected-locations" aria-live="polite"></div><input id="geography_entities_json" type="hidden" name="geography_entities_json"><input id="regions_json" type="hidden" name="regions_json"><input id="cities_json" type="hidden" name="cities_json"><p id="coverage_summary" class="muted">Entire Country means all areas in the selected country.</p></div></div><div class="target-section"><h3>Who</h3><label>Customer Type<input name="customer_type" required placeholder="Golf Course"></label><p class="muted">Examples: Golf Course · Sports Stadium · Hotel · Distributor</p><label>Ideal Customer Profile<textarea name="icp_description" placeholder="Describe the type of customer you want to find.&#10;&#10;Commercial full-size golf courses with official websites. Prioritize private clubs and golf resorts."></textarea></label></div><div class="target-section"><h3>Filters &amp; Notes</h3><label>Include Criteria<div id="include_tags" class="tag-editor"><input id="include_input" type="text" placeholder="Add a criterion and press Enter" aria-label="Add include criterion"></div><input id="include_conditions_json" type="hidden" name="include_conditions_json"><button id="include_add" class="secondary" type="button">+ Add</button></label><label>Exclude Criteria<div id="exclude_tags" class="tag-editor"><input id="exclude_input" type="text" placeholder="Add a criterion and press Enter" aria-label="Add exclude criterion"></div><input id="exclude_conditions_json" type="hidden" name="exclude_conditions_json"><button id="exclude_add" class="secondary" type="button">+ Add</button></label><label>Additional Notes<textarea name="additional_target_notes" placeholder="Add any extra instructions that do not fit the fields above."></textarea></label></div></div></section>'
        geography_script = _geography_selector_script(client_selector_data())

        return f"""<style>
.location-results{{display:grid;gap:6px;margin:6px 0}}.location-result{{text-align:left;background:#fff;border:1px solid var(--line);padding:8px 10px}}.location-result span{{display:block;color:var(--muted);font-size:12px;margin-top:2px}}.location-actions{{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:7px}}.location-actions button{{margin:0;padding:6px 9px;font-size:13px}}.selected-locations{{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}}.location-chip{{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:999px;padding:4px 8px;background:#f7f9fc;font-size:12px}}.location-chip.unverified{{border-color:#c77d00;background:#fff8e6}}.location-chip button{{padding:0 4px;background:transparent;color:var(--ink)}}.wizard-progress{{display:flex;gap:8px;list-style:none;padding:0;margin:12px 0 20px;flex-wrap:wrap}}.wizard-progress li{{border:1px solid var(--line);border-radius:999px;padding:6px 10px;color:var(--muted);font-size:13px}}.wizard-progress li.active{{background:#eaf2ff;border-color:var(--brand);color:var(--brand);font-weight:700}}.wizard-step[hidden]{{display:none}}.wizard-actions{{display:flex;justify-content:space-between;gap:10px;margin-top:18px}}.inline-resource{{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}}.inline-resource summary{{cursor:pointer;font-weight:700;color:var(--brand)}}.target-section{{margin:14px 0;padding:16px;border:1px solid var(--line);border-radius:10px;background:#fff}}.target-section h3{{margin:0 0 6px;font-size:16px}}.tag-editor{{display:flex;flex-wrap:wrap;gap:6px;align-items:center;border:1px solid #d0d5dd;border-radius:7px;padding:7px;margin-top:5px;background:#fff}}.tag-editor input{{border:0;outline:0;flex:1;min-width:155px;padding:3px;margin:0}}.tag{{display:inline-flex;align-items:center;gap:5px;background:#eaf2ff;color:#1849a9;border-radius:999px;padding:4px 8px;font-size:13px}}.tag button{{background:transparent;color:#1849a9;border:0;padding:0;margin:0;font-size:16px;line-height:1}}.tag-choices{{display:flex;gap:6px;flex-wrap:wrap;margin-top:7px}}.tag-choice{{background:#fff;color:var(--brand);border:1px solid #b2ccff;margin:0;padding:5px 8px;font-size:13px}}.country-search{{margin-bottom:6px}}
</style>
<p class="muted">Create a Campaign from target through lead upload, Templates, drafts, TEST, review, and a separately confirmed Production send.</p>{safe_demo}
<form id="campaign_wizard" method="post" action="/campaigns" enctype="multipart/form-data" novalidate>
<ol class="wizard-progress" aria-label="Campaign setup progress"><li data-wizard-indicator="1" class="active">1 Target</li><li data-wizard-indicator="2">2 Get Leads</li><li data-wizard-indicator="3">3 Outreach</li><li data-wizard-indicator="4">4 Execution</li><li data-wizard-indicator="5">5 Review</li></ol>
{target_step}
<section class="wizard-step" data-wizard-step="2" hidden><div class="card"><h2>2. Get Leads</h2><p><b>Upload Research Results</b> from your external research as CSV/XLSX, or <b>Add Manually</b> after the Campaign is created.</p><input type="hidden" name="research_mode" value="research_workspace"><p><b>Recommended columns:</b> Company Name, Website, Country, Region / City, Contact Name, Contact Role, Email, Source URL, Notes.</p><p class="muted"><a href="/guide/research">How to Research Leads</a> · <a href="/research-template.csv">Download Research Excel Template</a></p><details><summary>Optional: upload starting research results now</summary><label>CSV or XLSX Upload<input type="file" name="research_file" accept=".csv,.xlsx"></label><label>Or Paste CSV Data<textarea name="research_csv" placeholder="Company Name,Website,Country,Region / City,Contact Name,Contact Role,Email,Source URL,Notes"></textarea></label></details><label>Requested Research Fields<input name="research_fields" value="Company Name, Website, Country, Region / City, Contact Name, Contact Role, Email, Source URL, Notes"></label><label>Custom Fields<input name="custom_research_fields"></label><label>Research Notes<textarea name="research_notes"></textarea></label></div></section>
<section class="wizard-step" data-wizard-step="3" hidden><div class="card"><h2>3. Outreach</h2><label>Draft Method<select name="email_mode"><option value="USER_TEMPLATE">User Template</option><option value="MANUAL_DRAFT">Manual Draft</option></select></label><label>Template<select id="template_choice" name="template_choice">{template_options}</select></label><details class="inline-resource"><summary>+ Create Template</summary><label>Template Name<input id="inline_template_name" placeholder="Intro email"></label><label>Subject<input id="inline_template_subject" placeholder="Hello {{{{company_name}}}}"></label><label>Body<textarea id="inline_template_body" placeholder="Hi {{{{first_name}}}},&#10;&#10;{{{{value_proposition}}}}"></textarea></label><p class="muted">Variables: <code>{{{{first_name}}}}</code>, <code>{{{{company_name}}}}</code>, <code>{{{{country}}}}</code>, and direct destination links from the selected Template.</p><button type="button" onclick="addCampaignResource('template')">Save &amp; Use Template</button><span id="inline_template_status" class="muted"></span></details><label>Recipient Role<input name="target_recipient_role"></label><label>Product / Service<input name="product_or_service"></label><label>Value Proposition<textarea name="value_proposition"></textarea></label><label>CTA<input name="cta" value="Would you be open to a short conversation?"></label></div></section>
<section class="wizard-step" data-wizard-step="4" hidden><div class="card"><h2>4. Execution</h2><label>Sender Account<select id="sender_account_id" name="sender_account_id"><option value="">No sender connected yet</option>{account_options}</select></label><p class="muted">Connect your own Gmail account. Production customer sending remains locked until Campaign review and confirmation.</p><details class="inline-resource"><summary>+ Connect Gmail</summary>{email_connector}<button type="button" id="inline_email_save_button" onclick="addCampaignResource('email')">Connect Gmail</button><span id="inline_email_status" class="muted"></span></details>{self.email_connector_script("inline_email", save_button_id="inline_email_save_button")}<h3>Test Recipient</h3><label>Verified Test Recipient<select id="test_recipient_id" name="test_recipient_id">{test_recipient_options}</select></label><p class="muted">Test emails only go to a verified Test Recipient. Real leads will not receive a Test email. <a href="/settings#test-recipients">Add or verify a Test Recipient in Settings</a>.</p><div id="demo_test_email_group" hidden><label>Developer / Demo-only recipient<input name="test_email" type="email" placeholder="you@example.test"></label><p class="muted">Demo Mode never connects to the internet and only accepts .test addresses.</p></div><p class="muted">Manage reusable assets and optional destination websites in <a href="/templates#advanced-template-resources">Templates → Advanced</a>. New Template links use their direct destination URLs.</p><div class="split"><p><b>Follow-up Rules</b><br><span class="muted">Disabled. Automatic real follow-up remains blocked.</span></p><p><b>Sending Limits</b><br><span class="muted">Campaign review and Production safeguards remain required.</span></p></div></div></section>
<section class="wizard-step" data-wizard-step="5" hidden><div class="card"><h2>5. Review</h2><p>Review your Campaign before creating it. A Campaign is created without sending email. Reusable Template resources are managed under Templates → Advanced.</p><dl id="wizard_review" class="muted"></dl><p><b>SAFETY:</b> Creating a Campaign never sends email. DEMO is simulated; TEST remains limited to a verified Test Recipient; Production is available only through the separately enabled, manually confirmed Production Pilot. Automatic Production follow-up is disabled.</p></div></section>
<div class="wizard-actions"><span><a class="button secondary" href="/campaigns">Cancel</a><button type="button" class="secondary" id="wizard_back" hidden>Back</button></span><span><button type="button" id="wizard_continue">Continue → Leads</button><button type="submit" id="wizard_submit" hidden>Create Campaign</button></span></div>
</form>
<script>
(() => {{
  const form = document.getElementById('campaign_wizard'); if (!form) return;
  let current = 1; const sections = [...form.querySelectorAll('[data-wizard-step]')];
  const back = document.getElementById('wizard_back'), next = document.getElementById('wizard_continue'), submit = document.getElementById('wizard_submit');
  const renderReview = () => {{ const value = name => form.elements[name]?.value || 'Not set'; document.getElementById('wizard_review').innerHTML = `<dt><b>Campaign</b></dt><dd>${{value('name')}}</dd><dt><b>Target</b></dt><dd>${{value('customer_type')}} · ${{value('country')}}</dd><dt><b>Get Leads</b></dt><dd>Upload research results or add leads manually after creation</dd><dt><b>Sender</b></dt><dd>${{form.elements.sender_account_id?.selectedOptions[0]?.textContent || 'None yet'}}</dd><dt><b>Template links</b></dt><dd>Direct destination URLs; optional reusable resources are under Templates → Advanced</dd>`; }};
  const show = step => {{ current = step; sections.forEach(section => section.hidden = Number(section.dataset.wizardStep) !== step); form.querySelectorAll('[data-wizard-indicator]').forEach(item => item.classList.toggle('active', Number(item.dataset.wizardIndicator) === step)); back.hidden = step === 1; next.hidden = step === 5; submit.hidden = step !== 5; if (step === 5) renderReview(); next.textContent = step === 1 ? 'Continue → Leads' : 'Continue'; window.scrollTo(0, 0); }};
  next.addEventListener('click', () => {{ const section = form.querySelector(`[data-wizard-step="${{current}}"]`); const required = [...section.querySelectorAll('[required]')]; if (required.some(input => !input.reportValidity())) return; show(Math.min(5, current + 1)); }});
  back.addEventListener('click', () => show(Math.max(1, current - 1))); show(1);
}})();
async function addCampaignResource(kind) {{
  const definitions = {{
    email: {{url:'/campaigns/inline-email', select:'sender_account_id', status:'inline_email_status', fields:{{provider:'inline_email_provider', name:'inline_email_name', email_address:'inline_email_email_address', google_app_password_advanced:'inline_email_google_app_password_advanced', mail_password:'inline_email_mail_password'}}}},
    template: {{url:'/campaigns/inline-template', select:'template_choice', status:'inline_template_status', fields:{{name:'inline_template_name', subject:'inline_template_subject', body:'inline_template_body'}}}},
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


    def campaign_geography_form(self, campaign_id: str) -> str:
        """Edit persisted geography without exposing unrelated Campaign settings."""
        config = self.engine.campaign(campaign_id)["config"]
        country_code = normalize_country_code(config.get("country_code") or config.get("country"))
        country_options = "".join(_option(code, item["name"], country_code) for code, item in sorted(COUNTRY_REGISTRY.items(), key=lambda pair: pair[1]["name"]))
        entire = config.get("geography_scope") == "entire_country"
        locations = config.get("selected_locations") or []
        geography_script = _geography_selector_script(client_selector_data(), initial_selected=locations)
        return f'''<style>
.location-results{{display:grid;gap:6px;margin:6px 0}}.location-result,.location-replacement{{background:#fff;border:1px solid var(--line);padding:10px;border-radius:8px}}.location-result span{{display:block;color:var(--muted);font-size:12px;margin-top:2px}}.location-actions,.location-current-actions{{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:7px}}.location-actions button,.location-current-actions button{{margin:0;padding:6px 9px;font-size:13px}}.location-navigator{{display:flex;gap:4px;align-items:center;flex-wrap:wrap;margin:8px 0}}.geography-crumb{{margin:0;padding:4px 7px;font-size:12px}}.geography-crumb.current{{font-weight:700}}.selected-locations{{display:grid;gap:8px;margin:8px 0}}.location-chip{{border:1px solid var(--line);border-radius:8px;padding:9px;background:#f7f9fc;font-size:13px}}.location-chip b,.location-chip small{{display:block}}.location-chip div button{{margin:7px 6px 0 0;padding:5px 9px;font-size:12px}}.location-chip.unverified{{border-color:#c77d00;background:#fff8e6}}
</style><div class="card"><p class="muted">Navigation changes only the explorer. Save Geography Scope is the only action here that persists a new campaign boundary; no email is sent.</p><form method="post" action="/campaigns/{_e(campaign_id)}/geography"><label>Country<input id="country_search" class="country-search" type="search" placeholder="Search countries"><select id="country_code" name="country_code" required>{country_options}</select><input id="country_name" type="hidden" name="country" value="{_e(config.get('country', ''))}"></label><label>Coverage</label><label><input type="radio" name="geography_scope" value="entire_country"{' checked' if entire else ''}> Use Entire Country</label><label><input type="radio" name="geography_scope" value="selected_regions"{' checked' if not entire else ''}> Select Areas</label><div id="locations_group"><label id="location_search_label">Search Provinces / States / Regions<input id="location_search" type="search" placeholder="Search a location" autocomplete="off" aria-label="Search location"><span id="location_hint" class="muted"></span></label><div id="location_navigator" class="location-navigator" aria-live="polite"></div><div id="location_results" class="location-results" role="listbox" aria-label="Location results"></div><button id="custom_area_toggle" class="secondary" type="button">+ Add Custom Area</button><div id="custom_area_group" hidden><label>Custom Area<input id="custom_area_input" type="text" placeholder="e.g. Bay Area"></label><label class="muted"><input id="custom_area_confirm" type="checkbox"> I understand this is an unverified Custom Area, not an administrative region.</label><button id="custom_area_add" class="secondary" type="button">Add Custom Area</button><p id="custom_area_error" class="muted"></p></div><p><b>Selected Research Areas</b></p><div id="selected_locations" class="selected-locations" aria-live="polite"></div><input id="geography_entities_json" type="hidden" name="geography_entities_json"><input id="regions_json" type="hidden" name="regions_json"><input id="cities_json" type="hidden" name="cities_json"><p id="coverage_summary" class="muted"></p></div><p><button>Save Geography Scope</button><a class="button secondary" href="/campaigns/{_e(campaign_id)}">Cancel</a></p></form></div>{geography_script}'''

    def update_campaign_geography(self, campaign_id: str, form: dict[str, str]) -> WebResponse:
        country_code = normalize_country_code(form.get("country_code") or form.get("country"))
        if not country_code:
            raise ValueError("Choose a valid country.")
        geography_scope = form.get("geography_scope", "selected_regions")
        if geography_scope not in {"entire_country", "selected_regions"}:
            raise ValueError("Choose a valid geography coverage.")
        structured = _json(form.get("geography_entities_json", ""), None)
        raw_locations: list[dict[str, Any] | str] = structured if isinstance(structured, list) else [*_form_list(form, "regions_json", "regions"), *_form_list(form, "cities_json", "cities")]
        selected_locations = [] if geography_scope == "entire_country" else normalize_locations(raw_locations, country_code)
        if geography_scope == "selected_regions" and not selected_locations:
            raise ValueError("Select at least one research area, or choose Use Entire Country.")
        result = self.engine.update_campaign_geography(campaign_id, country_code=country_code, geography_scope=geography_scope, selected_locations=selected_locations)
        notice = "Geography scope unchanged." if not result["changed"] else f"Geography scope updated; revalidated {result['revalidated']} lead records. Production approval requires a new review."
        return self.redirect(self._with_anchor(f"/campaigns/{campaign_id}?" + urlencode({"notice": notice}), "campaign-setup"))

    def campaign_drafts_card(self, campaign_id: str, campaign: dict[str, Any], drafts: list[dict[str, Any]]) -> str:
        # Render Draft lifecycle/history from the same eligibility resolver as writes.
        template = self.engine.resolve_active_campaign_template(campaign_id)
        history_statuses = {"draft", "DRAFT_INCOMPLETE", "test_sent"}
        history_by_company: dict[str, list[dict[str, Any]]] = {}
        for draft in drafts:
            if str(draft.get("status") or "") in history_statuses and draft.get("company_id"):
                history_by_company.setdefault(str(draft["company_id"]), []).append(draft)
        for entries in history_by_company.values():
            entries.sort(key=lambda entry: (str(entry.get("updated_at") or ""), str(entry.get("created_at") or "")), reverse=True)

        members = [dict(row) for row in self.db.fetchall(
            "SELECT c.id,c.company_name,ct.name AS contact_name,ct.business_email,ct.status AS contact_status FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.campaign_id=? ORDER BY c.company_name",
            (campaign_id,),
        )]
        member_ids = {str(member["id"]) for member in members}
        # Keep immutable Draft/Test history visible even if a later lifecycle
        # action removed the member from the active Campaign projection.
        for company_id in history_by_company:
            if company_id in member_ids:
                continue
            row = self.db.fetchone("SELECT id,company_name FROM companies WHERE id=?", (company_id,))
            if row:
                members.append({"id": row["id"], "company_name": row["company_name"], "contact_name": "", "business_email": "", "contact_status": ""})

        rows: list[str] = []
        eligible_count = 0
        for lead in members:
            company_id = str(lead["id"])
            eligibility = self.engine.resolve_draft_eligibility(campaign_id, company_id)
            history = history_by_company.get(company_id, [])
            unsent = next((item for item in history if item.get("status") in {"draft", "DRAFT_INCOMPLETE"}), None)
            tested = next((item for item in history if item.get("status") == "test_sent"), None)
            # The summary counts leads for which the page can actually offer
            # a Create Draft action. A persisted Draft or TEST delivery remains
            # visible as lifecycle history, not as a misleading "ready" lead.
            if eligibility["eligible"] and not unsent and not tested:
                eligible_count += 1
            contact = lead.get("contact_name") or (eligibility.get("lead") or {}).get("contact_name") or "No active contact"
            email = lead.get("business_email") or (eligibility.get("lead") or {}).get("business_email") or "No contact email"
            if unsent:
                edit = f'''<a class="button secondary" href="/campaigns/{_e(campaign_id)}/drafts/{_e(unsent['id'])}/edit">Edit</a>'''
                actions = f'''<a class="button secondary" href="/campaigns/{_e(campaign_id)}/preview?draft_id={_e(unsent['id'])}">Preview</a>{edit}<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/drafts/{_e(unsent['id'])}/reset"><button class="secondary">Reset Draft</button></form>'''
                subject, status = unsent.get("subject") or "", str(unsent.get("status") or "draft").replace("_", " ").title()
            elif tested:
                actions = f'''<a class="button secondary" href="/campaigns/{_e(campaign_id)}/preview?draft_id={_e(tested['id'])}">Preview Draft</a><span class="muted">TEST delivery recorded</span>'''
                subject, status = tested.get("subject") or "", "TEST sent"
            elif eligibility["eligible"]:
                actions = f'''<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/drafts/create"><input type="hidden" name="company_id" value="{_e(company_id)}"><button>Create Draft</button></form>'''
                subject, status = "—", "Ready to draft"
            else:
                reason = (eligibility.get("friendly_reasons") or ["This lead is not ready for drafting."])[0]
                actions = f'''<span class="muted">{_e(reason)}</span>'''
                subject, status = "—", "Not ready"
            rows.append(f'''<tr><td>{_e(lead['company_name'])}</td><td>{_e(contact)}</td><td>{_e(email)}</td><td>{_e(status)}</td><td>{_e(subject)}</td><td>{actions}</td></tr>''')

        table = "".join(rows) or '<tr><td colspan="6" class="muted">No Campaign leads or Draft history are available.</td></tr>'
        state = str(campaign.get("status") or "")
        bulk = ""
        template_notice = ""
        if not template:
            template_notice = f'''<div class="notice"><b>No outreach template assigned.</b><p>Select an active template before creating drafts. Existing drafts remain readable, but new Drafts, TEST eligibility, and Production readiness stay fail-closed until a usable Campaign template is assigned.</p><a class="button" href="/campaigns/{_e(campaign_id)}/templates/select">Select Template</a></div>'''
        elif eligible_count and state in {CampaignState.RESEARCHED, CampaignState.CONTACT_FOUND, CampaignState.CONTACT_NOT_FOUND}:
            bulk = '<p class="muted">Use Prepare Emails above to generate missing Drafts in one safe action.</p>'
        return f'''<div class="card" id="campaign-drafts"><h2>Outreach / Drafts</h2><p><b>Qualified Leads Ready for Drafting:</b> {eligible_count}</p><p class="muted">Draft eligibility is based on current Campaign membership, geography, qualification, contact/email, active Template, and safety gates. Imported, manual, and agent-derived leads use the same rules. Preview and editing are safe working steps: they do not send email, approve Production, or create a Production queue.</p>{template_notice}{bulk}<p><a class="button secondary" href="/campaigns/{_e(campaign_id)}/preview">Preview All Drafts</a></p><table><tr><th>Company</th><th>Contact</th><th>Lead Email</th><th>Draft Status</th><th>Subject</th><th>Actions</th></tr>{table}</table></div>'''

    def campaign_prepare_drafts_card(self, campaign_id: str) -> str:
        """Primary, ordinary-user bulk Draft preparation step (read-only on GET)."""
        summary = self.engine.bulk_draft_preparation(campaign_id)
        blocked = list(summary.get("blocked") or [])
        blockers = self.engine.draft_blocker_summary(blocked)
        ready = int(summary.get("ready") or 0)
        existing = len(summary.get("already_existing") or [])
        template_blocked = bool(summary.get("template_blocked"))
        if template_blocked:
            action = f'''<div class="notice"><b>Template needs attention.</b><p>Choose an active Template with completed variable mapping before emails can be prepared.</p><a class="button" href="/campaigns/{_e(campaign_id)}/templates/select">Choose Template</a></div>'''
        else:
            action = f'''<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/generate-drafts"><button>Generate Drafts</button></form>'''
        blocker_rows = "".join(
            f"<li>{_e(str(item['count']))} {_e(item['reason'])}</li>" for item in blockers
        )
        blocker_html = (
            f"<h3>{len(blocked)} lead{'s' if len(blocked) != 1 else ''} need review</h3><ul>{blocker_rows}</ul>"
            f'''<p><a class="button secondary" href="/leads?campaign={_e(campaign_id)}">Review Leads</a></p>'''
            if blocked else ""
        )
        after = ""
        if ready or existing:
            after = f'''<p><b>{ready} drafts ready</b></p><p><a class="button" href="/campaigns/{_e(campaign_id)}/draft-samples">Preview Samples</a> <a class="button secondary" href="#campaign-drafts">View All Drafts</a></p>'''
        return f'''<div class="card" id="campaign-prepare-emails"><h2>4. Prepare Emails</h2><p><b>{summary['eligible']} eligible lead{'s' if summary['eligible'] != 1 else ''}</b></p><div class="workflow-summary"><div><b>Ready for drafts</b><span>{ready}</span></div><div><b>Already ready</b><span>{existing}</span></div><div><b>Needs review</b><span>{len(blocked)}</span></div></div><p class="muted">Generate Drafts prepares local, personalized Draft snapshots only. It never sends email and preserves existing Draft, TEST, and Production history.</p>{action}{after}{blocker_html}</div>'''

    def campaign_sample_preview(self, campaign_id: str) -> str:
        """Read-only stable preview of at most five immutable Draft snapshots."""
        drafts = [draft for draft in self.engine.preview(campaign_id) if str(draft.get("status") or "") == "draft"][:5]
        if not drafts:
            return f'''<div id="draft-samples"><a class="button secondary" href="/campaigns/{_e(campaign_id)}#campaign-prepare-emails">Back to Campaign</a><div class="card"><h2>Preview Samples</h2><p>No ready Drafts are available yet. Generate Drafts first.</p></div></div>'''
        cards: list[str] = []
        for draft in drafts:
            lead = self.db.fetchone("SELECT company_name FROM companies WHERE id=?", (draft.get("company_id"),))
            company = str(lead["company_name"]) if lead else "Unknown company"
            if draft.get("html_body"):
                preview_body = str(draft["html_body"])
                for asset in _json(draft.get("asset_snapshot_json"), []):
                    preview_body = preview_body.replace(
                        "cid:" + str(asset.get("content_id") or ""),
                        f"/campaigns/{campaign_id}/drafts/{draft['id']}/assets/{asset.get('asset_id') or ''}",
                    )
            else:
                preview_body = "<pre>" + _e(draft.get("plain_body") or draft.get("body") or "") + "</pre>"
            cards.append(f'''<article class="card"><p><b>{_e(company)}</b><br><span class="muted">{_e(draft.get('recipient_email') or '')}</span></p><p><b>Subject:</b> {_e(draft.get('subject') or '')}</p><div class="email-preview" style="max-width:680px;background:#fff;border:1px solid #d7dce5;border-radius:8px;padding:28px;color:#20242a">{preview_body}</div><p><a class="button secondary" href="/campaigns/{_e(campaign_id)}/drafts/{_e(draft['id'])}/edit">Edit Draft</a> <a class="button secondary" href="/campaigns/{_e(campaign_id)}/preview?draft_id={_e(draft['id'])}">Open Full Draft</a></p></article>''')
        return f'''<div id="draft-samples"><a class="button secondary" href="/campaigns/{_e(campaign_id)}#campaign-prepare-emails">Back to Campaign</a><div class="card"><h2>Preview Samples</h2><p class="muted">Showing the first {len(drafts)} ready Draft{'s' if len(drafts) != 1 else ''} in stable Draft order. This preview is read-only.</p></div>{''.join(cards)}</div>'''

    def draft_rich_content_summary(self, campaign_id: str, draft: dict[str, Any]) -> str:
        '''Render a read-only, snapshot-bound Rich Email structure for Draft Edit.'''
        # The editor remains a simple subject/plain-body editor. This companion
        # view makes embedded images and destination-link blocks visible without
        # consulting the mutable current Template or exposing internal metadata.
        blocks = _json(draft.get("rich_content_snapshot_json"), [])
        if not isinstance(blocks, list) or not blocks:
            return ""
        snapshots = _json(draft.get("asset_snapshot_json"), [])
        asset_by_id = {
            str(item.get("asset_id") or ""): item
            for item in snapshots if isinstance(item, dict) and item.get("asset_id")
        } if isinstance(snapshots, list) else {}
        destination = _json(draft.get("destination_website_snapshot_json"), {})
        destination = destination if isinstance(destination, dict) else {}
        rendered_link_labels = [
            html.unescape(re.sub(r"<[^>]+>", "", value)).strip()
            for value in re.findall(r"<a\b[^>]*>(.*?)</a>", str(draft.get("html_body") or ""), flags=re.IGNORECASE | re.DOTALL)
        ]
        destination_index = 0
        entries: list[str] = []
        for index, raw_block in enumerate(blocks, start=1):
            if not isinstance(raw_block, dict):
                continue
            kind = str(raw_block.get("type") or "")
            if kind == "text":
                content = str(raw_block.get("content") or "").strip()
                excerpt = content if content else "Text is edited in the Body field above."
                entries.append(
                    f'''<article class="draft-rich-block"><div class="draft-rich-type">Text</div><h4>{index}. Text</h4><div class="draft-rich-text">{_e(excerpt)}</div></article>'''
                )
                continue
            if kind == "image":
                asset_id = str(raw_block.get("asset_id") or "")
                snapshot = asset_by_id.get(asset_id)
                label = str((snapshot or {}).get("display_name") or raw_block.get("alt_text") or "Embedded image")
                asset = self.engine.draft_snapshot_asset(campaign_id, str(draft.get("id") or ""), asset_id) if snapshot else None
                if asset:
                    src = f"/campaigns/{_e(campaign_id)}/drafts/{_e(draft.get('id') or '')}/assets/{_e(asset_id)}"
                    image = f'<img src="{src}" alt="{_e(str(raw_block.get("alt_text") or label))}" loading="lazy">'
                    status = ""
                else:
                    image = ""
                    status = '<p class="muted">This historical embedded image is no longer recoverable.</p>'
                entries.append(
                    f'''<article class="draft-rich-block"><div class="draft-rich-type">Embedded Image</div><h4>{index}. {_e(label)}</h4><p class="muted">Embedded image</p>{image}{status}</article>'''
                )
                continue
            if kind == "destination_link":
                snapshot_label = str(raw_block.get("label") or "Destination link")
                label = rendered_link_labels[destination_index] if destination_index < len(rendered_link_labels) else snapshot_label
                destination_index += 1
                destination_name = str(destination.get("name") or "Campaign destination")
                destination_url = str(destination.get("default_url") or "")
                url_line = f'<p class="muted">{_e(destination_url)}</p>' if destination_url else ""
                entries.append(
                    f'''<article class="draft-rich-block"><div class="draft-rich-type">Destination Link</div><h4>{index}. {_e(label)}</h4><p><b>Label:</b> {_e(label)}</p><p><b>Destination:</b> {_e(destination_name)}</p>{url_line}</article>'''
                )
        if not entries:
            return ""
        return f'''<section class="draft-rich-content" aria-label="Rich Email Content"><h3>Rich Email Content</h3><p class="muted draft-rich-content-intro">This read-only structure is pinned to this Draft snapshot. Use the Body field above to edit text; embedded images and destination links remain in their saved order.</p>{"".join(entries)}</section>'''

    def draft_edit_page(self, campaign_id: str, draft_id: str) -> str:
        '''Dedicated full-width editor for an immutable existing Draft snapshot.'''
        draft_row = self.db.fetchone(
            "SELECT * FROM outbound_messages WHERE id=? AND campaign_id=?", (draft_id, campaign_id)
        )
        if not draft_row:
            raise KeyError(draft_id)
        draft = dict(draft_row)
        campaign = self.engine.campaign(campaign_id)
        company = self.db.fetchone("SELECT company_name FROM companies WHERE id=?", (draft.get("company_id"),))
        contact = self.db.fetchone("SELECT name,business_email FROM contacts WHERE id=?", (draft.get("contact_id"),))
        template = self.db.fetchone(
            "SELECT t.name,tv.version FROM templates t JOIN template_versions tv ON tv.template_id=t.id AND tv.version=? WHERE t.id=?",
            (draft.get("template_version"), draft.get("template_id")),
        ) if draft.get("template_id") else None
        template_label = (f"{template['name']} · Version {template['version']}" if template else
                          (f"Template snapshot · Version {draft.get('template_version')}" if draft.get("template_version") else "Template snapshot"))
        editable = str(draft.get("status") or "") in {"draft", "DRAFT_INCOMPLETE"}
        meta = [
            ("Campaign", campaign.get("name") or ""),
            ("Company", company["company_name"] if company else "Historical company"),
            ("Contact", contact["name"] if contact and contact["name"] else "—"),
            ("Lead Email", contact["business_email"] if contact and contact["business_email"] else draft.get("recipient_email") or "—"),
            ("Template Snapshot", template_label),
            ("Draft Status", str(draft.get("status") or "").replace("_", " " ).title()),
        ]
        meta_html = "".join(f"<div><b>{_e(label)}</b><br>{_e(value)}</div>" for label, value in meta)
        rich_content = self.draft_rich_content_summary(campaign_id, draft)
        preview = f"/campaigns/{_e(campaign_id)}/preview?draft_id={_e(draft_id)}"
        back = f"/campaigns/{_e(campaign_id)}#campaign-drafts"
        if not editable:
            return f'''<div class="card draft-editor"><h2>Draft history is read-only</h2><p>This Draft has already been TEST sent or otherwise finalized. Editing it would rewrite historical content, so no changes can be saved here. Create a new Draft to make changes.</p><div class="draft-meta">{meta_html}</div>{rich_content}<div class="editor-actions"><a class="button secondary" href="{preview}">Preview Draft</a><a class="button secondary" href="{back}">Back to Campaign</a></div></div>'''
        # A Draft is a customer-specific snapshot. Render inherited variables for
        # editing so the operator sees "Hi Jason", not implementation placeholders.
        # The editor starts from this Draft's blocks and asset snapshot, never the
        # mutable active Template.
        blocks = self._editor_blocks(draft.get("rich_content_snapshot_json"), draft.get("body") or "")
        from .template_renderer import render_template
        values = self.engine._draft_render_values(draft)
        visible_blocks: list[dict[str, Any]] = []
        for block in blocks:
            item = dict(block)
            if item.get("type") == "text":
                item["content"] = render_template(str(item.get("content") or ""), values).text
            elif item.get("type") == "destination_link":
                item["label"] = render_template(str(item.get("label") or ""), values).text
            visible_blocks.append(item)
        editor = self.visual_email_editor(
            f"draft-editor-{draft_id}", visible_blocks,
            draft_context=(campaign_id, draft_id), asset_snapshot=draft.get("asset_snapshot_json"),
        )
        reset_action = f"/campaigns/{_e(campaign_id)}/drafts/{_e(draft_id)}/reset"
        return f'''<div class="card draft-editor"><h2>Edit Draft</h2><p class="muted">Editing loads this existing customer-specific Draft snapshot. Opening this page and Preview do not regenerate or save it.</p><div class="draft-meta">{meta_html}</div><form method="post" action="/campaigns/{_e(campaign_id)}/drafts/{_e(draft_id)}/edit"><label>Subject<input name="subject" value="{_e(draft.get('subject') or '')}" required></label>{editor}<div class="editor-actions"><button>Save Draft</button><a class="button secondary" href="{preview}">Preview</a><a class="button secondary" href="{back}">Back to Campaign</a></div></form><form method="post" action="{reset_action}" class="draft-reset-form" onsubmit="return confirm('Reset this unsent draft to the current selected template?\n\nYour draft-specific changes will be replaced.');"><p class="muted">Reset replaces this unsent Draft with the current Campaign Template while keeping this Draft’s history and identity.</p><button class="secondary" type="submit">Reset to Template</button></form></div>'''

    def _campaign_template_state(self, campaign_id: str) -> dict[str, Any]:
        """Project the Campaign's bound Template into plain-language UI state.

        The resolver remains the authority for a usable Template. The small
        fallback lookup only distinguishes an unassigned Template from an
        assigned version blocked by variable mapping or another fail-closed
        compatibility rule; it never makes an unusable version selectable.
        """
        campaign = self.engine.campaign(campaign_id)
        config = campaign.get("config") or {}
        active = self.engine.resolve_active_campaign_template(campaign_id)
        if active:
            return {"template": active, "status": "Ready", "assigned": True}
        template_id = str(config.get("template_id") or "").strip()
        try:
            version = int(config.get("template_version"))
        except (TypeError, ValueError):
            version = 0
        if not template_id or version <= 0:
            return {"template": None, "status": "Needs Setup", "assigned": False}
        row = self.db.fetchone(
            """SELECT t.id AS template_id,t.name,t.active AS template_active,
                      t.deleted_at AS template_deleted_at,t.purged_at AS template_purged_at,
                      tv.version,tv.subject_template,tv.body_template,tv.rich_content_json,
                      tv.variable_mappings_json
                 FROM templates t JOIN template_versions tv ON tv.template_id=t.id
                WHERE t.id=? AND tv.version=?""",
            (template_id, version),
        )
        if row:
            candidate = dict(row)
            try:
                mappings = stored_or_inferred_mappings(
                    candidate.get("subject_template"),
                    blocks_from_template(candidate),
                    candidate.get("variable_mappings_json"),
                )
            except (TypeError, ValueError, KeyError):
                mappings = []
            candidate["template_version"] = int(candidate.get("version") or version)
            if not mappings_complete(mappings):
                return {"template": candidate, "status": "Needs Variable Mapping", "assigned": True}
            return {"template": candidate, "status": "Needs Attention", "assigned": True}
        return {"template": None, "status": "Needs Setup", "assigned": True}

    def campaign_template_card(self, campaign_id: str) -> str:
        """Compact Campaign binding card; Template authoring stays in Templates."""
        state = self._campaign_template_state(campaign_id)
        template = state.get("template")
        if template and state["status"] == "Ready":
            return f"""<div class=\"card\" id=\"campaign-template\"><h2>Choose Template</h2><p class=\"muted\">Outreach Template</p><p><b>Template:</b> {_e(template['name'])}<br><b>Version:</b> Version {_e(template['template_version'])}</p><p><b>Variables:</b> <span class=\"status-ready\">Variables Ready</span></p><p><b>Subject:</b> {_e(template['subject_template'])}</p><p class=\"muted\">This Campaign uses the selected reusable Template. Template content, images, and links are managed in Templates.</p><a class=\"button secondary\" href=\"/campaigns/{_e(campaign_id)}/preview\">Preview</a> <a class=\"button secondary\" href=\"/campaigns/{_e(campaign_id)}/templates/select\">Change Template</a></div>"""
        if template:
            return f"""<div class=\"card\" id=\"campaign-template\"><h2>Choose Template</h2><p class=\"muted\">Outreach Template</p><p><b>Template:</b> {_e(template.get('name') or 'Selected Template')}<br><b>Version:</b> Version {_e(template.get('template_version') or template.get('version') or '')}</p><p><b>Variables:</b> <span class=\"status-blocked\">Needs Variable Mapping</span></p><p class=\"muted\">Map every detected variable in Templates before this Campaign can create personalized Drafts or send TEST.</p><a class=\"button secondary\" href=\"/campaigns/{_e(campaign_id)}/templates/select\">Change Template</a></div>"""
        return f"""<div class=\"card\" id=\"campaign-template\"><h2>Choose Template</h2><p class=\"muted\">Outreach Template</p><p><b>No outreach template assigned.</b></p><p class=\"muted\">Choose a reusable Template before reviewing or sending this Campaign.</p><a class=\"button\" href=\"/campaigns/{_e(campaign_id)}/templates/select\">Select Template</a> <a class=\"button secondary\" href=\"/templates\">Browse Templates</a></div>"""

    def campaign_template_selector(self, campaign_id: str) -> str:
        campaign = self.engine.campaign(campaign_id)
        if campaign.get("deleted_at"):
            raise ValueError("Restore this Campaign before assigning a template.")
        assigned = self.engine.resolve_active_campaign_template(campaign_id)
        templates = self.engine.list_templates(usable_only=False, include_archived=False)
        from .template_binding import resolve_template_version
        rendered_rows: list[str] = []
        for item in templates:
            candidate = resolve_template_version(self.db, item["id"], item["version"])
            if candidate:
                status = "Active"
                action = f'''<form method="post" action="/campaigns/{_e(campaign_id)}/templates/assign"><input type="hidden" name="template_id" value="{_e(item['id'])}"><input type="hidden" name="template_version" value="{_e(item['version'])}"><button>{'Assigned' if assigned and assigned['template_id'] == item['id'] and assigned['template_version'] == item['version'] else 'Assign to Campaign'}</button></form>'''
            elif item.get("variable_mapping_status") == "needs_mapping":
                status, action = "Needs Mapping", '<span class="muted">Map variables in Template Library first</span>'
            else:
                status, action = "Unavailable", '<span class="muted">Unavailable</span>'
            rendered_rows.append(f'''<tr><td>{_e(item['name'])}</td><td>v{_e(item['version'])}</td><td>{_e(item['subject_template'])}</td><td>{status}</td><td>{action}</td></tr>''')
        rows = "".join(rendered_rows) or '<tr><td colspan="5" class="muted">No active Template versions are available. Create one in the Template Library first.</td></tr>'
        current = (f'''<p><b>Current assignment:</b> {_e(assigned['name'])} · v{_e(assigned['template_version'])}</p>''' if assigned else '<p><b>Current assignment:</b> None</p>')
        return f'''<div class="card" id="campaign-template-selector"><h2>Select Outreach Template</h2><p><b>Campaign:</b> {_e(campaign['name'])}</p>{current}<p class="muted">Templates that need variable mapping stay visible for review, but cannot be assigned or used for personalized Drafts until every variable is mapped.</p><table><tr><th>Template Name</th><th>Version</th><th>Subject</th><th>Status</th><th>Action</th></tr>{rows}</table><p><a class="button secondary" href="/templates">Create Template in Library</a> <a class="button secondary" href="/campaigns/{_e(campaign_id)}#campaign-template">Back to Campaign</a></p></div>'''

    def _ready_sender_accounts(self) -> list[dict[str, Any]]:
        """Return only active Gmail senders with an explicit SMTP success."""
        ready: list[dict[str, Any]] = []
        for account in self.engine.list_email_accounts():
            if not account.get("active") or not is_user_supported_email_provider(account.get("provider")):
                continue
            if not str(account.get("credential_reference") or "").strip():
                continue
            status = _json(account.get("connection_status_json"), {})
            if status.get("send", {}).get("ok") is True:
                ready.append(account)
        return ready

    def _sender_summary(self, sender_account_id: str | None) -> tuple[str, dict[str, Any] | None]:
        if not sender_account_id:
            return "Sender not configured", None
        try:
            account = self.engine.email_account(str(sender_account_id))
        except (KeyError, ValueError):
            return "Sender account unavailable", None
        return f'{account.get("name") or account.get("email_address")} <{account.get("email_address")}>', account

    def campaign_sender_card(self, campaign_id: str, config: dict[str, Any]) -> str:
        """Render and persist the Campaign-scoped sender selection."""
        selected_id = str(config.get("sender_account_id") or "")
        selected_label, selected_account = self._sender_summary(selected_id)
        accounts = self._ready_sender_accounts()
        # Keep legacy Fake campaigns usable for hermetic DEMO fixtures without
        # exposing Fake/Demo as a selectable sender in the Gmail-only UI.
        selected_demo = bool(
            selected_account
            and str(selected_account.get("provider") or "").lower() == "fake"
            and bool(selected_account.get("active"))
            and str(config.get("email_test_mode") or "").upper() == "DEMO"
        )
        options = '<option value="">Choose a Gmail sender</option>' + ''.join(
            _option(str(account["id"]), f'{account["name"]} — {account["email_address"]}', selected_id)
            for account in accounts
        )
        warning = (
            '<p class="danger"><b>Current Sender is not ready.</b> '
            'Test Sending in Settings before using this Campaign.</p>'
            if selected_id and not selected_demo and not any(str(account["id"]) == selected_id for account in accounts)
            else ""
        )
        empty = (
            '<p class="muted">No active Gmail account with Sending ready is available. '
            'Connect and Test Sending in Settings first.</p>'
            if not accounts and not selected_demo else ""
        )
        current = (
            f'<p><b>Selected Sender:</b> {_e(selected_label)}</p>'
            if selected_id else
            '<p class="muted">No Sender Account is bound to this Campaign yet.</p>'
        )
        return f'''<div class="card" id="campaign-sender"><h2>Sender Account</h2>{current}{warning}{empty}<form method="post" action="/campaigns/{_e(campaign_id)}/sender"><label>Sender Account<select name="sender_account_id">{options}</select></label><p class="muted">Only an active Gmail / Google Workspace account with Sending ready can be selected for a restricted TEST email.</p><button>Save Sender</button></form></div>'''

    def _verified_test_recipients(self) -> list[dict[str, Any]]:
        """List only selectable real TEST destinations; never infer one."""
        return [
            recipient for recipient in self.engine.list_test_recipients()
            if str(recipient.get("verification_status") or "").upper() == "VERIFIED"
        ]

    def _bound_verified_test_recipient(self, config: dict[str, Any]) -> dict[str, Any] | None:
        recipient_id = str(config.get("test_recipient_id") or "").strip()
        if not recipient_id:
            return None
        try:
            return self.engine.test_recipient(recipient_id, verified=True)
        except ValueError:
            return None

    def campaign_test_recipient_card(self, campaign_id: str, config: dict[str, Any]) -> str:
        """Render the explicit Campaign-scoped verified Test Recipient binding."""
        if self._campaign_email_mode(config) == "DEMO":
            return ""
        selected_id = str(config.get("test_recipient_id") or "")
        selected = self._bound_verified_test_recipient(config)
        recipients = self._verified_test_recipients()
        options = '<option value="">Choose a verified Test Recipient</option>' + "".join(
            _option(str(recipient["id"]), f'{recipient["display_name"]} — {recipient["email_address"]} — VERIFIED', selected_id)
            for recipient in recipients
        )
        current = (
            f'<p><b>Selected Test Recipient:</b> {_e(selected["display_name"])} &lt;{_e(selected["email_address"])}&gt; — VERIFIED</p>'
            if selected else
            '<p class="muted">No verified Test Recipient is bound to this Campaign yet.</p>'
        )
        warning = (
            '<p class="danger"><b>Current Test Recipient is not eligible.</b> '
            'Choose an active verified Test Recipient before sending this TEST email.</p>'
            if selected_id and not selected else ""
        )
        empty = (
            '<p class="muted">No verified Test Recipients are available. '
            '<a href="/settings#test-recipients">Verify one in Settings → Test Recipients</a>.</p>'
            if not recipients else ""
        )
        return f"""<div class=\"card\" id=\"campaign-test-recipient\"><h2>Test Recipient</h2>{current}{warning}{empty}<form method=\"post\" action=\"/campaigns/{_e(campaign_id)}/test-recipient\"><label>Verified Test Recipient<select name=\"test_recipient_id\">{options}</select></label><p class=\"muted\">A TEST email is sent only to this explicitly selected verified Test Recipient. It never uses the intended lead or Sender email.</p><button>Save Test Recipient</button></form></div>"""

    def campaign_detail(self, campaign_id: str) -> str:
        """Render the Campaign as one clear, read-only workflow projection."""
        campaign = self.engine.campaign(campaign_id)
        config = campaign["config"]
        if campaign.get("deleted_at"):
            return f"""<div class="card"><h2>{_e(campaign["name"])} is archived</h2><p>This Campaign is in Recently Deleted. Historical Production Send Audit, replies, bounce records, redirects, and click history remain preserved.</p><p class="muted">Restore it before doing any new research, drafting, approval, or sending. A fresh Production review will be required.</p><form method="post" action="/campaigns/{_e(campaign_id)}/restore"><button>Restore Campaign</button></form><a class="button secondary" href="/campaigns">Back to Campaigns</a></div>"""

        workspace = self.engine.research_workspace(campaign_id)
        drafts = self.engine.preview(campaign_id)
        mode = self._campaign_email_mode(config)
        jobs = workspace["jobs"]
        active_jobs = [job for job in jobs if not job.get("retracted_at") and not str(job.get("status") or "").startswith("RETRACTED")]
        undone_jobs = [job for job in jobs if job.get("retracted_at") or str(job.get("status") or "").startswith("RETRACTED")]
        research_status = "Imported / manually added" if workspace["companies"] else "Waiting for uploaded results or manual leads"

        # Ordinary users bring externally researched results into the existing
        # Campaign lead workspace. Existing validation and safety gates run
        # unchanged after either upload or manual entry.
        upload_label = "Upload More Research Results" if workspace["companies"] else "Upload Research Results"
        upload_action = f"""<article class="workflow-choice"><h3>Upload Research Results</h3><p class="muted">Import external research results from a CSV or XLSX file. <a href="/research-template.csv">Download template</a>.</p><form method="post" action="/campaigns/{_e(campaign_id)}/import" enctype="multipart/form-data"><label>{_e(upload_label)}<input name="research_file" type="file" accept=".csv,.xlsx" required></label><button class="secondary">{_e(upload_label)}</button></form></article>"""
        manual_action = f"""<article class="workflow-choice"><h3>Add Manually</h3><p class="muted">Add one company to this Campaign’s existing Leads workspace.</p><details><summary class="button secondary">Add a Lead</summary><form method="post" action="/campaigns/{_e(campaign_id)}/manual-add"><label>Company Name<input name="company_name" required></label><label>Website<input name="website" type="url"></label><label>Country<input name="country" value="{_e(config.get("country", ""))}" required></label><label>Admin Level 1<input name="admin_level_1"></label><label>Admin Level 2<input name="admin_level_2"></label><label>City<input name="city"></label><label>Contact Name<input name="contact_name"></label><label>Contact Role<input name="contact_role"></label><label>Business Email<input name="business_email" type="email"></label><label>Description<textarea name="description"></textarea></label><button class="secondary">Add Company</button></form></details></article>"""

        source_names = [("WEB_RESEARCH", "Historical web research"), ("AGENT_DISCOVERY", "Historical discovery"), ("USER_UPLOAD", "Research upload"), ("MANUAL_ADD", "Manual"), ("AGENT_ENRICHMENT", "Historical enrichment")]
        source_summary = "".join(f'<li><b>{_e(label)}:</b> {workspace["sources"].get(key, 0)}</li>' for key, label in source_names)
        metrics = [("Companies", workspace["companies"]), ("In Scope", workspace["in_scope"]), ("Outside Geography", workspace["outside_geography"]), ("Needs Geography Review", workspace["geography_review"]), ("Qualified", workspace["qualified"]), ("Disqualified", workspace["disqualified"]), ("Needs Qualification Review", workspace["qualification_review"]), ("Contacts Found", workspace["contacts_found"])]
        metric_cards = "".join(f'<div class="metric"><b>{_e(label)}</b><strong>{_e(value)}</strong></div>' for label, value in metrics)

        def campaign_job_row(job: dict[str, Any], *, undone: bool = False) -> str:
            details = _json(job.get("details_json"), {})
            title = details.get("file") or str(job.get("job_type") or "Research job").replace("_", " ").title()
            status = "Undone" if undone else str(job.get("status") or "Unknown").replace("_", " ").title()
            target = "undone-research-jobs" if undone else "research-job-history"
            action = f'<a class="button secondary" href="/leads?campaign={_e(campaign_id)}#{target}">Open Leads</a>'
            outcomes = self._research_job_outcomes(details, restore_href=f'/leads?campaign={_e(campaign_id)}#recently-deleted-companies')
            return f'<tr><td>{_e(title)}</td><td>{_e(status)}</td><td>{_e(job.get("processed_count", 0))}</td><td>{outcomes}</td><td>{_e(job.get("started_at"))}</td><td>{action}</td></tr>'

        job_rows = "".join(campaign_job_row(job) for job in active_jobs) or '<tr><td colspan="6" class="muted">No active research actions yet.</td></tr>'
        undone_job_history = ""
        if undone_jobs:
            undone_rows = "".join(campaign_job_row(job, undone=True) for job in undone_jobs)
            undone_job_history = f'<details class="card" id="campaign-undone-research-jobs"><summary class="button secondary">Show {len(undone_jobs)} Undone Imports</summary><h2>Undone Research</h2><p class="muted">These jobs are hidden from the active workspace but remain restorable with their provenance and audit history preserved.</p><table><tr><th>Job</th><th>Status</th><th>Processed</th><th>Business Outcomes</th><th>Started</th><th>Action</th></tr>{undone_rows}</table></details>'

        config_obj = CampaignConfig.from_dict(config)
        website = self.engine.destination_website(config_obj)
        base_url = self.engine.resolve_destination_url(config_obj, config.get("country", ""))
        website_label = f'{website["name"]} — {base_url}' if website and base_url else (base_url or "Not set — research can continue")
        locations = config.get("selected_locations") or []
        paths = hierarchy_paths(locations) if locations else []
        geography_label = " | ".join(" → ".join(part for part in path) for path in paths) if paths else ("Entire Country" if config.get("geography_scope") == "entire_country" else ", ".join(config.get("admin_level_1") or []) or "No area selected")
        target_ready = bool(str(config.get("customer_type") or "").strip() and str(config.get("country") or "").strip() and geography_label != "No area selected")
        target_status = "Ready" if target_ready else "Needs Setup"
        include_label = "; ".join(str(item) for item in config.get("include_conditions") or []) or "—"
        exclude_label = "; ".join(str(item) for item in config.get("exclude_conditions") or []) or "—"
        no_go_ids = [str(item).strip() for item in config.get("no_go_list_ids") or [] if str(item).strip()]
        no_go_label = f"{len(no_go_ids)} configured" if no_go_ids else "—"
        target_rows = [("Campaign Name", campaign["name"]), ("Country", config.get("country") or "—"), ("Region / City", geography_label), ("Customer Type", config.get("customer_type") or "—"), ("Target Roles", config.get("target_recipient_role") or "—"), ("Include", include_label), ("Exclude", exclude_label), ("No-Go", no_go_label), ("Notes", config.get("additional_target_notes") or "—")]
        target_table = "".join(f'<tr><th>{_e(label)}</th><td>{_e(value)}</td></tr>' for label, value in target_rows)
        setup = [("Target", config.get("customer_type")), ("Country", config.get("country")), ("Research Area", geography_label), ("Coverage", "Entire Country" if config.get("geography_scope") == "entire_country" else "Specific Locations Only"), ("Leads", research_status), ("Email mode", mode + " MODE"), ("Test Recipient", self._campaign_test_recipient(config)), ("Destination URL", website_label)]
        setup_rows = "".join(f'<tr><th>{_e(key)}</th><td>{_e(value)}</td></tr>' for key, value in setup)

        template_state = self._campaign_template_state(campaign_id)
        template_card = self.campaign_template_card(campaign_id)
        selected_sender_label, selected_sender = self._sender_summary(config.get("sender_account_id"))
        sender_ready = any(str(account["id"]) == str(config.get("sender_account_id") or "") for account in self._ready_sender_accounts())
        if not sender_ready and selected_sender:
            sender_ready = str(selected_sender.get("provider") or "").lower() == "fake" and bool(selected_sender.get("active")) and mode == "DEMO"
        bound_recipient = self._bound_verified_test_recipient(config)
        recipient_ready = bool(bound_recipient) if mode != "DEMO" else bool(config.get("test_email"))
        recipient_label = (f'{bound_recipient["display_name"]} — VERIFIED' if bound_recipient else "No verified Test Recipient selected")
        ready_drafts = [draft for draft in drafts if str(draft.get("status") or "") == "draft"]
        tested_drafts = [draft for draft in drafts if str(draft.get("status") or "") == "test_sent"]
        production_readiness = self.engine.production_readiness(campaign_id)
        pilot_enabled = bool(production_readiness["checks"].get("production_pilot_enabled"))
        review_blockers: list[str] = []
        if not workspace["companies"]:
            review_blockers.append("No leads are available yet.")
        if workspace["geography_review"] or workspace["qualification_review"]:
            review_blockers.append("Some leads need review.")
        if template_state["status"] == "Needs Setup":
            review_blockers.append("Select a Template first.")
        elif template_state["status"] == "Needs Variable Mapping":
            review_blockers.append("Template needs variable mapping.")
        elif template_state["status"] != "Ready":
            review_blockers.append("Template needs attention.")
        if not sender_ready:
            review_blockers.append("Gmail sending needs attention.")
        if mode != "DEMO" and not recipient_ready:
            review_blockers.append("No verified Test Recipient is selected.")
        if not ready_drafts:
            review_blockers.append("No eligible Draft is available.")
        if not pilot_enabled:
            review_blockers.append("Production Pilot is required.")
        blocker_html = "".join(f'<li>{_e(item)}</li>' for item in review_blockers) or '<li>Everything needed for the current workflow is ready for review.</li>'
        preparation_summary = self.engine.bulk_draft_preparation(campaign_id)
        review_rows = [("Leads", f'{workspace["companies"]} total · {workspace["qualified"]} qualified'), ("Drafts Ready", f'{len(ready_drafts)} ready · {len(tested_drafts)} TEST sent'), ("Needs Review", str(len(preparation_summary.get("blocked") or []))), ("Template", template_state["status"]), ("Sender", "Ready" if sender_ready else "Needs Attention"), ("Test Recipient", recipient_label), ("Production Pilot", "Ready" if pilot_enabled else "Pilot Required")]
        review_table = "".join(f'<tr><th>{_e(label)}</th><td>{_e(value)}</td></tr>' for label, value in review_rows)

        current_website = self.engine.destination_website(config_obj)
        website_options = "".join(f'<option value="{_e(site["id"])}" {"selected" if current_website and site["id"] == current_website["id"] else ""}>{_e(site["name"])} — {_e(site["default_url"])}</option>' for site in self.engine.list_websites() if site.get("active") and not site.get("deleted_at") and not site.get("purged_at"))
        destination_card = f"""<div class="card" id="campaign-destination-website"><h2>Destination Website</h2><p><b>{_e(current_website["name"] + " — " + current_website["default_url"] if current_website else "No destination website assigned.")}</b></p><p class="muted">This is the campaign CTA destination. It is never taken from the customer official website.</p><form method="post" action="/campaigns/{_e(campaign_id)}/destination-website"><select name="destination_website_id"><option value="">No destination website</option>{website_options}</select><button>Save Destination Website</button></form><p><a class="button secondary" href="/templates#advanced-destination-websites">Manage Websites</a></p></div>"""
        sender_card = self.campaign_sender_card(campaign_id, config)
        test_recipient_card = self.campaign_test_recipient_card(campaign_id, config)
        drafts_card = self.campaign_drafts_card(campaign_id, campaign, drafts)
        production = self.production_card(campaign_id)
        geography_edit = f'<p><a class="button secondary" href="/campaigns/{_e(campaign_id)}/geography/edit">Edit Geography Scope</a></p>'
        test_status = "Ready to preview" if ready_drafts and sender_ready and recipient_ready and template_state["status"] == "Ready" else "Needs Review"
        production_status = "Ready" if production_readiness["ready"] else ("Pilot Required" if not pilot_enabled else "Blocked")

        return f"""<style>
#campaign-workflow{{display:grid;gap:16px}}.workflow-steps{{display:grid;grid-template-columns:repeat(7,minmax(110px,1fr));gap:8px;margin:12px 0 0;padding:0;list-style:none}}.workflow-steps a{{display:block;padding:9px;border:1px solid var(--line);border-radius:8px;background:#f8fafc;color:inherit;text-decoration:none;font-weight:700}}.workflow-steps span{{display:block;font-size:12px;color:var(--muted);font-weight:400;margin-top:3px}}.workflow-choice-grid{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}}.workflow-choice{{border:1px solid var(--line);border-radius:8px;padding:13px;background:#fff}}.workflow-choice h3{{margin-top:0}}.workflow-summary{{display:grid;grid-template-columns:repeat(4,minmax(130px,1fr));gap:8px}}.workflow-summary div{{border:1px solid var(--line);border-radius:8px;padding:10px;background:#f8fafc}}.workflow-summary b,.workflow-summary span{{display:block}}.status-ready{{color:#137333}}.status-blocked{{color:#a34000}}@media(max-width:800px){{.workflow-steps,.workflow-choice-grid,.workflow-summary{{grid-template-columns:1fr}}}}
</style><section id="campaign-workflow"><div class="card"><h2>{_e(campaign["name"])}</h2><p><b>Campaign workflow</b></p><ol class="workflow-steps"><li><a href="#campaign-target">1. Target<span>{_e(target_status)}</span></a></li><li><a href="#campaign-get-leads">2. Get Leads<span>{workspace["companies"]} total</span></a></li><li><a href="#campaign-template">3. Choose Template<span>{_e(template_state["status"])}</span></a></li><li><a href="#campaign-prepare-emails">4. Prepare Emails<span>{len(ready_drafts)} ready</span></a></li><li><a href="#campaign-review">5. Review<span>{"Needs Review" if review_blockers else "Ready"}</span></a></li><li><a href="#campaign-send-test">6. Send Test<span>{_e(test_status)}</span></a></li><li><a href="#campaign-send-campaign">7. Send Campaign<span>{_e(production_status)}</span></a></li></ol><p class="muted">Follow these steps in order. Leads are managed in Leads; reusable email content is managed in Templates; this Campaign keeps the selected resources and readiness together.</p><form method="post" action="/campaigns/{_e(campaign_id)}/archive"><button class="secondary">Archive Campaign</button></form></div><div class="card" id="campaign-target"><h2>1. Target</h2><p><b class="{"status-ready" if target_ready else "status-blocked"}">{_e(target_status)}</b></p><table>{target_table}</table>{geography_edit}</div><div class="card" id="campaign-get-leads"><h2>2. Get Leads</h2><p class="muted">Research externally, then upload CSV/XLSX results or add leads manually. Both choices use the same Campaign Leads workspace.</p><div class="workflow-choice-grid">{upload_action}{manual_action}</div><p><a class="button secondary" href="/guide/research">How to Research Leads</a></p><h3>Lead Summary</h3><div class="workflow-summary"><div><b>Total</b><span>{workspace["companies"]}</span></div><div><b>Qualified</b><span>{workspace["qualified"]}</span></div><div><b>Needs Geography Review</b><span>{workspace["geography_review"]}</span></div><div><b>Needs Qualification Review</b><span>{workspace["qualification_review"]}</span></div><div><b>Excluded</b><span>{workspace["disqualified"]}</span></div></div><p><a class="button secondary" href="/leads?campaign={_e(campaign_id)}">View Leads</a></p></div>{template_card}{self.campaign_prepare_drafts_card(campaign_id)}<div class="card" id="campaign-review"><h2>5. Review</h2><p class="muted">This is a plain-language summary of the current Campaign resources and safety gates.</p><table>{review_table}</table><h3>What needs attention</h3><ul>{blocker_html}</ul></div><div class="card" id="campaign-send-test"><h2>6. Send Test</h2><p><b class="{"status-ready" if test_status == "Ready to preview" else "status-blocked"}">{_e(test_status)}</b></p><p class="muted">Preview uses existing Draft snapshots. A TEST send remains restricted to the selected verified Test Recipient and still requires explicit confirmation.</p><p><a class="button" href="/campaigns/{_e(campaign_id)}/preview">Review Test Email</a></p><p><b>Sender:</b> {_e(selected_sender_label)} — {"Ready" if sender_ready else "Needs Attention"}<br><b>Test Recipient:</b> {_e(recipient_label)}</p></div><div class="card" id="campaign-send-campaign"><h2>7. Send Campaign</h2><p><b class="{"status-ready" if production_readiness["ready"] else "status-blocked"}">{_e(production_status)}</b></p><p class="muted">Production sending stays fail-closed. It requires the Production Pilot plus Campaign approval, reviewed recipients, sender readiness, qualified contacts, usable Template/Drafts, suppression checks, and final confirmation.</p><p><a class="button secondary" href="#production">Open Production Review</a></p></div><details class="card" id="campaign-advanced"><summary><b>Advanced details, activity, and history</b></summary><p class="muted">Use these existing operational and diagnostic tools when needed. They are secondary to the seven-step Campaign workflow above.</p><div class="card" id="campaign-research"><h2>Lead Overview</h2><p><b>Lead status:</b> {_e(research_status)}</p><div class="metrics">{metric_cards}</div><div><h3>Source history</h3><ul>{source_summary}</ul></div><p><a class="button secondary" href="/leads?campaign={_e(campaign_id)}">Open Leads</a></p></div><div class="card" id="campaign-research-history"><h2>Research Job History</h2><table><tr><th>Job</th><th>Status</th><th>Processed</th><th>Business Outcomes</th><th>Started</th><th>Action</th></tr>{job_rows}</table></div>{undone_job_history}{sender_card}{test_recipient_card}{destination_card}{drafts_card}<div class="card" id="follow-up"><h2>Follow-up</h2><p>Create a separate follow-up Campaign for eligible recipients only. It never sends automatically and uses the same Template, Draft, Test, Review, and Send safety flow.</p><form method="post" action="/campaigns/{_e(campaign_id)}/create-follow-up"><label>Follow-up Template (choose now or choose in the new Campaign)<select name="template_id"><option value="">Choose later</option>{"".join(_option(str(item["id"]), str(item["name"]), "") for item in self.engine.list_templates(usable_only=True, include_archived=False))}</select></label><button class="secondary">Create Follow-up</button></form></div>{production}<div class="card" id="campaign-setup"><h2>Campaign Setup</h2><table>{setup_rows}</table>{geography_edit}</div></details></section>"""

    def production_card(self, campaign_id: str) -> str:
        readiness = self.engine.production_readiness(campaign_id)
        recipients = self.engine.production_recipients(campaign_id)
        progress = self.engine.production_progress(campaign_id)
        check_rows = "".join(
            f"<li>{'✓' if ok else '✗'} {_e(key.replace('_', ' ').title())}</li>"
            for key, ok in readiness["checks"].items()
        )
        table_rows = []
        for row in recipients:
            action = "Deselect" if row["selected"] else "Select"
            next_value = "false" if row["selected"] else "true"
            table_rows.append(
                f'<tr><td>{_e(row.get("company_name") or "")}</td>'
                f'<td>{_e(row.get("contact_name") or "")}</td>'
                f'<td>{_e(row.get("recipient_email_snapshot") or "")}</td>'
                f'<td>{_e(row.get("country") or "")} / {_e(row.get("admin_level_1") or "")} / {_e(row.get("city") or "")}</td>'
                f'<td>{_e(row.get("customer_type") or "")}</td>'
                f'<td>{_e(row.get("qualification_status") or "")}</td>'
                f'<td>{_e(row.get("geography_status") or "")}</td>'
                f'<td>{_e(row.get("email_confidence") or "UNKNOWN")}</td>'
                f'<td>{_e(row.get("status") or "")}</td>'
                f'<td><form method="post" action="/campaigns/{_e(campaign_id)}/production-select">'
                f'<input type="hidden" name="queue_id" value="{_e(row["id"])}">'
                f'<input type="hidden" name="selected" value="{next_value}"><button class="secondary">{action}</button></form></td></tr>'
            )
        rows = "".join(table_rows) or '<tr><td colspan="10" class="muted">Build the review queue to see exact recipients.</td></tr>'
        campaign = self.engine.campaign(campaign_id)
        actions = f'<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/production-build-queue"><button>Review Recipients</button></form>'
        if recipients and not campaign.get("production_approved_at"):
            actions += f'<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/production-approve"><label>Type APPROVE PRODUCTION<input name="confirmation" required></label><button>Approve selected recipients</button></form>'
        if campaign.get("production_approved_at") and not campaign.get("production_paused_at"):
            actions += f'<form class="inline danger" method="post" action="/campaigns/{_e(campaign_id)}/production-send"><p><b>This email will be sent to a real external recipient.</b></p><label>Type SEND PRODUCTION<input name="confirmation" required></label><button>Send Campaign</button></form><form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/production-pause"><input type="hidden" name="paused" value="true"><button class="secondary">Pause Campaign</button></form>'
        elif campaign.get("production_paused_at"):
            actions += f'<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/production-pause"><input type="hidden" name="paused" value="false"><button>Resume Campaign</button></form>'
        reason = ", ".join(readiness["reasons"]) or "All readiness checks passed."
        progress_cards = "".join(f'<div class="metric"><span class="muted">{_e(label)}</span><b>{value}</b></div>' for label, value in (("Total", progress["total"]), ("Sent", progress["sent"]), ("Pending", progress["pending"]), ("Failed", progress["failed"]), ("Skipped / Suppressed", progress["skipped"]), ("Remaining", progress["remaining"])))
        return f'<div class="card" id="production"><h2>Ready to Send</h2><p><b>{"Ready for Production Pilot" if readiness["ready"] else "Not Ready"}</b></p><p class="muted">Campaign sending always needs a manually enabled Pilot, reviewed recipients, approval, and an explicit final confirmation.</p><div class="grid">{progress_cards}</div><h3>Safety Checks</h3><ul>{check_rows}</ul><p class="muted">{_e(reason)} Production remains fail-closed: sending requires reviewed recipients, approval, suppression rechecks, limits, and final confirmation.</p>{actions}<h3>Review Recipients</h3><table><tr><th>Company</th><th>Contact</th><th>Email</th><th>Location</th><th>Customer Type</th><th>Qualification</th><th>Geography</th><th>Email confidence</th><th>Queue</th><th>Action</th></tr>{rows}</table></div>'

    def campaign_preview(self, campaign_id: str, draft_id: str = "", error_message: str = "") -> str:
        campaign = self.engine.campaign(campaign_id); config = campaign["config"]; config_obj = CampaignConfig.from_dict(config)
        # Preview deliberately renders immutable Draft snapshots, but availability
        # of a new TEST send must use the same Campaign-scoped template resolver
        # as Draft creation and Production readiness.  A later deactivation or
        # deletion must never leave Preview implying that TEST is still allowed.
        active_template = self.engine.resolve_active_campaign_template(campaign_id)
        drafts = self.engine.preview(campaign_id)
        if draft_id:
            drafts = [draft for draft in drafts if draft["id"] == draft_id]
            if not drafts:
                raise KeyError(draft_id)
        mode = self._campaign_email_mode(config)
        recipient = self._campaign_test_recipient(config)
        recipient_record = self._bound_verified_test_recipient(config)
        recipient_ready = bool(recipient_record) if mode != "DEMO" else bool(config.get("test_email"))
        sender_label, _sender_account = self._sender_summary(config.get("sender_account_id"))
        # Current product UI only offers Gmail / Google Workspace senders.  A
        # historical Fake account can still render and run its explicit DEMO
        # fixture flow, but is never selectable for real TEST sending.
        sender_ready = any(
            str(account["id"]) == str(config.get("sender_account_id") or "")
            for account in self._ready_sender_accounts()
        )
        if not sender_ready and _sender_account:
            sender_ready = (
                str(_sender_account.get("provider") or "").lower() == "fake"
                and bool(_sender_account.get("active"))
                and mode == "DEMO"
            )
        cards: list[str] = []; website_required = False
        for draft in drafts:
            lead = self.db.fetchone("SELECT company_name,website,country FROM companies WHERE id=?", (draft["company_id"],))
            link = self.db.fetchone("SELECT destination_url FROM tracking_links WHERE tracking_url=?", (draft.get("tracking_url"),)) if draft.get("tracking_url") else None
            destination = link["destination_url"] if link else self.engine.resolve_destination_url(config_obj, lead["country"] if lead else config.get("country", ""))
            missing = _json(draft.get("missing_variables_json"), [])
            required = any(name in {"tracking_url", "tracked_website_url", "destination_website_url"} for name in missing)
            website_required = website_required or required
            website_notice = '<div class="danger"><b>WEBSITE_REQUIRED</b> — Add Your Website before Test Send because this draft requires a tracked link.</div>' if required else ''
            company = lead["company_name"] if lead else "Unknown company"
            if draft.get("html_body"):
                preview_body = str(draft["html_body"])
                for asset in _json(draft.get("asset_snapshot_json"), []):
                    preview_body = preview_body.replace(
                        "cid:" + str(asset.get("content_id") or ""),
                        f"/campaigns/{campaign_id}/drafts/{draft['id']}/assets/{asset.get('asset_id') or ''}",
                    )
            else:
                preview_body = "<pre>" + _e(draft["body"]) + "</pre>"
            card = f'''<div class="card"><p><b>{_e(mode)} MODE</b></p><p><b>Personalization based on:</b> {_e(company)}</p><p><b>From:</b> {_e(sender_label)}</p><p><b>Intended Lead Recipient:</b> {_e(draft["recipient_email"])}</p><p><b>TEST recipient:</b> {_e(recipient)}</p><p class="muted">TEST mode will send only to your verified Test Recipient. Real lead will NOT receive this email.</p><p><b>Customer Official Website (research):</b> {_e(lead["website"] if lead else "Unknown from Research")}</p><p><b>Your Website (destination):</b> {_e(destination or "Not configured")}</p><p><b>Destination link:</b> {_e(destination or "Not configured")}</p>{website_notice}<p><b>Subject:</b> {_e(draft["subject"])}</p><div class="email-preview" style="max-width:680px;background:#fff;border:1px solid #d7dce5;border-radius:8px;padding:28px;color:#20242a">{preview_body}</div>'''
            ready = bool(active_template) and not required and campaign["status"] == CampaignState.TEST_READY and draft["status"] == "draft" and recipient_ready and sender_ready
            if ready:
                card += f'''<form method="post" action="/campaigns/{_e(campaign_id)}/send-test"><input type="hidden" name="draft_id" value="{_e(draft["id"])}"><input type="hidden" name="sender_account_id" value="{_e(config.get("sender_account_id") or "")}"><input type="hidden" name="test_recipient_id" value="{_e(config.get("test_recipient_id") or "")}"><label>Type SEND TEST to confirm<input name="confirmation" required></label><button>Send this Test Email only</button></form>'''
            elif not sender_ready:
                card += '<div class="notice"><b>Choose a Gmail sender before sending this TEST email.</b> Select an active Sender Account with Sending ready above.</div>'
            elif not recipient_ready and mode != "DEMO":
                card += '<div class="notice"><b>TEST email is not ready yet.</b> Choose a verified Test Recipient before sending.</div>'
            else:
                card += '<div class="notice"><b>TEST email is not ready yet.</b> Complete the required Campaign setup before sending.</div>'
            card += '</div>'; cards.append(card)
        template_unavailable = (f'<div class="card danger"><b>Campaign template no longer usable.</b><p>This historical Draft remains readable, but TEST sending and Production remain blocked until this Campaign has an active, non-deleted, usable Template version assigned.</p><a class="button" href="/campaigns/{_e(campaign_id)}/templates/select">Select Template</a></div>' if drafts and not active_template else '')
        readiness = f'''<div class="card" id="test-readiness"><h2>TEST readiness</h2><ul><li>{"✓" if sender_ready else "✗"} Sender — {_e(sender_label)}</li><li>{"✓" if recipient_ready else "✗"} Test Recipient — {_e(recipient)}</li><li>{"✓" if active_template else "✗"} Template — {"Ready" if active_template else "Required"}</li><li>{"✓" if not website_required else "✗"} Draft links — {"Ready" if not website_required else "Required"}</li></ul></div>'''
        unavailable = '<div class="card muted">Test Send is unavailable until a usable Campaign Template, an explicit send-ready Gmail Sender, a verified Test Recipient, and complete drafts are configured.</div>' if drafts and not any('Send this Test Email only' in card for card in cards) else ''
        error = f'<div class="danger"><b>Test Send needs attention.</b> {_e(error_message)}</div>' if error_message else ''
        no_drafts = '<div class="card muted">No drafts yet.</div>'
        return f'<div id="campaign-preview"><a class="button secondary" href="/campaigns/{_e(campaign_id)}">Back to Campaign</a>{error}{self.campaign_sender_card(campaign_id, config)}{self.campaign_test_recipient_card(campaign_id, config)}{readiness}{template_unavailable}{"".join(cards) or no_drafts}{unavailable}</div>'

    def leads_page(self, campaign_id: str, view: str = "all") -> str:
        """Render one campaign-scoped, actionable Leads workspace.

        The workspace is intentionally a projection over the existing additive
        research pipeline.  It never creates a new lead store or weakens the
        geography/qualification gates used by upload and manual entry.
        """
        campaigns = [dict(row) for row in self.db.fetchall("SELECT id,name FROM campaigns WHERE deleted_at IS NULL ORDER BY created_at DESC")]
        if not campaigns:
            return '<div class="card"><h2>Leads</h2><p class="muted">Create a Campaign before adding leads.</p><a class="button" href="/campaigns/new">Create Campaign</a></div>'

        campaign_ids = {str(row["id"]) for row in campaigns}
        # A direct /leads visit is useful in a single-campaign local workspace;
        # multiple campaigns still receive a visible selector and a scoped
        # default rather than an accidental cross-campaign table.
        if campaign_id not in campaign_ids:
            campaign_id = str(campaigns[0]["id"])
        campaign = self.engine.campaign(campaign_id)
        config = campaign["config"]
        workspace = self.engine.research_workspace(campaign_id)
        has_companies = bool(workspace["companies"])
        view = view if view in {"all", "qualified", "review", "excluded"} else "all"
        lead_status = "Imported / manually added" if has_companies else "Waiting for uploaded results or manual leads"

        locations = config.get("selected_locations") or []
        paths = hierarchy_paths(locations) if locations else []
        geography_label = " + ".join(" › ".join(part for part in path if part) for path in paths)
        if not geography_label:
            geography_label = "Entire Country" if config.get("geography_scope") == "entire_country" else (", ".join(config.get("admin_level_1") or []) or "No area selected")

        selector = ""
        if len(campaigns) > 1:
            options = "".join(_option(str(item["id"]), str(item["name"]), campaign_id) for item in campaigns)
            selector = f'''<form method="get" class="inline"><label>Campaign<select name="campaign">{options}</select></label><button class="secondary">Switch Campaign</button></form>'''

        view_labels = {"all": "Existing Leads", "qualified": "Qualified", "review": "Needs Review", "excluded": "Excluded"}
        view_links = "".join(
            f'<a class="button {"" if view == key else "secondary"}" href="/leads?campaign={_e(campaign_id)}&view={key}">{label}</a>'
            for key, label in view_labels.items()
        )
        lead_nav = f"""<div class="card" id="lead-views"><h2>Leads</h2><p class="muted">Manage this Campaign’s externally researched results and manually added leads.</p>{view_links}</div>"""
        action_return = '<input type="hidden" name="return_to" value="research_workspace">'
        upload_label = "Upload More Research Results" if has_companies else "Upload Research Results"
        upload_action = f'''<form method="post" action="/campaigns/{_e(campaign_id)}/import" enctype="multipart/form-data">{action_return}<p class="muted">CSV or XLSX results from your external research workflow. <a href="/research-template.csv">Download template</a>.</p><label>{_e(upload_label)}<input name="research_file" type="file" accept=".csv,.xlsx" required></label><button class="secondary">{_e(upload_label)}</button></form>'''
        manual_label = "Add Company" if has_companies else "Add Manually"
        manual_action = f'''<details><summary class="button secondary">{_e(manual_label)}</summary><form method="post" action="/campaigns/{_e(campaign_id)}/manual-add">{action_return}<label>Company Name<input name="company_name" required></label><label>Official Website<input name="website" type="url"></label><fieldset><legend>Location</legend><label>Country<input name="country" value="{_e(config.get("country", ""))}" required></label><label>Admin Level 1<input name="admin_level_1"></label><label>Admin Level 2<input name="admin_level_2"></label><label>City / Local Area<input name="city"></label></fieldset><fieldset><legend>Contact information if known</legend><label>Contact Name<input name="contact_name"></label><label>Contact Role<input name="contact_role"></label><label>Business Email<input name="business_email" type="email"></label></fieldset><label>Notes<textarea name="description"></textarea></label><button class="secondary">Save Company</button></form></details>'''
        action_bar = f'<div class="card" id="research-actions"><h2>Get Leads</h2><div class="research-actions">{upload_action}{manual_action}</div><p>Need help preparing a list? <a class="button secondary" href="/guide/research">How to Research Leads</a></p></div>'

        metrics = [
            ("Companies", workspace["companies"]),
            ("In Scope", workspace["in_scope"]),
            ("Qualified", workspace["qualified"]),
            ("Disqualified", workspace["disqualified"]),
            ("Needs Review", workspace["geography_review"] + workspace["qualification_review"]),
            ("Contacts Found", workspace["contacts_found"]),
        ]
        metric_cards = "".join(f'<div class="metric"><b>{_e(label)}</b><strong>{_e(value)}</strong></div>' for label, value in metrics)
        overview = f'''<div class="card" id="research-overview"><h2>Lead Overview</h2><p><b>Status:</b> {_e(lead_status)}</p><div class="metrics">{metric_cards}</div></div>'''

        where, params = "WHERE cc.campaign_id=? AND cc.removed_at IS NULL", (campaign_id,)
        rows = self.db.fetchall(f'''SELECT cc.campaign_id,c.id company_id,c.company_name,COALESCE(cc.projected_country,c.country) AS country,COALESCE(cc.projected_admin_level_1,c.admin_level_1) AS admin_level_1,COALESCE(cc.projected_admin_level_2,c.admin_level_2) AS admin_level_2,COALESCE(cc.projected_city,c.city) AS city,c.website,cc.geography_status,cc.geography_reason AS geography_validation_reason,cc.qualification_status,cc.qualification_reason,cc.current_state,ct.name contact_name,ct.business_email,GROUP_CONCAT(DISTINCT crs.source_type) research_sources,CASE WHEN EXISTS (SELECT 1 FROM research_results rr WHERE rr.campaign_id=cc.campaign_id AND rr.company_id=c.id AND rr.status='CONFLICT') THEN 1 ELSE 0 END has_conflict FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id LEFT JOIN contacts ct ON ct.id=cc.contact_id LEFT JOIN company_research_sources crs ON crs.campaign_id=cc.campaign_id AND crs.company_id=cc.company_id AND crs.active=1 {where} GROUP BY cc.campaign_id,c.id ORDER BY c.company_name''', params)
        if view != "all":
            def matches_view(row: Any) -> bool:
                qualification = str(row["qualification_status"] or "").strip().lower()
                needs_review = bool(row["has_conflict"]) or str(row["geography_status"] or "").upper() == "GEOGRAPHY_UNVERIFIED" or qualification in {"needs_review", "uncertain"} or str(row["current_state"] or "").upper() == "HUMAN_REVIEW"
                if view == "qualified":
                    return qualification == "qualified"
                if view == "excluded":
                    return qualification in {"disqualified", "excluded"} or str(row["geography_status"] or "").upper() == "OUTSIDE_GEOGRAPHY"
                return needs_review
            rows = [row for row in rows if matches_view(row)]
        source_labels = {"WEB_RESEARCH": "Historical web research", "AGENT_DISCOVERY": "Historical discovery", "USER_UPLOAD": "Research upload", "MANUAL_ADD": "Manual", "AGENT_ENRICHMENT": "Historical enrichment", "MANUAL_EDIT": "Manual"}

        def source_text(row: Any) -> str:
            values = [source_labels.get(item, item) for item in (row["research_sources"] or "").split(",") if item]
            return " + ".join(dict.fromkeys(values)) or "Unknown"

        def qualification_text(row: Any) -> str:
            raw = str(row["qualification_status"] or "").strip().lower().replace(" ", "_")
            label = {
                "qualified": "QUALIFIED",
                "disqualified": "DISQUALIFIED",
                "excluded": "DISQUALIFIED",
                "needs_review": "NEEDS REVIEW",
                "uncertain": "NEEDS REVIEW",
            }.get(raw, raw.replace("_", " ").upper() or "NEEDS REVIEW")
            reason = str(row["qualification_reason"] or "").strip()
            return _e(label) + (f'<br><span class="muted">{_e(reason)}</span>' if reason else "")

        table_rows = []
        for row in rows:
            status = "CONFLICT / Needs Review" if row["has_conflict"] else row["current_state"]
            company_id = _e(row["company_id"])
            remove_action = f'''<details class="inline"><summary class="button secondary">Remove From Campaign</summary><p class="muted">Remove &ldquo;{_e(row["company_name"])}&rdquo; from this Campaign? Research source evidence and immutable history will be preserved.</p><form method="post" action="/campaigns/{_e(campaign_id)}/remove-company" data-return-anchor="research-companies"><input type="hidden" name="company_id" value="{company_id}"><input type="hidden" name="return_to" value="research_workspace"><button class="danger-button">Confirm Remove</button><a class="button secondary" href="#research-companies">Cancel</a></form></details>'''
            table_rows.append(f'<tr><td><input type="checkbox" class="active-company-checkbox" value="{company_id}" aria-label="Select {_e(row["company_name"])}"></td><td>{_e(row["company_name"])}</td><td>{_e(row["country"])} / {_e(row["admin_level_1"])} / {_e(row["admin_level_2"])} / {_e(row["city"])}</td><td>{_e(row["geography_status"])}<br><span class="muted">{_e(row["geography_validation_reason"])}</span></td><td>{_e(row["website"])}</td><td>{qualification_text(row)}</td><td>{_e(row["contact_name"])}<br><span class="muted">{_e(row["business_email"])}</span></td><td>{_e(status)}</td><td>{_e(source_text(row))}</td><td>{remove_action}</td></tr>')
        active_count = len(rows)
        bulk_controls = f'''<div class="bulk-actions"><button type="button" class="secondary" id="select-all-active-companies">Select All</button><form class="inline bulk-company-form" method="post" action="/campaigns/{_e(campaign_id)}/remove-selected" data-return-anchor="research-companies"><input type="hidden" name="company_ids" value=""><input type="hidden" name="return_to" value="research_workspace"><button class="danger-button">Remove Selected</button></form><form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/remove-all-companies" data-return-anchor="research-companies" onsubmit="return confirm('Remove all {active_count} active companies from this Campaign? They will remain restorable for {trash_retention_days()} days.');"><input type="hidden" name="return_to" value="research_workspace"><button class="danger-button">Remove All Active Companies ({active_count})</button></form></div>'''
        if table_rows:
            results = f'<div class="card" id="research-companies"><p class="muted">All Agent, Upload, Manual, and Enrichment records shown below belong only to this Campaign. Geography validation remains a hard boundary: IN_SCOPE can proceed, OUTSIDE_GEOGRAPHY cannot, and GEOGRAPHY_UNVERIFIED needs review.</p>{bulk_controls}<table><tr><th>Select</th><th>Company</th><th>Location</th><th>Geography Boundary</th><th>Official Website</th><th>Qualification</th><th>Contact</th><th>Research status</th><th>Source</th><th>Actions</th></tr>{"".join(table_rows)}</table></div>'
        else:
            results = f'''<div class="card" id="research-companies"><h2>No companies yet.</h2><p>Let the Agent research matching companies, upload your own research, or add a company manually.</p></div>'''

        editor = ""
        if rows:
            options = "".join(_option(str(row["company_id"]), str(row["company_name"])) for row in rows)
            editor = f'<details class="card"><summary class="button secondary">Manual Research Correction</summary><form method="post" action="/leads/research"><input type="hidden" name="campaign_id" value="{_e(campaign_id)}"><label>Company<select name="company">{options}</select></label><label>Field<input name="field_name" required></label><label>Value<textarea name="value"></textarea></label><label>Evidence URL<input name="source_url" type="url"></label><label>Status<select name="status"><option>PROVIDED</option><option>VERIFIED_PUBLIC</option><option>SUPPORTED</option><option>INFERRED</option><option>UNKNOWN</option></select></label><label>Note<input name="note"></label><button>Save Research Fact</button></form></details>'

        jobs = workspace["jobs"]
        active_jobs = [job for job in jobs if not job.get("retracted_at") and not str(job.get("status") or "").startswith("RETRACTED")]
        undone_jobs = [job for job in jobs if job.get("retracted_at") or str(job.get("status") or "").startswith("RETRACTED")]

        def job_row(job: dict[str, Any], *, undone: bool = False) -> str:
            details = _json(job.get("details_json"), {})
            filename = str(details.get("file") or "") if isinstance(details, dict) else ""
            title = job.get("job_type", "") + (f" — {filename}" if filename else "")
            user_job = job.get("job_type") in {"USER_UPLOAD", "MANUAL_ADD"}
            view_label = "View Import" if job.get("job_type") == "USER_UPLOAD" else "View Results"
            view_results = f'<a class="button secondary" href="#research-companies">{view_label}</a>'
            status = "Undone" if undone else str(job.get("status") or "").replace("_", " ").title()
            if undone:
                action = f'{view_results}<form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/restore-import" data-return-anchor="undone-research-jobs"><input type="hidden" name="job_id" value="{_e(job["id"])}"><input type="hidden" name="return_to" value="research_workspace"><input type="hidden" name="return_anchor" value="undone-research-jobs"><button class="secondary">Restore Import</button></form>'
            elif user_job:
                label = "Undo Import" if job.get("job_type") == "USER_UPLOAD" else "Undo Manual Add"
                preview = self.engine.import_undo_preview(campaign_id, str(job["id"]))
                summary = (
                    '<ul class="muted">'
                    f'<li>Import rows: {_e(preview["records"])}</li>'
                    f'<li>Will disappear from active workspace: {_e(preview["will_leave_active_workspace"])}</li>'
                    f'<li>Merged companies preserved: {_e(preview["merged_companies_preserved"])}</li>'
                    '<li>Historical audit preserved: Yes</li>'
                    '</ul>'
                )
                action = f'{view_results}<details class="inline"><summary class="button secondary">{label}</summary>{summary}<p class="muted">This retracts only this job’s contribution. Other active sources remain available.</p><form method="post" action="/campaigns/{_e(campaign_id)}/undo-import" data-return-anchor="research-job-history"><input type="hidden" name="job_id" value="{_e(job["id"])}"><input type="hidden" name="return_to" value="research_workspace"><input type="hidden" name="return_anchor" value="research-job-history"><button class="danger-button">Confirm {label}</button></form></details>'
            else:
                action = view_results
            outcomes = self._research_job_outcomes(details, restore_href="#recently-deleted-companies")
            return f'<tr><td>{_e(title)}</td><td>{_e(status)}</td><td>{_e(job.get("processed_count", 0))}</td><td>{outcomes}</td><td>{action}</td></tr>'

        active_rows = "".join(job_row(job) for job in active_jobs) or '<tr><td colspan="5" class="muted">No active research actions yet.</td></tr>'
        job_history = f'<div class="card" id="research-job-history"><h2>Research Job History</h2><table><tr><th>Job</th><th>Status</th><th>Processed</th><th>Business Outcomes</th><th>Actions</th></tr>{active_rows}</table></div>'
        undone_history = ""
        if undone_jobs:
            undone_rows = "".join(job_row(job, undone=True) for job in undone_jobs)
            undone_history = f'<details class="card" id="undone-research-jobs"><summary class="button secondary">Show {len(undone_jobs)} Undone Imports</summary><h2>Undone Research</h2><p class="muted">These jobs are hidden from the active workspace but remain restorable. Audit and provenance history are preserved.</p><table><tr><th>Job</th><th>Status</th><th>Processed</th><th>Business Outcomes</th><th>Actions</th></tr>{undone_rows}</table></details>'
        removed = self.engine.removed_companies(campaign_id)
        removed_rows = "".join(f'<tr><td><input type="checkbox" class="deleted-company-checkbox" value="{_e(item["id"])}" aria-label="Select {_e(item["company_name"])}"></td><td>{_e(item["company_name"])}</td><td>{_e(item.get("removed_reason") or "Removed by user")}</td><td>{_e(item.get("removed_at"))}</td><td>{_e(item.get("permanent_delete_at"))}<br><span class="muted">{_e(item.get("days_remaining"))} days remaining</span></td><td><form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/restore-company" data-return-anchor="recently-deleted-companies"><input type="hidden" name="company_id" value="{_e(item["id"])}"><input type="hidden" name="return_to" value="research_workspace"><button class="secondary">Restore to Campaign</button></form></td></tr>' for item in removed)
        deleted_count = len(removed)
        trash_controls = f'''<div class="bulk-actions"><button type="button" class="secondary" id="select-all-deleted-companies">Select All</button><form class="inline bulk-deleted-company-form" method="post" action="/campaigns/{_e(campaign_id)}/restore-selected" data-return-anchor="recently-deleted-companies"><input type="hidden" name="company_ids" value=""><input type="hidden" name="return_to" value="research_workspace"><button class="secondary">Restore Selected</button></form><form class="inline" method="post" action="/campaigns/{_e(campaign_id)}/restore-all-companies" data-return-anchor="recently-deleted-companies"><input type="hidden" name="return_to" value="research_workspace"><button class="secondary">Restore All {deleted_count}</button></form></div>'''
        trash = f'<div class="card" id="recently-deleted-companies"><h2>Recently Deleted Companies</h2><p class="muted">Removed companies remain restorable for {trash_retention_days()} days, then are permanently purged. Protected production, suppression, reply, and tracking history is never deleted.</p>{trash_controls}<table><tr><th>Select</th><th>Company</th><th>Reason</th><th>Removed</th><th>Permanently deletes</th><th>Action</th></tr>{removed_rows or "<tr><td colspan=\"6\" class=\"muted\">No recently deleted companies.</td></tr>"}</table></div>'
        selection_script = """<script>
(() => {
  const values = selector => [...document.querySelectorAll(selector + ':checked')].map(item => item.value);
  const sync = (form, selector) => { const field = form.querySelector('input[name=\"company_ids\"]'); if (field) field.value = values(selector).join(','); };
  const wire = (buttonId, checkboxSelector) => { const button = document.getElementById(buttonId); if (!button) return; button.addEventListener('click', () => { const boxes = [...document.querySelectorAll(checkboxSelector)]; const checked = boxes.length > 0 && boxes.some(box => !box.checked); boxes.forEach(box => { box.checked = checked; }); }); };
  wire('select-all-active-companies', '.active-company-checkbox');
  wire('select-all-deleted-companies', '.deleted-company-checkbox');
  document.querySelectorAll('.bulk-company-form').forEach(form => form.addEventListener('submit', () => sync(form, '.active-company-checkbox')));
  document.querySelectorAll('.bulk-deleted-company-form').forEach(form => form.addEventListener('submit', () => sync(form, '.deleted-company-checkbox')));
})();
</script>"""
        context = f'''<div class="card"><h2>Lead workspace</h2><p><b>Campaign:</b> {_e(campaign["name"])}</p><p><b>Geography:</b> {_e(geography_label)}</p><p><b>Customer Type:</b> {_e(config.get("customer_type", ""))}</p>{selector}</div>'''
        return f"{lead_nav}{context}{action_bar}{overview}{results}{editor}{job_history}{undone_history}{trash}{selection_script}"

    def _reply_categories(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        where = "WHERE active=1" if active_only else ""
        rows = self.db.fetchall(f"SELECT * FROM reply_categories {where} ORDER BY display_order ASC, display_name COLLATE NOCASE ASC")
        if rows:
            return [dict(row) for row in rows]
        return [{"key": key, "display_name": reply_category_label(key), "is_system": 1, "active": 1,
                 "default_followup_action": "NO_ACTION", "exclusion_behavior": "FOLLOWUP_ONLY"} for key in REPLY_CATEGORIES]

    def _reply_category_label(self, category: str | None) -> str:
        key = str(category or "").upper()
        row = self.db.fetchone("SELECT display_name FROM reply_categories WHERE key=?", (key,))
        return str(row["display_name"]) if row else reply_category_label(key)

    def _reply_filter_categories(self, values: dict[str, str]) -> list[str]:
        allowed = {str(row["key"]) for row in self._reply_categories()}
        selected = [key.removeprefix("include_") for key, value in values.items() if key.startswith("include_") and value]
        selected.extend(_csv(values.get("categories", "")))
        category = str(values.get("category") or "").strip().upper()
        if category and category != "ALL":
            selected.append(category)
        return [item for item in dict.fromkeys(item.upper() for item in selected) if item in allowed]

    def _reply_records(self, values: dict[str, str]) -> list[dict[str, Any]]:
        """Read-only Reply projection pinned to the historical outbound snapshot."""
        rows = self.db.fetchall("""
            SELECT im.id,im.campaign_id,im.company_id,im.contact_id,im.outbound_message_id,im.received_at,im.sender_email,
                   im.subject,im.body,im.clean_reply_text,im.delivery_mode,rc.intent,rc.category,rc.source AS classification_source,
                   c.name AS campaign_name,co.company_name,ct.name AS contact_name,
                   COALESCE(linked.id,fallback.id) AS resolved_outbound_id,
                   COALESCE(linked.subject,fallback.subject,im.subject) AS original_subject,
                   COALESCE(linked.recipient_email,fallback.recipient_email) AS recipient_email,
                   COALESCE(linked.template_id,fallback.template_id) AS template_id,
                   COALESCE(linked.template_version,fallback.template_version) AS template_version,
                   COALESCE(linked.template_name_snapshot,fallback.template_name_snapshot,tl.name,tf.name) AS template_name,
                   COALESCE(linked.outreach_round,fallback.outreach_round,1) AS outreach_round,
                   COALESCE(linked.sent_at,fallback.sent_at,linked.created_at,fallback.created_at) AS sent_at
            FROM inbound_messages im
            LEFT JOIN reply_classifications rc ON rc.inbound_message_id=im.id
            LEFT JOIN campaigns c ON c.id=im.campaign_id
            LEFT JOIN companies co ON co.id=im.company_id
            LEFT JOIN contacts ct ON ct.id=im.contact_id
            LEFT JOIN outbound_messages linked ON linked.id=im.outbound_message_id
            LEFT JOIN templates tl ON tl.id=linked.template_id
            LEFT JOIN outbound_messages fallback ON fallback.id=(
                SELECT om2.id FROM outbound_messages om2
                 WHERE om2.campaign_id=im.campaign_id
                   AND (om2.contact_id=im.contact_id OR lower(om2.recipient_email)=lower(im.sender_email))
                   AND COALESCE(om2.sent_at,om2.created_at)<=im.received_at
                 ORDER BY COALESCE(om2.sent_at,om2.created_at) DESC, om2.id DESC LIMIT 1
            )
            LEFT JOIN templates tf ON tf.id=fallback.template_id
            ORDER BY im.received_at DESC, im.id DESC
        """)
        campaign = str(values.get("campaign") or "").strip()
        template = str(values.get("template") or "").strip()
        outreach_round = str(values.get("outreach_round") or "").strip()
        date_from = str(values.get("date_from") or "").strip()
        date_to = str(values.get("date_to") or "").strip()
        categories = set(self._reply_filter_categories(values))
        search = str(values.get("search") or "").strip().lower()
        any_terms = [term.lower() for term in _csv(values.get("contains_any", ""))]
        all_terms = [term.lower() for term in _csv(values.get("contains_all", ""))]
        output: list[dict[str, Any]] = []
        for source in rows:
            row = dict(source)
            clean = str(row.get("clean_reply_text") or "").strip() or AccountEmailRouter.extract_clean_reply_text(row.get("body") or "")
            row["clean_reply_text"] = clean
            row["subject"] = AccountEmailRouter.decode_mime_subject(str(row.get("subject") or ""))
            row["original_subject"] = AccountEmailRouter.decode_mime_subject(str(row.get("original_subject") or ""))
            stored_category = str(row.get("category") or "").upper()
            # Stored custom category keys are authoritative historical results;
            # only unrecognized legacy/provider labels need canonical fallback.
            known_category = self.db.fetchone("SELECT key FROM reply_categories WHERE key=?", (stored_category,)) if stored_category else None
            row["category"] = stored_category if known_category else canonical_reply_category(stored_category or row.get("intent"))
            row["classification_source"] = str(row.get("classification_source") or "automatic")
            row["template_label"] = str(row.get("template_name") or "Historical email (template unavailable)")
            if row.get("template_version"):
                row["template_label"] += f" — v{row['template_version']}"
            row["round_label"] = "Initial Outreach" if int(row.get("outreach_round") or 1) <= 1 else f"Follow-up Round {row['outreach_round']}"
            received = str(row.get("received_at") or "")
            if campaign and row.get("campaign_id") != campaign:
                continue
            if template:
                template_key = self._reply_template_key(row)
                if template not in {str(row.get("resolved_outbound_id") or ""), template_key}:
                    continue
            if outreach_round and str(row.get("outreach_round") or 1) != outreach_round:
                continue
            if date_from and received[:10] < date_from:
                continue
            if date_to and received[:10] > date_to:
                continue
            if categories and row["category"] not in categories:
                continue
            searchable = "\n".join((str(row.get("sender_email") or ""), str(row.get("subject") or ""), clean,
                                      str(row.get("company_name") or ""), str(row.get("template_label") or ""))).lower()
            if search and search not in searchable:
                continue
            clean_lower = clean.lower()
            if any_terms and not any(term in clean_lower for term in any_terms):
                continue
            if all_terms and not all(term in clean_lower for term in all_terms):
                continue
            output.append(row)
        return output

    @staticmethod
    def _reply_filter_query(values: dict[str, str]) -> str:
        allowed = {"campaign", "template", "outreach_round", "date_from", "date_to", "category", "search", "contains_any", "contains_all", "preview", "rule_preview"}
        kept = {key: value for key, value in values.items() if value and (key in allowed or key.startswith("include_"))}
        return urlencode(kept)

    @staticmethod
    def _reply_template_key(row: dict[str, Any]) -> str:
        """Stable human-readable sent-email identity used by Reply filters.

        The historical outbound id remains accepted for compatibility with old
        links/API callers, but the ordinary UI uses this identity rather than
        exposing storage ids as the main filter value.
        """
        return "|".join((str(row.get("template_name") or "Historical email"),
                         str(row.get("template_version") or ""),
                         str(row.get("outreach_round") or 1)))

    def _reply_template_options(self, rows: list[dict[str, Any]], selected: str = "") -> str:
        seen: dict[str, str] = {}
        for row in rows:
            if not row.get("resolved_outbound_id"):
                continue
            key = self._reply_template_key(row)
            seen.setdefault(key, str(row["template_label"]))
        return "".join(_option(key, label, selected) for key, label in seen.items())

    def _reply_scope_from_template_filter(self, value: str) -> dict[str, Any]:
        """Resolve a UI sent-email selector to immutable template scope fields."""
        value = str(value or "").strip()
        if not value:
            return {}
        # Current UI values are name|version|round; resolve only against
        # historical outbound snapshots so renamed live templates cannot alter
        # the meaning of a saved rule. Old outbound-id callers remain valid.
        row = self.db.fetchone("SELECT template_id,template_version,outreach_round FROM outbound_messages WHERE id=?", (value,))
        if row:
            return {"template_id": row["template_id"], "template_version": row["template_version"], "outreach_round": row["outreach_round"]}
        parts = value.split("|")
        if len(parts) != 3:
            return {}
        name, version, round_value = parts
        row = self.db.fetchone("""SELECT template_id,template_version,outreach_round FROM outbound_messages
            WHERE COALESCE(template_name_snapshot,'Historical email')=? AND COALESCE(template_version,0)=? AND COALESCE(outreach_round,1)=?
            ORDER BY COALESCE(sent_at,created_at) DESC,id DESC LIMIT 1""", (name, int(version or 0), int(round_value or 1)))
        return {"template_id": row["template_id"], "template_version": row["template_version"], "outreach_round": row["outreach_round"]} if row else {}

    def reply_exclusion_export(self, query: dict[str, str]) -> WebResponse:
        rows = self._reply_records(query)
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["Company Name", "Contact Name", "Email", "Campaign", "Sent Email / Template", "Outreach Round", "Reply Category", "Reply Date", "Reason / Rule", "Source Reply"])
        reason = "; ".join(filter(None, [query.get("contains_any", ""), query.get("contains_all", "")])) or "Selected reply category"
        for row in rows:
            writer.writerow([row.get("company_name") or "", row.get("contact_name") or "", row.get("sender_email") or "", row.get("campaign_name") or "", row.get("template_label") or "", row.get("round_label") or "", self._reply_category_label(row["category"]), row.get("received_at") or "", reason, row["clean_reply_text"]])
        return WebResponse(200, output.getvalue().encode("utf-8-sig"), {"Content-Type": "text/csv; charset=utf-8", "Content-Disposition": 'attachment; filename="follow-up-exclusion-preview.csv"', "Cache-Control": "private, no-store"})

    def create_reply_exclusion_set(self, form: dict[str, str]) -> WebResponse:
        rows = self._reply_records(form)
        categories = self._reply_filter_categories(form)
        if not rows:
            raise ValueError("No replies match this exclusion selection. Preview the filters before creating a set.")
        category_defs = {str(item["key"]): item for item in self._reply_categories()}
        set_id = f"followup-exclusion-{uuid.uuid4().hex[:14]}"
        name = str(form.get("name") or "").strip() or f"Follow-up exclusions — {datetime.now(UTC).date().isoformat()}"
        criteria = {key: form.get(key, "") for key in ("campaign", "template", "outreach_round", "date_from", "date_to", "contains_any", "contains_all")}
        criteria["categories"] = categories
        created = globally_suppressed = invalidated = 0
        with self.db.transaction():
            self.db.execute("INSERT INTO followup_exclusion_sets(id,campaign_id,name,criteria_json,created_at) VALUES(?,?,?,?,?)", (set_id, form.get("campaign") or None, name, json_dumps(criteria), utc_now()))
            for row in rows:
                category_def = category_defs.get(row["category"], {})
                behavior = str(category_def.get("exclusion_behavior") or "FOLLOWUP_ONLY")
                temporary_days = int(category_def.get("temporary_exclusion_days") or 0)
                exclude_until = (
                    (datetime.now(UTC) + timedelta(days=temporary_days)).isoformat()
                    if behavior == "TEMPORARY_EXCLUSION" and temporary_days > 0
                    else None
                )
                inserted = self.db.execute("""
                    INSERT OR IGNORE INTO followup_exclusion_entries(exclusion_set_id,inbound_message_id,campaign_id,company_id,contact_id,email,category,reason,exclude_until,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (set_id, row["id"], row.get("campaign_id"), row.get("company_id"), row.get("contact_id"), row.get("sender_email"), row["category"], "Matched selected Reply filters", exclude_until, utc_now()))
                created += int(inserted.rowcount or 0)
                # Only the canonical mandatory categories can create a durable
                # safety outcome. A custom business category remains a scoped
                # follow-up decision even if its display/action text is edited.
                if row["category"] == "UNSUBSCRIBE":
                    self.engine.suppression.add("global", "EMAIL", row.get("sender_email") or "", "reply unsubscribe", "reply_exclusion_set")
                    globally_suppressed += 1
                elif row["category"] == "INVALID_MAILBOX":
                    if row.get("contact_id"):
                        self.db.execute("UPDATE contacts SET status='INVALID',email_status='INVALID' WHERE id=?", (row["contact_id"],))
                        invalidated += 1
            self.db.audit("Follow-up Exclusion Set Created", form.get("campaign") or None, "followup_exclusion_set", set_id, {"entries": created, "global_unsubscribes": globally_suppressed, "invalid_emails": invalidated, "criteria": criteria})
        notice = f"Follow-up Exclusion Set created with {created} matching reply record(s)."
        return self.redirect("/replies?" + urlencode({"notice": notice}) + "#build-exclusion-list")

    def reply_details_page(self, inbound_id: str) -> str:
        rows = self._reply_records({})
        row = next((item for item in rows if item["id"] == inbound_id), None)
        if not row:
            raise KeyError(inbound_id)
        categories = self._reply_categories()
        options = "".join(_option(str(item["key"]), str(item["display_name"]), row["category"]) for item in categories)
        source_label = {"manual": "Changed manually", "custom_rule": "Classified by custom rule", "system_safety_rule": "System safety rule", "automatic": "Classified automatically"}.get(row["classification_source"], "Classified automatically")
        draft_link = f'/campaigns/{_e(row["campaign_id"] )}/drafts/{_e(row["resolved_outbound_id"] )}/edit' if row.get("resolved_outbound_id") else ""
        return f'''<div class="card"><p><a href="/replies">← Back to Replies</a></p><h2>Reply</h2><p>{_e(row["clean_reply_text"])}</p><h3>Classification</h3><p><b>{_e(self._reply_category_label(row["category"]))}</b><br><span class="muted">{_e(source_label)}</span></p><form method="post" action="/replies/{_e(inbound_id)}/category"><label>Change Category<select name="category">{options}</select></label><button>Save Category</button></form></div>
<div class="card"><h2>Original Send Context</h2><dl><dt>Campaign</dt><dd>{_e(row.get("campaign_name") or "Historical campaign")}</dd><dt>Template Name</dt><dd>{_e(row["template_label"])}</dd><dt>Outreach Round</dt><dd>{_e(row["round_label"])}</dd><dt>Original Subject</dt><dd>{_e(row.get("original_subject") or "Historical outbound subject unavailable")}</dd><dt>Recipient</dt><dd>{_e(row.get("recipient_email") or row.get("sender_email"))}</dd><dt>Send Time</dt><dd>{_e(row.get("sent_at") or "Historical send time unavailable")}</dd><dt>Reply Time</dt><dd>{_e(row.get("received_at"))}</dd></dl>{f'<p><a class="button secondary" href="{draft_link}">View Original Draft</a></p>' if draft_link else ''}</div>'''

    def _reply_template_breakdown(self, rows: list[dict[str, Any]], campaign_id: str = "") -> str:
        """Authoritative production send/reply aggregation by historical email snapshot."""
        sent_rows = self.db.fetchall("""SELECT om.template_name_snapshot,om.template_version,om.template_id,t.name,om.outreach_round
            FROM outbound_messages om LEFT JOIN templates t ON t.id=om.template_id
            WHERE COALESCE(om.delivery_mode,'PRODUCTION')!='TEST' AND om.status='sent' """ + ("AND om.campaign_id=?" if campaign_id else ""), (campaign_id,) if campaign_id else ())
        data: dict[str, dict[str, Any]] = {}
        for item in sent_rows:
            name = str(item["template_name_snapshot"] or item["name"] or "Historical email")
            version, round_value = item["template_version"], int(item["outreach_round"] or 1)
            key = "|".join((name, str(version or ""), str(round_value)))
            label = name + (f" — v{version}" if version else "")
            bucket = data.setdefault(key, {"label": label, "round": "Initial Outreach" if round_value <= 1 else f"Follow-up Round {round_value}", "sent": 0, "replies": 0, "INTERESTED": 0, "NOT_INTERESTED": 0, "UNSUBSCRIBE": 0, "INVALID_MAILBOX": 0, "FORWARDED_NEW_CONTACT": 0, "AUTO_REPLY": 0, "NEEDS_REVIEW": 0})
            bucket["sent"] += 1
        for row in rows:
            if not row.get("resolved_outbound_id"):
                continue
            key = self._reply_template_key(row)
            bucket = data.setdefault(key, {"label": row["template_label"], "round": row["round_label"], "sent": 0, "replies": 0, "INTERESTED": 0, "NOT_INTERESTED": 0, "UNSUBSCRIBE": 0, "INVALID_MAILBOX": 0, "FORWARDED_NEW_CONTACT": 0, "AUTO_REPLY": 0, "NEEDS_REVIEW": 0})
            bucket["replies"] += 1
            bucket[row["category"]] = bucket.get(row["category"], 0) + 1
        breakdown_rows: list[str] = []
        for item in sorted(data.values(), key=lambda value: (str(value["label"]).casefold(), str(value["round"]))):
            reply_rate = f'{(item["replies"] / item["sent"]):.1%}' if item["sent"] else "—"
            interested_rate = f'{(item.get("INTERESTED", 0) / item["sent"]):.1%}' if item["sent"] else "—"
            breakdown_rows.append(f'<tr><td>{_e(item["label"])}<br><span class="muted">{_e(item["round"])}</span></td><td>{item["sent"]}</td><td>{item["replies"]}</td><td>{item.get("INTERESTED", 0)}</td><td>{item.get("NOT_INTERESTED", 0)}</td><td>{item.get("UNSUBSCRIBE", 0)}</td><td>{item.get("INVALID_MAILBOX", 0)}</td><td>{item.get("AUTO_REPLY", 0)}</td><td>{item.get("NEEDS_REVIEW", 0)}</td><td>{reply_rate}</td><td>{interested_rate}</td></tr>')
        body = "".join(breakdown_rows)
        return f'<div class="card" id="template-results"><h2>Reply Results by Sent Email / Template</h2><p class="muted">Production accepted sends and replies remain separated by the historical template version and outreach round.</p><table><tr><th>Email Template</th><th>Sent / accepted</th><th>Replies</th><th>Interested</th><th>Not Interested</th><th>Unsubscribe</th><th>Invalid</th><th>Auto Reply</th><th>Needs Review</th><th>Reply Rate</th><th>Interested Rate</th></tr>{body or "<tr><td colspan=11 class=muted>No authoritative sent-email results yet.</td></tr>"}</table></div>'

    def replies_page(self, query: dict[str, str] | None = None, sync_results_json: str = "") -> str:
        query = query or {}
        rows = self._reply_records(query)
        all_rows = self._reply_records({})
        campaigns = self.db.fetchall("SELECT id,name FROM campaigns WHERE deleted_at IS NULL ORDER BY created_at DESC")
        categories = self._reply_categories()
        selected_category = str(query.get("category") or "ALL").upper()
        tabs = [("ALL", "All")] + [(str(item["key"]), str(item["display_name"])) for item in categories]
        tab_links = "".join(f'<a class="button {"secondary" if category != selected_category else ""}" href="/replies?{_e(self._reply_filter_query({**query, "category": category}))}">{_e(label)}</a>' for category, label in tabs)
        table = "".join(f'''<tr><td>{_e(row["received_at"])}</td><td>{_e(row.get("company_name") or "—")}</td><td>{_e(row.get("contact_name") or "—")}</td><td>{_e(row.get("sender_email"))}</td><td>{_e(row.get("campaign_name") or "—")}</td><td>{_e(row["template_label"])}<br><span class="muted">{_e(row["round_label"])}</span></td><td>{_e(row.get("original_subject") or "Historical outbound subject unavailable")}</td><td>{_e(row["clean_reply_text"][:180])}</td><td>{_e(self._reply_category_label(row["category"]))}</td><td>{_e({"manual":"Changed manually","custom_rule":"Custom rule","system_safety_rule":"System safety rule"}.get(row["classification_source"], "Automatic"))}</td><td><a class="button secondary" href="/replies/{_e(row["id"])}">Open</a></td></tr>''' for row in rows)
        review_count = sum(1 for row in all_rows if row["category"] == "NEEDS_REVIEW")
        campaign_options = ''.join(_option(row['id'], row['name'], str(query.get('campaign') or '')) for row in campaigns)
        template_options = self._reply_template_options(all_rows, str(query.get("template") or ""))
        rounds = sorted({str(row.get("outreach_round") or 1) for row in all_rows}, key=int)
        round_options = ''.join(_option(value, "Initial Outreach" if value == "1" else f"Follow-up Round {value}", str(query.get("outreach_round") or "")) for value in rounds)
        category_options = ''.join(_option(str(item["key"]), str(item["display_name"]), selected_category) for item in categories)
        category_boxes = ''.join(f'<label class="checkbox"><input type="checkbox" name="include_{_e(item["key"])}" value="1"> {_e(item["display_name"])}</label>' for item in categories)
        preview = ""
        if query.get("preview") == "1":
            preview = f'<div class="notice"><b>Preview only — no data has changed.</b><br>{len(rows)} replies matched.</div>'
        diagnostics_html = ""
        parsed_results = _json(sync_results_json, [])
        if isinstance(parsed_results, list) and parsed_results:
            result_cards = []
            for item in parsed_results:
                account_label = str(item.get("account_display") or item.get("account_id") or "Gmail account")
                checked = bool(item.get("checked_successfully"))
                reason = str(item.get("reason") or "")
                category = str(item.get("diagnostic_code") or "")
                status_label = "✓ Ready" if checked else "⚠ Needs Attention"
                body = f'<p><b>Reply Sync:</b> {_e(status_label)}</p>'
                if not checked:
                    body += f'<p class="muted">{_e(reason or "Gmail could not be checked safely. Try Sync Replies Now again after resolving the issue.")}</p>'
                stages = item.get("stage_results") if isinstance(item.get("stage_results"), dict) else {}
                if category or stages:
                    stage_labels = {
                        "imap_connect": "IMAP CONNECTION",
                        "imap_ssl": "IMAP SSL",
                        "imap_auth": "IMAP AUTH",
                        "mailbox_select": "MAILBOX SELECT",
                        "checkpoint": "CHECKPOINT",
                        "uid_search": "UID SEARCH",
                        "header_fetch": "HEADER FETCH",
                        "thread_matching": "THREAD MATCHING",
                        "message_fetch": "MESSAGE FETCH",
                        "message_parse": "MESSAGE PARSE",
                        "persistence": "PERSISTENCE",
                    }
                    stage_rows = "".join(f'<li>{_e(stage_labels.get(str(key), str(key).replace("_", " ").upper()))}: <b>{_e(value)}</b></li>' for key, value in stages.items())
                    body += f'<details><summary>Technical details</summary><p>Diagnostic code: <code>{_e(category or "READY")}</code></p>{("<ul>" + stage_rows + "</ul>") if stage_rows else ""}</details>'
                result_cards.append(f'<div class="card"><h3>{_e(account_label)}</h3>{body}</div>')
            diagnostics_html = '<details class="card" open><summary>Latest Reply Sync Results</summary><p class="muted">Mailbox checks are bounded and do not send email.</p>' + "".join(result_cards) + '</details>'
        rule_rows = [dict(row) for row in self.db.fetchall("SELECT r.*,c.display_name FROM reply_classification_rules r JOIN reply_categories c ON c.key=r.category_key ORDER BY r.priority ASC,r.created_at ASC,r.id ASC")]
        action_labels = {
            "SALES_ACTION": "Sales / Action Required", "EXCLUDE_FOLLOWUP": "Exclude from current follow-up",
            "TEMPORARY_EXCLUSION": "Temporary follow-up exclusion", "GLOBAL_SUPPRESSION": "Global suppression",
            "EMAIL_INVALIDATION": "Email-level invalidation", "NEEDS_REVIEW": "Needs Review", "NO_ACTION": "No action",
        }
        action_values = ("SALES_ACTION", "EXCLUDE_FOLLOWUP", "TEMPORARY_EXCLUSION", "NO_ACTION", "NEEDS_REVIEW")
        category_rows = []
        for item in categories:
            key = str(item["key"])
            action_options = "".join(_option(value, action_labels[value], str(item.get("default_followup_action") or "")) for value in action_values)
            safety = "Required safety category" if item.get("is_system") else "Business category"
            deletion = "Required safety category" if item.get("is_system") else f'<form class="inline" method="post" action="/replies/categories/{_e(key)}/delete"><button class="secondary">Delete</button></form>'
            category_rows.append(
                f'<tr><td>{_e(item["display_name"])}</td><td>{_e(item.get("description") or "")}</td><td>{_e(action_labels.get(str(item.get("default_followup_action") or ""), str(item.get("default_followup_action") or "")))}</td><td>{_e(safety)}</td><td>{"Active" if item.get("active") else "Disabled"}</td><td><details class="inline"><summary class="button secondary">Edit</summary><form method="post" action="/replies/categories/{_e(key)}/edit"><label>Category name<input name="display_name" value="{_e(item["display_name"])}" required></label><label>Description<input name="description" value="{_e(item.get("description") or "")}"></label><label>Default follow-up action<select name="default_followup_action">{action_options}</select></label><label>Temporary exclusion days<input type="number" name="temporary_exclusion_days" min="1" value="{_e(item.get("temporary_exclusion_days") or "")}"></label><label>Display order<input type="number" name="display_order" value="{_e(item.get("display_order") or 100)}" required></label><p class="muted">{"Safety behavior remains protected." if item.get("is_system") else "This change does not rewrite historical replies."}</p><button>Save Category</button></form></details>{deletion}</td></tr>'
            )
        category_list = "".join(category_rows)
        category_select = "".join(_option(str(item["key"]), str(item["display_name"])) for item in categories)
        rule_preview = ""
        preview_rule_id = str(query.get("rule_preview") or "")
        if preview_rule_id:
            preview_ids = self.engine.preview_reply_rule(preview_rule_id)
            rule_preview = f'<p class="notice"><b>Preview only:</b> This rule matches {len(preview_ids)} historical reply record(s). No classification has changed. Use Apply to Matching Replies only when you explicitly want a historical reclassification; manual and safety classifications remain protected.</p>'
        rule_list_rows = []
        for rule in rule_rows:
            rule_id = str(rule["id"])
            any_text = ", ".join(_json(rule["match_any_json"], []))
            all_text = ", ".join(_json(rule["match_all_json"], []))
            exclude_text = ", ".join(_json(rule["exclude_json"], []))
            scope = "All Campaigns · All Email Templates · All Rounds"
            scope_bits = []
            if rule.get("scope_campaign_id"):
                campaign_row = next((item for item in campaigns if item["id"] == rule["scope_campaign_id"]), None)
                scope_bits.append(str(campaign_row["name"]) if campaign_row else "Historical campaign")
            if rule.get("scope_template_id"):
                scope_bits.append("Specific historical template")
            if rule.get("scope_outreach_round"):
                scope_bits.append("Initial Outreach" if int(rule["scope_outreach_round"]) <= 1 else f'Follow-up Round {rule["scope_outreach_round"]}')
            if scope_bits:
                scope = " · ".join(scope_bits)
            edit_category_options = "".join(_option(str(item["key"]), str(item["display_name"]), str(rule["category_key"])) for item in categories)
            edit_campaign_options = "".join(_option(item["id"], item["name"], str(rule.get("scope_campaign_id") or "")) for item in campaigns)
            edit_template_options = self._reply_template_options(all_rows, "")
            edit_round_options = "".join(_option(value, "Initial Outreach" if value == "1" else f"Follow-up Round {value}", str(rule.get("scope_outreach_round") or "")) for value in rounds)
            controls = "Required system rule" if rule.get("is_system") else f'<details class="inline"><summary class="button secondary">Edit</summary><form method="post" action="/replies/rules/{_e(rule_id)}/edit"><label>Category<select name="category_key">{edit_category_options}</select></label><label>Contains any<input name="match_any" value="{_e(any_text)}"></label><label>Contains all<input name="match_all" value="{_e(all_text)}"></label><label>Does not contain<input name="exclude" value="{_e(exclude_text)}"></label><label>Priority<input type="number" name="priority" value="{_e(rule["priority"])}"></label><label>Campaign scope<select name="scope_campaign_id"><option value="">All Campaigns</option>{edit_campaign_options}</select></label><label>Template scope<select name="scope_template"><option value="">All Email Templates</option>{edit_template_options}</select></label><label>Round scope<select name="scope_outreach_round"><option value="">All Rounds</option>{edit_round_options}</select></label><p class="muted">Saving applies only to new incoming replies.</p><button>Save Rule</button></form></details><form class="inline" method="post" action="/replies/rules/{_e(rule_id)}/toggle"><button class="secondary">{"Disable" if rule["active"] else "Enable"}</button></form><a class="button secondary" href="/replies?{_e(self._reply_filter_query({**query, "rule_preview": rule_id}))}#classification-rules">Preview Historical Matches</a><form class="inline" method="post" action="/replies/rules/{_e(rule_id)}/apply"><button class="secondary">Apply to Matching Replies</button></form><form class="inline" method="post" action="/replies/rules/{_e(rule_id)}/delete"><button class="secondary">Delete</button></form>'
            rule_list_rows.append(f'<tr><td>{_e(rule["display_name"])}</td><td>{_e(any_text or "—")}</td><td>{_e(all_text or "—")}</td><td>{_e(exclude_text or "—")}</td><td>{_e(rule["priority"])}</td><td>{_e(scope)}</td><td>{"Active" if rule["active"] else "Disabled"}</td><td>{controls}</td></tr>')
        rule_list = "".join(rule_list_rows)
        return f'''<div class="card"><div class="split"><div><h2>Reply Sync</h2><p>Only replies tied to a recorded outbound message are imported. Syncing does not send email.</p></div><form method="post" action="/replies/sync" class="reply-sync-form"><button type="submit">Sync Replies Now</button></form></div><p class="muted">Sending remains unaffected if reply sync has a temporary issue.</p></div>
<div class="card" id="reply-filters"><h2>Replies</h2><div>{tab_links}</div><form method="get" action="/replies"><div class="split"><label>Campaign<select name="campaign"><option value="">All Campaigns</option>{campaign_options}</select></label><label>Sent Email / Template<select name="template"><option value="">All Email Templates</option>{template_options}</select></label><label>Outreach Round<select name="outreach_round"><option value="">All Rounds</option>{round_options}</select></label><label>Date from<input type="date" name="date_from" value="{_e(query.get('date_from', ''))}"></label><label>Date to<input type="date" name="date_to" value="{_e(query.get('date_to', ''))}"></label><label>Reply Category<select name="category"><option value="ALL">All categories</option>{category_options}</select></label></div><label>Search company, sender email, subject, template, or clean reply text<input name="search" value="{_e(query.get('search', ''))}"></label><button class="secondary">Apply Filters</button></form><p class="muted"><a href="#needs-review">{review_count} Needs Review</a> · Every reply is pinned to its historical outbound email where available; matching uses clean reply text.</p><table><tr><th>Date</th><th>Company</th><th>Contact</th><th>Email</th><th>Campaign</th><th>Sent Email / Template</th><th>Original Subject</th><th>Reply</th><th>Category</th><th>Classification Source</th><th>Action</th></tr>{table or '<tr><td colspan=11 class=muted>No replies match these filters.</td></tr>'}</table></div>
{self._reply_template_breakdown(all_rows, str(query.get("campaign") or ""))}
<div class="card" id="needs-review"><h2>Needs Review</h2><p>{review_count} reply{' needs' if review_count == 1 else 's need'} a human decision. Forwarded / New Contact replies remain review-only and never add or email a nominated address automatically.</p></div>
<div class="card" id="classification-rules"><h2>Manage Classification Rules</h2><p>Rules use clean reply text, not quoted email history. Mandatory unsubscribe, invalid-mailbox, and Needs Review safety behavior always runs first. Rule edits affect new incoming replies only; preview and explicit historical application are separate.</p>{rule_preview}<h3>Categories</h3><table><tr><th>Category</th><th>Description</th><th>Default action</th><th>Type</th><th>Status</th><th>Action</th></tr>{category_list}</table><form method="post" action="/replies/categories"><h3>Add Custom Category</h3><div class="split"><label>Category Name<input name="display_name" required></label><label>Description<input name="description"></label><label>Default Follow-up Action<select name="default_followup_action"><option value="EXCLUDE_FOLLOWUP">Exclude from current follow-up</option><option value="SALES_ACTION">Sales / Action Required</option><option value="NO_ACTION">No action</option><option value="TEMPORARY_EXCLUSION">Temporary exclusion</option></select></label><label>Temporary exclusion days<input type="number" name="temporary_exclusion_days" min="1"></label></div><button>Add Category</button></form><h3>Rules</h3><table><tr><th>Category</th><th>Contains any</th><th>Contains all</th><th>Does not contain</th><th>Priority</th><th>Scope</th><th>Status</th><th>Actions</th></tr>{rule_list or '<tr><td colspan=8 class=muted>No custom rules yet.</td></tr>'}</table><form method="post" action="/replies/rules"><h3>Add Classification Rule</h3><div class="split"><label>Category<select name="category_key">{category_select}</select></label><label>Contains any (comma-separated)<input name="match_any" placeholder="no budget, budget frozen"></label><label>Contains all (comma-separated)<input name="match_all"></label><label>Does not contain (comma-separated)<input name="exclude"></label><label>Priority (lower runs first)<input type="number" name="priority" value="500"></label></div><div class="split"><label>Campaign scope<select name="scope_campaign_id"><option value="">All Campaigns</option>{campaign_options}</select></label><label>Template / sent-email scope<select name="scope_template"><option value="">All Email Templates</option>{template_options}</select></label><label>Round scope<select name="scope_outreach_round"><option value="">All Rounds</option>{round_options}</select></label></div><button>Add Rule</button></form></div>
<div class="card" id="build-exclusion-list"><h2>Build Exclusion List</h2><p>Creates a campaign-scoped Follow-up Exclusion Set. Preview never sends email or silently turns every reply into global suppression.</p><form method="get" action="/replies"><label>Campaign<select name="campaign"><option value="">All Campaigns</option>{campaign_options}</select></label><fieldset><legend>Reply categories</legend>{category_boxes}</fieldset><label>Contains any (optional, comma-separated)<input name="contains_any" value="{_e(query.get('contains_any', ''))}"></label><label>Contains all (optional, comma-separated)<input name="contains_all" value="{_e(query.get('contains_all', ''))}"></label><input type="hidden" name="preview" value="1"><button class="secondary">Preview Matches</button></form>{preview}<form method="post" action="/replies/exclusions"><input type="hidden" name="campaign" value="{_e(query.get('campaign', ''))}"><input type="hidden" name="template" value="{_e(query.get('template', ''))}"><input type="hidden" name="outreach_round" value="{_e(query.get('outreach_round', ''))}"><input type="hidden" name="date_from" value="{_e(query.get('date_from', ''))}"><input type="hidden" name="date_to" value="{_e(query.get('date_to', ''))}"><input type="hidden" name="contains_any" value="{_e(query.get('contains_any', ''))}"><input type="hidden" name="contains_all" value="{_e(query.get('contains_all', ''))}">{''.join(f'<input type="hidden" name="include_{_e(category)}" value="1">' for category in self._reply_filter_categories(query))}<label>Exclusion Set Name<input name="name" value="Follow-up exclusions"></label><button>Create Exclusion Set</button><a class="button secondary" href="/replies/exclusions/export?{_e(self._reply_filter_query(query))}">Export CSV</a></form><p class="muted">Interested stays positive and is never globally suppressed. Unsubscribe is global suppression; Invalid / Old Mailbox only invalidates that email. Custom temporary exclusions remain follow-up exclusions, never permanent suppression.</p></div>{diagnostics_html}'''

    def analytics_page(self, campaign_id: str) -> str:
        campaigns = self.db.fetchall("SELECT id,name FROM campaigns WHERE deleted_at IS NULL ORDER BY created_at DESC")
        if not campaign_id and campaigns:
            campaign_id = campaigns[0]["id"]
        selector = '<form method="get"><label>Campaign<select name="campaign">' + "".join(_option(row["id"], row["name"], campaign_id) for row in campaigns) + '</select></label><button class="secondary">View Analytics</button></form>'
        if not campaign_id:
            return selector + '<div class="card muted">Create a Campaign to view analytics.</div>'
        data = self.engine.analytics(campaign_id)
        metrics = [
            ("Prepared Drafts", self.db.fetchone("SELECT COUNT(*) AS n FROM outbound_messages WHERE campaign_id=? AND status='draft'", (campaign_id,))["n"]),
            ("Production Sent / Accepted", data["sent"]), ("Failed", self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=? AND status='FAILED'", (campaign_id,))["n"]),
            ("Skipped / Suppressed", self.db.fetchone("SELECT COUNT(*) AS n FROM production_queue WHERE campaign_id=? AND status IN ('SKIPPED','BLOCKED')", (campaign_id,))["n"]),
            ("Replies", data["replies"]), ("Reply Rate", f'{data["reply_rate"]:.1%}'),
            ("Interested", data["interested_replies"]), ("Interested Rate", f'{data["interested_rate"]:.1%}'),
            ("Not Interested", data["not_interested"]), ("Unsubscribe", data["unsubscribes"]),
            ("Invalid / Old Mailbox", data["invalid_or_bounced"]), ("Needs Review", data["human_review"]),
            ("Follow-up Candidates", data["followup_total"]), ("Follow-up Held", data["followup_held"]),
        ]
        cards = "".join(f'<div class="metric"><span class="muted">{label}</span><b>{value}</b></div>' for label, value in metrics)
        return selector + f'<div class="grid">{cards}</div><div class="card"><p><b>Reply Rate = received Production replies ÷ accepted Production sends.</b> Interested Rate = Interested replies ÷ human replies.</p><p class="muted">Test activity is separate and never inflates Production engagement. Historical link data is retained but is not shown as current product analytics.</p></div>'

    def _editor_blocks(self, initial: Any = None, legacy_body: str = "") -> list[dict[str, Any]]:
        """Return safe ordered editor content without exposing storage details."""
        raw = _json(initial, None) if isinstance(initial, str) else initial
        try:
            blocks = normalize_blocks(raw) if raw else []
        except ValueError:
            blocks = []
        if blocks:
            return blocks
        text = str(legacy_body or "").strip()
        return [{"type": "text", "content": text}] if text else []

    def _email_asset_catalog(self, *, draft_context: tuple[str, str] | None = None, asset_snapshot: Any = None, import_asset_ids: Any = None) -> list[dict[str, str]]:
        """Build display-only image choices; IDs never appear in the UI."""
        catalog: dict[str, dict[str, str]] = {}
        for asset in self.engine.list_email_assets():
            if not asset.get("active") or asset.get("deleted_at") or asset.get("purged_at"):
                continue
            usable = get_asset(self.db, asset["id"], include_deleted=False)
            if usable and usable.get("path") and usable["path"].is_file():
                catalog[str(asset["id"])] = {
                    "id": str(asset["id"]), "name": str(asset["display_name"]),
                    "preview": f"/email-assets/{asset['id']}",
                }
        raw_import_ids = _json(import_asset_ids, import_asset_ids) if isinstance(import_asset_ids, str) else import_asset_ids
        if isinstance(raw_import_ids, list):
            for asset_id in raw_import_ids:
                asset = get_asset(self.db, str(asset_id), include_deleted=False)
                if asset and asset.get("path") and asset["path"].is_file():
                    catalog[str(asset_id)] = {"id": str(asset_id), "name": str(asset.get("display_name") or "Imported image"), "preview": f"/email-assets/{asset_id}"}
        if draft_context:
            campaign_id, draft_id = draft_context
            snapshots = _json(asset_snapshot, []) if isinstance(asset_snapshot, str) else asset_snapshot
            if isinstance(snapshots, list):
                for snapshot in snapshots:
                    if not isinstance(snapshot, dict) or not snapshot.get("asset_id"):
                        continue
                    asset_id = str(snapshot["asset_id"])
                    if self.engine.draft_snapshot_asset(campaign_id, draft_id, asset_id):
                        # A Draft editor must always use the asset pinned into
                        # its own snapshot, even when the same reusable Asset
                        # remains active in the global library. This prevents a
                        # later asset replacement/delete from changing the
                        # customer-specific Draft view.
                        catalog[asset_id] = {
                            "id": asset_id,
                            "name": str(snapshot.get("display_name") or snapshot.get("alt_text") or "Email image"),
                            "preview": f"/campaigns/{campaign_id}/drafts/{draft_id}/assets/{asset_id}",
                        }
        return list(catalog.values())

    def visual_email_editor(
        self,
        editor_id: str,
        initial: Any = None,
        *,
        legacy_body: str = "",
        draft_context: tuple[str, str] | None = None,
        asset_snapshot: Any = None,
        import_asset_ids: Any = None,
    ) -> str:
        """Shared visual editor for reusable Templates and unsent Draft snapshots.

        The browser only handles ordinary email concepts.  The hidden ordered
        content field is an implementation detail submitted to the existing
        safe rich-content renderer.
        """
        blocks = self._editor_blocks(initial, legacy_body)
        initial_json = json.dumps(blocks, ensure_ascii=False).replace("</", "<\\/")
        catalog_json = json.dumps(
            self._email_asset_catalog(draft_context=draft_context, asset_snapshot=asset_snapshot, import_asset_ids=import_asset_ids),
            ensure_ascii=False,
        ).replace("</", "<\\/")
        eid = _e(editor_id)
        markup = f'''<section class="email-composer visual-email-editor" id="{eid}" data-initial="{_e(initial_json)}" data-assets="{_e(catalog_json)}" aria-label="Visual Email Editor">
<h3>Visual Email Editor</h3><p class="muted">Build the email in the same order your recipient will see it. Add text, posters, and links. Nothing is saved until you choose Save.</p>
<input class="rich-content-value" type="hidden" name="rich_content" value="">
<div class="composer-toolbar"><button class="secondary" type="button" data-action="add-text">Add Text</button><button class="secondary" type="button" data-action="choose-image">Add Poster / Image</button><button class="secondary" type="button" data-action="add-link">Add Link</button><button class="secondary" type="button" data-action="preview">Preview current changes</button></div>
<div class="composer-canvas" data-canvas></div>
<section class="asset-chooser" data-chooser hidden><div class="asset-chooser-heading"><div><b>Choose a poster / image</b><p class="muted">Choose an existing image or upload one from your computer.</p></div><button class="secondary" type="button" data-action="close-images">Close</button></div><div class="asset-upload-row"><input type="file" accept="image/png,image/jpeg,image/webp" data-upload-input><button class="secondary" type="button" data-action="upload-image">Upload from computer</button><span class="muted" data-upload-status></span></div><div class="asset-chooser-list" data-asset-list></div><p class="muted" data-empty-assets hidden>No reusable images are available yet. Upload one above or manage images in Settings.</p></section>
<section class="rich-preview" data-preview hidden aria-live="polite"><div class="rich-preview-heading"><h3>Preview of unsaved changes</h3><span class="muted">Not saved yet</span></div><div class="rich-preview-subject"><b>Subject:</b> <span data-preview-subject></span></div><div data-preview-body></div></section>
</section>'''
        # Token replacement avoids an f-string full of JavaScript braces.
        script = r'''<script>
(() => {
  function init(root) {
    const text = value => String(value || '');
    const make = (tag, attrs = {}, value = '') => { const el = document.createElement(tag); Object.entries(attrs).forEach(([k,v]) => el.setAttribute(k,v)); if (value) el.textContent = value; return el; };
    let blocks = []; let assets = []; let targetIndex = null;
    try { blocks = JSON.parse(root.dataset.initial || '[]') || []; } catch (_) {}
    try { assets = JSON.parse(root.dataset.assets || '[]') || []; } catch (_) {}
    const canvas = root.querySelector('[data-canvas]'); const hidden = root.querySelector('.rich-content-value');
    const chooser = root.querySelector('[data-chooser]'); const assetList = root.querySelector('[data-asset-list]');
    const emptyAssets = root.querySelector('[data-empty-assets]'); const preview = root.querySelector('[data-preview]');
    const previewBody = root.querySelector('[data-preview-body]'); const previewSubject = root.querySelector('[data-preview-subject]');
    const subject = root.closest('form')?.querySelector('input[name="subject"]');
    const normal = () => blocks.filter(b => b && (b.type !== 'text' || text(b.content).trim())).map(b => {
      if (b.type === 'text') return {type:'text', content:text(b.content)};
      if (b.type === 'image') return {type:'image', asset_id:text(b.asset_id), alt_text:text(b.alt_text || 'Image')};
      return {type:'destination_link', label:text(b.label || 'Visit our website'), ...(text(b.url).trim() ? {url:text(b.url).trim()} : {})};
    });
    const assetFor = id => assets.find(a => a.id === id);
    const sync = () => { hidden.value = JSON.stringify(normal()); hidden.dispatchEvent(new Event('input', {bubbles:true})); };
    const move = (index, direction) => { const next = index + direction; if (next < 0 || next >= blocks.length) return; [blocks[index], blocks[next]] = [blocks[next], blocks[index]]; redraw(); };
    const remove = index => { blocks.splice(index,1); redraw(); };
    const controls = (index) => { const row = make('div', {class:'composer-item-controls'}); const up=make('button',{type:'button',class:'secondary'},'Move up'); const down=make('button',{type:'button',class:'secondary'},'Move down'); const removeButton=make('button',{type:'button',class:'secondary'},'Remove'); up.onclick=()=>move(index,-1); down.onclick=()=>move(index,1); removeButton.onclick=()=>remove(index); row.append(up,down,removeButton); return row; };
    const redraw = () => { canvas.replaceChildren(); normal().forEach((block,index) => {
      const item = make('article',{class:'composer-item'}); const heading = make('div',{class:'composer-item-heading'});
      heading.appendChild(make('b',{}, block.type === 'text' ? 'Text' : block.type === 'image' ? 'Poster / Image' : 'Link')); item.appendChild(heading);
      if (block.type === 'text') { const input=make('textarea',{'aria-label':'Email text'}); input.value=block.content; input.oninput=()=>{blocks[index].content=input.value;sync();renderPreview();}; item.appendChild(input); }
      else if (block.type === 'image') { const image=assetFor(block.asset_id); if (image) item.appendChild(make('img',{class:'composer-image-preview',src:image.preview,alt:block.alt_text || image.name})); else item.appendChild(make('p',{class:'danger'},'This image is unavailable. Replace it before saving.')); const alt=make('input',{placeholder:'Image description', 'aria-label':'Image description'}); alt.value=block.alt_text || (image && image.name) || ''; alt.oninput=()=>{blocks[index].alt_text=alt.value;sync();renderPreview();}; const replace=make('button',{type:'button',class:'secondary'},'Replace Poster'); replace.onclick=()=>openChooser(index); item.append(alt,replace); }
      else { const label=make('input',{placeholder:'Link text', 'aria-label':'Link text'}); label.value=block.label; label.oninput=()=>{blocks[index].label=label.value;sync();renderPreview();}; const url=make('input',{placeholder:'https://example.com (optional)', 'aria-label':'Link URL'}); url.value=block.url || ''; url.oninput=()=>{blocks[index].url=url.value;sync();renderPreview();}; item.append(label,url); }
      item.appendChild(controls(index)); canvas.appendChild(item);
    }); sync(); renderPreview(); };
    const renderPreview = () => { previewSubject.textContent = subject?.value || '(No subject yet)'; previewBody.replaceChildren(); normal().forEach(block => { if (block.type==='text') { const p=make('div',{class:'composer-preview-text'}); p.textContent=block.content; previewBody.appendChild(p); } else if (block.type==='image') { const asset=assetFor(block.asset_id); if(asset) previewBody.appendChild(make('img',{src:asset.preview,alt:block.alt_text || asset.name})); } else { const p=make('p'); const a=make('a',{href:block.url || '#',target:'_blank',rel:'noopener noreferrer'},block.label); p.appendChild(a); previewBody.appendChild(p); } }); };
    const renderAssets = () => { assetList.replaceChildren(); assets.forEach(asset => { const card=make('div',{class:'asset-choice'}); card.appendChild(make('img',{src:asset.preview,alt:asset.name})); const choose=make('button',{type:'button'}, targetIndex === null ? 'Add image' : 'Use this image'); choose.onclick=()=>{ const next={type:'image',asset_id:asset.id,alt_text:asset.name}; if(targetIndex === null) blocks.push(next); else blocks[targetIndex]=next; chooser.hidden=true; targetIndex=null; redraw(); }; const info=make('div',{class:'asset-choice-info'}); info.append(make('b',{},asset.name),choose); card.append(info); assetList.append(card); }); emptyAssets.hidden=assets.length>0; };
    const openChooser = index => { targetIndex=index; renderAssets(); chooser.hidden=false; };
    root.querySelector('[data-action="add-text"]').onclick=()=>{blocks.push({type:'text',content:''});redraw();};
    root.querySelector('[data-action="add-link"]').onclick=()=>{blocks.push({type:'destination_link',label:'Explore the full solution',url:''});redraw();};
    root.querySelector('[data-action="choose-image"]').onclick=()=>openChooser(null);
    root.querySelector('[data-action="close-images"]').onclick=()=>{chooser.hidden=true;targetIndex=null;};
    root.querySelector('[data-action="preview"]').onclick=()=>{preview.hidden=!preview.hidden;renderPreview();};
    subject?.addEventListener('input',renderPreview);
    const uploadInput=root.querySelector('[data-upload-input]'); const uploadStatus=root.querySelector('[data-upload-status]');
    root.querySelector('[data-action="upload-image"]').onclick=()=>uploadInput.click();
    uploadInput.onchange=async()=>{ const file=uploadInput.files && uploadInput.files[0]; if(!file)return; uploadStatus.textContent='Uploading…'; try { const data=new FormData();data.append('asset',file,file.name);const response=await fetch('/templates/assets',{method:'POST',body:data,credentials:'same-origin'});const result=await response.json();if(!response.ok)throw new Error(result.error||'The image could not be uploaded.'); assets.unshift({id:result.id,name:result.name,preview:result.preview});uploadStatus.textContent='Image uploaded. Choose it below.';renderAssets(); } catch(error) { uploadStatus.textContent=error.message||'The image could not be uploaded.'; } };
    redraw();
  }
  document.querySelectorAll('.visual-email-editor').forEach(init);
})();
</script>'''
        return markup + script

    def templates_page(self, search: str = "", *, website_delete_id: str = "") -> str:
        templates = self.engine.list_templates(include_deleted=False, include_archived=True, search=search)
        active = [item for item in templates if not item.get("archived_at") and item.get("active")]
        archived = [item for item in templates if item.get("archived_at")]

        def counts(item: dict[str, Any]) -> tuple[int, int]:
            blocks = self._editor_blocks(item.get("rich_content_json"), item.get("body_template", ""))
            return (sum(1 for block in blocks if block.get("type") == "image"), sum(1 for block in blocks if block.get("type") == "destination_link"))

        def row(item: dict[str, Any], *, is_archived: bool = False) -> str:
            posters, links = counts(item)
            actions = (f'<a class="button secondary" href="/templates/{_e(item["id"])}/preview">Preview</a>'
                       f'<a class="button secondary" href="/templates/{_e(item["id"])}/edit">Edit</a>'
                       f'<form class="inline" method="post" action="/templates/{_e(item["id"])}/duplicate"><button class="secondary">Duplicate</button></form>')
            if is_archived:
                actions += f'<form class="inline" method="post" action="/templates/{_e(item["id"])}/restore-archive"><button class="secondary">Restore</button></form>'
            else:
                actions += f'<form class="inline" method="post" action="/templates/{_e(item["id"])}/archive"><button class="secondary">Archive</button></form>'
            description = f'<p class="muted">{_e(item.get("description") or "")}</p>' if item.get("description") else ""
            mapping_status = 'Needs Mapping' if item.get('variable_mapping_status') == 'needs_mapping' else 'Variables Ready'
            return f'''<article class="template-library-item"><div><h3>{_e(item['name'])}</h3><p>{_e(item.get('language') or 'Language not set')} · {_e(item.get('customer_type') or 'Customer type not set')}</p><p class="muted">Current version: v{_e(item['version'])} · {posters} poster{'s' if posters != 1 else ''} · {links} link{'s' if links != 1 else ''} · {mapping_status}</p>{description}</div><div class="template-library-actions">{actions}</div></article>'''

        active_html = "".join(row(item) for item in active) or '<p class="muted">No active Templates yet. Create one or import an existing email to begin.</p>'
        archived_html = "".join(row(item, is_archived=True) for item in archived) or '<p class="muted">No archived Templates.</p>'
        deleted = [
            item for item in self.engine.list_templates(include_deleted=True, include_archived=True, search=search)
            if item.get("deleted_at") and not item.get("purged_at") and item.get("restorable", 1)
        ]
        deleted_rows: list[str] = []
        for item in deleted:
            deadline, remaining = _trash_retention_metadata(item.get("deleted_at"), item.get("purge_at"))
            deleted_rows.append(
                f'''<article class="template-library-item"><div><h3>{_e(item["name"])}</h3><p class="muted">Recently deleted · Permanently deletes: {_e(deadline)} · {remaining} day{"s" if remaining != 1 else ""} remaining</p></div><div class="template-library-actions"><form class="inline" method="post" action="/templates/{_e(item["id"])}/restore"><button class="secondary">Restore</button></form></div></article>'''
            )
        deleted_html = "".join(deleted_rows) or '<p class="muted">No restorable Templates in Recently Deleted.</p>'
        return f'''<div class="card" id="templates"><div class="split"><div><h2>Template Library</h2><p class="muted">Templates are reusable email masters. Campaigns select a named Template; each Draft remains its own customer-specific snapshot.</p></div><div><a class="button" href="/templates/import">Upload Template</a><a class="button secondary" href="/templates/new">Create Manually</a></div></div><form method="get" action="/templates" class="template-search"><label>Search templates<input name="search" value="{_e(search)}" placeholder="Search by name, customer type, or description"></label><button class="secondary">Search</button></form><section aria-label="Active Templates">{active_html}</section><details class="archived-templates"><summary>Archived Templates ({len(archived)})</summary>{archived_html}</details><details class="archived-templates"><summary>Recently Deleted Templates ({len(deleted)})</summary><p class="muted">{_retention_policy_copy()}</p>{deleted_html}</details></div><details class="card" id="advanced-template-resources"><summary><b>Advanced / Assets and Destination Websites</b></summary><p class="muted">These reusable resources support Template editing. They do not change existing Draft or sent-message snapshots.</p>{self.destination_websites_section(delete_website_id=website_delete_id)}{self.email_assets_section()}</details>'''

    def destination_websites_section(self, *, delete_website_id: str = "") -> str:
        """Advanced direct-destination URL library for Template editing."""
        websites = self.engine.list_websites()
        deleted = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM websites WHERE deleted_at IS NOT NULL AND purged_at IS NULL AND COALESCE(restorable,1)=1 ORDER BY deleted_at DESC"
        )]

        def actions(item: dict[str, Any]) -> str:
            wid = _e(item["id"])
            state_action = "deactivate" if item["active"] else "activate"
            state_label = "Deactivate" if item["active"] else "Activate"
            return (
                f'<details class="inline"><summary class="button secondary">Edit</summary><form method="post" action="/settings/websites/{wid}/edit"><label>Website Name<input name="name" value="{_e(item["name"])}" required></label><label>Website URL<input name="website_url" type="url" value="{_e(item["default_url"])}" required></label><button>Save Changes</button></form></details>'
                f'<form class="inline" method="post" action="/settings/websites/{wid}/{state_action}"><button class="secondary">{state_label}</button></form>'
                f'<a class="button danger-button" href="/settings/websites/{wid}/delete#advanced-destination-websites">Delete</a>'
            )

        rows = "".join(
            f'<tr><td>{_e(item["name"])}</td><td>{_e(item["default_url"])}</td><td>{"Active" if item["active"] else "Inactive"}</td><td>{actions(item)}</td></tr>'
            for item in websites
        ) or '<tr><td colspan="4" class="muted">No destination websites saved.</td></tr>'
        confirmation = ""
        if delete_website_id:
            target = next((item for item in websites if item["id"] == delete_website_id), None)
            if target:
                confirmation = (
                    f'<div class="notice"><p>Move &ldquo;{_e(target["name"])}&rdquo; to Recently Deleted? '
                    'Existing Templates, Draft snapshots, sent messages, and historical links remain readable.</p>'
                    f'<form class="inline" method="post" action="/settings/websites/{_e(target["id"])}/delete"><button class="danger-button">Confirm Delete</button></form>'
                    '<a class="button secondary" href="/templates#advanced-destination-websites">Cancel</a></div>'
                )
        deleted_rows = []
        for item in deleted:
            deadline, remaining = _trash_retention_metadata(item.get("deleted_at"), item.get("purge_at"))
            deleted_rows.append(f'<tr><td>{_e(item["name"])}</td><td>{_e(item["default_url"])}</td><td>{_e(deadline)} · {remaining} days remaining</td><td><form class="inline" method="post" action="/settings/websites/{_e(item["id"])}/restore"><button class="secondary">Restore</button></form></td></tr>')
        deleted_html = ""
        if deleted_rows:
            deleted_html = f'<details class="archived-templates"><summary>Recently Deleted Destination Websites ({len(deleted_rows)})</summary><p class="muted">{_retention_policy_copy()}</p><table><tr><th>Name</th><th>Website URL</th><th>Retention</th><th>Actions</th></tr>{"".join(deleted_rows)}</table></details>'
        return f'<div class="card" id="advanced-destination-websites"><h3>Destination Websites</h3><p class="muted">Save your own landing-page URLs for Templates. New emails use these real destination URLs directly. Customer official websites remain lead research data.</p><form method="post" action="/settings/websites"><label>Website Name<input name="name" required></label><label>Website URL<input name="website_url" type="url" required></label><button>Save Destination Website</button></form>{confirmation}<table><tr><th>Name</th><th>Website URL</th><th>Status</th><th>Actions</th></tr>{rows}</table>{deleted_html}</div>'

    def template_import_page(self) -> str:
        return '''<div class="card template-editor" id="upload-template"><h2>Upload Email Template</h2><p class="muted">Choose the Word, HTML, or text email you already use. We will parse it first and show a review before anything is saved.</p><form method="post" action="/templates/import" enctype="multipart/form-data"><label>Choose File<input type="file" name="import_file" accept=".docx,.html,.htm,.txt"></label><p class="muted">Supported: Word (.docx), HTML (.html, .htm), Text (.txt)</p><label>Or paste email content<textarea name="pasted_content" placeholder="Paste the email content here"></textarea></label><button>Parse and Review</button><a class="button secondary" href="/templates">Cancel</a></form></div>'''

    def template_editor_page(self, template_id: str | None = None, draft: dict[str, Any] | None = None, imported: bool = False) -> str:
        item = self.engine.template(template_id) if template_id else dict(draft or {})
        edit = bool(template_id)
        blocks = item.get("rich_content_json") or item.get("rich_content") or ""
        warnings = item.get("warnings") or []
        warning_html = ''.join(f'<li>{_e(warning)}</li>' for warning in warnings)
        detected = item.get("import_detected") or {}
        summary = (f'<div class="notice"><b>Imported from:</b> {_e(item.get("source_filename") or "uploaded file")}<br><b>Detected:</b> {int(detected.get("text", 0))} text sections · {int(detected.get("images", 0))} images · {int(detected.get("links", 0))} links<br><b>Needs Review:</b> {len(warnings)} warning{"s" if len(warnings) != 1 else ""}<br><b>Nothing has been saved yet.</b></div>' if imported else "")
        notice = summary + (f'<div class="notice"><b>Review imported content before saving.</b><ul>{warning_html}</ul></div>' if warning_html else ("<div class=\"notice\">Review imported content before saving. Nothing has been saved yet.</div>" if imported and not summary else ""))
        action = f"/templates/{template_id}/edit" if edit else "/templates"
        import_session_id = str(item.get("import_session_id") or "")
        import_asset_ids = item.get("import_asset_ids") or "[]"
        cancel_href = f"/templates/import/cancel?session={_e(import_session_id)}" if import_session_id else "/templates"
        title = "Edit Template" if edit else ("Review Imported Template" if imported else "Create Template")
        version_note = ("Saving creates a new version. Existing Draft snapshots stay unchanged unless you explicitly apply this version to unsent Drafts. TEST-sent and Production-sent Drafts are never rewritten." if edit else "Save this reusable Template before assigning it to a Campaign.")
        apply = '<label class="checkbox"><input type="checkbox" name="apply_to_unsent" value="true"> Apply this version to all unsent Drafts using this Template</label>' if edit else ""
        mapping_data = json.dumps(item.get("variable_mappings") or [], ensure_ascii=False).replace("</", "<\\/")
        option_html = ''.join(f'<option value="{_e(field["key"])}">{_e(field["label"])}</option>' for field in supported_field_options())
        mapping_section = f'''<section class="variable-mapping" id="variable-mapping" data-mappings="{_e(mapping_data)}"><h3>Variable Mapping</h3><p class="muted">We detect supported placeholders in the subject, email text, and visible link labels. Original placeholder spelling stays in your Template.</p><div data-variable-rows></div><input type="hidden" name="variable_mappings" value=""><template data-variable-options><option value="">Select customer field</option>{option_html}</template><p class="muted" data-variable-summary></p></section>''' + self.variable_mapping_script()
        import_fields = f'<input type="hidden" name="import_session_id" value="{_e(import_session_id)}"><input type="hidden" name="import_asset_ids" value="{_e(import_asset_ids)}">' if import_session_id else ""
        editor = self.visual_email_editor('template-editor-' + (template_id or 'new'), blocks, legacy_body=str(item.get('body_template') or item.get('body') or ''), import_asset_ids=import_asset_ids)
        return f'''<div class="card template-editor"><h2>{title}</h2><p class="muted">{version_note}</p>{notice}<form method="post" action="{_e(action)}"><label>Template Name<input name="name" value="{_e(item.get('name') or '')}" required></label><div class="grid"><label>Customer Type<input name="customer_type" value="{_e(item.get('customer_type') or '')}" placeholder="Golf Course"></label><label>Language<input name="language" value="{_e(item.get('language') or '')}" placeholder="English"></label></div><label>Description<textarea name="description" placeholder="Optional">{_e(item.get('description') or '')}</textarea></label><label>Subject<input name="subject" value="{_e(item.get('subject_template') or item.get('subject') or '')}" required placeholder="On-Course Demo for {{{{company_name}}}}?"></label>{editor}{mapping_section}{import_fields}{apply}<div class="editor-actions"><button>Save Template</button><a class="button secondary" href="{cancel_href}">Cancel</a></div></form></div>'''

    @staticmethod
    def variable_mapping_script() -> str:
        # Live UI feedback only. The server independently re-detects and validates all mappings on Save.
        return r'''<script>
(() => {
  const supported=/{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}/g;
  const aliases={firstname:'first_name',first_name:'first_name',golfclub:'company_name',company:'company_name',companyname:'company_name',company_name:'company_name'};
  const normalize=name=>String(name||'').trim().toLowerCase().replace(/[^a-z0-9]+/g,'_').replace(/^_+|_+$/g,'');
  const init=section=>{
    const form=section.closest('form'), rows=section.querySelector('[data-variable-rows]'), hidden=section.querySelector('input[name="variable_mappings"]'), summary=section.querySelector('[data-variable-summary]'); let saved=[];
    try { saved=JSON.parse(section.dataset.mappings||'[]')||[]; } catch (_) {}
    const scan=()=>{const tokens=[]; const add=text=>{let match; supported.lastIndex=0; while((match=supported.exec(String(text||'')))) if(!tokens.some(item=>item.source_token===match[0])) tokens.push({source_token:match[0],source_name:match[1]});}; add(form.querySelector('input[name="subject"]')?.value); let blocks=[]; try{blocks=JSON.parse(form.querySelector('input[name="rich_content"]')?.value||'[]')}catch(_){} blocks.forEach(block=>{if(block?.type==='text')add(block.content);else if(block?.type==='destination_link')add(block.label)}); return tokens;};
    const render=()=>{const prior=Object.fromEntries(saved.map(item=>[item.source_token,item.canonical_key||''])); const mappings=scan().map(item=>{const auto=aliases[normalize(item.source_name)]||'';return {...item,canonical_key:prior[item.source_token]||auto};}); rows.replaceChildren(); mappings.forEach(item=>{const article=document.createElement('article'), token=document.createElement('b'), select=document.createElement('select'), status=document.createElement('span'); token.textContent=item.source_token; select.innerHTML=section.querySelector('template[data-variable-options]').innerHTML; select.value=item.canonical_key; const update=()=>{item.canonical_key=select.value;const auto=aliases[normalize(item.source_name)]||'';status.textContent=select.value?(auto===select.value?'Recognized':'Mapped'):'Needs Mapping';status.className=select.value?'muted':'danger';saved=mappings;hidden.value=JSON.stringify(mappings)};select.onchange=update;update();article.append(token,select,status);rows.append(article)});saved=mappings;hidden.value=JSON.stringify(mappings);const unresolved=mappings.filter(item=>!item.canonical_key).length;summary.textContent=!mappings.length?'No supported placeholders detected.':unresolved?`${unresolved} variable${unresolved===1?' needs':'s need'} mapping. You can save now, but this Template cannot be assigned to a Campaign until every variable is mapped.`:'All detected variables are mapped and ready for review.';};
    form.querySelector('input[name="subject"]')?.addEventListener('input',render);form.querySelector('input[name="rich_content"]')?.addEventListener('input',render);render();
  };document.querySelectorAll('.variable-mapping').forEach(init);
})();
</script>'''

    def template_preview_page(self, template_id: str) -> str:
        template = self.engine.template(template_id)
        blocks = self._editor_blocks(template.get("rich_content_json"), template.get("body_template", ""))
        values = {"first_name": "Jason", "contact_name": "Jason Lim", "contact_role": "Course Manager", "email": "jason@example.com", "company_name": "Ealing Links Golf Club", "country": "United Kingdom", "state": "England", "city": "London", "region_city": "London", "customer_type": template.get("customer_type") or "Golf Course", "website": "https://example.com", "destination_website_url": "https://example.com/solution", "tracked_website_url": "https://example.com/solution", "tracking_url": "https://example.com/solution"}
        from .rich_email import render_blocks
        mappings = template.get("variable_mappings") or []
        rendered = render_blocks(self.db, mapped_blocks(blocks, mappings), values, destination_url="https://example.com/solution") if blocks else {"html": "", "plain": ""}
        html_body = re.sub(r'cid:asset_([A-Za-z0-9_-]+)', r'/email-assets/\1', str(rendered.get("html") or ""))
        subject = render_mapped_template(str(template.get("subject_template") or ""), values, mappings).text
        return f'''<div class="card template-preview"><h2>Preview Template</h2><p><b>{_e(template['name'])}</b> · Version {_e(template['version'])}</p><p class="muted">Preview uses safe sample details only. It does not create or change a Draft.</p><div class="rich-preview"><div class="rich-preview-subject"><b>Subject:</b> {_e(subject)}</div><div>{html_body}</div></div><p><a class="button secondary" href="/templates/{_e(template_id)}/edit">Edit Template</a><a class="button secondary" href="/templates">Back to Templates</a></p></div>'''

    def email_connector_fields(self, prefix: str, *, include_names: bool) -> str:
        """Render the current Gmail-only App Password connection form.

        Google OAuth remains available in the backend for a future release, but
        this product version gives every user one direct, understandable Gmail
        flow and never exposes build-time OAuth configuration in Settings.
        """
        def field_attrs(name: str) -> str:
            name_attr = f' name="{_e(name)}"' if include_names else ""
            return f'id="{_e(prefix)}_{_e(name)}" data-email-field="{_e(name)}"{name_attr}'

        return f"""<div class="email-connector" id="{_e(prefix)}_connector" data-email-connector>
<input {field_attrs("provider")} type="hidden" value="gmail">
<div class="notice"><b>Gmail / Google Workspace</b><p>Connect your Gmail account to send outreach emails.</p></div>
<h3>Connect Gmail</h3><p class="muted">Use a Google App Password to connect your Gmail or Google Workspace account. Your App Password is stored securely on this computer.</p>
<label>Gmail address<input {field_attrs("email_address")} type="email" autocomplete="email" placeholder="you@gmail.com" required></label>
<label>Display name<input {field_attrs("name")} autocomplete="name" placeholder="Your name"></label>
<label>Google App Password<input {field_attrs("mail_password")} type="password" autocomplete="new-password" placeholder="16-character App Password" required></label>
<p class="muted">Use the 16-character App Password generated by Google. Do not use your normal Google password.</p>
<details><summary>How do I get an App Password?</summary><ol><li>Open your Google Account.</li><li>Make sure 2-Step Verification is turned on.</li><li>Create an App Password for this app.</li><li>Copy the 16-character password and paste it above.</li></ol><p class="muted">Use the App Password — not your normal Google password.</p></details>
</div>"""

    @staticmethod
    def email_connector_script(prefix: str, *, save_button_id: str = "") -> str:
        # Kept as a no-op compatibility hook for the inline Campaign wizard.
        # The Gmail fields are now always available, without an Advanced toggle.
        return ""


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
    if (action.includes('/settings/websites')) return 'advanced-destination-websites';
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

    def email_assets_section(self) -> str:
        active_assets = [a for a in self.engine.list_email_assets() if a.get("active") and not a.get("deleted_at") and not a.get("purged_at")]
        deleted_assets = [a for a in self.engine.list_email_assets(include_deleted=True) if a.get("deleted_at") and not a.get("purged_at") and a.get("restorable", 1)]

        def size_label(value: Any) -> str:
            size = float(value or 0)
            if size >= 1024 * 1024:
                return f"{size / (1024 * 1024):.1f} MB"
            return f"{max(1, int(size / 1024))} KB"

        def usage_count(asset_id: str) -> int:
            count = 0
            for row in self.db.fetchall("SELECT rich_content_json FROM template_versions WHERE rich_content_json IS NOT NULL"):
                blocks = _json(row["rich_content_json"], [])
                if any(isinstance(block, dict) and block.get("type") == "image" and block.get("asset_id") == asset_id for block in blocks):
                    count += 1
            return count

        active_rows = []
        for asset in active_assets:
            usable = get_asset(self.db, asset["id"], include_deleted=False)
            preview = f'<img src="/email-assets/{_e(asset["id"])}" alt="{_e(asset["display_name"])}" style="max-width:120px;max-height:80px">' if usable and usable.get("path") and usable["path"].is_file() else '<span class="muted">Preview unavailable</span>'
            used = usage_count(asset["id"])
            warning = f'<p class="muted">Used by {used} template version(s). Deleting it blocks new rich Drafts until it is restored or replaced.</p>' if used else ''
            active_rows.append(f'''<tr><td>{preview}</td><td>{_e(asset["display_name"])}</td><td>{_e(asset["mime_type"])}</td><td>{_e(size_label(asset["size_bytes"]))}</td><td><b>Active</b>{warning}<form class="inline" method="post" action="/settings/email-assets/{_e(asset["id"])}/rename"><input name="display_name" value="{_e(asset["display_name"])}" aria-label="Rename asset" required><button class="secondary">Rename</button></form><a class="button secondary" href="/email-assets/{_e(asset["id"])}" target="_blank" rel="noreferrer">Preview</a><form class="inline" method="post" action="/settings/email-assets/{_e(asset["id"])}/delete"><button class="danger-button">Delete</button></form></td></tr>''')
        deleted_rows = []
        for asset in deleted_assets:
            deadline, remaining = _trash_retention_metadata(asset.get("deleted_at"), asset.get("purge_at"))
            deleted_rows.append(f'<tr><td>{_e(asset["display_name"])}</td><td>{_e(asset["mime_type"])}</td><td>{_e(asset.get("deleted_at") or "—")}</td><td>{_e(deadline)} · {_e(remaining)} days remaining</td><td><form class="inline" method="post" action="/settings/email-assets/{_e(asset["id"])}/restore"><button class="secondary">Restore</button></form></td></tr>')
        deleted_card = f'''<div class="card" id="recently-deleted-email-assets"><h3>Recently Deleted Email Assets</h3><p class="muted">Deleted assets are restorable for the retention period. Existing Draft snapshots keep their own history.</p><table><tr><th>Name</th><th>Type</th><th>Deleted</th><th>Retention</th><th>Actions</th></tr>{''.join(deleted_rows) or '<tr><td colspan="5" class="muted">No recently deleted Email Assets.</td></tr>'}</table></div>'''
        return f'''<div class="card" id="advanced-email-assets"><h3>Assets</h3><p class="muted">Upload reusable images and posters for email templates. Upload once and reuse across multiple templates.</p><form method="post" enctype="multipart/form-data" action="/settings/email-assets"><label>Asset Name<input name="display_name" placeholder="Golf Equipment Line-up"></label><label>Image File<input type="file" name="asset" accept="image/png,image/jpeg,image/webp" required></label><p class="muted">PNG / JPEG / WebP · Max 10 MB</p><button>Upload Asset</button></form><h3>Asset Library</h3><table><tr><th>Thumbnail</th><th>Asset Name</th><th>File Type</th><th>Size</th><th>Status / Actions</th></tr>{''.join(active_rows) or '<tr><td colspan="5" class="muted">No Email Assets yet. Upload an image to reuse it in templates.</td></tr>'}</table></div>{deleted_card}'''

    def settings_page(self, *, website_edit_id: str = "", website_form_values: dict[str, str] | None = None,
                      delete_website_id: str = "", error_message: str = "",
                      email_diagnostics: dict[str, Any] | None = None) -> str:
        '''Render only ordinary operational settings.

        Legacy endpoints remain compatible, but technical provider, research,
        notification, blacklist, asset, destination, and tracking setup are not
        presented as ordinary Settings controls.
        '''
        accounts = self.engine.list_email_accounts()
        account_cards = "".join(self.account_card(item) for item in accounts) or '<p class="muted">No email accounts yet. Connect Gmail with a Google App Password to begin.</p>'
        diagnostics = email_diagnostics or {}
        diagnostic_rows = "".join(
            f"<tr><td>{_e(label)}</td><td><b>{_e(diagnostics.get(key, 'NOT_TESTED'))}</b></td></tr>"
            for key, label in (("smtp_587_connect", "SMTP 587 connection"), ("smtp_587_starttls", "SMTP 587 STARTTLS"), ("smtp_587_auth", "SMTP 587 authentication"), ("imap_connect", "IMAP connection"), ("imap_ssl", "IMAP SSL"), ("imap_auth", "IMAP authentication"))
        )
        diagnostic_card = ""
        if diagnostics:
            diagnostic_code = str(diagnostics.get("category") or "UNKNOWN_CONNECTION_ERROR")
            diagnostic_card = f'<div class="danger" role="alert"><h3>Gmail connection failed</h3><table><tr><th>Stage</th><th>Result</th></tr>{diagnostic_rows}</table><p><b>Reason:</b> {_e(diagnostics.get("reason") or "Could not complete the Gmail connection.")}</p><p><b>Diagnostic code:</b> <code>{_e(diagnostic_code)}</code></p></div>'
        verified_test = any(item.get("active") and item.get("verification_status") == "VERIFIED" for item in self.engine.list_test_recipients(include_disabled=True))
        gmail_ready = any(_json(item.get("connection_status_json"), {}).get("send", {}).get("ok") for item in accounts if item.get("active"))
        reply_readiness = [resolve_reply_sync_readiness(dict(item)) for item in accounts if item.get("active")]
        reply_ready = any(item.get("ready") for item in reply_readiness)
        reply_needs_attention = any(item.get("state") == "NEEDS_ATTENTION" for item in reply_readiness)
        reply_summary = "Ready" if reply_ready else ("Needs Attention" if reply_needs_attention else "Not checked yet")
        summary = f'''<div class="card" id="settings-overview"><h2>Settings</h2><p class="muted">Set up Gmail, verify a safe Test Recipient, and manage the minimum Production Pilot safety switch. Campaign review still controls every real send.</p><div class="grid"><div class="metric"><span class="muted">Gmail</span><b>{"Connected" if gmail_ready else "Not connected"}</b><p><a href="#email-accounts">Manage Gmail</a></p></div><div class="metric"><span class="muted">Sending</span><b>{"Ready" if gmail_ready else "Needs setup"}</b></div><div class="metric"><span class="muted">Reply Sync</span><b>{reply_summary}</b></div><div class="metric"><span class="muted">Test Recipient</span><b>{"Verified" if verified_test else "Not verified"}</b><p><a href="#test-recipients-card">Manage Test Recipient</a></p></div><div class="metric"><span class="muted">Production Pilot</span><b>{"Enabled" if self.engine.production_pilot_enabled() else "Pilot required"}</b><p><a href="#production-pilot">Review Pilot</a></p></div></div></div>'''
        email_form = self.email_connector_fields("settings_email", include_names=True)
        production = f'''<div class="card" id="production-pilot"><h2>Production Pilot</h2><p><b>{"Enabled" if self.engine.production_pilot_enabled() else "Disabled"}</b></p><p class="muted">This global safety switch does not send email. Each Campaign still requires reviewed recipients, approval, limits, and explicit final confirmation.</p><form method="post" action="/settings/production-pilot"><input type="hidden" name="enabled" value="{"false" if self.engine.production_pilot_enabled() else "true"}"><label>Type ENABLE PRODUCTION PILOT to confirm<input name="confirmation" required></label><button>{"Disable Production Pilot" if self.engine.production_pilot_enabled() else "Enable Production Pilot"}</button></form></div>'''
        return summary + f'''<div class="card" id="email-accounts"><h2>Gmail / Email Accounts</h2><p><b>Gmail / Google Workspace only.</b> Connect a Gmail account to send outreach emails. The App Password is stored securely on this computer; SQLite stores only a credential reference.</p>{diagnostic_card}<form method="post" action="/settings/email-accounts">{email_form}<button id="settings_email_save_button">Connect Gmail</button></form><h3>Saved Accounts</h3>{account_cards}</div>{self.test_recipients_card()}{production}'''

    def human_review_page(self) -> str:
        rows = self.db.fetchall("SELECT cc.campaign_id,cc.company_id,c.company_name,c.country,c.admin_level_1,c.admin_level_2,c.city,c.normalized_geography_json,c.geography_validation_reason,cc.geography_status,campaigns.name,campaigns.config_json FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id JOIN campaigns ON campaigns.id=cc.campaign_id WHERE cc.geography_status='GEOGRAPHY_UNVERIFIED' ORDER BY cc.updated_at DESC")
        reply_rows = self.db.fetchall("SELECT cc.campaign_id,cc.company_id,c.company_name,ct.name,ct.business_email FROM campaign_contacts cc JOIN companies c ON c.id=cc.company_id LEFT JOIN contacts ct ON ct.id=cc.contact_id WHERE cc.current_state='HUMAN_REVIEW' AND (cc.geography_status IS NULL OR cc.geography_status!='GEOGRAPHY_UNVERIFIED') ORDER BY cc.updated_at DESC")
        drafts = self.db.fetchall("SELECT recipient_email,subject,missing_variables_json FROM outbound_messages WHERE status='DRAFT_INCOMPLETE'")
        table = "".join(f'<tr><td>Geography</td><td>{_e(row["name"])}<br><b>{_e(row["company_name"])}</b></td><td>{_e(row["country"])} / {_e(row["admin_level_1"])} / {_e(row["admin_level_2"])} / {_e(row["city"])}<br><span class="muted">{_e(row["geography_validation_reason"])} · {_e(row["geography_status"])}</span></td><td>Candidate location: {_e(row["normalized_geography_json"] or "Unknown")}<br>Review and correct the location before research or outreach.</td></tr>' for row in rows)
        table += "".join(f'<tr><td>Lead / Reply</td><td>{_e(row["company_name"])}</td><td>{_e(row["name"])} {_e(row["business_email"])}</td><td><form method="post" action="/human-review/{_e(row["campaign_id"])}/{_e(row["company_id"])}/resolve"><label>Resolution<select name="resolution"><option value="CLASSIFIED">Resolve as classified</option><option value="SUPPRESSED">Suppress / do not contact</option></select></label><label>Note<input name="note"></label><button>Resolve</button></form></td></tr>' for row in reply_rows)
        table += "".join(f'<tr><td>Template</td><td>{_e(row["recipient_email"])}</td><td>Missing: {_e(row["missing_variables_json"])}</td><td>Fix template/research data before test send.</td></tr>' for row in drafts)
        return f'<div class="card"><p>Human review is a safe holding queue. Geography-uncertain leads are display-only here and cannot be promoted by the reply resolver.</p><table><tr><th>Type</th><th>Item</th><th>Reason / Location</th><th>Safe action</th></tr>{table or "<tr><td colspan=\"4\" class=\"muted\">Nothing needs review.</td></tr>"}</table></div>'

    # --- actions ---
    # --- installed Google OAuth actions ---
    def _close_google_oauth_listener(self, state_hash: str) -> None:
        timer = self._google_oauth_timeout_timers.pop(state_hash, None)
        if timer is not None:
            timer.cancel()
        listener = self._google_oauth_listeners.pop(state_hash, None)
        if listener is not None:
            listener.close()

    def _expire_google_oauth_session(self, state_hash: str) -> None:
        """Close and remove a stalled OAuth attempt without waiting for traffic.

        SQLite connections are intentionally thread-affine.  The one-shot
        timer therefore uses a short-lived connection rather than touching the
        dashboard request connection from its background thread.
        """
        self._google_oauth_timeout_timers.pop(state_hash, None)
        self._close_google_oauth_listener(state_hash)
        timed_out_db: Database | None = None
        try:
            timed_out_db = Database(self.db.path)
            row = timed_out_db.fetchone(
                "SELECT verifier_reference FROM google_oauth_sessions WHERE state_hash=?", (state_hash,)
            )
            timed_out_db.execute("DELETE FROM google_oauth_sessions WHERE state_hash=?", (state_hash,))
            if row:
                self.credentials.delete(str(row["verifier_reference"]))
        except Exception:
            # Never allow a timer cleanup failure to keep a loopback listener
            # alive or create a connected account. The persisted expiry check
            # runs again on the next app request.
            return
        finally:
            if timed_out_db is not None:
                timed_out_db.close()

    def _cleanup_expired_google_oauth_sessions(self) -> None:
        now = utc_now()
        expired = self.db.fetchall("SELECT state_hash,verifier_reference FROM google_oauth_sessions WHERE expires_at<=?", (now,))
        self.db.execute("DELETE FROM google_oauth_sessions WHERE expires_at<=?", (now,))
        for row in expired:
            self.credentials.delete(str(row["verifier_reference"]))
            self._close_google_oauth_listener(str(row["state_hash"]))

    def start_google_oauth(self) -> WebResponse:
        if not self.google_oauth.configured:
            raise ValueError(GOOGLE_OAUTH_CONFIGURATION_MESSAGE)
        self._cleanup_expired_google_oauth_sessions()
        state, verifier = self.google_oauth.new_state(), self.google_oauth.new_pkce_verifier()
        state_hash = self.google_oauth.state_hash(state)
        verifier_reference = self.credentials.put(verifier, label="google-oauth-pkce")
        listener: LoopbackOAuthListener | None = None
        now = datetime.now(UTC)
        try:
            # The product is an installed app. Use a one-shot ephemeral
            # loopback port, not the dashboard's fixed port, so callbacks do
            # not depend on web-server routing or collide across instances.
            listener = self._google_oauth_listener_factory(lambda query: self.complete_google_oauth(query))
            redirect_uri = listener.redirect_uri
            self.db.execute(
                "INSERT INTO google_oauth_sessions(state_hash,verifier_reference,redirect_uri,created_at,expires_at) VALUES(?,?,?,?,?)",
                (state_hash, verifier_reference, redirect_uri, now.isoformat(), (now + timedelta(minutes=10)).isoformat()),
            )
            self._google_oauth_listeners[state_hash] = listener
            expiry_timer = threading.Timer(600, self._expire_google_oauth_session, args=(state_hash,))
            expiry_timer.daemon = True
            self._google_oauth_timeout_timers[state_hash] = expiry_timer
            expiry_timer.start()
            return self.redirect(self.google_oauth.authorization_url(state=state, verifier=verifier, redirect_uri=redirect_uri))
        except Exception:
            self.credentials.delete(verifier_reference)
            self._close_google_oauth_listener(state_hash)
            raise

    def complete_google_oauth(self, query: dict[str, str]) -> WebResponse:
        """Consume the exact installed-app callback session before code use.

        SQLite stores only a state hash, secure verifier reference, and public
        loopback callback URI. Authorization code, raw state, verifier, and
        token documents never enter SQLite, notices, or access logs.
        """
        self._cleanup_expired_google_oauth_sessions()
        state, code = query.get("state", ""), query.get("code", "")
        state_hash = self.google_oauth.state_hash(state) if state else ""
        if query.get("error"):
            if state_hash:
                row = self.db.fetchone(
                    "SELECT verifier_reference FROM google_oauth_sessions WHERE state_hash=?", (state_hash,)
                )
                self.db.execute("DELETE FROM google_oauth_sessions WHERE state_hash=?", (state_hash,))
                if row:
                    self.credentials.delete(str(row["verifier_reference"]))
                self._close_google_oauth_listener(state_hash)
            return self.settings_redirect("Google connection was cancelled. No account was connected.", "email-accounts")
        if not state or not code:
            return self.settings_redirect("Google authorization could not be completed. Start Connect with Google again.", "email-accounts")
        row = self.db.fetchone(
            "SELECT verifier_reference,redirect_uri FROM google_oauth_sessions WHERE state_hash=?", (state_hash,)
        )
        if not row:
            return self.settings_redirect("Google authorization has expired or was already used. Start Connect with Google again.", "email-accounts")
        verifier_reference = str(row["verifier_reference"])
        redirect_uri = str(row["redirect_uri"])
        # Consume first: a refresh, double callback, or different process can
        # never exchange the same state/code a second time.
        self.db.execute("DELETE FROM google_oauth_sessions WHERE state_hash=?", (state_hash,))
        self._close_google_oauth_listener(state_hash)
        try:
            verifier = self.credentials.get(verifier_reference)
            token = self.google_oauth.exchange_code(code=code, verifier=verifier, redirect_uri=redirect_uri)
            if not str(token.get("refresh_token") or ""):
                raise GoogleOAuthError("Google did not grant offline authorization.")
            email = self.google_oauth.user_email(str(token.get("access_token") or ""))
            existing = self.db.fetchone("SELECT id,credential_reference FROM email_accounts WHERE email_address=? AND deleted_at IS NULL", (email,))
            token_reference = self.credentials.put(json_dumps(token), label="google-oauth")
            try:
                preset = self.registry.get("gmail")
                config = {
                    "smtp_host": preset.smtp_host, "smtp_port": preset.smtp_port, "smtp_security": preset.smtp_security,
                    "smtp_username": email, "imap_host": preset.imap_host, "imap_port": preset.imap_port,
                    "imap_security": preset.imap_security, "imap_username": email, "imap_folder": "INBOX",
                    "auth_method": "google_oauth", "oauth_provider": "google",
                }
                if existing:
                    # Reconnect replaces this mailbox's token atomically enough
                    # to preserve a usable prior reference on storage/db error.
                    old_reference = str(existing["credential_reference"] or "")
                    self.db.execute(
                        "UPDATE email_accounts SET name=?,provider='gmail',credential_reference=?,active=1,connection_config_json=?,connection_status_json='{}',updated_at=? WHERE id=?",
                        (f"Google — {email}", token_reference, json_dumps(config), utc_now(), existing["id"]),
                    )
                    if old_reference and old_reference != token_reference:
                        self.credentials.delete(old_reference)
                    message = "Google account reconnected securely. Test Send and Receive before use."
                else:
                    self.engine.add_email_account(
                        f"Google — {email}", "gmail", email, token_reference,
                        capabilities=preset.capabilities().to_dict(), connection_config=config,
                    )
                    message = "Google account connected securely. Test Send and Receive before use."
            except Exception:
                self.credentials.delete(token_reference)
                raise
        except (GoogleOAuthError, CredentialStoreError, ValueError):
            return self.settings_redirect("Google account connection failed. No account was saved.", "email-accounts")
        finally:
            self.credentials.delete(verifier_reference)
        return self.settings_redirect(message, "email-accounts")

    def save_email_account(self, form: dict[str, str]) -> tuple[str, str]:
        # This is the user-facing creation boundary. Keep generic connector
        # presets for internal/test/future use, but never let a crafted normal
        # UI POST create a current-product non-Gmail sender.
        provider = str(form.get("provider", "gmail") or "gmail").strip().lower()
        if not is_user_supported_email_provider(provider):
            raise ValueError("Unsupported email provider in this version. Only Gmail / Google Workspace is currently supported.")
        email = form.get("email_address", "").strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise ValueError("Enter a valid Gmail or Google Workspace email address.")
        # Google displays App Passwords in spaced groups. Accept that normal
        # paste format, while ensuring the original password never reaches a
        # database row, a notice, a log message, or a form re-render.
        secret = "".join(str(form.get("mail_password", "")).split())
        if not secret:
            raise ValueError("Enter a Google App Password. Do not use your normal Google password.")
        preset = self.registry.get("gmail")
        reference = self.credentials.put(json_dumps({"smtp_password": secret, "imap_password": secret}), label="email")
        config = {
            "smtp_host": preset.smtp_host, "smtp_port": preset.smtp_port, "smtp_security": preset.smtp_security,
            "smtp_username": email, "imap_host": preset.imap_host, "imap_port": preset.imap_port,
            "imap_security": preset.imap_security, "imap_username": email, "imap_folder": "INBOX",
            "auth_method": "app_password",
        }
        name = form.get("name", "").strip() or email.split("@", 1)[0]
        pending = {"id": "pending-gmail-connection", "provider": "gmail", "email_address": email, "credential_reference": reference}
        try:
            # SMTP proves this is a usable Sender Account. IMAP is a separate
            # reply-sync health check and must not discard a working sender.
            status = self.engine.email.validate_sender_connection(pending, config)
            # Persist the display projection from receive health, never a
            # potentially stale connector/cache projection supplied by an
            # older path.  The receive result remains the source of truth.
            status = self.engine.email._with_capability_status(status)
        except ConnectionValidationError:
            self.credentials.delete(reference)
            raise
        except (EmailConnectorError, CredentialStoreError) as exc:
            self.credentials.delete(reference)
            # Connector exception text can contain remote protocol details. The
            # UI deliberately exposes only fixed, safe diagnostics.
            raise ConnectionValidationError({
                "smtp_587_connect": "NOT_TESTED", "smtp_587_starttls": "NOT_TESTED", "smtp_587_auth": "NOT_TESTED",
                "smtp_465_connect": "NOT_TESTED", "smtp_465_tls": "NOT_TESTED", "smtp_465_auth": "NOT_TESTED",
                "imap_connect": "NOT_TESTED", "imap_ssl": "NOT_TESTED", "imap_auth": "NOT_TESTED",
                "category": "UNKNOWN_CONNECTION_ERROR",
                "reason": "Gmail connection validation could not be completed safely.",
            }) from exc
        try:
            existing = self.db.fetchone("SELECT id,credential_reference FROM email_accounts WHERE email_address=? AND deleted_at IS NULL", (email,))
            if existing:
                account_id = str(existing["id"])
                old_reference = str(existing["credential_reference"] or "")
                self.db.execute(
                    "UPDATE email_accounts SET name=?,provider='gmail',credential_reference=?,active=1,capabilities_json=?,connection_config_json=?,connection_status_json=?,updated_at=? WHERE id=?",
                    (name, reference, json_dumps(preset.capabilities().to_dict()), json_dumps(config), json_dumps({"account_id": account_id, **status}), utc_now(), account_id),
                )
                self.engine._invalidate_resource_campaigns("sender_account_id", account_id, "sender_account_reconnected")
                self.db.audit("Email Account Reconnected", None, "email_account", account_id, {"provider": "gmail", "email_address": email, "credential_reference": True})
                if old_reference and old_reference != reference:
                    self.credentials.delete(old_reference)
            else:
                account_id = self.engine.add_email_account(
                    name, "gmail", email, reference, capabilities=preset.capabilities().to_dict(), connection_config=config,
                    connection_status={"account_id": "", **status},
                )
                self.db.execute("UPDATE email_accounts SET connection_status_json=?,updated_at=? WHERE id=?", (json_dumps({"account_id": account_id, **status}), utc_now(), account_id))
        except Exception:
            self.credentials.delete(reference)
            raise
        return account_id, f"{name} — {email}"

    def create_email_account(self, form: dict[str, str]) -> WebResponse:
        account_id, _label = self.save_email_account(form)
        account = self.engine.email_account(account_id)
        status = _json(account.get("connection_status_json"), {})
        if status.get("receive", {}).get("ok"):
            notice = "✓ Gmail connected securely"
        else:
            notice = "✓ Gmail connected successfully. Sending is ready. Reply Sync will check Gmail automatically when you use Sync Replies Now."
        return self.settings_redirect(notice, "email-accounts")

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
        # The current wizard always submits an explicit geography scope. Keep
        # older API/form callers compatible: legacy region/city fields mean an
        # explicit selected-region scope; a country-only legacy submission means
        # the whole verified country.
        structured_locations = _json(form.get("geography_entities_json", ""), None)
        has_legacy_locations = bool(
            structured_locations or form.get("regions_json", "").strip() or form.get("regions", "").strip()
            or form.get("cities_json", "").strip() or form.get("cities", "").strip()
        )
        geography_scope = form.get("geography_scope", "").strip() or ("selected_regions" if has_legacy_locations else "entire_country")
        if geography_scope == "entire_country":
            selected_locations: list[dict[str, Any]] = []
        else:
            raw_locations: list[dict[str, Any] | str] = structured_locations if isinstance(structured_locations, list) else [
                *_form_list(form, "regions_json", "regions"), *_form_list(form, "cities_json", "cities"),
            ]
            if not raw_locations:
                raise ValueError("Select at least one research area, or choose Use Entire Country.")
            selected_locations = normalize_locations(raw_locations, country_code)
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
            if account["provider"] != "fake" and not is_user_supported_email_provider(account.get("provider")):
                raise ValueError("Unsupported email provider in this version. Only Gmail / Google Workspace is currently supported.")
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
        try:
            result = self._import_uploaded(campaign_id, form, files)
        except Exception as exc:
            # Spreadsheet parsers raise format-specific exceptions (for example
            # BadZipFile) that are not stable public API types. Treat every
            # ordinary parser/import failure as a recoverable workspace action,
            # while allowing process/system exceptions to propagate.
            if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            # A workspace upload failure is a recoverable user action: retain
            # the selected Campaign and show a safe, non-sensitive explanation.
            return self._research_workspace_redirect(
                campaign_id, form, "Research upload failed. No data was imported.", "research-actions"
            )
        return self._research_workspace_redirect(campaign_id, form, f"Imported {result['imported']} research rows", "research-job-history")

    def _import_uploaded(self, campaign_id: str, form: dict[str, str], files: dict[str, tuple[str, bytes]]) -> dict[str, Any]:
        filename, payload = files.get("research_file", ("research.csv", form.get("research_csv", "").encode()))
        if not payload:
            raise ValueError("Upload a CSV/XLSX file or paste CSV data.")
        lower = filename.lower()
        if not lower.endswith((".csv", ".xlsx")):
            raise ValueError("Upload a CSV or XLSX file.")
        suffix = ".xlsx" if lower.endswith(".xlsx") else ".csv"
        with tempfile.NamedTemporaryFile(prefix="outreach-web-upload-", suffix=suffix, delete=False) as handle:
            handle.write(payload); path = handle.name
        try:
            return self.engine.import_existing_research(campaign_id, path, mode="UPLOAD_ONLY", source_file=filename)
        finally:
            try: os.unlink(path)
            except OSError: pass

    def send_test(self, campaign_id: str, form: dict[str, str]) -> WebResponse:
        draft_id = form.get("draft_id") or None
        sender_account_id = form.get("sender_account_id", "").strip()
        test_recipient_id = form.get("test_recipient_id", "").strip()
        if not sender_account_id:
            page = self.page(
                "Preview Email",
                self.campaign_preview(campaign_id, draft_id or "", "Choose a Gmail sender before sending this TEST email."),
            )
            page.status = 400
            return page
        if form.get("confirmation") != "SEND TEST":
            page = self.page(
                "Preview Email",
                self.campaign_preview(campaign_id, draft_id or "", "Type SEND TEST to confirm a test-only send."),
            )
            page.status = 400
            return page
        try:
            result = self.engine.send_test(
                campaign_id, draft_id, sender_account_id=sender_account_id,
                test_recipient_id=test_recipient_id or None,
            )
        except (ValueError, EmailConnectorError) as exc:
            page = self.page("Preview Email", self.campaign_preview(campaign_id, draft_id or "", redact_error(exc)))
            page.status = 400
            return page
        return self.redirect(f"/campaigns/{campaign_id}?" + urlencode({"notice": f"Test sent only to {result['recipient']}"}))

    def process_reply_fixture(self, campaign_id: str, form: dict[str, str]) -> WebResponse:
        message = InboundMessage(message_id="web-fixture-" + os.urandom(6).hex(), sender_email=form.get("sender_email", "tester@example.test"), subject=form.get("subject", "Test reply"), body=form.get("body", ""))
        self.engine.process_inbound(campaign_id, message)
        return self.redirect("/replies?notice=Fixture+reply+processed")

    def _verification_base_url(self) -> str:
        return os.getenv("TRACKING_BASE_URL", "").strip() or "http://127.0.0.1:8787"

    def _verification_sent_notice(self, recipient_id: str) -> str:
        recipient = self.engine.test_recipient(recipient_id)
        return (
            f"Verification email sent to {recipient['email_address']}. "
            "Open the email on this computer and click the verification link."
        )

    def _verification_cooldown_notice(self, recipient_id: str) -> str:
        """Present the persisted 60-second resend guard without error codes."""
        message = "Verification email was recently sent. Please check your inbox before requesting another verification email."
        try:
            recipient = self.engine.test_recipient(recipient_id)
            sent_at = recipient.get("verification_sent_at") or ""
            last_sent = datetime.fromisoformat(str(sent_at).replace("Z", "+00:00"))
            if last_sent.tzinfo is None:
                last_sent = last_sent.replace(tzinfo=UTC)
            seconds = max(0, int((last_sent + timedelta(seconds=60) - datetime.now(UTC)).total_seconds()))
            if seconds:
                message += f" You can resend in {seconds}s."
        except (KeyError, TypeError, ValueError):
            pass
        return message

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
        recipient = self._bound_verified_test_recipient(config)
        if not recipient:
            return "Not verified — select an active verified Test Recipient"
        return f'{recipient["display_name"]} <{recipient["email_address"]}> — VERIFIED'

    def test_recipients_card(self) -> str:
        recipients = self.engine.list_test_recipients(include_disabled=True)
        real_accounts = []
        for account in self.engine.list_email_accounts():
            if not account["active"] or not is_user_supported_email_provider(account.get("provider")):
                continue
            caps = _json(account.get("capabilities_json"), {})
            status = _json(account.get("connection_status_json"), {})
            # A sender must have an explicitly successful SMTP check. Missing
            # legacy health data is never projected to ready by assumption.
            if caps.get("send", True) and status.get("send", {}).get("ok"):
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
        remote_note = 'Verification links must be opened on the computer running this local app.' if base.startswith('http://127.0.0.1') or base.startswith('http://localhost') else "Verification links use this app's configured address."
        return f'''<div class="card" id="test-recipients-card"><h2>Test Recipients</h2><p>Add an email address you control. It is separate from a Sender Email Account and receives restricted real Test emails only after ownership verification.</p><form method="post" action="/settings/test-recipients"><label>Display Name<input name="display_name" required placeholder="My personal inbox"></label><label>Test Recipient Email<input name="email_address" type="email" required placeholder="you@example.com"></label><label>Real Sender Account for verification<select name="sender_account_id">{sender_options}</select></label><button>Add &amp; Send Verification</button></form><p class="muted">{_e(remote_note)} Verification tokens are never displayed or stored in plaintext.</p><table><tr><th>Name</th><th>Email</th><th>Status</th><th>Actions</th></tr>{table}</table></div>'''

    @staticmethod
    def reply_sync_failure_reason(receive: dict[str, Any] | None) -> str:
        """Safe ordinary-language explanation for authoritative IMAP health."""
        health = receive if isinstance(receive, dict) else {}
        category = str(health.get("category") or "").upper()
        safe_reasons = {
            "NETWORK_TIMEOUT": "Connection timed out while reaching Gmail IMAP.",
            "DNS_FAILED": "Gmail IMAP could not be reached because its server address could not be resolved.",
            "IMAP_CONNECT_FAILED": "Could not connect securely to Gmail IMAP.",
            "IMAP_SSL_FAILED": "Could not establish a secure SSL connection to Gmail IMAP.",
            "IMAP_AUTH_FAILED": "Gmail rejected the IMAP login.",
            "SECURE_STORE_FAILED": "The saved Gmail credential could not be read from local secure storage.",
            "IMAP_SELECT_FAILED": "Gmail connected, but the inbox could not be opened.",
        }
        if category in safe_reasons:
            return safe_reasons[category]
        reason = str(health.get("reason") or "").strip()
        # Health results are already safe diagnostics. Do not include opaque
        # provider exceptions, but preserve a known ordinary-language reason.
        if reason and len(reason) <= 240 and not any(token in reason.lower() for token in ("password", "credential_reference", "traceback")):
            return reason
        return "Reply Sync could not complete its Gmail receive check. Try again later."

    def account_card(self, account: dict[str, Any]) -> str:
        """Render a Gmail account normally while preserving legacy rows safely.

        Legacy providers are historical data, not current-product senders. They
        remain editable/deletable, but never receive a misleading connection
        action or appear ready for Test, Production, or reply monitoring.
        """
        provider_id = str(account.get("provider") or "").strip().lower()
        supported = is_user_supported_email_provider(provider_id)
        status = _json(account.get("connection_status_json"), {})
        caps = _json(account.get("capabilities_json"), {})
        aid = _e(account["id"])
        enabled = bool(account["active"])
        try:
            provider = self.registry.get(provider_id).display_name
        except EmailConnectorError:
            provider = provider_id or "Unknown provider"
        actions = ""
        if supported:
            auth_method = str(_json(account.get("connection_config_json"), {}).get("auth_method") or "")
            # OAuth accounts can remain in local history for a future release,
            # but the current Gmail-only Settings UI never asks ordinary users
            # to understand or configure OAuth.
            connection_kind = "Google-connected account" if auth_method == "google_oauth" else "Google App Password"
            send_ready = bool(status.get("send", {}).get("ok"))
            # Use the same readiness predicate as the actual mailbox scan so
            # Settings cannot advertise Reply Sync as Ready from a stale field.
            readiness = resolve_reply_sync_readiness(dict(account))
            reply_ready = bool(readiness.get("ready"))
            # ``reply_sync_status`` is a projection only.  The stored receive
            # result decides whether this is Ready, not checked yet, or a real
            # failure; restart/page loads never invent a failure state.
            reply_status = str(readiness.get("state") or "NOT_CHECKED")
            sending = "✓ Ready" if send_ready else "Needs connection"
            reply_labels = {
                "READY": "✓ Ready", "NOT_CHECKED": "Not checked yet",
                "AUTH_ISSUE": "⚠ Needs Attention", "NEEDS_ATTENTION": "⚠ Needs Attention",
            }
            reply = reply_labels.get(reply_status, "Not checked yet") if caps.get("reply_monitor", True) else "Not Configured"
            connected = "Disabled" if not enabled else ("Connected" if send_ready else "Needs sending connection")
            actions = (
                f'<form class="inline" method="post" action="/settings/email-accounts/{aid}/test-sending"><button class="secondary">Test Sending</button></form>'
                f'<form class="inline" method="post" action="/settings/email-accounts/{aid}/retry-reply-sync"><button class="secondary">Retry Reply Sync</button></form>'
            )
            reply_reason = ""
            if caps.get("reply_monitor", True) and reply_status in {"AUTH_ISSUE", "NEEDS_ATTENTION"}:
                reply_reason = f'<p class="muted"><b>Reason:</b> {_e(self.reply_sync_failure_reason(status.get("receive")))}</p>'
            checked_at = status.get("receive", {}).get("checked_at") if isinstance(status.get("receive"), dict) else None
            last_checked = f'<p class="muted"><b>Last checked:</b> {_e(checked_at)}</p>' if checked_at else ""
            details = f'<p><b>Status:</b> {_e(connected)}</p><p><b>Authentication:</b> {_e(connection_kind)}</p><p><b>Sending:</b> {_e(sending)}</p><p><b>Reply Sync:</b> {_e(reply)}</p>{last_checked}{reply_reason}'
        else:
            details = '<p><b>Current version:</b> Unsupported in this version</p><p class="muted">Deferred / preserved for history. This account cannot be used for new Test Sends, Production readiness, or reply monitoring.</p>'
        actions += f'<details class="inline"><summary class="button secondary">Edit</summary><form method="post" action="/settings/email-accounts/{aid}/edit"><label>Account Name<input name="name" value="{_e(account["name"])}" required></label><button class="secondary">Save Name</button></form></details>'
        if enabled:
            actions += f'<form class="inline" method="post" action="/settings/email-accounts/{aid}/deactivate"><button class="secondary">Disable</button></form>'
        actions += f'<form class="inline" method="post" action="/settings/email-accounts/{aid}/delete"><button class="secondary">Delete</button></form>'
        card_anchor = _e(self.email_account_anchor(str(account["id"])))
        return f'<div class="card" id="{card_anchor}"><div class="split"><div><h3>{_e(account["name"])}</h3><p><a href="mailto:{_e(account["email_address"])}">{_e(account["email_address"])}</a></p><p class="muted">{_e(provider)} · {"Active" if enabled else "Disabled"}</p></div><div>{details}</div></div><div>{actions}</div></div>'

    @staticmethod
    def connection_notice(result: dict[str, Any]) -> str:
        sending = "Ready" if result.get("send", {}).get("ok") else "Not ready"
        receive = result.get("receive") if isinstance(result.get("receive"), dict) else {}
        if receive.get("ok") is True:
            reply = "Ready"
        elif "ok" not in receive:
            reply = "Not checked yet"
        else:
            reply = "Needs Attention"
        if result.get("send", {}).get("ok") and receive.get("ok") is not True:
            return f"Sending is ready. Reply Sync: {reply}."
        return f"Connection check complete — Sending: {sending} · Reply Sync: {reply}"



class SafeWSGIRequestHandler(WSGIRequestHandler):
    """Never put one-time verification tokens into local access logs."""
    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        path = urlparse(self.path).path if any(secret in self.path for secret in ("token=", "code=", "state=")) else self.path
        self.log_message('"%s" %s %s', path, str(code), str(size))


def serve_web(database_path: str, host: str = "127.0.0.1", port: int = 8787, *, open_browser: bool = True, with_tracking: bool = False, tracking_port: int = 8080) -> None:
    # Keep the safe loopback default for local development, while explicitly
    # allowing the wildcard bind Render requires for its reverse proxy.
    if host not in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}:
        raise ValueError("The Web App host must be a loopback address or a wildcard bind address.")
    db = Database(database_path); app = LocalWebApp(db)
    # ReplyMonitor is strictly for explicitly enabled Production monitoring.
    # It has its own thread-owned SQLite connection and is never needed for
    # manual TEST Reply Sync on /replies/sync.
    monitor: BackgroundReplyMonitor | None = None
    if app.engine.production_pilot_enabled():
        monitor = BackgroundReplyMonitor(db.path, app._build_reply_monitor_engine)
        monitor.start()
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
        if monitor is not None:
            monitor.stop()
        app.close()
        db.close()
