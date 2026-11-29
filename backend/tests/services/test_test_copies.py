"""Test copies: asked for in the app, made by the updater, and made safe after copying."""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from p42cloud.data.catalog import load_catalog
from p42cloud.kernel.config import Settings
from p42cloud.kernel.context import Context, working_as
from p42cloud.kernel.db import create_engine, owner_transaction
from p42cloud.kernel.errors import Problem
from p42cloud.security.access.manifest import ADMINISTRATORS
from p42cloud.services.test_copies import service
from tests.security.helpers import acting, change


@pytest.fixture
async def engine(upgraded: Settings) -> AsyncGenerator[AsyncEngine]:
    made = create_engine(upgraded.database_url)
    yield made
    await made.dispose()


@pytest.fixture
async def owner(upgraded: Settings) -> AsyncGenerator[AsyncEngine]:
    made = create_engine(upgraded.owner_database_url)
    yield made
    await made.dispose()


async def _sql(owner: AsyncEngine, statement: str, **params: object) -> list[dict[str, object]]:
    with working_as(Context(channel="test")):
        async with owner_transaction(owner) as conn:
            found = await conn.execute(text(statement), params)
            return [dict(r) for r in found.mappings()] if found.returns_rows else []


@pytest.fixture
async def quiet(owner: AsyncEngine) -> str:
    """No copy asked for or being made; a name of its own for this test."""
    await _sql(
        owner, "UPDATE sys.test_copy SET state = 'cancelled' WHERE state IN ('requested', 'making')"
    )
    return f"copy-{uuid.uuid4().hex[:8]}"


async def test_a_request_is_checked(engine: AsyncEngine, quiet: str) -> None:
    async with acting(engine, None) as records:
        for bad, code in (
            ({"name": "Not Allowed"}, "name"),
            ({"name": quiet, "until": "2000-01-01"}, "until"),
            ({"name": quiet, "state": "ready"}, "set_by_updater"),
        ):
            with pytest.raises(Problem) as refused:
                await records.create("sys.test_copy", bad)
            assert refused.value.code == code
        made = await records.create("sys.test_copy", {"name": quiet})
        assert made.values["state"] == "requested"
        assert made.values["until"] == datetime.now(UTC).date() + timedelta(days=14)
        assert made.values["keep_secrets"] is False
        with pytest.raises(Problem) as refused:
            await records.create("sys.test_copy", {"name": f"{quiet}-2"})
        assert refused.value.code == "one_at_a_time"
        with pytest.raises(Problem) as refused:
            await change(records, "sys.test_copy", made.sys_id, {"state": "ready"})
        assert refused.value.code == "set_by_updater"
        with pytest.raises(Problem) as refused:
            await records.delete("sys.test_copy", made.sys_id, made.etag)
        assert refused.value.code == "kept"
        cancelled = await change(records, "sys.test_copy", made.sys_id, {"state": "cancelled"})
        assert cancelled.values["state"] == "cancelled"
        # A cancelled request leaves the name free.
        again = await records.create("sys.test_copy", {"name": quiet})
        await change(records, "sys.test_copy", again.sys_id, {"state": "cancelled"})


async def test_the_updater_makes_it_and_the_person_who_asked_hears(
    engine: AsyncEngine, owner: AsyncEngine, quiet: str
) -> None:
    async with acting(engine, None) as records:
        admin = await records.create("sys.person", {"name": f"Copier {quiet}"})
        await records.create("sys.membership", {"group": ADMINISTRATORS, "person": admin.sys_id})
    async with acting(engine, admin.sys_id) as records:  # their code given just now
        made = await records.create(
            "sys.test_copy", {"name": quiet, "until": date.today() + timedelta(days=3)}
        )
    with working_as(Context(channel="updater")):
        async with owner_transaction(owner) as conn:
            found = await service.due(conn)
            assert found is not None and found["sys_id"] == made.sys_id
            assert found["name"] == quiet and found["keep_secrets"] is False
            assert await service.start(conn, made.sys_id)
            assert not await service.start(conn, made.sys_id)  # once
            assert await service.due(conn) is None
            await service.finish(
                conn,
                made.sys_id,
                state="ready",
                message="Ready.",
                backup="/backups/p42-20261128-023000.dump",
                address="http://127.0.0.1:8081",
                log="Restoring the backup ...\n",
            )
            with pytest.raises(Problem):
                await service.finish(
                    conn, made.sys_id, state="failed", message="", backup=None, address=None, log=""
                )
    done = await _sql(
        owner,
        "SELECT state, address, requested_by FROM sys.test_copy WHERE sys_id = :i",
        i=made.sys_id,
    )
    assert done == [
        {"state": "ready", "address": "http://127.0.0.1:8081", "requested_by": admin.sys_id}
    ]
    told = await _sql(
        owner,
        "SELECT title FROM sys.notification WHERE kind = 'sys.copy_made' AND person = :p",
        p=admin.sys_id,
    )
    assert [t["title"] for t in told] == [f"Test copy ready: {quiet}"]


