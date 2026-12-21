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
        self.apps.list_namespaced_replica_set.side_effect = self._sets
        # Key Secrets stored, answered (a create returns the object with its UID), attached and deleted for real.
        _secrets_returned(self)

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


# -- review of 3d73e336 (findings 1 and 2): legacy viewers verified then released; creation uncertainty -----


def _list_services(cluster):
    def list_namespaced_service(namespace, label_selector=None):
        return SimpleNamespace(items=[obj for (kind, _), obj in cluster.objects.items() if kind == "service"])

    cluster.core.list_namespaced_service.side_effect = list_namespaced_service


def _legacy_objects(cluster, pub_id, *, deployment=True, service=True, org=None):
    from kubernetes.client import V1Deployment, V1DeploymentStatus, V1ObjectMeta, V1Service, V1ServiceSpec

    name = f"cellxgene-{pub_id}"
    labels = {"bioaf.io/managed": "true", "bioaf.io/publication": str(pub_id)}  # as created before attempts
    if org is not None:
        labels["bioaf.io/organization"] = str(org)
    if deployment:
        cluster.objects[("deployment", name)] = V1Deployment(
            metadata=V1ObjectMeta(name=name, uid="legacy-dep", labels=dict(labels)),
            status=V1DeploymentStatus(ready_replicas=1),
        )
    if service:
        cluster.objects[("service", name)] = V1Service(
            metadata=V1ObjectMeta(name=name, uid="legacy-svc", labels=dict(labels)),
            spec=V1ServiceSpec(selector={"app": name}, type="LoadBalancer"),
        )


async def _legacy_publication(session, world):
    legacy = CellxgenePublication(
        organization_id=world["org"],
        file_id=world["file"],
        dataset_name="Old",
        status="published",
        access_url="http://198.51.100.2:5005",
    )
    session.add(legacy)
    await session.commit()
    return legacy.id


@pytest.mark.parametrize("present", ["both", "deployment only"])
@pytest.mark.asyncio
async def test_unpublishing_a_pre_upgrade_viewer_verifies_then_removes_it(session, world, present):
    """Finding 1: a viewer published before attempts and clusters were recorded is verified on the current
    cluster by the teardown's legacy rule (its Service or Deployment, vouched for by its publication), its
    cluster recorded, and then released normally: nothing public is left and the publication is unpublished."""
    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id, service=present == "both")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    for minutes in (0, 10):
        await _pass(world, cluster, minutes=minutes)
    assert not cluster.objects
    assert (await _pub(world, pub_id)).status == "unpublished"
    [record] = await _records(world)
    assert record.state == "released" and record.cluster_instance


@pytest.mark.parametrize("why", ["organization disagrees", "nothing on this cluster"])
@pytest.mark.asyncio
async def test_unpublishing_a_pre_upgrade_viewer_with_ambiguous_ownership_is_refused(session, world, why):
    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    if why == "organization disagrees":
        _legacy_objects(cluster, pub_id, org=world["org"] + 999)
    before = dict(cluster.objects)
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    await _pass(world, cluster, minutes=0)
    assert cluster.objects == before
    assert (await _pub(world, pub_id)).status != "unpublished"
    [record] = await _records(world)
    assert record.state != "released"


class _CreatorDied(BaseException):
    """The publishing worker dies during the create; its transaction ends with it."""


@pytest.mark.asyncio
async def test_a_create_interrupted_by_a_dying_worker_is_never_released_before_its_late_objects(session, world):
    """Finding 2: the worker dies inside the Deployment create (no outcome recorded); the API server applies the
    create later. The attempt's late-create window was committed before the create, so an Unpublish keeps it
    open until then: the late Deployment is released, nothing is created again, and only then is it closed."""
    cluster = Cluster()
    landing: list = []
    real_create = cluster.apps.create_namespaced_deployment.side_effect

    def dying_create(namespace, body):
        landing.append((namespace, body))
        raise _CreatorDied()

    cluster.apps.create_namespaced_deployment.side_effect = dying_create
    with pytest.raises(_CreatorDied):
        await _publish(session, world, cluster)
    await session.rollback()
    [record] = await _records(world)
    assert record.state == "creating" and record.observation.get("late_create_until")
    pub_id = record.publication_id
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert record.state == "releasing"
    real_create(*landing.pop())  # the create lands after the worker died
    await _pass(world, cluster, minutes=10)
    assert not [k for k in cluster.objects if k[0] == "deployment"]
    await _pass(world, cluster, minutes=90)
    [record] = await _records(world)
    assert record.state == "released" and cluster.services_created == []


@pytest.mark.asyncio
async def test_a_teardown_refuses_while_a_known_create_is_unresolved(session, world):
    """Finding 2: the inventory is empty, but an attempt on the cluster to be destroyed has a create whose
    outcome is unknown (its window is open): its load balancer may still appear, so nothing is destroyed."""
    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    _list_services(cluster)
    cluster.apps.create_namespaced_deployment.side_effect = TimeoutError("the create reply was lost")
    pub_id = await _publish(session, world, cluster)
    assert (await _pub(world, pub_id)).status == "failed"
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        with pytest.raises(svc.ViewerListenerCleanupIncomplete, match="still being created"):
            await svc.release_viewer_listeners(world["factory"], target_instance=target, deadline_seconds=0)
        await svc.reopen_viewer_creation(world["factory"])


# -- review of 8afe6d0b: one viewer identity for adoption, verification, recovery and release --------------


def _store_secrets(cluster):
    """Key Secrets stored, attached (owner patch) and deleted for real, as the cluster would."""
    from kubernetes.client import V1ObjectMeta, V1OwnerReference, V1Secret

    cluster.secrets = {}

    def create(namespace, body):
        name = body["metadata"]["name"]
        if name in cluster.secrets:
            raise ApiException(status=409)
        cluster.secrets[name] = V1Secret(
            metadata=V1ObjectMeta(name=name, uid=f"secret-{name}", labels=dict(body["metadata"]["labels"])),
        )

    def read(name, namespace):
        if name not in cluster.secrets:
            raise ApiException(status=404)
        return cluster.secrets[name]

    def patch(name, namespace, body):
        owners = body["metadata"].get("ownerReferences") or []
        cluster.secrets[name].metadata.owner_references = [
            V1OwnerReference(api_version=o["apiVersion"], kind=o["kind"], name=o["name"], uid=o["uid"]) for o in owners
        ]

    def delete(name, namespace, body=None):
        cluster.secrets.pop(name, None)

    cluster.core.create_namespaced_secret.side_effect = create
    cluster.core.read_namespaced_secret.side_effect = read
    cluster.core.patch_namespaced_secret.side_effect = patch
    cluster.core.delete_namespaced_secret.side_effect = delete


@pytest.mark.parametrize(
    "foreign",
    [{"bioaf.io/organization": "999999"}, {"bioaf.io/attempt": "zz"}],
    ids=["another organization", "an attempt label"],
)
@pytest.mark.asyncio
async def test_legacy_unpublish_never_deletes_a_deployment_that_is_not_the_legacy_viewers(session, world, foreign):
    """Finding 1: the legacy Service verifies, but the Deployment under the name carries another organization's
    label or an attempt label (no legacy object has one): it is not deleted."""
    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id)
    dep = cluster.objects[("deployment", f"cellxgene-{pub_id}")]
    dep.metadata.labels = {**dep.metadata.labels, **foreign}
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    for minutes in (0, 10):
        await _pass(world, cluster, minutes=minutes)
    assert ("deployment", f"cellxgene-{pub_id}") in cluster.objects
    # Review of 7cb40c8d (finding 3): each resource on its own. The verified public Service is removed; the
    # foreign Deployment is kept and the record is left for an operator.
    assert ("service", f"cellxgene-{pub_id}") not in cluster.objects
    [record] = await _records(world)
    assert record.state == "retained"


