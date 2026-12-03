"""The wealth dashboard: figures and charts as source widgets (routes of the module, read as
the person, so only their own records), and list widgets where a list can add it up itself."""

import json
from bisect import bisect_right
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from p42cloud.sdk import Client, Problem, Route, RouteRequest, Widget

from p42cloud_wealth.book import ZERO, books, number
from p42cloud_wealth.hooks import currency_of, in_currency
from p42cloud_wealth.models import ACCOUNT_KINDS
from p42cloud_wealth.networth import month_end, net_worth
from p42cloud_wealth.paging import every

# Per account kept by statements: (date, value) of its valuations, (date, amount) paid in.
type _Statements = dict[str, tuple[list[tuple[date, Decimal]], list[tuple[date, Decimal]]]]


@dataclass
class View:
    client: Client
    person: Any
    today: date
    currency: str
    positions: list[dict[str, Any]]
    # Investments kept by statements (a pillar 3a): paid in, valued, and no holdings of their own.
    by_statement: list[dict[str, Any]]
    # Accounts something went into: what Holdings, Invested and Gain add up, as their list does.
    invested_in: list[dict[str, Any]]


def _by_statement(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        a
        for a in accounts
        if number(a["paid_in"]) > 0
        and a["other_value"] is not None
        and not number(a["positions_value"])
        and not a.get("closed")
    ]


# Only the person's own: records shared with them aren't their wealth.
MINE = {"field": "owner", "op": "eq", "value": "@me"}


def _open_on(today: date) -> dict[str, Any]:
    return {
        "or": [
            {"field": "closed", "op": "empty"},
            {"field": "closed", "op": "gt", "value": str(today)},
        ]
    }


def _invested_in(today: date) -> dict[str, Any]:
    return {"and": [MINE, {"field": "invested", "op": "gt", "value": 0}, _open_on(today)]}


def _accounts_link(where: dict[str, Any]) -> str:
    """The accounts list with this filter: its totals are the figure's."""
    return "/list/wealth.account?" + urlencode({"where": json.dumps(where)})


async def view(request: RouteRequest) -> View:
    client = Client.of(request)
    today = date.today()
    return View(
        client,
        request.person,
        today,
        await currency_of(client, request.person),
        await every(
            client,
            "wealth.position",
            where={"and": [MINE, {"field": "quantity", "op": "gt", "value": 0}]},
        ),
        _by_statement(await every(client, "wealth.account", where=MINE)),
        await every(client, "wealth.account", where=_invested_in(today)),
    )


def _held(v: View) -> list[dict[str, Any]]:
    return [p for p in v.positions if number(p["quantity"]) > 0]


def _priced(v: View) -> list[dict[str, Any]]:
    return [p for p in _held(v) if p["value_own"] is not None]


def _without_price(v: View) -> str:
    missing = len(_held(v)) - len(_priced(v))
    return f" · {missing} without a price" if missing else ""


def _counted(v: View) -> str:
    return f"{len(_held(v))} holding(s) in {len(v.invested_in)} account(s)"


def _value(v: View) -> Decimal:
    return sum((number(a["value"]) for a in v.invested_in), ZERO)


def _cost(v: View) -> Decimal:
    return sum((number(a["invested"]) for a in v.invested_in), ZERO)


# ---- figures ----


async def _net_worth(v: View) -> dict[str, Any]:
    worth = await net_worth(v.client, v.person, v.today)
    detail = f"Assets {worth.assets:,.2f} · debts {worth.liabilities:,.2f}"
    if worth.missing:
        detail += f" · no value yet: {', '.join(worth.missing[:3])}"
    counted = {
        "and": [MINE, {"field": "in_net_worth", "op": "eq", "value": True}, _open_on(v.today)]
    }
    return {
        "value": float(round(worth.net, 2)),
        "unit": worth.currency,
        "detail": detail,
        "link": _accounts_link(counted),
    }


async def _invested(v: View) -> dict[str, Any]:
    return {
        "value": float(round(_cost(v), 2)),
        "unit": v.currency,
        "detail": f"{_counted(v)}, at average cost or paid in",
        "link": _accounts_link(_invested_in(v.today)),
    }


async def _holdings_value(v: View) -> dict[str, Any]:
    return {
        "value": float(round(_value(v), 2)),
        "unit": v.currency,
        "detail": f"At the latest prices and statements{_without_price(v)}",
        "link": _accounts_link(_invested_in(v.today)),
    }


