"""Safe, local-only import helpers for the visual Template editor.

The importer never fetches remote content or executes HTML.  It produces an
ordered, review-only representation: text, links, and temporary image markers.
The Web app is responsible for placing validated images in the existing local
email-asset store before it shows the shared visual editor.
"""
from __future__ import annotations

import base64
import binascii
import io
from html.parser import HTMLParser
from pathlib import Path
import posixpath
import re
from typing import Any
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile


_IMAGE_MARKER = "import_image"


def _warning_once(warnings: list[str], message: str) -> None:
    if message not in warnings:
        warnings.append(message)


class _EmailHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict[str, Any]] = []
        self.media: list[dict[str, Any]] = []
        self._text: list[str] = []
        self._href = ""
        self.warnings: list[str] = []

    def _flush(self) -> None:
        value = "".join(self._text).strip()
        self._text = []
        if value:
            self.blocks.append({"type": "text", "content": value})

    def _add_data_image(self, source: str) -> bool:
        header, separator, encoded = source.partition(",")
        if not separator or not header.casefold().startswith("data:image/"):
            return False
        if ";base64" not in header.casefold():
            _warning_once(self.warnings, "An embedded HTML image could not be imported because it was not base64 encoded.")
            return True
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            _warning_once(self.warnings, "An embedded HTML image could not be imported because its data was invalid.")
            return True
        subtype = header.split(";", 1)[0].split("/", 1)[-1].casefold()
        extension = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "webp": "webp"}.get(subtype, subtype or "image")
        index = len(self.media)
        self.media.append({"filename": f"embedded-image-{index + 1}.{extension}", "payload": payload})
        self.blocks.append({"type": _IMAGE_MARKER, "media_index": index, "alt_text": "Imported image"})
        return True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in {"p", "div", "br", "h1", "h2", "h3", "h4", "li", "table", "tr"}:
            self._flush()
        if tag == "a":
            self._flush()
            self._href = str(attributes.get("href") or "").strip()
        if tag == "img":
            self._flush()
            source = str(attributes.get("src") or "").strip()
            if source and not self._add_data_image(source):
                _warning_once(self.warnings, "An HTML image was found but could not be imported locally. Review or replace it before saving.")

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            label = "".join(self._text).strip()
            self._text = []
            if label:
                block: dict[str, Any] = {"type": "destination_link", "label": label}
                if self._href.startswith(("https://", "http://")):
                    block["url"] = self._href
                elif self._href:
                    _warning_once(self.warnings, "A non-web hyperlink was found and needs review before saving.")
                self.blocks.append(block)
            self._href = ""
        elif tag in {"p", "div", "h1", "h2", "h3", "h4", "li", "td", "tr"}:
            self._flush()

    def handle_data(self, data: str) -> None:
        self._text.append(data)

    def finish(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        self._flush()
        return self.blocks, self.media, self.warnings


def _text_blocks(value: str) -> list[dict[str, Any]]:
    return [{"type": "text", "content": part.strip()} for part in re.split(r"\n\s*\n+", value) if part.strip()]


def _append_text(blocks: list[dict[str, Any]], parts: list[str]) -> None:
    value = "".join(parts).strip()
    parts.clear()
    if value:
        blocks.append({"type": "text", "content": value})


def _archive_target(target: str) -> str:
    normalized = posixpath.normpath(posixpath.join("word", target.replace("\\", "/")))
    return normalized.lstrip("/")


def _docx_content(payload: bytes) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    ns = {
        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    }
    try:
        with ZipFile(io.BytesIO(payload)) as archive:
            document = ET.fromstring(archive.read("word/document.xml"))
            relationships: dict[str, dict[str, str]] = {}
            try:
                rel_root = ET.fromstring(archive.read("word/_rels/document.xml.rels"))
                for item in rel_root:
                    relationships[item.attrib.get("Id", "")] = {
                        "target": item.attrib.get("Target", ""),
                        "type": item.attrib.get("Type", ""),
                    }
            except KeyError:
                pass
            archive_names = set(archive.namelist())
            blocks: list[dict[str, Any]] = []
            media: list[dict[str, Any]] = []
            warnings: list[str] = []
            referenced_media: set[str] = set()

            def append_drawing(element: ET.Element) -> None:
                blips = element.findall(".//a:blip", ns)
                if not blips:
                    _warning_once(warnings, "A Word drawing could not be imported and needs review before saving.")
                    return
                for blip in blips:
                    rid = blip.attrib.get("{" + ns["r"] + "}embed", "")
                    relation = relationships.get(rid, {})
                    target = _archive_target(relation.get("target", ""))
                    if not rid or not relation.get("type", "").endswith("/image") or not target.startswith("word/media/") or target not in archive_names:
                        _warning_once(warnings, "An embedded Word image could not be imported and needs review before saving.")
                        continue
                    try:
                        image_bytes = archive.read(target)
                    except KeyError:
                        _warning_once(warnings, "An embedded Word image could not be imported and needs review before saving.")
                        continue
                    referenced_media.add(target)
                    index = len(media)
                    media.append({"filename": Path(target).name or f"word-image-{index + 1}", "payload": image_bytes})
                    blocks.append({"type": _IMAGE_MARKER, "media_index": index, "alt_text": Path(target).stem.replace("_", " ") or "Imported image"})

            body = document.find(".//w:body", ns)
            paragraphs = list(body.findall("w:p", ns)) if body is not None else document.findall(".//w:p", ns)
            for paragraph in paragraphs:
                parts: list[str] = []
                for child in list(paragraph):
                    if child.tag == "{" + ns["w"] + "}hyperlink":
                        _append_text(blocks, parts)
                        label = "".join(child.itertext()).strip()
                        rid = child.attrib.get("{" + ns["r"] + "}id", "")
                        href = relationships.get(rid, {}).get("target", "")
                        if label:
                            link: dict[str, Any] = {"type": "destination_link", "label": label}
                            if href.startswith(("https://", "http://")):
                                link["url"] = href
                            elif href:
                                _warning_once(warnings, "A non-web Word hyperlink was found and needs review before saving.")
                            blocks.append(link)
                        continue
                    if child.tag != "{" + ns["w"] + "}r":
                        continue
                    for run_child in list(child):
                        if run_child.tag == "{" + ns["w"] + "}t":
                            parts.append(run_child.text or "")
                        elif run_child.tag == "{" + ns["w"] + "}tab":
                            parts.append("\t")
                        elif run_child.tag in {"{" + ns["w"] + "}br", "{" + ns["w"] + "}cr"}:
                            parts.append("\n")
                        elif run_child.findall(".//a:blip", ns):
                            _append_text(blocks, parts)
                            append_drawing(run_child)
                _append_text(blocks, parts)

            unreferenced = [name for name in archive_names if name.startswith("word/media/") and name not in referenced_media]
            if unreferenced:
                count = len(unreferenced)
                _warning_once(warnings, f"{count} embedded Word image{' was' if count == 1 else 's were'} found but could not be placed in the email. Review before saving.")
    except (BadZipFile, KeyError, ET.ParseError) as exc:
        raise ValueError("The .docx file could not be read safely.") from exc
    return blocks, media, warnings


def _extract_subject(blocks: list[dict[str, Any]]) -> str:
    """Move a clear first `Subject:` line into the subject field without guessing."""
    for index, block in enumerate(blocks):
        if block.get("type") != "text":
            continue
        match = re.match(r"^\s*subject\s*:\s*(.+?)\s*$", str(block.get("content") or ""), flags=re.IGNORECASE | re.DOTALL)
        if match:
            subject = match.group(1).strip()
            if subject:
                blocks.pop(index)
                return subject
        break
    return ""


def default_template_name(filename: str) -> str:
    name = Path(filename or "").stem.strip()
    return name or "Imported Template"


def import_template_content(filename: str, payload: bytes, pasted_content: str = "") -> dict[str, Any]:
    """Return review-only editor content without creating a Template or version.

    `media` is intentionally separate from the editor blocks.  The caller can
    validate/store it in the existing asset system and replace temporary markers
    before the user reaches the shared visual editor.
    """
    if pasted_content.strip():
        blocks = _text_blocks(pasted_content)
        return {"blocks": blocks, "media": [], "warnings": [], "subject": ""}
    suffix = Path(filename or "").suffix.casefold()
    if suffix == ".txt":
        blocks = _text_blocks(payload.decode("utf-8", "replace"))
        return {"blocks": blocks, "media": [], "warnings": [], "subject": _extract_subject(blocks)}
    if suffix in {".html", ".htm"}:
        parser = _EmailHTMLParser()
        parser.feed(payload.decode("utf-8", "replace"))
        blocks, media, warnings = parser.finish()
        return {"blocks": blocks, "media": media, "warnings": warnings, "subject": _extract_subject(blocks)}
    if suffix == ".docx":
        blocks, media, warnings = _docx_content(payload)
        return {"blocks": blocks, "media": media, "warnings": warnings, "subject": _extract_subject(blocks)}
    raise ValueError("Import supports .docx, .html, .htm, and .txt files. Paste content instead for other formats.")
