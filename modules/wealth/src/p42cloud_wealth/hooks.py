"""What holds when wealth's records change.

Records are their maker's. Worked-out fields are never taken as sent: a position works its
numbers out from its transactions on every save, an account its other value from its newest
valuation, a debt its balance; saving one again (a "touch") is how a change elsewhere reaches it.
"""

from contextlib import suppress
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from p42cloud.sdk import Change, Client, FieldError, Problem, TableHook

from p42cloud_wealth.book import books, number
from p42cloud_wealth.models import UNITS
from p42cloud_wealth.paging import every


def invalid(field: str, message: str) -> Problem:
    return Problem(
        422,
        "validation",
        "Some fields aren't valid.",
        errors=[FieldError(field, "invalid", message)],
    )


def by_keeper(change: Change) -> bool:
    """The module's jobs (its service account), not a person. Administrators may write
    snapshots too, but stay a person (their records are theirs): they're told apart by what
    only they may do, change settings."""
    access = change.records.access
    return bool(access.of("wealth.snapshot", "create")) and not access.of("sys.setting", "write")


def _day(value: Any) -> date | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


async def currency_of(client: Client, person: Any) -> str:
    """The person's currency: their wealth settings', else the installation's main currency."""
    found = await client.list(
        "wealth.profile", where={"field": "owner", "op": "eq", "value": str(person)}, limit=1
    )
    if found["records"]:
        return str(found["records"][0]["currency"])
    return str(await client.setting("sys.main_currency"))


async def in_currency(
    client: Client, amount: Decimal, source: str, target: str, on: date | None
) -> Decimal:
    if source == target:
        return amount
    return Decimal(await client.convert(amount, source, target, on=on))


async def touch(client: Client, table: str, sys_id: Any) -> None:
    """Saves a record again, so it works its fields out afresh."""
    if not sys_id:
        return
    found = await client.get(table, str(sys_id))
    await client.update(table, str(sys_id), {"owner": found["owner"]}, found["_etag"])


def _owner(change: Change, current: dict[str, Any]) -> Any:
    """Whose record it is: kept as it was; a new one is its maker's (or, made by the module's
    jobs, whoever they name)."""
    if change.operation == "create":
        if not by_keeper(change):
            change.values["owner"] = change.person
        return change.values.get("owner")
    if "owner" in change.values and str(change.values["owner"]) != str(current.get("owner")):
        raise invalid("owner", "A record stays with its owner.")
    return current.get("owner")


async def _owners_only(change: Change) -> None:
    """Shared wealth records are for reading: changing them works with the owner's currency and
    settings, which the person they're shared with doesn't see."""
    if change.operation == "create" or change.sys_id is None or by_keeper(change):
        return
    found = await Client.of(change).get(change.table.key, str(change.sys_id))
    if str(found.get("owner")) != str(change.person):
        raise Problem(403, "not_owner", "Only the owner changes it; it's shared for reading.")


# ---- settings ----


async def _check_profile(change: Change) -> None:
    if change.operation in ("delete", "restore"):
        return
    current = await _current_of(change, "wealth.profile")
    owner = _owner(change, current)
    if (
        change.operation == "write"
        and "currency" in change.values
        and str(change.values["currency"]) != str(current.get("currency"))
    ):
        client = Client.of(change)
        accounts = await client.list(
            "wealth.account", where={"field": "owner", "op": "eq", "value": str(owner)}, limit=1
        )
        if accounts["records"]:
            raise invalid("currency", "Your currency can't change once you have accounts.")


async def _current_of(change: Change, table: str) -> dict[str, Any]:
    if change.operation == "create" or change.sys_id is None:
        return {}
    return await Client.of(change).get(table, change.sys_id)


# ---- accounts and debts ----


async def _newest_valuation(client: Client, field: str, sys_id: Any) -> dict[str, Any] | None:
    found = await client.list(
        "wealth.valuation",
        where={"field": field, "op": "eq", "value": str(sys_id)},
        sort=["-date", "-created"],
        limit=1,
    )
    return found["records"][0] if found["records"] else None


