"""Installing and upgrading modules: checked first, in order, each with its role, tables, roles,
documentation and record; never downgraded."""

import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from p42cloud.data.declarations import Table
from p42cloud.data.hooks import EVERY_TABLE, Change, TableHook
from p42cloud.data.types.string import String
from p42cloud.kernel.config import Settings
from p42cloud.kernel.context import Context, working_as
from p42cloud.kernel.db import create_engine, owner_transaction
from p42cloud.kernel.errors import Problem
from p42cloud.kernel.safety import problems
from p42cloud.modules.core import CORE
from p42cloud.modules.install import _hooks, install_modules  # pyright: ignore[reportPrivateUsage]
from p42cloud.modules.manifest import Module
from p42cloud.modules.registry import discover
from p42cloud.security.access.manifest import ADMINISTRATORS
from p42cloud.security.access.roles import Grant, Role
from p42cloud.ui.actions import service as actions
from tests.conftest import ADMIN_URL
from tests.security.helpers import acting, role_id


@pytest.fixture(scope="module")
async def owner(upgraded: Settings) -> AsyncGenerator[AsyncEngine]:
    engine = create_engine(upgraded.owner_database_url)
    yield engine
    await engine.dispose()


@pytest.fixture(scope="module")
async def app(upgraded: Settings) -> AsyncGenerator[AsyncEngine]:
    engine = create_engine(upgraded.database_url)
    yield engine
    await engine.dispose()


async def _install(owner: AsyncEngine, *modules: Module) -> list[str]:
    with working_as(Context(channel="install")):
        return await install_modules(owner, [CORE, *modules])


async def _refuse_names(change: Change) -> None:
    if change.values.get("name") == "forbidden":
        raise Problem(422, "validation", "Not that name.")


def _module(module_id: str, docs: Path, **changes: object) -> Module:
    item = Table("item", "Item", {"name": String("Name", max_length=40)})
    made = Module(
        id=module_id,
        publisher="test",
        name="Example",
        version="1.0.0",
        depends_on={"sys": f">={version('p42cloud')}"},
        tables=(item,),
        roles=(Role(f"{module_id}.reader", "Reader", (Grant(f"{module_id}.item", ("read",)),)),),
        hooks=(TableHook(f"{module_id}.item", before=_refuse_names),),
        docs=docs,
    )
    return replace(made, **changes)  # type: ignore[arg-type]


def _docs(folder: Path, pages: dict[str, str]) -> Path:
    for path, body in pages.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(body)
    return folder


async def _pages(app: AsyncEngine, module: str) -> dict[str, str]:
    async with acting(app, None) as records:
        page = await records.list(
            "sys.doc_page", where={"field": "module", "op": "eq", "value": module}, limit=500
        )
    return {r.values["path"]: r.values["title"] for r in page.records}


async def _record(app: AsyncEngine, module: str) -> dict[str, object]:
    async with acting(app, None) as records:
        page = await records.list(
            "sys.module", where={"field": "name", "op": "eq", "value": module}
        )
    return page.records[0].values


async def test_the_core_is_a_module_with_its_documentation(app: AsyncEngine) -> None:
    core = await _record(app, "sys")
    pages = await _pages(app, "sys")
    assert core["version"] == version("p42cloud")
    assert pages["records.md"] == "Records"
    assert pages["access.md"] == "Access"


