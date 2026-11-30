#!/usr/bin/env bash
# Renders kube-prometheus-stack with the kps HelmRelease's values, applies its postRenderer
# patches the way Flux does, and checks that monitoring can read no Secret outside its own
# namespace (ADR-021). `helm template` alone skips the postRenderer, so a chart bump that moves
# the operator's rules would pass it. A second render with the chart's default collectors checks
# the HelmRelease's list against them. Needs Docker and network; CI runs this same script.
set -euo pipefail

YQ_IMAGE="mikefarah/yq:4.45.1"
HELM_IMAGE="alpine/helm:3.21.3"
KUBECTL_IMAGE="registry.k8s.io/kubectl:v1.36.2"

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
obs_dir="$repo_root/infra/k8s/base/observability"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
chmod 755 "$work"

# Git Bash would rewrite the container paths below into Windows paths, and Docker Desktop
# needs the Windows form of the host paths.
export MSYS_NO_PATHCONV=1
host_path() {
  if pwd -W >/dev/null 2>&1; then (cd "$1" && pwd -W); else echo "$1"; fi
}

hr() {
  docker run --rm -v "$(host_path "$obs_dir"):/obs:ro" "$YQ_IMAGE" \
    "select(.kind == \"HelmRelease\" and .metadata.name == \"kps\") | $1" /obs/helmrelease.yaml
}
query() {
  docker run --rm -v "$(host_path "$work"):/work:ro" "$YQ_IMAGE" "$2" "/work/$1"
}
out() { query out.yaml "$1"; }

fail=0
check() {
  if [ -n "$2" ]; then
    echo "FAIL: $1" >&2
    printf '  %s\n' "$2" >&2
    fail=1
  else
    echo "ok: $1"
  fi
}

chart="$(hr '.spec.chart.spec.chart')"
version="$(hr '.spec.chart.spec.version')"
repo_url="$(docker run --rm -v "$(host_path "$obs_dir"):/obs:ro" "$YQ_IMAGE" \
  'select(.kind == "HelmRepository" and .metadata.name == "prometheus-community") | .spec.url' \
  /obs/helmrelease.yaml)"
release="$(hr '.spec.releaseName')"
namespace="$(hr '.spec.targetNamespace')"
[ "$chart" = "kube-prometheus-stack" ] && [ -n "$version" ] && [ -n "$repo_url" ] \
  || { echo "could not read the chart from $obs_dir/helmrelease.yaml" >&2; exit 1; }

hr '.spec.values' > "$work/values.yaml"
# Without our collector list and without the postRenderer, the chart's defaults: what the list
# is checked against, and what proves the Secret check finds the readers it must.
hr '.spec.values | del(.["kube-state-metrics"].collectors)' > "$work/defaults-values.yaml"
# yq would build an object from the HelmRepository document too (an empty one, which kustomize
# reads first), so only the patch list comes from yq.
{
  printf 'resources:\n  - rendered.yaml\npatches:\n'
  hr '.spec.postRenderers[].kustomize.patches'
} > "$work/kustomization.yaml"
grep -q 'kind: ClusterRole' "$work/kustomization.yaml" \
  || { echo "no ClusterRole postRenderer patch in $obs_dir/helmrelease.yaml" >&2; exit 1; }

echo "Rendering $chart $version as $release in $namespace"
docker run --rm -v "$(host_path "$work"):/work:ro" --entrypoint helm "$HELM_IMAGE" \
  template "$release" "$chart" --repo "$repo_url" --version "$version" \
  --namespace "$namespace" -f /work/values.yaml > "$work/rendered.yaml"
docker run --rm -v "$(host_path "$work"):/work:ro" "$KUBECTL_IMAGE" \
  kustomize /work > "$work/out.yaml"
docker run --rm -v "$(host_path "$work"):/work:ro" --entrypoint helm "$HELM_IMAGE" \
  template "$release" "$chart" --repo "$repo_url" --version "$version" \
  --namespace "$namespace" -f /work/defaults-values.yaml > "$work/defaults.yaml"

# Every check below that looks for nothing would pass on an empty render.
objects() { grep -c '^kind: ' "$1" || true; }
# yq puts a `---` line between results from different documents; count only the kinds.
kinds_read="$(out 'select(.kind != null) | .kind')"
read_back="$(grep -c '^[A-Za-z]' <<< "$kinds_read" || true)"
echo "objects: $(objects "$work/rendered.yaml") rendered, $(objects "$work/out.yaml") after the patches, $read_back read back"
if [ "$read_back" -lt 50 ]; then
  echo "the render came out (almost) empty; the kustomization was:" >&2
  cat "$work/kustomization.yaml" >&2
  exit 1
fi

# Each query is assigned on its own line, so a failing yq stops the script (set -e) instead of
# reading as an empty, passing result.
expect() {
  [ "$1" = "$2" ] || echo "expected '$2', got '$1'"
}

cluster_roles="$(out 'select(.kind == "ClusterRole") | .metadata.name')"
check "the operator's ClusterRole is rendered" \
  "$(grep -qx "$release-operator" <<< "$cluster_roles" || echo "ClusterRole $release-operator not found")"

