"""Kraken DCA: dollar cost averaging on each person's own Kraken account.

People connect their Kraken keys and make plans: what to buy, how much at a time, and until when
the money should last. A job checks every plan every few minutes and buys when it's due: a dry
run, or a real order once the owner and the installation allow it. Owners also buy and sell by
hand (`manual.py`).
"""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from p42cloud.sdk import (
    ActionInput,
    Boolean,
    Change,
    Choice,
    Client,
    Date,
    DateTime,
    FieldError,
    FormSection,
    FormView,
    Grant,
    Integer,
    Invalid,
    Item,
    Job,
    Json,
    ListView,
    Migration,
    Module,
    NotificationKind,
    Problem,
    Reference,
    RelatedList,
    Role,
    Schedule,
    Section,
    Setting,
    String,
    Table,
    TableHook,
    Text,
    UIAction,
    package_version,
)
from p42cloud.sdk import Decimal as Number

from p42cloud_dca import cycle, manual, pairs
from p42cloud_dca.kraken import KRAKEN
from p42cloud_dca.orders import PLACE_ORDER
from p42cloud_dca.pairs import PAIR
from p42cloud_dca.widgets import ROUTES, WIDGETS


def _yes_or_no(value: Any) -> bool:
    if not isinstance(value, bool):
        raise Invalid("Yes or no.")
    return value


# Off until an administrator allows real orders for the whole installation.
LIVE_ALLOWED = Setting(
    "dca.live_allowed",
    "Real DCA orders allowed",
    False,
    check=_yes_or_no,
    help="Off: no DCA plan sends real orders to Kraken, whatever its own switch says.",
    public=True,
)

# What Buy now and Sell ask for.
AMOUNT = ActionInput(
    "amount",
    "How much, in what it buys, like 0.001 (empty: the plan's amount per buy)",
    required=False,
    options={"max_length": 30},
)

# What the cycle writes on a plan; people change the rest.
BOOKKEEPING = (
    "status",
    "hold_reason",
    "next_buy",
    "planned_buys",
    "period_end",
    "last_price",
    "last_balance",
    "last_check",
    "last_message",
    "targets_hit",
)
TARGETS = ("target_profit_percent", "target_profit", "loss_limit_percent", "loss_limit")

PLAN = Table(
    "plan",
    "DCA plan",
    {
        "name": String("Name", max_length=100, required=True),
        "owner": Reference("Owner", "sys.person", required=True),
        # Which of its owner's Kraken accounts it trades through (their only one if not said).
        "connection": Reference(
            "Kraken connection",
            "sys.connection",
            help="Which of your Kraken accounts it trades through. Empty: your only one.",
        ),
        # What it buys: Kraken's pairs as records (coins and tokenized stocks); required on
        # saving (a check), so plans from before could be linked by the upgrade.
        "trading_pair": Reference(
            "Pair",
            "dca.pair",
            help="What it buys and pays with: coins and tokenized stocks (like NVDAx).",
        ),
        "mode": Choice(
            "Spread until",
            {"recurring": "The next deposit day", "lump_sum": "An end date"},
            required=True,
            default="recurring",
        ),
        "amount": Number(
            "Amount per buy",
            scale=8,
            required=True,
            help="In what it buys (0.001 BTC) or what it pays (50 USD): see Amount is in.",
        ),
        # Stocks are bought for an amount of money (50 USD), coins usually by quantity.
        "amount_in": Choice(
            "Amount is in",
            {"asset": "What it buys", "currency": "What it pays with"},
            required=True,
            default="asset",
        ),
        "deposit_day": Integer("Deposit day (1 to 28)", required=True, default=24),
        "buy_hour": Integer("Hour (UTC, 0 to 23)", required=True, default=8),
        "end_date": Date("End date"),
        "max_price": Number("Never above this price"),
        "monthly_limit": Number("Monthly limit"),
        "dynamic": Boolean("Price tiers", required=True, default=False),
        "reference": Choice(
            "Tiers compare with",
            {"last_buy": "The last buy", "avg_buy": "The average buy price"},
            required=True,
            default="last_buy",
        ),
        "cooldown_hours": Number("Hours between extra buys", precision=8, scale=2),
        "active": Boolean("Active", required=True, default=True),
        # Notify once each is reached: on profit or loss after fees, in % or the currency.
        "target_profit_percent": Number("Profit target (%)", precision=8, scale=2),
        "target_profit": Number("Profit target"),
        "loss_limit_percent": Number("Loss limit (%)", precision=8, scale=2),
        "loss_limit": Number("Loss limit"),
        "targets_hit": Json("Reached now", read_only=True),
        # Off: dry runs. Only the owner switches it, after checking their key.
        "live": Boolean("Real orders", required=True, default=False),
        "keys_checked": Boolean("My Kraken key can't withdraw", required=True, default=False),
        "status": Choice(
            "Status",
            {"ok": "Running", "hold": "On hold"},
            required=True,
            default="ok",
            tones={"hold": "error"},
            read_only=True,  # held by the cycle, resumed with Resume
        ),
        "hold_reason": Text("Why on hold", read_only=True),
        # Orders of others on the pair before this were looked at (by Resume): not asked again.
        "others_from": DateTime("Other orders checked from", read_only=True),
        "next_buy": DateTime("Next buy", read_only=True),
        "planned_buys": Integer("Buys left in the period", read_only=True),
        "period_end": DateTime("Period ends", read_only=True),
        "last_price": Number("Last price", scale=8, read_only=True),
        "last_balance": Number("Free on Kraken", scale=8, read_only=True),
        "last_check": DateTime("Last checked", read_only=True),
        "last_message": Text("Last said", read_only=True),
        # Imported from a previous installation: where from, so it's imported once.
        "source_ref": String("Imported from", max_length=100, unique=True, read_only=True),
    },
    label_plural="DCA plans",
    owner="owner",
    display="name",
)

