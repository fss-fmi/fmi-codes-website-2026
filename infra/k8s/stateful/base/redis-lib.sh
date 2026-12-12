# Sourced by the start scripts, which regenerate their config on every start, and the preStop ones.
MASTER_SET=mymaster
SENTINEL_QUORUM=2
SENTINEL_DOWN_AFTER_MS=5000
SENTINEL_FAILOVER_TIMEOUT_MS=10000
SENTINEL_PARALLEL_SYNCS=1
# How long a stopping master waits for its handover, then how long its sentinel stays up so the
# others hear of the switch (hello messages go out every 2 s) before the old master is gone. A
# refused handover is asked for again until HANDOVER_ASK_CUTOFF_S before the wait ends, and given
# up after HANDOVER_NO_REPLICA_PASSES passes in a row with no replica connected. Calls to this
# pod's own sentinel and Redis give up after LOCAL_TIMEOUT_S. redis.yaml's
# terminationGracePeriodSeconds covers the waits, a last loop pass and Redis's own shutdown.
HANDOVER_WAIT_S=20
HANDOVER_ASK_CUTOFF_S=5
HANDOVER_NO_REPLICA_PASSES=3
HELLO_WAIT_S=4
LOCAL_TIMEOUT_S=2
# What redis-prestop.sh is doing, for sentinel-prestop.sh (an emptyDir both containers mount;
# redis-start.sh clears it): started, then handed-over or done.
HANDOVER_STATE=/handover/state

: "${POD_NAME:?}" "${POD_NAMESPACE:?}" "${REDISCLI_AUTH:?}"
HEADLESS="redis-headless.$POD_NAMESPACE.svc.cluster.local"
SELF="$POD_NAME.$HEADLESS"
FIRST="redis-node-0.$HEADLESS"

# The master as the sentinels name it. Anything else (no sentinel up yet, an error such as
# NOAUTH from a sentinel still on another password) falls back to redis-node-0, so a full
# restart comes back with node 0 as master.
current_master() {
  reply="$(timeout 5 redis-cli -h "redis.$POD_NAMESPACE.svc.cluster.local" -p 26379 \
    sentinel get-master-addr-by-name "$MASTER_SET" 2>/dev/null)" || reply=""
  host="$(printf '%s\n' "$reply" | head -n 1)"
  if printf '%s\n' "$host" | grep -Eq '^redis-node-[0-9]+\.redis-headless\.'; then
    printf '%s\n' "$host"
  else
    printf '%s\n' "$FIRST"
  fi
}

# The master as this pod's own sentinel names it; empty when it doesn't answer.
local_sentinel_master() {
  timeout "$LOCAL_TIMEOUT_S" redis-cli -p 26379 sentinel get-master-addr-by-name "$MASTER_SET" \
    2>/dev/null | head -n 1
}

# This pod's sentinel's flags for the master set; they hold failover_in_progress while one runs.
# Empty when it doesn't answer.
local_sentinel_flags() {
  timeout "$LOCAL_TIMEOUT_S" redis-cli -p 26379 sentinel master "$MASTER_SET" 2>/dev/null \
    | awk 'prev == "flags" { print; exit } { prev = $0 }'
}

# This pod's Redis role (master or slave); empty when it doesn't answer.
local_role() {
  timeout "$LOCAL_TIMEOUT_S" redis-cli role 2>/dev/null | head -n 1
}

# $1 is another node's name, as a sentinel gives it, so not this pod's and not an empty answer.
is_other_node() {
  case "$1" in
    "$SELF") return 1 ;;
    redis-node-[0-9]*."$HEADLESS") return 0 ;;
    *) return 1 ;;
  esac
}

# A config-file string: double quotes, with backslashes and quotes escaped.
quoted() {
  printf '"%s"' "$(printf '%s' "$1" | sed 's/[\\"]/\\&/g')"
}
