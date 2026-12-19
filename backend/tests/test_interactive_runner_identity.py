"""Which cloud identity a notebook or cellxgene pod runs as.

On EKS a pod whose service account lacks its IRSA role falls back to the node's instance role, so the
runner binding is confirmed before anything is created, as compute already does (step 08): the
account is created when a pre-existing namespace lacks it, a stale binding is corrected, and a missing,
conflicting, unreadable or uncorrectable binding fails the launch through its existing error path
with nothing created. GKE keeps its current behavior (annotation patched, a failure logged).
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_workload
from app.adapters.kubernetes.service_account import ServiceAccountBindingError
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.adapters.pod_identity.gcp import GkePodIdentityProvider
from app.settings_contract import ComputeMode

ROLE = "arn:aws:iam::123456789012:role/bioaf-notebook-runner"
OTHER = "arn:aws:iam::123456789012:role/bioaf-somebody-else"
IRSA = "eks.amazonaws.com/role-arn"
WI = "iam.gke.io/gcp-service-account"


def _backend(cluster_backend: str):
    def backend_for(seam: str) -> str:
        if seam == "cluster_auth":
            return cluster_backend
        from app.platform.cloud_provider import POLICY

        return POLICY["aws" if cluster_backend == "eks" else "gcp"][seam]

    return backend_for


class FakeCore:
    """A namespace's service accounts plus every create call, with optional denials."""

    def __init__(self, *, namespace_exists=True, accounts=None, deny_patch=False, deny_read=False):
        self.namespace_exists = namespace_exists
        self.accounts: dict[str, dict] = dict(accounts or {})
        self.deny_patch = deny_patch
        self.deny_read = deny_read
        self.created: list[str] = []
        self.secrets: dict[str, object] = {}

    def read_namespace(self, name):
        if not self.namespace_exists:
            raise ApiException(status=404)
        return SimpleNamespace(metadata=SimpleNamespace(name=name))

    def create_namespace(self, body):
        self.namespace_exists = True
        self.created.append("namespace")

    def read_namespaced_service_account(self, name, namespace):
        if self.deny_read:
            raise ApiException(status=403)
        if name not in self.accounts:
            raise ApiException(status=404)
        return SimpleNamespace(metadata=SimpleNamespace(annotations=dict(self.accounts[name])))

    def create_namespaced_service_account(self, namespace, body):
        name = body.metadata.name
        self.accounts[name] = dict(body.metadata.annotations or {})
        self.created.append(f"serviceaccount/{name}")

    def patch_namespaced_service_account(self, name, namespace, body):
        if self.deny_patch:
            raise ApiException(status=403)
        self.accounts[name].update(body["metadata"]["annotations"])

    def read_namespaced_secret(self, name, namespace):
        if name not in self.secrets:
            raise ApiException(status=404)
        return self.secrets[name]

    def create_namespaced_secret(self, namespace, body):
        name = body["metadata"]["name"] if isinstance(body, dict) else body.metadata.name
        self.secrets[name] = body
        self.created.append(f"secret/{name}")

    def replace_namespaced_secret(self, name, namespace, body):
        self.secrets[name] = body

    def create_namespaced_pod(self, namespace, body):
        self.created.append("pod")
        return SimpleNamespace(metadata=SimpleNamespace(uid="pod-uid", name=body["metadata"]["name"]))

    def create_namespaced_service(self, namespace, body):
        self.created.append("service")
        return SimpleNamespace(metadata=SimpleNamespace(uid="svc-uid"))

    def __getattr__(self, name):  # any other call the launch makes
        return MagicMock(name=name)


def _workloads(core: FakeCore) -> list[str]:
    return [c for c in core.created if c in ("pod", "service") or c.startswith("secret/bioaf-notebook")]