@pytest.mark.asyncio
async def test_a_repeated_legacy_unpublish_never_deletes_a_replacement(session, world):
    """Finding 1: the first Unpublish records both verified UIDs before deleting; a Deployment that later takes
    the name (another UID) is never deleted by a repeated Unpublish."""
    from kubernetes.client import V1Deployment, V1DeploymentStatus, V1ObjectMeta

    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id)
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert (record.deployment_uid, record.service_uid) == ("legacy-dep", "legacy-svc")
    name = f"cellxgene-{pub_id}"
    cluster.objects[("deployment", name)] = V1Deployment(
        metadata=V1ObjectMeta(
            name=name, uid="replacement", labels={"bioaf.io/managed": "true", "bioaf.io/publication": str(pub_id)}
        ),
        status=V1DeploymentStatus(ready_replicas=1),
    )
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    await _pass(world, cluster, minutes=0)
    assert cluster.objects[("deployment", name)].metadata.uid == "replacement"


@pytest.mark.asyncio
async def test_an_interrupted_create_in_key_mode_is_still_fully_released(session, world):
    """Finding 2: the worker dies during the Service create, after the Deployment (and its attached key Secret)
    were created; the Deployment UID is unrecorded. Unpublish recovers and records the verified Deployment identity
    first, so the attempt's own key Secret is released with its Deployment, and the Service that lands later is
    still released inside the creation window."""
    cluster = Cluster()
    _store_secrets(cluster)
    landing: list = []
    real_create = cluster.core.create_namespaced_service.side_effect

    def dying_create(namespace, body):
        landing.append((namespace, body))
        raise _CreatorDied()

    cluster.core.create_namespaced_service.side_effect = dying_create
    with pytest.raises(_CreatorDied):
        await _publish(session, world, cluster)
    await session.rollback()
    [record] = await _records(world)
    pub_id = record.publication_id
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert record.state == "releasing"
    real_create(*landing.pop())  # the Service lands after the worker died
    for minutes in (10, 90):
        await _pass(world, cluster, minutes=minutes)
    [record] = await _records(world)
    assert not cluster.objects and not cluster.secrets
    assert record.state == "released"


@pytest.mark.asyncio
async def test_a_transient_legacy_verification_failure_is_retried(session, world):
    """Finding 3: the identity read times out once. That is uncertainty, not a conflict: the attempt stays under
    cleanup and the next pass verifies and releases the viewer."""
    cluster = Cluster()
    _list_services(cluster)
    real_read = cluster.core.read_namespaced_service.side_effect
    calls: list = []

    def flaky(name, namespace):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("the identity read timed out")
        return real_read(name, namespace)

    cluster.core.read_namespaced_service.side_effect = flaky
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id)
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert record.state == "releasing"
    for minutes in (0, 10, 20):
        await _pass(world, cluster, minutes=minutes)
    assert not cluster.objects
    # The public status stays as the baseline leaves it after an Unpublish that could not finish (``failed``,
    # review of 7cb40c8d finding 4); the completed cleanup is recorded on the viewer record only.
    assert (await _pub(world, pub_id)).status == "failed"
    [record] = await _records(world)
    assert record.state == "released"


@pytest.mark.asyncio
async def test_a_lost_service_reply_never_adopts_a_service_selecting_other_pods(session, world):
    """Finding 4: the Service create's reply is lost and the Service under the name carries the attempt's labels
    but selects unrelated Pods: it is not adopted, the viewer is never published, and it is not deleted."""
    cluster = Cluster()
    real_create = cluster.core.create_namespaced_service.side_effect

    def create_elsewhere(namespace, body):
        body.spec.selector = {"app": "unrelated"}
        real_create(namespace, body)
        raise TimeoutError("the create reply was lost")

    cluster.core.create_namespaced_service.side_effect = create_elsewhere
    pub_id = await _publish(session, world, cluster)
    for minutes in (0, 10, 90):
        await _pass(world, cluster, minutes=minutes)
    pub = await _pub(world, pub_id)
    assert pub.status != "published" and pub.access_url is None
    assert ("service", f"cellxgene-{pub_id}") in cluster.objects


@pytest.mark.asyncio
async def test_a_teardown_proceeds_once_recovery_proved_every_create_landed(session, world):
    """Finding 5: both creates succeeded but the worker lost its final transaction (UIDs unrecorded, window open).
    Recovery verifies both objects and publishes; that proves creation complete, so the teardown is not refused
    and removes the load balancer."""
    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    _list_services(cluster)
    adapter = _adapter(cluster)
    real_deploy = adapter.deploy

    async def deploy_then_die(*a, **kw):
        await real_deploy(*a, **kw)
        raise _CreatorDied()

    adapter.deploy = deploy_then_die
    with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
        with pytest.raises(_CreatorDied):
            await CellxgeneService.publish_dataset(session, world["org"], world["user"], world["file"], None, "DS")
    await session.rollback()
    [record] = await _records(world)
    pub_id = record.publication_id
    await _pass(world, cluster, minutes=0)
    assert (await _pub(world, pub_id)).status == "published"
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await svc.release_viewer_listeners(
            world["factory"], target_instance=target, deadline_seconds=30, poll_seconds=0
        )
        await svc.reopen_viewer_creation(world["factory"])
    assert not [k for k in cluster.objects if k[0] == "service"]


# -- review of 7cb40c8d: one durable ownership decision per resource, used by every delete ----------------


@pytest.mark.asyncio
async def test_a_slower_worker_never_overwrites_a_recorded_identity_or_deletes_a_replacement(session, world):
    """Finding 1: a worker died during the Service create (the Deployment's UID unrecorded). A slower worker read
    the record then; meanwhile an Unpublish recorded and released the original Deployment and a replacement took
    the name. The slower worker's adoption is a conditional write against the snapshot it read: it loses,
    revalidates against the winning record, and deletes nothing that is not the recorded Deployment."""
    from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
    from kubernetes.client import V1Deployment, V1DeploymentStatus, V1ObjectMeta

    cluster = Cluster()
    landing: list = []

    def dying_create(namespace, body):
        landing.append((namespace, body))
        raise _CreatorDied()

    cluster.core.create_namespaced_service.side_effect = dying_create
    with pytest.raises(_CreatorDied):
        await _publish(session, world, cluster)
    await session.rollback()
    [record] = await _records(world)
    name = record.deployment_name
    original = cluster.objects[("deployment", name)].metadata.uid
    async with world["factory"]() as slow:
        stale = await slow.get(CellxgeneViewerWorkload, record.id)  # read before the identity was recorded
        assert stale.deployment_uid is None
        with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
            await CellxgeneService.unpublish_dataset(session, world["org"], record.publication_id, world["user"])
            await session.commit()
        assert ("deployment", name) not in cluster.objects
        labels = {
            "bioaf.io/managed": "true",
            "bioaf.io/publication": str(record.publication_id),
            "bioaf.io/attempt": record.attempt,
            "bioaf.io/organization": str(world["org"]),
        }
        cluster.objects[("deployment", name)] = V1Deployment(
            metadata=V1ObjectMeta(name=name, uid="replacement", labels=labels),
            status=V1DeploymentStatus(ready_replicas=1),
        )
        await svc._release_verified(slow, _adapter(cluster), stale)
        await slow.commit()
    assert cluster.objects[("deployment", name)].metadata.uid == "replacement"
    [record] = await _records(world)
    assert record.deployment_uid == original


