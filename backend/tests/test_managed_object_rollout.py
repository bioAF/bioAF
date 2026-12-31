"""Owned routing and security fields are compared exactly, and a repaired input reaches the running pods (review
round 2, finding 7).

A field the manifest owns (where pods may run, what they may do, the collector's configuration, RBAC rules and
bindings) must equal the desired value exactly: an extra node selector, toleration, affinity or capability is drift
and is removed, while server defaults elsewhere are allowed. A repair of a workload's input (its ConfigMap or the
role on its service account) restarts that workload's pods, and the rollout must complete; the next healthy pass
writes nothing.
"""

from __future__ import annotations

import pytest

from app.adapters.compute import log_collector as lc
from app.adapters.compute import managed_objects
from app.adapters.models import ClusterComponentState
from tests.test_managed_cluster_objects import AUTOSCALER, _healthy, _pass
from tests.test_managed_cluster_objects import cluster as cluster  # noqa: F401  (the shared stateful cluster)

pytestmark = pytest.mark.asyncio

DS = ("DaemonSet", lc.NAMESPACE, lc.NAME)


def _pod_spec(cluster, key=DS):
    return cluster.get(*key)["spec"]["template"]["spec"]


def _restart(cluster, key=DS):
    annotations = cluster.get(*key)["spec"]["template"].get("metadata", {}).get("annotations") or {}
    return annotations.get(managed_objects.RESTART_ANNOTATION)


@pytest.mark.parametrize(
    "field,extra",
    [
        ("nodeSelector", {"bioaf.io/pool": "pipeline-head", "kubernetes.io/hostname": "one-node"}),
        ("tolerations", [{"key": "dedicated", "operator": "Exists", "effect": "NoSchedule"}]),
        ("affinity", {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": []}}}),
    ],
)
async def test_an_added_scheduling_restriction_is_drift_and_is_removed(cluster, field, extra):
    await _healthy(cluster)
    wanted = _pod_spec(cluster).get(field)
    _pod_spec(cluster)[field] = extra
    _, collector = await _pass(cluster)
    assert ("patch", "DaemonSet", lc.NAME) in cluster.writes()
    assert _pod_spec(cluster).get(field) == wanted
    assert collector.changed
    cluster.calls.clear()
    _, collector = await _pass(cluster)
    assert cluster.writes() == [] and not collector.changed


async def test_an_added_container_capability_is_drift(cluster):
    await _healthy(cluster)
    container = _pod_spec(cluster)["containers"][0]
    wanted = dict(container["securityContext"])
    container["securityContext"]["capabilities"] = {"drop": ["ALL"], "add": ["SYS_ADMIN"]}
    container["securityContext"]["procMount"] = "Unmasked"
    await _pass(cluster)
    assert _pod_spec(cluster)["containers"][0]["securityContext"] == wanted


async def test_an_extra_field_in_an_rbac_rule_is_drift(cluster):
    await _healthy(cluster)
    role = cluster.get("Role", "bioaf-pipelines", lc.NAME)
    wanted = [dict(rule) for rule in role["rules"]]
    role["rules"][0]["nonResourceURLs"] = ["/metrics"]  # a key the manifest does not set
    await _pass(cluster)
    assert cluster.get("Role", "bioaf-pipelines", lc.NAME)["rules"] == wanted


async def test_server_defaults_outside_the_owned_fields_are_not_drift(cluster):
    await _healthy(cluster)
    spec = _pod_spec(cluster)
    spec.update(dnsPolicy="ClusterFirst", schedulerName="default-scheduler", restartPolicy="Always")
    spec["containers"][0]["terminationMessagePath"] = "/dev/termination-log"
    cluster.get(*DS)["spec"]["revisionHistoryLimit"] = 10
    _, collector = await _pass(cluster)
    assert cluster.writes() == [] and not collector.changed


async def test_a_repaired_configuration_restarts_the_collector_and_the_rollout_completes(cluster):
    await _healthy(cluster)
    before = _restart(cluster)
    stored = cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)
    stored["data"]["fluent-bit.conf"] = stored["data"]["fluent-bit.conf"].replace("auto_create_group false", "")
    generation = cluster.get(*DS)["metadata"]["generation"]
    _, collector = await _pass(cluster)
    assert cluster.writes() == [("patch", "ConfigMap", lc.NAME), ("patch", "DaemonSet", lc.NAME)]
    assert _restart(cluster) not in (None, before)
    assert cluster.get(*DS)["metadata"]["generation"] == generation + 1
    assert collector.state is ClusterComponentState.CURRENT
    cluster.calls.clear()
    _, collector = await _pass(cluster)
    assert cluster.writes() == [] and not collector.changed


async def test_a_rollout_that_does_not_reach_the_restarted_template_is_not_current(cluster):
    await _healthy(cluster)
    stored = cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)
    stored["data"]["parsers.conf"] = "tampered"
    cluster.status.observed_generation = cluster.get(*DS)["metadata"]["generation"]  # the controller lags
    _, collector = await _pass(cluster)
    assert collector.state is ClusterComponentState.FAILED