async def _check_account(change: Change) -> None:
    if change.operation in ("delete", "restore"):
        return
    client = Client.of(change)
    current = await _current_of(change, "wealth.account")
    owner = _owner(change, current)
    mine = current.get("reporting_currency") or await currency_of(client, owner)
    values = change.values
    values["reporting_currency"] = mine
    if change.operation == "create" and not values.get("currency"):
        values["currency"] = mine
    if not by_keeper(change):
        for field in ("synced_until", "synced", "sync_note"):
            values.pop(field, None)
        if values.get("kraken"):
            await _check_kraken(client, values["kraken"])
    merged = current | values
    opened, closed = _day(merged.get("opened")), _day(merged.get("closed"))
    if opened and closed and closed < opened:
        raise invalid("closed", "Closed after it was opened.")
    newest = await _newest_valuation(client, "account", change.sys_id) if change.sys_id else None
    if newest is None:
        values["other_value"] = None
        values["other_valued_on"] = None
        return
    on = _day(newest["date"])
    values["other_value"] = str(
        await _converted(client, number(newest["value"]), str(newest["currency"]), mine, on)
    )
    values["other_valued_on"] = str(on)


async def _check_kraken(client: Client, connection: Any) -> None:
    """One of the person's own connections (they read only their own), for Kraken's ledger."""
    try:
        found = await client.get("sys.connection", str(connection))
    except Problem as problem:
        raise invalid("kraken", "One of your own connections.") from problem
    if found.get("type") != "wealth.kraken":
        raise invalid("kraken", "A connection of the type Kraken account (read only).")


async def _check_import(change: Change) -> None:
    """An import is its maker's; what it found is written by its actions only, and an
    imported one stays as it is."""
    current = await _current_of(change, "wealth.import")
    _owner(change, current)
    if change.operation == "create":
        await Client.of(change).get("wealth.account", str(change.values.get("account")))
        for field in ("state", "added", "skipped", "refused", "result"):
            change.values.pop(field, None)
        return
    if change.operation == "write" and {"csv", "account"} & change.values.keys():
        if current.get("state") == "imported":
            raise invalid("csv", "This import is done; make a new one for another file.")
        change.values["state"] = "new"  # check it again


async def _converted(
    client: Client, amount: Decimal, source: str, target: str, on: date | None
) -> Decimal:
    try:
        return await in_currency(client, amount, source, target, on)
    except Problem as problem:
        raise invalid("currency", problem.title) from problem


async def _check_liability(change: Change) -> None:
    if change.operation in ("delete", "restore"):
        return
    client = Client.of(change)
    current = await _current_of(change, "wealth.liability")
    owner = _owner(change, current)
    mine = current.get("reporting_currency") or await currency_of(client, owner)
    values = change.values
    values["reporting_currency"] = mine
    if change.operation == "create" and not values.get("currency"):
        values["currency"] = mine
    if values.get("secured_by"):
        await client.get("wealth.account", str(values["secured_by"]))  # one of theirs
    newest = await _newest_valuation(client, "liability", change.sys_id) if change.sys_id else None
    if newest is None:
        values |= {"balance": None, "balance_own": None, "valued_on": None}
        return
    on = _day(newest["date"])
    currency = str((current | values).get("currency"))
    owed = await _converted(client, number(newest["value"]), str(newest["currency"]), currency, on)
    values["balance"] = str(owed)
    values["balance_own"] = str(await _converted(client, owed, currency, mine, on))
    values["valued_on"] = str(on)


# ---- valuations ----


async def _check_valuation(change: Change) -> None:
    client = Client.of(change)
    current = await _current_of(change, "wealth.valuation")
    if change.operation in ("delete", "restore"):
        # For the after hook: the record may no longer be readable then.
        change.values["account"] = current.get("account")
        change.values["liability"] = current.get("liability")
        return
    _owner(change, current)
    merged = current | change.values
    if bool(merged.get("account")) == bool(merged.get("liability")):
        raise invalid("account", "Either an account or a debt.")
    target = (
        await client.get("wealth.account", str(merged["account"]))
        if merged.get("account")
        else await client.get("wealth.liability", str(merged["liability"]))
    )
    if not merged.get("currency"):
        change.values["currency"] = target["currency"]


