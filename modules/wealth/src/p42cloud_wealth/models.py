"""Wealth's tables. Everything about a person's money is personal (only its owner sees it,
administrators included); instruments and their prices are shared, since everyone needs the same
list of what can be bought.

Amounts stay in their own currency, and each also in the owner's currency ("my currency",
`reporting_currency`), with the rate of its day: a currency's effect on a gain shows, and a total
never adds up different currencies.
"""

from p42cloud.sdk import (
    Boolean,
    Choice,
    Currency,
    Date,
    DateTime,
    Formula,
    Integer,
    Json,
    Money,
    Reference,
    Rollup,
    String,
    Table,
    Text,
)
from p42cloud.sdk import Decimal as Number

ACCOUNT_KINDS = {
    "bank": "Bank account",
    "securities": "Securities account",
    "pension": "Pension fund",
    "pillar3a": "Pillar 3a",
    "crypto": "Crypto",
    "real_estate": "Real estate",
    "vehicle": "Vehicle",
    "other": "Other",
}
INSTRUMENT_KINDS = {
    "equity_etf": "Equity ETF",
    "bond_etf": "Bond ETF",
    "fund": "Fund",
    "stock": "Stock",
    "crypto": "Crypto",
    "other": "Other",
}
TRANSACTION_KINDS = {
    "buy": "Buy",
    "sell": "Sell",
    "dividend": "Dividend",
    "interest": "Interest",
    "reward": "Reward",
    "deposit": "Deposit",
    "withdrawal": "Withdrawal",
    "fee": "Fee",
    "tax": "Tax",
    "transfer_in": "Transfer in",
    "transfer_out": "Transfer out",
}
# Kinds about an instrument, and how each changes the quantity held.
UNITS = {"buy": 1, "transfer_in": 1, "reward": 1, "sell": -1, "transfer_out": -1, "dividend": 0}
PRICE_SOURCES = {"none": "None (prices by hand)", "yahoo": "Yahoo", "kraken": "Kraken"}


PROFILE = Table(
    "profile",
    "Wealth settings",
    {
        "owner": Reference("Owner", "sys.person", required=True, unique=True),
        "currency": Currency(
            "My currency",
            required=True,
            help="What totals and net worth are shown in. Set it before your first account.",
        ),
    },
    label_plural="Wealth settings",
    owner="owner",
    display="currency",
)

_VALUE = "(coalesce(positions_value, 0) + coalesce(other_value, 0))"
# What went in: what was paid in where deposits are kept (a pillar 3a, Kraken, where buys spend
# the cash deposited: counting both would count it twice), else the holdings at cost.
_INVESTED = (
    "coalesce((coalesce(deposits, 0) - coalesce(withdrawals, 0)) * (deposits / deposits),"
    " holdings_cost, 0)"
)

ACCOUNT = Table(
    "account",
    "Account",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "name": String("Name", max_length=100, required=True),
        "kind": Choice("Kind", ACCOUNT_KINDS, required=True, default="securities"),
        "institution": String("Bank or provider", max_length=100),
        "currency": Currency("Currency", required=True),
        "opened": Date("Opened"),
        "closed": Date("Closed"),
        "in_net_worth": Boolean("Counts in net worth", required=True, default=True),
        "note": Text("Note"),
        # Kept from Kraken's ledger with the owner's own read-only key.
        "kraken": Reference(
            "Kraken connection",
            "sys.connection",
            on_delete="clear",
            help="Your read-only Kraken key: the account's transactions come from its ledger.",
        ),
        # Kraken's time of the last ledger entry read (its own number, kept exactly).
        "synced_until": String("Read until", max_length=40, read_only=True),
        "synced": DateTime("Last read from Kraken", read_only=True),
        "sync_note": Text("Kraken says", read_only=True),
        "reporting_currency": Currency("My currency", read_only=True),
        "positions_value": Rollup(
            "Holdings",
            "wealth.position",
            "account",
            field="value_own",
            currency_field="reporting_currency",
            read_only=True,
        ),
        # The newest valuation: cash, or the whole account when it holds no positions.
        "other_value": Money("Other value", currency_field="reporting_currency", read_only=True),
        "other_valued_on": Date("Other value on", read_only=True),
        "value": Formula(
            "Value",
            "coalesce(positions_value, 0) + coalesce(other_value, 0)",
            currency_field="reporting_currency",
        ),
        # What went in: the holdings at cost, and for accounts kept by valuations (a pillar 3a)
        # what was paid in. A formula can't name another formula, so each is spelt out.
        "holdings_cost": Rollup(
            "Holdings at cost",
            "wealth.position",
            "account",
            field="cost_basis",
            currency_field="reporting_currency",
            read_only=True,
        ),
        "deposits": Rollup(
            "Deposits",
            "wealth.transaction",
            "account",
            field="amount_own",
            where={"kind": "deposit"},
            currency_field="reporting_currency",
            read_only=True,
        ),
        "withdrawals": Rollup(
            "Withdrawals",
            "wealth.transaction",
            "account",
            field="amount_own",
            where={"kind": "withdrawal"},
            currency_field="reporting_currency",
            read_only=True,
        ),
        "paid_in": Formula(
            "Paid in",
            "coalesce(deposits, 0) - coalesce(withdrawals, 0)",
            currency_field="reporting_currency",
        ),
        "invested": Formula(
            "Invested",
            _INVESTED,
            currency_field="reporting_currency",
        ),
        # Times invested / invested: empty, not the whole value, when nothing went in.
        "gain": Formula(
            "Gain",
            f"({_VALUE} - {_INVESTED}) * (({_INVESTED}) / ({_INVESTED}))",
            currency_field="reporting_currency",
        ),
        "gain_percent": Formula(
            "Gain (%)", f"round(({_VALUE} - {_INVESTED}) / ({_INVESTED}) * 100, 2)"
        ),
    },
    label_plural="Accounts",
    owner="owner",
    display="name",
)