def _notebook(mode_adapter_factory, cluster_backend: str, config: dict | None = None):
    provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    provider._api_client = MagicMock()
    provider._client_created_at = time.monotonic()
    provider._namespace_ready = False
    provider._cluster_config = dict(config or {})
    provider._pod_identity_provider = (
        EksIrsaPodIdentityProvider() if cluster_backend == "eks" else GkePodIdentityProvider()
    )
    provider._poll_session_ready = AsyncMock()
    return provider


def _spec(identity: str | None) -> dict:
    spec = {"session_type": "jupyter", "session_id": 42, "user_id": 7, "organization_id": 1, "cpu_cores": 1}
    spec["memory_gb"] = 2
    if identity is not None:
        spec["notebook_runner_sa_email"] = identity
    return spec


async def _launch(provider, core: FakeCore, cluster_backend: str, spec: dict):
    # The shared runner setting is part of the cluster configuration the launch loads (never the request).
    runner = spec.pop("notebook_runner_sa_email", None)
    if runner is not None:
        provider._cluster_config = {**(provider._cluster_config or {}), "notebook_runner_sa_email": runner}
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)),
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
        patch.object(provider, "_get_api_client_async", AsyncMock()),
    ):
        return await provider._k8s_launch_session(spec)


# -- notebooks ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eks_notebook_creates_the_missing_runner_account_in_an_existing_namespace(mode_adapter_factory):
    core = FakeCore(namespace_exists=True, accounts={})
    provider = _notebook(mode_adapter_factory, "eks")
    await _launch(provider, core, "eks", _spec(ROLE))
    assert core.accounts["bioaf-notebook-runner"][IRSA] == ROLE
    assert "pod" in core.created


@pytest.mark.asyncio
async def test_eks_notebook_corrects_a_stale_binding_before_launch(mode_adapter_factory):
    core = FakeCore(accounts={"bioaf-notebook-runner": {IRSA: OTHER}})
    provider = _notebook(mode_adapter_factory, "eks")
    await _launch(provider, core, "eks", _spec(ROLE))
    assert core.accounts["bioaf-notebook-runner"][IRSA] == ROLE
    assert "pod" in core.created


@pytest.mark.parametrize(
    "core_kwargs",
    [
        {"accounts": {"bioaf-notebook-runner": {IRSA: OTHER}}, "deny_patch": True},
        {"accounts": {"bioaf-notebook-runner": {}}, "deny_read": True},
    ],
    ids=["patch denied", "account unreadable"],
)
@pytest.mark.asyncio
async def test_eks_notebook_with_an_unconfirmed_binding_creates_nothing(mode_adapter_factory, core_kwargs):
    core = FakeCore(**core_kwargs)
    provider = _notebook(mode_adapter_factory, "eks")
    with pytest.raises(ServiceAccountBindingError):
        await _launch(provider, core, "eks", _spec(ROLE))
    assert _workloads(core) == []


@pytest.mark.asyncio
async def test_eks_notebook_without_a_runner_role_creates_nothing(mode_adapter_factory):
    core = FakeCore(accounts={"bioaf-notebook-runner": {}})
    provider = _notebook(mode_adapter_factory, "eks")
    with pytest.raises(ServiceAccountBindingError):
        await _launch(provider, core, "eks", _spec(None))
    assert _workloads(core) == []


@pytest.mark.asyncio
async def test_eks_notebook_refuses_conflicting_role_records(mode_adapter_factory):
    """AWS records the role in ``notebook_runner_sa_email`` and its ``notebook_runner_role_arn`` mirror;
    both are kept, and a disagreement is never resolved by picking one."""
    core = FakeCore(accounts={"bioaf-notebook-runner": {IRSA: ROLE}})
    provider = _notebook(mode_adapter_factory, "eks", {"notebook_runner_role_arn": OTHER})
    with pytest.raises(ServiceAccountBindingError):
        await _launch(provider, core, "eks", _spec(ROLE))
    assert _workloads(core) == []