async def test_a_module_installs_and_upgrades(
    owner: AsyncEngine,
    app: AsyncEngine,
    new_module: Callable[[], Awaitable[str]],
    tmp_path: Path,
) -> None:
    module_id = await new_module()
    docs = _docs(tmp_path, {"index.md": "# Example\nHello.", "guide/start.md": "# Starting\n"})
    done = await _install(owner, _module(module_id, docs))
    assert f"{module_id} new → 1.0.0" in done
    assert await _pages(app, module_id) == {"index.md": "Example", "guide/start.md": "Starting"}
    async with acting(app, None) as records:
        await records.create(f"{module_id}.item", {"name": "First"})
        with pytest.raises(Problem):  # the module's hook runs
            await records.create(f"{module_id}.item", {"name": "forbidden"})
        role = await records.list(
            "sys.role", where={"field": "module", "op": "eq", "value": module_id}
        )
    assert [r.values["name"] for r in role.records] == [f"{module_id}.reader"]

    (docs / "guide" / "start.md").unlink()
    bigger = Table(
        "item",
        "Item",
        {"name": String("Name", max_length=40), "note": String("Note", max_length=80)},
    )
    done = await _install(owner, _module(module_id, docs, version="1.1.0", tables=(bigger,)))
    assert f"{module_id} 1.0.0 → 1.1.0" in done
    assert f"Add {module_id}.item.note" in done
    assert await _pages(app, module_id) == {"index.md": "Example"}  # the dropped page is retired
    assert (await _record(app, module_id))["version"] == "1.1.0"
    assert await _install(owner, _module(module_id, docs, version="1.1.0", tables=(bigger,))) == []

    with pytest.raises(Problem) as back:
        await _install(owner, _module(module_id, docs, version="1.0.5", tables=(bigger,)))
    assert "never downgraded" in back.value.title


async def test_the_owner_makes_a_new_modules_role(
    owner: AsyncEngine, app: AsyncEngine, database: str, tmp_path: Path
) -> None:
    module_id = f"r{uuid.uuid4().hex[:8]}"  # no role made beforehand
    try:
        await _install(owner, _module(module_id, _docs(tmp_path, {})))
        async with acting(app, None) as records:
            made = await records.create(f"{module_id}.item", {"name": "Works"})
        assert made.values["name"] == "Works"
        assert await problems(app) == []  # still a safe database
    finally:
        admin = create_async_engine(
            ADMIN_URL.rsplit("/", 1)[0] + f"/{database}", isolation_level="AUTOCOMMIT"
        )
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP OWNED BY "p42_mod_{module_id}"'))
            await conn.execute(text(f'DROP ROLE "p42_mod_{module_id}"'))
        await admin.dispose()


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"depends_on": {"sys": ">=0.1", "nowhere": ">=1"}}, "missing"),
        ({"depends_on": {"sys": ">=99"}}, "wrong_version"),
        ({"depends_on": {}}, "needs_core"),
        ({"version": "one"}, "bad_version"),
        ({"hooks": (TableHook("sys.person", before=_refuse_names),)}, "not_its_table"),
        ({"hooks": (TableHook(EVERY_TABLE, before=_refuse_names),)}, "not_its_table"),
        ({"hooks": (TableHook(EVERY_TABLE, fill=_refuse_names),)}, "not_its_table"),
    ],
)
async def test_modules_are_checked_before_anything_changes(
    owner: AsyncEngine, tmp_path: Path, changes: dict[str, object], code: str
) -> None:
    module = _module(f"c{uuid.uuid4().hex[:8]}", tmp_path, **changes)
    with pytest.raises(Problem) as refused:
        await _install(owner, module)
    assert code in [e.code for e in refused.value.errors]


async def test_modules_depending_on_each_other_in_a_circle_are_refused(
    owner: AsyncEngine, tmp_path: Path
) -> None:
    first, second = f"a{uuid.uuid4().hex[:8]}", f"b{uuid.uuid4().hex[:8]}"
    core = {"sys": ">=0.1"}
    with pytest.raises(Problem) as refused:
        await _install(
            owner,
            _module(first, tmp_path, depends_on=core | {second: ">=1"}),
            _module(second, tmp_path, depends_on=core | {first: ">=1"}),
        )
    assert "circle" in refused.value.title


def test_module_packages_are_found() -> None:
    assert [m.id for m in discover()] == [
        "budget",
        "cmdb",
        "costing",
        "dca",
        "finance",
        "hello",
        "ipam",
        "partners",
        "places",
        "tasks",
        "wealth",
    ]


