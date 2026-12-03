"""A crypto account kept from Kraken's ledger, with the person's own read-only key.

Each run reads the ledger entries after the last one read (the first run: since the account was
opened), oldest first, a page at a time. Entries become transactions with Kraken's reference as
the outside ID, so nothing is entered twice: a trade's two legs (or a "buy crypto" spend and
receive) a buy or a sale, fiat deposits and withdrawals deposits and withdrawals, coins sent in
or out transfers, staking and other rewards rewards (at that day's price). Moves within Kraken
(into or out of staking) change nothing. Afterwards the cash on Kraken becomes the account's
valuation, and the coins held are compared with Kraken's balances.
"""

import asyncio
import base64
import hashlib
import hmac
import time
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
from p42cloud.sdk import Client, ConnectionType, JobRun, Problem

from p42cloud_wealth.book import ZERO, number
from p42cloud_wealth.paging import every

TYPE = "wealth.kraken"
PAGE = 50  # Kraken's page of ledger entries
PAGES_PER_RUN = 20  # the rest waits for the next run (a run is one transaction)
# Seconds between pages: two calls each cost Kraken's rate counter 4 points, and the counter
# drops by a third of a point a second on the smallest tier.
PAUSE = 12.0
FIAT = frozenset({"CHF", "EUR", "USD", "GBP", "CAD", "JPY", "AUD"})
# Kraken's own names for some coins, as its pairs use them (XBTCHF) and as people know them.
SHOWN = {"XBT": "BTC", "XDG": "DOGE"}
_RENAMED = {"ETH2": "ETH", "XBT.M": "XBT"}
_SUFFIXES = (".S", ".M", ".B", ".F", ".P", ".T", ".HOLD")
_TRADES = frozenset({"trade", "spend", "receive"})
_INTERNAL = frozenset({"transfer", "margin", "rollover", "settled", "conversion"})
_REWARDS = frozenset({"staking", "dividend", "credit", "airdrop", "reward"})


class KrakenError(Exception):
    """Kraken answered with errors."""


def sign(request: httpx.Request, secrets: dict[str, str]) -> None:
    """Kraken's signature: HMAC-SHA512 with the decoded secret over the path and SHA-256 of the
    nonce followed by the body."""
    if not request.url.path.startswith("/0/private/"):
        return
    body = request.content.decode()
    nonce = parse_qs(body).get("nonce", [""])[0]
    digest = hashlib.sha256((nonce + body).encode()).digest()
    try:
        key = base64.b64decode(secrets.get("api_secret", ""), validate=True)
    except ValueError:
        key = b""  # Kraken refuses the signature, which says what's wrong
    mac = hmac.new(key, request.url.path.encode() + digest, hashlib.sha512)
    request.headers["API-Key"] = secrets.get("api_key", "")
    request.headers["API-Sign"] = base64.b64encode(mac.digest()).decode()


def _result(answer: httpx.Response) -> Any:
    answer.raise_for_status()
    body = cast(dict[str, Any], answer.json())
    errors = cast(list[str], body.get("error") or [])
    if errors:
        raise KrakenError(", ".join(errors))
    return body.get("result")


