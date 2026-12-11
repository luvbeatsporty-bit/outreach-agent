"""Deterministic safe rich email blocks, HTML/plain rendering, and CID MIME."""
from __future__ import annotations

import json
import re
from email.message import EmailMessage
from email.utils import make_msgid
from html import escape
from typing import Any, Iterable

from .email_assets import get_asset
from .template_renderer import render_template

_ALLOWED_TYPES = {"text", "image", "destination_link"}


def normalize_blocks(value: Any) -> list[dict[str, Any]]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("rich content must be valid JSON") from exc
    if not isinstance(value, list):
        raise ValueError("rich content must be an ordered block list")
    result: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict) or raw.get("type") not in _ALLOWED_TYPES:
            raise ValueError("rich content contains an unsupported block")
        kind = raw["type"]
        if kind == "text":
            content = str(raw.get("content") or "")
            if not content.strip():
                raise ValueError("text blocks cannot be empty")
            result.append({"type": "text", "content": content})
        elif kind == "image":
            asset_id = str(raw.get("asset_id") or "").strip()
            if not asset_id:
                raise ValueError("image blocks require an asset_id")
            item = {"type": "image", "asset_id": asset_id, "alt_text": str(raw.get("alt_text") or "Image")[:300]}
            if raw.get("max_width"):
                try:
                    width = max(1, min(1200, int(raw["max_width"])))
                except (TypeError, ValueError) as exc:
                    raise ValueError("image max_width must be numeric") from exc
                item["max_width"] = width
            result.append(item)
        else:
            label = str(raw.get("label") or "Visit our website")[:200]
            if not label.strip():
                raise ValueError("destination links require a label")
            item = {"type": "destination_link", "label": label}
            url = str(raw.get("url") or "").strip()
            if url:
                if not url.startswith(("https://", "http://")):
                    raise ValueError("link URLs must start with http:// or https://")
                item["url"] = url[:2000]
            result.append(item)
    return result


def blocks_from_template(template: dict[str, Any]) -> list[dict[str, Any]]:
    raw = template.get("rich_content_json")
    if raw:
        return normalize_blocks(raw)
    return [{"type": "text", "content": str(template.get("body_template") or "")}] if str(template.get("body_template") or "").strip() else []


def plain_text_from_blocks(value: Any) -> str:
    """Build the deterministic plain-text representation of rich content.

    Rich content is the authoring source of truth.  The stored body_template is
    retained as a generated fallback for legacy rendering and text-only clients,
    never as a second user-editable copy.
    """
    blocks = normalize_blocks(value)
    parts: list[str] = []
    for block in blocks:
        kind = block["type"]
        if kind == "text":
            parts.append(block["content"])
        elif kind == "image":
            parts.append(f"[Image: {block.get('alt_text') or 'Image'}]")
        else:
            parts.append(block["label"])
    return "\n\n".join(parts)


def referenced_asset_ids(blocks: Iterable[dict[str, Any]]) -> list[str]:
    return [str(b["asset_id"]) for b in blocks if b.get("type") == "image"]


def validate_blocks_assets(db: Any, blocks: list[dict[str, Any]]) -> None:
    for asset_id in referenced_asset_ids(blocks):
        asset = get_asset(db, asset_id)
        if not asset or not asset["path"].is_file():
            raise ValueError(f"referenced email asset is unavailable: {asset_id}")


def _render_text(text: str, values: dict[str, Any]) -> tuple[str, list[str]]:
    result = render_template(text, values)
    return result.text, result.missing


