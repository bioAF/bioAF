"""A launch is bound to one verified cluster from its first read to its Job (review round 2, open items for findings
3 and 8).

The real ``_k8s_submit_job`` runs against two stateful cluster doubles behind one connection double that behaves
like ``GkeConnection.acquire``: a handle names its instance and configuration, and an acquisition against an
expected instance refuses another one. The connection moves to cluster B while the launch reads its launch
authority on A: nothing is written to either cluster. Without the move, the Job reaches A with A's evidence.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.adapters.compute import kubernetes as k8s_module
from app.adapters.compute import log_collector as lc
from app.adapters.compute.kubernetes import KubernetesComputeProvider, PipelineRunnerIdentityError
from app.adapters.job_specs import CustomCommandJobSpec
from app.adapters.kubernetes.connection import ClusterHandle, ClusterTargetMismatch
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.settings_contract import ComputeMode
from tests.support.kube_objects import Api, KubeObjects

pytestmark = pytest.mark.asyncio

RUNNER = "arn:aws:iam::{account}:role/bioaf/bioaf-{name}-runner-pipeline"


def _cluster(instance: str, account: str, name: str) -> SimpleNamespace:
    store = KubeObjects()
    cfg = {
        "aws_account_id": account,
        "aws_region": "us-west-1",
        "gke_cluster_name": name,
        "gke_cluster_endpoint": instance,
        "pipeline_runner_role_arn": RUNNER.format(account=account, name=name),
    }
    meta = {"labels": dict(lc.LABELS)}
    store.put(
        "ValidatingAdmissionPolicyBinding",
        None,
        {
            "metadata": {"name": lc.POLICY_NAME, "uid": f"binding-of-{name}", **meta},
            "spec": {"policyName": lc.POLICY_NAME, "validationActions": ["Deny"]},
        },
    )
    store.put(
        "ServiceAccount",
        "bioaf-pipelines",
        {
            "metadata": {
                "name": "bioaf-pipeline-runner",
                "annotations": {"eks.amazonaws.com/role-arn": cfg["pipeline_runner_role_arn"]},
            }
        },
    )
    return SimpleNamespace(
        instance=instance, store=store, api=Api(store), cfg=cfg, api_client=SimpleNamespace(store=store)
    )


class _Connection:
    """GkeConnection.acquire's contract over the current cluster: one instance and its configuration per handle."""

    def __init__(self, current):
        self.current = current

    def client_instance(self):
        return self.current.instance

    async def acquire(self, expected, *, refresh=True, core=None, apps=None, rbac=None, batch=None, api=None):
        c = self.current
        if expected and c.instance != expected:
            raise ClusterTargetMismatch("the client is not on the cluster instance this operation is bound to")
        return ClusterHandle(
            instance=c.instance,
            core=c.api if core else None,
            apps=c.api if apps else None,
            rbac=c.api if rbac else None,
            batch=c.api if batch else None,
            api_client=c.api_client if api else None,
            config=dict(c.cfg),
        )


@pytest.fixture
def launch(monkeypatch, mode_adapter_factory):
    a = _cluster("https://a", "111111111111", "a")
    b = _cluster("https://b", "222222222222", "b")
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._pod_identity_provider = EksIrsaPodIdentityProvider()
    provider._namespace_ready = True
    provider._cluster_config = dict(a.cfg)
    connection = _Connection(a)
    provider._ensure_cluster_config_fresh = AsyncMock()
    provider._ensure_autoscaler_if_aws = AsyncMock()
    monkeypatch.setattr(provider._gke, "acquire", connection.acquire)
    monkeypatch.setattr(provider._gke, "client_instance", connection.client_instance)
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: True)
    swap = {"on_binding_read": False}

    def admission(api_client=None):
        store_api = Api(api_client.store)

        class Admission:
            def read_validating_admission_policy_binding(self, name, **kw):
                found = store_api.read_validating_admission_policy_binding(name)
                if swap["on_binding_read"]:
                    connection.current = b  # a refresh lands while the launch reads its evidence
                return found

        return Admission()

    monkeypatch.setattr(k8s_module.client, "AdmissionregistrationV1Api", admission)

    async def k8s_call(fn, *args, **kwargs):
        kwargs.pop("_request_timeout", None)
        return fn(*args, **kwargs)

    monkeypatch.setattr(k8s_module, "k8s_call", k8s_call)
    return SimpleNamespace(provider=provider, a=a, b=b, swap=swap)


