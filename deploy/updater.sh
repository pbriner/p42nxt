#!/bin/sh
# The updater of an installation: carries out the updates administrators request in the app
# (Platform, Available updates: Update now or Update tonight), and makes and removes the test
# copies they ask for (Platform, Test copies), with deploy/clone.sh.
#
#   deploy/updater.sh <name>          every minute, for good (run as a service: updater-install.sh)
#   deploy/updater.sh <name> --once   once, then stop
#
# The app never updates itself: replacing its containers needs control over Docker, which only
# this machine has. The updater asks the running worker what's due, does it as deploy/update.sh
# would (the core) or with the module command (a module), backup first, and reports how it went;
# administrators are told. "Update all" goes step by step: the worker names the next update that
# fits (the core first), one backup, the modules without a restart between them, one restart at
# the end, and it stops at the first failure.
set -u

usage() {
    echo "usage: $0 <name> [--once]" >&2
    exit 2
}

[ $# -ge 1 ] || usage
name=$1
once=
[ "${2:-}" = "--once" ] && once=yes
case $name in
    *[!a-z0-9-]* | "" | -*) echo "The name may only contain a-z, 0-9 and -." >&2; exit 2 ;;
esac
here=$(cd "$(dirname "$0")" && pwd)
folder=${P42_HOME:-$HOME/.p42cloud}/$name
if [ ! -f "$folder/.env" ] || [ ! -f "$folder/compose.yml" ]; then
    echo "There's no installation named $name ($folder)." >&2
    exit 1
fi
cd "$folder" || exit 1
. "$here/lib.sh"
only_the_installation
logs=$folder/updates
mkdir -p "$logs"

# The worker's command line (it's what knows the requests): `p42cloud <arguments>`; waits while it
# restarts (exit 3 is the app's own no, anything else means it can't be reached yet).
# Its first argument is a file given as its input (each try reads it again).
worker() {
    input=$1
    shift
    for _ in $(seq 1 60); do
        docker compose exec -T worker p42cloud "$@" <"$input"
        status=$?
        [ "$status" -eq 0 ] && return 0
        # The app answered no (3), or doesn't know the command (2: an older image).
        [ "$status" -eq 3 ] || [ "$status" -eq 2 ] && return 1
        sleep 5  # the worker is restarting: once more
    done
    return 1
}

carry_out() {
    id=$1 target=$2 version=$3
    log=$logs/$id.log
    echo "$(date -u +%FT%TZ) $target $version: starting"
    worker /dev/null updater start "$id" || { echo "  no longer waiting (cancelled?)"; return; }
    if [ "$target" = "sys" ]; then
        "$here/update.sh" "$name" --version "$version" >"$log" 2>&1
        status=$?
    else
        (
            backup_before_update
            docker compose run --rm -T module update "$target" --version "$version" &&
                docker compose restart web worker
        ) >"$log" 2>&1
        status=$?
    fi
    backup=$(sed -n 's/^Backing up the database to \(.*\) \.\.\.$/\1/p' "$log" | tail -n 1)
    if [ "$status" -eq 0 ]; then
        state=succeeded message="Updated to $version."
    elif grep -q "Starting the version before again" "$log"; then
        state=put_back message="The update failed; the version before runs again."
    else
        state=failed message="The update failed: see what the updater did."
    fi
    echo "  $state"
    tail -c 20000 "$log" >"$log.tail"
    worker "$log.tail" updater finish "$id" "$state" --message "$message" --backup "$backup"
    rm -f "$log.tail"
}