TIER = Table(
    "tier",
    "Price tier",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "plan": Reference("Plan", "dca.plan", required=True),
        # Against the reference price: -5 for 5 % lower, 10 for 10 % higher.
        "threshold_percent": Number("Price change (%)", precision=8, scale=2, required=True),
        "amount": Number("Amount (0: skip)", scale=8, required=True),
        "enabled": Boolean("On", required=True, default=True),
    },
    label_plural="Price tiers",
    owner="owner",
    display="threshold_percent",
)

ORDER = Table(
    "order",
    "DCA order",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "plan": Reference("Plan", "dca.plan", required=True),
        "pair": String("Pair", max_length=20, required=True),
        "side": Choice(
            "Buy or sell", manual.SIDES, required=True, default="buy", tones={"sell": "tertiary"}
        ),
        "strategy": Choice(
            "Why",
            {"scheduled": "Planned", "dynamic": "Extra (tiers)", "manual": "By hand"},
            required=True,
        ),
        "state": Choice(
            "State",
            {
                "dry_run": "Dry run",
                "submitting": "Sending",
                "filled": "Done",
                "unknown": "Answer lost",
                "failed": "Failed",
            },
            required=True,
            tones={"filled": "primary", "failed": "error", "unknown": "tertiary"},
        ),
        "amount": Number("Amount (what it buys)", scale=8, required=True),
        "price": Number("Price", scale=8),
        "cost": Number("Cost", scale=8),
        "fee": Number("Fee", scale=8),
        "currency": String("Paid in", max_length=3),
        "userref": Integer("Client reference"),
        "kraken_txid": String("Kraken order", max_length=64, unique=True),
        "placed_at": DateTime("When"),
        "reconciled_at": DateTime("Checked with Kraken"),
        "error": Text("What went wrong"),
        "source_ref": String("Imported from", max_length=100, unique=True, read_only=True),
    },
    label_plural="DCA orders",
    owner="owner",
    display="placed_at",
)

PEOPLE_WRITE = (
    "name",
    "connection",
    "trading_pair",
    "mode",
    "amount",
    "amount_in",
    "deposit_day",
    "buy_hour",
    "end_date",
    "max_price",
    "monthly_limit",
    "dynamic",
    "reference",
    "cooldown_hours",
    "active",
    "live",
    "keys_checked",
    "status",  # only back to running, with Resume
    *TARGETS,
)

