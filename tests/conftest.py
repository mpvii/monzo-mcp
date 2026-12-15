"""Shared fixtures: an in-memory Keychain and a clean Monzo environment."""

from __future__ import annotations

import pytest

from monzo_mcp import keychain

ENV_VARS = (
    "MONZO_ACCESS_TOKEN",
    "MONZO_CLIENT_ID",
    "MONZO_CLIENT_SECRET",
    "MONZO_REDIRECT_URI",
)


class MemoryKeychain:
    """A stand-in for the macOS Keychain blob; nothing touches the real one."""

    def __init__(self) -> None:
        self.blob: dict | None = None

    def load_token(self) -> dict | None:
        return dict(self.blob) if self.blob is not None else None

    def save_token(self, blob: dict) -> None:
        self.blob = dict(blob)

    def delete_token(self) -> bool:
        removed = self.blob is not None
        self.blob = None
        return removed


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def memory_keychain(monkeypatch) -> MemoryKeychain:
    store = MemoryKeychain()
    monkeypatch.setattr(keychain, "load_token", store.load_token)
    monkeypatch.setattr(keychain, "save_token", store.save_token)
    monkeypatch.setattr(keychain, "delete_token", store.delete_token)
    return store
