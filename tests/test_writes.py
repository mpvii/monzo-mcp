from __future__ import annotations

import httpx
import pytest
from test_service import Router, client_for

from monzo_mcp import write_gate, writes
from monzo_mcp.client import MonzoError


def test_write_gate_previews_unless_confirm_is_exactly_true() -> None:
    calls: list[str] = []

    def apply() -> dict:
        calls.append("ran")
        return {"ok": True}

    for truthy in (False, None, 1, "yes"):
        out = write_gate.run("do_thing", {"a": 1}, confirm=truthy, apply=apply)  # type: ignore[arg-type]
        assert out == {
            "dry_run": True,
            "would_do_thing": {"a": 1},
            "note": "Nothing was written. Call again with confirm=true to do thing.",
        }
    assert calls == []

    out = write_gate.run("do_thing", {"a": 1}, confirm=True, apply=apply)
    assert out == {"dry_run": False, "applied": "do_thing", "ok": True}
    assert calls == ["ran"]


def test_preview_rejects_a_non_snake_case_verb() -> None:
    with pytest.raises(ValueError):
        write_gate.preview("Do Thing", {})


def test_pot_move_rejects_deleted_and_missing_pots() -> None:
    router = Router()
    with client_for(router) as client:
        with pytest.raises(MonzoError, match="pot_2.*deleted|deleted.*pot_2"):
            writes.pot_deposit(client, "pot_2", 100)
        with pytest.raises(MonzoError, match="nope"):
            writes.pot_deposit(client, "nope", 100)
        with pytest.raises(ValueError, match="amount_minor"):
            writes.pot_deposit(client, "pot_1", -5)
        assert router.pot_moves == []


def test_attach_file_preview_does_nothing(tmp_path) -> None:
    receipt = tmp_path / "receipt.png"
    receipt.write_bytes(b"\x89PNG\r\n\x1a\n")
    router = Router()
    with client_for(router) as client:
        out = writes.attach_file(client, str(receipt), "tx_1", confirm=False, transport=router)
    plan = out["would_attach_file"]
    assert out["dry_run"] is True
    assert plan["file_name"] == "receipt.png"
    assert plan["file_type"] == "image/png"
    assert plan["content_length"] == 8
    assert router.attachments == []
    assert router.upload_bodies == []
    assert router.seen == []


def test_attach_file_uploads_then_registers(tmp_path) -> None:
    receipt = tmp_path / "receipt.pdf"
    receipt.write_bytes(b"%PDF-1.4 fake")
    router = Router()
    with client_for(router) as client:
        out = writes.attach_file(
            client, str(receipt), "tx_1", confirm=True, transport=httpx.MockTransport(router)
        )
    assert out["dry_run"] is False
    assert out["attachment"]["id"] == "att_1"
    assert out["attachment"]["external_id"] == "tx_1"
    assert out["attachment"]["file_type"] == "application/pdf"
    assert out["file_url"] == "https://s3.example/files/receipt.png"
    assert router.upload_bodies == [b"%PDF-1.4 fake"]
    upload = next(
        r for r in router.seen if r.method == "POST" and r.url.path == "/attachment/upload"
    )
    assert upload.headers["authorization"] == "Bearer test-token"
    assert len(router.attachments) == 1


def test_attach_file_rejects_unsupported_and_missing_files(tmp_path) -> None:
    router = Router()
    notes = tmp_path / "notes.txt"
    notes.write_text("secret")
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    with client_for(router) as client:
        with pytest.raises(ValueError, match="unsupported attachment type"):
            writes.attach_file(client, str(notes), "tx_1")
        with pytest.raises(ValueError, match="empty"):
            writes.attach_file(client, str(empty), "tx_1")
        with pytest.raises(ValueError, match="file not found"):
            writes.attach_file(client, str(tmp_path / "missing.png"), "tx_1")
    assert router.attachments == []


def test_webhook_url_must_be_http_and_receipt_items_are_validated() -> None:
    router = Router()
    with client_for(router) as client:
        with pytest.raises(ValueError, match="http"):
            writes.register_webhook(client, "ftp://example.com/hook")
        with pytest.raises(ValueError, match="items"):
            writes.create_receipt(client, "tx_1", "ext_1", 100, "GBP", [])
        with pytest.raises(ValueError, match="description"):
            writes.create_receipt(client, "tx_1", "ext_1", 100, "GBP", [{"amount": 100}])
        with pytest.raises(ValueError, match="amount"):
            writes.create_receipt(
                client,
                "tx_1",
                "ext_1",
                100,
                "GBP",
                [{"description": "x", "amount": "100"}],
            )
