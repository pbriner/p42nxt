"""Orders by hand: a plan's owner buys or sells now, at the market price, through the plan's
Kraken connection.

The owner sends only the plan, buy or sell, and the amount (none: the plan's amount per buy); the
rest is filled in here. The same switches as the cycle's real orders must all be on, and Kraken is
asked first: an order Kraken would refuse (too small, too many decimals, more than is free on the
account) is refused here, with what it would cost. It goes out the same way as the cycle's: an
outside call recorded with it, sent at most once. Its owner may delete their orders, except one
still waiting for Kraken's answer.
"""

from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

import httpx
from p42cloud.sdk import ActionResult, ActionRun, Change, Client, FieldError, Problem

from p42cloud_dca import kraken
from p42cloud_dca.cycle import FEE
from p42cloud_dca.kraken import TYPE as KRAKEN_TYPE
from p42cloud_dca.kraken import KrakenError, Pair
from p42cloud_dca.pairs import plan_pair
from p42cloud_dca.strategy import Market

SIDES = {"buy": "Buy", "sell": "Sell"}
UNCLEAR = ("submitting", "unknown")
# What the owner sends; everything else on an order is the module's.
SENT = ("plan", "side", "amount")
TOO_BIG = Decimal(10) ** 15  # no order is this big; it keeps the rounding below exact


def by_cycle(change: Change) -> bool:
    """The cycle (the module's service account) writes orders; people only place theirs."""
    return bool(change.records.access.of("dca.order", "write"))


def _refused(field: str, message: str) -> Problem:
    return Problem(
        422,
        "validation",
        "Some fields aren't valid.",
        errors=[FieldError(field, "invalid", message)],
    )


async def kraken_connections(client: Client) -> list[dict[str, Any]]:
    """The person's own Kraken connections (others' aren't there for them), oldest first."""
    found = await client.list(
        "sys.connection",
        where={"field": "type", "op": "eq", "value": KRAKEN_TYPE},
        sort=["created"],
        limit=20,
    )
    return list(found["records"])


async def _stopped(client: Client, plan: dict[str, Any]) -> str | None:
    """What outside the plan stops real orders: its connection, the installation."""
    mine = await kraken_connections(client)
    chosen = plan.get("connection")
    found = [c for c in mine if str(c["sys_id"]) == str(chosen)] if chosen else mine[:1]
    if not found or found[0]["health"] != "ok":
        return "Check the plan's Kraken connection first (Connections → Check)."
    if not await client.setting("dca.live_allowed"):
        return "Real orders are switched off for this installation."
    stage = await client.setting("sys.stage")
    if stage != "production":
        return f"Not the production installation ({stage}): real orders are blocked here."
    return None


async def _why_not(client: Client, plan: dict[str, Any]) -> str | None:
    """Why the plan can't place a real order now, if anything."""
    if not plan["live"] or not plan["keys_checked"]:
        return "Switch on the plan's Real orders first (after checking your Kraken key)."
    if plan["status"] == "hold":
        return "The plan is on hold: check Kraken, then Resume it first."
    if (stopped := await _stopped(client, plan)) is not None:
        return stopped
    waiting = await client.list(
        "dca.order",
        where={
            "and": [
                {"field": "plan", "op": "eq", "value": plan["sys_id"]},
                {"field": "state", "op": "in", "value": list(UNCLEAR)},
            ]
        },
        limit=1,
    )
    if waiting["records"]:
        return "An order of this plan still waits for Kraken's answer."
    return None


def _amount(value: Any) -> Decimal:
    try:
        found = Decimal(str(value).strip().replace("'", ""))
    except InvalidOperation as error:
        raise _refused("amount", "A number, like 0.001.") from error
    if not found.is_finite() or found <= 0:
        raise _refused("amount", "More than 0.")
    if found >= TOO_BIG:
        raise _refused("amount", "Far too much: the amount is in what it buys, like 0.001.")
    return found


def _planned(plan: dict[str, Any], price: Decimal, step: Decimal) -> Decimal:
    """The plan's amount per buy, in what it buys (a plan in money buys what that pays for)."""
    amount = Decimal(str(plan["amount"]))
    if plan.get("amount_in") == "currency" and price > 0:
        amount /= price
    return amount.quantize(step, rounding=ROUND_DOWN)


async def _asked(
    client: Client, plan: dict[str, Any], pair: Pair, side: str
) -> tuple[Decimal, Market, Decimal]:
    """The price, Kraken's rules for the pair and what's free to pay or sell with."""
    try:
        async with kraken.account(client, plan) as http:
            price = await kraken.price(http, pair)
            market = await kraken.market(http, pair)
            free = await kraken.free_balance(http, pair.currency if side == "buy" else pair.asset)
    except (KrakenError, httpx.HTTPError) as error:  # unchecked, it isn't sent
        raise _refused("plan", f"Kraken couldn't be asked first ({error}). Try again.") from error
    return price, market, free


