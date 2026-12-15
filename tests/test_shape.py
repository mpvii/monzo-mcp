from __future__ import annotations

import pytest

from monzo_mcp import shape


def test_money_is_rendered_from_minor_units() -> None:
    assert shape.format_minor(510, "GBP") == "£5.10"
    assert shape.format_minor(-510, "GBP") == "-£5.10"
    assert shape.format_minor(0, "GBP") == "£0.00"
    assert shape.format_minor(133700, "GBP") == "£1,337.00"
    assert shape.format_minor(1200, "EUR") == "€12.00"
    assert shape.format_minor(1050, "JPY") == "10.50 JPY"


def test_dates_are_read_as_utc_days() -> None:
    assert shape.normalise_time("2026-12-01") == "2026-12-01T00:00:00Z"
    assert shape.normalise_time("2026-12-01", end_of_day=True) == "2026-12-02T00:00:00Z"


def test_timestamps_are_normalised_to_utc() -> None:
    assert shape.normalise_time("2026-12-01T12:30:00+01:00") == "2026-12-01T11:30:00Z"
    assert shape.normalise_time("2026-12-01T12:30:00Z") == "2026-12-01T12:30:00Z"


def test_naive_timestamps_and_garbage_are_refused() -> None:
    with pytest.raises(ValueError, match="timezone"):
        shape.normalise_time("2026-12-01T12:30:00")
    with pytest.raises(ValueError, match="invalid"):
        shape.normalise_time("last tuesday")


def test_transaction_ids_pass_through_only_when_allowed() -> None:
    assert shape.normalise_time("tx_00008z", allow_tx_id=True) == "tx_00008z"
    with pytest.raises(ValueError):
        shape.normalise_time("tx_00008z")


def test_transaction_with_expanded_merchant() -> None:
    raw = {
        "id": "tx_1",
        "amount": -510,
        "currency": "GBP",
        "created": "2026-12-01T12:20:18Z",
        "settled": "",
        "description": "THE DE BEAUVOIR DELI",
        "category": "eating_out",
        "notes": "Salmon sandwich",
        "is_load": False,
        "merchant": {
            "id": "merch_1",
            "name": "The De Beauvoir Deli Co.",
            "category": "eating_out",
            "emoji": "🍞",
            "logo": "https://example.invalid/logo.jpg",
        },
    }
    out = shape.shape_transaction(raw)
    assert out["amount_minor"] == -510
    assert out["amount_formatted"] == "-£5.10"
    assert out["merchant"] == {
        "id": "merch_1",
        "name": "The De Beauvoir Deli Co.",
        "category": "eating_out",
        "emoji": "🍞",
        "online": None,
    }
    assert out["merchant_name"] == "The De Beauvoir Deli Co."
    assert out["settled"] is None
    assert out["decline_reason"] is None
    assert "logo" not in out["merchant"]


def test_transaction_with_merchant_id_only_and_decline() -> None:
    out = shape.shape_transaction(
        {
            "id": "tx_2",
            "amount": -300,
            "currency": "GBP",
            "description": "Card payment",
            "merchant": "merch_2",
            "decline_reason": "INSUFFICIENT_FUNDS",
        }
    )
    assert out["merchant"]["id"] == "merch_2"
    assert out["merchant_name"] == "Card payment"
    assert out["decline_reason"] == "INSUFFICIENT_FUNDS"


def test_pot_carries_minor_units_and_optional_goal() -> None:
    pot = {
        "id": "pot_1",
        "name": "Savings",
        "balance": 133700,
        "currency": "GBP",
        "created": "2026-11-09T12:30:53Z",
        "updated": "2026-11-09T12:30:53Z",
        "deleted": False,
        "style": "beach_ball",
    }
    out = shape.shape_pot(pot)
    assert out["balance_minor"] == 133700
    assert out["balance_formatted"] == "£1,337.00"
    assert "goal_amount_minor" not in out
    assert "style" not in out

    with_goal = shape.shape_pot({**pot, "goal_amount": 500000})
    assert with_goal["goal_amount_minor"] == 500000
    assert with_goal["goal_amount_formatted"] == "£5,000.00"


def test_account_drops_unneeded_fields() -> None:
    out = shape.shape_account(
        {
            "id": "acc_1",
            "description": "Personal",
            "type": "uk_retail",
            "currency": "GBP",
            "country_code": "GBR",
            "closed": False,
            "created": "2026-01-01T00:00:00Z",
            "owners": [{"user_id": "u"}],
        }
    )
    assert out == {
        "id": "acc_1",
        "description": "Personal",
        "type": "uk_retail",
        "currency": "GBP",
        "country_code": "GBR",
        "closed": False,
        "created": "2026-01-01T00:00:00Z",
    }
