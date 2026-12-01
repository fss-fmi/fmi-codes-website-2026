"""The stateful tier runs official, pinned images from our own manifests (#35, ADR-022).

Text-only reads of infra/k8s/stateful (CI's unit job has no YAML parser), the bash library that
deploy-stateful.sh and rotate-datastore-password.sh read those manifests through, and
deploy-stateful.sh itself with kubectl and helm stubbed. The live behaviour (init, auth,
failover, password rotation) is checked on a k3d cluster by CI's Stateful tier job.
"""

import os
import re
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from tests.k8s_manifests import (
    K8S,
    ROOT,
    STATEFUL_OVERLAYS,
    _documents,
    base_document,
    overlay_string,
    patches_for,
)

BASE = K8S / "stateful" / "base"
POSTGRES = BASE / "postgres.yaml"
REDIS = BASE / "redis.yaml"
BACKEND = K8S / "base" / "app" / "backend.yaml"
MIGRATE_TEMPLATE = K8S / "templates" / "db-migrate-job.yaml"
SCRIPTS = K8S / "scripts"
STATEFUL_LIB = SCRIPTS / "lib" / "stateful.sh"
DEPLOY_STATEFUL = SCRIPTS / "deploy-stateful.sh"
ENVS = ("prod", "staging")
NAMESPACES = {"prod": "fmi-codes", "staging": "fmi-codes-staging"}
OFFICIAL = re.compile(r"(postgres|redis):\d+\.\d+(\.\d+)?-bookworm@sha256:[0-9a-f]{64}")
# Where nothing may pull a Bitnami image or chart any more. Docs may still tell the history.
NO_BITNAMI = (ROOT / "infra", ROOT / ".github", ROOT / "tests" / "sentinel")

needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _kind_name(doc: str) -> str:
    kind = re.search(r"^kind: (\S+)$", doc, re.M)
    name = re.search(r"^metadata:\n(?:  .*\n)*?  name: (\S+)$", doc, re.M)
    assert kind and name, doc[:80]
    return f"{kind[1]}/{name[1]}"


def _mapping(doc: str, *keys: str) -> dict[str, str]:
    """The scalar children of the block at *keys* (2-space indents, plain keys only)."""
    lines = doc.splitlines()
    depth = 0
    for i, line in enumerate(lines):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if depth and indent < 2 * depth:
            break
        if indent != 2 * depth or text != f"{keys[depth]}:":
            continue
        depth += 1
        if depth < len(keys):
            continue
        children = {}
        for child in lines[i + 1 :]:
            if not child.strip():
                continue
            child_indent = len(child) - len(child.lstrip())
            if child_indent < 2 * depth:
                break
            if child_indent == 2 * depth:
                key, _, value = child.strip().partition(":")
                children[key] = value.strip().strip("'\"")
        return children
    raise AssertionError(f"{'.'.join(keys)} not found")


def _images(path: Path) -> list[str]:
    return re.findall(r"^\s+image:\s*(\S+)$", _read(path), re.M)


def _postgres_image() -> str:
    (image,) = _images(POSTGRES)
    return image


def _env_value(doc: str, name: str) -> str:
    found = re.search(rf'^ +- name: {name}\n +value: "?([^"\n]+)"?$', doc, re.M)
    assert found, f"{name} not set"
    return found[1]


def _mount(doc: str, volume: str) -> str:
    found = re.search(rf"^ +- name: {volume}\n +mountPath: (\S+)$", doc, re.M)
    assert found, f"{volume} not mounted"
    return found[1]


def _files_under(path: Path):
    for file in [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file()):
        try:
            yield file, file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue


def test_nothing_pulls_from_bitnami():
    roots = [*NO_BITNAMI, *sorted(ROOT.glob("docker-compose*.yml"))]
    hits = [
        f"{file.relative_to(ROOT)}:{number}"
        for root in roots
        for file, text in _files_under(root)
        for number, line in enumerate(text.splitlines(), 1)
        if re.search(r"bitnamilegacy|allowInsecureImages|bitnami/|charts\.bitnami", line, re.I)
    ]
    assert hits == []


def test_the_stateful_tier_runs_official_pinned_images():
    postgres, redis = _images(POSTGRES), _images(REDIS)
    assert len(postgres) == 1 and postgres[0].startswith("postgres:")
    assert len(redis) == 2 and len(set(redis)) == 1 and redis[0].startswith("redis:")
    for image in postgres + redis:
        assert OFFICIAL.fullmatch(image), image
    for env in ENVS:
        assert "images:" not in _read(STATEFUL_OVERLAYS / env / "kustomization.yaml"), env


