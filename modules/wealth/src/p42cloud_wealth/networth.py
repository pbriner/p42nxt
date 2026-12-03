"""Net worth: what the accounts that count are worth, less what's owed, in the owner's currency.
A snapshot per month keeps it over time: the daily job keeps this month's up to date, so the
month that ends keeps its last day's figure. Months before the first snapshot are worked out
once from the records (transactions, prices and valuations as they stood at the month's end);
a month already recorded is never changed."""

import calendar
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from p42cloud.sdk import Client, JobRun, Problem

from p42cloud_wealth.book import ZERO, books, number
from p42cloud_wealth.hooks import currency_of, in_currency
from p42cloud_wealth.paging import every

CENT = Decimal("0.01")


@dataclass
class NetWorth:
    currency: str
    assets: Decimal = ZERO
    liabilities: Decimal = ZERO
    by_kind: dict[str, Decimal] = field(default_factory=dict[str, Decimal])
    missing: list[str] = field(default_factory=list[str])  # accounts or debts without a value

    @property
    def net(self) -> Decimal:
        return self.assets - self.liabilities


def _mine(owner: Any) -> dict[str, Any] | None:
    return None if owner is None else {"field": "owner", "op": "eq", "value": str(owner)}


async def net_worth(client: Client, owner: Any, today: date) -> NetWorth:
    """For one person (a person reading it sees only their own records anyway)."""
    found = NetWorth(await currency_of(client, owner))
    for account in await every(client, "wealth.account", where=_mine(owner)):
        closed = account.get("closed")
        if not account["in_net_worth"] or (closed and str(closed)[:10] <= str(today)):
            continue
        value = number(account["value"])
        if account["positions_value"] is None and account["other_value"] is None:
            found.missing.append(str(account["name"]))
        found.assets += value
        kind = str(account["kind"])
        found.by_kind[kind] = found.by_kind.get(kind, ZERO) + value
    for debt in await every(client, "wealth.liability", where=_mine(owner)):
        if debt["balance_own"] is None:
            found.missing.append(str(debt["name"]))
        found.liabilities += number(debt["balance_own"])
    return found