async def _gain(v: View) -> dict[str, Any]:
    if not v.invested_in:
        return {"text": "—", "detail": "Nothing invested yet."}
    value, cost = _value(v), _cost(v)
    gain = value - cost
    percent = f"{gain / cost * 100:+.2f} %" if cost else ""
    return {
        "value": float(round(gain, 2)),
        "unit": v.currency,
        "detail": f"{percent} not yet realised{_without_price(v)}".strip(),
        "tone": "good" if gain >= 0 else "bad",
        "link": _accounts_link(_invested_in(v.today)),
    }


async def _income(v: View) -> dict[str, Any]:
    every_position = await every(v.client, "wealth.position", where=MINE)
    income = sum((number(p["income"]) for p in every_position), ZERO)
    realised = sum((number(p["realised"]) for p in every_position), ZERO)
    return {
        "value": float(round(income, 2)),
        "unit": v.currency,
        "detail": f"Dividends, interest, rewards · realised gains {realised:,.2f}",
    }


# ---- charts ----


async def _by_kind(v: View) -> dict[str, Any]:
    worth = await net_worth(v.client, v.person, v.today)
    return {
        "subtitle": worth.currency,
        "points": [
            {"key": k, "label": ACCOUNT_KINDS.get(k, k), "value": float(round(x, 2))}
            for k, x in sorted(worth.by_kind.items(), key=lambda kv: -kv[1])
            if x
        ],
    }


def _month_ends(start: date, today: date) -> list[date]:
    found: list[date] = []
    day = month_end(start)
    while day < today:
        found.append(day)
        day = month_end(date(day.year + (day.month == 12), day.month % 12 + 1, 1))  # noqa: PLR2004
    return [*found, today]


async def _history(v: View) -> list[tuple[date, Decimal, Decimal]]:
    """Each month's end: what the holdings were worth and what they cost."""
    transactions = await every(
        v.client,
        "wealth.transaction",
        where={"and": [MINE, {"field": "position", "op": "not_empty"}]},
    )
    by_position: dict[str, list[dict[str, Any]]] = {}
    for tx in transactions:
        by_position.setdefault(str(tx["position"]), []).append(tx)
    positions = {str(p["sys_id"]): p for p in await every(v.client, "wealth.position", where=MINE)}
    prices: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
    for position in positions.values():
        key = str(position["instrument"])
        if key not in prices:
            found = await every(
                v.client,
                "wealth.price",
                where={"field": "instrument", "op": "eq", "value": key},
                sort=["date"],
            )
            prices[key] = ([str(p["date"])[:10] for p in found], found)
    statements = await _statements(v)
    starts = [date.fromisoformat(str(t["date"])[:10]) for t in transactions]
    starts += [rows[0][0] for rows, _ in statements.values() if rows]
    if not starts:
        return []
    points: list[tuple[date, Decimal, Decimal]] = []
    for day in _month_ends(min(starts), v.today):
        value, cost = _statements_at(statements, day)
        for key, txs in by_position.items():
            held = books(txs, until=day)
            if held.quantity <= 0 or key not in positions:
                continue
            days, rows = prices[str(positions[key]["instrument"])]
            at = bisect_right(days, str(day))
            if not at:
                continue  # no price yet then: left out of both, so they compare
            price = rows[at - 1]
            try:
                worth = await in_currency(
                    v.client,
                    held.quantity * number(price["price"]),
                    str(price["currency"]),
                    v.currency,
                    day,
                )
            except Problem:
                continue
            value += worth
            cost += held.cost
        points.append((day, value, cost))
    return points


async def _statements(v: View) -> _Statements:
    """Per account kept by statements: its valuations (date, value in my currency) and what
    was paid in (date, deposits positive, withdrawals negative)."""
    found: _Statements = {}
    for account in v.by_statement:
        key = str(account["sys_id"])
        values: list[tuple[date, Decimal]] = []
        for row in await every(
            v.client,
            "wealth.valuation",
            where={"field": "account", "op": "eq", "value": key},
            sort=["date"],
        ):
            day = date.fromisoformat(str(row["date"])[:10])
            try:
                own = await in_currency(
                    v.client, number(row["value"]), str(row["currency"]), v.currency, day
                )
            except Problem:
                continue
            values.append((day, own))
        paid = [
            (
                date.fromisoformat(str(t["date"])[:10]),
                number(t["amount_own"]) * (1 if t["kind"] == "deposit" else -1),
            )
            for t in await every(
                v.client,
                "wealth.transaction",
                where={
                    "and": [
                        {"field": "account", "op": "eq", "value": key},
                        {"field": "kind", "op": "in", "value": ["deposit", "withdrawal"]},
                    ]
                },
            )
        ]
        found[key] = (values, paid)
    return found


