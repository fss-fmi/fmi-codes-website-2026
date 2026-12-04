# ADR-006: Self-hosted k3s with pull-based Flux GitOps and a manual production gate

**Status**: accepted

## Context

The platform is run by a student council with no cloud budget and must be live and reliable for one critical weekend a year. The team wanted no managed cloud or PaaS, a staging environment that genuinely mirrors production, and zero chance of an unreviewed change reaching the live event site. The server sits on a network GitHub-hosted runners cannot reach.

## Decision

- One self-hosted single-node **k3s** server runs both environments, isolated by namespace (`fmi-codes`, `fmi-codes-staging`) with separate ingress controllers, databases and SOPS age keys. Both are built from one `infra/k8s/base/` through Kustomize overlays. They differ in namespace, hostname, DB host and the way in (a Cloudflare Tunnel for prod, the tailnet for staging), and on purpose in capacity and the rate-limit multiplier; everything else is identical so staging mirrors prod.
- Postgres and Redis Sentinel run inside the cluster, applied by `deploy-stateful.sh` and not by Flux: first from the Bitnami Helm charts, now from official images and our own manifests ([ADR-022](022-official-images-own-stateful-manifests.md)). App secrets are SOPS-encrypted in git; DB and Redis passwords are generated in-cluster.
- Deployment is **pull-based**: Flux runs in the cluster, watches Docker Hub and git, and auto-bumps only the staging overlay. Production moves only when the `promote-to-prod` workflow opens a PR and a human merges it. The one prod PR that merges itself is the daily cleanup of a finished migration Job ([ADR-007](007-recorded-migrations-runner.md)), which changes no image and only prunes that Job.
- `bootstrap.sh` takes a bare Debian/Ubuntu box to a running cluster in resumable phases.

## Consequences

- **Easier**: no hosting bill; staging catches problems with prod-identical config; `git revert` of a promote commit is a rollback; the prod gate holds structurally (the prod overlay has no Flux image markers).
- **Harder**: one physical node is a single point of failure for both environments. The team operates the whole stack (k3s, ingress, the Cloudflare Tunnel, Prometheus, Grafana) itself.
- **Technical debt**: no automated database backups; the Postgres PVC is the source of truth. The frozen `bitnamilegacy` images once listed here were replaced in [ADR-022](022-official-images-own-stateful-manifests.md).