async def _private(http: httpx.AsyncClient, path: str, **form: str) -> Any:
    nonce = str(time.time_ns() // 1000)
    return _result(await http.post(f"/0/private/{path}", data={"nonce": nonce, **form}))


async def _check(http: httpx.AsyncClient) -> str:
    await _private(http, "Balance")
    return "Kraken accepts the key."


KRAKEN_ACCOUNT = ConnectionType(
    "kraken",
    "Kraken account (read only)",
    allowed_hosts=("api.kraken.com",),
    auth="signed",
    secrets=("api_key", "api_secret"),
    base_url="https://api.kraken.com",
    sign=sign,
    check=_check,
)


def asset(name: str, altnames: dict[str, str]) -> str:
    """Kraken's name for an asset as its pairs use it: XXBT, XBT.M and XBT all XBT; staked
    DOT.S is DOT."""
    named = altnames.get(name, name)
    named = _RENAMED.get(named, named)
    for suffix in _SUFFIXES:
        if named.endswith(suffix):
            named = named.removesuffix(suffix)
            break
    named = _RENAMED.get(named, named)
    if len(named) == 4 and named[0] in "XZ" and named[1:] in FIAT:  # noqa: PLR2004 - ZCHF
        named = named[1:]
    return named


async def altnames(http: httpx.AsyncClient) -> dict[str, str]:
    found = cast(dict[str, Any], _result(await http.get("/0/public/Assets")) or {})
    return {k: str(cast(dict[str, Any], v).get("altname") or k) for k, v in found.items()}


@dataclass(frozen=True)
class Entry:
    """One ledger entry, its asset as Kraken's pairs name it."""

    id: str
    refid: str
    at: float
    type: str
    subtype: str
    asset: str
    amount: Decimal
    fee: Decimal
    balance: Decimal

    @property
    def fiat(self) -> bool:
        return self.asset in FIAT

    @property
    def day(self) -> date:
        return datetime.fromtimestamp(self.at, tz=UTC).date()


def entries(ledger: dict[str, Any], names: dict[str, str]) -> list[Entry]:
    found = [
        Entry(
            id=key,
            refid=str(row.get("refid") or key),
            at=float(row.get("time") or 0),
            type=str(row.get("type") or ""),
            subtype=str(row.get("subtype") or ""),
            asset=asset(str(row.get("asset") or ""), names),
            amount=Decimal(str(row.get("amount") or "0")),
            fee=Decimal(str(row.get("fee") or "0")),
            balance=Decimal(str(row.get("balance") or "0")),
        )
        for key, row in ((k, cast(dict[str, Any], v)) for k, v in ledger.items())
    ]
    return sorted(found, key=lambda e: (e.at, e.id))


@dataclass
class Booking:
    """A transaction to enter (values for wealth.transaction, the coin it's about), or why not."""

    outside_id: str
    at: float
    values: dict[str, Any] = field(default_factory=dict[str, Any])
    coin: str | None = None
    skipped: str | None = None


def _trade(refid: str, legs: list[Entry]) -> Booking:
    fiat = [e for e in legs if e.fiat]
    coins = [e for e in legs if not e.fiat]
    at = max(e.at for e in legs)
    if len(fiat) != 1 or len(coins) != 1:
        kinds = "/".join(sorted(e.asset for e in legs))
        return Booking(refid, at, skipped=f"A trade between {kinds} isn't entered.")
    money, coin = fiat[0], coins[0]
    bought = coin.amount > 0
    quantity = coin.amount - coin.fee if bought else -coin.amount + coin.fee
    values = {
        "kind": "buy" if bought else "sell",
        "date": str(coin.day),
        "quantity": str(quantity),
        "amount": str(abs(money.amount)),
        "fee": str(money.fee),
        "currency": money.asset,
    }
    return Booking(refid, at, values, coin=coin.asset)


def _single(entry: Entry) -> Booking:
    out = entry.amount < 0
    if entry.type in ("deposit", "withdrawal"):
        if entry.fiat:
            values = {
                "kind": "withdrawal" if out else "deposit",
                "date": str(entry.day),
                "amount": str(abs(entry.amount)),
                "fee": str(entry.fee),
                "currency": entry.asset,
            }
            return Booking(entry.refid, entry.at, values)
        quantity = -entry.amount + entry.fee if out else entry.amount - entry.fee
        values = {
            "kind": "transfer_out" if out else "transfer_in",
            "date": str(entry.day),
            "quantity": str(quantity),
        }
        return Booking(entry.refid, entry.at, values, coin=entry.asset)
    reward = entry.type in _REWARDS or (entry.type == "earn" and entry.subtype == "reward")
    if reward and not out and not entry.fiat:
        values = {"kind": "reward", "date": str(entry.day), "quantity": str(entry.amount)}
        return Booking(entry.refid, entry.at, values, coin=entry.asset)
    if entry.type in _INTERNAL or entry.type == "earn":
        return Booking(entry.refid, entry.at, skipped="")  # within Kraken: changes nothing
    if entry.fiat and entry.amount != 0:
        values = {
            "kind": "fee" if out else "interest",
            "date": str(entry.day),
            "amount": str(abs(entry.amount)),
            "currency": entry.asset,
        }
        return Booking(entry.refid, entry.at, values)
    return Booking(entry.refid, entry.at, skipped=f"Kraken's {entry.type} isn't entered.")


def bookings(found: list[Entry], *, last_page: bool) -> list[Booking]:
    """The page's entries as bookings, oldest first. A trade whose other leg isn't on the page
    yet waits (it's read again from the next page or run)."""
    groups: dict[str, list[Entry]] = {}
    for entry in found:
        if entry.type in _TRADES:
            groups.setdefault(entry.refid, []).append(entry)
    made: list[Booking] = []
    waiting: float | None = None
    seen: set[str] = set()
    for entry in found:
        if entry.type not in _TRADES:
            made.append(_single(entry))
            continue
        if entry.refid in seen:
            continue
        seen.add(entry.refid)
        legs = groups[entry.refid]
        if len(legs) < 2:  # noqa: PLR2004 - a trade has two legs
            if not last_page:
                waiting = entry.at if waiting is None else min(waiting, entry.at)
            continue
        made.append(_trade(entry.refid, legs))
    if waiting is not None:
        made = [b for b in made if b.at < waiting]
    return made


def _floor(value: str | None, opened: Any) -> str:
    if value:
        return value
    if opened:
        day = date.fromisoformat(str(opened)[:10])
        return str(int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) - 1)
    return "0"


