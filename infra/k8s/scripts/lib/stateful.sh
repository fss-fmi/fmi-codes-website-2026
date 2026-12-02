# shellcheck shell=bash
# Sourced by deploy-stateful.sh and rotate-datastore-password.sh: what they need to know about the
# stateful tier, read from its manifests under infra/k8s/stateful (tests/test_stateful_manifests.py
# runs these against the same files).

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