async def test_a_repaired_identity_restarts_the_collector(cluster):
    await _healthy(cluster)
    sa = cluster.get("ServiceAccount", lc.NAMESPACE, lc.SERVICE_ACCOUNT)
    sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] = "arn:aws:iam::1:role/other"
    before = _restart(cluster)
    await _pass(cluster)
    assert ("patch", "DaemonSet", lc.NAME) in cluster.writes()
    assert _restart(cluster) not in (None, before)


async def test_a_repaired_autoscaler_identity_restarts_the_autoscaler(cluster):
    await _healthy(cluster)
    sa = cluster.get("ServiceAccount", "kube-system", "cluster-autoscaler")
    sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] = "arn:aws:iam::1:role/other"
    before = _restart(cluster, AUTOSCALER)
    autoscaler, _ = await _pass(cluster)
    assert ("patch", "Deployment", "cluster-autoscaler") in cluster.writes()
    assert _restart(cluster, AUTOSCALER) not in (None, before)
    assert autoscaler.state is ClusterComponentState.CURRENT
    cluster.calls.clear()
    await _pass(cluster)
    assert cluster.writes() == []


async def test_an_rbac_only_repair_needs_no_restart(cluster):
    await _healthy(cluster)
    cluster.get("Role", "bioaf-pipelines", lc.NAME)["rules"] = []
    await _pass(cluster)
    assert cluster.writes() == [("patch", "Role", lc.NAME)]


async def test_the_api_servers_empty_defaults_in_owned_fields_are_not_drift(cluster):
    """Found in kind: the API server stores ``apiGroup: ""`` on a ServiceAccount subject the manifest leaves out."""
    await _healthy(cluster)
    binding = cluster.get("RoleBinding", "bioaf-pipelines", lc.NAME)
    binding["subjects"][0]["apiGroup"] = ""
    cluster.get(*DS)["spec"]["template"]["spec"]["securityContext"] = {}
    _, collector = await _pass(cluster)
    assert cluster.writes() == [] and not collector.changed


async def test_a_status_write_between_reading_and_patching_is_not_a_conflict(cluster):
    """Found in kind: the DaemonSet controller's status writes move the resourceVersion between bioAF's read and
    its patch. Only the version moved (the content bioAF read is unchanged), so the patch is retried once re-read;
    a content change is still refused (``test_an_object_replaced_between_read_and_write_is_never_overwritten``)."""
    await _healthy(cluster)
    sa = cluster.get("ServiceAccount", lc.NAMESPACE, lc.SERVICE_ACCOUNT)
    sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] = "arn:aws:iam::1:role/other"
    _pod_spec(cluster)["nodeSelector"] = {"bioaf.io/pool": "pipeline-head", "extra": "x"}

    def status_writer(verb, kind, name, body):
        if kind == "ServiceAccount" and cluster.on_write is status_writer:
            cluster.on_write = None
            cluster.put("DaemonSet", lc.NAMESPACE, cluster.get(*DS))  # same content, a new resourceVersion

    cluster.on_write = status_writer
    _, collector = await _pass(cluster)
    assert collector.state is ClusterComponentState.CURRENT
    assert _pod_spec(cluster)["nodeSelector"] == {"bioaf.io/pool": "pipeline-head"}