async def test_a_copy_made_on_the_command_line_is_on_record(owner: AsyncEngine, quiet: str) -> None:
    with working_as(Context(channel="cli:copy")):
        async with owner_transaction(owner) as conn:
            made = await service.record(
                conn,
                name=quiet,
                until=date.today() + timedelta(days=14),
                keep_secrets=True,
                backup="/backups/p42-20261128-023000.dump",
                address="http://127.0.0.1:8082",
            )
            with pytest.raises(Problem):
                await service.record(
                    conn,
                    name="Bad Name",
                    until=date.today(),
                    keep_secrets=False,
                    backup="",
                    address="",
                )
    found = await _sql(
        owner,
        "SELECT state, keep_secrets, requested_by FROM sys.test_copy WHERE sys_id = :i",
        i=made,
    )
    assert found == [{"state": "ready", "keep_secrets": True, "requested_by": None}]


async def test_after_copying_secrets_tokens_and_sessions_are_gone(
    engine: AsyncEngine, owner: AsyncEngine, quiet: str
) -> None:
    async with acting(engine, None) as records:
        person = await records.create("sys.person", {"name": f"Copied {quiet}"})
    later = datetime.now(UTC) + timedelta(days=1)
    tag = quiet
    rows = {
        "totp": "INSERT INTO sys.credential (person, kind, secret)"
        " VALUES (:p, 'totp', 'v1:sealed-with-the-live-key')",
        "password": "INSERT INTO sys.credential (person, kind, secret)"
        " VALUES (:p, 'password', '$argon2id$v=19$hash')",
        "channel": "INSERT INTO sys.person_channel (person, channel, state, address, full_text)"
        " VALUES (:p, 'telegram', 'linked', 'v1:sealed-chat', false)",
        "token": "INSERT INTO sys.api_token (person, name, token, prefix, expires)"
        " VALUES (:p, CAST(:t AS text), md5(CAST(:t AS text)), 'p42_x', :later)",
        "session": "INSERT INTO sys.session (person, token, stage, expires, last_seen)"
        " VALUES (:p, md5(CAST(:t AS text)), 'active', :later, now())",
    }
    ids: dict[str, object] = {}
    for key, statement in rows.items():
        found = await _sql(
            owner, f"{statement} RETURNING sys_id", p=person.sys_id, t=f"{tag}-{key}", later=later
        )
        ids[key] = found[0]["sys_id"]
    with working_as(Context(channel="cli:copy")):
        async with owner_transaction(owner) as conn:
            said = await service.after_copying(conn, await load_catalog(conn), keep_secrets=False)
    assert "sealed secrets cleared" in said and "sessions ended" in said
    found = (
        await _sql(
            owner,
            "SELECT (SELECT deleted IS NOT NULL FROM sys.credential WHERE sys_id = :totp) AS totp,"
            " (SELECT deleted IS NULL FROM sys.credential WHERE sys_id = :password) AS password,"
            " (SELECT address IS NULL AND deleted IS NULL FROM sys.person_channel"
            "   WHERE sys_id = :channel) AS channel,"
            " (SELECT expires <= now() FROM sys.api_token WHERE sys_id = :token) AS token,"
            " (SELECT expires <= now() FROM sys.session WHERE sys_id = :session) AS session",
            **ids,
        )
    )[0]
    assert found == {
        "totp": True,  # sealed with the live key: unreadable here, so gone
        "password": True,  # a hash: it still works
        "channel": True,  # an optional sealed value: emptied
        "token": True,
        "session": True,
    }


async def test_secrets_kept_on_purpose_stay(
    engine: AsyncEngine, owner: AsyncEngine, quiet: str
) -> None:
    async with acting(engine, None) as records:
        person = await records.create("sys.person", {"name": f"Kept {quiet}"})
    totp = (
        await _sql(
            owner,
            "INSERT INTO sys.credential (person, kind, secret)"
            " VALUES (:p, 'totp', 'v1:sealed') RETURNING sys_id",
            p=person.sys_id,
        )
    )[0]["sys_id"]
    with working_as(Context(channel="cli:copy")):
        async with owner_transaction(owner) as conn:
            said = await service.after_copying(conn, await load_catalog(conn), keep_secrets=True)
    assert "sealed secrets" not in said
    kept = await _sql(owner, "SELECT deleted FROM sys.credential WHERE sys_id = :i", i=totp)
    assert kept == [{"deleted": None}]


async def _ready_copy(
    owner: AsyncEngine, name: str, requested_by: object, until: date
) -> uuid.UUID:
    found = await _sql(
        owner,
        "INSERT INTO sys.test_copy (name, until, keep_secrets, state, requested_by, address)"
        " VALUES (:n, :u, false, 'ready', :p, 'http://127.0.0.1:8081') RETURNING sys_id",
        n=name,
        u=until,
        p=requested_by,
    )
    return uuid.UUID(str(found[0]["sys_id"]))


