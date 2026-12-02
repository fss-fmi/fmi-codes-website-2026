#!/bin/sh
# The redis container's preStop. A master has this pod's sentinel hand its role to a replica, as
# the Bitnami chart did, so a rollout or a drain doesn't leave writes failing until Sentinel's
# down-after runs out. Unlike the chart it doesn't pause writes: CLIENT PAUSE WRITE also holds
# the other sentinels' hello PUBLISH, and with it their PINGs on the same link, so they could
# mark this master down mid-handover. The app fails open on a write that doesn't land either way.
# The pod stops whatever happens, so this always exits 0.
set -u
. /scripts/lib.sh

deadline=$(($(date +%s) + HANDOVER_WAIT_S))
finish() {
  printf '%s\n' "$1" > "$HANDOVER_STATE"
  exit 0
}
printf 'started\n' > "$HANDOVER_STATE"

[ "$(local_role)" = master ] || finish done
[ "$(local_sentinel_master)" = "$SELF" ] || finish done
# Refused when no replica can take over, such as on the last node of a full stop.
reply="$(timeout "$LOCAL_TIMEOUT_S" redis-cli -p 26379 sentinel failover "$MASTER_SET" 2>/dev/null)"
[ "$reply" = OK ] || finish done
while [ "$(date +%s)" -lt "$deadline" ]; do
  # Flags first: a switch between the two calls then still reads as handed over.
  flags="$(local_sentinel_flags)"
  master="$(local_sentinel_master)"
  is_other_node "$master" && finish handed-over
  # Aborted, such as when the replicas are stopping too. An empty answer is asked again.
  if [ "$master" = "$SELF" ] && [ -n "$flags" ]; then
    case "$flags" in *failover_in_progress*) ;; *) finish done ;; esac
  fi
  sleep 1
done
finish done
