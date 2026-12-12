"""Prod's pods outrank staging's on the shared node, and staging fits under its quota (#352).

Reads the committed manifests through tests/k8s_manifests.py, like test_capacity_budget.py.
Quota use is counted as the API server counts it: a container without a request gets its own
limit, or the LimitRange's default request when it sets neither; one without a limit gets the
LimitRange's default; a pod counts the larger of its biggest init container and the sum of its
containers.
"""

import re
from pathlib import Path

import pytest

from tests.k8s_manifests import (
    APP_OVERLAYS,
    K8S,
    ROOT,
    STATEFUL_OVERLAYS,
    base_document,
    container_resources,
    overlay_resources,
    overlay_string,
    overlay_value,
)

CLASS = "fmi-codes-prod"
CLASS_FILE = APP_OVERLAYS / "prod" / "ingress" / "priority-class.yaml"
BACKEND = K8S / "base" / "app" / "backend.yaml"
FRONTEND = K8S / "base" / "app" / "frontend.yaml"
MIGRATE_JOB = K8S / "templates" / "db-migrate-job.yaml"
CLOUDFLARED = APP_OVERLAYS / "prod" / "ingress" / "cloudflared.yaml"
POSTGRES = K8S / "stateful" / "base" / "postgres.yaml"
REDIS = K8S / "stateful" / "base" / "redis.yaml"
LOAD_JOB = ROOT / "tests" / "load" / "job.yaml"
DEPLOY_INGRESS = K8S / "scripts" / "deploy-ingress.sh"
APP_NS = "fmi-codes-staging"
INGRESS_NS = "ingress-nginx-staging"
GUARDS = {
    APP_NS: (APP_OVERLAYS / "staging", "guards.yaml"),
    INGRESS_NS: (APP_OVERLAYS / "staging" / "tailnet", "guards.yaml"),
}
PRIORITY = r"^      priorityClassName: (\S+)$"
KEYS = ("requests.cpu", "limits.cpu", "requests.memory", "limits.memory")

# Every pod template the app and stateful overlays render, the migrate Job's included.
WORKLOADS = [
    ("Deployment", "backend", BACKEND, APP_OVERLAYS),
    ("Deployment", "frontend", FRONTEND, APP_OVERLAYS),
    ("Job", "db-migrate-__RUN_ID__", MIGRATE_JOB, APP_OVERLAYS),
    ("StatefulSet", "postgres", POSTGRES, STATEFUL_OVERLAYS),
    ("StatefulSet", "redis-node", REDIS, STATEFUL_OVERLAYS),
]
LONG_RUNNING = [w for w in WORKLOADS if w[0] != "Job"]


def _ids(workloads) -> list[str]:
    return [f"{kind}/{name}" for kind, name, *_ in workloads]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _helm_sets(env: str) -> dict[str, str]:
    """The `--set` values deploy-ingress.sh passes to helm for *env*."""
    arm = re.search(rf"^  {env}\)\n(.*?)^    ;;$", _read(DEPLOY_INGRESS), re.M | re.S)
    assert arm, f"no {env} arm in deploy-ingress.sh"
    return dict(re.findall(r'--set "([^="]+)=([^"]*)"', arm[1]))


def test_the_prod_class_outranks_the_default():
    text = _read(CLASS_FILE)
    assert re.search(r"^kind: PriorityClass$", text, re.M)
    assert re.search(rf"^  name: {CLASS}$", text, re.M)
    assert re.search(r"^value: 1000000$", text, re.M)
    # Not every pod's class: staging, Flux and monitoring stay at 0. Default preemption lets prod
    # evict them when the node is full.
    assert not re.search(r"^globalDefault: true$", text, re.M)
    assert not re.search(r"^preemptionPolicy:", text, re.M)
    kustomization = _read(CLASS_FILE.parent / "kustomization.yaml")
    assert re.search(r"^  - priority-class\.yaml$", kustomization, re.M)


@pytest.mark.parametrize(("kind", "name", "base", "overlays"), WORKLOADS, ids=_ids(WORKLOADS))
def test_prod_pods_run_at_the_prod_class_and_staging_pods_at_none(kind, name, base, overlays):
    assert overlay_string("prod", base, kind, name, PRIORITY, overlays) == CLASS
    assert overlay_string("staging", base, kind, name, PRIORITY, overlays) is None


