"""Accounts, transactions and positions as a person keeps them, and only they see them."""

import json
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from p42cloud.sdk import Problem
from p42cloud.sdk.testing import CallRoute, RunJob
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from p42cloud_wealth import drop_empty_positions, round_snapshots
from tests.helpers import Acting, account, get, instrument, price, saver, transaction


async def test_monthly_buys_make_a_position_at_average_cost(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    assert depot["currency"] == "CHF" and depot["reporting_currency"] == "CHF"
    vwrl = await instrument(as_person, sam, isin="ie00b3rbwm25", symbol="VWRL.SW")
    assert vwrl["isin"] == "IE00B3RBWM25"
    first = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-09-25",
        instrument=vwrl["sys_id"],
        quantity="4",
        amount="560",
        fee="5",
    )
    assert Decimal(first["price"]) == 140
    assert first["currency"] == "CHF" and Decimal(first["amount_own"]) == 560
    await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-10-25",
        instrument=vwrl["sys_id"],
        quantity="3",
        price="150",
        fee="5",
    )
    position = await get(as_person, sam, "wealth.position", first["position"])
    assert Decimal(position["quantity"]) == 7
    assert Decimal(position["cost_basis"]) == 560 + 5 + 450 + 5
    assert position["value_own"] is None and position["problem"] == "No price yet."
    await price(as_person, sam, vwrl["sys_id"], "2026-11-27", "146.30")
    # Entered by hand, a price values the person's positions at once.
    position = await get(as_person, sam, "wealth.position", first["position"])
    assert Decimal(position["value_own"]) == Decimal("1024.10")
    assert Decimal(position["gain"]) == Decimal("1024.10") - 1020
    depot = await get(as_person, sam, "wealth.account", depot["sys_id"])
    assert Decimal(depot["value"]) == Decimal("1024.10")


async def test_a_sale_books_a_realised_gain_and_deleting_undoes_it(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    etf = await instrument(as_person, sam)
    buy = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-01-05",
        instrument=etf["sys_id"],
        quantity="10",
        amount="1000",
    )
    sale = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="sell",
        date="2026-06-05",
        instrument=etf["sys_id"],
        quantity="4",
        amount="480",
        fee="2",
    )
    position = await get(as_person, sam, "wealth.position", buy["position"])
    assert (Decimal(position["quantity"]), Decimal(position["realised"])) == (6, 78)
    async with as_person(sam) as client:
        await client.delete("wealth.transaction", sale["sys_id"], sale["_etag"])
    position = await get(as_person, sam, "wealth.position", buy["position"])
    assert (Decimal(position["quantity"]), Decimal(position["realised"])) == (10, 0)


async def test_what_a_transaction_needs(as_system: Acting, as_person: Acting) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    etf = await instrument(as_person, sam)
    for wrong, field in (
        ({"kind": "buy", "quantity": "1", "amount": "10"}, "instrument"),
        ({"kind": "buy", "instrument": etf["sys_id"], "amount": "10"}, "quantity"),
        ({"kind": "buy", "instrument": etf["sys_id"], "quantity": "-1", "amount": "1"}, "quantity"),
        ({"kind": "deposit"}, "amount"),
    ):
        with pytest.raises(Problem) as refused:
            await transaction(as_person, sam, account=depot["sys_id"], date="2026-01-05", **wrong)
        assert refused.value.errors and refused.value.errors[0].field == field
    deposit = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="deposit",
        date="2026-01-05",
        amount="500",
        instrument=etf["sys_id"],
    )
    assert deposit["instrument"] is None and deposit["position"] is None