LIABILITY = Table(
    "liability",
    "Debt",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "name": String("Name", max_length=100, required=True),
        "kind": Choice(
            "Kind",
            {"mortgage": "Mortgage", "loan": "Loan", "other": "Other"},
            required=True,
            default="mortgage",
        ),
        "lender": String("Lender", max_length=100),
        "currency": Currency("Currency", required=True),
        "rate": Number("Interest rate (%)", precision=8, scale=3),
        "fixed_until": Date("Fixed until"),
        "amortisation": Money("Paid off a year", currency_field="currency"),
        "secured_by": Reference("Secured by", "wealth.account"),
        "note": Text("Note"),
        "reporting_currency": Currency("My currency", read_only=True),
        "balance": Money("Owed", currency_field="currency", read_only=True),
        "balance_own": Money(
            "Owed (my currency)", currency_field="reporting_currency", read_only=True
        ),
        "valued_on": Date("Owed on", read_only=True),
    },
    label_plural="Debts",
    owner="owner",
    display="name",
)

INSTRUMENT = Table(
    "instrument",
    "Instrument",
    {
        "name": String("Name", max_length=150, required=True),
        "kind": Choice("Kind", INSTRUMENT_KINDS, required=True, default="equity_etf"),
        "isin": String("ISIN", max_length=12),
        "ticker": String("Ticker", max_length=20),
        # The same fund on another exchange is another instrument, in that exchange's currency.
        "exchange": String("Exchange", max_length=40, help="Where you buy it, like SIX."),
        "currency": Currency("Priced in", required=True),
        "price_source": Choice("Price source", PRICE_SOURCES, required=True, default="none"),
        "symbol": String(
            "Symbol at the source",
            max_length=40,
            help="Yahoo: VWRL.SW for VWRL on SIX in CHF. Kraken: its pair, like XBTCHF.",
        ),
        "last_price": Number("Last price", precision=24, scale=8, read_only=True),
        "last_price_on": Date("Last price on", read_only=True),
        "price_problem": Text("Price problem", read_only=True),
        "note": Text("Note"),
    },
    label_plural="Instruments",
    display="name",
    unique_together=(("isin", "exchange"),),
)

PRICE_TABLE = Table(
    "price",
    "Price",
    {
        "instrument": Reference(
            "Instrument", "wealth.instrument", required=True, on_delete="cascade"
        ),
        "date": Date("Date", required=True),
        "price": Number("Price", precision=24, scale=8, required=True),
        "currency": Currency("Currency", required=True),
        "origin": Choice(
            "Source",
            {"manual": "By hand", **{k: v for k, v in PRICE_SOURCES.items() if k != "none"}},
            required=True,
            default="manual",
        ),
    },
    label_plural="Prices",
    display="date",
    unique_together=(("instrument", "date"),),
)