@pytest.mark.asyncio
async def test_a_legacy_viewer_that_had_only_a_service_never_adopts_a_later_deployment(session, world):
    """Finding 2: only the legacy Service existed; it was verified, recorded and released. A Deployment that later
    appears under the name is never adopted by a repeated Unpublish (a legacy viewer is discovered once, when it
    is bound) and is not deleted."""
    from kubernetes.client import V1Deployment, V1DeploymentStatus, V1ObjectMeta

    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id, deployment=False)
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    assert not cluster.objects
    name = f"cellxgene-{pub_id}"
    cluster.objects[("deployment", name)] = V1Deployment(
        metadata=V1ObjectMeta(
            name=name, uid="later", labels={"bioaf.io/managed": "true", "bioaf.io/publication": str(pub_id)}
        ),
        status=V1DeploymentStatus(ready_replicas=1),
    )
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    await _pass(world, cluster, minutes=0)
    assert cluster.objects[("deployment", name)].metadata.uid == "later"
    [record] = await _records(world)
    assert record.deployment_uid is None


@pytest.mark.asyncio
async def test_a_service_is_deleted_only_under_its_persisted_identity_and_never_its_replacement(session, world):
    """Finding 2: a viewer whose UIDs were never recorded (lost replies) and whose Deployment is gone. A transient
    Service read deletes nothing; the next pass records the Service's UID, then deletes exactly it; a Service that
    later takes the name is never deleted."""
    from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload

    cluster = Cluster()
    pub_id = await _publish(session, world, cluster)
    name = f"cellxgene-{pub_id}"
    cluster.objects.pop(("deployment", name))
    async with world["factory"]() as db:
        record = (await db.execute(__import__("sqlalchemy").select(CellxgeneViewerWorkload))).scalars().one()
        record.deployment_uid = record.service_uid = None
        record.state, record.cleanup_cause = "releasing", "failed_launch"
        until = (datetime.now(timezone.utc) + timedelta(minutes=60)).isoformat()
        record.observation = {"late_create_until": until}
        await db.commit()
    real_read = cluster.core.read_namespaced_service.side_effect
    reads: list = []

    def flaky(name, namespace):
        reads.append(1)
        if len(reads) == 1:
            raise TimeoutError("the Service read timed out")
        return real_read(name, namespace)

    cluster.core.read_namespaced_service.side_effect = flaky
    import copy

    template = copy.deepcopy(cluster.objects[("service", name)])
    original = template.metadata.uid
    await _pass(world, cluster, minutes=0)
    assert ("service", name) in cluster.objects  # nothing deleted without a persisted identity
    await _pass(world, cluster, minutes=1)
    [record] = await _records(world)
    assert record.service_uid == original and ("service", name) not in cluster.objects
    replacement = copy.deepcopy(template)
    replacement.metadata.uid = "replacement"
    cluster.objects[("service", name)] = replacement
    await _pass(world, cluster, minutes=2)
    assert cluster.objects[("service", name)].metadata.uid == "replacement"


# -- review of 28e1ebe2: one atomic identity decision, revalidated lifecycle, per-resource obligations -------


async def _legacy_record_unbound(session, world, cluster):
    """A legacy publication whose first Unpublish could not read the cluster: its record exists, unbound."""
    pub_id = await _legacy_publication(session, world)
    adapter = _adapter(cluster)
    adapter.read_viewer_identity = AsyncMock(side_effect=TimeoutError("the identity read timed out"))
    with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert record.state == "releasing" and record.cluster_instance is None
    return pub_id, record


def _legacy_labels(pub_id):
    return {"bioaf.io/managed": "true", "bioaf.io/publication": str(pub_id)}


@pytest.mark.asyncio
async def test_a_stale_worker_never_adopts_an_object_after_another_worker_bound_and_released_the_legacy_viewer(
    session, world
):
    """Finding 1: only the legacy Service existed. A slower worker read the unbound record; another worker then
    bound it (Service only) and released it, and a Deployment later took the name. The slower worker's adoption is
    decided under the record's lock against what it read: the record is bound, so nothing is adopted or deleted."""
    from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload
    from kubernetes.client import V1Deployment, V1DeploymentStatus, V1ObjectMeta

    cluster = Cluster()
    _list_services(cluster)
    pub_id, record = await _legacy_record_unbound(session, world, cluster)
    _legacy_objects(cluster, pub_id, deployment=False)
    async with world["factory"]() as slow:
        stale = await slow.get(CellxgeneViewerWorkload, record.id)
        await slow.commit()
        await _pass(world, cluster, minutes=0)
        [bound] = await _records(world)
        assert bound.state == "released" and bound.cluster_instance and bound.deployment_uid is None
        name = f"cellxgene-{pub_id}"
        cluster.objects[("deployment", name)] = V1Deployment(
            metadata=V1ObjectMeta(name=name, uid="later", labels=_legacy_labels(pub_id)),
            status=V1DeploymentStatus(ready_replicas=1),
        )
        await svc._release_verified(slow, _adapter(cluster), stale)
        await slow.commit()
    assert cluster.objects[("deployment", name)].metadata.uid == "later"
    [record] = await _records(world)
    assert record.deployment_uid is None


@pytest.mark.asyncio
async def test_a_teardown_never_adopts_a_service_for_an_already_bound_legacy_record(session, world):
    """Finding 1: the legacy viewer had only a Deployment; Unpublish bound and released it (no Service UID). A
    Service that later appears with the legacy labels is not the record's: the teardown refuses it (nothing is
    destroyed) and never deletes it."""
    from app.adapters.kubernetes.connection import GkeConnection
    from kubernetes.client import V1ObjectMeta, V1Service, V1ServiceSpec

    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id, service=False)
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert record.state == "released" and record.service_uid is None
    name = f"cellxgene-{pub_id}"
    cluster.objects[("service", name)] = V1Service(
        metadata=V1ObjectMeta(name=name, uid="replacement", labels=_legacy_labels(pub_id)),
        spec=V1ServiceSpec(selector={"app": name}, type="LoadBalancer"),
    )
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        with pytest.raises(svc.ViewerListenerCleanupIncomplete):
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=30, poll_seconds=0
            )
        await svc.reopen_viewer_creation(world["factory"])
    assert cluster.objects[("service", name)].metadata.uid == "replacement"
    [record] = await _records(world)
    assert record.service_uid is None


async def _creator_died_after_deploy(session, world, cluster):
    """Both creates landed, then the worker died before recording them (UIDs unrecorded, creation window open)."""
    adapter = _adapter(cluster)
    real_deploy = adapter.deploy

    async def deploy_then_die(*a, **kw):
        await real_deploy(*a, **kw)
        raise _CreatorDied()

    adapter.deploy = deploy_then_die
    with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
        with pytest.raises(_CreatorDied):
            await CellxgeneService.publish_dataset(session, world["org"], world["user"], world["file"], None, "DS")
    await session.rollback()
    [record] = await _records(world)
    assert record.state == "creating" and record.deployment_uid is None
    return record


