"""The stateful tier runs official, pinned images from our own manifests (#35, ADR-022).

Text-only reads of infra/k8s/stateful (CI's unit job has no YAML parser), the bash library that
deploy-stateful.sh and rotate-datastore-password.sh read those manifests through, both scripts
with kubectl and helm stubbed, and the Redis pods' scripts with redis-cli stubbed: the master's
preStop handover, the sentinel's wait for it and the startupProbe that holds a replica back
until it is linked. The live behaviour (init, auth, failover, handover, rolling restarts,
password rotation) is checked on a k3d cluster by CI's Stateful tier job.
"""

import os
import re
import shutil
import stat
import subprocess
import sys
import time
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
REDIS_LIB = BASE / "redis-lib.sh"
BACKEND = K8S / "base" / "app" / "backend.yaml"
MIGRATE_TEMPLATE = K8S / "templates" / "db-migrate-job.yaml"
SCRIPTS = K8S / "scripts"
STATEFUL_LIB = SCRIPTS / "lib" / "stateful.sh"
DEPLOY_STATEFUL = SCRIPTS / "deploy-stateful.sh"
ROTATE = SCRIPTS / "rotate-datastore-password.sh"
PRIORITY_CLASS = K8S / "overlays" / "prod" / "ingress" / "priority-class.yaml"
ENVS = ("prod", "staging")
NAMESPACES = {"prod": "fmi-codes", "staging": "fmi-codes-staging"}
OFFICIAL = re.compile(r"(postgres|redis):\d+\.\d+(\.\d+)?-bookworm@sha256:[0-9a-f]{64}")
DOCS_IMAGE = re.compile(
    r"\b(postgres|redis):(\d+\.\d+(?:\.\d+)?-bookworm)(?:@(sha256:[0-9a-f]{64}))?"
)
# Where nothing may pull a Bitnami image or chart any more. Docs may still tell the history.
NO_BITNAMI = (ROOT / "infra", ROOT / ".github", ROOT / "tests" / "sentinel")

needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")


def _has_gnu_date() -> bool:
    """GNU date: -d reads an RFC 3339 time and %N gives its nanoseconds."""
    if sys.platform == "win32" or not (shutil.which("date") and shutil.which("bash")):
        return False
    probe = ["date", "-u", "-d", "2026-01-01T00:00:00.5Z", "+%N"]
    return subprocess.run(probe, capture_output=True, text=True).stdout.strip() == "500000000"


needs_gnu_date = pytest.mark.skipif(
    not _has_gnu_date(), reason="needs bash and GNU date (-d and %N)"
)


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


def test_the_docs_name_the_images_the_cluster_runs():
    """The runbook's restore pod has to run the server's build, and no other test reads it.
    ADRs are left out: they record the version as it was when decided."""
    pinned = {
        name: tuple(rest.split("@"))
        for name, _, rest in (i.partition(":") for i in (_postgres_image(), _images(REDIS)[0]))
    }
    found = []
    adrs = ROOT / "docs" / "adr"
    for file in sorted(f for f in (ROOT / "docs").rglob("*.md") if adrs not in f.parents):
        for match in DOCS_IMAGE.finditer(_read(file)):
            name, tag, digest = match.groups()
            found.append(f"{file.relative_to(ROOT)}: {match[0]}")
            assert tag == pinned[name][0], found[-1]
            assert digest in (None, pinned[name][1]), found[-1]
    assert any("@sha256:" in hit for hit in found), "the restore command's pinned image not found"


def test_ci_and_the_local_recipe_run_the_k3s_bootstrap_installs():
    version = re.search(
        r'^K3S_VERSION="\$\{K3S_VERSION:-(v\S+)\}"$', _read(SCRIPTS / "bootstrap-k3s.sh"), re.M
    )
    assert version
    tag = version[1].replace("+", "-")
    workflow = re.search(
        r"^      K3S_IMAGE: rancher/k3s:(\S+)@sha256:[0-9a-f]{64}$",
        _read(ROOT / ".github" / "workflows" / "stateful-tier.yaml"),
        re.M,
    )
    assert workflow and workflow[1] == tag
    recipe = re.findall(
        r"^k3d cluster create stateful-ci .*--image rancher/k3s:(\S+)",
        _read(ROOT / "docs" / "testing.md"),
        re.M,
    )
    assert recipe == [tag]


