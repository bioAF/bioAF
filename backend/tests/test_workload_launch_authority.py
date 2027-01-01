"""Positive launch authority for exported workload logs (review round 2, finding 8; owner disposition: backend
identity only).

Only bioAF's backend launches Jobs in the pipeline namespace: its EKS access entry carries the launcher group, the
admission policy accepts a Job or CronJob there only from that group, and the reconcile verifies the backend's own
identity (a SelfSubjectReview through the bound handle) before anything is written. The collector exports only
head pods labeled with the admission policy binding's UID: a Job created before the binding existed cannot carry
it, only the launcher group can create Jobs and only the Job controller can set a Job's labels on a pod. Without
established authority nothing is written and the reconcile reports it. GKE is unchanged (native collection).
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.compute import kubernetes as k8s_module
from app.adapters.compute import log_collector as lc
from app.adapters.models import ClusterComponentFailure, ClusterComponentState
from tests.test_workload_log_collector import _reconcile
from tests.test_workload_log_collector import cluster as cluster  # noqa: F401  (the shared stateful cluster)

ROOT = Path(__file__).resolve().parents[1]


def _batch_rule() -> str:
    policy = lc.build_log_collector_manifests(
        role_arn="r",
        cluster="c",
        region="us-west-1",
        installation="i",
        group="g",
        pipeline_namespace="ns",
        sa_annotations={},
        launch_authority="epoch",
    )["admission_policy"]
    return " ".join(v["expression"] for v in policy["spec"]["validations"] if "batch" in v["expression"])


def test_only_the_launcher_group_may_create_or_change_a_job_or_cronjob():
    rule = _batch_rule()
    assert f"'{lc.LAUNCHER_GROUP}' in request.userInfo.groups" in rule
    assert "system:serviceaccount" not in rule  # positive authority, not a list of identities refused


def test_only_the_job_controller_may_set_the_launch_authority_label_on_a_pod():
    assert lc.AUTHORITY_LABEL in lc.JOB_LABELS


def test_the_collector_exports_only_pods_carrying_this_bindings_authority():
    manifests = lc.build_log_collector_manifests(
        role_arn="r",
        cluster="c",
        region="us-west-1",
        installation="i",
        group="g",
        pipeline_namespace="ns",
        sa_annotations={},
        launch_authority="0b1c2d3e-binding-uid",
    )
    lua = manifests["config_map"]["data"]["workload.lua"]
    assert 'local AUTHORITY = "0b1c2d3e-binding-uid"' in lua
    assert f'labels["{lc.AUTHORITY_LABEL}"] ~= AUTHORITY' in lua
    conf = manifests["config_map"]["data"]["fluent-bit.conf"]
    assert re.search(r"^\s*Labels\s+On$", conf, re.M)  # the filter must see pod labels to check the authority
    record_fields = re.search(r"return 1, timestamp, \{(.*?)\}", lua, re.S).group(1)
    assert "labels" not in record_fields  # labels decide; they are never exported


def test_the_access_entry_grants_the_launcher_group():
    tf = (ROOT / "terraform/aws/modules/compute/main.tf").read_text()
    entry = re.search(r'resource "aws_eks_access_entry" "app" \{(.*?)\n\}', tf, re.S).group(1)
    assert re.search(r'kubernetes_groups\s*=\s*\["' + re.escape(lc.LAUNCHER_GROUP) + r'"\]', entry)


# --- the reconcile verifies authority first -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_the_launcher_group_nothing_is_written_and_authority_is_reported(cluster):
    cluster.identity_groups = ["system:authenticated", "system:masters"]
    result = await _reconcile(cluster)
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.LAUNCH_AUTHORITY)
    assert cluster.writes() == []
    cluster.provider.ensure_pipeline_namespace.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,failure", [(403, ClusterComponentFailure.DENIED), (500, ClusterComponentFailure.UNAVAILABLE)]
)
async def test_an_identity_that_cannot_be_read_writes_nothing(cluster, status, failure):
    cluster.identity_error = ApiException(status=status)
    result = await _reconcile(cluster)
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, failure)
    assert cluster.writes() == []


@pytest.mark.asyncio
async def test_the_collector_is_rendered_with_the_bindings_uid_and_a_healthy_pass_writes_nothing(cluster):
    await _reconcile(cluster)
    binding = cluster.get("ValidatingAdmissionPolicyBinding", None, lc.POLICY_NAME)
    lua = cluster.get("ConfigMap", lc.NAMESPACE, lc.NAME)["data"]["workload.lua"]
    assert f'local AUTHORITY = "{binding["metadata"]["uid"]}"' in lua
    cluster.status.desired_number_scheduled = cluster.status.updated_number_scheduled = cluster.status.number_ready = 1
    cluster.calls.clear()
    result = await _reconcile(cluster)
    assert cluster.writes() == []
    assert result.state is ClusterComponentState.CURRENT and not result.changed


@pytest.mark.asyncio
async def test_a_foreign_object_stops_the_pass_before_the_policy_is_written(cluster):
    cluster.put("DaemonSet", lc.NAMESPACE, {"metadata": {"name": lc.NAME, "labels": {"team": "ops"}}})
    result = await _reconcile(cluster)
    assert result.failure is ClusterComponentFailure.OWNERSHIP
    assert cluster.writes() == []


# --- launches carry the authority on EKS only -----------------------------------------------------------------


def _binding(uid, labels):
    from kubernetes import client

    return client.V1ValidatingAdmissionPolicyBinding(
        metadata=client.V1ObjectMeta(name=lc.POLICY_NAME, uid=uid, labels=labels),
        spec=client.V1ValidatingAdmissionPolicyBindingSpec(policy_name=lc.POLICY_NAME, validation_actions=["Deny"]),
    )


def _launching(provider, *, binding=None, error=None):
    admission = MagicMock()
    if error is not None:
        admission.read_validating_admission_policy_binding.side_effect = error
    else:
        admission.read_validating_admission_policy_binding.return_value = binding
    return admission


@pytest.mark.asyncio
async def test_an_eks_launch_reads_the_bindings_uid(monkeypatch):
    from app.adapters.compute.kubernetes import KubernetesComputeProvider

    provider = KubernetesComputeProvider.__new__(KubernetesComputeProvider)
    admission = _launching(provider, binding=_binding("binding-uid", lc.LABELS))
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: True)
    monkeypatch.setattr(k8s_module.client, "AdmissionregistrationV1Api", lambda api_client=None: admission)
    provider._gke = SimpleNamespace(get_api_client=lambda: object())
    assert (
        await provider._launch_authority(SimpleNamespace(api_client=object())) == "binding-uid"
    )  # owner-approved (round 3): the launch's handle


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "binding,error",
    [
        (None, ApiException(status=404)),
        (None, ApiException(status=500)),
        (_binding("u", {"team": "ops"}), None),  # not bioAF's binding
    ],
)
async def test_without_bioafs_binding_a_launch_carries_no_authority(monkeypatch, binding, error):
    from app.adapters.compute.kubernetes import KubernetesComputeProvider

    provider = KubernetesComputeProvider.__new__(KubernetesComputeProvider)
    admission = _launching(provider, binding=binding, error=error)
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: True)
    monkeypatch.setattr(k8s_module.client, "AdmissionregistrationV1Api", lambda api_client=None: admission)
    provider._gke = SimpleNamespace(get_api_client=lambda: object())
    assert (
        await provider._launch_authority(SimpleNamespace(api_client=object())) is None
    )  # owner-approved (round 3): the launch's handle


@pytest.mark.asyncio
async def test_a_gke_launch_reads_nothing(monkeypatch):
    from app.adapters.compute.kubernetes import KubernetesComputeProvider

    provider = KubernetesComputeProvider.__new__(KubernetesComputeProvider)
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: False)
    monkeypatch.setattr(k8s_module.client, "AdmissionregistrationV1Api", AsyncMock(side_effect=AssertionError))
    assert (
        await provider._launch_authority(SimpleNamespace(api_client=object())) is None
    )  # owner-approved (round 3): the launch's handle


def test_the_manifest_builder_labels_the_head_pod_with_the_authority():
    from app.adapters.compute.k8s_manifest import ManifestInputs, build_job_manifest
    from app.adapters.job_specs import CustomCommandJobSpec

    spec = CustomCommandJobSpec(run_id=4, pipeline_name="p", container_image="busybox", command=("true",))
    labeled = build_job_manifest(
        spec, ManifestInputs(job_name="j", has_gcs_secret=False, staging_image="", launch_authority="binding-uid")
    )
    assert labeled["spec"]["template"]["metadata"]["labels"][lc.AUTHORITY_LABEL] == "binding-uid"
    plain = build_job_manifest(spec, ManifestInputs(job_name="j", has_gcs_secret=False, staging_image=""))
    assert lc.AUTHORITY_LABEL not in (plain["spec"]["template"]["metadata"].get("labels") or {})


@pytest.mark.asyncio
async def test_a_fresh_install_writes_the_admission_objects_once(cluster):
    """Found in kind: the policy's revision covered the authority, so the second phase re-patched the policy the
    first had just created, and the API server's own status write made that patch a conflict."""
    await _reconcile(cluster)
    admission = [w for w in cluster.writes() if w[1].startswith("ValidatingAdmission")]
    assert admission == [
        ("create", "ValidatingAdmissionPolicy", lc.POLICY_NAME),
        ("create", "ValidatingAdmissionPolicyBinding", lc.POLICY_NAME),
    ]