@pytest.mark.asyncio
async def test_a_file_deleted_while_identity_is_recorded_keeps_its_healthy_viewer(session, world):
    """Finding 2: recording the identity commits, which releases the reconciliation's lock. A File deletion then
    retains the healthy viewer; the delayed observation must not turn that into a failed-launch cleanup, and the
    next pass must not delete it."""
    import asyncio

    from sqlalchemy import delete, update

    cluster = Cluster()
    record = await _creator_died_after_deploy(session, world, cluster)
    pub_id = record.publication_id

    async def delete_the_file():
        async with world["factory"]() as db:
            await svc.retain_viewers_of_deleted_file(db, world["file"], world["org"])
            await db.execute(delete(CellxgenePublication).where(CellxgenePublication.file_id == world["file"]))
            await db.execute(update(File).where(File.id == world["file"]).values(deleted_at=datetime.now(timezone.utc)))
            await db.commit()

    adapter = _adapter(cluster)
    real_observe = adapter.observe_viewer
    deletion: list = []

    async def observe_while_the_file_is_deleted(workload):
        task = asyncio.ensure_future(delete_the_file())
        deletion.append(task)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=1)
        except asyncio.TimeoutError:
            pass  # it waits for the reconciliation's lock: applied after this pass commits
        return await real_observe(workload)

    adapter.observe_viewer = observe_while_the_file_is_deleted
    with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
        await CellxgeneService.reconcile_viewers(
            world["factory"], now=datetime.now(timezone.utc) + timedelta(minutes=10)
        )
    await deletion[0]
    [record] = await _records(world)
    assert record.state == "retained" and record.publication_deleted_at is not None
    await _pass(world, cluster, minutes=20)
    assert ("deployment", f"cellxgene-{pub_id}") in cluster.objects
    assert ("service", f"cellxgene-{pub_id}") in cluster.objects


@pytest.mark.asyncio
async def test_a_failed_launch_cleanup_is_set_only_when_its_guarded_transition_applies(session, world):
    """Finding 2: the deadline passed without readiness, but the publication is no longer publishing (another
    worker published it): the guarded transition does not apply, so no failed-launch cleanup is recorded and the
    viewer is not deleted."""
    from sqlalchemy import update

    cluster = Cluster()
    pub_id = await _publish(session, world, cluster)
    cluster.core.list_namespaced_pod.side_effect = lambda namespace, label_selector: SimpleNamespace(items=[])
    async with world["factory"]() as db:
        await db.execute(
            update(CellxgenePublication)
            .where(CellxgenePublication.id == pub_id)
            .values(status="published", access_url="http://203.0.113.7:5005")
        )
        await db.commit()
    await _pass(world, cluster, minutes=10)
    [record] = await _records(world)
    assert record.state != "releasing" and record.cleanup_cause is None
    await _pass(world, cluster, minutes=20)
    assert ("deployment", f"cellxgene-{pub_id}") in cluster.objects
    assert ("service", f"cellxgene-{pub_id}") in cluster.objects


@pytest.mark.asyncio
async def test_an_unreadable_key_secret_never_holds_back_a_verified_service_and_deployment(session, world):
    """Finding 3: the attempt's identity was never recorded and its key Secret cannot be read. The Service and the
    Deployment are verified and released on their own; the Secret's obligation stays open (retried)."""
    cluster = Cluster()
    record = await _creator_died_after_deploy(session, world, cluster)
    cluster.core.read_namespaced_secret.side_effect = TimeoutError("the Secret read timed out")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], record.publication_id, world["user"])
        await session.commit()
    await _pass(world, cluster, minutes=0)
    assert not [k for k in cluster.objects if k[0] in ("service", "deployment")]
    [record] = await _records(world)
    assert record.state == "releasing" and record.deployment_uid and record.service_uid


@pytest.mark.asyncio
async def test_a_foreign_deployment_never_abandons_retries_for_a_verified_service(session, world):
    """Finding 3: the legacy Deployment is another organization's (a permanent conflict) and the verified Service's
    delete fails once. The Service's obligation is kept and retried; only then is the record left for an
    operator, with the foreign Deployment untouched."""
    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id)
    name = f"cellxgene-{pub_id}"
    dep = cluster.objects[("deployment", name)]
    dep.metadata.labels = {**dep.metadata.labels, "bioaf.io/organization": "999999"}
    real_delete = cluster.core.delete_namespaced_service.side_effect
    deletes: list = []

    def flaky_delete(name, namespace, body=None):
        deletes.append(1)
        if len(deletes) == 1:
            raise TimeoutError("the delete timed out")
        return real_delete(name, namespace, body)

    cluster.core.delete_namespaced_service.side_effect = flaky_delete
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert record.state == "releasing"
    for minutes in (0, 10):
        await _pass(world, cluster, minutes=minutes)
    assert ("service", name) not in cluster.objects
    assert cluster.objects[("deployment", name)].metadata.uid == "legacy-dep"
    [record] = await _records(world)
    assert record.state == "retained"


def _secrets_returned(cluster):
    """As the API server answers: a create returns the stored Secret (with its UID)."""
    _store_secrets(cluster)
    store = cluster.core.create_namespaced_secret.side_effect

    def create(namespace, body):
        store(namespace, body)
        return cluster.secrets[body["metadata"]["name"]]

    cluster.core.create_namespaced_secret.side_effect = create


@pytest.mark.asyncio
async def test_a_key_secret_whose_owner_could_not_be_attached_is_still_released_under_its_staged_identity(
    session, world
):
    """Finding 4: a read right after staging times out and the owner attachment fails. The staged Secret's identity
    comes from staging itself (the create's answer), is recorded with the attempt, and Unpublish releases it: no
    credential-bearing Secret is left."""
    if world["backend"] != "gke":
        pytest.skip("only GKE key mode stages a key Secret")
    cluster = Cluster()
    _secrets_returned(cluster)
    real_read = cluster.core.read_namespaced_secret.side_effect
    reads: list = []

    def flaky_read(name, namespace):
        reads.append(1)
        if len(reads) == 1:
            raise TimeoutError("the Secret read timed out")
        return real_read(name, namespace)

    cluster.core.read_namespaced_secret.side_effect = flaky_read
    cluster.core.patch_namespaced_secret.side_effect = TimeoutError("the owner patch timed out")
    pub_id = await _publish(session, world, cluster)
    assert cluster.secrets
    [record] = await _records(world)
    assert record.key_secret_uid == next(iter(cluster.secrets.values())).metadata.uid
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    await _pass(world, cluster, minutes=0)
    assert not cluster.secrets


@pytest.mark.asyncio
async def test_a_key_secret_replaced_before_owner_attachment_never_receives_the_deployments_owner(session, world):
    """Finding 4: the staged Secret is replaced (another UID, the same labels) before the Deployment's owner is
    attached. The attachment is bound to the staged identity: the replacement never gets the owner reference."""
    from kubernetes.client import V1ObjectMeta, V1Secret

    if world["backend"] != "gke":
        pytest.skip("only GKE key mode stages a key Secret")
    cluster = Cluster()
    _secrets_returned(cluster)
    real_create = cluster.apps.create_namespaced_deployment.side_effect

    def replace_then_create(namespace, body):
        [(name, staged)] = cluster.secrets.items()
        cluster.secrets[name] = V1Secret(
            metadata=V1ObjectMeta(name=name, uid="replacement", labels=dict(staged.metadata.labels))
        )
        return real_create(namespace, body)

    cluster.apps.create_namespaced_deployment.side_effect = replace_then_create
    await _publish(session, world, cluster)
    [replacement] = cluster.secrets.values()
    assert replacement.metadata.uid == "replacement"
    assert not replacement.metadata.owner_references


