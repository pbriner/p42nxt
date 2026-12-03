"""A crypto account kept from Kraken's ledger: entries become transactions once each, the cash
becomes a valuation, and the coins are compared with Kraken's balance."""

import random
import string
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from p42cloud.sdk import Client
from p42cloud.sdk.testing import RunJob, StandIn

from p42cloud_wealth import ledger
from p42cloud_wealth.ledger import TYPE, asset
from tests.helpers import Acting, account, get, instrument, price, saver


def _at(day: int, second: int = 0) -> float:
    return datetime(2026, 1, day, 12, tzinfo=UTC).timestamp() + second


class FakeKraken:
    """Kraken's Assets, Ledgers (newest first, after `start`, from `ofs`) and Balance."""

    def __init__(self, coin: str) -> None:
        c = coin
        self.coin = coin
        self.rows: dict[str, dict[str, Any]] = {}
        self.balance: dict[str, str] = {}
        for key, refid, at, kind, sub, name, amount, fee in (
            ("L1", "D1", _at(2), "deposit", "", "ZCHF", "1000", "0"),
            ("L2", "T1", _at(3), "trade", "", "ZCHF", "-500", "2"),
            ("L3", "T1", _at(3), "trade", "", f"X{c}", "0.01", "0"),
            ("L4", "S1", _at(4), "staking", "", f"{c}.M", "0.0001", "0"),
            ("L5", "E1", _at(5), "earn", "allocation", f"X{c}", "-0.005", "0"),
            ("L6", "E1", _at(5, 1), "earn", "allocation", f"{c}.B", "0.005", "0"),
            ("L7", "W1", _at(6), "withdrawal", "", f"X{c}", "-0.002", "0.0001"),
            ("L8", "T2", _at(7), "trade", "", f"X{c}", "-0.001", "0"),
            ("L9", "T2", _at(7), "trade", "", "ZCHF", "60", "0.5"),
        ):
            self.add((key, refid, at, kind, sub, name, amount, fee))
        self.balance = {"ZCHF": "557.5", f"X{c}": "0.002", f"{c}.B": "0.005"}

    def add(self, row: tuple[str, str, float, str, str, str, str, str]) -> None:
        key, refid, at, kind, sub, name, amount, fee = row
        self.rows[key] = {
            "refid": refid,
            "time": at,
            "type": kind,
            "subtype": sub,
            "asset": name,
            "amount": amount,
            "fee": fee,
            "balance": "0",
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/0/public/Assets":
            c = self.coin
            names = {"ZCHF": "CHF", f"X{c}": c, f"{c}.M": f"{c}.M", f"{c}.B": f"{c}.B"}
            result: Any = {k: {"altname": v} for k, v in names.items()}
        elif path == "/0/private/Balance":
            assert request.headers["API-Key"] == "key"
            result = self.balance
        elif path == "/0/private/Ledgers":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            start = float(form.get("start", "0"))
            ofs = int(form.get("ofs", "0"))
            after = sorted(
                ((k, r) for k, r in self.rows.items() if r["time"] > start),
                key=lambda kr: (-kr[1]["time"], kr[0]),
            )
            result = {"ledger": dict(after[ofs : ofs + ledger.PAGE]), "count": len(after)}
        else:
            return httpx.Response(404)
        return httpx.Response(200, json={"error": [], "result": result})


def _coin() -> str:
    return "Q" + "".join(random.choices(string.ascii_uppercase, k=4))  # noqa: S311


async def _kraken_account(as_person: Acting, sam: str, **values: Any) -> dict[str, Any]:
    async with as_person(sam) as client:
        made = await client.create("sys.connection", {"type": TYPE, "label": "My Kraken"})
        for name, value in (("api_key", "key"), ("api_secret", "c2VjcmV0")):
            await client.create(
                "sys.connection_secret",
                {"connection": made["sys_id"], "name": name, "value": value},
            )
    return await account(
        as_person,
        sam,
        name="Kraken",
        kind="crypto",
        opened="2026-01-01",
        kraken=made["sys_id"],
        **values,
    )


async def _transactions(client: Client, depot: dict[str, Any]) -> list[dict[str, Any]]:
    found = await client.list(
        "wealth.transaction",
        where={"field": "account", "op": "eq", "value": depot["sys_id"]},
        sort=["date", "created"],
        limit=100,
    )
    return found["records"]


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger, "PAUSE", 0.0)


