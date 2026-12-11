from __future__ import annotations

import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import build_distribution


class GoogleOAuthDistributionTest(unittest.TestCase):
    def _build_environment(self, **values: str) -> dict[str, str]:
        return {
            "OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE": "",
            "OUTREACH_GOOGLE_OAUTH_CLIENT_ID": "",
            "OUTREACH_GOOGLE_OAUTH_CLIENT_SECRET": "",
            **values,
        }

    def test_end_user_release_does_not_require_product_owner_desktop_metadata(self) -> None:
        with patch.dict(os.environ, self._build_environment(), clear=False):
            metadata = build_distribution.packaged_google_oauth_config()
        self.assertIn("PACKAGED_GOOGLE_OAUTH_CLIENT_ID = ''", metadata)
        self.assertIn("PACKAGED_GOOGLE_OAUTH_CLIENT_SECRET = ''", metadata)

    def test_desktop_json_is_generated_but_source_credential_and_runtime_secrets_are_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop_json = root / "product-owner-google-desktop.json"
            desktop_json.write_text(
                '{"installed":{"client_id":"test-desktop-client-id.apps.googleusercontent.com",'
                '"client_secret":"desktop-protocol-metadata"}}',
                encoding="utf-8",
            )
            archive = root / "outreach-agent.zip"
            with patch.dict(
                os.environ,
                self._build_environment(OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE=str(desktop_json)),
                clear=False,
            ):
                built = build_distribution.build_archive(archive)
                build_distribution.verify_archive_secrets(built)

            with zipfile.ZipFile(archive) as release:
                names = release.namelist()
                metadata = release.read("app/google_oauth_config.py").decode("utf-8")
            self.assertIn("test-desktop-client-id.apps.googleusercontent.com", metadata)
            self.assertIn("desktop-protocol-metadata", metadata)
            self.assertNotIn(desktop_json.name, names)
            self.assertFalse(any(name.endswith((".db", ".sqlite", ".sqlite3")) for name in names))
            self.assertFalse(any(name == ".env" or name.startswith("credentials/") for name in names))

    def test_web_application_json_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            credential_file = Path(temporary) / "web-client.json"
            credential_file.write_text('{"web":{"client_id":"wrong-client"}}', encoding="utf-8")
            with patch.dict(
                os.environ,
                self._build_environment(OUTREACH_GOOGLE_OAUTH_DESKTOP_CLIENT_FILE=str(credential_file)),
                clear=False,
            ):
                with self.assertRaisesRegex(RuntimeError, "installed Google Desktop OAuth client JSON"):
                    build_distribution.packaged_google_oauth_config()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