@pytest.mark.parametrize("strict", [None, False], ids=["default", "explicitly label-only"])
@pytest.mark.asyncio
async def test_the_bal_release_never_deletes_by_labels_alone(session, world, strict):
    """Finding 5: the provider's release, called directly with a verified cluster but no recorded UIDs, deletes
    nothing (delete authority is the recorded identity, at the destructive boundary itself)."""
    from app.adapters.cellxgene.kubernetes import viewer_workload

    cluster = Cluster()
    pub_id = await _publish(session, world, cluster)
    [record] = await _records(world)
    extra = {} if strict is None else {"strict": strict}
    workload = viewer_workload(
        pub_id,
        attempt=record.attempt,
        organization_id=world["org"],
        cluster_instance=record.cluster_instance,
        **extra,
    )
    before = set(cluster.objects)
    release = await _adapter(cluster).release_viewer(workload)
    assert set(cluster.objects) == before
    assert not release.complete and release.unrecorded


@pytest.mark.asyncio
async def test_the_compatibility_teardown_reports_stopped_only_after_a_confirmed_release(session, world):
    """Finding 5: the compatibility teardown, with a strict workload whose UIDs are not recorded, releases nothing;
    it must not report STOPPED while both resources remain."""
    from app.adapters.cellxgene.kubernetes import viewer_workload

    cluster = Cluster()
    pub_id = await _publish(session, world, cluster)
    [record] = await _records(world)
    workload = viewer_workload(
        pub_id,
        attempt=record.attempt,
        organization_id=world["org"],
        cluster_instance=record.cluster_instance,
        strict=True,
    )
    with pytest.raises(RuntimeError):
        await _adapter(cluster).teardown(pub_id, workload=workload)
    assert ("deployment", f"cellxgene-{pub_id}") in cluster.objects


# -- review of 14e54543: one ownership contract through partial launches, discovery and release ----------------


def _replace(cluster, kind, name, uid):
    """Another object takes the name: the same labels and selector, another UID (as a replacement would)."""
    import copy

    replacement = copy.deepcopy(cluster.objects[(kind, name)])
    replacement.metadata.uid = uid
    replacement.metadata.owner_references = None
    cluster.objects[(kind, name)] = replacement


def _replace_secret(cluster, uid):
    from kubernetes.client import V1ObjectMeta, V1Secret

    [(name, staged)] = cluster.secrets.items()
    cluster.secrets[name] = V1Secret(metadata=V1ObjectMeta(name=name, uid=uid, labels=dict(staged.metadata.labels)))
    return name


@pytest.mark.parametrize("failing", ["service", "deployment"])
@pytest.mark.asyncio
async def test_a_partial_launch_keeps_the_identities_it_created_and_never_deletes_a_replacement(
    session, world, failing
):
    """Finding 1: a create after the first fails (the Service, or the Deployment after the key Secret). What the API
    server returned is the attempt's recorded identity (a typed BAL result), so recovery never adopts and deletes a
    replacement Deployment or a replacement key Secret under the same labels."""
    if failing == "deployment" and world["backend"] != "gke":
        pytest.skip("only GKE key mode creates something (the key Secret) before the Deployment")
    cluster = Cluster()
    refused = ApiException(status=500)
    if failing == "service":
        cluster.core.create_namespaced_service.side_effect = refused
    else:
        cluster.apps.create_namespaced_deployment.side_effect = refused
    pub_id = await _publish(session, world, cluster)
    name = f"cellxgene-{pub_id}"
    [record] = await _records(world)
    if failing == "service":
        assert record.deployment_uid == cluster.objects[("deployment", name)].metadata.uid
    if world["backend"] == "gke":
        assert record.key_secret_uid == next(iter(cluster.secrets.values())).metadata.uid
        _replace_secret(cluster, "replacement-secret")
    if failing == "service":
        _replace(cluster, "deployment", name, "replacement-deployment")
    for minutes in (0, 10, 90):
        await _pass(world, cluster, minutes=minutes)
    if failing == "service":
        assert cluster.objects[("deployment", name)].metadata.uid == "replacement-deployment"
    if world["backend"] == "gke":
        assert [s.metadata.uid for s in cluster.secrets.values()] == ["replacement-secret"]
    assert cluster.services_created == []


@pytest.mark.asyncio
async def test_a_partial_launch_still_releases_what_it_created(session, world):
    """Finding 1, the other half: the Deployment and key Secret it created are released under the identities the
    API server returned (no label discovery needed), and the attempt is released once nothing can still land."""
    cluster = Cluster()
    cluster.core.create_namespaced_service.side_effect = ApiException(status=500)
    pub_id = await _publish(session, world, cluster)
    adapter = _adapter(cluster)
    adapter.read_viewer_identity = AsyncMock(side_effect=TimeoutError("discovery is not needed"))
    with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
        await CellxgeneService.reconcile_viewers(world["factory"], now=datetime.now(timezone.utc))
    assert ("deployment", f"cellxgene-{pub_id}") not in cluster.objects
    assert not getattr(cluster, "secrets", {})


@pytest.mark.asyncio
async def test_discovery_eligibility_is_decided_on_the_clock_after_the_cluster_read(session, world):
    """Finding 3: the creation window closes while the identity read is in flight and a Service appears meanwhile.
    Eligibility is decided under the record's lock on the clock as it is then: nothing is adopted, so the late
    Service (never this attempt's to delete) is left in place."""
    clock = [datetime.now(timezone.utc)]
    with patch.object(svc, "_now", lambda: clock[0]):
        cluster = Cluster()
        record = await _creator_died_after_deploy(session, world, cluster)
        name = f"cellxgene-{record.publication_id}"
        late = cluster.objects.pop(("service", name))
        adapter = _adapter(cluster)
        real_read = adapter.read_viewer_identity

        async def slow_read(workload):
            clock[0] = clock[0] + svc.LATE_CREATE_WINDOW + timedelta(minutes=5)
            late.metadata.uid = "after-the-deadline"
            cluster.objects[("service", name)] = late
            return await real_read(workload)

        adapter.read_viewer_identity = slow_read
        with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
            await CellxgeneService.unpublish_dataset(session, world["org"], record.publication_id, world["user"])
            await session.commit()
    assert cluster.objects[("service", name)].metadata.uid == "after-the-deadline"
    [record] = await _records(world)
    assert record.service_uid is None


@pytest.mark.parametrize("then", ["teardown", "unpublish"])
@pytest.mark.asyncio
async def test_a_teardown_that_refuses_a_replaced_service_records_no_authority_over_it(session, world, then):
    """Finding 3: between the teardown's inventory and its verification the legacy Service is replaced. The teardown
    refuses (nothing destroyed) and the rejected observation is never recorded, so neither a later teardown nor an
    Unpublish deletes the replacement."""
    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id)
    name = f"cellxgene-{pub_id}"
    listings: list = []

    def list_then_replace(namespace, label_selector=None):
        listed = SimpleNamespace(items=[o for (k, _), o in cluster.objects.items() if k == "service"])
        listings.append(1)
        if len(listings) == 1:
            listed = SimpleNamespace(items=[__import__("copy").deepcopy(o) for o in listed.items])
            _replace(cluster, "service", name, "replacement")
        return listed

    cluster.core.list_namespaced_service.side_effect = list_then_replace
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        with pytest.raises(svc.ViewerListenerCleanupIncomplete):
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
            )
        await svc.reopen_viewer_creation(world["factory"])
    assert all(r.service_uid != "replacement" for r in await _records(world))
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        if then == "teardown":
            with pytest.raises(svc.ViewerListenerCleanupIncomplete):
                await svc.release_viewer_listeners(
                    world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
                )
            await svc.reopen_viewer_creation(world["factory"])
        else:
            await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
            await session.commit()
    await _pass(world, cluster, minutes=0)
    assert cluster.objects[("service", name)].metadata.uid == "replacement"


