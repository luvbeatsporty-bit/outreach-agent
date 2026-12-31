"""Stage 4.5 P3-01: explicit offline provider isolation for unit tests.

Offline tests must NEVER depend on the user's .env (AI_PROVIDER=ollama) and must
never reach the real local Ollama service. Importing this module pins process
environment to Fake/Deterministic providers; tests that intentionally exercise
the Ollama HTTP client inject an explicit loopback mock server and settings.
Tests that require a real local model must be standalone scripts with explicit
opt-in; they are never part of the offline unittest discovery suite.
"""
from __future__ import annotations

import os
from unittest.mock import patch

OFFLINE_ENV = {
    "AI_PROVIDER": "none",
    "PROVIDER_MODE": "none",
    "OLLAMA_MODEL": "",
    "OPENAI_API_KEY": "",
    "EMAIL_PROVIDER": "fake",
    "NOTIFICATION_PROVIDER": "fake",
}

_isolation = patch.dict(os.environ, OFFLINE_ENV, clear=False)
_isolation.start()
