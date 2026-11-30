"""Net worth: what the accounts that count are worth, less what's owed, in the owner's currency.
A snapshot per month keeps it over time: the daily job keeps this month's up to date, so the
month that ends keeps its last day's figure."""

import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from p42cloud.sdk import Client, JobRun

from p42cloud_wealth.book import ZERO, number
from p42cloud_wealth.hooks import currency_of
from p42cloud_wealth.paging import every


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


async def snapshot(client: Client, owner: Any, today: date) -> None:
    """This month's snapshot for the person, made or brought up to date."""
    worth = await net_worth(client, owner, today)
    month = month_end(today)
    values = {
        "owner": str(owner),
        "month": str(month),
        "currency": worth.currency,
        "assets": str(worth.assets),
        "liabilities": str(worth.liabilities),
        "net_worth": str(worth.net),
        "by_kind": {k: str(v) for k, v in sorted(worth.by_kind.items())},
    }
    found = await client.list(
        "wealth.snapshot",
        where={
            "and": [
                {"field": "owner", "op": "eq", "value": str(owner)},
                {"field": "month", "op": "eq", "value": str(month)},
            ]
        },
        limit=1,
    )
    if found["records"]:
        record = found["records"][0]
        await client.update("wealth.snapshot", str(record["sys_id"]), values, record["_etag"])
    else:
        await client.create("wealth.snapshot", values)


async def run(job: JobRun) -> str:
    client = Client(job.records)
    owners: set[str] = set()
    for table in ("wealth.account", "wealth.liability"):
        owners |= {str(r["owner"]) for r in await every(client, table)}
    for owner in sorted(owners):
        await snapshot(client, owner, job.now.date())
    return f"{len(owners)} person(s)' net worth recorded for {month_end(job.now.date()):%B %Y}."