# --- Review round 2, open item for findings 7 and 8: the policy is enforced before its UID is trusted ------------


@pytest.mark.asyncio
async def test_the_collector_is_configured_only_once_the_policy_is_enforced(cluster, monkeypatch):
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_ENFORCEMENT_SECONDS", 0.05)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_POLL_SECONDS", 0.01)
    cluster.policy_enforced = False
    result = await _reconcile(cluster)
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, ClusterComponentFailure.LAUNCH_AUTHORITY)
    assert {kind for _, kind, _ in cluster.writes()} <= {
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
    }
    probes = [c for c in cluster.calls if c[0] == "dry-run"]
    assert probes and {kind for _, kind, _ in probes} == {"Pod"}
    # Enforced on a later pass: the collector is configured from the binding's UID then.
    cluster.policy_enforced = True
    result = await _reconcile(cluster)
    assert result.state is not ClusterComponentState.FAILED
    assert ("create", "DaemonSet", lc.NAME) in cluster.writes()


@pytest.mark.asyncio
async def test_a_policy_not_enforced_for_jobs_is_not_trusted(cluster, monkeypatch):
    """Review round 3, finding 3: the probe covers what the policy guards for exports: Job launches as well."""
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_ENFORCEMENT_SECONDS", 0.05)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_POLL_SECONDS", 0.01)
    cluster.jobs_enforced = False
    result = await _reconcile(cluster)
    assert result.failure is ClusterComponentFailure.LAUNCH_AUTHORITY
    assert ("create", "DaemonSet", lc.NAME) not in cluster.writes()
    assert {kind for verb, kind, _ in cluster.calls if verb == "dry-run"} == {"Pod", "Job"}


