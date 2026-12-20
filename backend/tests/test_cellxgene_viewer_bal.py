"""The cellxgene adapter's typed viewer operations (step 10, stage 5): observe and release, verified.

Observation reports ownership, readiness, a separate diagnosis (scheduling, image pull, dataset
download, application) and the load balancer address. Release deletes only owned objects under their
live UID (Deployment with foreground propagation, so its Pods go with it), confirms disappearance
including dependent Pods, and never deletes a namesake or acts through another cluster instance.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider, viewer_workload

# Every attempt records the cluster it was created on (publish refuses without one); the adapter fixture's
# client targets that instance.
INSTANCE = "instance-a"
W = viewer_workload(
    9, attempt="a1", organization_id=1, deployment_uid="dep-uid", service_uid="svc-uid", cluster_instance=INSTANCE
)
LABELS = {
    "bioaf.io/managed": "true",
    "bioaf.io/publication": "9",
    "bioaf.io/attempt": "a1",
    "bioaf.io/organization": "1",
}


def _obj(kind: str, uid: str, labels=None, ready=0):
    from kubernetes.client import V1Deployment, V1DeploymentStatus, V1ObjectMeta, V1Service, V1ServiceSpec

    meta = V1ObjectMeta(name="cellxgene-9", uid=uid, labels=dict(LABELS if labels is None else labels))
    if kind == "deployment":
        return V1Deployment(metadata=meta, status=V1DeploymentStatus(ready_replicas=ready))
    return V1Service(metadata=meta, spec=V1ServiceSpec(selector={"app": "cellxgene-9"}))


def _pod(*, scheduled=True, init=None, main=None):
    def status(reason=None, exit_code=None):
        state = SimpleNamespace(
            waiting=SimpleNamespace(reason=reason) if reason else None,
            terminated=SimpleNamespace(exit_code=exit_code) if exit_code is not None else None,
        )
        return SimpleNamespace(state=state)

    conditions = [] if scheduled else [SimpleNamespace(type="PodScheduled", status="False", reason="Unschedulable")]
    return SimpleNamespace(
        status=SimpleNamespace(
            conditions=conditions,
            init_container_statuses=[status(*init)] if init else [],
            container_statuses=[status(*main)] if main else [],
        )
    )


@pytest.fixture
def adapter():
    provider = KubernetesCellxgeneProvider()
    provider._gke._api_client = MagicMock()
    provider._gke._client_created_at = time.monotonic()
    provider._get_api_client_async = AsyncMock()
    provider._gke.client_instance = lambda: INSTANCE
    return provider


def _chain(dep_uid: str, *, ready=True, rs_owner=None):
    """A ReplicaSet owned by ``rs_owner`` (default: the Deployment) and a Pod owned by that ReplicaSet."""
    rs = SimpleNamespace(
        metadata=SimpleNamespace(uid="rs-1", owner_references=[SimpleNamespace(uid=rs_owner or dep_uid)])
    )
    pod = SimpleNamespace(
        metadata=SimpleNamespace(owner_references=[SimpleNamespace(uid="rs-1")], deletion_timestamp=None),
        status=SimpleNamespace(
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
            init_container_statuses=[],
            container_statuses=[],
        ),
    )
    return [rs], [pod]


def _clients(adapter, *, dep=None, svc=None, pods=(), sets=()):
    apps, core = MagicMock(), MagicMock()
    apps.list_namespaced_replica_set.return_value = SimpleNamespace(items=list(sets))
    apps.read_namespaced_deployment.side_effect = (lambda **_: dep) if dep else ApiException(status=404)
    core.read_namespaced_service.side_effect = (lambda **_: svc) if svc else ApiException(status=404)
    core.list_namespaced_pod.return_value = SimpleNamespace(items=list(pods))
    core.read_namespaced_secret.side_effect = ApiException(status=404)  # no key Secret (key mode is off)
    adapter._get_k8s_apps_client = lambda: apps
    adapter._get_k8s_core_client = lambda: core
    return apps, core


@pytest.mark.parametrize(
    "pod,failure",
    [
        (_pod(scheduled=False), "scheduling"),
        (_pod(init=("ImagePullBackOff",)), "image_pull"),
        (_pod(init=(None, 1)), "init_download"),
        (_pod(main=("CrashLoopBackOff",)), "application"),
    ],
)
@pytest.mark.asyncio
async def test_a_starting_viewer_reports_why(adapter, pod, failure):
    _clients(adapter, dep=_obj("deployment", "dep-uid"), svc=_obj("service", "svc-uid"), pods=[pod])
    with patch.object(adapter, "_service_address", AsyncMock(return_value=None)):
        observation = await adapter.observe_viewer(W)
    assert observation.phase == "starting" and observation.failure == failure


@pytest.mark.asyncio
async def test_a_ready_viewer_reports_its_address(adapter):
    sets, pods = _chain("dep-uid")
    _clients(adapter, dep=_obj("deployment", "dep-uid", ready=1), svc=_obj("service", "svc-uid"), pods=pods, sets=sets)
    with patch.object(adapter, "_service_address", AsyncMock(return_value="lb.example")):
        observation = await adapter.observe_viewer(W)
    assert (observation.phase, observation.address) == ("ready", "lb.example")


@pytest.mark.parametrize(
    "chain",
    [_chain("dep-uid", rs_owner="another-deployment"), _chain("dep-uid", ready=False), ([], [])],
    ids=["replica set of another deployment", "pod not ready", "no replica set"],
)
@pytest.mark.asyncio
async def test_a_ready_count_without_the_ownership_chain_is_not_ready(adapter, chain):
    sets, pods = chain
    _clients(adapter, dep=_obj("deployment", "dep-uid", ready=1), svc=_obj("service", "svc-uid"), pods=pods, sets=sets)
    with patch.object(adapter, "_service_address", AsyncMock(return_value="lb.example")):
        observation = await adapter.observe_viewer(W)
    assert observation.phase == "starting"


@pytest.mark.asyncio
async def test_a_service_selecting_other_pods_gives_no_address(adapter):
    from kubernetes.client import V1ServiceSpec

    sets, pods = _chain("dep-uid")
    svc = _obj("service", "svc-uid")
    svc.spec = V1ServiceSpec(selector={"app": "something-else"})
    _clients(adapter, dep=_obj("deployment", "dep-uid", ready=1), svc=svc, pods=pods, sets=sets)
    with patch.object(adapter, "_service_address", AsyncMock(return_value="lb.example")):
        observation = await adapter.observe_viewer(W)
    assert observation.address is None and observation.service_present is False


@pytest.mark.parametrize(
    "dep",
    [_obj("deployment", "other-uid"), _obj("deployment", "dep-uid", labels={**LABELS, "bioaf.io/attempt": "a0"})],
    ids=["replaced object", "another attempt"],
)
@pytest.mark.asyncio
async def test_a_namesake_is_foreign(adapter, dep):
    _clients(adapter, dep=dep)
    assert (await adapter.observe_viewer(W)).phase == "foreign"


@pytest.mark.asyncio
async def test_an_unreadable_deployment_is_unknown_not_absent(adapter):
    apps, _ = _clients(adapter)
    apps.read_namespaced_deployment.side_effect = ApiException(status=500)
    assert (await adapter.observe_viewer(W)).phase == "unknown"


@pytest.mark.asyncio
async def test_release_deletes_owned_objects_under_their_uid_and_confirms_the_pods(adapter):
    gone = {"deployment": False, "service": False}
    apps, core = _clients(adapter)

    def read(kind, obj):
        def _read(**_):
            if gone[kind]:
                raise ApiException(status=404)
            return obj

        return _read

    apps.read_namespaced_deployment.side_effect = read("deployment", _obj("deployment", "dep-uid"))
    core.read_namespaced_service.side_effect = read("service", _obj("service", "svc-uid"))
    apps.delete_namespaced_deployment.side_effect = lambda **_: gone.update(deployment=True)
    core.delete_namespaced_service.side_effect = lambda **_: gone.update(service=True)

    release = await adapter.release_viewer(W)
    assert release.complete
    dep_body = apps.delete_namespaced_deployment.call_args.kwargs["body"]
    svc_body = core.delete_namespaced_service.call_args.kwargs["body"]
    assert dep_body.preconditions.uid == "dep-uid" and dep_body.propagation_policy == "Foreground"
    assert svc_body.preconditions.uid == "svc-uid"


@pytest.mark.asyncio
async def test_pods_still_running_keep_the_release_incomplete(adapter):
    _clients(adapter, pods=[_pod()])
    release = await adapter.release_viewer(W)
    assert release.pods.state == "terminating" and not release.complete


@pytest.mark.asyncio
async def test_release_never_deletes_a_namesake(adapter):
    apps, core = _clients(adapter, dep=_obj("deployment", "x", labels={}), svc=_obj("service", "y", labels={}))
    release = await adapter.release_viewer(W)
    assert release.blocked
    apps.delete_namespaced_deployment.assert_not_called()
    core.delete_namespaced_service.assert_not_called()


@pytest.mark.asyncio
async def test_nothing_is_done_through_another_cluster_instance(adapter):
    apps, core = _clients(adapter, dep=_obj("deployment", "dep-uid"), svc=_obj("service", "svc-uid"))
    adapter._gke._cached_cluster_fingerprint = ("https://10.0.0.9", "Q0E=")
    adapter._gke.client_instance = lambda: "another-instance"
    release = await adapter.release_viewer(W.model_copy(update={"cluster_instance": "recorded-instance"}))
    assert release.blocked
    apps.delete_namespaced_deployment.assert_not_called()
    core.delete_namespaced_service.assert_not_called()


@pytest.mark.asyncio
async def test_service_only_release_leaves_the_deployment(adapter):
    apps, core = _clients(adapter, dep=_obj("deployment", "dep-uid"), svc=_obj("service", "svc-uid"))
    await adapter.release_viewer(W, service_only=True)
    core.delete_namespaced_service.assert_called_once()
    apps.delete_namespaced_deployment.assert_not_called()


@pytest.mark.asyncio
async def test_a_lost_create_reply_is_adopted_only_for_this_attempt(adapter):
    apps, core = MagicMock(), MagicMock()
    apps.create_namespaced_deployment.side_effect = TimeoutError("reply lost")
    apps.read_namespaced_deployment.return_value = _obj("deployment", "dep-new")
    core.create_namespaced_service.return_value = _obj("service", "svc-new")
    adapter._get_k8s_apps_client = lambda: apps
    adapter._get_k8s_core_client = lambda: core
    adapter._namespace_ready = True
    storage = MagicMock()
    storage.staging_image.return_value = "google/cloud-sdk:slim"
    storage.cli_copy_in.return_value = "gcloud storage cp gs://b/k /data/dataset.h5ad"
    fresh = viewer_workload(9, attempt="a1", organization_id=1, cluster_instance=INSTANCE)
    with (
        patch.object(adapter, "_resolve_image", AsyncMock(return_value="img@sha256:" + "a" * 64)),
        patch.object(adapter, "_ensure_gcp_secret", AsyncMock(return_value=False)),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
    ):
        instance = await adapter.deploy(9, "gs://b/k", "DS", workload=fresh)
    assert instance.provider_details["deployment_uid"] == "dep-new"

    apps.read_namespaced_deployment.return_value = _obj(
        "deployment", "dep-x", labels={**LABELS, "bioaf.io/attempt": "zz"}
    )
    with (
        patch.object(adapter, "_resolve_image", AsyncMock(return_value="img@sha256:" + "a" * 64)),
        patch.object(adapter, "_ensure_gcp_secret", AsyncMock(return_value=False)),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        pytest.raises(TimeoutError),
    ):
        await adapter.deploy(9, "gs://b/k", "DS", workload=fresh)


# -- plan amendment step 2: one acquisition per operation ----------------------------------------


@pytest.mark.asyncio
async def test_a_refresh_between_apps_and_core_never_splits_a_deploy_across_clusters(adapter):
    """Thirteenth review (finding 3): the Deployment went to cluster A and its Service to cluster B."""
    from app.adapters.cellxgene.kubernetes import ViewerClusterChangedError
    from app.adapters.kubernetes.connection import GkeConnection

    a = (MagicMock(name="apps-a"), MagicMock(name="core-a"))
    b = (MagicMock(name="apps-b"), MagicMock(name="core-b"))
    instance_a = GkeConnection.instance_of("https://a", "ca-a")
    current: dict = {"cluster": a, "instance": instance_a}

    def apps():
        clients = current["cluster"][0]
        current.update(cluster=b, instance=GkeConnection.instance_of("https://b", "ca-b"))  # a refresh lands
        adapter._gke._api_client = MagicMock(name="client-b")
        return clients

    adapter._get_k8s_apps_client = apps
    adapter._get_k8s_core_client = lambda: current["cluster"][1]
    adapter._gke.client_instance = lambda: current["instance"]
    adapter._namespace_ready = True
    workload = viewer_workload(9, attempt="a1", organization_id=1).model_copy(update={"cluster_instance": instance_a})
    with (
        patch.object(adapter, "_resolve_image", AsyncMock(return_value="img@sha256:" + "a" * 64)),
        patch.object(adapter, "_ensure_gcp_secret", AsyncMock(return_value=False)),
        pytest.raises(ViewerClusterChangedError),
    ):
        await adapter.deploy(9, "gs://b/k", "DS", workload=workload)
    for apps_client, core_client in (a, b):
        apps_client.create_namespaced_deployment.assert_not_called()
        core_client.create_namespaced_service.assert_not_called()


@pytest.mark.asyncio
async def test_a_deploy_reports_the_cluster_its_creates_went_to(adapter):
    from app.adapters.kubernetes.connection import GkeConnection

    apps, core = MagicMock(), MagicMock()
    apps.create_namespaced_deployment.return_value = _obj("deployment", "dep-1")
    core.create_namespaced_service.return_value = _obj("service", "svc-1")
    adapter._get_k8s_apps_client = lambda: apps
    adapter._get_k8s_core_client = lambda: core
    adapter._gke.client_instance = lambda: GkeConnection.instance_of("https://a", "ca-a")
    adapter._namespace_ready = True
    storage = MagicMock()
    storage.staging_image.return_value = "google/cloud-sdk:slim"
    storage.cli_copy_in.return_value = "gcloud storage cp gs://b/k /data/dataset.h5ad"
    with (
        patch.object(adapter, "_resolve_image", AsyncMock(return_value="img@sha256:" + "a" * 64)),
        patch.object(adapter, "_ensure_gcp_secret", AsyncMock(return_value=False)),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
    ):
        workload = viewer_workload(9, attempt="a1", cluster_instance=GkeConnection.instance_of("https://a", "ca-a"))
        created = await adapter.deploy(9, "gs://b/k", "DS", workload=workload)
    assert created.cluster_instance == GkeConnection.instance_of("https://a", "ca-a")
    assert (created.deployment_uid, created.service_uid) == ("dep-1", "svc-1")


# -- amendment step 5: the address comes from the verified Service -------------------------------


def _doc(uid="svc-uid", selector=None, labels=None, ingress=({"hostname": "lb.example"},)):
    return {
        "metadata": {"uid": uid, "labels": dict(LABELS if labels is None else labels)},
        "spec": {"selector": {"app": "cellxgene-9"} if selector is None else selector},
        "status": {"loadBalancer": {"ingress": list(ingress)}},
    }


@pytest.mark.parametrize(
    "doc,address",
    [
        (_doc(), "lb.example"),
        (_doc(uid="replacement-uid"), None),
        (_doc(uid=None), None),
        (_doc(selector={"app": "something-else"}), None),
        (_doc(labels={**LABELS, "bioaf.io/attempt": "a2"}), None),
        (_doc(labels={**LABELS, "bioaf.io/organization": "2"}), None),
    ],
    ids=["same service", "replaced", "no uid", "other selector", "other attempt", "other organization"],
)
@pytest.mark.asyncio
async def test_the_address_is_taken_only_from_the_service_that_was_verified(adapter, doc, address):
    """The address response must be the verified Service itself (its UID, attempt, organization and selector);
    a Service changed between the ownership read and the address read supplies no address."""
    sets, pods = _chain("dep-uid")
    _clients(adapter, dep=_obj("deployment", "dep-uid", ready=1), svc=_obj("service", "svc-uid"), pods=pods, sets=sets)
    response = SimpleNamespace(status_code=200, json=lambda: doc)
    with patch("app.adapters.cellxgene.kubernetes.service_get", return_value=response):
        observation = await adapter.observe_viewer(W)
    assert observation.phase == "ready"
    assert observation.address == address


@pytest.mark.asyncio
async def test_the_teardown_inventory_is_listed_only_on_the_expected_cluster(adapter):
    """The inventory names the cluster it was listed on, and a client for another cluster lists nothing."""
    from app.adapters.cellxgene.kubernetes import ViewerClusterChangedError

    _apps, core = _clients(adapter)
    core.list_namespaced_service.return_value = SimpleNamespace(items=[])
    adapter._gke.client_instance = lambda: "instance-a"
    adapter._gke.client_entry = lambda: (adapter._gke._api_client, "instance-a")
    inventory = await adapter.list_viewer_services(expected_instance="instance-a")
    assert inventory.cluster_instance == "instance-a" and inventory.services == []
    with pytest.raises(ViewerClusterChangedError):
        await adapter.list_viewer_services(expected_instance="instance-b")
    assert core.list_namespaced_service.call_count == 1


# -- review of 3d73e336 (finding 5): the exact Service deleted has the complete identity -------------------


@pytest.mark.parametrize("service_only", [True, False], ids=["teardown", "release"])
@pytest.mark.asyncio
async def test_a_service_whose_selector_changed_after_the_inventory_is_never_deleted(adapter, service_only):
    """The teardown inventory verified the Service; before its delete the selector was changed (same UID, newer
    version). The object about to be deleted is verified again in full, selector included: nothing is deleted."""
    from kubernetes.client import V1ServiceSpec

    changed = _obj("service", "svc-uid")
    changed.spec = V1ServiceSpec(selector={"app": "something-else"})
    changed.metadata.resource_version = "8"
    apps, core = _clients(adapter, svc=changed)
    release = await adapter.release_viewer(W, service_only=service_only)
    assert release.service.state == "blocked" and not release.complete
    core.delete_namespaced_service.assert_not_called()
