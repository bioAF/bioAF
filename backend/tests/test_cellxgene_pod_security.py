"""The deployed cellxgene pod runs every container as the service identity, unprivileged (plan 05D).

Both the storage download init container and cellxgene run as 65532:65532 with no privilege escalation and no
capabilities; the pod's group (fsGroup 65532) makes the download emptyDir writable by the init container and
readable by cellxgene, whose /data mount stays read-only. The GCS key secret is readable through that group. Each
container gets a private writable HOME, so the storage CLIs and cellxgene work on a read-only root filesystem.
These assert the pod spec; the images' identities are proved by running them (tests/integration, Build workflow).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_workload
from app.adapters.kubernetes.key_secret import StagedSecret

SERVICE = 65532


@pytest.fixture
def adapter():
    provider = KubernetesCellxgeneProvider()
    provider._cluster_config = {"gke_cluster_endpoint": "https://10.0.0.1", "gke_cluster_ca_cert": ""}
    provider._gke.client_instance = lambda: "instance-a"  # the recorded attempt's cluster
    return provider


async def _pod_spec(adapter, *, has_key: bool, uri: str = "gs://bucket/data.h5ad", storage=None):
    mock_apps = MagicMock()
    patches = [
        patch.object(adapter, "_get_api_client_async", new_callable=AsyncMock),
        patch.object(adapter, "_resolve_image", new_callable=AsyncMock, return_value="img@sha256:" + "a" * 64),
        patch.object(
            adapter,
            "_ensure_gcp_secret",
            new_callable=AsyncMock,
            return_value=StagedSecret(uid="key-uid") if has_key else None,
        ),
        # The staging configuration (verified target, key mode) is covered in test_key_secret_staging.py.
        patch("app.adapters.kubernetes.key_secret.staging_config", new_callable=AsyncMock, return_value={}),
        patch.object(adapter, "_get_k8s_apps_client", return_value=mock_apps),
        patch.object(adapter, "_get_k8s_core_client", return_value=MagicMock()),
        patch.object(adapter, "_get_k8s_rbac_client", return_value=MagicMock()),
        patch("asyncio.create_task"),
    ]
    if storage is not None:
        patches.append(patch("app.adapters.registry.get_storage_adapter", return_value=storage))
    for p in patches:
        p.start()
    try:
        adapter._namespace_ready = True
        await adapter.deploy(1, uri, "Dataset", workload=viewer_workload(1, cluster_instance="instance-a"))
    finally:
        for p in reversed(patches):
            p.stop()
    return mock_apps.create_namespaced_deployment.call_args[1]["body"].spec.template.spec


def _hardened(container):
    ctx = container.security_context
    assert ctx is not None, container.name
    assert ctx.run_as_user == SERVICE and ctx.run_as_group == SERVICE and ctx.run_as_non_root is True
    assert ctx.allow_privilege_escalation is False
    assert ctx.capabilities.drop == ["ALL"]
    assert ctx.read_only_root_filesystem is True
    homes = [m for m in container.volume_mounts if m.name == f"{container.name}-home"]
    assert homes and not homes[0].read_only
    env = {e.name: e.value for e in container.env or []}
    assert env["HOME"] == homes[0].mount_path


@pytest.mark.asyncio
@pytest.mark.parametrize("has_key", [True, False], ids=["gcs key", "workload identity"])
async def test_every_container_runs_as_the_service_identity_unprivileged(adapter, has_key):
    spec = await _pod_spec(adapter, has_key=has_key)
    assert spec.security_context.run_as_non_root is True
    assert spec.security_context.fs_group == SERVICE
    assert spec.security_context.seccomp_profile.type == "RuntimeDefault"
    for container in [*spec.init_containers, *spec.containers]:
        _hardened(container)


@pytest.mark.asyncio
async def test_the_dataset_is_written_by_the_download_and_read_only_to_cellxgene(adapter):
    spec = await _pod_spec(adapter, has_key=False)
    [download] = spec.init_containers
    [app] = spec.containers
    assert {m.name: m.read_only for m in download.volume_mounts}["data"] in (None, False)
    assert {m.name: m.read_only for m in app.volume_mounts}["data"] is True


@pytest.mark.asyncio
async def test_the_gcs_key_is_readable_through_the_pod_group_only(adapter):
    spec = await _pod_spec(adapter, has_key=True)
    secret = next(v for v in spec.volumes if v.name == "gcp-sa").secret
    assert secret.default_mode == 0o440
    env = {e.name: e.value for e in spec.init_containers[0].env}
    # gcloud's own configuration lives in the writable home, not the read-only root.
    assert env["CLOUDSDK_CONFIG"].startswith(env["HOME"])


@pytest.mark.asyncio
async def test_aws_irsa_downloads_run_the_same_way(adapter):
    from app.adapters.storage.s3 import S3StorageProvider

    with patch.object(adapter, "_ensure_gcp_secret", new_callable=AsyncMock, return_value=None):
        spec = await _pod_spec(adapter, has_key=False, uri="s3://bucket/data.h5ad", storage=S3StorageProvider())
    _hardened(spec.init_containers[0])
    assert "aws s3 cp" in spec.init_containers[0].command[2]