def test_the_migration_backup_uses_the_server_image():
    """pg_dump refuses a server newer than itself, and a restore should use the same build."""
    backup = re.search(
        r"^        - name: backup\n          image: (\S+)$", _read(MIGRATE_TEMPLATE), re.M
    )
    assert backup, "backup initContainer not found"
    assert backup[1] == _postgres_image()


@pytest.mark.parametrize(
    ("path", "workload", "expected"),
    [
        (
            POSTGRES,
            "postgres",
            {"Service/postgres", "Service/postgres-hl", "PodDisruptionBudget/postgres"},
        ),
        (
            REDIS,
            "redis-node",
            {"Service/redis", "Service/redis-headless", "PodDisruptionBudget/redis-node"},
        ),
    ],
)
def test_every_selector_matches_the_pods(path, workload, expected):
    sts = base_document(path, "StatefulSet", workload)
    pods = _mapping(sts, "spec", "template", "metadata", "labels")
    selectors = {f"StatefulSet/{workload}": _mapping(sts, "spec", "selector", "matchLabels")}
    for doc in _documents(_read(path)):
        what = _kind_name(doc)
        kind = what.partition("/")[0]
        if kind == "Service":
            selectors[what] = _mapping(doc, "spec", "selector")
        elif kind == "PodDisruptionBudget":
            selectors[what] = _mapping(doc, "spec", "selector", "matchLabels")
        elif kind == "NetworkPolicy":
            selectors[what] = _mapping(doc, "spec", "podSelector", "matchLabels")
    assert expected <= set(selectors)
    assert any(what.startswith("NetworkPolicy/") for what in selectors)
    for what, selector in selectors.items():
        assert selector, what
        assert selector.items() <= pods.items(), what


def test_the_headless_services_carry_the_pod_hostnames():
    postgres = base_document(POSTGRES, "StatefulSet", "postgres")
    assert re.search(r"^  serviceName: postgres-hl$", postgres, re.M)
    redis = base_document(REDIS, "StatefulSet", "redis-node")
    assert re.search(r"^  serviceName: redis-headless$", redis, re.M)
    assert re.search(r"^  podManagementPolicy: OrderedReady$", redis, re.M)
    for path, name in ((POSTGRES, "postgres-hl"), (REDIS, "redis-headless")):
        service = base_document(path, "Service", name)
        assert re.search(r"^  clusterIP: None$", service, re.M), name
        assert re.search(r"^  publishNotReadyAddresses: true$", service, re.M), name


@pytest.mark.parametrize(
    ("path", "workload", "claim", "instance"),
    [(POSTGRES, "postgres", "pgdata", "postgres"), (REDIS, "redis-node", "redisdata", "redis")],
)
def test_the_volumes_are_new_claims_teardown_still_finds(path, workload, claim, instance):
    """New names, so the chart's PVCs (data-postgres-0, redis-data-redis-node-N) are never
    mounted by mistake; the instance label is what the runbook's teardown deletes PVCs by."""
    sts = base_document(path, "StatefulSet", workload)
    template = re.search(
        r"^  volumeClaimTemplates:\n    - metadata:\n        name: (\S+)\n        labels:\n"
        r"((?:          .*\n)+)",
        sts,
        re.M,
    )
    assert template, workload
    assert template[1] == claim and template[1] not in ("data", "redis-data")
    assert f"app.kubernetes.io/instance: {instance}\n" in template[2]


def test_postgres_keeps_its_data_in_a_subdirectory_of_the_volume():
    """local-path volumes are root-owned directories fsGroup can't change, and initdb has to own
    and chmod its own."""
    sts = base_document(POSTGRES, "StatefulSet", "postgres")
    pgdata = PurePosixPath(_env_value(sts, "PGDATA"))
    mount = PurePosixPath(_mount(sts, "pgdata"))
    assert pgdata != mount and mount in pgdata.parents
    assert re.search(r"^        runAsUser: 999$", sts, re.M)


def test_initdb_asks_for_a_password_on_every_connection():
    """The image's initdb otherwise trusts local and 127.0.0.1 logins with any password."""
    sts = base_document(POSTGRES, "StatefulSet", "postgres")
    args = set(_env_value(sts, "POSTGRES_INITDB_ARGS").split())
    assert {"--auth-local=scram-sha-256", "--auth-host=scram-sha-256"} <= args


