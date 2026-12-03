"""Wealth: what a person owns and owes, and what their investments do.

Accounts (bank, securities, pension fund, pillar 3a, crypto, real estate, vehicles), debts,
the instruments bought and sold, transactions, the positions they make up (at weighted average
cost), valuations for what has no price, prices read daily, and net worth with a snapshot per
month. Everything is personal: only its owner sees it, administrators included.
"""

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from p42cloud.sdk import (
    ActionInput,
    ActionResult,
    ActionRun,
    Client,
    FormSection,
    FormView,
    Grant,
    Item,
    Job,
    ListView,
    Migration,
    Module,
    RelatedList,
    Role,
    Schedule,
    Section,
    UIAction,
    package_version,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from p42cloud_wealth import ledger, networth, parqet, prices, retirement
from p42cloud_wealth.hooks import HOOKS, invalid
from p42cloud_wealth.models import TABLES
from p42cloud_wealth.widgets import ROUTES, WIDGETS

ALL = ("read", "create", "write", "delete", "restore")

USER = Role(
    "wealth.user",
    "Wealth",
    grants=(
        Grant("wealth.profile", ("read", "create", "write")),
        Grant("wealth.account", ALL),
        Grant("wealth.liability", ALL),
        # Delete only what they added and nobody holds (the hook and the references check it).
        Grant("wealth.instrument", ("read", "create", "write", "delete", "restore")),
        Grant("wealth.price", ("read", "create", "write", "delete", "restore")),
        Grant("wealth.transaction", ALL),
        # Positions work themselves out from their transactions; saving one only refreshes it.
        # Gone with its last transaction, back with a restored one (the hook checks it).
        Grant("wealth.position", ("read", "create", "write", "delete", "restore")),
        Grant("wealth.valuation", ALL),
        Grant("wealth.import", ALL),
        Grant("wealth.retirement_plan", ALL),
        # Years are worked out from the plan; a person enters a year's own figures.
        Grant("wealth.retirement_year", ALL),
        # Deleting a month has the job work it out again from today's records (no restore: the
        # month is made anew).
        Grant("wealth.snapshot", ("read", "delete")),
    ),
    description="Keeps their own accounts, investments and debts; sees only their own.",
)

KEEPER = Role(
    "wealth.keeper",
    "Wealth bookkeeping",
    grants=(
        Grant("wealth.profile", ("read",)),
        Grant("wealth.account", ("read", "write")),
        Grant("wealth.liability", ("read", "write")),
        # Coins read from Kraken's ledger become instruments, transactions and valuations.
        Grant("wealth.instrument", ("read", "create", "write")),
        Grant("wealth.price", ("read", "create", "write")),
        Grant("wealth.transaction", ("read", "create")),
        Grant("wealth.position", ("read", "create", "write", "delete")),
        Grant("wealth.valuation", ("read", "create")),
        Grant("wealth.snapshot", ("read", "create", "write")),
        Grant("wealth.retirement_plan", ("read", "write")),
        Grant("wealth.retirement_year", ("read", "create", "write", "delete")),
    ),
    description="Reads prices and keeps positions and net worth up to date: for wealth's jobs.",
)


def _decimal(value: Any, field: str) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value).replace("'", "").replace(",", "."))
    except InvalidOperation as error:
        raise invalid(field, "A number.") from error


async def _repeat(run: ActionRun) -> ActionResult:
    """The same transaction again on another day: the monthly savings buy, with its own amount
    and quantity that day."""
    tx = run.record
    values: dict[str, Any] = {
        k: tx[k]
        for k in ("account", "kind", "instrument", "currency", "fee", "rate", "note")
        if tx.get(k) is not None
    }
    values["date"] = str(run.inputs["date"])
    amount = _decimal(run.inputs.get("amount"), "amount")
    quantity = _decimal(run.inputs.get("quantity"), "quantity")
    values["amount"] = str(amount) if amount is not None else tx["amount"]
    if quantity is not None:
        values["quantity"] = str(quantity)
    elif tx.get("quantity") is not None:
        values["quantity"] = tx["quantity"]
    if values.get("rate") is not None and str(tx["date"])[:10] != values["date"]:
        del values["rate"]  # another day's rate
    made = await Client(run.records).create("wealth.transaction", values)
    return ActionResult(message=f"Entered again for {made['date']}: see Transactions.")


