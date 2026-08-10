from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_MUSTACHE = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")
_LEGACY = re.compile(r"{([A-Za-z_][A-Za-z0-9_]*)}")


@dataclass(frozen=True)
class RenderResult:
    text: str
    missing: list[str]

    @property
    def complete(self) -> bool:
        return not self.missing


def normalize_variable_name(name: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", name.strip().lower())).strip("_")


def render_template(template: str, values: dict[str, Any]) -> RenderResult:
    """Render only explicit scalar variables and retain a deterministic missing list.

    Both Phase 1 `{company_name}` and documented `{{company_name}}` syntax are
    accepted. Missing values are never emitted as unrendered placeholders.
    """
    normalized = {normalize_variable_name(key): value for key, value in values.items()}
    missing: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        name = normalize_variable_name(match.group(1))
        value = normalized.get(name)
        if value is None or str(value).strip() == "":
            missing.add(name)
            return ""
        return str(value)

    rendered = _MUSTACHE.sub(replace, template)
    rendered = _LEGACY.sub(replace, rendered)
    return RenderResult(text=rendered, missing=sorted(missing))
