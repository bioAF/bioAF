"""Kubernetes cellxgene adapter.

Always deploys real cellxgene pods to the GKE cluster. When running outside
the cluster (e.g., Docker Compose on a VM), the adapter builds a K8s client
from platform_config credentials (gke_cluster_endpoint, gke_cluster_ca_cert,
GCP service account key).
"""

import asyncio
import logging
from datetime import datetime, timezone

from kubernetes import client
from kubernetes.client.rest import ApiException

from app.adapters.base import CellxgeneProvider
from app.adapters.capabilities import ProviderCapabilities
from app.adapters.kubernetes.connection import GkeConnection, api_client_auth_header, k8s_call, service_get
from app.adapters.kubernetes.service_account import (
    confirm_service_account_annotations,
    ensure_service_account,
    ensure_service_account_annotations,
    on_eks,
    recorded_identity,
    retire_runner_edit_binding,
)
from app.adapters.models import CellxgeneInstance, ServiceState
from app import runtime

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

    async def _ensure_gcp_secret(self, namespace: str) -> bool:
        """Create or update a K8s Secret with the GCP service account key.

        Returns True if the secret exists (created or already present). Returns
        False in ``vm_default`` mode, where no key is stored and the pod must
        authenticate via Workload Identity instead. The caller must not mount
        the ``gcp-sa-key`` secret when this returns False, or the pod will fail
        to start with ``secret "gcp-sa-key" not found``.
        """
        if not self._gke.uses_credential("gcp_service_account_key"):
            # EKS: pods authenticate through IRSA; a leftover Google key is never read or staged.
            return False
        config = await self._read_platform_config("gcp_service_account_key")
        sa_key = config.get("gcp_service_account_key", "")
        if not sa_key or sa_key == "null":
            logger.info("No GCP service account key (vm_default mode); cellxgene pod will use Workload Identity")
            return False

        core_v1 = await k8s_call(self._get_k8s_core_client)
        secret_name = "gcp-sa-key"

        secret = client.V1Secret(
            metadata=client.V1ObjectMeta(
                name=secret_name,
                namespace=namespace,
                labels={"bioaf.io/managed": "true"},
            ),
            string_data={"key.json": sa_key},
        )

        try:
            await k8s_call(core_v1.read_namespaced_secret, name=secret_name, namespace=namespace)
            await k8s_call(core_v1.replace_namespaced_secret, name=secret_name, namespace=namespace, body=secret)
            logger.info("Updated GCP SA secret in %s", namespace)
        except ApiException as e:
            if e.status == 404:
                await k8s_call(core_v1.create_namespaced_secret, namespace=namespace, body=secret)
                logger.info("Created GCP SA secret in %s", namespace)
            else:
                raise
        return True

    async def deploy(self, publication_id: int, storage_uri: str, dataset_name: str) -> dict:  # type: ignore[override]
        await self._get_api_client_async()
        image = await self._resolve_image()

        namespace = DEFAULT_CELLXGENE_NAMESPACE
        # Bind the runner KSA to the dedicated cellxgene-runner cloud identity
        # (created by the compute Terraform module: a Workload Identity binding +
        # bucket read on GCP; an IRSA role on AWS). The generic app identity has no
        # such binding for this KSA, so the init container's copy would 403 on the
        # dataset bucket without it.
        cfg = self._cluster_config or {}
        candidates = [cfg.get("cellxgene_runner_sa_email")]
        if on_eks():
            candidates.append(cfg.get("cellxgene_runner_role_arn"))
        runner_identity = recorded_identity(candidates, workload="cellxgene viewer")
        await self.ensure_cellxgene_namespace(namespace, gcp_sa_email=runner_identity)
        has_gcs_key = await self._ensure_gcp_secret(namespace)

        name = f"cellxgene-{publication_id}"
        local_path = "/data/dataset.h5ad"
        apps_v1 = await k8s_call(self._get_k8s_apps_client)
        core_v1 = await k8s_call(self._get_k8s_core_client)

        # The data-download init container runs the storage backend's CLI image and
        # copy command (CopyStager seam): GCS -> google/cloud-sdk:slim + gcloud
        # storage; S3 -> amazon/aws-cli + aws s3 cp.
        from app.adapters.registry import get_storage_adapter

        storage = get_storage_adapter()
        staging_image = storage.staging_image()
        copy_cmd = storage.cli_copy_in(storage_uri, local_path)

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
                    secret=client.V1SecretVolumeSource(secret_name="gcp-sa-key", default_mode=0o440),
                )
            )
        else:
            download_cmd = copy_cmd
            init_volume_mounts = [data_mount, *download_mounts]

        deployment = client.V1Deployment(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=namespace,
                labels={
                    "bioaf.io/managed": "true",
                    "bioaf.io/publication": str(publication_id),
                },
            ),
            spec=client.V1DeploymentSpec(
                replicas=1,
                selector=client.V1LabelSelector(match_labels={"app": name}),
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(labels={"app": name}),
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
        await k8s_call(apps_v1.create_namespaced_deployment, namespace=namespace, body=deployment)
        logger.info("Created cellxgene deployment %s in %s", name, namespace)

        service = client.V1Service(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=namespace,
                labels={
                    "bioaf.io/managed": "true",
                    "bioaf.io/publication": str(publication_id),
                },
            ),
            spec=client.V1ServiceSpec(
                selector={"app": name},
                ports=[client.V1ServicePort(port=5005, target_port=5005)],
                type="LoadBalancer",
            ),
        )
        await k8s_call(core_v1.create_namespaced_service, namespace=namespace, body=service)
        logger.info("Created cellxgene service %s in %s", name, namespace)

        # Poll for readiness in background
        runtime.spawn(self._poll_deployment_ready(publication_id, name, namespace), role="cellxgene-readiness")

        return CellxgeneInstance(
            publication_id=publication_id,
            status=ServiceState.STARTING,
            access_url=None,
            provider_details={"pod_name": name, "namespace": namespace},
        )

    async def teardown(self, publication_id: int) -> CellxgeneInstance:
        await self._get_api_client_async()

        name = f"cellxgene-{publication_id}"
        namespace = DEFAULT_CELLXGENE_NAMESPACE

        apps_v1 = await k8s_call(self._get_k8s_apps_client)
        core_v1 = await k8s_call(self._get_k8s_core_client)

        # Attempt both deletes, treating 404 (already gone) as success. A real
        # failure (RBAC, transient API error) must surface: previously every error
        # was swallowed and STOPPED returned anyway, so unpublish_dataset would
        # mark a publication "unpublished" while its Deployment kept running and
        # pinning a node - a silent leak. Both deletes are attempted before the
        # first real error is re-raised, so the LoadBalancer Service is still
        # cleaned up even when the Deployment delete fails.
        first_error: Exception | None = None
        for kind, delete_call in (
            ("deployment", lambda: apps_v1.delete_namespaced_deployment(name=name, namespace=namespace)),
            ("service", lambda: core_v1.delete_namespaced_service(name=name, namespace=namespace)),
        ):
            try:
                delete_call()
                logger.info("Deleted cellxgene %s %s", kind, name)
            except ApiException as e:
                if e.status == 404:
                    logger.info("Cellxgene %s %s already gone (404)", kind, name)
                    continue
                logger.warning("Failed to delete cellxgene %s %s: %s", kind, name, e)
                first_error = first_error or e
            except Exception as e:  # noqa: BLE001 - re-raised below after both deletes are attempted
                logger.warning("Failed to delete cellxgene %s %s: %s", kind, name, e)
                first_error = first_error or e

        if first_error is not None:
            raise first_error

        return CellxgeneInstance(
            publication_id=publication_id,
            status=ServiceState.STOPPED,
            provider_details={"stopped_at": datetime.now(timezone.utc).isoformat()},
        )

    async def get_status(self, publication_id: int) -> CellxgeneInstance:
        await self._get_api_client_async()

        name = f"cellxgene-{publication_id}"
        namespace = DEFAULT_CELLXGENE_NAMESPACE
        apps_v1 = await k8s_call(self._get_k8s_apps_client)

        try:
            dep = await k8s_call(apps_v1.read_namespaced_deployment_status, name=name, namespace=namespace)
            ready = dep.status.ready_replicas or 0
            status = ServiceState.RUNNING if ready >= 1 else ServiceState.STARTING
        except Exception:
            return CellxgeneInstance(
                publication_id=publication_id,
                status=ServiceState.UNKNOWN,
                provider_details={"pod_name": name},
            )

        return CellxgeneInstance(
            publication_id=publication_id,
            status=status,
            provider_details={"pod_name": name, "namespace": namespace},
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
        self, namespace: str = DEFAULT_CELLXGENE_NAMESPACE, gcp_sa_email: str = ""
    ) -> None:
        """Ensure the cellxgene namespace and service account exist.

        When ``gcp_sa_email`` is provided, the runner SA is bound to that GCP
        service account via the Workload Identity annotation so vm_default pods
        get GCP credentials without a mounted key. The annotation is patched
        even on the already-set-up path, since the namespace may have been
        created before Workload Identity was configured.
        """
        eks = on_eks()
        if self._namespace_ready and self._namespace_instance != self._gke.client_instance():
            # Set up on another cluster instance: a replacement starts with no namespace or account.
            self._namespace_ready = False
        if self._namespace_ready:
            await self._bind_runner(namespace, gcp_sa_email, eks)
            return

        core_v1 = await k8s_call(self._get_k8s_core_client)
        rbac_v1 = await k8s_call(self._get_k8s_rbac_client)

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
            await self._bind_runner(namespace, gcp_sa_email, eks)
            self._namespace_ready = True
            self._namespace_instance = self._gke.client_instance()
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
            await self._bind_runner(namespace, gcp_sa_email, eks)
        self._namespace_ready = True
        self._namespace_instance = self._gke.client_instance()

    async def _bind_runner(self, namespace: str, identity: str, eks: bool) -> None:
        """Patch the runner binding (GKE, failures logged) or confirm it (EKS, failures raised)."""
        if not eks and not identity:
            return
        core_v1 = await k8s_call(self._get_k8s_core_client)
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

    # -- Background readiness polling --

    async def _poll_deployment_ready(self, publication_id: int, name: str, namespace: str) -> None:
        """Background: poll for deployment readiness and LB IP, then update the DB."""
        try:
            apps_v1 = await k8s_call(self._get_k8s_apps_client)

            # Wait for deployment readiness (up to 5 minutes)
            deployment_ready = False
            for _ in range(60):
                try:
                    dep = await k8s_call(apps_v1.read_namespaced_deployment_status, name=name, namespace=namespace)
                    if dep.status.ready_replicas and dep.status.ready_replicas >= 1:
                        deployment_ready = True
                        break
                except Exception:
                    pass
                await asyncio.sleep(5)

            if not deployment_ready:
                logger.error("Cellxgene deployment %s not ready after 5 min", name)
                # Tear down the never-ready Deployment/Service. A pod stuck in
                # ContainerCreating still counts as scheduled and pins the
                # interactive node, so the pool never scales to zero. Leaving it
                # running leaks ~$6.57/day indefinitely.
                await self._teardown_after_failure(publication_id, name)
                await self._update_publication_in_db(publication_id, "failed", None)
                return

            logger.info("Cellxgene deployment %s is ready, waiting for LB IP", name)

            # Wait for LoadBalancer external IP (up to 3 minutes)
            api_client = await k8s_call(self._get_api_client)
            if not api_client_auth_header(api_client):
                raise RuntimeError(
                    "K8s ApiClient has no Authorization header; _build_out_of_cluster_client did not set one."
                )

            access_url = None
            for _ in range(36):
                try:
                    resp = await asyncio.to_thread(service_get, api_client, namespace, name)
                    if resp.status_code == 200:
                        ingress_list = resp.json().get("status", {}).get("loadBalancer", {}).get("ingress") or []
                        if ingress_list:
                            ext_ip = ingress_list[0].get("ip") or ingress_list[0].get("hostname")
                            access_url = f"http://{ext_ip}:5005"
                            logger.info("External URL for cellxgene %s: %s", publication_id, access_url)
                            break
                except Exception:
                    pass
                await asyncio.sleep(5)

            if not access_url:
                logger.warning("LoadBalancer IP not ready for cellxgene %s after 3 min", name)

            await self._update_publication_in_db(publication_id, "published", access_url)

        except Exception:
            logger.exception("Background poll failed for cellxgene %s", name)
            # A publish we have given up on must not leave its Deployment running.
            await self._teardown_after_failure(publication_id, name)
            await self._update_publication_in_db(publication_id, "failed", None)

    async def _teardown_after_failure(self, publication_id: int, name: str) -> None:
        """Best-effort teardown for a publish that never became ready.

        The publication is about to be marked "failed" regardless; this deletes
        the orphaned Deployment/Service so a stuck pod does not pin an interactive
        node. A teardown failure is logged loudly (the resource may have leaked)
        but not raised, so the "failed" status is still recorded.
        """
        try:
            await self.teardown(publication_id)
            logger.info("Tore down never-ready cellxgene %s", name)
        except Exception:
            logger.exception("Failed to tear down never-ready cellxgene %s; deployment may be orphaned", name)

    async def _update_publication_in_db(self, publication_id: int, status: str, access_url: str | None) -> None:
        if not self._session_factory:
            logger.warning("No session_factory, cannot update publication %s in DB", publication_id)
            return

        try:
            async with self._session_factory() as db:
                from sqlalchemy import text

                now = datetime.now(timezone.utc)
                if status == "published":
                    await db.execute(
                        text(
                            "UPDATE cellxgene_publications "
                            "SET status = :status, published_at = :now, access_url = :url "
                            "WHERE id = :id"
                        ),
                        {"status": status, "now": now, "url": access_url, "id": publication_id},
                    )
                else:
                    await db.execute(
                        text("UPDATE cellxgene_publications SET status = :status WHERE id = :id"),
                        {"status": status, "id": publication_id},
                    )
                await db.commit()
                logger.info(
                    "Updated publication %s: status=%s access_url=%s",
                    publication_id,
                    status,
                    access_url,
                )
        except Exception:
            logger.exception("Failed to update publication %s in DB", publication_id)
