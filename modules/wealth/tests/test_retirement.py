"""Retirement plans: a year by year projection, with actual balances from accounts or by hand."""

from datetime import date
from decimal import Decimal
from typing import Any

from p42cloud.sdk import Client
from p42cloud.sdk.testing import CallRoute

from p42cloud_wealth.retirement import project
from tests.helpers import Acting, account, saver

TODAY = date(2026, 6, 30)


def test_contributions_go_in_at_the_start_of_the_year_and_payouts_come_out() -> None:
    plan = {
        "start_year": 2024,
        "start_amount": "100000",
        "contribution": "10000",
        "rate": "5",
        "target_year": 2026,
        "payout_from": 2027,
        "payout": "20000",
        "horizon": 2,
        "inflation": "2",
    }
    years = project(plan, {2025: {"contribution": "0", "rate": "0"}}, {}, TODAY)
    assert [y.year for y in years] == [2024, 2025, 2026, 2027, 2028]
    first, second, third, fourth = years[:4]
    assert (first.paid, first.growth, first.closing) == (10000, 5500, 115500)
    assert (second.paid, second.growth, second.closing) == (0, 0, 115500)
    assert third.closing == (Decimal(115500) + 10000) * Decimal("1.05")
    assert fourth.payout and fourth.paid == -20000
    assert fourth.real == fourth.closing / Decimal("1.02")  # a year ahead, in today's money


def test_an_actual_balance_is_where_the_next_year_starts() -> None:
    plan = {"start_year": 2024, "start_amount": "0", "contribution": "1000", "rate": "0"}
    years = project(plan, {2024: {"actual_by_hand": "5000"}}, {}, TODAY)
    assert years[0].actual == 5000 and years[1].opening == 5000


async def _years(client: Client, plan: dict[str, Any]) -> dict[int, dict[str, Any]]:
    found = await client.list(
        "wealth.retirement_year",
        where={"field": "plan", "op": "eq", "value": plan["sys_id"]},
        limit=200,
    )
    return {int(r["year"]): r for r in found["records"]}


async def test_a_plan_works_out_its_years_and_takes_a_years_own_figures(
    as_system: Acting, as_person: Acting, call_route: CallRoute
) -> None:
    sam = await saver(as_system)
    now = date.today().year
    async with as_person(sam) as client:
        plan = await client.create(
            "wealth.retirement_plan",
            {
                "name": "Retirement",
                "start_year": now - 2,
                "start_amount": "10000",
                "contribution": "1000",
                "rate": "0",
                "target_amount": "100000",
                "target_year": now + 3,
                "horizon": 1,
            },
        )
        years = await _years(client, plan)
        assert sorted(years) == list(range(now - 2, now + 5))
        assert plan["currency"] == "CHF"  # the person's currency
        last_year = years[now - 1]
        await client.update(
            "wealth.retirement_year",
            last_year["sys_id"],
            {"actual_by_hand": "50000", "note": "Statement"},
            last_year["_etag"],
        )
        years = await _years(client, plan)
        plan = await client.get("wealth.retirement_plan", plan["sys_id"])
    assert Decimal(years[now - 1]["actual"]) == 50000
    assert Decimal(years[now]["opening"]) == 50000
    assert Decimal(plan["balance_now"]) == 51000
    assert Decimal(plan["at_target"]) == 54000
    assert Decimal(plan["gap"]) == 46000
    chart = await call_route(sam, "GET", "/wealth/widget/retirement")
    assert chart["series"] == ["Projected", "Actual"]
    shown = {p["label"]: p for p in chart["points"]}
    assert shown[str(now - 1)]["value2"] == 50000 and shown[str(now)]["value2"] is None


async def test_the_plans_accounts_give_the_actual_balance(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    now = date.today().year
    third = await account(as_person, sam, name="3a", kind="pillar3a")
    async with as_person(sam) as client:
        await client.create(
            "wealth.valuation",
            {"account": third["sys_id"], "date": f"{now - 1}-12-31", "value": "42000"},
        )
        plan = await client.create(
            "wealth.retirement_plan",
            {
                "name": "3a",
                "start_year": now - 1,
                "contribution": "7000",
                "rate": "2",
                "pillar3a": third["sys_id"],
            },
        )
        years = await _years(client, plan)
    assert Decimal(years[now - 1]["actual"]) == 42000
    assert Decimal(years[now]["opening"]) == 42000
