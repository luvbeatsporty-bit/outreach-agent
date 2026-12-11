"""Deterministic, versioned template-variable detection and mapping.

This module deliberately accepts only the same bounded ``{{identifier}}``
syntax as the renderer.  It never evaluates expressions and it keeps an
author's source token separate from the canonical render key.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

from .template_renderer import normalize_variable_name, render_template

_MUSTACHE = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")

# These keys are backed by CampaignEngine's existing contact/company values.
VARIABLE_FIELDS: tuple[dict[str, str], ...] = (
    {"key": "first_name", "label": "Contact First Name"},
    {"key": "contact_name", "label": "Contact Full Name"},
    {"key": "contact_role", "label": "Contact Role"},
    {"key": "company_name", "label": "Company / Organization Name"},
    {"key": "website", "label": "Website"},
    {"key": "country", "label": "Country"},
    {"key": "region_city", "label": "Region / City"},
    {"key": "email", "label": "Email"},
)
_FIELD_BY_KEY = {item["key"]: item for item in VARIABLE_FIELDS}

# These are stable variables rendered by the pre-Phase-4 Template engine.
# They are not new data columns and they intentionally remain outside the
# manual mapping picker: they already resolve from a Campaign destination or
# from established research facts.  Keeping them explicit avoids silently
# treating arbitrary unknown placeholders as usable while preserving existing
# Templates that rely on these documented renderer values.
_LEGACY_RENDER_FIELDS = {
    "tracked_website_url": "Tracked Website URL",
    "tracking_url": "Tracked Website URL",
    "destination_website_url": "Destination Website URL",
    "recent_renovation": "Recent Renovation",
}

_ALIASES = {
    "firstname": "first_name",
    "first_name": "first_name",
    "golfclub": "company_name",
    "company": "company_name",
    "companyname": "company_name",
    "company_name": "company_name",
}


def supported_field_options() -> list[dict[str, str]]:
    return [dict(item) for item in VARIABLE_FIELDS]


def _iter_variable_matches(text: Any) -> Iterable[re.Match[str]]:
    return _MUSTACHE.finditer(str(text or ""))


def detect_template_variables(subject: Any, blocks: Any) -> list[dict[str, str]]:
    """Return unique source tokens from subject, text blocks, and link labels.

    Ordering follows first appearance. Images and destination-link URLs are
    intentionally excluded: neither is customer-facing template text.
    """
    texts: list[Any] = [subject]
    if isinstance(blocks, str):
        try:
            blocks = json.loads(blocks)
        except (TypeError, ValueError, json.JSONDecodeError):
            blocks = []
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                texts.append(block.get("content"))
            elif block.get("type") == "destination_link":
                texts.append(block.get("label"))
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for text in texts:
        for match in _iter_variable_matches(text):
            token = match.group(0)
            if token in seen:
                continue
            seen.add(token)
            result.append({"source_token": token, "source_name": match.group(1)})
    return result


def default_mapping_for_name(source_name: Any) -> str:
    """Return an approved canonical key for a recognized source placeholder."""
    normalized = normalize_variable_name(str(source_name or ""))
    return _ALIASES.get(normalized, normalized if normalized in _LEGACY_RENDER_FIELDS else "")


def _is_supported_mapping_key(value: Any) -> bool:
    return str(value or "") in _FIELD_BY_KEY or str(value or "") in _LEGACY_RENDER_FIELDS


def _mapping_label(key: str) -> str:
    field = _FIELD_BY_KEY.get(key)
    return field["label"] if field else _LEGACY_RENDER_FIELDS.get(key, "")


def _mapping_input(value: Any) -> dict[str, str]:
    if not value:
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
    result: dict[str, str] = {}
    if isinstance(value, dict):
        for token, key in value.items():
            result[str(token)] = str(key or "")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item.get("source_token"):
                result[str(item["source_token"])] = str(item.get("canonical_key") or "")
    return result


def reconcile_variable_mappings(
    subject: Any,
    blocks: Any,
    submitted_mappings: Any = None,
    existing_mappings: Any = None,
) -> list[dict[str, str]]:
    """Infer/reconcile current requirements without mutating older versions."""
    submitted = _mapping_input(submitted_mappings)
    existing = _mapping_input(existing_mappings)
    mappings: list[dict[str, str]] = []
    for detected in detect_template_variables(subject, blocks):
        token, source_name = detected["source_token"], detected["source_name"]
        default_key = default_mapping_for_name(source_name)
        # An explicit browser selection wins; then keep an old manual mapping;
        # aliases are always deterministically recognized.
        key = submitted.get(token, existing.get(token, default_key))
        if not _is_supported_mapping_key(key):
            key = default_key if _is_supported_mapping_key(default_key) else ""
        label = _mapping_label(key)
        if not label:
            mappings.append({
                "source_token": token, "source_name": source_name,
                "canonical_key": "", "label": "", "status": "needs_mapping",
            })
        else:
            mappings.append({
                "source_token": token, "source_name": source_name,
                "canonical_key": key, "label": label,
                "status": "recognized" if default_key == key else "mapped",
            })
    return mappings


def mappings_complete(mappings: Any) -> bool:
    parsed = _mapping_input(mappings)
    # A complete template can have no detected variables. For a list preserve
    # its records so unresolved variables cannot become silently usable.
    if isinstance(mappings, list):
        return all(_is_supported_mapping_key(item.get("canonical_key")) for item in mappings if isinstance(item, dict))
    return all(_is_supported_mapping_key(key) for key in parsed.values())


def stored_or_inferred_mappings(subject: Any, blocks: Any, stored: Any) -> list[dict[str, str]]:
    """Use stored version data when present; safely infer legacy versions."""
    return reconcile_variable_mappings(subject, blocks, existing_mappings=stored)


def mapped_template_text(template: Any, mappings: Any) -> str:
    """Convert mapped source tokens in-memory, preserving stored source text."""
    by_token = _mapping_input(mappings)

    def replace(match: re.Match[str]) -> str:
        key = by_token.get(match.group(0), "")
        return "{{" + key + "}}" if _is_supported_mapping_key(key) else match.group(0)

    return _MUSTACHE.sub(replace, str(template or ""))


def mapped_blocks(blocks: Any, mappings: Any) -> list[dict[str, Any]]:
    """Return rendering-only block copies; link URLs and images stay untouched."""
    raw = blocks
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            raw = []
    result: list[dict[str, Any]] = []
    for block in raw if isinstance(raw, list) else []:
        if not isinstance(block, dict):
            continue
        item = dict(block)
        if item.get("type") == "text":
            item["content"] = mapped_template_text(item.get("content"), mappings)
        elif item.get("type") == "destination_link":
            item["label"] = mapped_template_text(item.get("label"), mappings)
        result.append(item)
    return result


def render_mapped_template(template: Any, values: dict[str, Any], mappings: Any):
    return render_template(mapped_template_text(template, mappings), values)