async def drop_empty_positions(conn: AsyncConnection) -> None:
    """Before 0.1.5 a position stayed after its last transaction was deleted, and kept its
    instrument from being deleted. Such positions go now, as they would on such a delete."""
    await conn.execute(
        text(
            "UPDATE wealth.position p SET deleted = now(), deleted_by = p.owner"
            " WHERE p.deleted IS NULL AND NOT EXISTS (SELECT 1 FROM wealth.transaction t"
            " WHERE t.position = p.sys_id AND t.deleted IS NULL)"
        )
    )


async def round_snapshots(conn: AsyncConnection) -> None:
    """0.1.2 kept the months it worked out with every decimal of prices and rates in the split
    by kind; snapshots keep cents, like their money fields."""
    await conn.execute(
        text(
            "UPDATE wealth.snapshot SET by_kind = (SELECT jsonb_object_agg(key,"
            " to_jsonb(round(value::numeric, 2)::text)) FROM jsonb_each_text(by_kind))"
            " WHERE deleted IS NULL AND by_kind IS NOT NULL AND by_kind <> '{}'::jsonb"
        )
    )


module = Module(
    id="wealth",
    name="Wealth",
    publisher="p42",
    version=package_version("p42cloud-wealth"),
    depends_on={"sys": ">=0.59,<1"},
    tables=TABLES,
    roles=(USER, KEEPER),
    hooks=(*HOOKS, *retirement.HOOKS),
    migrations=(
        Migration("0.1.3", round_snapshots),
        Migration("0.1.5", drop_empty_positions),
    ),
    docs=Path(__file__).parent / "docs",
    translations=Path(__file__).parent / "translations",
    description="Your accounts, investments and debts, and your net worth.",
    category="Finance",
    icon="account_balance_wallet",
    connection_types=(prices.YAHOO_TYPE, prices.KRAKEN_TYPE, ledger.KRAKEN_ACCOUNT),
    routes=(*ROUTES, retirement.ROUTE),
    widgets=(*WIDGETS, retirement.WIDGET),
    actions=(
        UIAction(
            "repeat",
            "wealth.transaction",
            "Repeat",
            places=("form_button", "list_row"),
            icon="event_repeat",
            operation="read",
            inputs=(
                ActionInput("date", "Date", "date"),
                ActionInput(
                    "amount", "Amount (empty: the same)", required=False, options={"max_length": 30}
                ),
                ActionInput(
                    "quantity",
                    "Quantity (empty: the same)",
                    required=False,
                    options={"max_length": 30},
                ),
            ),
            handler=_repeat,
        ),
        UIAction(
            "check_import",
            "wealth.import",
            "Check",
            places=("form_button",),
            icon="fact_check",
            operation="write",
            condition={"field": "state", "op": "ne", "value": "imported"},
            handler=parqet.check,
        ),
        UIAction(
            "run_import",
            "wealth.import",
            "Import",
            places=("form_button",),
            icon="upload",
            operation="write",
            condition={"field": "state", "op": "eq", "value": "checked"},
            handler=parqet.run_import,
        ),
    ),
    jobs=(
        Job("prices", "Read prices", prices.run, timeout=600, retries=1),
        Job("snapshot", "Record net worth", networth.run, timeout=300),
        Job("kraken", "Read Kraken ledgers", ledger.run, timeout=900),
        Job("retirement", "Work out retirement plans", retirement.run, timeout=300),
    ),
    schedules=(
        Schedule("prices", "Prices, weekday evenings", "prices", "30 21 * * 1-5"),
        Schedule("snapshot", "Net worth, daily", "snapshot", "15 23 * * *"),
        Schedule("kraken", "Kraken ledgers, hourly", "kraken", "40 * * * *"),
        Schedule("retirement", "Retirement plans, daily", "retirement", "30 23 * * *"),
    ),
    views=(
        ListView(
            "wealth.account",
            ("name", "kind", "institution", "value", "invested", "gain", "gain_percent", "closed"),
            sort=("name",),
            search=("name", "institution"),
        ),
        ListView(
            "wealth.liability",
            ("name", "kind", "lender", "rate", "fixed_until", "balance", "valued_on"),
            sort=("name",),
            search=("name", "lender"),
        ),
        ListView(
            "wealth.instrument",
            (
                "name",
                "kind",
                "isin",
                "exchange",
                "currency",
                "price_source",
                "last_price",
                "last_price_on",
            ),
            sort=("name",),
            search=("name", "isin", "ticker", "symbol"),
        ),
        ListView(
            "wealth.price",
            ("instrument", "date", "price", "currency", "origin"),
            sort=("-date",),
            searchable=False,
        ),
        ListView(
            "wealth.transaction",
            ("date", "account", "kind", "instrument", "quantity", "price", "amount", "currency"),
            sort=("-date",),
            search=("note",),
        ),
        ListView(
            "wealth.position",
            (
                "instrument",
                "account",
                "quantity",
                "cost_basis",
                "value_own",
                "gain",
                "gain_percent",
                "price_on",
            ),
            sort=("instrument",),
            searchable=False,
        ),
        ListView(
            "wealth.valuation",
            ("date", "account", "liability", "value", "currency", "origin"),
            sort=("-date",),
            searchable=False,
        ),
        ListView(
            "wealth.snapshot",
            ("month", "assets", "liabilities", "net_worth", "currency"),
            sort=("-month",),
            searchable=False,
        ),
        ListView("wealth.profile", ("currency",), searchable=False),
        ListView(
            "wealth.retirement_plan",
            ("name", "target_amount", "target_year", "balance_now", "at_target", "gap"),
            sort=("name",),
            searchable=False,
        ),
        ListView(
            "wealth.retirement_year",
            ("year", "opening", "paid", "growth", "closing", "actual", "real"),
            sort=("year",),
            searchable=False,
        ),
        ListView(
            "wealth.import",
            ("created", "account", "state", "added", "skipped", "refused"),
            sort=("-created",),
            searchable=False,
        ),
    ),
    forms=(
        FormView(
            "wealth.retirement_plan",
            (
                FormSection("Plan", ("name", "currency", "start_year", "start_amount")),
                FormSection("Each year", ("contribution", "rate", "inflation", "horizon")),
                FormSection(
                    "Target and payout", ("target_amount", "target_year", "payout_from", "payout")
                ),
                FormSection("Accounts", ("pension", "pillar3a", "securities")),
                FormSection("Where it stands", ("balance_now", "at_target", "gap")),
                FormSection("Note", ("note",)),
            ),
            related=(RelatedList("wealth.retirement_year", "plan"),),
        ),
        FormView(
            "wealth.retirement_year",
            (
                FormSection("Year", ("plan", "year")),
                FormSection(
                    "This year's own figures", ("contribution", "rate", "actual_by_hand", "note")
                ),
                FormSection(
                    "Worked out",
                    (
                        "opening",
                        "paid",
                        "growth",
                        "closing",
                        "actual",
                        "real",
                        "payout",
                        "currency",
                    ),
                ),
            ),
        ),
        FormView(
            "wealth.import",
            (
                FormSection("Import", ("account", "csv")),
                FormSection("Result", ("state", "added", "skipped", "refused", "result")),
            ),
        ),
        FormView(
            "wealth.account",
            (
                FormSection("Account", ("name", "kind", "institution", "currency", "in_net_worth")),
                FormSection("Dates", ("opened", "closed")),
                FormSection(
                    "Value",
                    (
                        "value",
                        "positions_value",
                        "other_value",
                        "other_valued_on",
                        "reporting_currency",
                    ),
                ),
                FormSection(
                    "Invested and gain",
                    (
                        "invested",
                        "holdings_cost",
                        "paid_in",
                        "deposits",
                        "withdrawals",
                        "gain",
                        "gain_percent",
                    ),
                ),
                FormSection("Kraken", ("kraken", "synced", "sync_note")),
                FormSection("Note", ("note",)),
            ),
            related=(
                RelatedList("wealth.position", "account"),
                RelatedList("wealth.transaction", "account"),
                RelatedList("wealth.valuation", "account"),
            ),
        ),
        FormView(
            "wealth.liability",
            (
                FormSection("Debt", ("name", "kind", "lender", "currency", "secured_by")),
                FormSection("Terms", ("rate", "fixed_until", "amortisation")),
                FormSection("Owed", ("balance", "balance_own", "valued_on")),
                FormSection("Note", ("note",)),
            ),
            related=(RelatedList("wealth.valuation", "liability"),),
        ),
        FormView(
            "wealth.instrument",
            (
                FormSection(
                    "Instrument", ("name", "kind", "isin", "ticker", "exchange", "currency")
                ),
                FormSection(
                    "Prices",
                    ("price_source", "symbol", "last_price", "last_price_on", "price_problem"),
                ),
                FormSection("Note", ("note",)),
            ),
            related=(RelatedList("wealth.price", "instrument"),),
        ),
        FormView(
            "wealth.transaction",
            (
                FormSection("Transaction", ("account", "kind", "date", "instrument")),
                FormSection(
                    "Amounts", ("quantity", "price", "amount", "fee", "tax", "currency", "rate")
                ),
                FormSection(
                    "In my currency", ("amount_own", "fee_own", "tax_own", "reporting_currency")
                ),
                FormSection("More", ("note", "position", "origin")),
            ),
        ),
        FormView(
            "wealth.position",
            (
                FormSection("Position", ("instrument", "account", "quantity", "problem")),
                FormSection("Cost", ("average_cost", "cost_basis", "realised", "income")),
                FormSection(
                    "Value",
                    ("last_price", "price_on", "value", "value_own", "gain", "gain_percent"),
                ),
            ),
            related=(RelatedList("wealth.transaction", "position"),),
        ),
    ),
    navigation=(
        Section(
            "Wealth",
            (
                Item(
                    "dashboard",
                    "Dashboard",
                    kind="page",
                    path="/dashboard/wealth",
                    icon="monitoring",
                ),
                Item(
                    "accounts",
                    "Accounts",
                    "wealth.account",
                    icon="account_balance",
                    keywords=("bank", "depot", "pension", "net worth"),
                ),
                Item(
                    "transactions",
                    "Transactions",
                    "wealth.transaction",
                    icon="receipt_long",
                    keywords=("buy", "sell", "dividend"),
                ),
                Item(
                    "positions",
                    "Positions",
                    "wealth.position",
                    icon="pie_chart",
                    keywords=("holdings", "portfolio"),
                ),
                Item(
                    "debts",
                    "Debts",
                    "wealth.liability",
                    icon="real_estate_agent",
                    keywords=("mortgage", "loan"),
                ),
                Item("valuations", "Valuations", "wealth.valuation", icon="price_check"),
                Item(
                    "instruments",
                    "Instruments",
                    "wealth.instrument",
                    icon="show_chart",
                    keywords=("etf", "stock", "isin", "crypto"),
                ),
                Item("prices", "Prices", "wealth.price", icon="timeline"),
                Item("snapshots", "Net worth by month", "wealth.snapshot", icon="insights"),
                Item("settings", "My currency", "wealth.profile", icon="settings"),
                Item(
                    "retirement",
                    "Retirement plans",
                    "wealth.retirement_plan",
                    icon="beach_access",
                    keywords=("pension", "retire", "projection"),
                ),
                Item(
                    "imports",
                    "Imports from Parqet",
                    "wealth.import",
                    icon="upload_file",
                    keywords=("parqet", "csv", "history"),
                ),
                Item(
                    "new_transaction",
                    "New transaction",
                    "wealth.transaction",
                    kind="create",
                    icon="add",
                ),
            ),
        ),
    ),
)
