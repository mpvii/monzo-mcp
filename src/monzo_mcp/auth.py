"""Monzo authentication: OAuth login, token storage, refresh.

One person's own Monzo token lives in the macOS Keychain (``keychain.py``).
``MONZO_ACCESS_TOKEN`` overrides it for a quick smoke test without persisting
anything.

Two ways to sign in:

- ``monzo-mcp login`` — the OAuth redirect flow. You create a *confidential*
  client at https://developers.monzo.com with the redirect URL
  ``http://localhost:8766/callback`` (or pass a different one), authorise in a
  browser and approve the push in the Monzo app. The CLI catches the callback on
  localhost, exchanges the code and stores the access + refresh token. Only
  confidential clients get a refresh token.
- ``monzo-mcp token`` — paste the access token from the Monzo API playground.
  Quick, but expires after a few hours and cannot be refreshed.

A refresh is one-time: Monzo invalidates the old access token when a new one is
minted, so the rotated pair is written back to the Keychain immediately.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from . import keychain
from .client import API_BASE, MonzoClient, MonzoError, NotAuthorized

AUTH_URL = "https://auth.monzo.com/"
DEFAULT_REDIRECT_URI = "http://localhost:8766/callback"
REFRESH_SKEW_SECONDS = 60
ENV_ACCESS_TOKEN = "MONZO_ACCESS_TOKEN"
ENV_CLIENT_ID = "MONZO_CLIENT_ID"
ENV_CLIENT_SECRET = "MONZO_CLIENT_SECRET"
ENV_REDIRECT_URI = "MONZO_REDIRECT_URI"


class NotSignedIn(RuntimeError):
    """No usable Monzo token is stored (or it expired and cannot be refreshed)."""


class AuthError(RuntimeError):
    """A sign-in step failed: missing client, callback error, token exchange."""


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


# --------------------------------------------------------------------------- #
# Stored token
# --------------------------------------------------------------------------- #


def load() -> dict[str, Any] | None:
    """The token blob. An env access token wins and is marked ``source: env``."""
    env_token = os.environ.get(ENV_ACCESS_TOKEN, "").strip()
    if env_token:
        return {"access_token": env_token, "source": "env"}
    blob = keychain.load_token()
    if blob is None:
        return None
    out = dict(blob)
    out.setdefault("source", "keychain")
    return out


def status() -> dict[str, Any]:
    """What the machine holds, without any secret and without a network call."""
    try:
        blob = load()
    except keychain.KeychainError as exc:
        return {"signed_in": False, "error": str(exc)}
    if blob is None:
        return {
            "signed_in": False,
            "hint": (
                "run `monzo-mcp login` (OAuth, refreshable) or "
                "`monzo-mcp token <api-playground-access-token>`"
            ),
        }
    expires_at = _parse_iso(blob.get("expires_at"))
    expired = expires_at is not None and _now() >= expires_at
    refreshable = bool(
        blob.get("refresh_token") and blob.get("client_id") and blob.get("client_secret")
    )
    return {
        "signed_in": (not expired) or refreshable,
        "source": blob.get("source", "keychain"),
        "expires_at": _iso(expires_at) if expires_at else None,
        "expired": expired,
        "can_refresh": refreshable,
        "user_id": blob.get("user_id"),
        "client_id": blob.get("client_id"),
    }


def saved_client() -> dict[str, Any]:
    """Client id/secret/redirect from the Keychain blob, if any (for re-login)."""
    try:
        blob = keychain.load_token() or {}
    except keychain.KeychainError:
        return {}
    return {
        key: blob[key]
        for key in ("client_id", "client_secret", "redirect_uri")
        if isinstance(blob.get(key), str) and blob[key]
    }


def _token_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300] or response.reason_phrase
    if isinstance(body, dict):
        for key in ("error_description", "message", "error"):
            if body.get(key):
                return str(body[key])
    return str(body)[:300]


def _token_blob(
    payload: dict[str, Any],
    *,
    client_id: str,
    client_secret: str | None,
    redirect_uri: str | None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the blob from a token response, keeping an old refresh token if none was sent."""
    now = _now()
    expires_in = payload.get("expires_in")
    expires_at = _iso(now + timedelta(seconds=int(expires_in))) if expires_in is not None else None
    refresh_token = payload.get("refresh_token") or (previous or {}).get("refresh_token")
    blob: dict[str, Any] = {
        "access_token": payload["access_token"],
        "client_id": payload.get("client_id") or client_id,
        "user_id": payload.get("user_id") or (previous or {}).get("user_id"),
        "expires_at": expires_at,
        "obtained_at": _iso(now),
    }
    if refresh_token:
        blob["refresh_token"] = refresh_token
    if client_secret:
        blob["client_secret"] = client_secret
    if redirect_uri:
        blob["redirect_uri"] = redirect_uri
    return blob