@dataclass
class Instruments:
    """Coins as wealth's instruments: the one priced from Kraken whose symbol names the coin
    (XBTCHF for XBT), else a new one in the account's currency."""

    client: Client
    currency: str
    known: dict[str, str] = field(default_factory=dict[str, str])
    prices: dict[str, tuple[list[str], list[dict[str, Any]]]] = field(
        default_factory=dict[str, tuple[list[str], list[dict[str, Any]]]]
    )

    async def load(self) -> None:
        for row in await every(
            self.client,
            "wealth.instrument",
            where={"field": "price_source", "op": "eq", "value": "kraken"},
        ):
            symbol = str(row.get("symbol") or "")
            for fiat in FIAT:
                if symbol.endswith(fiat) and len(symbol) > len(fiat):
                    self.known.setdefault(symbol.removesuffix(fiat), str(row["sys_id"]))

    async def of(self, coin: str) -> str:
        if coin not in self.known:
            shown = SHOWN.get(coin, coin)
            made = await self.client.create(
                "wealth.instrument",
                {
                    "name": shown,
                    "kind": "crypto",
                    "ticker": shown,
                    "currency": self.currency,
                    "price_source": "kraken",
                    "symbol": f"{coin}{self.currency}",
                },
            )
            self.known[coin] = str(made["sys_id"])
        return self.known[coin]

    async def value(self, instrument: str, quantity: Decimal, day: date) -> tuple[str, str]:
        """What a quantity was worth that day (the close then, else the nearest before); 0 in
        the account's currency when there's no price yet."""
        if instrument not in self.prices:
            rows = await every(
                self.client,
                "wealth.price",
                where={"field": "instrument", "op": "eq", "value": instrument},
                sort=["date"],
            )
            self.prices[instrument] = ([str(r["date"])[:10] for r in rows], rows)
        days, rows = self.prices[instrument]
        at = bisect_right(days, str(day))
        if not at:
            return "0", self.currency
        row = rows[at - 1]
        return str(quantity * number(row["price"])), str(row["currency"])


@dataclass
class Synced:
    known: set[str] = field(default_factory=set[str])  # outside IDs entered already
    added: int = 0
    skipped: list[str] = field(default_factory=list[str])
    more: bool = False


async def _enter(
    client: Client, account: dict[str, Any], coins: Instruments, made: list[Booking], synced: Synced
) -> None:
    for booking in made:
        if booking.skipped is not None:
            if booking.skipped:
                synced.skipped.append(booking.skipped)
            continue
        if booking.outside_id in synced.known:
            continue
        values = {
            **booking.values,
            "owner": account["owner"],
            "account": account["sys_id"],
            "origin": "kraken",
            "outside_id": booking.outside_id,
        }
        if booking.coin is not None:
            values["instrument"] = await coins.of(booking.coin)
        if values["kind"] == "reward":
            day = date.fromisoformat(str(values["date"]))
            amount, currency = await coins.value(
                str(values["instrument"]), Decimal(str(values["quantity"])), day
            )
            values |= {"amount": amount, "currency": currency}
        try:
            await client.create("wealth.transaction", values)
        except Problem as problem:
            synced.skipped.append(f"{booking.outside_id}: {problem.title}")
            continue
        synced.known.add(booking.outside_id)
        synced.added += 1


async def read_ledger(
    client: Client, http: httpx.AsyncClient, account: dict[str, Any], names: dict[str, str]
) -> Synced:
    """Enters what's new in the ledger since the account's last read, oldest first."""
    since = _floor(account.get("synced_until"), account.get("opened"))
    coins = Instruments(client, str(account["currency"]))
    await coins.load()
    synced = Synced()
    synced.known = {
        str(t["outside_id"])
        for t in await every(
            client,
            "wealth.transaction",
            where={
                "and": [
                    {"field": "account", "op": "eq", "value": str(account["sys_id"])},
                    {"field": "outside_id", "op": "not_empty"},
                ]
            },
        )
    }
    for page in range(PAGES_PER_RUN):
        if page:
            await asyncio.sleep(PAUSE)
        first = cast(dict[str, Any], await _private(http, "Ledgers", start=since))
        count = int(first.get("count") or 0)
        if count == 0:
            break
        answer = first
        if count > PAGE:  # the oldest page: Kraken answers newest first
            answer = cast(
                dict[str, Any],
                await _private(http, "Ledgers", start=since, ofs=str(count - PAGE)),
            )
        found = entries(cast(dict[str, Any], answer.get("ledger") or {}), names)
        last_page = count <= PAGE
        made = bookings(found, last_page=last_page)
        await _enter(client, account, coins, made, synced)
        newest = max((b.at for b in made), default=None)
        if newest is None:
            break  # a lone trade leg waiting for its other half
        since = repr(newest)
        account["synced_until"] = since  # kept even if Kraken stops answering later
        if last_page:
            break
    else:
        synced.more = True
    return synced


