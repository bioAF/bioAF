"""The notebook and cellxgene runner accounts hold no Kubernetes API rights their pods never use.

Neither workload calls the Kubernetes API: notebook Pods have never mounted the runner token
(plan 03.5A), and cellxgene now does not either. Cloud identity is unaffected (GKE Workload Identity
uses the metadata server; EKS IRSA injects its own projected token). So a fresh namespace gets no
``edit`` RoleBinding, and on upgrade the binding this application created is removed only when it is
exactly that binding (managed label, ``edit`` role, the runner as its only subject), with UID and
resource-version preconditions. Any other binding, including an operator's, is left untouched.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_workload
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.settings_contract import ComputeMode

CASES = {
    "notebook": ("bioaf-notebooks", "bioaf-notebook-runner", "bioaf-notebook-runner-binding"),
    "cellxgene": ("bioaf-cellxgene", "bioaf-cellxgene-runner", "bioaf-cellxgene-runner-binding"),
}


def _binding(name, namespace, sa, *, labels=None, role="edit", kind="ClusterRole", extra_subjects=()):
    subjects = [SimpleNamespace(kind="ServiceAccount", name=sa, namespace=namespace), *extra_subjects]
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            namespace=namespace,
            uid="rb-uid",
            resource_version="17",
            labels={"bioaf.io/managed": "true"} if labels is None else labels,
        ),
        role_ref=SimpleNamespace(api_group="rbac.authorization.k8s.io", kind=kind, name=role),
        subjects=subjects,
    )


def _provider(kind, mode_adapter_factory):
    if kind == "notebook":
        provider = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    else:
        provider = KubernetesCellxgeneProvider()
    provider._cluster_config = {}
    provider._namespace_ready = False
    return provider


async def _ensure(provider, kind, core, rbac):
    namespace = CASES[kind][0]
    with (
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_k8s_rbac_client", return_value=rbac),
    ):
        if kind == "notebook":
            await provider.ensure_notebook_namespace(namespace)
        else:
            await provider.ensure_cellxgene_namespace(namespace)


@pytest.mark.parametrize("kind", list(CASES))
@pytest.mark.asyncio
async def test_a_fresh_namespace_gets_the_runner_account_and_no_edit_binding(kind, mode_adapter_factory):
    core, rbac = MagicMock(), MagicMock()
    core.read_namespace.side_effect = ApiException(status=404)
    await _ensure(_provider(kind, mode_adapter_factory), kind, core, rbac)
    core.create_namespace.assert_called_once()
    assert core.create_namespaced_service_account.call_args[1]["body"].metadata.name == CASES[kind][1]
    rbac.create_namespaced_role_binding.assert_not_called()


@pytest.mark.parametrize("kind", list(CASES))
@pytest.mark.asyncio
async def test_upgrade_removes_exactly_the_binding_this_application_created(kind, mode_adapter_factory):
    namespace, sa, name = CASES[kind]
    core, rbac = MagicMock(), MagicMock()
    rbac.read_namespaced_role_binding.return_value = _binding(name, namespace, sa)
    await _ensure(_provider(kind, mode_adapter_factory), kind, core, rbac)

    rbac.delete_namespaced_role_binding.assert_called_once()
    call = rbac.delete_namespaced_role_binding.call_args[1]
    assert call["name"] == name and call["namespace"] == namespace
    assert call["body"].preconditions.uid == "rb-uid"
    assert call["body"].preconditions.resource_version == "17"


@pytest.mark.parametrize("kind", list(CASES))
@pytest.mark.parametrize(
    "variant",
    [
        {"labels": {}},
        {"role": "admin"},
        {"kind": "Role"},
        {"extra_subjects": (SimpleNamespace(kind="User", name="operator@example.com", namespace=None),)},
    ],
    ids=["unmanaged", "other role", "namespaced role", "operator subject"],
)
@pytest.mark.asyncio
async def test_upgrade_leaves_any_other_binding_untouched(kind, variant, mode_adapter_factory):
    namespace, sa, name = CASES[kind]
    core, rbac = MagicMock(), MagicMock()
    rbac.read_namespaced_role_binding.return_value = _binding(name, namespace, sa, **variant)
    await _ensure(_provider(kind, mode_adapter_factory), kind, core, rbac)
    rbac.delete_namespaced_role_binding.assert_not_called()


@pytest.mark.parametrize("kind", list(CASES))
@pytest.mark.parametrize("status", [404, 403])
@pytest.mark.asyncio
async def test_an_absent_or_unreadable_binding_does_not_block_setup(kind, status, mode_adapter_factory):
    core, rbac = MagicMock(), MagicMock()
    rbac.read_namespaced_role_binding.side_effect = ApiException(status=status)
    provider = _provider(kind, mode_adapter_factory)
    await _ensure(provider, kind, core, rbac)
    rbac.delete_namespaced_role_binding.assert_not_called()
    assert provider._namespace_ready is True


@pytest.mark.asyncio
async def test_the_cellxgene_pod_does_not_mount_a_kubernetes_api_token():
    provider = KubernetesCellxgeneProvider()
    provider._cluster_config = {}
    provider._namespace_ready = True
    apps = MagicMock()
    storage = MagicMock()
    storage.staging_image.return_value = "google/cloud-sdk:slim"
    storage.cli_copy_in.return_value = "gcloud storage cp gs://b/k /data/dataset.h5ad"
    with (
        patch.object(provider, "_get_api_client_async", AsyncMock()),
        patch.object(provider, "_resolve_image", AsyncMock(return_value="img@sha256:" + "a" * 64)),
        patch.object(provider, "_ensure_gcp_secret", AsyncMock(return_value=False)),
        patch.object(provider, "_get_k8s_core_client", return_value=MagicMock()),
        # The staging configuration (verified target, key mode) is covered in test_key_secret_staging.py.
        patch("app.adapters.kubernetes.key_secret.staging_config", AsyncMock(return_value={})),
        patch.object(provider._gke, "get_api_client", MagicMock()),
        patch.object(provider, "_get_k8s_apps_client", return_value=apps),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("app.runtime.spawn"),
    ):
        provider._gke.client_instance = lambda: "instance-a"  # the recorded attempt's cluster
        await provider.deploy(3, "gs://b/k", "Dataset", workload=viewer_workload(3, cluster_instance="instance-a"))
    spec = apps.create_namespaced_deployment.call_args[1]["body"].spec.template.spec
    assert spec.automount_service_account_token is False