async def test_another_currency_uses_the_rate_of_the_day(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    async with as_system() as client:
        await client.create(
            "sys.exchange_rate",
            {"date": "2026-03-02", "currency": "USD", "base": "CHF", "rate": "0.8"},
        )
    kraken = await account(as_person, sam, name="Kraken", kind="crypto", currency="USD")
    btc = await instrument(as_person, sam, name="Bitcoin", kind="crypto", currency="USD")
    bought = await transaction(
        as_person,
        sam,
        account=kraken["sys_id"],
        kind="buy",
        date="2026-03-03",
        instrument=btc["sys_id"],
        quantity="0.01",
        amount="900",
        fee="2",
    )
    assert bought["currency"] == "USD"
    assert Decimal(bought["amount_own"]) == 720 and Decimal(bought["fee_own"]) == Decimal("1.6")
    with pytest.raises(Problem) as refused:
        await transaction(
            as_person,
            sam,
            account=kraken["sys_id"],
            kind="buy",
            date="2025-01-03",
            instrument=btc["sys_id"],
            quantity="0.01",
            amount="900",
        )
    assert refused.value.errors and refused.value.errors[0].field == "rate"
    given = await transaction(
        as_person,
        sam,
        account=kraken["sys_id"],
        kind="buy",
        date="2025-01-03",
        instrument=btc["sys_id"],
        quantity="0.01",
        amount="900",
        rate="0.9",
    )
    assert Decimal(given["amount_own"]) == 810


async def test_nobody_else_sees_it(as_system: Acting, as_person: Acting) -> None:
    sam, kim = await saver(as_system), await saver(as_system, "Kim")
    depot = await account(as_person, sam)
    etf = await instrument(as_person, sam)
    buy = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-01-05",
        instrument=etf["sys_id"],
        quantity="1",
        amount="100",
    )
    async with as_person(kim) as client:
        for table in ("wealth.account", "wealth.transaction", "wealth.position"):
            assert (await client.list(table))["records"] == []
        assert (
            await client.list(
                "wealth.instrument", where={"field": "sys_id", "op": "eq", "value": etf["sys_id"]}
            )
        )["records"]  # shared
        with pytest.raises(Problem):  # not into someone else's account
            await client.create(
                "wealth.transaction",
                {
                    "account": depot["sys_id"],
                    "kind": "deposit",
                    "date": "2026-01-05",
                    "amount": "1",
                },
            )
    assert buy["owner"] == sam


async def test_repeat_enters_the_monthly_buy_again(as_system: Acting, as_person: Acting) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    etf = await instrument(as_person, sam)
    buy = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-10-25",
        instrument=etf["sys_id"],
        quantity="3",
        amount="450",
        fee="5",
    )
    async with as_person(sam) as client:
        said = await client.action(
            "wealth.transaction",
            buy["sys_id"],
            "wealth.repeat",
            {"date": "2026-11-25", "quantity": "3.1"},
        )
        assert "2026-11-25" in str(said)
        again = (
            await client.list(
                "wealth.transaction", where={"field": "date", "op": "eq", "value": "2026-11-25"}
            )
        )["records"][0]
    assert (again["amount"], again["fee"], again["kind"]) == (buy["amount"], buy["fee"], "buy")
    assert Decimal(again["quantity"]) == Decimal("3.1")
    assert again["position"] == buy["position"]


async def test_net_worth_with_a_bank_account_and_a_mortgage(
    as_system: Acting, as_person: Acting, run_job: RunJob, call_route: CallRoute
) -> None:
    sam = await saver(as_system)
    bank = await account(as_person, sam, name="UBS", kind="bank")
    house = await account(as_person, sam, name="House", kind="real_estate")
    async with as_person(sam) as client:
        mortgage = await client.create(
            "wealth.liability", {"name": "Mortgage", "secured_by": house["sys_id"]}
        )
        for target, value in (
            (("account", bank["sys_id"]), "20000"),
            (("account", house["sys_id"]), "900000"),
            (("liability", mortgage["sys_id"]), "600000"),
        ):
            await client.create(
                "wealth.valuation", {target[0]: target[1], "date": "2026-11-01", "value": value}
            )
        with pytest.raises(Problem):
            await client.create("wealth.valuation", {"date": "2026-11-01", "value": "1"})
    found = await call_route(sam, "GET", "/wealth/widget/net_worth")
    assert found["value"] == 320000 and found["unit"] == "CHF"
    kinds = await call_route(sam, "GET", "/wealth/widget/by_kind")
    assert [p["key"] for p in kinds["points"]] == ["real_estate", "bank"]
    state, said = await run_job("wealth.snapshot")
    assert state == "succeeded", said
    async with as_person(sam) as client:
        snaps = (await client.list("wealth.snapshot", sort=["-month"]))["records"]
    assert Decimal(snaps[0]["net_worth"]) == 320000
    await run_job("wealth.snapshot")  # the same month: brought up to date, not doubled
    async with as_person(sam) as client:
        assert len((await client.list("wealth.snapshot"))["records"]) == len(snaps)


