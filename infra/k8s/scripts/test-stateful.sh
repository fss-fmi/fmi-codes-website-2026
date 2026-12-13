#!/usr/bin/env bash
# CI's Stateful tier job: deploys the staging stateful tier with deploy-stateful.sh on a
# throwaway k3d cluster, under staging's ResourceQuota and LimitRange, and proves it works and
# that the quota refuses a pod too big for it. Postgres: the app role owns everything and every
# login needs the right password; Redis: one master that every sentinel names, a hung master
# failing over, a master's pod handing over before it stops, a full stop and start followed by
# two rolling restarts of every pod (the master restarted last, then in the middle); then
# rotate-datastore-password.sh db, db-admin and redis end to end.
# Destructive (it stops Redis and changes passwords), so it refuses any context but k3d's.

set -euo pipefail

ENV=staging
READY_TIMEOUT="${READY_TIMEOUT:-300}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$K8S_DIR/../.." && pwd)"
# shellcheck source=lib/stateful.sh
. "$SCRIPT_DIR/lib/stateful.sh"
# shellcheck source=lib/rollout.sh
. "$SCRIPT_DIR/lib/rollout.sh"
OVERLAY="$(stateful_overlay "$K8S_DIR" "$ENV")"
NS="$(stateful_namespace "$OVERLAY")"
DB="$(stateful_db_setting "$OVERLAY" APP_DB_NAME)"
DB_USER="$(stateful_db_setting "$OVERLAY" APP_DB_USER)"
MASTER_SET="$(stateful_master_set "$K8S_DIR")"
HEADLESS="redis-headless.$NS.svc.cluster.local"
NODES=(redis-node-0 redis-node-1 redis-node-2)

log() { printf '\n\033[1;32m==> %s\033[0m\n' "$1"; }
die() { echo "FAIL: $1" >&2; exit 1; }
ok() { echo "  ok  $1"; }

context="$(kubectl config current-context)"
case "$context" in
  k3d-*) ;;
  *) die "refusing to run against context '$context': only a throwaway k3d cluster" ;;
esac

secret() {
  kubectl -n "$NS" get secret "$1" -o "jsonpath={.data.$2}" | base64 -d
}

# $1 password, $2 user, $3 database, $4 host (the socket directory or an address), $5 SQL.
# The password is stdin's first line, never an argument.
psql_at() {
  local pw="$1"; shift
  # shellcheck disable=SC2016 # expands in the pod's shell
  printf '%s\n' "$pw" | kubectl -n "$NS" exec -i postgres-0 -c postgresql -- bash -c \
    'IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -X -v ON_ERROR_STOP=1 -tA -U "$1" -d "$2" -h "$3" -c "$4"' \
    _ "$@"
}

# $1 pod, $2 container, then redis-cli arguments; the container's REDISCLI_AUTH logs in.
rcli() {
  local pod="$1" container="$2"; shift 2
  kubectl -n "$NS" exec "$pod" -c "$container" -- redis-cli "$@" | tr -d '\r'
}

role() { rcli "$1" redis role | head -n 1; }

# The master as the sentinel in $1 names it
named_master() { rcli "$1" sentinel -p 26379 sentinel get-master-addr-by-name "$MASTER_SET" | head -n 1; }

# $1 pod, $2 field of `SENTINEL MASTER`
sentinel_field() {
  rcli "$1" sentinel -p 26379 sentinel master "$MASTER_SET" | awk -v f="$2" 'prev == f { print; exit } { prev = $0 }'
}

# $1 seconds, $2 what failed, then the command that must succeed
wait_for() {
  local seconds="$1" what="$2"; shift 2
  for _ in $(seq 1 "$seconds"); do
    if "$@" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  die "$what (waited ${seconds}s)"
}

# $1 is master, the other nodes replicate from it, and every sentinel names it, sees both
# replicas and both other sentinels, and can reach quorum.
cluster_settled() {
  local master="$1" pod info
  [ "$(role "$master")" = "master" ] || return 1
  for pod in "${NODES[@]}"; do
    if [ "$pod" != "$master" ]; then
      [ "$(role "$pod")" = "slave" ] || return 1
      info="$(rcli "$pod" redis info replication)"
      grep -qx "master_host:$master.$HEADLESS" <<< "$info" || return 1
      grep -qx 'master_link_status:up' <<< "$info" || return 1
    fi
    [ "$(named_master "$pod")" = "$master.$HEADLESS" ] || return 1
    [ "$(sentinel_field "$pod" num-slaves)" = 2 ] || return 1
    [ "$(sentinel_field "$pod" num-other-sentinels)" = 2 ] || return 1
    rcli "$pod" sentinel -p 26379 sentinel ckquorum "$MASTER_SET" | grep -q '^OK 3 usable' || return 1
  done
}

