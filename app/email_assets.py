"""Local-first immutable email asset storage and lifecycle helpers."""
from __future__ import annotations

import hashlib
import mimetypes
import uuid
from pathlib import Path
from typing import Any

from .db import json_dumps, utc_now

MAX_ASSET_BYTES = 10 * 1024 * 1024
_ALLOWED = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/webp": (b"RIFF",),
}


def detect_image_type(filename: str, payload: bytes, declared: str = "") -> str:
    """Validate by bytes, never by filename alone."""
    if len(payload) > MAX_ASSET_BYTES:
        raise ValueError("asset exceeds the 10 MB limit")
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif payload.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise ValueError("unsupported or invalid image file")
    if declared and declared.split(";", 1)[0].strip().lower() not in {mime, "application/octet-stream"}:
        # Browsers occasionally send a generic type, but a contradictory image
        # type is rejected to prevent masquerading files.
        raise ValueError("image content does not match its declared type")
    return mime


def storage_root(db: Any) -> Path:
    root = Path(db.path).parent / "email_assets"
    root.mkdir(parents=True, exist_ok=True)
    return root


def create_asset(db: Any, *, display_name: str, filename: str, payload: bytes, mime_type: str = "", import_session_id: str = "") -> dict[str, Any]:
    name = str(display_name or filename or "Image").strip()[:200]
    if not name:
        raise ValueError("asset name is required")
    mime = detect_image_type(filename, payload, mime_type)
    asset_id = f"asset-{uuid.uuid4().hex[:14]}"
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[mime]
    relative = f"{asset_id}{ext}"
    path = storage_root(db) / relative
    path.write_bytes(payload)
    now = utc_now()
    digest = hashlib.sha256(payload).hexdigest()
    try:
        db.execute("""INSERT INTO email_assets(id,display_name,original_filename,mime_type,size_bytes,sha256,storage_path,active,created_at,updated_at,import_session_id)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (asset_id, name, Path(filename).name[:255], mime, len(payload), digest, relative, 1, now, now, str(import_session_id or "") or None))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return dict(db.fetchone("SELECT * FROM email_assets WHERE id=?", (asset_id,)))


def get_asset(db: Any, asset_id: str, *, include_deleted: bool = False) -> dict[str, Any] | None:
    row = db.fetchone("SELECT * FROM email_assets WHERE id=?", (str(asset_id),))
    if not row:
        return None
    result = dict(row)
    if not include_deleted and (not result.get("active") or result.get("deleted_at") or result.get("purged_at")):
        return None
    root = storage_root(db).resolve()
    path = (root / str(result.get("storage_path") or "")).resolve()
    if root not in path.parents:
        return None
    result["path"] = path
    return result


def list_assets(db: Any, *, include_deleted: bool = False, include_temporary: bool = False) -> list[dict[str, Any]]:
    conditions: list[str] = []
    if not include_deleted:
        conditions.extend(("deleted_at IS NULL", "purged_at IS NULL"))
    if not include_temporary:
        conditions.append("COALESCE(import_session_id, '') = ''")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    return [dict(r) for r in db.fetchall(f"SELECT * FROM email_assets {where} ORDER BY created_at DESC")]