async def test_a_ready_copy_is_asked_to_go_and_the_updater_removes_it(
    engine: AsyncEngine, owner: AsyncEngine, quiet: str
) -> None:
    async with acting(engine, None) as records:
        admin = await records.create("sys.person", {"name": f"Remover {quiet}"})
    copy_id = await _ready_copy(owner, quiet, admin.sys_id, date.today() + timedelta(days=5))
    async with acting(engine, None) as records:
        with pytest.raises(Problem) as refused:
            await change(records, "sys.test_copy", copy_id, {"state": "removed"})
        assert refused.value.code == "set_by_updater"
        with pytest.raises(Problem) as refused:
            await change(records, "sys.test_copy", copy_id, {"until": date.today()})
        assert refused.value.code == "set_by_updater"
        asked = await change(records, "sys.test_copy", copy_id, {"state": "removing"})
        assert asked.values["state"] == "removing"
    with working_as(Context(channel="updater")):
        async with owner_transaction(owner) as conn:
            found = await service.due_removal(conn)
            assert found == {"sys_id": copy_id, "name": quiet}
            # It couldn't be removed: still there, ready to be asked again.
            await service.removed(conn, copy_id, done=False, message="Docker said no.", log="")
            assert await service.due_removal(conn) is None
    async with acting(engine, None) as records:
        await change(records, "sys.test_copy", copy_id, {"state": "removing"})
    with working_as(Context(channel="updater")):
        async with owner_transaction(owner) as conn:
            await service.removed(conn, copy_id, done=True, message="Removed.", log="Removing")
            with pytest.raises(Problem):
                await service.removed(conn, copy_id, done=True, message="", log="")
    done = await _sql(
        owner,
        "SELECT state, removed IS NOT NULL AS gone FROM sys.test_copy WHERE sys_id = :i",
        i=copy_id,
    )
    assert done == [{"state": "removed", "gone": True}]
    told = await _sql(
        owner,
        "SELECT title FROM sys.notification WHERE kind = 'sys.copy_removed' AND person = :p"
        " ORDER BY created",
        p=admin.sys_id,
    )
    assert [t["title"] for t in told] == [
        f"Test copy couldn't be removed: {quiet}",
        f"Test copy removed: {quiet}",
    ]
    # Its name is free again.
    async with acting(engine, None) as records:
        again = await records.create("sys.test_copy", {"name": quiet})
        await change(records, "sys.test_copy", again.sys_id, {"state": "cancelled"})


async def test_a_copy_removed_by_hand_is_off_the_list(owner: AsyncEngine, quiet: str) -> None:
    copy_id = await _ready_copy(owner, quiet, None, date.today() + timedelta(days=5))
    with working_as(Context(channel="cli:copy")):
        async with owner_transaction(owner) as conn:
            assert await service.removed_by_hand(conn, quiet) == 1
            assert await service.removed_by_hand(conn, quiet) == 0
    found = await _sql(owner, "SELECT state FROM sys.test_copy WHERE sys_id = :i", i=copy_id)
    assert found == [{"state": "removed"}]


async def test_a_copy_near_its_end_date_is_reminded_once(
    engine: AsyncEngine, owner: AsyncEngine, quiet: str
) -> None:
    async with acting(engine, None) as records:
        admin = await records.create("sys.person", {"name": f"Reminded {quiet}"})
    today = date.today()
    soon = await _ready_copy(owner, f"{quiet}-soon", admin.sys_id, today + timedelta(days=2))
    late = await _ready_copy(owner, f"{quiet}-late", admin.sys_id, today - timedelta(days=1))
    later = await _ready_copy(owner, f"{quiet}-later", admin.sys_id, today + timedelta(days=9))
    with working_as(Context(channel="job")):
        async with owner_transaction(owner) as conn:
            assert await service.remind(conn, today) >= 2
            assert await service.remind(conn, today) == 0
    told = await _sql(
        owner,
        "SELECT title FROM sys.notification WHERE kind = 'sys.copy_ends' AND person = :p"
        " ORDER BY title",
        p=admin.sys_id,
    )
    assert [t["title"] for t in told] == [
        f"Test copy {quiet}-late was meant to go on {today - timedelta(days=1):%Y-%m-%d}",
        f"Test copy {quiet}-soon is meant to go on {today + timedelta(days=2):%Y-%m-%d}",
    ]
    reminded = await _sql(
        owner,
        "SELECT sys_id FROM sys.test_copy WHERE reminded IS NOT NULL AND sys_id = ANY(:i)",
        i=[soon, late, later],
    )
    assert {r["sys_id"] for r in reminded} == {soon, late}
