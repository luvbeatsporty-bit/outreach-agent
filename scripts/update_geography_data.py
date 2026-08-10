#!/usr/bin/env python3
"""Offline Geography source verification and import pipeline.

The only supported external input is a user-supplied, pinned source ZIP.  This
script reads the approved JSON data and license/provenance text from that ZIP;
it never imports, installs, or executes the source project's Python code.

Pipeline:
  pinned source ZIP -> validate -> normalize -> display policy -> overrides
  -> geography_entities.json -> coverage report -> tests/build verification
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "app" / "data" / "geography_entities.json"
OVERRIDES = ROOT / "app" / "data" / "geography_overrides.json"
DEFAULT_SOURCE_ZIP = ROOT / "vendor_sources" / "iso3166-2_v1.8.2.zip"
SOURCE_VERSION = "1.8.2"
SOURCE_REPOSITORY = "amckenna41/iso3166-2"
SOURCE_URL = "https://github.com/amckenna41/iso3166-2"
POLICY = "UN_M49_CN_ALIGNED"


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _source_members(names: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for name in names:
        normalized = name.replace("\\", "/")
        if normalized.endswith("/iso3166_2/iso3166-2.json"):
            result["data"] = name
        elif normalized.endswith("/LICENSE"):
            result["license"] = name
        elif normalized.endswith("/README.md") and normalized.count("/") == 1:
            result["readme"] = name
        elif normalized.endswith("/iso3166_2/__init__.py"):
            result["init"] = name
    return result


def validate_raw_source(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Source dataset must be a JSON object keyed by ISO alpha-2 country code.")
    if len(raw) != 249:
        raise ValueError(f"Unexpected source country/territory count: {len(raw)} (expected 249).")
    codes = {str(code).upper() for code in raw}
    if any(len(code) != 2 or not code.isalpha() for code in codes):
        raise ValueError("Source contains an invalid ISO alpha-2 country code.")
    all_codes: list[str] = []
    parent_rows: list[tuple[str, str, str]] = []
    allowed_keys = {"name", "localOtherName", "type", "parentCode", "flag", "latLng", "history"}
    for country_code, entries in raw.items():
        cc = str(country_code).upper()
        if not isinstance(entries, dict):
            raise ValueError(f"Source country block is not an object: {cc}")
        for external_code, item in entries.items():
            code = str(external_code).strip()
            if not code or not code.upper().startswith(cc + "-"):
                raise ValueError(f"Invalid subdivision code for {cc}: {code}")
            if code.casefold() in {x.casefold() for x in all_codes}:
                raise ValueError(f"Duplicate subdivision code: {code}")
            if not isinstance(item, dict) or not str(item.get("name", "")).strip() or not str(item.get("type", "")).strip():
                raise ValueError(f"Subdivision needs name and type: {cc}/{code}")
            if set(item) - allowed_keys:
                raise ValueError(f"Unexpected source fields in {cc}/{code}: {sorted(set(item) - allowed_keys)}")
            all_codes.append(code)
            parent = str(item.get("parentCode") or "").strip()
            if parent:
                parent_rows.append((cc, code, parent))
    code_set = {x.casefold() for x in all_codes}
    missing = [row for row in parent_rows if row[2].casefold() not in code_set]
    cross_country = [row for row in parent_rows if not row[2].upper().startswith(row[0] + "-")]
    if missing:
        raise ValueError(f"Source has {len(missing)} missing parent codes; first={missing[0]}")
    if cross_country:
        raise ValueError(f"Source has {len(cross_country)} cross-country parent codes; first={cross_country[0]}")
    return {
        "country_or_territory_count": len(raw),
        "subdivision_count": len(all_codes),
        "unique_subdivision_code_count": len(set(all_codes)),
        "parent_count": len(parent_rows),
        "root_subdivision_count": len(all_codes) - len(parent_rows),
    }


def verify_source_zip(source_zip: Path) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
    if not source_zip.is_file():
        raise FileNotFoundError(f"Source ZIP not found: {source_zip}")
    zip_bytes = source_zip.read_bytes()
    archive_sha256 = sha256_bytes(zip_bytes)
    with zipfile.ZipFile(source_zip) as archive:
        names = archive.namelist()
        if any(name.startswith("/") or ".." in Path(name).parts for name in names):
            raise ValueError("Source ZIP contains unsafe paths.")
        members = _source_members(names)
        missing = sorted({"data", "license", "readme", "init"} - set(members))
        if missing:
            raise ValueError("Source ZIP missing required verification files: " + ", ".join(missing))
        raw_bytes = archive.read(members["data"])
        license_text = archive.read(members["license"]).decode("utf-8")
        readme_text = archive.read(members["readme"]).decode("utf-8")
        init_text = archive.read(members["init"]).decode("utf-8")
    if not license_text.lstrip().startswith("MIT License") or "Permission is hereby granted" not in license_text:
        raise ValueError("Source LICENSE is not the expected MIT License text; import stopped.")
    version_match = re.search(r'__version__\s*=\s*["\']([^"\']+)', init_text)
    license_match = re.search(r'__license__\s*=\s*["\']([^"\']+)', init_text)
    actual_version = version_match.group(1) if version_match else ""
    actual_license = license_match.group(1) if license_match else ""
    if actual_version != SOURCE_VERSION:
        raise ValueError(f"Source version mismatch: expected {SOURCE_VERSION}, found {actual_version or 'unknown'}.")
    if actual_license != "MIT":
        raise ValueError(f"Source license metadata mismatch: expected MIT, found {actual_license or 'unknown'}.")
    raw = json.loads(raw_bytes.decode("utf-8"))
    structure = validate_raw_source(raw)
    if "iso3166-2" not in readme_text or "Parent Code" not in readme_text or "Type" not in readme_text:
        raise ValueError("Source README does not describe the expected ISO 3166-2 data structure.")
    provenance = {
        "source_repository": SOURCE_REPOSITORY,
        "source_version": SOURCE_VERSION,
        "source_url": SOURCE_URL,
        "license": "MIT",
        "archive_sha256": archive_sha256,
        "data_sha256": sha256_bytes(raw_bytes),
        "license_sha256": sha256_bytes(license_text.encode("utf-8")),
        "data_member": members["data"],
        "license_member": members["license"],
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "expected_structure": structure,
    }
    files = {"LICENSE": license_text, "README.md": readme_text, "iso3166-2.json": raw_bytes.decode("utf-8"),
             "imported_at": provenance["verified_at"], "archive_sha256": provenance["archive_sha256"],
             "data_sha256": provenance["data_sha256"], "license_sha256": provenance["license_sha256"],
             "data_member": provenance["data_member"], "license_member": provenance["license_member"],
             "expected_structure": json.dumps(provenance["expected_structure"], ensure_ascii=False, sort_keys=True)}
    return raw, files, provenance


def aliases_from_source(value: Any) -> list[str]:
    if not value or not isinstance(value, str):
        return []
    values: list[str] = []
    for item in value.split(","):
        cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", item).strip()
        if cleaned and cleaned.casefold() not in {x.casefold() for x in values}:
            values.append(cleaned)
    return values[:12]


def display_name_for_source(country_code: str, name: str) -> str:
    """Apply UI-only normalization without changing raw interoperability names."""
    display = str(name or "").strip()
    if country_code.upper() == "CN":
        # The source uses transliterated Chinese administrative suffixes.
        # Keep the raw ``name`` intact, while presenting concise UI names.
        display = re.sub(r"\s+(?:Zhuangzu|Huizu|Uygur)?\s*Zizhiqu$", "", display, flags=re.IGNORECASE)
        display = re.sub(r"\s+(?:Sheng|Shi)$", "", display, flags=re.IGNORECASE)
    return display or str(name or "")


def label_for_types(types: list[str]) -> str:
    """Return a user-facing plural label, never an internal admin_level name.

    A country can legitimately mix provinces and territories (for example
    Canada).  A clear majority still gives users a useful label; only a truly
    mixed or unknown classification falls back to the neutral ``Regions``.
    """
    cleaned = [str(item).strip() for item in types if str(item).strip()]
    if not cleaned:
        return "Regions"
    counts = Counter(cleaned)
    chosen, count = counts.most_common(1)[0]
    if len(counts) > 1 and count / len(cleaned) < 0.7:
        return "Regions"
    mapping = {
        "State": "States", "Province": "Provinces", "Region": "Regions", "Department": "Departments",
        "Prefecture": "Prefectures", "Governorate": "Governorates", "Emirate": "Emirates",
        "Territory": "Territories", "Autonomous community": "Autonomous Communities",
        "Autonomous region": "Autonomous Regions", "Municipality": "Municipalities", "County": "Counties",
        "Parish": "Parishes", "District": "Districts", "Canton": "Cantons", "Country": "Regions",
    }
    if chosen in mapping:
        return mapping[chosen]
    lowered = chosen.casefold()
    if "territor" in lowered:
        return "Territories"
    if "prefect" in lowered:
        return "Prefectures"
    if "province" in lowered:
        return "Provinces"
    if "state" in lowered:
        return "States"
    if "region" in lowered:
        return "Regions"
    if "department" in lowered:
        return "Departments"
    if "governor" in lowered:
        return "Governorates"
    if "emirate" in lowered:
        return "Emirates"
    return "Regions"


def import_source(raw: dict[str, Any], provenance: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    overrides = json.loads(OVERRIDES.read_text(encoding="utf-8"))
    countries = overrides["country_registry"]
    public_exclusions = set(overrides.get("public_country_exclusions", []))
    country_codes = {str(row["code"]).upper() for row in countries}
    remap_source_country = {"TW": "CN"}  # policy transform, not raw-source mutation
    suppress_codes = {str(x).upper() for x in overrides.get("source_suppression_codes", [])}
    subdivisions: dict[str, dict[str, Any]] = {code: {"level_1_label": "Regions", "items": []} for code in country_codes}
    children: list[dict[str, Any]] = []
    all_imported: dict[str, dict[str, Any]] = {}

    def mapped_parent(source_cc: str, parent_code: str) -> str:
        if source_cc == "TW" and not parent_code:
            return "CN-TW"
        return overrides.get("source_parent_code_remaps", {}).get(parent_code, parent_code)

    def add_l1(target_cc: str, code: str, row: dict[str, Any]) -> None:
        if code in suppress_codes or target_cc not in country_codes:
            return
        override = overrides.get("level1_display_overrides", {}).get(code, {})
        value = {
            "name": row["name"],
            "display_name": override.get("display_name", display_name_for_source(target_cc, row["name"])),
            "type": row.get("type", "Region"), "external_code": code,
            "aliases": list(dict.fromkeys(aliases_from_source(row.get("localOtherName", "")) + override.get("aliases", []))),
        }
        subdivisions[target_cc]["items"].append(value)
        all_imported[code.casefold()] = {"country_code": target_cc, "level": "admin_level_1", "parent_external_code": "", **value}

    # First pass: all source roots. TW roots become policy-mapped children below CN-TW.
    for source_cc, entries in raw.items():
        source_cc = source_cc.upper(); target_cc = remap_source_country.get(source_cc, source_cc)
        if target_cc not in country_codes:
            continue
        for code, row in entries.items():
            code = code.upper()
            if row.get("parentCode") is None:
                if source_cc == "TW":
                    # The policy keeps Taiwan as a typed China subdivision while preserving TW-* interoperability codes.
                    children.append({"name": row["name"], "display_name": display_name_for_source("CN", row["name"]), "country_code": "CN", "level": "admin_level_2", "type": row.get("type", "Region"), "parent_external_code": "CN-TW", "external_code": code, "aliases": aliases_from_source(row.get("localOtherName", ""))})
                else:
                    add_l1(target_cc, code, row)

    # Second pass: source descendants, preserving parent relationships.
    for source_cc, entries in raw.items():
        source_cc = source_cc.upper(); target_cc = remap_source_country.get(source_cc, source_cc)
        if target_cc not in country_codes:
            continue
        depth_cache: dict[str, int] = {}
        def depth(code: str, stack: set[str] | None = None) -> int:
            if code in depth_cache: return depth_cache[code]
            stack = stack or set()
            if code in stack: raise ValueError(f"Source parent cycle at {code}")
            parent = entries[code].get("parentCode")
            if not parent: depth_cache[code] = 1; return 1
            depth_cache[code] = depth(parent, stack | {code}) + 1
            return depth_cache[code]
        for code, row in entries.items():
            code = code.upper(); parent = row.get("parentCode")
            if not parent or code in suppress_codes or source_cc == "TW":
                continue
            d = depth(code)
            parent = mapped_parent(source_cc, str(parent).upper())
            level = "admin_level_2" if d == 2 else ("city" if "city" in str(row.get("type", "")).casefold() else "local_area")
            children.append({"name": row["name"], "display_name": display_name_for_source(target_cc, row["name"]), "country_code": target_cc, "level": level, "type": row.get("type", "Region"), "parent_external_code": parent, "external_code": code, "aliases": aliases_from_source(row.get("localOtherName", ""))})

    # Small curated overrides retain lower-level examples that the Level-1 source intentionally does not cover.
    by_name_parent = {(x["country_code"], norm(x["name"]), x["parent_external_code"]) for x in children}
    existing_codes = {x["external_code"].casefold() for x in children} | {x["external_code"].casefold() for block in subdivisions.values() for x in block["items"]}
    for item in overrides.get("lower_level_overrides", []):
        candidate = dict(item)
        candidate["country_code"] = str(candidate["country_code"]).upper()
        candidate["parent_external_code"] = overrides.get("source_parent_code_remaps", {}).get(candidate.get("parent_external_code", ""), candidate.get("parent_external_code", ""))
        key = (candidate["country_code"], norm(candidate["name"]), candidate["parent_external_code"])
        if candidate["external_code"].casefold() in existing_codes or key in by_name_parent:
            continue
        children.append(candidate); existing_codes.add(candidate["external_code"].casefold()); by_name_parent.add(key)

    # Validate parent linkage after all policy mappings and overrides.
    l1_codes = {x["external_code"].casefold() for block in subdivisions.values() for x in block["items"]}
    child_codes = {x["external_code"].casefold() for x in children}
    all_codes = l1_codes | child_codes
    for item in children:
        if item["parent_external_code"].casefold() not in all_codes:
            raise ValueError(f"Generated child has no packaged parent: {item['external_code']} -> {item['parent_external_code']}")
    if len(all_codes) != len(l1_codes) + len(child_codes):
        raise ValueError("Generated geography contains duplicate external codes.")
    for code, block in subdivisions.items():
        block["items"].sort(key=lambda x: x["name"].casefold())
        block["level_1_label"] = label_for_types([x["type"] for x in block["items"]])

    applicable = [row["code"].upper() for row in countries if row["code"].upper() not in public_exclusions]
    available = [code for code in applicable if subdivisions.get(code, {}).get("items")]
    not_applicable = sorted(set(overrides.get("level1_not_applicable", [])) & set(applicable))
    missing = sorted(set(applicable) - set(available) - set(not_applicable))
    names = {row["code"].upper(): row["name"] for row in countries}
    coverage = {
        "policy": POLICY, "total_public_country_options": len(applicable),
        "countries_with_level_1": len(available), "countries_without_level_1": len(set(not_applicable) | set(missing)),
        "LEVEL1_AVAILABLE": len(available), "LEVEL1_NOT_APPLICABLE": len(not_applicable), "LEVEL1_DATA_MISSING": len(missing),
        "LEVEL1_COVERAGE_PERCENT": round(len(available) / (len(available) + len(missing) or 1) * 100, 1),
        "public_registry_coverage_percent": round(len(available) / (len(applicable) or 1) * 100, 1),
        "LEVEL1_DATA_MISSING_COUNTRIES": [{"code": code, "name": names.get(code, code), "reason": "No verified source Level-1 records and not classified as not applicable."} for code in missing],
        "LEVEL1_NOT_APPLICABLE_COUNTRIES": [{"code": code, "name": names.get(code, code), "reason": "Vatican City is a city-state with no meaningful separate public Level-1 selector."} for code in not_applicable],
        "entity_count": len(countries) + len(all_codes),
        "source_country_or_territory_count": provenance["expected_structure"]["country_or_territory_count"],
        "source_subdivision_count": provenance["expected_structure"]["subdivision_count"],
    }
    dataset = {
        "name": "amckenna41/iso3166-2 offline Geography snapshot",
        "version": SOURCE_VERSION,
        "license": "MIT",
        "source": SOURCE_REPOSITORY,
        "source_url": SOURCE_URL,
        "source_version": SOURCE_VERSION,
        "source_commit": "v1.8.2 tag (commit not included in supplied ZIP)",
        "source_sha256": provenance["archive_sha256"],
        "source_archive_sha256": provenance["archive_sha256"],
        "data_sha256": provenance["data_sha256"],
        "license_sha256": provenance["license_sha256"],
        "imported_at": provenance["verified_at"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "update_strategy": "Supply a pinned source ZIP to scripts/update_geography_data.py; validate JSON, LICENSE, version, checksum and parent graph before replacing the offline bundle.",
        "coverage_note": "Coverage is calculated against the product public Country Registry and UN_M49_CN_ALIGNED display policy; it is not a claim that every ISO territory is a public country option.",
        "display_policy": POLICY,
        "source_structure": provenance["expected_structure"],
    }
    display_policy = dict(overrides.get("policy_metadata", {}))
    display_policy["country_aliases"] = overrides.get("country_aliases", {})
    display_policy["external_code_aliases"] = overrides.get("external_code_aliases", {})
    display_policy["level1_not_applicable"] = sorted(not_applicable)
    output = {"dataset": dataset, "display_policy": display_policy, "coverage": coverage, "countries": countries, "subdivisions": subdivisions, "children": children}
    return output, coverage


def install_provenance(files: dict[str, str]) -> None:
    target = ROOT / "app" / "data" / "sources" / f"iso3166-2-v{SOURCE_VERSION}"
    target.mkdir(parents=True, exist_ok=True)
    (target / "LICENSE").write_text(files["LICENSE"], encoding="utf-8")
    (target / "README.md").write_text(files["README.md"], encoding="utf-8")
    (target / "iso3166-2.json").write_text(files["iso3166-2.json"], encoding="utf-8")
    provenance = {
        "source_repository": SOURCE_REPOSITORY,
        "source_version": SOURCE_VERSION,
        "source_url": SOURCE_URL,
        "license": "MIT",
        "imported_at": files["imported_at"],
        "source_archive_sha256": files["archive_sha256"],
        "data_sha256": files["data_sha256"],
        "license_sha256": files["license_sha256"],
        "data_member": files["data_member"],
        "license_member": files["license_member"],
        "expected_structure": json.loads(files["expected_structure"]),
    }
    # This manifest is generated from the already verified ZIP; no source
    # project code is copied or executed.
    (target / "PROVENANCE.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def validate_generated(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data.get("countries"), list) or not isinstance(data.get("subdivisions"), dict) or not isinstance(data.get("children"), list):
        raise ValueError("Generated snapshot has an invalid schema.")
    country_codes = [str(row.get("code", "")).upper() for row in data["countries"]]
    if len(set(country_codes)) != len(country_codes) or any(len(x) != 2 for x in country_codes):
        raise ValueError("Every generated country requires a unique alpha-2 code.")
    l1_codes: set[str] = set(); all_names: set[tuple[str, str, str]] = set()
    for cc, block in data["subdivisions"].items():
        if cc.upper() not in country_codes: raise ValueError(f"Unknown subdivision country {cc}")
        for item in block.get("items", []):
            code = item["external_code"].casefold()
            if code in l1_codes: raise ValueError(f"Duplicate subdivision code {item['external_code']}")
            l1_codes.add(code); all_names.add((cc.upper(), "admin_level_1", norm(item["name"])))
    child_codes: set[str] = set()
    for item in data["children"]:
        code = item["external_code"].casefold()
        if code in l1_codes or code in child_codes: raise ValueError(f"Duplicate subdivision code {item['external_code']}")
        if item["country_code"].upper() not in country_codes: raise ValueError(f"Unknown child country {item['country_code']}")
        child_codes.add(code)
        all_names.add((item["country_code"].upper(), item["level"], norm(item["name"])))
    packaged = l1_codes | child_codes
    for item in data["children"]:
        parent = item["parent_external_code"].casefold()
        if parent not in packaged: raise ValueError(f"Missing generated parent {item['external_code']} -> {parent}")
        parent_cc = next((cc.upper() for cc, block in data["subdivisions"].items() for x in block.get("items", []) if x["external_code"].casefold() == parent), None)
        if parent_cc is None:
            parent_cc = next((x["country_code"].upper() for x in data["children"] if x["external_code"].casefold() == parent), None)
        if parent_cc != item["country_code"].upper(): raise ValueError(f"Cross-country generated parent {item['external_code']}")
    ds = data.get("dataset", {})
    for key in ("source", "source_version", "license", "source_sha256", "data_sha256", "imported_at", "generated_at"):
        if not str(ds.get(key, "")).strip(): raise ValueError(f"Generated provenance missing {key}")
    return {"countries": len(country_codes), "l1": len(l1_codes), "children": len(child_codes), "entities": len(country_codes) + len(packaged)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot", nargs="?", type=Path, help="Existing normalized snapshot (legacy validation mode)")
    parser.add_argument("--source-zip", type=Path, default=None, help="Pinned source ZIP; data and license only are read")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    if args.report:
        data = json.loads(TARGET.read_text(encoding="utf-8"))
        report = validate_generated(data)
        report["coverage"] = data.get("coverage", {})
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.source_zip or (not args.snapshot and DEFAULT_SOURCE_ZIP.exists()):
        source_zip = args.source_zip or DEFAULT_SOURCE_ZIP
        raw, files, provenance = verify_source_zip(source_zip)
        generated, coverage = import_source(raw, provenance)
        validate_generated(generated)
        TARGET.write_text(json.dumps(generated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (ROOT / "app" / "data" / "geography_coverage_report.json").write_text(json.dumps(coverage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        install_provenance(files)
        print(json.dumps({"source_verification": provenance, "coverage": coverage}, ensure_ascii=False, indent=2))
        return 0
    source = args.snapshot or TARGET
    data = json.loads(source.read_text(encoding="utf-8"))
    report = validate_generated(data)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
