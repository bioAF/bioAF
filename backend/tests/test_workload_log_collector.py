"""The EKS workload log collector's reconciliation, against an in-memory Kubernetes API double.

The double stores what the adapter creates and patches (as the API would, by name) and reports a DaemonSet
status the test sets. It proves which objects are read, created, patched or left alone, and how ownership,
overlap and rollout decide the typed result. The real objects are proved in kind
(``tests/integration/kubernetes``); nothing here talks to a cluster.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.compute import kubernetes as k8s_module
from app.adapters.compute import log_collector as lc
from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.models import ClusterComponentFailure, ClusterComponentState
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.settings_contract import ComputeMode

ROLE = "arn:aws:iam::123456789012:role/bioaf/bioaf-x-workload-log-collector"
CFG = {
    "workload_log_collector_role_arn": ROLE,
    "pipeline_runner_role_arn": "arn:aws:iam::123456789012:role/bioaf/bioaf-x-runner-pipeline",
    "aws_account_id": "123456789012",
    "aws_region": "us-west-1",
    "gke_cluster_name": "bioaf-x",
}


def _obj(body: dict):
    meta = body.get("metadata", {})
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=meta.get("name"),
            labels=meta.get("labels"),
            annotations=meta.get("annotations"),
            generation=1,
        ),
        spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(volumes=body.get("_volumes", [])))),
        status=None,
        body=body,
    )


class Cluster:
    """Objects by (kind, namespace, name); every call recorded as (verb, kind, name)."""

    def __init__(self):
        self.objects: dict = {}
        self.calls: list[tuple[str, str, str]] = []
        self.status = SimpleNamespace(
            desired_number_scheduled=0, updated_number_scheduled=0, number_ready=0, observed_generation=1
        )
        self.foreign_daemon_sets: list = []

    def _read(self, kind, name, ns=None):
        self.calls.append(("read", kind, name))
        if (kind, ns, name) not in self.objects:
            raise ApiException(status=404)
        found = self.objects[(kind, ns, name)]
        if kind == "DaemonSet":
            found.status = self.status
        return found

    def _write(self, verb, kind, name, ns, body):
        self.calls.append((verb, kind, name))
        self.objects[(kind, ns, name)] = _obj(body)

    def writes(self):
        return [c for c in self.calls if c[0] != "read"]


def _clients(cluster: Cluster):
    core = SimpleNamespace(
        read_namespace=lambda name: cluster._read("Namespace", name),
        create_namespace=lambda b: cluster._write("create", "Namespace", b["metadata"]["name"], None, b),
        patch_namespace=lambda name, b: cluster._write("patch", "Namespace", name, None, b),
        read_namespaced_service_account=lambda name, ns: cluster._read("ServiceAccount", name, ns),
        create_namespaced_service_account=lambda ns, b: cluster._write(
            "create", "ServiceAccount", b["metadata"]["name"], ns, b
        ),
        patch_namespaced_service_account=lambda name, ns, b: cluster._write("patch", "ServiceAccount", name, ns, b),
        read_namespaced_config_map=lambda name, ns: cluster._read("ConfigMap", name, ns),
        create_namespaced_config_map=lambda ns, b: cluster._write("create", "ConfigMap", b["metadata"]["name"], ns, b),
        patch_namespaced_config_map=lambda name, ns, b: cluster._write("patch", "ConfigMap", name, ns, b),
    )
    rbac = SimpleNamespace(
        read_namespaced_role=lambda name, ns: cluster._read("Role", name, ns),
        create_namespaced_role=lambda ns, b: cluster._write("create", "Role", b["metadata"]["name"], ns, b),
        patch_namespaced_role=lambda name, ns, b: cluster._write("patch", "Role", name, ns, b),
        read_namespaced_role_binding=lambda name, ns: cluster._read("RoleBinding", name, ns),
        create_namespaced_role_binding=lambda ns, b: cluster._write(
            "create", "RoleBinding", b["metadata"]["name"], ns, b
        ),
        patch_namespaced_role_binding=lambda name, ns, b: cluster._write("patch", "RoleBinding", name, ns, b),
    )
    apps = SimpleNamespace(
        list_daemon_set_for_all_namespaces=lambda **kw: SimpleNamespace(items=list(cluster.foreign_daemon_sets)),
        read_namespaced_daemon_set=lambda name, namespace=None, **kw: cluster._read(
            "DaemonSet", name, namespace or kw.get("ns")
        ),
        create_namespaced_daemon_set=lambda ns, b: cluster._write("create", "DaemonSet", b["metadata"]["name"], ns, b),
        patch_namespaced_daemon_set=lambda name, ns, b: cluster._write("patch", "DaemonSet", name, ns, b),
    )
    admission = SimpleNamespace(
        read_validating_admission_policy=lambda name: cluster._read("VAP", name),
        create_validating_admission_policy=lambda b: cluster._write("create", "VAP", b["metadata"]["name"], None, b),
        patch_validating_admission_policy=lambda name, b: cluster._write("patch", "VAP", name, None, b),
        read_validating_admission_policy_binding=lambda name: cluster._read("VAPB", name),
        create_validating_admission_policy_binding=lambda b: cluster._write(
            "create", "VAPB", b["metadata"]["name"], None, b
        ),
        patch_validating_admission_policy_binding=lambda name, b: cluster._write("patch", "VAPB", name, None, b),
    )
    return core, rbac, apps, admission


@pytest.fixture
def cluster(monkeypatch, mode_adapter_factory):
    state = Cluster()
    core, rbac, apps, admission = _clients(state)
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._pod_identity_provider = EksIrsaPodIdentityProvider()
    provider._cluster_config = dict(CFG)
    provider.ensure_pipeline_namespace = AsyncMock()
    handle = SimpleNamespace(core=core, rbac=rbac, apps=apps, api_client=object())
    provider._acquire = AsyncMock(return_value=handle)
    monkeypatch.setattr(k8s_module.client, "AdmissionregistrationV1Api", lambda api_client=None: admission)
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: True)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_ROLLOUT_SECONDS", 0.2)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_POLL_SECONDS", 0.01)

    async def k8s_call(fn, **kwargs):
        return fn(kwargs["name"], kwargs.get("namespace"))

    monkeypatch.setattr(k8s_module, "k8s_call", k8s_call)
    state.provider = provider
    return state


async def _reconcile(cluster, cfg=None):
    return await cluster.provider._reconcile_workload_log_collector(dict(cfg or CFG))


@pytest.mark.asyncio
async def test_a_fresh_cluster_gets_every_object_then_waits_for_its_first_eligible_node(cluster):
    result = await _reconcile(cluster)
    assert (result.state, result.changed) == (ClusterComponentState.AWAITING_NODES, True)
    created = [kind for verb, kind, _ in cluster.writes() if verb == "create"]
    assert created == ["Namespace", "ServiceAccount", "Role", "RoleBinding", "ConfigMap", "VAP", "VAPB", "DaemonSet"]
    sa = cluster.objects[("ServiceAccount", lc.NAMESPACE, lc.SERVICE_ACCOUNT)].body
    assert sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] == ROLE
    config = cluster.objects[("ConfigMap", lc.NAMESPACE, lc.NAME)].body["data"]
    assert "log_group_name    /bioaf/123456789012-us-west-1/workload" in config["fluent-bit.conf"]
    assert "auto_create_group false" in config["fluent-bit.conf"]
    assert (
        "Merge_Log         Off" in config["fluent-bit.conf"] and "K8S-Logging.Parser  Off" in config["fluent-bit.conf"]
    )
    assert 'local CLUSTER = "bioaf-x"' in config["workload.lua"]
    ds = cluster.objects[("DaemonSet", lc.NAMESPACE, lc.NAME)].body["spec"]["template"]["spec"]
    assert ds["nodeSelector"] == {"bioaf.io/pool": "pipeline-head"}
    assert not ds["containers"][0]["securityContext"]["privileged"]
    assert all(m.get("readOnly") for m in ds["containers"][0]["volumeMounts"] if m["name"] in ("containers", "pods"))
    assert ds["containers"][0]["image"] == lc.IMAGE
    # The pipeline namespace comes from its existing owner, with the runner's identity.
    cluster.provider.ensure_pipeline_namespace.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_second_healthy_pass_writes_nothing(cluster):
    await _reconcile(cluster)
    cluster.calls.clear()
    cluster.status.desired_number_scheduled = cluster.status.updated_number_scheduled = cluster.status.number_ready = 2
    result = await _reconcile(cluster)
    assert result.state is ClusterComponentState.CURRENT and not result.changed
    assert (result.eligible_nodes, result.ready_nodes) == (2, 2)
    assert cluster.writes() == []


@pytest.mark.asyncio
async def test_a_changed_configuration_is_rolled_out_and_must_become_ready(cluster):
    await _reconcile(cluster)
    cluster.status.desired_number_scheduled = 1
    cluster.status.updated_number_scheduled = cluster.status.number_ready = 0
    cluster.calls.clear()
    result = await _reconcile(cluster, dict(CFG, aws_region="us-east-2"))
    assert {verb for verb, _, _ in cluster.writes()} == {"patch"}
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.NOT_READY)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,key", [("Namespace", (None, lc.NAMESPACE)), ("DaemonSet", (lc.NAMESPACE, lc.NAME))])
async def test_a_same_named_object_bioaf_does_not_manage_stops_the_pass_unchanged(cluster, kind, key):
    cluster.objects[(kind, *key)] = _obj({"metadata": {"name": key[1], "labels": {"team": "ops"}}})
    result = await _reconcile(cluster)
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.OWNERSHIP)
    assert cluster.writes() == []


@pytest.mark.asyncio
async def test_another_collector_already_reading_container_logs_stops_the_pass_unchanged(cluster):
    foreign = _obj({"metadata": {"name": "fluent-bit", "labels": {"k8s-app": "fluent-bit"}}})
    foreign.spec.template.spec.volumes = [SimpleNamespace(host_path=SimpleNamespace(path="/var/log/containers"))]
    cluster.foreign_daemon_sets.append(foreign)
    result = await _reconcile(cluster)
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.OVERLAP)
    assert cluster.writes() == []


@pytest.mark.asyncio
async def test_a_denied_write_is_a_typed_fact(cluster):
    def denied(*args, **kwargs):
        raise ApiException(status=403)

    cluster.provider._acquire.return_value.core.create_namespace = denied
    result = await _reconcile(cluster)
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.DENIED)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["workload_log_collector_role_arn", "pipeline_runner_role_arn", "aws_account_id"])
async def test_without_its_recorded_identity_nothing_is_installed(cluster, missing):
    result = await _reconcile(cluster, {k: v for k, v in CFG.items() if k != missing})
    assert result.state is ClusterComponentState.NOT_CONFIGURED
    assert cluster.calls == []


@pytest.mark.asyncio
async def test_gke_collects_natively_and_nothing_is_installed(cluster, monkeypatch):
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: False)
    result = await _reconcile(cluster)
    assert result.state is ClusterComponentState.NATIVE
    assert cluster.calls == []


def test_the_admission_policy_lets_only_the_job_controller_claim_a_head_pod():
    manifests = lc.build_log_collector_manifests(
        role_arn=ROLE,
        cluster="c",
        region="r",
        installation="i",
        group="g",
        pipeline_namespace="bioaf-pipelines",
        sa_annotations={},
    )
    spec = manifests["admission_policy"]["spec"]
    assert spec["failurePolicy"] == "Fail"
    assert spec["matchConstraints"]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "bioaf-pipelines"
    }
    assert "system:serviceaccount:kube-system:job-controller" in spec["matchConditions"][0]["expression"]
    expressions = " ".join(v["expression"] for v in spec["validations"])
    for claim in ("ownerReferences", "controller-uid", "job-name", "'pipeline'"):
        assert claim in expressions
    assert manifests["admission_binding"]["spec"]["validationActions"] == ["Deny"]


def test_no_pipeline_namespace_identity_may_create_or_change_a_job():
    """Review round 1, finding 6: the runner's edit role (and every task pod, which runs as the runner) could create
    a Job whose controller then made a head-shaped pod the collector exported. Jobs and CronJobs in the pipeline
    namespace are bioAF's launches only; the namespace's own service accounts are refused."""
    manifests = lc.build_log_collector_manifests(
        role_arn=ROLE,
        cluster="c",
        region="r",
        installation="i",
        group="g",
        pipeline_namespace="bioaf-pipelines",
        sa_annotations={},
    )
    spec = manifests["admission_policy"]["spec"]
    rules = {(tuple(r["apiGroups"]), tuple(r["resources"])): r for r in spec["matchConstraints"]["resourceRules"]}
    batch = rules[(("batch",), ("jobs", "cronjobs"))]
    assert batch["operations"] == ["CREATE", "UPDATE"] and batch["apiVersions"] == ["v1"]
    assert rules[(("",), ("pods",))]["operations"] == ["CREATE", "UPDATE"]
    launch = [v for v in spec["validations"] if "startsWith" in v["expression"]]
    assert len(launch) == 1
    assert "request.userInfo.username.startsWith('system:serviceaccount:bioaf-pipelines:')" in launch[0]["expression"]
    assert "request.kind.group != 'batch'" in launch[0]["expression"]
    # The pod rules apply to pods only, so a bioAF Job (whose template names the pipeline container) is admitted.
    for v in spec["validations"]:
        if v is not launch[0]:
            assert v["expression"].startswith("request.kind.kind != 'Pod' || ")


def test_the_collector_image_is_the_host_collectors():
    from pathlib import Path

    assert lc.IMAGE.split("@")[1] in (Path(__file__).resolve().parents[2] / "bioaf").read_text()
