"""Planning retirement: a plan, and a row per year worked out from it.

Each year the contribution goes in at its start (from the payout year on, the payout comes out
instead), and the balance grows by the year's rate. A year can have its own contribution and
rate. What the plan's accounts were worth at the year's end (their newest valuations and
holdings then) is the year's actual balance, or what was entered by hand when the plan has no
accounts; the next year starts from the actual balance where there is one. Future years are
also shown in today's money, with the plan's inflation rate.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from p42cloud.sdk import Change, Client, JobRun, Route, RouteRequest, TableHook, Widget

from p42cloud_wealth.book import ZERO, number
from p42cloud_wealth.hooks import currency_of
from p42cloud_wealth.networth import account_values
from p42cloud_wealth.paging import every

LINKED = ("pension", "pillar3a", "securities")
OVERRIDES = frozenset({"contribution", "rate", "actual_by_hand", "note"})
_working: ContextVar[bool] = ContextVar("wealth_retirement_working", default=False)


@contextmanager
def _at_work():
    token = _working.set(True)
    try:
        yield
    finally:
        _working.reset(token)


def _decimal(value: Any) -> Decimal | None:
    return None if value is None or value == "" else Decimal(str(value))


@dataclass(frozen=True)
class Year:
    year: int
    opening: Decimal
    paid: Decimal
    growth: Decimal
    closing: Decimal
    actual: Decimal | None
    real: Decimal
    payout: bool


def project(
    plan: dict[str, Any],
    overrides: dict[int, dict[str, Any]],
    actuals: dict[int, Decimal],
    today: date,
) -> list[Year]:
    start = int(plan["start_year"])
    target = int(plan.get("target_year") or today.year)
    end = max(target, today.year) + int(plan.get("horizon") or 12)
    payout_from = int(plan["payout_from"]) if plan.get("payout_from") else None
    inflation = (_decimal(plan.get("inflation")) or ZERO) / 100
    balance = _decimal(plan.get("start_amount")) or ZERO
    found: list[Year] = []
    for year in range(start, end + 1):
        own = overrides.get(year, {})
        payout = payout_from is not None and year >= payout_from
        paid = _decimal(own.get("contribution"))
        if paid is None:
            paid = (
                -(_decimal(plan.get("payout")) or ZERO)
                if payout
                else (_decimal(plan.get("contribution")) or ZERO)
            )
        rate = _decimal(own.get("rate"))
        rate = (_decimal(plan.get("rate")) or ZERO) if rate is None else rate
        opening = balance
        growth = (opening + paid) * rate / 100
        closing = opening + paid + growth
        actual = actuals.get(year)
        if actual is None:
            actual = _decimal(own.get("actual_by_hand"))
        balance = actual if actual is not None else closing
        ahead = year - today.year
        real = closing / ((1 + inflation) ** ahead) if inflation and ahead > 0 else closing
        found.append(Year(year, opening, paid, growth, closing, actual, real, payout))
    return found


def _cents(value: Decimal | None) -> str | None:
    return None if value is None else str(value.quantize(Decimal("0.01")))


async def _actuals(
    client: Client, plan: dict[str, Any], years: range, today: date
) -> dict[int, Decimal]:
    accounts = [plan[k] for k in LINKED if plan.get(k)]
    if not accounts:
        return {}
    days = [min(date(y, 12, 31), today) for y in years if y <= today.year]
    values = await account_values(client, plan["owner"], accounts, days)
    return {d.year: v for d, v in values.items() if v}


async def work_out(client: Client, plan_id: Any, today: date | None = None) -> None:
    """Brings the plan's year rows and figures up to date."""
    today = today or date.today()
    plan = await client.get("wealth.retirement_plan", str(plan_id))
    rows = {
        int(r["year"]): r
        for r in await every(
            client,
            "wealth.retirement_year",
            where={"field": "plan", "op": "eq", "value": str(plan_id)},
        )
    }
    start = int(plan["start_year"])
    actuals = await _actuals(client, plan, range(start, today.year + 1), today)
    years = project(plan, rows, actuals, today)
    with _at_work():
        for y in years:
            worked = {
                "currency": plan["currency"],
                "opening": _cents(y.opening),
                "paid": _cents(y.paid),
                "growth": _cents(y.growth),
                "closing": _cents(y.closing),
                "actual": _cents(y.actual),
                "real": _cents(y.real),
                "payout": y.payout,
            }
            row = rows.get(y.year)
            if row is None:
                await client.create(
                    "wealth.retirement_year",
                    {"owner": plan["owner"], "plan": plan["sys_id"], "year": y.year, **worked},
                )
            elif any(_differs(row.get(k), v) for k, v in worked.items()):
                await client.update("wealth.retirement_year", row["sys_id"], worked, row["_etag"])
        planned = {y.year for y in years}
        for year, row in rows.items():
            own = any(row.get(k) not in (None, "") for k in OVERRIDES)
            if year not in planned and not own:  # outside the plan now, and nothing entered
                await client.delete("wealth.retirement_year", row["sys_id"], row["_etag"])
        await _figures(client, plan, years, today)


