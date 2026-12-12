#!/bin/sh
# The redis container's startupProbe. A replica passes only once it is linked to its master, so a
# rolling restart never moves on to the next pod, the master's included, while a replica is still
# in its initial sync: Sentinel never checks the link, so it would promote that replica, or refuse
# the handover while it has no other. A master passes at once, even while it loads its data;
# readiness then waits for PING. A replica chained behind another replica says its link is up
# too: minReadySeconds in redis.yaml keeps chains out, not this.
set -u
. /scripts/lib.sh

timeout "$LOCAL_TIMEOUT_S" redis-cli info replication 2>/dev/null | tr -d '\r' \
  | grep -qxE 'role:master|master_link_status:up'