def _lib_value(name: str) -> str:
    found = re.search(rf"^{name}=(\S+)$", _read(REDIS_LIB), re.M)
    assert found, name
    return found[1]


def _lib_seconds(name: str) -> int:
    return int(_lib_value(name))


# Redis 7's default shutdown-timeout: on SIGTERM a master waits this long for lagging replicas.
REDIS_SHUTDOWN_TIMEOUT_S = 10


def test_a_stopping_master_hands_over_within_the_grace_period():
    """Both containers run a handover preStop and share its state, and the pod outlives each
    hook's worst case (its wait, a last loop pass of local calls, then Redis's own shutdown or
    the sentinel's hello wait), or the kubelet kills it halfway through. The sentinel's hook
    waits out the redis one's last pass, then makes one of its own; the last handover ask ends
    by the cutoff, before the wait does."""
    sts = base_document(REDIS, "StatefulSet", "redis-node")
    kustomization = _read(BASE / "kustomization.yaml")
    state_dir = str(PurePosixPath(_lib_value("HANDOVER_STATE")).parent)
    for container, script in (("redis", "redis-prestop.sh"), ("sentinel", "sentinel-prestop.sh")):
        block = re.search(rf"^        - name: {container}\n((?:          .*\n)+)", sts, re.M)
        assert block, container
        assert re.search(
            r"^          lifecycle:\n            preStop:\n              exec:\n"
            rf'                command: \["/scripts/{re.escape(script)}"\]$',
            block[1],
            re.M,
        ), container
        assert _mount(block[1], "handover") == state_dir, container
        assert f"      - {script}\n" in kustomization
    assert re.search(r"^        - name: handover\n          emptyDir: \{\}$", sts, re.M)
    grace = re.search(r"^      terminationGracePeriodSeconds: (\d+)$", sts, re.M)
    assert grace
    wait, local = _lib_seconds("HANDOVER_WAIT_S"), _lib_seconds("LOCAL_TIMEOUT_S")
    assert 2 * local < _lib_seconds("HANDOVER_ASK_CUTOFF_S") < wait
    redis_worst = wait + 2 * local + 1 + REDIS_SHUTDOWN_TIMEOUT_S
    sentinel_worst = (wait + 2 * local + 1) + local + 1 + _lib_seconds("HELLO_WAIT_S")
    assert int(grace[1]) >= max(redis_worst, sentinel_worst)


# FAKE_ANSWERS, FAKE_INFO, FAKE_FAILOVER and FAKE_PING are comma-separated, one entry per call
# of their command (the last repeats). get-master-addr-by-name: self, nodeN or empty (no
# answer). INFO replication, in CRLF lines as Redis sends them: alone (a master with no replica),
# syncing (its replica in its initial sync), online (its replica online), linked or unlinked (a
# replica with its link up or down), anything else no answer. FAKE_PING_WRITES, when set, is
# written to the handover state on every ping.
REDIS_CLI_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_LOG"
# $1 the answers, $2 a pattern matching the logged calls of this command
pick() {
  IFS=, read -r -a answers <<< "$1,"
  n=$(grep -c -- "$2" "$FAKE_LOG")
  [ "$n" -le "${#answers[@]}" ] || n=${#answers[@]}
  printf '%s' "${answers[$((n - 1))]}"
}
replica=slave0:ip=redis-node-1.redis-headless.ns.svc.cluster.local,port=6379
case "$*" in
  role) printf '%s\\n' "$FAKE_ROLE" 0 ;;
  ping)
    [ -z "${FAKE_PING_WRITES:-}" ] || printf '%s\\n' "$FAKE_PING_WRITES" > "$FAKE_STATE"
    pick "$FAKE_PING" '^ping$'; echo ;;
  "info replication")
    case "$(pick "$FAKE_INFO" '^info replication$')" in
      alone) printf '# Replication\\r\\nrole:master\\r\\nconnected_slaves:0\\r\\n' ;;
      syncing) printf '# Replication\\r\\nrole:master\\r\\nconnected_slaves:1\\r\\n%s\\r\\n' \\
        "$replica,state=wait_bgsave,offset=0,lag=0" ;;
      online) printf '# Replication\\r\\nrole:master\\r\\nconnected_slaves:1\\r\\n%s\\r\\n' \\
        "$replica,state=online,offset=42,lag=0" ;;
      linked) printf '# Replication\\r\\nrole:slave\\r\\nmaster_link_status:up\\r\\n' ;;
      unlinked) printf '# Replication\\r\\nrole:slave\\r\\nmaster_link_status:down\\r\\n' ;;
      *) exit 1 ;;
    esac ;;
  *"sentinel get-master-addr-by-name"*)
    answer="$(pick "$FAKE_ANSWERS" get-master-addr-by-name)"
    case "$answer" in
      self) printf '%s\\n6379\\n' "$POD_NAME.redis-headless.$POD_NAMESPACE.svc.cluster.local" ;;
      node*) printf 'redis-node-%s.redis-headless.%s.svc.cluster.local\\n6379\\n' \\
        "${answer#node}" "$POD_NAMESPACE" ;;
      *) exit 1 ;;
    esac ;;
  *"sentinel failover"*) pick "$FAKE_FAILOVER" 'sentinel failover'; echo ;;
  *"sentinel master"*) printf 'name\\nmymaster\\nflags\\n%s\\n' "$FAKE_FLAGS" ;;
  *) echo OK ;;
