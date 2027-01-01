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
from app.adapters.kubernetes.connection import ClusterHandle, ClusterTargetMismatch, GkeConnection
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.settings_contract import ComputeMode
from tests.support.kube_objects import Api, KubeObjects

pytestmark = pytest.mark.asyncio

RUNNER = "arn:aws:iam::{account}:role/bioaf/bioaf-{name}-runner-pipeline"


def _cluster(endpoint: str, account: str, name: str) -> SimpleNamespace:
    store = KubeObjects()
    cfg = {
        "aws_account_id": account,
        "aws_region": "us-west-1",
        "gke_cluster_name": name,
        "gke_cluster_endpoint": endpoint,
        # Owner-approved change (review round 4, finding 4): the instance is the connection's identity of the
        # endpoint and CA, as GkeConnection.acquire reports it.
        "gke_cluster_ca_cert": f"ca-{name}",
        "pipeline_runner_role_arn": RUNNER.format(account=account, name=name),
    }
    instance = GkeConnection.instance_of(endpoint, cfg["gke_cluster_ca_cert"])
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


# Review round 4, finding 5: every Nextflow destination (report, trace, work directory, results) comes from the
# launch's own configuration and one storage adapter. Only the buckets change in provider state after the launch
# acquired cluster A (its connection stays valid); the Job still names A's buckets, on both clouds.
@pytest.mark.parametrize("on_eks", [True, False], ids=["eks", "gke"])
@pytest.mark.parametrize("changed", [False, True], ids=["stable", "refresh"])
async def test_nextflow_destinations_come_from_the_launch_configuration(launch, monkeypatch, on_eks, changed):
    import json

    from app.adapters import registry
    from app.adapters.job_specs import NextflowJobSpec

    p = launch.provider
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: on_eks)
    if not on_eks:
        launch.a.cfg.pop("pipeline_runner_role_arn", None)
        launch.a.cfg["gcp_project_id"] = "fixture"
        p._read_gcp_credentials = AsyncMock(return_value=("adc", None))
    launch.a.cfg.update(raw_bucket_name="bioaf-raw-a", results_bucket_name="bioaf-results-a")
    p._cluster_config = dict(launch.a.cfg)
    storage = MagicMock()
    scheme = "s3" if on_eks else "gs"
    storage.build_uri.side_effect = lambda bucket, key: f"{scheme}://{bucket}/{key}"
    storage.nextflow_scratch_directives.side_effect = lambda work_dir: [f"workDir = '{work_dir}'"]
    lookups = []

    def lookup():
        lookups.append(1)
        return storage

    monkeypatch.setattr(registry, "get_storage_adapter", lookup)

    async def update_settings(**kwargs):
        if changed:
            p._cluster_config = dict(launch.a.cfg, raw_bucket_name="bioaf-raw-b", results_bucket_name="bioaf-results-b")

    p._ensure_autoscaler_if_aws = update_settings
    spec = NextflowJobSpec(
        run_id=42,
        experiment_id=3,
        pipeline_key="fixture",
        pipeline_source="example/fixture",
        pipeline_version="1",
        parameters={},
        sample_sheet="sample\nexample\n",
    )
    await p._k8s_submit_job(spec)
    [key] = [k for k in launch.a.store.objects if k[0] == "Job"]
    body = json.dumps(launch.a.store.get(*key))
    assert f"{scheme}://bioaf-raw-a/" in body and f"{scheme}://bioaf-results-a/" in body
    assert "bioaf-raw-b" not in body and "bioaf-results-b" not in body
    assert len(lookups) == 1  # one storage adapter for the whole launch


# Review round 4, finding 6: the launch's first-use autoscaler repair reads the cluster version through the launch's
# own API client (acquired with the rest of its clients), so without an image override it repairs, and a second
# launch is a no-op. The installed SDK's VersionApi runs; only its network call is replaced.
@pytest.mark.parametrize("path", ["launch", "launch_with_image"])
async def test_the_launch_repair_reads_the_version_through_the_launch_client(launch, monkeypatch, path):
    p = launch.provider
    del p._ensure_autoscaler_if_aws  # the real repair, shadowed by the fixture
    launch.a.cfg["cluster_autoscaler_role_arn"] = "arn:aws:iam::111111111111:role/bioaf/bioaf-a-cluster-autoscaler"
    if path == "launch_with_image":
        launch.a.cfg["cluster_autoscaler_image"] = "fixture.invalid/ca:1.36"
    p._cluster_config = dict(launch.a.cfg)
    versions = []

    def version(api, **kwargs):
        versions.append(api.api_client)
        return MagicMock(git_version="v1.36.2-eks-0000000")

    monkeypatch.setattr(k8s_client.VersionApi, "get_code", version)
    assert (await p._k8s_submit_job(_spec()))["status"] == "queued"
    assert versions == ([] if path == "launch_with_image" else [launch.a.api_client])
    assert any(kind == "Deployment" for _, kind, _ in launch.a.store.writes())
    launch.a.store.calls.clear()
    assert (await p._k8s_submit_job(replace(_spec(), run_id=6)))["status"] == "queued"
    assert not [w for w in launch.a.store.writes() if w[1] != "Job"]  # the repair is current: nothing else written


