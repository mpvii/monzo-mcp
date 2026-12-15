from __future__ import annotations

import copy
import json
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from monzo_mcp import service
from monzo_mcp.client import MonzoClient, MonzoError

WHOAMI = {"authenticated": True, "client_id": "cid", "user_id": "user_1"}

ACCOUNTS = {
    "accounts": [
        {
            "id": "acc_personal",
            "description": "Personal",
            "type": "uk_retail",
            "currency": "GBP",
            "country_code": "GBR",
            "closed": False,
            "created": "2024-01-01T00:00:00Z",
        },
        {
            "id": "acc_old",
            "description": "Old",
            "type": "uk_retail",
            "currency": "GBP",
            "closed": True,
            "created": "2023-01-01T00:00:00Z",
        },
    ]
}

BALANCE = {
    "balance": 5000,
    "total_balance": 6000,
    "currency": "GBP",
    "spend_today": 250,
}

TRANSACTIONS = [
    {
        "id": "tx_1",
        "amount": -510,
        "currency": "GBP",
        "created": "2026-12-09T10:00:00Z",
        "settled": "2026-12-10T10:00:00Z",
        "description": "DELI",
        "category": "groceries",
        "notes": "",
        "is_load": False,
        "merchant": {
            "id": "merch_1",
            "name": "The Deli",
            "category": "groceries",
            "emoji": "🥪",
        },
    },
    {
        "id": "tx_2",
        "amount": -1200,
        "currency": "GBP",
        "created": "2026-12-08T10:00:00Z",
        "description": "VUE",
        "category": "eating_out",
        "is_load": False,
        "merchant": "merch_2",
    },
    {
        "id": "tx_3",
        "amount": 20000,
        "currency": "GBP",
        "created": "2026-12-07T10:00:00Z",
        "description": "Top up",
        "category": "mondo",
        "is_load": True,
        "merchant": None,
    },
    {
        "id": "tx_4",
        "amount": 500,
        "currency": "GBP",
        "created": "2026-12-06T10:00:00Z",
        "description": "Refund",
        "category": "shopping",
        "is_load": False,
        "merchant": None,
    },
    {
        "id": "tx_5",
        "amount": -999,
        "currency": "GBP",
        "created": "2026-12-05T10:00:00Z",
        "description": "Declined",
        "category": "shopping",
        "decline_reason": "INSUFFICIENT_FUNDS",
        "merchant": None,
    },
]

POTS = {
    "pots": [
        {
            "id": "pot_1",
            "name": "Savings",
            "balance": 133700,
            "currency": "GBP",
            "created": "2026-11-09T12:30:53Z",
            "updated": "2026-11-09T12:30:53Z",
            "deleted": False,
        },
        {
            "id": "pot_2",
            "name": "Closed pot",
            "balance": 0,
            "currency": "GBP",
            "deleted": True,
        },
    ]
}


