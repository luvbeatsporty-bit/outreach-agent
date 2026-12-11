#!/usr/bin/env python3
"""Build and verify a portable, secret-free Phase 3 distribution ZIP."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
ARCHIVE = DIST / "outreach-agent.zip"
INCLUDE = ("app", "tests", "vendor", "data", "scripts", "README.md", "pyproject.toml", ".env.example", "Dockerfile", "docker-compose.yml", "render.yaml")
EXCLUDED_PARTS = {".git", "__pycache__", ".venv", "venv", "dist", "outputs", ".pytest_cache", ".env"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".sqlite", ".sqlite3", ".db", ".log"}
GOOGLE_OAUTH_CONFIG_MODULE = "app/google_oauth_config.py"


def allowed(path: Path) -> bool:
    relative = path.relative_to(ROOT)
    if any(part in EXCLUDED_PARTS for part in relative.parts):
        return False
    # Include the documented, secret-free template while excluding actual
    # dotenv files and any environment-specific variants.
    if path.name.startswith(".env") and path.name != ".env.example":
        return False
    # This module is generated deliberately below, so an operator's release
    # metadata cannot be accidentally copied from the working tree.
    if relative.as_posix() == GOOGLE_OAUTH_CONFIG_MODULE:
        return False
    return path.suffix.lower() not in EXCLUDED_SUFFIXES


def add_path(archive: zipfile.ZipFile, source: Path) -> None:
    if source.is_file():
        if allowed(source):
            archive.write(source, source.relative_to(ROOT))
        return
    for path in source.rglob("*"):
        if path.is_file() and allowed(path):
            archive.write(path, path.relative_to(ROOT))


def packaged_google_oauth_config(*, require_client_id: bool = False) -> str:
    """Return a generated Desktop OAuth metadata module for the release ZIP.

    The OAuth client is registered once by the product owner. Its identifier
    and optional Desktop client_secret are distributed as public installed-app
    metadata, never supplied by an end user and never treated as a secret.
    """
    source = os.getenv("OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE", "").strip()
    client_id = os.getenv("OUTREACH_GOOGLE_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.getenv("OUTREACH_GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    if source:
        source_path = Path(source).expanduser()
        try:
            payload = json.loads(source_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or "installed" not in payload:
                raise RuntimeError(
                    "OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE must contain an installed Google Desktop OAuth client JSON object. "
                    "Web application credentials are not supported."
                )
            desktop = payload["installed"]
            if not isinstance(desktop, dict):
                raise RuntimeError("The Google Desktop OAuth credential contains an invalid installed object.")
            client_id = str(desktop.get("client_id") or "").strip()
            client_secret = str(desktop.get("client_secret") or "").strip()
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            raise RuntimeError("OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE must be a readable Google Desktop OAuth JSON credential.") from exc
    if not client_id and require_client_id:
        raise RuntimeError(
            "Google Desktop OAuth client metadata is required to build an end-user release. "
            "Set OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE to the product owner's installed-client JSON, "
            "or set OUTREACH_GOOGLE_OAUTH_CLIENT_ID. End users must not configure Google Cloud."
        )
    return (
        '"""Generated public Google Desktop OAuth metadata; do not edit."""\n\n'
        f"PACKAGED_GOOGLE_OAUTH_CLIENT_ID = {client_id!r}\n"
        f"PACKAGED_GOOGLE_OAUTH_CLIENT_SECRET = {client_secret!r}\n"
    )


def build_archive(archive: Path = ARCHIVE) -> Path:
    """Create the release ZIP with optional, generated OAuth metadata only.

    The current Gmail App Password release does not require OAuth metadata;
    when product-owner metadata is supplied it remains safely packageable for a
    future OAuth-enabled release.
    """
    generated_oauth_config = packaged_google_oauth_config(require_client_id=False)
    archive.parent.mkdir(exist_ok=True)
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as destination:
        for name in INCLUDE:
            source = ROOT / name
            if source.exists():
                add_path(destination, source)
        destination.writestr(GOOGLE_OAUTH_CONFIG_MODULE, generated_oauth_config)
    return archive


def verify_archive_secrets(archive: Path) -> None:
    """Reject release artifacts that contain local credentials or runtime state.

    The generated OAuth module may hold the product owner's *application*
    Desktop client metadata. It must never contain a user's OAuth tokens or an
    App Password, and neither may any excluded local runtime file enter the
    ZIP.
    """
    token_markers = ("refresh_token", "access_token", "smtp_password", "imap_password", "google-app-password")
    with zipfile.ZipFile(archive) as release:
        names = release.namelist()
        offenders = []
        for name in names:
            lowered = name.lower()
            if (
                lowered == ".env"
                or lowered.endswith((".sqlite", ".sqlite3", ".db"))
                or "/credentials/" in "/" + lowered
                or lowered.endswith(("/token.json", "/auth.json"))
            ):
                offenders.append(name)
        if offenders:
            raise RuntimeError(f"Release archive contains forbidden local credential/runtime paths: {', '.join(offenders)}")
        metadata = release.read(GOOGLE_OAUTH_CONFIG_MODULE).decode("utf-8")
        if any(marker in metadata.lower() for marker in token_markers):
            raise RuntimeError("Generated Google OAuth metadata contains user credential material.")


def run(command: list[str], cwd: Path, env: dict[str, str]) -> None:
    completed = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True)
    if completed.returncode:
        raise RuntimeError(f"Verification failed: {' '.join(command)}\n{completed.stdout}\n{completed.stderr}")


def main() -> int:
    try:
        build_archive()
        verify_archive_secrets(ARCHIVE)
    except RuntimeError as exc:
        print(f"Build blocked: {exc}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="outreach-agent-clean-") as temporary:
        clean = Path(temporary) / "outreach-agent"
        clean.mkdir()
        with zipfile.ZipFile(ARCHIVE) as archive:
            archive.extractall(clean)
        # A package verification must never inherit an operator's configured
        # integration settings or credentials.  Force all defaults to hermetic
        # providers, then use per-command AI modes below.
        base_env = dict(os.environ)
        for name in (
            "AI_PROVIDER", "PROVIDER_MODE", "OPENAI_API_KEY",
            "EMAIL_PROVIDER", "NOTIFICATION_PROVIDER", "TEST_ONLY_MODE",
            "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USERNAME", "SMTP_PASSWORD",
            "IMAP_HOST", "IMAP_PORT", "IMAP_SECURITY", "IMAP_USERNAME", "IMAP_PASSWORD", "IMAP_FOLDER",
            "FEISHU_TEST_ONLY_MODE", "FEISHU_TEST_WEBHOOK_URL", "TRACKING_BASE_URL", "TRACKING_GATEWAY_URL", "TRACKING_GATEWAY_API_KEY", "TRACKING_GATEWAY_DATABASE_PATH", "TRACKING_GATEWAY_PERSISTENCE_READY", "PRODUCTION_PILOT_ENABLED", "DATABASE_PATH",
            "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REDIRECT_URI",
        ):
            base_env.pop(name, None)
        base_env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "LIVE_SEND": "false",
            "EMAIL_PROVIDER": "fake",
            "NOTIFICATION_PROVIDER": "fake",
            "TEST_ONLY_MODE": "false",
            "FEISHU_TEST_ONLY_MODE": "false",
            "TRACKING_BASE_URL": "http://127.0.0.1:8080",
        })
        # Existing Phase 1/2A regression tests intentionally exercise the
        # legacy FakeProvider mode; leaving AI_PROVIDER unset also verifies the
        # backwards-compatible PROVIDER_MODE pathway.
        run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], clean, {**base_env, "PROVIDER_MODE": "fake", "DATABASE_PATH": str(clean / "data" / "verification.sqlite3")})
        run([sys.executable, "-m", "app", "demo-e2e"], clean, {**base_env, "AI_PROVIDER": "fake", "DATABASE_PATH": str(clean / "data" / "fake-e2e.sqlite3")})
        run([sys.executable, "-m", "app", "validate"], clean, {**base_env, "AI_PROVIDER": "none", "DATABASE_PATH": str(clean / "data" / "no-ai.sqlite3")})
    print(f"Built and verified: {ARCHIVE} ({ARCHIVE.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