# $1 the old master; the sentinels in the other arguments all name one other node, which says
# it is master.
failed_over_from() {
  local old="$1" pod named master=""
  shift
  for pod in "$@"; do
    named="$(named_master "$pod")"
    case "$named" in redis-node-[0-9]."$HEADLESS") ;; *) return 1 ;; esac
    [ "$named" != "$old.$HEADLESS" ] || return 1
    [ -z "$master" ] || [ "$named" = "$master" ] || return 1
    master="$named"
  done
  [ "$(role "${master%%.*}")" = "master" ]
}

# $1 pod to write from, $2 key, $3 replicas that must acknowledge it. Asks the redis Service's
# sentinels for the master, as the app does.
write_via_sentinel() {
  # shellcheck disable=SC2016 # expands in the pod's shell
  kubectl -n "$NS" exec "$1" -c redis -- sh -c '
    master="$(redis-cli -h redis -p 26379 sentinel get-master-addr-by-name "$0" | head -n 1)"
    [ "$(redis-cli -h "$master" set "$1" written)" = OK ] || exit 1
    [ "$(redis-cli -h "$master" wait "$2" 10000)" -ge "$2" ]' "$MASTER_SET" "$2" "$3"
}

has_key() { [ "$(rcli "$1" redis get "$2")" = "written" ]; }

# $1 sentinel pod, $2 node: the node's replica priority as that sentinel last read it.
known_priority() {
  rcli "$1" sentinel -p 26379 sentinel replicas "$MASTER_SET" | awk -v node="$2.$HEADLESS" \
    'prev == "ip" { ip = $0 } prev == "slave-priority" && ip == node { print; exit } { prev = $0 }'
}

# Every sentinel has read $1's replica priority as $2.
priority_known() {
  local pod
  for pod in "${NODES[@]}"; do [ "$(known_priority "$pod" "$1")" = "$2" ] || return 1; done
}

# Every node has a non-empty file in directory $1.
all_nonempty() {
  local pod
  for pod in "${NODES[@]}"; do [ -s "$1/$pod" ] || return 1; done
}

# $1 a pod, $2 the failure. Called from roll_and_check: prints the old sentinel's saved log and
# the lines the check read (its logs and sentinel_log), so a red roll says why, then dies.
roll_log_die() {
  {
    echo "--- the old sentinel's saved log in $1 (last 40 lines)"
    tail -n 40 "$logs/$1"
    echo "--- the lines the check read for $1 (last 60)"
    printf '%s\n' "$sentinel_log" | tail -n 60
  } >&2
  die "$2"
}

# $1 the master before the roll. Restarts every pod in StatefulSet order, highest ordinal first,
# as deploy-stateful.sh does after a template change. The master's pod has to hand over with no
# sentinel seeing it down, and the roll has to leave both replicas linked to the new master
# (none chained behind a replica, none unknown to a sentinel) with no write lost.
roll_and_check() {
  local old="$1" key="stateful-ci:roll-$1" since new pod sentinel_log old_log new_log switch_event logs followers=()
  write_via_sentinel "$old" "$key" 2 || die "a write before rolling with $old as master failed"
  # To the nanosecond, so a follower's line from earlier in the same second is cut too.
  since="$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)"
  # kubectl logs reads only a pod's current container, so each old sentinel's log is followed
  # until the roll replaces its pod, or the sentinels restarted after the handover go unchecked.
  logs="$(mktemp -d)"
  # Each prints its last earlier line at once, so a follower is known to hold the old container
  # before the roll starts; the lines from before the roll are dropped when it is read.
  for pod in "${NODES[@]}"; do
    timeout "$((READY_TIMEOUT + 60))" kubectl -n "$NS" logs -f "$pod" -c sentinel --timestamps \
      --tail=1 > "$logs/$pod" 2>/dev/null &
    followers+=("$!")
  done
  wait_for 30 "a sentinel's log could not be followed" all_nonempty "$logs"
  rollout_restart "$NS" statefulset/redis-node "$READY_TIMEOUT" >/dev/null
  wait "${followers[@]}" || true
  wait_for 60 "no node took over from $old in the roll" failed_over_from "$old" "${NODES[@]}"
  new="$(named_master "$old")"
  new="${new%%.*}"
  wait_for 120 "the roll left a replica unlinked, chained or unknown around $new" cluster_settled "$new"
  for pod in "${NODES[@]}"; do
    # The old sentinel's log, then the new one's: each pod has one of them up at the switch.
    old_log="$(stateful_log_since "$logs/$pod" "$since")" \
      || die "the saved log of the old sentinel in $pod has a line it could not date"
    new_log="$(kubectl -n "$NS" logs "$pod" -c sentinel --since-time="$since")" \
      || die "could not read the log of the new sentinel in $pod"
    sentinel_log="$old_log
$new_log"
    # The old master's own sentinel led the handover. It logs +switch-master only once the other
    # replica has resynced, after its pod may already be stopping, so it shows its promotion of
    # the new master instead, which it always logs before the handover counts as done.
    switch_event='+switch-master'
    [ "$pod" != "$old" ] || switch_event='+promoted-slave'
    grep -q -- "$switch_event" <<< "$sentinel_log" \
      || roll_log_die "$pod" "the sentinel in $pod never logged $switch_event in the roll"
    ! grep -q "+odown master $MASTER_SET" <<< "$sentinel_log" \
      || roll_log_die "$pod" "the sentinel in $pod saw $old go down in the roll: it stopped without handing over"
    ! grep -q -- '-failover-abort' <<< "$sentinel_log" \
      || roll_log_die "$pod" "the sentinel in $pod aborted a failover in the roll"
  done
  for pod in "${NODES[@]}"; do has_key "$pod" "$key" || die "$pod lost a write in the roll"; done
  write_via_sentinel "$new" "$key-after" 2 || die "a write after the roll did not reach both replicas"
  rm -rf "$logs"
  ok "the roll moved the master from $old to $new with no sentinel seeing it down, both replicas linked to it and no write lost"
}