def _differs(old: Any, new: Any) -> bool:
    if isinstance(new, bool) or new is None or old is None:
        return old != new
    try:
        return number(old) != number(new)
    except ArithmeticError:
        return str(old) != str(new)  # not a number: the currency


async def _figures(client: Client, plan: dict[str, Any], years: list[Year], today: date) -> None:
    now = next((y for y in years if y.year == today.year), None)
    target_year = int(plan.get("target_year") or 0)
    at_target = next((y for y in years if y.year == target_year), None)
    target = _decimal(plan.get("target_amount"))
    figures = {
        "balance_now": _cents(None if now is None else (now.actual or now.closing)),
        "at_target": _cents(None if at_target is None else at_target.closing),
        "gap": _cents(
            None
            if target is None or at_target is None
            else max(ZERO, target - (at_target.actual or at_target.closing))
        ),
    }
    current = await client.get("wealth.retirement_plan", plan["sys_id"])
    if any(_differs(current.get(k), v) for k, v in figures.items()):
        with _at_work():
            await client.update("wealth.retirement_plan", plan["sys_id"], figures, current["_etag"])


# ---- hooks ----


async def check_plan(change: Change) -> None:
    if _working.get():
        return
    if change.operation == "create":
        change.values["owner"] = change.person
        if not change.values.get("currency"):
            change.values["currency"] = await currency_of(Client.of(change), change.person)
    for field in ("balance_now", "at_target", "gap"):
        change.values.pop(field, None)
    client = Client.of(change)
    for field in LINKED:
        if change.values.get(field):
            await client.get("wealth.account", str(change.values[field]))  # one of theirs


async def after_plan(change: Change) -> None:
    if _working.get() or change.operation not in ("create", "write"):
        return
    await work_out(Client.of(change), change.sys_id)


async def check_year(change: Change) -> None:
    if _working.get():
        return
    if change.operation in ("delete", "restore"):
        current = await Client.of(change).get("wealth.retirement_year", str(change.sys_id))
        change.values["plan"] = current["plan"]  # for the after hook
        return
    if change.operation == "create":
        plan = await Client.of(change).get("wealth.retirement_plan", str(change.values["plan"]))
        change.values["owner"] = plan["owner"]
    allowed: set[str] = set(OVERRIDES)
    if change.operation == "create":
        allowed |= {"plan", "year", "owner"}
    for field in list(change.values):
        if field not in allowed:
            change.values.pop(field)


async def after_year(change: Change) -> None:
    if _working.get() or change.operation not in ("create", "write", "delete", "restore"):
        return
    client = Client.of(change)
    plan = change.values.get("plan")
    if not plan:
        plan = (await client.get("wealth.retirement_year", str(change.sys_id)))["plan"]
    await work_out(client, plan)


HOOKS = (
    TableHook("wealth.retirement_plan", before=check_plan, after=after_plan),
    TableHook("wealth.retirement_year", before=check_year, after=after_year),
)


async def run(job: JobRun) -> str:
    """Every plan again: its accounts' values change."""
    client = Client(job.records)
    plans = await every(client, "wealth.retirement_plan")
    for plan in plans:
        await work_out(client, plan["sys_id"], job.now.date())
    return f"{len(plans)} retirement plan(s) worked out."


# ---- the chart ----


async def _chart(request: RouteRequest) -> dict[str, Any]:
    """The person's first plan by name: projected and actual balance per year."""
    client = Client.of(request)
    plans = await client.list(
        "wealth.retirement_plan",
        where={"field": "owner", "op": "eq", "value": "@me"},
        sort=["name"],
        limit=1,
    )
    if not plans["records"]:
        return {"subtitle": "No retirement plan yet", "points": []}
    plan = plans["records"][0]
    years = await every(
        client,
        "wealth.retirement_year",
        where={"field": "plan", "op": "eq", "value": str(plan["sys_id"])},
        sort=["year"],
    )
    target = ""
    if plan.get("target_amount") and plan.get("target_year"):
        target = f" · target {number(plan['target_amount']):,.0f} in {plan['target_year']}"
    return {
        "subtitle": f"{plan['name']}, {plan['currency']}{target}",
        "series": ["Projected", "Actual"],
        "points": [
            {
                "key": str(y["year"]),
                "label": str(y["year"]),
                "value": float(number(y["closing"])),
                "value2": None if y.get("actual") is None else float(number(y["actual"])),
            }
            for y in years
        ],
    }


ROUTE = Route("GET", "/widget/retirement", _chart, "Your retirement plan, year by year.")
WIDGET = Widget(
    "retirement",
    "Retirement plan",
    "chart",
    list="wealth.retirement_year",
    source="/widget/retirement",
    chart="line",
    dashboard="wealth",
    icon="beach_access",
    accent=6,
    sizes=("wide", "large"),
    size="wide",
)