def test_cloudflared_runs_at_the_prod_class_and_the_load_test_at_none():
    cloudflared = base_document(CLOUDFLARED, "Deployment", "cloudflared")
    match = re.search(PRIORITY, cloudflared, re.M)
    assert match and match[1] == CLASS
    assert "priorityClassName" not in _read(LOAD_JOB)


def test_the_prod_ingress_controller_and_its_hooks_run_at_the_prod_class():
    prod = _helm_sets("prod")
    assert prod["controller.priorityClassName"] == CLASS
    assert prod["controller.admissionWebhooks.patch.priorityClassName"] == CLASS
    assert not [key for key in _helm_sets("staging") if "priorityClassName" in key]


# Each prod deploy script and the line that creates its pods.
DEPLOY_STEPS = {
    "deploy-stateful.sh": r'^kubectl apply -k "\$OVERLAY"$',
    "deploy-app.sh": r'^kubectl apply -k "\$APP_OVERLAY"$',
    "deploy-ingress.sh": r"^helm upgrade --install ",
}
APPLY_CLASS = (
    r'^if \[ "\$ENV" = "prod" \]; then\n'
    r'  log "Applying the prod PriorityClass"\n'
    r'  kubectl apply -f "\$K8S_DIR/overlays/prod/ingress/priority-class\.yaml"\n'
    r"fi$"
)


@pytest.mark.parametrize(("script", "deploy"), DEPLOY_STEPS.items(), ids=list(DEPLOY_STEPS))
def test_every_prod_deploy_script_applies_the_class_before_its_pods(script, deploy):
    """A pod naming a missing class is refused, and a run from any phase, or after the teardown
    deleted the class, can't count on an earlier phase or Flux having applied it."""
    text = _read(K8S / "scripts" / script)
    applied = re.search(APPLY_CLASS, text, re.M)
    deployed = re.search(deploy, text, re.M)
    assert applied, f"{script} doesn't apply the prod PriorityClass"
    assert deployed, f"{script}: no deploy step matching {deploy!r}"
    assert applied.start() < deployed.start(), f"{script} applies the class after its pods"


@pytest.mark.parametrize(("kind", "name", "base", "overlays"), LONG_RUNNING, ids=_ids(LONG_RUNNING))
def test_every_long_running_staging_container_sets_its_limits(kind, name, base, overlays):
    """The LimitRange's defaults are a fallback for short-lived pods, not a size for a server."""
    for container, values in overlay_resources(
        "staging", base, kind, name, "containers", overlays
    ).items():
        for key in ("limits.cpu", "limits.memory"):
            assert key in values, f"staging {kind}/{name} {container}: no {key}"


def test_the_staging_ingress_controller_sets_its_requests_and_limits():
    """The quota counts both, so a chart bump must not change them unseen."""
    sets = _helm_sets("staging")
    for key in KEYS:
        assert f"controller.resources.{key}" in sets


def _cpu(value: str) -> float:
    return float(value[:-1]) / 1000 if value.endswith("m") else float(value)


