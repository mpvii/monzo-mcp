from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from test_service import Router, client_for

from monzo_mcp import server

READ_TOOLS = {
    "status",
    "whoami",
    "accounts",
    "balance",
    "transactions",
    "transaction",
    "pots",
    "spending",
    "webhooks_list",
    "receipt_get",
}

WRITE_TOOLS = {
    "pot_deposit",
    "pot_withdraw",
    "annotate_transaction",
    "create_feed_item",
    "register_webhook",
    "delete_webhook",
    "create_receipt",
    "delete_receipt",
    "register_attachment",
    "deregister_attachment",
    "attach_file",
}


def call(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    result = asyncio.run(server.mcp.call_tool(tool, arguments or {}))
    assert result.is_error is False, result.content
    return json.loads(result.content[0].text)


def test_declares_exactly_the_tools() -> None:
    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert names == READ_TOOLS | WRITE_TOOLS


def test_signed_out_tools_return_a_clean_error_and_hint(memory_keychain) -> None:
    out = call("accounts")
    assert "error" in out
    assert "monzo-mcp login" in out["hint"]


def test_status_reports_signed_out(memory_keychain) -> None:
    out = call("status")
    assert out["signed_in"] is False
    assert "monzo-mcp login" in out["hint"]


def test_status_reports_whoami_when_signed_in(monkeypatch, memory_keychain) -> None:
    memory_keychain.save_token(
        {"access_token": "secret_value", "expires_at": "2999-01-01T00:00:00Z", "client_id": "c"}
    )
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    out = call("status")
    assert out["signed_in"] is True
    assert out["authenticated"] is True
    assert out["whoami"]["user_id"] == "user_1"
    assert "secret_value" not in json.dumps(out)


def test_status_survives_an_api_failure(monkeypatch, memory_keychain) -> None:
    memory_keychain.save_token(
        {"access_token": "secret_value", "expires_at": "2999-01-01T00:00:00Z"}
    )

    def offline():
        raise RuntimeError("offline")

    monkeypatch.setattr(server, "_client", offline)
    out = call("status")
    assert out["signed_in"] is True
    assert out["authenticated"] is False
    assert "offline" in out["whoami_error"]


def test_whoami_tool(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    assert call("whoami") == {"authenticated": True, "user_id": "user_1", "client_id": "cid"}


def test_accounts_balance_pots_transactions_and_spending(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))

    accounts = call("accounts")
    assert accounts["default_account_id"] == "acc_personal"
    assert accounts["count"] == 2

    balance = call("balance")
    assert balance["balance_formatted"] == "£50.00"

    pots = call("pots")
    assert [p["id"] for p in pots["pots"]] == ["pot_1"]

    txs = call("transactions", {"limit": 5, "since": "2026-12-01"})
    assert txs["count"] == 5
    assert txs["transactions"][0]["merchant_name"] == "The Deli"

    one = call("transaction", {"transaction_id": "tx_1"})
    assert one["id"] == "tx_1"

    summary = call("spending", {"since": "2026-12-01", "until": "2026-12-10"})
    assert summary["spent_formatted"] == "£17.10"
    assert summary["by_category"][0]["category"] == "eating_out"

    assert router.seen, "the tools should have called the API"
    assert {request.method for request in router.seen} == {"GET"}


def test_tool_validation_errors_are_clean(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    out = call("transactions", {"limit": 500})
    assert out == {"error": "limit must be between 1 and 100"}

    out = call("transactions", {"since": "not-a-time"})
    assert "invalid" in out["error"]

    out = call("transaction", {"transaction_id": "  "})
    assert "transaction_id" in out["error"]


def test_an_api_error_is_returned_not_raised(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "forbidden"}, request=request)

    from monzo_mcp.client import MonzoClient

    monkeypatch.setattr(
        server, "_client", lambda: MonzoClient("t", transport=httpx.MockTransport(handler))
    )
    out = call("balance", {"account_id": "acc_personal"})
    assert out["status"] == 403
    assert "forbidden" in out["error"]


# --------------------------------------------------------------------------- #
# Gated write tools
# --------------------------------------------------------------------------- #


def _preview_args(tmp_path) -> dict[str, dict[str, Any]]:
    receipt_file = tmp_path / "receipt.png"
    receipt_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    return {
        "pot_deposit": {"pot_id": "pot_1", "amount_minor": 1000},
        "pot_withdraw": {"pot_id": "pot_1", "amount_minor": 500},
        "annotate_transaction": {"transaction_id": "tx_1", "metadata": {"notes": "Lunch"}},
        "create_feed_item": {"title": "Hello", "image_url": "https://img.example/a.png"},
        "register_webhook": {"url": "https://example.com/monzo"},
        "delete_webhook": {"webhook_id": "hook_1"},
        "create_receipt": {
            "transaction_id": "tx_1",
            "external_id": "ext_1",
            "total_minor": 1200,
            "currency": "GBP",
            "items": [{"description": "Coffee", "amount": 1200, "currency": "GBP"}],
        },
        "delete_receipt": {"external_id": "ext_1"},
        "register_attachment": {
            "transaction_id": "tx_1",
            "file_url": "https://s3.example/receipt.png",
            "file_type": "image/png",
        },
        "deregister_attachment": {"attachment_id": "att_1"},
        "attach_file": {"file_path": str(receipt_file), "transaction_id": "tx_1"},
    }


def test_write_tools_are_dry_run_by_default(monkeypatch, tmp_path) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    for tool, args in _preview_args(tmp_path).items():
        out = call(tool, args)
        assert out["dry_run"] is True, (tool, out)
        assert f"would_{tool}" in out, (tool, out)
        assert "confirm=true" in out["note"], (tool, out)
    assert router.seen, "previews may read to validate, but must not write"
    assert {request.method for request in router.seen} == {"GET"}


def test_confirm_false_is_a_preview(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    out = call("pot_deposit", {"pot_id": "pot_1", "amount_minor": 100, "confirm": False})
    assert out["dry_run"] is True
    assert {request.method for request in router.seen} == {"GET"}


def test_pot_deposit_preview_then_confirm(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    preview = call("pot_deposit", {"pot_id": "pot_1", "amount_minor": 1000, "dedupe_id": "d1"})
    plan = preview["would_pot_deposit"]
    assert plan["pot_name"] == "Savings"
    assert plan["amount_formatted"] == "£10.00"
    assert plan["request"]["method"] == "PUT"
    assert plan["request"]["path"] == "/pots/pot_1/deposit"
    assert plan["request"]["form"]["amount"] == "1000"
    assert router.pot_moves == []

    done = call(
        "pot_deposit",
        {"pot_id": "pot_1", "amount_minor": 1000, "dedupe_id": "d1", "confirm": True},
    )
    assert done["dry_run"] is False
    assert done["applied"] == "pot_deposit"
    assert router.pot_moves == [
        {
            "direction": "deposit",
            "pot_id": "pot_1",
            "source_account_id": "acc_personal",
            "amount": "1000",
            "dedupe_id": "d1",
        }
    ]
    assert done["pot"]["balance_minor"] == 134700
    assert done["moved"]["dedupe_id"] == "d1"


def test_pot_withdraw_preview_then_confirm(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    preview = call("pot_withdraw", {"pot_id": "pot_1", "amount_minor": 500})
    plan = preview["would_pot_withdraw"]
    assert plan["request"]["form"]["destination_account_id"] == "acc_personal"
    assert "added security" in preview["note"]
    assert router.pot_moves == []

    done = call("pot_withdraw", {"pot_id": "pot_1", "amount_minor": 500, "confirm": True})
    assert done["dry_run"] is False
    assert router.pot_moves[0]["direction"] == "withdraw"
    assert done["pot"]["balance_minor"] == 133200


def test_pot_move_validates_before_previewing(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    out = call("pot_deposit", {"pot_id": "pot_1", "amount_minor": 0})
    assert "amount_minor" in out["error"]
    out = call("pot_deposit", {"pot_id": "pot_nope", "amount_minor": 100})
    assert "pot_nope" in out["error"]
    assert router.pot_moves == []


def test_annotate_transaction_preview_then_confirm(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    preview = call(
        "annotate_transaction",
        {"transaction_id": "tx_1", "metadata": {"notes": "Dinner", "tag": "friends"}},
    )
    plan = preview["would_annotate_transaction"]
    assert plan["request"]["method"] == "PATCH"
    assert plan["request"]["form"] == {"metadata[notes]": "Dinner", "metadata[tag]": "friends"}
    assert "notes" in preview["note"]
    assert router.annotations == []

    done = call(
        "annotate_transaction",
        {
            "transaction_id": "tx_1",
            "metadata": {"notes": "Dinner", "tag": "friends"},
            "confirm": True,
        },
    )
    assert done["dry_run"] is False
    assert done["transaction"]["notes"] == "Dinner"
    assert done["transaction"]["id"] == "tx_1"
    assert router.annotations[0]["metadata[notes]"] == "Dinner"

    bad = call("annotate_transaction", {"transaction_id": "tx_1", "metadata": {}})
    assert "metadata" in bad["error"]


def test_create_feed_item_preview_then_confirm(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    args = {
        "title": "Hello",
        "image_url": "https://img.example/a.png",
        "body": "World",
        "url": "https://example.com",
    }
    preview = call("create_feed_item", args)
    assert preview["would_create_feed_item"]["request"]["method"] == "POST"
    assert preview["would_create_feed_item"]["request"]["form"]["params[body]"] == "World"
    assert router.feed_items == []

    done = call("create_feed_item", {**args, "confirm": True})
    assert done["dry_run"] is False
    assert done["created"] is True
    assert router.feed_items[0]["type"] == "basic"
    assert router.feed_items[0]["params[title]"] == "Hello"


def test_webhook_list_register_delete(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    assert call("webhooks_list")["count"] == 0

    preview = call("register_webhook", {"url": "https://example.com/monzo"})
    assert preview["dry_run"] is True
    assert "transaction.created" in preview["note"]
    assert router.webhooks == []

    done = call("register_webhook", {"url": "https://example.com/monzo", "confirm": True})
    assert done["dry_run"] is False
    hook_id = done["webhook"]["id"]
    assert done["webhook"]["url"] == "https://example.com/monzo"
    assert call("webhooks_list")["count"] == 1

    preview = call("delete_webhook", {"webhook_id": hook_id})
    assert preview["would_delete_webhook"]["request"]["method"] == "DELETE"
    assert len(router.webhooks) == 1

    done = call(
        "delete_webhook", {"webhook_id": hook_id, "account_id": "acc_personal", "confirm": True}
    )
    assert done["deleted"] is True
    assert done["still_listed"] is False
    assert call("webhooks_list")["count"] == 0


def test_receipt_create_get_delete(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    args = {
        "transaction_id": "tx_1",
        "external_id": "ext_1",
        "total_minor": 1200,
        "currency": "GBP",
        "items": [{"description": "Coffee", "amount": 1200, "currency": "GBP"}],
    }
    preview = call("create_receipt", args)
    assert preview["would_create_receipt"]["request"]["method"] == "PUT"
    assert preview["would_create_receipt"]["request"]["json"]["total"] == 1200
    assert router.receipts == {}

    done = call("create_receipt", {**args, "confirm": True})
    assert done["dry_run"] is False
    assert done["receipt"]["external_id"] == "ext_1"
    assert call("receipt_get", {"external_id": "ext_1"})["receipt"]["total"] == 1200

    preview = call("delete_receipt", {"external_id": "ext_1"})
    assert preview["would_delete_receipt"]["request"]["method"] == "DELETE"
    assert "ext_1" in router.receipts
    done = call("delete_receipt", {"external_id": "ext_1", "confirm": True})
    assert done["deleted"] is True
    assert router.receipts == {}


def test_attachment_register_and_deregister(monkeypatch) -> None:
    router = Router()
    monkeypatch.setattr(server, "_client", lambda: client_for(router))
    args = {
        "transaction_id": "tx_1",
        "file_url": "https://s3.example/receipt.png",
        "file_type": "image/png",
    }
    preview = call("register_attachment", args)
    assert preview["would_register_attachment"]["request"]["path"] == "/attachment/register"
    assert router.attachments == []

    done = call("register_attachment", {**args, "confirm": True})
    assert done["attachment"]["id"] == "att_1"
    assert len(router.attachments) == 1

    preview = call("deregister_attachment", {"attachment_id": "att_1"})
    assert preview["would_deregister_attachment"]["request"]["method"] == "POST"
    assert len(router.attachments) == 1
    done = call("deregister_attachment", {"attachment_id": "att_1", "confirm": True})
    assert done["deregistered"] is True
    assert router.attachments == []