def _refresh_blob(
    blob: dict[str, Any], *, transport: httpx.BaseTransport | None = None
) -> dict[str, Any]:
    """Mint a new access token from the stored refresh token."""
    refresh_token = blob.get("refresh_token")
    client_id = blob.get("client_id")
    client_secret = blob.get("client_secret")
    if not (refresh_token and client_id and client_secret):
        raise NotSignedIn(
            "the Monzo access token expired and cannot be refreshed "
            "(no refresh token — non-confidential client or playground token); "
            "run `monzo-mcp login` or `monzo-mcp token <access-token>` again"
        )
    data = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
    }
    try:
        with httpx.Client(timeout=30.0, transport=transport) as http:
            response = http.post(f"{API_BASE}/oauth2/token", data=data)
    except httpx.HTTPError as exc:
        raise AuthError(f"could not reach Monzo to refresh the token: {exc}") from exc
    if response.status_code >= 400:
        raise AuthError(f"Monzo refused the refresh: {_token_error(response)}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise AuthError("Monzo returned a non-JSON token response") from exc
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise AuthError("Monzo's refresh response had no access_token")
    return _token_blob(
        payload,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=blob.get("redirect_uri"),
        previous=blob,
    )


def access_token(*, transport: httpx.BaseTransport | None = None) -> str:
    """A usable access token, refreshing and re-saving it when it is about to expire."""
    blob = load()
    if blob is None:
        raise NotSignedIn(
            "no Monzo token is stored; run `monzo-mcp login` (OAuth) or "
            "`monzo-mcp token <api-playground-access-token>`"
        )
    if blob.get("source") == "env":
        return str(blob["access_token"])
    expires_at = _parse_iso(blob.get("expires_at"))
    if expires_at is not None and _now() + timedelta(seconds=REFRESH_SKEW_SECONDS) >= expires_at:
        refreshed = _refresh_blob(blob, transport=transport)
        keychain.save_token(refreshed)
        return str(refreshed["access_token"])
    return str(blob["access_token"])


def logout() -> bool:
    return keychain.delete_token()


# --------------------------------------------------------------------------- #
# Playground token
# --------------------------------------------------------------------------- #


def store_access_token(
    access_token_value: str, *, transport: httpx.BaseTransport | None = None
) -> dict[str, Any]:
    """Validate a pasted access token against /ping/whoami and store it."""
    token = access_token_value.strip()
    if not token:
        raise AuthError("empty access token")
    try:
        with MonzoClient(token, transport=transport) as client:
            whoami = client.get("/ping/whoami")
    except NotAuthorized as exc:
        raise AuthError("Monzo rejected that access token") from exc
    except MonzoError as exc:
        raise AuthError(f"could not verify the access token: {exc}") from exc
    blob = {
        "access_token": token,
        "user_id": whoami.get("user_id"),
        "client_id": whoami.get("client_id"),
        "expires_at": None,
        "obtained_at": _iso(_now()),
    }
    keychain.save_token(blob)
    return {
        "signed_in": True,
        "source": "keychain",
        "user_id": blob["user_id"],
        "client_id": blob["client_id"],
        "can_refresh": False,
        "expires_at": None,
    }


# --------------------------------------------------------------------------- #
# OAuth redirect flow
# --------------------------------------------------------------------------- #


def authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
        }
    )
    return f"{AUTH_URL}?{query}"


