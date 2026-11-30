"""The wealth dashboard: figures and charts as source widgets (routes of the module, read as
the person, so only their own records), and list widgets where a list can add it up itself."""

from bisect import bisect_right
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from p42cloud.sdk import Client, Problem, Route, RouteRequest, Widget

from p42cloud_wealth.book import ZERO, books, number
from p42cloud_wealth.hooks import currency_of, in_currency
from p42cloud_wealth.models import ACCOUNT_KINDS
from p42cloud_wealth.networth import month_end, net_worth
from p42cloud_wealth.paging import every


@dataclass
class View:
    client: Client
    person: Any
    today: date
    currency: str
    positions: list[dict[str, Any]]


async def view(request: RouteRequest) -> View:
    client = Client.of(request)
    return View(
        client,
        request.person,
        date.today(),
        await currency_of(client, request.person),
        await every(client, "wealth.position", where={"field": "quantity", "op": "gt", "value": 0}),
    )


def _held(v: View) -> list[dict[str, Any]]:
    return [p for p in v.positions if number(p["quantity"]) > 0]


def _priced(v: View) -> list[dict[str, Any]]:
    return [p for p in _held(v) if p["value_own"] is not None]


def _without_price(v: View) -> str:
    missing = len(_held(v)) - len(_priced(v))
    return f" · {missing} without a price" if missing else ""


# ---- figures ----


async def _net_worth(v: View) -> dict[str, Any]:
    worth = await net_worth(v.client, v.person, v.today)
    detail = f"Assets {worth.assets:,.2f} · debts {worth.liabilities:,.2f}"
    if worth.missing:
        detail += f" · no value yet: {', '.join(worth.missing[:3])}"
    return {"value": float(round(worth.net, 2)), "unit": worth.currency, "detail": detail}


async def _invested(v: View) -> dict[str, Any]:
    total = sum((number(p["cost_basis"]) for p in _held(v)), ZERO)
    return {
        "value": float(round(total, 2)),
        "unit": v.currency,
        "detail": f"{len(_held(v))} holding(s), at average cost",
    }


async def _holdings_value(v: View) -> dict[str, Any]:
    total = sum((number(p["value_own"]) for p in _priced(v)), ZERO)
    return {
        "value": float(round(total, 2)),
        "unit": v.currency,
        "detail": f"At the latest prices{_without_price(v)}",
    }


async def _gain(v: View) -> dict[str, Any]:
    priced = _priced(v)
    if not priced:
        return {"text": "—", "detail": "No priced holdings yet."}
    value = sum((number(p["value_own"]) for p in priced), ZERO)
    cost = sum((number(p["cost_basis"]) for p in priced), ZERO)
    gain = value - cost
    percent = f"{gain / cost * 100:+.2f} %" if cost else ""
    return {
        "value": float(round(gain, 2)),
        "unit": v.currency,
        "detail": f"{percent} not yet realised{_without_price(v)}".strip(),
        "tone": "good" if gain >= 0 else "bad",
    }


async def _income(v: View) -> dict[str, Any]:
    every_position = await every(v.client, "wealth.position")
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
        v.client, "wealth.transaction", where={"field": "position", "op": "not_empty"}
    )
    if not transactions:
        return []
    by_position: dict[str, list[dict[str, Any]]] = {}
    for tx in transactions:
        by_position.setdefault(str(tx["position"]), []).append(tx)
    positions = {str(p["sys_id"]): p for p in await every(v.client, "wealth.position")}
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
    start = min(date.fromisoformat(str(t["date"])[:10]) for t in transactions)
    points: list[tuple[date, Decimal, Decimal]] = []
    for day in _month_ends(start, v.today):
        value = cost = ZERO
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