async def test_the_ledger_becomes_transactions_once(
    as_system: Acting,
    as_person: Acting,
    run_job: RunJob,
    stand_in: StandIn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coin = _coin()
    kraken = FakeKraken(coin)
    stand_in(TYPE, kraken)
    monkeypatch.setattr(ledger, "PAGE", 4)  # pages that split a trade's legs
    sam = await saver(as_system)
    held = await instrument(
        as_person, sam, name=coin, kind="crypto", price_source="kraken", symbol=f"{coin}CHF"
    )
    await price(as_person, sam, held["sys_id"], "2026-01-01", "50000")
    depot = await _kraken_account(as_person, sam)

    state, said = await run_job("wealth.kraken")
    assert state == "succeeded", said
    async with as_person(sam) as client:
        rows = await _transactions(client, depot)
    assert [(r["kind"], r["outside_id"]) for r in rows] == [
        ("deposit", "D1"),
        ("buy", "T1"),
        ("reward", "S1"),
        ("transfer_out", "W1"),
        ("sell", "T2"),
    ]
    assert {r["origin"] for r in rows} == {"kraken"}
    buy, reward, out, sale = rows[1], rows[2], rows[3], rows[4]
    assert buy["instrument"] == held["sys_id"]
    assert Decimal(buy["quantity"]) == Decimal("0.01")
    assert (Decimal(buy["amount"]), Decimal(buy["fee"])) == (500, 2)
    assert Decimal(reward["amount"]) == 5  # 0.0001 at that day's 50,000
    assert Decimal(out["quantity"]) == Decimal("0.0021")
    assert (Decimal(sale["amount"]), Decimal(sale["fee"])) == (60, Decimal("0.5"))

    found = await get(as_person, sam, "wealth.account", depot["sys_id"])
    assert Decimal(found["other_value"]) == Decimal("557.50")  # the cash on Kraken
    assert Decimal(found["invested"]) == 1000  # what was paid in, not that and the coins' cost
    assert "differs" not in found["sync_note"], found["sync_note"]
    assert found["synced"] is not None

    await run_job("wealth.kraken")  # nothing new: nothing twice
    async with as_person(sam) as client:
        assert len(await _transactions(client, depot)) == len(rows)
        valuations = await client.list(
            "wealth.valuation", where={"field": "account", "op": "eq", "value": depot["sys_id"]}
        )
    assert len(valuations["records"]) == 1  # the cash didn't change


async def test_what_kraken_holds_otherwise_is_shown(
    as_system: Acting, as_person: Acting, run_job: RunJob, stand_in: StandIn
) -> None:
    coin = _coin()
    kraken = FakeKraken(coin)
    kraken.balance[f"X{coin}"] = "0.5"
    stand_in(TYPE, kraken)
    sam = await saver(as_system)
    depot = await _kraken_account(as_person, sam)
    await run_job("wealth.kraken")
    found = await get(as_person, sam, "wealth.account", depot["sys_id"])
    assert f"{coin}: Kraken 0.505, here 0.007" in found["sync_note"]
    # A coin nobody priced yet gets an instrument priced from Kraken in the account's currency.
    async with as_person(sam) as client:
        made = await client.list(
            "wealth.instrument", where={"field": "symbol", "op": "eq", "value": f"{coin}CHF"}
        )
    assert made["records"][0]["price_source"] == "kraken"


async def test_only_ones_own_kraken_connection(as_system: Acting, as_person: Acting) -> None:
    sam, kim = await saver(as_system), await saver(as_system, "Kim")
    theirs = await _kraken_account(as_person, kim)
    with pytest.raises(Exception, match="valid"):
        await account(as_person, sam, name="Not mine", kind="crypto", kraken=theirs["kraken"])


def test_kraken_names_its_assets_its_own_way() -> None:
    names = {"XXBT": "XBT", "ZCHF": "CHF", "XETH": "ETH"}
    assert [asset(n, names) for n in ("XXBT", "XBT.M", "ZCHF", "DOT.S", "ETH2.S", "XETH")] == [
        "XBT",
        "XBT",
        "CHF",
        "DOT",
        "ETH",
        "ETH",
    ]
