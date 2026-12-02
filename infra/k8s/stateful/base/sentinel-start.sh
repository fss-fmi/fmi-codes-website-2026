#!/bin/sh
set -eu
. /scripts/lib.sh

# Sentinel refuses a monitor line whose host doesn't resolve yet, which a pod just created
# can hit before its address reaches DNS. The master is asked for again each time: one that is
# gone for good never resolves, and the sentinels name its successor once they fail over.
deadline=$(($(date +%s) + 60))
while :; do
  master="$(current_master)"
  getent hosts "$master" >/dev/null && break
  [ "$(date +%s)" -lt "$deadline" ] || break
  sleep 1
done
password="$(quoted "$REDISCLI_AUTH")"
# Sentinel rewrites this file as its view changes, so it lives in an emptyDir.
conf=/sentinel-conf/sentinel.conf

umask 077
printf '%s\n' \
  "port 26379" \
  "dir /sentinel-conf" \
  "sentinel resolve-hostnames yes" \
  "sentinel announce-hostnames yes" \
  "sentinel announce-ip $SELF" \
  "sentinel announce-port 26379" \
  "requirepass $password" \
  "sentinel monitor $MASTER_SET $master 6379 $SENTINEL_QUORUM" \
  "sentinel auth-pass $MASTER_SET $password" \
  "sentinel down-after-milliseconds $MASTER_SET $SENTINEL_DOWN_AFTER_MS" \
  "sentinel failover-timeout $MASTER_SET $SENTINEL_FAILOVER_TIMEOUT_MS" \
  "sentinel parallel-syncs $MASTER_SET $SENTINEL_PARALLEL_SYNCS" \
  > "$conf"

echo "Monitoring $master"
exec redis-sentinel "$conf"