async def test_everyone_reads_the_documentation(app: AsyncEngine) -> None:
    async with acting(app, None) as records:
        person = await records.create("sys.person", {"name": f"Reader {uuid.uuid4().hex[:6]}"})
    async with acting(app, person.sys_id) as records:
        pages = await records.list("sys.doc_page", limit=500)
        modules = await records.list("sys.module")
    assert any(r.values["path"] == "records.md" for r in pages.records)
    assert {"name", "version"} <= modules.records[0].values.keys()
    assert "depends_on" not in modules.records[0].values


async def test_administrators_hear_which_roles_a_new_module_brings(
    owner: AsyncEngine,
    app: AsyncEngine,
    new_module: Callable[[], Awaitable[str]],
    tmp_path: Path,
) -> None:
    module_id = await new_module()
    async with acting(app, None) as records:
        admin = await records.create("sys.person", {"name": f"Admin of {module_id}"})
        await records.create("sys.membership", {"group": ADMINISTRATORS, "person": admin.sys_id})
    async with acting(app, None) as records:
        admins = await records.conn.scalar(
            text(
                "SELECT count(DISTINCT m.person) FROM sys.membership m"
                ' JOIN sys.group_role gr ON gr."group" = m."group" AND gr.deleted IS NULL'
                " JOIN sys.role r ON r.sys_id = gr.role AND r.name = 'sys.admin'"
                " JOIN sys.person p ON p.sys_id = m.person AND p.active AND p.kind <> 'service'"
                " WHERE m.deleted IS NULL"
            )
        )
    await _install(owner, _module(module_id, _docs(tmp_path, {"index.md": "# X\n"})))
    await _install(
        owner, _module(module_id, _docs(tmp_path, {"index.md": "# X\n"}), version="1.0.1")
    )
    async with acting(app, None) as records:
        module = await records.conn.scalar(
            text("SELECT sys_id FROM sys.module WHERE name = :m"), {"m": module_id}
        )
        told = list(
            await records.conn.execute(
                text(
                    "SELECT title, message, link FROM sys.notification"
                    " WHERE kind = 'sys.module_roles' AND link = :l"
                ),
                {"l": f"/form/sys.module/{module}"},  # the module, with its button
            )
        )
    assert admins and len(told) == admins  # once each, on the install only, not the upgrade
    assert "give its roles to groups" in told[0].title
    assert "Reader" in told[0].message


async def test_a_module_from_before_publishers_keeps_loading_and_takes_one_later(
    owner: AsyncEngine,
    app: AsyncEngine,
    new_module: Callable[[], Awaitable[str]],
    tmp_path: Path,
) -> None:
    module_id = await new_module()
    docs = _docs(tmp_path, {"index.md": "# Example\n"})
    with pytest.raises(Problem) as nobody:
        await _install(owner, _module(module_id, docs, publisher=""))
    assert "who makes it" in nobody.value.title
    await _install(owner, _module(module_id, docs))
    # As installed before publishers: no publisher on record, nor in its manifest.
    with working_as(Context(channel="test")):
        async with owner_transaction(owner) as conn:
            await conn.execute(
                text("UPDATE sys.module SET publisher = NULL WHERE name = :m"), {"m": module_id}
            )
    assert await _install(owner, _module(module_id, docs, publisher="")) == []  # still loads
    await _install(owner, _module(module_id, docs, version="1.0.1"))
    assert (await _record(app, module_id))["publisher"] == "test"
    with pytest.raises(Problem) as taken:
        await _install(owner, _module(module_id, docs, version="1.0.2", publisher="other"))
    assert "only by its own publisher" in taken.value.title


