"""Sharing personal records: only a record's owner shares it, changes the share or ends it.

A share names the table and the record, and a person or one of the owner's sharing groups; the
system notes the owner on it. Which records anyone then sees is applied by the data layer
(data/access.py). A sharing group and its members are its owner's alone.
"""

from typing import Any

from sqlalchemy import text

from p42cloud.data.hooks import Change
from p42cloud.kernel.db import switch_role
from p42cloud.kernel.errors import FieldError, Problem

_TABLE_KEY = text('SELECT "schema" || \'.\' || name FROM sys."table" WHERE sys_id = :id')
_OWNER = text("SELECT sys.p42_owner_of(:table, :record)")


async def share(change: Change) -> None:
    conn = change.records.conn
    await switch_role(conn, "sys")
    before: dict[str, Any] = {}
    if change.sys_id is not None:
        found = (
            await conn.execute(
                text('SELECT "table", record FROM sys.share WHERE sys_id = :id'),
                {"id": change.sys_id},
            )
        ).first()
        before = dict(found._mapping) if found else {}  # pyright: ignore[reportPrivateUsage]
        if {"table", "record", "owner"} & change.values.keys():
            raise Problem(409, "fixed", "A share stays with its record; make a new one instead.")
    table = change.values.get("table", before.get("table"))
    record = change.values.get("record", before.get("record"))
    if table is None or record is None:
        return  # checking the values refuses it
    key = await conn.scalar(_TABLE_KEY, {"id": table})
    owner = await conn.scalar(_OWNER, {"table": key, "record": record})
    if owner is None:
        raise Problem(422, "not_personal", "Only records of personal tables are shared.")
    if not change.records.access.unrestricted and owner != change.records.situation.person:
        raise Problem(403, "not_owner", "Only the record's owner may share it.")
    if change.operation == "create":
        change.values["owner"] = owner
    await _check_shared_with(change, before, owner)


def _invalid(field: str, message: str) -> Problem:
    errors = [FieldError(field, "invalid", message)]
    return Problem(422, "validation", "Some fields aren't valid.", errors=errors)


async def _check_shared_with(change: Change, before: dict[str, Any], owner: Any) -> None:
    if change.operation not in ("create", "write"):
        return
    conn = change.records.conn
    if change.sys_id is not None and not {"person", "group"} & change.values.keys():
        return
    if change.sys_id is not None:
        found = (
            await conn.execute(
                text('SELECT person, "group" FROM sys.share WHERE sys_id = :id'),
                {"id": change.sys_id},
            )
        ).first()
        before = dict(found._mapping) if found else {}  # pyright: ignore[reportPrivateUsage]
    person = change.values.get("person", before.get("person"))
    group = change.values.get("group", before.get("group"))
    if (person is None) == (group is None):
        raise _invalid("person", "Share with a person or with one of your groups.")
    if group is not None:
        group_owner = await conn.scalar(_GROUP_OWNER, {"id": group})
        if group_owner != owner:
            raise _invalid("group", "Only your own sharing groups.")


_GROUP_OWNER = text("SELECT owner FROM sys.share_group WHERE sys_id = :id AND deleted IS NULL")


async def share_group(change: Change) -> None:
    """A sharing group is made for, and stays with, the person making it."""
    if change.operation == "create":
        change.values.setdefault("owner", change.person)
    elif "owner" in change.values:
        raise Problem(409, "fixed", "A sharing group stays with its owner.")


async def share_member(change: Change) -> None:
    """Members are the group owner's to add and remove; a member record is theirs too."""
    if change.operation not in ("create", "write"):
        return
    conn = change.records.conn
    await switch_role(conn, "sys")
    if change.operation == "write" and {"group", "owner"} & change.values.keys():
        raise Problem(409, "fixed", "A member stays in their group; add them to another instead.")
    if change.operation == "create":
        group_owner = await conn.scalar(_GROUP_OWNER, {"id": change.values.get("group")})
        if group_owner is None:
            raise _invalid("group", "No such sharing group.")
        change.values["owner"] = group_owner