def render_blocks(db: Any, blocks: list[dict[str, Any]], values: dict[str, Any], *, destination_url: str = "", cid_prefix: str = "asset") -> dict[str, Any]:
    """Return sanitized HTML/plain content and immutable asset metadata."""
    validate_blocks_assets(db, blocks)
    html_parts: list[str] = []
    plain_parts: list[str] = []
    missing: list[str] = []
    snapshots: list[dict[str, Any]] = []
    for index, block in enumerate(blocks):
        kind = block["type"]
        if kind == "text":
            rendered, miss = _render_text(block["content"], values)
            missing.extend(miss)
            html_parts.append('<div style="margin:0 0 16px 0;line-height:1.55">' + escape(rendered).replace("\n", "<br>\n") + "</div>")
            plain_parts.append(rendered)
        elif kind == "image":
            asset = get_asset(db, block["asset_id"])
            if not asset:
                raise ValueError(f"referenced email asset is unavailable: {block['asset_id']}")
            cid = f"{cid_prefix}_{asset['id']}"
            width = f" width=\"{int(block.get('max_width', 600))}\"" if block.get("max_width") else ""
            alt = escape(block.get("alt_text") or asset["display_name"], quote=True)
            html_parts.append(f'<div style="margin:0 0 16px 0"><img src="cid:{cid}" alt="{alt}"{width} style="max-width:100%;height:auto;display:block"></div>')
            plain_parts.append(f"[Image: {block.get('alt_text') or asset['display_name']}]")
            snapshots.append({"asset_id": asset["id"], "display_name": asset["display_name"], "mime_type": asset["mime_type"], "sha256": asset["sha256"], "storage_path": asset["storage_path"], "content_id": cid, "alt_text": block.get("alt_text") or asset["display_name"]})
        else:
            label, miss = _render_text(block["label"], values)
            missing.extend(miss)
            # An explicit per-block URL is complete on its own.  The Campaign
            # destination website is only required for an unconfigured generic
            # destination link, where it supplies the link target.
            explicit_url = str(block.get("url") or "").strip()
            if not explicit_url and not destination_url:
                missing.append("destination_url")
            resolved_url = explicit_url or str(destination_url or "")
            if resolved_url and not resolved_url.startswith(("https://", "http://")):
                raise ValueError("link URLs must start with http:// or https://")
            safe_url = escape(resolved_url, quote=True)
            html_parts.append(f'<p style="margin:0 0 16px 0"><a href="{safe_url}">{escape(label)}</a></p>' if resolved_url else f'<p style="margin:0 0 16px 0">{escape(label)}</p>')
            plain_parts.append(f"{label}: {resolved_url}" if resolved_url else label)
    return {"html": "\n".join(html_parts), "plain": "\n\n".join(plain_parts), "missing": sorted(set(missing)), "assets": snapshots, "blocks": blocks}


def compose_inline_email(*, sender: str, recipient: str, subject: str, plain_body: str, html_body: str, assets: list[dict[str, Any]], asset_bytes: dict[str, bytes], mode: str = "test", headers: dict[str, str] | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    header_values = dict(headers or {})
    # The caller may allocate and persist the Message-ID before SMTP send.
    # Generate one here only for standalone rich-email callers.
    header_values.setdefault("Message-ID", make_msgid(domain="outreach-agent.local"))
    for key, value in header_values.items():
        msg[key] = value
    if not assets:
        msg.set_content(plain_body)
        msg.add_alternative(html_body, subtype="html")
        return msg
    # Build the RFC-compatible tree explicitly: multipart/related contains the
    # multipart/alternative (plain + HTML) and the inline image parts.
    alternative = EmailMessage()
    alternative.set_content(plain_body)
    alternative.add_alternative(html_body, subtype="html")
    msg.make_related()
    msg.attach(alternative)
    for asset in assets:
        payload = asset_bytes[asset["asset_id"]]
        maintype, subtype = asset["mime_type"].split("/", 1)
        image = EmailMessage()
        image.set_content(payload, maintype=maintype, subtype=subtype)
        image["Content-ID"] = f"<{asset['content_id']}>"
        image["Content-Disposition"] = "inline" + (f'; filename="{escape(str(asset.get("display_name") or "image"), quote=True)}"' if asset.get("display_name") else "")
        msg.attach(image)
    return msg