async def test_a_deleted_valuation_leaves_the_account_and_currency_stays(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    async with as_person(sam) as client:
        profile = await client.create("wealth.profile", {"currency": "EUR"})
    bank = await account(as_person, sam, name="Bank", kind="bank")
    assert bank["currency"] == "EUR" and bank["reporting_currency"] == "EUR"
    async with as_person(sam) as client:
        valued = await client.create(
            "wealth.valuation", {"account": bank["sys_id"], "date": "2026-11-01", "value": "100"}
        )
        assert Decimal((await client.get("wealth.account", bank["sys_id"]))["value"]) == 100
        await client.delete("wealth.valuation", valued["sys_id"], valued["_etag"])
        assert Decimal((await client.get("wealth.account", bank["sys_id"]))["value"]) == 0
        with pytest.raises(Problem) as refused:
            await client.update(
                "wealth.profile", profile["sys_id"], {"currency": "CHF"}, profile["_etag"]
            )
        assert refused.value.errors and refused.value.errors[0].field == "currency"


async def test_only_whoever_added_an_instrument_changes_it(
    as_system: Acting, as_person: Acting
) -> None:
    sam, kim = await saver(as_system), await saver(as_system, "Kim")
    etf = await instrument(as_person, sam)
    async with as_person(kim) as client:
        with pytest.raises(Problem):
            await client.update(
                "wealth.instrument", etf["sys_id"], {"currency": "USD"}, etf["_etag"]
            )
    async with as_person(sam) as client:
        changed = await client.update(
            "wealth.instrument", etf["sys_id"], {"ticker": "VWRL"}, etf["_etag"]
        )
    assert changed["ticker"] == "VWRL"


async def test_an_administrator_keeps_their_own_records(
    as_system: Acting, as_person: Acting
) -> None:
    # Even holding the bookkeeping role (given to Administrators by mistake), an
    # administrator is a person, not the module's jobs.
    ada = await saver(as_system, "Ada")
    async with as_system() as client:
        admins = "00000000-0000-7000-8000-000000000101"
        keeper = await client.list(
            "sys.role", where={"field": "name", "op": "eq", "value": "wealth.keeper"}
        )
        await client.create(
            "sys.group_role", {"group": admins, "role": keeper["records"][0]["sys_id"]}
        )
        await client.create("sys.membership", {"group": admins, "person": ada})
    depot = await account(as_person, ada)
    assert str(depot["owner"]) == ada
    etf = await instrument(as_person, ada)
    bought = await transaction(
        as_person,
        ada,
        account=depot["sys_id"],
        kind="buy",
        date="2026-10-25",
        instrument=etf["sys_id"],
        quantity="2",
        amount="300",
    )
    assert bought["origin"] == "manual" and str(bought["owner"]) == ada
    await price(as_person, ada, etf["sys_id"], "2026-11-27", "160")
    position = await get(as_person, ada, "wealth.position", bought["position"])
    assert Decimal(position["value"]) == 320


async def test_months_before_the_first_snapshot_are_worked_out_once(
    as_system: Acting, as_person: Acting, run_job: RunJob
) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    bank = await account(as_person, sam, name="Bank", kind="bank")
    etf = await instrument(as_person, sam)
    for day, quantity, amount in (("2026-06-10", "10", "1000"), ("2026-08-10", "5", "550")):
        await transaction(
            as_person,
            sam,
            account=depot["sys_id"],
            kind="buy",
            date=day,
            instrument=etf["sys_id"],
            quantity=quantity,
            amount=amount,
        )
    await price(as_person, sam, etf["sys_id"], "2026-06-30", "100")
    await price(as_person, sam, etf["sys_id"], "2026-07-31", "105")
    async with as_person(sam) as client:
        await client.create(
            "wealth.valuation", {"account": bank["sys_id"], "date": "2026-07-15", "value": "500"}
        )
        debt = await client.create("wealth.liability", {"name": "Loan"})
        await client.create(
            "wealth.valuation", {"liability": debt["sys_id"], "date": "2026-08-01", "value": "200"}
        )
    state, said = await run_job("wealth.snapshot")
    assert state == "succeeded" and "earlier month" in str(said), said

    async def months() -> dict[str, dict[str, object]]:
        async with as_person(sam) as client:
            found = (await client.list("wealth.snapshot", limit=100))["records"]
        return {str(s["month"])[:10]: s for s in found}

    found = await months()
    june, july, august = found["2026-06-30"], found["2026-07-31"], found["2026-08-31"]
    assert Decimal(str(june["assets"])) == 1000  # 10 at 100
    assert Decimal(str(july["assets"])) == 1550  # 10 at 105, and the bank
    assert Decimal(str(august["assets"])) == 2075 and Decimal(str(august["liabilities"])) == 200
    assert Decimal(str(august["net_worth"])) == 1875  # 15 at 105 (the newest), 500, less 200
    assert "2026-05-31" not in found

    # A month already recorded stays as it was.
    async with as_person(sam) as client:
        await client.create(
            "wealth.valuation", {"account": bank["sys_id"], "date": "2026-06-01", "value": "9"}
        )
    await run_job("wealth.snapshot")
    again = await months()
    assert len(again) == len(found) and again["2026-06-30"]["assets"] == june["assets"]


async def test_the_months_0_1_2_worked_out_are_rounded(
    as_system: Acting, p42_installation: Any
) -> None:
    sam = await saver(as_system)
    async with as_system() as client:
        made = await client.create(
            "wealth.snapshot",
            {
                "owner": sam,
                "month": "2025-03-31",
                "currency": "CHF",
                "assets": "129754.69",
                "liabilities": "0",
                "net_worth": "129754.69",
                "by_kind": {"crypto": "5.825", "securities": "129748.861861110000000000"},
            },
        )
    owner = create_async_engine(p42_installation.owner_database_url)
    try:
        async with owner.begin() as conn:
            await round_snapshots(conn)
    finally:
        await owner.dispose()
    async with as_system() as client:
        found = await client.get("wealth.snapshot", made["sys_id"])
    assert found["by_kind"] == {"crypto": "5.83", "securities": "129748.86"}


async def test_an_account_kept_by_valuations_shows_what_it_gained(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    pillar = await account(as_person, sam, name="3a", kind="pillar3a")
    bank = await account(as_person, sam, name="Bank", kind="bank")
    for year, amount in (("2024", "7056"), ("2025", "7258")):
        await transaction(
            as_person,
            sam,
            account=pillar["sys_id"],
            kind="deposit",
            date=f"{year}-12-31",
            amount=amount,
        )
    await transaction(
        as_person, sam, account=pillar["sys_id"], kind="withdrawal", date="2026-01-31", amount="314"
    )
    async with as_person(sam) as client:
        for target in (pillar, bank):
            await client.create(
                "wealth.valuation",
                {"account": target["sys_id"], "date": "2026-02-01", "value": "15000"},
            )
    found = await get(as_person, sam, "wealth.account", pillar["sys_id"])
    assert Decimal(str(found["paid_in"])) == 14000  # 7056 + 7258 - 314
    assert Decimal(str(found["gain"])) == 1000
    assert Decimal(str(found["gain_percent"])) == Decimal("7.14")
    # Nothing paid in: no gain rather than the whole value.
    plain = await get(as_person, sam, "wealth.account", bank["sys_id"])
    assert plain["gain"] is None and plain["gain_percent"] is None


async def test_a_deleted_month_is_worked_out_again(
    as_system: Acting, as_person: Acting, run_job: RunJob
) -> None:
    sam = await saver(as_system)
    pillar = await account(as_person, sam, name="3a", kind="pillar3a")
    async with as_person(sam) as client:
        value = await client.create(
            "wealth.valuation", {"account": pillar["sys_id"], "date": "2025-06-30", "value": "100"}
        )
    await run_job("wealth.snapshot")

    async def june() -> dict[str, Any]:
        async with as_person(sam) as client:
            found = (await client.list("wealth.snapshot", limit=100))["records"]
        return next(s for s in found if str(s["month"])[:10] == "2025-06-30")

    old = await june()
    assert Decimal(str(old["assets"])) == 100
    async with as_person(sam) as client:
        # The statement said 120: corrected, June stays as written until it's deleted.
        await client.update(
            "wealth.valuation", str(value["sys_id"]), {"value": "120"}, value["_etag"]
        )
        await client.delete("wealth.snapshot", str(old["sys_id"]), str(old["_etag"]))
    await run_job("wealth.snapshot")
    again = await june()
    assert again["sys_id"] != old["sys_id"] and Decimal(str(again["assets"])) == 120


async def test_an_account_by_statement_counts_as_an_investment(
    as_system: Acting, as_person: Acting, call_route: CallRoute
) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    pillar = await account(as_person, sam, name="3a", kind="pillar3a")
    etf = await instrument(as_person, sam)
    await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-01-10",
        instrument=etf["sys_id"],
        quantity="10",
        amount="1000",
    )
    await price(as_person, sam, etf["sys_id"], "2026-02-27", "110")
    await transaction(
        as_person, sam, account=pillar["sys_id"], kind="deposit", date="2025-12-31", amount="7000"
    )
    async with as_person(sam) as client:
        await client.create(
            "wealth.valuation", {"account": pillar["sys_id"], "date": "2026-01-31", "value": "8000"}
        )
    value = await call_route(sam, "GET", "/wealth/widget/holdings_value")
    invested = await call_route(sam, "GET", "/wealth/widget/invested")
    gain = await call_route(sam, "GET", "/wealth/widget/gain")
    assert value["value"] == 9100  # 10 at 110, and the 3a's statement
    assert invested["value"] == 8000 and "in 2 account(s)" in invested["detail"]
    assert gain["value"] == 1100
    # "Show all" opens the accounts the figures add up.
    link = parse_qs(urlparse(str(value["link"])).query)
    async with as_person(sam) as client:
        shown = (await client.list("wealth.account", where=json.loads(link["where"][0])))["records"]
    assert sum(Decimal(str(a["value"])) for a in shown) == 9100
    assert sum(Decimal(str(a["invested"])) for a in shown) == 8000
    assert sum(Decimal(str(a["gain"])) for a in shown) == 1100
    over_time = await call_route(sam, "GET", "/wealth/widget/value_over_time")
    points = {p["label"]: p["value"] for p in over_time["points"]}
    assert points["01.2026"] == 8000  # the 3a only: the holding has no price yet then
    assert points["02.2026"] == 9100


async def test_an_instrument_held_nowhere_can_be_deleted(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    kim = await saver(as_system, "Kim")
    depot = await account(as_person, sam)
    fund = await instrument(as_person, sam, name="3a fund")
    await price(as_person, sam, fund["sys_id"], "2026-11-30", "126621")
    buy = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2024-01-01",
        instrument=fund["sys_id"],
        quantity="1",
        amount="102000",
    )
    position = buy["position"]
    async with as_person(sam) as client:
        with pytest.raises(Problem):  # still held
            found = await client.get("wealth.instrument", str(fund["sys_id"]))
            await client.delete("wealth.instrument", str(fund["sys_id"]), found["_etag"])
        with pytest.raises(Problem):  # a position goes with its transactions
            found = await client.get("wealth.position", str(position))
            await client.delete("wealth.position", str(position), found["_etag"])
        found = await client.get("wealth.transaction", str(buy["sys_id"]))
        await client.delete("wealth.transaction", str(buy["sys_id"]), found["_etag"])
        assert not (await client.list("wealth.position"))["records"]
        # Restored, the transaction brings its position back.
        await client.restore("wealth.transaction", str(buy["sys_id"]))
        back = await client.get("wealth.position", str(position))
        assert Decimal(str(back["quantity"])) == 1
        found = await client.get("wealth.transaction", str(buy["sys_id"]))
        await client.delete("wealth.transaction", str(buy["sys_id"]), found["_etag"])
    async with as_person(kim) as client:
        with pytest.raises(Problem):  # not theirs
            found = await client.get("wealth.instrument", str(fund["sys_id"]))
            await client.delete("wealth.instrument", str(fund["sys_id"]), found["_etag"])
    async with as_person(sam) as client:
        found = await client.get("wealth.instrument", str(fund["sys_id"]))
        await client.delete("wealth.instrument", str(fund["sys_id"]), found["_etag"])
        prices = await client.list(
            "wealth.price", where={"field": "instrument", "op": "eq", "value": str(fund["sys_id"])}
        )
        assert not prices["records"]  # gone with it


async def test_positions_left_without_transactions_are_dropped(
    as_system: Acting, as_person: Acting, p42_installation: Any
) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    etf = await instrument(as_person, sam)
    kept = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-01-10",
        instrument=etf["sys_id"],
        quantity="1",
        amount="100",
    )
    other = await instrument(as_person, sam)
    gone = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-01-10",
        instrument=other["sys_id"],
        quantity="1",
        amount="100",
    )
    owner = create_async_engine(p42_installation.owner_database_url)
    try:
        async with owner.begin() as conn:
            # As 0.1.4 left it: the transaction deleted, its position still there.
            await conn.execute(
                text(
                    "UPDATE wealth.transaction SET deleted = now(), deleted_by = owner"
                    " WHERE sys_id = :id"
                ),
                {"id": gone["sys_id"]},
            )
            await drop_empty_positions(conn)
    finally:
        await owner.dispose()
    async with as_person(sam) as client:
        left = [str(p["sys_id"]) for p in (await client.list("wealth.position"))["records"]]
    assert left == [str(kept["position"])]