esac
"""

ROLE = "role"
ASK = "-p 26379 sentinel get-master-addr-by-name mymaster"
INFO = "info replication"
FAILOVER = "-p 26379 sentinel failover mymaster"
FLAGS = "-p 26379 sentinel master mymaster"
IN_PROGRESS = "master,failover_in_progress"
# redis-cli prints an error reply without its leading "-" when it doesn't write to a terminal.
REFUSED = "NOGOODSLAVE No suitable replica to promote"
NO_REPLICA_PASSES = _lib_seconds("HANDOVER_NO_REPLICA_PASSES")

needs_redis_scripts = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("timeout") is None,
    reason="runs the Redis pods' sh scripts, which need coreutils timeout",
)


def _run_redis_script(tmp_path, name, replace=(), lib=None, **fake):
    """Runs one of the Redis pods' scripts with redis-cli stubbed, POD_NAME redis-node-0, the
    shared handover state in tmp_path and redis-lib.sh's values overridden by *lib*. Returns
    the result, the redis-cli calls and the state file's contents."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "redis-cli"
    stub.write_text(REDIS_CLI_STUB, newline="\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    state = tmp_path / "state"
    lib_text = _read(REDIS_LIB).replace(_lib_value("HANDOVER_STATE"), str(state))
    for key, value in (lib or {}).items():
        lib_text, count = re.subn(rf"^{key}=\S+$", f"{key}={value}", lib_text, flags=re.M)
        assert count == 1, key
    (tmp_path / "lib.sh").write_text(lib_text, newline="\n")
    text = _read(BASE / name).replace("/scripts/lib.sh", str(tmp_path / "lib.sh"))
    for old, new in replace:
        text = text.replace(old, new)
    script = tmp_path / name
    script.write_text(text, newline="\n")
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {"FAKE_ROLE": "master", "FAKE_ANSWERS": "self", "FAKE_FAILOVER": "OK"}
    env |= {"FAKE_INFO": "online"}
    env |= {"FAKE_FLAGS": IN_PROGRESS, "FAKE_PING": "PONG"}
    env |= {f"FAKE_{key.upper()}": value for key, value in fake.items()}
    result = subprocess.run(
        ["sh", str(script)],
        capture_output=True,
        text=True,
        timeout=15,
        env={
            **os.environ,
            **env,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "POD_NAME": "redis-node-0",
            "POD_NAMESPACE": "ns",
            "REDISCLI_AUTH": "pw",
            "FAKE_LOG": str(log),
            "FAKE_STATE": str(state),
        },
    )
    calls = log.read_text().splitlines()
    return result, calls, state.read_text().strip() if state.exists() else None


@needs_redis_scripts
@pytest.mark.parametrize(
    ("fake", "calls", "state"),
    [
        ({"role": "slave"}, [ROLE], "done"),
        ({"answers": "node1"}, [ROLE, ASK], "done"),
        ({"info": "alone"}, [ROLE, ASK, INFO] + [ASK, INFO] * (NO_REPLICA_PASSES - 1), "done"),
        (
            {"info": "alone,online", "answers": "self,self,node1"},
            [ROLE, ASK, INFO, ASK, INFO, FAILOVER, FLAGS, ASK],
            None,
        ),
        (
            {"answers": "self,self,node1"},
            [ROLE, ASK, INFO, FAILOVER, FLAGS, ASK, FLAGS, ASK],
            None,
        ),
        ({"answers": "self,,node1"}, [ROLE, ASK, INFO, FAILOVER, FLAGS, ASK, FLAGS, ASK], None),
        ({"flags": "master"}, [ROLE, ASK, INFO, FAILOVER, FLAGS, ASK], "done"),
        (
            {"info": "syncing,online", "answers": "self,self,node1"},
            [ROLE, ASK, INFO, ASK, INFO, FAILOVER, FLAGS, ASK],
            None,
        ),
        (
            {"failover": f"{REFUSED},OK", "answers": "self,self,node1"},
            [ROLE, ASK, INFO, FAILOVER, ASK, INFO, FAILOVER, FLAGS, ASK],
            None,
        ),
        (
            {"failover": "INPROG Failover already in progress", "answers": "self,self,node1"},
            [ROLE, ASK, INFO, FAILOVER, FLAGS, ASK, FLAGS, ASK],
            None,
        ),
        ({"failover": REFUSED, "answers": "self,node1"}, [ROLE, ASK, INFO, FAILOVER, ASK], None),
        (
            {"failover": REFUSED, "info": "online,linked"},
            [ROLE, ASK, INFO, FAILOVER, ASK, INFO],
            None,
        ),
    ],
    ids=[
        "replica",
        "sentinel-names-another",
        "no-replica",
        "replica-reconnects",
        "handover",
        "no-answer",
        "aborted",
        "replica-online-later",
        "refused-then-ok",
        "in-progress",
        "switched-between-asks",
        "demoted-between-asks",
    ],
)
def test_the_redis_prestop_hands_a_master_over(tmp_path, fake, calls, state):
    """A replica returns at once, and a master once no replica has been connected for
    HANDOVER_NO_REPLICA_PASSES passes in a row. A master asks its sentinel for a failover once a
    replica is online, asking again each second while it is refused, and returns once the
    sentinel names another node, asking again when it doesn't answer, or once the failover is
    aborted. A failover already in progress is waited on the same way, and one that moved the
    master between two asks (an OK lost to the timeout, or another sentinel's) ends the asking
    as handed over. No write pause: it would stall the other sentinels' PINGs."""
    result, made, written = _run_redis_script(tmp_path, "redis-prestop.sh", **fake)
    assert result.returncode == 0, result.stderr
    assert made == calls
    assert written == (state or "handed-over")


@needs_redis_scripts
@pytest.mark.parametrize(
    "fake",
    [{"failover": REFUSED, "flags": "master"}, {"info": "none", "flags": "master"}],
    ids=["refused", "no-info"],
)
def test_the_redis_prestop_stops_asking_before_the_wait_ends(tmp_path, fake):
    """Asked each second while its OK, LOCAL_TIMEOUT_S at most, still comes before
    HANDOVER_ASK_CUTOFF_S before the handover wait ends, then given up once no failover runs:
    an OK any later could leave this pod's sentinel stopping mid-failover."""
    # Wide enough that the first pass asks even when it starts a whole second late.
    window = _lib_seconds("LOCAL_TIMEOUT_S") + 3
    wait = _lib_seconds("HANDOVER_ASK_CUTOFF_S") + window
    began = time.monotonic()
    result, made, written = _run_redis_script(
        tmp_path, "redis-prestop.sh", lib={"HANDOVER_WAIT_S": wait}, **fake
    )
    elapsed = time.monotonic() - began
    assert result.returncode == 0, result.stderr
    assert written == "done"
    assert made[:2] == [ROLE, ASK]
    passes = "".join({INFO: "I", FAILOVER: "F", ASK: "A", FLAGS: "L"}[call] for call in made[2:])
    assert passes.count("I") >= 2
    # Asked on every pass until an OK could come after the cutoff, and never after that.
    assert re.fullmatch(r"IFA(IFA)*(IA)*L" if "failover" in fake else r"IA(IA)*L", passes), passes
    # The hook counts whole seconds of `date +%s`, so its window can end up to 1 s early.
    assert window - 1 <= elapsed < window + 2


@needs_redis_scripts
@pytest.mark.parametrize(
    ("fake", "calls", "state"),
    [
        ({"flags": "master"}, [ROLE, ASK, INFO, ASK, FLAGS], "done"),
        ({"answers": "self,self,node1"}, [ROLE, ASK, INFO, ASK, FLAGS, FLAGS, ASK], "handed-over"),
    ],
    ids=["nothing-running", "failover-running"],
)
def test_the_redis_prestop_never_asks_when_the_ok_could_come_after_the_cutoff(
    tmp_path, fake, calls, state
):
    """An ask takes up to LOCAL_TIMEOUT_S, so none goes out once less than that is left before
    HANDOVER_ASK_CUTOFF_S: here the whole ask window is 1 s, shorter than one ask. A failover
    running when the window closes (an OK lost to the timeout, or another sentinel's) is still
    waited on."""
    wait = _lib_seconds("HANDOVER_ASK_CUTOFF_S") + 1
    result, made, written = _run_redis_script(
        tmp_path, "redis-prestop.sh", lib={"HANDOVER_WAIT_S": wait}, **fake
    )
    assert result.returncode == 0, result.stderr
    assert made == calls
    assert written == state


@needs_redis_scripts
@pytest.mark.parametrize(
    ("state", "ping", "pings", "wait"),
    [
        ("done", "PONG", False, None),
        ("started", "Could not connect", True, "MISSED"),
        ("handed-over", "PONG", False, "HELLO_WAIT_S"),
        (None, "PONG", True, "LOCAL_TIMEOUT_S"),
        ("started", "PONG", True, "LAST_PASS"),
        ("started", "Could not connect,PONG", True, "LAST_PASS"),
    ],
    ids=[
        "no-handover",
        "redis-stopped",
        "handed-over",
        "only-the-sentinel-stops",
        "handover-never-ends",
        "one-slow-ping",
    ],
)
def test_the_sentinel_prestop_waits_out_the_handover(tmp_path, state, ping, pings, wait):
    """It waits HELLO_WAIT_S after a handover, returns at once when there is none, after two
    missed pings in a row (1 s apart) when Redis has stopped, and after 2 x LOCAL_TIMEOUT_S
    when no redis-prestop.sh is running at all. A handover still running keeps it up until
    redis-prestop.sh's wait and its last pass are over, so an outcome written at the very end
    is still read (HANDOVER_WAIT_S cut to 1 s); one slow ping doesn't end it."""
    if state:
        (tmp_path / "state").write_text(state + "\n")
    local = _lib_seconds("LOCAL_TIMEOUT_S")
    least = {None: 0, "HELLO_WAIT_S": _lib_seconds("HELLO_WAIT_S"), "LOCAL_TIMEOUT_S": 2 * local}
    least["LAST_PASS"] = 1 + 2 * local + 1
    least["MISSED"] = 1
    lib = {"HANDOVER_WAIT_S": 1} if wait == "LAST_PASS" else None
    began = time.monotonic()
    result, made, _ = _run_redis_script(tmp_path, "sentinel-prestop.sh", lib=lib, ping=ping)
    elapsed = time.monotonic() - began
    assert result.returncode == 0, result.stderr
    if pings:
        assert made and set(made) == {"ping"}
    else:
        assert made == []
    # The hook counts whole seconds of `date +%s`, so its waits can end up to 1 s early.
    assert least[wait] - 1 <= elapsed < least[wait] + 2 * local


@needs_redis_scripts
def test_the_sentinel_prestop_reads_a_handover_written_as_redis_stops(tmp_path):
    """redis-prestop.sh can write handed-over, and Redis stop, between this hook's read of the
    state and its ping. A missed ping reads the state again, so the hello wait still runs."""
    (tmp_path / "state").write_text("started\n")
    began = time.monotonic()
    result, made, _ = _run_redis_script(
        tmp_path, "sentinel-prestop.sh", ping="Could not connect", ping_writes="handed-over"
    )
    elapsed = time.monotonic() - began
    assert result.returncode == 0, result.stderr
    assert made == ["ping"]
    hello = _lib_seconds("HELLO_WAIT_S")
    assert hello <= elapsed < hello + 3


@needs_redis_scripts
@pytest.mark.parametrize(
    ("info", "started"),
    [("alone", True), ("online", True), ("linked", True), ("unlinked", False), ("none", False)],
    ids=["master", "master-with-a-replica", "linked-replica", "syncing-replica", "no-answer"],
)
def test_the_startup_probe_passes_a_replica_only_once_linked(tmp_path, info, started):
    """A master passes at once and a replica once its link is up; one still syncing, or no
    answer, fails. The stub's INFO lines end in CRLF, as Redis's do."""
    result, made, _ = _run_redis_script(tmp_path, "redis-started.sh", info=info)
    assert result.returncode == (0 if started else 1), result.stderr
    assert made == [INFO]


def test_a_roll_waits_for_each_redis_replica_to_link():
    """The redis container isn't started until redis-started.sh passes, within a budget long
    enough for a full resync (then the kubelet restarts it), and each call inside it gives up
    before the probe's own timeout. minReadySeconds is asserted next to OrderedReady, in
    test_the_headless_services_carry_the_pod_hostnames."""
    sts = base_document(REDIS, "StatefulSet", "redis-node")
    block = re.search(r"^        - name: redis\n((?:          .*\n)+)", sts, re.M)
    assert block
    probe = re.search(
        r"^          startupProbe:\n            exec:\n"
        r'              command: \["/scripts/redis-started\.sh"\]\n((?:            .*\n)+)',
        block[1],
        re.M,
    )
    assert probe, "the redis container's startupProbe doesn't run redis-started.sh"
    settings = {key: int(value) for key, value in re.findall(r"^ +(\w+): (\d+)$", probe[1], re.M)}
    assert settings["periodSeconds"] * settings["failureThreshold"] >= 120
    assert settings["timeoutSeconds"] > _lib_seconds("LOCAL_TIMEOUT_S")
    assert "      - redis-started.sh\n" in _read(BASE / "kustomization.yaml")


GETENT_STUB = """#!/usr/bin/env bash
case "$2" in "$FAKE_RESOLVES"*) echo "10.0.0.9 $2" ;; *) exit 2 ;; esac
"""


@needs_redis_scripts
def test_a_sentinel_asks_again_while_the_named_master_does_not_resolve(tmp_path):
    """A master gone for good never resolves; the sentinels name its successor once they fail
    over, and a sentinel starting meanwhile has to monitor that one."""
    for name, body in (("getent", GETENT_STUB), ("redis-sentinel", '#!/bin/sh\ncat "$1"\n')):
        stub = tmp_path / "bin" / name
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(body, newline="\n")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    conf_dir = tmp_path / "sentinel-conf"
    conf_dir.mkdir()
    result, made, _ = _run_redis_script(
        tmp_path,
        "sentinel-start.sh",
        replace=(("/sentinel-conf", str(conf_dir)),),
        answers="node2,node1",
        resolves="redis-node-1.",
    )
    assert result.returncode == 0, result.stderr
    assert len(made) == 2
    assert "sentinel monitor mymaster redis-node-1.redis-headless.ns.svc.cluster.local 6379 2" in (
        result.stdout
    )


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
    # Only under OrderedReady does a roll wait minReadySeconds after each pod (#359).
    ready = re.search(r"^  minReadySeconds: (\d+)$", redis, re.M)
    assert ready and int(ready[1]) >= 20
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


def test_prod_postgres_has_no_cpu_limit():
    """Team changes queue on one advisory lock, so a throttled Postgres slows every one. Staging's
    quota needs a limit there (test_staging_guards.py)."""
    docs = [base_document(POSTGRES, "StatefulSet", "postgres")]
    docs += patches_for("prod", "StatefulSet", "postgres", STATEFUL_OVERLAYS)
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


def _log_since(log: Path, since: str):
    return subprocess.run(
        ["bash", "-c", '. "$1"; stateful_log_since "$2" "$3"', "_", str(STATEFUL_LIB), str(log)]
        + [since],
        capture_output=True,
        text=True,
    )


@needs_gnu_date
def test_the_roll_check_cuts_its_saved_logs_by_time_not_text(tmp_path):
    """kubectl logs --timestamps stamps in the node's own UTC offset, so a log saved before a
    roll is cut at the roll's start by comparing times, to the nanosecond. Compared as text, a
    +02:00 line from before the cut sorts after it and an earlier roll's events would count.
    A stamp-only line comes out empty, and a last line with no newline still counts when its
    stamp is whole."""
    log = tmp_path / "sentinel.log"
    log.write_text(
        "2026-12-13T01:45:37.900000000+02:00 # +switch-master from an earlier roll\n"
        "2026-12-13T01:45:38.600000000+02:00 # +sdown slave in this roll\n"
        "2026-12-12T23:45:38.200000000Z # earlier in the same second as the cut\n"
        "2026-12-12T23:45:39.000000000Z # +switch-master in this roll\n"
        "2026-12-12T23:45:40.000000000Z\n"
        "2026-12-12T23:45:41.000000000Z # +odown master, no newline",
        newline="\n",
    )
    result = _log_since(log, "2026-12-12T23:45:38.500000000Z")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "# +sdown slave in this roll",
        "# +switch-master in this roll",
        "",
        "# +odown master, no newline",
    ]
    roll_check = _read(SCRIPTS / "test-stateful.sh")
    assert re.search(
        r'old_log="\$\(stateful_log_since "\$logs/\$pod" "\$since"\)"[\s\\]*\|\| die', roll_check
    )
    assert re.search(r'since="\$\(date -u \+%Y-%m-%dT%H:%M:%S\.%NZ\)"', roll_check)