async def _after_valuation(change: Change) -> None:
    client = Client.of(change)
    found = (
        change.values
        if change.operation in ("delete", "restore")
        else await client.get("wealth.valuation", str(change.sys_id))
    )
    if found.get("account"):
        await touch(client, "wealth.account", found["account"])
    if found.get("liability"):
        await touch(client, "wealth.liability", found["liability"])


# ---- transactions ----


def _decimal(values: dict[str, Any], field: str) -> Decimal | None:
    value = values.get(field)
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation as error:
        raise invalid(field, "A number.") from error


def _fill_amounts(values: dict[str, Any], kind: str) -> None:
    """Buy and sell: amount is quantity times price; given two, the third is worked out."""
    quantity = _decimal(values, "quantity")
    price = _decimal(values, "price")
    amount = _decimal(values, "amount")
    for field in ("quantity", "amount", "fee", "tax"):
        found = _decimal(values, field)
        if found is not None and found < 0:
            raise invalid(field, "Not below 0: the kind says which way it goes.")
    if kind in UNITS and kind != "dividend":
        if quantity is None or quantity <= 0:
            raise invalid("quantity", "How many: more than 0.")
        if amount is None and price is not None:
            values["amount"] = str(quantity * price)
        elif price is None and amount is not None:
            values["price"] = str(amount / quantity)
    if _decimal(values, "amount") is None and kind not in ("transfer_in", "transfer_out"):
        raise invalid("amount", "The amount.")


async def _position(client: Client, owner: Any, account: Any, instrument: Any) -> str:
    """The account's position in the instrument, made when it's the first."""
    found = await client.list(
        "wealth.position",
        where={
            "and": [
                {"field": "account", "op": "eq", "value": str(account)},
                {"field": "instrument", "op": "eq", "value": str(instrument)},
            ]
        },
        limit=1,
    )
    if found["records"]:
        return str(found["records"][0]["sys_id"])
    made = await client.create(
        "wealth.position", {"owner": owner, "account": account, "instrument": instrument}
    )
    return str(made["sys_id"])


async def _in_my_currency(
    client: Client, values: dict[str, Any], merged: dict[str, Any], mine: str
) -> None:
    currency = str(merged["currency"])
    on = _day(merged.get("date"))
    rate = _decimal(merged, "rate")
    if rate is None and currency != mine:
        try:
            rate = Decimal(await client.convert(1, currency, mine, on=on))
        except Problem as problem:
            raise invalid("rate", f"{problem.title} Enter the rate.") from problem
    for field in ("amount", "fee", "tax"):
        found = _decimal(merged, field)
        values[f"{field}_own"] = None if found is None else str(found * (rate or Decimal(1)))


def _stays_in_its_position(values: dict[str, Any], current: dict[str, Any]) -> None:
    """A transaction doesn't move to another position: its old one would keep counting it."""
    for field in ("account", "instrument"):
        if field in values and str(values[field] or "") != str(current.get(field) or ""):
            raise invalid(field, "Delete the transaction and enter it again instead.")
    kind = values.get("kind", current.get("kind"))
    if (kind in UNITS) != (current.get("kind") in UNITS):
        raise invalid("kind", "Delete the transaction and enter it again instead.")


