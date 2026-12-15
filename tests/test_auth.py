from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from monzo_mcp import auth


def _token_transport(seen: list[httpx.Request], *, refresh_token: str = "refresh_2"):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "access_token": "access_new",
                "client_id": "cid",
                "expires_in": 21600,
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "user_id": "user_1",
            },
            request=request,
        )

    return httpx.MockTransport(handler)


def test_status_is_signed_out_with_a_hint(memory_keychain) -> None:
    out = auth.status()
    assert out["signed_in"] is False
    assert "monzo-mcp login" in out["hint"]
    assert "access_token" not in json.dumps(out)


def test_env_token_overrides_the_keychain(monkeypatch, memory_keychain) -> None:
    memory_keychain.save_token({"access_token": "stored"})
    monkeypatch.setenv("MONZO_ACCESS_TOKEN", "from-env")
    out = auth.status()
    assert out["signed_in"] is True
    assert out["source"] == "env"
    assert auth.access_token() == "from-env"


def test_a_valid_stored_token_is_used_without_network(memory_keychain) -> None:
    memory_keychain.save_token(
        {
            "access_token": "stored_token",
            "expires_at": "2999-01-01T00:00:00Z",
            "client_id": "cid",
        }
    )

    def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no network call should happen")

    assert auth.access_token(transport=httpx.MockTransport(fail)) == "stored_token"
    status = auth.status()
    assert status["signed_in"] is True
    assert status["expired"] is False
    assert "stored_token" not in json.dumps(status)


def test_missing_token_raises_not_signed_in(memory_keychain) -> None:
    with pytest.raises(auth.NotSignedIn, match="monzo-mcp login"):
        auth.access_token()


def test_expired_token_is_refreshed_and_rotated_pair_is_saved(memory_keychain) -> None:
    memory_keychain.save_token(
        {
            "access_token": "old",
            "refresh_token": "refresh_1",
            "client_id": "cid",
            "client_secret": "sec",
            "expires_at": "2020-01-01T00:00:00Z",
            "redirect_uri": "http://localhost:8766/callback",
        }
    )
    seen: list[httpx.Request] = []
    token = auth.access_token(transport=_token_transport(seen))
    assert token == "access_new"
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == "/oauth2/token"
    form = parse_qs(request.content.decode())
    assert form["grant_type"] == ["refresh_token"]
    assert form["refresh_token"] == ["refresh_1"]
    assert form["client_id"] == ["cid"]
    assert form["client_secret"] == ["sec"]

    saved = memory_keychain.blob
    assert saved["access_token"] == "access_new"
    assert saved["refresh_token"] == "refresh_2"
    assert saved["expires_at"] > "2026"  # now + expires_in
    assert saved["client_secret"] == "sec"
    assert saved["redirect_uri"] == "http://localhost:8766/callback"


def test_expired_token_without_refresh_is_not_signed_in(memory_keychain) -> None:
    memory_keychain.save_token({"access_token": "old", "expires_at": "2020-01-01T00:00:00Z"})
    with pytest.raises(auth.NotSignedIn, match="cannot be refreshed"):
        auth.access_token()


def test_refresh_refusal_is_an_auth_error(memory_keychain) -> None:
    memory_keychain.save_token(
        {
            "access_token": "old",
            "refresh_token": "r",
            "client_id": "cid",
            "client_secret": "sec",
            "expires_at": "2020-01-01T00:00:00Z",
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"}, request=request)

    with pytest.raises(auth.AuthError, match="refused the refresh"):
        auth.access_token(transport=httpx.MockTransport(handler))


def test_store_access_token_verifies_with_whoami(memory_keychain) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/ping/whoami"
        return httpx.Response(
            200,
            json={"authenticated": True, "user_id": "user_1", "client_id": "cid"},
            request=request,
        )

    out = auth.store_access_token("playground_token", transport=httpx.MockTransport(handler))
    assert out["signed_in"] is True
    assert out["can_refresh"] is False
    assert memory_keychain.blob["access_token"] == "playground_token"
    assert memory_keychain.blob["user_id"] == "user_1"
    assert "playground_token" not in json.dumps(out)


def test_store_access_token_rejects_a_bad_token(memory_keychain) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_token"}, request=request)

    with pytest.raises(auth.AuthError, match="rejected"):
        auth.store_access_token("bad", transport=httpx.MockTransport(handler))
    assert memory_keychain.blob is None


def test_logout_removes_the_token(memory_keychain) -> None:
    memory_keychain.save_token({"access_token": "x"})
    assert auth.logout() is True
    assert memory_keychain.blob is None
    assert auth.logout() is False


def test_login_requires_client_credentials(memory_keychain) -> None:
    with pytest.raises(auth.AuthError, match="developers.monzo.com"):
        auth.login()


def test_login_requires_a_localhost_redirect(memory_keychain) -> None:
    with pytest.raises(auth.AuthError, match="localhost"):
        auth.login(
            client_id="cid",
            client_secret="sec",
            redirect_uri="https://example.com/callback",
        )


def test_login_runs_the_redirect_flow_end_to_end(memory_keychain) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    seen: list[httpx.Request] = []
    urls: list[str] = []
    result: dict = {}

    def run() -> None:
        try:
            result["out"] = auth.login(
                client_id="cid",
                client_secret="sec",
                redirect_uri=redirect_uri,
                timeout=10.0,
                open_browser=False,
                transport=_token_transport(seen),
                on_url=urls.append,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced through the assertion below
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not urls and time.monotonic() < deadline:
        time.sleep(0.02)
    assert urls, "login did not produce an authorisation URL"

    parsed = urlparse(urls[0])
    query = parse_qs(parsed.query)
    assert parsed.netloc == "auth.monzo.com"
    assert query["client_id"] == ["cid"]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == [redirect_uri]
    state = query["state"][0]

    callback = f"{redirect_uri}?code=the_code&state={state}"
    last_error: Exception | None = None
    for _ in range(100):
        try:
            with urllib.request.urlopen(callback, timeout=2) as response:
                assert response.status == 200
            break
        except urllib.error.URLError as exc:  # the server may still be binding
            last_error = exc
            time.sleep(0.05)
    else:
        raise AssertionError(f"callback never answered: {last_error}")

    thread.join(5)
    assert "error" not in result, result.get("error")
    out = result["out"]
    assert out["signed_in"] is True
    assert out["can_refresh"] is True
    assert out["user_id"] == "user_1"

    assert len(seen) == 1
    form = parse_qs(seen[0].content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["the_code"]
    assert form["redirect_uri"] == [redirect_uri]

    saved = memory_keychain.blob
    assert saved["access_token"] == "access_new"
    assert saved["refresh_token"] == "refresh_2"
    assert saved["client_id"] == "cid"
    assert "access_new" not in json.dumps(out)


def test_callback_rejects_a_state_mismatch() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    result: dict = {}

    def run() -> None:
        try:
            result["code"] = auth._run_callback(port, "/callback", "expected", 5.0)
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    last_error: Exception | None = None
    for _ in range(100):
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/callback?code=x&state=wrong", timeout=2
            )
            break
        except urllib.error.HTTPError:
            break
        except urllib.error.URLError as exc:
            last_error = exc
            time.sleep(0.05)
    else:
        raise AssertionError(f"callback never answered: {last_error}")
    thread.join(5)
    assert isinstance(result.get("error"), auth.AuthError)
    assert "state mismatch" in str(result["error"])
