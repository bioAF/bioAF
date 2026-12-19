"""The Google key Secret staged for notebook and viewer Pods (review of 6c12d335, finding 4).

One staging rule for both adapters: only in key mode (``gcp_credential_source: service_account_key``) and
only on GKE; only into a Secret bioAF owns (never another application's); and never backwards (a launch whose
configuration predates a rotation never replaces the newer key). Simulated Kubernetes, dummy credentials.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.kubernetes.key_secret import KeySecretConflict, stage_gcp_key

KEY_V1 = '{"type": "service_account", "private_key": "DUMMY-1"}'
KEY_V2 = '{"type": "service_account", "private_key": "DUMMY-2"}'


def _cfg(key=KEY_V1, *, source="service_account_key", version="2026-12-19T10:00:00+00:00"):
    cfg = {"gcp_credential_source": source, "gcp_service_account_key": key}
    if version:
        cfg["gcp_service_account_key_version"] = version
    return cfg


class _Core:
    def __init__(self, existing=None):
        self.existing = existing
        self.calls: list = []

    def read_namespaced_secret(self, name, namespace):
        if self.existing is None:
            raise ApiException(status=404)
        return self.existing

    def create_namespaced_secret(self, namespace, body):
        self.calls.append(("create", body))

    def replace_namespaced_secret(self, name, namespace, body):
        self.calls.append(("replace", body))


def _secret(key, *, labels=None, version=None, resource_version="5"):
    annotations = {"bioaf.io/key-version": version} if version else None
    return SimpleNamespace(
        data={"key.json": base64.b64encode(key.encode()).decode()},
        metadata=SimpleNamespace(
            labels={"bioaf.io/managed": "true"} if labels is None else labels,
            annotations=annotations,
            resource_version=resource_version,
        ),
    )


def test_vm_default_never_stages_or_mounts_a_stored_key():
    core = _Core()
    assert stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(source="vm_default"), uses_key=True) is False
    assert core.calls == []


def test_a_cluster_that_never_uses_the_key_stages_nothing():
    core = _Core()
    assert stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(), uses_key=False) is False
    assert core.calls == []


def test_key_mode_creates_the_secret_labelled_and_versioned():
    core = _Core()
    assert stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(), uses_key=True) is True
    [(kind, body)] = core.calls
    assert kind == "create"
    assert body["metadata"]["labels"]["bioaf.io/managed"] == "true"
    assert body["metadata"]["annotations"]["bioaf.io/key-version"] == "2026-12-19T10:00:00+00:00"
    assert base64.b64decode(body["data"]["key.json"]).decode() == KEY_V1


def test_another_applications_secret_is_never_overwritten_or_mounted():
    core = _Core(_secret(KEY_V1, labels={"app": "someone-else"}))
    with pytest.raises(KeySecretConflict):
        stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(KEY_V2), uses_key=True)
    assert core.calls == []


def test_a_delayed_launch_never_replaces_a_newer_rotated_key():
    newer = _secret(KEY_V2, version="2026-12-19T12:00:00+00:00")
    core = _Core(newer)
    assert stage_gcp_key(
        core, namespace="n", name="s", cfg=_cfg(KEY_V1, version="2026-12-19T10:00:00+00:00"), uses_key=True
    )
    assert core.calls == []  # the newer key stands (and is mounted)


def test_a_rotated_key_replaces_an_older_one_over_the_version_read():
    core = _Core(_secret(KEY_V1, version="2026-12-19T10:00:00+00:00", resource_version="9"))
    assert stage_gcp_key(
        core, namespace="n", name="s", cfg=_cfg(KEY_V2, version="2026-12-19T12:00:00+00:00"), uses_key=True
    )
    [(kind, body)] = core.calls
    assert kind == "replace" and body["metadata"]["resourceVersion"] == "9"
    assert base64.b64decode(body["data"]["key.json"]).decode() == KEY_V2


@pytest.mark.asyncio
async def test_both_adapters_stage_through_the_one_rule(mode_adapter_factory):
    from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.settings_contract import ComputeMode

    notebook = mode_adapter_factory(KubernetesNotebookProvider, None, mode=ComputeMode.KUBERNETES)
    viewer = KubernetesCellxgeneProvider(session_factory=MagicMock())
    with patch("app.adapters.kubernetes.key_secret.stage_gcp_key", return_value=False) as rule:
        assert notebook._ensure_gcs_secret("n", _Core(), _cfg(source="vm_default")) is False
        assert await viewer._ensure_gcp_secret("n", _Core(), _cfg(source="vm_default")) is False
    assert rule.call_count == 2


@pytest.mark.asyncio
async def test_saving_a_new_key_records_its_version(session, admin_user):
    from app.api.gcp_config import update_gcp_config
    from app.platform.platform_config_service import PlatformConfigService
    from app.schemas.gcp_config import GCPConfigUpdate

    body = GCPConfigUpdate(service_account_key=KEY_V2)
    await update_gcp_config(body, current_user={"sub": str(admin_user.id)}, session=session)
    version = await PlatformConfigService.get(session, "gcp_service_account_key_version")
    assert version


# -- review of 8d8c59b6 (finding 2): current configuration and an always-current version ----------------


def test_equal_content_still_advances_the_recorded_version_so_an_older_key_cannot_return():
    """A (v1) staged; the key changed to B (v2) and back to A (v3). A launch with A v3 finds the same content:
    the Secret now records v3, so a delayed launch carrying B (v2) leaves A in place."""
    core = _Core(_secret(KEY_V1, version="2026-12-19T10:00:00+00:00", resource_version="4"))
    assert stage_gcp_key(
        core, namespace="n", name="s", cfg=_cfg(KEY_V1, version="2026-12-19T14:00:00+00:00"), uses_key=True
    )
    [(kind, body)] = core.calls
    assert kind == "replace" and body["metadata"]["annotations"]["bioaf.io/key-version"] == "2026-12-19T14:00:00+00:00"
    assert base64.b64decode(body["data"]["key.json"]).decode() == KEY_V1
    core.existing = _secret(KEY_V1, version="2026-12-19T14:00:00+00:00")
    core.calls.clear()
    assert stage_gcp_key(
        core, namespace="n", name="s", cfg=_cfg(KEY_V2, version="2026-12-19T12:00:00+00:00"), uses_key=True
    )
    assert core.calls == []


@pytest.mark.asyncio
async def test_a_launch_stages_from_the_configuration_current_when_it_stages(session, db_engine, mode_adapter_factory):
    """The launch acquired its cluster while key mode was set; the deployment switched to ``vm_default`` before
    the key was staged. Nothing is staged or mounted (the configuration is read again right before staging)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.adapters.kubernetes.connection import GkeConnection
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.platform.platform_config_service import PlatformConfigService
    from app.settings_contract import ComputeMode
    from tests.test_interactive_runner_identity import FakeCore, _backend

    ca = "Y2EtYQ=="
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    for key, value in {
        "gke_cluster_endpoint": "https://a",
        "gke_cluster_ca_cert": ca,
        "gcp_credential_source": "service_account_key",
        "gcp_service_account_key": KEY_V1,
        "gcp_service_account_key_version": "2026-12-19T10:00:00+00:00",
        "notebook_runner_sa_email": "runner@proj.iam.gserviceaccount.com",
    }.items():
        await PlatformConfigService.set(session, key, value)
    await session.commit()
    provider = mode_adapter_factory(KubernetesNotebookProvider, factory, mode=ComputeMode.KUBERNETES)
    await provider._gke.load_cluster_config(force=True)
    client = MagicMock(name="client-a")
    client._bioaf_config = dict(provider._gke._cluster_config)
    provider._gke._entry = (client, ("https://a", ca))
    provider._gke._client_created_at = __import__("time").monotonic()
    core = FakeCore(accounts={"bioaf-notebook-runner": {}})
    real_namespace = provider.ensure_notebook_namespace

    async def namespace_then_the_mode_changes(*a, **kw):
        await real_namespace(*a, **kw)
        async with factory() as db:
            await PlatformConfigService.set(db, "gcp_credential_source", "vm_default")
            await db.commit()

    async def refresh():
        await provider._gke.load_cluster_config(force=True)

    spec = {"session_type": "jupyter", "session_id": 42, "user_id": 7, "organization_id": 1, "cpu_cores": 1}
    spec.update(memory_gb=2, cluster_instance=GkeConnection.instance_of("https://a", ca))
    with (
        patch("app.platform.cloud_provider.backend_for", _backend("gke")),
        patch.object(provider, "_get_k8s_core_client", return_value=core),
        patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
        patch.object(provider, "_get_api_client_async", side_effect=refresh),
        patch.object(provider, "ensure_notebook_namespace", side_effect=namespace_then_the_mode_changes),
        patch.object(provider, "_poll_session_ready", create=True),
    ):
        await provider._k8s_launch_session(spec)
    assert "bioaf-gcs-sa-key" not in core.secrets


