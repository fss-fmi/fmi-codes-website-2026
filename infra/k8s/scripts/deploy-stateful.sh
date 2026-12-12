#!/usr/bin/env bash

set -euo pipefail

ENV="${ENV:-staging}"
case "$ENV" in
  prod|staging) ;;
  *) echo "Error: ENV must be 'prod' or 'staging', got '$ENV'." >&2; exit 1 ;;
esac

DB_SECRET="fmi-codes-db"
REDIS_SECRET="fmi-codes-redis"
INITDB_CONFIGMAP="postgres-initdb"

READY_TIMEOUT="${READY_TIMEOUT:-300}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$K8S_DIR/../.." && pwd)"
SCHEMA_SQL="${SCHEMA_SQL:-$REPO_ROOT/backend/database/schema.sql}"
# shellcheck source=lib/stateful.sh
. "$SCRIPT_DIR/lib/stateful.sh"
OVERLAY="$(stateful_overlay "$K8S_DIR" "$ENV")"

log() { printf '\n\033[1;32m==> %s\033[0m\n' "$1"; }
die() { echo "Error: $1" >&2; exit 1; }

command -v kubectl >/dev/null 2>&1 || die "kubectl not found — run install-tools.sh first."
[ -f "$SCHEMA_SQL" ]                 || die "schema not found at $SCHEMA_SQL"
[ -f "$OVERLAY/kustomization.yaml" ] || die "missing $OVERLAY/kustomization.yaml"

OVERLAY_NAMESPACE="$(stateful_namespace "$OVERLAY")"
[ -n "$OVERLAY_NAMESPACE" ] || die "could not read the namespace from $OVERLAY/kustomization.yaml"
NAMESPACE="${NAMESPACE:-$OVERLAY_NAMESPACE}"
[ "$NAMESPACE" = "$OVERLAY_NAMESPACE" ] \
  || die "NAMESPACE is '$NAMESPACE', but the $ENV overlay applies to '$OVERLAY_NAMESPACE'."
DB_NAME="$(stateful_db_setting "$OVERLAY" APP_DB_NAME)"
DB_USER="$(stateful_db_setting "$OVERLAY" APP_DB_USER)"
REDIS_MASTER_SET="$(stateful_master_set "$K8S_DIR")"
[ -n "$DB_NAME" ]          || die "could not read APP_DB_NAME from $OVERLAY/postgres.env"
[ -n "$DB_USER" ]          || die "could not read APP_DB_USER from $OVERLAY/postgres.env"
[ -n "$REDIS_MASTER_SET" ] || die "could not read MASTER_SET from $K8S_DIR/stateful/base/redis-lib.sh"

kubectl cluster-info >/dev/null 2>&1 \
  || die "no reachable cluster — bootstrap it with bootstrap-k3s.sh first."

# Applying over the old Bitnami releases fails halfway on immutable StatefulSet fields and takes
# over Services that a later `helm uninstall` would then delete.
log "Checking that no Bitnami Helm release still runs the stateful tier"
cutover="move it off the charts first (docs/runbook/index.md, 'Moving off the Bitnami charts')"
if command -v helm >/dev/null 2>&1; then
  for release in postgres redis; do
    if helm -n "$NAMESPACE" status "$release" >/dev/null 2>&1; then
      die "Helm release '$release' exists in $NAMESPACE; $cutover."
    fi
  done
fi
for sts in postgres redis-node; do
  managed="$(kubectl -n "$NAMESPACE" get statefulset "$sts" --ignore-not-found \
    -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}')"
  [ "$managed" != "Helm" ] || die "StatefulSet $sts in $NAMESPACE is managed by Helm; $cutover."
done

gen_password() {
  head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32
}

log "Ensuring namespace '$NAMESPACE' exists"
kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 \
  || kubectl create namespace "$NAMESPACE"

log "Ensuring Postgres secret '$DB_SECRET'"
if kubectl -n "$NAMESPACE" get secret "$DB_SECRET" >/dev/null 2>&1; then
  echo "Secret $DB_SECRET already exists — leaving its passwords untouched."
else
  db_password="$(gen_password)"
  admin_password="$(gen_password)"
  kubectl -n "$NAMESPACE" create secret generic "$DB_SECRET" \
    --from-literal=password="$db_password" \
    --from-literal=postgres-password="$admin_password"
  echo "Created $DB_SECRET with freshly generated passwords."
fi

log "Ensuring Redis secret '$REDIS_SECRET'"
if kubectl -n "$NAMESPACE" get secret "$REDIS_SECRET" >/dev/null 2>&1; then
  echo "Secret $REDIS_SECRET already exists — leaving its password untouched."
else
  redis_password="$(gen_password)"
  kubectl -n "$NAMESPACE" create secret generic "$REDIS_SECRET" \
    --from-literal=redis-password="$redis_password"
  echo "Created $REDIS_SECRET with a freshly generated password."
fi

log "Syncing schema ConfigMap '$INITDB_CONFIGMAP' from $SCHEMA_SQL"
kubectl -n "$NAMESPACE" create configmap "$INITDB_CONFIGMAP" \
  --from-file=01_schema.sql="$SCHEMA_SQL" \
  --dry-run=client -o yaml \
  | kubectl label --local -f - app.kubernetes.io/managed-by=deploy-stateful -o yaml \
  | kubectl apply -f -

# Prod's StatefulSets name this class, and on a new cluster Phase 2 runs before Flux applies it
# with the ingress overlay.
if [ "$ENV" = "prod" ]; then
  log "Applying the prod PriorityClass"
  kubectl apply -f "$K8S_DIR/overlays/prod/ingress/priority-class.yaml"
fi

log "Applying the $ENV stateful tier ($OVERLAY)"
kubectl apply -k "$OVERLAY"

log "Waiting for Postgres"
kubectl -n "$NAMESPACE" rollout status statefulset/postgres --timeout="${READY_TIMEOUT}s"
log "Waiting for Redis Sentinel"
kubectl -n "$NAMESPACE" rollout status statefulset/redis-node --timeout="${READY_TIMEOUT}s"

log "Deployed. Current state in '$NAMESPACE':"
kubectl -n "$NAMESPACE" get pods -o wide
kubectl -n "$NAMESPACE" get svc

cat <<EOF

Stateful tier ($ENV) is up. Connection coordinates for the app tier (Phase 3):
  Postgres : postgres.$NAMESPACE.svc.cluster.local:5432
             DB=$DB_NAME USER=$DB_USER
             password  -> secret/$DB_SECRET key 'password'
  Redis    : sentinel  redis.$NAMESPACE.svc.cluster.local:26379  (master set '$REDIS_MASTER_SET')
             password  -> secret/$REDIS_SECRET key 'redis-password'
             app env: REDIS_SENTINELS=redis.$NAMESPACE.svc.cluster.local:26379
                      REDIS_MASTER_NAME=$REDIS_MASTER_SET

Verify (see docs/runbook/index.md 'Phase 2' for the full checklist):
  kubectl -n $NAMESPACE get pods
  kubectl -n $NAMESPACE exec redis-node-0 -c sentinel -- \\
    redis-cli -p 26379 sentinel master $REDIS_MASTER_SET
EOF
