"""Importing an account's history once from a Parqet export.

An import is a record for one account with the CSV pasted in. **Check** lists what would be
added, skipped and refused, and why; **Import** enters what would be added. A row is skipped
when it was imported before (its outside ID: a digest of the row) or the account already has a
transaction on that day of that kind with the same quantity and amount (entered by hand).
Amounts stay in the currency Parqet gives them in; the rate is the day's. A new security gets
its kind from Parqet's asset type and name, not "ETF" for all.
"""

import csv
import hashlib
import io
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from p42cloud.sdk import ActionResult, ActionRun, Client, Problem

from p42cloud_wealth.paging import every

KINDS = {
    "buy": "buy",
    "sell": "sell",
    "dividend": "dividend",
    "interest": "interest",
    "transferin": "transfer_in",
    "transferout": "transfer_out",
    "deposit": "deposit",
    "withdrawal": "withdrawal",
    "fee": "fee",
    "tax": "tax",
}
ABOUT_AN_INSTRUMENT = frozenset({"buy", "sell", "dividend", "transfer_in", "transfer_out"})
SHOWN = 40  # rows listed per heading in the result


class Refused(Exception):
    """The row can't be imported; the message says why."""


def _number(row: dict[str, str], name: str) -> Decimal | None:
    raw = (row.get(name) or "").strip().replace("'", "")
    if not raw:
        return None
    if "," in raw and "." in raw:
        raw = raw.replace(".", "") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
    try:
        return Decimal(raw.replace(",", "."))
    except InvalidOperation as error:
        raise Refused(f"{name} isn't a number ({raw})") from error


def _day(row: dict[str, str]) -> date:
    raw = (row.get("date") or "").strip()
    try:
        if len(raw) == 10 and raw[2] == "." and raw[5] == ".":  # noqa: PLR2004 - 31.12.2025
            return date(int(raw[6:]), int(raw[3:5]), int(raw[:2]))
        return date.fromisoformat((raw or (row.get("datetime") or ""))[:10])
    except ValueError as error:
        raise Refused(f"no date ({raw})") from error


def rows(text: str) -> list[dict[str, str]]:
    """The CSV's rows by lower-case column name; Parqet separates with semicolons."""
    text = text.lstrip("﻿").strip()
    first = text.splitlines()[0] if text else ""
    delimiter = ";" if first.count(";") >= first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    return [
        {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()} for row in reader
    ]


def outside_id(row: dict[str, str]) -> str:
    parts = [row.get(k, "") for k in ("datetime", "date", "type", "identifier", "shares", "amount")]
    return "parqet:" + hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class Line:
    """A row as a transaction, before its instrument is found."""

    number: int
    outside_id: str
    values: dict[str, Any]
    identifier: str = ""
    name: str = ""
    asset_type: str = ""
    ticker: str = ""

    @property
    def said(self) -> str:
        v = self.values
        what = f" {self.name or self.identifier}" if self.identifier else ""
        quantity = f" {v['quantity']}" if v.get("quantity") else ""
        return f"Row {self.number}: {v['date']} {v['kind']}{quantity}{what} {v.get('amount', '')}"


def _amount(kind: str, row: dict[str, str]) -> dict[str, Any]:
    """Quantity and amount as wealth keeps them: a buy or sale's amount without fee and tax."""
    shares, price, amount = _number(row, "shares"), _number(row, "price"), _number(row, "amount")
    values: dict[str, Any] = {}
    if kind in ABOUT_AN_INSTRUMENT and kind != "dividend":
        if not shares:
            raise Refused("no quantity")
        values["quantity"] = str(abs(shares))
    if kind in ("buy", "sell"):
        if price:
            values["amount"] = str(abs(shares or 0) * abs(price))
            return values
        if amount is None:
            raise Refused("no price or amount")
        # Parqet's amount: what was paid with the fee, or received after fee and tax.
        costs = (_number(row, "fee") or 0) + (_number(row, "tax") or 0)
        values["amount"] = str(abs(amount) - costs if kind == "buy" else abs(amount) + costs)
    elif kind in ("transfer_in", "transfer_out"):
        if amount:
            values["amount"] = str(abs(amount))
    elif amount is None:
        raise Refused("no amount")
    else:
        values["amount"] = str(abs(amount))
    return values


def line(number: int, row: dict[str, str]) -> Line:
    """One row as a transaction; Refused says why it can't be."""
    kind = KINDS.get((row.get("type") or "").strip().lower().replace("_", ""))
    if kind is None:
        raise Refused(f"the kind {row.get('type') or '(none)'} isn't imported")
    values: dict[str, Any] = {"kind": kind, "date": str(_day(row)), **_amount(kind, row)}
    currency = (row.get("currency") or "").strip().upper()
    if currency:
        values["currency"] = currency
    for name in ("fee", "tax"):
        found = _number(row, name)
        if found:
            values[name] = str(abs(found))
    if row.get("notes"):
        values["note"] = row["notes"][:2000]
    identifier = (row.get("identifier") or "").strip().upper()
    if kind in ABOUT_AN_INSTRUMENT and not identifier:
        raise Refused("no ISIN or symbol")
    return Line(
        number,
        outside_id(row),
        values,
        identifier if kind in ABOUT_AN_INSTRUMENT else "",
        (row.get("holdingname") or "").strip(),
        (row.get("assettype") or "").strip().lower(),
        (row.get("wkn") or "").strip().upper(),
    )


def _kind_of(found: Line) -> str:
    if found.asset_type == "crypto":
        return "crypto"
    name = found.name.upper()
    if "ETF" in name or "UCITS" in name:
        return "bond_etf" if "BOND" in name or "AGGREGATE" in name else "equity_etf"
    if found.asset_type in ("security", "stock", ""):
        return "stock" if " ETF" not in name else "equity_etf"
    return "other"