def _statements_at(statements: _Statements, day: date) -> tuple[Decimal, Decimal]:
    value = cost = ZERO
    for values, paid in statements.values():
        at = bisect_right([d for d, _ in values], day)
        if not at:
            continue  # no statement yet then: left out of both, so they compare
        value += values[at - 1][1]
        cost += sum((x for d, x in paid if d <= day), ZERO)
    return value, cost


def _label(day: date) -> str:
    return f"{day:%m.%Y}"


async def _value_over_time(v: View) -> dict[str, Any]:
    return {
        "subtitle": f"{v.currency}, at each month's end",
        "points": [
            {"label": _label(d), "value": float(round(x, 2))} for d, x, _ in await _history(v)
        ],
    }


async def _invested_over_time(v: View) -> dict[str, Any]:
    return {
        "subtitle": f"{v.currency}, at average cost",
        "points": [
            {"label": _label(d), "value": float(round(c, 2))} for d, _, c in await _history(v)
        ],
    }


async def _gain_over_time(v: View) -> dict[str, Any]:
    return {
        "subtitle": f"{v.currency}, not yet realised",
        "points": [
            {"label": _label(d), "value": float(round(x - c, 2))} for d, x, c in await _history(v)
        ],
    }


@dataclass(frozen=True)
class Shown:
    name: str
    title: str
    kind: str  # figure, or a chart: line, column, donut
    work: Callable[[View], Awaitable[dict[str, Any]]]
    icon: str | None = None
    accent: int = 1
    wide: bool = False


SHOWN = (
    Shown("net_worth", "Net worth", "figure", _net_worth, "account_balance", 1),
    Shown("holdings_value", "Holdings", "figure", _holdings_value, "account_balance_wallet", 3),
    Shown("invested", "Invested", "figure", _invested, "payments", 4),
    Shown("gain", "Gain / loss", "figure", _gain, "trending_up", 2),
    Shown("income", "Income", "figure", _income, "savings", 5),
    Shown("by_kind", "Assets by kind", "donut", _by_kind, accent=1),
    Shown("value_over_time", "Holdings over time", "line", _value_over_time, accent=3, wide=True),
    Shown(
        "invested_over_time", "Invested over time", "line", _invested_over_time, accent=4, wide=True
    ),
    Shown("gain_over_time", "Gain over time", "line", _gain_over_time, accent=2, wide=True),
)


def _route(shown: Shown) -> Route:
    async def handler(request: RouteRequest) -> dict[str, Any]:
        return await shown.work(await view(request))

    return Route("GET", f"/widget/{shown.name}", handler, f"Your {shown.title.lower()}.")


ROUTES = tuple(_route(s) for s in SHOWN)

WIDGETS = (
    *(
        Widget(
            s.name,
            s.title,
            "figure" if s.kind == "figure" else "chart",
            list="wealth.position",
            source=f"/widget/{s.name}",
            chart=None if s.kind == "figure" else s.kind,  # type: ignore[arg-type]
            dashboard="wealth",
            icon=s.icon,
            accent=s.accent,
            sizes=("wide", "large") if s.wide else ("s", "wide", "large"),
            size="wide" if s.wide else "s",
        )
        for s in SHOWN
    ),
    Widget(
        "net_worth_by_month",
        "Net worth by month",
        "chart",
        list="wealth.snapshot",
        measure="sum",
        field="net_worth",
        group="month",
        period="month",
        chart="line",
        dashboard="wealth",
        accent=1,
        sizes=("wide", "large"),
        size="wide",
    ),
    Widget(
        "holdings",
        "Holdings",
        "list",
        list="wealth.position",
        filter={"field": "quantity", "op": "gt", "value": 0},
        dashboard="wealth",
        icon="list",
        sizes=("wide", "large"),
        size="wide",
    ),
)