@pytest.mark.asyncio
async def test_eks_notebook_uses_the_mirror_when_only_it_is_recorded(mode_adapter_factory):
    core = FakeCore(accounts={"bioaf-notebook-runner": {}})
    provider = _notebook(mode_adapter_factory, "eks", {"notebook_runner_role_arn": ROLE})
    await _launch(provider, core, "eks", _spec(None))
    assert core.accounts["bioaf-notebook-runner"][IRSA] == ROLE
    assert "pod" in core.created


@pytest.mark.asyncio
async def test_gke_notebook_keeps_launching_when_the_annotation_patch_fails(mode_adapter_factory):
    core = FakeCore(accounts={"bioaf-notebook-runner": {}}, deny_patch=True)
    provider = _notebook(mode_adapter_factory, "gke")
    await _launch(provider, core, "gke", _spec("runner@proj.iam.gserviceaccount.com"))
    assert "pod" in core.created


@pytest.mark.asyncio
async def test_gke_notebook_creates_the_missing_runner_account_in_an_existing_namespace(mode_adapter_factory):
    core = FakeCore(accounts={})
    provider = _notebook(mode_adapter_factory, "gke")
    await _launch(provider, core, "gke", _spec("runner@proj.iam.gserviceaccount.com"))
    assert core.accounts["bioaf-notebook-runner"][WI] == "runner@proj.iam.gserviceaccount.com"


# -- cellxgene -------------------------------------------------------------------------------------


def _cellxgene(cluster_backend: str, config: dict):
    provider = KubernetesCellxgeneProvider()
    provider._cluster_config = dict(config)
    provider._namespace_ready = False
    provider._pod_identity_provider = (
        EksIrsaPodIdentityProvider() if cluster_backend == "eks" else GkePodIdentityProvider()
    )
    return provider


async def _deploy(provider, core: FakeCore, cluster_backend: str):
    apps = MagicMock()
    storage = MagicMock()
    storage.staging_image.return_value = "amazon/aws-cli"
    storage.cli_copy_in.return_value = "aws s3 cp s3://b/k /data/dataset.h5ad"
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)),
        patch.object(provider, "_get_api_client_async", AsyncMock()),
        patch.object(provider, "_resolve_image", AsyncMock(return_value="img@sha256:" + "a" * 64)),
        patch.object(provider, "_read_platform_config", AsyncMock(return_value={})),
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_k8s_apps_client", return_value=apps),
        patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("app.runtime.spawn"),
    ):
        # The recorded attempt names the cluster its client targets (publish records it before any create).
        provider._gke.client_instance = lambda: "instance-a"
        workload = viewer_workload(9, cluster_instance="instance-a")
        await provider.deploy(9, "s3://b/k", "Dataset", workload=workload)
    return apps


@pytest.mark.asyncio
async def test_eks_cellxgene_creates_and_binds_the_missing_runner_account():
    core = FakeCore(accounts={})
    apps = await _deploy(_cellxgene("eks", {"cellxgene_runner_sa_email": ROLE}), core, "eks")
    assert core.accounts["bioaf-cellxgene-runner"][IRSA] == ROLE
    apps.create_namespaced_deployment.assert_called_once()


@pytest.mark.parametrize(
    "config,core_kwargs",
    [
        ({"cellxgene_runner_sa_email": ROLE}, {"accounts": {"bioaf-cellxgene-runner": {}}, "deny_patch": True}),
        ({}, {"accounts": {"bioaf-cellxgene-runner": {}}}),
        (
            {"cellxgene_runner_sa_email": ROLE, "cellxgene_runner_role_arn": OTHER},
            {"accounts": {"bioaf-cellxgene-runner": {IRSA: ROLE}}},
        ),
    ],
    ids=["patch denied", "no role", "conflicting records"],
)
@pytest.mark.asyncio
async def test_eks_cellxgene_with_an_unconfirmed_binding_creates_no_viewer(config, core_kwargs):
    core = FakeCore(**core_kwargs)
    apps = MagicMock()
    with pytest.raises(ServiceAccountBindingError):
        apps = await _deploy(_cellxgene("eks", config), core, "eks")
    apps.create_namespaced_deployment.assert_not_called()
    assert "service" not in core.created