@needs_gnu_date
@pytest.mark.parametrize(
    "line",
    ["not-a-stamp # +odown master", "", "now # +odown master", "2026-12-12T23:45:4 # +odown"],
    ids=["no-stamp", "blank", "word-date-reads", "cut-stamp"],
)
def test_the_roll_check_fails_on_a_saved_log_line_it_cannot_date(tmp_path, line):
    """Skipping a line it can't date would let the roll check pass on lines it never saw. Only
    an RFC 3339 stamp counts: `date -d` also reads a blank or a word such as `now`."""
    log = tmp_path / "sentinel.log"
    log.write_text(f"2026-12-12T23:45:39.000000000Z # +switch-master\n{line}\n", newline="\n")
    assert _log_since(log, "2026-12-12T23:45:38Z").returncode != 0


@needs_gnu_date
def test_the_roll_check_skips_a_last_line_cut_off_mid_stamp(tmp_path):
    """A follower killed mid-write can leave a fragment with no newline: it is skipped, not a
    failure, so a healthy roll doesn't fail on it."""
    log = tmp_path / "sentinel.log"
    log.write_text("2026-12-12T23:45:39.000000000Z # +switch-master\n2026-12-13T01:4", newline="\n")
    result = _log_since(log, "2026-12-12T23:45:38Z")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["# +switch-master"]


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

    def _run(env="staging", script=DEPLOY_STATEFUL, args=(), **extra):
        log.write_text("")
        base_env = {k: v for k, v in os.environ.items() if k not in ("NAMESPACE", "ENV")}
        result = subprocess.run(
            ["bash", str(script), *args],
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
    # Prod's StatefulSets name the class, and on a new cluster Flux hasn't applied it yet.
    apply_class = f"kubectl apply -f {PRIORITY_CLASS}"
    if env == "prod":
        assert result.calls.index(apply_class) < result.calls.index(
            f"kubectl apply -k {STATEFUL_OVERLAYS / env}"
        )
    else:
        assert apply_class not in result.calls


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


@needs_bash
@pytest.mark.parametrize("target", ["db", "db-admin", "redis"])
def test_rotation_refuses_another_envs_namespace(deploy, target):
    """Prod's role would get the new password, then be checked against staging's database."""
    result = deploy(script=ROTATE, args=(target,), NAMESPACE=NAMESPACES["prod"])
    assert result.returncode == 1
    assert "applies to 'fmi-codes-staging'" in result.stderr
    assert result.calls == []
