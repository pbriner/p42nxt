"""Requesting an update (administrators, in the app) and carrying it out (the updater on the
machine, through the command line).

The app never updates itself: replacing its own containers needs control over Docker on the
machine, which the app must not have. It records what administrators ask for; the updater
service on the machine asks the running worker what's due (`p42cloud updater next`), does the
update as `deploy/update.sh` would, and reports how it went (`updater finish`). Requests are
checked: administrators only, with the second factor again, a version the signed index offers,
one update at a time.
"""

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from p42cloud.data.hooks import Change, TableHook
from p42cloud.data.settings import value
from p42cloud.kernel.errors import Problem
from p42cloud.security.access.guards import recently_verified
from p42cloud.services.announcements import service as announcements
from p42cloud.services.notifications.service import send
from p42cloud.services.update_requests.models import ALL, OPEN

MAX_LOG = 20_000  # characters of the updater's log kept with a request
NIGHT_HOUR = 3  # "tonight": 03:00 in the installation's time zone
FINAL = ("succeeded", "put_back", "failed")
PLANNED_AFTER = timedelta(minutes=5)  # sooner than this, the update itself is the message


def tonight(zone: str, now: datetime | None = None) -> datetime:
    """The next 03:00 in the installation's time zone."""
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo(zone))
    night = local.replace(hour=NIGHT_HOUR, minute=0, second=0, microsecond=0)
    if night <= local:
        night += timedelta(days=1)
    return night.astimezone(UTC)


async def _check_offered(conn: AsyncConnection, target: str, version: str) -> None:
    offered = await conn.scalar(
        text(
            "SELECT true FROM sys.module_update"
            " WHERE module = :t AND available = :v AND deleted IS NULL"
        ),
        {"t": target, "v": version},
    )
    if not offered:
        raise Problem(
            409,
            "not_offered",
            f"{target} {version} isn't among the available updates (signed releases).",
        )


async def _anything_fits(conn: AsyncConnection) -> bool:
    return bool(
        await conn.scalar(
            text(
                "SELECT true FROM sys.module_update"
                " WHERE fits AND kind <> 'new' AND deleted IS NULL LIMIT 1"
            )
        )
    )


async def _check_request(change: Change) -> None:
    """Administrators ask, with the second factor again; one update at a time; afterwards, a
    request can only be cancelled before it starts. The updater reports through the command
    line, not through here."""
    recently_verified(change)
    conn = change.records.conn
    if change.operation in ("delete", "restore"):
        raise Problem(409, "kept", "Update requests are kept; cancel one instead.")
    if change.operation == "create":
        unknown = set(change.sent) - {"target", "version", "not_before"}
        if unknown:
            raise Problem(409, "set_by_updater", "Only what to update, to which version, and when.")
        target, version = change.values.get("target"), change.values.get("version")
        if target == ALL:
            if version:
                raise Problem(409, "no_version", "Updating everything takes no version.")
            if not await _anything_fits(conn):
                raise Problem(409, "nothing_to_update", "There's no update that fits now.")
        elif not version:
            raise Problem(409, "no_version", "Say which version to update to.")
        else:
            await _check_offered(conn, str(target), str(version))
        busy = await conn.scalar(
            text("SELECT true FROM sys.update_request WHERE state = ANY(:o) AND deleted IS NULL"),
            {"o": list(OPEN)},
        )
        if busy:
            raise Problem(409, "one_at_a_time", "An update is requested or running already.")
        change.values["requested_by"] = change.person
        change.values["state"] = "requested"
        change.values.setdefault("not_before", datetime.now(UTC))
        return
    state = await conn.scalar(
        text("SELECT state FROM sys.update_request WHERE sys_id = :i"), {"i": change.sys_id}
    )
    if change.values != {"state": "cancelled"} or state != "requested":
        raise Problem(409, "set_by_updater", "A requested update can only be cancelled.")


