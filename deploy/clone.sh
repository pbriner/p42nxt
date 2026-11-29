#!/bin/sh
# Makes a test copy of an installation from its latest backup, next to it on this machine.
#
#   deploy/clone.sh <installation> <copy> [--days <n> | --until <YYYY-MM-DD>] [--backup <file>]
#                   [--keep-secrets]
#   deploy/clone.sh --remove <copy>
#
# The copy is an installation of its own (its folder, database, port and project name) running
# the same version, as a test installation: it holds messages, outside calls and changes in
# outside systems. It gets its own master key, so every secret sealed with the live one is
# cleared there; --keep-secrets copies the live master key instead (recorded). Every API token,
# enrolment code and session is ended in the copy. It's meant to go after --days (14 by
# default, at most 90); the live installation keeps it on record (Platform, Test copies).
#
# --remove takes a copy away: its containers, database, folder and backups. It refuses anything
# that isn't a test copy. The live installation's record of it says it's removed.
#
# The updater runs this for a copy asked for, or asked to be removed, in the app (--request <id>:
# no record of its own; --of <installation>: only a copy of that one).
set -eu

usage() {
    echo "usage: $0 <installation> <copy> [--days <n> | --until <YYYY-MM-DD>]" \
        "[--backup <file>] [--keep-secrets]" >&2
    echo "       $0 --remove <copy>" >&2
    exit 2
}

here=$(cd "$(dirname "$0")" && pwd)

# Takes a test copy away, and nothing else: its .env must say it's a copy, and not production.
remove_copy() {
    copy=$1 of=$2 request=$3
    case $copy in
        *[!a-z0-9-]* | "" | -*) echo "Names may only contain a-z, 0-9 and -." >&2; exit 2 ;;
    esac
    . "$here/lib.sh"
    only_the_installation
    home=${P42_HOME:-$HOME/.p42cloud}
    folder=$home/$copy
    if [ ! -f "$folder/.env" ]; then
        echo "There's no installation named $copy ($folder)." >&2
        exit 1
    fi
    from_copy() {
        sed -n "s/^$1=//p" "$folder/.env" | tail -n 1
    }
    live=$(from_copy P42_COPY_OF)
    if [ -z "$live" ] || [ "$(from_copy P42_ENVIRONMENT)" = "production" ]; then
        echo "$copy isn't a test copy: it's left as it is." >&2
        exit 1
    fi
    if [ -n "$of" ] && [ "$live" != "$of" ]; then
        echo "$copy is a test copy of $live, not of $of: it's left as it is." >&2
        exit 1
    fi
    backups=$(from_copy P42_BACKUPS)
    echo "Removing $copy, a test copy of $live ..."
    (cd "$folder" && docker compose down --volumes)
    # Its backups hold the live data too; only the folder this script made for it.
    if [ -n "$backups" ] && [ "$(basename "$backups")" = "p42cloud-$copy" ]; then
        rm -rf "$backups"
    fi
    rm -rf "$folder"
    if [ -z "$request" ] && [ -f "$home/$live/.env" ]; then
        (cd "$home/$live" && docker compose exec -T worker p42cloud copy removed --name "$copy") ||
            echo "Couldn't record on $live that it's removed (is it running?)." >&2
    fi
    echo "The test copy $copy is removed."
    exit 0
}

if [ "${1:-}" = "--remove" ]; then
    [ $# -ge 2 ] || usage
    copy=$2 of= request=
    shift 2
    while [ $# -gt 0 ]; do
        case $1 in
            --of) [ $# -ge 2 ] || usage; of=$2; shift 2 ;;
            --request) [ $# -ge 2 ] || usage; request=$2; shift 2 ;;
            *) usage ;;
        esac
    done
    remove_copy "$copy" "$of" "$request"
fi

[ $# -ge 2 ] || usage
live=$1 name=$2
shift 2
days=14 until= backup= keep= request=
while [ $# -gt 0 ]; do
    case $1 in
        --days) [ $# -ge 2 ] || usage; days=$2; shift 2 ;;
        --until) [ $# -ge 2 ] || usage; until=$2; shift 2 ;;
        --backup) [ $# -ge 2 ] || usage; backup=$2; shift 2 ;;
        --keep-secrets) keep=yes; shift ;;
        --request) [ $# -ge 2 ] || usage; request=$2; shift 2 ;;
        *) usage ;;
    esac
done
for given in "$live" "$name"; do
    case $given in
        *[!a-z0-9-]* | "" | -*) echo "Names may only contain a-z, 0-9 and -." >&2; exit 2 ;;
    esac
