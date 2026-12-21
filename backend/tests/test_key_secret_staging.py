"""The Google key staged for notebook and viewer Pods (reviews of 6c12d335 finding 4, 18327fd9 finding 2).

One staging rule for both adapters: only in key mode (``gcp_credential_source: service_account_key``) and
only on GKE; each workload its own immutable Secret, created from the configuration current at its launch,
never replaced (a rotation reaches only workloads launched after it), and never another application's or
another workload's Secret. Simulated Kubernetes, dummy credentials.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.kubernetes.key_secret import KeySecretConflict, StagedSecret, stage_workload_key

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
        if self.existing is not None:
            raise ApiException(status=409)
        return SimpleNamespace(metadata=SimpleNamespace(uid="created-uid"))  # the API server answers the object

    def replace_namespaced_secret(self, name, namespace, body):
        self.calls.append(("replace", body))


LABELS = {"bioaf.io/session": "41", "bioaf.io/organization": "1"}


def _stage(core, cfg, *, uses_key=True, owned=lambda obj: True):
    return stage_workload_key(core, namespace="n", name="s", cfg=cfg, uses_key=uses_key, labels=LABELS, owned=owned)


def _secret(key, *, labels=None, version=None, resource_version="5"):
    annotations = {"bioaf.io/key-version": version} if version else None
    return SimpleNamespace(
        data={"key.json": base64.b64encode(key.encode()).decode()},
        metadata=SimpleNamespace(
            labels={"bioaf.io/managed": "true", **LABELS} if labels is None else labels,
            annotations=annotations,
            resource_version=resource_version,
            uid="existing-uid",
        ),
    )


def test_vm_default_never_stages_or_mounts_a_stored_key():
    core = _Core()
    assert _stage(core, _cfg(source="vm_default")) is None
    assert core.calls == []


def test_a_cluster_that_never_uses_the_key_stages_nothing():
    core = _Core()
    assert _stage(core, _cfg(), uses_key=False) is None
    assert core.calls == []


def test_key_mode_creates_the_workloads_own_immutable_secret_labelled_and_versioned():
    core = _Core()
    # The staged Secret's verified identity is the create's answer (carried to owner attachment and the record).
    assert _stage(core, _cfg()) == StagedSecret(uid="created-uid")
    [(kind, body)] = core.calls
    assert kind == "create" and body["immutable"] is True
    assert body["metadata"]["labels"] == {**LABELS, "bioaf.io/managed": "true"}
    assert body["metadata"]["annotations"]["bioaf.io/key-version"] == "2026-12-19T10:00:00+00:00"
    assert base64.b64decode(body["data"]["key.json"]).decode() == KEY_V1


@pytest.mark.parametrize(
    "labels", [{"app": "someone-else"}, {"bioaf.io/managed": "true", "bioaf.io/session": "99"}], ids=["app", "workload"]
)
def test_another_applications_or_workloads_secret_is_never_adopted_or_replaced(labels):
    core = _Core(_secret(KEY_V1, labels=labels))
    with pytest.raises(KeySecretConflict):
        _stage(core, _cfg(KEY_V2), owned=lambda obj: obj.metadata.labels.get("bioaf.io/session") == "41")
    assert [kind for kind, _ in core.calls] == ["create"]


def test_a_lost_create_reply_adopts_the_workloads_own_secret_and_never_replaces_it():
    core = _Core(_secret(KEY_V1))
    assert _stage(core, _cfg(KEY_V2, version="2026-12-19T12:00:00+00:00")) == StagedSecret(uid="existing-uid")
    assert [kind for kind, _ in core.calls] == ["create"]  # never replaced, whatever key it holds


@pytest.mark.asyncio
async def test_both_adapters_stage_through_the_one_rule(mode_adapter_factory):
    from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_workload
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.settings_contract import ComputeMode

    notebook = mode_adapter_factory(KubernetesNotebookProvider, None, mode=ComputeMode.KUBERNETES)
    viewer = KubernetesCellxgeneProvider(session_factory=MagicMock())
    spec = {"session_id": 41, "user_id": 7, "organization_id": 1, "session_type": "jupyter"}
    with patch("app.adapters.kubernetes.key_secret.stage_workload_key", return_value=None) as rule:
        assert notebook._ensure_gcs_secret("n", _Core(), _cfg(source="vm_default"), spec) is None
        workload = viewer_workload(1, attempt="a1", organization_id=1)
        assert await viewer._ensure_gcp_secret("n", _Core(), _cfg(source="vm_default"), workload) is None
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


# -- review of 8d8c59b6 (finding 2): current configuration ---------------------------------------------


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
    assert not [name for name in core.secrets if "key" in name]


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
    assert current is not None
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


# -- review of 18327fd9 (finding 2): a rotation never reaches a running container -------------------------


class _KeyCore:
    """Secrets (immutable ones refuse replacement), Pods with their manifests, and every Secret write."""

    def __init__(self):
        from tests.test_interactive_runner_identity import FakeCore

        self._base = FakeCore(accounts={"bioaf-notebook-runner": {}})
        self.secrets: dict[str, dict] = {}
        self.pods: dict[str, dict] = {}
        self.writes: list[tuple[str, str]] = []

    def read_namespaced_secret(self, name, namespace, **kw):
        if name not in self.secrets:
            raise ApiException(status=404)
        body = self.secrets[name]
        meta = body["metadata"]
        owners = [SimpleNamespace(kind=o["kind"], uid=o["uid"]) for o in meta.get("ownerReferences", [])]
        return SimpleNamespace(
            data=body.get("data"),
            metadata=SimpleNamespace(
                name=name,
                labels=meta.get("labels"),
                annotations=meta.get("annotations"),
                owner_references=owners,
                uid=f"secret-uid-{name}",
                deletion_timestamp=None,
                resource_version="1",
            ),
        )

    def create_namespaced_secret(self, namespace, body):
        name = body["metadata"]["name"]
        if name in self.secrets:
            raise ApiException(status=409)
        self.secrets[name] = body
        self.writes.append(("create", name))

    def replace_namespaced_secret(self, name, namespace, body):
        self.writes.append(("replace", name))
        if self.secrets.get(name, {}).get("immutable"):
            raise ApiException(status=422)
        self.secrets[name] = body

    def patch_namespaced_secret(self, name, namespace, body):
        self.writes.append(("patch", name))
        self.secrets[name]["metadata"].update(body["metadata"])

    def delete_namespaced_secret(self, name, namespace, body=None, **kw):
        self.writes.append(("delete", name))
        self.secrets.pop(name, None)

    def create_namespaced_pod(self, namespace, body):
        name = body["metadata"]["name"]
        self.pods[name] = body
        return SimpleNamespace(metadata=SimpleNamespace(uid=f"uid-{name}", name=name))

    def create_namespaced_service(self, namespace, body):
        name = body["metadata"]["name"] if isinstance(body, dict) else body.metadata.name
        return SimpleNamespace(metadata=SimpleNamespace(uid=f"svc-uid-{name}"))

    def __getattr__(self, name):
        return getattr(self._base, name)


def _key_volume(pod: dict) -> str | None:
    for volume in pod["spec"]["volumes"]:
        if volume.get("name") == "gcp-sa-key":
            return volume["secret"]["secretName"]
    return None


def _decoded(body: dict) -> str:
    return base64.b64decode(body["data"]["key.json"]).decode()


@pytest.mark.parametrize("session_type", ["jupyter", "headless"])
@pytest.mark.asyncio
async def test_a_rotated_key_reaches_only_sessions_launched_after_it(
    session, db_engine, mode_adapter_factory, session_type
):
    """Session 41 launches with key generation 1; the key rotates to generation 2; session 42 launches. Each
    Pod mounts its own immutable Secret holding the key current at its launch: session 41's container never
    receives generation 2, no Secret is ever replaced, and the shared Secret is never written."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.adapters.kubernetes.connection import GkeConnection
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.platform.platform_config_service import PlatformConfigService
    from app.settings_contract import ComputeMode
    from tests.test_interactive_runner_identity import _backend

    ca = "Y2EtYQ=="
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    settings = {
        "gke_cluster_endpoint": "https://a",
        "gke_cluster_ca_cert": ca,
        "gcp_credential_source": "service_account_key",
        "gcp_service_account_key": KEY_V1,
        "gcp_service_account_key_version": "2026-12-19T10:00:00+00:00",
        "notebook_runner_sa_email": "runner@proj.iam.gserviceaccount.com",
    }
    for key, value in settings.items():
        await PlatformConfigService.set(session, key, value)
    await session.commit()
    provider = mode_adapter_factory(KubernetesNotebookProvider, factory, mode=ComputeMode.KUBERNETES)
    await provider._gke.load_cluster_config(force=True)
    client = MagicMock(name="client-a")
    client._bioaf_config = dict(provider._gke._cluster_config)
    provider._gke._entry = (client, ("https://a", ca))
    provider._gke._client_created_at = __import__("time").monotonic()
    core = _KeyCore()

    async def refresh():
        await provider._gke.load_cluster_config(force=True)

    async def launch(session_id):
        spec = {"session_type": session_type, "session_id": session_id, "user_id": 7, "organization_id": 1}
        spec.update(cpu_cores=1, memory_gb=2, cluster_instance=GkeConnection.instance_of("https://a", ca))
        if session_type == "headless":
            spec["notebook_json"] = {"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
        with (
            patch("app.platform.cloud_provider.backend_for", _backend("gke")),
            patch.object(provider, "_get_k8s_core_client", return_value=core),
            patch.object(provider, "_get_k8s_rbac_client", return_value=MagicMock()),
            patch.object(provider, "_get_api_client_async", side_effect=refresh),
            patch.object(provider, "_poll_session_ready", create=True),
        ):
            await provider._k8s_launch_session(spec)

    await launch(41)
    async with factory() as db:
        await PlatformConfigService.set(db, "gcp_service_account_key", KEY_V2)
        await PlatformConfigService.set(db, "gcp_service_account_key_version", "2026-12-19T12:00:00+00:00")
        await db.commit()
    await launch(42)

    first, second = _key_volume(core.pods["bioaf-notebook-41"]), _key_volume(core.pods["bioaf-notebook-42"])
    assert first and second and first != second
    assert (_decoded(core.secrets[first]), _decoded(core.secrets[second])) == (KEY_V1, KEY_V2)
    assert core.secrets[first]["immutable"] is True and core.secrets[second]["immutable"] is True
    assert not [w for w in core.writes if w[0] == "replace"]
    assert "bioaf-gcs-sa-key" not in core.secrets
    # Each key Secret is owned by its Pod (deleted with it) and carries the session's ownership labels.
    for name, pod in ((first, "bioaf-notebook-41"), (second, "bioaf-notebook-42")):
        meta = core.secrets[name]["metadata"]
        assert [o["uid"] for o in meta["ownerReferences"]] == [f"uid-{pod}"]
        assert meta["labels"]["bioaf.io/session"] == pod.rsplit("-", 1)[1]


def test_the_release_deletes_the_sessions_own_key_secret_and_only_that_one():
    """The key Secret is released by its own step (verified by the session's labels and owning Pod) and holds
    the cleanup until it is gone; another session's key Secret is never touched."""
    from app.adapters.models import ResourceRelease, WorkloadRelease
    from app.adapters.notebooks.kubernetes import notebook_workload
    from app.adapters.notebooks.lifecycle import key_secret_name, release_steps

    core = _KeyCore()
    for sid in (41, 42):
        core.secrets[key_secret_name(sid)] = {
            "metadata": {
                "name": key_secret_name(sid),
                "labels": {
                    "bioaf.io/session": str(sid),
                    "bioaf.io/user": "7",
                    "bioaf.io/type": "jupyter",
                    "bioaf.io/organization": "1",
                    "bioaf.io/managed": "true",
                },
                "ownerReferences": [{"kind": "Pod", "uid": f"pod-uid-{sid}"}],
            },
            "data": {"key.json": ""},
        }
    w = notebook_workload(41, 7, "jupyter", organization_id=1).model_copy(update={"pod_uid": "pod-uid-41"})
    [step] = [s for s in release_steps(core, w) if s.kind == "key_secret"]
    assert step.run().state == "absent"
    assert key_secret_name(41) not in core.secrets and key_secret_name(42) in core.secrets
    held = ResourceRelease(state="terminating")
    gone = ResourceRelease(state="absent")
    assert not WorkloadRelease(pod=gone, service=gone, key_secret=held).complete


@pytest.mark.asyncio
async def test_each_viewer_attempt_mounts_its_own_key_and_a_rotation_never_reaches_a_running_viewer():
    """Attempt a1 deploys with key generation 1; the key rotates; attempt a2 deploys with generation 2. Each
    Deployment mounts its attempt's immutable Secret (owned by the Deployment); nothing is replaced, the shared
    name is never written, and releasing a1 deletes only a1's key Secret."""
    from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_workload
    from app.adapters.kubernetes.connection import ClusterHandle, frozen_config
    from tests.test_interactive_runner_identity import _backend

    core = _KeyCore()
    apps = MagicMock()
    created: dict = {}

    def create_deployment(namespace, body):
        uid = f"dep-uid-{body.metadata.labels['bioaf.io/attempt']}"
        created[body.metadata.labels["bioaf.io/attempt"]] = body
        return SimpleNamespace(metadata=SimpleNamespace(uid=uid, name=body.metadata.name))

    apps.create_namespaced_deployment.side_effect = create_deployment
    provider = KubernetesCellxgeneProvider(session_factory=MagicMock())
    provider._namespace_ready = True
    configs = iter(
        [_cfg(KEY_V1, version="2026-12-19T10:00:00+00:00"), _cfg(KEY_V2, version="2026-12-19T12:00:00+00:00")]
    )
    handle = ClusterHandle(instance="instance-a", core=core, apps=apps, config=frozen_config({}))

    async def current(*a, **kw):
        return next(configs)

    with (
        patch("app.platform.cloud_provider.backend_for", _backend("gke")),
        patch.object(provider, "_acquire", AsyncMock(return_value=handle)),
        patch.object(provider, "_resolve_image", AsyncMock(return_value="img:1")),
        patch.object(provider, "ensure_cellxgene_namespace", AsyncMock()),
        patch("app.adapters.kubernetes.key_secret.staging_config", side_effect=current),
    ):
        deployed = {}
        for attempt in ("a1", "a2"):
            w = viewer_workload(1, attempt=attempt, organization_id=1, cluster_instance="instance-a")
            deployed[attempt] = await provider.deploy(1, "gs://bucket/data.h5ad", "Dataset", workload=w)

    def mounted(attempt):
        [volume] = [v for v in created[attempt].spec.template.spec.volumes if v.name == "gcp-sa"]
        return volume.secret.secret_name

    first, second = mounted("a1"), mounted("a2")
    assert first != second
    assert (_decoded(core.secrets[first]), _decoded(core.secrets[second])) == (KEY_V1, KEY_V2)
    assert core.secrets[first]["immutable"] is True
    assert not [w for w in core.writes if w[0] == "replace"]
    assert "gcp-sa-key" not in core.secrets
    owners = core.secrets[first]["metadata"]["ownerReferences"]
    assert [(o["kind"], o["uid"]) for o in owners] == [("Deployment", "dep-uid-a1")]
    assert core.secrets[first]["metadata"]["labels"]["bioaf.io/attempt"] == "a1"

    apps.read_namespaced_deployment.side_effect = ApiException(status=404)
    core_release = core
    core_release.read_namespaced_service = MagicMock(side_effect=ApiException(status=404))
    core_release.list_namespaced_pod = MagicMock(return_value=SimpleNamespace(items=[]))
    with patch.object(provider, "_acquire", AsyncMock(return_value=handle)):
        # The identity the deploy reported (staging's own), as the attempt's record holds it.
        assert deployed["a1"].key_secret_uid == f"secret-uid-{first}"
        workload = viewer_workload(
            1,
            attempt="a1",
            organization_id=1,
            cluster_instance="instance-a",
            deployment_uid="dep-uid-a1",
            key_secret_uid=deployed["a1"].key_secret_uid,
        )
        release = await provider.release_viewer(workload)
    assert release.key_secret.state == "absent" and release.complete
    assert first not in core.secrets and second in core.secrets


# -- review of 3d73e336 (finding 4): one Secret ownership rule for staging, adoption, attachment, deletion -----


def _session_secret(sid, *, managed=True, owners=()):
    labels = {
        "bioaf.io/session": str(sid),
        "bioaf.io/user": "7",
        "bioaf.io/type": "jupyter",
        "bioaf.io/organization": "1",
    }
    if managed:
        labels["bioaf.io/managed"] = "true"
    return {"metadata": {"labels": labels, "ownerReferences": [dict(o) for o in owners]}, "data": {"key.json": ""}}


@pytest.mark.parametrize("kind", ["key_secret", "secret"])
def test_notebook_cleanup_never_deletes_a_secret_launch_would_refuse(kind):
    """A Secret under the session's name with its labels but not bioAF's (no managed label): staging refuses it,
    so cleanup must too."""
    from app.adapters.notebooks.kubernetes import notebook_workload
    from app.adapters.notebooks.lifecycle import access_secret_name, key_secret_name, release_steps

    core = _KeyCore()
    name = key_secret_name(41) if kind == "key_secret" else access_secret_name(41)
    core.secrets[name] = _session_secret(41, managed=False)
    w = notebook_workload(41, 7, "jupyter", organization_id=1).model_copy(update={"pod_uid": "pod-uid-41"})
    [step] = [s for s in release_steps(core, w) if s.kind == kind]
    assert step.run().state == "blocked"
    assert name in core.secrets


@pytest.mark.parametrize("owner", [{"kind": "Deployment", "uid": "dep-other"}, {"kind": "Pod", "uid": "pod-uid-41"}])
def test_notebook_cleanup_never_deletes_a_secret_owned_by_anything_but_its_recorded_pod(owner):
    from app.adapters.notebooks.kubernetes import notebook_workload
    from app.adapters.notebooks.lifecycle import key_secret_name, release_steps

    core = _KeyCore()
    core.secrets[key_secret_name(41)] = _session_secret(41, owners=[owner])
    w = notebook_workload(41, 7, "jupyter", organization_id=1).model_copy(update={"pod_uid": "pod-uid-other"})
    [step] = [s for s in release_steps(core, w) if s.kind == "key_secret"]
    assert step.run().state == "blocked"
    assert key_secret_name(41) in core.secrets


@pytest.mark.parametrize(
    "owners,managed",
    [([{"kind": "Deployment", "uid": "dep-other"}], True), ([], False), ([{"kind": "Pod", "uid": "p"}], True)],
    ids=["another deployment", "unmanaged", "another kind"],
)
@pytest.mark.asyncio
async def test_viewer_cleanup_never_deletes_a_key_secret_that_is_not_the_attempts(owners, managed):
    """The attempt's key Secret is released only when bioAF's, with the attempt's labels, and owned (if at all)
    by the attempt's recorded Deployment."""
    from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_key_secret_name, viewer_workload
    from app.adapters.kubernetes.connection import ClusterHandle, frozen_config

    core = _KeyCore()
    core.read_namespaced_service = MagicMock(side_effect=ApiException(status=404))
    core.list_namespaced_pod = MagicMock(return_value=SimpleNamespace(items=[]))
    apps = MagicMock()
    apps.read_namespaced_deployment.side_effect = ApiException(status=404)
    w = viewer_workload(1, attempt="a1", organization_id=1, cluster_instance="instance-a", deployment_uid="dep-a1")
    labels = {"bioaf.io/publication": "1", "bioaf.io/attempt": "a1", "bioaf.io/organization": "1"}
    if managed:
        labels["bioaf.io/managed"] = "true"
    name = viewer_key_secret_name(w)
    core.secrets[name] = {"metadata": {"labels": labels, "ownerReferences": owners}, "data": {"key.json": ""}}
    provider = KubernetesCellxgeneProvider(session_factory=MagicMock())
    handle = ClusterHandle(instance="instance-a", core=core, apps=apps, config=frozen_config({}))
    with patch.object(provider, "_acquire", AsyncMock(return_value=handle)):
        release = await provider.release_viewer(w)
    assert release.key_secret.state == "blocked" and name in core.secrets


def test_an_owner_is_attached_only_to_a_secret_that_is_still_the_workloads():
    """Between the create and the owner attachment the Secret under the name was replaced by one that is not
    bioAF's: the attachment refuses it (and patches over the version it verified otherwise)."""
    from app.adapters.kubernetes.key_secret import attach_owner

    core = _KeyCore()
    core.secrets["s"] = _session_secret(41, managed=False)
    owner = {"apiVersion": "v1", "kind": "Pod", "name": "bioaf-notebook-41", "uid": "pod-uid-41"}
    uid = "secret-uid-s"  # the identity staging returned
    assert attach_owner(core, namespace="n", name="s", uid=uid, owned=lambda obj: False, owner=owner) is False
    assert ("patch", "s") not in core.writes
    core.secrets["s"] = _session_secret(41)
    # Review of 28e1ebe2 (finding 4): a Secret that is not the staged object (another UID) is never attached,
    # even when it carries the workload's labels.
    assert attach_owner(core, namespace="n", name="s", uid="staged-uid", owned=lambda obj: True, owner=owner) is False
    assert ("patch", "s") not in core.writes
    assert attach_owner(core, namespace="n", name="s", uid=uid, owned=lambda obj: True, owner=owner) is True
    assert core.secrets["s"]["metadata"]["ownerReferences"] == [owner]
    # Patched only over the version read and the staged UID (both preconditions).
    assert core.secrets["s"]["metadata"]["resourceVersion"] == "1"
    assert core.secrets["s"]["metadata"]["uid"] == uid