# -- review of bb8ce971 (finding 1): one configuration per launch -----------------------------------

CA = "Y2EtYQ=="  # any stable CA text: the fingerprint is computed from it as stored


def _bound_to_a(provider, cfg_a: dict, cfg_b: dict, core: FakeCore):
    """The cached client was built for cluster A from ``cfg_a``; acquiring it lands a refresh to ``cfg_b``."""
    from app.adapters.kubernetes.connection import GkeConnection

    client_a = MagicMock(name="client-a")
    client_a._bioaf_config = dict(cfg_a)
    provider._gke._entry = (client_a, (cfg_a["gke_cluster_endpoint"], CA))
    provider._gke._client_created_at = time.monotonic()
    provider._gke._cluster_config = dict(cfg_a)

    def core_during_refresh():
        provider._gke._cluster_config = dict(cfg_b)  # another operation's refresh lands mid-launch
        return core

    return GkeConnection.instance_of(cfg_a["gke_cluster_endpoint"], CA), core_during_refresh


def _cluster(endpoint: str, **extra) -> dict:
    # Key mode, so the stored key is staged where the cluster backend uses it (GKE).
    return {
        "gke_cluster_endpoint": endpoint,
        "gke_cluster_ca_cert": CA,
        "gcp_credential_source": "service_account_key",
        **extra,
    }


@pytest.mark.parametrize("cluster_backend", ["gke", "eks"])
@pytest.mark.asyncio
async def test_a_refresh_during_launch_never_stages_another_clusters_credentials(mode_adapter_factory, cluster_backend):
    import base64

    cfg_a = _cluster("https://a", gcp_service_account_key="key-a", notebook_runner_role_arn=ROLE)
    cfg_b = _cluster("https://b", gcp_service_account_key="key-b", notebook_runner_role_arn=OTHER)
    core = FakeCore(accounts={"bioaf-notebook-runner": {}})
    provider = _notebook(mode_adapter_factory, cluster_backend)
    instance_a, core_getter = _bound_to_a(provider, cfg_a, cfg_b, core)
    spec = {**_spec(ROLE if cluster_backend == "eks" else "runner-a@proj.iam.gserviceaccount.com")}
    spec["cluster_instance"] = instance_a
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)),
        patch.object(provider, "_get_k8s_core_client", side_effect=core_getter),
        patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
        patch.object(provider, "_get_api_client_async", AsyncMock()),
    ):
        # The stored settings now name cluster B: re-read before staging, the launch on A is refused (review of
        # 8d8c59b6): nothing of B's is staged, and nothing is created.
        from app.adapters.notebooks.kubernetes import NotebookClusterChangedError

        if cluster_backend == "gke":
            with pytest.raises(NotebookClusterChangedError):
                await provider._k8s_launch_session(spec)
        else:  # EKS stages no key: the launch goes on, on A, with A's runner
            await provider._k8s_launch_session(spec)
    assert ("pod" in core.created) is (cluster_backend == "eks")
    assert all(
        base64.b64decode(secret["data"]["key.json"]).decode() != "key-b"
        for secret in core.secrets.values()
        if isinstance(secret, dict) and "key.json" in (secret.get("data") or {})
    )
    if cluster_backend == "eks":
        assert core.accounts["bioaf-notebook-runner"].get(IRSA) in (None, ROLE)