@dataclass
class Instruments:
    """Instruments by ISIN, and coins by ticker; a new one made when importing."""

    client: Client
    currency: str
    by_key: dict[str, str] = field(default_factory=dict[str, str])

    async def load(self) -> None:
        for row in await every(self.client, "wealth.instrument"):
            for key in (row.get("isin"), row.get("ticker")):
                if key:
                    self.by_key.setdefault(str(key).upper(), str(row["sys_id"]))

    def known(self, found: Line) -> str | None:
        return self.by_key.get(found.identifier)

    async def of(self, found: Line) -> str:
        known = self.known(found)
        if known:
            return known
        crypto = found.asset_type == "crypto"
        values: dict[str, Any] = {
            "name": found.name or found.identifier,
            "kind": _kind_of(found),
            "currency": found.values.get("currency") or self.currency,
        }
        if crypto:
            values["ticker"] = found.identifier
        else:
            values["isin"] = found.identifier
            if found.ticker and len(found.ticker) <= 20:  # noqa: PLR2004 - its length
                values["ticker"] = found.ticker
        made = await self.client.create("wealth.instrument", values)
        self.by_key[found.identifier] = str(made["sys_id"])
        return str(made["sys_id"])


def _same(tx: dict[str, Any], values: dict[str, Any]) -> bool:
    """Entered before by hand: the same day, kind, quantity and amount."""

    def amount(v: Any) -> Decimal:
        return Decimal(str(v)).quantize(Decimal("0.01")) if v not in (None, "") else Decimal(0)

    def quantity(v: Any) -> Decimal:
        return Decimal(str(v)).normalize() if v not in (None, "") else Decimal(0)

    return (
        str(tx["date"])[:10] == values["date"]
        and tx["kind"] == values["kind"]
        and quantity(tx.get("quantity")) == quantity(values.get("quantity"))
        and amount(tx.get("amount")) == amount(values.get("amount"))
    )


@dataclass
class Outcome:
    added: list[Line] = field(default_factory=list[Line])
    skipped: list[str] = field(default_factory=list[str])
    refused: list[str] = field(default_factory=list[str])

    def text(self, *, done: bool) -> str:
        parts: list[str] = []
        for heading, found in (
            ("Added" if done else "Would be added", [x.said for x in self.added]),
            ("Skipped", self.skipped),
            ("Refused", self.refused),
        ):
            if found:
                listed = "\n".join(f"- {x}" for x in found[:SHOWN])
                more = f"\n- … and {len(found) - SHOWN} more" if len(found) > SHOWN else ""
                parts.append(f"{heading} ({len(found)}):\n{listed}{more}")
        return "\n\n".join(parts) or "The CSV has no rows."


async def _plan(client: Client, record: dict[str, Any]) -> Outcome:
    existing = await every(
        client,
        "wealth.transaction",
        where={"field": "account", "op": "eq", "value": str(record["account"])},
    )
    ids = {str(t["outside_id"]) for t in existing if t.get("outside_id")}
    outcome = Outcome()
    seen: set[str] = set()
    for number, row in enumerate(rows(str(record.get("csv") or "")), start=2):
        try:
            found = line(number, row)
        except Refused as why:
            outcome.refused.append(f"Row {number}: {why}.")
            continue
        if found.outside_id in ids or found.outside_id in seen:
            outcome.skipped.append(f"{found.said}: imported before.")
            continue
        if any(_same(t, found.values) for t in existing):
            outcome.skipped.append(f"{found.said}: already entered.")
            continue
        seen.add(found.outside_id)
        outcome.added.append(found)
    return outcome


async def _save(client: Client, run: ActionRun, outcome: Outcome, state: str) -> None:
    current = await client.get("wealth.import", str(run.sys_id))
    await client.update(
        "wealth.import",
        str(run.sys_id),
        {
            "state": state,
            "added": len(outcome.added),
            "skipped": len(outcome.skipped),
            "refused": len(outcome.refused),
            "result": outcome.text(done=state == "imported"),
        },
        current["_etag"],
    )


async def check(run: ActionRun) -> ActionResult:
    client = Client(run.records)
    if run.record.get("state") == "imported":
        raise Problem(409, "imported", "This import is done; make a new one for another file.")
    outcome = await _plan(client, run.record)
    await _save(client, run, outcome, "checked")
    return ActionResult(
        message=f"{len(outcome.added)} would be added, {len(outcome.skipped)} skipped,"
        f" {len(outcome.refused)} refused: see Result."
    )


async def run_import(run: ActionRun) -> ActionResult:
    client = Client(run.records)
    if run.record.get("state") != "checked":
        raise Problem(409, "not_checked", "Check the import first.")
    account = await client.get("wealth.account", str(run.record["account"]))
    outcome = await _plan(client, run.record)
    instruments = Instruments(client, str(account["currency"]))
    await instruments.load()
    entered: list[Line] = []
    for found in outcome.added:
        values = {
            **found.values,
            "account": account["sys_id"],
            "origin": "parqet",
            "outside_id": found.outside_id,
        }
        if found.identifier:
            values["instrument"] = await instruments.of(found)
        try:
            await client.create("wealth.transaction", values)
        except Problem as problem:
            reason = "; ".join(e.message for e in problem.errors) or problem.title
            outcome.refused.append(f"{found.said}: {reason}")
            continue
        entered.append(found)
    outcome.added = entered
    await _save(client, run, outcome, "imported")
    return ActionResult(message=f"{len(entered)} added: see Transactions.")
