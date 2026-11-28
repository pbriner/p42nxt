# Test copies

A test copy is a new installation on the same machine, made from the latest backup of a live
one, for trying updates, modules and workflows with real data. It is always silent
(`silent-mode.md`): it holds messages, outside calls and changes in outside systems.

## Making one

**In the app**: Platform → Automation → **Test copies** → New. An administrator gives the copy a
name (a-z, 0-9 and -), an end date (14 days on by default, at most 90) and whether to keep
secrets (off by default), and enters their authenticator code again. The request is a record of
`sys.test_copy`; the updater on the machine (`releases.md`) makes the copy, records how it went
(its address, the backup it came from, what it did) and tells the person who asked and
administrators (`sys.copy_made`). One copy is made at a time; until it starts, a request can only
be cancelled. Test copies stay on record.

**On the command line**:

```bash
deploy/clone.sh <installation> <copy>                    # from the newest backup, for 14 days
deploy/clone.sh <installation> <copy> --days 30 --backup <file> --keep-secrets
```

It's put on record on the live installation like one asked for in the app, without a person.

## What the copy is

An installation of its own: its folder (`~/.p42cloud/<copy>`), database, port, backup folder and
project name, running the same version and the same modules as the live installation. Its
environment is `test`, and it knows where it came from (`P42_COPY_OF`, `P42_COPY_FROM` and
`P42_COPY_UNTIL` in its `.env`, written by the script; a copy can't run as production). Every
page shows a banner: "A test copy of <installation>, from the backup of <time>, meant to go on
<date>". `GET /api/v1/installation` gives the same as `copy` (`of`, `from`, `until`; empty on
any other installation).

## What changes in the copy

| What | In the copy |
|---|---|
| Secrets sealed with the master key | The copy gets its own master key, so every sealed value (connection secrets, sign-in provider secrets, authenticator apps, linked Telegram chats) is cleared: emptied, or its record deleted where it's required. Password and recovery code hashes stay. **Keep secrets** copies the live master key instead; it's recorded on the request |
| API tokens, agent enrolment codes | Ended |
| Sessions | Ended |
| Updates and copies asked for on the live installation | Cancelled |
| Schedules | Kept and running, silent |
| Backups | Into the copy's own folder |

Signing in: with a password and a recovery code, or set up an authenticator app again. Sign-in
providers and passkeys only know the live address.

## Taking one away

```bash
docker compose --project-directory ~/.p42cloud/<copy> down --volumes
rm -r ~/.p42cloud/<copy>
```