@pytest.mark.parametrize("service", ["late", "unrecorded"])
@pytest.mark.asyncio
async def test_a_foreign_deployment_never_ends_the_recovery_of_the_public_service(session, world, service):
    """Finding 4: inside the creation window the Deployment under the name is another organization's (a permanent
    conflict) while the attempt's Service lands late, or could not be read when discovery ran. The Service's own
    obligation stays open: it is identified and released, and only then is the record left for an operator."""
    cluster = Cluster()
    record = await _creator_died_after_deploy(session, world, cluster)
    name = f"cellxgene-{record.publication_id}"
    dep = cluster.objects[("deployment", name)]
    dep.metadata.labels = {**dep.metadata.labels, "bioaf.io/organization": "999999"}
    real_read = cluster.core.read_namespaced_service.side_effect
    if service == "late":
        landing = cluster.objects.pop(("service", name))
    else:
        reads: list = []

        def first_read_fails(name, namespace):
            reads.append(1)
            if len(reads) == 1:
                raise TimeoutError("the Service read timed out")
            return real_read(name, namespace)

        cluster.core.read_namespaced_service.side_effect = first_read_fails
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], record.publication_id, world["user"])
        await session.commit()
    [record] = await _records(world)
    assert record.state == "releasing"
    if service == "late":
        cluster.objects[("service", name)] = landing
    await _pass(world, cluster, minutes=10)
    assert ("service", name) not in cluster.objects
    await _pass(world, cluster, minutes=90)
    [record] = await _records(world)
    assert record.state == "retained"
    assert cluster.objects[("deployment", name)].metadata.uid == dep.metadata.uid


@pytest.mark.asyncio
async def test_an_unreadable_legacy_deployment_never_holds_back_its_identifiable_public_service(session, world):
    """Finding 4: the legacy Deployment cannot be read, the legacy Service is verifiable. The Service is bound and
    released on its own; the Deployment stays owed and is identified and released once it can be read."""
    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id)
    name = f"cellxgene-{pub_id}"
    real_read = cluster.apps.read_namespaced_deployment.side_effect
    cluster.apps.read_namespaced_deployment.side_effect = TimeoutError("the Deployment read timed out")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
        await session.commit()
    await _pass(world, cluster, minutes=0)
    assert ("service", name) not in cluster.objects
    assert ("deployment", name) in cluster.objects
    [record] = await _records(world)
    assert record.state == "releasing"
    cluster.apps.read_namespaced_deployment.side_effect = real_read
    await _pass(world, cluster, minutes=1)
    assert ("deployment", name) not in cluster.objects
    [record] = await _records(world)
    assert record.state == "released"


@pytest.mark.parametrize("operation", ["unpublish", "file deletion", "teardown"])
@pytest.mark.asyncio
async def test_concurrent_legacy_record_creation_converges_on_one_record(session, world, operation):
    """Finding 6: another operation (an Unpublish) has inserted the legacy record and not committed yet. This
    operation's own creation waits for it, then works on the winning record: no integrity error, one record."""
    import asyncio

    from app.adapters.kubernetes.connection import GkeConnection
    from app.models.cellxgene_viewer_workload import CellxgeneViewerWorkload

    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id, org=world["org"])
    other = world["factory"]()
    other.add(
        CellxgeneViewerWorkload(
            organization_id=world["org"],
            publication_id=pub_id,
            attempt=svc.LEGACY_ATTEMPT,
            namespace="bioaf-cellxgene",
            deployment_name=f"cellxgene-{pub_id}",
            service_name=f"cellxgene-{pub_id}",
            state="releasing",
            cleanup_cause="unpublish",
        )
    )
    await other.flush()

    async def run():
        with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
            if operation == "unpublish":
                async with world["factory"]() as db:
                    await CellxgeneService.unpublish_dataset(db, world["org"], pub_id, world["user"])
                    await db.commit()
            elif operation == "file deletion":
                async with world["factory"]() as db:
                    await svc.retain_viewers_of_deleted_file(db, world["file"], world["org"])
                    await db.commit()
            else:
                target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
                try:
                    await svc.release_viewer_listeners(
                        world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
                    )
                except svc.ViewerListenerCleanupIncomplete:
                    pass
                await svc.reopen_viewer_creation(world["factory"])

    task = asyncio.ensure_future(run())
    await asyncio.sleep(0.5)
    await other.commit()
    await other.close()
    await asyncio.wait_for(task, timeout=30)
    records = await _records(world)
    assert len(records) == 1 and records[0].attempt == svc.LEGACY_ATTEMPT


# -- review of 06db1679 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("then", ["teardown", "unpublish"])
@pytest.mark.parametrize("verification", ["timeout", "gone"])
@pytest.mark.asyncio
async def test_an_inconclusive_teardown_verification_never_lets_a_later_service_be_authorized(
    session, world, verification, then
):
    """Finding 3: the teardown's inventory lists the legacy viewer's Service A; its verification then times out, or
    finds A gone. The teardown refuses, and its observation of A stays a constraint on discovery: once Service B
    takes the name, neither a retried teardown nor an Unpublish adopts or deletes B."""
    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id)
    name = f"cellxgene-{pub_id}"
    real_read = cluster.core.read_namespaced_service.side_effect
    first: list = []

    def list_services(namespace, label_selector=None):
        listed = SimpleNamespace(
            items=[__import__("copy").deepcopy(o) for (k, _), o in cluster.objects.items() if k == "service"]
        )
        if not first:
            first.append(True)
            if verification == "gone":
                cluster.objects.pop(("service", name))
            else:

                def times_out(name, namespace):
                    cluster.core.read_namespaced_service.side_effect = real_read
                    raise TimeoutError("the Service read timed out")

                cluster.core.read_namespaced_service.side_effect = times_out
        return listed

    cluster.core.list_namespaced_service.side_effect = list_services
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        try:
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
            )
            # A Service already gone when the inventory is listed again under the locks leaves nothing to wait for.
            assert verification == "gone"
        except svc.ViewerListenerCleanupIncomplete:
            pass
        await svc.reopen_viewer_creation(world["factory"])
    assert all(r.service_uid is None for r in await _records(world))
    # Service B takes the name.
    if verification == "gone":
        from kubernetes.client import V1ObjectMeta, V1Service, V1ServiceSpec

        labels = {"bioaf.io/managed": "true", "bioaf.io/publication": str(pub_id)}
        cluster.objects[("service", name)] = V1Service(
            metadata=V1ObjectMeta(name=name, uid="replacement", labels=labels),
            spec=V1ServiceSpec(selector={"app": name}, type="LoadBalancer"),
        )
    else:
        _replace(cluster, "service", name, "replacement")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        if then == "teardown":
            with pytest.raises(svc.ViewerListenerCleanupIncomplete):
                await svc.release_viewer_listeners(
                    world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
                )
            await svc.reopen_viewer_creation(world["factory"])
        else:
            await CellxgeneService.unpublish_dataset(session, world["org"], pub_id, world["user"])
            await session.commit()
    await _pass(world, cluster, minutes=0)
    assert ("service", name) in cluster.objects, "the replacement Service was deleted"
    assert cluster.objects[("service", name)].metadata.uid == "replacement"
    assert all(r.service_uid != "replacement" for r in await _records(world))


