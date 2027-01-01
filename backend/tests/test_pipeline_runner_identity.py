"""Which cloud identity a submitted pipeline Job runs as, and which credentials reach it.

The cluster backend the installation resolved (GKE or EKS) decides the credential path, never the
presence of a leftover setting. On EKS the Job runs as ``bioaf-pipeline-runner`` bound to the
configured IRSA role and receives no Google key, Secret, mount or activation, whatever stale Google
settings remain. GKE keeps Workload Identity and the configured key mode unchanged.

Submission goes through the real ``_k8s_submit_job`` with fake Kubernetes clients, so the Secret
operations and the namespace/service-account calls are inspected as well as the Job.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.compute.kubernetes import KubernetesComputeProvider, PipelineRunnerIdentityError
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.adapters.pod_identity.gcp import GkePodIdentityProvider
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.settings_contract import ComputeMode
from tests.support.bound_cluster import verified_connection

ROLE = "arn:aws:iam::123456789012:role/bioaf-pipeline-runner"
OTHER_ROLE = "arn:aws:iam::123456789012:role/bioaf-somebody-else"
GSA = "bioaf-pipeline-runner@bioaf-test.iam.gserviceaccount.com"
SA_KEY = '{"type": "service_account", "project_id": "bioaf-test", "private_key": "CANARY-KEY"}'
IRSA = "eks.amazonaws.com/role-arn"
WI = "iam.gke.io/gcp-service-account"

AWS_CONFIG = {
    "pipeline_runner_role_arn": ROLE,
    "raw_bucket_name": "bioaf-raw-test",
    "results_bucket_name": "bioaf-results-test",
    # Leftovers from an earlier GCP configuration: they must not select the cloud or a key.
    "gcp_project_id": "bioaf-test",
}
GCP_CONFIG = {
    "gcp_project_id": "bioaf-test",
    "raw_bucket_name": "bioaf-raw-test",
    "results_bucket_name": "bioaf-results-test",
}

CUSTOM = {
    "run_id": 404,
    "pipeline_name": "Identity check",
    "container_image": "registry.example/bioaf-env-x:v1.1",
    "command": ["/bin/sh", "-c", "echo hi"],
    "stage_commands": ["aws s3 cp s3://bioaf-raw-test/a.txt /data/a.txt"],
    "has_outputs_dir": True,
    "extra_init_containers": [],
    "experiment_id": 1,
}

NEXTFLOW = {
    "run_id": 101,
    "pipeline_name": "nf-core/scrnaseq",
    "pipeline_source": "https://github.com/nf-core/scrnaseq",
    "pipeline_version": "2.7.1",
    "parameters": {"aligner": "star", "genome": "GRCh38", "protocol": "10XV3", "accessions": ["x"]},
    "sample_sheet": "sample,fastq_1,fastq_2\r\nS1,s3://b/S1_R1.fq.gz,s3://b/S1_R2.fq.gz\r\n",
    "experiment_id": 9,
    "work_dir": "/data/working/nextflow/run-101",
    "resume_from_run_id": None,
    "input_files": ["S1"],
}


class FakeCluster:
    """A Kubernetes core API with one namespace and its runner service account."""

    def __init__(self, *, namespace_exists: bool, annotations: dict | None, patch_denied: bool = False):
        self.namespace_exists = namespace_exists
        self.annotations = dict(annotations or {}) if namespace_exists else None
        self.patch_denied = patch_denied
        self.secret_present = False
        self.secret_reads: list[str] = []
        self.secrets_created: list[dict] = []
        self.secrets_deleted: list[str] = []
        self.core = MagicMock()
        self.core.read_namespace.side_effect = self._read_namespace
        self.core.create_namespace.side_effect = self._create_namespace
        self.core.create_namespaced_service_account.side_effect = self._create_sa
        self.core.read_namespaced_service_account.side_effect = self._read_sa
        self.core.patch_namespaced_service_account.side_effect = self._patch_sa
        self.core.read_namespaced_secret.side_effect = self._read_secret
        self.core.create_namespaced_secret.side_effect = self._create_secret
        self.core.delete_namespaced_secret.side_effect = lambda name, namespace, **_: self.secrets_deleted.append(name)
        self.rbac = MagicMock()
        self.batch = MagicMock()

    def _read_namespace(self, name):
        if not self.namespace_exists:
            raise ApiException(status=404)
        return SimpleNamespace(metadata=SimpleNamespace(name=name))

    def _create_namespace(self, body):
        self.namespace_exists = True

    def _create_sa(self, namespace, body):
        self.annotations = dict(body.metadata.annotations or {})

    def _read_sa(self, name, namespace):
        if self.annotations is None:
            raise ApiException(status=404)
        return SimpleNamespace(metadata=SimpleNamespace(annotations=dict(self.annotations)))

    def _patch_sa(self, name, namespace, body):
        if self.patch_denied:
            raise ApiException(status=403, reason="Forbidden")
        self.annotations.update(body["metadata"]["annotations"])

    def _read_secret(self, name, namespace):
        self.secret_reads.append(name)
        if not self.secret_present:
            raise ApiException(status=404)
        return SimpleNamespace(metadata=SimpleNamespace(name=name))

    def _create_secret(self, namespace, body):
        self.secrets_created.append(body)

    @property
    def job(self) -> dict | None:
        call = self.batch.create_namespaced_job.call_args
        return None if call is None else json.loads(json.dumps(call.kwargs["body"]))

    @property
    def submitted(self) -> dict:
        """The Job the cluster received; fails the test when none was submitted."""
        job = self.job
        assert job is not None, "no Job was submitted"
        return job


def _backend(cluster_backend: str):
    def backend_for(seam: str) -> str:
        if seam == "cluster_auth":
            return cluster_backend
        from app.platform.cloud_provider import POLICY

        return POLICY["aws" if cluster_backend == "eks" else "gcp"][seam]

    return backend_for


async def _submit(
    build,
    cluster: FakeCluster,
    *,
    cloud: str,
    config: dict,
    creds: tuple[str, str],
    spec: dict,
    namespace_ready: bool = False,
):
    provider = build(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._pod_identity_provider = EksIrsaPodIdentityProvider() if cloud == "eks" else GkePodIdentityProvider()
    provider._namespace_ready = namespace_ready
    provider._autoscaler_ready = True
    provider._cluster_config = dict(config)
    # Owner-approved change (review round 7, finding 1): a launch needs a verified cluster instance.
    verified_connection(provider)
    storage = build(S3StorageProvider if cloud == "eks" else GcsStorageProvider, mode=ComputeMode.KUBERNETES)
    credentials = AsyncMock(return_value=creds)

    async def fresh():
        return None

    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cloud)),
        patch.object(provider, "_ensure_cluster_config_fresh", fresh),
        patch.object(provider, "_ensure_autoscaler_if_aws", AsyncMock()),
        patch.object(provider, "_read_gcp_credentials", credentials),
        patch.object(provider, "_get_k8s_batch_client", return_value=cluster.batch),
        patch.object(provider, "_get_k8s_core_client", return_value=cluster.core),
        patch.object(provider, "_get_k8s_rbac_client", return_value=cluster.rbac),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
    ):
        result = await provider._k8s_submit_job(copy.deepcopy(spec))
    return result, credentials


def _containers(job: dict) -> list[dict]:
    pod = job["spec"]["template"]["spec"]
    return [*pod.get("initContainers", []), *pod["containers"]]


def _google_material(job: dict) -> list[str]:
    """Every place a Google key could reach a container in this Job."""
    found: list[str] = []
    pod = job["spec"]["template"]["spec"]
    for volume in pod.get("volumes", []):
        if volume.get("secret", {}).get("secretName") == "bioaf-gcs-sa-key":
            found.append(f"volume {volume['name']}")
    for container in _containers(job):
        for mount in container.get("volumeMounts", []):
            if mount["mountPath"].startswith("/secrets/gcp"):
                found.append(f"mount in {container['name']}")
        for env in container.get("env", []):
            if env["name"] in ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"):
                found.append(f"env {env['name']} in {container['name']}")
        script = " ".join(container.get("command", []) + container.get("args", []))
        if "activate-service-account" in script or "/secrets/gcp" in script:
            found.append(f"activation in {container['name']}")
    if "CANARY-KEY" in json.dumps(job):
        found.append("key bytes")
    return found


@pytest.mark.parametrize("secret_already_present", [False, True])
@pytest.mark.asyncio
async def test_eks_never_receives_a_google_key_even_with_stale_key_settings(
    mode_adapter_factory, secret_already_present
):
    cluster = FakeCluster(namespace_exists=True, annotations={IRSA: ROLE})
    cluster.secret_present = secret_already_present
    _, credentials = await _submit(
        mode_adapter_factory,
        cluster,
        cloud="eks",
        config=AWS_CONFIG,
        creds=("service_account_key", SA_KEY),
        spec=CUSTOM,
    )
    credentials.assert_not_awaited()
    assert cluster.secret_reads == []
    assert cluster.secrets_created == []
    assert cluster.secrets_deleted == []
    assert _google_material(cluster.submitted) == []


@pytest.mark.asyncio
async def test_eks_nextflow_gets_no_google_key_and_keeps_its_igenomes_policy(mode_adapter_factory):
    cluster = FakeCluster(namespace_exists=True, annotations={IRSA: ROLE})
    await _submit(
        mode_adapter_factory,
        cluster,
        cloud="eks",
        config=AWS_CONFIG,
        creds=("service_account_key", SA_KEY),
        spec=NEXTFLOW,
    )
    assert cluster.secrets_created == []
    assert _google_material(cluster.submitted) == []
    assert "--igenomes_ignore" in json.dumps(cluster.submitted)


@pytest.mark.asyncio
async def test_first_eks_launch_binds_the_runner_to_the_configured_role_not_a_google_account(mode_adapter_factory):
    cluster = FakeCluster(namespace_exists=False, annotations=None)
    await _submit(mode_adapter_factory, cluster, cloud="eks", config=AWS_CONFIG, creds=("vm_default", ""), spec=CUSTOM)
    assert cluster.annotations == {IRSA: ROLE}
    pod = cluster.submitted["spec"]["template"]["spec"]
    # One pod-level service account: the init and main containers share the IRSA binding.
    assert pod["serviceAccountName"] == "bioaf-pipeline-runner"
    assert all("serviceAccountName" not in c for c in _containers(cluster.submitted))


@pytest.mark.parametrize("role", ["", "null"])
@pytest.mark.asyncio
async def test_eks_without_a_runner_role_refuses_before_any_resource(mode_adapter_factory, role):
    cluster = FakeCluster(namespace_exists=False, annotations=None)
    with pytest.raises(PipelineRunnerIdentityError, match="pipeline runner role"):
        await _submit(
            mode_adapter_factory,
            cluster,
            cloud="eks",
            config={**AWS_CONFIG, "pipeline_runner_role_arn": role},
            creds=("service_account_key", SA_KEY),
            spec=CUSTOM,
        )
    assert cluster.job is None
    assert cluster.namespace_exists is False
    assert cluster.secrets_created == []


@pytest.mark.parametrize("namespace_ready", [False, True])
@pytest.mark.asyncio
async def test_a_stale_runner_binding_is_corrected_before_submission(mode_adapter_factory, namespace_ready):
    cluster = FakeCluster(namespace_exists=True, annotations={IRSA: OTHER_ROLE})
    await _submit(
        mode_adapter_factory,
        cluster,
        cloud="eks",
        config=AWS_CONFIG,
        creds=("vm_default", ""),
        spec=CUSTOM,
        namespace_ready=namespace_ready,
    )
    assert cluster.annotations is not None and cluster.annotations[IRSA] == ROLE
    assert cluster.job is not None


@pytest.mark.parametrize("namespace_ready", [False, True])
@pytest.mark.parametrize("current", [{IRSA: OTHER_ROLE}, {}])
@pytest.mark.asyncio
async def test_a_binding_that_cannot_be_corrected_refuses_the_launch(mode_adapter_factory, namespace_ready, current):
    cluster = FakeCluster(namespace_exists=True, annotations=current, patch_denied=True)
    with pytest.raises(PipelineRunnerIdentityError, match="bioaf-pipeline-runner"):
        await _submit(
            mode_adapter_factory,
            cluster,
            cloud="eks",
            config=AWS_CONFIG,
            creds=("vm_default", ""),
            spec=CUSTOM,
            namespace_ready=namespace_ready,
        )
    assert cluster.job is None


@pytest.mark.asyncio
async def test_an_unreadable_runner_account_refuses_the_eks_launch(mode_adapter_factory):
    cluster = FakeCluster(namespace_exists=True, annotations={IRSA: ROLE})
    cluster.core.read_namespaced_service_account.side_effect = ApiException(status=403, reason="Forbidden")
    with pytest.raises(PipelineRunnerIdentityError):
        await _submit(
            mode_adapter_factory,
            cluster,
            cloud="eks",
            config=AWS_CONFIG,
            creds=("vm_default", ""),
            spec=CUSTOM,
            namespace_ready=True,
        )
    assert cluster.job is None


@pytest.mark.asyncio
async def test_gke_with_a_leftover_role_keeps_workload_identity_and_its_key_mode(mode_adapter_factory):
    cluster = FakeCluster(namespace_exists=False, annotations=None)
    await _submit(
        mode_adapter_factory,
        cluster,
        cloud="gke",
        config={**GCP_CONFIG, "pipeline_runner_role_arn": ROLE},
        creds=("service_account_key", SA_KEY),
        spec={**CUSTOM, "stage_commands": ["gcloud storage cp gs://bioaf-raw-test/a.txt /data/a.txt"]},
    )
    assert cluster.annotations == {WI: GSA}
    assert [s["metadata"]["name"] for s in cluster.secrets_created] == ["bioaf-gcs-sa-key"]
    assert _google_material(cluster.submitted) != []


@pytest.mark.asyncio
async def test_gke_workload_identity_mode_mounts_no_key(mode_adapter_factory):
    cluster = FakeCluster(namespace_exists=True, annotations={WI: GSA})
    await _submit(mode_adapter_factory, cluster, cloud="gke", config=GCP_CONFIG, creds=("vm_default", ""), spec=CUSTOM)
    assert cluster.secrets_created == []
    assert _google_material(cluster.submitted) == []


# -- the real configuration refresh (step 08 review, P2) --------------------------------------------------


@pytest.mark.parametrize("cluster_backend", ["eks", "gke"])
@pytest.mark.asyncio
async def test_the_eks_compute_adapter_never_reads_or_decrypts_the_google_key(
    session, db_engine, mode_adapter_factory, cluster_backend
):
    """``load_cluster_config`` reads platform_config through the real service. On EKS the stored
    (encrypted) Google key is not requested, so it is never decrypted or cached; GKE still loads it
    for its key mode."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.platform import encryption_service
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, "gcp_service_account_key", SA_KEY)
    await PlatformConfigService.set(session, "gke_cluster_endpoint", "https://cluster.example")
    await PlatformConfigService.set(session, "pipeline_runner_role_arn", ROLE)
    await session.commit()

    decrypted: list[str] = []
    real_decrypt = encryption_service.decrypt

    def recording_decrypt(value):
        plain = real_decrypt(value)
        decrypted.append(plain)
        return plain

    provider = mode_adapter_factory(
        KubernetesComputeProvider, async_sessionmaker(db_engine, expire_on_commit=False), mode=ComputeMode.KUBERNETES
    )
    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cluster_backend)),
        patch.object(encryption_service, "decrypt", recording_decrypt),
    ):
        config = await provider.load_cluster_config(force=True)

    if cluster_backend == "eks":
        assert "gcp_service_account_key" not in config
        assert all("CANARY-KEY" not in value for value in decrypted)
        assert config["pipeline_runner_role_arn"] == ROLE
    else:
        assert config["gcp_service_account_key"] == SA_KEY