# Everything that fits, one step at a time; the worker says what's next.
carry_out_all() {
    id=$1
    log=$logs/$id.log
    echo "$(date -u +%FT%TZ) everything that fits: starting"
    worker /dev/null updater start "$id" || { echo "  no longer waiting (cancelled?)"; return; }
    : >"$log"
    backed_up= restart= state=succeeded message="Updated."
    while :; do
        if ! next=$(worker /dev/null updater step "$id" 2>>"$log"); then
            state=failed message="The available updates couldn't be read: see what the updater did."
            break
        fi
        [ -n "$next" ] || break
        # shellcheck disable=SC2086  # the target and the version, split on purpose
        set -- $next
        target=$1 version=$2
        echo "  $target $version"
        echo "== $target $version" >>"$log"
        if [ "$target" = "sys" ]; then
            # It backs up and restarts itself.
            "$here/update.sh" "$name" --version "$version" >>"$log" 2>&1
            status=$?
            backed_up=yes restart=
        else
            if [ -z "$backed_up" ]; then
                backup_before_update >>"$log" 2>&1 || {
                    state=failed message="The backup failed: nothing was updated."
                    break
                }
                backed_up=yes
            fi
            docker compose run --rm -T module update "$target" --version "$version" >>"$log" 2>&1
            status=$?
            restart=yes
        fi
        if [ "$status" -eq 0 ]; then
            result=updated
        elif [ "$target" = "sys" ] && grep -q "Starting the version before again" "$log"; then
            result=put_back
        else
            result=failed
        fi
        worker /dev/null updater done "$id" "$result"
        if [ "$result" != updated ]; then
            state=$result message="Stopped: $target $version failed."
            break
        fi
    done
    if [ -n "$restart" ]; then
        docker compose restart web worker >>"$log" 2>&1
    fi
    backup=$(sed -n 's/^Backing up the database to \(.*\) \.\.\.$/\1/p' "$log" | head -n 1)
    echo "  $state"
    tail -c 20000 "$log" >"$log.tail"
    worker "$log.tail" updater finish "$id" "$state" --message "$message" --backup "$backup"
    rm -f "$log.tail"
}

# A test copy asked for in the app, made with deploy/clone.sh.
carry_out_copy() {
    id=$1 copy=$2 until=$3 secrets=$4
    log=$logs/copy-$id.log
    echo "$(date -u +%FT%TZ) test copy $copy: starting"
    worker /dev/null copy start "$id" || { echo "  no longer waiting (cancelled?)"; return; }
    keep=
    [ "$secrets" = keep ] && keep=--keep-secrets
    # shellcheck disable=SC2086  # an option or nothing
    "$here/clone.sh" "$name" "$copy" --until "$until" --request "$id" $keep >"$log" 2>&1
    status=$?
    address=$(sed -n 's/^  App: *//p' "$log" | tail -n 1)
    backup=$(sed -n 's/^Making .*, a test copy of .*, from \(.*\) \.\.\.$/\1/p' "$log" | head -n 1)
    if [ "$status" -eq 0 ]; then
        state=ready message="Ready at $address, until $until."
    else
        state=failed message="The copy couldn't be made: see what the updater did."
    fi
    echo "  $state"
    tail -c 20000 "$log" >"$log.tail"
    worker "$log.tail" copy finish "$id" "$state" --message "$message" --backup "$backup" \
        --address "$address"
    rm -f "$log.tail"
}

# A test copy asked to be removed in the app, with deploy/clone.sh --remove.
carry_out_removal() {
    id=$1 copy=$2
    log=$logs/copy-$id-remove.log
    echo "$(date -u +%FT%TZ) test copy $copy: removing"
    "$here/clone.sh" --remove "$copy" --of "$name" --request "$id" >"$log" 2>&1
    if [ $? -eq 0 ]; then
        state=removed message="Removed."
    else
        state=ready message="The copy couldn't be removed: see what the updater did."
    fi
    echo "  $state"
    tail -c 20000 "$log" >"$log.tail"
    worker "$log.tail" copy removed "$id" "$state" --message "$message"
    rm -f "$log.tail"
}

while :; do
    due=$(worker /dev/null updater next 2>/dev/null)
    if [ -n "$due" ]; then
        # shellcheck disable=SC2086  # the ID, the target and the version, split on purpose
        set -- $due
        if [ "$2" = "all" ]; then
            carry_out_all "$1"
        else
            carry_out "$@"
        fi
    fi
    copy=$(worker /dev/null copy next 2>/dev/null)
    if [ -n "$copy" ]; then
        # shellcheck disable=SC2086  # the ID, the name, the end date and the secrets, split
        carry_out_copy $copy
    fi
    removal=$(worker /dev/null copy removal 2>/dev/null)
    if [ -n "$removal" ]; then
        # shellcheck disable=SC2086  # the ID and the name, split on purpose
        carry_out_removal $removal
    fi
    [ -n "$once" ] && exit 0
    sleep 60
done
