"""Campaign-scoped active template resolution.

The Campaign's explicit ``template_id`` + ``template_version`` assignment is
 the only source of truth for a usable outreach template.  This module is
 intentionally dependency-free so workflow, Production, and web code share
 exactly the same fail-closed rules.
"""
from __future__ import annotations

import json
from typing import Any

from .rich_email import blocks_from_template, normalize_blocks, validate_blocks_assets
from .template_variables import mappings_complete, stored_or_inferred_mappings


def _config(row: Any) -> dict[str, Any]:
    try:
        return json.loads(row["config_json"] or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _usable_text(value: Any) -> bool:
    return bool(str(value or "").strip())


def resolve_active_campaign_template(db: Any, campaign_id: str) -> dict[str, Any] | None:
    """Resolve the explicitly assigned, current usable template version.

    ``None`` means the campaign is not currently allowed to create new drafts
    or pass template readiness.  Historical outbound messages remain readable
    because they carry their own immutable template/version snapshot.
    """
    campaign = db.fetchone("SELECT id,config_json,deleted_at,restorable FROM campaigns WHERE id=?", (campaign_id,))
    if not campaign or campaign["deleted_at"] or not bool(campaign["restorable"] if campaign["restorable"] is not None else 1):
        return None
    config = _config(campaign)
    template_id = str(config.get("template_id") or "").strip()
    try:
        version = int(config.get("template_version"))
    except (TypeError, ValueError):
        return None
    if not template_id or version <= 0:
        return None
    row = db.fetchone(
        """SELECT t.id AS template_id,t.name,t.mode,t.active AS template_active,
                  t.deleted_at AS template_deleted_at,t.purged_at AS template_purged_at,
                  tv.id AS template_version_id,tv.version,tv.subject_template,tv.body_template,tv.rich_content_json,tv.variable_mappings_json
             FROM templates t JOIN template_versions tv ON tv.template_id=t.id
            WHERE t.id=? AND tv.version=?""",
        (template_id, version),
    )
    if not row:
        return None
    result = dict(row)
    if not result["template_active"] or result["template_deleted_at"] or result["template_purged_at"]:
        return None
    if not _usable_text(result.get("name")) or not _usable_text(result.get("subject_template")):
        return None
    try:
        blocks = blocks_from_template(result)
        if not blocks:
            return None
        validate_blocks_assets(db, blocks)
        mappings = stored_or_inferred_mappings(result.get("subject_template"), blocks, result.get("variable_mappings_json"))
        if not mappings_complete(mappings):
            return None
    except (TypeError, ValueError, KeyError):
        return None
    result["variable_mappings"] = mappings
    result["template_id"] = str(result["template_id"])
    result["template_version"] = int(result["version"])
    return result


def resolve_template_version(db: Any, template_id: str, version: int | str) -> dict[str, Any] | None:
    """Resolve a candidate version using the same active/usable rules."""
    try:
        version_int = int(version)
    except (TypeError, ValueError):
        return None
    if not str(template_id or "").strip() or version_int <= 0:
        return None
    row = db.fetchone(
        """SELECT t.id AS template_id,t.name,t.mode,t.active AS template_active,
                  t.deleted_at AS template_deleted_at,t.purged_at AS template_purged_at,
                  tv.id AS template_version_id,tv.version,tv.subject_template,tv.body_template,tv.rich_content_json,tv.variable_mappings_json
             FROM templates t JOIN template_versions tv ON tv.template_id=t.id
            WHERE t.id=? AND tv.version=?""",
        (str(template_id).strip(), version_int),
    )
    if not row:
        return None
    result = dict(row)
    if not result["template_active"] or result["template_deleted_at"] or result["template_purged_at"]:
        return None
    if not _usable_text(result.get("name")) or not _usable_text(result.get("subject_template")):
        return None
    try:
        blocks = blocks_from_template(result)
        if not blocks:
            return None
        validate_blocks_assets(db, blocks)
        mappings = stored_or_inferred_mappings(result.get("subject_template"), blocks, result.get("variable_mappings_json"))
        if not mappings_complete(mappings):
            return None
    except (TypeError, ValueError, KeyError):
        return None
    result["variable_mappings"] = mappings
    result["template_id"] = str(result["template_id"])
    result["template_version"] = int(result["version"])
    return result