def test_the_schema_runs_as_the_app_role_from_outside_the_init_directory():
    """The image runs a *.sql file in /docker-entrypoint-initdb.d as the superuser, which would
    own every table."""
    sts = base_document(POSTGRES, "StatefulSet", "postgres")
    assert _mount(sts, "init") == "/docker-entrypoint-initdb.d"
    schema_dir = _mount(sts, "schema")
    assert schema_dir != "/docker-entrypoint-initdb.d"
    init = _read(BASE / "postgres-init.sh")
    assert re.search(
        r'^SET ROLE :"app_user";\n\\i ' + re.escape(schema_dir) + r"/01_schema\.sql$", init, re.M
    )
    assert re.search(r'^CREATE DATABASE :"app_db" OWNER :"app_user";$', init, re.M)
    assert "\\getenv app_pw APP_DB_PASSWORD" in init
    assert "PASSWORD :'app_pw';" in init
    assert "00-init.sh=postgres-init.sh" in _read(BASE / "kustomization.yaml")


@pytest.mark.parametrize("env", ENVS)
def test_postgres_reads_its_settings_file_and_listens_on_the_network(env):
    """With config_file pointing at the generated file, initdb's own one (and its
    listen_addresses) is never read."""
    sts = base_document(POSTGRES, "StatefulSet", "postgres")
    config_file = re.search(r'"config_file=(\S+)"', sts)
    assert config_file, "config_file not set"
    path = PurePosixPath(config_file[1])
    assert str(path.parent) == _mount(sts, "config") and path.name == "postgresql.conf"
    assert re.search(
        r"^        - name: config\n          configMap:\n            name: postgres-config$",
        sts,
        re.M,
    )
    kustomization = _read(STATEFUL_OVERLAYS / env / "kustomization.yaml")
    assert re.search(
        r"^  - name: postgres-config\n    files:\n      - postgresql\.conf$", kustomization, re.M
    )
    conf = _read(STATEFUL_OVERLAYS / env / "postgresql.conf")
    assert re.search(r"^listen_addresses = '\*'$", conf, re.M)


@pytest.mark.parametrize("env", ENVS)
def test_postgres_has_no_cpu_limit(env):
    """Team changes queue on one advisory lock, so a throttled Postgres slows every one."""
    docs = [base_document(POSTGRES, "StatefulSet", "postgres")]
    docs += patches_for(env, "StatefulSet", "postgres", STATEFUL_OVERLAYS)
    limits = [
        block
        for doc in docs
        for _, block in re.findall(r"^( +)limits:\n((?:\1  .*\n)+)", doc, re.M)
    ]
    assert limits, "no limits block (memory) found"
    assert not any("cpu:" in block for block in limits)


def _stateful_env(env: str) -> dict[str, str]:
    return dict(re.findall(r"^(\w+)=(\S+)$", _read(STATEFUL_OVERLAYS / env / "postgres.env"), re.M))


def _backend_setting(env: str, key: str) -> str:
    value = overlay_string(
        env, BACKEND, "ConfigMap", "fmi-codes-backend-config", rf'^  {key}: "([^"]*)"$'
    )
    assert value is not None, f"{env}: {key}"
    return value


@pytest.mark.parametrize("env", ENVS)
def test_each_env_creates_the_database_and_role_its_backend_uses(env):
    stateful = _stateful_env(env)
    assert stateful["APP_DB_NAME"] == _backend_setting(env, "DB_NAME")
    assert stateful["APP_DB_USER"] == _backend_setting(env, "DB_USER")


@pytest.mark.parametrize("env", ENVS)
def test_the_backend_finds_the_services_in_its_namespace(env):
    namespace = re.search(
        r"^namespace: (\S+)$", _read(STATEFUL_OVERLAYS / env / "kustomization.yaml"), re.M
    )
    assert namespace and namespace[1] == NAMESPACES[env]
    assert _backend_setting(env, "DB_HOST") == f"postgres.{namespace[1]}.svc.cluster.local"
    assert _backend_setting(env, "DB_PORT") == "5432"
    assert (
        _backend_setting(env, "REDIS_SENTINELS") == f"redis.{namespace[1]}.svc.cluster.local:26379"
    )
    ports = re.findall(
        r"^    - name: \S+\n      port: (\d+)$", base_document(REDIS, "Service", "redis"), re.M
    )
    assert ports == ["6379", "26379"]
    ports = re.findall(
        r"^    - name: \S+\n      port: (\d+)$",
        base_document(POSTGRES, "Service", "postgres"),
        re.M,
    )
    assert ports == ["5432"]


def test_no_namespace_object_in_the_stateful_tier():
    """base/app owns the namespace under Flux; deleting this tier must never take it, and every
    PVC in it, along."""
    for path in (POSTGRES, REDIS):
        kinds = [_kind_name(doc).partition("/")[0] for doc in _documents(_read(path))]
        assert "Namespace" not in kinds
    for kustomization in [BASE / "kustomization.yaml"] + [
        STATEFUL_OVERLAYS / e / "kustomization.yaml" for e in ENVS
    ]:
        assert "namespace.yaml" not in _read(kustomization)


