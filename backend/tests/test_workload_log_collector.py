"""The EKS workload log collector's reconciliation, against an in-memory Kubernetes API double.

The double (``tests/support/kube_objects.py``, shared with the autoscaler's tests) stores what the adapter creates
and patches as the API would (by name, with resource versions and merge patches) and reports a DaemonSet status
the test sets. Owner-approved change (review round 1, finding 10): it replaced this file's own double, which
recorded the latest body without resource versions, so drift, replacement and readback could not be modelled. It proves which objects are read, created, patched or left alone, and how ownership,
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
from tests.support.bound_cluster import bind, with_identity
from tests.support.kube_objects import Api, KubeObjects

ROLE = "arn:aws:iam::123456789012:role/bioaf/bioaf-x-workload-log-collector"
# Owner-approved change (review round 6, finding 5): the cluster is named by a verifiable endpoint and CA.
CFG = with_identity(
    {
        "workload_log_collector_role_arn": ROLE,
        "pipeline_runner_role_arn": "arn:aws:iam::123456789012:role/bioaf/bioaf-x-runner-pipeline",
        "aws_account_id": "123456789012",
        "aws_region": "us-west-1",
        "gke_cluster_name": "bioaf-x",
    }
)


def _foreign(name: str, labels: dict) -> SimpleNamespace:
    """A DaemonSet as ``list_daemon_set_for_all_namespaces`` lists it (attribute access only)."""
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels=labels, annotations=None),
        spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(volumes=[]))),
    )


@pytest.fixture
def cluster(monkeypatch, mode_adapter_factory):
    state = KubeObjects()
    core = rbac = apps = admission = Api(state)
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._pod_identity_provider = EksIrsaPodIdentityProvider()
    provider._cluster_config = dict(CFG)
    provider.ensure_pipeline_namespace = AsyncMock()
    handle = SimpleNamespace(core=core, rbac=rbac, apps=apps, api_client=object())
    provider._acquire = AsyncMock(return_value=handle)
    state.handle = bind(provider, handle, CFG)
    monkeypatch.setattr(k8s_module.client, "AdmissionregistrationV1Api", lambda api_client=None: admission)
    # Owner-approved change (review round 2, finding 8): the reconcile reads its own identity first.
    monkeypatch.setattr(k8s_module.client, "AuthenticationV1Api", lambda api_client=None: admission)
    # Owner-approved change (review round 3, finding 3): the Job enforcement probe, as a non-launcher.
    monkeypatch.setattr(k8s_module, "_job_probe_client", lambda handle, user: admission)
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: True)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_ROLLOUT_SECONDS", 0.2)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_POLL_SECONDS", 0.01)

    async def k8s_call(fn, **kwargs):
        return fn(kwargs["name"], kwargs.get("namespace"))

    monkeypatch.setattr(k8s_module, "k8s_call", k8s_call)
    state.provider = provider
    return state


async def _reconcile(cluster, cfg=None):
    # Owner-approved change (review round 2, finding 3): every component pass is bound to one verified target.
    cfg = dict(cfg or CFG)
    # Owner-approved change (review round 6, finding 5): the handle is acquired on the pass's configuration, as the
    # connection acquires it after a settings read (a realistic handle, not an unbound one).
    bind(cluster.provider, cluster.handle, cfg)
    target = k8s_module._BoundTarget(cluster.provider, cfg)
    return await cluster.provider._reconcile_workload_log_collector(cfg, target=target)


@pytest.mark.asyncio
async def test_a_fresh_cluster_gets_every_object_then_waits_for_its_first_eligible_node(cluster):
    result = await _reconcile(cluster)
    assert (result.state, result.changed) == (ClusterComponentState.AWAITING_NODES, True)
    created = [kind for verb, kind, _ in cluster.writes() if verb == "create"]
    # Owner-approved change (review round 2, finding 8): the admission policy and its binding come first, since
    # the binding's UID is the launch authority the collector's configuration is built from.
    assert created == [
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
        "Namespace",
        "ServiceAccount",
        "Role",
        "RoleBinding",
        "ConfigMap",
        "DaemonSet",
    ]
    sa = cluster.get("ServiceAccount", lc.NAMESPACE, lc.SERVICE_ACCOUNT)
    assert sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] == ROLE
    config = cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)["data"]
    assert "log_group_name    /bioaf/123456789012-us-west-1/workload" in config["fluent-bit.conf"]
    assert "auto_create_group false" in config["fluent-bit.conf"]
    assert (
        "Merge_Log         Off" in config["fluent-bit.conf"] and "K8S-Logging.Parser  Off" in config["fluent-bit.conf"]
    )
    assert 'local CLUSTER = "bioaf-x"' in config["workload.lua"]
    ds = cluster.get("DaemonSet", lc.NAMESPACE, lc.NAME)["spec"]["template"]["spec"]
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
    cluster.put(kind, key[0], {"metadata": {"name": key[1], "labels": {"team": "ops"}}})
    result = await _reconcile(cluster)
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.OWNERSHIP)
    assert cluster.writes() == []


@pytest.mark.asyncio
async def test_another_collector_already_reading_container_logs_stops_the_pass_unchanged(cluster):
    foreign = _foreign("fluent-bit", {"k8s-app": "fluent-bit"})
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
        launch_authority="binding-uid",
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
        launch_authority="binding-uid",
    )
    spec = manifests["admission_policy"]["spec"]
    rules = {(tuple(r["apiGroups"]), tuple(r["resources"])): r for r in spec["matchConstraints"]["resourceRules"]}
    batch = rules[(("batch",), ("jobs", "cronjobs"))]
    assert batch["operations"] == ["CREATE", "UPDATE"] and batch["apiVersions"] == ["v1"]
    assert rules[(("",), ("pods",))]["operations"] == ["CREATE", "UPDATE"]
    # Owner-approved change (review round 2, finding 8): positive authority. Only the launcher group bioAF's access
    # entry grants may create or change a Job or CronJob there, so every other identity (the namespace's service
    # accounts included) is refused.
    launch = [v for v in spec["validations"] if "userInfo.groups" in v["expression"]]
    assert len(launch) == 1
    assert f"'{lc.LAUNCHER_GROUP}' in request.userInfo.groups" in launch[0]["expression"]
    assert "request.kind.group != 'batch'" in launch[0]["expression"]
    # The pod rules apply to pods only, so a bioAF Job (whose template names the pipeline container) is admitted.
    for v in spec["validations"]:
        if v is not launch[0]:
            assert v["expression"].startswith("request.kind.kind != 'Pod' || ")


def test_the_collector_image_and_output_settings_are_the_host_collectors():
    """Owner-approved change (review round 3, finding 7): both collectors read one definition."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "policy", Path(__file__).resolve().parents[2] / "installer/host_log_policy.py"
    )
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    assert lc.IMAGE == policy.COLLECTOR_IMAGE
    assert (lc.OUTPUT_RETRY_LIMIT, lc.OUTPUT_WORKERS) == (
        policy.COLLECTOR_OUTPUT["retry_limit"],
        policy.COLLECTOR_OUTPUT["workers"],
    )