async def test_an_install_or_update_checks_for_updates_again_soon(
    owner: AsyncEngine,
    app: AsyncEngine,
    new_module: Callable[[], Awaitable[str]],
    tmp_path: Path,
) -> None:
    module_id = await new_module()
    docs = _docs(tmp_path, {"index.md": "# Example\n"})

    async def queued() -> int:
        async with acting(app, None) as records:
            found = await records.conn.scalar(
                text(
                    "SELECT count(*) FROM sys.job_run WHERE job = 'sys.check_updates'"
                    " AND state = 'queued' AND trigger = 'update'"
                )
            )
            await records.conn.execute(
                text(
                    "UPDATE sys.job_run SET state = 'skipped' WHERE job = 'sys.check_updates'"
                    " AND state = 'queued'"
                )
            )
        return int(found or 0)

    await queued()  # earlier tests' runs out of the way
    await _install(owner, _module(module_id, docs))
    assert await queued() == 1  # a new module: one waiting for it may fit now
    await _install(owner, _module(module_id, docs, version="1.0.1"))
    await _install(owner, _module(module_id, docs, version="1.0.2"))
    assert await queued() == 1  # once, however many updates came before the worker


async def test_a_modules_roles_are_given_to_administrators_with_one_button(
    owner: AsyncEngine,
    app: AsyncEngine,
    new_module: Callable[[], Awaitable[str]],
    tmp_path: Path,
) -> None:
    module_id = await new_module()
    await _install(owner, _module(module_id, _docs(tmp_path, {"index.md": "# X\n"})))
    async with acting(app, None) as records:
        module = (
            (
                await records.list(
                    "sys.module", where={"field": "name", "op": "eq", "value": module_id}
                )
            )
            .records[0]
            .sys_id
        )
        admin = await records.create("sys.person", {"name": f"Admin {module_id}"})
        await records.create("sys.membership", {"group": ADMINISTRATORS, "person": admin.sys_id})
        # Someone who runs the platform but doesn't give out rights.
        plain_admin = await records.create("sys.person", {"name": f"Operator {module_id}"})
        operators = await records.create("sys.group", {"name": f"Operators {module_id}"})
        await records.create(
            "sys.group_role",
            {"group": operators.sys_id, "role": await role_id(records, "sys.admin")},
        )
        await records.create(
            "sys.membership", {"group": operators.sys_id, "person": plain_admin.sys_id}
        )
    with pytest.raises(Problem) as refused:
        async with acting(app, plain_admin.sys_id) as records:
            await actions.run(
                records, "sys.module", "sys.roles_to_administrators", module, given={}
            )
    assert refused.value.status == 403
    async with acting(app, admin.sys_id) as records:
        said = await actions.run(
            records, "sys.module", "sys.roles_to_administrators", module, given={}
        )
    async with acting(app, admin.sys_id) as records:
        again = await actions.run(
            records, "sys.module", "sys.roles_to_administrators", module, given={}
        )
        held = await records.conn.scalar(
            text(
                "SELECT count(*) FROM sys.group_role gr JOIN sys.role r ON r.sys_id = gr.role"
                ' WHERE gr."group" = :g AND r.module = :m AND gr.deleted IS NULL'
            ),
            {"g": ADMINISTRATORS, "m": module_id},
        )
    # Administrators are shared by every test: they hold the core's roles only again.
    async with acting(app, None) as records:
        given = await records.list(
            "sys.group_role", where={"field": "group", "op": "eq", "value": str(ADMINISTRATORS)}
        )
        for row in given.records:
            role = await records.read("sys.role", row.values["role"])
            if role.values["module"] == module_id:
                await records.delete("sys.group_role", row.sys_id, row.etag)
    assert "Administrators hold its roles now (1)" in str(said)
    assert "hold all its roles already" in str(again)
    assert held == 1


async def test_a_modules_hook_on_every_table_never_stops_a_change(tmp_path: Path) -> None:
    async def fails(change: Change) -> None:
        raise Problem(422, "nope", "A module refusing everything.")

    class _Conn:
        @asynccontextmanager
        async def begin_nested(self) -> AsyncGenerator[None]:
            yield

    module = _module(
        f"h{uuid.uuid4().hex[:8]}", tmp_path, hooks=(TableHook(EVERY_TABLE, after=fails),)
    )
    hook = _hooks(module)[0].after
    assert hook is not None and hook is not fails
    change = SimpleNamespace(
        records=SimpleNamespace(conn=_Conn()), table=SimpleNamespace(key="x.y")
    )
    await hook(change)  # type: ignore[arg-type]  # logged, not raised
