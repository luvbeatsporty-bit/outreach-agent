"""Deterministic Campaign Geography boundary enforcement.

This module is deliberately independent from search/AI providers.  Providers may
suggest a location, but only the offline typed geography registry can decide
whether a lead is inside a campaign's effective scope.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from . import geography


IN_SCOPE = "IN_SCOPE"
OUTSIDE_GEOGRAPHY = "OUTSIDE_GEOGRAPHY"
GEOGRAPHY_UNVERIFIED = "GEOGRAPHY_UNVERIFIED"


@dataclass(frozen=True)
class BoundaryResult:
    status: str
    reason: str
    matched_scope: dict[str, Any] | None = None
    normalized_location: dict[str, Any] | None = None
    failed_level: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "matched_scope": self.matched_scope,
            "normalized_location": self.normalized_location,
            "failed_level": self.failed_level,
            **self.details,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


def _text(value: Any) -> str:
    return str(value or "").strip()


def _code(value: Any) -> str:
    return _text(value).upper()


def _entity_dict(entity: geography.GeographyEntity | None) -> dict[str, Any] | None:
    return geography.location_display(entity) if entity else None


def _country_code(value: Any) -> str:
    raw = _text(value)
    if not raw:
        return ""
    return geography.normalize_country_code(raw) if len(raw) <= 3 else geography.code_for_name(raw)


def _selected_values(config: dict[str, Any]) -> list[dict[str, Any]]:
    selected = config.get("selected_locations") or []
    if selected:
        return [x for x in selected if isinstance(x, dict)]
    # Backward-compatible legacy campaigns.  These are intentionally resolved
    # through the local registry, never by string containment.
    code = _country_code(config.get("country_code") or config.get("country"))
    values: list[dict[str, Any]] = []
    for name in config.get("admin_level_1") or []:
        try:
            values.append(geography.location_display(geography.resolve_location(name, code, expected_level="admin_level_1")))
        except (ValueError, KeyError):
            continue
    for name in config.get("admin_level_2") or []:
        try:
            values.append(geography.location_display(geography.resolve_location(name, code, expected_level="admin_level_2")))
        except (ValueError, KeyError):
            continue
    for name in config.get("cities") or []:
        try:
            values.append(geography.location_display(geography.resolve_location(name, code, expected_level="city")))
        except (ValueError, KeyError):
            continue
    return values


def _is_ancestor(ancestor: geography.GeographyEntity, descendant: geography.GeographyEntity) -> bool:
    cursor = descendant
    while cursor.parent_id:
        if cursor.parent_id == ancestor.id:
            return True
        cursor = geography.entity_for_id(cursor.parent_id)  # type: ignore[assignment]
        if cursor is None:
            break
    return False


def effective_geography_scopes(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return deepest selected nodes, preserving independent campaign branches."""
    country_code = _country_code(config.get("country_code") or config.get("country"))
    selected_entities: list[geography.GeographyEntity] = []
    for value in _selected_values(config):
        entity = geography.entity_for_id(value.get("id") or value.get("external_code", ""))
        if entity is None and value.get("name"):
            try:
                entity = geography.resolve_location(value["name"], country_code)
            except ValueError:
                entity = None
        if entity and entity.country_code == country_code and entity.level != "country" and entity.id not in {x.id for x in selected_entities}:
            selected_entities.append(entity)
    leaves = [x for x in selected_entities if not any(x.id != y.id and _is_ancestor(x, y) for y in selected_entities)]
    return [_entity_dict(x) for x in sorted(leaves, key=lambda x: (x.country_code, x.external_code, x.name))]


def _resolve_level(value: Any, code_value: Any, country_code: str, level: str, parent: geography.GeographyEntity | None = None) -> geography.GeographyEntity | None:
    raw_code = _code(code_value)
    if raw_code:
        entity = geography.entity_for_id(raw_code)
        if entity and entity.country_code == country_code and entity.level == level and (parent is None or entity.parent_id == parent.id or _is_ancestor(parent, entity)):
            return entity
        return None
    raw = _text(value)
    if not raw or raw.casefold() in {"unknown", "unknown city", "n/a", "na", "none"}:
        return None
    matches = geography.find_verified_entities(raw, country_code, level=level, parent=parent)
    return matches[0] if len(matches) == 1 else None


def normalize_lead_geography(lead: Any) -> tuple[geography.GeographyEntity | None, dict[str, Any], str, str]:
    """Resolve the most specific verified lead entity and return diagnostics."""
    custom = getattr(lead, "custom_fields", {}) or {}
    country_code = _country_code(getattr(lead, "country_code", "") or custom.get("country_code") or getattr(lead, "country", ""))
    if not country_code or not geography.country_entity(country_code):
        return None, {}, "COUNTRY_NOT_VERIFIED", "country"
    admin1 = _resolve_level(getattr(lead, "admin_level_1", ""), getattr(lead, "admin_level_1_code", "") or custom.get("admin_level_1_code"), country_code, "admin_level_1")
    admin2 = _resolve_level(getattr(lead, "admin_level_2", ""), getattr(lead, "admin_level_2_code", "") or custom.get("admin_level_2_code"), country_code, "admin_level_2", admin1)
    # A supplied lower-level code can establish its parent path when names were omitted.
    city_raw = _text(getattr(lead, "city", ""))
    city = _resolve_level(city_raw, getattr(lead, "city_code", "") or custom.get("city_code"), country_code, "city", admin2 or admin1)
    city_unverified = bool(city_raw and city is None)
    entity = city or admin2 or admin1 or geography.country_entity(country_code)
    if entity is None:
        return None, {}, "LOCATION_NOT_VERIFIED", "location"
    normalized = _entity_dict(entity) or {}
    if city_unverified:
        return entity, normalized, "CITY_NOT_VERIFIED", "city"
    return entity, normalized, "", ""


