"""Credential references for the local Web App.

Secrets are intentionally never stored in SQLite.  Database rows retain only a
non-secret reference such as ``keychain:email-...`` or ``env:SMTP_PASSWORD``.
The web layer never re-renders a submitted secret and callers should only
surface redacted connection errors.
"""
from __future__ import annotations

import os
import platform
import subprocess
import uuid
from abc import ABC, abstractmethod
from typing import Mapping


class CredentialStoreError(RuntimeError):
    pass


class CredentialStore(ABC):
    @abstractmethod
    def put(self, secret: str, *, label: str) -> str:
        """Store a secret and return a non-secret reference."""

    @abstractmethod
    def get(self, reference: str) -> str:
        """Resolve a non-secret reference without logging the secret."""

    def delete(self, reference: str) -> None:
        """Best-effort deletion used when an account is removed."""


def redact_error(error: BaseException) -> str:
    """Return an error suitable for the UI without echoing sensitive inputs."""
    text = str(error).replace("\n", " ").strip()
    return text[:280] if text else error.__class__.__name__


class EnvironmentCredentialStore(CredentialStore):
    """Read-only compatibility store for advanced users' ``env:NAME`` refs."""

    def put(self, secret: str, *, label: str) -> str:  # pragma: no cover - defensive path
        raise CredentialStoreError("Environment credentials are read-only. Use Local Secure Storage in the Web App.")

    def get(self, reference: str) -> str:
        if not reference.startswith("env:"):
            raise CredentialStoreError("Environment credential references must start with env:.")
        value = os.getenv(reference[4:], "")
        if not value:
            raise CredentialStoreError("The required environment credential is not configured.")
        return value


class MemoryCredentialStore(CredentialStore):
    """Hermetic test-only credential store; it is never selected by default."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def put(self, secret: str, *, label: str) -> str:
        reference = f"memory:{label}-{uuid.uuid4().hex}"
        self.values[reference] = secret
        return reference

    def get(self, reference: str) -> str:
        try:
            return self.values[reference]
        except KeyError as exc:
            raise CredentialStoreError("Credential reference was not found.") from exc

    def delete(self, reference: str) -> None:
        self.values.pop(reference, None)


class LocalSecureCredentialStore(CredentialStore):
    """macOS Keychain adapter.

    Other platforms deliberately fail closed until a native adapter is added;
    the UI explains this instead of falling back to plaintext SQLite storage.
    """

    service_name = "com.outreach-agent.local"

    def __init__(self, *, service_name: str | None = None) -> None:
        self.service_name = service_name or self.service_name

    def _supported(self) -> None:
        if platform.system() != "Darwin":
            raise CredentialStoreError("Local Secure Storage is currently implemented with macOS Keychain. Use an env: reference only in Advanced mode on this platform.")

    def put(self, secret: str, *, label: str) -> str:
        self._supported()
        if not secret:
            raise CredentialStoreError("A credential is required.")
        reference = f"keychain:{label}-{uuid.uuid4().hex}"
        try:
            # The Keychain stores the value; SQLite receives only `reference`.
            # stderr is intentionally discarded so a provider never leaks user data.
            subprocess.run(
                ["security", "add-generic-password", "-U", "-s", self.service_name, "-a", reference, "-w", secret],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise CredentialStoreError("macOS Keychain could not save the credential.") from exc
        return reference

    def get(self, reference: str) -> str:
        if reference.startswith("env:"):
            return EnvironmentCredentialStore().get(reference)
        self._supported()
        if not reference.startswith("keychain:"):
            raise CredentialStoreError("Unsupported credential reference.")
        try:
            completed = subprocess.run(
                ["security", "find-generic-password", "-s", self.service_name, "-a", reference, "-w"],
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise CredentialStoreError("Credential is unavailable in macOS Keychain.") from exc
        value = completed.stdout.rstrip("\n")
        if not value:
            raise CredentialStoreError("Credential is unavailable in macOS Keychain.")
        return value

    def delete(self, reference: str) -> None:
        if not reference.startswith("keychain:") or platform.system() != "Darwin":
            return
        subprocess.run(
            ["security", "delete-generic-password", "-s", self.service_name, "-a", reference],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def default_credential_store() -> CredentialStore:
    """Use local secure storage by default; no plaintext fallback exists."""
    return LocalSecureCredentialStore()