# -- review of fda5b510 (finding 1): staging only for a verified target, never from stale settings --------


def _handle(instance, cfg):
    from app.adapters.kubernetes.connection import ClusterHandle, frozen_config

    return ClusterHandle(instance=instance, config=frozen_config(cfg))


class _Connection:
    def __init__(self, current_instance, current_cfg):
        self.current_instance, self.current_cfg = current_instance, current_cfg

    async def current_config(self, handle):
        from app.adapters.kubernetes.connection import ClusterTargetMismatch, frozen_config

        if not handle.instance or self.current_instance != handle.instance:
            raise ClusterTargetMismatch("not verified")
        return frozen_config(self.current_cfg)


@pytest.mark.asyncio
async def test_a_client_without_a_verified_instance_never_stages_a_refreshed_key():
    """An in-cluster client names no instance; the settings now carry another cluster's key: refused."""
    from app.adapters.kubernetes.connection import ClusterTargetMismatch
    from app.adapters.kubernetes.key_secret import staging_config

    with pytest.raises(ClusterTargetMismatch):
        await staging_config(_Connection("replacement", _cfg(KEY_V2)), _handle(None, _cfg(KEY_V1)), uses_key=True)


@pytest.mark.asyncio
async def test_settings_that_lost_their_cluster_never_fall_back_to_the_previous_key():
    """Switching to ``vm_default`` with the endpoint and CA gone: the earlier key-mode snapshot is never used."""
    from app.adapters.kubernetes.connection import ClusterTargetMismatch
    from app.adapters.kubernetes.key_secret import staging_config

    with pytest.raises(ClusterTargetMismatch):
        await staging_config(_Connection(None, _cfg(source="vm_default")), _handle("a", _cfg(KEY_V1)), uses_key=True)


@pytest.mark.asyncio
async def test_a_verified_target_stages_from_its_current_settings_and_eks_never_stages():
    from app.adapters.kubernetes.key_secret import staging_config

    current = await staging_config(_Connection("a", _cfg(KEY_V2)), _handle("a", _cfg(KEY_V1)), uses_key=True)
    assert current["gcp_service_account_key"] == KEY_V2
    assert await staging_config(_Connection("a", _cfg(KEY_V2)), _handle("a", _cfg(KEY_V1)), uses_key=False) is None


@pytest.mark.asyncio
async def test_a_connection_refuses_settings_without_the_verified_instance():
    from app.adapters.kubernetes.connection import ClusterTargetMismatch, GkeConnection

    conn = GkeConnection(config_keys=["gke_cluster_endpoint", "gke_cluster_ca_cert"])
    conn._cluster_config = {"gcp_credential_source": "vm_default"}  # the endpoint and CA are gone
    with pytest.raises(ClusterTargetMismatch):
        await conn.current_config(_handle("instance-a", _cfg(KEY_V1)))
    with pytest.raises(ClusterTargetMismatch):
        await conn.current_config(_handle(None, _cfg(KEY_V1)))
