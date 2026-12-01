# Sourced by redis-start.sh and sentinel-start.sh, which regenerate their config on every start.
MASTER_SET=mymaster
SENTINEL_QUORUM=2
SENTINEL_DOWN_AFTER_MS=5000
SENTINEL_FAILOVER_TIMEOUT_MS=10000
SENTINEL_PARALLEL_SYNCS=1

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

# A config-file string: double quotes, with backslashes and quotes escaped.
quoted() {
  printf '"%s"' "$(printf '%s' "$1" | sed 's/[\\"]/\\&/g')"
}