# --- Review round 6, finding 1: the normal GKE launch, through the real connection cache ------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("key_mode", [False, True], ids=["vm-default", "service-account-key"])
async def test_an_unchanged_gke_cluster_launches_through_the_real_connection_lifecycle(monkeypatch, key_mode):
    """The credential read refreshes the settings, which clears the connection's cached client. An empty cache is
    not a change of cluster: the final check rebuilds it on the launch's instance and the Job is submitted, in the
    default credential mode as in key mode. Only the database, token and SDK calls are doubles."""
    from app.adapters.cluster_auth.gcp import GkeClusterAuthProvider
    from app.platform.platform_config_service import PlatformConfigService

    provider = KubernetesComputeProvider(session_factory=MagicMock(), mode=ComputeMode.KUBERNETES)
    provider._gke._cluster_auth_provider = GkeClusterAuthProvider()
    provider._namespace_ready = True
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: False)
    stored = dict(
        gke_cluster_endpoint="https://fixture.invalid",
        gke_cluster_ca_cert="ca-a",
        gke_cluster_name="head",
        gcp_project_id="project-a",
        gcp_credential_source="service_account_key" if key_mode else "vm_default",
        gcp_service_account_key="synthetic" if key_mode else "",
    )
    jobs = []

    async def rows(session, keys):
        return {k: v for k, v in stored.items() if k in keys}

    def build():
        return k8s_client.ApiClient(k8s_client.Configuration(host=stored["gke_cluster_endpoint"]))

    def create(api, **_kwargs):
        jobs.append(api.api_client.configuration.host)
        return SimpleNamespace(metadata=SimpleNamespace(uid="job-uid"))

    def missing(*_args, **_kwargs):
        raise k8s_client.ApiException(status=404)

    monkeypatch.setattr(PlatformConfigService, "get_many", rows)
    monkeypatch.setattr("kubernetes.config.load_incluster_config", MagicMock(side_effect=RuntimeError("outside")))
    monkeypatch.setattr(provider._gke, "build_out_of_cluster_client", build)
    monkeypatch.setattr(k8s_client.BatchV1Api, "create_namespaced_job", create)
    monkeypatch.setattr(k8s_client.CoreV1Api, "read_namespaced_secret", missing)
    monkeypatch.setattr(k8s_client.CoreV1Api, "create_namespaced_secret", lambda *a, **kw: None)
    result = await provider._k8s_submit_job(_spec())
    assert result["status"] == "queued" and jobs == [stored["gke_cluster_endpoint"]]


# --- Review round 7, finding 1: no launch effect without a verified cluster instance ----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["gke", "eks"])
@pytest.mark.parametrize("initial", ["unknown-client", "missing-ca", "verified"])
async def test_a_launch_without_a_verified_instance_never_reaches_another_cluster(
    launch, monkeypatch, backend, initial
):
    """The connection's cached client is for cluster A, with no recognizable identity (an unknown fingerprint or no
    CA) or a verified one; the connection then moves to cluster B during the launch. Through the real connection
    acquisition, nothing is written to B and no Job reaches A unless A was verified and is still the target."""
    from app.adapters.cluster_auth.aws import EksClusterAuthProvider
    from app.adapters.cluster_auth.gcp import GkeClusterAuthProvider

    provider = launch.provider
    monkeypatch.setattr(k8s_module, "_on_eks", lambda: backend == "eks")
    monkeypatch.delattr(provider._gke, "acquire")
    monkeypatch.delattr(provider._gke, "client_instance")
    provider._gke._cluster_auth_provider = GkeClusterAuthProvider() if backend == "gke" else EksClusterAuthProvider()
    if initial == "missing-ca":
        launch.a.cfg.pop("gke_cluster_ca_cert")
    if backend == "gke":
        launch.a.cfg.pop("pipeline_runner_role_arn", None)
        launch.a.cfg.update(gcp_project_id="project-a", gcp_credential_source="vm_default")
    for target in (launch.a, launch.b):
        target.api_client.facade = target.api
        target.api.read_namespaced_secret = MagicMock(side_effect=k8s_client.ApiException(status=404))
        target.api.create_namespaced_secret = MagicMock()

    def connect(target, unknown=False):
        provider._cluster_config = dict(target.cfg)
        provider._gke._entry = target.api_client, (("", "") if unknown else provider._gke._cluster_fingerprint())

    connect(launch.a, unknown=initial == "unknown-client")
    provider._get_k8s_core_client = provider._get_k8s_batch_client = lambda: provider._gke.get_api_client().facade

    async def moved(**_kwargs):
        connect(launch.b)

    provider._ensure_autoscaler_if_aws = moved
    with pytest.raises((ClusterTargetMismatch, PipelineRunnerIdentityError)):
        await provider._k8s_submit_job(replace(_spec(), ssh_private_key="synthetic"))
    assert launch.b.api.create_namespaced_secret.call_count == 0
    assert [w for w in launch.a.store.writes() if w[1] == "Job"] == []
    if initial != "verified":
        # Refused before any launch effect: no Secret on A either.
        assert launch.a.api.create_namespaced_secret.call_count == 0