async def _check_transaction(change: Change) -> None:
    client = Client.of(change)
    current = await _current_of(change, "wealth.transaction")
    if change.operation in ("delete", "restore"):
        change.values["position"] = current.get("position")  # for the after hook
        return
    owner = _owner(change, current)
    values = change.values
    if change.operation == "create" and not by_keeper(change):
        # A person's Parqet import keeps where its rows came from (their own records).
        imported = values.get("origin") == "parqet" and str(
            values.get("outside_id") or ""
        ).startswith("parqet:")
        if not imported:
            values["origin"] = "manual"
            values.pop("outside_id", None)
    if change.operation == "write":
        _stays_in_its_position(values, current)
    merged = current | values
    kind = str(merged.get("kind"))
    account = await client.get("wealth.account", str(merged["account"]))  # one of theirs
    if kind in UNITS and not merged.get("instrument"):
        raise invalid("instrument", "What was bought, sold or paid out.")
    if kind not in UNITS:
        values["instrument"] = None
        values["quantity"] = None
        values["price"] = None
    if not merged.get("currency"):
        values["currency"] = account["currency"]
    filled = merged | values
    _fill_amounts(filled, kind)
    for field in ("amount", "price"):
        if filled.get(field) != (merged | values).get(field):
            values[field] = filled[field]
    mine = account["reporting_currency"] or await currency_of(client, owner)
    values["reporting_currency"] = mine
    await _in_my_currency(client, values, merged | values, mine)
    quantity = _decimal(merged | values, "quantity") or Decimal(0)
    values["units"] = str(quantity * UNITS.get(kind, 0)) if kind in UNITS else None
    values["position"] = (
        await _position(client, owner, account["sys_id"], merged["instrument"])
        if kind in UNITS
        else None
    )


async def _after_transaction(change: Change) -> None:
    """The position works itself out again. Its last transaction deleted, it goes too (an
    instrument held nowhere can then be deleted); a transaction restored brings it back."""
    client = Client.of(change)
    position = change.values.get("position")
    if not position:
        return
    if change.operation == "restore":
        with suppress(Problem):  # not deleted: nothing to bring back
            await client.restore("wealth.position", str(position))
    if change.operation == "delete" and not await _transactions_of(client, position):
        found = await client.get("wealth.position", str(position))
        await client.delete("wealth.position", str(position), found["_etag"])
        return
    await touch(client, "wealth.position", position)


async def _transactions_of(client: Client, position: Any) -> list[dict[str, Any]]:
    found = await client.list(
        "wealth.transaction",
        where={"field": "position", "op": "eq", "value": str(position)},
        limit=1,
    )
    return found["records"]


# ---- positions ----


async def _check_position(change: Change) -> None:
    client = Client.of(change)
    if change.operation in ("delete", "restore"):
        # Deleted once no transaction is left, restored with one (by the transactions' hook).
        left = bool(await _transactions_of(client, change.sys_id))
        if not by_keeper(change) and left != (change.operation == "restore"):
            raise invalid("account", "A position goes with its transactions.")
        return
    current = await _current_of(change, "wealth.position")
    owner = _owner(change, current)
    values = change.values
    if change.operation == "write":
        for field in ("account", "instrument"):
            if field in values and str(values[field]) != str(current.get(field)):
                raise invalid(field, "A position stays with its account and instrument.")
    merged = current | values
    account = await client.get("wealth.account", str(merged["account"]))
    instrument = await client.get("wealth.instrument", str(merged["instrument"]))
    mine = str(account["reporting_currency"] or await currency_of(client, owner))
    transactions = (
        await every(
            client,
            "wealth.transaction",
            where={"field": "position", "op": "eq", "value": str(change.sys_id)},
        )
        if change.sys_id
        else []
    )
    found = books(transactions)
    values |= {
        "currency": instrument["currency"],
        "reporting_currency": mine,
        "quantity": str(found.quantity),
        "average_cost": None if found.average is None else str(found.average),
        "cost_basis": str(found.cost),
        "realised": str(found.realised),
        "income": str(found.income),
    }
    problems = list(found.problems)
    price = await latest_price(client, instrument["sys_id"])
    if price is None:
        values |= {"last_price": None, "price_on": None, "value": None, "value_own": None}
        if found.quantity > 0:
            problems.append("No price yet.")
    else:
        on = _day(price["date"])
        value = found.quantity * number(price["price"])
        values |= {"last_price": price["price"], "price_on": str(on), "value": str(value)}
        try:
            own = await in_currency(client, value, str(price["currency"]), mine, on)
            values["value_own"] = str(own)
        except Problem as problem:
            values["value_own"] = None
            problems.append(problem.title)
    values["problem"] = " ".join(problems) or None