class Router:
    """A fake Monzo API recording every request."""

    def __init__(self, **overrides: Any):
        self.seen: list[httpx.Request] = []
        self.accounts = copy.deepcopy(overrides.get("accounts", ACCOUNTS))
        self.balance = copy.deepcopy(overrides.get("balance", BALANCE))
        self.transactions = copy.deepcopy(overrides.get("transactions", TRANSACTIONS))
        self.pots = copy.deepcopy(overrides.get("pots", POTS))
        self.transaction_handler = overrides.get("transaction_handler")
        self.pot_moves: list[dict[str, str]] = []
        self.annotations: list[dict[str, str]] = []
        self.feed_items: list[dict[str, str]] = []
        self.webhooks: list[dict[str, Any]] = []
        self.receipts: dict[str, dict[str, Any]] = {}
        self.attachments: list[dict[str, Any]] = []
        self._webhook_seq = 0
        self._attachment_seq = 0
        self.upload_bodies: list[bytes] = []

    @staticmethod
    def _form(request: httpx.Request) -> dict[str, str]:
        return dict(parse_qsl(request.content.decode()))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return self._route(request)

    def _route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if request.url.host == "upload.example":
            self.upload_bodies.append(request.content)
            return httpx.Response(200, content=b"", request=request)
        if path == "/accounts":
            return httpx.Response(200, json=self.accounts, request=request)
        if path == "/balance":
            return httpx.Response(200, json=self.balance, request=request)
        if path == "/pots":
            return httpx.Response(200, json=self.pots, request=request)
        if path == "/ping/whoami":
            return httpx.Response(200, json=WHOAMI, request=request)
        if path.startswith("/transactions/") and method == "GET":
            body = (
                self.transaction_handler(request) if self.transaction_handler else TRANSACTIONS[0]
            )
            return httpx.Response(200, json={"transaction": body}, request=request)
        if path == "/transactions":
            if callable(self.transactions):
                return httpx.Response(
                    200, json={"transactions": self.transactions(request)}, request=request
                )
            return httpx.Response(200, json={"transactions": self.transactions}, request=request)
        if path == "/feed" and method == "POST":
            self.feed_items.append(self._form(request))
            return httpx.Response(200, json={}, request=request)
        if path.startswith("/pots/") and method == "PUT":
            _, _, pot_id, direction = path.split("/")
            form = self._form(request)
            self.pot_moves.append({"direction": direction, "pot_id": pot_id, **form})
            pot = next((p for p in self.pots["pots"] if p["id"] == pot_id), None)
            if pot is None:
                return httpx.Response(404, json={"message": "no such pot"}, request=request)
            amount = int(form["amount"])
            pot["balance"] += amount if direction == "deposit" else -amount
            return httpx.Response(200, json={"id": pot_id}, request=request)
        if path.startswith("/transactions/") and method == "PATCH":
            form = self._form(request)
            self.annotations.append(form)
            tx_id = path.rsplit("/", 1)[-1]
            meta = {
                k[len("metadata[") : -1]: v for k, v in form.items() if k.startswith("metadata[")
            }
            tx = dict(TRANSACTIONS[0], id=tx_id, metadata=meta)
            if "notes" in meta:
                tx["notes"] = meta["notes"]
            self.transaction_handler = lambda _request, body=tx: body
            return httpx.Response(200, json={"transaction": tx}, request=request)
        if path == "/webhooks" and method == "GET":
            account_id = request.url.params.get("account_id")
            hooks = [w for w in self.webhooks if w["account_id"] == account_id]
            return httpx.Response(200, json={"webhooks": hooks}, request=request)
        if path == "/webhooks" and method == "POST":
            form = self._form(request)
            self._webhook_seq += 1
            hook = {
                "id": f"hook_{self._webhook_seq}",
                "account_id": form["account_id"],
                "url": form["url"],
            }
            self.webhooks.append(hook)
            return httpx.Response(200, json={"webhook": hook}, request=request)
        if path.startswith("/webhooks/") and method == "DELETE":
            hook_id = path.rsplit("/", 1)[-1]
            self.webhooks = [w for w in self.webhooks if w["id"] != hook_id]
            return httpx.Response(200, content=b"", request=request)
        if path == "/transaction-receipts" and method == "PUT":
            body = request.read()
            receipt = json.loads(body)
            self.receipts[receipt["external_id"]] = receipt
            return httpx.Response(200, content=b"", request=request)
        if path == "/transaction-receipts" and method == "GET":
            eid = request.url.params.get("external_id")
            if eid not in self.receipts:
                return httpx.Response(404, json={"message": "not found"}, request=request)
            return httpx.Response(200, json={"receipt": self.receipts[eid]}, request=request)
        if path == "/transaction-receipts" and method == "DELETE":
            eid = request.url.params.get("external_id")
            existed = self.receipts.pop(eid, None) is not None
            if not existed:
                return httpx.Response(404, json={"message": "not found"}, request=request)
            return httpx.Response(200, content=b"", request=request)
        if path == "/attachment/upload" and method == "POST":
            return httpx.Response(
                200,
                json={
                    "file_url": "https://s3.example/files/receipt.png",
                    "upload_url": "https://upload.example/receipt.png",
                },
                request=request,
            )
        if path == "/attachment/register" and method == "POST":
            form = self._form(request)
            self._attachment_seq += 1
            attachment = {
                "id": f"att_{self._attachment_seq}",
                "user_id": "user_1",
                "external_id": form["external_id"],
                "file_url": form["file_url"],
                "file_type": form["file_type"],
                "created": "2026-12-15T10:00:00Z",
            }
            self.attachments.append(attachment)
            return httpx.Response(200, json={"attachment": attachment}, request=request)
        if path == "/attachment/deregister" and method == "POST":
            form = self._form(request)
            self.attachments = [a for a in self.attachments if a["id"] != form["id"]]
            return httpx.Response(200, json={}, request=request)
        return httpx.Response(404, json={"message": "not found"}, request=request)


