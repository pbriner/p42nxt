"""Prices read daily from Yahoo and Kraken, through the installation's shared connections."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from p42cloud.sdk.testing import CallRoute, RunJob, StandIn

from p42cloud_wealth.prices import KRAKEN, YAHOO
from tests.helpers import Acting, account, get, instrument, saver, transaction

DAYS = [datetime(2026, 11, 24, 21, tzinfo=UTC) + timedelta(days=n) for n in range(3)]


def yahoo(request: httpx.Request) -> httpx.Response:
    symbol = request.url.path.rsplit("/", 1)[-1]
    if symbol == "NOPE.SW":
        return httpx.Response(404, json={"chart": {"result": None}})
    currency = "GBp" if symbol.endswith(".L") else "CHF"
    return httpx.Response(
        200,
        json={
            "chart": {
                "result": [
                    {
                        "meta": {"currency": currency},
                        "timestamp": [int(d.timestamp()) for d in DAYS],
                        "indicators": {"quote": [{"close": [145.0, None, 146.3]}]},
                    }
                ]
            }
        },
    )


def kraken(_: httpx.Request) -> httpx.Response:
    rows: list[list[Any]] = [
        [int(d.timestamp()), "", "", "", p]
        for d, p in zip(DAYS, ("80000.0", "81000.0", "79000.5"), strict=True)
    ]
    return httpx.Response(200, json={"error": [], "result": {"XXBTZCHF": rows, "last": 1}})


async def test_the_job_reads_prices_and_values_positions(
    as_system: Acting,
    as_person: Acting,
    run_job: RunJob,
    stand_in: StandIn,
    call_route: CallRoute,
) -> None:
    stand_in(YAHOO, yahoo)
    stand_in(KRAKEN, kraken)
    async with as_system() as client:
        for type_name in (YAHOO, KRAKEN):
            found = await client.list(
                "sys.connection", where={"field": "type", "op": "eq", "value": type_name}
            )
            if not found["records"]:
                await client.create("sys.connection", {"type": type_name, "label": type_name})
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    vwrl = await instrument(as_person, sam, price_source="yahoo", symbol="VWRL.SW")
    london = await instrument(
        as_person, sam, name="VWRL London", price_source="yahoo", symbol="VWRL.L"
    )
    missing = await instrument(
        as_person, sam, name="Unknown", price_source="yahoo", symbol="NOPE.SW"
    )
    btc = await instrument(
        as_person, sam, name="Bitcoin", kind="crypto", price_source="kraken", symbol="XBTCHF"
    )
    buy = await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2026-11-02",
        instrument=vwrl["sys_id"],
        quantity="10",
        amount="1400",
    )
    state, said = await run_job("wealth.prices")
    assert state == "succeeded", said
    position = await get(as_person, sam, "wealth.position", buy["position"])
    assert Decimal(position["last_price"]) == Decimal("146.3")
    assert Decimal(position["value_own"]) == 1463
    vwrl = await get(as_person, sam, "wealth.instrument", vwrl["sys_id"])
    assert vwrl["last_price_on"] == "2026-11-26" and vwrl["price_problem"] is None
    london = await get(as_person, sam, "wealth.instrument", london["sys_id"])
    assert "GBp" in london["price_problem"] and london["last_price"] is None
    missing = await get(as_person, sam, "wealth.instrument", missing["sys_id"])
    assert "doesn't know" in missing["price_problem"]
    btc = await get(as_person, sam, "wealth.instrument", btc["sys_id"])
    assert Decimal(btc["last_price"]) == Decimal("79000.5")
    async with as_person(sam) as client:
        stored = await client.list(
            "wealth.price", where={"field": "instrument", "op": "eq", "value": vwrl["sys_id"]}
        )
    assert len(stored["records"]) == 2  # the day without a close is left out
    await run_job("wealth.prices")  # again: nothing doubled
    async with as_person(sam) as client:
        stored = await client.list(
            "wealth.price", where={"field": "instrument", "op": "eq", "value": vwrl["sys_id"]}
        )
    assert len(stored["records"]) == 2
    for name in (
        "holdings_value",
        "invested",
        "gain",
        "income",
        "value_over_time",
        "invested_over_time",
        "gain_over_time",
    ):
        assert await call_route(sam, "GET", f"/wealth/widget/{name}") is not None
    gain = await call_route(sam, "GET", "/wealth/widget/gain")
    assert gain["value"] == 63 and gain["tone"] == "good"
    over = await call_route(sam, "GET", "/wealth/widget/value_over_time")
    assert over["points"][-1]["value"] == 1463
