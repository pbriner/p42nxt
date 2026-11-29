"""Asking for a test copy (administrators, in the app) and making it (the updater on the machine,
through the command line); and, in the copy itself, the step after copying.

The app never makes the copy itself: starting containers needs control over Docker on the
machine, which the app must not have. Like updates, it records what administrators ask for; the
updater runs `deploy/clone.sh` and reports how it went. A copy holds the live installation's
data, personal data among it: only administrators ask, with the second factor again, each copy
is recorded here (and audited), and each has an end date.
"""

import contextlib
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from p42cloud.data.catalog import Catalog
from p42cloud.data.hooks import Change, TableHook
from p42cloud.kernel.errors import Problem
from p42cloud.kernel.secrets import SEALED
from p42cloud.security.access.guards import recently_verified
from p42cloud.services.notifications.service import send
from p42cloud.services.test_copies.models import FINAL, GONE, OPEN

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
KEPT_FOR = timedelta(days=14)  # a copy's end date, unless the request names one
LONGEST = timedelta(days=90)
REMIND_BEFORE = timedelta(days=2)
MAX_LOG = 20_000


def _check_until(until: Any) -> None:
    if isinstance(until, str):
        try:
            until = date.fromisoformat(until)
        except ValueError:
            return  # the field's own check says what's wrong
    if not isinstance(until, date):
        return
    today = datetime.now(UTC).date()
    if not today < until <= today + LONGEST:
        raise Problem(409, "until", f"A copy ends after today, at most {LONGEST.days} days on.")


async def _check_request(change: Change) -> None:
    """Administrators ask, with the second factor again; one copy at a time; a name of its own.
    Afterwards, a request can only be cancelled before it starts, and a copy that's ready can
    only be asked to be removed (the updater takes it away on the machine)."""
    recently_verified(change)
    conn = change.records.conn
    if change.operation in ("delete", "restore"):
        raise Problem(409, "kept", "Test copies are kept on record; cancel a request instead.")
    if change.operation == "create":
        unknown = set(change.sent) - {"name", "until", "keep_secrets"}
        if unknown:
            raise Problem(409, "set_by_updater", "Only the name, the end date and the secrets.")
        name = str(change.values.get("name") or "")
        if not NAME.match(name):
            raise Problem(409, "name", "A name of a-z, 0-9 and -, starting with a letter or digit.")
        change.values.setdefault("until", datetime.now(UTC).date() + KEPT_FOR)
        if change.values["until"] is None:
            change.values["until"] = datetime.now(UTC).date() + KEPT_FOR
        _check_until(change.values["until"])
        taken = await conn.scalar(
            text(
                "SELECT true FROM sys.test_copy WHERE name = :n AND deleted IS NULL"
                " AND state <> ALL(:gone)"
            ),
            {"n": name, "gone": list(GONE)},
        )
        if taken:
            raise Problem(409, "name_taken", f"There's a test copy named {name} already.")
        busy = await conn.scalar(
            text("SELECT true FROM sys.test_copy WHERE state = ANY(:o) AND deleted IS NULL"),
            {"o": list(OPEN)},
        )
        if busy:
            raise Problem(409, "one_at_a_time", "A test copy is requested or being made already.")
        change.values["requested_by"] = change.person
        change.values["state"] = "requested"
        return
    state = await conn.scalar(
        text("SELECT state FROM sys.test_copy WHERE sys_id = :i"), {"i": change.sys_id}
    )
    allowed = {"requested": "cancelled", "ready": "removing"}
    if state not in allowed or change.values != {"state": allowed[state]}:
        raise Problem(
            409,
            "set_by_updater",
            "A requested copy can only be cancelled, and a ready one removed.",
        )


HOOKS = (TableHook("sys.test_copy", before=_check_request),)


# ---- the updater's side (command line, as the owner) ----


async def due(conn: AsyncConnection) -> dict[str, Any] | None:
    """The copy to make now, if any."""
    found = (
        await conn.execute(
            text(
                "SELECT sys_id, name, until, keep_secrets FROM sys.test_copy"
                " WHERE state = 'requested' AND deleted IS NULL ORDER BY created LIMIT 1"
            )
        )
    ).first()
    return None if found is None else dict(found._mapping)  # pyright: ignore[reportPrivateUsage]


