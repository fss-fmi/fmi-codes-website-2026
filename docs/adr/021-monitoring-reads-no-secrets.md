# ADR-021: Monitoring reads no Secret outside its own namespace

**Status**: accepted.

## Context

The `kps` HelmRelease (kube-prometheus-stack, [ADR-008](008-grafana-over-tailscale.md)) runs three service accounts that the chart's defaults let read Secrets in every namespace (#180):

- **`kps-grafana`** could get and list every Secret. Its dashboard and datasource sidecars watch ConfigMaps and Secrets (`resource: both`), the dashboard one in every namespace (`searchNamespace: ALL`), and the chart grants `configmaps` and `secrets` together in one ClusterRole whenever a sidecar is on.
- **`kps-kube-state-metrics`** could list every Secret, for its `secrets` collector (`kube_secret_info` and friends: names and labels, no values).
- **`kps-operator`** could get, list and change every Secret (`configmaps` and `secrets` with `*` in a fixed ClusterRole), and watched every namespace.

The cluster holds the app's database and JWT secrets, the SOPS-decrypted mentor roster, the Cloudflare Tunnel credentials, the Tailscale OAuth client and Flux's deploy key. A bug or a compromised image in any of the three could read all of them. None of the three needs to: every dashboard, datasource, ServiceMonitor and PrometheusRule lives in `monitoring`, no Secret carries a Grafana sidecar label, the only Secret a monitor references (`kps-admission`) is in `monitoring` and no kps rule or dashboard reads `kube_secret_*`. Our own `CloudflareTunnelDown` did: it fired only where `kube_secret_info` showed the tunnel's Secret ([ADR-017](017-prod-through-cloudflare-tunnel.md)).

## Decision

- **Grafana binds our own Role.** `base/observability/rbac.yaml` holds `kps-grafana-sidecar`, a Role in `monitoring` that reads ConfigMaps only (get, watch, list). The HelmRelease sets `grafana.rbac.namespaced: true` and `rbac.useExistingRole: kps-grafana-sidecar`, so the chart renders no ClusterRole and binds that Role in `monitoring`. Both sidecars watch `resource: configmap`, and the dashboard one searches only `monitoring`.
- **kube-state-metrics drops the `secrets` collector.** `collectors` is the chart's default list without `secrets`, which is also what its ClusterRole is built from.
- **The operator watches and reads Secrets in `monitoring` only.** `prometheusOperator.namespaces.releaseNamespace: true` runs it with `--namespaces=monitoring`. Its ClusterRole has no value to narrow it, so a Flux `postRenderers` kustomize patch on ClusterRole `kps-operator` first tests that rule 2 is `[configmaps, secrets]`, then replaces it with `[configmaps]`. The `kps-operator-secrets` Role in `rbac.yaml` grants `secrets` (`*`, the chart's verbs) in `monitoring`, bound to its ServiceAccount. Helm hooks and CRDs are not post-rendered, which leaves the admission webhook's job (its own Role in `monitoring`) and `crds: CreateReplace` as they were.
- **The tunnel alert guards on a marker ConfigMap.** `deploy-ingress.sh` applies `cloudflared-serving` in `fmi-codes` right after the tunnel's Secret (and on a cluster that already holds the Secret). `CloudflareTunnelDown` reads `kube_configmap_info{configmap="cloudflared-serving"}` instead of `kube_secret_info`. Moving prod and teardown delete the marker first.
- **Checked in CI and after each chart bump.** `test-monitoring-rbac.sh` renders the chart with the HelmRelease's values and applies its postRenderer patches as Flux does (`helm template` alone skips them), then fails if any ClusterRole grants `secrets`, any Role or RoleBinding lands outside `monitoring`, Grafana has any cluster-wide RBAC or binds a Role other than `kps-grafana-sidecar`, kube-state-metrics collects `secrets`, the operator watches more than `monitoring` or a Grafana sidecar watches Secrets or another namespace. A second render without the collector list and the patch must show the chart's own Secret readers (`kps-operator`, `kps-kube-state-metrics`), so the check is shown to fail, and its default collectors minus `secrets` must equal the HelmRelease's list. The runbook adds a `kubectl auth can-i` check per ServiceAccount, verb and namespace after every kps upgrade.

Considered and turned down:

- **The Grafana chart's own namespaced Role.** It still grants `secrets` with `configmaps`, so Grafana could read `grafana-admin`, `alertmanager-slack` and the operator's generated Secrets in `monitoring`.
- **`grafana.rbac.extraClusterRoleRules`.** It only adds rules; it can't take `secrets` away.
- **Keeping the `secrets` collector** so the tunnel rule could keep `kube_secret_info`. Listing every Secret cluster-wide is the exposure this removes, for a guard a ConfigMap gives as well.
- **The operator's `--namespaces` alone.** The ClusterRole would still let it read every Secret.

## Consequences

- **Easier**: a compromised Grafana, kube-state-metrics or operator image reads no app, tunnel, Tailscale or Flux Secret. A Secret deleted by mistake on the live prod cluster now pages `CloudflareTunnelDown`, since the marker stays; before, it read as "not serving".
- **Harder**: the collector list is ours to keep. A kps bump whose kube-state-metrics changes its default collectors fails the CI job until the list is updated by hand.
- **Limit**: a ServiceMonitor, PodMonitor or PrometheusRule outside `monitoring` is ignored without an error (`serviceMonitorNamespaceSelector: {}` now means every namespace the operator watches, just `monitoring`). The same goes for a dashboard or datasource ConfigMap outside `monitoring`.
- **Limit**: a chart bump that renames the operator's ClusterRole makes the postRenderer match nothing, silently, and the operator keeps cluster-wide Secret access. A bump that moves the rule fails the `test` op and with it the upgrade, which Flux posts to Slack. The CI job and the runbook's `can-i` check are the backstop for the rename.
- **Limit**: the marker deleted by mistake on the live cluster reads as "not serving", so a later tunnel outage posts only the stock pod warnings ([cluster alerts](../runbook/alerts.md#cluster-alerts)).
