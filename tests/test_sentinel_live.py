"""Live Redis Sentinel tests (#24): the app's client and the rate limiter against a passworded
stack of 1 master, 2 replicas and 3 sentinels, through a planned failover and a stopped master.

The live tests run only in CI's Redis Sentinel job (tests/sentinel/compose.yaml) and skip
anywhere else. The shape guard at the end runs in the unit suite too and keeps that stack in
step with the cluster's Redis manifests (infra/k8s/stateful).

Sentinel commands are read raw, over RESP2 with no response callbacks: CI installs the latest
redis-py, whose defaults (RESP3 in 8.2, callbacks keyed on "SENTINEL <subcommand>" that turn
CKQUORUM's text into a bare True) change what a reply looks like.
"""

import os
import re
import time
import uuid
from pathlib import Path

import pytest
from app.services import redis_client
from app.utils.rate_limits import LIMITER_KEY_PREFIX
from limits import parse
from limits.storage import storage_from_string
from limits.strategies import MovingWindowRateLimiter
from redis.backoff import NoBackoff
from redis.exceptions import AuthenticationError, ResponseError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.retry import Retry

import redis
from tests.k8s_manifests import K8S, ROOT, STATEFUL_OVERLAYS, patches_for

LIVE = os.environ.get("LIVE_SENTINEL_TESTS") == "1"
UNREACHABLE = "Sentinel stack unreachable"
PASSWORD = os.environ.get("REDIS_PASSWORD", "")
MASTER_NAME = os.environ.get("REDIS_MASTER_NAME", "")
REDIS_PORT = 6379
SENTINEL_PORT = 26379
NODES = ("redis-master", "redis-replica-1", "redis-replica-2")
SENTINELS = ("sentinel-1", "sentinel-2", "sentinel-3")
FAILOVER_SECONDS = 60
LIMIT = parse("5/minute")

COMPOSE = ROOT / "tests" / "sentinel" / "compose.yaml"
SENTINEL_CONF = ROOT / "redis" / "sentinel.conf"
REDIS_MANIFEST = K8S / "stateful" / "base" / "redis.yaml"
REDIS_SCRIPTS = K8S / "stateful" / "base"
BACKEND_CONFIG = K8S / "base" / "app" / "backend.yaml"

_DEFAULT = object()


def _connect(host, port=REDIS_PORT, password=_DEFAULT, timeout=5.0, **kwargs):
    """A plain connection to one node or sentinel, outside the app's config and breaker."""
    return redis.Redis(
        host,
        port,
        password=PASSWORD if password is _DEFAULT else password,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        retry=Retry(NoBackoff(), 0),
        decode_responses=True,
        **kwargs,
    )


def _sentinel(host):
    client = _connect(host, SENTINEL_PORT, protocol=2)
    client.response_callbacks.clear()
    return client


def _pairs(reply):
    """A sentinel's field/value reply as a dict of strings."""
    if isinstance(reply, dict):
        return {str(key): str(value) for key, value in reply.items()}
    return dict(zip(reply[::2], reply[1::2], strict=True))


def _role(host):
    return _connect(host).execute_command("ROLE")[0]


def _masters_named():
    """The master's host as each sentinel names it."""
    named = []
    for host in SENTINELS:
        address = _sentinel(host).execute_command(
            "SENTINEL", "GET-MASTER-ADDR-BY-NAME", MASTER_NAME
        )
        named.append(address[0] if address else None)
    return named


def _wait(what, check, seconds):
    """Poll *check* until it returns something truthy; connection errors count as not yet."""
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        try:
            result = check()
        except (RedisConnectionError, RedisTimeoutError, ResponseError) as exc:
            result, last = None, exc
        if result:
            return result
        time.sleep(0.5)
    pytest.fail(f"{what} after {seconds}s (last error: {last})")


def _agreed_master(excluding=None):
    """The host every sentinel names as master, once they agree and it says ROLE master."""

    def check():
        named = _masters_named()
        host = named[0]
        if (
            host
            and host != excluding
            and named.count(host) == len(named)
            and _role(host) == "master"
        ):
            return host
        return None

    other = f" other than {excluding}" if excluding else ""
    return _wait(f"the sentinels never agreed on a master{other}", check, FAILOVER_SECONDS)