TRANSACTION = Table(
    "transaction",
    "Transaction",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "account": Reference("Account", "wealth.account", required=True),
        "kind": Choice("Kind", TRANSACTION_KINDS, required=True, default="buy"),
        "date": Date("Date", required=True),
        "instrument": Reference("Instrument", "wealth.instrument", on_delete="restrict"),
        "quantity": Number("Quantity", precision=28, scale=10),
        "price": Number("Price", precision=24, scale=8),
        "currency": Currency("Currency"),
        # Buy and sell: quantity times price, without fee and tax. Otherwise what came or went.
        "amount": Money("Amount", currency_field="currency"),
        "fee": Money("Fee", currency_field="currency"),
        "tax": Money("Tax", currency_field="currency"),
        "rate": Number(
            "Rate to my currency",
            precision=24,
            scale=8,
            help="Empty: the exchange rate of the day.",
        ),
        "note": Text("Note"),
        "position": Reference("Position", "wealth.position", read_only=True),
        "reporting_currency": Currency("My currency", read_only=True),
        "amount_own": Money(
            "Amount (my currency)", currency_field="reporting_currency", read_only=True
        ),
        "fee_own": Money("Fee (my currency)", currency_field="reporting_currency", read_only=True),
        "tax_own": Money("Tax (my currency)", currency_field="reporting_currency", read_only=True),
        "units": Number("Quantity change", precision=28, scale=10, read_only=True),
        "origin": Choice(
            "Source",
            {"manual": "By hand", "parqet": "Parqet", "kraken": "Kraken"},
            required=True,
            default="manual",
            read_only=True,
        ),
        "outside_id": String("Outside ID", max_length=100, read_only=True),
    },
    label_plural="Transactions",
    owner="owner",
    display="date",
    unique_together=(("account", "outside_id"),),
    belongs_to=("account",),
)

POSITION = Table(
    "position",
    "Position",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "account": Reference("Account", "wealth.account", required=True),
        "instrument": Reference(
            "Instrument", "wealth.instrument", required=True, on_delete="restrict"
        ),
        "currency": Currency("Priced in", read_only=True),
        "reporting_currency": Currency("My currency", read_only=True),
        "quantity": Number("Quantity", precision=28, scale=10, read_only=True),
        "average_cost": Money(
            "Average cost", currency_field="reporting_currency", scale=6, read_only=True
        ),
        "cost_basis": Money("Invested", currency_field="reporting_currency", read_only=True),
        "realised": Money("Realised gain", currency_field="reporting_currency", read_only=True),
        "income": Money(
            "Dividends and interest", currency_field="reporting_currency", read_only=True
        ),
        "last_price": Number("Last price", precision=24, scale=8, read_only=True),
        "price_on": Date("Price on", read_only=True),
        "value": Money("Value", currency_field="currency", read_only=True),
        "value_own": Money(
            "Value (my currency)", currency_field="reporting_currency", read_only=True
        ),
        "gain": Formula("Gain", "value_own - cost_basis", currency_field="reporting_currency"),
        "gain_percent": Formula(
            "Gain (%)", "round((value_own - cost_basis) / cost_basis * 100, 2)"
        ),
        "problem": Text("Problem", read_only=True),
    },
    label_plural="Positions",
    owner="owner",
    display="instrument",
    unique_together=(("account", "instrument"),),
    belongs_to=("account",),
)

VALUATION = Table(
    "valuation",
    "Valuation",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "account": Reference("Account", "wealth.account"),
        "liability": Reference("Debt", "wealth.liability"),
        "date": Date("Date", required=True),
        "value": Money("Value", currency_field="currency", required=True),
        "currency": Currency("Currency"),
        "origin": Choice(
            "Source",
            {"manual": "By hand", "statement": "Statement", "kraken": "Kraken"},
            required=True,
            default="manual",
        ),
        "note": Text("Note"),
    },
    label_plural="Valuations",
    owner="owner",
    display="date",
    # Shared with its account or debt.
    belongs_to=("account", "liability"),
)

SNAPSHOT = Table(
    "snapshot",
    "Net worth snapshot",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "month": Date("Month", required=True),
        "currency": Currency("Currency", required=True),
        "assets": Money("Assets", currency_field="currency", required=True),
        "liabilities": Money("Debts", currency_field="currency", required=True),
        "net_worth": Money("Net worth", currency_field="currency", required=True),
        "by_kind": Json("By account kind"),
    },
    label_plural="Net worth snapshots",
    owner="owner",
    display="month",
    unique_together=(("owner", "month"),),
)

