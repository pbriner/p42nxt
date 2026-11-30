"""The books of a position: weighted average cost, sales, transfers, income."""

from datetime import date
from decimal import Decimal
from typing import Any

from p42cloud_wealth.book import books


def tx(day: str, kind: str, units: str = "0", amount: str = "0", **more: str) -> dict[str, Any]:
    """A transaction as the books read it; `fee=` and `tax=` when there are any."""
    return {
        "date": day,
        "kind": kind,
        "units": units,
        "amount_own": amount,
        "fee_own": more.get("fee", "0"),
        "tax_own": more.get("tax", "0"),
    }


def test_buys_blend_into_the_average_and_a_sale_keeps_it() -> None:
    found = books(
        [
            tx("2026-01-05", "buy", "10", "1000", fee="5"),
            tx("2026-02-05", "buy", "10", "1200", fee="5"),
            tx("2026-03-05", "sell", "-5", "700", fee="5", tax="1"),
        ]
    )
    assert found.quantity == 15
    # 2210 for 20, so 110.50 each; 5 sold take 552.50 of the cost.
    assert found.cost == Decimal("1657.50")
    assert found.average == Decimal("110.50")
    assert found.realised == Decimal("700") - 5 - 1 - Decimal("552.50")


def test_a_transfer_moves_quantity_with_its_share_of_the_cost() -> None:
    found = books(
        [
            tx("2026-01-05", "buy", "2", "100"),
            tx("2026-01-06", "transfer_out", "-1"),
        ]
    )
    assert (found.quantity, found.cost, found.realised) == (1, 50, 0)


def test_income_and_rewards() -> None:
    found = books(
        [
            tx("2026-01-05", "buy", "1", "100"),
            tx("2026-02-05", "dividend", amount="3", tax="1"),
            tx("2026-03-05", "reward", "0.1", "12"),
        ]
    )
    assert found.income == 14
    assert found.quantity == Decimal("1.1")
    assert found.cost == 112


def test_same_day_a_buy_comes_before_its_sale_and_too_much_out_is_said() -> None:
    found = books(
        [
            tx("2026-01-05", "sell", "-1", "120"),
            tx("2026-01-05", "buy", "1", "100"),
            tx("2026-01-06", "sell", "-1", "90"),
        ]
    )
    assert found.quantity == 0 and found.cost == 0
    assert found.realised == 20
    assert found.problems and "more goes out" in found.problems[0]


def test_until_a_day() -> None:
    found = books(
        [tx("2026-01-05", "buy", "1", "100"), tx("2026-02-05", "buy", "1", "300")],
        until=date(2026, 1, 31),
    )
    assert (found.quantity, found.cost) == (1, 100)
