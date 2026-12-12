#!/bin/sh
# The redis container's preStop. A master has this pod's sentinel hand its role to a replica, as
# the Bitnami chart did, so a rollout or a drain doesn't leave writes failing until Sentinel's
# down-after runs out. Unlike the chart it doesn't pause writes: CLIENT PAUSE WRITE also holds
# the other sentinels' hello PUBLISH, and with it their PINGs on the same link, so they could
# mark this master down mid-handover. The app fails open on a write that doesn't land either way.
# Sentinel refuses the handover while it knows no replica it can promote, such as when the only
# linked one restarted moments ago, so a refusal is asked again each second. It stops asking
# HANDOVER_ASK_CUTOFF_S before the wait ends: an OK any later could leave the leading sentinel
# stopping mid-failover, which is worse than a refusal, after which the other sentinels fail the
# stopped master over. With no replica connected at all, on the last node of a full stop, it
# returns at once. The pod stops whatever happens, so this always exits 0.
set -u
. /scripts/lib.sh

deadline=$(($(date +%s) + HANDOVER_WAIT_S))
ask_deadline=$((deadline - HANDOVER_ASK_CUTOFF_S))
finish() {
  printf '%s\n' "$1" > "$HANDOVER_STATE"
  exit 0
}
printf 'started\n' > "$HANDOVER_STATE"

[ "$(local_role)" = master ] || finish done
[ "$(local_sentinel_master)" = "$SELF" ] || finish done
while :; do
  info="$(timeout "$LOCAL_TIMEOUT_S" redis-cli info replication 2>/dev/null | tr -d '\r')"
  printf '%s\n' "$info" | grep -qx 'connected_slaves:0' && finish done
  # Sentinel refuses anyway until a replica is online. INPROG: a failover already runs, which the
  # wait below watches just the same.
  if printf '%s\n' "$info" | grep -q '^slave[0-9]*:.*state=online'; then
    reply="$(timeout "$LOCAL_TIMEOUT_S" redis-cli -p 26379 sentinel failover "$MASTER_SET" 2>/dev/null)"
    case "$reply" in OK | INPROG*) break ;; esac
  fi
  sleep 1
  [ "$(date +%s)" -lt "$ask_deadline" ] || finish done
done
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