@pytest.mark.parametrize("cluster_backend", ["gke", "eks"])
@pytest.mark.asyncio
async def test_a_refresh_during_deploy_never_selects_another_clusters_runner_or_key(cluster_backend):
    from app.adapters.cellxgene.kubernetes import viewer_workload

    runner_a = ROLE if cluster_backend == "eks" else "cxg-a@proj.iam.gserviceaccount.com"
    runner_b = OTHER if cluster_backend == "eks" else "cxg-b@proj.iam.gserviceaccount.com"
    cfg_a = _cluster("https://a", gcp_service_account_key="key-a", cellxgene_runner_sa_email=runner_a)
    cfg_b = _cluster("https://b", gcp_service_account_key="key-b", cellxgene_runner_sa_email=runner_b)
    core = FakeCore(accounts={})
    provider = _cellxgene(cluster_backend, {})
    instance_a, core_getter = _bound_to_a(provider, cfg_a, cfg_b, core)
    apps = MagicMock()
    storage = MagicMock()
    storage.staging_image.return_value = "img"
    storage.cli_copy_in.return_value = "copy"
    storage.cli_auth_command.return_value = ""
    workload = viewer_workload(9, attempt="a1", organization_id=1).model_copy(update={"cluster_instance": instance_a})
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)),
        patch.object(provider, "_get_api_client_async", AsyncMock()),
        patch.object(provider, "_resolve_image", AsyncMock(return_value="img@sha256:" + "a" * 64)),
        patch.object(provider, "_read_platform_config", AsyncMock(return_value=dict(cfg_b))),
        patch.object(provider, "_get_k8s_core_client", side_effect=core_getter),
        patch.object(provider, "_get_k8s_apps_client", return_value=apps),
        patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("app.runtime.spawn"),
    ):
        # The stored settings now name cluster B: re-read before staging, the deploy on A is refused (review of
        # 8d8c59b6): no runner of B's is selected, nothing of B's is staged, no viewer is created.
        from app.adapters.cellxgene.kubernetes import ViewerClusterChangedError

        if cluster_backend == "gke":
            with pytest.raises(ViewerClusterChangedError):
                await provider.deploy(9, "s3://b/k", "Dataset", workload=workload)
        else:  # EKS stages no key: the deploy goes on, on A, with A's runner
            await provider.deploy(9, "s3://b/k", "Dataset", workload=workload)
    annotation = IRSA if cluster_backend == "eks" else WI
    assert core.accounts.get("bioaf-cellxgene-runner", {}).get(annotation) in (None, runner_a)
    assert not [name for name in core.secrets if "key" in name]
    assert apps.create_namespaced_deployment.called is (cluster_backend == "eks")


# -- review of 4aefd563 (finding 6): the runner comes from the launch's fresh configuration ---------------


@pytest.mark.parametrize("cluster_backend", ["gke", "eks"])
@pytest.mark.asyncio
async def test_a_changed_runner_setting_is_used_by_the_next_launch(mode_adapter_factory, cluster_backend):
    """The shared runner setting is read with the cluster configuration each launch loads (no ARN mirror),
    never from a value carried by the request or an earlier load."""
    old_runner = OTHER if cluster_backend == "eks" else "old@proj.iam.gserviceaccount.com"
    new_runner = ROLE if cluster_backend == "eks" else "new@proj.iam.gserviceaccount.com"
    annotation = IRSA if cluster_backend == "eks" else WI
    core = FakeCore(accounts={"bioaf-notebook-runner": {annotation: old_runner}})
    provider = _notebook(mode_adapter_factory, cluster_backend, {"notebook_runner_sa_email": old_runner})

    async def refresh():
        provider._gke._cluster_config = {"notebook_runner_sa_email": new_runner}  # the setting changed

    spec = _spec(old_runner)  # a value carried by the request is never the authority
    spec.pop("cluster_instance", None)
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)),
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
        patch.object(provider, "_get_api_client_async", AsyncMock(side_effect=refresh)),
    ):
        await provider._k8s_launch_session(spec)
    assert core.accounts["bioaf-notebook-runner"][annotation] == new_runner
