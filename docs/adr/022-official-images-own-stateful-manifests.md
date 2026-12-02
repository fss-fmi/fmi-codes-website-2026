# ADR-022: Postgres and Redis on official images, from our own manifests

**Status**: accepted.

## Context

Postgres and Redis Sentinel ran from the Bitnami Helm charts ([ADR-006](006-self-hosted-k3s-pull-based-gitops.md)), on images pinned to `docker.io/bitnamilegacy` after Bitnami deleted its free versioned tags in 2025 (#35). That registry is frozen: staging ran Postgres 16.4 while upstream was at 16.16, so twelve patch releases of fixes, security ones included, never arrived. Bitnami's maintained images (Bitnami Secure Images) are paid; the free tier is `latest` only and not for production. Other community charts move the dependency instead of removing it.

The tier is small: one Postgres, three Redis pods with a Sentinel each. What the charts did for it fits in about 600 lines of manifests and settings plus four short scripts.

## Decision

- **Official images, pinned twice.** `postgres:16.16-bookworm` and `redis:7.4.12-bookworm` from Docker Hub's library, each by tag and multi-arch index digest, so a re-pushed tag never changes what runs. Debian over Alpine: the scripts that exec into the pods use `bash`, and the old images were Debian too. Redis 7.4 is a long-term release (to 2029); no major Postgres upgrade comes with this. The migrate Job template's `pg_dump` and the CI Sentinel stack use the same images; a Job already rendered from an older template keeps the image it ran with, since a Job's pod template can't change.
- **Our own Kustomize manifests** in `infra/k8s/stateful/`: a base (StatefulSets, Services, PDBs, NetworkPolicies and generated script ConfigMaps) and `overlays/prod` and `overlays/staging` (namespace, Postgres settings and sizing, database name). `deploy-stateful.sh` applies the env's overlay with `kubectl apply -k`; Flux still never applies this tier. The names the app relies on stay: Services `postgres` and `redis` with their ports, Secrets `fmi-codes-db` and `fmi-codes-redis` with their keys, pods `postgres-0` and `redis-node-N`.
- **Postgres.** `config_file` points at the overlay's `postgresql.conf`, generated with a hash suffix, so a settings change rolls `postgres-0` on the next deploy. `initdb` gets `--auth-local=scram-sha-256 --auth-host=scram-sha-256` (the image otherwise trusts every local and `127.0.0.1` login). `00-init.sh` creates `fmi_app` and the env's database owned by it and runs `schema.sql` under `SET ROLE fmi_app`, so the app role owns every object and has no `CREATEDB`. The container runs as uid 999 with a read-only root filesystem and no capabilities; the data sits one directory below the volume's root, since local-path volumes are root-owned directories `fsGroup` can't change.
- **Redis Sentinel, same topology.** StatefulSet `redis-node`, 3 pods, containers `redis` and `sentinel`, master set `mymaster`, quorum 2, the same timings, a password on both, AOF on. Each container's start script regenerates its config on every start: it asks the sentinels for the master and replicates from it, or, with no valid answer (none up yet, or one still on another password), falls back to `redis-node-0`. `OrderedReady` starts node 0 first after a full stop, so it comes back as master. `redis-headless` publishes not-ready pods, so a master that is briefly unready still resolves for the sentinels. A master's pod hands over before it stops, as the chart's did: the `redis` container's preStop has its sentinel fail over to a replica, and the `sentinel` container's preStop keeps that sentinel up until the others have heard of the switch, so a rollout or a drain doesn't wait out the 5 s down-after with writes failing. Unlike the chart it doesn't pause writes first: `CLIENT PAUSE WRITE` also holds the other sentinels' hello `PUBLISH` and the PINGs behind it on the same link, so they could mark the master down mid-handover, and the app fails open on a write that doesn't land either way.
- **Moving a cluster off the charts** is a dump and restore ([runbook](../runbook/index.md#moving-off-the-bitnami-charts)): the new volumes have new names (`pgdata-postgres-0`, `redisdata-redis-node-N`), so nothing mounts the charts' data by mistake, and `deploy-stateful.sh` refuses to run while a Helm release or a Helm-labelled StatefulSet is still there.
- **Patch bumps are a routine, by hand.** The runbook's [patch routine](../runbook/index.md#patch-postgres-and-redis) checks for new patch tags, updates the pinned tag and digest in every place the tests hold equal, and redeploys staging before prod. An automated bump bot would be a separate decision.
- **Checked in CI.** `tests/test_stateful_manifests.py` holds the images, selectors, volumes, auth and database names to the rules above. The path-filtered `Stateful tier` workflow deploys the staging overlay on a k3d cluster (the k3s version `bootstrap-k3s.sh` installs) and checks ownership and every login path, Sentinel agreement, a failover of a hung master, a master's handover before its pod stops, a full stop and start and every password rotation end to end.

Considered and turned down:

- **Bitnami Secure Images.** Paid, priced for enterprises; the free `latest` tag can't be pinned and isn't licensed for production.
- **Another chart** (a community Postgres or Redis chart). Still a third-party template and image cadence we don't control, for a tier this small.
- **A Postgres operator** (CloudNativePG and the like). Backups and failover it brings are welcome, but it is a new controller to run and learn, for one instance on one node.
- **Alpine images.** Smaller, but `bash` is not in them and the musl builds differ from what ran before.

## Consequences

- **Easier**: patch releases arrive when we bump them, on images with a public build and a stable digest. Every setting is in a file we read, with nothing hidden in chart templates.
- **Harder**: the start scripts and probes are ours to keep right; the CI job is what proves them. Patch bumps don't happen by themselves.
- **Limit**: the `Stateful tier` workflow runs only when its paths change and is not a required check, so a PR that breaks the tier through another path (a Secret name in the app overlay, say) is caught only by the unit tests.
- **Limit**: one Postgres instance on one node, as before: no streaming replica and no automated backups (ADR-006).