def client_for(router: Router) -> MonzoClient:
    return MonzoClient("test-token", transport=httpx.MockTransport(router))


def request_for(router: Router, path: str) -> httpx.Request:
    matches = [r for r in router.seen if r.url.path == path]
    assert matches, f"no request to {path}"
    return matches[-1]


def two_open_accounts(router: Router) -> dict:
    second = dict(ACCOUNTS["accounts"][1], closed=False)
    return {"accounts": [ACCOUNTS["accounts"][0], second]}


def test_whoami_shapes_the_ping() -> None:
    router = Router()
    with client_for(router) as client:
        assert service.whoami(client) == {
            "authenticated": True,
            "user_id": "user_1",
            "client_id": "cid",
        }


def test_accounts_marks_the_only_open_account_as_default() -> None:
    with client_for(Router()) as client:
        out = service.accounts(client)
    assert out["count"] == 2
    assert out["default_account_id"] == "acc_personal"
    assert out["accounts"][1]["closed"] is True


def test_balance_defaults_to_the_only_open_account() -> None:
    router = Router()
    with client_for(router) as client:
        out = service.balance(client)
    assert router.seen[0].url.path == "/accounts"
    assert request_for(router, "/balance").url.params["account_id"] == "acc_personal"
    assert out["balance_minor"] == 5000
    assert out["balance_formatted"] == "£50.00"
    assert out["total_balance_formatted"] == "£60.00"
    assert out["spend_today_formatted"] == "£2.50"


def test_balance_uses_an_explicit_account_id() -> None:
    router = Router()
    with client_for(router) as client:
        out = service.balance(client, "acc_other")
    assert out["account_id"] == "acc_other"
    assert router.seen[0].url.params["account_id"] == "acc_other"


def test_several_open_accounts_are_refused_with_choices() -> None:
    router = Router(accounts=two_open_accounts(Router()))
    with client_for(router) as client:
        with pytest.raises(MonzoError) as excinfo:
            service.balance(client)
    message = str(excinfo.value)
    assert "acc_personal" in message and "acc_old" in message


def test_pots_hide_deleted_unless_asked() -> None:
    router = Router()
    with client_for(router) as client:
        default = service.pots(client)
        everything = service.pots(client, include_deleted=True)
    pots_request = request_for(router, "/pots")
    assert pots_request.url.params["current_account_id"] == "acc_personal"
    assert [p["id"] for p in default["pots"]] == ["pot_1"]
    assert default["pots"][0]["balance_formatted"] == "£1,337.00"
    assert [p["id"] for p in everything["pots"]] == ["pot_1", "pot_2"]