async def latest_price(
    client: Client, instrument: Any, on: date | None = None
) -> dict[str, Any] | None:
    conditions: list[dict[str, Any]] = [
        {"field": "instrument", "op": "eq", "value": str(instrument)}
    ]
    if on is not None:
        conditions.append({"field": "date", "op": "lte", "value": str(on)})
    found = await client.list("wealth.price", where={"and": conditions}, sort=["-date"], limit=1)
    return found["records"][0] if found["records"] else None


# ---- instruments and prices ----


async def _check_instrument(change: Change) -> None:
    current = await _current_of(change, "wealth.instrument")
    if (
        change.operation in ("write", "delete", "restore")
        and not by_keeper(change)
        and str(current.get("created_by")) != str(change.person)
        and not change.records.access.of("sys.setting", "write")
    ):
        # Others' positions are priced by it: only whoever added it, or an administrator.
        raise invalid("name", "Only whoever added the instrument, or an administrator, changes it.")
    if change.operation in ("delete", "restore"):
        return  # still held or traded: the references refuse it
    values = change.values
    if values.get("isin"):
        isin = str(values["isin"]).strip().upper()
        if len(isin) != 12 or not isin[:2].isalpha() or not isin.isalnum():  # noqa: PLR2004
            raise invalid(
                "isin", "12 letters and digits, starting with the country, like IE00B3RBWM25."
            )
        values["isin"] = isin
    if values.get("symbol"):
        values["symbol"] = str(values["symbol"]).strip()
    merged = current | values
    if merged.get("price_source", "none") != "none" and not merged.get("symbol"):
        raise invalid("symbol", "The symbol at the price source.")


async def _check_price(change: Change) -> None:
    if change.operation in ("delete", "restore"):
        return
    merged = (await _current_of(change, "wealth.price")) | change.values
    if number(merged.get("price")) <= 0:
        raise invalid("price", "More than 0.")
    instrument = await Client.of(change).get("wealth.instrument", str(merged["instrument"]))
    if not merged.get("currency"):
        change.values["currency"] = instrument["currency"]
    elif str(merged["currency"]) != str(instrument["currency"]):
        raise invalid("currency", f"In the instrument's currency, {instrument['currency']}.")
    if change.operation == "create" and not by_keeper(change):
        change.values["origin"] = "manual"


async def _after_price(change: Change) -> None:
    """A price entered by hand values the person's own positions at once (the daily job
    values everyone's after it reads prices)."""
    if by_keeper(change):
        return
    client = Client.of(change)
    found = await client.get("wealth.price", str(change.sys_id))
    for position in await every(
        client,
        "wealth.position",
        where={
            "and": [
                {"field": "owner", "op": "eq", "value": str(change.person)},
                {"field": "instrument", "op": "eq", "value": str(found["instrument"])},
            ]
        },
    ):
        await touch(client, "wealth.position", position["sys_id"])


HOOKS = (
    *(
        TableHook(t, before=_owners_only)
        for t in (
            "wealth.account",
            "wealth.liability",
            "wealth.valuation",
            "wealth.transaction",
            "wealth.position",
            "wealth.import",
            "wealth.retirement_plan",
            "wealth.retirement_year",
        )
    ),
    TableHook("wealth.profile", before=_check_profile),
    TableHook("wealth.import", before=_check_import),
    TableHook("wealth.account", before=_check_account),
    TableHook("wealth.liability", before=_check_liability),
    TableHook("wealth.valuation", before=_check_valuation, after=_after_valuation),
    TableHook("wealth.transaction", before=_check_transaction, after=_after_transaction),
    TableHook("wealth.position", before=_check_position),
    TableHook("wealth.instrument", before=_check_instrument),
    TableHook("wealth.price", before=_check_price, after=_after_price),
)