def _country_scope(config: dict[str, Any]) -> geography.GeographyEntity | None:
    code = _country_code(config.get("country_code") or config.get("country"))
    return geography.country_entity(code)


def validate_lead_geography(campaign_geography: dict[str, Any], lead_geography: Any) -> BoundaryResult:
    """Validate a candidate against the campaign's deepest selected scope."""
    country = _country_scope(campaign_geography)
    if country is None:
        return BoundaryResult(GEOGRAPHY_UNVERIFIED, "CAMPAIGN_COUNTRY_NOT_VERIFIED", failed_level="country")
    entity, normalized, resolution_reason, resolution_level = normalize_lead_geography(lead_geography)
    lead_country = _country_code(getattr(lead_geography, "country_code", "") or getattr(lead_geography, "country", ""))
    if lead_country and lead_country != country.country_code:
        return BoundaryResult(OUTSIDE_GEOGRAPHY, "COUNTRY_MISMATCH", normalized_location=normalized or {"country_code": lead_country}, failed_level="country")
    scopes = effective_geography_scopes(campaign_geography)
    if entity is None:
        return BoundaryResult(GEOGRAPHY_UNVERIFIED, resolution_reason or "LOCATION_NOT_VERIFIED", failed_level=resolution_level or "location")
    # A partially resolved lead must never be guessed into a typed final scope.
    # First determine whether its verified parent path is outside the selected
    # branch. For example, Surrey/Guildford is OUTSIDE Greater London even when
    # Guildford is absent from the city registry. But an unknown city under an
    # explicitly selected England scope remains GEOGRAPHY_UNVERIFIED rather
    # than being accepted merely because England is broad enough to contain it.
    # Legacy campaigns without typed selections retain their historic
    # state-wide compatibility behavior unless they selected a city/locality.
    typed_scope_selected = bool(campaign_geography.get("selected_locations"))
    if resolution_reason and (typed_scope_selected or any(x.get("level") in {"city", "locality"} for x in scopes)):
        potential_match = not scopes or any(
            scope_entity
            and (entity.id == scope_entity.id or _is_ancestor(scope_entity, entity) or _is_ancestor(entity, scope_entity))
            for scope in scopes
            for scope_entity in [geography.entity_for_id(scope.get("id") or scope.get("external_code", ""))]
            if scope_entity
        )
        if potential_match:
            return BoundaryResult(GEOGRAPHY_UNVERIFIED, resolution_reason, matched_scope=scopes[0] if scopes else _entity_dict(country), normalized_location=normalized, failed_level=resolution_level or "location")
        deepest = scopes[0] if scopes else None
        return BoundaryResult(OUTSIDE_GEOGRAPHY, "CITY_OUTSIDE_SELECTED_SCOPE", matched_scope=deepest, normalized_location=normalized, failed_level="city")
    if not scopes:
        return BoundaryResult(IN_SCOPE, "COUNTRY_SCOPE", matched_scope=_entity_dict(country), normalized_location=normalized)
    for scope in scopes:
        scope_entity = geography.entity_for_id(scope.get("id") or scope.get("external_code", ""))
        if scope_entity and (entity.id == scope_entity.id or _is_ancestor(scope_entity, entity)):
            return BoundaryResult(IN_SCOPE, "WITHIN_SELECTED_SCOPE", matched_scope=scope, normalized_location=normalized)
    deepest = scopes[0] if scopes else None
    failed = deepest.get("level", "location") if deepest else "location"
    reason = {"country": "COUNTRY_MISMATCH", "admin_level_1": "ADMIN_LEVEL_1_OUTSIDE_SELECTED_SCOPE", "admin_level_2": "ADMIN_LEVEL_2_OUTSIDE_SELECTED_SCOPE", "city": "CITY_OUTSIDE_SELECTED_SCOPE"}.get(failed, "LOCATION_OUTSIDE_SELECTED_SCOPE")
    return BoundaryResult(OUTSIDE_GEOGRAPHY, reason, matched_scope=deepest, normalized_location=normalized, failed_level=failed)


def annotate_lead(lead: Any, result: BoundaryResult) -> Any:
    """Attach the decision to a mutable Lead without changing provider semantics."""
    lead.geography_status = result.status
    lead.geography_validation_reason = result.reason
    lead.geography_failed_level = result.failed_level
    lead.geography_matched_scope = result.matched_scope
    lead.normalized_geography = result.normalized_location
    if result.normalized_location:
        item = result.normalized_location
        lead.geography_entity_id = item.get("id", "")
        lead.normalized_geography_entity_id = item.get("id", "")
        lead.country_code = item.get("country_code", getattr(lead, "country_code", ""))
        cursor = geography.entity_for_id(item.get("id", ""))
        while cursor:
            if cursor.level == "admin_level_1":
                lead.admin_level_1 = cursor.name
                lead.admin_level_1_code = cursor.external_code
            elif cursor.level == "admin_level_2":
                lead.admin_level_2 = cursor.name
                lead.admin_level_2_code = cursor.external_code
            elif cursor.level == "city":
                lead.city = cursor.name
                lead.city_code = cursor.external_code
            cursor = geography.entity_for_id(cursor.parent_id or "")
    return lead