pod_uids() {
  kubectl -n "$NS" get pods -l 'app.kubernetes.io/instance in (postgres,redis)' \
    -o jsonpath='{range .items[*]}{.metadata.name}={.metadata.uid} {end}'
}

# As the superuser: pg_settings leaves out superuser-only rows such as config_file for fmi_app.
setting() {
  psql_at "$admin_pw" postgres postgres 127.0.0.1 "SELECT setting FROM pg_settings WHERE lower(name) = '$1'"
}

# $1 the container's CPU limit. Admission runs, the quota included, but nothing is created.
probe_pod() {
  kubectl -n "$NS" create --dry-run=server -o name -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: quota-probe
spec:
  containers:
    - name: probe
      image: busybox
      resources:
        limits:
          cpu: "$1"
EOF
}

# On staging Flux applies these with the app overlay; here every restart and failover below runs
# under them.
log "Applying $NS's quota and LimitRange"
kubectl get namespace "$NS" >/dev/null 2>&1 || kubectl create namespace "$NS"
kubectl apply -f "$K8S_DIR/overlays/$ENV/guards.yaml"

log "Deploying the $ENV stateful tier"
ENV="$ENV" bash "$SCRIPT_DIR/deploy-stateful.sh"
before="$(pod_uids)"
ENV="$ENV" bash "$SCRIPT_DIR/deploy-stateful.sh" >/dev/null
[ "$(pod_uids)" = "$before" ] || die "a second deploy-stateful.sh run restarted pods"
ok "a second run changes nothing"

log "The quota admits a small pod and refuses one too big for it"
out="$(probe_pod 100m 2>&1)" || die "a pod that fits the quota was refused: $out"
if out="$(probe_pod 20 2>&1)"; then
  die "a pod with a 20-core limit was admitted"
fi
grep -q 'exceeded quota' <<< "$out" || die "unexpected refusal: $out"
ok "a 100m pod is admitted and a 20-core one refused with 'exceeded quota'"

log "Postgres: ownership, settings and passwords"
app_pw="$(secret fmi-codes-db password)"
admin_pw="$(secret fmi-codes-db postgres-password)"
socket=/var/run/postgresql
service="postgres.$NS.svc.cluster.local"

tables="$(grep -ciE '^[[:space:]]*CREATE TABLE' "$REPO_ROOT/backend/database/schema.sql")"
[ "$tables" -gt 0 ] || die "no CREATE TABLE in schema.sql"
as_app() { psql_at "$app_pw" "$DB_USER" "$DB" "$socket" "$1"; }
[ "$(as_app "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")" = "$tables" ] \
  || die "expected $tables tables"
[ "$(as_app "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tableowner <> current_user")" = 0 ] \
  || die "a table is not owned by $DB_USER"
[ "$(as_app "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND pg_get_userbyid(p.proowner) <> current_user")" = 0 ] \
  || die "a function is not owned by $DB_USER"