# Review round 4, finding 8: the Job enforcement probe's impersonating client is a private client built by the
# connection (private_client): the same request policy as every other request (one attempt, retries=False, at the
# installed SDK's pool), its impersonation never on the shared client, and it is closed however the probe ends.
@pytest.mark.parametrize("probe", [False, True], ids=["shared-client", "job-probe"])
def test_the_job_probe_uses_the_connections_request_policy(monkeypatch, probe):
    from kubernetes import client
    from kubernetes.client import rest

    from app.adapters.kubernetes.connection import bound_requests

    PoolManager = rest.urllib3.PoolManager  # the SDK's own transport (urllib3 is not a declared dependency)

    calls = []

    def record(pool, method, url, **kwargs):
        calls.append((method, kwargs.get("retries", "default")))
        raise RuntimeError("intercepted")

    monkeypatch.setattr(PoolManager, "request", record)
    api = bound_requests(client.ApiClient(client.Configuration(host="https://fixture.invalid")))
    jobs = k8s_module._job_probe_client(SimpleNamespace(api_client=api), "fixture") if probe else client.BatchV1Api(api)
    try:
        with pytest.raises(RuntimeError, match="intercepted"):
            jobs.create_namespaced_job("bioaf-pipelines", {}, dry_run="All", _request_timeout=(10, 30))
    finally:
        if probe:
            jobs.api_client.close()
        api.close()
    assert calls == [("POST", False)]
    assert "Impersonate-User" not in api.default_headers


def test_the_enforcement_probe_is_bounded_and_always_closes_its_client(monkeypatch):
    closed = []

    class Jobs:
        api_client = SimpleNamespace(close=lambda: closed.append(True))

        def create_namespaced_job(self, *args, **kwargs):
            return None  # accepted: enforcement is not (yet) in effect

    core = MagicMock()
    core.create_namespaced_pod.side_effect = ApiException(status=403, reason=lc.POLICY_NAME)
    monkeypatch.setattr(k8s_module, "_job_probe_client", lambda handle, user: Jobs())
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_ENFORCEMENT_SECONDS", 0.05)
    monkeypatch.setattr(k8s_module, "LOG_COLLECTOR_POLL_SECONDS", 0.01)
    assert k8s_module._policy_enforced(SimpleNamespace(core=core), "bioaf-pipelines") is False
    assert closed == [True]
    core.create_namespaced_pod.side_effect = RuntimeError("transport")
    with pytest.raises(RuntimeError):
        k8s_module._policy_enforced(SimpleNamespace(core=core), "bioaf-pipelines")
    assert closed == [True, True]


def test_the_job_probe_keeps_the_authorization_and_replaces_any_inherited_impersonation():
    from kubernetes import client

    shared = client.ApiClient(client.Configuration(host="https://fixture.invalid"))
    shared.set_default_header("authorization", "Bearer fixture")
    shared.set_default_header("Impersonate-User", "backend")
    shared.set_default_header("Impersonate-Group", lc.LAUNCHER_GROUP)
    jobs = k8s_module._job_probe_client(SimpleNamespace(api_client=shared), "runner")
    try:
        headers = jobs.api_client.default_headers
        assert headers["authorization"] == "Bearer fixture"
        assert headers["Impersonate-User"] == "runner"
        assert not [h for h in headers if h.lower() == "impersonate-group"]
        assert shared.default_headers["Impersonate-Group"] == lc.LAUNCHER_GROUP  # the shared client is unchanged
    finally:
        jobs.api_client.close()
        shared.close()