USER = Role(
    "dca.user",
    "DCA investor",
    grants=(
        Grant("dca.plan", ("read", "create", "delete", "restore")),
        Grant("dca.plan", ("write",), fields=PEOPLE_WRITE),
        Grant("dca.tier", ("read", "create", "write", "delete", "restore")),
        Grant("dca.order", ("read", "delete", "restore")),
        # By hand: the plan, buy or sell, the amount; the module fills in the rest.
        Grant("dca.order", ("create",), fields=manual.SENT),
        Grant("dca.pair", ("read",)),
    ),
    description="Makes their own DCA plans, buys and sells by hand; sees only their own.",
)

# For the cycle (its service account): writes orders and what it found on the plans.
KEEPER = Role(
    "dca.keeper",
    "DCA cycle",
    grants=(
        Grant("dca.plan", ("read",)),
        Grant("dca.plan", ("write",), fields=BOOKKEEPING),
        Grant("dca.tier", ("read",)),
        Grant("dca.order", ("read", "create", "write")),
        Grant("dca.pair", ("read", "create", "write")),
    ),
    description="Checks the plans and records their orders: for the DCA cycle.",
)


def _invalid(field: str, message: str) -> Problem:
    return Problem(
        422,
        "validation",
        "Some fields aren't valid.",
        errors=[FieldError(field, "invalid", message)],
    )


def _number(value: Any, field: str) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation as error:
        raise _invalid(field, "A number.") from error


def _check_values(values: dict[str, Any], merged: dict[str, Any]) -> None:
    for field, low, high in (("deposit_day", 1, 28), ("buy_hour", 0, 23)):
        if field in values and not low <= int(values[field]) <= high:
            raise _invalid(field, f"From {low} to {high}.")
    amount = _number(merged.get("amount"), "amount")
    if amount is not None and amount <= 0:
        raise _invalid("amount", "More than 0.")
    if merged.get("live") and not merged.get("keys_checked"):
        raise _invalid(
            "keys_checked", "Check that your Kraken key can't withdraw money before real orders."
        )
    for field in ("max_price", "monthly_limit", "cooldown_hours", *TARGETS):
        found = _number(values.get(field), field)
        if found is not None and found <= 0:
            raise _invalid(field, "More than 0, or empty.")
    if merged.get("mode") == "lump_sum" and not merged.get("end_date"):
        raise _invalid("end_date", "A plan spread until an end date needs that date.")


# Changing these plans the next buy again.
TIMING = frozenset(
    {
        "amount",
        "amount_in",
        "mode",
        "deposit_day",
        "buy_hour",
        "end_date",
        "trading_pair",
        "active",
        "monthly_limit",
        "live",
    }
)


_by_cycle = manual.by_cycle


async def _check_status(change: Change, current: dict[str, Any]) -> None:
    """People only resume a plan on hold; holding is the cycle's."""
    values = change.values
    if _by_cycle(change):
        return
    if change.operation == "create":  # a new plan runs, whatever the form sent
        values["status"] = "ok"
        values.pop("hold_reason", None)
        return
    for field in ("status", "hold_reason"):  # the form sends unchanged fields too
        if field in values and values[field] == current.get(field):
            del values[field]
    if not ({"status", "hold_reason"} & set(values)):
        return
    if "hold_reason" in values or values.get("status") != "ok" or current.get("status") != "hold":
        raise _invalid("status", "Only a plan on hold can be resumed, with Resume.")
    values |= {
        "hold_reason": None,
        "next_buy": None,
        "others_from": datetime.now(UTC).isoformat(),
        "last_message": "Resumed: the next check plans the next buy.",
    }


async def _kraken_connections(change: Change) -> list[dict[str, Any]]:
    return await manual.kraken_connections(Client.of(change))


async def _check_connection(change: Change, merged: dict[str, Any]) -> None:
    """A plan trades through one of its owner's own Kraken connections: theirs alone, not
    anyone else's; their only one when not said."""
    if _by_cycle(change):
        return
    values = change.values
    if change.operation == "create" and not values.get("connection"):
        mine = await _kraken_connections(change)
        if len(mine) == 1:
            values["connection"] = mine[0]["sys_id"]
        return
    if "connection" not in values or not values["connection"]:
        return
    mine = {str(c["sys_id"]) for c in await _kraken_connections(change)}
    # The owner comes as text from a stored plan and as an ID on a new one: compared as text.
    owner = merged.get("owner")
    if str(values["connection"]) not in mine or (
        owner is not None and str(owner) != str(change.person)
    ):
        raise _invalid("connection", "One of your own Kraken connections.")