# Review round 4, finding 7: one head identity. The corpus shared with the kind fixture (the pinned collector runs it
# there) agrees with the one rule (head_pod): only a head container's record with a nonempty pod name and UID and a
# single controlling Job with a nonempty name and UID, in the namespace and under this binding, may be exported.
def _identity_corpus():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "tests/integration/kubernetes/workload_identity.py"
    spec = importlib.util.spec_from_file_location("workload_identity", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_identity_corpus_follows_the_one_head_pod_rule():
    from app.adapters.compute.head_pod import HEAD_CONTAINER, controlling_job

    corpus = _identity_corpus()
    for name, (m, exported) in corpus.cases().items():
        rule = (
            m.get("namespace_name") == corpus.NAMESPACE
            and m.get("container_name") == HEAD_CONTAINER
            and (m.get("labels") or {}).get(lc.AUTHORITY_LABEL) == corpus.AUTHORITY
            and controlling_job(m.get("ownerReferences")) is not None
            and bool(m.get("pod_name"))
            and bool(m.get("pod_id"))
        )
        assert rule is exported, name


def test_every_head_container_reference_is_the_one_definition():
    from pathlib import Path

    from app.adapters.compute import head_pod, retained_logs
    from app.adapters.compute.k8s_manifest import ManifestInputs, build_job_manifest
    from app.adapters.job_specs import CustomCommandJobSpec
    from app.adapters.kubernetes import exec_access

    assert lc.HEAD_CONTAINER is head_pod.HEAD_CONTAINER
    assert exec_access.PIPELINE_CONTAINER is head_pod.HEAD_CONTAINER
    assert retained_logs.RetainedLogScope.__dataclass_fields__["container"].default is head_pod.HEAD_CONTAINER
    spec = CustomCommandJobSpec(run_id=1, pipeline_name="p", container_image="busybox", command=("true",))
    manifest = build_job_manifest(spec, ManifestInputs(job_name="j", has_gcs_secret=False, staging_image=""))
    assert [c["name"] for c in manifest["spec"]["template"]["spec"]["containers"]] == [head_pod.HEAD_CONTAINER]
    root = Path(__file__).resolve().parents[1] / "app"
    literal = [
        str(f.relative_to(root))
        for f in root.rglob("*.py")
        if f.name != "head_pod.py" and 'container="pipeline"' in f.read_text()
    ]
    assert literal == []


@pytest.mark.skipif(
    __import__("os").environ.get("BIOAF_PINNED_COLLECTOR") != "1",
    reason="runs the cached, digest-pinned collector in Docker with networking disabled",
)
def test_the_pinned_collector_exports_only_an_unambiguous_head_identity():
    result = _identity_corpus().check(lc.IMAGE)
    assert result["ok"], result
