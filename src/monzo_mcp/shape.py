"""Pure shaping helpers: Monzo minor units, timestamps and object shapes.

Rules:

- **Money is minor units.** Monzo returns 64-bit integers in the currency's
  minor unit (pence for GBP). Every money value is returned as
  ``<name>_minor`` plus a human ``<name>_formatted`` and the ISO currency —
  never a bare float. Debits are negative.
- **Times are RFC 3339 UTC.** A plain ``YYYY-MM-DD`` is accepted at the tool
  boundary and read as midnight UTC (or the next midnight for an exclusive
  ``until`` end), so "since 1 Dec" covers the whole of 1 Dec.
- **Shapes are curated.** These are the fields an assistant needs, not a dump
  of the API response; unknown extra fields are dropped so a Monzo change can
  never leak a surprise into a summary.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SYMBOLS = {"GBP": "£", "EUR": "€", "USD": "$"}


def format_minor(amount: int, currency: str) -> str:
    """Render minor units as money: ``-510`` GBP -> ``-£5.10``."""
    amount = int(amount)
    currency = currency or "GBP"
    sign = "-" if amount < 0 else ""
    whole, frac = divmod(abs(amount), 100)
    symbol = SYMBOLS.get(currency)
    if symbol:
        return f"{sign}{symbol}{whole:,}.{frac:02d}"
    return f"{sign}{whole:,}.{frac:02d} {currency}"


def normalise_time(
    value: str,
    *,
    end_of_day: bool = False,
    allow_tx_id: bool = False,
) -> str:
    """Normalise a tool-supplied time to RFC 3339 UTC (``...Z``).

    Accepts ``YYYY-MM-DD`` (midnight UTC; with ``end_of_day`` the following
    midnight, which is the exclusive end of that day), or an RFC 3339 timestamp
    with an explicit offset. ``allow_tx_id`` passes a Monzo ``tx_...`` cursor
    through untouched, for the ``since`` parameter of ``GET /transactions``.
    """
    text = value.strip()
    if not text:
        raise ValueError("a time value is required")
    if allow_tx_id and text.startswith("tx_"):
        return text
    if _DATE_ONLY.match(text):
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid date '{value}': {exc}") from exc
        if end_of_day:
            day = day + timedelta(days=1)
        return f"{day.isoformat()}T00:00:00Z"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"invalid time '{value}': use YYYY-MM-DD or an RFC 3339 timestamp like "
            "2026-12-01T00:00:00Z"
        ) from exc
    if parsed.tzinfo is None:
        raise ValueError(f"time '{value}' has no timezone; add an offset or 'Z'")
    utc = parsed.astimezone(UTC)
    if utc.microsecond:
        return utc.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".") + "Z"
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def shape_account(raw: dict) -> dict:
    return {
        "id": raw.get("id"),
        "description": raw.get("description"),
        "type": raw.get("type"),
        "currency": raw.get("currency"),
        "country_code": raw.get("country_code"),
        "closed": bool(raw.get("closed", False)),
        "created": raw.get("created"),
    }


def shape_merchant(raw: object) -> dict | None:
    """A compact merchant, whether Monzo expanded it or left only an id."""
    if isinstance(raw, dict):
        return {
            "id": raw.get("id"),
            "name": raw.get("name"),
            "category": raw.get("category"),
            "emoji": raw.get("emoji"),
            "online": raw.get("online"),
        }
    if isinstance(raw, str) and raw:
        return {"id": raw, "name": None, "category": None, "emoji": None, "online": None}
    return None


def shape_transaction(raw: dict) -> dict:
    amount = int(raw.get("amount") or 0)
    currency = raw.get("currency") or "GBP"
    merchant = shape_merchant(raw.get("merchant"))
    return {
        "id": raw.get("id"),
        "created": raw.get("created"),
        "settled": raw.get("settled") or None,
        "amount_minor": amount,
        "amount_formatted": format_minor(amount, currency),
        "currency": currency,
        "description": raw.get("description"),
        "merchant": merchant,
        "merchant_name": (merchant or {}).get("name") or raw.get("description"),
        "category": raw.get("category"),
        "notes": raw.get("notes") or "",
        "is_load": bool(raw.get("is_load", False)),
        "decline_reason": raw.get("decline_reason") or None,
    }


def shape_webhook(raw: dict) -> dict:
    return {
        "id": raw.get("id"),
        "account_id": raw.get("account_id"),
        "url": raw.get("url"),
    }


def shape_attachment(raw: dict) -> dict:
    return {
        "id": raw.get("id"),
        "user_id": raw.get("user_id"),
        "external_id": raw.get("external_id"),
        "file_url": raw.get("file_url"),
        "file_type": raw.get("file_type"),
        "created": raw.get("created"),
    }


def shape_pot(raw: dict) -> dict:
    balance = int(raw.get("balance") or 0)
    currency = raw.get("currency") or "GBP"
    out = {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "balance_minor": balance,
        "balance_formatted": format_minor(balance, currency),
        "currency": currency,
        "created": raw.get("created"),
        "updated": raw.get("updated"),
        "deleted": bool(raw.get("deleted", False)),
    }
    if raw.get("goal_amount") is not None:
        goal = int(raw["goal_amount"])
        out["goal_amount_minor"] = goal
        out["goal_amount_formatted"] = format_minor(goal, currency)
    return out