done
case $days in
    *[!0-9]* | "") echo "--days is a number of days." >&2; exit 2 ;;
esac
if [ "$days" -lt 1 ] || [ "$days" -gt 90 ]; then
    echo "A copy is kept 1 to 90 days." >&2
    exit 2
fi
case $until in
    "" | [0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]) ;;
    *) echo "--until is a date like 2026-12-31." >&2; exit 2 ;;
esac

. "$here/lib.sh"
only_the_installation  # P42_HOME stays; everything else comes from the folders
home=${P42_HOME:-$HOME/.p42cloud}
source_folder=$home/$live
folder=$home/$name
project=p42cloud-$name
if [ ! -f "$source_folder/.env" ] || [ ! -f "$source_folder/compose.yml" ]; then
    echo "There's no installation named $live ($source_folder)." >&2
    exit 1
fi
if [ -e "$folder" ]; then
    echo "An installation named $name exists already ($folder). Nothing changed." >&2
    exit 1
fi
if project_taken "$project"; then
    echo "Docker already has containers or data named $project. Choose another name." >&2
    exit 1
fi

# What the live installation says about itself (read from its .env, not run).
from_live() {
    sed -n "s/^$1=//p" "$source_folder/.env" | tail -n 1
}
image=$(from_live P42_IMAGE)
live_backups=$(from_live P42_BACKUPS)
if [ -z "$backup" ]; then
    # The newest whole backup: a daily one or one from before an update.
    backup=$(ls -t "$live_backups"/p42-*.dump 2>/dev/null | head -n 1 || true)
fi
if [ -z "$backup" ] || [ ! -f "$backup" ]; then
    echo "No backup to copy from (in $live_backups). Make one first: Platform, Schedules," >&2
    echo "Database backup, Run now. Nothing changed." >&2
    exit 1
fi
# When the backup was taken, from its name (p42-<YYYYMMDD-HHMMSS>.dump, UTC).
taken=$(basename "$backup" |
    sed -n 's/.*\([0-9]\{4\}\)\([0-9]\{2\}\)\([0-9]\{2\}\)-\([0-9]\{2\}\)\([0-9]\{2\}\)\([0-9]\{2\}\)\.dump$/\1-\2-\3T\4:\5:\6Z/p')
if [ -z "$until" ]; then
    until=$(date -u -v+"${days}"d +%F 2>/dev/null || date -u -d "+$days days" +%F)
fi
port=$(free_port)
if [ -z "$port" ]; then
    echo "No free port between 8080 and 8180; set P42_PORT. Nothing changed." >&2
    exit 1
fi
backups=$(dirname "$live_backups")/p42cloud-$name

echo "Making $name, a test copy of $live, from $backup ..."
umask 077
mkdir -p "$folder" "$backups"
# On failure, take away what was made, so the name can be used again.
made=
clean_up() {
    if [ -z "$made" ]; then
        echo "The copy couldn't be made; taking away what was started ..." >&2
        (cd "$folder" && docker compose down --volumes >/dev/null 2>&1) || true
        rm -rf "$folder"
        rmdir "$backups" 2>/dev/null || true
    fi
}
trap clean_up EXIT

cp "$source_folder/compose.yml" "$folder/compose.yml"
if [ -n "$keep" ]; then
    cp "$source_folder/master.key" "$folder/master.key"
else
    openssl rand -base64 32 >"$folder/master.key"
