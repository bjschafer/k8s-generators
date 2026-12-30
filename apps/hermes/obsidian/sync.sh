#!/bin/sh
# Waits until a person has logged in and set a vault up, then keeps it synced.
# Arguments: vault directory, sync mode, setup-done marker, ready marker.
set -eu
vault=$1 mode=$2 enabled=$3 ready=$4
rm -f "$ready"

trap 'exit 0' TERM
# `enabled` is the last setup step, so nothing downloads before he has chosen
# what to exclude.
until [ -e "$enabled" ] && ob sync-status --path "$vault" >/dev/null 2>&1; do
  sleep 30 &
  wait $!
done

# Reapplied on every start: no settings or plugin sync, and no merging into
# existing notes. Output dropped because it names the vault.
ob sync-config --path "$vault" --mode "$mode" --conflict-strategy conflict \
  --configs "" --file-types pdf >/dev/null
# Don't let an empty, still-downloading vault look like a genuine search miss.
ob sync --path "$vault" >/dev/null 2>&1
touch "$ready"

# stdout names every file, and pod logs are searchable by Hermes, which would
# leak paths outside the allowed folders. The client keeps its own sync.log.
exec ob sync --path "$vault" --continuous >/dev/null 2>&1