async def _check_live(change: Change, merged: dict[str, Any]) -> None:
    """Real orders need the plan's Kraken connection, and its check to have passed."""
    if not change.values.get("live") or _by_cycle(change):
        return
    mine = await _kraken_connections(change)
    chosen = merged.get("connection")
    found = [c for c in mine if str(c["sys_id"]) == str(chosen)] if chosen else mine[:1]
    if not found or found[0]["health"] != "ok":
        raise _invalid("live", "Check the plan's Kraken connection first (Connections → Check).")


async def _check_plan(change: Change) -> None:
    """A plan is its maker's; its settings make sense; saving never buys."""
    if change.operation in ("delete", "restore"):
        return
    values = change.values
    if change.operation == "create" and not _by_cycle(change):
        values["owner"] = change.person
        values.pop("source_ref", None)
    current: dict[str, Any] = {}
    if change.operation == "write" and change.sys_id is not None:
        current = await Client.of(change).get("dca.plan", change.sys_id)
    merged = current | values
    _check_values(values, merged)
    await _check_pair(change, merged)
    await _check_status(change, current)
    await _check_connection(change, merged)
    await _check_live(change, merged | values)
    if set(values) & set(TARGETS) and not _by_cycle(change):
        values["targets_hit"] = None  # checked afresh
    if set(values) & TIMING:
        values["next_buy"] = None
        values["last_message"] = (
            "Inactive: no buys."
            if not merged.get("active", True)
            else "The next buy is planned at the next check (within 5 minutes)."
        )


async def _check_pair(change: Change, merged: dict[str, Any]) -> None:
    """Every plan buys a pair, one Kraken offers when it's chosen."""
    if _by_cycle(change):
        return
    if not merged.get("trading_pair"):
        raise _invalid("trading_pair", "Choose what it buys.")
    if "trading_pair" in change.values:
        pair = await Client.of(change).get("dca.pair", str(merged["trading_pair"]))
        if not pair["offered"]:
            raise _invalid("trading_pair", f"Kraken no longer offers {pair['label']}.")
        if change.operation == "create" and "amount_in" not in change.sent:
            # A stock is bought for money (Kraken sells fractions by amount).
            change.values["amount_in"] = "currency" if pair["kind"] == "stock" else "asset"


async def _check_tier(change: Change) -> None:
    """A tier belongs to one of its maker's own plans."""
    if change.operation in ("delete", "restore"):
        return
    if change.operation == "create":
        change.values["owner"] = change.person
        # Reading the plan: someone else's plan isn't there for a person.
        await Client.of(change).get("dca.plan", str(change.values.get("plan")))
    elif "plan" in change.values:
        raise _invalid("plan", "A tier stays with its plan.")


