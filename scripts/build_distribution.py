#!/usr/bin/env python3
"""Build and verify a portable, secret-free distribution ZIP."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
ARCHIVE = DIST / "outreach-agent.zip"
INCLUDE = ("app", "tests", "vendor", "data", "scripts", "README.md", "pyproject.toml", ".env.example", ".dockerignore", "Dockerfile", "docker-compose.yml")
EXCLUDED_PARTS = {".git", "__pycache__", ".venv", "venv", "dist", "outputs", ".pytest_cache", ".env"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".sqlite", ".sqlite3", ".db", ".log"}


def allowed(path: Path) -> bool:
    relative = path.relative_to(ROOT)
    if any(part in EXCLUDED_PARTS for part in relative.parts):
        return False
    # Include the documented, secret-free template while excluding actual
    # dotenv files and any environment-specific variants.
    if path.name.startswith(".env") and path.name != ".env.example":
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


def run(command: list[str], cwd: Path, env: dict[str, str]) -> None:
    completed = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True)
    if completed.returncode:
        raise RuntimeError(f"Verification failed: {' '.join(command)}\n{completed.stdout}\n{completed.stderr}")


def main() -> int:
    if not DIST.is_dir():
        DIST.mkdir()
    if ARCHIVE.exists():
        ARCHIVE.unlink()
    with zipfile.ZipFile(ARCHIVE, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in INCLUDE:
            source = ROOT / name
            if source.exists():
                add_path(archive, source)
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
            "FEISHU_TEST_ONLY_MODE", "FEISHU_TEST_WEBHOOK_URL", "TRACKING_BASE_URL", "DATABASE_PATH",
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
