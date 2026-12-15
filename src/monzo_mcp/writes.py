"""Gated write plans over the Monzo API.

Every function here builds a validated plan from the current state (so the
preview and the confirm see the same facts), returns that plan as a dry-run
preview, and performs the write only when called again with ``confirm=True``.
A confirmed write reads back the record where the API allows it.

What the Monzo Developer API allows, and therefore what lives here:

- pot deposit / withdraw (your own account <-> your own pots)
- annotate a transaction (notes / metadata)
- create a feed item (a card in your Monzo app feed)
- register / delete / list webhooks
- create / delete / get transaction receipts
- attach a file to a transaction (upload to Monzo's storage, then register)

There is no payment or outbound-bank-transfer endpoint in this API; nothing in
this module can move money out of the user's account. Pot moves only move
between the user's own account and pot.
"""

from __future__ import annotations

import mimetypes
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from . import service, write_gate
from .client import MonzoClient, MonzoError
from .shape import (
    format_minor,
    shape_attachment,
    shape_pot,
    shape_transaction,
    shape_webhook,
)

ALLOWED_ATTACHMENT_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf"}
)


# --------------------------------------------------------------------------- #
# Validators
# --------------------------------------------------------------------------- #


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, in minor units (pence for GBP)")
    return int(value)


def _find_pot(client: MonzoClient, account_id: str, pot_id: str) -> dict[str, Any]:
    raw = client.get("/pots", {"current_account_id": account_id})
    for item in raw.get("pots", []):
        if isinstance(item, dict) and item.get("id") == pot_id:
            pot = shape_pot(item)
            if pot["deleted"]:
                raise MonzoError(f"pot '{pot_id}' is deleted")
            return pot
    raise MonzoError(f"no pot '{pot_id}' on account {account_id}; check pots first")


# --------------------------------------------------------------------------- #
# Pot deposit / withdraw (PUT form)
# --------------------------------------------------------------------------- #


def _pot_move(
    client: MonzoClient,
    *,
    direction: str,
    pot_id: str,
    amount_minor: int,
    account_id: str | None,
    dedupe_id: str | None,
    confirm: bool,
) -> dict[str, Any]:
    verb = "pot_deposit" if direction == "deposit" else "pot_withdraw"
    pot_id = _text(pot_id, "pot_id")
    amount = _positive_int(amount_minor, "amount_minor")
    aid = service.resolve_account(client, account_id)
    pot = _find_pot(client, aid, pot_id)
    currency = pot["currency"]
    dedupe = _text(dedupe_id, "dedupe_id") if dedupe_id else uuid.uuid4().hex
    account_field = "source_account_id" if direction == "deposit" else "destination_account_id"
    form = {account_field: aid, "amount": str(amount), "dedupe_id": dedupe}
    path = f"/pots/{pot_id}/{direction}"
    payload: dict[str, Any] = {
        "pot_id": pot_id,
        "pot_name": pot["name"],
        "account_id": aid,
        "direction": direction,
        "amount_minor": amount,
        "amount_formatted": format_minor(amount, currency),
        "currency": currency,
        "pot_balance_before_minor": pot["balance_minor"],
        "pot_balance_before_formatted": pot["balance_formatted"],
        "dedupe_id": dedupe,
        "request": {"method": "PUT", "path": path, "form": form},
    }
    note = None
    if direction == "withdraw":
        note = "Pots with added security cannot be withdrawn via the API; Monzo will refuse."

    def apply() -> dict[str, Any]:
        client.put_form(path, form)
        after = _find_pot(client, aid, pot_id)
        return {
            "pot": after,
            "moved": {
                "direction": direction,
                "amount_minor": amount,
                "amount_formatted": format_minor(amount, currency),
                "dedupe_id": dedupe,
            },
        }

    return write_gate.run(verb, payload, confirm=confirm, apply=apply, note=note)


