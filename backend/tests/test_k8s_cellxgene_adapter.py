"""Tests for the Kubernetes cellxgene adapter.

Covers deploy/teardown/status (with mocked K8s clients) and namespace setup.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.kubernetes.key_secret import StagedSecret
from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_workload

INSTANCE = "instance-a"


def _w(publication_id: int, **recorded):
    """The recorded attempt (every attempt records the cluster it is created on; the fixture's client targets it)."""
    return viewer_workload(publication_id, cluster_instance=INSTANCE, **recorded)


def _recorded(publication_id: int):
    """The attempt with the UIDs recorded for its Deployment and Service (``_owned``'s): the only identity a release
    deletes under."""
    return _w(publication_id, deployment_uid="uid-1", service_uid="uid-2")


@pytest.fixture
def adapter():
    provider = KubernetesCellxgeneProvider()
    # Pre-populate cluster config so _get_api_client_async won't hit the DB
    provider._cluster_config = {
        "gke_cluster_endpoint": "https://10.0.0.1",
        "gke_cluster_ca_cert": "",
        "gcp_service_account_key": "",
    }
    provider._gke.client_instance = lambda: INSTANCE
    return provider


@pytest.fixture
def mock_k8s(adapter):
    """Patch all K8s client accessors with mocks."""
    from kubernetes.client.rest import ApiException

    mock_apps = MagicMock()
    mock_core = MagicMock()
    mock_core.read_namespaced_secret.side_effect = ApiException(status=404)  # no key Secret (key mode is off)
    mock_rbac = MagicMock()

    with (
        patch.object(adapter, "_get_api_client_async", new_callable=AsyncMock),
        patch.object(
            adapter,
            "_resolve_image",
            new_callable=AsyncMock,
            return_value="us-central1-docker.pkg.dev/p/r/bioaf-cellxgene:latest",
        ),
        patch.object(adapter, "_ensure_gcp_secret", new_callable=AsyncMock, return_value=None),
        patch.object(adapter, "_get_k8s_apps_client", return_value=mock_apps),
        patch.object(adapter, "_get_k8s_core_client", return_value=mock_core),
        patch.object(adapter, "_get_k8s_rbac_client", return_value=mock_rbac),
        patch("app.runtime.spawn"),
    ):
        # Namespace already exists so ensure_cellxgene_namespace is a no-op
        adapter._namespace_ready = True
        yield {"apps": mock_apps, "core": mock_core, "rbac": mock_rbac}


class TestCellxgeneDeploy:
    @pytest.mark.asyncio
    async def test_deploy_returns_publication_id(self, adapter, mock_k8s):
        result = await adapter.deploy(42, "gs://bucket/data.h5ad", "My Dataset", workload=_w(42))
        assert result.publication_id == 42

    @pytest.mark.asyncio
    async def test_deploy_returns_starting_status(self, adapter, mock_k8s):
        result = await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        assert result.status == "starting"

    @pytest.mark.asyncio
    async def test_deploy_sets_pod_name(self, adapter, mock_k8s):
        result = await adapter.deploy(5, "gs://bucket/data.h5ad", "Dataset", workload=_w(5))
        assert result.provider_details["pod_name"] == "cellxgene-5"

    @pytest.mark.asyncio
    async def test_deploy_creates_deployment_and_service(self, adapter, mock_k8s):
        await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        mock_k8s["apps"].create_namespaced_deployment.assert_called_once()
        mock_k8s["core"].create_namespaced_service.assert_called_once()

    @pytest.mark.asyncio
    async def test_deploy_uses_correct_namespace(self, adapter, mock_k8s):
        await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        call_kwargs = mock_k8s["apps"].create_namespaced_deployment.call_args[1]
        assert call_kwargs["namespace"] == "bioaf-cellxgene"

    @pytest.mark.asyncio
    async def test_deploy_creates_loadbalancer_service(self, adapter, mock_k8s):
        await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        svc_body = mock_k8s["core"].create_namespaced_service.call_args[1]["body"]
        assert svc_body.spec.type == "LoadBalancer"

    @pytest.mark.asyncio
    async def test_deploy_uses_init_container_for_gcs_download(self, adapter, mock_k8s):
        await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        dep_body = mock_k8s["apps"].create_namespaced_deployment.call_args[1]["body"]
        init_containers = dep_body.spec.template.spec.init_containers
        assert len(init_containers) == 1
        assert init_containers[0].name == "gcs-download"
        assert "gcloud storage cp" in init_containers[0].command[2]

    @pytest.mark.asyncio
    async def test_deploy_cellxgene_serves_local_path(self, adapter, mock_k8s):
        await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        dep_body = mock_k8s["apps"].create_namespaced_deployment.call_args[1]["body"]
        main_container = dep_body.spec.template.spec.containers[0]
        assert "/data/dataset.h5ad" in main_container.args


def _owned(publication_id: int, *, ready: int = 0, uid: str = "uid-1"):
    """A live object carrying the viewer's labels (as the adapter creates it)."""
    obj = MagicMock()
    obj.metadata.labels = {"bioaf.io/managed": "true", "bioaf.io/publication": str(publication_id)}
    obj.metadata.uid = uid
    obj.metadata.deletion_timestamp = None
    obj.status.ready_replicas = ready
    obj.spec.selector = {"app": f"cellxgene-{publication_id}"}  # a Service selects exactly the viewer's Pods
    return obj


def _gone_after_delete(read_mock, obj):
    """read returns ``obj`` until the delete, then 404 (the API server confirmed it)."""
    from kubernetes.client.rest import ApiException

    state = {"deleted": False}

    def read(**_):
        if state["deleted"]:
            raise ApiException(status=404)
        return obj

    read_mock.side_effect = read
    return state


def _owned_resources(mock_k8s, publication_id: int):
    """Owned Deployment and Service, deleted for real on delete; no Pods left afterwards."""
    dep_state = _gone_after_delete(mock_k8s["apps"].read_namespaced_deployment, _owned(publication_id))
    svc_state = _gone_after_delete(mock_k8s["core"].read_namespaced_service, _owned(publication_id, uid="uid-2"))
    mock_k8s["apps"].delete_namespaced_deployment.side_effect = lambda **_: dep_state.update(deleted=True)
    mock_k8s["core"].delete_namespaced_service.side_effect = lambda **_: svc_state.update(deleted=True)
    mock_k8s["core"].list_namespaced_pod.return_value = MagicMock(items=[])


class TestCellxgeneTeardown:
    """Teardown releases the verified legacy viewer; the underlying promises are unchanged (step 10):
    both deletes are attempted, a 404 is absence, a real failure surfaces, and the Service is still
    released when the Deployment delete fails. Deletes now carry the live UID as a precondition."""

    @pytest.mark.asyncio
    async def test_teardown_returns_stopped(self, adapter, mock_k8s):
        _owned_resources(mock_k8s, 1)
        result = await adapter.teardown(1, workload=_recorded(1))
        assert result.status == "stopped"

    @pytest.mark.asyncio
    async def test_teardown_deletes_deployment_and_service(self, adapter, mock_k8s):
        _owned_resources(mock_k8s, 1)
        await adapter.teardown(1, workload=_recorded(1))
        dep = mock_k8s["apps"].delete_namespaced_deployment.call_args.kwargs
        svc = mock_k8s["core"].delete_namespaced_service.call_args.kwargs
        assert (dep["name"], dep["namespace"]) == ("cellxgene-1", "bioaf-cellxgene")
        assert (svc["name"], svc["namespace"]) == ("cellxgene-1", "bioaf-cellxgene")
        assert dep["body"].preconditions.uid == "uid-1" and svc["body"].preconditions.uid == "uid-2"

    @pytest.mark.asyncio
    async def test_teardown_tolerates_missing_resources(self, adapter, mock_k8s):
        from kubernetes.client.rest import ApiException

        mock_k8s["apps"].read_namespaced_deployment.side_effect = ApiException(status=404)
        mock_k8s["core"].read_namespaced_service.side_effect = ApiException(status=404)
        mock_k8s["core"].list_namespaced_pod.return_value = MagicMock(items=[])
        result = await adapter.teardown(999, workload=_w(999))
        assert result.status == "stopped"

    @pytest.mark.asyncio
    async def test_teardown_raises_on_real_delete_failure(self, adapter, mock_k8s):
        """A real (non-404) delete failure must surface, not be swallowed (a silent leak otherwise)."""
        from kubernetes.client.rest import ApiException

        _owned_resources(mock_k8s, 1)
        mock_k8s["apps"].delete_namespaced_deployment.side_effect = ApiException(status=403)
        with pytest.raises(RuntimeError, match="not released"):
            await adapter.teardown(1, workload=_recorded(1))

    @pytest.mark.asyncio
    async def test_teardown_deletes_service_even_if_deployment_delete_fails(self, adapter, mock_k8s):
        from kubernetes.client.rest import ApiException

        _owned_resources(mock_k8s, 1)
        mock_k8s["apps"].delete_namespaced_deployment.side_effect = ApiException(status=500)
        with pytest.raises(RuntimeError):
            await adapter.teardown(1, workload=_recorded(1))
        assert mock_k8s["core"].delete_namespaced_service.call_args.kwargs["name"] == "cellxgene-1"

    @pytest.mark.asyncio
    async def test_teardown_never_deletes_a_namesake(self, adapter, mock_k8s):
        stranger = _owned(1)
        stranger.metadata.labels = {"app": "someone-else"}
        mock_k8s["apps"].read_namespaced_deployment.return_value = stranger
        mock_k8s["core"].read_namespaced_service.return_value = stranger
        mock_k8s["core"].list_namespaced_pod.return_value = MagicMock(items=[])
        with pytest.raises(RuntimeError):
            await adapter.teardown(1, workload=_w(1))
        mock_k8s["apps"].delete_namespaced_deployment.assert_not_called()
        mock_k8s["core"].delete_namespaced_service.assert_not_called()


class TestCellxgeneUnrecordedCluster:
    """Without a recorded cluster instance nothing is verifiable: nothing is created, released or reported."""

    @pytest.mark.asyncio
    async def test_by_publication_alone_nothing_is_created_released_or_observed(self, adapter, mock_k8s):
        from app.adapters.cellxgene.kubernetes import ViewerClusterChangedError

        with pytest.raises(ViewerClusterChangedError):
            await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset")
        with pytest.raises(RuntimeError, match="not released"):
            await adapter.teardown(1)
        assert (await adapter.get_status(1)).status == "unknown"
        mock_k8s["apps"].create_namespaced_deployment.assert_not_called()
        mock_k8s["apps"].delete_namespaced_deployment.assert_not_called()
        mock_k8s["core"].delete_namespaced_service.assert_not_called()


class TestCellxgeneGetStatus:
    @pytest.mark.asyncio
    async def test_status_running(self, adapter, mock_k8s):
        from types import SimpleNamespace

        mock_k8s["apps"].read_namespaced_deployment.return_value = _owned(1, ready=1)
        # Readiness through the ownership chain: a Ready Pod of a ReplicaSet this Deployment owns.
        rs = SimpleNamespace(metadata=SimpleNamespace(uid="rs-1", owner_references=[SimpleNamespace(uid="uid-1")]))
        pod = SimpleNamespace(
            metadata=SimpleNamespace(owner_references=[SimpleNamespace(uid="rs-1")], deletion_timestamp=None),
            status=SimpleNamespace(conditions=[SimpleNamespace(type="Ready", status="True")]),
        )
        mock_k8s["apps"].list_namespaced_replica_set.return_value = SimpleNamespace(items=[rs])
        mock_k8s["core"].list_namespaced_pod.return_value = SimpleNamespace(items=[pod])
        result = await adapter.get_status(1, workload=_recorded(1))
        assert result.status == "running"

    @pytest.mark.asyncio
    async def test_status_starting(self, adapter, mock_k8s):
        mock_k8s["apps"].read_namespaced_deployment.return_value = _owned(1, ready=0)
        mock_k8s["core"].list_namespaced_pod.return_value = MagicMock(items=[])
        result = await adapter.get_status(1, workload=_recorded(1))
        assert result.status == "starting"

    @pytest.mark.asyncio
    async def test_status_unknown_on_error(self, adapter, mock_k8s):
        mock_k8s["apps"].read_namespaced_deployment.side_effect = Exception("gone")
        result = await adapter.get_status(999, workload=_w(999))
        assert result.status == "unknown"


# The readiness-timeout, unexpected-failure, teardown-failure and healthy-survival cases of the former
# process-local poller moved with the lifecycle to the service: tests/test_cellxgene_lifecycle.py.


class TestCellxgeneNamespaceSetup:
    @pytest.fixture
    def fresh_adapter(self):
        provider = KubernetesCellxgeneProvider()
        provider._cluster_config = {
            "gke_cluster_endpoint": "https://10.0.0.1",
        }
        return provider

    @pytest.mark.asyncio
    async def test_creates_namespace_and_sa_without_an_edit_binding(self, fresh_adapter):
        # The viewer never calls the Kubernetes API, so its runner account gets no edit grant (step 10).
        mock_core_v1 = MagicMock()
        mock_rbac_v1 = MagicMock()

        from kubernetes.client.rest import ApiException

        mock_core_v1.read_namespace.side_effect = ApiException(status=404)

        with patch.object(fresh_adapter, "_get_k8s_core_client", return_value=mock_core_v1):
            with patch.object(fresh_adapter, "_get_k8s_rbac_client", return_value=mock_rbac_v1):
                await fresh_adapter.ensure_cellxgene_namespace()

        mock_core_v1.create_namespace.assert_called_once()
        mock_core_v1.create_namespaced_service_account.assert_called_once()
        mock_rbac_v1.create_namespaced_role_binding.assert_not_called()

        ns_body = mock_core_v1.create_namespace.call_args[1]["body"]
        assert ns_body.metadata.name == "bioaf-cellxgene"

        sa_call = mock_core_v1.create_namespaced_service_account.call_args
        assert sa_call[1]["namespace"] == "bioaf-cellxgene"
        assert sa_call[1]["body"].metadata.name == "bioaf-cellxgene-runner"

    @pytest.mark.asyncio
    async def test_skips_creation_if_namespace_exists(self, fresh_adapter):
        mock_core_v1 = MagicMock()
        mock_rbac_v1 = MagicMock()

        mock_core_v1.read_namespace.return_value = MagicMock()

        with patch.object(fresh_adapter, "_get_k8s_core_client", return_value=mock_core_v1):
            with patch.object(fresh_adapter, "_get_k8s_rbac_client", return_value=mock_rbac_v1):
                await fresh_adapter.ensure_cellxgene_namespace()

        mock_core_v1.create_namespace.assert_not_called()
        mock_core_v1.create_namespaced_service_account.assert_not_called()
        mock_rbac_v1.create_namespaced_role_binding.assert_not_called()


import base64  # noqa: E402

_DUMMY_CA_PEM = (
    b"-----BEGIN CERTIFICATE-----\n"
    b"MIIBkTCB+wIJAJxYn4q3CmCgMA0GCSqGSIb3DQEBCwUAMBMxETAPBgNVBAMMCHRl\n"
    b"c3QtY2EwHhcNMjYwMTAxMDAwMDAwWhcNMjcwMTAxMDAwMDAwWjATMREwDwYDVQQD\n"
    b"DAh0ZXN0LWNhMIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDF7Z2KvfuWkLlj\n"
    b"-----END CERTIFICATE-----\n"
)


class TestCellxgeneOutOfClusterClientAuthHeader:
    """The cellxgene K8s client must install Authorization via default_headers.

    Mirrors backend/tests/test_k8s_notebook_adapter.py: Configuration.api_key
    is a silent no-op on the kubernetes-python release we ship, so the bearer
    token must be set via set_default_header. Without this, every cellxgene
    deployment poll would hit the cluster anonymously and 401.
    """

    def test_builds_client_with_authorization_default_header(self, monkeypatch):
        provider = KubernetesCellxgeneProvider()
        provider._cluster_config = {
            "gke_cluster_endpoint": "1.2.3.4",
            "gke_cluster_ca_cert": base64.b64encode(_DUMMY_CA_PEM).decode(),
            "gcp_credential_source": "vm_default",
            "gcp_bootstrap_sa_email": "bioaf-bootstrap@example.iam.gserviceaccount.com",
        }
        fake_creds = MagicMock()
        fake_creds.token = "test-token-xyz"
        with patch(
            "app.adapters.credentials.credential_injector.load_gcp_credentials",
            return_value=fake_creds,
        ):
            api_client = provider._build_out_of_cluster_client()

        headers = api_client.default_headers
        auth_key = next((k for k in headers if k.lower() == "authorization"), None)
        assert auth_key is not None, (
            "ApiClient.default_headers has no Authorization entry; the kubernetes "
            "client will send anonymous requests and the cluster will 401."
        )
        assert headers[auth_key] == "Bearer test-token-xyz"


class TestCellxgeneClusterChangeRebuild:
    """A cluster teardown + redeploy (new endpoint/CA in platform_config) must
    invalidate cellxgene's cached K8s client. Without this, a still-valid GCP
    token keeps the adapter pointed at the dead cluster until the backend
    restarts, and every deploy/teardown silently 401s. Mirrors the notebook
    provider's cluster-change handling.
    """

    def _fake_load_cluster_config(self, provider, endpoint, ca_b64):
        async def _fake(force: bool = False):
            provider._cluster_config = {
                "gke_cluster_endpoint": endpoint,
                "gke_cluster_ca_cert": ca_b64,
                "gcp_credential_source": "vm_default",
                "gcp_bootstrap_sa_email": "bioaf-bootstrap@example.iam.gserviceaccount.com",
            }
            return provider._cluster_config

        return _fake

    def _setup(self, monkeypatch, token="tok"):
        from app.adapters.kubernetes import connection as conn_mod
        from app.adapters.credentials import credential_injector as ci_mod

        monkeypatch.setattr(
            conn_mod.config,
            "load_incluster_config",
            MagicMock(side_effect=RuntimeError("not in cluster")),
        )
        fake_creds = MagicMock()
        fake_creds.token = token
        monkeypatch.setattr(ci_mod, "load_gcp_credentials", lambda *_: fake_creds)
        return fake_creds

    @pytest.mark.asyncio
    async def test_cluster_endpoint_change_rebuilds_client(self, monkeypatch):
        provider = KubernetesCellxgeneProvider()
        fake_creds = self._setup(monkeypatch, token="tok-A")
        ca_b64 = base64.b64encode(_DUMMY_CA_PEM).decode()

        monkeypatch.setattr(
            provider._gke, "load_cluster_config", self._fake_load_cluster_config(provider, "1.1.1.1", ca_b64)
        )
        client_a = await provider._get_api_client_async()
        assert client_a.configuration.host == "https://1.1.1.1"

        monkeypatch.setattr(
            provider._gke, "load_cluster_config", self._fake_load_cluster_config(provider, "2.2.2.2", ca_b64)
        )
        fake_creds.token = "tok-B"
        client_b = await provider._get_api_client_async()
        assert client_b.configuration.host == "https://2.2.2.2", (
            "Cellxgene reused its cached K8s client after the cluster endpoint "
            "changed in platform_config. After a cluster teardown + redeploy this "
            "401s every deploy/teardown until the backend restarts."
        )

    @pytest.mark.asyncio
    async def test_unchanged_cluster_reuses_cached_client(self, monkeypatch):
        provider = KubernetesCellxgeneProvider()
        self._setup(monkeypatch)
        ca_b64 = base64.b64encode(_DUMMY_CA_PEM).decode()
        monkeypatch.setattr(
            provider._gke, "load_cluster_config", self._fake_load_cluster_config(provider, "9.9.9.9", ca_b64)
        )

        first = await provider._get_api_client_async()
        second = await provider._get_api_client_async()
        assert first is second


class TestCellxgeneVmDefaultDeploy:
    """In vm_default mode no gcp_service_account_key is stored, so
    _ensure_gcp_secret creates no 'gcp-sa-key' secret. The deploy must NOT then
    mount that secret (which caused FailedMount -> pod never ready in prod); it
    relies on Workload Identity via the annotated runner SA instead.
    """

    async def _deploy_pod_spec(self, adapter, has_key: bool):
        mock_apps = MagicMock()
        mock_core = MagicMock()
        with (
            patch.object(adapter, "_get_api_client_async", new_callable=AsyncMock),
            patch.object(adapter, "_resolve_image", new_callable=AsyncMock, return_value="img:latest"),
            patch.object(
                adapter,
                "_ensure_gcp_secret",
                new_callable=AsyncMock,
                return_value=StagedSecret(uid="key-uid") if has_key else None,
            ),
            # The staging configuration (verified target, key mode) is covered in test_key_secret_staging.py.
            patch("app.adapters.kubernetes.key_secret.staging_config", new_callable=AsyncMock, return_value={}),
            patch.object(adapter, "_get_k8s_apps_client", return_value=mock_apps),
            patch.object(adapter, "_get_k8s_core_client", return_value=mock_core),
            patch.object(adapter, "_get_k8s_rbac_client", return_value=MagicMock()),
            patch("asyncio.create_task"),
        ):
            adapter._namespace_ready = True
            await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        dep_body = mock_apps.create_namespaced_deployment.call_args[1]["body"]
        return dep_body.spec.template.spec

    @pytest.mark.asyncio
    async def test_vm_default_omits_sa_key_secret_volume(self, adapter):
        spec = await self._deploy_pod_spec(adapter, has_key=False)
        vol_names = [v.name for v in (spec.volumes or [])]
        assert "gcp-sa" not in vol_names, (
            "vm_default deploy mounted the gcp-sa-key secret volume that was never created; "
            "the pod FailedMounts and never becomes ready."
        )
        init_cmd = spec.init_containers[0].command[2]
        assert "--key-file" not in init_cmd, "vm_default must not reference a key file that doesn't exist"
        assert "gcloud storage cp" in init_cmd

    @pytest.mark.asyncio
    async def test_service_account_key_mode_mounts_secret(self, adapter):
        spec = await self._deploy_pod_spec(adapter, has_key=True)
        vol_names = [v.name for v in (spec.volumes or [])]
        assert "gcp-sa" in vol_names
        init_cmd = spec.init_containers[0].command[2]
        assert "--key-file=/gcp/key.json" in init_cmd
        assert "gcloud storage cp" in init_cmd


class TestCellxgeneAwsDeploy:
    """On AWS the download init container drives the S3 CopyStager seam: the
    amazon/aws-cli staging image + `aws s3 cp` from the s3:// dataset URI,
    authenticating ambiently via the cellxgene-runner IRSA role (no key, no
    gcp-sa-key secret volume)."""

    async def _deploy_pod_spec(self, adapter):
        from app.adapters.storage.s3 import S3StorageProvider

        mock_apps = MagicMock()
        with (
            patch.object(adapter, "_get_api_client_async", new_callable=AsyncMock),
            patch.object(adapter, "_resolve_image", new_callable=AsyncMock, return_value="img:latest"),
            # AWS install: no gcp_service_account_key, so _ensure_gcp_secret is False.
            patch.object(adapter, "_ensure_gcp_secret", new_callable=AsyncMock, return_value=None),
            patch.object(adapter, "_get_k8s_apps_client", return_value=mock_apps),
            patch.object(adapter, "_get_k8s_core_client", return_value=MagicMock()),
            patch.object(adapter, "_get_k8s_rbac_client", return_value=MagicMock()),
            patch("app.adapters.registry.get_storage_adapter", return_value=S3StorageProvider()),
            patch("asyncio.create_task"),
        ):
            adapter._namespace_ready = True
            await adapter.deploy(1, "s3://bucket/data.h5ad", "Dataset", workload=_w(1))
        dep_body = mock_apps.create_namespaced_deployment.call_args[1]["body"]
        return dep_body.spec.template.spec

    @pytest.mark.asyncio
    async def test_aws_uses_s3_cli_and_no_key_volume(self, adapter):
        spec = await self._deploy_pod_spec(adapter)
        # No GCP key secret mounted (IRSA is ambient).
        vol_names = [v.name for v in (spec.volumes or [])]
        assert "gcp-sa" not in vol_names
        init = spec.init_containers[0]
        assert (
            init.image
            == "amazon/aws-cli:2.42.5@sha256:4e569d37c0b93893f660946f9b00a442b1172b1c4ba86338a3a1af3937ed62b5"
        )  # S3 staging image
        init_cmd = init.command[2]
        assert "aws s3 cp s3://bucket/data.h5ad /data/dataset.h5ad" in init_cmd
        assert "--key-file" not in init_cmd
        assert "gsutil" not in init_cmd and "gcloud" not in init_cmd


class TestCellxgeneNamespaceWorkloadIdentity:
    """vm_default mode needs the runner SA bound to the GCP SA via the
    iam.gke.io/gcp-service-account annotation, or the pod has no GCP creds."""

    @pytest.mark.asyncio
    async def test_runner_sa_annotated_for_workload_identity(self, adapter):
        from kubernetes.client.rest import ApiException

        mock_core = MagicMock()
        mock_core.read_namespace.side_effect = ApiException(status=404)
        with (
            patch.object(adapter, "_get_k8s_core_client", return_value=mock_core),
            patch.object(adapter, "_get_k8s_rbac_client", return_value=MagicMock()),
        ):
            adapter._namespace_ready = False
            await adapter.ensure_cellxgene_namespace(
                "bioaf-cellxgene", gcp_sa_email="bioaf-runner@proj.iam.gserviceaccount.com"
            )
        sa_body = mock_core.create_namespaced_service_account.call_args[1]["body"]
        annotations = sa_body.metadata.annotations or {}
        assert annotations.get("iam.gke.io/gcp-service-account") == "bioaf-runner@proj.iam.gserviceaccount.com"

    @pytest.mark.asyncio
    async def test_deploy_annotates_with_dedicated_cellxgene_runner_sa(self, adapter):
        """The runner KSA must be bound to the dedicated cellxgene_runner SA
        (which has the Workload Identity binding + bucket read), not the generic
        app SA, or gsutil in the init container 403s on the dataset bucket."""
        adapter._cluster_config = {
            "gke_cluster_endpoint": "https://10.0.0.1",
            "cellxgene_runner_sa_email": "bioaf-cellxgene-runner@proj.iam.gserviceaccount.com",
            "gcp_service_account_email": "bioaf-app@proj.iam.gserviceaccount.com",
        }
        with (
            patch.object(adapter, "_get_api_client_async", new_callable=AsyncMock),
            patch.object(adapter, "_resolve_image", new_callable=AsyncMock, return_value="img:latest"),
            patch.object(adapter, "ensure_cellxgene_namespace", new_callable=AsyncMock) as mock_ns,
            patch.object(adapter, "_ensure_gcp_secret", new_callable=AsyncMock, return_value=None),
            patch.object(adapter, "_get_k8s_apps_client", return_value=MagicMock()),
            patch.object(adapter, "_get_k8s_core_client", return_value=MagicMock()),
            patch("asyncio.create_task"),
        ):
            await adapter.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=_w(1))
        mock_ns.assert_awaited_once()
        assert mock_ns.call_args.kwargs.get("gcp_sa_email") == "bioaf-cellxgene-runner@proj.iam.gserviceaccount.com"