async def start(conn: AsyncConnection, copy_id: uuid.UUID) -> bool:
    """Marks it being made; False if it isn't waiting any more (cancelled meanwhile)."""
    changed = await conn.execute(
        text(
            "UPDATE sys.test_copy SET state = 'making', started = now()"
            " WHERE sys_id = :i AND state = 'requested'"
        ),
        {"i": copy_id},
    )
    return changed.rowcount == 1


async def finish(  # noqa: PLR0913 - how it went, in full
    conn: AsyncConnection,
    copy_id: uuid.UUID,
    *,
    state: str,
    message: str,
    backup: str | None,
    address: str | None,
    log: str,
) -> None:
    """Records how it went, and tells the person who asked and administrators."""
    if state not in FINAL:
        raise Problem(422, "validation", f"The result is one of {', '.join(FINAL)}.")
    found = (
        await conn.execute(
            text(
                "UPDATE sys.test_copy SET state = :s, finished = now(), message = :m,"
                " backup = :b, address = :a, log = :l WHERE sys_id = :i AND state = 'making'"
                " RETURNING name, requested_by"
            ),
            {
                "s": state,
                "m": message[:2000],
                "b": backup,
                "a": address,
                "l": log[-MAX_LOG:],
                "i": copy_id,
            },
        )
    ).first()
    if found is None:
        raise Problem(409, "not_making", "That copy isn't being made.")
    title = (
        f"Test copy ready: {found.name}" if state == "ready" else f"Test copy failed: {found.name}"
    )
    # The copy is what counts: a notice that can't be sent doesn't undo it.
    with contextlib.suppress(Problem):
        await send(
            conn,
            "sys.copy_made",
            title,
            people=(found.requested_by,) if found.requested_by else (),
            roles=("sys.admin",),
            message=message[:2000] or None,
            link=f"/form/sys.test_copy/{copy_id}",
            severity="info" if state == "ready" else "error",
        )


async def record(  # noqa: PLR0913 - what was made, in full
    conn: AsyncConnection,
    *,
    name: str,
    until: date,
    keep_secrets: bool,
    backup: str,
    address: str,
) -> uuid.UUID:
    """A copy made on the command line (deploy/clone.sh): on record like one asked for."""
    if not NAME.match(name):
        raise Problem(409, "name", "A name of a-z, 0-9 and -, starting with a letter or digit.")
    made = await conn.scalar(
        text(
            "INSERT INTO sys.test_copy (name, until, keep_secrets, state, backup, address,"
            " started, finished, message) VALUES (:n, :u, :k, 'ready', :b, :a, now(), now(),"
            " 'Made on the command line.') RETURNING sys_id"
        ),
        {"n": name, "u": until, "k": keep_secrets, "b": backup, "a": address},
    )
    return uuid.UUID(str(made))


async def due_removal(conn: AsyncConnection) -> dict[str, Any] | None:
    """The copy to take away now, if any."""
    found = (
        await conn.execute(
            text(
                "SELECT sys_id, name FROM sys.test_copy"
                " WHERE state = 'removing' AND deleted IS NULL ORDER BY updated LIMIT 1"
            )
        )
    ).first()
    return None if found is None else dict(found._mapping)  # pyright: ignore[reportPrivateUsage]


async def removed(
    conn: AsyncConnection, copy_id: uuid.UUID, *, done: bool, message: str, log: str
) -> None:
    """Records that the updater took the copy away; or, if it couldn't, that it's still there
    (ready again, to be asked once more), and tells the person who asked and administrators."""
    found = (
        await conn.execute(
            text(
                "UPDATE sys.test_copy SET state = :s, removed = CASE WHEN :d THEN now() END,"
                " message = :m, log = :l WHERE sys_id = :i AND state = 'removing'"
                " RETURNING name, requested_by"
            ),
            {
                "s": "removed" if done else "ready",
                "d": done,
                "m": message[:2000],
                "l": log[-MAX_LOG:],
                "i": copy_id,
            },
        )
    ).first()
    if found is None:
        raise Problem(409, "not_removing", "That copy isn't being removed.")
    title = (
        f"Test copy removed: {found.name}"
        if done
        else f"Test copy couldn't be removed: {found.name}"
    )
    with contextlib.suppress(Problem):
        await send(
            conn,
            "sys.copy_removed",
            title,
            people=(found.requested_by,) if found.requested_by else (),
            roles=("sys.admin",),
            message=message[:2000] or None,
            link=f"/form/sys.test_copy/{copy_id}",
            severity="info" if done else "error",
        )