def pot_deposit(
    client: MonzoClient,
    pot_id: str,
    amount_minor: int,
    source_account_id: str | None = None,
    dedupe_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    return _pot_move(
        client,
        direction="deposit",
        pot_id=pot_id,
        amount_minor=amount_minor,
        account_id=source_account_id,
        dedupe_id=dedupe_id,
        confirm=confirm,
    )


def pot_withdraw(
    client: MonzoClient,
    pot_id: str,
    amount_minor: int,
    destination_account_id: str | None = None,
    dedupe_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    return _pot_move(
        client,
        direction="withdraw",
        pot_id=pot_id,
        amount_minor=amount_minor,
        account_id=destination_account_id,
        dedupe_id=dedupe_id,
        confirm=confirm,
    )


# --------------------------------------------------------------------------- #
# Annotate a transaction (PATCH form)
# --------------------------------------------------------------------------- #


def annotate_transaction(
    client: MonzoClient,
    transaction_id: str,
    metadata: Mapping[str, str],
    confirm: bool = False,
) -> dict[str, Any]:
    tx_id = _text(transaction_id, "transaction_id")
    if not isinstance(metadata, Mapping) or not metadata:
        raise ValueError("metadata must be a non-empty object of string keys to string values")
    form: dict[str, str] = {}
    for key, value in metadata.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("metadata keys must be non-empty strings")
        if not isinstance(value, str):
            raise ValueError(
                f"metadata[{key}] must be a string; use an empty string '' to delete a key"
            )
        form[f"metadata[{key}]"] = value
    payload: dict[str, Any] = {
        "transaction_id": tx_id,
        "metadata": dict(metadata),
        "request": {
            "method": "PATCH",
            "path": f"/transactions/{tx_id}",
            "form": form,
        },
    }
    note = None
    if "notes" in metadata:
        note = 'Setting metadata["notes"] updates the transaction\'s top-level notes property.'

    def apply() -> dict[str, Any]:
        client.patch_form(f"/transactions/{tx_id}", form)
        raw = client.get(f"/transactions/{tx_id}", {"expand[]": "merchant"})
        body = raw.get("transaction", raw)
        return {"transaction": shape_transaction(body if isinstance(body, dict) else {})}

    return write_gate.run("annotate_transaction", payload, confirm=confirm, apply=apply, note=note)


# --------------------------------------------------------------------------- #
# Feed item (POST form)
# --------------------------------------------------------------------------- #


def create_feed_item(
    client: MonzoClient,
    title: str,
    image_url: str,
    body: str | None = None,
    url: str | None = None,
    account_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    title = _text(title, "title")
    image_url = _text(image_url, "image_url")
    if body is not None and not isinstance(body, str):
        raise ValueError("body must be a string when given")
    if url is not None:
        url = _text(url, "url")
    aid = service.resolve_account(client, account_id)
    form: dict[str, str] = {
        "account_id": aid,
        "type": "basic",
        "params[title]": title,
        "params[image_url]": image_url,
    }
    if body:
        form["params[body]"] = body
    if url:
        form["url"] = url
    payload: dict[str, Any] = {
        "account_id": aid,
        "title": title,
        "body": body or "",
        "image_url": image_url,
        "url": url,
        "request": {"method": "POST", "path": "/feed", "form": form},
    }

    def apply() -> dict[str, Any]:
        client.post_form("/feed", form)
        return {"created": True, "account_id": aid, "title": title}

    return write_gate.run("create_feed_item", payload, confirm=confirm, apply=apply)


# --------------------------------------------------------------------------- #
# Webhooks (GET list; POST register; DELETE)
# --------------------------------------------------------------------------- #


def webhooks_list(client: MonzoClient, account_id: str | None = None) -> dict[str, Any]:
    aid = service.resolve_account(client, account_id)
    raw = client.get("/webhooks", {"account_id": aid})
    hooks = [shape_webhook(w) for w in raw.get("webhooks", []) if isinstance(w, dict)]
    return {"account_id": aid, "count": len(hooks), "webhooks": hooks}


def register_webhook(
    client: MonzoClient,
    url: str,
    account_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    url = _text(url, "url")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must be an http(s) URL")
    aid = service.resolve_account(client, account_id)
    form = {"account_id": aid, "url": url}
    payload: dict[str, Any] = {
        "account_id": aid,
        "url": url,
        "request": {"method": "POST", "path": "/webhooks", "form": form},
    }
    note = "Monzo will POST every transaction.created event on this account to that URL."

    def apply() -> dict[str, Any]:
        response = client.post_form("/webhooks", form)
        hook = response.get("webhook") if isinstance(response.get("webhook"), dict) else {}
        listed = webhooks_list(client, aid)["webhooks"]
        found = next((h for h in listed if h["id"] == hook.get("id")), None)
        return {"webhook": found or shape_webhook(hook or {})}

    return write_gate.run("register_webhook", payload, confirm=confirm, apply=apply, note=note)


def delete_webhook(
    client: MonzoClient,
    webhook_id: str,
    account_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    wid = _text(webhook_id, "webhook_id")
    payload: dict[str, Any] = {
        "webhook_id": wid,
        "request": {"method": "DELETE", "path": f"/webhooks/{wid}"},
    }

    def apply() -> dict[str, Any]:
        client.delete(f"/webhooks/{wid}")
        out: dict[str, Any] = {"deleted": True, "webhook_id": wid}
        if account_id:
            remaining = webhooks_list(client, account_id)["webhooks"]
            out["still_listed"] = any(h["id"] == wid for h in remaining)
        return out

    return write_gate.run("delete_webhook", payload, confirm=confirm, apply=apply)


# --------------------------------------------------------------------------- #
# Receipts (PUT JSON; GET; DELETE)
# --------------------------------------------------------------------------- #


def receipt_get(client: MonzoClient, external_id: str) -> dict[str, Any]:
    eid = _text(external_id, "external_id")
    raw = client.get("/transaction-receipts", {"external_id": eid})
    receipt = raw.get("receipt", raw)
    return {"receipt": receipt if isinstance(receipt, dict) else {}}


def create_receipt(
    client: MonzoClient,
    transaction_id: str,
    external_id: str,
    total_minor: int,
    currency: str,
    items: list[dict[str, Any]],
    taxes: list[dict[str, Any]] | None = None,
    payments: list[dict[str, Any]] | None = None,
    merchant: dict[str, Any] | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    tx_id = _text(transaction_id, "transaction_id")
    eid = _text(external_id, "external_id")
    total = _positive_int(total_minor, "total_minor")
    currency = _text(currency, "currency").upper()
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a non-empty list of receipt items")
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"items[{index}] must be an object")
        if not isinstance(item.get("description"), str) or not item["description"].strip():
            raise ValueError(f"items[{index}].description is required")
        if isinstance(item.get("amount"), bool) or not isinstance(item.get("amount"), int):
            raise ValueError(f"items[{index}].amount must be an integer in minor units")
    for name, value in (("taxes", taxes), ("payments", payments)):
        if value is not None and not isinstance(value, list):
            raise ValueError(f"{name} must be a list when given")
    if merchant is not None and not isinstance(merchant, dict):
        raise ValueError("merchant must be an object when given")

    body: dict[str, Any] = {
        "transaction_id": tx_id,
        "external_id": eid,
        "total": total,
        "currency": currency,
        "items": items,
    }
    if taxes is not None:
        body["taxes"] = taxes
    if payments is not None:
        body["payments"] = payments
    if merchant is not None:
        body["merchant"] = merchant
    payload = {
        **body,
        "total_minor": total,
        "total_formatted": format_minor(total, currency),
        "request": {
            "method": "PUT",
            "path": "/transaction-receipts",
            "json": body,
            "note": "external_id is an idempotency key: re-sending replaces the receipt",
        },
    }

    def apply() -> dict[str, Any]:
        client.put_json("/transaction-receipts", body)
        return {"receipt": receipt_get(client, eid)["receipt"]}

    return write_gate.run("create_receipt", payload, confirm=confirm, apply=apply)


def delete_receipt(client: MonzoClient, external_id: str, confirm: bool = False) -> dict[str, Any]:
    eid = _text(external_id, "external_id")
    payload: dict[str, Any] = {
        "external_id": eid,
        "request": {
            "method": "DELETE",
            "path": "/transaction-receipts",
            "params": {"external_id": eid},
        },
    }

    def apply() -> dict[str, Any]:
        client.delete("/transaction-receipts", {"external_id": eid})
        return {"deleted": True, "external_id": eid}

    return write_gate.run("delete_receipt", payload, confirm=confirm, apply=apply)


# --------------------------------------------------------------------------- #
# Attachments (upload to Monzo storage + register; deregister)
# --------------------------------------------------------------------------- #


def register_attachment(
    client: MonzoClient,
    transaction_id: str,
    file_url: str,
    file_type: str,
    confirm: bool = False,
) -> dict[str, Any]:
    tx_id = _text(transaction_id, "transaction_id")
    url = _text(file_url, "file_url")
    ft = _text(file_type, "file_type")
    if not url.startswith(("http://", "https://")):
        raise ValueError("file_url must be an http(s) URL")
    form = {"external_id": tx_id, "file_url": url, "file_type": ft}
    payload: dict[str, Any] = {
        "transaction_id": tx_id,
        "file_url": url,
        "file_type": ft,
        "request": {"method": "POST", "path": "/attachment/register", "form": form},
    }

    def apply() -> dict[str, Any]:
        response = client.post_form("/attachment/register", form)
        attachment = response.get("attachment")
        return {"attachment": shape_attachment(attachment if isinstance(attachment, dict) else {})}

    return write_gate.run("register_attachment", payload, confirm=confirm, apply=apply)


def deregister_attachment(
    client: MonzoClient, attachment_id: str, confirm: bool = False
) -> dict[str, Any]:
    aid = _text(attachment_id, "attachment_id")
    form = {"id": aid}
    payload: dict[str, Any] = {
        "attachment_id": aid,
        "request": {"method": "POST", "path": "/attachment/deregister", "form": form},
    }

    def apply() -> dict[str, Any]:
        client.post_form("/attachment/deregister", form)
        return {"deregistered": True, "attachment_id": aid}

    return write_gate.run("deregister_attachment", payload, confirm=confirm, apply=apply)


def attach_file(
    client: MonzoClient,
    file_path: str,
    transaction_id: str,
    file_type: str | None = None,
    confirm: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Upload a local receipt image/PDF to Monzo and register it on a transaction."""
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise ValueError(f"file not found: {path}")
    tx_id = _text(transaction_id, "transaction_id")
    mime = (file_type or mimetypes.guess_type(path.name)[0] or "").lower()
    if mime not in ALLOWED_ATTACHMENT_TYPES:
        raise ValueError(
            f"unsupported attachment type '{mime or 'unknown'}'; allowed: "
            + ", ".join(sorted(ALLOWED_ATTACHMENT_TYPES))
        )
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"file is empty: {path}")
    payload: dict[str, Any] = {
        "transaction_id": tx_id,
        "file_path": str(path),
        "file_name": path.name,
        "file_type": mime,
        "content_length": size,
        "steps": [
            "POST /attachment/upload (get file_url + upload_url)",
            "PUT the file bytes to upload_url",
            "POST /attachment/register on the transaction",
        ],
    }
    note = (
        "Uploads this local file to Monzo's storage and attaches it to the transaction; "
        "an agent should only pass a file the user chose."
    )

    def apply() -> dict[str, Any]:
        info = client.post_form(
            "/attachment/upload",
            {
                "file_name": path.name,
                "file_type": mime,
                "content_length": str(size),
            },
        )
        upload_url = info.get("upload_url")
        file_url = info.get("file_url")
        if not isinstance(upload_url, str) or not isinstance(file_url, str):
            raise MonzoError("Monzo's upload response had no upload_url/file_url")
        data = path.read_bytes()
        try:
            with httpx.Client(timeout=60.0, transport=transport) as http:
                upload = http.put(upload_url, content=data, headers={"Content-Type": mime})
        except httpx.HTTPError as exc:
            raise MonzoError(f"uploading the file to Monzo storage failed: {exc}") from exc
        if upload.status_code >= 400:
            raise MonzoError(
                f"upload to Monzo storage failed ({upload.status_code})",
                status=upload.status_code,
            )
        response = client.post_form(
            "/attachment/register",
            {"external_id": tx_id, "file_url": file_url, "file_type": mime},
        )
        attachment = response.get("attachment")
        return {
            "attachment": shape_attachment(attachment if isinstance(attachment, dict) else {}),
            "file_url": file_url,
        }

    return write_gate.run("attach_file", payload, confirm=confirm, apply=apply, note=note)
