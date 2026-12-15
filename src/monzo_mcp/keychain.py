"""macOS Keychain storage for the Monzo token.

The blob holds the OAuth tokens (and the confidential client's id/secret, so a
refresh needs no second file). It is stored as one generic password under one
service and one account name: this is one person's own token, not a
multi-tenant store. The tokens are bearer credentials — treat the Keychain
item like a password and never print it.

Only the macOS ``security`` binary is used; no third-party keyring library.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

SERVICE = "monzo-mcp"
ACCOUNT = "token"


class KeychainError(RuntimeError):
    """The Keychain could not be read or written."""


def supported() -> bool:
    return sys.platform == "darwin" and shutil.which("security") is not None


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["security", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def load_token() -> dict | None:
    """Return the stored token blob, or ``None`` when nothing is stored."""
    if not supported():
        raise KeychainError("the Keychain is only available on macOS")
    proc = _run(["find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"])
    if proc.returncode != 0:
        # -w exits 44 (errSecItemNotFound) when the item is absent.
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def save_token(blob: dict) -> None:
    if not supported():
        raise KeychainError("the Keychain is only available on macOS")
    proc = _run(
        [
            "add-generic-password",
            "-U",
            "-s",
            SERVICE,
            "-a",
            ACCOUNT,
            "-l",
            "Monzo API token (monzo-mcp)",
            "-w",
            json.dumps(blob, separators=(",", ":")),
        ]
    )
    if proc.returncode != 0:
        raise KeychainError(proc.stderr.strip() or "could not write to the Keychain")


def delete_token() -> bool:
    """Delete the stored token. Returns ``True`` if an item was removed."""
    if not supported():
        raise KeychainError("the Keychain is only available on macOS")
    proc = _run(["delete-generic-password", "-s", SERVICE, "-a", ACCOUNT])
    return proc.returncode == 0