# yq only prints one name|apiGroups|resources line per rule and awk does the matching: a yq `and`
# over two piped streams first matched nothing, then, bracketed, matched kps-admission, which
# reads no Secrets. An empty apiGroups field is the core group.
secret_readers() {
  query "$1" 'select(.kind == "ClusterRole") | .metadata.name + "|" + ((.rules // [])[] | (((.apiGroups // []) | join(",")) + "|" + ((.resources // []) | join(","))))' \
    | awk -F'|' '{
        core = ($2 == "")
        n = split($2, groups, ",")
        for (i = 1; i <= n; i++) if (groups[i] == "" || groups[i] == "*") core = 1
        m = split($3, resources, ",")
        for (i = 1; i <= m; i++) if (core && (resources[i] == "secrets" || resources[i] == "*")) { print $1; break }
      }' \
    | sort -u
}

chart_readers="$(secret_readers defaults.yaml)"
check "the Secret check finds the chart's own readers in its defaults" \
  "$(for name in "$release-operator" "$release-kube-state-metrics"; do
       grep -qx "$name" <<< "$chart_readers" || echo "ClusterRole $name not found among: ${chart_readers:-nothing}"
     done)"

secret_readers="$(secret_readers out.yaml)"
check "no ClusterRole grants secrets" "$secret_readers"

# Listed without yq booleans and filtered here, for the same reason; the listing must show
# Grafana's own RoleBinding, so the checks that find nothing below aren't reading an empty list.
rbac_objects="$(out 'select(.kind != null) | .kind + "/" + .metadata.name + "/" + (.metadata.namespace // "")')"
check "the listing shows RoleBinding $release-grafana in $namespace" \
  "$(grep -qx "RoleBinding/$release-grafana/$namespace" <<< "$rbac_objects" || echo "not found")"
check "no Grafana ClusterRole or ClusterRoleBinding" \
  "$(grep -E '^ClusterRole(Binding)?/[^/]*grafana' <<< "$rbac_objects" || true)"
check "the chart renders no Grafana Role" "$(grep -E '^Role/[^/]*grafana' <<< "$rbac_objects" || true)"
check "no Role or RoleBinding outside $namespace" \
  "$(awk -F/ -v ns="$namespace" '($1 == "Role" || $1 == "RoleBinding") && $3 != ns' <<< "$rbac_objects")"

# Named here, not read from the values: the RoleBinding is rendered from that same value.
grafana_binding="$(out 'select(.kind == "RoleBinding" and .metadata.name == "'"$release"'-grafana") | .metadata.namespace + " " + .roleRef.kind + "/" + .roleRef.name')"
check "Grafana binds kps-grafana-sidecar in $namespace" \
  "$(expect "$grafana_binding" "$namespace Role/kps-grafana-sidecar")"

chart_resources="$(query defaults.yaml 'select(.kind == "Deployment" and .metadata.name == "'"$release"'-kube-state-metrics") | .spec.template.spec.containers[].args[] | select(test("^--resources="))')"
chart_collectors="$(sed 's/^--resources=//' <<< "$chart_resources" | tr ',' '\n' | { grep -vx secrets || true; } | sort)"
our_collectors="$(hr '.spec.values["kube-state-metrics"].collectors[]' | sort)"
check "kube-state-metrics collects the chart's defaults except secrets" \
  "$(if [ -z "$chart_resources" ]; then echo "no --resources on $release-kube-state-metrics in the chart's defaults"
     else diff <(printf '%s\n' "$our_collectors") <(printf '%s\n' "$chart_collectors") \
       | sed -n -e 's/^< /only in the HelmRelease: /p' -e 's/^> /only in the chart: /p'; fi)"

ksm_resources="$(out 'select(.kind == "Deployment" and .metadata.name == "'"$release"'-kube-state-metrics") | .spec.template.spec.containers[].args[] | select(test("^--resources="))')"
check "kube-state-metrics has a resource list without secrets" \
  "$(if [ -z "$ksm_resources" ]; then echo "no --resources on $release-kube-state-metrics"
     elif grep -qE '(=|,)secrets(,|$)' <<< "$ksm_resources"; then echo "$ksm_resources"; fi)"

operator_ns="$(out 'select(.kind == "Deployment" and .metadata.name == "'"$release"'-operator") | .spec.template.spec.containers[].args[] | select(test("^--namespaces="))')"
check "the operator watches only $namespace" "$(expect "$operator_ns" "--namespaces=$namespace")"

sidecar_resources="$(out 'select(.kind == "Deployment" and .metadata.name == "'"$release"'-grafana") | (.spec.template.spec.containers + (.spec.template.spec.initContainers // []))[] | .name + " " + ((.env // [])[] | select(.name == "RESOURCE") | .value)')"
check "Grafana's sidecars watch only ConfigMaps" \
  "$(expect "$(sort <<< "$sidecar_resources")" "$(printf 'grafana-sc-dashboard configmap\ngrafana-sc-datasources configmap')")"

dashboards_ns="$(out 'select(.kind == "Deployment" and .metadata.name == "'"$release"'-grafana") | .spec.template.spec.containers[] | select(.name == "grafana-sc-dashboard") | .env[] | select(.name == "NAMESPACE") | .value')"
check "Grafana's dashboard sidecar searches only $namespace" "$(expect "$dashboards_ns" "$namespace")"

# Without NAMESPACE the sidecar searches its own namespace.
datasources_ns="$(out 'select(.kind == "Deployment" and .metadata.name == "'"$release"'-grafana") | (.spec.template.spec.containers + (.spec.template.spec.initContainers // []))[] | select(.name == "grafana-sc-datasources") | (.env // [])[] | select(.name == "NAMESPACE") | .value')"
check "Grafana's datasource sidecar searches only $namespace" \
  "$(if [ -n "$datasources_ns" ] && [ "$datasources_ns" != "$namespace" ]; then echo "NAMESPACE=$datasources_ns"; fi)"

exit "$fail"
