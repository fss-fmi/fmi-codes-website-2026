#!/bin/sh
set -eu
. /scripts/lib.sh

master="$(current_master)"
password="$(quoted "$REDISCLI_AUTH")"
conf=/redis-conf/redis.conf

umask 077
{
  printf '%s\n' \
    "port 6379" \
    "dir /data" \
    "appendonly yes" \
    'save ""' \
    "requirepass $password" \
    "masterauth $password" \
    "replica-announce-ip $SELF"
  if [ "$master" != "$SELF" ]; then
    printf '%s\n' "replicaof $master 6379"
  fi
} > "$conf"

echo "Starting as $([ "$master" = "$SELF" ] && echo master || echo "replica of $master")"
exec redis-server "$conf"
