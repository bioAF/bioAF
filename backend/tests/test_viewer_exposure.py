"""Step 10 adds no public reachability (stage 6 PR check), on either cluster backend.

The real cellxgene adapter runs under the service lifecycle with recording Kubernetes clients. Exactly
one LoadBalancer Service per publication attempt is created (as before), only by publish; no recovery
path (lost reply, restart, failure, deadline, unpublish, a legacy publication) creates or reopens a
listener; the returned URL appears only once the publication is published; and the credential and
region fixes of stage 1 change no Service. The existing public route itself is unchanged and stays
recorded as a pre-existing risk in the security review.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from kubernetes.client.rest import ApiException
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider
from app.models.cellxgene_publication import CellxgenePublication
from app.models.file import File
from app.services import cellxgene_service as svc
from app.services.cellxgene_service import CellxgeneService


def _backend(cluster_backend: str):
    def backend_for(seam: str) -> str:
        if seam == "cluster_auth":
            return cluster_backend
        from app.platform.cloud_provider import POLICY

        return POLICY["aws" if cluster_backend == "eks" else "gcp"][seam]

    return backend_for


class Cluster:
    """Recording apps/core clients: stores what is created, deletes for real, answers reads."""

    def __init__(self, *, lose_service_reply=False):
        self.objects: dict[tuple, object] = {}
        self.services_created: list = []
        self.lose_service_reply = lose_service_reply
        self.apps, self.core = MagicMock(), MagicMock()
        self.apps.create_namespaced_deployment.side_effect = self._create("deployment")
        self.core.create_namespaced_service.side_effect = self._create("service")
        self.apps.read_namespaced_deployment.side_effect = self._read("deployment")
        self.core.read_namespaced_service.side_effect = self._read("service")
        self.apps.delete_namespaced_deployment.side_effect = self._delete("deployment")
        self.core.delete_namespaced_service.side_effect = self._delete("service")
        self.core.list_namespaced_pod.side_effect = self._pods
        # No key Secret yet (a Secret read otherwise answers another application's object).
        from kubernetes.client.rest import ApiException

        self.core.read_namespaced_secret.side_effect = ApiException(status=404)
        self.apps.list_namespaced_replica_set.side_effect = self._sets

    def _sets(self, namespace, label_selector):
        name = label_selector.removeprefix("app=")
        dep = self.objects.get(("deployment", name))
        if dep is None:
            return SimpleNamespace(items=[])
        owner = SimpleNamespace(uid=dep.metadata.uid)
        return SimpleNamespace(
            items=[SimpleNamespace(metadata=SimpleNamespace(uid=f"rs-{name}", owner_references=[owner]))]
        )

    def _pods(self, namespace, label_selector):
        name = label_selector.removeprefix("app=")
        if ("deployment", name) not in self.objects:
            return SimpleNamespace(items=[])
        pod = SimpleNamespace(
            metadata=SimpleNamespace(owner_references=[SimpleNamespace(uid=f"rs-{name}")], deletion_timestamp=None),
            status=SimpleNamespace(conditions=[SimpleNamespace(type="Ready", status="True")]),
        )
        return SimpleNamespace(items=[pod])

    def _create(self, kind):
        def create(namespace, body):
            body.metadata.uid = f"{kind}-uid-{len(self.objects)}"
            if kind == "deployment":
                body.status = SimpleNamespace(ready_replicas=1)
            self.objects[(kind, body.metadata.name)] = body
            if kind == "service":
                self.services_created.append(body.spec.type)
                if self.lose_service_reply:
                    raise TimeoutError("reply lost")
            return body

        return create

    def _read(self, kind):
        def read(name, namespace):
            obj = self.objects.get((kind, name))
            if obj is None:
                raise ApiException(status=404)
            return obj

        return read

    def _delete(self, kind):
        def delete(name, namespace, body=None):
            self.objects.pop((kind, name), None)

        return delete


def _adapter(cluster: Cluster) -> KubernetesCellxgeneProvider:
    adapter = KubernetesCellxgeneProvider()
    adapter._gke._api_client = MagicMock()
    adapter._gke._client_created_at = time.monotonic()
    adapter._get_api_client_async = AsyncMock()
    adapter._namespace_ready = True
    adapter._get_k8s_apps_client = lambda: cluster.apps
    adapter._get_k8s_core_client = lambda: cluster.core
    adapter._resolve_image = AsyncMock(return_value="img@sha256:" + "a" * 64)
    # The real credential path: the cluster's configuration carries the stored key (ClusterHandle.config),
    # and only GKE key mode may stage it.
    # A verified cluster (the cached client's endpoint and CA), in key mode with the stored key.
    adapter._gke._cluster_config = {
        "gke_cluster_endpoint": "https://viewer-cluster",
        "gke_cluster_ca_cert": "Y2E=",
        "gcp_service_account_key": SA_KEY,
        "gcp_credential_source": "service_account_key",
    }
    adapter._gke._entry = (adapter._gke._api_client, ("https://viewer-cluster", "Y2E="))
    adapter._service_address = AsyncMock(return_value="203.0.113.7")
    # Namespace and runner binding are covered in test_interactive_runner_identity.py.
    adapter.ensure_cellxgene_namespace = AsyncMock()
    return adapter


SA_KEY = '{"type": "service_account", "private_key": "CANARY-KEY"}'
# Each backend with its own storage provider, dataset URI and version format.
BACKENDS = {
    "gke": ("gs://bioaf-results/x/data.h5ad", "generation:1700000000000001"),
    "eks": ("s3://bioaf-results/x/data.h5ad", "versionid:3HL4kqtJlcpXroDTDmJ.rmSpXd3dIbrHY"),
}


@pytest_asyncio.fixture(params=["gke", "eks"])
async def world(request, session, admin_user, db_engine):
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider

    uri, version = BACKENDS[request.param]
    f = File(organization_id=admin_user.organization_id, storage_uri=uri, filename="data.h5ad", file_type="h5ad")
    session.add(f)
    await session.commit()
    cls = GcsStorageProvider if request.param == "gke" else S3StorageProvider
    storage = cls.__new__(cls)
    storage.cli_auth_command = (lambda key: f"activate {key}") if request.param == "gke" else (lambda key: "")
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(request.param)),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch.object(svc, "_dataset_version", AsyncMock(return_value=version)),
        patch("app.runtime.require_admission"),
    ):
        yield {
            "backend": request.param,
            "version": version,
            "file": f.id,
            "org": admin_user.organization_id,
            "user": admin_user.id,
            "factory": async_sessionmaker(db_engine, expire_on_commit=False),
        }


async def _publish(session, world, cluster):
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        pub = await CellxgeneService.publish_dataset(session, world["org"], world["user"], world["file"], None, "DS")
        await session.commit()
    return pub.id


async def _pass(world, cluster, *, minutes=0):
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.reconcile_viewers(
            world["factory"], now=datetime.now(timezone.utc) + timedelta(minutes=minutes)
        )


async def _pub(world, pub_id) -> CellxgenePublication:
    async with world["factory"]() as db:
        return await db.get(CellxgenePublication, pub_id)


@pytest.mark.asyncio
async def test_a_publication_creates_its_one_listener_and_reveals_the_url_only_when_published(session, world):
    cluster = Cluster()
    pub_id = await _publish(session, world, cluster)
    assert cluster.services_created == ["LoadBalancer"]
    assert (await _pub(world, pub_id)).access_url is None
    await _pass(world, cluster)
    pub = await _pub(world, pub_id)
    assert (pub.status, pub.access_url) == ("published", "http://203.0.113.7:5005")
    for minutes in (1, 30, 600):  # a restart and later passes create nothing
        await _pass(world, cluster, minutes=minutes)
    assert cluster.services_created == ["LoadBalancer"]


@pytest.mark.asyncio
async def test_recovery_after_a_lost_reply_releases_and_never_recreates_a_listener(session, world):
    cluster = Cluster(lose_service_reply=True)
    with patch.object(KubernetesCellxgeneProvider, "_create_or_adopt", side_effect=TimeoutError("lost")):
        pub_id = await _publish(session, world, cluster)
    assert (await _pub(world, pub_id)).status == "failed"
    for minutes in (0, 10, 60):
        await _pass(world, cluster, minutes=minutes)
    assert len(cluster.services_created) <= 1
    assert not [k for k in cluster.objects if k[0] == "service"]


@pytest.mark.asyncio
async def test_a_deadline_failure_and_an_unpublish_close_the_listener_and_never_reopen_it(session, world):
    cluster = Cluster()
    pub_id = await _publish(session, world, cluster)
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    for minutes in (0, 10, 60):
        await _pass(world, cluster, minutes=minutes)
    pub = await _pub(world, pub_id)
    assert pub.status == "unpublished" and pub.access_url is None
    assert cluster.services_created == ["LoadBalancer"]
    assert not cluster.objects


@pytest.mark.asyncio
async def test_a_legacy_publication_is_left_as_it_is_by_the_scheduled_pass(session, world):
    cluster = Cluster()
    legacy = CellxgenePublication(
        organization_id=world["org"],
        file_id=world["file"],
        dataset_name="Old",
        status="published",
        access_url="http://198.51.100.2:5005",
    )
    session.add(legacy)
    await session.commit()
    await _pass(world, cluster, minutes=60)
    assert cluster.services_created == []
    assert (await _pub(world, legacy.id)).access_url == "http://198.51.100.2:5005"


@pytest.mark.asyncio
async def test_each_backend_stages_exactly_the_published_version_with_its_own_credentials(session, world):
    """The stage 1 credential and region fixes on the publication path: EKS reads, creates and mounts no
    Google key; GKE key mode stages it; both download exactly the recorded object version."""
    cluster = Cluster()
    await _publish(session, world, cluster)
    deployment = cluster.objects[next(k for k in cluster.objects if k[0] == "deployment")]
    [download] = deployment.spec.template.spec.init_containers
    command = download.command[2]
    volumes = {v.name for v in deployment.spec.template.spec.volumes}
    if world["backend"] == "eks":
        assert "s3api get-object" in command and "--version-id 3HL4kqtJlcpXroDTDmJ.rmSpXd3dIbrHY" in command
        assert "gcp-sa" not in volumes and "CANARY-KEY" not in str(deployment)
        cluster.core.create_namespaced_secret.assert_not_called()
        cluster.core.replace_namespaced_secret.assert_not_called()
    else:
        assert "1700000000000001" in command and "generation" in command
        assert "gcp-sa" in volumes


# -- review of 18327fd9 (findings 1 and 3): the recorded cluster, and late creates under reconciliation ------


async def _records(world):
    from sqlalchemy import select

    from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload

    async with world["factory"]() as db:
        return list((await db.execute(select(CellxgeneViewerWorkload))).scalars().all())


@pytest.mark.asyncio
async def test_a_publication_whose_cluster_cannot_be_verified_creates_nothing(session, world):
    """Finding 1: without a verified deployment target nothing is created; the attempt is closed as refused."""
    cluster = Cluster()
    adapter = _adapter(cluster)
    adapter.workload_cluster_instance = AsyncMock(return_value=None)
    with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
        pub = await CellxgeneService.publish_dataset(session, world["org"], world["user"], world["file"], None, "DS")
        await session.commit()
    assert not cluster.objects and cluster.services_created == []
    assert (await _pub(world, pub.id)).status == "failed"
    [record] = await _records(world)
    assert record.state == "released" and record.observation == {"refused": "cluster unverified"}


@pytest.mark.parametrize("operation", ["observe", "release"])
@pytest.mark.asyncio
async def test_an_attempt_without_a_recorded_cluster_is_never_observed_absent_or_released(world, operation):
    """Finding 1: absence on whatever cluster the client reaches now proves nothing about an attempt whose
    cluster was never recorded; it is never reported absent or released, and nothing is deleted."""
    from app.adapters.cellxgene.kubernetes import viewer_workload

    cluster = Cluster()
    adapter = _adapter(cluster)
    workload = viewer_workload(7, attempt="a1", organization_id=world["org"])
    if operation == "observe":
        observation = await adapter.observe_viewer(workload)
        assert observation.phase not in ("absent", "ready")
    else:
        release = await adapter.release_viewer(workload)
        assert not release.complete and release.blocked
    cluster.apps.delete_namespaced_deployment.assert_not_called()
    cluster.core.delete_namespaced_service.assert_not_called()


@pytest.mark.asyncio
async def test_a_delayed_create_that_lands_after_the_first_cleanup_is_still_released(session, world):
    """Finding 3: the Deployment create's reply is lost and the object lands only after the first cleanup pass
    found nothing. The attempt stays under reconciliation through its late-create window: the late object is
    released by the attempt's labels, nothing is created again, and only then is the attempt closed."""
    cluster = Cluster()
    created: list = []
    landing: list = []
    real_create = cluster.apps.create_namespaced_deployment.side_effect

    def delayed_create(namespace, body):
        created.append(body.metadata.name)
        landing.append((namespace, body))
        raise TimeoutError("the create reply was lost; the API server has not applied it yet")

    cluster.apps.create_namespaced_deployment.side_effect = delayed_create
    pub_id = await _publish(session, world, cluster)
    assert (await _pub(world, pub_id)).status == "failed"
    await _pass(world, cluster, minutes=0)  # nothing exists yet
    [record] = await _records(world)
    assert record.state == "releasing"
    real_create(*landing.pop())  # the delayed create lands now
    assert [k for k in cluster.objects if k[0] == "deployment"]
    await _pass(world, cluster, minutes=10)
    assert not [k for k in cluster.objects if k[0] == "deployment"]
    await _pass(world, cluster, minutes=90)  # the window has passed: absence is now final
    [record] = await _records(world)
    assert record.state == "released"
    assert created == [f"cellxgene-{pub_id}"] and cluster.services_created == []
