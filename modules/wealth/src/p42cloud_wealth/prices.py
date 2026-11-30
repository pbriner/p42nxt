"""Prices: read daily from public price feeds, through connections an administrator sets up
once for the installation (shared: nothing personal is sent, only the symbols).

Without a connection nothing reaches outside, and prices are entered by hand. An instrument's
price is taken only in its own currency: a feed answering in another one (a London listing in
pence) is refused, with the reason on the instrument, never converted behind its back.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from http import HTTPStatus
from typing import Any, cast

import httpx
from p42cloud.sdk import Client, ConnectionType, JobRun, Problem

from p42cloud_wealth.hooks import touch
from p42cloud_wealth.paging import every

YAHOO = "wealth.yahoo"
KRAKEN = "wealth.kraken_prices"
# Yahoo answers bare clients with "too many requests".
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; p42cloud)"}
FIRST = "10y"  # an instrument without prices yet gets its history
LATER = "1mo"


async def _check_yahoo(http: httpx.AsyncClient) -> str:
    closes = await yahoo_closes(http, "VWRL.SW", "5d")
    return f"Yahoo answers: VWRL on SIX, {len(closes[1])} day(s)."


async def _check_kraken(http: httpx.AsyncClient) -> str:
    closes = await kraken_closes(http, "XBTCHF")
    return f"Kraken answers: BTC / CHF, {len(closes)} day(s)."


YAHOO_TYPE = ConnectionType(
    "yahoo",
    "Yahoo prices",
    allowed_hosts=("query1.finance.yahoo.com", "query2.finance.yahoo.com"),
    base_url="https://query1.finance.yahoo.com",
    shared=True,
    check=_check_yahoo,
)
KRAKEN_TYPE = ConnectionType(
    "kraken_prices",
    "Kraken prices",
    allowed_hosts=("api.kraken.com",),
    base_url="https://api.kraken.com",
    shared=True,
    check=_check_kraken,
)


class PriceError(Exception):
    """The feed has no usable price for the symbol; the message says why."""


async def yahoo_closes(
    http: httpx.AsyncClient, symbol: str, range_: str
) -> tuple[str, list[tuple[date, Decimal]]]:
    """The currency and the daily closes of a symbol."""
    answer = await http.get(
        f"/v8/finance/chart/{symbol}",
        params={"interval": "1d", "range": range_},
        headers=HEADERS,
    )
    if answer.status_code == HTTPStatus.NOT_FOUND:
        raise PriceError(f"Yahoo doesn't know {symbol}.")
    answer.raise_for_status()
    body = cast(dict[str, Any], answer.json())
    chart = cast(dict[str, Any], body.get("chart") or {})
    results = cast(list[dict[str, Any]], chart.get("result") or [])
    if not results:
        raise PriceError(f"Yahoo has no prices for {symbol}.")
    found = results[0]
    currency = str(found.get("meta", {}).get("currency") or "")
    stamps = cast(list[int], found.get("timestamp") or [])
    quotes = cast(list[dict[str, Any]], found.get("indicators", {}).get("quote") or [{}])
    closes = cast(list[float | None], quotes[0].get("close") or [])
    days: dict[date, Decimal] = {}
    for stamp, close in zip(stamps, closes, strict=False):
        if close is not None:
            days[datetime.fromtimestamp(stamp, UTC).date()] = Decimal(str(close))
    return currency, sorted(days.items())


async def kraken_closes(http: httpx.AsyncClient, pair: str) -> list[tuple[date, Decimal]]:
    """Daily closes of a pair (Kraken gives the last 720 days)."""
    answer = await http.get("/0/public/OHLC", params={"pair": pair, "interval": "1440"})
    answer.raise_for_status()
    body = cast(dict[str, Any], answer.json())
    if body.get("error"):
        raise PriceError(f"Kraken: {', '.join(cast(list[str], body['error']))}")
    result = cast(dict[str, Any], body.get("result") or {})
    empty: list[list[Any]] = []
    rows = cast(list[list[Any]], next((v for k, v in result.items() if k != "last"), empty))
    return [(datetime.fromtimestamp(int(row[0]), UTC).date(), Decimal(str(row[4]))) for row in rows]


async def _closes(
    client: Client, instrument: dict[str, Any], first: bool
) -> list[tuple[date, Decimal]]:
    source, symbol = instrument["price_source"], str(instrument["symbol"])
    if source == "yahoo":
        async with client.connection(YAHOO) as http:
            currency, closes = await yahoo_closes(http, symbol, FIRST if first else LATER)
        if currency != instrument["currency"]:
            raise PriceError(
                f"Yahoo prices {symbol} in {currency or 'an unknown currency'}, not in"
                f" {instrument['currency']}: choose the listing in {instrument['currency']}."
            )
        return closes
    async with client.connection(KRAKEN) as http:
        closes = await kraken_closes(http, symbol)
    return closes if first else closes[-31:]


async def _store(
    client: Client, instrument: dict[str, Any], closes: list[tuple[date, Decimal]]
) -> int:
    known = {
        str(p["date"])[:10]: p
        for p in await every(
            client,
            "wealth.price",
            where={"field": "instrument", "op": "eq", "value": str(instrument["sys_id"])},
        )
    }
    stored = 0
    for day, close in closes:
        found = known.get(str(day))
        if found is None:
            await client.create(
                "wealth.price",
                {
                    "instrument": instrument["sys_id"],
                    "date": str(day),
                    "price": str(close),
                    "currency": instrument["currency"],
                    "origin": instrument["price_source"],
                },
            )
            stored += 1
        elif Decimal(str(found["price"])) != close and found["origin"] != "manual":
            # Today's close moves until the market closes; a price by hand stays.
            await client.update(
                "wealth.price", str(found["sys_id"]), {"price": str(close)}, found["_etag"]
            )
    return stored


async def refresh(client: Client, instrument: dict[str, Any]) -> str:
    """Reads one instrument's prices and brings its positions up to date."""
    first = not (
        await client.list(
            "wealth.price",
            where={"field": "instrument", "op": "eq", "value": str(instrument["sys_id"])},
            limit=1,
        )
    )["records"]
    try:
        closes = await _closes(client, instrument, first)
        if not closes:
            raise PriceError("The feed answered without prices.")
        stored = await _store(client, instrument, closes)
        problem, said = None, f"{instrument['name']}: {stored} new price(s)."
    except (PriceError, Problem, httpx.HTTPError) as error:
        problem = str(error) or type(error).__name__
        said = f"{instrument['name']}: {problem}"
        closes = []
    changes: dict[str, Any] = {"price_problem": problem}
    if closes:
        changes |= {"last_price": str(closes[-1][1]), "last_price_on": str(closes[-1][0])}
    await client.update(
        "wealth.instrument", str(instrument["sys_id"]), changes, instrument["_etag"]
    )
    for position in await every(
        client,
        "wealth.position",
        where={"field": "instrument", "op": "eq", "value": str(instrument["sys_id"])},
    ):
        await touch(client, "wealth.position", position["sys_id"])
    return said


async def run(job: JobRun) -> str:
    """Every instrument with a price source."""
    client = Client(job.records)
    instruments = await every(
        client,
        "wealth.instrument",
        where={"field": "price_source", "op": "ne", "value": "none"},
        sort=["name"],
    )
    if not instruments:
        return "No instrument has a price source."
    return " ".join([await refresh(client, i) for i in instruments])
