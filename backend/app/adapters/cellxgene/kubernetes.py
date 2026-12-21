"""Kubernetes cellxgene adapter.

Always deploys real cellxgene pods to the GKE cluster. When running outside
the cluster (e.g., Docker Compose on a VM), the adapter builds a K8s client
from platform_config credentials (gke_cluster_endpoint, gke_cluster_ca_cert,
GCP service account key).
"""

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from kubernetes import client
from kubernetes.client.rest import ApiException

from app.adapters.base import CellxgeneProvider
from app.adapters.capabilities import ProviderCapabilities
from app.adapters.kubernetes.connection import GkeConnection, k8s_call, service_get
from app.adapters.kubernetes.service_account import (
    confirm_service_account_annotations,
    ensure_service_account,
    ensure_service_account_annotations,
    on_eks,
    recorded_identity,
    retire_runner_edit_binding,
)
from app.adapters.models import (
    ViewerIdentityRead,
    ViewerObjectRead,
    CellxgeneInstance,
    ResourceRelease,
    ServiceState,
    ViewerObservation,
    ViewerRelease,
    ViewerInventory,
    ViewerLaunchIncomplete,
    ViewerService,
    ViewerWorkload,
)

logger = logging.getLogger("bioaf.adapters.cellxgene.k8s")

# The service identity every cellxgene pod container runs as (plan 05D; the image's own USER agrees).
SERVICE_UID = 65532


def _service_security_context() -> client.V1SecurityContext:
    return client.V1SecurityContext(
        run_as_user=SERVICE_UID,
        run_as_group=SERVICE_UID,
        run_as_non_root=True,
        allow_privilege_escalation=False,
        read_only_root_filesystem=True,
        capabilities=client.V1Capabilities(drop=["ALL"]),
    )


DEFAULT_CELLXGENE_NAMESPACE = "bioaf-cellxgene"
# The Kubernetes service account every cellxgene Pod runs as; its annotation binds it to the cloud identity.
CELLXGENE_RUNNER_SERVICE_ACCOUNT = "bioaf-cellxgene-runner"


class ViewerClusterChangedError(RuntimeError):
    """The client targets another cluster instance than the viewer's; nothing was created or deleted."""


def viewer_workload(
    publication_id: int, *, attempt: str | None = None, organization_id: int | None = None, **recorded
) -> ViewerWorkload:
    """The one way a viewer's resource identity is built (publish, observation, release, teardown)."""
    name = f"cellxgene-{int(publication_id)}"
    return ViewerWorkload(
        publication_id=int(publication_id),
        organization_id=organization_id,
        attempt=attempt,
        namespace=recorded.pop("namespace", None) or DEFAULT_CELLXGENE_NAMESPACE,
        deployment_name=recorded.pop("deployment_name", None) or name,
        service_name=recorded.pop("service_name", None) or name,
        **recorded,
    )


def viewer_key_secret_name(workload: ViewerWorkload) -> str:
    """The attempt's own key Secret (key mode only): immutable, owned by (deleted with) its Deployment, so a later
    rotation never reaches the viewer's containers; per attempt, so a new attempt never meets an old one's."""
    base = f"{workload.deployment_name}-key"
    return f"{base}-{workload.attempt}" if workload.attempt else base


def viewer_selector(workload: ViewerWorkload) -> dict[str, str]:
    """The selector a viewer's Service must have: exactly this viewer's Pods."""
    return {"app": workload.deployment_name}


def _uid_ok(uid, recorded: str | None, workload: ViewerWorkload) -> bool:
    """A recorded UID must match; without one, only a non-strict workload accepts the object (``strict``: its
    identity was verified and recorded, so an object without that UID is a replacement)."""
    return uid == recorded if recorded else not workload.strict


def _service_identity(labels, uid, selector, workload: ViewerWorkload) -> bool:
    return (
        _labels_owned(labels, workload)
        and _uid_ok(uid, workload.service_uid, workload)
        and dict(selector or {}) == viewer_selector(workload)
    )


def viewer_deployment_owned(dep, workload: ViewerWorkload) -> bool:
    """The viewer's Deployment: the viewer labels and the recorded UID (adoption, observation, delete)."""
    meta = getattr(dep, "metadata", None)
    labels = (getattr(meta, "labels", None) or {}) if meta else {}
    return _labels_owned(labels, workload) and _uid_ok(_uid(dep), workload.deployment_uid, workload)


def viewer_service_owned(svc, workload: ViewerWorkload) -> bool:
    """The viewer's Service, its complete identity: the viewer labels, the recorded UID and a selector choosing
    exactly this viewer's Pods. The one Service rule, for adoption after a lost create reply, observation, the
    address read (``viewer_service_document_owned``, the same rule on the raw response) and a delete (whose UID and
    version preconditions then pin the object verified)."""
    meta = getattr(svc, "metadata", None)
    spec = getattr(svc, "spec", None)
    labels = (getattr(meta, "labels", None) or {}) if meta else {}
    return _service_identity(labels, _uid(svc), getattr(spec, "selector", None) if spec else None, workload)


def viewer_service_document_owned(document: dict, workload: ViewerWorkload) -> bool:
    meta = document.get("metadata") or {}
    return _service_identity(
        meta.get("labels") or {}, meta.get("uid"), (document.get("spec") or {}).get("selector"), workload
    )


def viewer_secret_owned(secret, workload: ViewerWorkload) -> bool:
    """The attempt's key Secret under the one workload-Secret rule shared with notebooks (``key_secret.secret_owned``):
    bioAF's, the attempt's labels, and its recorded UID; without one, owned by nothing but the attempt's recorded
    Deployment (a strict workload never accepts one proved by its labels alone)."""
    from app.adapters.kubernetes.key_secret import secret_owned

    return secret_owned(
        secret,
        labels_match=lambda labels: _labels_owned(labels, workload),
        owner_kind="Deployment",
        owner_uid=workload.deployment_uid,
        secret_uid=workload.key_secret_uid,
        strict=workload.strict,
    )