fi
cat >"$folder/.env" <<EOF
COMPOSE_PROJECT_NAME=$project
P42_IMAGE=$image
P42_ENVIRONMENT=test
P42_ADMIN_PASSWORD=$(openssl rand -hex 24)
P42_OWNER_PASSWORD=$(openssl rand -hex 24)
P42_APP_PASSWORD=$(openssl rand -hex 24)
P42_SETUP_CODE=
# A copy of the setting Backup folder (change it in the app, then deploy/restart.sh).
P42_BACKUPS=$backups
P42_PORT=$port
P42_UID=$(id -u)
P42_GID=$(id -g)
# A test copy: where it came from, and when it's meant to go.
P42_COPY_OF=$live
P42_COPY_FROM=$taken
P42_COPY_UNTIL=$until
EOF

cd "$folder"
echo "Starting its database ..."
docker compose up -d --wait postgres
docker compose run --rm setup
echo "Restoring the backup ..."
docker compose cp "$backup" postgres:/tmp/restore.dump
# Database roles belong to the server, not to the backup: each module's first (one per schema).
for schema in $(docker compose exec -T postgres pg_restore --list /tmp/restore.dump |
    sed -n 's/^[0-9]*; [0-9]* [0-9]* SCHEMA - \([a-z][a-z0-9_]*\) .*/\1/p'); do
    [ "$schema" = "public" ] && continue
    docker compose exec -T postgres psql -q -v ON_ERROR_STOP=1 -U p42_admin -d p42 <<EOF
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'p42_mod_$schema') THEN
    CREATE ROLE p42_mod_$schema NOLOGIN NOINHERIT;
    GRANT p42_mod_$schema TO p42_app WITH INHERIT FALSE, SET TRUE;
    GRANT p42_mod_$schema TO p42_owner WITH ADMIN OPTION, INHERIT FALSE, SET TRUE;
  END IF;
END \$\$;
EOF
done
docker compose exec -T postgres pg_restore -U p42_admin -d postgres --clean --create \
    --exit-on-error /tmp/restore.dump
docker compose exec -T postgres rm /tmp/restore.dump
echo "Copying the installed modules ..."
(cd "$source_folder" && docker compose run --rm -T --entrypoint tar module -C /data/modules -cf - .) |
    docker compose run --rm -T --entrypoint tar module -C /data/modules -xf -
# An older backup is brought to this version first, so the step after sees today's tables.
docker compose run --rm upgrade
echo "Making it a safe copy ..."
if [ -n "$keep" ]; then
    docker compose run --rm -T --entrypoint p42cloud upgrade copy after --keep-secrets
else
    docker compose run --rm -T --entrypoint p42cloud upgrade copy after
fi
docker compose run --rm -T --entrypoint p42cloud upgrade backup folder --set "$backups" >/dev/null
docker compose run --rm check
echo "Starting the app and its worker ..."
docker compose up -d web worker
if ! wait_for_app "$port"; then
    echo "The app didn't start; see: docker compose --project-directory $folder logs web" >&2
    exit 1
fi
made=yes
address=http://127.0.0.1:$port
if [ -z "$request" ]; then
    # On record on the live installation, like a copy asked for in the app.
    secrets=
    [ -n "$keep" ] && secrets=--keep-secrets
    # shellcheck disable=SC2086  # an option or nothing
    (cd "$source_folder" && docker compose exec -T worker p42cloud copy record --name "$name" \
        --until "$until" --backup "$backup" --address "$address" $secrets) ||
        echo "Couldn't put the copy on record on $live (is it running?)." >&2
fi

cat <<EOF

The test copy $name is ready.
  Folder:   $folder
  App:      $address
  Made from $backup, until $until.

It holds messages, outside calls and changes in outside systems. Sign in with a password and a
recovery code, or set up an authenticator again: secrets sealed with the live key were cleared,
and sign-in providers and passkeys only know the live address.
To take it away: $here/clone.sh --remove $name
EOF