# A Parqet export for one account, checked and then imported once (parqet.py).
IMPORT = Table(
    "import",
    "Import",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "account": Reference("Account", "wealth.account", required=True),
        "csv": Text(
            "Parqet CSV",
            required=True,
            help="Open Parqet's export and paste its whole content here.",
        ),
        "state": Choice(
            "State",
            {"new": "New", "checked": "Checked", "imported": "Imported"},
            required=True,
            default="new",
            read_only=True,
        ),
        "added": Integer("Added", read_only=True),
        "skipped": Integer("Skipped", read_only=True),
        "refused": Integer("Refused", read_only=True),
        "result": Text("Result", read_only=True),
    },
    label_plural="Imports",
    owner="owner",
    display="account",
    belongs_to=("account",),
)

# A retirement plan (retirement.py): its defaults, accounts and target; years worked out.
RETIREMENT_PLAN = Table(
    "retirement_plan",
    "Retirement plan",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "name": String("Name", max_length=100, required=True),
        "currency": Currency("Currency", required=True),
        "start_year": Integer("From year", required=True),
        "start_amount": Money("Balance at the start", currency_field="currency"),
        "contribution": Money(
            "Paid in a year", currency_field="currency", help="Goes in at the start of each year."
        ),
        "rate": Number("Return a year (%)", precision=6, scale=3),
        "target_amount": Money("Target", currency_field="currency"),
        "target_year": Integer("Target year"),
        "payout_from": Integer("Paid out from (year)"),
        "payout": Money("Paid out a year", currency_field="currency"),
        "horizon": Integer(
            "Years shown after the target", default=12, help="How far the plan looks ahead."
        ),
        "inflation": Number(
            "Inflation a year (%)",
            precision=6,
            scale=3,
            help="Shows future years also in today's money.",
        ),
        "pension": Reference("Pension fund account", "wealth.account", on_delete="clear"),
        "pillar3a": Reference("Pillar 3a account", "wealth.account", on_delete="clear"),
        "securities": Reference("Securities account", "wealth.account", on_delete="clear"),
        "balance_now": Money("Balance this year", currency_field="currency", read_only=True),
        "at_target": Money(
            "Projected at the target year", currency_field="currency", read_only=True
        ),
        "gap": Money("Short of the target", currency_field="currency", read_only=True),
        "note": Text("Note"),
    },
    label_plural="Retirement plans",
    owner="owner",
    display="name",
)

RETIREMENT_YEAR = Table(
    "retirement_year",
    "Plan year",
    {
        "owner": Reference("Owner", "sys.person", required=True),
        "plan": Reference("Plan", "wealth.retirement_plan", required=True, on_delete="cascade"),
        "year": Integer("Year", required=True),
        # Entered for this year, instead of the plan's.
        "contribution": Money(
            "Paid in (this year)",
            currency_field="currency",
            help="Empty: the plan's. Negative: taken out.",
        ),
        "rate": Number("Return (this year, %)", precision=6, scale=3),
        "actual_by_hand": Money(
            "Actual balance (by hand)",
            currency_field="currency",
            help="Only for a plan without accounts: the balance at the year's end.",
        ),
        "note": Text("Note"),
        # Worked out from the plan.
        "currency": Currency("Currency", read_only=True),
        "opening": Money("Start of year", currency_field="currency", read_only=True),
        "paid": Money("Paid in", currency_field="currency", read_only=True),
        "growth": Money("Return", currency_field="currency", read_only=True),
        "closing": Money("Projected", currency_field="currency", read_only=True),
        "actual": Money("Actual", currency_field="currency", read_only=True),
        "real": Money("In today's money", currency_field="currency", read_only=True),
        "payout": Boolean("Paying out", read_only=True, default=False),
    },
    label_plural="Plan years",
    owner="owner",
    display="year",
    unique_together=(("plan", "year"),),
    belongs_to=("plan",),
)

TABLES = (
    PROFILE,
    ACCOUNT,
    LIABILITY,
    INSTRUMENT,
    PRICE_TABLE,
    POSITION,
    TRANSACTION,
    VALUATION,
    SNAPSHOT,
    IMPORT,
    RETIREMENT_PLAN,
    RETIREMENT_YEAR,
)
