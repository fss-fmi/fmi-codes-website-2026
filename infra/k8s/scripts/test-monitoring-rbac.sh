#!/usr/bin/env bash
# Renders kube-prometheus-stack with the kps HelmRelease's values, applies its postRenderer
# patches the way Flux does, and checks that monitoring can read no Secret outside its own
# namespace (ADR-021). `helm template` alone skips the postRenderer, so a chart bump that moves
# the operator's rules would pass it. Needs Docker and network; CI runs this same script.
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
out() {
  docker run --rm -v "$(host_path "$work"):/work:ro" "$YQ_IMAGE" "$1" /work/out.yaml
}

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

secret_readers="$(out 'select(.kind == "ClusterRole") | select((.rules // [])[] | ((.apiGroups // [])[] | . == "" or . == "*") and ((.resources // [])[] | . == "secrets" or . == "*")) | .metadata.name')"
check "no ClusterRole grants secrets" "$secret_readers"

grafana_cluster="$(out 'select((.kind == "ClusterRole" or .kind == "ClusterRoleBinding") and (.metadata.name | test("grafana"))) | .kind + "/" + .metadata.name')"
check "no Grafana ClusterRole or ClusterRoleBinding" "$grafana_cluster"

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

exit "$fail"
