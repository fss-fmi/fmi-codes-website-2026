# shellcheck shell=bash
# Sourced by deploy-stateful.sh, rotate-datastore-password.sh and test-stateful.sh: what they need
# to know about the stateful tier, read from its manifests under infra/k8s/stateful
# (tests/test_stateful_manifests.py runs these against the same files), and how test-stateful.sh
# reads the logs it saves.

# $1 k8s dir, $2 env (prod|staging)
stateful_overlay() {
  printf '%s\n' "$1/stateful/overlays/$2"
}

# $1 overlay dir
stateful_namespace() {
  sed -n 's/^namespace:[[:space:]]*//p' "$1/kustomization.yaml" | head -n 1
}

# $1 overlay dir, $2 APP_DB_NAME or APP_DB_USER: the database and role 00-init.sh creates
stateful_db_setting() {
  sed -n "s/^$2=//p" "$1/postgres.env" | head -n 1
}

# $1 k8s dir: redis-node's replica count (no overlay changes it)
stateful_redis_replicas() {
  awk '/^kind: StatefulSet$/ { s = 1 } s && /^  replicas:/ { print $2; exit }' "$1/stateful/base/redis.yaml"
}

# $1 k8s dir: the Sentinel master set
stateful_master_set() {
  sed -n 's/^MASTER_SET=//p' "$1/stateful/base/redis-lib.sh" | head -n 1
}

# $1 a log saved with kubectl logs --timestamps, $2 an RFC 3339 time such as
# 2026-12-13T00:00:00.5Z: the lines stamped at or after $2, stamp removed. kubectl stamps in the
# node's own UTC offset, so the stamps are compared as times (to the nanosecond), not as text.
# Fails on a line without an RFC 3339 stamp, so a check built on the log can't pass on lines it
# never saw, except a last line with no newline: a follower cut off mid-stamp leaves a fragment.
stateful_log_since() {
  local cutoff stamp line ended shape='^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$'
  cutoff="$(date -u -d "$2" +%s%N)" || return 1
  while :; do
    if IFS= read -r line; then ended=1; else ended=0; [ -n "$line" ] || break; fi
    stamp=""
    if [[ "${line%% *}" =~ $shape ]]; then stamp="$(date -u -d "${line%% *}" +%s%N)"; fi
    if [ -z "$stamp" ]; then
      [ "$ended" = 0 ] && break
      return 1
    fi
    line="${line#"${line%% *}"}"
    [ "$stamp" -lt "$cutoff" ] || printf '%s\n' "${line# }"
    [ "$ended" = 1 ] || break
  done < "$1"
}