@pytest.mark.asyncio
async def test_a_legacy_unpublish_and_file_deletion_at_once_never_deadlock(session, world):
    """Finding 5: an Unpublish has inserted the legacy viewer record (holding it) and goes on to update the
    publication; meanwhile the File's deletion reaches its own legacy record creation. Both complete operations,
    their publication updates and the File deletion's row removal included, finish with one record and no deadlock:
    every caller takes the same publication-level lock before deciding on or creating a legacy record."""
    import asyncio

    from app.services.file_service import FileService

    cluster = Cluster()
    _list_services(cluster)
    pub_id = await _legacy_publication(session, world)
    _legacy_objects(cluster, pub_id, org=world["org"])
    inserted, deleting = asyncio.Event(), asyncio.Event()
    create = svc._legacy_record_for

    async def interleaved(db, publication_id, organization_id, *, state, observation=None):
        if state == "retained":  # the File deletion: it is about to create the record
            deleting.set()
            return await create(db, publication_id, organization_id, state=state, observation=observation)
        record = await create(db, publication_id, organization_id, state=state, observation=observation)
        inserted.set()  # the Unpublish holds its uncommitted record; the File deletion runs now
        try:
            await asyncio.wait_for(deleting.wait(), timeout=2)
        except TimeoutError:
            pass  # the File deletion waits for this Unpublish before it creates anything
        return record

    errors: list = []

    async def unpublish():
        try:
            async with world["factory"]() as db:
                await CellxgeneService.unpublish_dataset(db, world["org"], pub_id, world["user"])
                await db.commit()
        except Exception as exc:  # a deadlock victim
            errors.append(("unpublish", type(exc).__name__, str(exc)[:200]))

    from tests.support.object_store import recording_store

    store = recording_store()
    async with world["factory"]() as db:
        store.put((await db.get(File, world["file"])).storage_uri, b"h5")

    async def delete_file():
        await inserted.wait()
        try:
            async with world["factory"]() as db:
                with patch("app.adapters.registry.get_storage_adapter", return_value=store):
                    await FileService.delete_file_record(db, world["file"], world["org"], world["user"])
                await db.commit()
        except Exception as exc:
            errors.append(("file deletion", type(exc).__name__, str(exc)[:200]))

    with (
        patch.object(svc, "_legacy_record_for", interleaved),
        patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)),
    ):
        await asyncio.wait_for(asyncio.gather(unpublish(), delete_file()), timeout=60)
    assert errors == []
    records = await _records(world)
    assert len(records) == 1 and records[0].attempt == svc.LEGACY_ATTEMPT
    assert records[0].publication_deleted_at is not None
    async with world["factory"]() as db:
        assert await db.get(CellxgenePublication, pub_id) is None


# -- review of 1a358662 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("then", ["teardown", "unpublish"])
@pytest.mark.asyncio
async def test_a_teardown_records_its_whole_inventory_before_verifying_any_of_it(session, world, then):
    """Finding 2: two legacy viewers are listed; verification of the first times out, so the teardown stops before
    reaching the second. The second's listed Service was still recorded as observed before anything was verified:
    once a replacement takes its name (labels preserved), neither a retried teardown nor an Unpublish adopts or
    deletes it."""
    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    first = await _legacy_publication(session, world)
    second = await _legacy_publication(session, world)
    _legacy_objects(cluster, first)
    _legacy_objects(cluster, second)
    second_name = f"cellxgene-{second}"
    cluster.objects[("service", second_name)].metadata.uid = "second-svc"
    cluster.objects[("deployment", second_name)].metadata.uid = "second-dep"
    _list_services(cluster)
    real_read = cluster.core.read_namespaced_service.side_effect

    timed_out: list = []

    def first_read_times_out(name, namespace):
        if name == f"cellxgene-{first}" and not timed_out:
            timed_out.append(name)  # only the first teardown's verification times out; its retry reaches both
            raise TimeoutError("the Service read timed out")
        return real_read(name, namespace)

    cluster.core.read_namespaced_service.side_effect = first_read_times_out
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        with pytest.raises(svc.ViewerListenerCleanupIncomplete):
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
            )
        await svc.reopen_viewer_creation(world["factory"])
    _replace(cluster, "service", second_name, "replacement")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        if then == "teardown":
            with pytest.raises(svc.ViewerListenerCleanupIncomplete):
                await svc.release_viewer_listeners(
                    world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
                )
            await svc.reopen_viewer_creation(world["factory"])
        else:
            await CellxgeneService.unpublish_dataset(session, world["org"], second, world["user"])
            await session.commit()
    await _pass(world, cluster, minutes=0)
    assert ("service", second_name) in cluster.objects, "the replacement Service was deleted"
    assert cluster.objects[("service", second_name)].metadata.uid == "replacement"


# -- review of f421e1f9 ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unpublish_overlapping_a_teardowns_inventory_never_deletes_a_replacement(session, world):
    """Finding 2: while the teardown records its inventory (two legacy viewers), the second viewer's Service is
    replaced and an Unpublish of it runs at once. The inventory is listed and recorded under the publications' locks,
    which every discovery takes first: the Unpublish waits, then meets the recorded observation and never adopts or
    deletes the replacement."""
    import asyncio

    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    first = await _legacy_publication(session, world)
    second = await _legacy_publication(session, world)
    _legacy_objects(cluster, first)
    _legacy_objects(cluster, second)
    second_name = f"cellxgene-{second}"
    cluster.objects[("service", second_name)].metadata.uid = "second-svc"
    cluster.objects[("deployment", second_name)].metadata.uid = "second-dep"
    _list_services(cluster)
    remember = svc._remember_observed
    unpublishing: list = []

    async def unpublish_second():
        async with world["factory"]() as db:
            await CellxgeneService.unpublish_dataset(db, world["org"], second, world["user"])
            await db.commit()

    async def overlapped(db, record, expect, **kwargs):
        await remember(db, record, expect, **kwargs)
        if record.publication_id == first and not unpublishing:
            # Mid-inventory: the second Service is replaced and an Unpublish of it starts now.
            _replace(cluster, "service", second_name, "replacement")
            unpublishing.append(asyncio.ensure_future(unpublish_second()))
            await asyncio.sleep(1.0)

    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with (
        patch.object(svc, "_remember_observed", overlapped),
        patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)),
    ):
        with pytest.raises(svc.ViewerListenerCleanupIncomplete):
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
            )
        await asyncio.wait_for(asyncio.gather(*unpublishing), timeout=30)
        await svc.reopen_viewer_creation(world["factory"])
        await _pass(world, cluster, minutes=0)
    assert unpublishing, "the Unpublish never overlapped the inventory"
    assert ("service", second_name) in cluster.objects, "the replacement Service was deleted"
    assert cluster.objects[("service", second_name)].metadata.uid == "replacement"


# -- review of 0f33f14c ---------------------------------------------------------------------------------------


async def _two_legacy_viewers(session, world, cluster):
    first = await _legacy_publication(session, world)
    second = await _legacy_publication(session, world)
    _legacy_objects(cluster, first)
    _legacy_objects(cluster, second)
    name = f"cellxgene-{second}"
    cluster.objects[("service", name)].metadata.uid = "second-svc"
    cluster.objects[("deployment", name)].metadata.uid = "second-dep"
    return first, second


def _services(cluster):
    import copy

    return SimpleNamespace(items=[copy.deepcopy(o) for (k, _), o in cluster.objects.items() if k == "service"])