def _spec() -> CustomCommandJobSpec:
    return CustomCommandJobSpec(run_id=5, pipeline_name="p", container_image="busybox", command=("true",))


async def test_a_refresh_during_the_launch_writes_nothing_to_either_cluster(launch):
    launch.swap["on_binding_read"] = True
    with pytest.raises(PipelineRunnerIdentityError):
        await launch.provider._k8s_submit_job(_spec())
    assert launch.b.store.writes() == []
    assert [w for w in launch.a.store.writes() if w[1] == "Job"] == []


async def test_without_a_refresh_the_job_reaches_its_cluster_with_that_clusters_evidence(launch):
    result = await launch.provider._k8s_submit_job(_spec())
    jobs = [k for k in launch.a.store.objects if k[0] == "Job"]
    assert len(jobs) == 1 and launch.b.store.writes() == []
    job = launch.a.store.get(*jobs[0])
    assert job["spec"]["template"]["metadata"]["labels"][lc.AUTHORITY_LABEL] == "binding-of-a"
    assert result["job_id"] == jobs[0][2]


async def test_a_binding_narrowed_to_some_resources_is_no_launch_authority(launch):
    stored = launch.a.store.get("ValidatingAdmissionPolicyBinding", None, lc.POLICY_NAME)
    stored["spec"]["matchResources"] = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "elsewhere"}}
    }
    await launch.provider._k8s_submit_job(_spec())
    [key] = [k for k in launch.a.store.objects if k[0] == "Job"]
    labels = launch.a.store.get(*key)["spec"]["template"]["metadata"].get("labels") or {}
    assert lc.AUTHORITY_LABEL not in labels


# --- Review round 3, finding 2: credentials are staged only on the launch's cluster ----------------------------

from dataclasses import replace  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

from kubernetes import client as k8s_client  # noqa: E402


@pytest.mark.parametrize("eks", [True, False], ids=["ssh", "gcs"])
@pytest.mark.parametrize("swap", [False, True], ids=["stable", "refresh"])
async def test_credentials_stay_on_the_launch_cluster(launch, monkeypatch, eks, swap):
    """The reviewer's probe: the connection moves to B after the runner check; no Secret may be read or written
    on B, and on a stable connection the Secret is staged once on A."""
    p = launch.provider
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: eks)
    connection = p._gke.acquire.__self__
    clients = {name: MagicMock() for name in ("a", "b")}
    for name, target in (("a", launch.a), ("b", launch.b)):
        core = clients[name]
        core.read_namespaced_secret.side_effect = k8s_client.ApiException(status=404)
        target.api.read_namespaced_secret = core.read_namespaced_secret
        target.api.create_namespaced_secret = core.create_namespaced_secret
    monkeypatch.setattr(p, "_get_k8s_core_client", lambda: clients[connection.current.cfg["gke_cluster_name"]])

    async def after_runner_check(**kwargs):
        if swap:
            connection.current = launch.b

    p._ensure_autoscaler_if_aws = after_runner_check
    p._read_gcp_credentials = AsyncMock(return_value=("service_account_key", "synthetic marker"))
    spec = replace(_spec(), ssh_private_key="synthetic marker" if eks else None)
    if swap:
        with pytest.raises((PipelineRunnerIdentityError, ClusterTargetMismatch)):
            await p._k8s_submit_job(spec)
        assert not launch.b.store.writes()
        assert not [w for w in launch.a.store.writes() if w[1] == "Job"]
    else:
        await p._k8s_submit_job(spec)
        assert clients["a"].create_namespaced_secret.call_count == 1
    assert clients["b"].create_namespaced_secret.call_count == 0
    assert clients["b"].read_namespaced_secret.call_count == 0