def _ready_for_failover(master):
    """Every sentinel sees 2 replicas in sync and the 2 other sentinels, and can reach quorum.

    Sentinel finds replicas only through INFO every 10 s, and a failover with no replica in
    sync to promote aborts, so a failover started earlier would race the stack's own setup.
    """

    def check():
        for host in SENTINELS:
            sentinel = _sentinel(host)
            state = _pairs(sentinel.execute_command("SENTINEL", "MASTER", MASTER_NAME))
            if state["ip"] != master or state["num-slaves"] != "2":
                return False
            if state["num-other-sentinels"] != "2":
                return False
            for replica in sentinel.execute_command("SENTINEL", "REPLICAS", MASTER_NAME):
                replica = _pairs(replica)
                flags = replica["flags"].split(",")
                if "s_down" in flags or "disconnected" in flags:
                    return False
                if replica["master-link-status"] != "ok":
                    return False
            if not sentinel.execute_command("SENTINEL", "CKQUORUM", MASTER_NAME).startswith("OK 3"):
                return False
        return True

    _wait(f"the stack around {master} never got ready for a failover", check, FAILOVER_SECONDS)


def _limiter_storage():
    """The limiter's storage, built as Flask-Limiter builds it from the app's config."""
    return storage_from_string(
        redis_client.build_limiter_storage_uri(),
        key_prefix=LIMITER_KEY_PREFIX,
        **redis_client.build_limiter_storage_options(),
    )


def _hit(storage):
    """One limiter hit for a new identity; returns the key it must have written."""
    identity = uuid.uuid4().hex
    assert MovingWindowRateLimiter(storage).hit(LIMIT, identity)
    return storage.prefixed_key(LIMIT.key_for(identity))


def _assert_hit_landed(key, master):
    node = _connect(master)
    assert node.execute_command("ROLE")[0] == "master"
    assert node.type(key) == "list"
    assert node.llen(key) == 1


def _set_and_get(client):
    key = f"sentinel-ci:{uuid.uuid4().hex}"
    assert client.set(key, "v", ex=60)
    assert client.get(key) == "v"
    return key


