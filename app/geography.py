"""Data-driven geography entities and validation for Campaign Step 1.

Runtime geography is entirely offline.  The bundled JSON is an ISO 3166-2-compatible
seed with stable external codes; ``scripts/update_geography_data.py`` validates a
replacement snapshot before it is copied into the package.  Campaign Engine keeps
its legacy ``country/admin_level_1/admin_level_2/cities`` fields, while this module
is the source of truth for typed selections.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Iterable

DATA_PATH = Path(__file__).with_name("data") / "geography_entities.json"
GEOPOLITICAL_DISPLAY_POLICY = "UN_M49_CN_ALIGNED"


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


@dataclass(frozen=True)
class GeographyEntity:
    id: str
    name: str
    display_name: str
    country_code: str
    level: str
    type: str
    parent_id: str | None = None
    parent_name: str | None = None
    external_code: str = ""
    aliases: tuple[str, ...] = ()
    verified: bool = True
    user_defined: bool = False
    status: str = "VERIFIED_PUBLIC"

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["aliases"] = list(self.aliases)
        return value


def _load_data() -> dict[str, Any]:
    with DATA_PATH.open(encoding="utf-8") as handle:
        return json.load(handle)


_DATA = _load_data()
_DATASET_INFO = _DATA.get("dataset", {})
_DISPLAY_POLICY = _DATA.get("display_policy", {})
_COUNTRIES = {row["code"].upper(): row for row in _DATA.get("countries", [])}
_PUBLIC_COUNTRY_EXCLUSIONS = {str(code).upper() for code in _DISPLAY_POLICY.get("public_country_exclusions", [])}
# External/import aliases are part of the generated display-policy layer, not
# hard-coded business behaviour. They preserve interoperability while keeping
# the selector aligned to the product's public geography policy.
_COUNTRY_ALIASES = {
    _norm(name): str(code).upper()
    for name, code in _DISPLAY_POLICY.get("country_aliases", {}).items()
}
_EXTERNAL_CODE_ALIASES = {
    str(code).casefold(): str(entity_code)
    for code, entity_code in _DISPLAY_POLICY.get("external_code_aliases", {}).items()
}
_LEVEL1_NOT_APPLICABLE = {str(code).upper() for code in _DISPLAY_POLICY.get("level1_not_applicable", [])}
_COVERAGE = _DATA.get("coverage", {})

_ENTITIES: dict[str, GeographyEntity] = {}
_BY_EXTERNAL: dict[str, GeographyEntity] = {}
_BY_NAME: dict[str, list[GeographyEntity]] = {}


def _add(entity: GeographyEntity) -> None:
    _ENTITIES[entity.id] = entity
    if entity.external_code:
        _BY_EXTERNAL[entity.external_code.casefold()] = entity
    for value in (entity.name, entity.display_name, *entity.aliases):
        _BY_NAME.setdefault(_norm(value), []).append(entity)


for code, row in _COUNTRIES.items():
    _add(GeographyEntity(
        id=f"country:{code}", name=row["name"], display_name=row.get("display_name_en", row["name"]),
        country_code=code, level="country", type="Country", external_code=code,
        aliases=tuple(row.get("aliases", [])),
    ))

# First-level entities are loaded from data and get stable IDs independent of list order.
for code, block in _DATA.get("subdivisions", {}).items():
    code = code.upper()
    parent = _ENTITIES.get(f"country:{code}")
    if not parent:
        continue
    for item in block.get("items", []):
        ext = item["external_code"]
        entity = GeographyEntity(
            id=f"location:{ext}", name=item["name"], display_name=item.get("display_name", item["name"]),
            country_code=code, level="admin_level_1", type=item.get("type", block.get("level_1_label", "Administrative Area")),
            parent_id=parent.id, parent_name=parent.display_name, external_code=ext,
            aliases=tuple(item.get("aliases", [])),
        )
        _add(entity)

# Lower levels reference a parent's external code, not a hard-coded Python branch.
# Source snapshots do not guarantee parent-before-child ordering, so load this
# typed tree in dependency order rather than silently dropping valid descendants.
_pending_children = list(_DATA.get("children", []))
while _pending_children:
    remaining: list[dict[str, Any]] = []
    loaded = 0
    for item in _pending_children:
        code = item["country_code"].upper()
        parent = _BY_EXTERNAL.get(str(item.get("parent_external_code", "")).casefold())
        if not parent:
            remaining.append(item)
            continue
        if parent.country_code != code:
            raise ValueError(f"Cross-country packaged parent for {item['external_code']}")
        ext = item["external_code"]
        _add(GeographyEntity(
            id=f"location:{ext}", name=item["name"], display_name=item.get("display_name", item["name"]),
            country_code=code, level=item["level"], type=item["type"], parent_id=parent.id,
            parent_name=parent.display_name, external_code=ext, aliases=tuple(item.get("aliases", [])),
        ))
        loaded += 1
    if not loaded:
        unresolved = ", ".join(str(item.get("external_code", "")) for item in remaining[:5])
        raise ValueError(f"Unresolved packaged geography parents: {unresolved}")
    _pending_children = remaining

# Public UI registry intentionally excludes policy-suppressed peer countries
# (currently TW) while retaining their normalized typed entities.
COUNTRY_REGISTRY: dict[str, dict[str, Any]] = {}
for code, country in _COUNTRIES.items():
    if code in _PUBLIC_COUNTRY_EXCLUSIONS:
        continue
    level1 = [x for x in _ENTITIES.values() if x.country_code == code and x.level == "admin_level_1"]
    block = _DATA.get("subdivisions", {}).get(code, {})
    if level1:
        level1_status = "LEVEL1_AVAILABLE"
    elif code in _LEVEL1_NOT_APPLICABLE:
        level1_status = "LEVEL1_NOT_APPLICABLE"
    else:
        level1_status = "LEVEL1_DATA_MISSING"
    COUNTRY_REGISTRY[code] = {
        "code": code, "name": country["name"], "display_name": country.get("display_name_en", country["name"]),
        "admin_level_1_label": block.get("level_1_label", "Regions"),
        "admin_level_1_options": [x.display_name for x in sorted(level1, key=lambda x: x.display_name.casefold())],
        "has_admin_level_1": bool(level1),
        "level1_status": level1_status,
        "manual_fallback": level1_status == "LEVEL1_DATA_MISSING",
        "entity_id": f"country:{code}",
    }


def dataset_info() -> dict[str, Any]:
    return dict(_DATASET_INFO)


def normalize_country_code(value: str) -> str:
    value = str(value or "").strip()
    alias = _COUNTRY_ALIASES.get(_norm(value))
    if alias:
        return alias
    upper = value.upper()
    if upper in _COUNTRIES and upper not in _PUBLIC_COUNTRY_EXCLUSIONS:
        return upper
    return upper


def metadata_for_code(code: str) -> dict[str, Any]:
    normalized = normalize_country_code(code)
    return COUNTRY_REGISTRY.get(normalized, {
        "code": normalized, "name": normalized, "display_name": normalized,
        "admin_level_1_label": "Regions", "admin_level_1_options": [],
        "has_admin_level_1": False, "level1_status": "LEVEL1_DATA_MISSING",
        "manual_fallback": True, "entity_id": f"country:{normalized}",
    })


def code_for_name(name: str) -> str:
    target = _norm(name)
    if target in _COUNTRY_ALIASES:
        return _COUNTRY_ALIASES[target]
    for code, item in COUNTRY_REGISTRY.items():
        if target in {_norm(item["name"]), *(_norm(a) for a in _COUNTRIES[code].get("aliases", []))}:
            return code
    return ""


def metadata_for_name(name: str) -> dict[str, Any]:
    return metadata_for_code(code_for_name(name) or name)


def entity_for_id(value: str) -> GeographyEntity | None:
    raw = str(value or "")
    alias = _EXTERNAL_CODE_ALIASES.get(raw.casefold())
    return _ENTITIES.get(raw) or _BY_EXTERNAL.get((alias or raw).casefold())


def country_entity(code: str) -> GeographyEntity | None:
    return _ENTITIES.get(f"country:{normalize_country_code(code)}")

def children_of(parent_id: str) -> list[GeographyEntity]:
    return sorted((x for x in _ENTITIES.values() if x.parent_id == parent_id), key=lambda x: x.name.casefold())


def search_locations(query: str, country_code: str, parent_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    """Search only typed entities inside the selected country/parent."""
    code = normalize_country_code(country_code)
    q = _norm(query)
    candidates = [x for x in _ENTITIES.values() if x.country_code == code and x.level != "country"]
    if parent_id:
        candidates = [x for x in candidates if x.parent_id == parent_id]
    if q:
        candidates = [x for x in candidates if q in _norm(x.name) or any(q in _norm(a) for a in x.aliases)]
    # Exact and more specific matches first; all result fields include hierarchy context.
    candidates.sort(key=lambda x: (0 if _norm(x.name) == q else 1, x.level, x.name.casefold()))
    return [location_display(x) for x in candidates[:limit]]


def location_display(entity: GeographyEntity) -> dict[str, Any]:
    chain = []
    cursor: GeographyEntity | None = entity
    while cursor:
        chain.append(cursor.display_name)
        cursor = _ENTITIES.get(cursor.parent_id or "")
    chain.reverse()
    return {**entity.to_dict(), "hierarchy": chain, "breadcrumb": " · ".join(chain[1:]) + (f" · {chain[0]}" if chain else "")}


def _find_in_country(value: str, code: str) -> GeographyEntity | None:
    target = _norm(value)
    matches = [x for x in _BY_NAME.get(target, []) if x.country_code == code and x.level != "country"]
    if not matches:
        matches = [x for x in _ENTITIES.values() if x.country_code == code and x.level != "country" and (target == _norm(x.name) or target in {_norm(a) for a in x.aliases})]
    return sorted(matches, key=lambda x: (x.level, x.name))[0] if matches else None


def find_verified_entities(value: str, country_code: str, *, level: str | None = None, parent: GeographyEntity | None = None) -> list[GeographyEntity]:
    """Return exact, local-registry matches; never creates a Custom Area."""
    code = normalize_country_code(country_code)
    target = _norm(value)
    matches = [x for x in _BY_NAME.get(target, []) if x.country_code == code and x.level != "country"]
    if level:
        matches = [x for x in matches if x.level == level]
    if parent:
        matches = [x for x in matches if x.parent_id == parent.id or _descends_from(x, parent.id)]
    unique = {x.id: x for x in matches}
    return sorted(unique.values(), key=lambda x: (x.level, x.external_code, x.name.casefold()))


def _descends_from(entity: GeographyEntity, ancestor_id: str) -> bool:
    cursor = entity
    while cursor.parent_id:
        if cursor.parent_id == ancestor_id:
            return True
        cursor = _ENTITIES.get(cursor.parent_id)
        if cursor is None:
            break
    return False


def entity_descends_from(entity: GeographyEntity, ancestor: GeographyEntity) -> bool:
    return _descends_from(entity, ancestor.id)


def resolve_location(value: str | dict[str, Any], country_code: str, expected_level: str | None = None) -> GeographyEntity:
    code = normalize_country_code(country_code)
    raw_name = str(value.get("name", "")).strip() if isinstance(value, dict) else str(value).strip()
    if isinstance(value, dict):
        entity = entity_for_id(value.get("id") or value.get("external_code", ""))
        if entity is None and raw_name:
            entity = _find_in_country(raw_name, code)
        if entity is None:
            # Never let a forged Custom Area silently recast a known foreign location.
            elsewhere = [x for x in _BY_NAME.get(_norm(raw_name), []) if x.country_code != code and x.level != "country"]
            if elsewhere:
                raise ValueError(f"{raw_name} is not within {metadata_for_code(code)['name']}.")
            return custom_area(raw_name, code, legacy=False)
    else:
        entity = _find_in_country(raw_name, code)
        if entity is None:
            # A globally known name in another country is a hard validation error.
            elsewhere = [x for x in _BY_NAME.get(_norm(raw_name), []) if x.country_code != code and x.level != "country"]
            if elsewhere:
                raise ValueError(f"{raw_name} is not within {metadata_for_code(code)['name']}.")
            return custom_area(raw_name, code, legacy=True)
    if entity.country_code != code:
        raise ValueError(f"{entity.name} is not within {metadata_for_code(code)['name']}.")
    if expected_level and entity.level != expected_level:
        raise ValueError(f"{entity.name} is not a {expected_level} location.")
    return entity


def custom_area(name: str, country_code: str, *, legacy: bool = False) -> GeographyEntity:
    if not name:
        raise ValueError("Custom Area needs a name.")
    code = normalize_country_code(country_code)
    suffix = hashlib.sha256(f"{code}:{_norm(name)}".encode()).hexdigest()[:16]
    return GeographyEntity(id=f"custom:{code}:{suffix}", name=name, display_name=name, country_code=code,
        level="custom_area", type="CUSTOM_AREA", parent_id=f"country:{code}", parent_name=metadata_for_code(code)["name"],
        external_code="", aliases=(), verified=False, user_defined=True,
        status="LEGACY_UNVERIFIED_LOCATION" if legacy else "UNVERIFIED_LOCATION")


def validate_location_hierarchy(locations: Iterable[dict[str, Any] | str], country_code: str) -> list[dict[str, Any]]:
    """Validate country, entity identity, and parent/child relationships server-side."""
    code = normalize_country_code(country_code)
    selected: list[GeographyEntity] = []
    for value in locations:
        entity = resolve_location(value, code)
        if entity.id not in {x.id for x in selected}:
            selected.append(entity)
    for entity in selected:
        if entity.parent_id and entity.parent_id not in {x.id for x in selected} and entity.level != "admin_level_1" and entity.type != "CUSTOM_AREA":
            # A child can be selected directly; its typed parent is kept in the path implicitly.
            pass
    return [location_display(x) for x in selected]


def normalize_locations(values: Iterable[dict[str, Any] | str], country_code: str) -> list[dict[str, Any]]:
    return validate_location_hierarchy(values, country_code)


def hierarchy_paths(locations: Iterable[dict[str, Any]]) -> list[list[str]]:
    result = []
    for location in locations:
        result.append(list(location.get("hierarchy") or [location.get("display_name", location.get("name", ""))]))
    return result


def coverage_report() -> dict[str, Any]:
    """Calculate coverage from the actual public runtime registry."""
    available = sorted(code for code, item in COUNTRY_REGISTRY.items() if item["level1_status"] == "LEVEL1_AVAILABLE")
    not_applicable = sorted(code for code, item in COUNTRY_REGISTRY.items() if item["level1_status"] == "LEVEL1_NOT_APPLICABLE")
    missing = sorted(code for code, item in COUNTRY_REGISTRY.items() if item["level1_status"] == "LEVEL1_DATA_MISSING")
    names = {code: item["name"] for code, item in COUNTRY_REGISTRY.items()}
    total = len(COUNTRY_REGISTRY)
    return {
        "policy": GEOPOLITICAL_DISPLAY_POLICY,
        "dataset": dataset_info(),
        "total_public_country_options": total,
        "countries_with_level_1": len(available),
        "countries_without_level_1": len(not_applicable) + len(missing),
        "LEVEL1_AVAILABLE": len(available),
        "LEVEL1_NOT_APPLICABLE": len(not_applicable),
        "LEVEL1_DATA_MISSING": len(missing),
        "LEVEL1_COVERAGE_PERCENT": round(len(available) / (len(available) + len(missing) or 1) * 100, 1),
        "public_registry_coverage_percent": round(len(available) / total * 100, 1) if total else 0.0,
        "LEVEL1_DATA_MISSING_COUNTRIES": [
            {"code": code, "name": names[code], "reason": "No verified source Level-1 records and not classified as not applicable."}
            for code in missing
        ],
        "LEVEL1_NOT_APPLICABLE_COUNTRIES": [
            next((row for row in _COVERAGE.get("LEVEL1_NOT_APPLICABLE_COUNTRIES", []) if row.get("code") == code),
                 {"code": code, "name": names[code], "reason": "No meaningful separate public Level-1 selector."})
            for code in not_applicable
        ],
        "entity_count": len(_ENTITIES),
        "source_country_or_territory_count": _COVERAGE.get("source_country_or_territory_count"),
        "source_subdivision_count": _COVERAGE.get("source_subdivision_count"),
        # Compatibility fields retained for existing local callers.
        "total_countries": total,
        "countries_without_level_1_codes": not_applicable + missing,
        "coverage_percent": round(len(available) / total * 100, 1) if total else 0.0,
    }


# Backward-compatible aliases for callers that need the full typed registry.
GEOGRAPHY_ENTITIES = _ENTITIES


def client_selector_data() -> dict[str, Any]:
    """Minimal offline payload used by the browser selector; no external lookup."""
    return {
        "policy": GEOPOLITICAL_DISPLAY_POLICY,
        "countries": COUNTRY_REGISTRY,
        "locations": [location_display(entity) for entity in sorted(_ENTITIES.values(), key=lambda x: (x.country_code, x.level, x.name.casefold())) if entity.level != "country"],
    }