@pytest.mark.asyncio
async def test_an_unpublish_during_the_teardowns_first_inventory_read_never_deletes_a_replacement(session, world):
    """Finding 1: while the teardown's inventory is being read, the second viewer's Service is replaced and an
    Unpublish of it starts. Discovery is coordinated before the inventory read: the Unpublish waits, then meets the
    recorded observation; the replacement is never adopted or deleted."""
    import asyncio

    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    _first, second = await _two_legacy_viewers(session, world, cluster)
    name = f"cellxgene-{second}"
    unpublishing: list = []

    async def unpublish_second():
        async with world["factory"]() as db:
            await CellxgeneService.unpublish_dataset(db, world["org"], second, world["user"])
            await db.commit()

    loop = asyncio.get_running_loop()

    def list_during_unpublish(namespace, label_selector=None):
        listed = _services(cluster)
        if not unpublishing:
            _replace(cluster, "service", name, "replacement")
            unpublishing.append(asyncio.run_coroutine_threadsafe(unpublish_second(), loop))
            __import__("time").sleep(1.0)
        return listed

    cluster.core.list_namespaced_service.side_effect = list_during_unpublish
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        try:
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
            )
        except svc.ViewerListenerCleanupIncomplete:
            pass
        await asyncio.wait_for(asyncio.wrap_future(unpublishing[0]), timeout=30)
        await svc.reopen_viewer_creation(world["factory"])
        await _pass(world, cluster, minutes=0)
    assert ("service", name) in cluster.objects, "the replacement Service was deleted"
    assert cluster.objects[("service", name)].metadata.uid == "replacement"


@pytest.mark.parametrize("then", ["teardown", "unpublish"])
@pytest.mark.parametrize("second_read", ["timeout", "another cluster"])
@pytest.mark.asyncio
async def test_an_inventory_observation_survives_a_later_failed_inventory_read(session, world, second_read, then):
    """Finding 1: a later inventory read times out or answers for another cluster. What the teardown already observed
    stays recorded, so after a replacement takes the second viewer's name neither a retried teardown nor an Unpublish
    adopts or deletes it."""
    from app.adapters.kubernetes.connection import GkeConnection

    cluster = Cluster()
    first, second = await _two_legacy_viewers(session, world, cluster)
    name = f"cellxgene-{second}"
    calls: list = []
    real_read = cluster.core.read_namespaced_service.side_effect

    def list_then_fail(namespace, label_selector=None):
        calls.append(1)
        if len(calls) == 2:
            if second_read == "timeout":
                raise TimeoutError("the inventory read timed out")
            raise RuntimeError("another cluster")
        return _services(cluster)

    def first_verification_times_out(svc_name, namespace):
        if svc_name == f"cellxgene-{first}" and len(calls) == 1:
            raise TimeoutError("the Service read timed out")
        return real_read(svc_name, namespace)

    cluster.core.list_namespaced_service.side_effect = list_then_fail
    cluster.core.read_namespaced_service.side_effect = first_verification_times_out
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    adapter = _adapter(cluster)
    if second_read == "another cluster":
        real_list = adapter.list_viewer_services

        async def listing(*, expected_instance=None):
            inventory = await real_list(expected_instance=expected_instance)
            return inventory.model_copy(update={"cluster_instance": "another"}) if len(calls) == 2 else inventory

        adapter.list_viewer_services = listing

        def list_services(namespace, label_selector=None):
            calls.append(1)
            return _services(cluster)

        cluster.core.list_namespaced_service.side_effect = list_services
    with patch.object(svc, "get_cellxgene_adapter", return_value=adapter):
        try:
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
            )
        except Exception:  # refused (or, before this fix, the raw inventory error)
            pass
        await svc.reopen_viewer_creation(world["factory"])
    if ("service", name) in cluster.objects:
        _replace(cluster, "service", name, "replacement")
    else:
        from kubernetes.client import V1ObjectMeta, V1Service, V1ServiceSpec

        labels = {"bioaf.io/managed": "true", "bioaf.io/publication": str(second)}
        cluster.objects[("service", name)] = V1Service(
            metadata=V1ObjectMeta(name=name, uid="replacement", labels=labels),
            spec=V1ServiceSpec(selector={"app": name}, type="LoadBalancer"),
        )
    cluster.core.list_namespaced_service.side_effect = lambda namespace, label_selector=None: _services(cluster)
    cluster.core.read_namespaced_service.side_effect = real_read
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        if then == "teardown":
            try:
                await svc.release_viewer_listeners(
                    world["factory"], target_instance=target, deadline_seconds=0, poll_seconds=0
                )
            except svc.ViewerListenerCleanupIncomplete:
                pass
            await svc.reopen_viewer_creation(world["factory"])
        else:
            await CellxgeneService.unpublish_dataset(session, world["org"], second, world["user"])
            await session.commit()
        await _pass(world, cluster, minutes=0)
    assert ("service", name) in cluster.objects, "the replacement Service was deleted"
    assert cluster.objects[("service", name)].metadata.uid == "replacement"


@pytest.mark.asyncio
async def test_a_teardown_inventory_and_a_file_deletion_at_once_never_deadlock(session, world):
    """Finding 2: the teardown's inventory first finds only the second viewer, then both; a File deletion covering
    both publications runs at once. One lock order (the inventory lock before any publication lock) means both finish
    without a PostgreSQL deadlock."""
    import asyncio

    from app.adapters.kubernetes.connection import GkeConnection
    from app.services.file_service import FileService
    from tests.support.object_store import recording_store

    cluster = Cluster()
    first, second = await _two_legacy_viewers(session, world, cluster)
    store = recording_store()
    async with world["factory"]() as db:
        store.put((await db.get(File, world["file"])).storage_uri, b"h5")
    errors: list = []
    deleting: list = []
    loop = asyncio.get_running_loop()

    async def delete_file():
        try:
            async with world["factory"]() as db:
                with patch("app.adapters.registry.get_storage_adapter", return_value=store):
                    await FileService.delete_file_record(db, world["file"], world["org"], world["user"])
                await db.commit()
        except Exception as exc:
            errors.append(("file deletion", type(exc).__name__, str(exc)[:160]))

    calls: list = []

    def listing(namespace, label_selector=None):
        calls.append(1)
        everything = _services(cluster)
        if len(calls) == 1:
            # The first read finds only the second viewer (the first's Service lands right after).
            return SimpleNamespace(items=[o for o in everything.items if o.metadata.name == f"cellxgene-{second}"])
        if len(calls) == 2:
            # A File deletion covering both publications starts while this read runs.
            deleting.append(asyncio.run_coroutine_threadsafe(delete_file(), loop))
            __import__("time").sleep(1.0)
        return everything

    cluster.core.list_namespaced_service.side_effect = listing
    target = GkeConnection.instance_of("https://viewer-cluster", "Y2E=")
    with patch.object(svc, "get_cellxgene_adapter", return_value=_adapter(cluster)):
        try:
            await svc.release_viewer_listeners(
                world["factory"], target_instance=target, deadline_seconds=10, poll_seconds=0
            )
        except svc.ViewerListenerCleanupIncomplete:
            pass
        except Exception as exc:
            errors.append(("teardown", type(exc).__name__, str(exc)[:160]))
        assert deleting, "the File deletion never overlapped the inventory"
        await asyncio.wait_for(asyncio.wrap_future(deleting[0]), timeout=30)
        await svc.reopen_viewer_creation(world["factory"])
    assert [e for e in errors if "deadlock" in e[2]] == [], errors
    assert errors == [], errors