def viewer_labels(workload: ViewerWorkload) -> dict[str, str]:
    labels = {"bioaf.io/managed": "true", "bioaf.io/publication": str(workload.publication_id)}
    if workload.attempt:
        labels["bioaf.io/attempt"] = workload.attempt
    if workload.organization_id is not None:
        labels["bioaf.io/organization"] = str(workload.organization_id)
    return labels


def _uid(obj) -> str | None:
    uid = getattr(getattr(obj, "metadata", None), "uid", None)
    return uid if isinstance(uid, str) else None


def _labels_owned(labels, workload: ViewerWorkload) -> bool:
    """The label part of every viewer ownership rule: managed, this publication, this attempt (a legacy workload,
    from before attempts, accepts no attempt label at all), and this organization (a present label must name the
    recorded organization)."""
    if not isinstance(labels, dict):
        return False
    if labels.get("bioaf.io/managed") != "true" or labels.get("bioaf.io/publication") != str(workload.publication_id):
        return False
    if labels.get("bioaf.io/attempt") != workload.attempt:
        return False
    org = labels.get("bioaf.io/organization")
    return org is None or org == (str(workload.organization_id) if workload.organization_id is not None else None)


class KubernetesCellxgeneProvider(CellxgeneProvider):
    """Kubernetes cellxgene backend.

    Connects to the GKE cluster via incluster config (when running as a pod)
    or platform_config credentials (when running outside the cluster, e.g.
    Docker Compose on a GCP VM).
    """

    # GKE cluster config keys this provider reads from platform_config.
    _CONFIG_KEYS = [
        "gke_cluster_endpoint",
        "gke_cluster_ca_cert",
        "gcp_credential_source",
        "gcp_service_account_key",
        "gcp_service_account_email",
        "gcp_bootstrap_sa_email",
        "gke_cluster_name",
        "gcp_project_id",
        "gcp_zone",
        "gcp_region",
        "gke_cluster_location",
        # EKS: the STS token is signed for this region, and the account names the cluster (as for
        # the compute and notebook adapters).
        "aws_account_id",
        "aws_region",
        "cellxgene_runner_sa_email",
        # EKS: the cellxgene runner role's ARN mirror, checked against the shared runner key.
        "cellxgene_runner_role_arn",
        # The stored key's version (set when it is saved): a staged key is never replaced backwards.
        "gcp_service_account_key_version",
    ]

    def capabilities(self) -> ProviderCapabilities:
        """This backend provides cellxgene visualization instances."""
        return ProviderCapabilities(cellxgene=True)

    def __init__(self, session_factory=None):
        self._session_factory = session_factory
        # Cellxgene deploys are long-lived against a singleton provider, so the
        # connection must rebuild its client when the cluster identity changes
        # (fingerprint strategy), not only when the GCP token TTL elapses.
        # Otherwise a cluster teardown + redeploy leaves the adapter pointed at
        # the dead endpoint until the backend restarts.
        self._gke = GkeConnection(
            config_keys=self._CONFIG_KEYS,
            session_factory=session_factory,
            invalidate_client_on_force=False,
            refresh_strategy="fingerprint",
            skip_unused_credentials=True,
        )
        self._namespace_ready = False
        # The cluster instance ``_namespace_ready`` was established on (GkeConnection.instance_of).
        self._namespace_instance: str | None = None
        self._pod_identity_provider = None

    @property
    def _pod_identity(self):
        """The cloud-resolved PodIdentityProvider (lazy; GKE by default)."""
        if self._pod_identity_provider is None:
            from app.adapters.pod_identity import get_pod_identity_provider

            self._pod_identity_provider = get_pod_identity_provider()
        return self._pod_identity_provider

    @property
    def _cluster_config(self):
        """Cluster config is owned by the shared GKE connection."""
        return self._gke._cluster_config

    @_cluster_config.setter
    def _cluster_config(self, value):
        self._gke._cluster_config = value

    async def _read_platform_config(self, *keys: str) -> dict[str, str]:
        """Read values from platform_config, decrypting any sensitive keys."""
        if not self._session_factory:
            return {}

        from app.platform.platform_config_service import PlatformConfigService

        async with self._session_factory() as session:
            return await PlatformConfigService.get_many(session, list(keys))

    async def _resolve_image(self) -> str:
        """Read the cellxgene image URI from platform_config."""
        config = await self._read_platform_config("cellxgene_image")
        uri = config.get("cellxgene_image")
        if not uri or uri == "null":
            raise RuntimeError("Cellxgene image not built yet. Enable the cellxgene component to trigger a build.")
        return uri

    async def _ensure_gcp_secret(self, namespace: str, core_v1, cfg: Mapping[str, Any], workload: ViewerWorkload):
        """The attempt's own key Secret for the viewer's download through ``core_v1`` with the key from ``cfg``
        (one cluster's client and configuration), by the one staging rule shared with notebooks
        (``key_secret.stage_workload_key``: key mode only, immutable, this attempt's own, never replaced): its
        verified identity (``StagedSecret``). None: the Pod authenticates with workload identity and must not
        mount a key."""
        from app.adapters.kubernetes import key_secret

        return await k8s_call(
            key_secret.stage_workload_key,
            core_v1,
            namespace=namespace,
            name=viewer_key_secret_name(workload),
            cfg=cfg,
            uses_key=self._gke.uses_credential("gcp_service_account_key"),
            labels=viewer_labels(workload),
            owned=lambda obj: viewer_secret_owned(obj, workload.model_copy(update={"strict": False})),
        )

    async def deploy(  # type: ignore[override]
        self,
        publication_id: int,
        storage_uri: str,
        dataset_name: str,
        *,
        workload: ViewerWorkload | None = None,
    ) -> CellxgeneInstance:
        """Create the viewer's Deployment and Service for ``workload`` (the recorded attempt).

        Nothing is polled here: readiness and cleanup are the service's scheduled reconciliation.
        A create whose reply is lost is read back and adopted only when it carries this attempt's
        labels. The returned provider_details name the UIDs the cluster assigned.
        """
        workload = workload or viewer_workload(publication_id)
        if not workload.cluster_instance:
            # Every later observation and release is verified against the recorded target; none is recorded.
            raise ViewerClusterChangedError("The viewer's cluster was not recorded; nothing was created.")
        # The creator discovers its own objects by their labels (a lost create reply is adopted); the UIDs it
        # reports are recorded before anything acts on them.
        workload = workload.model_copy(update={"strict": False})
        # One acquisition for the whole deploy: namespace setup, the key Secret, the Deployment and the
        # Service are created through clients for one cluster, verified against the recorded instance, and
        # the instance reported is that cluster's (never read again after the creates).
        handle = await self._acquire(workload.cluster_instance, apps=True)
        image = await self._resolve_image()

        namespace = workload.namespace
        # Bind the runner KSA to the dedicated cellxgene-runner cloud identity
        # (created by the compute Terraform module: a Workload Identity binding +
        # bucket read on GCP; an IRSA role on AWS). The generic app identity has no
        # such binding for this KSA, so the init container's copy would 403 on the
        # dataset bucket without it.
        # The runner and the staged key come from the handle's configuration: the cluster its clients reach,
        # never settings another operation's refresh loaded for another cluster.
        cfg = handle.config
        candidates = [cfg.get("cellxgene_runner_sa_email")]
        if on_eks():
            candidates.append(cfg.get("cellxgene_runner_role_arn"))
        runner_identity = recorded_identity(candidates, workload="cellxgene viewer")
        await self.ensure_cellxgene_namespace(namespace, gcp_sa_email=runner_identity, handle=handle)
        # The key Secret from the configuration as stored now (for this cluster), not the one read at acquisition.
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        from app.adapters.kubernetes.key_secret import staging_config

        try:
            current = await staging_config(
                self._gke, handle, uses_key=self._gke.uses_credential("gcp_service_account_key")
            )
        except ClusterTargetMismatch as exc:
            raise ViewerClusterChangedError(
                "The cluster could not be confirmed while the viewer was being created."
            ) from exc
        # The staged Secret's verified identity comes from staging itself (the create's answer, or the adopted
        # object), carried through owner attachment and recorded with the attempt: never looked up separately.
        staged = (
            await self._ensure_gcp_secret(namespace, handle.core, current, workload) if current is not None else None
        )
        has_gcs_key = staged is not None
        key_secret_uid = staged.uid if staged is not None else None

        # What exists from here on is reported whatever fails next (the one partial-launch contract,
        # ``ViewerLaunchIncomplete``): the application records exactly these identities, and nothing is deleted here.
        deployment_uid: str | None = None
        try:
            name = workload.deployment_name
            labels = viewer_labels(workload)
            local_path = "/data/dataset.h5ad"
            apps_v1, core_v1 = handle.apps, handle.core

            # The data-download init container runs the storage backend's CLI image and
            # copy command (CopyStager seam): GCS -> google/cloud-sdk:slim + gcloud
            # storage; S3 -> amazon/aws-cli + aws s3 cp.
            from app.adapters.registry import get_storage_adapter

            storage = get_storage_adapter()
            staging_image = storage.staging_image()
            # The recorded version exactly (immutable), so the bytes served are the ones selected at publish.
            copy_cmd = (
                storage.cli_copy_in_version(storage_uri, local_path, workload.dataset_version)
                if workload.dataset_version
                else storage.cli_copy_in(storage_uri, local_path)
            )

            # Download auth: GCS service_account_key mode activates the mounted key
            # (cli_auth_command); GCS vm_default + AWS IRSA authenticate ambiently
            # (cli_auth_command == "") and do NOT mount the gcp-sa-key secret.
            data_mount = client.V1VolumeMount(name="data", mount_path="/data")
            # Plan 05D: both containers run as the service identity on a read-only root filesystem, each with a
            # private writable home (the storage CLIs keep their configuration there). The pod's fsGroup makes the
            # download emptyDir writable by the init container and readable by cellxgene.
            download_home = "/home/download"
            volumes = [
                client.V1Volume(
                    name="data",
                    empty_dir=client.V1EmptyDirVolumeSource(size_limit="20Gi"),
                ),
                client.V1Volume(name="gcs-download-home", empty_dir=client.V1EmptyDirVolumeSource(size_limit="1Gi")),
                client.V1Volume(name="cellxgene-home", empty_dir=client.V1EmptyDirVolumeSource(size_limit="1Gi")),
                client.V1Volume(name="tmp", empty_dir=client.V1EmptyDirVolumeSource(size_limit="1Gi")),
            ]
            download_mounts = [client.V1VolumeMount(name="gcs-download-home", mount_path=download_home)]
            download_env = [
                client.V1EnvVar(name="HOME", value=download_home),
                # The Google Cloud SDK's configuration directory (it creates it); unused by the AWS CLI.
                client.V1EnvVar(name="CLOUDSDK_CONFIG", value=f"{download_home}/.config/cloudsdk"),
            ]
            if has_gcs_key:
                auth_cmd = storage.cli_auth_command("/gcp/key.json")
                download_cmd = f"{auth_cmd} && {copy_cmd}"
                init_volume_mounts = [
                    data_mount,
                    *download_mounts,
                    client.V1VolumeMount(name="gcp-sa", mount_path="/gcp", read_only=True),
                ]
                volumes.append(
                    client.V1Volume(
                        name="gcp-sa",
                        # Readable by the pod's group (fsGroup 65532), never by other users.
                        secret=client.V1SecretVolumeSource(
                            secret_name=viewer_key_secret_name(workload), default_mode=0o440
                        ),
                    )
                )
            else:
                download_cmd = copy_cmd
                init_volume_mounts = [data_mount, *download_mounts]

            deployment = client.V1Deployment(
                metadata=client.V1ObjectMeta(name=name, namespace=namespace, labels=labels),
                spec=client.V1DeploymentSpec(
                    replicas=1,
                    selector=client.V1LabelSelector(match_labels={"app": name}),
                    template=client.V1PodTemplateSpec(
                        metadata=client.V1ObjectMeta(labels={"app": name, **labels}),
                        spec=client.V1PodSpec(
                            service_account_name=CELLXGENE_RUNNER_SERVICE_ACCOUNT,
                            # The viewer never calls the Kubernetes API, so its runner token is not mounted where
                            # it serves datasets. Cloud identity does not use it (Workload Identity, IRSA).
                            automount_service_account_token=False,
                            security_context=client.V1PodSecurityContext(
                                run_as_non_root=True,
                                fs_group=SERVICE_UID,
                                seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
                            ),
                            node_selector={"bioaf.io/pool": "interactive"},
                            tolerations=[
                                client.V1Toleration(
                                    key="bioaf.io/pool",
                                    value="interactive",
                                    effect="NoSchedule",
                                )
                            ],
                            init_containers=[
                                client.V1Container(
                                    name="gcs-download",
                                    image=staging_image,
                                    command=["/bin/sh", "-c", download_cmd],
                                    env=download_env,
                                    volume_mounts=init_volume_mounts,
                                    security_context=_service_security_context(),
                                )
                            ],
                            containers=[
                                client.V1Container(
                                    name="cellxgene",
                                    image=image,
                                    args=["launch", "--host", "0.0.0.0", local_path],
                                    ports=[client.V1ContainerPort(container_port=5005)],
                                    env=[client.V1EnvVar(name="HOME", value="/home/cellxgene")],
                                    volume_mounts=[
                                        client.V1VolumeMount(name="data", mount_path="/data", read_only=True),
                                        client.V1VolumeMount(name="cellxgene-home", mount_path="/home/cellxgene"),
                                        client.V1VolumeMount(name="tmp", mount_path="/tmp"),
                                    ],
                                    security_context=_service_security_context(),
                                    resources=client.V1ResourceRequirements(
                                        requests={"cpu": "1", "memory": "4Gi"},
                                        limits={"cpu": "2", "memory": "8Gi"},
                                    ),
                                )
                            ],
                            volumes=volumes,
                        ),
                    ),
                ),
            )
            created = await self._create_or_adopt(
                apps_v1.create_namespaced_deployment,
                apps_v1.read_namespaced_deployment,
                name,
                namespace,
                deployment,
                lambda obj: viewer_deployment_owned(obj, workload),
            )
            logger.info("Created cellxgene deployment %s in %s", name, namespace)
            deployment_uid = _uid(created)
            if staged is not None and _uid(created):
                # Owned by the Deployment (Kubernetes deletes the key with it), under the one Secret rule and only the
                # staged object (its UID); otherwise the release deletes it under its recorded UID.
                from app.adapters.kubernetes.key_secret import attach_owner

                owned_by = workload.model_copy(update={"deployment_uid": _uid(created)})
                if not await k8s_call(
                    attach_owner,
                    core_v1,
                    namespace=namespace,
                    name=viewer_key_secret_name(workload),
                    uid=staged.uid,
                    owned=lambda obj: viewer_secret_owned(obj, owned_by),
                    owner={"apiVersion": "apps/v1", "kind": "Deployment", "name": name, "uid": _uid(created)},
                ):
                    logger.warning(
                        "The key Secret of cellxgene %s is not owned by its Deployment; it stays labelled", name
                    )

            service = client.V1Service(
                metadata=client.V1ObjectMeta(name=workload.service_name, namespace=namespace, labels=labels),
                spec=client.V1ServiceSpec(
                    selector={"app": name},
                    ports=[client.V1ServicePort(port=5005, target_port=5005)],
                    type="LoadBalancer",
                ),
            )
            created_service = await self._create_or_adopt(
                core_v1.create_namespaced_service,
                core_v1.read_namespaced_service,
                workload.service_name,
                namespace,
                service,
                lambda obj: viewer_service_owned(obj, workload),
            )
            logger.info("Created cellxgene service %s in %s", workload.service_name, namespace)
        except Exception as exc:
            if key_secret_uid is None and deployment_uid is None:
                raise
            logger.warning(
                "cellxgene %s did not finish deploying (error_type=%s); reporting what was created",
                workload.deployment_name,
                type(exc).__name__,
            )
            raise ViewerLaunchIncomplete(
                CellxgeneInstance(
                    publication_id=publication_id,
                    status=ServiceState.ERROR,
                    deployment_uid=deployment_uid,
                    key_secret_uid=key_secret_uid,
                    cluster_instance=handle.instance,
                ),
                f"the viewer was only partly created ({type(exc).__name__})",
            ) from exc

        instance = handle.instance
        return CellxgeneInstance(
            publication_id=publication_id,
            status=ServiceState.STARTING,
            access_url=None,
            deployment_uid=_uid(created),
            service_uid=_uid(created_service),
            key_secret_uid=key_secret_uid,
            cluster_instance=instance,
            provider_details={
                "pod_name": name,
                "namespace": namespace,
                "deployment_uid": _uid(created),
                "service_uid": _uid(created_service),
                "cluster_instance": instance,
            },
        )

    @staticmethod
    async def _create_or_adopt(create, read, name, namespace, body, owned):
        try:
            return await k8s_call(create, namespace=namespace, body=body)
        except Exception:
            try:
                existing = await k8s_call(read, name=name, namespace=namespace)
            except Exception:
                existing = None
            if existing is not None and owned(existing):
                logger.warning("cellxgene %s create reply was lost; it exists and is this attempt's", name)
                return existing
            raise

    async def _acquire(
        self, expected: str | None, *, refresh: bool = True, apps: bool = False, rbac: bool = False, api: bool = False
    ):
        """This operation's clients, from the shared connection (``GkeConnection.acquire``): Apps, Core and the
        raw API client from one cached client, verified against ``expected`` (when recorded)."""
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        if refresh:
            await self._get_api_client_async()  # fresh config (the adapter's refresh seam)
        try:
            return await self._gke.acquire(
                expected,
                refresh=False,
                core=self._get_k8s_core_client,
                apps=self._get_k8s_apps_client if apps else None,
                rbac=self._get_k8s_rbac_client if rbac else None,
                api=self._get_api_client if api else None,
            )
        except ClusterTargetMismatch as exc:
            raise ViewerClusterChangedError(
                "The cluster this viewer ran on has been replaced or is not the one bioAF is connected to."
            ) from exc

    async def workload_cluster_instance(self) -> str | None:
        """The cluster instance this adapter's client targets now (fresh config), or None if unreadable."""
        try:
            await self._get_api_client_async()
        except Exception as exc:
            logger.warning("Cluster instance unavailable for a cellxgene record (%s)", type(exc).__name__)
            return None
        return self._gke.client_instance()

    async def observe_viewer(self, workload: ViewerWorkload) -> ViewerObservation:
        """One bounded read of the viewer: ownership, readiness, diagnosis and the Service address.

        Only on the recorded cluster instance: without one, nothing read now (absent or present) is evidence
        about this viewer, which is reported unverifiable (``foreign``), never absent."""
        if not workload.cluster_instance:
            return ViewerObservation(phase="foreign", detail="no recorded cluster")
        try:
            handle = await self._acquire(workload.cluster_instance, apps=True, api=True)
            apps_v1, core_v1 = handle.apps, handle.core
        except ViewerClusterChangedError:
            return ViewerObservation(phase="foreign", detail="cluster replaced")
        except Exception as exc:
            return ViewerObservation(phase="unknown", detail=type(exc).__name__)
        try:
            dep = await k8s_call(
                apps_v1.read_namespaced_deployment, name=workload.deployment_name, namespace=workload.namespace
            )
        except ApiException as exc:
            if exc.status == 404:
                return ViewerObservation(phase="absent")
            return ViewerObservation(phase="unknown", detail=f"HTTP {exc.status}")
        except Exception as exc:
            return ViewerObservation(phase="unknown", detail=type(exc).__name__)
        if not viewer_deployment_owned(dep, workload):
            return ViewerObservation(phase="foreign", detail="deployment identity mismatch")
        observation = {"deployment_uid": _uid(dep)}
        address = None
        service_present = False
        try:
            svc = await k8s_call(
                core_v1.read_namespaced_service, name=workload.service_name, namespace=workload.namespace
            )
            # The Service must select exactly this viewer's Pods before its address means anything.
            if viewer_service_owned(svc, workload):
                service_present = True
                observation["service_uid"] = _uid(svc)
                address = await self._service_address(workload, handle.api_client, _uid(svc))
        except Exception:
            pass
        reported = (getattr(getattr(dep, "status", None), "ready_replicas", None) or 0) >= 1
        # Readiness is trusted only through the ownership chain: a ready Pod owned by a ReplicaSet that
        # this Deployment (its UID) owns. A count on the Deployment alone could describe another Pod.
        ready = reported and await self._owned_ready_pod(apps_v1, core_v1, workload, _uid(dep))
        if ready:
            return ViewerObservation(phase="ready", address=address, service_present=service_present, **observation)
        failure, detail = await self._diagnose(core_v1, workload)
        return ViewerObservation(
            phase="starting", failure=failure, detail=detail, service_present=service_present, **observation
        )

    @staticmethod
    async def _owned_ready_pod(apps_v1, core_v1, workload: ViewerWorkload, deployment_uid: str | None) -> bool:
        """Whether a Ready Pod belongs, through its ReplicaSet, to this Deployment (by UID)."""
        if not deployment_uid:
            return False
        selector = f"app={workload.deployment_name}"
        try:
            sets = await k8s_call(
                apps_v1.list_namespaced_replica_set, namespace=workload.namespace, label_selector=selector
            )
            pods = await k8s_call(core_v1.list_namespaced_pod, namespace=workload.namespace, label_selector=selector)
        except Exception:
            return False

        def owners(obj) -> set[str]:
            refs = getattr(getattr(obj, "metadata", None), "owner_references", None) or []
            return {r.uid for r in refs if getattr(r, "uid", None)}

        owned_sets = {
            s.metadata.uid for s in getattr(sets, "items", None) or [] if deployment_uid in owners(s) and s.metadata.uid
        }
        for pod in getattr(pods, "items", None) or []:
            if not owners(pod) & owned_sets:
                continue
            if getattr(pod.metadata, "deletion_timestamp", None):
                continue
            conditions = getattr(getattr(pod, "status", None), "conditions", None) or []
            if any(c.type == "Ready" and c.status == "True" for c in conditions):
                return True
        return False

    async def _service_address(self, workload: ViewerWorkload, api_client, verified_uid: str | None) -> str | None:
        """The Service's load-balancer IP or hostname, read from the API server document (the operation's client).

        Only from the Service just verified: the document supplying the address must carry its UID and pass
        the same ownership and selector checks; a Service changed in between supplies no address."""
        if api_client is None or not verified_uid:
            return None  # no raw client for this operation's cluster, or nothing verified: unreadable now
        try:
            resp = await asyncio.to_thread(service_get, api_client, workload.namespace, workload.service_name)
        except Exception:
            return None
        if resp.status_code != 200:
            return None
        document = resp.json() or {}
        if (document.get("metadata") or {}).get("uid") != verified_uid or not viewer_service_document_owned(
            document, workload
        ):
            return None
        ingress = (document.get("status") or {}).get("loadBalancer", {}).get("ingress") or []
        if not ingress:
            return None
        return ingress[0].get("ip") or ingress[0].get("hostname") or None

    async def _diagnose(self, core_v1, workload: ViewerWorkload):
        """Why a viewer is not ready yet: scheduling, image pull, dataset download or the application."""
        try:
            pods = await k8s_call(
                core_v1.list_namespaced_pod,
                namespace=workload.namespace,
                label_selector=f"app={workload.deployment_name}",
            )
        except Exception:
            return None, None
        for pod in getattr(pods, "items", None) or []:
            status = getattr(pod, "status", None)
            for condition in getattr(status, "conditions", None) or []:
                if condition.type == "PodScheduled" and condition.status == "False":
                    return "scheduling", (condition.reason or "Unschedulable")
            for kind, statuses in (("init", status.init_container_statuses), ("main", status.container_statuses)):
                for cs in statuses or []:
                    waiting = getattr(getattr(cs, "state", None), "waiting", None)
                    terminated = getattr(getattr(cs, "state", None), "terminated", None)
                    reason = (waiting.reason if waiting else None) or ""
                    if reason in ("ErrImagePull", "ImagePullBackOff", "InvalidImageName"):
                        return "image_pull", reason
                    if kind == "init" and (reason == "CrashLoopBackOff" or (terminated and terminated.exit_code)):
                        return "init_download", reason or "Error"
                    if kind == "main" and (reason == "CrashLoopBackOff" or (terminated and terminated.exit_code)):
                        return "application", reason or "Error"
        return None, None

    async def list_viewer_services(
        self, *, expected_instance: str | None = None, namespace: str = DEFAULT_CELLXGENE_NAMESPACE
    ) -> ViewerInventory:
        """Every Service in the viewer namespace that carries the managed label (raises if unreadable), listed
        through a client verified for ``expected_instance`` (another cluster raises ViewerClusterChangedError)
        and naming the instance it describes: an empty list proves nothing about any other cluster.

        An absent namespace has none. Labels are reported as found; callers verify ownership.
        """
        handle = await self._acquire(expected_instance)
        core_v1 = handle.core
        try:
            listed = await k8s_call(
                core_v1.list_namespaced_service, namespace=namespace, label_selector="bioaf.io/managed=true"
            )
        except ApiException as exc:
            if exc.status == 404:
                return ViewerInventory(cluster_instance=handle.instance)
            raise
        found: list[ViewerService] = []
        for svc in getattr(listed, "items", None) or []:
            labels = (svc.metadata.labels or {}) if svc.metadata else {}

            def _int(value):
                return int(value) if isinstance(value, str) and value.isdigit() else None

            found.append(
                ViewerService(
                    name=svc.metadata.name,
                    uid=_uid(svc),
                    service_type=getattr(svc.spec, "type", None),
                    publication_id=_int(labels.get("bioaf.io/publication")),
                    attempt=labels.get("bioaf.io/attempt"),
                    organization_id=_int(labels.get("bioaf.io/organization")),
                    selector=dict(getattr(svc.spec, "selector", None) or {}),
                    selects_viewer=_int(labels.get("bioaf.io/publication")) is not None
                    and dict(getattr(svc.spec, "selector", None) or {})
                    == viewer_selector(viewer_workload(int(labels["bioaf.io/publication"]))),
                )
            )
        return ViewerInventory(cluster_instance=handle.instance, services=found)

    async def read_viewer_identity(self, workload: ViewerWorkload) -> ViewerIdentityRead:
        """Each viewer resource read once on the recorded cluster (``workload.cluster_instance``), for identity
        discovery: ``owned`` when it carries the viewer's complete identity under the viewer rules with recorded UIDs
        still checked (``viewer_deployment_owned``, ``viewer_service_owned``, ``viewer_secret_owned``, the Secret
        against the Deployment found), ``absent``, ``foreign`` or ``unknown``. Nothing is changed."""
        unknown = ViewerObjectRead(state="unknown")
        if not workload.cluster_instance:
            return ViewerIdentityRead(deployment=unknown, service=unknown, key_secret=unknown)
        try:
            handle = await self._acquire(workload.cluster_instance, apps=True)
        except Exception:
            return ViewerIdentityRead(deployment=unknown, service=unknown, key_secret=unknown)
        discovery = workload.model_copy(update={"strict": False})

        async def one(read, name, rule, w) -> tuple[ViewerObjectRead, object]:
            try:
                obj = await k8s_call(read, name=name, namespace=w.namespace)
            except ApiException as exc:
                return ViewerObjectRead(state="absent" if exc.status == 404 else "unknown"), None
            except Exception:
                return ViewerObjectRead(state="unknown"), None
            if not rule(obj, w):
                return ViewerObjectRead(state="foreign"), None
            return ViewerObjectRead(state="owned", uid=_uid(obj)), obj

        deployment, _ = await one(
            handle.apps.read_namespaced_deployment, discovery.deployment_name, viewer_deployment_owned, discovery
        )
        service, _ = await one(
            handle.core.read_namespaced_service, discovery.service_name, viewer_service_owned, discovery
        )
        with_deployment = discovery.model_copy(update={"deployment_uid": deployment.uid or discovery.deployment_uid})
        key, _ = await one(
            handle.core.read_namespaced_secret, viewer_key_secret_name(discovery), viewer_secret_owned, with_deployment
        )
        return ViewerIdentityRead(
            cluster_instance=handle.instance, deployment=deployment, service=service, key_secret=key
        )

    async def release_viewer(self, workload: ViewerWorkload, *, service_only: bool = False) -> ViewerRelease:
        """Delete the viewer's owned Deployment (with its Pods), Service and key Secret, each independently, and
        confirm.

        Each delete carries the live object's UID as a precondition and only after its ownership is
        verified; a namesake is never deleted (``blocked``). 404 counts as absence only on the recorded
        cluster instance. ``service_only`` releases just the Service (compute teardown: it lets the cloud
        controller remove the load balancer while the cluster still exists). Without a recorded cluster instance
        nothing is read or deleted (``blocked``): absence there would prove nothing.

        Delete authority is the recorded identity, enforced here whatever the caller passes: each object only under
        the UID recorded for it (``strict``); one carrying the viewer's labels without a recorded UID is
        ``unrecorded`` and never deleted. Label-only verification belongs to discovery (``read_viewer_identity``).
        """
        from app.adapters.kubernetes.workload_authority import NO_RECORDED_CLUSTER, workload_authority

        authorized = workload_authority(workload)
        if authorized is None:
            unverified = ResourceRelease(state="blocked", detail=NO_RECORDED_CLUSTER)
            return ViewerRelease(deployment=unverified, service=unverified, pods=unverified)
        workload = authorized
        try:
            handle = await self._acquire(workload.cluster_instance, apps=True)
            apps_v1, core_v1 = handle.apps, handle.core
        except ViewerClusterChangedError:
            blocked = ResourceRelease(state="blocked", detail="cluster replaced")
            return ViewerRelease(deployment=blocked, service=blocked, pods=blocked)
        except Exception as exc:
            unread = ResourceRelease(state="failed", detail=type(exc).__name__)
            return ViewerRelease(deployment=unread, service=unread, pods=unread)
        service = await self._release_one(
            core_v1.read_namespaced_service,
            core_v1.delete_namespaced_service,
            workload.service_name,
            workload,
            rule=viewer_service_owned,
        )
        if service_only:
            return ViewerRelease(deployment=ResourceRelease(state="absent"), service=service)
        deployment = await self._release_one(
            apps_v1.read_namespaced_deployment,
            apps_v1.delete_namespaced_deployment,
            workload.deployment_name,
            workload,
            propagation="Foreground",
            rule=viewer_deployment_owned,
        )
        if deployment.state in ("blocked", "unrecorded"):
            # The Pods under the name belong to a Deployment that is not (provably) this viewer's: not its to await.
            pods = ResourceRelease(state=deployment.state, detail="the Pods belong to a Deployment not this viewer's")
        else:
            pods = await self._pods_gone(core_v1, workload)
        key = await self._release_one(
            core_v1.read_namespaced_secret,
            core_v1.delete_namespaced_secret,
            viewer_key_secret_name(workload),
            workload,
            rule=viewer_secret_owned,
        )
        return ViewerRelease(deployment=deployment, service=service, pods=pods, key_secret=key)

    @staticmethod
    async def _release_one(read, delete, name, workload, *, rule, propagation: str | None = None) -> ResourceRelease:
        """Delete one object of the viewer: read, verified under its rule (``rule(obj, workload)``: with a strict
        workload, only under the UID recorded for it), then deleted under the UID and version read, and confirmed.
        An object that carries the viewer's identity but no recorded UID is ``unrecorded``: never deleted."""
        try:
            obj = await k8s_call(read, name=name, namespace=workload.namespace)
        except ApiException as exc:
            if exc.status == 404:
                return ResourceRelease(state="absent")
            return ResourceRelease(state="failed", detail=f"read: HTTP {exc.status}")
        except Exception as exc:
            return ResourceRelease(state="failed", detail=f"read: {type(exc).__name__}")
        if not rule(obj, workload):
            if workload.strict and rule(obj, workload.model_copy(update={"strict": False})):
                logger.warning(
                    "cellxgene %s carries publication %s's labels but no recorded UID; not deleting it",
                    name,
                    workload.publication_id,
                )
                return ResourceRelease(state="unrecorded", detail="its UID was never recorded")
            logger.warning(
                "cellxgene %s does not carry publication %s's identity; not deleting it", name, workload.publication_id
            )
            return ResourceRelease(state="blocked", detail="identity mismatch")
        if getattr(obj.metadata, "deletion_timestamp", None):
            return ResourceRelease(state="terminating")
        version = getattr(obj.metadata, "resource_version", None)
        options = client.V1DeleteOptions(
            preconditions=client.V1Preconditions(
                uid=_uid(obj), resource_version=version if isinstance(version, str) else None
            ),
            propagation_policy=propagation,
        )
        try:
            await k8s_call(delete, name=name, namespace=workload.namespace, body=options)
        except ApiException as exc:
            if exc.status == 404:
                return ResourceRelease(state="absent")
            return ResourceRelease(state="failed", detail=f"delete: HTTP {exc.status}")
        except Exception as exc:
            return ResourceRelease(state="failed", detail=f"delete: {type(exc).__name__}")
        try:
            await k8s_call(read, name=name, namespace=workload.namespace)
        except ApiException as exc:
            if exc.status == 404:
                return ResourceRelease(state="absent")
        except Exception:
            pass
        return ResourceRelease(state="terminating")

    @staticmethod
    async def _pods_gone(core_v1, workload: ViewerWorkload) -> ResourceRelease:
        try:
            pods = await k8s_call(
                core_v1.list_namespaced_pod,
                namespace=workload.namespace,
                label_selector=f"app={workload.deployment_name}",
            )
        except Exception as exc:
            return ResourceRelease(state="failed", detail=f"list: {type(exc).__name__}")
        return (
            ResourceRelease(state="absent")
            if not (getattr(pods, "items", None) or [])
            else ResourceRelease(state="terminating")
        )

    async def teardown(self, publication_id: int, *, workload: ViewerWorkload | None = None) -> CellxgeneInstance:
        """Release a publication's viewer (``workload``: the recorded attempt, with its cluster instance).

        ``STOPPED`` only once the release is confirmed (every resource gone); anything else raises (a failure, a
        namesake, an object never recorded, a deletion not yet confirmed), never deleting a namesake; by publication
        alone (no recorded cluster) nothing is verifiable, so it raises. Prefer ``release_viewer`` with the recorded
        workload.
        """
        release = await self.release_viewer(workload or viewer_workload(publication_id))
        if not release.complete:
            raise RuntimeError(f"cellxgene viewer {publication_id} was not released: {release.summary()}")
        return CellxgeneInstance(
            publication_id=publication_id,
            status=ServiceState.STOPPED,
            provider_details={"stopped_at": datetime.now(timezone.utc).isoformat(), "release": release.summary()},
        )

    async def get_status(self, publication_id: int, *, workload: ViewerWorkload | None = None) -> CellxgeneInstance:
        """The viewer's status through ``observe_viewer`` (unknown without a recorded cluster instance)."""
        observation = await self.observe_viewer(workload or viewer_workload(publication_id))
        status = {"ready": ServiceState.RUNNING, "starting": ServiceState.STARTING}.get(
            observation.phase, ServiceState.UNKNOWN
        )
        return CellxgeneInstance(
            publication_id=publication_id,
            status=status,
            provider_details={"pod_name": f"cellxgene-{publication_id}", "namespace": DEFAULT_CELLXGENE_NAMESPACE},
        )

    # -- Cluster config --

    async def load_cluster_config(self, force: bool = False) -> dict:
        """Read GKE cluster config from platform_config (shared connection)."""
        return await self._gke.load_cluster_config(force=force)

    def _build_out_of_cluster_client(self) -> client.ApiClient:
        return self._gke.build_out_of_cluster_client()

    def _is_token_expired(self) -> bool:
        return self._gke.is_token_expired()

    async def _get_api_client_async(self) -> client.ApiClient:
        return await self._gke.get_api_client_async()

    def _get_api_client(self) -> client.ApiClient:
        return self._gke.get_api_client()

    def _get_k8s_core_client(self):
        return self._gke.core_v1()

    def _get_k8s_apps_client(self):
        return self._gke.apps_v1()

    def _get_k8s_rbac_client(self):
        return self._gke.rbac_v1()

    # -- Namespace setup --

    async def ensure_cellxgene_namespace(
        self, namespace: str = DEFAULT_CELLXGENE_NAMESPACE, gcp_sa_email: str = "", handle=None
    ) -> None:
        """Ensure the cellxgene namespace and service account exist.

        When ``gcp_sa_email`` is provided, the runner SA is bound to that GCP
        service account via the Workload Identity annotation so vm_default pods
        get GCP credentials without a mounted key. The annotation is patched
        even on the already-set-up path, since the namespace may have been
        created before Workload Identity was configured.
        """
        # The caller's acquisition (a deploy sets up and creates on one cluster), or this call's own.
        if handle is None:
            handle = await self._acquire(None, refresh=False, rbac=True)
        eks = on_eks()
        if self._namespace_ready and self._namespace_instance != handle.instance:
            # Set up on another cluster instance: a replacement starts with no namespace or account.
            self._namespace_ready = False
        if self._namespace_ready:
            await self._bind_runner(namespace, gcp_sa_email, eks, handle.core)
            return
        if handle.rbac is None:
            # Setup needs RBAC too: acquired for the same verified instance as the caller's handle.
            handle = await self._acquire(handle.instance, refresh=False, rbac=True)

        core_v1, rbac_v1 = handle.core, handle.rbac

        try:
            await k8s_call(core_v1.read_namespace, name=namespace)
            logger.info("Namespace %s already exists, skipping setup", namespace)
            # A namespace created by an older release can lack the runner account (or its annotation).
            await k8s_call(
                ensure_service_account,
                core_v1,
                namespace=namespace,
                service_account=CELLXGENE_RUNNER_SERVICE_ACCOUNT,
                annotations=self._pod_identity.pod_identity_annotations(gcp_sa_email),
            )
            # The pods never mount the runner's Kubernetes token, so the edit grant older releases gave it goes.
            await k8s_call(
                retire_runner_edit_binding,
                rbac_v1,
                namespace=namespace,
                binding="bioaf-cellxgene-runner-binding",
                service_account=CELLXGENE_RUNNER_SERVICE_ACCOUNT,
            )
            await self._bind_runner(namespace, gcp_sa_email, eks, core_v1)
            self._namespace_ready = True
            self._namespace_instance = handle.instance
            return
        except ApiException as e:
            if e.status != 404:
                raise

        await k8s_call(
            core_v1.create_namespace,
            body=client.V1Namespace(
                metadata=client.V1ObjectMeta(
                    name=namespace,
                    labels={"bioaf.io/managed": "true"},
                )
            ),
        )
        logger.info("Created namespace %s", namespace)

        # KSA annotations binding the pod to a cloud IAM identity (GKE Workload
        # Identity today); empty when no SA email is configured.
        sa_annotations = self._pod_identity.pod_identity_annotations(gcp_sa_email)

        await k8s_call(
            core_v1.create_namespaced_service_account,
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(
                    name=CELLXGENE_RUNNER_SERVICE_ACCOUNT,
                    labels={"bioaf.io/managed": "true"},
                    annotations=sa_annotations or None,
                )
            ),
        )
        logger.info("Created service account bioaf-cellxgene-runner in %s", namespace)

        if eks:
            await self._bind_runner(namespace, gcp_sa_email, eks, core_v1)
        self._namespace_ready = True
        self._namespace_instance = handle.instance

    async def _bind_runner(self, namespace: str, identity: str, eks: bool, core_v1) -> None:
        """Patch the runner binding (GKE, failures logged) or confirm it (EKS, failures raised), on the
        operation's cluster (``core_v1``)."""
        if not eks and not identity:
            return
        if eks:
            await k8s_call(
                confirm_service_account_annotations,
                core_v1,
                namespace=namespace,
                service_account=CELLXGENE_RUNNER_SERVICE_ACCOUNT,
                desired=self._pod_identity.pod_identity_annotations(identity),
                workload="cellxgene viewer",
            )
        else:
            await k8s_call(self._patch_sa_annotation, core_v1, namespace, identity)

    def _patch_sa_annotation(self, core_v1, namespace: str, gcp_sa_email: str) -> None:
        """Ensure the bioaf-cellxgene-runner KSA carries the pod-identity binding (the upgrade path, where it
        predates pod identity)."""
        ensure_service_account_annotations(
            core_v1,
            namespace=namespace,
            service_account=CELLXGENE_RUNNER_SERVICE_ACCOUNT,
            desired=self._pod_identity.pod_identity_annotations(gcp_sa_email),
        )
