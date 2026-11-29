"""The command line's part in test copies, for deploy/clone.sh and the updater on the machine.

p42cloud copy after [--keep-secrets]       in the copy, right after the backup is restored
p42cloud copy record --name ... --until ... --backup ... --address ... [--keep-secrets]
                                           on the live installation: a copy made by hand
p42cloud copy next | start <id> | finish <id> <ready|failed> [--message --backup --address]
                                           on the live installation: for the updater
p42cloud copy removal | removed <id> <removed|ready> [--message]
                                           on the live installation: the updater removes one
p42cloud copy removed --name ...           on the live installation: a copy removed by hand
"""

import argparse
import sys
import uuid
from datetime import date

from sqlalchemy.ext.asyncio import AsyncConnection

from p42cloud.data.catalog import load_catalog
from p42cloud.kernel.config import get_settings
from p42cloud.kernel.context import Context, working_as
from p42cloud.kernel.db import create_engine, owner_transaction
from p42cloud.kernel.errors import Problem
from p42cloud.modules.core import CORE
from p42cloud.modules.install import compose as compose_modules
from p42cloud.modules.registry import discover
from p42cloud.services.test_copies import service as test_copies

# The app's own "no": not 1, which is also Docker's when the worker is restarting.
NO = 3


def configure(copy: argparse.ArgumentParser) -> None:
    copy.add_argument(
        "copy_command",
        choices=["after", "record", "next", "start", "finish", "removal", "removed"],
    )
    copy.add_argument("copy", nargs="?", help="start, finish: the copy's record")
    copy.add_argument(
        "state", nargs="?", help="finish: ready or failed; removed: removed, or ready if not"
    )
    copy.add_argument("--keep-secrets", action="store_true")
    copy.add_argument("--name", default="")
    copy.add_argument("--until", type=date.fromisoformat)
    copy.add_argument("--backup", default="")
    copy.add_argument("--address", default="")
    copy.add_argument("--message", default="")


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    compose_modules([CORE, *discover(settings.modules_dir)])  # the notification kinds, among others
    engine = create_engine(settings.owner_database_url)
    try:
        with working_as(Context(channel="cli:copy")):
            async with owner_transaction(engine) as conn:
                if args.copy_command == "after":
                    return await _after(conn, args, copy_of=settings.copy_of)
                if args.copy is None:
                    return await _live(conn, args)
                return await _updater(conn, args)
    except Problem as problem:
        print(f"{problem.title} {problem.detail or ''}".strip(), file=sys.stderr)
        return NO
    finally:
        await engine.dispose()


async def _after(conn: AsyncConnection, args: argparse.Namespace, *, copy_of: str | None) -> int:
    """In the copy, right after the backup is restored."""
    if copy_of is None:
        print("This isn't a test copy (P42_COPY_OF isn't set).", file=sys.stderr)
        return 2
    catalog = await load_catalog(conn)
    print(await test_copies.after_copying(conn, catalog, keep_secrets=args.keep_secrets))
    return 0


async def _live(conn: AsyncConnection, args: argparse.Namespace) -> int:
    """On the live installation, about no record in particular."""
    command: str = args.copy_command
    if command == "record":
        if args.until is None:
            print("Say until when (--until).", file=sys.stderr)
            return 2
        await test_copies.record(
            conn,
            name=args.name,
            until=args.until,
            keep_secrets=args.keep_secrets,
            backup=args.backup,
            address=args.address,
        )
    elif command == "next":
        found = await test_copies.due(conn)
        if found:
            secrets = "keep" if found["keep_secrets"] else "clear"
            print(found["sys_id"], found["name"], found["until"], secrets)
    elif command == "removal":
        found = await test_copies.due_removal(conn)
        if found:
            print(found["sys_id"], found["name"])
    elif command == "removed" and args.name:
        if not await test_copies.removed_by_hand(conn, args.name):
            print(f"{args.name} wasn't on record as a test copy.", file=sys.stderr)
    else:
        print("Name the copy's record.", file=sys.stderr)
        return 2
    return 0


def _log() -> str:
    return sys.stdin.read() if not sys.stdin.isatty() else ""


async def _updater(conn: AsyncConnection, args: argparse.Namespace) -> int:
    """On the live installation, for the updater: one copy's record."""
    command: str = args.copy_command
    copy_id = uuid.UUID(args.copy)
    if command == "start":
        return 0 if await test_copies.start(conn, copy_id) else NO
    if command == "removed":
        if args.state not in ("removed", "ready"):
            print("Say removed, or ready if it's still there.", file=sys.stderr)
            return 2
        await test_copies.removed(
            conn, copy_id, done=args.state == "removed", message=args.message, log=_log()
        )
        return 0
    if command != "finish":
        print(f"{command} names no record.", file=sys.stderr)
        return 2
    await test_copies.finish(
        conn,
        copy_id,
        state=args.state or "",
        message=args.message,
        backup=args.backup or None,
        address=args.address or None,
        log=_log(),
    )
    return 0
