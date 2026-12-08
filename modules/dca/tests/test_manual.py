"""Orders by hand: a plan's owner buys or sells now through the plan's Kraken connection, only
when every switch for real orders is on; a refusal fails the order without holding the plan; the
owner deletes their orders once they're clear."""

from decimal import Decimal

import pytest
from p42cloud.sdk import Problem
from p42cloud.sdk.testing import DeliverCalls, RunJob, StandIn

from p42cloud_dca.kraken import TYPE
from tests.helpers import Acting, investor, new_plan, read
from tests.test_live import LiveKraken, _allow, _live_plan  # pyright: ignore[reportPrivateUsage]


@pytest.fixture
def kraken(stand_in: StandIn) -> LiveKraken:
    made = LiveKraken()
    stand_in(TYPE, made)
    return made


async def test_buy_now_and_sell_go_to_kraken_once_each(
    as_system: Acting, as_person: Acting, deliver_calls: DeliverCalls, kraken: LiveKraken
) -> None:
    await _allow(as_system, True)
    ivy, plan = await _live_plan(as_system, as_person)
    async with as_person(ivy) as client:
        said = await client.action("dca.plan", plan["sys_id"], "dca.buy_now", {"amount": "0.002"})
    assert said["message"].startswith("Buying 0.002 BTC")
    (sending,) = await read(as_person, ivy, "dca.order", plan=plan["sys_id"])
    assert (sending["side"], sending["strategy"], sending["state"]) == (
        "buy",
        "manual",
        "submitting",
    )
    await deliver_calls()
    async with as_person(ivy) as client:
        await client.action("dca.plan", plan["sys_id"], "dca.sell", {"amount": "0.001"})
    await deliver_calls()
    orders = await read(as_person, ivy, "dca.order", plan=plan["sys_id"])
    assert sorted((o["side"], o["state"]) for o in orders) == [
        ("buy", "filled"),
        ("sell", "filled"),
    ]
    sent = sorted((o["descr"]["type"], o["vol_exec"]) for o in kraken.orders.values())
    assert sent == [("buy", "0.002"), ("sell", "0.001")]


async def test_only_the_plan_amount_and_side_are_given_by_hand(
    as_system: Acting, as_person: Acting, kraken: LiveKraken
) -> None:
    await _allow(as_system, True)
    ivy, plan = await _live_plan(as_system, as_person)
    async with as_person(ivy) as client:
        with pytest.raises(Problem):  # Kraken's answer isn't typed in
            await client.create(
                "dca.order",
                {"plan": plan["sys_id"], "amount": "1", "state": "filled", "price": "1"},
            )
        with pytest.raises(Problem) as nothing:
            await client.create("dca.order", {"plan": plan["sys_id"], "amount": "0"})
    assert [e.field for e in nothing.value.errors] == ["amount"]


async def test_no_order_by_hand_without_every_switch(
    as_system: Acting, as_person: Acting, kraken: LiveKraken
) -> None:
    await _allow(as_system, False)
    ivy, plan = await _live_plan(as_system, as_person)
    async with as_person(ivy) as client:
        with pytest.raises(Problem) as switched_off:
            await client.create("dca.order", {"plan": plan["sys_id"], "amount": "0.001"})
    assert "switched off" in switched_off.value.errors[0].message
    dry = await new_plan(as_person, ivy, name="Paper")
    async with as_person(ivy) as client:
        with pytest.raises(Problem) as paper:
            await client.create("dca.order", {"plan": dry["sys_id"], "amount": "0.001"})
    assert "Real orders" in paper.value.errors[0].message
    other = await investor(as_system)  # someone else's plan isn't there for them
    async with as_person(other) as client:
        with pytest.raises(Problem):
            await client.create("dca.order", {"plan": plan["sys_id"], "amount": "0.001"})
    assert await read(as_person, ivy, "dca.order", plan=plan["sys_id"]) == []


async def test_an_empty_amount_is_the_plans_amount_per_buy(
    as_system: Acting, as_person: Acting, kraken: LiveKraken
) -> None:
    await _allow(as_system, True)
    ivy, plan = await _live_plan(as_system, as_person)
    async with as_person(ivy) as client:
        said = await client.action("dca.plan", plan["sys_id"], "dca.buy_now", {})
    assert said["message"].startswith("Buying 0.001 BTC")
    (order,) = await read(as_person, ivy, "dca.order", plan=plan["sys_id"])
    assert Decimal(order["amount"]) == Decimal("0.001")


async def test_kraken_is_asked_before_an_order_by_hand_goes_out(
    as_system: Acting, as_person: Acting, kraken: LiveKraken
) -> None:
    await _allow(as_system, True)
    ivy, plan = await _live_plan(as_system, as_person)
    kraken.balance = {"ZCHF": "16", "XXBT": "0.0002"}
    refused: dict[str, str] = {}
    for side, amount in (
        ("buy", "1"),  # a whole bitcoin, with 16 CHF
        ("buy", "0.00001"),
        ("buy", "0.000123456"),
        ("sell", "0.001"),
    ):
        async with as_person(ivy) as client:
            with pytest.raises(Problem) as no:
                await client.create(
                    "dca.order", {"plan": plan["sys_id"], "side": side, "amount": amount}
                )
        refused[amount] = no.value.errors[0].message
    assert "costs about 80,208.00 CHF" in refused["1"] and "16.00 CHF is free" in refused["1"]
    assert "smallest order is 0.00005 BTC" in refused["0.00001"]
    assert "8 decimals" in refused["0.000123456"]
    assert "0.0002 BTC free" in refused["0.001"]
    assert await read(as_person, ivy, "dca.order", plan=plan["sys_id"]) == []
    async with as_person(ivy) as client:  # what 16 CHF pays for goes through
        await client.create("dca.order", {"plan": plan["sys_id"], "amount": "0.0001"})


async def test_a_refused_order_by_hand_fails_but_the_plan_runs_on(
    as_system: Acting, as_person: Acting, deliver_calls: DeliverCalls, kraken: LiveKraken
) -> None:
    await _allow(as_system, True)
    ivy, plan = await _live_plan(as_system, as_person)
    async with as_person(ivy) as client:
        await client.create(
            "dca.order", {"plan": plan["sys_id"], "side": "sell", "amount": "0.005"}
        )
    kraken.mode = "refuse"
    await deliver_calls()
    (order,) = await read(as_person, ivy, "dca.order", plan=plan["sys_id"])
    (still,) = await read(as_person, ivy, "dca.plan", sys_id=plan["sys_id"])
    assert order["state"] == "failed" and "Insufficient funds" in order["error"]
    assert still["status"] == "ok"


async def test_owners_delete_their_orders_once_kraken_has_answered(
    as_system: Acting,
    as_person: Acting,
    run_job: RunJob,
    deliver_calls: DeliverCalls,
    kraken: LiveKraken,
) -> None:
    await _allow(as_system, True)
    ivy, plan = await _live_plan(as_system, as_person)
    await run_job("dca.cycle")  # the plan's own buy
    (order,) = await read(as_person, ivy, "dca.order", plan=plan["sys_id"])
    async with as_person(ivy) as client:
        with pytest.raises(Problem) as waiting:
            await client.delete("dca.order", order["sys_id"], order["_etag"])
    assert waiting.value.code == "waiting"
    await deliver_calls()
    async with as_person(ivy) as client:
        done = await client.get("dca.order", order["sys_id"])
        assert Decimal(done["price"]) == Decimal("80100.0")
        await client.delete("dca.order", done["sys_id"], done["_etag"])
    assert await read(as_person, ivy, "dca.order", plan=plan["sys_id"]) == []