def month_end(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def cents(value: Decimal) -> str:
    return str(value.quantize(CENT, ROUND_HALF_EVEN))


def _values(owner: Any, month: date, worth: NetWorth) -> dict[str, Any]:
    return {
        "owner": str(owner),
        "month": str(month),
        "currency": worth.currency,
        "assets": cents(worth.assets),
        "liabilities": cents(worth.liabilities),
        "net_worth": cents(worth.net),
        # Prices and rates carry more decimals; a snapshot keeps what the money fields keep.
        "by_kind": {k: cents(v) for k, v in sorted(worth.by_kind.items())},
    }


async def snapshot(client: Client, owner: Any, today: date) -> int:
    """This month's snapshot for the person, made or brought up to date, and the months before
    it that have none worked out. How many past months were filled in."""
    month = month_end(today)
    values = _values(owner, month, await net_worth(client, owner, today))
    mine = _mine(owner)
    recorded = {str(s["month"])[:10]: s for s in await every(client, "wealth.snapshot", where=mine)}
    record = recorded.get(str(month))
    if record:
        await client.update("wealth.snapshot", str(record["sys_id"]), values, record["_etag"])
    else:
        await client.create("wealth.snapshot", values)
    filled = 0
    for day, worth in (await history(client, owner, month)).items():
        if str(day) not in recorded:
            await client.create("wealth.snapshot", _values(owner, day, worth))
            filled += 1
    return filled


def _next_month_end(day: date) -> date:
    return month_end(date(day.year + (day.month == 12), day.month % 12 + 1, 1))  # noqa: PLR2004


def _newest(rows: list[dict[str, Any]], day: date) -> dict[str, Any] | None:
    """The newest of rows sorted by date that's on or before the day."""
    at = bisect_right([str(r["date"])[:10] for r in rows], str(day))
    return rows[at - 1] if at else None


@dataclass
class _Then:
    """A person's records, read once, valued at any month's end."""

    client: Client
    currency: str
    valuations: list[dict[str, Any]]
    positions: list[dict[str, Any]]
    by_position: dict[str, list[dict[str, Any]]]
    prices: dict[str, list[dict[str, Any]]]

    async def converted(self, amount: Decimal, source: str, day: date) -> Decimal:
        try:
            return await in_currency(self.client, amount, source, self.currency, day)
        except Problem:
            return ZERO  # no rate then: left out of that month

    async def valued(self, key: str, sys_id: Any, day: date) -> Decimal:
        """The newest valuation of the account or debt on or before the day."""
        mine = [v for v in self.valuations if str(v.get(key)) == str(sys_id)]
        newest = _newest(mine, day)
        if newest is None:
            return ZERO
        return await self.converted(number(newest["value"]), str(newest["currency"]), day)

    async def holdings(self, account: Any, day: date) -> Decimal:
        value = ZERO
        for position in self.positions:
            if str(position["account"]) != str(account):
                continue
            held = books(self.by_position.get(str(position["sys_id"]), []), until=day)
            price = _newest(self.prices[str(position["instrument"])], day)
            if held.quantity > 0 and price is not None:
                amount = held.quantity * number(price["price"])
                value += await self.converted(amount, str(price["currency"]), day)
        return value


def _counts(account: dict[str, Any], day: date) -> bool:
    opened, closed = account.get("opened"), account.get("closed")
    return bool(account["in_net_worth"]) and not (
        (opened and str(opened)[:10] > str(day)) or (closed and str(closed)[:10] <= str(day))
    )


async def _read(client: Client, owner: Any) -> _Then:
    mine = {"field": "owner", "op": "eq", "value": str(owner)}
    positions = await every(client, "wealth.position", where=mine)
    transactions = await every(
        client,
        "wealth.transaction",
        where={"and": [mine, {"field": "position", "op": "not_empty"}]},
    )
    by_position: dict[str, list[dict[str, Any]]] = {}
    for tx in transactions:
        by_position.setdefault(str(tx["position"]), []).append(tx)
    prices = {
        instrument: await every(
            client,
            "wealth.price",
            where={"field": "instrument", "op": "eq", "value": instrument},
            sort=["date"],
        )
        for instrument in {str(p["instrument"]) for p in positions}
    }
    return _Then(
        client,
        await currency_of(client, owner),
        await every(client, "wealth.valuation", where=mine, sort=["date"]),
        positions,
        by_position,
        prices,
    )


async def account_values(
    client: Client, owner: Any, accounts: list[Any], days: list[date]
) -> dict[date, Decimal]:
    """What these accounts of the person were worth together on each day, in their currency:
    holdings at that day's prices and the newest valuations then."""
    then = await _read(client, owner)
    found: dict[date, Decimal] = {}
    for day in days:
        value = ZERO
        for account in accounts:
            value += await then.holdings(account, day)
            value += await then.valued("account", account, day)
        found[day] = value
    return found


async def history(client: Client, owner: Any, before: date) -> dict[date, NetWorth]:
    """Net worth at each month's end from the person's first record to the month before
    `before`, from the records as they stood then. A holding without a price or an exchange
    rate on that day is left out, and so is a value without a rate."""
    then = await _read(client, owner)
    dates = [str(r["date"])[:10] for r in then.valuations]
    dates += [str(t["date"])[:10] for txs in then.by_position.values() for t in txs]
    if not dates:
        return {}
    mine = _mine(owner)
    accounts = await every(client, "wealth.account", where=mine)
    debts = await every(client, "wealth.liability", where=mine)
    found: dict[date, NetWorth] = {}
    day = month_end(date.fromisoformat(min(dates)))
    while day < before:
        worth = NetWorth(then.currency)
        for account in (a for a in accounts if _counts(a, day)):
            value = await then.holdings(account["sys_id"], day)
            value += await then.valued("account", account["sys_id"], day)
            worth.assets += value
            if value:
                kind = str(account["kind"])
                worth.by_kind[kind] = worth.by_kind.get(kind, ZERO) + value
        for debt in debts:
            worth.liabilities += await then.valued("liability", debt["sys_id"], day)
        found[day] = worth
        day = _next_month_end(day)
    return found


async def run(job: JobRun) -> str:
    client = Client(job.records)
    owners: set[str] = set()
    for table in ("wealth.account", "wealth.liability"):
        owners |= {str(r["owner"]) for r in await every(client, table)}
    filled = 0
    for owner in sorted(owners):
        filled += await snapshot(client, owner, job.now.date())
    said = f"{len(owners)} person(s)' net worth recorded for {month_end(job.now.date()):%B %Y}."
    return f"{said} {filled} earlier month(s) worked out." if filled else said
