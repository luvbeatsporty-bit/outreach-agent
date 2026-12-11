from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


CANONICAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "company_name": ("company", "company name", "business name", "organization", "organisation", "venue", "facility name", "golf club", "golf course"),
    "official_website": ("website", "url", "company site", "company website", "official website", "web site", "domain"),
    "country": ("country", "nation"),
    "admin_level_1": ("state", "province", "region", "state/province", "state / province / region"),
    # A number of spreadsheets combine a verified administrative region and a
    # human locality detail in one column (for example, ``Greater London /
    # Westminster``).  Keep it distinct from either single hierarchy level so
    # workflow validation can resolve the verified parent without guessing.
    "combined_location": ("region / city", "region city", "location"),
    "city": ("city", "locality", "town"),
    "country_code": ("country code", "iso country code", "iso2", "iso 2"),
    "admin_level_1_code": ("admin level 1 code", "state code", "province code", "region code"),
    "admin_level_2": ("admin level 2", "county", "district", "department"),
    "admin_level_2_code": ("admin level 2 code", "county code", "district code"),
    "city_code": ("city code", "locality code"),
    "contact_name": ("contact", "contact name", "name", "decision maker"),
    "contact_role": ("contact role", "title", "role", "job title", "position"),
    "business_email": ("email", "business email", "email address", "contact email"),
    # Optional evidence/context columns are mapped so callers can preserve
    # them in the existing research observation/custom-field architecture.
    "contact_first_name": ("first name", "contact first name"),
    "source_url": ("source", "source url", "evidence url", "source link"),
    "notes": ("notes", "note"),
    "customer_type": ("customer type", "customer segment", "business type"),
    "linkedin_contact_page": ("linkedin contact page", "linkedin", "contact page"),
    "research_evidence": ("research evidence", "evidence"),
    "source_title": ("source title", "source name"),
    "qualification_notes": ("qualification notes", "qualification note"),
}


def normalize_header(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", value.lower())).strip()


def propose_column_mapping(headers: list[str]) -> dict[str, str]:
    normalized = {normalize_header(h): h for h in headers}
    mapping: dict[str, str] = {}
    for canonical, aliases in CANONICAL_COLUMNS.items():
        for alias in aliases:
            normalized_alias = normalize_header(alias)
            if normalized_alias in normalized:
                mapping[canonical] = normalized[normalized_alias]
                break
    return mapping


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [{str(k): str(v or "") for k, v in row.items() if k is not None} for row in csv.DictReader(handle)]


def _column_index(reference: str) -> int:
    letters = "".join(ch for ch in reference if ch.isalpha()).upper()
    result = 0
    for letter in letters:
        result = result * 26 + ord(letter) - ord("A") + 1
    return max(0, result - 1)


def _xlsx_cell_value(cell: ET.Element, shared: list[str], ns: dict[str, str]) -> str:
    value = cell.find("x:v", ns)
    if value is None:
        inline = cell.find("x:is/x:t", ns)
        return inline.text if inline is not None and inline.text else ""
    text = value.text or ""
    if cell.get("t") == "s":
        try:
            return shared[int(text)]
        except (ValueError, IndexError):
            return ""
    return text


def read_xlsx(path: Path) -> list[dict[str, str]]:
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in item.findall(".//x:t", ns)) for item in root.findall("x:si", ns)]
        sheets = sorted(name for name in archive.namelist() if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"))
        if not sheets:
            return []
        root = ET.fromstring(archive.read(sheets[0]))
        rows: list[list[str]] = []
        for row in root.findall(".//x:sheetData/x:row", ns):
            values: list[str] = []
            for cell in row.findall("x:c", ns):
                index = _column_index(cell.get("r", "A1"))
                while len(values) <= index:
                    values.append("")
                values[index] = _xlsx_cell_value(cell, shared, ns)
            rows.append(values)
    if not rows:
        return []
    headers = rows[0]
    return [{headers[i]: values[i] if i < len(values) else "" for i in range(len(headers)) if headers[i]} for values in rows[1:] if any(values)]


def load_research(path: str | Path) -> tuple[list[dict[str, str]], dict[str, str]]:
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    if suffix == ".csv":
        rows = read_csv(file_path)
    elif suffix == ".xlsx":
        rows = read_xlsx(file_path)
    else:
        raise ValueError("Only CSV and XLSX uploads are supported")
    headers = list(rows[0]) if rows else []
    return rows, propose_column_mapping(headers)