async def test_a_shared_account_comes_with_its_records_for_reading(
    as_system: Acting, as_person: Acting, call_route: CallRoute
) -> None:
    sam, kim = await saver(as_system), await saver(as_system, "Kim")
    depot = await account(as_person, sam, name="Shared depot")
    etf = await instrument(as_person, sam)
    buy = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-01-05",
        instrument=etf["sys_id"],
        quantity="2",
        amount="200",
    )
    async with as_system() as client:
        tables = await client.list(
            "sys.table",
            where={
                "and": [
                    {"field": "schema", "op": "eq", "value": "wealth"},
                    {"field": "name", "op": "eq", "value": "account"},
                ]
            },
        )
    async with as_person(sam) as client:
        family = await client.create("sys.share_group", {"name": "Family"})
        await client.create("sys.share_member", {"group": family["sys_id"], "person": kim})
        await client.create(
            "sys.share",
            {
                "table": tables["records"][0]["sys_id"],
                "record": depot["sys_id"],
                "group": family["sys_id"],
                "edit": True,
            },
        )
        await client.create(
            "wealth.valuation", {"account": depot["sys_id"], "date": "2026-11-01", "value": "1"}
        )
    async with as_person(kim) as client:
        seen = {
            t: {r["sys_id"] for r in (await client.list(t))["records"]}
            for t in ("wealth.account", "wealth.transaction", "wealth.position", "wealth.valuation")
        }
        found = await client.get("wealth.transaction", buy["sys_id"])
        with pytest.raises(Problem) as refused:  # for reading, even with "may change it"
            await client.update(
                "wealth.transaction", buy["sys_id"], {"note": "Mine now"}, found["_etag"]
            )
    assert depot["sys_id"] in seen["wealth.account"]
    assert buy["sys_id"] in seen["wealth.transaction"]
    assert buy["position"] in seen["wealth.position"]
    assert len(seen["wealth.valuation"]) == 1
    assert refused.value.status == 403
    # Kim's wealth is Kim's own: Sam's shared account isn't in it.
    for name in ("net_worth", "holdings_value", "invested"):
        figure = await call_route(kim, "GET", f"/wealth/widget/{name}")
        assert figure["value"] == 0, name