async def _announce(change: Change) -> None:
    """A planned update tells everyone beforehand; a cancelled one takes its message back."""
    conn = change.records.conn
    if change.sys_id is None:
        return
    if change.operation == "write":
        if change.values.get("state") == "cancelled":
            await announcements.end(conn, change.sys_id)
        return
    if change.operation != "create":
        return
    when = change.values.get("not_before")
    if not isinstance(when, datetime) or when <= datetime.now(UTC) + PLANNED_AFTER:
        return
    zone = str(await value(conn, "sys.time_zone") or "UTC")
    local = when.astimezone(ZoneInfo(zone))
    await announcements.post(
        conn,
        kind="information",
        subject=f"Update planned for {local:%d %B at %H:%M} ({zone})",
        message="The app will be unavailable for a few minutes then.",
        until=when,
        update=change.sys_id,
    )


HOOKS = (TableHook("sys.update_request", before=_check_request, after=_announce),)


# ---- the updater's side (command line, as the owner) ----


async def due(conn: AsyncConnection) -> dict[str, Any] | None:
    """The update to carry out now, if any."""
    found = (
        await conn.execute(
            text(
                "SELECT sys_id, target, version FROM sys.update_request"
                " WHERE state = 'requested' AND not_before <= now() AND deleted IS NULL"
                " ORDER BY not_before LIMIT 1"
            )
        )
    ).first()
    return None if found is None else dict(found._mapping)  # pyright: ignore[reportPrivateUsage]


async def start(conn: AsyncConnection, request_id: uuid.UUID) -> bool:
    """Marks it running; False if it isn't waiting any more (cancelled meanwhile)."""
    changed = await conn.execute(
        text(
            "UPDATE sys.update_request SET state = 'running', started = now(),"
            " from_version = (SELECT version FROM sys.module m"
            "   WHERE m.name = update_request.target AND m.deleted IS NULL)"
            " WHERE sys_id = :i AND state = 'requested'"
        ),
        {"i": request_id},
    )
    if changed.rowcount != 1:
        return False
    await announcements.end(conn, request_id)  # the "planned" one, if any
    await announcements.post(
        conn,
        kind="warning",
        subject="Being updated",
        message="The app may be unavailable for a few minutes.",
        until=datetime.now(UTC) + announcements.UPDATING_FOR,
        update=request_id,
    )
    return True


async def finish(  # noqa: PLR0913 - how it went, in full
    conn: AsyncConnection,
    request_id: uuid.UUID,
    *,
    state: str,
    message: str,
    backup: str | None,
    log: str,
) -> None:
    """Records how it went, and tells administrators."""
    if state not in FINAL:
        raise Problem(422, "validation", f"The result is one of {', '.join(FINAL)}.")
    found = (
        await conn.execute(
            text(
                "UPDATE sys.update_request SET state = :s, finished = now(), message = :m,"
                " backup = :b, log = :l WHERE sys_id = :i AND state = 'running'"
                " RETURNING target, version, requested_by"
            ),
            {"s": state, "m": message[:2000], "b": backup, "l": log[-MAX_LOG:], "i": request_id},
        )
    ).first()
    if found is None:
        raise Problem(409, "not_running", "That update isn't running.")
    await announcements.end(conn, request_id)
    if found.target == ALL:
        what = "everything that fit"
        summary = await _summary(conn, request_id)
        message = f"{message} {summary}".strip()
        await conn.execute(
            text("UPDATE sys.update_request SET message = :m WHERE sys_id = :i"),
            {"m": message[:2000], "i": request_id},
        )
    else:
        what = f"{'The core' if found.target == 'sys' else found.target} {found.version}"
    title = {
        "succeeded": f"Updated: {what}",
        "put_back": f"Update failed, version before put back: {what}",
        "failed": f"Update failed: {what}",
    }[state]
    # The result is what counts: a notice that can't be sent doesn't undo it.
    with contextlib.suppress(Problem):
        await send(
            conn,
            "sys.update_finished",
            title,
            people=(found.requested_by,),
            roles=("sys.admin",),
            message=message[:2000] or None,
            link=f"/form/sys.update_request/{request_id}",
            severity="info" if state == "succeeded" else "error",
        )