def test_transactions_pass_window_and_shape_rows() -> None:
    router = Router()
    with client_for(router) as client:
        out = service.transactions(client, since="2026-12-01", before="2026-12-10", limit=10)
    request = request_for(router, "/transactions")
    params = request.url.params
    assert request.method == "GET"
    assert params["account_id"] == "acc_personal"
    assert params["limit"] == "10"
    assert params["since"] == "2026-12-01T00:00:00Z"
    assert params["before"] == "2026-12-10T00:00:00Z"
    assert params["expand[]"] == "merchant"
    assert out["count"] == 5
    assert out["transactions"][0]["amount_formatted"] == "-£5.10"
    assert out["transactions"][0]["merchant_name"] == "The Deli"


def test_transactions_accept_a_tx_id_cursor_and_reject_bad_limits() -> None:
    router = Router()
    with client_for(router) as client:
        service.transactions(client, since="tx_abc")
        assert request_for(router, "/transactions").url.params["since"] == "tx_abc"
        with pytest.raises(ValueError, match="limit"):
            service.transactions(client, limit=0)
        with pytest.raises(ValueError, match="limit"):
            service.transactions(client, limit=101)


def test_single_transaction_expands_the_merchant() -> None:
    router = Router()
    with client_for(router) as client:
        out = service.transaction(client, "tx_1")
    assert router.seen[0].url.path == "/transactions/tx_1"
    assert router.seen[0].url.params["expand[]"] == "merchant"
    assert out["id"] == "tx_1"
    assert out["settled"] == "2026-12-10T10:00:00Z"


def test_spending_totals_categories_and_excludes_declined_and_loads() -> None:
    router = Router()
    with client_for(router) as client:
        out = service.spending(client, "2026-12-01", "2026-12-10")
    params = request_for(router, "/transactions").url.params
    assert params["since"] == "2026-12-01T00:00:00Z"
    assert params["before"] == "2026-12-11T00:00:00Z"
    assert out["transaction_count"] == 5
    assert out["declined_count"] == 1
    assert out["spent_minor"] == 1710
    assert out["spent_formatted"] == "£17.10"
    assert out["received_minor"] == 500
    assert out["net_minor"] == -1210
    assert out["net_formatted"] == "-£12.10"
    assert out["by_category"] == [
        {
            "category": "eating_out",
            "spent_minor": 1200,
            "spent_formatted": "£12.00",
            "count": 1,
        },
        {
            "category": "groceries",
            "spent_minor": 510,
            "spent_formatted": "£5.10",
            "count": 1,
        },
    ]
    assert out["truncated"] is False


def test_spending_pages_back_until_a_short_page() -> None:
    def page(request: httpx.Request) -> list[dict]:
        if "before" not in request.url.params:
            return [
                {
                    "id": f"tx_a{i}",
                    "amount": -100,
                    "currency": "GBP",
                    "created": f"2026-12-09T00:{i // 60:02d}:{i % 60:02d}Z",
                }
                for i in range(100)
            ]
        return [
            {"id": "tx_b0", "amount": -200, "currency": "GBP", "created": "2026-12-01T00:00:00Z"}
        ]

    router = Router(transactions=page)
    with client_for(router) as client:
        out = service.spending(client, "2026-12-01")
    tx_requests = [r for r in router.seen if r.url.path == "/transactions"]
    assert len(tx_requests) == 2
    assert tx_requests[1].url.params["before"] == "2026-12-09T00:01:39Z"
    assert out["transaction_count"] == 101
    assert out["spent_minor"] == 100 * 100 + 200
    assert out["truncated"] is False


def test_spending_reports_truncation_on_a_stuck_cursor() -> None:
    def page(request: httpx.Request) -> list[dict]:
        return [
            {"id": f"tx_{i}", "amount": -100, "currency": "GBP", "created": "2026-12-09T00:00:00Z"}
            for i in range(100)
        ]

    router = Router(transactions=page)
    with client_for(router) as client:
        out = service.spending(client, "2026-12-01")
    assert out["truncated"] is True
    assert out["transaction_count"] == 200
