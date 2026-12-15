from __future__ import annotations

import httpx
import pytest

from monzo_mcp.client import PUBLIC_METHODS, MonzoClient, MonzoError, NotAuthorized


def test_client_exposes_only_the_named_verbs() -> None:
    client = MonzoClient("token", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    try:
        public = {
            name
            for name in dir(client)
            if not name.startswith("_") and callable(getattr(client, name))
        }
        assert public == PUBLIC_METHODS
        assert PUBLIC_METHODS == {
            "get",
            "post_form",
            "put_form",
            "patch_form",
            "put_json",
            "delete",
            "close",
        }
        # No generic or un-scoped verbs.
        for verb in ("post", "put", "patch", "request", "send"):
            assert not hasattr(client, verb), f"client must not expose {verb}"
    finally:
        client.close()


def test_get_sends_bearer_token_and_params() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"accounts": []}, request=request)

    with MonzoClient("secret-token", transport=httpx.MockTransport(handler)) as client:
        assert client.get("/accounts", {"limit": 10, "expand[]": "merchant"}) == {"accounts": []}

    request = seen[0]
    assert request.method == "GET"
    assert request.headers["authorization"] == "Bearer secret-token"
    assert request.url.path == "/accounts"
    assert request.url.params["limit"] == "10"
    assert request.url.params["expand[]"] == "merchant"


def test_401_is_not_authorized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_token"}, request=request)

    with MonzoClient("t", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(NotAuthorized) as excinfo:
            client.get("/accounts")
    assert excinfo.value.status == 401
    assert "rejected" in str(excinfo.value)


def test_api_error_carries_monzo_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "bad account_id"}, request=request)

    with MonzoClient("t", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(MonzoError) as excinfo:
            client.get("/balance")
    assert excinfo.value.status == 400
    assert "bad account_id" in str(excinfo.value)


def test_non_json_response_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>bad gateway</html>", request=request)

    with MonzoClient("t", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(MonzoError, match="non-JSON"):
            client.get("/accounts")


def test_transport_failure_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with MonzoClient("t", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(MonzoError, match="request failed"):
            client.get("/accounts")


def test_empty_token_is_refused() -> None:
    with pytest.raises(ValueError):
        MonzoClient("")


def test_write_verbs_send_the_right_method_and_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "DELETE" or request.headers.get("content-length") == "0":
            return httpx.Response(200, content=b"", request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    with MonzoClient("secret-token", transport=httpx.MockTransport(handler)) as client:
        assert client.post_form("/feed", {"a": "b"}).get("ok", "empty") in (True, "empty")
        assert client.put_form("/pots/pot_1/deposit", {"amount": "100"}) == {"ok": True}
        assert client.patch_form("/transactions/tx_1", {"metadata[notes]": "hi"}) == {"ok": True}
        assert client.put_json("/transaction-receipts", {"total": 100}) == {"ok": True}
        assert client.delete("/webhooks/wh_1") == {}
        assert client.delete("/transaction-receipts", {"external_id": "e1"}) == {}

    methods = [r.method for r in seen]
    assert methods == ["POST", "PUT", "PATCH", "PUT", "DELETE", "DELETE"]
    assert all(r.headers["authorization"] == "Bearer secret-token" for r in seen)
    patch = seen[2]
    assert patch.content == b"metadata%5Bnotes%5D=hi"
    receipt = seen[3]
    assert receipt.headers["content-type"].startswith("application/json")
    assert receipt.content == b'{"total":100}'
    assert seen[5].url.params["external_id"] == "e1"


def test_empty_body_on_write_is_an_empty_object() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"", request=request)

    with MonzoClient("t", transport=httpx.MockTransport(handler)) as client:
        assert client.put_json("/transaction-receipts", {"total": 1}) == {}