def _run_callback(port: int, path: str, expected_state: str, timeout: float) -> str:
    """Wait for Monzo's redirect on 127.0.0.1:port and return the code."""
    result: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib name
            parsed = urlparse(self.path)
            if parsed.path != path:
                self.send_response(404)
                self.end_headers()
                return
            query = parse_qs(parsed.query)
            if query.get("state", [""])[0] != expected_state:
                result["error"] = "callback state mismatch — authorisation aborted"
                self._page(400, "State mismatch. Close this tab and try again.")
                done.set()
                return
            if "error" in query:
                result["error"] = query["error"][0]
                self._page(400, f"Monzo denied access: {query['error'][0]}")
                done.set()
                return
            code = query.get("code", [""])[0]
            if not code:
                result["error"] = "callback had no code"
                self._page(400, "No authorisation code in the callback.")
                done.set()
                return
            result["code"] = code
            self._page(200, "Monzo connected. You can close this tab.")
            done.set()

        def _page(self, code: int, message: str) -> None:
            body = f"<!doctype html><title>monzo-mcp</title><p>{message}</p>".encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 0.5
    deadline = time.monotonic() + timeout
    try:
        while not done.is_set() and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if not done.is_set():
        raise AuthError(f"timed out after {int(timeout)}s waiting for the Monzo callback")
    if "error" in result:
        raise AuthError(result["error"])
    return result["code"]


def _exchange_code(
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "code": code,
    }
    try:
        with httpx.Client(timeout=30.0, transport=transport) as http:
            response = http.post(f"{API_BASE}/oauth2/token", data=data)
    except httpx.HTTPError as exc:
        raise AuthError(f"could not reach Monzo to exchange the code: {exc}") from exc
    if response.status_code >= 400:
        raise AuthError(f"Monzo refused the authorisation code: {_token_error(response)}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise AuthError("Monzo returned a non-JSON token response") from exc
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise AuthError("Monzo's token response had no access_token")
    return payload


def login(
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    redirect_uri: str | None = None,
    timeout: float = 300.0,
    open_browser: bool = True,
    transport: httpx.BaseTransport | None = None,
    on_url: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run the OAuth redirect flow and store the resulting token pair."""
    saved = saved_client()
    client_id = (client_id or os.environ.get(ENV_CLIENT_ID) or saved.get("client_id") or "").strip()
    client_secret = (
        client_secret or os.environ.get(ENV_CLIENT_SECRET) or saved.get("client_secret") or ""
    ).strip()
    redirect_uri = (
        redirect_uri
        or os.environ.get(ENV_REDIRECT_URI)
        or saved.get("redirect_uri")
        or DEFAULT_REDIRECT_URI
    ).strip()

    parsed = urlparse(redirect_uri)
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        raise AuthError(
            "redirect_uri must be a localhost http URL so the CLI can catch the callback, "
            f"e.g. {DEFAULT_REDIRECT_URI}; got '{redirect_uri}'"
        )
    port = parsed.port
    if port is None:
        raise AuthError(f"redirect_uri needs an explicit port, e.g. {DEFAULT_REDIRECT_URI}")
    path = parsed.path or "/callback"

    if not client_id or not client_secret:
        raise AuthError(
            "Monzo OAuth needs a confidential client: create one at "
            "https://developers.monzo.com with redirect URL "
            f"'{DEFAULT_REDIRECT_URI}', then pass --client-id and --client-secret "
            f"(or set {ENV_CLIENT_ID} / {ENV_CLIENT_SECRET})"
        )

    state = secrets.token_urlsafe(24)
    url = authorize_url(client_id, redirect_uri, state)
    if on_url:
        on_url(url)
    result: dict[str, Any] = {}

    def wait() -> None:
        try:
            result["code"] = _run_callback(port, path, state, timeout)
        except AuthError as exc:
            result["error"] = str(exc)

    waiter = threading.Thread(target=wait, daemon=True)
    waiter.start()
    if open_browser:
        webbrowser.open(url)
    waiter.join(timeout + 5)
    if "error" in result:
        raise AuthError(result["error"])
    if "code" not in result:
        raise AuthError("the login callback did not complete")

    payload = _exchange_code(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        code=result["code"],
        transport=transport,
    )
    blob = _token_blob(
        payload,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
    )
    keychain.save_token(blob)
    return {
        "signed_in": True,
        "source": "keychain",
        "user_id": blob.get("user_id"),
        "client_id": blob.get("client_id"),
        "expires_at": blob.get("expires_at"),
        "can_refresh": bool(blob.get("refresh_token")),
        "redirect_uri": redirect_uri,
    }
