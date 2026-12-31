"""Stage 2C / AUD-P2-06: single-pass template rendering (no double expansion)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# One scanner covers both {{var}} and {var}; replaced values are never rescanned.
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}|\{([A-Za-z_][A-Za-z0-9_]*)\}")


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
    """Render explicit scalar variables in a single pass.

    Values containing braces (e.g. ``{first_name}``) are emitted verbatim and
    never interpreted as further placeholders.
    """
    normalized = {normalize_variable_name(key): value for key, value in values.items()}
    missing: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        name = normalize_variable_name(match.group(1) or match.group(2) or "")
        value = normalized.get(name)
        if value is None or str(value).strip() == "":
            missing.add(name)
            return ""
        return str(value)

    return RenderResult(text=_PLACEHOLDER.sub(replace, template), missing=sorted(missing))
