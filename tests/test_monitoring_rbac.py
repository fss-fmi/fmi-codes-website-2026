"""Monitoring reads no Secret outside its own namespace (#180, ADR-021).

Reads the kps HelmRelease and the observability Roles as text, like tests/k8s_manifests.py.
infra/k8s/scripts/test-monitoring-rbac.sh renders the chart itself in CI.
"""

import re

from tests.k8s_manifests import K8S, _documents, _is

OBSERVABILITY = K8S / "base" / "observability"
HELMRELEASE = OBSERVABILITY / "helmrelease.yaml"
RBAC = OBSERVABILITY / "rbac.yaml"
KUSTOMIZATION = OBSERVABILITY / "kustomization.yaml"

# kube-state-metrics 8.0.0's default collectors (kps 87.19.0) without secrets.
KSM_COLLECTORS = [
    "certificatesigningrequests",
    "configmaps",
    "cronjobs",
    "daemonsets",
    "deployments",
    "endpointslices",
    "horizontalpodautoscalers",
    "ingresses",
    "jobs",
    "leases",
    "limitranges",
    "mutatingwebhookconfigurations",
    "namespaces",
    "networkpolicies",
    "nodes",
    "persistentvolumeclaims",
    "persistentvolumes",
    "poddisruptionbudgets",
    "pods",
    "replicasets",
    "replicationcontrollers",
    "resourcequotas",
    "services",
    "statefulsets",
    "storageclasses",
    "validatingwebhookconfigurations",
    "volumeattachments",
]


def _read(path) -> str:
    return path.read_text(encoding="utf-8")


def _without_comments(text: str) -> str:
    return "".join(line for line in text.splitlines(True) if not line.lstrip().startswith("#"))


def _block(text: str, header: str, indent: int) -> str:
    """The lines under `header` (at `indent` spaces) that are indented deeper than it."""
    match = re.search(
        rf"^{' ' * indent}{re.escape(header)}\n((?:{' ' * (indent + 1)}.*\n|\s*\n)+)",
        _without_comments(text),
        re.M,
    )
    assert match, f"{header!r} not found at indent {indent}"
    return match[1]


def _values() -> str:
    return _block(_read(HELMRELEASE), "values:", 2)


def _fullname() -> str:
    name = re.search(r"^    fullnameOverride: (\S+)$", _values(), re.M)
    assert name
    return name[1]


def _rbac_doc(kind: str, name: str) -> str:
    docs = [doc for doc in _documents(_read(RBAC)) if _is(doc, kind, name)]
    assert len(docs) == 1, f"{kind}/{name} not found once in rbac.yaml"
    assert re.search(r"^  namespace: monitoring$", docs[0], re.M), (
        f"{kind}/{name} not in monitoring"
    )
    return _without_comments(docs[0])


def _rules(doc: str) -> list[tuple[str, str, str]]:
    rules = re.findall(
        r"^  - apiGroups: \[(.*)\]\n    resources: \[(.*)\]\n    verbs: \[(.*)\]$", doc, re.M
    )
    assert len(rules) == doc.count("apiGroups:"), "a rule isn't in the one-line form read here"
    return rules


def test_kube_state_metrics_collects_everything_but_secrets():
    ksm = _block(_values(), "kube-state-metrics:", 4)
    collectors = _block(ksm, "collectors:", 6)
    assert re.findall(r"^        - (\S+)$", collectors, re.M) == KSM_COLLECTORS


def test_grafana_sidecars_read_only_configmaps_in_monitoring():
    sidecar = _block(_block(_values(), "grafana:", 4), "sidecar:", 6)
    dashboards = _block(sidecar, "dashboards:", 8)
    datasources = _block(sidecar, "datasources:", 8)
    assert re.search(r"^          resource: configmap$", dashboards, re.M)
    assert re.search(r"^          searchNamespace: monitoring$", dashboards, re.M)
    assert re.search(r"^          resource: configmap$", datasources, re.M)


def test_grafana_binds_a_configmaps_only_role_in_monitoring():
    rbac = _block(_block(_values(), "grafana:", 4), "rbac:", 6)
    assert re.search(r"^        namespaced: true$", rbac, re.M)
    role = re.search(r"^        useExistingRole: (\S+)$", rbac, re.M)
    assert role
    assert _rules(_rbac_doc("Role", role[1])) == [("''", "configmaps", "get, watch, list")]


def test_the_operator_watches_only_monitoring():
    operator = _block(_values(), "prometheusOperator:", 4)
    namespaces = _block(operator, "namespaces:", 6)
    assert re.search(r"^        releaseNamespace: true$", namespaces, re.M)


def test_the_operator_reads_secrets_only_in_monitoring():
    operator = f"{_fullname()}-operator"
    binding = _rbac_doc("RoleBinding", "kps-operator-secrets")
    subject = re.search(
        r"^subjects:\n  - kind: (\S+)\n    name: (\S+)\n    namespace: (\S+)$", binding, re.M
    )
    assert subject and subject.groups() == ("ServiceAccount", operator, "monitoring")
    role_ref = re.search(r"^roleRef:\n(?:  .*\n)*?  kind: Role\n  name: (\S+)$", binding, re.M)
    assert role_ref
    assert _rules(_rbac_doc("Role", role_ref[1])) == [("''", "secrets", "'*'")]


def test_the_post_renderer_takes_secrets_out_of_the_operator_cluster_role():
    spec = _read(HELMRELEASE)
    renderer = _block(spec, "postRenderers:", 2)
    target = re.search(
        r"^          - target:\n              kind: (\S+)\n              name: (\S+)$",
        renderer,
        re.M,
    )
    assert target and target.groups() == ("ClusterRole", f"{_fullname()}-operator")
    ops = re.findall(
        r"^              - op: (\S+)\n                path: (\S+)\n                value: (.+)$",
        renderer,
        re.M,
    )
    assert ops == [
        ("test", "/rules/2/resources", "[configmaps, secrets]"),
        ("replace", "/rules/2/resources", "[configmaps]"),
    ]


def test_flux_applies_the_roles():
    """Without it the Roles never exist and Grafana's sidecars get 403s, yet kustomize builds."""
    assert re.search(r"^  - rbac\.yaml$", _read(KUSTOMIZATION), re.M)


def test_no_rule_reads_secret_metrics():
    assert "kube_secret_" not in _read(HELMRELEASE)