@needs_bash
@pytest.mark.parametrize("env", ENVS)
def test_the_scripts_read_what_the_manifests_say(env):
    script = (
        '. "$1"; o="$(stateful_overlay "$2" "$3")"; '
        'printf "%s\\n" "$(stateful_namespace "$o")" "$(stateful_db_setting "$o" APP_DB_NAME)" '
        '"$(stateful_db_setting "$o" APP_DB_USER)" "$(stateful_redis_replicas "$2")" '
        '"$(stateful_master_set "$2")"'
    )
    result = subprocess.run(
        ["bash", "-c", script, "_", str(STATEFUL_LIB), str(K8S), env],
        capture_output=True,
        text=True,
        check=True,
    )
    stateful = _stateful_env(env)
    master_set = re.search(r"^MASTER_SET=(\S+)$", _read(BASE / "redis-lib.sh"), re.M)
    replicas = re.findall(r"^  replicas: (\d+)$", _read(REDIS), re.M)
    assert master_set and replicas == ["3"]
    assert result.stdout.splitlines() == [
        NAMESPACES[env],
        stateful["APP_DB_NAME"],
        stateful["APP_DB_USER"],
        "3",
        master_set[1],
    ]
    for script_path in (DEPLOY_STATEFUL, SCRIPTS / "rotate-datastore-password.sh"):
        assert '. "$SCRIPT_DIR/lib/stateful.sh"' in _read(script_path), script_path.name


KUBECTL_STUB = """#!/usr/bin/env bash
printf 'kubectl %s\\n' "$*" >> "$FAKE_LOG"
case "$*" in
  *"get statefulset"*) printf '%s' "${FAKE_MANAGED_BY:-}" ;;
  *"--dry-run=client"*) printf 'apiVersion: v1\\nkind: ConfigMap\\n' ;;
  *"label --local"*|*"apply -f -"*) cat ;;
esac
exit 0
"""

HELM_STUB = """#!/usr/bin/env bash
printf 'helm %s\\n' "$*" >> "$FAKE_LOG"
[ "$1 $2 $3" = "-n $FAKE_NS status" ] && [[ " ${FAKE_RELEASES:-} " == *" $4 "* ]] && exit 0
exit 1
"""


@pytest.fixture
def deploy(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("kubectl", KUBECTL_STUB), ("helm", HELM_STUB)):
        stub = bin_dir / name
        stub.write_text(body, newline="\n")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"

    def _run(env="staging", **extra):
        log.write_text("")
        base_env = {k: v for k, v in os.environ.items() if k not in ("NAMESPACE", "ENV")}
        result = subprocess.run(
            ["bash", str(DEPLOY_STATEFUL)],
            capture_output=True,
            text=True,
            env={
                **base_env,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_LOG": str(log),
                "FAKE_NS": NAMESPACES[env],
                "ENV": env,
                **extra,
            },
        )
        result.calls = log.read_text().splitlines()
        return result

    return _run


def _applied(result) -> bool:
    return any(call.startswith("kubectl apply -k") for call in result.calls)


@needs_bash
@pytest.mark.parametrize("env", ENVS)
def test_deploy_applies_the_envs_overlay_and_waits_for_both(deploy, env):
    result = deploy(env)
    assert result.returncode == 0, result.stderr
    assert f"kubectl apply -k {STATEFUL_OVERLAYS / env}" in result.calls
    assert (
        f"kubectl -n {NAMESPACES[env]} rollout status statefulset/postgres --timeout=300s"
        in result.calls
    )
    assert (
        f"kubectl -n {NAMESPACES[env]} rollout status statefulset/redis-node --timeout=300s"
        in result.calls
    )
    assert not any(c.startswith("helm upgrade") or c.startswith("helm repo") for c in result.calls)


@needs_bash
@pytest.mark.parametrize("release", ["postgres", "redis"])
def test_deploy_refuses_while_a_bitnami_release_exists(deploy, release):
    result = deploy(FAKE_RELEASES=release)
    assert result.returncode == 1
    assert f"Helm release '{release}' exists" in result.stderr
    assert "Moving off the Bitnami charts" in result.stderr
    assert not _applied(result)


@needs_bash
def test_deploy_refuses_a_statefulset_helm_still_manages(deploy):
    """Also the only guard on a machine without the helm CLI."""
    result = deploy(FAKE_MANAGED_BY="Helm")
    assert result.returncode == 1
    assert "is managed by Helm" in result.stderr
    assert not _applied(result)


@needs_bash
def test_deploy_refuses_a_namespace_its_overlay_does_not_apply_to(deploy):
    result = deploy(NAMESPACE="somewhere-else")
    assert result.returncode == 1
    assert "applies to 'fmi-codes-staging'" in result.stderr
    assert result.calls == []