async def removed_by_hand(conn: AsyncConnection, name: str) -> int:
    """A copy taken away on the command line (deploy/clone.sh --remove): off the list of those
    still there. How many records that was (none for a copy that was never on record)."""
    changed = await conn.execute(
        text(
            "UPDATE sys.test_copy SET state = 'removed', removed = now(),"
            " message = 'Removed on the command line.'"
            " WHERE name = :n AND state IN ('ready', 'removing') AND deleted IS NULL"
        ),
        {"n": name},
    )
    return changed.rowcount


async def remind(conn: AsyncConnection, today: date) -> int:
    """Copies near their end date (or past it), once each: the person who asked and
    administrators are told to remove them. Nothing is removed without someone asking."""
    due_copies = (
        await conn.execute(
            text(
                "UPDATE sys.test_copy SET reminded = now() WHERE state = 'ready'"
                " AND reminded IS NULL AND until <= :by AND deleted IS NULL"
                " RETURNING sys_id, name, until, requested_by"
            ),
            {"by": today + REMIND_BEFORE},
        )
    ).all()
    for found in due_copies:
        title = (
            f"Test copy {found.name} was meant to go on {found.until:%Y-%m-%d}"
            if found.until < today
            else f"Test copy {found.name} is meant to go on {found.until:%Y-%m-%d}"
        )
        with contextlib.suppress(Problem):
            await send(
                conn,
                "sys.copy_ends",
                title,
                people=(found.requested_by,) if found.requested_by else (),
                roles=("sys.admin",),
                message="Remove it when you're done: it holds a copy of the live data.",
                link=f"/form/sys.test_copy/{found.sys_id}",
                severity="warning",
            )
    return len(due_copies)


# ---- in the copy, right after the backup is restored ----


async def after_copying(conn: AsyncConnection, catalog: Catalog, *, keep_secrets: bool) -> str:
    """Makes a restored backup a safe copy: secrets sealed with the live key cleared (the copy
    has its own), every API token, enrolment code and session ended, and updates asked for on
    the live installation cancelled. What it did, for the log."""
    said: list[str] = []
    if not keep_secrets:
        said.append(f"{await _clear_sealed(conn, catalog)} sealed secrets cleared")
    for table, condition, what in (
        ("api_token", "expires > now()", "API tokens"),
        ("agent_code", "expires > now() AND used IS NULL", "agent enrolment codes"),
        ("session", "expires > now()", "sessions"),
    ):
        ended = await conn.execute(
            text(f"UPDATE sys.{table} SET expires = now() WHERE {condition} AND deleted IS NULL")  # noqa: S608
        )
        said.append(f"{ended.rowcount} {what} ended")
    cancelled = await conn.execute(
        text(
            "UPDATE sys.update_request SET state = 'cancelled'"
            " WHERE state IN ('requested', 'running') AND deleted IS NULL"
        )
    )
    copies = await conn.execute(
        text(
            "UPDATE sys.test_copy SET state = 'cancelled'"
            " WHERE state IN ('requested', 'making') AND deleted IS NULL"
        )
    )
    said.append(f"{cancelled.rowcount + copies.rowcount} requests cancelled")
    return "; ".join(said) + "."


async def _clear_sealed(conn: AsyncConnection, catalog: Catalog) -> int:
    """Every value sealed with the master key, in any table: emptied, or, where a value is
    required, its record deleted (softly, like every deletion). Hashes (passwords) stay."""
    cleared = 0
    for table in catalog.tables.values():
        if table.retired:
            continue
        for f in table.fields:
            if f.retired or not f.type.secret:
                continue
            column = f'"{f.name}"'
            change = "deleted = now()" if f.field.required else f"{column} = NULL"
            done = await conn.execute(
                text(
                    f"UPDATE {table.schema}.{table.name} SET {change}"  # noqa: S608
                    f" WHERE starts_with({column}, :sealed) AND deleted IS NULL"
                ),
                {"sealed": SEALED},
            )
            cleared += done.rowcount
    return cleared