[ "$(as_app "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()")" = "$DB_USER" ] \
  || die "$DB is not owned by $DB_USER"
[ "$(as_app "SELECT rolsuper OR rolcreatedb OR rolcreaterole FROM pg_roles WHERE rolname = current_user")" = f ] \
  || die "$DB_USER has superuser, CREATEDB or CREATEROLE"
ok "$DB_USER owns $DB, its $tables tables and its functions, with no extra role rights"

for host in "$socket" 127.0.0.1 "$service"; do
  [ "$(psql_at "$app_pw" "$DB_USER" "$DB" "$host" 'SELECT 1')" = 1 ] || die "$DB_USER can't log in on $host"
  [ "$(psql_at "$admin_pw" postgres postgres "$host" 'SELECT 1')" = 1 ] || die "postgres can't log in on $host"
  for user in "$DB_USER" postgres; do
    if out="$(psql_at wrong-password "$user" postgres "$host" 'SELECT 1' 2>&1)"; then
      die "$user logged in on $host with a wrong password"
    fi
    grep -q 'password authentication failed' <<< "$out" || die "unexpected error for $user on $host: $out"
  done
done
ok "the right passwords log in and wrong ones are refused on the socket, 127.0.0.1 and the Service"

# shellcheck disable=SC2016 # expands in the pod's shell
initdb_conf="$(kubectl -n "$NS" exec postgres-0 -c postgresql -- sh -c 'cat "$PGDATA/postgresql.conf"')"
missing="$(comm -23 <(grep -oE '^[a-z_]+' <<< "$initdb_conf" | sort -u) \
  <(grep -oE '^[a-z_]+' "$OVERLAY/postgresql.conf" | sort -u))"
[ -z "$missing" ] || die "initdb sets settings the overlay's postgresql.conf lacks: $missing"
# Read from the overlay: the load test window raises it (docs/testing.md).
max_connections="$(awk '$1 == "max_connections" { print $3 }' "$OVERLAY/postgresql.conf")"
[ -n "$max_connections" ] || die "no max_connections in $OVERLAY/postgresql.conf"
for pair in "config_file=/etc/postgresql/postgresql.conf" "max_connections=$max_connections" \
  "listen_addresses=*" "tcp_user_timeout=10000" "tcp_keepalives_idle=30" "timezone=Etc/UTC" \
  "password_encryption=scram-sha-256"; do
  [ "$(setting "${pair%%=*}")" = "${pair#*=}" ] || die "${pair%%=*} is not ${pair#*=}"
done
ok "the server runs on the overlay's settings, which cover everything initdb would have set"

log "Redis: one master, every sentinel agrees, auth everywhere"
wait_for 120 "the sentinels never settled on redis-node-0" cluster_settled redis-node-0
ok "redis-node-0 is master, both replicas linked, all three sentinels name it with quorum"
for pod in "${NODES[@]}"; do
  for port in 6379 26379; do
    out="$(kubectl -n "$NS" exec "$pod" -c redis -- env REDISCLI_AUTH=wrong-password redis-cli -p "$port" ping 2>&1 || true)"
    grep -q 'WRONGPASS\|invalid password' <<< "$out" || die "$pod:$port took a wrong password: $out"
    out="$(kubectl -n "$NS" exec "$pod" -c redis -- env -u REDISCLI_AUTH redis-cli -p "$port" ping 2>&1 || true)"
    grep -q 'NOAUTH' <<< "$out" || die "$pod:$port answered without a password: $out"
  done
done
ok "every node and sentinel refuses a missing or wrong password"
write_via_sentinel redis-node-1 stateful-ci:first 2 || die "a write through Sentinel failed"
for pod in "${NODES[@]}"; do has_key "$pod" stateful-ci:first || die "$pod lacks the write"; done
ok "a write through Sentinel reached the master and both replicas"

log "Redis: a hung master fails over"
# The pod keeps running but answers no PING, so the sentinels have to agree it is down and elect
# a leader. Stopping the pod instead would hand over first (the next check).
rcli redis-node-0 redis client pause 20000 all >/dev/null
wait_for 60 "no failover while redis-node-0 hung" failed_over_from redis-node-0 "${NODES[@]}"
new_master="$(named_master redis-node-1)"
new_master="${new_master%%.*}"
ok "the sentinels agreed redis-node-0 was down and promoted $new_master"
has_key "$new_master" stateful-ci:first || die "the promoted master lost the first write"
write_via_sentinel "$new_master" stateful-ci:second 1 || die "a write to the promoted master failed"
wait_for 120 "redis-node-0 never rejoined as a replica of $new_master" cluster_settled "$new_master"
wait_for 30 "redis-node-0 never caught up" has_key redis-node-0 stateful-ci:second
ok "redis-node-0 came back as a replica of $new_master and caught up"

