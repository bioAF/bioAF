"""Which stored credentials the notebook and cellxgene adapters read, and what reaches their pods.

The resolved cluster backend decides the credential path, never a leftover setting (the step 08 rule
compute already follows). On EKS the stored Google key is not requested, decrypted or cached, no Google
key Secret is read, created or mounted, and the STS token is signed for the configured AWS region. GKE
keeps its key mode and Workload Identity unchanged. The configuration is read through the real
``PlatformConfigService`` so the assertions cover what is actually decrypted.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.settings_contract import ComputeMode

SA_KEY = '{"type": "service_account", "project_id": "bioaf-test", "private_key": "CANARY-KEY"}'
CA_B64 = "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCg=="
# Key mode: the only mode in which a stored key is staged (review of 6c12d335, finding 4).
KEY_MODE = {"gcp_credential_source": "service_account_key"}


def _backend(cluster_backend: str):
    def backend_for(seam: str) -> str:
        if seam == "cluster_auth":
            return cluster_backend
        from app.platform.cloud_provider import POLICY

        return POLICY["aws" if cluster_backend == "eks" else "gcp"][seam]

    return backend_for


def _build(kind: str, session_factory, mode_adapter_factory):
    if kind == "notebook":
        return mode_adapter_factory(KubernetesNotebookProvider, session_factory, mode=ComputeMode.KUBERNETES)
    return KubernetesCellxgeneProvider(session_factory=session_factory)


async def _store(session, values: dict) -> None:
    from app.platform.platform_config_service import PlatformConfigService

    for key, value in values.items():
        await PlatformConfigService.set(session, key, value)
    await session.commit()


@pytest.mark.parametrize("kind", ["notebook", "cellxgene"])
@pytest.mark.parametrize("cluster_backend", ["eks", "gke"])
@pytest.mark.asyncio
async def test_only_gke_reads_and_decrypts_the_stored_google_key(
    session, db_engine, mode_adapter_factory, kind, cluster_backend
):
    from app.platform import encryption_service

    await _store(session, {"gcp_service_account_key": SA_KEY, "gke_cluster_endpoint": "https://cluster.example"})

    decrypted: list[str] = []
    real_decrypt = encryption_service.decrypt

    def recording_decrypt(value):
        plain = real_decrypt(value)
        decrypted.append(plain)
        return plain

    provider = _build(kind, async_sessionmaker(db_engine, expire_on_commit=False), mode_adapter_factory)
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)),
        patch.object(encryption_service, "decrypt", recording_decrypt),
    ):
        config = await provider.load_cluster_config(force=True)

    if cluster_backend == "eks":
        assert "gcp_service_account_key" not in config
        assert all("CANARY-KEY" not in value for value in decrypted)
    else:
        assert config["gcp_service_account_key"] == SA_KEY


@pytest.mark.parametrize("kind", ["notebook", "cellxgene"])
@pytest.mark.asyncio
async def test_eks_tokens_are_signed_for_the_configured_region(session, db_engine, mode_adapter_factory, kind):
    """Reproduction 1: cellxgene signed with an empty region while compute and notebooks used the
    configured one. Every interactive adapter reads the same AWS inputs."""
    await _store(
        session,
        {
            "gke_cluster_endpoint": "https://eks.example",
            "gke_cluster_ca_cert": CA_B64,
            "gke_cluster_name": "bioaf-eks",
            "aws_region": "us-west-1",
            "aws_account_id": "123456789012",
            "gcp_service_account_key": SA_KEY,
        },
    )
    provider = _build(kind, async_sessionmaker(db_engine, expire_on_commit=False), mode_adapter_factory)
    minted = MagicMock(return_value="k8s-aws-v1.token")
    with (
        patch("app.platform.cloud_provider.backend_for", _backend("eks")),
        patch("app.adapters.cluster_auth.aws._get_eks_token", minted),
        patch("kubernetes.config.load_incluster_config", side_effect=Exception("not in cluster")),
    ):
        await provider._gke.get_api_client_async()

    minted.assert_called_once_with("bioaf-eks", "us-west-1")


@pytest.mark.asyncio
async def test_eks_cellxgene_never_reads_or_writes_a_google_key_secret():
    """Stale key settings on EKS: no Secret read, replace or create, and no key read from storage."""
    provider = KubernetesCellxgeneProvider(session_factory=MagicMock())
    core = MagicMock()
    read = AsyncMock(return_value={"gcp_service_account_key": SA_KEY})
    with (
        patch("app.platform.cloud_provider.backend_for", _backend("eks")),
        patch.object(provider, "_read_platform_config", read),
    ):
        has_key = await provider._ensure_gcp_secret(
            "bioaf-cellxgene", core, {"gcp_service_account_key": SA_KEY, **KEY_MODE}
        )

    assert has_key is False
    read.assert_not_called()
    assert not core.method_calls


@pytest.mark.asyncio
async def test_gke_cellxgene_key_mode_still_stages_the_key_secret():
    from kubernetes.client.rest import ApiException

    provider = KubernetesCellxgeneProvider(session_factory=MagicMock())
    core = MagicMock()
    core.read_namespaced_secret.side_effect = ApiException(status=404)
    with patch("app.platform.cloud_provider.backend_for", _backend("gke")):
        has_key = await provider._ensure_gcp_secret(
            "bioaf-cellxgene", core, {"gcp_service_account_key": SA_KEY, **KEY_MODE}
        )

    assert has_key is True
    assert core.replace_namespaced_secret.called or core.create_namespaced_secret.called


@pytest.mark.parametrize("cluster_backend", ["eks", "gke"])
def test_notebook_key_secret_follows_the_cluster_backend_not_a_cached_key(mode_adapter_factory, cluster_backend):
    """A cached config that still carries a key (loaded before a provider change, or injected) never
    creates or mounts the Google key on EKS."""
    provider = mode_adapter_factory(KubernetesNotebookProvider, None, mode=ComputeMode.KUBERNETES)
    core = MagicMock()
    from kubernetes.client.rest import ApiException

    core.read_namespaced_secret.side_effect = ApiException(status=404)
    with patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)):
        has_key = provider._ensure_gcs_secret("bioaf-notebooks", core, {"gcp_service_account_key": SA_KEY, **KEY_MODE})

    if cluster_backend == "eks":
        assert has_key is False
        assert not core.method_calls
    else:
        assert has_key is True
        core.create_namespaced_secret.assert_called_once()


# -- review of 4aefd563 (finding 6): a rotated key reaches the staged Secret ------------------------------


def test_the_notebook_key_secret_is_replaced_when_the_key_rotates(mode_adapter_factory):
    import base64

    from kubernetes.client.rest import ApiException  # noqa: F401

    provider = mode_adapter_factory(KubernetesNotebookProvider, None, mode=ComputeMode.KUBERNETES)
    old = MagicMock()
    old.data = {"key.json": base64.b64encode(b'{"old": 1}').decode()}
    old.metadata.resource_version = "7"
    old.metadata.labels = {"bioaf.io/managed": "true"}
    old.metadata.annotations = None
    core = MagicMock()
    core.read_namespaced_secret.return_value = old
    with patch("app.platform.cloud_provider.backend_for", _backend("gke")):
        assert provider._ensure_gcs_secret(
            "bioaf-notebooks", core, {"gcp_service_account_key": '{"new": 2}', **KEY_MODE}
        )
    body = core.replace_namespaced_secret.call_args.kwargs["body"]
    assert base64.b64decode(body["data"]["key.json"]) == b'{"new": 2}'
    assert body["metadata"]["resourceVersion"] == "7"  # replaced only over the version read


def test_the_notebook_key_secret_is_left_alone_when_the_key_is_current(mode_adapter_factory):
    import base64

    provider = mode_adapter_factory(KubernetesNotebookProvider, None, mode=ComputeMode.KUBERNETES)
    current = MagicMock()
    current.data = {"key.json": base64.b64encode(b'{"k": 1}').decode()}
    current.metadata.labels = {"bioaf.io/managed": "true"}
    core = MagicMock()
    core.read_namespaced_secret.return_value = current
    with patch("app.platform.cloud_provider.backend_for", _backend("gke")):
        assert provider._ensure_gcs_secret("bioaf-notebooks", core, {"gcp_service_account_key": '{"k": 1}', **KEY_MODE})
    core.replace_namespaced_secret.assert_not_called()
    core.create_namespaced_secret.assert_not_called()