def _memory_mi(value: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(Mi|Gi)", value)
    assert match, f"can't read the memory amount {value!r}"
    return float(match[1]) * (1024 if match[2] == "Gi" else 1)


def _amount(key: str, value: str) -> float:
    return _cpu(value) if key.endswith("cpu") else _memory_mi(value)


def _guards(ns: str) -> tuple[dict[str, float], dict[str, str], dict[str, str]]:
    """The namespace's quota, and its LimitRange's default limits and default requests."""
    overlay, name = GUARDS[ns]
    path = overlay / name
    assert re.search(rf"^  - {re.escape(name)}$", _read(overlay / "kustomization.yaml"), re.M)
    quota = base_document(path, "ResourceQuota", "staging-quota")
    limit_range = base_document(path, "LimitRange", "staging-defaults")
    for doc in (quota, limit_range):
        assert re.search(rf"^  namespace: {ns}$", doc, re.M), f"{path.name}: not in {ns}"
    hard = {
        key: _amount(key, value)
        for key, value in re.findall(
            r'^    ((?:requests|limits)\.\w+): "?([^"\s]+)"?$', quota, re.M
        )
    }
    assert set(hard) == set(KEYS), f"{ns}: the quota must cap {KEYS}, caps {sorted(hard)}"
    defaults = []
    for section in ("default", "defaultRequest"):
        block = re.search(rf"^      {section}:\n((?:        .*\n)+)", limit_range, re.M)
        assert block, f"{ns}: no LimitRange {section}"
        defaults.append(dict(re.findall(r"^        (cpu|memory): (\S+)$", block[1], re.M)))
    return hard, defaults[0], defaults[1]


def _effective(values: dict[str, str], default: dict[str, str], request: dict[str, str]):
    found = {}
    for resource in ("cpu", "memory"):
        limit = values.get(f"limits.{resource}", default[resource])
        asked = values.get(
            f"requests.{resource}", values.get(f"limits.{resource}", request[resource])
        )
        found[f"limits.{resource}"] = _amount(resource, limit)
        found[f"requests.{resource}"] = _amount(resource, asked)
        # The API server refuses a request above its limit, a defaulted limit included.
        assert found[f"requests.{resource}"] <= found[f"limits.{resource}"], values
    return found


def _pod(containers, init_containers, guards) -> dict[str, float]:
    _, default, request = guards
    app = [_effective(v, default, request) for v in containers]
    init = [_effective(v, default, request) for v in init_containers]
    return {key: max([sum(c[key] for c in app)] + [c[key] for c in init]) for key in KEYS}


def _staging_app_pods(guards) -> list[tuple[str, int, dict[str, float]]]:
    """Each staging pod with how many can run at once: a Deployment's replicas plus its surge
    pod, a StatefulSet's replicas (it replaces one pod at a time), one migrate Job and the load
    test Job."""
    pods = []
    for kind, name, base, overlays in WORKLOADS:
        containers = overlay_resources("staging", base, kind, name, "containers", overlays)
        inits = overlay_resources("staging", base, kind, name, "initContainers", overlays)
        count = 1
        if kind != "Job":
            count = overlay_value("staging", base, kind, name, r"^  replicas: (\d+)$", 1, overlays)
        if kind == "Deployment":
            count += overlay_value("staging", base, kind, name, r"^      maxSurge: (\d+)$")
        pods.append((name, count, _pod(containers.values(), inits.values(), guards)))
    load = base_document(LOAD_JOB, "Job", "registration-rush")
    assert re.search(rf"^  namespace: {APP_NS}$", load, re.M)
    pods.append(("registration-rush", 1, _pod(container_resources(load).values(), [], guards)))
    return pods


def _staging_ingress_pods(guards) -> list[tuple[str, int, dict[str, float]]]:
    """The chart's updateStrategy surges a second controller during an upgrade, and its
    admission-webhook hook Jobs, which set no resources, run one at a time."""
    sets = _helm_sets("staging")
    controller = {key: sets[f"controller.resources.{key}"] for key in KEYS}
    return [
        ("controller", 2, _pod([controller], [], guards)),
        ("webhook hook", 1, _pod([{}], [], guards)),
    ]


@pytest.mark.parametrize(
    ("ns", "pods"),
    [(APP_NS, _staging_app_pods), (INGRESS_NS, _staging_ingress_pods)],
    ids=[APP_NS, INGRESS_NS],
)
def test_staging_fits_under_its_quota(ns, pods):
    """Everything that can run at once, a rollout's surge pods and both Jobs included: a pod the
    quota refuses never starts. A terminating pod still counts until it's gone, so a surge pod
    beside both Jobs can wait out an old pod's grace period; its ReplicaSet retries it."""
    guards = _guards(ns)
    hard = guards[0]
    listed = pods(guards)
    for key in KEYS:
        used = sum(count * pod[key] for _, count, pod in listed)
        detail = ", ".join(f"{count} x {name} {pod[key]:g}" for name, count, pod in listed)
        assert used <= hard[key], f"{ns}: {key} needs {used:g} ({detail}), quota {hard[key]:g}"