# ---- updating everything, one step at a time ----

RESULTS = ("updated", "put_back", "failed")
SAID = {
    "running": "started",
    "updated": "updated",
    "put_back": "failed, version before put back",
    "failed": "failed",
}


async def _steps(conn: AsyncConnection, request_id: uuid.UUID) -> list[dict[str, Any]]:
    found = (
        await conn.execute(
            text("SELECT target, state, steps FROM sys.update_request WHERE sys_id = :i"),
            {"i": request_id},
        )
    ).first()
    if found is None or found.target != ALL or found.state != "running":
        raise Problem(409, "not_running", "That isn't a running update of everything.")
    return list(found.steps or [])


async def _keep(conn: AsyncConnection, request_id: uuid.UUID, steps: list[dict[str, Any]]) -> None:
    await conn.execute(
        text("UPDATE sys.update_request SET steps = CAST(:s AS jsonb) WHERE sys_id = :i"),
        {"s": json.dumps(steps), "i": request_id},
    )


async def next_step(conn: AsyncConnection, request_id: uuid.UUID) -> tuple[str, str] | None:
    """The next update of everything, from the available updates just checked: the core first,
    then any module that fits now (one that needs another's update fits once that's done, so
    they come in dependency order). Each is tried once. None when nothing more fits; what
    doesn't is noted as skipped, with what it needs."""
    steps = await _steps(conn, request_id)
    tried = {str(s["target"]) for s in steps}
    rows = (
        await conn.execute(
            text(
                "SELECT module, installed, available, fits, needs FROM sys.module_update"
                " WHERE kind <> 'new' AND deleted IS NULL"
                " ORDER BY module <> 'sys', kind <> 'security', module"
            )
        )
    ).all()
    waiting = [r for r in rows if r.module not in tried]
    chosen = next((r for r in waiting if r.fits), None)
    if chosen is None:
        steps += [
            {
                "target": r.module,
                "from": r.installed,
                "to": r.available,
                "result": "skipped",
                "why": r.needs,
            }
            for r in waiting
        ]
        await _keep(conn, request_id, steps)
        return None
    steps.append(
        {
            "target": chosen.module,
            "from": chosen.installed,
            "to": chosen.available,
            "result": "running",
        }
    )
    await _keep(conn, request_id, steps)
    return str(chosen.module), str(chosen.available)


async def step_done(conn: AsyncConnection, request_id: uuid.UUID, result: str) -> None:
    """How the step just carried out went."""
    if result not in RESULTS:
        raise Problem(422, "validation", f"The result is one of {', '.join(RESULTS)}.")
    steps = await _steps(conn, request_id)
    if not steps or steps[-1]["result"] != "running":
        raise Problem(409, "no_step", "No step of this update is running.")
    steps[-1]["result"] = result
    await _keep(conn, request_id, steps)


async def _summary(conn: AsyncConnection, request_id: uuid.UUID) -> str:
    found = await conn.scalar(
        text("SELECT steps FROM sys.update_request WHERE sys_id = :i"), {"i": request_id}
    )
    steps = cast(list[dict[str, Any]], found or [])
    done = [
        f"{s['target']} {s['from']} → {s['to']} ({SAID[s['result']]})"
        for s in steps
        if s["result"] != "skipped"
    ]
    skipped = [f"{s['target']} {s['to']} ({s['why']})" for s in steps if s["result"] == "skipped"]
    said = [f"{'; '.join(done)}." if done else "Nothing was updated."]
    if skipped:
        said.append(f"Skipped: {'; '.join(skipped)}.")
    return " ".join(said)