async def holdings_on_kraken(http: httpx.AsyncClient, names: dict[str, str]) -> dict[str, Decimal]:
    found = cast(dict[str, Any], await _private(http, "Balance") or {})
    held: dict[str, Decimal] = {}
    for name, amount in found.items():
        key = asset(name, names)
        held[key] = held.get(key, ZERO) + Decimal(str(amount))
    return held


async def _compare(client: Client, account: dict[str, Any], coins: dict[str, Decimal]) -> list[str]:
    """Coins where the account's positions and Kraken's balance differ."""
    instruments = {
        str(i["sys_id"]): str(i.get("symbol") or "")
        for i in await every(
            client,
            "wealth.instrument",
            where={"field": "price_source", "op": "eq", "value": "kraken"},
        )
    }
    here: dict[str, Decimal] = {}
    for position in await every(
        client,
        "wealth.position",
        where={"field": "account", "op": "eq", "value": str(account["sys_id"])},
    ):
        symbol = instruments.get(str(position["instrument"]), "")
        coin = next((symbol.removesuffix(f) for f in FIAT if symbol.endswith(f)), symbol)
        here[coin] = here.get(coin, ZERO) + number(position["quantity"])
    differences: list[str] = []
    for coin in sorted(set(here) | {c for c, q in coins.items() if q and c not in FIAT}):
        there, ours = coins.get(coin, ZERO), here.get(coin, ZERO)
        if abs(there - ours) > Decimal("0.00000001"):
            shown = SHOWN.get(coin, coin)
            differences.append(f"{shown}: Kraken {there.normalize()}, here {ours.normalize()}")
    return differences


async def _cash(
    client: Client, account: dict[str, Any], held: dict[str, Decimal], today: date
) -> None:
    """The cash on Kraken, in the account's currency, as its newest valuation (a new one only
    when it changed)."""
    currency = str(account["currency"])
    total = ZERO
    for name, amount in held.items():
        if name in FIAT and amount:
            total += (
                amount
                if name == currency
                else Decimal(await client.convert(str(amount), name, currency, on=today))
            )
    total = total.quantize(Decimal("0.01"))
    newest = await client.list(
        "wealth.valuation",
        where={"field": "account", "op": "eq", "value": str(account["sys_id"])},
        sort=["-date", "-created"],
        limit=1,
    )
    rows = newest["records"]
    if rows and number(rows[0]["value"]) == total and str(rows[0]["currency"]) == currency:
        return
    if not rows and total == 0:
        return
    await client.create(
        "wealth.valuation",
        {
            "owner": account["owner"],
            "account": account["sys_id"],
            "date": str(today),
            "value": str(total),
            "currency": currency,
            "origin": "kraken",
            "note": "Cash on Kraken",
        },
    )


async def sync(client: Client, account: dict[str, Any], today: date) -> str:
    """Reads one account's ledger and compares; what to tell its owner."""
    try:
        async with client.connection(
            TYPE, owner=account["owner"], connection=account["kraken"], acting=False
        ) as http:
            names = await altnames(http)
            synced = await read_ledger(client, http, account, names)
            held = await holdings_on_kraken(http, names)
            await _cash(client, account, held, today)
            differences = await _compare(client, account, held)
    except (KrakenError, httpx.HTTPError, Problem) as error:
        said = f"Kraken couldn't be read: {getattr(error, 'title', None) or error}"
        await _note(client, account, said)
        return said
    parts = [f"{synced.added} entered"]
    if synced.more:
        parts.append("more next run")
    if synced.skipped:
        parts.append(f"{len(synced.skipped)} not entered ({synced.skipped[0]})")
    if differences:
        parts.append("differs from Kraken: " + "; ".join(differences))
    said = ", ".join(parts) + "."
    await _note(client, account, said)
    return said


async def _note(client: Client, account: dict[str, Any], said: str) -> None:
    found = await client.get("wealth.account", str(account["sys_id"]))
    await client.update(
        "wealth.account",
        str(account["sys_id"]),
        {
            "synced_until": account.get("synced_until") or found.get("synced_until"),
            "synced": datetime.now(UTC).isoformat(),
            "sync_note": said[:1000],
        },
        found["_etag"],
    )


async def run(job: JobRun) -> str:
    client = Client(job.records)
    accounts = await every(
        client,
        "wealth.account",
        where={
            "and": [
                {"field": "kraken", "op": "not_empty"},
                {"field": "closed", "op": "empty"},
            ]
        },
    )
    said = [f"{a['name']}: {await sync(client, a, job.now.date())}" for a in accounts]
    return " ".join(said) if said else "No account is read from Kraken."