async def _checked(
    client: Client, plan: dict[str, Any], pair: Pair, side: str, given: Decimal | None
) -> Decimal:
    """The amount to send, once Kraken's rules and the account say it can go through."""
    price, market, free = await _asked(client, plan, pair, side)
    step = Decimal(1).scaleb(-market.lot_decimals)
    amount = given if given is not None else _planned(plan, price, step)
    asset, cur = pair.asset, pair.currency
    if amount != amount.quantize(step):
        raise _refused("amount", f"At most {market.lot_decimals} decimals for {asset}.")
    if amount <= 0 or amount < market.ordermin:
        raise _refused("amount", f"Kraken's smallest order is {market.ordermin} {asset}.")
    cost = amount * price
    if cost < market.costmin:
        raise _refused("amount", f"Kraken's smallest order costs {market.costmin} {cur}.")
    if side == "buy" and cost * (1 + FEE) > free:
        raise _refused(
            "amount",
            f"{amount} {asset} costs about {cost * (1 + FEE):,.2f} {cur} at {price:,.2f}"
            f" with the fee; {free:,.2f} {cur} is free on Kraken.",
        )
    if side == "sell" and amount > free:
        raise _refused(
            "amount", f"{amount} {asset} is more than the {free} {asset} free on Kraken."
        )
    return amount


async def _place(change: Change) -> None:
    values = change.values
    if extra := sorted(change.sent - set(SENT)):  # Kraken's answer is never typed in
        raise Problem(
            403,
            "forbidden",
            "You may not change some of these fields.",
            errors=[FieldError(f, "read_only", "You may not change this field.") for f in extra],
        )
    side = values.get("side") or "buy"
    if side not in SIDES:
        raise _refused("side", "Buy or sell.")
    given = values.get("amount")
    amount = None if given is None or given == "" else _amount(given)
    client = Client.of(change)
    # Reading the plan as its owner: someone else's plan isn't there for them.
    plan = await client.get("dca.plan", str(values.get("plan")))
    if str(plan["owner"]) != str(change.person):  # it trades through its owner's Kraken account
        raise _refused("plan", "Only the plan's owner buys and sells with it.")
    if (why := await _why_not(client, plan)) is not None:
        raise _refused("plan", why)
    pair = await plan_pair(client, plan)
    amount = await _checked(client, plan, pair, side, amount)
    values.clear()
    values |= {
        "owner": change.person,
        "plan": plan["sys_id"],
        "pair": pair.name,
        "side": side,
        "strategy": "manual",
        "state": "submitting",
        "amount": str(amount),
        "currency": pair.currency,
        "placed_at": datetime.now(UTC).isoformat(),
    }


async def check_order(change: Change) -> None:
    """People place orders by hand and delete their own; the cycle does the rest."""
    if by_cycle(change):
        return
    if change.operation == "create":
        await _place(change)
    elif change.operation == "delete" and change.sys_id is not None:
        order = await Client.of(change).get("dca.order", change.sys_id)
        if order["state"] in UNCLEAR:
            raise Problem(
                409,
                "waiting",
                "This order still waits for Kraken's answer: delete it once it's clear.",
            )


async def send_order(change: Change) -> None:
    """An order by hand goes to Kraken with the change that made it (or not at all)."""
    if change.operation != "create" or by_cycle(change) or change.sys_id is None:
        return
    values = change.values
    client = Client.of(change)
    pair = await plan_pair(client, await client.get("dca.plan", str(values["plan"])))
    await client.call(
        "dca.place_order",
        {
            "pair": pair.name,
            "volume": str(values["amount"]),
            "cl_ord_id": str(change.sys_id),  # its reference at Kraken
            "stock": pair.stock,
            "side": values["side"],
        },
        owner=change.person,
        about=("dca.order", change.sys_id),
    )


def action(side: str) -> Any:
    """The plan's Buy now or Sell button: an order by hand, through the API like any other."""

    async def run(job: ActionRun) -> ActionResult:
        client = Client(job.records)
        plan = job.record
        pair = await plan_pair(client, plan)
        sent: dict[str, Any] = {"plan": str(job.sys_id), "side": side}
        if (given := job.inputs.get("amount")) not in (None, ""):
            sent["amount"] = str(_amount(given))
        order = await client.create("dca.order", sent)  # none: the plan's amount per buy
        did = "Selling" if side == "sell" else "Buying"
        amount = Decimal(str(order["amount"])).normalize()
        return ActionResult(f"{did} {amount:f} {pair.asset} at the market price: sent to Kraken.")

    return run
