"""The books of one position: what's held, what it cost, what was gained, from its transactions.

Weighted average cost, in date order, in the owner's currency: a buy blends its cost (amount and
fee) into the average; a sale keeps the average and books the difference to what it brought in
(amount less fee and tax) as realised gain; a transfer moves quantity with its share of the
cost. Dividends, interest and rewards are income (a reward also adds quantity, at its value).
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from p42cloud_wealth.models import UNITS

ZERO = Decimal(0)


def number(value: Any) -> Decimal:
    return ZERO if value is None or value == "" else Decimal(str(value))


@dataclass
class Book:
    quantity: Decimal = ZERO
    cost: Decimal = ZERO  # what's still held cost, in the owner's currency
    realised: Decimal = ZERO
    income: Decimal = ZERO
    problems: list[str] = field(default_factory=list[str])

    @property
    def average(self) -> Decimal | None:
        return self.cost / self.quantity if self.quantity > 0 else None

    def add(self, tx: dict[str, Any]) -> None:
        kind = str(tx["kind"])
        amount = number(tx.get("amount_own"))
        fee = number(tx.get("fee_own"))
        tax = number(tx.get("tax_own"))
        units = number(tx.get("units"))
        if kind in {"buy", "transfer_in"}:
            self.quantity += units
            self.cost += amount + fee
        elif kind == "reward":
            self.quantity += units
            self.cost += amount  # its value when received: what it's worth to the books
            self.income += amount
        elif kind in ("sell", "transfer_out"):
            asked = -units
            sold = min(asked, self.quantity)
            if asked > self.quantity:
                self.problems.append(
                    f"On {tx['date']}, more goes out ({asked}) than is held ({self.quantity})."
                )
            share = self.cost * sold / self.quantity if self.quantity > 0 else ZERO
            self.quantity -= sold
            self.cost -= share
            if kind == "sell" and asked > 0:
                # Only what was held counts: the rest is a mistake to fix, not a gain.
                self.realised += (amount - fee - tax) * sold / asked - share
        elif kind in ("dividend", "interest"):
            self.income += amount - tax
        if self.quantity == 0:
            self.cost = ZERO  # nothing held costs nothing; rounding stays behind otherwise


def _order(tx: dict[str, Any]) -> tuple[str, int, str]:
    # Same day: what comes in before what goes out, so a buy and its sale on one day work.
    goes_out = UNITS.get(str(tx["kind"]), 0) < 0
    return (str(tx["date"]), 1 if goes_out else 0, str(tx.get("created") or ""))


def books(transactions: list[dict[str, Any]], until: date | None = None) -> Book:
    """The books after the transactions (those up to `until` only, when given)."""
    found = Book()
    for tx in sorted(transactions, key=_order):
        if until is not None and date.fromisoformat(str(tx["date"])[:10]) > until:
            break
        found.add(tx)
    return found
