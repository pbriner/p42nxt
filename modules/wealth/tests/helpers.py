"""What the wealth tests share: someone with the wealth role, an account, an instrument."""

import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from p42cloud.sdk import Client

Acting = Callable[..., AbstractAsyncContextManager[Client]]


async def saver(as_system: Acting, name: str = "Sam") -> str:
    """Someone holding the wealth role."""
    async with as_system() as client:
        role = await client.list(
            "sys.role", where={"field": "name", "op": "eq", "value": "wealth.user"}
        )
        group = await client.create("sys.group", {"name": f"Savers {uuid.uuid4().hex[:6]}"})
        await client.create(
            "sys.group_role", {"group": group["sys_id"], "role": role["records"][0]["sys_id"]}
        )
        person = await client.create("sys.person", {"name": f"{name} {uuid.uuid4().hex[:4]}"})
        await client.create(
            "sys.membership", {"group": group["sys_id"], "person": person["sys_id"]}
        )
    return str(person["sys_id"])


async def instrument(as_person: Acting, person: str, **values: Any) -> dict[str, Any]:
    base = {
        "name": f"Vanguard FTSE All-World {uuid.uuid4().hex[:4]}",
        "kind": "equity_etf",
        "exchange": "SIX",
        "currency": "CHF",
    }
    async with as_person(person) as client:
        return await client.create("wealth.instrument", base | values)


async def account(as_person: Acting, person: str, **values: Any) -> dict[str, Any]:
    async with as_person(person) as client:
        return await client.create(
            "wealth.account", {"name": "Saxo", "kind": "securities"} | values
        )


async def transaction(as_person: Acting, person: str, **values: Any) -> dict[str, Any]:
    async with as_person(person) as client:
        return await client.create("wealth.transaction", values)


async def get(as_person: Acting, person: str, table: str, sys_id: Any) -> dict[str, Any]:
    async with as_person(person) as client:
        return await client.get(table, str(sys_id))


async def price(as_person: Acting, person: str, instrument_id: Any, day: str, value: str) -> None:
    async with as_person(person) as client:
        await client.create(
            "wealth.price", {"instrument": instrument_id, "date": day, "price": value}
        )
