"""Importing an account's history from a Parqet export: checked first, imported once."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from p42cloud.sdk import Client, Problem

from p42cloud_wealth.parqet import Refused, line, rows
from tests.helpers import Acting, account, instrument, saver, transaction

HEADER = (
    "datetime;date;time;price;shares;amount;tax;fee;realizedgains;type;broker;assettype;"
    "identifier;wkn;originalcurrency;currency;fxrate;holding;holdingname;holdingnickname;"
    "exchange;avgholdingperiod;notes"
)


def _row(day: str, kind: str, isin: str, name: str, **v: str) -> str:
    return ";".join(
        [
            f"{day}T10:00:00.000Z",
            ".".join(reversed(day.split("-"))),
            "10:00",
            v.get("price", ""),
            v.get("shares", ""),
            v.get("amount", ""),
            v.get("tax", "0"),
            v.get("fee", "0"),
            "0",
            kind,
            "Saxo",
            v.get("asset", "Security"),
            isin,
            v.get("wkn", ""),
            "CHF",
            "CHF",
            "1",
            "h1",
            name,
            "",
            "SIX",
            "",
            v.get("notes", ""),
        ]
    )


def _csv(isin: str) -> str:
    return "\n".join(
        [
            HEADER,
            _row(
                "2021-08-10",
                "Buy",
                isin,
                "Test World UCITS ETF",
                price="100",
                shares="10",
                fee="5",
                amount="1005",
                wkn="TWLD",
            ),
            _row("2022-03-01", "Dividend", isin, "Test World UCITS ETF", amount="12,50", tax="3"),
            _row(
                "2023-05-02",
                "Sell",
                isin,
                "Test World UCITS ETF",
                price="120",
                shares="4",
                fee="5",
                amount="475",
            ),
            _row("2023-06-01", "Deposit", "", "", amount="1000"),
            _row("2023-06-02", "Split", isin, "Test World UCITS ETF", shares="2"),
            _row("2023-06-03", "Buy", "", "Nothing", price="1", shares="1"),
        ]
    )


async def _import(client: Client, depot: dict[str, Any], text: str) -> dict[str, Any]:
    return await client.create("wealth.import", {"account": depot["sys_id"], "csv": text})


async def test_a_parqet_export_is_checked_then_imported_once(
    as_system: Acting, as_person: Acting
) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam, name="Saxo")
    isin = "IE" + uuid.uuid4().hex[:10].upper()
    async with as_person(sam) as client:
        made = await _import(client, depot, _csv(isin))
        with pytest.raises(Problem):  # not before it's checked
            await client.action("wealth.import", made["sys_id"], "wealth.run_import")
        await client.action("wealth.import", made["sys_id"], "wealth.check_import")
        checked = await client.get("wealth.import", made["sys_id"])
        assert (checked["state"], checked["added"], checked["refused"]) == ("checked", 4, 2)
        assert "the kind Split isn't imported" in checked["result"]
        assert (await client.list("wealth.transaction"))["records"] == []  # a dry run

        await client.action("wealth.import", made["sys_id"], "wealth.run_import")
        done = await client.get("wealth.import", made["sys_id"])
        txs = (
            await client.list(
                "wealth.transaction",
                where={"field": "account", "op": "eq", "value": depot["sys_id"]},
                sort=["date"],
            )
        )["records"]
        held = (await client.list("wealth.position"))["records"]
        etf = await client.get("wealth.instrument", txs[0]["instrument"])

        again = await _import(client, depot, _csv(isin))
        await client.action("wealth.import", again["sys_id"], "wealth.check_import")
        second = await client.get("wealth.import", again["sys_id"])
    assert done["state"] == "imported" and done["added"] == 4
    assert [t["kind"] for t in txs] == ["buy", "dividend", "sell", "deposit"]
    assert {t["origin"] for t in txs} == {"parqet"}
    assert (Decimal(txs[0]["amount"]), Decimal(txs[0]["fee"])) == (1000, 5)
    assert (Decimal(txs[1]["amount"]), Decimal(txs[1]["tax"])) == (Decimal("12.5"), 3)
    assert Decimal(txs[2]["amount"]) == 480
    assert Decimal(held[0]["quantity"]) == 6
    assert (etf["isin"], etf["kind"], etf["ticker"]) == (isin, "equity_etf", "TWLD")
    assert (second["added"], second["skipped"]) == (0, 4)  # imported before


async def test_what_was_entered_by_hand_is_skipped(as_system: Acting, as_person: Acting) -> None:
    sam = await saver(as_system)
    depot = await account(as_person, sam)
    isin = "IE" + uuid.uuid4().hex[:10].upper()
    etf = await instrument(as_person, sam, isin=isin)
    await transaction(
        as_person,
        sam,
        account=depot["sys_id"],
        kind="buy",
        date="2021-08-10",
        instrument=etf["sys_id"],
        quantity="10",
        price="100",
        fee="5",
    )
    async with as_person(sam) as client:
        made = await _import(client, depot, _csv(isin))
        await client.action("wealth.import", made["sys_id"], "wealth.check_import")
        checked = await client.get("wealth.import", made["sys_id"])
    assert checked["skipped"] == 1 and "already entered" in checked["result"]


def test_parqet_rows_become_transactions() -> None:
    found = rows(
        "﻿"
        + HEADER
        + "\n"
        + _row("2024-01-05", "TransferIn", "BTC", "Bitcoin", shares="0,5", asset="Crypto")
    )
    made = line(2, found[0])
    assert made.values["kind"] == "transfer_in" and made.values["quantity"] == "0.5"
    assert made.asset_type == "crypto"
    with pytest.raises(Refused):
        line(3, found[0] | {"date": "someday", "datetime": ""})