log "Redis: a master's pod hands over before it stops"
old_master="$new_master"
others=()
for pod in "${NODES[@]}"; do [ "$pod" = "$old_master" ] || others+=("$pod"); done
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
kubectl -n "$NS" delete pod "$old_master" --timeout=120s >/dev/null
wait_for 30 "no node took over from $old_master" failed_over_from "$old_master" "${others[@]}"
# Without the handover the others would mark the stopped master objectively down and elect a
# leader to fail it over; with it they only take the new config from its sentinel.
for pod in "${others[@]}"; do
  sentinel_log="$(kubectl -n "$NS" logs "$pod" -c sentinel --since-time="$since")"
  grep -q '+switch-master' <<< "$sentinel_log" || die "the sentinel in $pod never switched masters"
  ! grep -q "+odown master $MASTER_SET" <<< "$sentinel_log" \
    || die "the sentinel in $pod saw $old_master go down: it stopped without handing over"
done
new_master="$(named_master "${others[0]}")"
new_master="${new_master%%.*}"
ok "$old_master handed over to $new_master before it stopped; no sentinel saw it down"
wait_for 120 "$old_master never rejoined as a replica of $new_master" cluster_settled "$new_master"
write_via_sentinel "${others[0]}" stateful-ci:third 2 || die "a write after the handover failed"
for pod in "${NODES[@]}"; do
  has_key "$pod" stateful-ci:second || die "$pod lost a write in the handover"
  has_key "$pod" stateful-ci:third || die "$pod lacks the write after the handover"
done
ok "$old_master came back as a replica of $new_master and no write was lost"

log "Redis: a full stop and start"
kubectl -n "$NS" scale statefulset redis-node --replicas=0 >/dev/null
for pod in "${NODES[@]}"; do
  kubectl -n "$NS" wait --for=delete "pod/$pod" --timeout=120s >/dev/null 2>&1 || true
done
kubectl -n "$NS" scale statefulset redis-node --replicas=3 >/dev/null
kubectl -n "$NS" rollout status statefulset/redis-node --timeout="${READY_TIMEOUT}s" >/dev/null
wait_for 120 "after a full restart redis-node-0 is not the agreed master" cluster_settled redis-node-0
has_key redis-node-0 stateful-ci:third || die "the data did not survive the restart"
ok "redis-node-0 came back as master with its data, replicas linked, sentinels agreed"

log "Redis: a rolling restart with the master restarted last"
roll_and_check redis-node-0

log "Redis: a rolling restart with the master restarted in the middle"
# The master on redis-node-1, so redis-node-2 restarts and resyncs just before the master's pod
# hands over (#359's chained replica). Priority 0 keeps redis-node-0 from winning both the move
# here and that handover; its own restart in the roll regenerates its config, which drops it.
rcli redis-node-0 redis config set replica-priority 0 >/dev/null
wait_for 30 "the sentinels never read redis-node-0's priority 0" priority_known redis-node-0 0
if [ "$(named_master redis-node-1)" != "redis-node-1.$HEADLESS" ]; then
  [ "$(rcli redis-node-1 sentinel -p 26379 sentinel failover "$MASTER_SET")" = OK ] \
    || die "the sentinels refused to move the master to redis-node-1"
fi
wait_for 120 "redis-node-1 never became the settled master" cluster_settled redis-node-1
roll_and_check redis-node-1

log "Password rotation, end to end"
for target in db db-admin redis; do
  started=$SECONDS
  ENV="$ENV" bash "$SCRIPT_DIR/rotate-datastore-password.sh" "$target"
  ok "rotate-datastore-password.sh $target ($((SECONDS - started)) s)"
done
new_app_pw="$(secret fmi-codes-db password)"
[ "$new_app_pw" != "$app_pw" ] || die "the app password did not change"
[ "$(psql_at "$new_app_pw" "$DB_USER" "$DB" "$service" 'SELECT 1')" = 1 ] \
  || die "the rotated app password doesn't log in over the Service"
wait_for 120 "the sentinels did not settle after the Redis rotation" cluster_settled redis-node-0
write_via_sentinel redis-node-2 stateful-ci:rotated 2 || die "a write through Sentinel failed after the rotation"
ok "the new passwords work for Postgres over the Service and for Redis through Sentinel"

log "All stateful tier checks passed"
