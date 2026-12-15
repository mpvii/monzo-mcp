"""Read operations over the Monzo API, shaped for an assistant.

Every function takes a ``MonzoClient`` and performs GET requests only. Account
selection: ``account_id`` is optional when the user has exactly one open
account; with several open accounts the error names every choice rather than
guessing.
"""

from __future__ import annotations

from typing import Any

from .client import MonzoClient, MonzoError
from .shape import (
    format_minor,
    normalise_time,
    shape_account,
    shape_pot,
    shape_transaction,
)

MAX_PAGE = 100
MAX_SPEND_PAGES = 20  # 2,000 transactions — a bound, not a silent loop


def _open_accounts(client: MonzoClient) -> list[dict[str, Any]]:
    raw = client.get("/accounts").get("accounts", [])
    return [account for account in raw if isinstance(account, dict) and not account.get("closed")]


def resolve_account(client: MonzoClient, account_id: str | None) -> str:
    """Return ``account_id`` or the only open account; refuse to guess."""
    if account_id and account_id.strip():
        return account_id.strip()
    accounts = _open_accounts(client)
    if len(accounts) == 1:
        return str(accounts[0]["id"])
    if not accounts:
        raise MonzoError("no open Monzo accounts were returned for this token")
    choices = ", ".join(
        f"{a.get('description') or a.get('type') or 'account'} ({a.get('id')})" for a in accounts
    )
    raise MonzoError(f"several open accounts — pass account_id; choices: {choices}")


def whoami(client: MonzoClient) -> dict[str, Any]:
    raw = client.get("/ping/whoami")
    return {
        "authenticated": bool(raw.get("authenticated", False)),
        "user_id": raw.get("user_id"),
        "client_id": raw.get("client_id"),
    }


def accounts(client: MonzoClient) -> dict[str, Any]:
    raw = client.get("/accounts").get("accounts", [])
    shaped = [shape_account(a) for a in raw if isinstance(a, dict)]
    open_ids = [a["id"] for a in shaped if not a["closed"]]
    return {
        "count": len(shaped),
        "default_account_id": open_ids[0] if len(open_ids) == 1 else None,
        "accounts": shaped,
    }


def balance(client: MonzoClient, account_id: str | None = None) -> dict[str, Any]:
    aid = resolve_account(client, account_id)
    raw = client.get("/balance", {"account_id": aid})
    currency = raw.get("currency") or "GBP"
    balance_minor = int(raw.get("balance") or 0)
    total_minor = int(raw.get("total_balance") or 0)
    spend_today_minor = int(raw.get("spend_today") or 0)
    return {
        "account_id": aid,
        "currency": currency,
        "balance_minor": balance_minor,
        "balance_formatted": format_minor(balance_minor, currency),
        "total_balance_minor": total_minor,
        "total_balance_formatted": format_minor(total_minor, currency),
        "spend_today_minor": spend_today_minor,
        "spend_today_formatted": format_minor(spend_today_minor, currency),
        "note": "total_balance includes pots; balance is the spending account alone",
    }


def transactions(
    client: MonzoClient,
    account_id: str | None = None,
    since: str | None = None,
    before: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    if not 1 <= int(limit) <= MAX_PAGE:
        raise ValueError(f"limit must be between 1 and {MAX_PAGE}")
    aid = resolve_account(client, account_id)
    params: dict[str, Any] = {
        "account_id": aid,
        "limit": int(limit),
        "expand[]": "merchant",
    }
    if since:
        params["since"] = normalise_time(since, allow_tx_id=True)
    if before:
        params["before"] = normalise_time(before)
    raw = client.get("/transactions", params)
    items = [t for t in raw.get("transactions", []) if isinstance(t, dict)]
    return {
        "account_id": aid,
        "count": len(items),
        "transactions": [shape_transaction(t) for t in items],
        "note": "amounts are minor units (pence for GBP); debits are negative",
    }


def transaction(client: MonzoClient, transaction_id: str) -> dict[str, Any]:
    tx_id = transaction_id.strip()
    if not tx_id:
        raise ValueError("transaction_id is required")
    raw = client.get(f"/transactions/{tx_id}", {"expand[]": "merchant"})
    body = raw.get("transaction", raw)
    if not isinstance(body, dict):
        raise MonzoError("Monzo returned an unexpected transaction payload")
    return shape_transaction(body)


def pots(
    client: MonzoClient,
    account_id: str | None = None,
    include_deleted: bool = False,
) -> dict[str, Any]:
    aid = resolve_account(client, account_id)
    raw = client.get("/pots", {"current_account_id": aid})
    items = [p for p in raw.get("pots", []) if isinstance(p, dict)]
    shaped = [shape_pot(p) for p in items]
    if not include_deleted:
        shaped = [p for p in shaped if not p["deleted"]]
    return {"account_id": aid, "count": len(shaped), "pots": shaped}


def _window_transactions(
    client: MonzoClient, account_id: str, since: str, before: str | None
) -> tuple[list[dict[str, Any]], bool]:
    """Every transaction in the window, paging back from ``before`` by timestamp."""
    collected: list[dict[str, Any]] = []
    cursor = before
    for _ in range(MAX_SPEND_PAGES):
        params: dict[str, Any] = {
            "account_id": account_id,
            "limit": MAX_PAGE,
            "since": since,
            "expand[]": "merchant",
        }
        if cursor:
            params["before"] = cursor
        batch = [
            t
            for t in client.get("/transactions", params).get("transactions", [])
            if isinstance(t, dict)
        ]
        collected.extend(batch)
        if len(batch) < MAX_PAGE:
            return collected, False
        oldest = batch[-1].get("created")
        if not oldest or oldest == cursor:
            return collected, True
        cursor = oldest
    return collected, True


def spending(
    client: MonzoClient,
    since: str,
    until: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Spend summary for a window: totals and per-category, declined excluded."""
    aid = resolve_account(client, account_id)
    since_iso = normalise_time(since)
    before_iso = normalise_time(until, end_of_day=True) if until else None
    items, truncated = _window_transactions(client, aid, since_iso, before_iso)

    currency = "GBP"
    for item in items:
        if item.get("currency"):
            currency = item["currency"]
            break

    spent = 0
    received = 0
    declined = 0
    by_category: dict[str, dict[str, int]] = {}
    for item in items:
        if item.get("decline_reason"):
            declined += 1
            continue
        amount = int(item.get("amount") or 0)
        if amount < 0:
            spent += -amount
            category = item.get("category") or "uncategorised"
            bucket = by_category.setdefault(category, {"spent_minor": 0, "count": 0})
            bucket["spent_minor"] += -amount
            bucket["count"] += 1
        elif amount > 0 and not item.get("is_load"):
            received += amount

    categories = [
        {
            "category": category,
            "spent_minor": bucket["spent_minor"],
            "spent_formatted": format_minor(bucket["spent_minor"], currency),
            "count": bucket["count"],
        }
        for category, bucket in sorted(
            by_category.items(), key=lambda kv: kv[1]["spent_minor"], reverse=True
        )
    ]
    return {
        "account_id": aid,
        "since": since_iso,
        "before": before_iso,
        "currency": currency,
        "transaction_count": len(items),
        "declined_count": declined,
        "spent_minor": spent,
        "spent_formatted": format_minor(spent, currency),
        "received_minor": received,
        "received_formatted": format_minor(received, currency),
        "net_minor": received - spent,
        "net_formatted": format_minor(received - spent, currency),
        "by_category": categories,
        "truncated": truncated,
        "note": (
            "spend counts negative, non-declined transactions; received excludes top-up "
            "loads (is_load); every amount is minor units in currency"
        ),
    }