def _retry(call, seconds=10):
    """*call*() until it stops raising a connection error: a client's first command after a
    failover may still go to the connection it held to the old master."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return call()
        except (RedisConnectionError, RedisTimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


@pytest.fixture(scope="module")
def master():
    """The master's host once the stack answers.

    A sentinel is pinged directly first so that a wrong password fails at once: through
    Sentinel discovery it would turn into MasterNotFoundError, a ConnectionError, and be
    waited out like an unreachable stack.
    """
    first = os.environ["REDIS_SENTINELS"].split(",")[0]
    host, _, port = first.partition(":")
    deadline = time.monotonic() + float(os.environ.get("SENTINEL_WAIT_SECONDS", "30"))
    while True:
        try:
            _connect(host, int(port or SENTINEL_PORT)).ping()
            break
        except AuthenticationError:
            raise
        except (RedisConnectionError, RedisTimeoutError) as exc:
            if time.monotonic() >= deadline:
                pytest.fail(f"{UNREACHABLE}: {exc}", pytrace=False)
            time.sleep(1)
    return _agreed_master()


@pytest.mark.skipif(not LIVE, reason="set LIVE_SENTINEL_TESTS=1 (CI's Redis Sentinel job)")
class TestLiveSentinel:
    def test_every_node_and_sentinel_refuses_a_missing_or_wrong_password(self, master):
        targets = [("sentinel", SENTINEL_PORT)]
        targets += [(host, SENTINEL_PORT) for host in SENTINELS]
        targets += [(host, REDIS_PORT) for host in NODES]
        let_in = []
        for host, port in targets:
            assert _connect(host, port).ping()
            for password in (None, "wrong-password"):
                try:
                    _connect(host, port, password=password).ping()
                except AuthenticationError:
                    continue
                let_in.append((host, port, password))
        assert let_in == []

    def test_the_app_client_sets_and_gets_through_the_master(self, master):
        key = _set_and_get(redis_client.get_redis_client())
        assert _connect(master).get(key) == "v"

    def test_a_limiter_hit_lands_on_the_master(self, master):
        _assert_hit_landed(_hit(_limiter_storage()), master)

    def test_redis_status_is_ok(self, master):
        assert redis_client.redis_status() == "ok"

    def test_a_planned_failover_moves_the_same_client_and_limiter(self, master):
        old = _agreed_master()
        _ready_for_failover(old)
        client = redis_client.get_redis_client()
        _set_and_get(client)
        assert client.connection_pool.master_address == (old, REDIS_PORT)
        storage = _limiter_storage()
        _assert_hit_landed(_hit(storage), old)

        assert _sentinel(SENTINELS[0]).execute_command("SENTINEL", "FAILOVER", MASTER_NAME)
        new = _agreed_master(excluding=old)
        # Until Sentinel demotes the old master (about 8 s after the switch, killing its
        # clients) it still takes writes, so a client pinned to it would pass for no reason.
        _wait(f"{old} was never demoted", lambda: _role(old) == "slave", FAILOVER_SECONDS)

        _retry(lambda: _set_and_get(client))
        assert redis_client.get_redis_client() is client
        assert client.connection_pool.master_address == (new, REDIS_PORT)
        _assert_hit_landed(_retry(lambda: _hit(storage)), new)

    def test_a_stopped_master_moves_the_same_client_and_limiter(self, master):
        old = _agreed_master()
        _ready_for_failover(old)
        client = redis_client.get_redis_client()
        _set_and_get(client)
        assert client.connection_pool.master_address == (old, REDIS_PORT)
        storage = _limiter_storage()
        _assert_hit_landed(_hit(storage), old)

        # SHUTDOWN can wait up to 10 s for replicas, and redis-py takes only the
        # ConnectionError of the closed socket as success, not a timeout.
        _connect(old, timeout=15).shutdown(nosave=True)
        new = _agreed_master(excluding=old)

        _retry(lambda: _set_and_get(client))
        assert redis_client.get_redis_client() is client
        assert client.connection_pool.master_address == (new, REDIS_PORT)
        _assert_hit_landed(_retry(lambda: _hit(storage)), new)


# --- Shape guard: the CI stack must stay the cluster's shape ---


# The cluster's sentinel settings (redis-lib.sh) by their sentinel.conf option names.
CLUSTER_SETTINGS = {
    "quorum": "SENTINEL_QUORUM",
    "down-after-milliseconds": "SENTINEL_DOWN_AFTER_MS",
    "failover-timeout": "SENTINEL_FAILOVER_TIMEOUT_MS",
    "parallel-syncs": "SENTINEL_PARALLEL_SYNCS",
}


def _sentinel_conf():
    conf = SENTINEL_CONF.read_text(encoding="utf-8")
    monitor = re.search(r"^sentinel monitor (\S+) \S+ \d+ (\d+)$", conf, re.M)
    assert monitor, "no monitor line in redis/sentinel.conf"
    name = monitor[1]
    settings = {"quorum": monitor[2]}
    for option in ("down-after-milliseconds", "failover-timeout", "parallel-syncs"):
        found = re.search(rf"^sentinel {option} {name} (\d+)$", conf, re.M)
        assert found, f"no {option} for {name} in redis/sentinel.conf"
        settings[option] = found[1]
    return name, settings


def _script(name):
    return (REDIS_SCRIPTS / name).read_text(encoding="utf-8")


def test_the_ci_sentinel_stack_matches_the_clusters_shape():
    compose = COMPOSE.read_text(encoding="utf-8")
    manifest = REDIS_MANIFEST.read_text(encoding="utf-8")
    cluster_images = set(re.findall(r"^\s+image:\s*(\S+)$", manifest, re.M))
    assert len(cluster_images) == 1, cluster_images
    assert set(re.findall(r"^\s+image:\s*(redis:\S+)$", compose, re.M)) == cluster_images
    nodes = re.findall(r"^  (redis-(?:master|replica-\d+)):", compose, re.M)
    sentinels = re.findall(r"^  (sentinel-\d+):", compose, re.M)
    assert tuple(nodes) == NODES and tuple(sentinels) == SENTINELS

    name, settings = _sentinel_conf()
    assert re.search(rf"sentinel auth-pass {name} ", compose)
    assert re.search(rf"^\s+REDIS_MASTER_NAME:\s*{name}$", compose, re.M)
    backend = BACKEND_CONFIG.read_text(encoding="utf-8")
    assert re.search(rf'^\s+REDIS_MASTER_NAME:\s*"{name}"$', backend, re.M)
    for env in ("staging", "prod"):
        for patch in patches_for(env, "ConfigMap", "fmi-codes-backend-config"):
            assert "REDIS_MASTER_NAME" not in patch, f"{env} patches REDIS_MASTER_NAME"

    replicas = re.findall(r"^  replicas: (\d+)$", manifest, re.M)
    assert replicas == [str(len(NODES))], replicas
    for env in ("staging", "prod"):
        for patch in patches_for(env, "StatefulSet", "redis-node", STATEFUL_OVERLAYS):
            assert "replicas:" not in patch, f"{env} patches redis-node's replicas"
    cluster = dict(re.findall(r"^([A-Z_]+)=(\S+)$", _script("redis-lib.sh"), re.M))
    assert cluster["MASTER_SET"] == name
    for option, variable in CLUSTER_SETTINGS.items():
        assert cluster[variable] == settings[option], option

    # Auth on: every node and sentinel takes its password from the Secret.
    assert (
        re.findall(
            r"^ +- name: REDISCLI_AUTH\n +valueFrom:\n +secretKeyRef:\n +name: (\S+)\n +key: (\S+)$",
            manifest,
            re.M,
        )
        == [("fmi-codes-redis", "redis-password")] * 2
    )
    assert '"requirepass $password"' in _script("redis-start.sh")
    assert '"masterauth $password"' in _script("redis-start.sh")
    sentinel = _script("sentinel-start.sh")
    assert '"requirepass $password"' in sentinel
    assert '"sentinel auth-pass $MASTER_SET $password"' in sentinel