module = Module(
    id="dca",
    name="Kraken DCA",
    publisher="p42",
    # The package's version: one place to raise it (pyproject.toml).
    version=package_version("p42cloud-dca"),
    depends_on={"sys": ">=0.54,<1"},
    tables=(PAIR, PLAN, TIER, ORDER),
    roles=(USER, KEEPER),
    hooks=(
        TableHook("dca.plan", before=_check_plan),
        TableHook("dca.tier", before=_check_tier),
        TableHook("dca.order", before=manual.check_order, after=manual.send_order),
    ),
    docs=Path(__file__).parent / "docs",
    translations=Path(__file__).parent / "translations",
    description="Dollar cost averaging on your own Kraken account.",
    category="Finance",
    icon="currency_bitcoin",
    connection_types=(KRAKEN,),
    settings=(LIVE_ALLOWED,),
    routes=ROUTES,
    widgets=WIDGETS,
    calls=(PLACE_ORDER,),
    actions=(
        UIAction(
            "resume",
            "dca.plan",
            "Resume",
            places=("form_button", "list_row"),
            icon="play_arrow",
            condition={"field": "status", "op": "eq", "value": "hold"},
            confirm="Resume this plan? Check its orders on Kraken first.",
            set={"status": "ok"},
            message="Resumed.",
        ),
        UIAction(
            "buy_now",
            "dca.plan",
            "Buy now",
            places=("form_button",),
            icon="add_shopping_cart",
            operation="read",
            condition={"field": "live", "op": "eq", "value": True},
            inputs=(AMOUNT,),
            confirm="Buy this amount now at the market price, with real money?",
            handler=manual.action("buy"),
        ),
        UIAction(
            "sell",
            "dca.plan",
            "Sell",
            places=("form_button",),
            icon="sell",
            operation="read",
            condition={"field": "live", "op": "eq", "value": True},
            inputs=(AMOUNT,),
            confirm="Sell this amount now at the market price?",
            handler=manual.action("sell"),
        ),
    ),
    notification_kinds=(
        NotificationKind("buy", "A buy (or dry run)", "To the plan's owner, at each buy."),
        NotificationKind(
            "hold",
            "A DCA plan is on hold",
            "To the plan's owner: Kraken refused an order, or one is unclear.",
            channels=("telegram",),
        ),
        NotificationKind(
            "target",
            "A DCA target is reached",
            "To the plan's owner: a profit target or a loss limit, once each time.",
            channels=("telegram",),
        ),
        NotificationKind(
            "problem",
            "A DCA plan has a problem",
            "To the plan's owner, the first time a check fails.",
            channels=("telegram",),
        ),
    ),
    jobs=(
        Job("cycle", "Check the DCA plans", cycle.run, timeout=240, retries=0),
        Job("pairs", "Read Kraken's pairs", pairs.refresh, timeout=120),
    ),
    schedules=(
        Schedule("cycle", "DCA cycle", "cycle", "*/5 * * * *"),
        Schedule("pairs", "Kraken's pairs, daily", "pairs", "25 4 * * *"),
    ),
    seed=pairs.seed,
    migrations=(Migration("0.9.0", pairs.move_plans),),
    views=(
        ListView(
            "dca.plan",
            (
                "name",
                "trading_pair",
                "amount",
                "active",
                "live",
                "status",
                "next_buy",
                "last_message",
            ),
            sort=("name",),
            search=("name",),
        ),
        ListView(
            "dca.pair",
            ("label", "kind", "asset", "currency", "code", "offered"),
            sort=("label",),
            search=("label", "asset", "code"),
        ),
        ListView(
            "dca.tier",
            ("plan", "threshold_percent", "amount", "enabled"),
            sort=("-threshold_percent",),
        ),
        ListView(
            "dca.order",
            (
                "placed_at",
                "plan",
                "side",
                "strategy",
                "state",
                "amount",
                "price",
                "cost",
                "currency",
            ),
            sort=("-placed_at",),
            searchable=False,
        ),
    ),
    forms=(
        FormView(
            "dca.plan",
            (
                FormSection(
                    "Plan", ("name", "connection", "trading_pair", "amount", "amount_in", "active")
                ),
                FormSection("Real orders", ("live", "keys_checked", "status", "hold_reason")),
                FormSection("When", ("mode", "deposit_day", "buy_hour", "end_date")),
                FormSection("Limits", ("max_price", "monthly_limit")),
                FormSection("Targets", (*TARGETS, "targets_hit")),
                FormSection("Price tiers", ("dynamic", "reference", "cooldown_hours")),
                FormSection(
                    "What it found",
                    (
                        "next_buy",
                        "planned_buys",
                        "period_end",
                        "last_price",
                        "last_balance",
                        "last_check",
                        "last_message",
                    ),
                ),
            ),
            related=(RelatedList("dca.tier", "plan"), RelatedList("dca.order", "plan")),
        ),
    ),
    navigation=(
        Section(
            "Kraken DCA",
            (
                Item(
                    "dashboard", "Dashboard", kind="page", path="/dashboard/dca", icon="monitoring"
                ),
                Item(
                    "plans",
                    "Plans",
                    "dca.plan",
                    icon="savings",
                    keywords=("bitcoin", "kraken", "dollar cost averaging"),
                ),
                Item(
                    "orders",
                    "Orders",
                    "dca.order",
                    icon="receipt_long",
                    keywords=("buys", "bitcoin"),
                ),
                Item(
                    "pairs",
                    "Pairs",
                    "dca.pair",
                    icon="currency_exchange",
                    keywords=("stocks", "coins", "xstocks"),
                ),
                Item("new_plan", "New plan", "dca.plan", kind="create", icon="add"),
            ),
        ),
    ),
)
